# vmsb

Small commands for running full Ubuntu VMs with Cloud Hypervisor inside x86-64
WSL Ubuntu or native Linux. Each VM has its own kernel, system disk, rootless
network, SSH key, and optional host workspace. Docker runs normally inside the VM.

This is a standalone VM manager, based on the measured Cloud Hypervisor cloning
spike. The host runs Cloud Hypervisor and rootless networking helpers. Python uses
only the standard library.

## Install on WSL Ubuntu 24.04

In PowerShell, check your WSL installation:

```powershell
wsl --version
wsl -l -v
```

The WSL package can be 3.x while Ubuntu still uses the WSL 2 architecture.
Nested virtualization must work. If necessary, merge this into
`%UserProfile%\.wslconfig`:

```ini
[wsl2]
nestedVirtualization=true
memory=12GB
processors=4
```

Choose limits appropriate to your computer. These settings apply to WSL globally.
For an older Ubuntu instance, merge this into `/etc/wsl.conf`:

```ini
[boot]
systemd=true
```

After shutting down any existing guests, run `wsl --shutdown` in PowerShell and
reopen Ubuntu. A Windows/CPU configuration that cannot expose KVM to WSL cannot
run this manager's VMs. Installing Ubuntu's generic kernel packages does not
replace WSL's running kernel.

Inside WSL, keep this repository, images, and workspaces in the Linux filesystem
under `/home`, rather than `/mnt/c`:

```bash
cd ~/github/legka/vmsb
./scripts/install-host.sh
# Reopen your login session so new group membership takes effect.
./scripts/install-runtime.sh
export PATH="$PWD/bin:$PATH"  # Add this absolute directory to your shell config.
vmsb doctor --workspace
```

`install-host.sh` uses sudo to install Ubuntu packages, allocate missing subordinate
UID/GID ranges without overlapping existing assignments, and grant the current
user access to KVM. Existing subordinate ranges are preserved. Routine VM commands
run as your normal user. Ubuntu's packaged RootlessKit and virtiofsd AppArmor
profiles allow their user namespaces; do not globally disable AppArmor to fix a
failed setup.

`install-runtime.sh` downloads Cloud Hypervisor **v54.1**, verifies its pinned
SHA-256, and downloads the official x86-64 EDK2 `CLOUDHV.fd` firmware from release
`ch-97eeb7b09`, also verified against a pinned SHA-256. The firmware URL and hash
are recorded.
No Rust toolchain or hypervisor build is required.

The default data directory is `~/.local/share/vmsb`. To use another location,
export `VMSB_HOME` consistently in every shell. Runtime files and SSH keys are
private to your user. Paths containing commas, double quotes, or newlines are
unsupported because of the hypervisor's device argument syntax.

## Make your first golden image

Download the official Ubuntu 24.04 cloud image and verify its SHA-256 against
Ubuntu's HTTPS-hosted `SHA256SUMS`:

```bash
vmsb image fetch ubuntu
vmsb create builder --image ubuntu --cpus 2 --memory 2G --disk-size 16G
vmsb start builder
vmsb ssh builder -- 'sudo apt-get update && sudo apt-get upgrade -y'
```

Install Docker from Docker's official Ubuntu apt repository:

```bash
vmsb ssh builder -- 'cat > /tmp/install-docker.sh' < scripts/install-docker-guest.sh
vmsb ssh builder -- 'sudo bash /tmp/install-docker.sh bench'
```

You can install other tools interactively with `vmsb ssh builder`. A fresh SSH
session picks up membership in the Docker group. If you upgraded the kernel,
stop/start and verify it before sealing:

```bash
vmsb stop builder
vmsb start builder
vmsb ssh builder -- 'uname -r; docker version'
vmsb image seal ubuntu --from builder --replace
vmsb rm builder --discard
```

`image seal` clears machine identity, SSH host keys, Docker engine identity,
cloud-init state/configuration, authorized keys, shell histories for the template
user and root, and the random seed. It then powers off the builder and flattens
its disk into a standalone read-only golden revision. It verifies a guest cleanup
success marker before publishing. It does not erase arbitrary secrets, application
data, Docker containers/volumes, or manually configured accounts: only put data
intended for all clones into your builder. Use a builder without a shared workspace.

To bring an existing **stopped** qcow2 disk instead:

