#!/usr/bin/env python3
"""Real VM lifecycle test; requires a GENERALIZED Ubuntu qcow2 with Docker + cached nginx/hello-world.

Full coverage needs a virtiofsd with --readonly support.
Uses an isolated state directory. Never imports or changes your registered VMs.
All test VMs are shut down in finally. Images are retained for inspection in --state.
"""
import argparse
import hashlib
import platform
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--image', required=True, type=Path)
p.add_argument('--state', type=Path, required=True)
p.add_argument('--evidence', type=Path, default=ROOT/'tests/evidence.json')
a = p.parse_args()
state = a.state.resolve()
if state.exists() and any(state.iterdir()):
    p.error('--state must be new or empty')
state.mkdir(parents=True, exist_ok=True)
env = dict(os.environ, VMSB_HOME=str(state))
workspace = state/'workspace'
workspace.mkdir()
(workspace/'host.txt').write_text('host-persistent')
results = {'platform': os.uname().sysname+' '+os.uname().release,
           'wsl': 'microsoft' in os.uname().release.lower(), 'checks': {}, 'timings': {},
           'virtiofsd': subprocess.check_output([os.environ.get('VMSB_VIRTIOFSD', '/usr/libexec/virtiofsd'), '--version'], text=True).strip()}


def cli(*args, expected=0):
    t = time.monotonic()
    cmd = [str(ROOT/'bin/vmsb'), *args]
    r = subprocess.run(cmd, env=env, text=True, capture_output=True, timeout=240)
    duration = round(time.monotonic()-t, 3)
    results['timings'].setdefault(' '.join(args[:2]), []).append(duration)
    if r.returncode != expected:
        raise AssertionError(f'{args}: expected {expected}, got {r.returncode}\n{r.stdout}\n{r.stderr}')
    print(' '.join(args[:2]), duration, flush=True)
    return r.stdout


def check(key, ok):
    results['checks'][key] = bool(ok)
    assert ok, key


def info(n):
    return json.loads(cli('info', n))


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda: f.read(4*1024**2), b''):
            h.update(b)
    return h.hexdigest()


def remote(n, cmd):
    return cli('ssh', n, '--', cmd)


