"""流式会话分析：固定边界样本、超限判 FAIL、释放后报告仍可用。"""
from pathlib import Path
import unittest

from ego_checker.analysis.context import _mark_sync_failed
from ego_checker.app.analyzer import (BOUNDARY_CAM_SAMPLES, BOUNDARY_GRIP_SAMPLES,
                                      BOUNDARY_IMU_SAMPLES, extract_boundary_samples,
                                      release_part_data)
from ego_checker.domain.models import CameraData, PartResult, SyncResult


def _part(cam_counts=(1800,), imu_count=5000, roles=('left_rgb',)):
    r = PartResult(name='part0001', path=Path('.'))
    for index, count in enumerate(cam_counts):
        role = roles[index] if index < len(roles) else f'cam{index}'
        r.cameras[role] = CameraData(
            role=role, label=role, file=Path(f'{role}.csv'),
            timestamps=list(range(count)), rows=list(range(count)))
    r.imu = list(range(imu_count))
    r.imu_by_device = {'DEV': list(range(imu_count))}
    r.imu_frequency_hz = 1000.0
    r.imu_frequency_hz_by_device = {'DEV': 1000.0}
    return r


class FixedSampleLimitTests(unittest.TestCase):
    def test_sample_limits_are_fixed(self):
        self.assertEqual(BOUNDARY_CAM_SAMPLES, 12)
        self.assertEqual(BOUNDARY_IMU_SAMPLES, 1000)

    def test_camera_samples_keep_only_fixed_head_and_tail(self):
        r = _part(cam_counts=(1800,))
        samples = extract_boundary_samples(r)['cameras']['left_rgb']
        self.assertEqual(samples['head'], list(range(BOUNDARY_CAM_SAMPLES)))
        self.assertEqual(samples['tail'],
                         list(range(1800 - BOUNDARY_CAM_SAMPLES, 1800)))
        self.assertEqual(samples['count'], 1800)
        self.assertEqual(samples['first'], 0)
        self.assertEqual(samples['last'], 1799)
        self.assertEqual(samples['first_row'], 1)
        self.assertEqual(samples['last_row'], 1800)

    def test_imu_samples_keep_only_fixed_head_and_tail(self):
        r = _part(imu_count=5000)
        samples = extract_boundary_samples(r)['imu_by_device']['DEV']
        self.assertEqual(len(samples['head']), 1000)
        self.assertEqual(len(samples['tail']), 1000)
        self.assertEqual(samples['head'][0], 0)
        self.assertEqual(samples['tail'][-1], 4999)
        self.assertEqual(samples['count'], 5000)


class ReleaseTests(unittest.TestCase):
    def test_release_drops_bulk_timestamps_but_keeps_samples(self):
        r = _part(cam_counts=(1800,), imu_count=5000)
        r.imu_drop_sources = [list(range(5000))]
        extract_boundary_samples(r)
        release_part_data(r)
        self.assertTrue(r.streamed)
        self.assertTrue(all(not c.timestamps for c in r.cameras.values()))
        self.assertTrue(all(not c.rows for c in r.cameras.values()))
        self.assertIsNone(r.imu)
        self.assertEqual(r.imu_by_device, {})
        self.assertEqual(r.imu_drop_sources, [])
        kept = r.boundary_samples['cameras']['left_rgb']
        self.assertEqual(len(kept['head']), BOUNDARY_CAM_SAMPLES)
        self.assertEqual(len(kept['tail']), BOUNDARY_CAM_SAMPLES)

    def test_samples_survive_release(self):
        r = _part(cam_counts=(500,))
        extract_boundary_samples(r)
        before = dict(r.boundary_samples['cameras']['left_rgb'])
        release_part_data(r)
        after = r.boundary_samples['cameras']['left_rgb']
        for key in ('head', 'tail', 'count', 'first', 'last'):
            self.assertEqual(before[key], after[key])

    def test_release_drops_analysis_cache_and_grip_sources(self):
        """分析期 meta 缓存与夹爪原始序列不进入报告，释放时一并清空."""
        r = _part(cam_counts=(200,), imu_count=1000)
        r.frequency_cache = {
            ('groups', Path('.')): [Path('meta.json')],
            ('json', Path('meta.json')): {
                'streams': {'color': {'segments': [{'file': 'camera.csv'}]}}},
        }
        r.grip_by_device = {'DEV': list(range(500))}
        r.grip = list(range(500))
        r.grip_drop_sources = [list(range(500))]
        r.grip_drop_sources_by_device = {'DEV': r.grip_drop_sources[0]}
        extract_boundary_samples(r)
        release_part_data(r)
        self.assertEqual({}, r.frequency_cache)
        self.assertEqual([], r.grip_drop_sources)
        self.assertEqual({}, r.grip_drop_sources_by_device)
        # 报告仍需的夹爪首尾样本保留，不受原始序列释放影响。
        self.assertEqual(r.grip_by_device['DEV'],
                         list(range(BOUNDARY_GRIP_SAMPLES))
                         + list(range(500 - BOUNDARY_GRIP_SAMPLES, 500)))
        self.assertEqual(r.grip,
                         list(range(BOUNDARY_GRIP_SAMPLES))
                         + list(range(500 - BOUNDARY_GRIP_SAMPLES, 500)))


