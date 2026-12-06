#!/bin/bash
# Run as your normal WSL Ubuntu user. Privileged setup is explicit here only.
set -euo pipefail
[[ $EUID -ne 0 ]] || { echo 'Run as your normal user, not with sudo.' >&2; exit 1; }
[[ $(uname -m) == x86_64 ]] || { echo 'This version supports x86-64 WSL/Linux.' >&2; exit 1; }
sudo apt-get update
sudo apt-get install -y software-properties-common
sudo add-apt-repository -y universe
sudo apt-get update
sudo apt-get install -y qemu-utils cloud-image-utils rootlesskit slirp4netns uidmap \
    iproute2 iptables util-linux procps openssh-client python3 curl ca-certificates \
    dbus-user-session virtiofsd
sudo groupadd -f kvm
sudo usermod -aG kvm "$USER"
# Allocate free, nonoverlapping subordinate ranges only when the user has none.
# Existing assignments are preserved. Never blindly reuse 100000:65536.
sudo python3 - "$USER" <<'PY'
import fcntl, pathlib, subprocess, sys
user = sys.argv[1]
with open('/run/lock/vmsb-subids.lock', 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    for kind in ('uid', 'gid'):
        p = pathlib.Path('/etc/sub'+kind)
        rows = [line.split(':') for line in p.read_text().splitlines()] if p.exists() else []
        rows = [r for r in rows if len(r) == 3 and r[1].isdigit() and r[2].isdigit()]
        if any(r[0] == user and int(r[2]) >= 65536 for r in rows):
            continue
        start = 100000
        for lo, hi in sorted((int(r[1]), int(r[1])+int(r[2])) for r in rows):
            if start+65536 <= lo:
                break
            if start < hi:
                start = hi
        subprocess.run(['usermod', '--add-sub'+kind+'s', f'{start}-{start+65535}', user], check=True)
PY
if [[ -e /dev/kvm ]]; then
    sudo chgrp kvm /dev/kvm
    sudo chmod g+rw /dev/kvm
fi
if [[ $(ps -p 1 -o comm=) != systemd ]]; then
    cat <<'EOF'
Enable systemd by merging these settings into /etc/wsl.conf:

[boot]
systemd=true

Then close WSL, run `wsl --shutdown` in PowerShell, and reopen Ubuntu.
EOF
fi
cat <<'EOF'
Host packages installed. Reopen your login session for the kvm group to apply.
Next: scripts/install-runtime.sh
Then: bin/vmsb doctor --workspace
If /dev/kvm is absent, check Windows/CPU nested virtualization; apt cannot enable it.
EOF