```bash
vmsb image import ubuntu /path/to/stopped-ubuntu.qcow2
```

Import flattens backing chains but copies the contents as-is. For an already-used
VM, import under a temporary image name, boot a builder using its existing guest
username, and seal it before creating regular clones. The CLI creates/manages a
UID 1000 guest account (`bench` by default); that UID must be available or already
belong to the selected user. Externally managed source disks must be fully stopped
before import; no tool can reliably detect every other hypervisor's disk usage.

## Create and use VMs

```bash
mkdir -p ~/projects/demo
vmsb create dev --image ubuntu --workspace ~/projects/demo --publish 8080:80
vmsb start dev
vmsb ssh dev
vmsb ssh dev -- 'docker run --rm hello-world'
vmsb list
vmsb info dev
vmsb logs dev
vmsb stop dev
```

Defaults: 2 vCPUs, 2 GiB RAM, 16 GiB virtual disk, guest user `bench`, dynamically
chosen loopback SSH port. Creation reserves port numbers against other registered
VMs; unrelated host processes can still claim a port before startup. Use
`--ssh-port 22222` for a fixed port. Change resources at creation with `--cpus`,
`--memory`, and `--disk-size`; the disk must be at least as large as the golden.

`start` waits for SSH and successful cloud-init, reporting elapsed time. It does
not require Docker to be installed. Use `--no-wait` to return immediately. On a
readiness timeout the VM stays running for inspection; helpers that fail during
launch are cleaned up by the systemd service. `stop` asks the guest to power off
and waits. It refuses to silently turn an unresponsive guest off; `stop --force`
is an explicit hard power cut.

The CLI returns while VMs continue in systemd user services. Keep a WSL terminal
or session open while they run: systemd services alone do not keep WSL alive. On
native Linux, keep a login session open or configure user lingering yourself. VMs
are not configured to start automatically when Windows or WSL starts. Shut guests
down before terminating WSL; `wsl --shutdown` is not a VM-aware shutdown command.

`--publish 8080:80` exposes guest TCP port 80 on **host loopback only** at 8080.
Use repeated `--publish` flags for more ports, or `--publish 5353:53/udp`. Host ports
must be >=1024. If Docker runs inside the guest, publish its container port to the
guest too, e.g. `docker run -p 80:80 nginx:alpine`. Windows access to WSL loopback
ports depends on WSL networking, firewall, and VPN configuration. Nothing is
intentionally exposed on the LAN by these scripts.

For an external SSH client or editor:

```bash
vmsb ssh-config dev
# Or use the generated config directly:
ssh -F ~/.local/share/vmsb/vms/dev/ssh.config dev
```

Each VM uses a separate RootlessKit/slirp4netns network namespace, TAP device, and
NAT. The internal guest address is always `10.77.0.2`, gateway `10.77.0.1`; reusing
these addresses is safe because namespaces are separate. Guests have outbound
network access; this is not a network policy sandbox.

## Shared workspaces

A `--workspace` directory is mounted at `/workspace` through virtio-fs. Both host
and guest can edit it live. The directory must already exist and be owned by the
host user; guest UID/GID 1000 is mapped to that user. A read-only share is available
with `--workspace-readonly` when virtiofsd supports `--readonly` (newer than the
Ubuntu 24.04 1.10 package). Startup refuses this option with an older daemon rather
than relying only on a guest-side mount flag that guest root could undo. Use one
workspace per independent sandbox.

Guest caching of the share is set with `--workspace-cache` at creation, or later
with `vmsb set dev --workspace-cache auto`, which takes effect at the next start:

| Mode | Guest caches | Host-side edits seen in the guest | Speed |
|---|---|---|---|
| `never` (default) | nothing | immediately | slowest: every lookup, stat and read is a host round trip |
| `metadata` | attributes and lookups (no expiry), never data | content yes; new, renamed or resized files may be missed | faster metadata |
| `auto` | attributes for about 1 s; data while a file is open | within about 1 s; file contents on the next open | good for editing on the host and building in the guest |
| `always` | everything, without expiry | possibly never | fastest; only when the guest alone changes the directory |