class TruncationVerdictTests(unittest.TestCase):
    def test_oversize_samples_mark_fail_with_detail(self):
        r = _part()
        r.cam_sync = {'left_rgb': SyncResult(base_role='left_rgb')}
        r.imu_sync = {'left_rgb': SyncResult(base_role='left_rgb')}
        r.checks = {'cam_sync_left_rgb': True, 'imu_sync_left_rgb': True}
        _mark_sync_failed(r, 'next', 'left_rgb',
                          f'超出固定保留样本（相机 {BOUNDARY_CAM_SAMPLES} 条）',
                          kinds=('cam_sync',))
        self.assertFalse(r.checks['cam_sync_left_rgb'])
        self.assertTrue(r.checks['imu_sync_left_rgb'])
        self.assertTrue(r.boundary_truncation_errors)
        self.assertIn('超出固定保留样本', r.boundary_truncation_errors[0])
        self.assertTrue(any('判 FAIL' in notice for notice in r.notices))




class GripStreamingTests(unittest.TestCase):
    def test_grip_keeps_fixed_head_and_tail_after_release(self):
        from ego_checker.app.analyzer import BOUNDARY_GRIP_SAMPLES
        r = _part(cam_counts=(100,))
        r.grip_by_device = {'DEV': list(range(500))}
        r.grip = list(range(500))
        extract_boundary_samples(r)
        release_part_data(r)
        self.assertEqual(BOUNDARY_GRIP_SAMPLES, 10)
        kept = r.grip_by_device['DEV']
        self.assertEqual(kept, list(range(10)) + list(range(490, 500)))
        self.assertEqual(r.grip, list(range(10)) + list(range(490, 500)))

    def test_grip_samples_recorded_with_count(self):
        r = _part(cam_counts=(100,))
        r.grip_by_device = {'DEV': list(range(500))}
        samples = extract_boundary_samples(r)['grip_by_device']['DEV']
        self.assertEqual(samples['count'], 500)
        self.assertEqual(samples['first'], 0)
        self.assertEqual(samples['last'], 499)
        self.assertEqual(len(samples['head']), 10)
        self.assertEqual(len(samples['tail']), 10)


class StreamedEquivalenceTests(unittest.TestCase):
    """开关 stream_release 时判定与报告输出必须一致."""

    def test_streamed_matches_full_retention(self):
        import tempfile
        from ego_checker.app.analyzer import run_analysis
        from ego_checker.reporting.columns import ReportColumns
        from tests.fixtures.recording_fixture import create_recording_fixture

        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            options = {'input_mode': 'single'}
            full, _ = run_analysis(root, dict(options, stream_release=False))
            streamed, _ = run_analysis(root, dict(options, stream_release=True))
            self.assertEqual(len(full), len(streamed))
            self.assertTrue(all(r.streamed for r in streamed))

            full_cols = ReportColumns(full)
            streamed_cols = ReportColumns(streamed)
            self.assertEqual(full_cols.headers(), streamed_cols.headers())
            for left, right in zip(full, streamed):
                self.assertEqual(left.business_status, right.business_status, left.name)
                self.assertEqual(dict(left.checks), dict(right.checks), left.name)
                self.assertEqual(left.over_frames_by_check, right.over_frames_by_check,
                                 left.name)
                self.assertEqual(full_cols.row_cells(left),
                                 streamed_cols.row_cells(right), left.name)


class SharedFrequencyCacheTests(unittest.TestCase):
    def test_run_analysis_uses_one_cache_and_release_detaches(self):
        """CLI 整轮共用一份按路径键的缓存；单段释放只解除引用."""
        import tempfile
        from unittest.mock import patch
        from ego_checker.app.analyzer import run_analysis
        from ego_checker.data.camera_frequency import resolve_camera_frequency
        from tests.fixtures.recording_fixture import create_recording_fixture

        caches = []

        def spy(source, role, cache=None):
            caches.append(cache)
            return resolve_camera_frequency(source, role, cache)

        with tempfile.TemporaryDirectory() as tmp:
            root = create_recording_fixture(Path(tmp))
            with patch('ego_checker.app.analyzer.resolve_camera_frequency',
                       side_effect=spy):
                results, error = run_analysis(root, {'input_mode': 'single'})
        self.assertEqual('', error)
        self.assertGreaterEqual(len(caches), 2)
        self.assertEqual(1, len({id(cache) for cache in caches}))
        shared = caches[0]
        self.assertTrue(shared)
        for result in results:
            self.assertEqual({}, result.frequency_cache)
        self.assertTrue(shared, '单段释放不得原地清空整轮共享缓存')


class BoundaryOnlySampleTests(unittest.TestCase):
    def test_boundary_only_keeps_camera_and_imu_source_endpoints_without_bulk_samples(self):
        class Sequence(list):
            pass

        r = _part(cam_counts=(1800,), imu_count=5000)
        sequence = Sequence(range(5000))
        sequence.source_rows = list(range(5000))
        sequence.source = 'imu.csv'
        sequence.sensor_type = 'accel'
        r.imu_drop_sources = [sequence]
        samples = extract_boundary_samples(r, boundary_only=True)
        self.assertEqual(1800, samples['cameras']['left_rgb']['count'])
        self.assertEqual(12, len(samples['cameras']['left_rgb']['head']))
        self.assertEqual(5000, samples['imu_sources'][0]['count'])
        self.assertEqual({}, samples['imu_by_device'])
        self.assertNotIn('imu', samples)
        self.assertNotIn('grip_by_device', samples)
        release_part_data(r)
        self.assertTrue(r.streamed)
        self.assertEqual(1800, r.boundary_samples['cameras']['left_rgb']['count'])
        self.assertTrue(all(not c.timestamps for c in r.cameras.values()))


if __name__ == '__main__':
    unittest.main()
