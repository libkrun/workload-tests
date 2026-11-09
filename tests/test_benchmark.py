# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import tempfile
import unittest

from workload_tests.benchmark import parse_dns, parse_redis, parse_wrk
from workload_tests.statistics import compare, summarize
from workload_tests.report import write_report


class BenchmarkTests(unittest.TestCase):
    def test_wrk_units_and_errors(self):
        data = dict(requests=100, duration_us=2000000, bytes=1048576,
                    errors=0, bad_responses=0, p50_us=100, p95_us=200, p99_us=300)
        row = parse_wrk('KRUN_BENCH ' + json.dumps(data))
        self.assertEqual(row['requests_per_second'], 50)
        self.assertEqual(row['mib_per_second'], 0.5)
        self.assertEqual(row['p95_ms'], 0.2)
        for field in ['errors', 'bad_responses']:
            with self.subTest(field=field), self.assertRaises(AssertionError):
                parse_wrk('KRUN_BENCH ' + json.dumps({**data, field: 1}))

    def test_missing_or_duplicate_wrk_result_rejected(self):
        for text in ['', 'KRUN_BENCH {}\nKRUN_BENCH {}']:
            with self.assertRaises(AssertionError):
                parse_wrk(text)

    def test_redis_csv(self):
        row = parse_redis('"test","rps","avg","min","p50","p95","p99","max"\n'
                          '"GET","12345.67","0.5","0.1","0.4","0.8","1.2","5"\n')
        self.assertEqual(row['p95_ms'], 0.8)
        self.assertEqual(row['requests_per_second'], 12345.67)
        for text in ['', '"GET","nan","0","0","0","0","0"']:
            with self.assertRaises(AssertionError):
                parse_redis(text)

    def test_dns_loss_and_error_responses_rejected(self):
        text = ('Queries sent: 100\nQueries completed: 100 (100.00%)\nQueries lost: 0 (0.00%)\n'
                'Response codes: NOERROR 100 (100.00%)\nQueries per second: 50\n'
                'Average Latency (s): 0.002\nLatency StdDev (s): 0.001\nRun time (s): 2\n')
        self.assertEqual(parse_dns(text)['mean_ms'], 2)
        for bad in [text.replace('Queries lost: 0', 'Queries lost: 1'), text.replace('NOERROR', 'SERVFAIL'),
                    text.replace('Queries completed: 100', 'Queries completed: 99')]:
            with self.assertRaises(AssertionError):
                parse_dns(bad)

    def test_paired_comparison_direction_and_determinism(self):
        baseline = [100, 101, 99, 100, 100, 99, 101]
        slower = compare(baseline, [x * 0.8 for x in baseline])
        self.assertAlmostEqual(slower['median_change_percent'], -20)
        self.assertTrue(slower['regression_candidate'])
        self.assertEqual(slower, compare(baseline, [x * 0.8 for x in baseline]))
        self.assertFalse(compare(baseline, [x * 0.8 for x in baseline], False)['regression_candidate'])
        self.assertFalse(compare(baseline, baseline)['regression_candidate'])

    def test_incomplete_pairs_and_invalid_samples_rejected(self):
        for baseline, candidate in [([1], [1]), ([1, 2, 3], [1, 2]), ([1, 0, 3], [1, 2, 3])]:
            with self.assertRaises(ValueError):
                compare(baseline, candidate)
        with self.assertRaises(ValueError):
            summarize([float('nan')])

    def test_report_does_not_compare_a_partially_failed_workload(self):
        rows = [{'stack': stack, 'workload': 'nginx', 'profile': 'http-small', 'round': i,
                 'status': 'passed', 'metrics': {'requests_per_second': 100, 'p95_ms': 1}}
                for stack in ['old', 'new'] for i in range(3)]
        rows[0]['status'] = 'failed'
        rows[0]['error'] = 'socket timeout'
        with tempfile.TemporaryDirectory() as directory:
            report = write_report(Path(directory), rows, [], {'baseline': 'old', 'candidate': 'new'}, 3)
            self.assertNotIn('throughput_comparison', report['profiles']['http-small'])
            self.assertEqual(report['profiles']['http-small']['old']['passed'], 2)
            self.assertIn('no valid comparison', (Path(directory) / 'report.md').read_text())
