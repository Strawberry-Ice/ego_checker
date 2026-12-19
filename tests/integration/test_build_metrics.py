"""Actual test processes, failure propagation and timing evidence, without packaging/VM."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import tools.build.metrics as metrics


class BuildMetricsTests(unittest.TestCase):
    def test_modules_are_parallel_and_failed_modules_are_preserved(self):
        with tempfile.TemporaryDirectory(prefix='build-metrics-') as temporary:
            root = Path(temporary)
            (root / 'tests').mkdir()
            for index in range(4):
                (root / 'tests' / f'test_fixture_{index}.py').write_text(
                    'import unittest,time\n'
                    'class Fixture(unittest.TestCase):\n'
                    ' def test_run(self):\n'
                    '  time.sleep(.2)\n'
                    f'  self.assertEqual({index}, {index if index != 2 else 0})\n')
            report = root / 'report.json'
            with redirect_stdout(io.StringIO()):
                status = metrics.run_test_modules(root, sys.executable, 4, report)
            data = json.loads(report.read_text())
            self.assertEqual(status, 1)
            self.assertEqual(data['jobs'], 1 if sys.platform == 'win32' else 4)
            self.assertEqual(data['module_count'], 4)
            self.assertEqual(sum(item['tests'] for item in data['modules']), 4)
            self.assertEqual([item['module'] for item in data['modules'] if item['exit_code']],
                             ['test_fixture_2.py'])
            if sys.platform == 'win32':
                self.assertGreaterEqual(data['wall_seconds'], data['module_seconds_sum'])
            else:
                self.assertLess(data['wall_seconds'], data['module_seconds_sum'])
            self.assertTrue(all(item['seconds'] >= .2 for item in data['modules']))

    def test_empty_discovery_or_import_failure_is_not_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'tests').mkdir()
            with self.assertRaisesRegex(RuntimeError, 'No test modules'):
                metrics.run_test_modules(root, sys.executable, 16, root / 'report.json')
            (root / 'tests/test_broken.py').write_text('raise RuntimeError("injected import failure")')
            with redirect_stdout(io.StringIO()):
                self.assertEqual(metrics.run_test_modules(root, sys.executable, 16, root / 'report.json'), 1)
            self.assertNotEqual(json.loads((root / 'report.json').read_text())['modules'][0]['status'], 'PASS')

    def test_timeout_reports_error_and_finishes_remaining_modules(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'tests').mkdir()
            (root / 'tests/test_wait.py').write_text('import time; time.sleep(10)')
            with redirect_stdout(io.StringIO()):
                self.assertEqual(metrics.run_test_modules(root, sys.executable, 16,
                                                         root / 'report.json', timeout=.1), 1)
            data = json.loads((root / 'report.json').read_text())
            self.assertEqual(data['modules'][0]['status'], 'ERROR')

    def test_nested_modules_with_identical_names_keep_package_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'tests').mkdir()
            (root / 'tests/__init__.py').write_text('')
            for name, number in [('unit', 1), ('integration', 2)]:
                folder = root / 'tests' / name
                folder.mkdir()
                (folder / '__init__.py').write_text('')
                (folder / 'helper.py').write_text(f'VALUE = {number}\n')
                (folder / 'test_same.py').write_text(
                    'import unittest\nfrom .helper import VALUE\n'
                    'class Nested(unittest.TestCase):\n'
                    f' def test_value(self): self.assertEqual(VALUE, {number})\n')
            with redirect_stdout(io.StringIO()):
                self.assertEqual(metrics.run_test_modules(root, sys.executable, 2, root / 'report.json'), 0)
            data = json.loads((root / 'report.json').read_text())
            self.assertEqual({m['module'] for m in data['modules']},
                             {'unit/test_same.py', 'integration/test_same.py'})
            self.assertEqual(sum(m['tests'] for m in data['modules']), 2)

    def test_packaged_module_level_skip_is_recorded_as_skip_not_pass_or_import_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'tests').mkdir()
            (root / 'tests/__init__.py').write_text('')
            (root / 'tests/test_platform.py').write_text(
                'import unittest\nraise unittest.SkipTest("platform does not apply")\n')
            with redirect_stdout(io.StringIO()):
                self.assertEqual(metrics.run_test_modules(root, sys.executable, 1, root / 'report.json'), 0)
            record = json.loads((root / 'report.json').read_text())['modules'][0]
            self.assertEqual(record['status'], 'SKIP')
            self.assertEqual((record['tests'], record['skipped']), (1, 1))

    def test_failed_stage_keeps_timing_and_exit_code(self):
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / 'timing.json'
            timer = metrics.BuildTiming('linux', report)
            with self.assertRaises(subprocess.CalledProcessError):
                timer.command('injected', 'test', [sys.executable, '-c', 'raise SystemExit(7)'])
            with redirect_stdout(io.StringIO()):
                timer.finish(7)
            data = json.loads(report.read_text())
            self.assertEqual(data['exit_code'], 7)
            self.assertEqual(data['stages'][0]['exit_code'], 7)
            self.assertGreaterEqual(data['total_seconds'], data['test_seconds'])

    def test_unexecuted_tests_and_stale_summary_are_not_zero_or_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / 'timing.json'
            timer = metrics.BuildTiming('linux', report)
            output = io.StringIO()
            with redirect_stdout(output):
                timer.finish(1)
            self.assertIn('测试耗时=未取得/未验证', output.getvalue())
            data = json.loads(report.read_text())
            self.assertIsNone(data['test_seconds'])
            result = subprocess.run([sys.executable, '-B', str(metrics.ROOT / 'tools/build/metrics.py'),
                                     'summary', str(report)], capture_output=True, text=True,
                                    env=dict(os.environ, FSYNC_BUILD_RUN_ID='another-run'), timeout=10)
            self.assertIn('未取得本轮时长', result.stdout)
            self.assertNotIn('退出码=0', result.stdout)

    def test_native_timing_rejects_foreign_or_invalid_evidence(self):
        valid = dict(run_id='job', exit_code=0, total_seconds=1.5, test_seconds=.5)
        self.assertEqual(metrics.validate_native_timing(valid, 'job'), valid)
        for invalid in ({**valid, 'run_id': 'old'}, {**valid, 'test_seconds': float('nan')},
                        {**valid, 'total_seconds': -1}, {**valid, 'test_seconds': True},
                        {**valid, 'test_seconds': 2}, {**valid, 'test_seconds': None}):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                metrics.validate_native_timing(invalid, 'job')

    def test_linux_entry_sets_sixteen_workers_and_has_no_fake_pyinstaller_jobs(self):
        script = (metrics.ROOT / 'tools/build/linux.sh').read_text(encoding='utf-8')
        self.assertIn('tools/build/metrics.py linux --jobs 16', script)
        self.assertNotIn('PyInstaller -j', script)


if __name__ == '__main__':
    unittest.main()
