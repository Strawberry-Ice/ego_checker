"""Memory ownership and report publication regression tests (synthetic inputs)."""
import builtins
from collections import Counter
import os
from pathlib import Path
import tempfile
import tracemalloc
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from ego_checker.data.csv_readers import SensorSequence, SourceRowIndex, imu_source_sequences
from ego_checker.domain.models import (AbnormalFrame, CameraData, IntervalResult,
                                       PartResult, SyncResult)
from ego_checker.analysis.context import apply_imu_segment_context
from ego_checker.analysis.sync_edges import EdgeQuery, retry_edges
from ego_checker.analysis.timing import check_imu_sync
from ego_checker.app.analyzer import _run_checks, compact_part_details
from ego_checker.runtime.control import AnalysisStopped
from ego_checker.reporting.outputs import generate_html


class MemoryOptimizationTests(unittest.TestCase):
    def test_compacted_details_keep_exact_counts_and_bounded_samples(self):
        abnormal = [AbnormalFrame(index + 2, index, 20_000, 10_000)
                    for index in range(600)]
        interval = IntervalResult(abnormal=abnormal)
        result = PartResult(name='part0001', path=Path('.'),
                            intervals={'left': interval},
                            over_frames_by_check={'interval_left': abnormal})

        compact_part_details(result)

        self.assertEqual(600, interval.abnormal_count)
        self.assertEqual(200, len(interval.abnormal))
        self.assertEqual(600, result.over_frame_counts['interval_left'])
        self.assertEqual(200, len(result.over_frames_by_check['interval_left']))
        from ego_checker.reporting.outputs import _render_detail
        rendered = _render_detail('interval', (interval, 'left'))
        self.assertIn('异常600个', rendered)
        self.assertIn('还有 550 条', rendered)

    def test_compacted_sync_result_can_still_be_rechecked(self):
        abnormal = [AbnormalFrame(index + 2, index, 20_000, 10_000)
                    for index in range(600)]
        query = EdgeQuery(abnormal[0], 'left', 'left', 0, 10, ('imu',), 'previous')
        sync = SyncResult(matched_frames=600, over_count=600, abnormal=abnormal,
                          edge_queries=[query], diff_counts=Counter({20_000: 600}))
        result = PartResult(name='part0001', path=Path('.'), imu_sync={'left': sync})

        compact_part_details(result)
        compensated = retry_edges(sync, {'previous': {'imu': [(10, 3)]}})

        self.assertEqual(599, compensated.over_count)
        self.assertEqual(599, compensated.abnormal_count)
        self.assertEqual(199, len(compensated.abnormal))
        restored = retry_edges(compensated, {})
        self.assertIs(restored, sync)
        self.assertEqual(600, restored.abnormal_count)

    def test_frame_capture_retains_camera_anomalies_until_capture_finishes(self):
        abnormal = [AbnormalFrame(index + 2, index, 20_000, 10_000)
                    for index in range(600)]
        camera = SyncResult(mode='camera', abnormal=abnormal)
        imu = SyncResult(mode='imu', abnormal=abnormal)
        result = PartResult(name='part0001', path=Path('.'),
                            cam_sync={'left': camera}, imu_sync={'left': imu})

        compact_part_details(result, clear_retry_state=True, keep_camera_anomalies=True)
        self.assertEqual(600, len(camera.abnormal))
        self.assertEqual(200, len(imu.abnormal))
        self.assertEqual(599, camera.abnormal[-1].row_index)

        compact_part_details(result, clear_retry_state=True)
        self.assertEqual(200, len(camera.abnormal))
        self.assertEqual(600, camera.abnormal_count)

    def test_device_sort_reuse_preserves_camera_order_and_clock_ownership(self):
        roles = ['left_rgb', 'wrist_left', 'right_rgb']
        cameras = {role: CameraData(role, role, Path(role+'.csv'),
            [1_000_500 if role == 'wrist_left' else 1500], [7], 1) for role in roles}
        result = PartResult(name='part0001', path=Path('.'), multi_device=True,
            cameras=cameras, imu=[1000, 2000, 1_000_000, 1_001_000],
            imu_by_device={'A': [1000, 2000], 'B': [1_000_000, 1_001_000]},
            imu_frequency_hz_by_device={'A': 1000, 'B': 1000},
            camera_device_by_role={'left_rgb': 'A', 'wrist_left': 'B', 'right_rgb': 'A'})
        with patch('ego_checker.app.analyzer.check_imu_sync', wraps=check_imu_sync) as check:
            _run_checks(result, {})
        self.assertEqual(check.call_count, 2)
        self.assertEqual(list(result.imu_sync), roles)
        self.assertTrue(all(item.max_diff_us == 500 for item in result.imu_sync.values()))

    def test_compact_index_keeps_duplicates_order_and_actual_rows(self):
        times, rows = [20, 10, 10, 30], [7, 11, 15, 22]
        index = SourceRowIndex(times, rows)
        self.assertEqual(list(index.timestamps), [10, 10, 20, 30])
        self.assertEqual(list(index.rows), [11, 15, 7, 22])
        self.assertEqual(index.get(10), 11)
        self.assertEqual(index.get(30), 22)
        self.assertEqual(index.get(12, 'missing'), 'missing')
        self.assertEqual(times, [20, 10, 10, 30])
        self.assertEqual(rows, [7, 11, 15, 22])
        huge = SourceRowIndex([10**25], [10**25])
        self.assertEqual(huge.get(10**22), 10**25)

    def test_cross_segment_sort_memory_does_not_grow_with_all_parts(self):
        count, records = 12, 40000
        parts, results = [], []
        for number in range(count):
            directory = Path('synthetic') / f'part{number:04d}'
            source = directory / 'imu.csv'
            camera = directory / 'camera.csv'
            timestamps = list(range(number * records * 1000, (number + 1) * records * 1000, 1000))
            parts.append(dict(path=directory, name=directory.name,
                              imu=[source], cameras={'left': [camera]}))
            results.append(PartResult(name=directory.name, path=directory,
                imu=timestamps, imu_frequency_hz=1000,
                cameras={'left': CameraData('left', 'left', camera, [timestamps[0]], [4], 1)}))
        tracemalloc.start()
        try:
            apply_imu_segment_context(parts, results)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        # Eight complete pointer lists would exceed this bound; old code held twelve.
        self.assertLess(peak, records * 8 * 8)
        self.assertEqual(results[-1].imu[0], (count - 1) * records * 1000)
        self.assertEqual(len(results[-1].imu), records)

    def test_cancelled_report_is_not_published_and_retry_succeeds(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / 'report.html'
            calls = 0
            def checkpoint():
                nonlocal calls
                calls += 1
                if calls == 10:
                    raise AnalysisStopped()
            with self.assertRaises(AnalysisStopped):
                generate_html([], target, root, checkpoint=checkpoint)
            self.assertEqual(list(root.iterdir()), [])
            generate_html([], target, root)
            self.assertIn('</html>', target.read_text('utf-8'))

    def test_publish_failure_preserves_previous_report(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / 'report.html'
            target.write_text('previous complete report', encoding='utf-8')
            with patch('ego_checker.reporting.outputs.os.replace', side_effect=PermissionError('locked')):
                with self.assertRaises(PermissionError):
                    generate_html([], target, root)
            self.assertEqual(target.read_text('utf-8'), 'previous complete report')
            self.assertEqual(list(root.iterdir()), [target])

    def test_concurrent_reports_have_independent_temporary_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            targets = [root / f'report_{i}.html' for i in range(4)]
            def render(target):
                return generate_html([PartResult(name=target.stem, path=root)], target, root)
            with ThreadPoolExecutor(max_workers=4) as executor:
                self.assertEqual(list(executor.map(render, targets)), targets)
            self.assertEqual(set(root.iterdir()), set(targets))
            for target in targets:
                content = target.read_text('utf-8')
                self.assertIn(target.stem, content)
                self.assertIn('</html>', content)

    def test_cross_segment_cancellation_is_propagated(self):
        with self.assertRaises(AnalysisStopped):
            apply_imu_segment_context([{'path': Path('.'), 'imu': [], 'cameras': {}}],
                [PartResult(name='empty', path=Path('.'))],
                {'_read_checkpoint': lambda: (_ for _ in ()).throw(AnalysisStopped())})

    def test_normalized_sensor_records_are_shared_without_reordering(self):
        gyro = SensorSequence([20, 10, 10], source='imu.csv', sensor_type='gyro',
                              source_rows=[0, 3, 5])
        timestamps = SensorSequence(gyro)
        timestamps.source_sequences = [gyro]
        first = imu_source_sequences(timestamps)[0]
        second = imu_source_sequences(timestamps)[0]
        self.assertIs(first, gyro)
        self.assertIs(second, gyro)
        self.assertEqual(first, [20, 10, 10])
        self.assertEqual(first.source_rows, [0, 3, 5])

    def test_unit_conversion_preserves_source_and_duplicate_rows(self):
        source = SensorSequence([20_000_000_000_000_000] * 2,
                                source='imu.csv', sensor_type='accel', source_rows=[2, 8])
        normalized = imu_source_sequences(source)[0]
        self.assertEqual(normalized, [20_000_000_000_000] * 2)
        self.assertEqual(source, [20_000_000_000_000_000] * 2)
        self.assertEqual(normalized.source_rows, [2, 8])
        self.assertEqual((normalized.source, normalized.sensor_type), ('imu.csv', 'accel'))

    def test_failed_write_preserves_existing_report_and_cleans_temporary(self):
        real_open, real_fdopen = builtins.open, os.fdopen

        class BrokenWriter:
            def __init__(self, stream):
                self.stream = stream
            def __enter__(self):
                self.stream.__enter__()
                return self
            def __exit__(self, *args):
                return self.stream.__exit__(*args)
            def write(self, text):
                self.stream.write(text[:20])
                raise MemoryError()

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / 'report.html'
            target.write_text('previous complete report', encoding='utf-8')
            def open_file(file, mode='r', *args, **kwargs):
                stream = real_open(file, mode, *args, **kwargs)
                return BrokenWriter(stream) if 'w' in mode else stream
            def open_fd(*args, **kwargs):
                return BrokenWriter(real_fdopen(*args, **kwargs))
            with patch('builtins.open', open_file), patch('os.fdopen', open_fd):
                with self.assertRaises(MemoryError):
                    generate_html([], target, root)
            self.assertEqual(target.read_text('utf-8'), 'previous complete report')
            self.assertEqual(list(root.iterdir()), [target])


if __name__ == '__main__':
    unittest.main()
