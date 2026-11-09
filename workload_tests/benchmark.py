# SPDX-License-Identifier: Apache-2.0
"""Run stock load tools from an independent native container."""
import csv
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import socket
import time
import uuid

from .checks import http_check, redis_client, require
from .cli import ROOT, WORKLOADS, command, dump, run_case
from .protocols import dns_query, redis_reply, redis_request


HTTP_CONNECTIONS = 16


def parse_wrk(text):
    lines = [line[len("KRUN_BENCH "):] for line in text.splitlines() if line.startswith("KRUN_BENCH ")]
    require(len(lines) == 1, "Missing or duplicate wrk result")
    data = json.loads(lines[0])
    require(data["errors"] == 0 and data["bad_responses"] == 0, f"HTTP benchmark errors: {data}")
    require(data["requests"] > 0 and data["duration_us"] > 0, "Empty HTTP benchmark")
    return {"requests_per_second": data["requests"] * 1e6 / data["duration_us"],
            "mib_per_second": data["bytes"] * 1e6 / data["duration_us"] / 1048576,
            "p50_ms": data["p50_us"] / 1000, "p95_ms": data["p95_us"] / 1000,
            "p99_ms": data["p99_us"] / 1000, "requests": data["requests"],
            "seconds": data["duration_us"] / 1e6}


def parse_redis(text):
    rows = [row for row in csv.reader(io.StringIO(text)) if len(row) >= 7 and row[0] != "test"]
    require(len(rows) == 1, "Expected one redis-benchmark CSV result")
    _, rate, average, minimum, p50, p95, p99, *_ = rows[0]
    values = list(map(float, [rate, average, minimum, p50, p95, p99]))
    require(all(math.isfinite(v) and v >= 0 for v in values) and values[0] > 0,
            "Invalid redis-benchmark result")
    return dict(zip(["requests_per_second", "mean_ms", "minimum_ms", "p50_ms", "p95_ms", "p99_ms"], values))


def parse_dns(text):
    def number(label):
        match = re.search(r"^\s*" + re.escape(label) + r"\s*:\s*([\d.]+)", text, re.MULTILINE)
        require(match is not None, f"Missing DNS statistic: {label}")
        return float(match[1])
    sent, completed, lost = [number(label) for label in ("Queries sent", "Queries completed", "Queries lost")]
    require(sent > 0 and completed == sent and lost == 0, "DNS benchmark has incomplete/lost queries")
    codes = re.search(r"Response codes:\s*([^\n]+)", text)
    require(codes and re.fullmatch(r"NOERROR\s+\d+\s+\(100\.00%\)\s*", codes[1]),
            "DNS benchmark has error replies")
    return {"requests_per_second": number("Queries per second"), "requests": completed,
            "mean_ms": number("Average Latency (s)") * 1000,
            "latency_stdev_ms": number("Latency StdDev (s)") * 1000,
            "seconds": number("Run time (s)")}


def resources(pid):
    data = {}
    try:
        group = next(line[3:] for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines()
                     if line.startswith("0::"))
        directory = Path('/sys/fs/cgroup') / group.lstrip('/')
        data["cgroup"] = str(directory)
        usage = dict(line.split() for line in (directory / 'cpu.stat').read_text().splitlines())
        data["cpu_seconds"] = int(usage['usage_usec']) / 1e6
        data["memory_mib"] = int((directory / 'memory.current').read_text()) / 1048576
    except (OSError, StopIteration, KeyError, ValueError) as error:
        data["unavailable"] = str(error)
    return data


def host_state():
    data = {"load_average": os.getloadavg(), "available_cpus": sorted(os.sched_getaffinity(0))}
    for label, path in {"governor": '/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor',
                        "boost": '/sys/devices/system/cpu/cpufreq/boost',
                        "cpu0_khz": '/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq'}.items():
        try:
            data[label] = Path(path).read_text().strip()
        except OSError:
            pass
    return data


def cpu_set(value):
    result = set()
    for part in value.split(','):
        ends = part.split('-')
        result.update(range(int(ends[0]), int(ends[-1]) + 1))
    return result


def profiles(workload):
    return {'nginx': ['http-small', 'http-1mib'],
            'nginx-proxy': ['http-proxy-small', 'http-proxy-1mib'],
            'redis': ['redis-set', 'redis-get'],
            'dnsmasq': ['dns-udp', 'dns-tcp']}.get(workload, [])


