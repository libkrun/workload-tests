# Manual runs on other hosts

The user will run other hosts manually. Redis SET latency investigation is
deferred; the recorded finding and raw data remain available. Windows and
SEV/TDX are outside this phase.

For automated setup/execution of the same Linux stages, see
[AUTOMATION.md](AUTOMATION.md).

## Linux aarch64

Run from the workload-tests checkout on the target host. Use native aarch64
builds and images, rootless Podman, KVM access and Python 3.11+. The installed
1.x baseline needs its matching firmware and a crun build with `+LIBKRUN`.
Check `/usr/bin/crun --version`. Keep the same architecture and application
image for both versions on this host.

Source branches used for the original comparison:

| Repository | Branch | Tested source |
| --- | --- | --- |
| Linux | `wip/tsiv4-7.3` | `e572d6020726` |
| libkrun | `wip/tsiv4` | `3333ff26` |
| libkrunfw | `wip/tsiv4` | `1ac0e94` |
| crun | `wip/libkrun-2` | `dd04d6c5` |
| workload-tests | `main` | implementation `d93c736f8c21` |

The workload-tests revision shown here has the tested source tree. The
[comparison report](reports/2026-11-09-libkrun1-vs2.md) records the original
commit ID captured during the run.

These local branches have not been published by this work. Transfer the source
checkouts through your normal workflow. Rebuild binaries for the target host.
Record newer source revisions if you deliberately test a different candidate.

Build the normal ABI 6 firmware using its configured kernel download, then
build libkrun with its top-level `make` release target and crun against the
generated 2.x headers. An unpublished kernel download is an accepted dependency. Alternatively,
create an archive from a local Linux checkout and place it at
`libkrunfw/tarballs/v6.0.0-7.3.1.tar.gz` before a fresh firmware build:

```sh
git -C "$TSI_LINUX_SRC" archive --format=tar --prefix=linux-6.0.0-7.3.1/ HEAD |
  gzip -c > "$TSI_FW_SRC/tarballs/v6.0.0-7.3.1.tar.gz"
```

Set the `TSI_*_SRC` paths to the actual checkouts and create the `tarballs`
directory first. Use a fresh firmware build directory; the earlier local x86
scratch setup has source symlinks and should stay separate. Build prerequisites
are described in each repository. Use release libkrun/init outputs for the
performance comparison.

### Images and candidate

The ordinary Containerfile currently defaults to an x86_64 base. Set
`TSI_BASE_IMAGE` to a locked Debian 13 image digest for the target architecture,
pull it into your normal Podman store, and override `BASE_IMAGE`. The commands
below assume the source-path variables and image reference have been set.

```sh
podman pull "$TSI_BASE_IMAGE"
podman image inspect --format '{{.Architecture}}' "$TSI_BASE_IMAGE"
podman --runtime /usr/bin/crun build --pull=never \
  --build-arg BASE_IMAGE="$TSI_BASE_IMAGE" \
  -f images/Containerfile -t localhost/krun-workloads:dev images
TSI_WORKLOAD_ID=$(podman image inspect --format '{{.Id}}' localhost/krun-workloads:dev)

python3 tools/prepare-local.py --image "$TSI_WORKLOAD_ID" \
  --crun "$TSI_CRUN_SRC/crun" \
  --libkrun "$TSI_LIBKRUN_SRC/target/release/libkrun.so.2.0.0" \
  --init "$TSI_LIBKRUN_SRC/target/release/libkrun_init.so.0.1.0" \
  --firmware "$TSI_FW_SRC/libkrunfw.so.6.0.0" \
  --guest-kernel-prefix 7.3.1 \
  --source crun="$TSI_CRUN_SRC" --source libkrun="$TSI_LIBKRUN_SRC" \
  --source linux="$TSI_LINUX_SRC" --source libkrunfw="$TSI_FW_SRC" \
  --output .cache/release.toml

podman --runtime /usr/bin/crun build --pull=never \
  --build-arg WORKLOAD_IMAGE="sha256:${TSI_WORKLOAD_ID#sha256:}" \
  -f images/Containerfile.bench -t localhost/krun-workloads:bench images
TSI_BENCHMARK_ID=$(podman image inspect --format '{{.Id}}' localhost/krun-workloads:bench)
```