try:
    cli('doctor', '--workspace')
    cli('image', 'import', 'ubuntu', str(a.image.resolve()))
    first = json.loads((state/'images/ubuntu.json').read_text())
    original_hash = sha(Path(first['path']))
    cli('create', 'dev', '--workspace', str(workspace), '--publish', '29881:80')
    builder_workspace = state/'builder-workspace'
    builder_workspace.mkdir()
    cli('create', 'builder', '--workspace', str(builder_workspace))
    cli('create', 'old', '--workspace', str(workspace), '--workspace-readonly')
    cli('start', 'dev')
    before_id = remote('dev', 'cat /etc/machine-id').strip()
    before_key = remote('dev', 'ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub').split()[1]
    check('workspace_host_to_guest', remote('dev', 'cat /workspace/host.txt') == 'host-persistent')
    remote('dev', 'printf guest-persistent > /workspace/guest.txt; printf disposable > /var/tmp/vmsb-discard')
    check('workspace_guest_to_host', (workspace/'guest.txt').read_text() == 'guest-persistent')
    check('workspace_host_uid', (workspace/'guest.txt').stat().st_uid == os.getuid())
    check('docker_inside_vm', 'Hello from Docker!' in remote('dev', 'docker run --pull=never --rm hello-world'))
    remote('dev', 'docker run -d --name web -p 80:80 nginx:alpine')
    check('published_http', b'Welcome to nginx!' in urllib.request.urlopen('http://127.0.0.1:29881', timeout=10).read())
    cli('reset', 'dev', '--discard', expected=1)
    check('running_reset_refused', remote('dev', 'cat /var/tmp/vmsb-discard') == 'disposable')
    cli('rm', 'dev', '--discard', expected=1)
    cli('start', 'builder')
    remote('builder', 'printf updated-template | sudo tee /etc/vmsb-template-marker >/dev/null')
    cli('image', 'seal', 'ubuntu', '--from', 'builder', '--replace')
    new = json.loads((state/'images/ubuntu.json').read_text())
    cli('create', 'plain')
    cli('start', 'plain')
    check('builder_workspace_not_in_template', remote('plain', "grep -c workspace /etc/fstab || true").strip() == '0')
    cli('stop', 'plain')
    cli('rm', 'plain', '--discard')
    check('new_revision_published', new['path'] != first['path'])
    check('old_backing_unchanged', sha(Path(first['path'])) == original_hash)
    check('existing_clone_still_uses_old_revision', info('dev')['image_path'] == first['path'])
    check('existing_clone_live_during_publish', remote('dev', 'cat /var/tmp/vmsb-discard') == 'disposable')
    cli('stop', 'dev')
    old_disk_hash = sha(state/'vms/dev/disk.qcow2')
    cli('reset', 'dev', expected=1)
    check('reset_requires_explicit_discard', sha(state/'vms/dev/disk.qcow2') == old_disk_hash)
    cli('reset', 'dev', '--discard')
    check('reset_uses_current_revision', info('dev')['image_path'] == new['path'])
    cli('start', 'dev')
    check('updated_template_visible', remote('dev', 'cat /etc/vmsb-template-marker') == 'updated-template')
    check('old_system_disk_data_gone', remote('dev', 'test ! -e /var/tmp/vmsb-discard && echo yes').strip() == 'yes')
    check('workspace_survives_reset', remote('dev', 'cat /workspace/guest.txt') == 'guest-persistent')
    check('machine_id_regenerated', remote('dev', 'cat /etc/machine-id').strip() != before_id)
    check('ssh_host_key_regenerated', remote('dev', 'ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub').split()[1] != before_key)
    check('docker_after_reset', 'Hello from Docker!' in remote('dev', 'docker run --pull=never --rm hello-world'))
    check('builder_mount_not_in_template', remote('dev', "grep -c workspace /etc/fstab || true").strip() == '1')
    cli('stop', 'dev')
    cli('start', 'dev')
    check('restart_preserves_identity', remote('dev', 'test -f /etc/vmsb-template-marker && echo yes').strip() == 'yes')
    cli('stop', 'dev')
    cli('start', 'old')
    check('readonly_workspace_readable', remote('old', 'cat /workspace/host.txt') == 'host-persistent')
    remote('old', 'test ! -e /etc/vmsb-template-marker')
    check('old_clone_not_upgraded', True)
    cli('ssh', 'old', '--', 'echo should-fail > /workspace/forbidden.txt', expected=1)
    check('readonly_workspace_enforced', not (workspace/'forbidden.txt').exists())
    cli('stop', 'old')
    for n in ('dev', 'old', 'builder'):
        call = subprocess.run(['qemu-img', 'check', str(state/'vms'/n/'disk.qcow2')], capture_output=True)
        check(n+'_disk_check', call.returncode == 0)
    cli('image', 'prune', '--delete')
    check('referenced_old_revision_retained', Path(first['path']).exists())
    for n in ('old', 'builder'):
        cli('rm', n, '--discard')
    cli('image', 'prune', '--delete')
    check('unused_old_revision_removed', not Path(first['path']).exists())
    check('workspace_survives_vm_removal', (workspace/'guest.txt').exists())
    results['complete'] = True
finally:
    for n in ('dev', 'old', 'builder', 'plain'):
        if (state/'vms'/n/'config.json').exists():
            try:
                cli('stop', n)
            except Exception as exc:
                results.setdefault('cleanup_errors', []).append(str(exc))
    a.evidence.parent.mkdir(parents=True, exist_ok=True)
    a.evidence.write_text(json.dumps(results, indent=2)+'\n')
print(json.dumps(results, indent=2))
