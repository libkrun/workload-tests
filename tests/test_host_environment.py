# SPDX-License-Identifier: Apache-2.0
import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from workload_tests import host_environment as host


class HostEnvironmentTests(unittest.TestCase):
    def test_native_architecture_and_image_lock(self):
        self.assertEqual(host.native_arch('Linux', 'aarch64'), ('arm64', 183))
        self.assertEqual(host.native_arch('Linux', 'x86_64'), ('amd64', 62))
        with self.assertRaisesRegex(ValueError, 'deferred'):
            host.native_arch('Darwin', 'arm64')
        self.assertEqual(host.image_id('a' * 64), 'sha256:' + 'a' * 64)
        with self.assertRaises(ValueError):
            host.image_id('localhost/workloads:latest')

    def test_wrong_architecture_and_script_artifacts_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'library'
            header = bytearray(20)
            header[:6] = b'\x7fELF\x02\x01'
            struct.pack_into('<H', header, 18, 183)
            path.write_bytes(header)
            host.check_elf(path, 183)
            with self.assertRaises(ValueError):
                host.check_elf(path, 62)
            path.write_text('#!/bin/sh\nexec /old/build/crun "$@"\n')
            with self.assertRaises(ValueError):
                host.check_elf(path, 183)

    def test_major_abi_mismatch_rejected_even_with_optional_soname(self):
        commands = unittest.mock.Mock()
        commands.text.return_value = '(SONAME) Library soname: [libkrunfw.so.6]'
        with self.assertRaises(ValueError):
            host.check_soname(commands, Path('firmware'), 'libkrunfw.so.5')
        commands.text.return_value = '(SONAME) Library soname: [libkrun_init.so.1]'
        with self.assertRaises(ValueError):
            host.check_soname(commands, Path('init'), 'libkrun_init.so.0', required=False)
        commands.text.return_value = ''
        host.check_soname(commands, Path('init'), 'libkrun_init.so.0', required=False)

    def test_cpu_selection_keeps_smt_siblings_together(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for cpu in range(8):
                path = root / f'cpu{cpu}' / 'topology'
                path.mkdir(parents=True)
                (path / 'thread_siblings_list').write_text(f'{cpu % 4},{cpu % 4 + 4}')
            server, client = host.choose_cpus(set(range(8)), root)
            self.assertEqual((server, client), ('0,1,4,5', '2,3,6,7'))
            self.assertEqual(host.choose_cpus({0, 1, 4, 5}, root), (None, None))

    def test_cpu_selection_uses_one_capacity_class(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for cpu in range(8):
                path = root / f'cpu{cpu}'
                (path / 'topology').mkdir(parents=True)
                (path / 'topology/thread_siblings_list').write_text(str(cpu))
                (path / 'cpu_capacity').write_text('512' if cpu % 2 else '1024')
            a, b = host.choose_cpus(set(range(8)), root)
            selected = host.cpus(a) | host.cpus(b)
            self.assertIn(selected, [set(range(0, 8, 2)), set(range(1, 8, 2))])
            self.assertFalse(host.cpus(a) & host.cpus(b))

    @staticmethod
    def matrix():
        functional = {'results': [{'stack': stack, 'workload': 'nginx', 'status': 'passed'}
                                  for stack in ['old', 'new']]}
        samples = [{'stack': stack, 'profile': profile, 'status': 'passed', 'round': i}
                   for stack in ['old', 'new'] for profile in ['http-small', 'http-1mib'] for i in range(3)]
        return functional, samples

    def test_failed_baseline_is_kept_while_candidate_can_pass(self):
        functional, samples = self.matrix()
        functional['results'][0]['status'] = 'failed'
        outcome = host.result_state(functional, samples, ['old', 'new'], ['nginx'], 3)
        self.assertEqual(outcome['exit_code'], 1)
        self.assertEqual(outcome['functional_failures'], ['old/nginx'])

    def test_missing_or_duplicate_results_never_pass(self):
        functional, samples = self.matrix()
        for broken in [[], functional['results'][:1], functional['results'] * 2]:
            with self.assertRaises(ValueError):
                host.result_state({'results': broken}, samples, ['old', 'new'], ['nginx'], 3)
        for broken in [[], samples[1:]]:
            with self.assertRaises(ValueError):
                host.result_state(functional, broken, ['old', 'new'], ['nginx'], 3)

    def test_dirty_source_is_preserved_and_rejected(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            repo = root / 'source'
            repo.mkdir()
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            path = repo / 'Makefile'
            path.write_text('FULL_VERSION = 6.0.0\n')
            subprocess.run(['git', '-C', str(repo), 'add', 'Makefile'], check=True)
            subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@invalid',
                            'commit', '-q', '-m', 'fixture'], check=True)
            commands = host.Commands(root / 'logs')
            before = host.repository(commands, 'source', repo)
            destination = root / 'export'
            host.export_repository(commands, repo, before['revision'], destination)
            self.assertEqual((destination / 'Makefile').read_bytes(), path.read_bytes())
            path.write_text('uncommitted change\n')
            with self.assertRaisesRegex(ValueError, 'no source is reset'):
                host.repository(commands, 'source-dirty', repo)
            self.assertEqual(path.read_text(), 'uncommitted change\n')

    def test_default_firmware_download_needs_no_linux_checkout(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            source = root / 'source'
            source.mkdir()
            archive = root / 'kernel.tar.gz'
            archive.write_bytes(b'kernel-download-fixture')
            (source / 'Makefile').write_text(
                'KERNEL_REMOTE = ' + archive.as_uri() + '\n'
                'all: libkrunfw.so.6.0.0\n'
                'tarballs/v6.0.0-7.3.1.tar.gz:\n'
                '\tcurl -L --fail $(KERNEL_REMOTE) -o $@\n'
                'libkrunfw.so.6.0.0: tarballs/v6.0.0-7.3.1.tar.gz\n\tcp $< $@\n')
            environment = root / 'environment'
            environment.mkdir()
            state = {'sources': {'libkrunfw': {'revision': 'fixture'}}}
            args = argparse.Namespace(jobs=2, local_kernel=False, kernel_url=None)
            def export(commands, origin, revision, destination):
                shutil.copytree(origin, destination)
            with patch.object(host, 'export_repository', export):
                result = host.build_firmware(host.Commands(root / 'logs'), args, environment,
                                             {'libkrunfw': source}, state, '6.0.0', '7.3.1')
            self.assertEqual(result.read_bytes(), archive.read_bytes())
            self.assertEqual(state['kernel_origin'], {'kind': 'download', 'url': archive.as_uri()})
            self.assertEqual(state['linux_archive_sha256'], host.digest(archive))

    def test_run_continues_after_functional_exit_one_and_bundles_results(self):
        functional, samples = self.matrix()
        functional['results'][0]['status'] = 'failed'
        labels = []
        class FakeCommands:
            def __init__(self, directory):
                directory.mkdir(parents=True)
            def run(self, label, argv, **kwargs):
                labels.append(label)
                target = Path(argv[argv.index('--output') + 1])
                target.mkdir()
                if label == 'functional':
                    host.save(target / 'results.json', functional)
                    return {'exit_code': 1}
                host.save(target / 'samples.json', samples)
                host.save(target / 'summary.json', {})
                return {'exit_code': 0}
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            environment = root / 'environment'
            environment.mkdir()
            config = environment / 'comparison.toml'
            config.write_text('[benchmark]\n[stacks.old]\n[stacks.new]\n')
            host.save(environment / 'setup.json', {'status': 'ready', 'name': 'fixture',
                      'config': str(config), 'config_sha256': host.digest(config),
                      'staged_artifacts': {}, 'sources': {}})
            output = root / 'round.v1'
            args = argparse.Namespace(output=output, quick=True, redis_requests=None, workload=['nginx'],
                                      repetitions=None, seconds=None, warmup=None)
            with patch.object(host, 'Commands', FakeCommands), patch.object(host, 'preflight'):
                code = host.run_environment(args, environment)
            self.assertEqual(code, 1)
            self.assertEqual(labels, ['functional', 'performance'])
            self.assertTrue(Path(str(output) + '.tar.gz').is_file())
            self.assertEqual(json.loads((output / 'host-results.json').read_text())['status'], 'complete')