def preflight(profile, port, token):
    if profile.startswith('http-'):
        http_check('127.0.0.1', port, token, repeated=2)
        if profile.endswith('-1mib'):
            import http.client
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
            try:
                connection.request('GET', '/bulk.bin')
                reply = connection.getresponse()
                expected = (token.encode() * (1048576 // len(token) + 1))[:1048576]
                require(reply.status == 200 and reply.read() == expected, 'Bulk HTTP data mismatch')
            finally:
                connection.close()
    elif profile.startswith('redis-'):
        redis_client('127.0.0.1', port, token, 1000)
        with socket.create_connection(('127.0.0.1', port), timeout=3) as client:
            with client.makefile('rb') as stream:
                value = b'x' * 256
                client.sendall(redis_request('SET', 'krun-benchmark', value)
                               + redis_request('GET', 'krun-benchmark'))
                require(redis_reply(stream) == b'OK' and redis_reply(stream) == value,
                        'Redis benchmark key does not contain the expected payload')
    else:
        tc, addresses = dns_query('127.0.0.1', port, tcp=profile == 'dns-tcp')
        require(not tc and addresses == {'192.0.2.42'}, 'DNS preflight data mismatch')


def tool_args(profile, port, token, seconds, requests, phase=None):
    if profile.startswith('http-'):
        large = profile.endswith('-1mib')
        path = 'bulk.bin' if large else 'index.html'
        if phase is not None:
            path += f'?phase={phase}'
        return ['wrk', '-t2', f'-c{HTTP_CONNECTIONS}', '-d' + str(seconds) + 's', '--latency', '--timeout', '2s',
                '-s', '/http-bench.lua', f'http://127.0.0.1:{port}/{path}', '--',
                str(1048576 if large else len(token)), token], parse_wrk
    if profile.startswith('redis-'):
        command = [profile.removeprefix('redis-').upper(), 'krun-benchmark']
        if profile == 'redis-set':
            command.append('x' * 256)
        return ['redis-benchmark', '-h', '127.0.0.1', '-p', str(port), '-c', '16',
                '--threads', '2', '-P', '16', '-n', str(requests), '-d', '256',
                '--csv', *command], parse_redis
    extra = ['-O', 'num-queries-per-conn=50'] if profile == 'dns-tcp' else []
    return ['dnsperf', '-s', '127.0.0.1', '-p', str(port), '-d', '/dns-queries.txt',
            '-m', profile.removeprefix('dns-'), '-c', '8', '-T', '2', '-q', '16',
            '-t', '1', '-l', str(seconds), *extra], parse_dns


def verify_upstream(fixture, path, completed):
    counts = fixture.counters(path)
    response_bytes = len(fixture.bodies[path.partition('?')[0]])
    require(counts['responses'] >= completed
            and counts['requests'] >= counts['responses'] + counts['abandoned']
            and counts['bytes'] == counts['responses'] * response_bytes
            and counts['write_errors'] == 0
            and counts['abandoned'] <= HTTP_CONNECTIONS,
            f'Upstream counters do not account for {completed} HTTP responses: {counts}')
    return counts


def run_benchmarks(podman, config, stacks, metadata, output, args, functional=None):
    from .report import write_report

    workloads = [name for name in args.workload or WORKLOADS if profiles(name)]
    require(args.repetitions >= 3 and args.seconds >= 1 and args.warmup >= 1,
            'Need >=3 repetitions, positive duration and warmup')
    settings = config.get('benchmark', {})
    require(settings.get('baseline') in stacks and settings.get('candidate') in stacks,
            'Configure benchmark.baseline and benchmark.candidate')
    if not workloads:
        dump(output / 'samples.json', [])
        dump(output / 'server-cases.json', [])
        write_report(output, [], [], settings, args.repetitions)
        return 0

    for label in ['server_cpus', 'client_cpus']:
        if settings.get(label):
            require(cpu_set(settings[label]) <= os.sched_getaffinity(0), f'Unavailable {label}')
    if settings.get('server_cpus') and settings.get('client_cpus'):
        require(not cpu_set(settings['server_cpus']) & cpu_set(settings['client_cpus']),
                'Server and client CPU sets must be disjoint')
    image = config['image']
    client = 'krun-workload-loadgen-' + uuid.uuid4().hex
    client_runtime = settings['client_runtime']
    client_args = ['run', '--detach', '--name', client, '--pull=never', '--network=host',
                   '--runtime', client_runtime, '--entrypoint', 'sleep']
    client_args += [image, 'infinity']
    samples = []
    cases = []
    permanent_failures = {}
    dump(output / 'benchmark-settings.json', {**settings, 'repetitions': args.repetitions,
         'seconds': args.seconds, 'warmup_seconds': args.warmup, 'redis_requests': settings.get('redis_requests', 2000000),
         'schedule': 'alternating AB/BA per workload and round; fresh server per run',
         'affinity_method': 'taskset on all VMM threads after readiness and on native load-tool process; startup unpinned',
         'cpu_topology': command(['lscpu', '--json']),
         'host_before': host_state()})
    if 'nginx-proxy' in workloads:
        if functional is None:
            functional = {'results': [
                run_case(podman, image, name, stack, metadata[name], 'nginx-proxy',
                         output / 'functional-preflight')
                for name, stack in stacks.items()]}
            dump(output / 'functional-results.json', functional)
        for name in stacks:
            rows = [row for row in functional['results']
                    if row['stack'] == name and row['workload'] == 'nginx-proxy']
            if len(rows) != 1 or rows[0]['status'] != 'passed':
                error = 'Reverse-proxy benchmark requires a passing functional case'
                permanent_failures[(name, 'nginx-proxy')] = error
                for profile in profiles('nginx-proxy'):
                    samples.append({'stack': name, 'workload': 'nginx-proxy', 'profile': profile,
                                    'round': 0, 'status': 'unavailable', 'error': error})
    if all((name, workload) in permanent_failures for name in stacks for workload in workloads):
        dump(output / 'samples.json', samples)
        dump(output / 'server-cases.json', cases)
        write_report(output, samples, cases, settings, args.repetitions)
        return 1

    try:
        start = podman.call(*client_args, check=False)
        dump(output / 'client-start.json', start)
        require(start['exit_code'] == 0, f'Load container failed: {start}')
        info = json.loads(podman.call('inspect', client)['stdout'])[0]
        client_pid = info['State']['Pid']
        podman.call('cp', str(ROOT / 'images/http-bench.lua'), client + ':/http-bench.lua')
        query = output / 'dns-queries.txt'
        query.write_text('service.workload.test A\n')
        podman.call('cp', str(query), client + ':/dns-queries.txt')
        versions = podman.call('exec', client, '/bin/sh', '-c',
                              'wrk --version; redis-benchmark --version; dnsperf -h', check=False)
        dump(output / 'load-tool-versions.json', versions)
        for workload in workloads:
            for round_index in range(args.repetitions):
                names = list(stacks)
                if round_index % 2:
                    names.reverse()
                for name in names:
                    if (name, workload) in permanent_failures:
                        continue
                    stack = dict(stacks[name])
                    stack['extra_args'] = list(stack.get('extra_args', []))
                    def exercise(port, token, server_info, directory, fixture):
                        if settings.get('server_cpus'):
                            pin = subprocess.run(['/usr/bin/taskset', '--all-tasks', '--pid', '--cpu-list',
                                                  settings['server_cpus'], str(server_info['State']['Pid'])],
                                                 text=True, capture_output=True)
                            dump(directory / 'server-pin.json', {'exit_code': pin.returncode,
                                 'stdout': pin.stdout, 'stderr': pin.stderr})
                            require(pin.returncode == 0, 'Could not pin all VMM threads')
                            allowed = []
                            for task in Path(f"/proc/{server_info['State']['Pid']}/task").iterdir():
                                status = (task / 'status').read_text()
                                current = re.search(r'^Cpus_allowed_list:\s*(.+)$', status, re.MULTILINE)[1]
                                require(cpu_set(current) <= cpu_set(settings['server_cpus']), 'VMM affinity mismatch')
                                allowed.append({'thread': task.name, 'allowed_cpus': current})
                            dump(directory / 'server-affinity.json', allowed)
                        outcomes = []
                        for profile in profiles(workload):
                            row = {'stack': name, 'workload': workload, 'profile': profile,
                                   'round': round_index, 'status': 'failed'}
                            try:
                                preflight(profile, port, token)
                                requests = settings.get('redis_requests', 2000000)
                                for phase, duration, count in [('warmup', args.warmup, min(requests, 200000)),
                                                               ('measured', args.seconds, requests)]:
                                    cmd, parse = tool_args(profile, port, token, duration, count,
                                                           phase=phase if fixture is not None else None)
                                    if settings.get('client_cpus'):
                                        cmd = ['taskset', '-c', settings['client_cpus'], *cmd]
                                    cmd = ['/usr/bin/time', '-f', 'KRUN_USAGE %e %U %S %M', *cmd]
                                    before = {'server': resources(server_info['State']['Pid']),
                                              'client': resources(client_pid), 'host': host_state()}
                                    started = time.monotonic()
                                    result = podman.call('exec', '--env', 'LC_ALL=C', client, *cmd,
                                                         timeout=max(duration + 15, 45), check=False)
                                    elapsed = time.monotonic() - started
                                    dump(directory / (profile + '-' + phase + '.json'), result)
                                    require(result['exit_code'] == 0, f'{profile}/{phase} failed: {result["stderr"]}')
                                    require('error' not in result['stderr'].lower(), f'{profile}/{phase}: {result["stderr"]}')
                                    metrics = parse(result['stdout'])
                                    if fixture is not None:
                                        route = '/bulk.bin' if profile.endswith('-1mib') else '/index.html'
                                        counts = verify_upstream(fixture, f'{route}?phase={phase}',
                                                                 metrics['requests'])
                                        dump(directory / (profile + '-' + phase + '-upstream.json'), counts)
                                        if phase == 'measured':
                                            row['upstream'] = counts
                                    if phase == 'warmup' and profile.startswith('redis-'):
                                        iteration = 0
                                        while time.monotonic() - started < duration:
                                            iteration += 1
                                            repeated = podman.call('exec', '--env', 'LC_ALL=C', client, *cmd, timeout=45, check=False)
                                            dump(directory / f'{profile}-warmup-{iteration:02d}.json', repeated)
                                            require(repeated['exit_code'] == 0, 'Redis warmup failed')
                                            parse(repeated['stdout'])
                                    after = {'server': resources(server_info['State']['Pid']),
                                             'client': resources(client_pid), 'host': host_state()}
                                    if phase == 'measured':
                                        metrics['client_wall_seconds'] = elapsed
                                        usage = re.search(r'^KRUN_USAGE ([\d.]+) ([\d.]+) ([\d.]+) (\d+)$',
                                                          result['stderr'], re.MULTILINE)
                                        require(usage is not None, 'Missing client resource statistics')
                                        metrics['client_peak_rss_mib'] = int(usage[4]) / 1024
                                        metrics['client_tool_cpu_seconds'] = float(usage[2]) + float(usage[3])
                                        for label in ['server', 'client']:
                                            if 'cpu_seconds' in before[label] and 'cpu_seconds' in after[label]:
                                                metrics[label + '_cpu_cores'] = (after[label]['cpu_seconds'] - before[label]['cpu_seconds']) / elapsed
                                                if label == 'server':
                                                    metrics['server_memory_mib'] = after[label]['memory_mib']
                                        row.update(status='passed', metrics=metrics, resources_before=before, resources_after=after)
                                preflight(profile, port, token)
                                row['status'] = 'passed'
                            except Exception as error:
                                row['status'] = 'failed'
                                row['error'] = str(error)
                            outcomes.append(row)
                            samples.append(row)
                            dump(directory / (profile + '-result.json'), row)
                            print(f'round {round_index + 1}/{args.repetitions} {name}/{profile}: {row["status"]}', flush=True)
                        return outcomes
                    result = run_case(podman, image, name, stack, metadata[name], workload,
                                      output / f'round-{round_index:02d}', exercise=exercise, performance=True)
                    cases.append({'round': round_index, **result})
                    if result['status'] != 'passed':
                        permanent_failures[(name, workload)] = result['errors']
                        for profile in profiles(workload):
                            samples.append({'stack': name, 'workload': workload, 'profile': profile,
                                            'round': round_index, 'status': 'unavailable', 'error': result['errors']})
                    dump(output / 'samples.json', samples)
                    dump(output / 'server-cases.json', cases)
        dump(output / 'samples.json', samples)
        dump(output / 'server-cases.json', cases)
    finally:
        cleanup = podman.call('rm', '--force', '--time=2', client, timeout=20, check=False)
        dump(output / 'client-cleanup.json', cleanup)
        require(cleanup['exit_code'] == 0, 'Load-generator cleanup failed')
    summary = write_report(output, samples, cases, settings, args.repetitions)
    failed = any(row['status'] != 'passed' for row in samples)
    regressed = any(data.get('throughput_comparison', {}).get('regression_candidate')
                    or data.get('latency_comparison', {}).get('regression_candidate')
                    for data in summary['profiles'].values())
    return int(failed or (settings.get('fail_on_regression', False) and regressed))
