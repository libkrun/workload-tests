# Performance comparisons

Build the candidate with `make` in libkrun. The earlier `make debug` artifact is
for functional diagnosis; compare optimized builds for performance. Keep each
runtime/host/init/firmware pair separate. This compares complete installed and
candidate stacks: their kernel, TSI, init and runtime implementations differ.

The Linux runner measures these profiles against unmodified servers:

| Profile | Load |
| --- | --- |
| HTTP small | wrk, 16 persistent connections, two threads, exact small-body checks |
| HTTP 1 MiB | wrk, same connections, bulk-body preflight and per-response size/prefix checks |
| nginx reverse proxy, small and 1 MiB | Same wrk profiles through guest nginx to a host HTTP fixture, with upstream request/byte counts and socket error checks |
| Redis SET / GET | redis-benchmark, 16 clients, pipeline 16, 256-byte values, 2M commands |
| DNS UDP / TCP | dnsperf, eight clients, two threads, 16 outstanding queries |

Every profile has preflight/postflight content checks. Lost queries, HTTP socket
errors and malformed tool output fail the sample. A native control showed that
dnsmasq's 100-query TCP connection limit causes losses with unbounded dnsperf
connections; the TCP profile retires connections after 50 queries. Neither
application is patched. DNS error codes and loss must be zero.

## Prepare and run

Use [the automated workflow](AUTOMATION.md) to build, stage, probe and execute
both stages locally. The commands below remain useful for individual steps.

First build the ordinary workload image and stage the optimized candidate with
`tools/prepare-local.py`, as described in README.md. Use a separate config such
as `.cache/release.toml`. Build the benchmark image from that exact local image:

```sh
podman --runtime /usr/bin/crun build --pull=never \
  --build-arg WORKLOAD_IMAGE=sha256:WORKLOAD_CONTENT_ID \
  -f images/Containerfile.bench -t localhost/krun-workloads:bench images
podman image inspect --format '{{.Id}}' localhost/krun-workloads:bench
python3 tools/prepare-comparison.py --candidate-config .cache/release.toml \
  --image sha256:BENCHMARK_CONTENT_ID \
  --baseline-libkrun /usr/lib64/libkrun.so.1 \
  --baseline-firmware /usr/lib64/libkrunfw.so.5 \
  --baseline-kernel-prefix ACTUAL_INSTALLED_GUEST_KERNEL \
  --server-cpus SERVER_CPU_LIST --client-cpus CLIENT_CPU_LIST
python3 -m workload_tests run --config .cache/comparison.toml \
  --output results/FUNCTIONAL_LABEL
python3 -m workload_tests bench --config .cache/comparison.toml \
  --functional-results results/FUNCTIONAL_LABEL/results.json \
  --repetitions 7 --seconds 5 --warmup 2 --output results/PERFORMANCE_LABEL
```

Use the kernel reported by a `probe` run of the installed stack. Baseline runtime
and DSOs are copied byte-for-byte into a content-derived private directory;
original filenames, hashes and RPM versions are retained. Nothing is installed
system-wide. The benchmark image includes its load tools; both stacks use the
same image and application package versions. Preserve exact images with
`podman save`; image builds are outside measurements.

Select disjoint CPU lists suitable for the host topology. Keep all SMT siblings
of a physical core on the same side. Taskset constrains all VMM threads after
readiness and each load process; every VMM thread's allowed CPUs are verified. This works
without rootless cgroup cpuset delegation. CPU pinning is optional; omitting it
must be disclosed in comparisons. Default VM resources are two vCPUs and 512 MiB.

The load generator is a separate native container. Each stack/round gets a new
server. Order alternates AB/BA per workload. HTTP and DNS warm up for two seconds
and measure for five by default; Redis repeats warmup batches for at least two
seconds and measures a fixed two million commands. Server logging is reduced
equally in the performance profile. No other workload runs concurrently.

Setup, warmup, artifact collection and correctness checks are outside steady-state
tool timing. Create-to-ready is reported separately and includes Podman, guest
boot/init, outgoing curl and readiness verification. Startup uses default host
affinity: the OCI runtime resets inherited affinity, so steady-state pinning is
applied after readiness. Caches are warm. CPU and
memory come from the owned cgroups; GNU time records load-process peak RSS.
Server memory is current cgroup usage, not a per-request allocation or peak.

Output includes raw tool commands/stdout/stderr, every warmup iteration, client
versions, kernel/TSI/interface probes, actual DSO maps, affinity proof, host power/
load state, cgroup resource snapshots, CSV samples, JSON summaries and Markdown.
All failures remain visible. The command exits nonzero for any unavailable or
failed performance profile, while still producing the other valid measurements.
For a baseline with known unsupported DNS publication, that nonzero exit is
expected and must not be described as an entirely passing run.

Select the two reverse-proxy profiles with `--workload nginx-proxy`.
Each stack must first pass the functional reverse-proxy workload. Supply
`--functional-results` from the same locked image and stacks or let the
benchmark run its own functional preflight. A failed or missing prerequisite
produces unavailable samples. The reverse-proxy cases use a single nginx
worker and a controlled host fixture. The timings include both directions
through TSI and the upstream fixture's processing. Each phase has its own
upstream counters. A sample must account for every completed response with
matching bytes and zero socket errors in the load tool. The upstream
records up to one abandoned response per load connection when wrk stops.

The `skopeo` and `dnsmasq-forward` cases are functional workloads.

## Interpretation and gates

Summaries give medians, ranges, MAD/CV, per-run latency percentiles and paired
bootstrap intervals. The fixed-seed bootstrap resamples complete AB/BA pairs.
The median of per-run p95 values is **not** a pooled p95. Redis latency reflects
pipelined batches; HTTP is closed-loop at 16 connections. DNS reports mean and
standard deviation rather than a tail percentile. HTTP bulk rates use 1 MiB of
application data per completed request.

A regression candidate needs its paired interval to exceed the larger of 5%
and three times baseline MAD/median in the adverse direction. Both throughput
and latency are checked. Set `benchmark.fail_on_regression = true` to fail a
comparison for those candidates; this defaults false for initial calibration.
This rule needs validation on a quiet dedicated runner before it is a release
gate. Seven pairs on a laptop with normal power management are exploratory.
Noisy or incomplete samples must not be silently removed or changed to zeros.

## Other hosts

See [manual runs](MANUAL-RUNS.md) for target-host setup, baseline probing and
result collection. The user will execute the other hosts manually.

Linux aarch64 can use this KVM/Podman runner after building matching libraries,
firmware and images for that architecture. Override the ordinary Containerfile's
`BASE_IMAGE` with the appropriate locked native-architecture digest and choose
CPU lists for that host. Compare 1.x/2.x on each host independently.

macOS is deferred. The selected native launcher is krunvm, which first needs
its libkrun 2.0 port and subsequent suite integration. The user will run other
hosts manually. Current measurements are Linux x86_64 only; Windows and SEV/TDX
remain excluded for this phase.
