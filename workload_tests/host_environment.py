# SPDX-License-Identifier: Apache-2.0
"""Local Linux setup/build orchestration; never install packages or change branches."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import time
import tomllib
import uuid

from .cli import ROOT, WORKLOADS, verify_probe


def save(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')
    temporary.replace(path)


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def native_arch(system=None, machine=None):
    if (system or platform.system()) != 'Linux':
        raise ValueError('This launcher supports Linux; macOS/krunvm is deferred.')
    machine = machine or platform.machine()
    mapping = {'x86_64': ('amd64', 62), 'aarch64': ('arm64', 183), 'arm64': ('arm64', 183)}
    if machine not in mapping:
        raise ValueError(f'Unsupported host architecture: {machine}')
    return mapping[machine]


def image_id(value):
    result = 'sha256:' + value.removeprefix('sha256:')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', result):
        raise ValueError(f'Expected a local image content ID: {value}')
    return result


def check_elf(path, machine):
    with path.open('rb') as source:
        header = source.read(20)
    if len(header) != 20 or header[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', header, 18)[0] != machine:
        raise ValueError(f'Not a native 64-bit ELF artifact: {path}')


def check_soname(commands, path, expected, required=True):
    text = commands.text('abi-' + expected, ['readelf', '--dynamic', path])
    if not required and '(SONAME)' not in text:
        return
    if not re.search(r'\(SONAME\).*\[' + re.escape(expected) + r'\]', text):
        raise ValueError(f'{path} does not have the expected SONAME {expected}.')


def cpus(value):
    result = set()
    for part in value.split(','):
        match = re.fullmatch(r'(\d+)(?:-(\d+))?', part)
        if not match:
            raise ValueError(f'Invalid CPU list: {value}')
        first, last = int(match[1]), int(match[2] or match[1])
        if last < first:
            raise ValueError(f'Invalid CPU range: {part}')
        result.update(range(first, last + 1))
    return result


def choose_cpus(available, sysfs=Path('/sys/devices/system/cpu')):
    groups = {}
    for cpu in sorted(available):
        directory = sysfs / f'cpu{cpu}'
        try:
            siblings = cpus((directory / 'topology/thread_siblings_list').read_text().strip())
        except OSError:
            siblings = {cpu}
        group = tuple(sorted(siblings & set(available)))
        capacity = 'unknown'
        try:
            capacity = (directory / 'cpu_capacity').read_text().strip()
        except OSError:
            pass
        groups[group] = capacity
    classes = {}
    for group, capacity in groups.items():
        classes.setdefault(capacity, []).append(group)
    usable = [sorted(groups) for groups in classes.values() if len(groups) >= 4]
    if not usable:
        return None, None
    selected = sorted(usable, key=lambda groups: (-len(groups), groups))[0]
    return (','.join(map(str, sorted(cpu for group in selected[:2] for cpu in group))),
            ','.join(map(str, sorted(cpu for group in selected[2:4] for cpu in group))))


def assignment(path, key):
    match = re.search(r'^' + re.escape(key) + r'\s*=\s*([^\n]+)', path.read_text(), re.MULTILINE)
    if not match:
        raise ValueError(f'Missing {key} in {path}')
    return match[1].strip().strip('"')


class Commands:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.count = 0

    def run(self, label, argv, cwd=ROOT, check=True, timeout=3600):
        self.count += 1
        stem = self.directory / f'{self.count:02d}-{label}'
        out, err = Path(str(stem) + '.stdout.log'), Path(str(stem) + '.stderr.log')
        argv = list(map(str, argv))
        print(f'{label}: {shlex.join(argv)}\n  logs: {stem}.*.log', flush=True)
        started = time.monotonic()
        interrupted = None
        with out.open('w') as stdout, err.open('w') as stderr:
            process = subprocess.Popen(argv, cwd=cwd, stdout=stdout, stderr=stderr,
                                       start_new_session=True, env={**os.environ, 'LC_ALL': 'C'})
            try:
                code = process.wait(timeout=timeout)
            except BaseException as error:
                interrupted = error
                try:
                    os.killpg(process.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
                try:
                    code = process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    code = process.wait()
        record = {'label': label, 'argv': argv, 'cwd': str(cwd), 'exit_code': code,
                  'stdout': str(out), 'stderr': str(err),
                  'duration_seconds': time.monotonic() - started}
        with (self.directory / 'commands.jsonl').open('a') as stream:
            stream.write(json.dumps(record) + '\n')
        if interrupted:
            raise interrupted
        if check and code:
            raise RuntimeError(f'{label} failed (exit {code}); see {err}\n{err.read_text()[-2000:]}')
        return record

    def text(self, label, argv, **kwargs):
        record = self.run(label, argv, **kwargs)
        return Path(record['stdout']).read_text().strip()


def repository(commands, name, path):
    head = commands.text(name + '-head', ['git', '-C', path, 'rev-parse', 'HEAD'])
    dirty = commands.text(name + '-status', ['git', '-C', path, 'status', '--porcelain', '--untracked-files=no'])
    if dirty:
        raise ValueError(f'Commit or preserve tracked changes in {path} before setup; no source is reset by this tool.')
    return {'path': str(path), 'revision': head}


def export_repository(commands, source, revision, destination):
    archive = destination.with_suffix('.tar')
    commands.run('archive-' + destination.name,
                 ['git', '-C', source, 'archive', '--format=tar', '--output', archive, revision])
    destination.mkdir()
    commands.run('extract-' + destination.name, ['tar', '-xf', archive, '-C', destination])


def installed_library(commands, soname, explicit=None):
    if explicit:
        return explicit.expanduser().resolve(strict=True)
    for ldconfig in ['/usr/sbin/ldconfig', '/sbin/ldconfig']:
        if Path(ldconfig).is_file():
            text = commands.text('lookup-' + soname, [ldconfig, '-p'])
            for line in text.splitlines():
                if line.strip().startswith(soname + ' ') and '=>' in line:
                    path = Path(line.rsplit('=>', 1)[1].strip())
                    if path.is_file():
                        return path.resolve()
    for parent in [Path('/usr/lib64'), Path('/usr/lib'), Path('/usr/local/lib'), Path('/lib')]:
        for path in [parent / soname, *sorted(parent.glob('*/' + soname))]:
            if path.is_file():
                return path.resolve()
    raise ValueError(f'Cannot locate {soname}; pass its installed path explicitly.')


def in_image(commands, runtime, image, command, entrypoint=None):
    name = 'krun-workload-setup-' + uuid.uuid4().hex
    try:
        argv = ['podman', 'run', '--rm', '--name', name, '--pull=never', '--network=host',
                '--runtime', runtime, '--annotation', 'krun.cpus=2', '--annotation', 'krun.ram_mib=512']
        if entrypoint:
            argv += ['--entrypoint', entrypoint]
        return commands.run('container-check', [*argv, image, *command], timeout=90)
    finally:
        exists = commands.run('probe-exists', ['podman', 'container', 'exists', name], check=False)
        if exists['exit_code'] == 0:
            commands.run('probe-cleanup', ['podman', 'rm', '--force', '--time=2', name], timeout=30)
        elif exists['exit_code'] != 1:
            raise RuntimeError(f'Cannot confirm probe cleanup; see {exists["stderr"]}')


def probe(commands, runtime, image, prefix=None):
    record = in_image(commands, runtime, image, ['probe'])
    text = Path(record['stdout']).read_text() + Path(record['stderr']).read_text()
    lines = [line.split('KRUN_WORKLOAD_PROBE ', 1)[1] for line in text.splitlines()
             if 'KRUN_WORKLOAD_PROBE ' in line]
    if len(lines) != 1:
        raise ValueError('The setup VM did not report exactly one execution probe.')
    observed = json.loads(lines[0])
    verify_probe(text, {'backend': 'krun', 'guest_kernel_prefix': prefix or observed['kernel']},
                 os.uname().release)
    return observed


def preflight(commands, build):
    native_arch()
    tools = ['podman', 'git', 'tar', 'lscpu', 'taskset', 'readelf']
    if build:
        tools += ['make', 'cargo', 'cc', 'pkg-config', 'autoreconf', 'libtoolize', 'curl']
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        raise ValueError('Install these host prerequisites manually: ' + ', '.join(missing))
    if not os.access('/dev/kvm', os.R_OK | os.W_OK):
        raise ValueError('The current user needs read/write access to /dev/kvm.')
    info = json.loads(commands.text('podman-info', ['podman', 'info', '--format=json']))
    if not info['host']['security']['rootless']:
        raise ValueError('The current workload profile requires rootless Podman.')


def build_firmware(commands, args, environment, sources, state, firmware_version, kernel_version):
    builds = environment / 'build'
    builds.mkdir()
    staged = builds / 'firmware'
    export_repository(commands, sources['libkrunfw'], state['sources']['libkrunfw']['revision'], staged)
    tarballs = staged / 'tarballs'
    tarballs.mkdir(exist_ok=True)
    archive = tarballs / f'v{firmware_version}-{kernel_version}.tar.gz'
    build = ['make', f'-j{args.jobs}', 'SEV=0', 'TDX=0']
    if args.local_kernel:
        raw = builds / 'linux.tar'
        commands.run('archive-linux', ['git', '-C', sources['linux'], 'archive', '--format=tar',
                     '--prefix', f'linux-{firmware_version}-{kernel_version}/', '--output', raw,
                     state['sources']['linux']['revision']])
        with raw.open('rb') as source, archive.open('wb') as out:
            with gzip.GzipFile(filename='', fileobj=out, mode='wb', mtime=0) as compressed:
                shutil.copyfileobj(source, compressed)
        raw.unlink()
        state['kernel_origin'] = {'kind': 'local-git', 'revision': state['sources']['linux']['revision']}
    else:
        remote = args.kernel_url or assignment(sources['libkrunfw'] / 'Makefile', 'KERNEL_REMOTE')
        remote = remote.replace('$(FULL_VERSION)', firmware_version).replace('$(KERNEL_VERSION)', kernel_version)
        state['kernel_origin'] = {'kind': 'download', 'url': remote}
        commands.run('download-kernel', ['curl', '-L', '--fail', '--output', archive, remote], timeout=3600)
    state['linux_archive_sha256'] = digest(archive)
    commands.run('build-firmware', build, cwd=staged, timeout=14400)
    return staged / f'libkrunfw.so.{firmware_version}'


def setup_environment(args):
    name = args.name or (socket.gethostname().split('.')[0] + '-' + platform.machine() + '-' +
                         datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', name):
        raise ValueError('Use a short name containing only letters, digits, dot, underscore or dash.')
    environment = ROOT / '.cache/environments' / name
    environment.mkdir(parents=True, exist_ok=False)
    commands = Commands(environment / 'logs')
    state = {'schema_version': 1, 'status': 'setting-up', 'name': name,
             'created_at': datetime.now(timezone.utc).isoformat(),
             'orchestrator_sha256': digest(Path(__file__)),
             'provided_firmware': args.firmware is not None,
             'build_environment': {key: os.environ[key] for key in
                                   ['CC', 'CFLAGS', 'CPPFLAGS', 'RUSTFLAGS', 'CARGO_TARGET_DIR', 'FEATURE_FLAGS']
                                   if key in os.environ}}
    save(environment / 'setup.json', state)
    try:
        preflight(commands, not args.skip_build)
        architecture, elf_machine = native_arch()
        state['architecture'] = architecture
        if args.unpinned:
            server_cpus, client_cpus = None, None
        elif args.server_cpus or args.client_cpus:
            if not args.server_cpus or not args.client_cpus:
                raise ValueError('Supply both --server-cpus and --client-cpus.')
            server_cpus, client_cpus = args.server_cpus, args.client_cpus
            a, b = cpus(server_cpus), cpus(client_cpus)
            if a & b or not (a | b) <= os.sched_getaffinity(0):
                raise ValueError('CPU sets must be disjoint and within the current allowed CPUs.')
        else:
            server_cpus, client_cpus = choose_cpus(os.sched_getaffinity(0))
        state['affinity'] = {'server_cpus': server_cpus, 'client_cpus': client_cpus,
                             'method': 'post-readiness taskset' if server_cpus else 'unpinned'}
        names = ['libkrun', 'libkrunfw', 'crun'] + (['linux'] if args.local_kernel else [])
        sources = {name: (args.source_root / name).expanduser().resolve(strict=True) for name in names}
        state['sources'] = {name: repository(commands, name, path) for name, path in sources.items()}
        host_make = sources['libkrun'] / 'Makefile'
        firmware_make = sources['libkrunfw'] / 'Makefile'
        version = assignment(host_make, 'FULL_VERSION')
        init_version = assignment(host_make, 'KRUN_INIT_FULL_VERSION')
        firmware_version = assignment(firmware_make, 'FULL_VERSION')
        kernel_version = assignment(firmware_make, 'KERNEL_VERSION')
        if assignment(host_make, 'ABI_VERSION') != '2' or assignment(firmware_make, 'ABI_VERSION') != '6':
            raise ValueError('This setup supports the libkrun 2 / libkrunfw 6 candidate ABI pair.')
        baseline_crun = args.baseline_crun.expanduser().resolve(strict=True)
        baseline_lib = installed_library(commands, 'libkrun.so.1', args.baseline_libkrun)
        baseline_fw = installed_library(commands, 'libkrunfw.so.5', args.baseline_firmware)
        for artifact in [baseline_crun, baseline_lib, baseline_fw]:
            check_elf(artifact, elf_machine)
        check_soname(commands, baseline_lib, 'libkrun.so.1')
        check_soname(commands, baseline_fw, 'libkrunfw.so.5')
        firmware = args.firmware.expanduser().resolve(strict=True) if args.firmware else None
        if firmware:
            check_elf(firmware, elf_machine)
            check_soname(commands, firmware, 'libkrunfw.so.6')
        if not args.skip_build:
            submodules = commands.text('crun-submodules', ['git', '-C', sources['crun'], 'submodule', 'status', '--recursive'])
            if any(line.startswith(('-', '+', 'U')) for line in submodules.splitlines()):
                raise ValueError('Initialize crun submodules at their recorded commits before building; none were reset.')
            if firmware is None:
                firmware = build_firmware(commands, args, environment, sources, state, firmware_version, kernel_version)
            commands.run('build-libkrun', ['make', f'-j{args.jobs}', 'FFI=1', 'SEV=0', 'TDX=0'], cwd=sources['libkrun'], timeout=14400)
            commands.run('crun-autogen', ['./autogen.sh'], cwd=sources['crun'])
            commands.run('crun-configure', ['./configure', '--with-libkrun', 'CPPFLAGS=-I' + str(sources['libkrun'] / 'include')], cwd=sources['crun'])
            commands.run('build-crun', ['make', f'-j{args.jobs}'], cwd=sources['crun'])
        else:
            firmware = firmware or sources['libkrunfw'] / f'libkrunfw.so.{firmware_version}'
        host = sources['libkrun'] / 'target/release' / f'libkrun.so.{version}'
        init = sources['libkrun'] / 'target/release' / f'libkrun_init.so.{init_version}'
        candidate_crun = sources['crun'] / 'crun'
        for artifact in [host, init, firmware, candidate_crun]:
            check_elf(artifact, elf_machine)
        for path, expected in [(host, 'libkrun.so.2'), (firmware, 'libkrunfw.so.6')]:
            check_soname(commands, path, expected)
        check_soname(commands, init, 'libkrun_init.so.0', required=False)
        state['artifacts'] = {name: {'path': str(path), 'sha256': digest(path)} for name, path in
                              {'libkrun': host, 'init': init, 'firmware': firmware, 'crun': candidate_crun}.items()}
        if args.benchmark_image:
            image = image_id(args.benchmark_image)
        else:
            base = args.base_image
            if not re.fullmatch(r'(?:sha256:)?[0-9a-f]{64}', base):
                commands.run('pull-base', ['podman', 'pull', base], timeout=1800)
            base_info = json.loads(commands.text('base-inspect', ['podman', 'image', 'inspect', base]))[0]
            if base_info['Architecture'] != architecture:
                raise ValueError(f'Base image architecture {base_info["Architecture"]} differs from native {architecture}.')
            base = image_id(base_info['Id'])
            state['base_image'] = base_info
            tag = f'localhost/krun-workloads:{name}-ordinary'
            commands.run('build-workload-image', ['podman', '--runtime', baseline_crun, 'build', '--pull=never',
                         '--build-arg', 'BASE_IMAGE=' + base, '--file', ROOT / 'images/Containerfile',
                         '--tag', tag, ROOT / 'images'], timeout=3600)
            ordinary = json.loads(commands.text('workload-inspect', ['podman', 'image', 'inspect', tag]))[0]
            tag = f'localhost/krun-workloads:{name}-benchmark'
            commands.run('build-benchmark-image', ['podman', '--runtime', baseline_crun, 'build', '--pull=never',
                         '--build-arg', 'WORKLOAD_IMAGE=' + image_id(ordinary['Id']),
                         '--file', ROOT / 'images/Containerfile.bench', '--tag', tag, ROOT / 'images'], timeout=3600)
            image = image_id(json.loads(commands.text('benchmark-inspect', ['podman', 'image', 'inspect', tag]))[0]['Id'])
        info = json.loads(commands.text('image-inspect', ['podman', 'image', 'inspect', image]))[0]
        if info['Architecture'] != architecture:
            raise ValueError('The benchmark image does not match the native architecture.')
        state['image'] = image
        in_image(commands, baseline_crun, image,
                 ['-c', 'command -v wrk && command -v redis-benchmark && command -v dnsperf && test -x /usr/bin/time'],
                 entrypoint='/bin/sh')
        release = environment / 'release.toml'
        argv = [sys.executable, ROOT / 'tools/prepare-local.py', '--image', image, '--crun', candidate_crun,
                '--libkrun', host, '--init', init, '--firmware', firmware,
                '--guest-kernel-prefix', kernel_version, '--output', release]
        for name, path in sources.items():
            argv += ['--source', name + '=' + str(path)]
        commands.run('stage-candidate', argv)
        comparison = environment / 'comparison.toml'
        stage = [sys.executable, ROOT / 'tools/prepare-comparison.py', '--candidate-config', release,
                 '--image', image, '--baseline-crun', baseline_crun, '--baseline-libkrun', baseline_lib,
                 '--baseline-firmware', baseline_fw, '--output', comparison]
        if server_cpus:
            stage += ['--server-cpus', server_cpus, '--client-cpus', client_cpus]
        commands.run('stage-baseline-for-probe', [*stage, '--baseline-kernel-prefix', 'probe-pending'])
        config = tomllib.loads(comparison.read_text())
        state['baseline_probe'] = probe(commands, config['stacks']['system-v1']['runtime'], image)
        state['candidate_probe'] = probe(commands, config['stacks']['local-v2']['runtime'], image, kernel_version)
        commands.run('stage-comparison', [*stage, '--baseline-kernel-prefix', state['baseline_probe']['kernel']])
        commands.run('doctor', [sys.executable, '-m', 'workload_tests', 'doctor', '--config', comparison])
        config = tomllib.loads(comparison.read_text())
        runtime_paths = set()
        for stack in config['stacks'].values():
            runtime_paths.add(stack['runtime'])
            for field in ['libraries', 'executables']:
                runtime_paths.update(stack.get(field, {}).values())
        state['staged_artifacts'] = {path: digest(Path(path)) for path in sorted(runtime_paths)}
        state['config_sha256'] = digest(comparison)
        for name, path in sources.items():
            if repository(commands, name + '-final', path)['revision'] != state['sources'][name]['revision']:
                raise ValueError(f'{name} changed during setup; no ready environment was recorded.')
        state.update(status='ready', config=str(comparison), provided_builds=args.skip_build)
        save(environment / 'setup.json', state)
        print(f'Environment ready: {environment}\nAffinity: {state["affinity"]}', flush=True)
        return environment
    except BaseException as error:
        state.update(status='failed', error=str(error))
        save(environment / 'setup.json', state)
        raise


def result_state(functional, performance, stacks, workloads, repetitions):
    from .benchmark import profiles
    expected = {(stack, workload) for stack in stacks for workload in workloads}
    observed = [(row['stack'], row['workload']) for row in functional['results']]
    if not expected or set(observed) != expected or len(observed) != len(expected):
        raise ValueError('Functional results have an incomplete or duplicate stack/workload matrix.')
    failures = [f"{row['stack']}/{row['workload']}" for row in functional['results'] if row['status'] != 'passed']
    for stack, workload in sorted(expected):
        for profile in profiles(workload):
            rows = [row for row in performance if row['stack'] == stack and row['profile'] == profile]
            if not rows:
                raise ValueError(f'Missing performance results: {stack}/{profile}')
            if all(row['status'] == 'passed' for row in rows):
                if len(rows) != repetitions or {row['round'] for row in rows} != set(range(repetitions)):
                    raise ValueError(f'Incomplete performance repetitions: {stack}/{profile}')
    unavailable = [f"{row['stack']}/{row['profile']}" for row in performance if row['status'] != 'passed']
    return {'functional_failures': failures, 'performance_failures': unavailable,
            'exit_code': int(bool(failures or unavailable))}


def run_environment(args, environment):
    state = json.loads((environment / 'setup.json').read_text())
    if state['status'] != 'ready':
        raise ValueError(f'Environment is not ready: {environment}')
    if digest(Path(state['config'])) != state['config_sha256']:
        raise ValueError('Prepared configuration changed; create a new environment.')
    for path, expected in state['staged_artifacts'].items():
        if digest(Path(path)) != expected:
            raise ValueError(f'Prepared artifact changed: {path}')
    output = args.output or ROOT / 'results' / (state['name'] + '-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    output = output.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=False)
    commands = Commands(output / 'orchestration-logs')
    results = {'schema_version': 1, 'status': 'running', 'environment': str(environment)}
    results['orchestrator_sha256'] = digest(Path(__file__))
    save(output / 'host-results.json', results)
    try:
        preflight(commands, False)
        for name, source in state['sources'].items():
            observed = repository(commands, name + '-run', Path(source['path']))
            if observed['revision'] != source['revision']:
                raise ValueError(f'{name} source revision changed; prepare a new environment.')
        config = tomllib.loads(Path(state['config']).read_text())
        requests = args.redis_requests or (20000 if args.quick else 2000000)
        if args.quick:
            print('Quick validation parameters selected; these samples are not a performance baseline.', flush=True)
        config['benchmark']['redis_requests'] = requests
        spec = importlib.util.spec_from_file_location('comparison_config', ROOT / 'tools/prepare-comparison.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        run_config = output / 'comparison.toml'
        run_config.write_text(module.toml(config))
        shutil.copyfile(environment / 'setup.json', output / 'environment.json')
        common = [sys.executable, '-m', 'workload_tests', '--config', run_config]
        for workload in args.workload or []:
            common += ['--workload', workload]
        functional_dir, performance_dir = output / 'functional', output / 'performance'
        functional = commands.run('functional', [*common, 'run', '--output', functional_dir], check=False)
        if functional['exit_code'] not in (0, 1) or not (functional_dir / 'results.json').exists():
            raise RuntimeError('Functional infrastructure failed; see orchestration logs.')
        command = [*common, 'bench', '--functional-results', functional_dir / 'results.json',
                   '--repetitions', str(args.repetitions or (3 if args.quick else 7)),
                   '--seconds', str(args.seconds or (1 if args.quick else 5)),
                   '--warmup', str(args.warmup or (1 if args.quick else 2)), '--output', performance_dir]
        performance = commands.run('performance', command, check=False, timeout=14400)
        if performance['exit_code'] not in (0, 1) or not (performance_dir / 'summary.json').exists():
            raise RuntimeError('Performance infrastructure failed; see orchestration logs.')
        outcomes = result_state(json.loads((functional_dir / 'results.json').read_text()),
                                json.loads((performance_dir / 'samples.json').read_text()),
                                list(config['stacks']), args.workload or WORKLOADS,
                                args.repetitions or (3 if args.quick else 7))
        for name, source in state['sources'].items():
            observed = repository(commands, name + '-complete', Path(source['path']))
            if observed['revision'] != source['revision']:
                raise ValueError(f'{name} changed while testing; raw results retained without a completed comparison.')
        results.update(status='complete', quick=args.quick, **outcomes,
                       functional_exit_code=functional['exit_code'], performance_exit_code=performance['exit_code'],
                       report=str(performance_dir / 'report.md'))
        if functional['exit_code'] or performance['exit_code']:
            results['exit_code'] = 1
        save(output / 'host-results.json', results)
        archive = Path(str(output) + '.tar.gz')
        if archive.exists():
            raise ValueError(f'Results archive already exists: {archive}')
        with tarfile.open(archive, 'w:gz') as bundle:
            bundle.add(output, arcname=output.name)
        print(f'Comparison complete: {output}\nReport: {results["report"]}\nResults bundle: {archive}\n'
              f'Functional failures: {results["functional_failures"]}\nPerformance failures/unavailable: {results["performance_failures"]}', flush=True)
        return results['exit_code']
    except BaseException as error:
        results.update(status='failed', error=str(error))
        save(output / 'host-results.json', results)
        raise


@contextmanager
def operation_lock():
    directory = ROOT / '.cache'
    directory.mkdir(exist_ok=True)
    with (directory / 'host-tests.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another managed setup/comparison is running in this checkout.') from None
        yield


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    modes = result.add_subparsers(dest='action', required=True)
    for action in ['setup', 'all', 'run']:
        sub = modes.add_parser(action)
        if action != 'run':
            sub.add_argument('--name')
            sub.add_argument('--source-root', type=Path, default=Path.home() / 'src')
            sub.add_argument('--skip-build', action='store_true', help='Use existing native release outputs')
            sub.add_argument('--firmware', type=Path, help='Use an existing ABI6 firmware instead of rebuilding it')
            kernel = sub.add_mutually_exclusive_group()
            kernel.add_argument('--kernel-url', help='Override libkrunfw KERNEL_REMOTE (expected archive layout)')
            kernel.add_argument('--local-kernel', action='store_true', help='Package source-root/linux instead of downloading')
            sub.add_argument('--base-image', default='docker.io/library/debian:13-slim')
            sub.add_argument('--benchmark-image', help='Reuse this exact native image content ID')
            sub.add_argument('--baseline-crun', type=Path, default=Path('/usr/bin/crun'))
            sub.add_argument('--baseline-libkrun', type=Path)
            sub.add_argument('--baseline-firmware', type=Path)
            sub.add_argument('--server-cpus')
            sub.add_argument('--client-cpus')
            sub.add_argument('--unpinned', action='store_true')
            sub.add_argument('--jobs', type=int, default=min(8, os.cpu_count() or 1))
        else:
            sub.add_argument('environment', type=Path)
        if action != 'setup':
            sub.add_argument('--output', type=Path)
            sub.add_argument('--quick', action='store_true', help='Validation only: 3 pairs, 1s samples, 20k Redis commands')
            sub.add_argument('--repetitions', type=int)
            sub.add_argument('--seconds', type=int)
            sub.add_argument('--warmup', type=int)
            sub.add_argument('--redis-requests', type=int)
            sub.add_argument('--workload', action='append', choices=WORKLOADS)
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        native_arch()
        if getattr(args, 'jobs', 1) < 1:
            raise ValueError('--jobs must be positive.')
        for field in ['seconds', 'warmup', 'redis_requests']:
            if getattr(args, field, None) is not None and getattr(args, field) < 1:
                raise ValueError('--' + field.replace('_', '-') + ' must be positive.')
        if getattr(args, 'repetitions', None) is not None and args.repetitions < 3:
            raise ValueError('--repetitions must be at least three.')
        if getattr(args, 'unpinned', False) and (args.server_cpus or args.client_cpus):
            raise ValueError('Choose automatic/manual CPU sets or --unpinned, not both.')
        if (getattr(args, 'local_kernel', False) or getattr(args, 'kernel_url', None)) and (args.firmware or args.skip_build):
            raise ValueError('Kernel source options require a firmware build; omit --firmware/--skip-build.')
        with operation_lock():
            environment = (args.environment.expanduser().resolve(strict=True) if args.action == 'run'
                           else setup_environment(args))
            if args.action == 'setup':
                print('Run with: ' + shlex.join([sys.executable, str(ROOT / 'tools/host-tests.py'), 'run', str(environment)]))
                return 0
            return run_environment(args, environment)
    except KeyboardInterrupt:
        print('Interrupted; logs and partial state are retained.', file=sys.stderr)
        return 130
    except Exception as error:
        print(str(error), file=sys.stderr)
        return 2
