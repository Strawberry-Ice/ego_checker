"""Synthetic read failures: retry whole files, never analyze a partial prefix."""
import io
import csv
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPOSITORY / 'src'), str(REPOSITORY)]

from ego_checker.data.csv_readers import read_imu_timestamps
from ego_checker.app.analyzer import analyze_part, _run_checks
from ego_checker.analysis.context import apply_imu_segment_context
from ego_checker.app.workflow import AnalysisTask, _AnalysisStopped
from ego_checker.app.cli import run_cli
from ego_checker.reporting.columns import ReportColumns
from ego_checker.reporting.outputs import generate_html, generate_result_csv, compute_stats


BASE = 1793146439956173
HEADER = 'timestamp_us,x,y,z,type\n'
GOOD = HEADER + ''.join(f'{BASE+i*1000},0,0,0,{kind}\n'
                        for i in range(40) for kind in ('accel', 'gyro'))
BAD = HEADER + f'{BASE},0,0,0,accel\n{BASE},0,0,0,gyro\n{BASE+1000},0\n'


class ImuReadFailureTests(unittest.TestCase):
    def setUp(self):
        temporary_root = REPOSITORY / 'build' / 'imu_read_tests'
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=temporary_root)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.imu = self.root / 'EGO_SN_imu_part0001.csv'
        self.imu.write_text(BAD, encoding='utf-8')
        self.camera = self.root / 'EGO_SN_camera_left_part0001_pts.csv'
        self.camera.write_text(f'timestamp_us\n{BASE+200}\n{BASE+33533}\n', encoding='utf-8')
        self.part = dict(name='part0001', path=self.root,
                         cameras={'left_rgb': [self.camera]}, imu=[self.imu], extra={})

    def test_permanent_format_failure_returns_no_prefix_after_three_reads(self):
        with patch.object(Path, 'open', side_effect=lambda *a, **k: io.StringIO(BAD)) as opened:
            ts, rows, error = read_imu_timestamps(self.imu)
        self.assertEqual(opened.call_count, 3)
        self.assertEqual((ts, rows), ([], []))
        self.assertIn('3次', error)
        self.assertIn('第4行', error)

    def test_third_attempt_recovers_without_appending_previous_prefixes(self):
        with patch.object(Path, 'open', side_effect=[io.StringIO(BAD), OSError('temporary read failure'), io.StringIO(GOOD)]) as opened:
            ts, rows, error = read_imu_timestamps(self.imu)
        self.assertEqual(opened.call_count, 3)
        self.assertEqual(error, '')
        self.assertEqual(ts, [BASE+i*1000 for i in range(40) for _ in range(2)])
        self.assertEqual(rows, list(range(80)))

    def test_normal_read_stops_after_one_attempt(self):
        with patch.object(Path, 'open', side_effect=lambda *a, **k: io.StringIO(GOOD)) as opened:
            ts, rows, error = read_imu_timestamps(self.imu)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(len(ts), 80)
        self.assertEqual(rows, list(range(80)))
        self.assertEqual(error, '')

    def test_second_attempt_succeeds_and_closes_both_streams(self):
        bad, good = io.StringIO(BAD), io.StringIO(GOOD)
        with patch.object(Path, 'open', side_effect=[bad, good]) as opened:
            ts, _, error = read_imu_timestamps(self.imu)
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(len(ts), 80)
        self.assertFalse(error)
        self.assertTrue(bad.closed and good.closed)

    def test_stop_between_attempts_is_not_retried_or_reported_as_read_error(self):
        with patch.object(Path, 'open', side_effect=lambda *a, **k: io.StringIO(BAD)) as opened:
            with patch('ego_checker.data.csv_readers.time.sleep'):
                with self.assertRaises(_AnalysisStopped):
                    read_imu_timestamps(self.imu, checkpoint=unittest.mock.Mock(
                        side_effect=[None, _AnalysisStopped()]))
        self.assertEqual(opened.call_count, 1)

    def test_parallel_reads_do_not_share_results_or_retry_state(self):
        good = self.root / 'valid_imu.csv'
        good.write_text(GOOD, encoding='utf-8')
        with ThreadPoolExecutor(max_workers=2) as executor:
            failed, success = list(executor.map(read_imu_timestamps, [self.imu, good]))
        self.assertEqual(failed[:2], ([], []))
        self.assertIn('3次', failed[2])
        self.assertEqual(len(success[0]), 80)
        self.assertEqual(success[2], '')

    def test_bad_timestamp_negative_empty_encoding_and_missing_file_are_errors(self):
        for content in (HEADER, HEADER+'bad,0,0,0,gyro\n', HEADER+'-1,0,0,0,gyro\n'):
            with self.subTest(content=content):
                self.imu.write_text(content, encoding='utf-8')
                ts, rows, error = read_imu_timestamps(self.imu)
                self.assertEqual((ts, rows), ([], []))
                self.assertIn('3次', error)
        self.imu.write_bytes(GOOD.encode('utf-8') + b'\xff')
        for path in (self.imu, self.root / 'missing_imu.csv'):
            ts, rows, error = read_imu_timestamps(path)
            self.assertEqual((ts, rows), ([], []))
            self.assertIn('3次', error)

    def test_failed_input_disables_imu_checks_and_reports_error(self):
        before = self.imu.read_bytes()
        result = analyze_part(self.part)
        self.assertEqual(result.business_status, 'ERROR')
        self.assertIn(str(self.imu), result.imu_error)
        self.assertEqual(result.imu_sync, {})
        self.assertIsNone(result.imu_drop)
        self.assertFalse(any(k.startswith('imu_') for k in result.checks))
        self.assertIn('interval_left_rgb', result.checks)
        self.assertEqual(before, self.imu.read_bytes())
        columns = ReportColumns([result])
        cells = dict(zip(columns.headers(), columns.row_cells(result)))
        sync = [v for k, v in cells.items() if k.startswith('IMU与')]
        self.assertTrue(sync)
        self.assertTrue(all(v.startswith('ERROR') for v in sync))
        self.assertTrue(cells['IMU丢帧'].startswith('ERROR'))
        self.assertNotIn('PASS', cells['IMU丢帧'])
        report = generate_html([result], self.root / 'report.html', self.root, {})
        self.assertIn('3次', report.read_text(encoding='utf-8'))
        csv_path = generate_result_csv([result], self.root / 'report.csv')
        with csv_path.open(encoding='utf-8-sig', newline='') as stream:
            self.assertEqual(next(csv.DictReader(stream)), cells)
        self.assertEqual(compute_stats([result])['errors'], 1)
        self.assertEqual(compute_stats([result])['normal'], 0)
        self.assertEqual(compute_stats([result])['abnormal'], 0)

    def test_cli_reports_source_and_attempts_with_error_exit_code(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = run_cli([str(self.root), '--out', str(self.root / 'reports_output')])
        self.assertEqual(code, 2)
        self.assertIn(str(self.imu), output.getvalue())
        self.assertIn('3次', output.getvalue())
        self.assertIn('ERROR', output.getvalue())

    def test_worker_publishes_read_error_and_report_without_crashing(self):
        logs, done, failed = [], [], []
        task = AnalysisTask(self.root, self.root / 'reports_output', {}, {},
                            log=logs.append, progress=lambda *a: None,
                            done=lambda *a: done.append(a), failed=failed.append,
                            stopped=lambda: None)
        task.run()
        self.assertFalse(failed)
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0][0][0].business_status, 'ERROR')
        self.assertTrue(any('3次' in line and str(self.imu) in line for line in logs))

    def test_worker_stop_during_retry_produces_stopped_report(self):
        done, stopped, failed = [], [], []
        task = AnalysisTask(self.root, self.root / 'reports_output', {}, {},
                            log=lambda *a: None, progress=lambda *a: None,
                            done=lambda *a: done.append(a), failed=failed.append,
                            stopped=lambda: stopped.append(True))
        # Request a real task stop during the wait between failed reads.
        with patch('ego_checker.data.csv_readers.time.sleep', side_effect=lambda _: task.stop()):
            task.run()
        self.assertFalse(failed)
        self.assertEqual(stopped, [True])
        self.assertIn('用户停止', done[0][0][0].error)
        self.assertFalse(done[0][0][0].imu_sync)

    def test_other_valid_source_cannot_hide_a_failed_source(self):
        other = self.root / 'WristCam-L_SN_imu_part0001.csv'
        other.write_text(GOOD, encoding='utf-8')
        for multi in (False, True):
            with self.subTest(multi=multi):
                part = dict(self.part, imu=[other, self.imu], _multi_device=multi)
                result = analyze_part(part)
                self.assertEqual(result.business_status, 'ERROR')
                self.assertEqual(result.imu_sync, {})
                self.assertIsNone(result.imu_drop)
                self.assertEqual(result.imu_drop_by_device, {})

    def test_fresh_analysis_recovers_after_file_is_restored(self):
        failed = analyze_part(self.part)
        self.assertEqual(failed.business_status, 'ERROR')
        self.imu.write_text(GOOD, encoding='utf-8')
        recovered = analyze_part(self.part)
        self.assertFalse(recovered.imu_error)
        self.assertTrue(recovered.imu_sync['left_rgb'].passed)

    def test_failed_neighbor_cannot_supply_its_valid_prefix(self):
        self.imu.write_text(GOOD + f'{BASE+40000},bad\n', encoding='utf-8')
        camera = self.root / 'EGO_SN_camera_left_part0002_pts.csv'
        camera.write_text(f'timestamp_us\n{BASE+39000}\n{BASE+72333}\n', encoding='utf-8')
        imu = self.root / 'EGO_SN_imu_part0002.csv'
        imu.write_text(HEADER + ''.join(f'{BASE+i*1000},0,0,0,gyro\n'
                                       for i in range(41, 76)), encoding='utf-8')
        next_part = dict(self.part, name='part0002', cameras={'left_rgb': [camera]}, imu=[imu])
        broken, current = analyze_part(self.part), analyze_part(next_part)
        apply_imu_segment_context([self.part, next_part], [broken, current])
        self.assertEqual(broken.business_status, 'ERROR')
        self.assertEqual(broken.imu_sync, {})
        self.assertEqual(current.imu_sync_context, {})
        self.assertEqual(current.imu_sync['left_rgb'].max_diff_us, 2000)
        self.assertFalse(current.imu_sync['left_rgb'].passed)

    def test_failed_recheck_clears_stale_results_and_never_calls_matching(self):
        self.imu.write_text(GOOD, encoding='utf-8')
        for multi in (False, True):
            with self.subTest(multi=multi):
                part = dict(self.part, _multi_device=multi)
                result = analyze_part(part)
                self.assertTrue(result.imu_sync)
                result.imu_error = 'injected failed read after a previous successful analysis'
                with patch('ego_checker.analysis.context.retry_edges', side_effect=AssertionError('must not match')):
                    apply_imu_segment_context([part], [result])
                self.assertEqual(result.imu_sync, {})
                self.assertEqual(result.imu_sync_context, {})
                self.assertIsNone(result.imu_drop)
                self.assertFalse(any(k.startswith('imu_') for k in result.over_frames_by_check))
                with patch('ego_checker.app.analyzer.check_imu_sync', side_effect=AssertionError('must not match')):
                    _run_checks(result, {})
                self.assertEqual(result.business_status, 'ERROR')


if __name__ == '__main__':
    unittest.main()
