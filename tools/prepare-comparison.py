#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Add an immutable copy of the installed 1.x stack to a candidate configuration."""
import argparse
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def toml(table, prefix=''):
    text = ''
    for key, value in table.items():
        if not isinstance(value, dict):
            text += json.dumps(key) + ' = ' + json.dumps(value) + '\n'
    for key, value in table.items():
        if isinstance(value, dict):
            child = prefix + ('.' if prefix else '') + json.dumps(key)
            text += '\n[' + child + ']\n' + toml(value, child)
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-config', type=Path, required=True)
    parser.add_argument('--candidate-stack', default='candidate')
    parser.add_argument('--image', required=True)
    parser.add_argument('--baseline-crun', type=Path, default=Path('/usr/bin/crun'))
    parser.add_argument('--baseline-libkrun', type=Path, required=True)
    parser.add_argument('--baseline-firmware', type=Path, required=True)
    parser.add_argument('--baseline-kernel-prefix', required=True)
    parser.add_argument('--server-cpus')
    parser.add_argument('--client-cpus')
    parser.add_argument('--output', type=Path, default=ROOT / '.cache/comparison.toml')
    args = parser.parse_args()
    config = tomllib.loads(args.candidate_config.read_text())
    artifacts = {'bin/crun': args.baseline_crun.resolve(strict=True),
                 'lib/libkrun.so.1': args.baseline_libkrun.resolve(strict=True),
                 'lib/libkrunfw.so.5': args.baseline_firmware.resolve(strict=True)}
    origins = {name: {'path': str(path), 'sha256': sha(path)} for name, path in artifacts.items()}
    for name, source in origins.items():
        if shutil.which('rpm'):
            query = subprocess.run(['rpm', '-qf', source['path']], text=True, capture_output=True)
            if query.returncode == 0:
                source['package'] = query.stdout.strip()
    key = hashlib.sha256(json.dumps(origins, sort_keys=True).encode()).hexdigest()[:20]
    prefix = ROOT / '.cache/stacks' / key
    for name, source in artifacts.items():
        destination = prefix / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            assert sha(destination) == origins[name]['sha256'], destination
        else:
            shutil.copyfile(source, destination)
            destination.chmod(0o755)
    krun = prefix / 'bin/krun'
    if not krun.exists():
        krun.symlink_to('crun')
    wrapper = prefix / 'bin/krun-runtime'
    content = ('#!/bin/sh\nexport LD_LIBRARY_PATH=' + shlex.quote(str(prefix / 'lib')) +
               '\nexec ' + shlex.quote(str(krun)) + ' "$@"\n')
    if wrapper.exists():
        assert wrapper.read_text() == content, wrapper
    else:
        wrapper.write_text(content)
        wrapper.chmod(0o755)
    (prefix / 'installed-origins.json').write_text(json.dumps(origins, indent=2) + '\n')
    baseline = {'backend': 'krun', 'runtime': str(wrapper), 'guest_kernel_prefix': args.baseline_kernel_prefix,
                'build': 'System-installed optimized 1.x stack, copied byte-for-byte',
                'libraries': {'libkrun': str(prefix / 'lib/libkrun.so.1'),
                              'firmware': str(prefix / 'lib/libkrunfw.so.5')},
                'executables': {'crun': str(prefix / 'bin/crun')}}
    candidate = config['stacks'][args.candidate_stack]
    candidate['build'] = 'Local optimized 2.x Makefile release build'
    benchmark = {'baseline': 'system-v1', 'candidate': 'local-v2',
                 'client_runtime': config['stacks']['native']['runtime'], 'redis_requests': 2000000,
                 'fail_on_regression': False}
    for name in ['server_cpus', 'client_cpus']:
        value = getattr(args, name)
        if value:
            benchmark[name] = value
    config.update(image=args.image, stacks={'system-v1': baseline, 'local-v2': candidate},
                  benchmark=benchmark, installed_origins=origins)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(toml(config))
    print(f'Configuration: {args.output}\nInstalled stack copy: {prefix}')


if __name__ == '__main__':
    main()
