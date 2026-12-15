#!/usr/bin/env python3
"""Find out why vmsb is slow on this host (WSL or native Linux).

Runs layered measurements so each cost can be attributed:
  1. host facts      WSL/Hyper-V, KVM parameters, memory pressure, data filesystem, DNS
  2. kvm probe       a tiny real-mode KVM guest: VM-exit cost (the nested-virtualization tax)
  3. host bench      CPU, clock, memory first-touch, disk, small files on the VM data disk
  4. network         DNS + download: host vs slirp4netns namespace (no VM) vs guest
  5. vm              a throwaway vmsb VM: boot timeline, idle overhead, guest disk/virtio-fs/net

Writes a JSON report; --compare BASELINE.json prints ratios against another host's run.
Uses an isolated temporary VMSB_HOME; existing VMs are untouched. Python standard library only.
"""
import argparse
import ctypes
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parent.parent
VMSB = ROOT/'bin'/'vmsb'
REAL_DATA = Path(os.environ.get('VMSB_HOME', '~/.local/share/vmsb')).expanduser().resolve()
VERSION = 1
VM = 'diag'
DEFAULT_URL = 'https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img'


def log(msg):
    print(f'[{time.strftime("%H:%M:%S")}] {msg}', file=sys.stderr, flush=True)


def run(args, timeout=120, env=None, input=None, cwd=None):
    t = time.monotonic()
    try:
        p = subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=timeout,
                           env=env, input=input, cwd=cwd)
        return p.returncode, p.stdout, p.stderr, time.monotonic()-t
    except FileNotFoundError as exc:
        return 127, '', str(exc), 0.0
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode(errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
        return 124, out, 'timeout', time.monotonic()-t


def read(path):
    try:
        return Path(path).read_text(errors='replace')
    except OSError:
        return None


def section(results, key, fn, *args):
    log(f'{key} ...')
    try:
        results[key] = fn(*args)
    except Exception as exc:  # Keep measuring the rest; record the failure.
        results[key] = {'error': f'{type(exc).__name__}: {exc}'}
        log(f'{key} failed: {exc}')


def get(d, path, default=None):
    for part in path.split('.'):
        if not isinstance(d, dict) or part not in d:
            return default
        d = d[part]
    return d


def rnd(x, n=3):
    return None if x is None else round(x, n)


# ---------------------------------------------------------------- host facts

def mount_fstype(path):
    best, fstype, source = '', None, None
    for line in (read('/proc/self/mountinfo') or '').splitlines():
        left, _, right = line.partition(' - ')
        point = left.split()[4].replace('\\040', ' ')
        if (str(path) == point or str(path).startswith(point.rstrip('/')+'/')) and len(point) >= len(best):
            best, fstype, source = point, right.split()[0], right.split()[1]
    return {'mountpoint': best, 'fstype': fstype, 'source': source}


def meminfo():
    m = {}
    for line in (read('/proc/meminfo') or '').splitlines():
        k, _, v = line.partition(':')
        if k in ('MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree', 'Cached', 'AnonHugePages'):
            m[k+'_mib'] = int(v.split()[0])//1024
    return m


def pressure():
    out = {}
    for kind in ('cpu', 'memory', 'io'):
        text = read(f'/proc/pressure/{kind}')
        if text:
            for line in text.splitlines():
                parts = line.split()
                out[f'{kind}_{parts[0]}_avg10'] = float(parts[1].split('=')[1])
    return out


def kernel_log():
    for cmd in (['dmesg'], ['journalctl', '-k', '-b', '--no-pager', '-q', '-o', 'cat'], ['sudo', '-n', 'dmesg']):
        rc, out, _, _ = run(cmd, timeout=15)
        if rc == 0 and out.strip():
            return ' '.join(cmd), out
    return None, ''


def wsl_facts():
    w = {'wsl_conf': read('/etc/wsl.conf'), 'distro': os.environ.get('WSL_DISTRO_NAME')}
    env = dict(os.environ, WSL_UTF8='1')
    rc, out, _, _ = run(['wsl.exe', '--version'], timeout=15, env=env, cwd='/mnt/c' if Path('/mnt/c').is_dir() else None)
    w['wsl_version'] = out.replace('\x00', '').strip() if rc == 0 else None
    profile = None
    rc, out, _, _ = run(['cmd.exe', '/c', 'echo %USERPROFILE%'], timeout=15,
                        cwd='/mnt/c' if Path('/mnt/c').is_dir() else None)
    if rc == 0 and out.strip():
        rc2, p, _, _ = run(['wslpath', '-u', out.strip()], timeout=5)
        if rc2 == 0:
            profile = Path(p.strip())
    candidates = [profile/'.wslconfig'] if profile else list(Path('/mnt/c/Users').glob('*/.wslconfig'))
    for c in candidates:
        text = read(c)
        if text is not None:
            w['wslconfig_path'], w['wslconfig'] = str(c), text
            break
    return w


def host_facts():
    f = {}
    u = platform.uname()
    f['kernel'], f['machine'], f['hostname'] = u.release, u.machine, socket.gethostname()
    f['wsl'] = ('microsoft' in u.release.lower() or Path('/proc/sys/fs/binfmt_misc/WSLInterop').exists()
                or 'WSL_DISTRO_NAME' in os.environ)
    m = re.search(r'^PRETTY_NAME="?([^"\n]*)', read('/etc/os-release') or '', re.M)
    f['distro'] = m and m.group(1)
    cpuinfo = read('/proc/cpuinfo') or ''
    m = re.search(r'^model name\s*:\s*(.*)$', cpuinfo, re.M)
    f['cpu_model'] = m and m.group(1)
    m = re.search(r'^flags\s*:\s*(.*)$', cpuinfo, re.M)
    flags = set(m.group(1).split()) if m else set()
    f['cpus_online'] = os.cpu_count()
    f['cpu_flags'] = {k: k in flags for k in ('hypervisor', 'vmx', 'svm', 'ept', 'vpid', 'npt',
                                              'constant_tsc', 'nonstop_tsc', 'tsc_known_freq')}
    rc, out, _, _ = run(['lscpu'], timeout=10)
    m = re.search(r'^Hypervisor vendor:\s*(.*)$', out, re.M)
    f['hypervisor_vendor'] = m and m.group(1).strip()
    f['memory'] = meminfo()
    f['pressure'] = pressure()
    f['loadavg'] = (read('/proc/loadavg') or '').split()[:3]
    f['clocksource'] = (read('/sys/devices/system/clocksource/clocksource0/current_clocksource') or '').strip()
    f['thp'] = (read('/sys/kernel/mm/transparent_hugepage/enabled') or '').strip()
    params = {}
    for mod in ('kvm', 'kvm_intel', 'kvm_amd'):
        d = Path('/sys/module')/mod/'parameters'
        if d.is_dir():
            for p in sorted(d.iterdir()):
                v = read(p)
                if v is not None and len(v) < 40:
                    params[f'{mod}.{p.name}'] = v.strip()
    f['kvm_params'] = params
    f['kvm_dev'] = os.access('/dev/kvm', os.R_OK | os.W_OK)
    # Spectre-class mitigations (IBRS, IBPB on exit to userspace, L1D flush) dominate exit cost on older CPUs.
    vuln = Path('/sys/devices/system/cpu/vulnerabilities')
    f['mitigations'] = {p.name: (read(p) or '').strip() for p in sorted(vuln.iterdir())} if vuln.is_dir() else {}
    f['cmdline'] = (read('/proc/cmdline') or '').strip()
    source, text = kernel_log()
    f['kernel_log_source'] = source
    lines = [l for l in text.splitlines()
             if re.search(r'kvm|enlightened|hyper-?v|clocksource|tsc|vmx|svm', l, re.I)]
    f['kernel_log_kvm'] = lines[:60]
    f['evmcs'] = (any(re.search(r'enlightened vmcs', l, re.I) for l in lines) if source else None)
    vmm = {}
    for proc in Path('/proc').glob('[0-9]*'):
        comm = (read(proc/'comm') or '').strip()
        if comm in ('cloud-hyperviso', 'cloud-hypervisor', 'firecracker') or comm.startswith('qemu-system'):
            comm = 'cloud-hypervisor' if comm.startswith('cloud-hyperviso') else comm
            vmm[comm] = vmm.get(comm, 0)+1
    f['other_vmms_running'] = vmm
    f['data_dir'] = {'configured': str(Path(os.environ.get('VMSB_HOME', '~/.local/share/vmsb')).expanduser()),
                     'resolved': str(REAL_DATA), **mount_fstype(REAL_DATA)}
    f['checkout'] = {'path': str(ROOT), **mount_fstype(ROOT)}
    resolv = read('/etc/resolv.conf') or ''
    ns = re.findall(r'^\s*nameserver\s+(\S+)', resolv, re.M)
    f['resolv_conf'] = {'nameservers': ns, 'symlink': os.path.realpath('/etc/resolv.conf'),
                        'loopback_only': bool(ns) and all(n.startswith('127.') or n == '::1' for n in ns)}
    if f['wsl']:
        f['wsl_info'] = wsl_facts()
    return f


# ---------------------------------------------------------------- KVM probe

KVM_CREATE_VM, KVM_GET_VCPU_MMAP_SIZE, KVM_CREATE_VCPU, KVM_RUN = 0xAE01, 0xAE04, 0xAE41, 0xAE80
KVM_SET_TSS_ADDR, KVM_SET_USER_MEMORY_REGION = 0xAE47, 0x4020AE46
KVM_GET_REGS, KVM_SET_REGS, KVM_GET_SREGS, KVM_SET_SREGS = 0x8090AE81, 0x4090AE82, 0x8138AE83, 0x4138AE84
EXIT_NAMES = {2: 'IO', 5: 'HLT', 8: 'SHUTDOWN', 9: 'FAIL_ENTRY', 10: 'INTR', 17: 'INTERNAL_ERROR'}


def kvm_probe(io_iters=20000, cpuid_iters=200000, loop_iters=100_000_000):
    """Measure VM-exit cost with a minimal real-mode guest.

    io_exit:    guest OUT -> exit to this userspace process -> re-enter (like virtio notifications)
    cpuid_exit: guest CPUID handled inside the host kernel (cheapest possible exit)
    guest_loop: dec/jnz loop that never exits (guest CPU runs at native speed; sanity check)
    Under WSL the probe guest is itself nested inside Hyper-V, exactly like a vmsb VM.
    """
    kvm = os.open('/dev/kvm', os.O_RDWR | os.O_CLOEXEC)
    fds = [kvm]
    try:
        vm = fcntl.ioctl(kvm, KVM_CREATE_VM, 0)
        fds.append(vm)
        # Needed for real mode only on CPUs without unrestricted guest; the address exceeds a C int.
        libc = ctypes.CDLL(None, use_errno=True)
        libc.ioctl(vm, ctypes.c_ulong(KVM_SET_TSS_ADDR), ctypes.c_ulong(0xfffbd000))
        mem = mmap.mmap(-1, 0x10000, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS,
                        prot=mmap.PROT_READ | mmap.PROT_WRITE)
        ref = ctypes.c_char.from_buffer(mem)
        fcntl.ioctl(vm, KVM_SET_USER_MEMORY_REGION, struct.pack('IIQQQ', 0, 0, 0, 0x10000, ctypes.addressof(ref)))
        n = struct.pack('<I', cpuid_iters)
        L = struct.pack('<I', loop_iters)
        mem[0x1000:0x1004] = bytes([0xE6, 0x10, 0xEB, 0xFC])                    # out 0x10,al; jmp $-2
        mem[0x2000:0x2010] = (b'\x66\xBF' + n + b'\x66\x31\xC0\x0F\xA2'          # mov edi,N; xor eax,eax; cpuid
                              b'\x66\x4F\x75\xF7\xF4')                           # dec edi; jnz; hlt
        mem[0x3000:0x300B] = b'\x66\xBF' + L + b'\x66\x4F\x75\xFC\xF4'           # mov edi,L; dec edi; jnz; hlt
        mmap_size = fcntl.ioctl(kvm, KVM_GET_VCPU_MMAP_SIZE, 0)

        def vcpu(idx, rip):
            fd = fcntl.ioctl(vm, KVM_CREATE_VCPU, idx)
            fds.append(fd)
            sregs = bytearray(312)
            fcntl.ioctl(fd, KVM_GET_SREGS, sregs, True)
            struct.pack_into('<Q', sregs, 0, 0)    # cs.base
            struct.pack_into('<H', sregs, 12, 0)   # cs.selector
            fcntl.ioctl(fd, KVM_SET_SREGS, bytes(sregs))
            regs = bytearray(144)
            fcntl.ioctl(fd, KVM_GET_REGS, regs, True)
            struct.pack_into('<QQ', regs, 128, rip, 2)
            fcntl.ioctl(fd, KVM_SET_REGS, bytes(regs))
            return fd, mmap.mmap(fd, mmap_size, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE)

        def reason(r):
            code = struct.unpack_from('<I', r, 8)[0]
            return code, EXIT_NAMES.get(code, str(code))

        out = {}
        fd, r = vcpu(0, 0x1000)
        fcntl.ioctl(fd, KVM_RUN, 0)
        code, name = reason(r)
        if code != 2:
            raise RuntimeError(f'probe guest did not reach port I/O (exit {name})')
        best = None
        for _ in range(3):
            t = time.perf_counter_ns()
            for _ in range(io_iters):
                fcntl.ioctl(fd, KVM_RUN, 0)
            per = (time.perf_counter_ns()-t)/io_iters
            best = per if best is None else min(best, per)
        out['io_exit_ns'] = round(best)

        def until_halt(fd, r):
            t = time.perf_counter_ns()
            while True:
                try:
                    fcntl.ioctl(fd, KVM_RUN, 0)
                except InterruptedError:
                    continue
                code, name = reason(r)
                if code == 5:
                    return time.perf_counter_ns()-t
                if code != 10:
                    raise RuntimeError(f'unexpected probe exit {name}')

        fd, r = vcpu(1, 0x2000)
        out['cpuid_exit_ns'] = round(until_halt(fd, r)/cpuid_iters)
        fd, r = vcpu(2, 0x3000)
        out['guest_loop_ns'] = round(until_halt(fd, r)/loop_iters, 3)
        del ref
        return out
    finally:
        for fd in reversed(fds):
            os.close(fd)


# ---------------------------------------------------------------- benchmarks shared by host and guest

CPU_PY = r'''
import time
def steal():
    try:
        v = open('/proc/stat').readline().split()[1:]
        return int(v[7]) if len(v) > 7 else 0
    except Exception:
        return 0
best, st = None, 0
for _ in range(3):
    s0 = steal(); t = time.perf_counter(); s = 0
    for i in range(10000000):
        s += i
    d = time.perf_counter()-t; st += steal()-s0
    best = d if best is None else min(best, d)
f = time.clock_gettime_ns; m = time.CLOCK_MONOTONIC
t = time.perf_counter_ns()
for _ in range(1000000):
    f(m)
print(best, st, (time.perf_counter_ns()-t)/1e6)
'''

DISK_SH = r'''
set -u; export LC_ALL=C; cd "$1"
w() { dd if=/dev/zero of=diag.seq bs=1M count=512 oflag=direct conv=fsync 2>&1 || dd if=/dev/zero of=diag.seq bs=1M count=512 conv=fsync 2>&1; }
echo "seqw $(w | tail -1)"
echo "seqr $( (dd if=diag.seq of=/dev/null bs=1M iflag=direct 2>&1 || dd if=diag.seq of=/dev/null bs=1M 2>&1) | tail -1)"
echo "sync $(dd if=/dev/zero of=diag.sync bs=4k count=500 oflag=dsync 2>&1 | tail -1)"
rm -f diag.seq diag.sync
'''

SHM_SH = r'''
set -u; export LC_ALL=C; f=/dev/shm/vmsb-diag.$$
echo "cold $(dd if=/dev/zero of=$f bs=1M count=768 2>&1 | tail -1)"; rm -f $f
echo "warm $(dd if=/dev/zero of=$f bs=1M count=768 2>&1 | tail -1)"; rm -f $f
'''

SMALL_SH = r'''
set -u; export LC_ALL=C; d="$1/diag-small.$$"; n=2000; mkdir "$d"; cd "$d"
s=$(date +%s%N); for i in $(seq $n); do echo x > f$i; done; e=$(date +%s%N); echo "create $(( (e-s)/1000/n ))"
s=$(date +%s%N); stat -c %s f* >/dev/null; e=$(date +%s%N); echo "stat $(( (e-s)/1000/n ))"
s=$(date +%s%N); cat f* >/dev/null; e=$(date +%s%N); echo "read $(( (e-s)/1000/n ))"
cd ..; s=$(date +%s%N); rm -rf "$d"; e=$(date +%s%N); echo "delete $(( (e-s)/1000/n ))"
'''

NET_SH = r'''
set -u; export LC_ALL=C; url="$1"
echo "ns $(grep -E '^nameserver' /etc/resolv.conf | awk '{print $2}' | tr '\n' ' ')"
for h in archive.ubuntu.com security.ubuntu.com "vmsb-diag-$$-$(date +%s).example.com"; do
  s=$(date +%s%N); getent ahosts "$h" >/dev/null; rc=$?; e=$(date +%s%N)
  echo "dns $h $rc $(( (e-s)/1000000 ))"
done
curl -sS -o /dev/null --max-time 120 -r 0-33554431 -w 'dl %{http_code} %{time_namelookup} %{time_connect} %{time_appconnect} %{time_starttransfer} %{time_total} %{size_download}\n' "$url"
'''


def dd_parse(line):
    m = re.search(r'(\d+) bytes .*copied, ([\d.e+-]+) s', line)
    return (int(m.group(1)), float(m.group(2))) if m else None


def parse_disk(out):
    r = {}
    for line in out.splitlines():
        key, _, rest = line.partition(' ')
        v = dd_parse(rest)
        if not v:
            continue
        if key in ('seqw', 'seqr'):
            r['seq_write_mbps' if key == 'seqw' else 'seq_read_mbps'] = rnd(v[0]/1e6/v[1], 1)
        elif key == 'sync':
            r['dsync_4k_ms'] = rnd(v[1]*1000/500)
        elif key in ('cold', 'warm'):
            r[f'shm_{key}_mbps'] = rnd(v[0]/1e6/v[1], 1)
    return r


def parse_small(out):
    r = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            r[parts[0]+'_us'] = int(parts[1])
    return r


def parse_cpu(out):
    best, steal, clock = out.split()
    return {'cpu_loop_s': rnd(float(best)), 'steal_ticks': int(steal), 'clock_gettime_ns': rnd(float(clock), 1)}


def parse_net(out):
    r = {'dns_ms': {}}
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == 'ns':
            r['nameservers'] = parts[1:]
        elif parts[0] == 'dns' and len(parts) == 4:
            key = 'nxdomain' if parts[1].endswith('example.com') else parts[1]
            r['dns_ms'][key] = int(parts[3])
            if key != 'nxdomain' and parts[2] != '0':
                r.setdefault('dns_failures', []).append(parts[1])
        elif parts[0] == 'dl' and len(parts) == 8:
            code, dns, conn, tls, ttfb, total, size = parts[1:]
            r['download'] = {'http': code, 'dns_s': rnd(float(dns)), 'connect_s': rnd(float(conn)),
                             'tls_s': rnd(float(tls)), 'ttfb_s': rnd(float(ttfb)), 'total_s': rnd(float(total)),
                             'mbps': rnd(int(size)*8/1e6/float(total), 1) if float(total) else None}
    vals = [v for k, v in r['dns_ms'].items() if k != 'nxdomain']
    r['dns_max_ms'] = max(vals) if vals else None
    return r


def host_sh(script, *args, timeout=300, prefix=()):
    rc, out, err, secs = run([*prefix, 'bash', '-s', '--', *args], input=script, timeout=timeout)
    if rc not in (0,) and not out:
        raise RuntimeError(f'host script failed ({rc}): {err.strip()[:300]}')
    return out


def host_bench(workdir):
    b = {}
    rc, out, err, _ = run([sys.executable, '-c', CPU_PY], timeout=300)
    b.update(parse_cpu(out) if rc == 0 else {'cpu_error': err[:200]})
    b.update(parse_disk(host_sh(SHM_SH)))
    b['disk'] = parse_disk(host_sh(DISK_SH, workdir))
    b['small_files'] = parse_small(host_sh(SMALL_SH, workdir))
    return b


def network_host(url):
    return parse_net(host_sh(NET_SH, url, timeout=200))


def network_slirp(url):
    rc, out, err, secs = run(['rootlesskit', '--net=slirp4netns', '--disable-host-loopback', '--copy-up=/etc',
                              'bash', '-c', NET_SH, 'bash', url], timeout=240)
    if not out:
        raise RuntimeError(f'rootlesskit failed ({rc}): {err.strip()[:300]}')
    r = parse_net(out)
    r['namespace_total_s'] = rnd(secs)
    return r


# ---------------------------------------------------------------- build benchmark

PETCLINIC = 'https://github.com/spring-projects/spring-petclinic.git'

# Args: project dir, private cache dir, JAVA_HOME (may be empty), phase name, build command.
# Every case gets its own Gradle/Maven caches so each cold build downloads dependencies.
BUILD_SH = r'''
set -u; export LC_ALL=C
dir="$1"; cache="$2"; jh="$3"; phase="$4"; cmd="$5"
mkdir -p "$cache"; cd "$dir" || exit 1
if [ -n "$jh" ]; then export JAVA_HOME="$jh" PATH="$jh/bin:$PATH"; fi
export GRADLE_USER_HOME="$cache/gradle" MAVEN_USER_HOME="$cache/m2home"
export MAVEN_OPTS="-Dmaven.repo.local=$cache/m2"
s=$(date +%s%N); bash -c "$cmd" > "$cache/$phase.log" 2>&1; rc=$?; e=$(date +%s%N)
echo "result $phase $rc $(( (e-s)/1000000 ))"
if [ $rc -ne 0 ]; then tail -25 "$cache/$phase.log" | sed 's/^/log /'; fi
'''


def build_commands(src, a):
    """Return (build, clean, tool) for the project; tool 'maven-system' needs mvn installed."""
    if a.build_cmd:
        return a.build_cmd, a.clean_cmd or '', 'custom'
    has_maven = (src/'mvnw').exists() or (src/'pom.xml').exists()
    # With both present, Maven wins: Gradle builds often pin a toolchain JDK that may not be installed.
    if (src/'gradlew').exists() and (a.build_tool == 'gradle' or (a.build_tool is None and not has_maven)):
        g = './gradlew --no-daemon --console=plain -q'
        return f'{g} {"build" if a.build_tests else "assemble"}', f'{g} clean', 'gradle'
    if has_maven and a.build_tool in (None, 'maven'):
        m = './mvnw' if (src/'mvnw').exists() else 'mvn'
        goals = 'package' if a.build_tests else '-DskipTests package'
        return f'{m} -B -q {goals}', f'{m} -B -q clean', 'maven' if m == './mvnw' else 'maven-system'
    raise RuntimeError('cannot detect a Gradle wrapper or Maven project; pass --build-cmd (and --clean-cmd)')


def prepare_project(spec, dest):
    """Clone a URL (shallow) or a local git repo (committed HEAD); copy a plain directory without outputs."""
    local = Path(spec).expanduser()
    if local.is_dir() and not (local/'.git').exists():
        shutil.copytree(local, dest, symlinks=True, ignore=shutil.ignore_patterns('build', 'target', '.gradle'))
        return
    cmd = (['git', 'clone', '-q', '--no-hardlinks', str(local.resolve()), str(dest)] if local.is_dir()
           else ['git', 'clone', '-q', '--depth', '1', spec, str(dest)])
    rc, _, err, _ = run(cmd, timeout=1800)
    if rc:
        raise RuntimeError(f'git clone failed: {err.strip()[:300]}')


def java_version(java):
    rc, out, err, _ = run([java, '-version'], timeout=30)
    return (err or out).strip().splitlines()[0] if rc == 0 else None


def run_phases(runner, d, cache, jh, build, clean, timeout):
    """cold: first build incl. wrapper/dependency downloads; warm: rebuild after clean with warm caches;
    noop: repeat build with everything up to date (dominated by file stats and hashing)."""
    out = {}
    for phase, cmd in (('cold', build), ('clean', clean), ('warm', build), ('noop', build)):
        if not cmd:
            continue
        log(f'  {phase} ...')
        text = runner(BUILD_SH, d, cache, jh, phase, cmd, timeout=timeout)
        m = re.search(r'^result \S+ (\d+) (\d+)$', text, re.M)
        if not m:
            out['error'] = f'{phase}: no result ({text.strip()[-200:]})'
            break
        out[f'{phase}_s'] = rnd(int(m.group(2))/1000, 2)
        if m.group(1) != '0':
            out['error'] = f'{phase} failed with exit {m.group(1)}'
            out['log_tail'] = [l[4:] for l in text.splitlines() if l.startswith('log ')]
            break
    return out


def host_build(project, workdir, spec):
    d = workdir/'build-host'
    shutil.copytree(project, d/'src', symlinks=True)
    n, cpus = os.cpu_count() or 1, spec['cpus']
    # Give the host the same CPU count as the guest so the ratio isolates virtualization cost.
    prefix = ['taskset', '-c', f'0-{cpus-1}'] if cpus < n and shutil.which('taskset') else []
    res = {'cpus': cpus if prefix else n, 'pinned': bool(prefix)}
    java = str(Path(spec['host_java_home'])/'bin'/'java') if spec['host_java_home'] else shutil.which('java')
    if not java or not os.access(java, os.X_OK):
        raise RuntimeError(f'no JDK on the host; install {spec["jdk_package"]} or pass --host-java-home')

    def runner(script, *args, timeout):
        return host_sh(script, *args, timeout=timeout, prefix=prefix)
    res.update(run_phases(runner, str(d/'src'), str(d/'cache'), spec['host_java_home'],
                          spec['build_cmd'], spec['clean_cmd'], spec['timeout']))
    shutil.rmtree(d, ignore_errors=True)
    return res


# ---------------------------------------------------------------- VM run

class SerialWatch(threading.Thread):
    MARKERS = {'kernel': 'Linux version', 'cloud_init': 'Cloud-init v.', 'login': ' login:'}

    def __init__(self, path, t0):
        super().__init__(daemon=True)
        self.path, self.t0, self.seen, self.done = path, t0, {}, threading.Event()

    def run(self):
        while not self.done.is_set():
            try:
                data = self.path.read_text(errors='replace')
            except OSError:
                data = ''
            now = round(time.monotonic()-self.t0, 3)
            if data and 'first_output' not in self.seen:
                self.seen['first_output'] = now
            for k, s in self.MARKERS.items():
                if k not in self.seen and s in data:
                    self.seen[k] = now
            time.sleep(0.05)


def find_vmm(vmdir):
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            args = (proc/'cmdline').read_bytes().split(b'\0')
        except OSError:
            continue
        if args and args[0].endswith(b'cloud-hypervisor') and any(str(vmdir).encode() in a for a in args):
            return int(proc.name)
    return None


def proc_cpu_ticks(pid):
    fields = (read(f'/proc/{pid}/stat') or '').rpartition(')')[2].split()
    return int(fields[11])+int(fields[12]) if len(fields) > 12 else None


def cgroup_usage_usec(unit):
    rc, cg, _, _ = run(['systemctl', '--user', 'show', unit, '-p', 'ControlGroup', '--value'], timeout=10)
    text = read(f'/sys/fs/cgroup{cg.strip()}/cpu.stat') if cg.strip() else None
    m = re.search(r'^usage_usec (\d+)', text or '', re.M)
    return int(m.group(1)) if m else None


class VMRun:
    def __init__(self, args):
        self.args = args
        base = REAL_DATA/'diagnose'
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.home = Path(tempfile.mkdtemp(prefix='run-', dir=base))
        for d in ('images', 'vms', 'runtime'):
            (self.home/d).mkdir(mode=0o700)
        self.env = dict(os.environ, VMSB_HOME=str(self.home))
        for key, name in (('VMSB_CH', 'cloud-hypervisor'), ('VMSB_FIRMWARE', 'CLOUDHV.fd'),
                          ('VMSB_VIRTIOFSD', 'virtiofsd')):
            if key not in os.environ and (REAL_DATA/'runtime'/name).exists():
                self.env[key] = str(REAL_DATA/'runtime'/name)
        token = hashlib.sha256(str(self.home.resolve()).encode()).hexdigest()[:10]
        self.unit = f'vmsb-{token}-{VM}.service'
        self.vmdir = self.home/'vms'/VM
        self.workspace = None
        self.started = False
        self.build_spec = None

    def vmsb(self, *a, timeout=300):
        rc, out, err, secs = run([sys.executable, VMSB, *a], env=self.env, timeout=timeout)
        if rc:
            raise RuntimeError(f'vmsb {" ".join(map(str, a))} failed: {(err or out).strip()[:400]}')
        return out, secs

    def ssh_cmd(self, command):
        return ['ssh', '-F', str(self.vmdir/'ssh.config'), '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=3',
                VM, command]

    def ssh(self, command, input=None, timeout=300):
        return run(self.ssh_cmd(command), input=input, timeout=timeout)

    def gsh(self, script, *args, timeout=300):
        quoted = ' '.join("'"+a.replace("'", "'\\''")+"'" for a in args)
        rc, out, err, _ = self.ssh('bash -s -- '+quoted, input=script, timeout=timeout)
        if rc and not out:
            raise RuntimeError(f'guest script failed ({rc}): {err.strip()[:300]}')
        return out

    def active(self):
        rc, out, _, _ = run(['systemctl', '--user', 'show', self.unit, '-p', 'ActiveState', '--value'], timeout=10)
        return out.strip() in ('active', 'activating', 'deactivating', 'reloading')

    def execute(self):
        a, res = self.args, {'cpus': self.args.cpus, 'memory': self.args.memory}
        manifest = REAL_DATA/'images'/f'{a.image}.json'
        if not manifest.exists():
            raise RuntimeError(f'image {a.image} not found in {REAL_DATA}; run vmsb image fetch first or pass --image')
        img = json.loads(manifest.read_text())
        (self.home/'images'/f'{a.image}.json').write_text(json.dumps(img))
        res['image'] = {'name': a.image, 'path': img['path'], **mount_fstype(img['path'])}
        create = ['create', VM, '--image', a.image, '--cpus', str(a.cpus), '--memory', a.memory]
        if a.disk_size:
            create += ['--disk-size', a.disk_size]
        if not a.no_workspace:
            self.workspace = self.home/'workspace'
            self.workspace.mkdir(mode=0o700)
            create += ['--workspace', str(self.workspace)]
            if a.workspace_cache:
                create += ['--workspace-cache', a.workspace_cache]
            res['workspace_cache'] = a.workspace_cache or 'never'
        _, res['create_s'] = self.vmsb(*create)
        res['create_s'] = rnd(res['create_s'])

        log('booting VM (timeline is measured from here) ...')
        t0 = time.monotonic()
        watch = SerialWatch(self.vmdir/'serial.log', t0)
        watch.start()
        self.started = True
        self.vmsb('start', VM, '--no-wait')
        tl = {'start_cmd_return_s': rnd(time.monotonic()-t0)}
        pid = None
        deadline = t0+a.timeout
        while True:
            if pid is None:
                pid = find_vmm(self.vmdir)
                if pid:
                    tl['vmm_process_s'] = rnd(time.monotonic()-t0)
            if not self.active():
                raise RuntimeError('VM service exited during boot; see vmm.log/serial.log under '+str(self.vmdir))
            if time.monotonic() > deadline:
                raise RuntimeError(f'no SSH after {a.timeout}s; serial markers: {watch.seen}')
            rc, _, _, _ = self.ssh('true', timeout=6)
            if rc == 0:
                break
            time.sleep(0.3)
        tl['ssh_first_s'] = rnd(time.monotonic()-t0)
        b = time.monotonic()
        rc, out, _, _ = self.ssh('cat /proc/uptime', timeout=10)
        e = time.monotonic()
        if rc == 0:
            uptime = float(out.split()[0])
            # Guest uptime starts at kernel entry; everything before it is helpers+VMM+firmware+bootloader.
            tl['pre_kernel_s'] = rnd((b+e)/2-t0-uptime)
            tl['pre_kernel_uncertainty_s'] = rnd((e-b)/2)
        while time.monotonic() < deadline:
            rc, out, _, _ = self.ssh('cloud-init status --format json', timeout=10)
            try:
                status = json.loads(out).get('status')
            except ValueError:
                status = None
            if status == 'done':
                break
            if status in ('error', 'disabled', 'degraded done'):
                tl['cloud_init_status'] = status
                break
            time.sleep(0.3)
        tl['ready_s'] = rnd(time.monotonic()-t0)
        watch.done.set()
        tl['serial'] = watch.seen
        if pid and 'vmm_process_s' in tl and 'pre_kernel_s' in tl:
            tl['firmware_bootloader_s'] = rnd(tl['pre_kernel_s']-tl['vmm_process_s'])
        res['timeline'] = tl

        res['ssh_rtt_ms'] = rnd(statistics.median(
            [self.ssh('true', timeout=10)[3]*1000 for _ in range(5)]), 1)
        res['guest'] = self.guest_facts()
        if pid:
            log('sampling idle VM host CPU for 10s ...')
            time.sleep(3)
            hz = os.sysconf('SC_CLK_TCK')
            t1, c1, u1 = time.monotonic(), proc_cpu_ticks(pid), cgroup_usage_usec(self.unit)
            time.sleep(10)
            t2, c2, u2 = time.monotonic(), proc_cpu_ticks(pid), cgroup_usage_usec(self.unit)
            if c1 is not None and c2 is not None:
                res['idle_vmm_cpu_pct'] = rnd((c2-c1)/hz/(t2-t1)*100, 1)
            if u1 is not None and u2 is not None:
                res['idle_service_cpu_pct'] = rnd((u2-u1)/1e6/(t2-t1)*100, 1)

        if self.build_spec:
            res['build'] = self.build_bench()
        if a.build_only:
            res['stop_s'] = rnd(self.vmsb('stop', VM, timeout=120)[1])
            self.started = False
            return res
        log('guest benchmarks ...')
        g = {}
        rc, out, err, _ = self.ssh('python3 -', input=CPU_PY, timeout=300)
        g.update(parse_cpu(out) if rc == 0 else {'cpu_error': err[:200]})
        g.update(parse_disk(self.gsh(SHM_SH)))
        g['disk'] = parse_disk(self.gsh(DISK_SH, '/var/tmp'))
        g['small_files_ext4'] = parse_small(self.gsh(SMALL_SH, '/var/tmp'))
        if self.workspace:
            rc, out, _, _ = self.ssh('findmnt -no FSTYPE /workspace', timeout=10)
            if out.strip() == 'virtiofs':
                g['small_files_virtiofs'] = parse_small(self.gsh(SMALL_SH, '/workspace'))
                g['virtiofs_disk'] = parse_disk(self.gsh(DISK_SH, '/workspace'))
            else:
                g['virtiofs_error'] = 'workspace not mounted as virtiofs'
        res['bench'] = g
        if not a.skip_network:
            log('guest network ...')
            try:
                res['network'] = parse_net(self.gsh(NET_SH, a.url, timeout=200))
            except Exception as exc:
                res['network'] = {'error': str(exc)}
        res['stop_s'] = rnd(self.vmsb('stop', VM, timeout=120)[1])
        self.started = False
        return res

    def push_tree(self, src, dest):
        t = time.monotonic()
        q = shlex.quote(dest)
        tar = subprocess.Popen(['tar', '-C', str(src), '-cf', '-', '.'], stdout=subprocess.PIPE)
        p = subprocess.run(self.ssh_cmd(f'rm -rf {q} && mkdir -p {q} && tar -C {q} -xf -'),
                           stdin=tar.stdout, capture_output=True, timeout=1800)
        tar.stdout.close()
        tar.wait()
        if p.returncode or tar.returncode:
            raise RuntimeError(f'copy into guest failed: {p.stderr.decode(errors="replace")[-300:]}')
        return time.monotonic()-t

    def build_bench(self):
        spec, a, out = self.build_spec, self.args, {}
        jh = spec['guest_java_home']
        log('guest build setup: installing the JDK if missing (not part of build timings) ...')
        need = [spec['jdk_package']] + (['maven'] if spec['tool'] == 'maven-system' else [])
        check = f'[ -x {jh}/bin/javac ]' if jh else 'command -v javac >/dev/null'
        if spec['tool'] == 'maven-system':
            check += ' && command -v mvn >/dev/null'
        setup = f'''set -e; export DEBIAN_FRONTEND=noninteractive
if ! {{ {check}; }}; then
  sudo -n apt-get update -qq
  sudo -n -E apt-get install -y -qq --no-install-recommends {' '.join(map(shlex.quote, need))} >/dev/null
fi
echo "java $({jh + '/bin/' if jh else ''}java -version 2>&1 | head -1)"
echo "home $HOME"
'''
        rc, o, e, secs = self.ssh('bash -s', input=setup, timeout=1800)
        if rc:
            return {'error': f'guest JDK setup failed: {(e or o).strip()[-300:]}'}
        out['setup_s'] = rnd(secs, 1)
        fields = dict(l.split(' ', 1) for l in o.strip().splitlines() if ' ' in l)
        out['java'], home = fields.get('java'), fields.get('home', '/tmp')
        if 'ext4' in spec['cases']:
            log('guest build: sources on the guest ext4 disk ...')
            c = {}
            try:
                c['copy_s'] = rnd(self.push_tree(spec['project'], f'{home}/bench-ext4/src'), 2)
                c.update(run_phases(self.gsh, f'{home}/bench-ext4/src', f'{home}/bench-ext4/cache', jh,
                                    spec['build_cmd'], spec['clean_cmd'], spec['timeout']))
            except Exception as exc:
                c['error'] = f'{type(exc).__name__}: {exc}'
            out['ext4'] = c
        if 'virtiofs' in spec['cases']:
            log('guest build: sources on the /workspace virtio-fs share (caches on guest disk) ...')
            c = {}
            try:
                if not self.workspace:
                    raise RuntimeError('no workspace (--no-workspace)')
                t = time.monotonic()
                shutil.copytree(spec['project'], self.workspace/'src', symlinks=True)
                c['copy_s'] = rnd(time.monotonic()-t, 2)
                c.update(run_phases(self.gsh, '/workspace/src', f'{home}/bench-virtiofs/cache', jh,
                                    spec['build_cmd'], spec['clean_cmd'], spec['timeout']))
            except Exception as exc:
                c['error'] = f'{type(exc).__name__}: {exc}'
            out['virtiofs'] = c
        return out

    def guest_facts(self):
        f = {}
        script = r'''
export LC_ALL=C
echo "@kernel $(uname -r)"; echo "@nproc $(nproc)"
echo "@clocksource $(cat /sys/devices/system/clocksource/clocksource0/current_clocksource)"
echo "@hypervisor $(lscpu | sed -n 's/^Hypervisor vendor:[[:space:]]*//p')"
for i in 1 2 3 4 5 6 7 8 9 10; do o=$(systemd-analyze 2>&1) && break; sleep 2; done
echo "@analyze $(echo "$o" | head -1)"
echo "@blame"; systemd-analyze blame 2>/dev/null | head -12
echo "@cloudinit"; sudo -n cloud-init analyze blame 2>/dev/null | grep -E '^ +[0-9]' | head -10
echo "@dmesg"; sudo -n dmesg | grep -iE 'clocksource|tsc|kvm-clock|hypervisor|unstable' | head -20
'''
        out = self.gsh(script, timeout=120)
        block = None
        for line in out.splitlines():
            if line.startswith('@'):
                key, _, val = line[1:].partition(' ')
                if key in ('blame', 'cloudinit', 'dmesg'):
                    block = key
                    f[key] = []
                else:
                    f[key] = val.strip()
                    block = None
            elif block:
                f[block].append(line.strip())
        m = re.search(r'Startup finished in (.*?) = ', f.get('analyze', ''))
        if m:
            for part in m.group(1).split(' + '):
                mm = re.match(r'([\dmin. ]+?s|\d+ms) \((\w+)\)', part.strip())
                if mm:
                    f[f'boot_{mm.group(2)}_s'] = rnd(duration(mm.group(1)))
        return f

    def cleanup(self):
        if self.started or self.active():
            log('stopping diagnostic VM ...')
            rc = run([sys.executable, VMSB, 'stop', VM], env=self.env, timeout=90)[0]
            if rc and self.active():
                run([sys.executable, VMSB, 'stop', VM, '--force'], env=self.env, timeout=60)
        if self.args.keep:
            log(f'kept diagnostic VM: VMSB_HOME={self.home} vmsb start {VM}')
            return
        if self.active():
            log(f'VM still active; not deleting {self.home}')
            return
        shutil.rmtree(self.home, ignore_errors=True)


def duration(text):
    """Parse systemd-analyze durations such as '1min 2.345s', '850ms', '4.1s'."""
    total = 0.0
    for num, unit in re.findall(r'([\d.]+)\s*(min|ms|s)', text):
        total += float(num)*{'min': 60, 's': 1, 'ms': 0.001}[unit]
    return total


# ---------------------------------------------------------------- report

HEADLINE = [
    ('kvm_probe.io_exit_ns', 'KVM exit to userspace VMM (virtio kick path)', 'ns'),
    ('kvm_probe.cpuid_exit_ns', 'KVM in-kernel exit (cpuid)', 'ns'),
    ('kvm_probe.guest_loop_ns', 'Guest ALU loop iteration (no exits)', 'ns'),
    ('host_bench.cpu_loop_s', 'Host Python CPU loop', 's'),
    ('vm.bench.cpu_loop_s', 'Guest Python CPU loop', 's'),
    ('host_bench.clock_gettime_ns', 'Host clock_gettime (incl. Python)', 'ns'),
    ('vm.bench.clock_gettime_ns', 'Guest clock_gettime (incl. Python)', 'ns'),
    ('vm.timeline.vmm_process_s', 'Boot: helpers until VMM starts', 's'),
    ('vm.timeline.firmware_bootloader_s', 'Boot: UEFI firmware + GRUB', 's'),
    ('vm.guest.boot_kernel_s', 'Boot: guest kernel', 's'),
    ('vm.guest.boot_initrd_s', 'Boot: guest initrd', 's'),
    ('vm.guest.boot_userspace_s', 'Boot: guest userspace', 's'),
    ('vm.timeline.ssh_first_s', 'Boot: first SSH', 's'),
    ('vm.timeline.ready_s', 'Boot: cloud-init done (vmsb ready)', 's'),
    ('vm.stop_s', 'Graceful stop', 's'),
    ('vm.idle_vmm_cpu_pct', 'Idle VM host CPU (VMM)', '%'),
    ('vm.idle_service_cpu_pct', 'Idle VM host CPU (VMM+helpers)', '%'),
    ('vm.ssh_rtt_ms', 'SSH command round trip', 'ms'),
    ('host_bench.shm_cold_mbps', 'Host memory first touch', 'MB/s'),
    ('vm.bench.shm_cold_mbps', 'Guest memory first touch (host faults)', 'MB/s'),
    ('vm.bench.shm_warm_mbps', 'Guest memory warm', 'MB/s'),
    ('host_bench.disk.seq_write_mbps', 'Host disk seq write (data dir)', 'MB/s'),
    ('vm.bench.disk.seq_write_mbps', 'Guest disk seq write (qcow2)', 'MB/s'),
    ('host_bench.disk.seq_read_mbps', 'Host disk seq read', 'MB/s'),
    ('vm.bench.disk.seq_read_mbps', 'Guest disk seq read', 'MB/s'),
    ('host_bench.disk.dsync_4k_ms', 'Host 4k sync write latency', 'ms'),
    ('vm.bench.disk.dsync_4k_ms', 'Guest 4k sync write latency', 'ms'),
    ('host_bench.small_files.create_us', 'Host small file create', 'us'),
    ('vm.bench.small_files_ext4.create_us', 'Guest ext4 small file create', 'us'),
    ('vm.bench.small_files_virtiofs.create_us', 'Guest virtio-fs small file create', 'us'),
    ('vm.bench.small_files_virtiofs.stat_us', 'Guest virtio-fs stat', 'us'),
    ('vm.bench.virtiofs_disk.seq_write_mbps', 'Guest virtio-fs seq write', 'MB/s'),
    ('network.host.dns_max_ms', 'DNS: host', 'ms'),
    ('network.slirp.dns_max_ms', 'DNS: slirp4netns namespace', 'ms'),
    ('vm.network.dns_max_ms', 'DNS: guest', 'ms'),
    ('network.host.download.mbps', 'Download: host', 'Mbit/s'),
    ('network.slirp.download.mbps', 'Download: slirp4netns namespace', 'Mbit/s'),
    ('vm.network.download.mbps', 'Download: guest', 'Mbit/s'),
    ('vm.build.setup_s', 'Build: guest JDK install (apt via slirp)', 's'),
    ('build.host.cold_s', 'Build: host cold (incl. downloads)', 's'),
    ('vm.build.ext4.cold_s', 'Build: guest ext4 cold', 's'),
    ('vm.build.virtiofs.cold_s', 'Build: guest virtio-fs cold', 's'),
    ('build.host.warm_s', 'Build: host clean rebuild', 's'),
    ('vm.build.ext4.warm_s', 'Build: guest ext4 clean rebuild', 's'),
    ('vm.build.virtiofs.warm_s', 'Build: guest virtio-fs clean rebuild', 's'),
    ('build.host.noop_s', 'Build: host up-to-date build', 's'),
    ('vm.build.ext4.noop_s', 'Build: guest ext4 up-to-date build', 's'),
    ('vm.build.virtiofs.noop_s', 'Build: guest virtio-fs up-to-date build', 's'),
]

BUILD_CASES = (('host', 'build.host'), ('guest ext4', 'vm.build.ext4'), ('guest virtio-fs', 'vm.build.virtiofs'))


def fmt(v):
    if v is None:
        return '-'
    if isinstance(v, float):
        return f'{v:.3f}' if abs(v) < 10 else f'{v:.1f}'
    return str(v)


def findings(r, base=None):
    out = []

    def add(sev, msg):
        out.append((sev, msg))

    h = r.get('host', {})
    if h.get('wsl'):
        add('info', 'WSL detected: vmsb VMs are nested inside Hyper-V; every VM exit pays a Hyper-V round trip.')
    if not h.get('kvm_dev'):
        add('critical', '/dev/kvm is not usable; nested virtualization is not exposed to this WSL instance.')
    p = h.get('kvm_params', {})
    for key in ('kvm_intel.ept', 'kvm_intel.unrestricted_guest', 'kvm_amd.npt'):
        if p.get(key) in ('N', '0'):
            add('critical', f'{key}={p[key]}: without hardware nested paging every guest page-table change exits.')
    if p.get('kvm_intel.enable_apicv') in ('N', '0') or p.get('kvm_amd.avic') in ('N', '0'):
        add('note', 'APIC virtualization is off (CPU lacks it, or KVM is nested); guest interrupts and timers cost extra exits.')
    if h.get('wsl') and 'GenuineIntel' in (read('/proc/cpuinfo') or '') and h.get('evmcs') is False:
        add('warn', 'Kernel log does not mention Hyper-V "Enlightened VMCS"; nested KVM on Intel is much slower without it.')
    io, cpuid = get(r, 'kvm_probe.io_exit_ns'), get(r, 'kvm_probe.cpuid_exit_ns')
    # Reference: native i7-6700K, kernel 7.0 with IBRS + vmscape IBPB: cpuid ~1.2 us, userspace exit ~9 us.
    # Modern unmitigated bare metal: ~0.1-0.4 us and ~2-4 us. Nested under Hyper-V: several times more.
    if cpuid:
        if cpuid > 5000:
            add('critical', f'In-kernel VM exit costs {cpuid} ns (bare metal: 0.1-1.2 us): the nested-virtualization tax dominates; I/O, timers and interrupts are all slow.')
        elif cpuid > 2500:
            add('warn', f'In-kernel VM exit costs {cpuid} ns (bare metal: 0.1-1.2 us): virtualization overhead is significant.')
    if io and io > 25000:
        add('warn', f'Exit to userspace VMM costs {io} ns (bare metal: 2-9 us); virtio-blk/net/fs notifications are expensive.')
    mit = h.get('mitigations', {})
    if 'IBPB before exit to userspace' in mit.get('vmscape', ''):
        add('note', 'vmscape mitigation issues IBPB on every exit to the userspace VMM; this alone costs several us per virtio notification.')
    if 'IBRS' in mit.get('spectre_v2', '') and 'eIBRS' not in mit.get('spectre_v2', '').replace('PBRSB-eIBRS', ''):
        add('note', 'Legacy IBRS mitigation (pre-eIBRS CPU) makes every kernel and VM entry/exit expensive.')
    loop = get(r, 'kvm_probe.guest_loop_ns')
    if loop and loop > 1.5:
        add('warn', f'Guest ALU loop is {loop} ns/iteration (about 0.3 on a 4 GHz core): vCPU is preempted or throttled.')
    dd = h.get('data_dir', {})
    if dd.get('fstype') in ('9p', 'v9fs', 'drvfs', 'fuseblk', 'virtiofs') or str(dd.get('resolved', '')).startswith('/mnt/'):
        add('critical', f'vmsb data ({dd.get("resolved")}) is on {dd.get("fstype")} (Windows filesystem): VM disk I/O crosses the 9p bridge. Move VMSB_HOME under /home.')
    img = get(r, 'vm.image', {})
    if img.get('fstype') in ('9p', 'v9fs', 'drvfs', 'fuseblk'):
        add('critical', f'Golden image {img.get("path")} lives on {img.get("fstype")}.')
    rc = h.get('resolv_conf', {})
    slirp_dns_failed = bool(get(r, 'network.slirp.dns_failures')) or bool(get(r, 'vm.network.dns_failures'))
    if rc.get('loopback_only') and slirp_dns_failed:
        add('critical', f'Host resolv.conf only lists {rc["nameservers"]} and slirp/guest DNS fails: point WSL at a reachable resolver (e.g. dnsTunneling or generateResolvConf in wsl.conf).')
    for where in ('network.slirp', 'vm.network'):
        n = get(r, where, {})
        if n.get('dns_failures'):
            add('critical', f'{where}: DNS lookups failed for {n["dns_failures"]}.')
        if n.get('dns_max_ms') and n['dns_max_ms'] > 1000:
            add('warn', f'{where}: DNS lookup took {n["dns_max_ms"]} ms (timeouts/retries); apt, cloud-init and docker pull will stall.')
    hd, sd, gd = (get(r, f'{w}.download.mbps') for w in ('network.host', 'network.slirp', 'vm.network'))
    if hd and sd and sd < hd*0.5:
        add('warn', f'slirp4netns cuts download throughput to {sd} of {hd} Mbit/s (user-space TCP/IP stack).')
    if sd and gd and gd < sd*0.5:
        add('warn', f'Guest download {gd} Mbit/s vs {sd} in the slirp namespace: virtio-net exits are expensive.')
    mem = h.get('memory', {})
    if mem.get('MemAvailable_mib') is not None and mem['MemAvailable_mib'] < 3072:
        add('warn', f'Only {mem["MemAvailable_mib"]} MiB available to WSL/Linux; a 2 GiB guest will push the host into reclaim.')
    if mem.get('SwapTotal_mib') and mem['SwapTotal_mib']-mem.get('SwapFree_mib', 0) > 512:
        add('warn', 'Host is swapping; guest RAM may be paged out to swap inside the WSL VHDX.')
    ps = h.get('pressure', {})
    for k in ('memory_some_avg10', 'io_some_avg10', 'cpu_some_avg10'):
        if ps.get(k, 0) > 10:
            add('warn', f'Pressure stall {k}={ps[k]}%: the host is contended before vmsb even starts.')
    cpus = h.get('cpus_online') or 0
    want = get(r, 'vm.cpus') or 2
    if cpus and cpus < want+2:
        add('warn', f'Only {cpus} CPUs visible; a {want}-vCPU guest plus helpers and Windows will contend. Raise processors= in .wslconfig.')
    if h.get('other_vmms_running'):
        add('note', f'Other VMMs running: {h["other_vmms_running"]}.')
    tl = get(r, 'vm.timeline', {})
    if tl.get('firmware_bootloader_s') and tl['firmware_bootloader_s'] > 4:
        add('warn', f'UEFI firmware + GRUB take {tl["firmware_bootloader_s"]} s (MMIO-heavy under nesting); direct kernel boot would skip it.')
    if tl.get('vmm_process_s') and tl['vmm_process_s'] > 3:
        add('warn', f'{tl["vmm_process_s"]} s pass before the VMM starts (rootlesskit/slirp4netns/virtiofsd setup).')
    if tl.get('cloud_init_status'):
        add('critical', f'cloud-init finished with status {tl["cloud_init_status"]}.')
    g = get(r, 'vm.guest', {})
    if g.get('clocksource') and g['clocksource'] not in ('kvm-clock', 'tsc'):
        add('warn', f'Guest clocksource is {g["clocksource"]}; timekeeping will be slow.')
    idle = get(r, 'vm.idle_vmm_cpu_pct')
    if idle is not None and idle > 5:
        add('warn', f'An idle guest burns {idle}% host CPU (timer/interrupt exits).')
    hc, gc = get(r, 'host_bench.cpu_loop_s'), get(r, 'vm.bench.cpu_loop_s')
    if hc and gc and gc > hc*1.3:
        add('warn', f'Guest CPU loop is {gc/hc:.1f}x slower than host: vCPU contention or steal.')
    for path, label in (('host_bench.disk.dsync_4k_ms', 'Host'), ('vm.bench.disk.dsync_4k_ms', 'Guest')):
        v = get(r, path)
        if v and v > 5:
            add('warn', f'{label} 4k sync write takes {v} ms: fsync-heavy work (apt, dpkg, Docker) will crawl.')
    ve, vf = get(r, 'vm.bench.small_files_ext4.stat_us'), get(r, 'vm.bench.small_files_virtiofs.stat_us')
    if ve and vf and vf > max(ve, 1)*10:
        mode = get(r, 'vm.workspace_cache', 'never')
        add('warn', f'virtio-fs stat is {vf} us vs {ve} us on guest ext4 (workspace cache {mode}'
                    + ('; every lookup is a host round trip, try --workspace-cache auto' if mode == 'never' else '') + ').')
    for label, path in BUILD_CASES:
        if get(r, path+'.error'):
            add('critical', f'Build ({label}) failed: {get(r, path+".error")}; see log_tail in the JSON report.')
    if get(r, 'vm.build.error'):
        add('critical', f'Guest build setup failed: {get(r, "vm.build.error")}')
    hw, ew, vw = (get(r, p+'.warm_s') for _, p in BUILD_CASES)
    if hw and ew:
        ratio = ew/hw
        add('warn' if ratio > 1.5 else 'info',
            f'Clean rebuild on the guest disk takes {ratio:.2f}x the host time ({ew} s vs {hw} s, '
            f'{get(r, "build.cpus")} CPUs each): this is the VM cost for CPU-bound build work.')
    if ew and vw and vw > ew*1.3:
        add('warn', f'Building from /workspace (virtio-fs) is {vw/ew:.1f}x slower than from the guest disk; '
                    'keep sources and build output on the guest disk and sync results out.')
    en, vn = get(r, 'vm.build.ext4.noop_s'), get(r, 'vm.build.virtiofs.noop_s')
    if en and vn and vn > en*2:
        add('warn', f'Up-to-date checks on virtio-fs take {vn/en:.1f}x longer than on the guest disk (stat round trips).')
    hc, ec = get(r, 'build.host.cold_s'), get(r, 'vm.build.ext4.cold_s')
    if hc and hw and ec and ew and (ec-ew) > 2*max(hc-hw, 1) and ec-ew > 15:
        add('warn', f'Dependency download costs {ec-ew:.0f} s in the guest vs {hc-hw:.0f} s on the host (slirp4netns); '
                    'run one build in the builder VM before sealing so clones start with warm caches.')
    hj, gj = get(r, 'build.host_java'), get(r, 'vm.build.java')
    if hj and gj and re.search(r'"(\d+)', hj) and re.search(r'"(\d+)', gj) \
            and re.search(r'"(\d+)', hj).group(1) != re.search(r'"(\d+)', gj).group(1):
        add('note', f'Host and guest JDKs differ ({hj} vs {gj}); build ratios include that difference.')
    blame = g.get('blame') or []
    if blame:
        add('note', 'Slowest guest units: '+'; '.join(blame[:4]))
    if base:
        for path, label, unit in HEADLINE:
            v, b = get(r, path), get(base, path)
            if not isinstance(v, (int, float)) or not isinstance(b, (int, float)) or not b or not v:
                continue
            ratio = v/b if unit not in ('MB/s', 'Mbit/s') else b/v
            if ratio > 3:
                add('compare', f'{label}: {ratio:.1f}x worse than baseline ({fmt(v)} vs {fmt(b)} {unit}).')
    return out


def build_table(r):
    b = r.get('build')
    if not isinstance(b, dict) or 'build_cmd' not in b:
        return []
    lines = ['', f'Build benchmark: {b.get("project")}  ({b.get("tool")}, {b.get("cpus")} CPUs; host '
             f'{"pinned with taskset" if get(r, "build.host.pinned") else "unpinned"})',
             f'  command: {b.get("build_cmd")}', '']
    cases = [(label, path) for label, path in BUILD_CASES if isinstance(get(r, path), dict)]
    lines.append(f'  {"phase":8}' + ''.join(f'{label:>24}' for label, _ in cases))
    host = get(r, 'build.host', {})
    for phase in ('cold', 'warm', 'noop'):
        row = f'  {phase:8}'
        for label, path in cases:
            v, h = get(r, f'{path}.{phase}_s'), host.get(f'{phase}_s')
            cell = '-' if v is None else f'{v:.1f} s'
            if v is not None and h and path != 'build.host':
                cell += f' ({v/h:.2f}x)'
            row += f'{cell:>24}'
        lines.append(row)
    lines.append('  cold = first build incl. downloads; warm = rebuild after clean; noop = nothing to do')
    return lines


def report(r, base=None):
    lines = ['', f'vmsb diagnose: {get(r, "host.hostname")}  kernel {get(r, "host.kernel")}  '
             f'{"WSL" if get(r, "host.wsl") else "native"}  {get(r, "host.cpu_model")}']
    if base:
        lines.append(f'baseline:      {get(base, "host.hostname")}  kernel {get(base, "host.kernel")}  '
                     f'{"WSL" if get(base, "host.wsl") else "native"}')
    lines.append('')
    head = f'{"metric":48} {"value":>10} {"unit":7}' + (f' {"baseline":>10} {"x worse":>8}' if base else '')
    lines += [head, '-'*len(head)]
    for path, label, unit in HEADLINE:
        v = get(r, path)
        if v is None and (not base or get(base, path) is None):
            continue
        row = f'{label:48} {fmt(v):>10} {unit:7}'
        if base:
            b = get(base, path)
            ratio = None
            if isinstance(v, (int, float)) and isinstance(b, (int, float)) and v and b:
                ratio = b/v if unit in ('MB/s', 'Mbit/s') else v/b
            row += f' {fmt(b):>10} {fmt(ratio) if ratio else "-":>8}'
        lines.append(row)
    lines += build_table(r)
    errors = [f'{k}: {v["error"]}' for k, v in r.items() if isinstance(v, dict) and 'error' in v]
    errors += [f'vm.network: {get(r, "vm.network.error")}'] if get(r, 'vm.network.error') else []
    if errors:
        lines += ['', 'Sections that failed:'] + ['  '+e for e in errors]
    lines += ['', 'Findings:']
    for sev, msg in findings(r, base) or [('info', 'nothing abnormal detected')]:
        lines.append(f'  [{sev}] {msg}')
    return '\n'.join(lines)


def setup_build(a, workdir):
    project = workdir/'project'
    log(f'fetching build project {a.build_project} ...')
    prepare_project(a.build_project, project)
    build, clean, tool = build_commands(project, a)
    m = re.search(r'(\d+)', a.jdk_package)
    guest_jh = f'/usr/lib/jvm/java-{m.group(1)}-openjdk-amd64' if m else ''
    host_jh = a.host_java_home or (guest_jh if guest_jh and Path(guest_jh, 'bin', 'javac').exists() else '')
    java = str(Path(host_jh)/'bin'/'java') if host_jh else shutil.which('java')
    spec = {'project': project, 'build_cmd': build, 'clean_cmd': clean, 'tool': tool, 'cpus': a.cpus,
            'jdk_package': a.jdk_package, 'guest_java_home': guest_jh, 'host_java_home': host_jh,
            'cases': a.build_cases, 'timeout': a.build_timeout}
    return {'project': a.build_project, 'tool': tool, 'build_cmd': build, 'clean_cmd': clean, 'cpus': a.cpus,
            'jdk_package': a.jdk_package, 'host_java_home': host_jh or None,
            'host_java': java_version(java) if java else None, '_spec': spec}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--image', default='ubuntu', help='golden image name in VMSB_HOME (default: ubuntu)')
    ap.add_argument('--cpus', type=int, help='guest vCPUs (default 2; build bench: up to 4)')
    ap.add_argument('--memory', help='guest RAM (default 2G; build bench: 6G, or 4G if the host is short)')
    ap.add_argument('--disk-size', help='guest disk (default: vmsb default; build bench: 32G)')
    ap.add_argument('--timeout', type=int, default=600, help='boot timeout in seconds (default 600)')
    ap.add_argument('--skip-vm', action='store_true', help='host-side measurements only')
    ap.add_argument('--skip-network', action='store_true', help='no DNS/download tests')
    ap.add_argument('--no-workspace', action='store_true', help='boot without a virtio-fs workspace')
    ap.add_argument('--workspace-cache', choices=['never', 'metadata', 'auto', 'always'],
                    help='virtio-fs cache mode for the diagnostic VM (default: vmsb default, never)')
    ap.add_argument('--url', default=DEFAULT_URL, help='download test URL; 32 MiB range is fetched')
    ap.add_argument('--keep', action='store_true', help='keep the stopped diagnostic VM directory')
    ap.add_argument('--output', help='JSON report path (default: ./vmsb-diagnose-HOST-TIME.json)')
    ap.add_argument('--compare', help='baseline JSON from another host (e.g. a native Linux run)')
    ap.add_argument('--report', help='only print the report for an existing JSON file')
    g = ap.add_argument_group('build benchmark', 'Time a real Java build on the host, in the guest on its own disk, '
                              'and in the guest from the virtio-fs workspace.')
    g.add_argument('--build-bench', action='store_true', help='run the build benchmark')
    g.add_argument('--build-only', action='store_true',
                   help='build benchmark only: skip micro benchmarks and network tests (implies --build-bench)')
    g.add_argument('--build-project', default=PETCLINIC,
                   help='git URL or local directory; a local git repo is cloned at its committed HEAD (default: spring-petclinic)')
    g.add_argument('--build-tool', choices=['gradle', 'maven'], help='prefer this tool when both exist (default: maven)')
    g.add_argument('--build-cmd', help='custom build command, run in the project root')
    g.add_argument('--clean-cmd', help='custom clean command (with --build-cmd)')
    g.add_argument('--build-tests', action='store_true', help='include tests (gradle build / mvn package)')
    g.add_argument('--build-cases', default='host,ext4,virtiofs', help='comma list of host, ext4, virtiofs')
    g.add_argument('--jdk-package', default='openjdk-21-jdk-headless', help='guest apt JDK package')
    g.add_argument('--host-java-home', help='host JDK (default: the same major version as --jdk-package if installed)')
    g.add_argument('--build-timeout', type=int, default=3600, help='seconds per build phase')
    a = ap.parse_args()
    a.build_bench = a.build_bench or a.build_only
    if a.build_only:
        a.skip_network = True
    a.build_cases = [c.strip() for c in a.build_cases.split(',') if c.strip()]
    if set(a.build_cases) - {'host', 'ext4', 'virtiofs'}:
        sys.exit('--build-cases accepts host, ext4, virtiofs')

    base = json.loads(Path(a.compare).read_text()) if a.compare else None
    if a.report:
        print(report(json.loads(Path(a.report).read_text()), base))
        return
    if os.getuid() == 0:
        sys.exit('run as your normal user, like vmsb itself')

    r = {'meta': {'version': VERSION, 'time': time.strftime('%Y-%m-%dT%H:%M:%S%z')}}
    section(r, 'host', host_facts)
    ncpu, avail = os.cpu_count() or 2, get(r, 'host.memory.MemAvailable_mib') or 0
    if a.cpus is None:
        a.cpus = max(2, min(4, ncpu-2)) if a.build_bench else 2
    if a.memory is None:
        a.memory = ('6G' if avail > 10240 else '4G') if a.build_bench else '2G'
    if a.disk_size is None and a.build_bench:
        a.disk_size = '32G'
    r['meta']['args'] = dict(vars(a))
    if r['host'].get('kvm_dev'):
        section(r, 'kvm_probe', kvm_probe)
    vm = None if a.skip_vm else VMRun(a)
    workdir = vm.home if vm else Path(tempfile.mkdtemp(prefix='diag-host-', dir=REAL_DATA))
    try:
        if not a.build_only:
            section(r, 'host_bench', host_bench, str(workdir))
        if not a.skip_network:
            r['network'] = {}
            section(r['network'], 'host', network_host, a.url)
            section(r['network'], 'slirp', network_slirp, a.url)
        if a.build_bench:
            section(r, 'build', setup_build, a, workdir)
            spec = r['build'].pop('_spec', None)
            if spec and 'host' in a.build_cases:
                log(f'host build ({spec["cpus"]} CPUs) ...')
                try:
                    r['build']['host'] = host_build(spec['project'], workdir, spec)
                except Exception as exc:
                    r['build']['host'] = {'error': f'{type(exc).__name__}: {exc}'}
            if vm and spec and set(a.build_cases) & {'ext4', 'virtiofs'}:
                vm.build_spec = spec
        if vm:
            section(r, 'vm', vm.execute)
    except KeyboardInterrupt:
        log('interrupted; cleaning up')
        r['meta']['interrupted'] = True
    finally:
        if vm:
            vm.cleanup()
        else:
            shutil.rmtree(workdir, ignore_errors=True)
    r['meta']['findings'] = [{'severity': s, 'message': m} for s, m in findings(r, base)]
    out = Path(a.output or f'vmsb-diagnose-{socket.gethostname()}-{time.strftime("%Y%m%d-%H%M%S")}.json')
    out.write_text(json.dumps(r, indent=2)+'\n')
    print(report(r, base))
    print(f'\nJSON report: {out.resolve()}')


if __name__ == '__main__':
    main()
