# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from workload_tests.benchmark import run_benchmarks, verify_upstream
from workload_tests.protocols import dns_answers, dns_question
from workload_tests.registry import descriptor, image_blobs
from workload_tests.upstreams import DNSForwarder


class UpstreamTests(unittest.TestCase):
    def test_dns_requires_run_name_and_retries_with_full_answer(self):
        fixture = DNSForwarder('case-token')
        name = 'truncated.0.case-token.test'
        identifier, query = dns_question(name)
        self.assertEqual(dns_answers(fixture.reply(query, 'udp'), identifier), (True, set()))
        expected = {f'192.0.2.{i}' for i in range(1, 161)}
        self.assertEqual(dns_answers(fixture.reply(query, 'tcp'), identifier), (False, expected))
        self.assertEqual(fixture.queries, {(name, 'udp'): 1, (name, 'tcp'): 1})
        self.assertIsNone(fixture.reply(dns_question('unrelated.test')[1], 'udp'))

    def test_registry_manifest_describes_each_distinct_layer(self):
        manifest, blobs, layers = image_blobs()
        image = json.loads(manifest)
        self.assertEqual(len(set(layers)), 2)
        self.assertEqual([layer['digest'] for layer in image['layers']], layers)
        for entry in [image['config'], *image['layers']]:
            self.assertEqual(descriptor(blobs[entry['digest']], entry['mediaType']), entry)

    def test_reverse_proxy_benchmark_requires_upstream_responses_and_bytes(self):
        counts = {'requests': 3, 'responses': 2, 'bytes': 8, 'abandoned': 1, 'write_errors': 0}
        fixture = SimpleNamespace(bodies={'/index.html': b'test'}, counters=lambda _: counts)
        path = '/index.html?phase=measured'
        self.assertEqual(verify_upstream(fixture, path, 2), counts)
        with self.assertRaises(AssertionError):
            verify_upstream(fixture, path, 3)
        for key, change in [('bytes', -1), ('write_errors', 1), ('abandoned', 17)]:
            with self.subTest(key=key), self.assertRaises(AssertionError):
                invalid = dict(counts)
                invalid[key] += change
                if key == 'abandoned':
                    invalid['requests'] += change
                verify_upstream(SimpleNamespace(bodies=fixture.bodies, counters=lambda _: invalid), path, 2)

    def test_failed_or_missing_proxy_functional_case_produces_no_sample(self):
        args = SimpleNamespace(workload=['nginx-proxy'], repetitions=3, seconds=1, warmup=1)
        stacks = {'baseline': {}, 'candidate': {}}
        configuration = {'image': 'locked', 'benchmark': {
            'baseline': 'baseline', 'candidate': 'candidate', 'client_runtime': 'crun'}}
        functional = {'results': [
            {'stack': 'baseline', 'workload': 'nginx-proxy', 'status': 'failed'}]}
        with TemporaryDirectory() as directory:
            output = Path(directory)
            status = run_benchmarks(None, configuration, stacks, {}, output, args, functional)
            self.assertEqual(status, 1)
            samples = json.loads((output / 'samples.json').read_text())
            self.assertEqual({row['status'] for row in samples}, {'unavailable'})
            self.assertEqual(len(samples), 4)
