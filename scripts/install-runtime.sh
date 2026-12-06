#!/bin/bash
# Downloads pinned x86-64 Cloud Hypervisor + official EDK2 firmware, no sudo.
set -euo pipefail
[[ $(uname -m) == x86_64 ]] || { echo 'Only x86-64 is supported.' >&2; exit 1; }
vmsb_data=${VMSB_HOME:-$HOME/.local/share/vmsb}
mkdir -p "$vmsb_data/runtime"
chmod 700 "$vmsb_data" "$vmsb_data/runtime"
vmsb_tmp=$(mktemp -d "$vmsb_data/runtime/.download.XXXXXXXX")
trap 'rm -rf "$vmsb_tmp"' EXIT
curl --fail --location --retry 3 \
    https://github.com/cloud-hypervisor/cloud-hypervisor/releases/download/v54.1/cloud-hypervisor-static \
    -o "$vmsb_tmp/cloud-hypervisor"
# Digest from the official v54.1 release asset metadata.
printf '%s  %s\n' f9ffb9646783233d1f0fb09e77db1fca66499d1041e63bc011b90683c0d49933 \
    "$vmsb_tmp/cloud-hypervisor" | sha256sum --check
# Pin the tested EDK2 release as well, so a future release cannot silently change boot behavior.
firmware_url=https://github.com/cloud-hypervisor/edk2/releases/download/ch-97eeb7b09/CLOUDHV.fd
curl --fail --location --retry 3 "$firmware_url" -o "$vmsb_tmp/CLOUDHV.fd"
printf '%s  %s\n' dc2fc8f0e43b96712d9fccc52a3a590769606412b3e1bc911d217addd3bef624 \
    "$vmsb_tmp/CLOUDHV.fd" | sha256sum --check
printf '%s\n' "$firmware_url" > "$vmsb_tmp/firmware-url.txt"
printf '%s\n' dc2fc8f0e43b96712d9fccc52a3a590769606412b3e1bc911d217addd3bef624 \
    > "$vmsb_tmp/firmware-sha256.txt"
chmod 755 "$vmsb_tmp/cloud-hypervisor"
chmod 444 "$vmsb_tmp/CLOUDHV.fd"
# Rename rather than truncating binaries that a running process may have open.
for file in cloud-hypervisor CLOUDHV.fd firmware-url.txt firmware-sha256.txt; do
    mv -f "$vmsb_tmp/$file" "$vmsb_data/runtime/$file"
done
"$vmsb_data/runtime/cloud-hypervisor" --version
echo "Installed runtime in $vmsb_data/runtime"