Guest-side writes always reach the host. `metadata` needs a virtiofsd newer than 1.10;
Ubuntu 24.04's packaged 1.10 offers `never`, `auto` and `always`, and `start` refuses
a mode the installed daemon lacks. For heavy builds, keeping sources and build output
on the guest disk is still faster than any share mode.

The Ubuntu 24.04 virtiofsd 1.10 package uses its own user namespace and a single
owner mapping. Newer virtiofsd versions that support UID translation run inside the
RootlessKit namespace. Files belonging to other guest users and changing ownership
to arbitrary IDs are not supported by this workspace model. Run project containers
as UID/GID 1000 when they write to the shared workspace. Docker storage remains on
the guest's ext4 disk, not virtio-fs.

A writable share gives the guest permission to change that host directory. The
share is outside the VM disk: resetting or removing a VM never restores or deletes
its host workspace. Copy or version the workspace separately when you want to reset
source files too.

## Update the golden and reset clones

The name `ubuntu` points to the current golden revision. Publishing an update
changes that pointer atomically; backing files themselves are never overwritten.
You do not need to choose a `v2` name or stop existing clones while publishing.
Old clones retain their original revision until reset.

```bash
vmsb create builder --image ubuntu
vmsb start builder
vmsb ssh builder -- 'sudo apt-get update && sudo apt-get upgrade -y'
# Install/configure any additional tools here; reboot the builder if needed.
vmsb image seal ubuntu --from builder --replace
vmsb rm builder --discard

vmsb stop dev
vmsb reset dev --discard
vmsb start dev
```

Reset discards packages, files, Docker images/containers/volumes, and other changes
stored in that clone's system disk. It retains the VM name, resource settings,
client SSH key, networking, port mappings, and workspace selection. New machine
identity, SSH host keys, and cloud-init instance ID are generated. The dedicated
SSH known-hosts file is reset automatically. Host workspace contents survive.

`vmsb list` marks clones on older revisions as `(old)`. To clean up unused golden
revisions after resetting/removing old clones:

```bash
vmsb image prune           # List only
vmsb image prune --delete  # Delete only revisions with no current name or VM reference
vmsb rm dev --discard      # Requires the VM to be stopped; retains host workspace
```

Never manually edit or delete a golden backing file while overlays depend on it,
including stopped overlays. `image prune` only knows images and VMs in this
`VMSB_HOME`; manually created overlays outside the manager are your responsibility.

If the manager or WSL is forcibly terminated during reset and a VM directory
contains `reset.old`, startup refuses to use the partially replaced disk. With that
VM stopped, restore every file from `reset.old/` into its parent VM directory,
remove the now-empty `reset.old` and any `reset.new` directory, then retry reset.
Pruning retains backing images referenced by these recovery copies.

## Troubleshooting and validation

```bash
vmsb doctor --workspace
vmsb logs dev
vmsb ssh dev -- 'sudo cloud-init status --long'
```

If VMs are slow (typically on WSL), measure where the time goes:

```bash
python3 scripts/diagnose.py --compare tests/diagnose-native.json
```

It records host facts (WSL/Hyper-V, KVM parameters, CPU mitigations, memory pressure,
data filesystem, DNS). It also measures VM-exit cost with a tiny built-in KVM guest,
which shows the nested-virtualization tax, and host disk/CPU/memory. Network is
measured on the host, in a slirp4netns namespace, and in the guest. Finally, a
throwaway VM boots in an isolated temporary `VMSB_HOME`, and the script records its
boot phases, idle host CPU, and guest disk, virtio-fs and network. It prints a table
with ratios against the native i7-6700K baseline, plus findings, and writes a JSON
report. Use `--skip-vm` for host-only checks, and `--skip-network` offline.

To find out whether real builds are fast enough, time a Java build three ways: on
the host, in the guest on its own ext4 disk, and in the guest from the virtio-fs
workspace:

```bash
python3 scripts/diagnose.py --build-only                        # spring-petclinic (Maven)
python3 scripts/diagnose.py --build-only --build-project ~/src/myapp
python3 scripts/diagnose.py --build-only --build-project https://example.com/repo.git \
  --build-cmd './gradlew --no-daemon -q assemble' --clean-cmd './gradlew --no-daemon -q clean'
```

Each case runs three phases:
- `cold`: the first build, including wrapper and dependency downloads.
- `warm`: a rebuild after `clean`, with warm caches.
- `noop`: an up-to-date build.

