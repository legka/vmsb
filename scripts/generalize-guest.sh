#!/bin/bash
# Executed INSIDE a disposable Ubuntu builder by `vmsb image seal`.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Run inside the guest as root.' >&2; exit 1; }
vm_user=${1:-bench}
[[ $vm_user =~ ^[a-z][a-z0-9-]{0,30}$ ]] || exit 1
# Fail before deleting anything if cloud-init doesn't support our cleanup options.
cloud-init clean --help | grep -q -- --machine-id
for service in docker.socket docker.service containerd.service systemd-random-seed.service; do
    if systemctl cat "$service" >/dev/null 2>&1; then
        systemctl stop "$service"
    fi
done
cloud-init clean --logs --machine-id --seed --configs all
rm -f /etc/ssh/ssh_host_* /var/lib/docker/engine-id /var/lib/systemd/random-seed
# Per-clone credentials are injected by its own cloud-init seed.
find /root /home -xdev -type f -path '*/.ssh/authorized_keys' -delete
rm -f /root/.bash_history "/home/$vm_user/.bash_history"
rm -f /tmp/vmsb-generalize.sh
sync
# Host verifies this marker before publishing; failures above leave no marker.
printf '\nVMSB_GENERALIZED_OK\n' > /dev/ttyS0
poweroff
