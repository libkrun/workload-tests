# Automated Linux setup and comparison

Run the setup and both test stages with one command:

```sh
python3 tools/host-tests.py all --name my-host
```

This runs locally on Linux x86_64 or aarch64. The user will execute other hosts
manually. macOS is deferred; krunvm needs its libkrun 2.0 port first. Redis SET
latency investigation remains deferred, with its existing measurements retained.

## Inputs

Have the three local Git checkouts under `~/src`: `libkrun`, `libkrunfw`
and `crun`. A Linux checkout is only needed with `--local-kernel`. They must already be on the desired TSIv4/libkrun 2 branches, with
tracked changes committed. Untracked notes/build files are allowed. Initialize
crun's recursive submodules at their recorded revisions before setup. Override
the common parent with `--source-root /path/to/sources`.

The normal libkrun 2 / libkrunfw 6 ABI pair is supported. The installed baseline
needs libkrun `.so.1`, matching libkrunfw `.so.5`, and crun with `+LIBKRUN`.
The script finds the libraries through ldconfig/common library directories.
Override locations with `--baseline-crun`, `--baseline-libkrun` and
`--baseline-firmware` if necessary.

Host prerequisites are Python 3.11+, rootless Podman, `/dev/kvm` access, Git,
tar, util-linux and binutils. Source builds also need the repositories' normal
Rust/C/kernel/autotools dependencies. Missing prerequisites produce an error
with retained logs; the script does not install host packages or update source
branches. Application and load-tool packages are installed inside images.
The skopeo workload uses host OpenSSL for its local registry certificate.

## What setup does

1. Checks platform, prerequisites, source revisions, baseline artifacts and ABI.
2. Builds firmware in a new isolated directory, downloading the kernel from
   libkrunfw's configured `KERNEL_REMOTE` by default. An unpublished/pre-release
   kernel download is an accepted dependency. Records the URL and archive hash. Builds
   libkrun's release outputs and crun's 2.x API path in their local checkouts.
3. Resolves a native Debian 13 base, then pins its local content ID for the image
   build. Builds ordinary and benchmark images in the user's normal Podman store.
4. Uses the existing staging helpers to copy both stacks immutably. Verifies
   native ELF architecture, core/firmware SONAMEs and required load tools.
5. Probes both VMs, discovering the installed kernel automatically and checking
   the candidate kernel, TSI hijacking and absence of a hardware guest NIC.
6. Records artifact/config hashes, source/build commands, probe data and CPU
   groups in `.cache/environments/NAME/setup.json` plus a ready comparison config.

No system installation, source checkout/reset, storage override or global
container cleanup occurs. Source builds update normal build outputs in the
local libkrun/crun checkouts. Each setup name must be new. Failed setup is
retained with `status: failed`; incomplete environments cannot be run.

Automatic CPU selection keeps SMT siblings together and uses one reported CPU
capacity class. It chooses two physical cores for the server and two for the
client when possible; otherwise it records an unpinned run. Inspect the printed
selection or provide both `--server-cpus` and `--client-cpus`. `--unpinned`
explicitly disables pinning. Steady-state affinity is applied after readiness;
startup retains default affinity.

## Setup and execution separately

```sh
python3 tools/host-tests.py setup --name my-host --jobs 8
python3 tools/host-tests.py run .cache/environments/my-host
```

Each run gets a fresh directory under `results/`; specify `--output` to choose
one. Source revisions, staged artifacts and configuration must still match the
prepared environment. Create a fresh setup after changing source revisions.
A checkout-wide lock prevents overlapping managed setup/benchmark operations.

Existing release binaries, firmware and images can be reused:

```sh
python3 tools/host-tests.py all --name my-host-reuse --skip-build \
  --firmware /path/to/libkrunfw.so.6.0.0 \
  --benchmark-image sha256:EXACT_NATIVE_IMAGE_CONTENT_ID
```

`--skip-build` uses libkrun/init under the source checkout's `target/release/`
and the crun binary in its checkout. `--firmware` skips firmware rebuilding even
when the other components are rebuilt. Without that option, `--skip-build` uses
the normal firmware artifact in the libkrunfw checkout. The benchmark image must
contain this suite's entrypoint and load tools, and match the host architecture.

The default firmware build needs the configured kernel URL to be reachable.
Override it with `--kernel-url URL` for another archive with the layout expected
by libkrunfw. Downloads use curl with HTTP failures checked. To package a local
committed `SOURCE_ROOT/linux` checkout instead, use `--local-kernel`. These two
options are mutually exclusive and apply when firmware is being built.

Use `--base-image` to choose another Debian 13 reference/digest for a fresh
image build. The default is resolved on the native host and recorded before
building; it does not reuse the Containerfile's x86-only default digest.

For a short validation run:

```sh
python3 tools/host-tests.py run .cache/environments/my-host --quick
```

Quick mode uses three pairs, one-second HTTP/DNS samples and warmup, and 20,000
Redis commands. It validates setup and execution, not a performance baseline.
Normal runs use seven pairs, five-second HTTP/DNS samples, two-second warmup
and two million Redis commands. Override these with `--repetitions`, `--seconds`,
`--warmup` and `--redis-requests`. Repeat `--workload nginx` / `redis` / `dnsmasq`
to select the same subset for both functional and performance testing.

## Results and exit status

The functional stage always runs first. Its ordinary test failures are retained
and the performance stage still runs. Missing infrastructure/results abort the
workflow instead of inventing a successful comparison. Final matrix checks
reject empty, duplicate or incomplete passing results.

| Exit | Meaning |
| --- | --- |
| 0 | Both stages completed with every selected profile passing |
| 1 | Comparison completed with failed/unavailable profiles; inspect the report |
| 2 | Setup or infrastructure error; inspect state and logs |
| 130 | Interrupted; partial state/logs retained |

The original 1.x baseline fails this suite's DNS profile, so exit 1 is an
expected possible result, not an automatic setup failure. Every such failure
remains in `host-results.json` and the underlying reports.

Each completed run contains `functional/`, `performance/`, `environment.json`,
`comparison.toml`, orchestration logs and `host-results.json`. A `.tar.gz` beside
that directory packages the complete results for transfer back for analysis.
Keep the prepared environment and exact images on the test host for replay.
Setup/build logs remain in `.cache/environments/NAME/logs/`.

See [PERFORMANCE.md](PERFORMANCE.md) for measurement interpretation. The original
long-form [manual instructions](MANUAL-RUNS.md) remain available for individual
steps. No native macOS or aarch64 execution is claimed by local x86 validation.
