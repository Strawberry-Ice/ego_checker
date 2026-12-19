"""First-read reuse and incremental synchronization contracts."""
from collections import Counter
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.analysis.boundaries import analyze_boundaries
from ego_checker.analysis.context import apply_cam_segment_context, apply_imu_segment_context
from ego_checker.analysis.timing import check_cam_sync, check_imu_sync
from ego_checker.analysis.sync_edges import retry_edges
from ego_checker.data.csv_readers import read_csv_timestamps
from ego_checker.domain.models import CameraData, PartResult
from ego_checker.domain.numeric import _percentile


class SegmentOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def part(self, number, a, b, rows_a=None, rows_b=None):
        path = self.root / f'part{number:04d}'
        path.mkdir(exist_ok=True)
        cameras = {role: CameraData(role, role, path / f'{role}.csv', timestamps,
                                    rows or list(range(len(timestamps))))
                   for role, timestamps, rows in (
                       ('left_rgb', a, rows_a), ('right_rgb', b, rows_b))}
        result = PartResult(path.name, path, cameras=cameras)
        result.cam_sync = check_cam_sync(cameras)
        part = dict(name=path.name, path=path,
                    cameras={role: [cam.file] for role, cam in cameras.items()}, imu=[], mcap=None)
        return part, result

    def test_only_failed_edge_queries_change_with_exact_statistics(self):
        previous = self.part(1, [0], [0, 10_000])
        current = self.part(2, [10_000, 20_000, 30_000], [20_000, 30_000])
        result = current[1]
        local = dict(result.cam_sync)
        self.assertTrue(all(not sr.passed for sr in local.values()))
        apply_cam_segment_context([previous[0], current[0]], [previous[1], result])
        for role, sr in result.cam_sync.items():
            self.assertTrue(sr.passed)
            self.assertEqual(sr.context_hits, 1)
            self.assertEqual(sr.max_diff_us, 0)
            self.assertEqual(sr.mean_diff_us, 0)
            self.assertEqual(sr.p95_diff_us, 0)
            self.assertIs(sr.local_result, local[role])
        # Repeated calls without the neighboring source restore the local result.
        apply_cam_segment_context([current[0]], [result])
        for role in local:
            self.assertIs(result.cam_sync[role], local[role])
            self.assertFalse(result.checks[f'cam_sync_{role}'])
        self.assertFalse(result.cam_sync_context)

    def test_bidirectional_matching_retains_physical_rows(self):
        _, result = self.part(2, [20_000, 30_000], [10_000, 20_000, 30_000],
                              [40, 50], [10, 20, 30])
        sr = result.cam_sync['left_rgb']
        self.assertFalse(sr.passed)  # Every left frame passes forward; reverse detects missing frame.
        event = sr.abnormal[0]
        self.assertEqual((event.row_index, event.b_row_index), (40, 10))
        self.assertEqual(event.value_us, abs(event.ts_a - event.ts_b))
        updated = retry_edges(sr, {'previous': {'left_rgb': [(10_000, 77)]}})
        self.assertTrue(updated.passed)
        match = updated.context_matches[0]
        self.assertEqual((match.cam, match.row_index, match.b_row_index), ('right_rgb', 10, 77))
        self.assertEqual(match.value_us, abs(match.ts_a-match.ts_b))

    def test_normal_pairs_are_not_replaced_by_closer_neighbor(self):
        previous = self.part(1, [0, 10_000], [0, 10_000])
        current = self.part(2, [10_000, 20_000], [10_500, 20_500])
        baseline = dict(current[1].cam_sync)
        with patch('ego_checker.analysis.sync_edges.bisect_left', side_effect=AssertionError('no lookup')):
            apply_cam_segment_context([previous[0], current[0]], [previous[1], current[1]])
        for role, sr in current[1].cam_sync.items():
            self.assertIs(sr, baseline[role])
            self.assertEqual(sr.max_diff_us, 500)
        self.assertFalse(current[1].cam_sync_context)

    def test_interior_failure_cannot_be_rescued_by_neighbor(self):
        previous = self.part(1, [20_000], [20_000])
        current = self.part(2, [10_000, 20_000, 30_000], [10_000, 30_000])
        baseline = dict(current[1].cam_sync)
        apply_cam_segment_context([previous[0], current[0]], [previous[1], current[1]])
        self.assertFalse(current[1].cam_sync_context)
        self.assertTrue(all(sr is baseline[role] for role, sr in current[1].cam_sync.items()))

    def test_incremental_percentiles_equal_full_statistics(self):
        _, result = self.part(1, [10_000, 20_010, 30_020], [20_000, 30_000])
        local = result.cam_sync['left_rgb']
        updated = retry_edges(local, {'previous': {'right_rgb': [(10_003, 90)]}})
        expected = [3, 10, 20, 10, 20]
        self.assertEqual(local.diff_counts, Counter([10_000, 10, 20, 10, 20]))
        self.assertEqual(updated.mean_diff_us, sum(expected)/len(expected))
        self.assertEqual(updated.p95_diff_us, _percentile(sorted(expected), .95))
        self.assertEqual(updated.p50_diff_us, _percentile(sorted(expected), .50))

    def test_failed_neighbor_match_keeps_traceable_local_evidence(self):
        _, result = self.part(1, [10_000, 20_000], [20_000])
        local = result.cam_sync['left_rgb']
        updated = retry_edges(local, {'previous': {'right_rgb': [(8_000, 9)]}})
        self.assertIs(updated, local)
        self.assertEqual(updated.abnormal[0].value_us,
                         abs(updated.abnormal[0].ts_a-updated.abnormal[0].ts_b))

    def test_cancel_during_edge_retry_is_not_swallowed(self):
        _, result = self.part(1, [10_000, 20_000], [20_000])
        def stopped():
            raise RuntimeError('cancelled')
        with self.assertRaisesRegex(RuntimeError, 'cancelled'):
            retry_edges(result.cam_sync['left_rgb'],
                        {'previous': {'right_rgb': [(10_000, 9)]}}, stopped)

    def boundary_parts(self):
        pairs = []
        for n, timestamps in ((1, [1_000_000]), (2, [1_016_667])):
            path = self.root / f'part{n:04d}'
            path.mkdir()
            file = path / 'EGO_SN_camera_left_pts.csv'
            file.write_text('timestamp_us\n' + '\n'.join(map(str, timestamps)) + '\n', encoding='utf-8')
            (path/'meta_EGO_SN.json').write_text(json.dumps(
                {'streams': {'color_left': {'fps': 60}}}), encoding='utf-8')
            ts, rows, error = read_csv_timestamps(file)
            self.assertFalse(error)
            camera = CameraData('left_rgb', 'left', file, ts, rows)
            result = PartResult(path.name, path, cameras={'left_rgb': camera}, checks_completed=True,
                                source_read_audits={str(file): ts.read_audit})
            part = dict(name=path.name, path=path, cameras={'left_rgb': [file]}, imu=[], mcap=None)
            pairs.append((part, result))
        return [p for p, _ in pairs], [r for _, r in pairs]

    def test_boundary_reuses_first_read_and_one_record_with_configured_period(self):
        parts, results = self.boundary_parts()
        class EndpointsOnly(list):
            def __iter__(self):
                raise AssertionError('must not scan sequence')
        for result in results:
            camera = result.cameras['left_rgb']
            camera.timestamps = EndpointsOnly(camera.timestamps)
        with patch('ego_checker.analysis.boundaries._read_edges', side_effect=AssertionError('no reread')):
            rows = analyze_boundaries(parts, results)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['结论'], 'PASS')
        self.assertAlmostEqual(rows[0]['理论周期ms'], 1000/60)
        self.assertEqual(rows[0]['前末数据行'], 1)
        self.assertIn('streams.color_left.fps', rows[0]['说明'])

    def test_missing_camera_configuration_without_samples_stays_unverified(self):
        parts, results = self.boundary_parts()
        for part in parts:
            (part['path']/'meta_EGO_SN.json').unlink()
        rows = analyze_boundaries(parts, results)
        self.assertEqual(rows[0]['结论'], 'UNVERIFIED')
        self.assertIn('时间戳样本不足', rows[0]['说明'])

    def test_missing_camera_configuration_falls_back_to_timestamp_period(self):
        pairs = []
        for n, start in ((1, 1_000_000), (2, 1_400_000)):
            path = self.root / 'fallback' / f'part_{n:03d}'
            path.mkdir(parents=True)
            file = path / f'EGO_SN_camera_left_part{n:04d}_pts.csv'
            timestamps = [start + i * 33333 for i in range(12)]
            file.write_text('timestamp_us\n' + '\n'.join(map(str, timestamps)) + '\n',
                            encoding='utf-8')
            ts, rows, error = read_csv_timestamps(file)
            self.assertFalse(error)
            camera = CameraData('left_rgb', 'left', file, ts, rows)
            result = PartResult(path.name, path, cameras={'left_rgb': camera},
                                checks_completed=True,
                                source_read_audits={str(file): ts.read_audit})
            part = dict(name=path.name, path=path, cameras={'left_rgb': [file]},
                        imu=[], mcap=None)
            pairs.append((part, result))
        rows = analyze_boundaries([p for p, _ in pairs], [r for _, r in pairs])
        self.assertEqual(rows[0]['结论'], 'PASS')
        self.assertAlmostEqual(rows[0]['理论周期ms'], 33333 / 1000, places=6)
        self.assertIn('时间戳', rows[0]['说明'])
        self.assertIn('推定', rows[0]['说明'])

    def test_missing_configuration_with_one_sided_samples_uses_available_side(self):
        pairs = []
        for n, timestamps in ((1, [1_000_000 + i * 33333 for i in range(12)]),
                              (2, [1_400_000])):
            path = self.root / 'fallback_one_side' / f'part_{n:03d}'
            path.mkdir(parents=True)
            file = path / f'EGO_SN_camera_left_part{n:04d}_pts.csv'
            file.write_text('timestamp_us\n' + '\n'.join(map(str, timestamps)) + '\n',
                            encoding='utf-8')
            ts, rows, error = read_csv_timestamps(file)
            self.assertFalse(error)
            camera = CameraData('left_rgb', 'left', file, ts, rows)
            result = PartResult(path.name, path, cameras={'left_rgb': camera},
                                checks_completed=True,
                                source_read_audits={str(file): ts.read_audit})
            part = dict(name=path.name, path=path, cameras={'left_rgb': [file]},
                        imu=[], mcap=None)
            pairs.append((part, result))
        rows = analyze_boundaries([p for p, _ in pairs], [r for _, r in pairs])
        self.assertEqual(rows[0]['结论'], 'PASS')
        self.assertAlmostEqual(rows[0]['理论周期ms'], 33333 / 1000, places=6)
        self.assertIn('后段样本不足', rows[0]['说明'])

    def test_inconsistent_inferred_periods_stay_unverified(self):
        pairs = []
        for n, start, step in ((1, 1_000_000, 33333), (2, 1_400_000, 40000)):
            path = self.root / 'fallback_conflict' / f'part_{n:03d}'
            path.mkdir(parents=True)
            file = path / f'EGO_SN_camera_left_part{n:04d}_pts.csv'
            timestamps = [start + i * step for i in range(12)]
            file.write_text('timestamp_us\n' + '\n'.join(map(str, timestamps)) + '\n',
                            encoding='utf-8')
            ts, rows, error = read_csv_timestamps(file)
            self.assertFalse(error)
            camera = CameraData('left_rgb', 'left', file, ts, rows)
            result = PartResult(path.name, path, cameras={'left_rgb': camera},
                                checks_completed=True,
                                source_read_audits={str(file): ts.read_audit})
            part = dict(name=path.name, path=path, cameras={'left_rgb': [file]},
                        imu=[], mcap=None)
            pairs.append((part, result))
        rows = analyze_boundaries([p for p, _ in pairs], [r for _, r in pairs])
        self.assertEqual(rows[0]['结论'], 'UNVERIFIED')
        self.assertIn('推定', rows[0]['说明'])
        self.assertIn('不一致', rows[0]['说明'])

    def test_changed_or_incomplete_source_cannot_publish_pass(self):
        parts, results = self.boundary_parts()
        file = results[0].cameras['left_rgb'].file
        file.write_text(file.read_text() + ''.join(f'{1_000_001+i}\n' for i in range(60))
                        + 'broken\n', encoding='utf-8')
        self.assertEqual(analyze_boundaries(parts, results)[0]['结论'], 'ERROR')
        ts, rows, error = read_csv_timestamps(file)
        # The compatibility reader still exposes usable records; its audit
        # prevents those partial records from silently certifying a boundary.
        self.assertFalse(error)
        results[0].source_read_audits[str(file)] = ts.read_audit
        output = analyze_boundaries(parts, results)[0]
        self.assertEqual(output['结论'], 'ERROR')
        self.assertIn('时间戳无效', output['说明'])


if __name__ == '__main__':
    unittest.main()
