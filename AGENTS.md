# Codex guidance

This suite runs stock applications through rootless Podman, crun, libkrun,
and libkrunfw/Linux. Native crun provides the functional control. The harness
uses Python 3.11 or newer and the standard library.

## Where to work

- `workload_tests/cli.py` handles workload selection, Podman execution, and
  runtime verification. Application checks and host fixtures live in
  `checks.py`, `protocols.py`, `upstreams.py`, and `registry.py` in that package.
- `workload_tests/benchmark.py` runs load profiles. `statistics.py` and
  `report.py` handle paired comparisons and reporting in the same package.
- `images/` contains the workload and benchmark images and the guest entry
  point. `tools/host-tests.py` is the entry point for Linux setup and orchestration
  in `workload_tests/host_environment.py`.

## Validation

- Run `make check` from the repository root for unit tests and Python compilation.
  Run `make list` to check the workload list. Both commands work without a
  configured Podman or KVM environment.
- For an integration run, use a prepared Linux host with rootless Podman, KVM
  access, and compatible runtime and firmware artifacts. Use `doctor` to check
  the config and select the affected stack and workload with `--stack` and
  `--workload`. [Setup and run commands](README.md#run)
- Run functional checks before benchmarks. Report which stacks and profiles ran
  and retain failed or unavailable cases in the results. [Host automation](AUTOMATION.md)
  and [performance methodology](PERFORMANCE.md).

## Workload conventions

- Keep the applications stock and verify response contents as well as readiness.
  Preserve the native control, guest kernel and TSI checks, and verification of
  the libraries actually loaded by the runtime.
- Use the user's normal Podman store, the locked image content ID, and staged
  runtime artifacts. Use a fresh output directory for each run and clean up only
  containers owned by that run.
- Keep generated configs, staged binaries, and raw run output in the ignored
  `.cache/` and `results/` directories. Preserve the recorded provenance for
  checked-in baselines and reports.

## Commits

Wrap commit message bodies at 72 columns.