The base should inspect as `arm64` on an aarch64 host. Both setup scripts copy
runtime artifacts privately; system libraries and runtimes are not replaced.
The benchmark image records its package versions. Building on another date or
architecture can yield different versions; report those differences.

### Installed baseline and comparison

Identify the installed 1.x guest kernel with a small probe. This private symlink
selects the installed crun's krun handler:

```sh
mkdir -p .cache/manual-baseline-probe
ln -s /usr/bin/crun .cache/manual-baseline-probe/krun
env -u LD_LIBRARY_PATH podman run --rm --network=host --pull=never \
  --runtime "$PWD/.cache/manual-baseline-probe/krun" \
  --annotation krun.cpus=2 --annotation krun.ram_mib=512 \
  "sha256:${TSI_BENCHMARK_ID#sha256:}" probe
```

Set `TSI_V1_KERNEL` to the probe's `kernel` value. Set `TSI_V1_LIBRARY` and
`TSI_V1_FIRMWARE` to the installed `.so.1` and matching `.so.5` paths; library
directories vary by distribution. Inspect `lscpu -e` to select disjoint server
and client CPU lists. Keep SMT siblings together and use comparable cores on
heterogeneous systems. Set `TSI_SERVER_CPUS` and `TSI_CLIENT_CPUS` accordingly.
The original x86 CPU lists are specific to that machine.

```sh
python3 tools/prepare-comparison.py --candidate-config .cache/release.toml \
  --image "sha256:${TSI_BENCHMARK_ID#sha256:}" \
  --baseline-libkrun "$TSI_V1_LIBRARY" \
  --baseline-firmware "$TSI_V1_FIRMWARE" \
  --baseline-kernel-prefix "$TSI_V1_KERNEL" \
  --server-cpus "$TSI_SERVER_CPUS" --client-cpus "$TSI_CLIENT_CPUS"

make check
python3 -m workload_tests doctor --config .cache/comparison.toml
```

Choose a fresh `TSI_RUN_LABEL`, such as a host name plus date. Run the commands
below separately: a nonzero functional exit must not prevent collection of the
comparison. Inspect the saved errors; the initial x86 baseline failed DNS,
while the candidate passed. Results on this host may differ.

```sh
python3 -m workload_tests run --config .cache/comparison.toml \
  --output "results/${TSI_RUN_LABEL}-functional"
```

```sh
python3 -m workload_tests bench --config .cache/comparison.toml \
  --functional-results "results/${TSI_RUN_LABEL}-functional/results.json" \
  --repetitions 7 --seconds 5 --warmup 2 \
  --output "results/${TSI_RUN_LABEL}-performance"
```

Each performance output directory must be new. Keep builds, image exports and
other loads outside the measurement window. Both VMs use two vCPUs and 512 MiB.
The benchmark exits nonzero for failed or unavailable profiles while retaining
valid measurements; do not count unavailable profiles as passes. Redis SET's
latency finding stays recorded, with investigation deferred and the optional
regression gate disabled by default.

### Results to retain

Retain both complete result directories and `.cache/comparison.toml`. They
contain the report, summary JSON, samples CSV, provenance, raw load-tool data,
library maps, CPU affinity, functional checks and cleanup results. Bring back
those directories for analysis, including failures. Compare 1.x/2.x within each
host before comparing relative changes across hosts.

Keep the immutable `.cache/stacks/` copies and exact image on the test host for
replay. Save the image after measurements if desired:

```sh
podman save --format oci-archive --output ".cache/${TSI_RUN_LABEL}-image.oci.tar" \
  "sha256:${TSI_BENCHMARK_ID#sha256:}"
```

## Native macOS

macOS is deferred for now. krunvm is the selected native HVF launcher and needs
its libkrun 2.0 port first, followed by suite integration. The Linux scripts
above do not implement native macOS execution.
