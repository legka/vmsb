# Original cloning measurements

Historical evidence is retained locally under `.state/history/`. Paths and commands
in raw records describe the original experiment, before migration.

## Ubuntu golden image cloning spike

Measured on 6 December 2026: a complete Ubuntu VM can be cloned through a small
qcow2 writable overlay, while retaining normal Docker support. Three VMs booted
concurrently from one immutable template. Independent disk writes, Docker state,
restart persistence, and reset were verified. This uses Cloud Hypervisor directly;
Kata and host-side containerd are not involved.

The source is the Ubuntu cloud VM in `state/ubuntu-cloud-benchmark/ubuntu.qcow2`,
updated to kernel **6.8.0-155-generic**, with Docker **29.10.1**, Compose **5.8.1**,
and Buildx **0.39.1**. Its original identity and SSH endpoint were preserved, and
the source VM was restored to running after a clean shutdown for capture.

| Operation | Measured result | Samples and scope |
|---|---:|---|
| Flatten source disk into a standalone template | 3.00 s | One conversion; source powered off |
| Compare captured disk with source | 7.02 s | `qemu-img compare`: identical guest-visible blocks |
| Generalize template in a temporary VM | 20.06 s | One boot, cleanup, and shutdown |
| Create writable clone disk | **33.5 ms median** | 10 samples; 26.8–36.8 ms |
| New clone disk host allocation | **196 KiB** | Before first boot; excludes seed and SSH metadata |
| Prepare seed, SSH key, port mapping, and disk | 61.8–108.6 ms | 3 clones; shared network already running |
| Fresh clone to successful SSH command | **14.07 s median** | 3 simultaneous boots; 13.88–14.55 s |
| Fresh clone to successful `docker info` | **15.79 s median** | Same 3 boots; 15.54–16.10 s |
| Restart an existing clone to SSH / Docker | 9.85 / 10.93 s | One subsequent boot |
| Reset clone by replacing its overlay | **31.9 ms** | Stopped VM; excludes subsequent boot |
| Reset clone to SSH / Docker | 13.10 / 13.66 s | One fresh boot after reset |
| Graceful shutdown | 1.68–4.09 s | 5 clone shutdowns |
| Delete a stopped clone disk | 1.3 ms | One unlink; excludes shutdown |

Configuration: Cloud Hypervisor **v54.1**, Cloud Hypervisor EDK2 UEFI firmware,
**2 vCPUs and 2 GiB guest RAM per VM**, an 8 GiB virtual qcow2 disk, ext4 in the
guest, and virtio networking. The host has an Intel Core i7-6700K at 4.00 GHz. A separate
RootlessKit namespace contains a bridge and one TAP per VM, with slirp4netns for
outbound traffic and loopback-only SSH forwarding. The shared network took
101 ms to prepare. No host root privileges were used.

The standalone, uncompressed template occupies **3.30 GiB** on the host. This is
the measured size rather than the earlier rough estimate of 2–3 GiB. Package
caches and the three cached Docker images were retained. New clone overlays grew
to **18.82–18.95 MiB** after first boot and a cached `hello-world` run. Writing
64 MiB of random data in clone A increased its overlay allocation by **64.31 MiB**.
Resetting A reduced its final stopped overlay to **19.38 MiB**.

With all three guests idle, the median VMM RSS/PSS across five one-second samples
was:

| VM | RSS | PSS |
|---|---:|---:|
| A | 824.34 MiB | 820.49 MiB |
| B | 816.42 MiB | 812.57 MiB |
| C | 814.34 MiB | 810.48 MiB |

These are resident VMM pages, including guest kernel, services, and guest cache.
They exclude RootlessKit/slirp helpers and the host disk page cache. The assigned
RAM remains 2 GiB per guest. Host page caches were not dropped; the source VM and
an existing Lima VM remained running. Downloads and OS installation are excluded
from clone timings. Fresh parallel boots and the single restart/reset measurements
are different workloads, not an equal-sample performance comparison.

Evidence checks passed:

- The template has no backing image and is mode `0444`. Its SHA-256 before and
  after all clone operations is identical.
- Each clone received a distinct cloud-init instance ID, hostname, actual MAC/IP,
  machine ID, SSH host-key fingerprint, and Docker engine ID.
- All three clones booted the updated Ubuntu kernel and ran the inherited Docker
  `hello-world` image with `--pull=never`.
- A's changed `/etc` marker, 64 MiB random file, and Docker volume were absent in
  B and C. The random file's SHA-256 and Docker volume survived A's restart.
- Reset removed A's changes and regenerated machine, SSH, and Docker identities.
- `qemu-img check` reported no errors for the template and both retained overlays.
- The source VM kept its machine/Docker identities and contains none of the clone
  test files or Docker volume.

The template was generalized only in the captured copy: stop Docker/containerd;
run `cloud-init clean --logs --machine-id --seed --configs network`; remove SSH
host keys, the old authorized key, Docker's `engine-id`, and the system random
seed; then shut down. Each clone has its own cloud-init seed and SSH client key.
The source guest's installed software and configuration were not generalized.

Artifacts:

- [Measured clone harness](../.state/history/kata-clone-harness/clone-vm.py)
- [Raw results, identities, memory samples, and checks](../.state/history/clone-spike-20261206/results.json)
- [Source capture measurements and block comparison](../.state/history/clone-spike-20261206/capture.json)
- [Command arguments, durations, exit codes, and output](../.state/history/clone-spike-20261206/commands.jsonl)
- [Execution log](../.state/history/clone-spike-20261206/run.log)
- [Source guest verification after the experiment](../.state/history/clone-spike-20261206/source-after.txt)
- [Template integrity check](../.state/history/clone-spike-20261206/golden.qemu-check.txt)
- `state/clone-spike-20261206/clones/{clone-a,clone-b,clone-c}/`: per-boot VMM and
  serial logs, cloud-init output, executed VMM arguments, SSH configurations, and
  cached Docker execution output. A and B retain stopped writable disks; C's disk
  was deleted for the deletion measurement.

All test VMs and their shared network were stopped at the end. The source Ubuntu
VM remains accessible through its existing SSH configuration. The harness is an
experiment, not a persistent VM management CLI; unique networking, lifecycle,
template versioning, and identity preparation would belong in that CLI.
