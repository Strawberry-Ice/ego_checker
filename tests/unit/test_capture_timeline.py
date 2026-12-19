"""相机时间轴暂存：往返、校验拒绝、清理与源文件重读备选."""
from array import array
from pathlib import Path
import tempfile
import unittest

from ego_checker.app.analyzer import release_part_data
from ego_checker.app.capture_timeline import (
    CaptureTimelineError, CaptureTimelineSpool, reload_camera_timelines,
)
from ego_checker.domain.models import CameraData, PartResult


def _camera(role, path, timestamps, rows=None):
    rows = list(range(len(timestamps))) if rows is None else rows
    return CameraData(role=role, label=role, file=Path(path),
                      timestamps=list(timestamps), rows=rows,
                      n_rows=len(timestamps))


def _result(timestamps=(30, 10, 10, 20)):
    result = PartResult(name='part0001', path=Path('.'))
    result.cameras['left_rgb'] = _camera('left_rgb', 'left.csv', timestamps)
    return result


class CaptureTimelineSpoolTests(unittest.TestCase):
    def setUp(self):
        self.spool = CaptureTimelineSpool.create()
        self.addCleanup(self.spool.close)

    def test_round_trip_keeps_duplicates_order_and_values(self):
        result = _result()
        self.spool.store(0, result)
        release_part_data(result)
        loaded = self.spool.load(0, result)
        self.assertEqual(list(loaded['left_rgb']), [30, 10, 10, 20])
        self.assertEqual(loaded['left_rgb'].typecode, 'q')
        self.assertIsInstance(loaded['left_rgb'], array)

    def test_role_set_mismatch_is_rejected(self):
        result = _result()
        self.spool.store(0, result)
        release_part_data(result)
        other = PartResult(name='part0001', path=Path('.'))
        other.cameras['right_rgb'] = _camera('right_rgb', 'right.csv', [1, 2])
        release_part_data(other)
        with self.assertRaises(CaptureTimelineError):
            self.spool.load(0, other)

    def test_recorded_count_mismatch_is_rejected(self):
        result = _result()
        self.spool.store(0, result)
        release_part_data(result)
        # 模拟分析记录与暂存内容不一致：帧数对不上必须拒绝，不能静默截取。
        result.cameras['left_rgb'].retained_count = 5
        with self.assertRaises(CaptureTimelineError):
            self.spool.load(0, result)

    def test_recorded_edges_mismatch_is_rejected(self):
        result = _result()
        self.spool.store(0, result)
        release_part_data(result)
        result.cameras['left_rgb'].retained_first = -1
        with self.assertRaises(CaptureTimelineError):
            self.spool.load(0, result)

    def test_missing_and_corrupt_files_are_rejected(self):
        result = _result()
        release_part_data(result)
        with self.assertRaises(CaptureTimelineError):
            self.spool.load(0, result)
        self.spool.path_for(0).write_bytes(b'not a spool file')
        with self.assertRaises(CaptureTimelineError):
            self.spool.load(0, result)

    def test_store_replaces_previous_entry_and_discard_removes_file(self):
        first = _result()
        self.spool.store(0, first)
        second = _result((1, 2, 3))
        self.spool.store(0, second)
        release_part_data(second)
        self.assertEqual(list(self.spool.load(0, second)['left_rgb']), [1, 2, 3])
        self.spool.discard(0)
        self.assertFalse(self.spool.path_for(0).exists())

    def test_close_removes_spool_directory(self):
        root = self.spool.root
        self.spool.store(0, _result())
        self.spool.close()
        self.assertFalse(root.exists())


class ReloadCameraTimelinesTests(unittest.TestCase):
    def test_csv_source_reload_matches_analysis_record(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'part0001_camera_left.csv'
            path.write_text('frame_index,timestamp_us\n1,1000\n2,2000\n',
                            encoding='utf-8')
            result = PartResult(name='part0001', path=Path(folder))
            result.cameras['left_rgb'] = _camera('left_rgb', path, [1000, 2000])
            result.capture_sources['left_rgb'] = [{'path': str(path), 'kind': 'csv'}]
            release_part_data(result)
            loaded = reload_camera_timelines(result)
            self.assertEqual(list(loaded['left_rgb']), [1000, 2000])
            self.assertIsInstance(loaded['left_rgb'], array)

    def test_frames_csv_source_reload_matches_analysis_record(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'EGO_camera_left_part0001_frames.csv'
            path.write_text('device_timestamp_us,status,drop_reason\n'
                            '1000,dropped,WAIT_SPS_PPS_IDR\n'
                            '2000,written,\n'
                            '3000,written,WRITE_FAILED\n'
                            '4000,written,\n', encoding='utf-8')
            result = PartResult(name='part0001', path=Path(folder))
            result.cameras['left_rgb'] = _camera('left_rgb', path, [1000, 2000, 4000])
            result.capture_sources['left_rgb'] = [
                {'path': str(path), 'kind': 'frames_csv'}]
            release_part_data(result)
            loaded = reload_camera_timelines(result)
            self.assertEqual(list(loaded['left_rgb']), [1000, 2000, 4000])

    def test_changed_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'part0001_camera_left.csv'
            path.write_text('frame_index,timestamp_us\n1,1000\n2,2000\n',
                            encoding='utf-8')
            result = PartResult(name='part0001', path=Path(folder))
            result.cameras['left_rgb'] = _camera('left_rgb', path, [1000, 2000])
            result.capture_sources['left_rgb'] = [{'path': str(path), 'kind': 'csv'}]
            release_part_data(result)
            path.write_text('frame_index,timestamp_us\n1,1000\n2,2000\n3,3000\n',
                            encoding='utf-8')
            with self.assertRaises(CaptureTimelineError):
                reload_camera_timelines(result)

    def test_missing_source_records_are_rejected(self):
        result = PartResult(name='part0001', path=Path('.'))
        result.cameras['left_rgb'] = _camera('left_rgb', 'left.csv', [1000])
        release_part_data(result)
        with self.assertRaises(CaptureTimelineError):
            reload_camera_timelines(result)


if __name__ == '__main__':
    unittest.main()