"""A failed camera must not erase complete independent camera checks."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from mcap.writer import Writer, IndexType
from ego_checker.app.analyzer import analyze_part, _run_checks
from ego_checker.domain.models import CameraData, PartResult
from ego_checker.analysis.context import apply_imu_segment_context, apply_cam_segment_context
from ego_checker.reporting.columns import ReportColumns
from ego_checker.reporting.outputs import generate_html, compute_stats
from ego_checker.data.mcap import extract_mcap_sensor_timestamps
from tests.fixtures.raw_image_fixture import RAW_IMAGE_SCHEMA, raw_image_message, blob, number

BASE = 1793779121592629


class CameraFailureIsolationTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'build' / 'camera_failure_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def recording(self, bad=True):
        path = self.root / 'depth.mcap'
        with path.open('wb') as stream:
            writer = Writer(stream)
            writer.start()
            schema = writer.register_schema('foxglove.RawImage', 'protobuf', RAW_IMAGE_SCHEMA)
            channel = writer.register_channel('/camera/depth', 'protobuf', schema)
            for i in range(3):
                message = raw_image_message(BASE + i * 33333)
                if bad and i == 1:
                    message = message[:-1]
                writer.add_message(channel, 123, message, 456)
            writer.finish()
        return path

    def mixed_part(self, bad=True):
        cameras = {'depth': [self.recording(bad)]}
        for role in ('depth_rgb', 'left_rgb', 'right_rgb', 'up_rgb'):
            path = self.root / (role + '_pts.csv')
            path.write_text('timestamp_us\n' + ''.join(
                f'{BASE + i * 33333}\n' for i in range(3)), encoding='utf-8')
            cameras[role] = [path]
        return dict(name='part0001', path=self.root, cameras=cameras, imu=[], extra={})

    def test_bad_raw_image_keeps_independent_checks_and_report(self):
        part = self.mixed_part()
        originals = {p: p.read_bytes() for paths in part['cameras'].values() for p in paths}
        for multi in (False, True):
            with self.subTest(multi=multi):
                result = analyze_part(dict(part, _multi_device=multi))
                self.assertEqual(result.business_status, 'ERROR')
                self.assertIn('interval_left_rgb', result.checks)
                self.assertIn('rgb_drop_right_rgb', result.checks)
                self.assertNotIn('interval_depth', result.checks)
                self.assertNotIn('frame_count_depth', result.checks)
                self.assertNotIn('cam_sync_group_depth_rgb', result.checks)
                frame_count_key = 'frame_count' if multi else 'frame_count_fisheye'
                self.assertTrue(result.checks[frame_count_key])
                self.assertTrue(result.checks['cam_sync_group_fisheye'])
                self.assertTrue(result.checks['row_align'])
                columns = ReportColumns([result])
                cells = columns.row_cells(result)
                by_header = dict(zip(columns.headers(), cells))
                depth_cell = by_header[columns.cam_label['depth'] + '帧间隔波动(ms)']
                self.assertIn('数据读取异常', depth_cell)
                self.assertNotIn('未执行', depth_cell)
                self.assertTrue(any(c.startswith('PASS') for c in cells[7:-1]))
                self.assertTrue(any('未执行' in c for c in cells))
                self.assertTrue(cells[-1].startswith('ERROR'))
                report = generate_html([result], self.root / f'report_{multi}.html', self.root, {})
                self.assertIn('未执行', report.read_text(encoding='utf-8'))
                self.assertEqual(compute_stats([result])['errors'], 1)
        self.assertTrue(all(p.read_bytes() == original for p, original in originals.items()))

    def test_complete_raw_image_has_no_unavailable_checks(self):
        result = analyze_part(self.mixed_part(False))
        self.assertFalse(result.error)
        self.assertIn('interval_depth', result.checks)
        self.assertTrue(result.checks['frame_count_depth'])

    def test_failed_source_prefix_is_never_analyzed(self):
        result = PartResult('part', self.root, cameras={
            'left_rgb': CameraData('left_rgb', 'left', self.root / 'left.csv',
                                   [BASE, BASE + 33333], [0, 1]),
            'right_rgb': CameraData('right_rgb', 'right', self.root / 'right.csv',
                                    [BASE, BASE + 1], [0, 1], error='late read failure'),
        })
        _run_checks(result, {})
        self.assertIn('interval_left_rgb', result.checks)
        self.assertNotIn('interval_right_rgb', result.checks)
        self.assertNotIn('row_align', result.checks)
        self.assertNotIn('frame_count', result.checks)
        self.assertFalse(result.cam_sync)

    def test_fatal_identity_conflict_still_blocks_all_checks(self):
        part = self.mixed_part(False)
        result = analyze_part(dict(part, session_error='ambiguous identity'))
        self.assertFalse(result.checks)
        columns = ReportColumns([result])
        self.assertTrue(all(cell == '-' for cell in columns.row_cells(result)[7:-1]))

    def mixed_mcap(self, *, summary=True, broken_role='depth', codec='h264'):
        path = self.root / f'mixed_{summary}_{broken_role}_{codec}.mcap'
        with path.open('wb') as stream:
            writer = Writer(stream, use_statistics=summary, use_summary_offsets=summary,
                            repeat_channels=summary, repeat_schemas=summary,
                            index_types=IndexType.ALL if summary else IndexType.NONE)
            writer.start()
            raw_schema = writer.register_schema('foxglove.RawImage', 'protobuf', RAW_IMAGE_SCHEMA)
            # Field layout is the fixed CompressedVideo protobuf contract. Payload
            # is a synthetic SEI NAL, not claimed to be a decodable video frame.
            video_schema = writer.register_schema('foxglove.CompressedVideo', 'protobuf', b'')
            raw = writer.register_channel('/camera/depth', 'protobuf', raw_schema)
            video = writer.register_channel('/camera/left', 'protobuf', video_schema)
            for i in range(3):
                timestamp = BASE + (i // 2) * 33333  # duplicates must be preserved
                seconds, micros = divmod(timestamp, 1_000_000)
                nal = b'\x06' if codec == 'h264' else b'\x4e\x01'
                payload = b'\0\0\0\1' + nal + b'timestamp_us=' + str(timestamp).encode() + b'\x80'
                packet = (blob(1, number(1, seconds) + number(2, micros * 1000))
                          + blob(2, b'camera_left_optical_frame') + blob(3, payload) + blob(4, codec.encode()))
                image = raw_image_message(timestamp)
                if i == 1:
                    if broken_role == 'depth':
                        image = image[:-1]
                    elif broken_role == 'left_rgb':
                        packet += blob(2, b'camera_left_optical_frame')  # duplicate identity
                writer.add_message(raw, 123, image, 456)
                writer.add_message(video, 123, packet, 456)
            writer.finish()
        return path

    def test_same_container_isolates_bad_role_and_preserves_other_records(self):
        for summary in (True, False):
            for codec in ('h264', 'h265'):
                for failed, healthy in (('depth', 'left_rgb'), ('left_rgb', 'depth')):
                    with self.subTest(summary=summary, codec=codec, failed=failed):
                        path = self.mixed_mcap(summary=summary, broken_role=failed, codec=codec)
                        original = path.read_bytes()
                        cameras, imu, _ = extract_mcap_sensor_timestamps(path, isolate_camera_errors=True)
                        self.assertEqual(cameras[failed], [])
                        self.assertEqual(cameras[healthy], [BASE, BASE, BASE + 33333])
                        self.assertIn('消息序号=2', imu.camera_errors[failed])
                        self.assertIn(str(path), imu.camera_errors[failed])
                        with self.assertRaises(OSError):
                            extract_mcap_sensor_timestamps(path)  # public strict default unchanged
                        result = analyze_part(dict(name='part0001', path=self.root, mcap=path))
                        self.assertIn('interval_' + healthy, result.checks)
                        self.assertNotIn('interval_' + failed, result.checks)
                        self.assertEqual(result.business_status, 'ERROR')
                        self.assertEqual(path.read_bytes(), original)

    def test_container_truncation_cannot_publish_healthy_prefix(self):
        path = self.mixed_mcap()
        path.write_bytes(path.read_bytes()[:-20])  # synthetic fixture only
        with self.assertRaises(OSError):
            extract_mcap_sensor_timestamps(path, isolate_camera_errors=True)
        result = analyze_part(dict(name='part0001', path=self.root, mcap=path))
        self.assertFalse(result.checks)
        self.assertFalse(result.cameras)
        self.assertEqual(result.business_status, 'ERROR')

    def test_error_state_is_per_read_and_recovers_after_source_is_complete(self):
        bad = self.mixed_mcap()
        good = self.mixed_mcap(broken_role='none')
        with ThreadPoolExecutor(max_workers=2) as executor:
            failed, success = list(executor.map(
                lambda path: extract_mcap_sensor_timestamps(path, isolate_camera_errors=True),
                [bad, good]))
        self.assertTrue(failed[1].camera_errors)
        self.assertFalse(success[1].camera_errors)
        self.assertEqual(len(success[0]['depth']), 3)
        bad.write_bytes(good.read_bytes())  # replace synthetic input to exercise a fresh attempt
        recovered, metadata, _ = extract_mcap_sensor_timestamps(bad, isolate_camera_errors=True)
        self.assertFalse(metadata.camera_errors)
        self.assertEqual(len(recovered['depth']), 3)

    def test_failed_camera_cannot_be_reintroduced_by_context_postprocessing(self):
        result = PartResult('part0001', self.root, multi_device=True, cameras={
            'left_rgb': CameraData('left_rgb', 'left', self.root / 'left.csv', [BASE, BASE + 33333], [0, 1]),
            'right_rgb': CameraData('right_rgb', 'right', self.root / 'right.csv', [BASE], [0], error='read failed'),
        }, imu=[BASE, BASE + 33333], imu_by_device={'EGO': [BASE, BASE + 33333]},
            camera_device_by_role={'left_rgb': 'EGO', 'right_rgb': 'EGO'})
        _run_checks(result, {})
        healthy_sync = result.imu_sync['left_rgb']
        part = dict(name='part0001', path=self.root, _multi_device=True, cameras={}, imu=[], mcaps=[])
        apply_imu_segment_context([part], [result])
        apply_cam_segment_context([part], [result])
        self.assertIs(result.imu_sync['left_rgb'], healthy_sync)
        self.assertNotIn('right_rgb', result.imu_sync)
        self.assertNotIn('imu_sync_right_rgb', result.checks)

    def test_all_failed_groups_show_read_error_and_no_default_details(self):
        result = PartResult('part', self.root, cameras={
            role: CameraData(role, role, self.root / (role + '.csv'), error='read failed')
            for role in ('depth', 'depth_rgb', 'left_rgb', 'right_rgb')})
        _run_checks(result, {})
        columns = ReportColumns([result])
        self.assertTrue(columns.split_frame_count and columns.split_cam_sync)
        cells = columns.row_cells(result)
        details = columns.row_details(result)
        self.assertEqual(len(cells), len(details))
        self.assertEqual(len(cells), len(columns.headers()))
        self.assertFalse(any(cell.startswith('PASS') for cell in cells[7:]))
        self.assertTrue(all(item is None for item in details))

    def test_summary_count_failure_rejects_every_channel(self):
        path = self.mixed_mcap()
        with patch('ego_checker.data.mcap._mcap_summary_contract',
                   return_value=(False, False, {1: 4, 2: 3}, 7)):
            with self.assertRaisesRegex(OSError, '读取不完整'):
                extract_mcap_sensor_timestamps(path, isolate_camera_errors=True)


if __name__ == '__main__':
    unittest.main()
