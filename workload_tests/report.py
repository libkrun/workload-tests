# SPDX-License-Identifier: Apache-2.0
"""Write inspectable JSON and Markdown comparisons without pooling run percentiles."""
import csv
import json

from .statistics import compare, summarize


def write_report(output, samples, cases, settings, repetitions):
    baseline, candidate = settings['baseline'], settings['candidate']
    report = {'schema_version': 1, 'baseline': baseline, 'candidate': candidate,
              'repetitions': repetitions, 'profiles': {}, 'startup': {},
              'classification': 'local exploratory whole-stack comparison; not a release performance gate'}
    functional = output / 'functional-results.json'
    if functional.exists():
        report['functionality'] = json.loads(functional.read_text())
    lines = ['# libkrun workload performance comparison', '',
             f'Baseline: **{baseline}**. Candidate: **{candidate}**. {repetitions} alternating paired runs.', '',
             'Same application/client image and VM budgets; optimized candidate. Kernel, init and runtime differ.',
             'Steady-state timings exclude container setup, functional preflight and warmup. Startup is separate.',
             'Loopback host/guest networking with implicit TSI publication. No Windows or SEV/TDX tests.', '',
             '| Profile | 1.x median rate | 2.x median rate | Change | Paired change 95% interval | 1.x / 2.x p95 ms |',
             '| --- | ---: | ---: | ---: | ---: | ---: |']
    if 'functionality' in report:
        table = ['', '## Functionality', '', '| Workload | 1.x | 2.x |', '| --- | --- | --- |']
        checks = report['functionality']['results']
        for workload in sorted({row['workload'] for row in checks}):
            states = [next((row['status'] for row in checks if row['stack'] == name
                            and row['workload'] == workload), 'unavailable') for name in [baseline, candidate]]
            table.append(f'| {workload} | {states[0]} | {states[1]} |')
        lines[7:7] = [*table, '', '## Performance', '']
    for profile in sorted({row['profile'] for row in samples}):
        rows = {name: sorted([row for row in samples if row['profile'] == profile and row['stack'] == name],
                             key=lambda row: row['round']) for name in [baseline, candidate]}
        data = {name: {'passed': sum(row['status'] == 'passed' for row in selected),
                       'failed': [row for row in selected if row['status'] != 'passed']}
                for name, selected in rows.items()}
        report['profiles'][profile] = data
        complete = all(len(selected) == repetitions and all(row['status'] == 'passed' for row in selected)
                       for selected in rows.values())
        for name, selected in rows.items():
            valid = [row for row in selected if row['status'] == 'passed']
            if valid:
                data[name]['metrics'] = {}
                for metric in valid[0]['metrics']:
                    values = [row['metrics'][metric] for row in valid if metric in row['metrics']]
                    if values and all(value > 0 for value in values):
                        data[name]['metrics'][metric] = summarize(values)
        if complete:
            comp = compare([row['metrics']['requests_per_second'] for row in rows[baseline]],
                           [row['metrics']['requests_per_second'] for row in rows[candidate]])
            data['throughput_comparison'] = comp
            latency = 'p95_ms' if 'p95_ms' in rows[baseline][0]['metrics'] else 'mean_ms'
            if all(latency in row['metrics'] and row['metrics'][latency] > 0
                   for selected in rows.values() for row in selected):
                data['latency_comparison'] = compare([row['metrics'][latency] for row in rows[baseline]],
                                                     [row['metrics'][latency] for row in rows[candidate]], False)
                data['latency_metric'] = latency
            lo, hi = comp['paired_bootstrap_95_percent']
            p95 = []
            for name in [baseline, candidate]:
                p95.append(f"{data[name]['metrics']['p95_ms']['median']:.3f}" if 'p95_ms' in data[name]['metrics'] else 'n/a')
            unit = 'MiB/s' if profile == 'http-1mib' else 'ops/s' if profile.startswith('redis-') else 'req/s'
            lines.append(f"| {profile} ({unit}) | {comp['baseline']['median']:,.0f} | {comp['candidate']['median']:,.0f} | "
                         f"{comp['median_change_percent']:+.1f}% | [{lo:+.1f}%, {hi:+.1f}%] | {' / '.join(p95)} |")
        else:
            text = []
            for name in [baseline, candidate]:
                metrics = data[name].get('metrics', {}).get('requests_per_second')
                text.append(f"{metrics['median']:,.0f} ({data[name]['passed']}/{repetitions})" if metrics else 'unavailable')
            lines.append(f'| {profile} | {text[0]} | {text[1]} | no valid comparison | — | — |')
    lines += ['', 'HTTP MiB/s, per-run latency percentiles, cgroup CPU/memory, load state and errors are in `summary.json` and raw samples.',
              'Reported p95 is the median of per-run p95 values, not a pooled percentile. DNS provides mean/stdev latency instead.', '',
              '| Workload | 1.x create-to-ready ms | 2.x create-to-ready ms | Change |',
              '| --- | ---: | ---: | ---: |']
    for workload in sorted({case['workload'] for case in cases}):
        selected = {name: sorted([case for case in cases if case['stack'] == name and case['workload'] == workload
                                  and case['status'] == 'passed'], key=lambda row: row['round'])
                    for name in [baseline, candidate]}
        if all(len(rows) == repetitions for rows in selected.values()):
            comp = compare([row['launch_to_ready_seconds'] * 1000 for row in selected[baseline]],
                           [row['launch_to_ready_seconds'] * 1000 for row in selected[candidate]], False)
            report['startup'][workload] = comp
            lines.append(f"| {workload} | {comp['baseline']['median']:.1f} | {comp['candidate']['median']:.1f} | {comp['median_change_percent']:+.1f}% |")
    lines += ['', 'Create-to-ready includes Podman, kernel/init, the outgoing curl check and readiness verification; warm page caches.', '',
              'Startup uses default host affinity. Steady-state VMM threads are pinned and verified after readiness; the OCI runtime resets inherited affinity.',
              'DNS readiness uses TCP so UDP publication failure remains a separate explicit result.',
              f"Redis uses 16 connections, pipeline depth 16, fixed 256-byte values and {settings.get('redis_requests', 2000000):,} commands per measured sample.",
              'DNS TCP retires connections after 50 queries, before stock dnsmasq closes them at 100; native/TSI controls verify zero loss.',
              'HTTP uses 16 connections and two client threads. Latency is closed-loop; Redis latency reflects pipelined batches.', '',
              f'The bootstrap interval resamples complete AB/BA pairs with a fixed seed. {repetitions} pairs give limited precision.',
              'Regression candidates use a noise threshold of max(5%, 3 × baseline MAD / median) and the paired interval.',
              'The current host is shared, with normal power management; results are exploratory, not dedicated-runner release gates.',
              'Failed and missing samples remain failures/unavailable; they are never converted to zero throughput or successful skips.', '',
              '## Errors / unavailable samples', '']
    for row in samples:
        if row['status'] != 'passed':
            error = row.get('error', 'failed')
            if isinstance(error, list):
                error = '; '.join(item.get('message', str(item)) for item in error)
            lines.append(f"- {row['stack']}/{row['profile']}, round {row['round'] + 1}: {error}")
    lines += ['', '## Regression candidates', '']
    flagged = []
    for profile, data in report['profiles'].items():
        for label in ['throughput_comparison', 'latency_comparison']:
            metric = data.get(label, {})
            if metric.get('regression_candidate'):
                flagged.append({'profile': profile, 'metric': label,
                                'change_percent': metric['median_change_percent'],
                                'noise_threshold_percent': metric['noise_threshold_percent']})
                lines.append(f"- {profile}: {label.removesuffix('_comparison')} {metric['median_change_percent']:+.1f}% "
                             f"(noise threshold {metric['noise_threshold_percent']:.1f}%).")
    report['regression_candidates'] = flagged
    if not flagged:
        lines.append('None flagged by this exploratory heuristic.')
    (output / 'summary.json').write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    (output / 'report.md').write_text('\n'.join(lines) + '\n')
    with (output / 'samples.csv').open('w', newline='') as stream:
        fields = ['stack', 'workload', 'profile', 'round', 'status', 'requests_per_second', 'mib_per_second',
                  'p50_ms', 'p95_ms', 'p99_ms', 'mean_ms', 'server_cpu_cores', 'client_cpu_cores',
                  'server_memory_mib', 'client_peak_rss_mib', 'client_tool_cpu_seconds', 'error']
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for row in samples:
            writer.writerow({**row, **row.get('metrics', {})})
    print(f'Performance report: {output / "report.md"}', flush=True)
    return report