Each case keeps its own Gradle/Maven caches. The host build is pinned with `taskset`
to the guest's vCPU count, so the ratios isolate the cost of virtualization.

The guest gets the JDK from `--jdk-package` (default `openjdk-21-jdk-headless`, installed
with apt in the throwaway VM). The host uses the same major JDK version from
`/usr/lib/jvm` when it is installed, or `--host-java-home`. A local git repository is
cloned at its committed HEAD, without uncommitted changes. When a project has both
Maven and Gradle builds, Maven is used, unless you pass `--build-tool gradle`. Build mode
defaults to up to 4 vCPUs, 6 GiB RAM (4 GiB if the host is short), and a 32 GiB disk.
Use `--build-bench` instead of `--build-only` to run the full diagnosis as well.
Add `--workspace-cache MODE` to measure the share with another cache mode, for example
`--build-only --build-cases virtiofs --workspace-cache auto`.

If `/dev/kvm` is absent or KVM VM creation fails, investigate Windows, firmware/CPU
virtualization, nested virtualization policy, and the running WSL kernel. If TUN,
KVM, or required iptables kernel features are absent, apt packages alone may not
supply those features for the WSL kernel. Do not expect the native Linux spike's
boot timings to carry over without measuring your WSL host.

For development, runtime files can be selected with `VMSB_CH`, `VMSB_FIRMWARE`,
and `VMSB_VIRTIOFSD` (absolute executable/file paths). They are passed to the VM
service at startup. Keep the checkout available while its services are running.

Run the meaningful checks without booting a VM:

```bash
python3 -m unittest discover -s tests -v
bash -n scripts/*.sh
shellcheck scripts/*.sh
```

The full integration test requires KVM, a virtiofsd with `--readonly` support,
the installed runtime, and a generalized
Ubuntu image with Docker plus cached `hello-world:latest` and `nginx:alpine` images:

```bash
python3 tests/integration.py \
  --image /path/to/generalized-docker-golden.qcow2 \
  --state "$PWD/.state/test-run"
```

It uses an isolated data directory, powers off its test VMs, and writes
`tests/evidence.json`. It exercises virtio-fs, Docker, forwarding, template
publication, reset, identities, read-only shares, and backing-file retention.
Installer results are in `tests/install-evidence.json`. The Ubuntu 24.04 daemon
compatibility results are recorded separately in `tests/ubuntu-24.04-compatibility.json`. The recorded full run passed 30 integration checks and 12 state/input tests.
Validation on the development host is native Linux; **WSL itself has not been
tested here**. See the recorded evidence for the actual platform and timings.

References: [Cloud Hypervisor](https://github.com/cloud-hypervisor/cloud-hypervisor),
[virtio-fs setup](https://github.com/cloud-hypervisor/cloud-hypervisor/blob/main/docs/fs.md),
[WSL settings](https://learn.microsoft.com/en-us/windows/wsl/wsl-config),
[cloud-init cleanup](https://docs.cloud-init.io/en/latest/reference/cli.html#clean),
[Docker Ubuntu packages](https://docs.docker.com/engine/install/ubuntu/).

## Local migration from the Kata spike

The development host's existing VM is registered as `ubuntu-demo`, with the
`ubuntu` golden image available for new clones and resets. Its updated disk was
flattened and compared block-for-block with the original before the Kata tree was
removed. The guest's machine identity, Docker identity, SSH host keys, and port
22222 were preserved.

```bash
cd ~/github/legka/vmsb
bin/vmsb list
bin/vmsb ssh ubuntu-demo
bin/vmsb stop ubuntu-demo
bin/vmsb start ubuntu-demo
```

On that host, `~/.local/share/vmsb` links to this checkout's `.state/local`, which
contains the live disks, golden image, runtime, firmware, and SSH keys. These are
local data under the ignored `.state` directory; cloning the Git repository onto
another computer requires installing the runtime and creating or transferring
images as described above. The preserved `virtiofsd` binary is discovered in the
runtime directory before system package paths.

Original Cloud Hypervisor experiments and benchmark records are retained in
`.state/history`. [Original cloning measurements](docs/clone-spike.md) summarize
the measured results. Old scripts and command records there are historical; use
`bin/vmsb` for VM lifecycle management.
