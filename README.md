# Podman/krun workload tests

Run unmodified applications through Podman → crun in krun mode → libkrun →
libkrunfw/Linux. The image also runs through native crun as a functional control.
Linux and libkrun retain their focused regression suites.

| Workload | Functional checks |
| --- | --- |
| Nginx | IPv4/IPv6 HTTP, keepalive, 64 requests across 16 workers, two replacements on the same port |
| Redis | IPv4/IPv6, pipelining, binary values, 66 clients across 16 workers |
| dnsmasq | Wildcard UDP/TCP, IPv4/IPv6, 160-record answers, truncation/TCP retry, 48 queries across 16 workers |
| nginx-proxy | Host requests through the guest to a controlled upstream, including concurrent progress, idle connection reuse and recovery after close |
| dnsmasq-forward | Uncached queries through the guest to a host DNS fixture, concurrent IPv4/IPv6 clients, and UDP truncation followed by TCP retry |
| skopeo | Guest copy from a private TLS registry to a fresh OCI layout, verification of the manifest and both layer digests |

Every container first runs stock curl against an independent host fixture and
validates a unique response. A launcher reports kernel, TSI configuration,
interfaces and package-manifest hash, then execs the stock server. A krun run
must use the expected guest kernel, automatic TSI hijacking and no attached NIC. The init-created dummy0 interface
is allowed alongside loopback.
Actual host process library mappings must match the configured libraries.

## Automated setup and run

```sh
python3 tools/host-tests.py all --name my-host
```

This builds from local source checkouts, downloads the configured kernel,
prepares native images and both library stacks, discovers the baseline kernel, and runs functionality followed
by performance tests. See [AUTOMATION.md](AUTOMATION.md) for prerequisites,
reuse options, quick validation, exit codes and transferable results bundles.
macOS is deferred pending the krunvm libkrun 2.0 port.

## Run

Python 3.11+, Podman, KVM access, compatible crun/krun and matching libkrun/fw
are required. The registry fixture uses host OpenSSL to generate a one-run
certificate, and the guest trusts it only for that copy. There are no Python
runtime dependencies.

```sh
python3 -m workload_tests list
python3 -m unittest discover -s tests -v
python3 -m workload_tests doctor --config .cache/local.toml
python3 -m workload_tests run --config .cache/local.toml --output results/my-run
```

Build the workload image in your normal Podman store, then configure the exact
image ID printed by `podman image inspect --format '{{.Id}}' localhost/krun-workloads:dev`:

```sh
podman build --pull=never -t localhost/krun-workloads:dev -f images/Containerfile images
python3 tools/prepare-local.py --image IMAGE_CONTENT_ID \
  --crun /path/to/crun --libkrun /path/to/libkrun.so.2 \
  --init /path/to/libkrun_init.so.0.1.0 --firmware /path/to/libkrunfw.so.6.0.0 \
  --guest-kernel-prefix 7.3.1 --source crun=/path/to/crun-checkout \
  --source libkrun=/path/to/libkrun-checkout --source linux=/path/to/linux-checkout
```

The setup script stages immutable copies under a content-derived directory, so
rebuilding a runtime cannot alter a live test. It does not install anything or
change Podman's storage configuration. Include additional `--source` entries
for other component repositories. Preserve the image with `podman save` for
replay after it is removed from the local store.

Repeat `--stack` or `--workload` to select cases. Rebuild the image
for the upstream workloads so it has the current entry point and skopeo.
The registry fixture records manifest and blob requests from the guest.

Use a new output directory for each run. Missing prerequisites, failed
checks and errors cleaning up the run's containers fail the test.
Local setup uses the user's ordinary Podman storage, as requested. Libraries
and the runtime wrapper stay in `.cache/`; system runtimes are not replaced.
Only containers created by this run are removed. Workload images are retained.

## Local crun port

The initial libkrun 2 port is in `/home/slp/src/crun`, branch
`wip/libkrun-2`, commit `dd04d6c5`, on upstream base
`73547f5a297325ad4c697d466ca5045904b1902b`. It has not been published.
With the recursive crun submodules and development dependencies installed:

```sh
./autogen.sh
./configure --with-libkrun CPPFLAGS=-I/path/to/libkrun/include
make -j8
make check
```

Build libkrun through its Makefile (`make debug` for this development
profile), and supply matching ABI 6 firmware with the TSIv4 kernel.
The setup script copies the real crun executable and invokes its `krun`
symlink to select VM execution. It needs no system runtime installation.
For a fresh image store, pull the exact base digest from the Containerfile
before the `--pull=never` image build. Builds use the ordinary native runtime.

## Reproducibility and scope

The Containerfile pins its base digest. Build and retain the workload image,
then configure its exact `sha256:` content ID. Mutable tags are rejected for
execution. Package versions are recorded in the image. Rebuilding packages can
produce a different image, which must be locked as a new artifact. Export images
used for comparisons rather than assuming a later package installation matches.

Results include image and host metadata, runtime/library hashes, source revisions
and dirty-diff hashes. Each case saves commands, inspection, logs, library maps,
cleanup actions and JSON results. Keep credentials out of test configuration.

The initial profile uses **rootless Podman with host networking**. Application
ports are chosen by the suite with no `-p` declarations or guest NIC, exercising
implicit TSI publication. Pasta/bridge forwarding, rootful execution, other host
architectures and firmware variants are separate goals. Native crun is a
functional/overhead reference. Regression comparisons should use compatible
known-good and candidate krun stacks.

The [performance profile](PERFORMANCE.md) uses stock load tools, separate
setup/warmup, repeated alternating stack runs, CPU affinity, raw samples and
paired comparisons. Optional regression gates need dedicated-runner noise
calibration. Ordinary functional-case durations are not benchmarks.

The local crun port preserves its 1.x build path. Its initial 2.0 path supports
normal TSI VMs and constructs TAP/passt devices when the library provides the
needed symbols. GPU and SEV/Nitro variants are explicitly rejected pending their
integration; they are not silently run as ordinary VMs.

DNS uses a 4096-byte EDNS limit to exercise large UDP replies. Queries without
EDNS still verify truncation and TCP retry. The unassigned 127.0.0.2 alias is
used for UDP wildcard checks: stock dnsmasq rejects TCP to that alias even under
native crun. TCP checks use 127.0.0.1 and ::1.


The first successful local stack is recorded in
[baselines/2026-11-09-local.json](baselines/2026-11-09-local.json).
All nine native/default/strict application combinations passed. The baseline
records suite revision `a2e700dd78db283399d6922d93fd7000d5052deb`. The same
source tree is available at `5e40f3464b34ce3bf7432d996bd8b2f2d3833330`.
The original and fixed DNS failure evidence stays in local `results/`.
The exact image is saved in `.cache/workload-image-0ff9455d3596.oci.tar`.

The first [1.x versus 2.x performance and functionality report](reports/2026-11-09-libkrun1-vs2.md)
records seven paired runs and preserves the unavailable baseline DNS results.

For operator-run comparisons on other hosts, see [manual runs](MANUAL-RUNS.md).
