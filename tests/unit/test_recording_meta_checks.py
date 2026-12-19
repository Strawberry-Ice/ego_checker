"""整次录制 MCAP 消息汇总与平铺 meta 计数核对契约."""
from pathlib import Path
from types import SimpleNamespace
import json
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from ego_checker.app.analyzer import (_aggregate_recording_counts,
                                      _apply_recording_meta_checks,
                                      _media_filter_metas)


class RecordingMetaCheckTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'recording_meta_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _device(self):
        dev = self.root / 'EGO-4B_SN001_20261113_120000'
        dev.mkdir(parents=True)
        prefix = 'EGO-4B_SN001_20261113_120000'
        for name in (f'{prefix}_calibration_camera.yaml',
                     f'{prefix}_calibration_imu.yaml'):
            (dev / name).write_text('x\n', encoding='utf-8')
        parts = []
        for index in (1, 2):
            part = dev / f'part{index:04d}'
            part.mkdir()
            rel = f'{part.name}/{prefix}_{part.name}.mcap'
            (dev / rel).write_bytes(b'MCAP')
            parts.append(rel)
        stats = {'imu_accel_count': 100, 'imu_gyro_count': 100,
                 'imu_dropped_samples': 0, 'imu_queue_high_watermark': 0,
                 'audio_frame_count': 10}
        for short in ('video_left', 'video_right', 'video_left_side',
                      'video_right_side'):
            stats[f'{short}_frame_count'] = 10
            stats[f'{short}_dropped_frames'] = 0
        streams = {}
        for key in ('color_left', 'color_right', 'color_left_side',
                    'color_right_side'):
            streams[key] = {'enabled': True, 'file': f'{prefix}.mcap',
                            'format': 'H264', 'fps': 30, 'height': 1200,
                            'width': 1920}
        streams['audio'] = {'enabled': True, 'file': f'{prefix}.mcap',
                            'format': 'PCM', 'sample_rate_hz': 48000,
                            'channels': 1, 'bits_per_sample': 16}
        streams['imu'] = {'enabled': True, 'accel_enabled': True,
                          'accel_sample_rate_hz': 1000, 'gyro_enabled': True,
                          'gyro_sample_rate_hz': 1000,
                          'file': f'{prefix}.mcap'}
        meta = {
            'device': {'name': 'EGO-4B', 'serial_number': 'SN001',
                       'firmware_version': '1.0', 'connection_type': 'USB'},
            'files': {'calibration_camera': f'{prefix}_calibration_camera.yaml',
                      'calibration_imu': f'{prefix}_calibration_imu.yaml',
                      'recording': parts},
            'recording': {'start_time': '2026-11-13T12:00:00',
                          'end_time': '2026-11-13T12:00:10',
                          'status': 'completed', 'uuid': 'flat-u1',
                          'sn': {'self_serial_number': 'SN001'},
                          'video_segment_duration_sec': 60},
            'statistics': stats,
            'streams': streams,
            'timebase': {'clock_source': 'device',
                         'precision': 'microsecond', 'unit': 'us'},
        }
        (dev / f'meta_{prefix}.json').write_text(
            json.dumps(meta), encoding='utf-8')
        return dev, parts

    def _member(self, dev, part_rel, index, counts, error=''):
        source = str(dev / part_rel)
        audit = {
            'error': error,
            'mcap_streams': [
                {'kind': '相机', 'role': 'left_rgb',
                 'topic': '/camera/left', 'count': counts.get('left_rgb', 0)},
                {'kind': '相机', 'role': 'right_rgb',
                 'topic': '/camera/right', 'count': counts.get('right_rgb', 0)},
                {'kind': '相机', 'role': 'side_left',
                 'topic': '/camera/left_side',
                 'count': counts.get('side_left', 0)},
                {'kind': '相机', 'role': 'side_right',
                 'topic': '/camera/right_side',
                 'count': counts.get('side_right', 0)},
                {'kind': 'IMU', 'role': '', 'topic': '/imu',
                 'count': counts.get('imu', 0)},
            ],
            'topic_counts': {
                '/camera/left': counts.get('left_rgb', 0),
                '/camera/right': counts.get('right_rgb', 0),
                '/camera/left_side': counts.get('side_left', 0),
                '/camera/right_side': counts.get('side_right', 0),
                '/imu': counts.get('imu', 0),
                '/audio': counts.get('audio', 0),
            },
        }
        part = {
            'path': dev / f'part{index:04d}',
            'device_dirs': [dev],
            'recording_identity': {'uuid': 'flat-u1',
                                   'stamp': '20261113_120000'},
            'device_name_by_source': {source: 'EGO-4B'},
        }
        result = SimpleNamespace(meta_integrity=[], source_read_audits={
            source: audit}, device_metadata_by_device={})
        return part, result

    @staticmethod
    def _half():
        return {'left_rgb': 5, 'right_rgb': 5, 'side_left': 5,
                'side_right': 5, 'imu': 50, 'audio': 5}

    def test_aggregate_counts_across_parts(self):
        dev, parts = self._device()
        members = [self._member(dev, parts[0], 1, self._half()),
                   self._member(dev, parts[1], 2, self._half())]
        counts, complete = _aggregate_recording_counts(members)
        self.assertEqual(10, counts['EGO-4B']['left_rgb'])
        self.assertEqual(10, counts['EGO-4B']['right_rgb'])
        self.assertEqual(10, counts['EGO-4B']['side_left'])
        self.assertEqual(10, counts['EGO-4B']['side_right'])
        self.assertEqual(100, counts['EGO-4B']['imu'])
        self.assertEqual(10, counts['EGO-4B']['audio'])
        self.assertTrue(complete['EGO-4B'])

    def test_aggregate_error_marks_incomplete(self):
        dev, parts = self._device()
        member = self._member(dev, parts[0], 1, self._half(),
                              error='读取失败')
        _counts, complete = _aggregate_recording_counts([member])
        self.assertFalse(complete['EGO-4B'])

    def test_recording_meta_check_passes_when_counts_match(self):
        dev, parts = self._device()
        members = [self._member(dev, parts[0], 1, self._half()),
                   self._member(dev, parts[1], 2, self._half())]
        _apply_recording_meta_checks(members)
        issues = members[0][1].meta_integrity
        self.assertFalse([item for item in issues if item.status == 'ERROR'])
        self.assertTrue(any(
            item.path == 'statistics.video_left_frame_count'
            and item.status == 'PASS' for item in issues))

    def test_recording_meta_check_missing_part_is_warn(self):
        dev, parts = self._device()
        members = [self._member(dev, parts[0], 1, self._half())]
        _apply_recording_meta_checks(members)
        issues = members[0][1].meta_integrity
        self.assertTrue(any(
            item.path == 'statistics.counts' and item.status == 'WARN'
            for item in issues))
        self.assertFalse(any(
            item.path == 'statistics.video_left_frame_count'
            and item.status == 'ERROR' for item in issues))

    def test_media_filter_selects_current_recording_meta(self):
        dev, _parts = self._device()
        meta_path = dev / 'meta_EGO-4B_SN001_20261113_120000.json'
        second = json.loads(meta_path.read_text(encoding='utf-8'))
        second['recording']['uuid'] = 'flat-u2'
        second['recording']['start_time'] = '2026-11-13T12:00:01'
        second_path = dev / 'meta_EGO-4B_SN001_20261113_120001.json'
        second_path.write_text(json.dumps(second), encoding='utf-8')
        part = {'device_dirs': [dev],
                'recording_identity': {'uuid': 'flat-u2',
                                       'stamp': '20261113_120001'}}
        filter_key = _media_filter_metas(part, dev)
        self.assertEqual((str(second_path.resolve()),), filter_key)

    def test_recording_meta_check_real_count_mismatch_errors(self):
        dev, parts = self._device()
        first = self._half()
        second = dict(first, left_rgb=4)
        members = [self._member(dev, parts[0], 1, first),
                   self._member(dev, parts[1], 2, second)]
        _apply_recording_meta_checks(members)
        issues = members[0][1].meta_integrity
        self.assertTrue(any(
            item.path == 'statistics.video_left_frame_count'
            and item.status == 'ERROR' for item in issues))


if __name__ == '__main__':
    unittest.main()