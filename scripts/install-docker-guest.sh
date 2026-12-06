#!/bin/bash
# Run INSIDE an Ubuntu builder VM, not in the WSL host.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Run with sudo inside the VM.' >&2; exit 1; }
vm_user=${1:-bench}
[[ $vm_user =~ ^[a-z][a-z0-9-]{0,30}$ ]] || exit 1
# shellcheck source=/dev/null
. /etc/os-release
[[ $ID == ubuntu ]] || { echo 'Ubuntu required.' >&2; exit 1; }
apt-get update
apt-get install -y ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl --fail --location https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $VERSION_CODENAME
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
usermod -aG docker "$vm_user"
systemctl enable --now docker.service containerd.service
docker run --rm hello-world
