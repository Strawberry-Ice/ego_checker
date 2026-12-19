"""RawImage protocol regressions using an actual D3B schema and synthetic pixels."""
from pathlib import Path
import hashlib
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from mcap.writer import IndexType, Writer
from mcap.reader import make_reader
from ego_checker.data.mcap import (
    parse_compressed_video, extract_camera_message_timestamp,
    extract_depth_timestamps, extract_mcap_sensor_timestamps,
)
from tests.fixtures.raw_image_fixture import (
    RAW_IMAGE_SCHEMA, blob, number, raw_image_fields, raw_image_message,
)


class RawImageTests(unittest.TestCase):
    timestamp = 1793779121592629

    def setUp(self):
        scratch = ROOT / 'build' / 'raw_image_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def parse(self, packet, topic='/camera/depth'):
        return parse_compressed_video(packet, 'foxglove.RawImage', topic)

    def recording(self, messages, *, summary=True, topic='/camera/depth'):
        path = self.root / 'depth.mcap'
        with path.open('wb') as stream:
            writer = Writer(stream, use_statistics=summary, use_summary_offsets=summary,
                            repeat_channels=summary, repeat_schemas=summary,
                            index_types=IndexType.ALL if summary else IndexType.NONE)
            writer.start()
            schema = writer.register_schema('foxglove.RawImage', 'protobuf', RAW_IMAGE_SCHEMA)
            channel = writer.register_channel(topic, 'protobuf', schema)
            for sequence, message in enumerate(messages):
                # Deliberately different envelope time: never a fallback source.
                writer.add_message(channel, 123, message, 456, sequence=sequence)
            writer.finish()
        return path

    def test_real_schema_layout_reads_field_one_and_field_seven(self):
        self.assertEqual(hashlib.sha256(RAW_IMAGE_SCHEMA).hexdigest(),
                         '40de5f0307893b49993388c45468247896cc55baee5baea09e91e577fe217699')
        parsed = self.parse(raw_image_message(self.timestamp, width=640, height=400, step=1280))
        self.assertEqual(parsed['timestamp_us'], self.timestamp)
        self.assertEqual(parsed['frame_id'], 'camera_depth')
        self.assertEqual(parsed['format'], '16uc1')
        self.assertEqual((parsed['width'], parsed['height'], parsed['step']), (640, 400, 1280))
        self.assertEqual(len(parsed['data']), 512000)
        self.assertFalse(parsed.get('h264_data'))

    def test_raw_pixels_are_never_searched_for_sei(self):
        pixels = b'\x00\x00\x00\x01\x06timestamp_us=42\x80'
        pixels += b'\0' * (64 - len(pixels))
        with patch('ego_checker.data.mcap.extract_sei_mcap', side_effect=AssertionError('raw pixels are not NALs')):
            parsed = self.parse(raw_image_message(self.timestamp, step=64, pixels=pixels))
        self.assertEqual(parsed['timestamp_us'], self.timestamp)

    def test_readers_preserve_duplicates_order_and_source_rows(self):
        values = [self.timestamp, self.timestamp, self.timestamp - 1]
        for summary in (True, False):
            with self.subTest(summary=summary):
                path = self.recording([raw_image_message(t) for t in values], summary=summary)
                with path.open('rb') as stream:
                    self.assertEqual(make_reader(stream).get_summary() is not None, summary)
                original = path.read_bytes()
                timestamps, rows, error = extract_depth_timestamps(path)
                self.assertFalse(error)
                self.assertEqual(timestamps, values)
                self.assertEqual(rows, [0, 1, 2])
                self.assertIn('无SEI', ''.join(timestamps.notices))
                cameras, imu, grip = extract_mcap_sensor_timestamps(path)
                self.assertEqual(cameras, {'depth': values})
                self.assertFalse(imu)
                self.assertFalse(grip)
                self.assertIn('无SEI', ''.join(imu.notices))
                self.assertEqual(path.read_bytes(), original)

    def test_each_required_field_rejects_missing_duplicate_and_wrong_wire(self):
        valid = raw_image_fields(self.timestamp)
        for field in range(1, 7):
            for kind in ('missing', 'duplicate', 'wire'):
                changed = dict(valid)
                if kind == 'missing':
                    changed.pop(field)
                elif kind == 'duplicate':
                    changed[field] += changed[field]
                else:
                    changed[field] = blob(field, b'x') if field in (2, 3, 5) else number(field, 1)
                with self.subTest(field=field, kind=kind), self.assertRaises(ValueError):
                    self.parse(b''.join(changed.values()))
        # 字段7 frame_id 暂时不参与校验：缺失或非blob按未知身份处理，不阻断解析。
        for kind in ('missing', 'wire'):
            changed = dict(valid)
            if kind == 'missing':
                changed.pop(7)
            else:
                changed[7] = number(7, 1)
            with self.subTest(field=7, kind=kind):
                parsed = self.parse(b''.join(changed.values()))
                self.assertEqual('', parsed['frame_id'])

    def test_truncated_messages_and_invalid_wire_types_are_errors(self):
        packet = raw_image_message(self.timestamp)
        for value in (packet[:-1], b'\x0a\x7f\x08', packet + b'\x80', packet + b'\x47'):
            with self.subTest(packet=value), self.assertRaises(ValueError):
                self.parse(value)

    def test_timestamp_errors_never_use_envelope_time(self):
        for timestamp in (b'', number(1, 1), number(2, 1),
                          blob(1, b'x') + number(2, 1),
                          number(1, 1) + number(2, 1_000_000_000),
                          number(1, 1) + number(2, 1) + number(2, 1),
                          number(1, 253402300800) + number(2, 1)):
            fields = raw_image_fields(self.timestamp)
            fields[1] = blob(1, timestamp)
            with self.subTest(timestamp=timestamp), self.assertRaises(ValueError):
                extract_camera_message_timestamp(b''.join(fields.values()), 999999999,
                                                 'foxglove.RawImage', '/camera/depth')

    def test_topic_is_required_but_frame_id_no_longer_gates_parsing(self):
        # 非JD分支暂时屏蔽frame_id一致性校验；topic仍必须是受支持的固定相机topic。
        for topic in (None, '/other/depth'):
            with self.subTest(topic=topic), self.assertRaisesRegex(ValueError, '固定topic'):
                self.parse(raw_image_message(self.timestamp), topic)
        for identity, expected in (
                (b'camera_depth_optical_frame', 'camera_depth_optical_frame'),
                (b'camera_left', 'camera_left'),
                (b'54:14:FD:26:3B:CD/sensor-2-0/stream-0',
                 '54:14:FD:26:3B:CD/sensor-2-0/stream-0'),
                (b'', ''), (b'\xff', '')):
            with self.subTest(identity=identity):
                parsed = self.parse(raw_image_message(self.timestamp, frame_id=identity))
                self.assertEqual(self.timestamp, parsed['timestamp_us'])
                self.assertEqual(expected, parsed['frame_id'])

    def test_image_dimensions_stride_and_payload_are_validated(self):
        for changes in ({'width': 0}, {'height': 0}, {'step': 0}, {'width': 2**32},
                        {'step': 3}, {'pixels': b''}, {'pixels': b'123'}, {'pixels': b'12345'},
                        {'encoding': b''}, {'encoding': b'\xff'}, {'encoding': b'h264'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.parse(raw_image_message(self.timestamp, **changes))
        self.assertEqual(self.parse(raw_image_message(self.timestamp, step=8))['step'], 8)
        self.assertEqual(self.parse(raw_image_message(self.timestamp, encoding=b'32FC1', step=8))['format'], '32fc1')

    def test_compressed_layout_is_not_accepted_as_raw_image(self):
        fields = raw_image_fields(self.timestamp)
        packet = fields[1] + blob(2, b'camera_depth_optical_frame') + blob(3, b'pixels') + blob(4, b'16UC1')
        with self.assertRaises(ValueError):
            self.parse(packet)

    def test_bad_later_message_never_returns_a_successful_prefix(self):
        packet = raw_image_message(self.timestamp)
        path = self.recording([packet, packet[:-1]])
        timestamps, rows, error = extract_depth_timestamps(path)
        self.assertEqual((timestamps, rows), ([], []))
        self.assertIn('截断', error)
        with self.assertRaisesRegex(OSError, '截断'):
            extract_mcap_sensor_timestamps(path)

    def test_analysis_and_export_use_raw_image_message_timestamps(self):
        from ego_checker.app.analyzer import analyze_part
        import csv
        values = [self.timestamp, self.timestamp, self.timestamp - 1]
        path = self.recording([raw_image_message(t) for t in values])
        part = dict(name='part0001', path=self.root, cameras={'depth': [path]}, imu=[], extra={})
        original = path.read_bytes()
        result = analyze_part(part)
        self.assertFalse(result.error)
        self.assertEqual(result.cameras['depth'].timestamps, values)
        exports = list(self.root.glob('*_field1.csv'))
        self.assertEqual(len(exports), 1)
        self.assertEqual(list(self.root.glob('*_sei.csv')), [])
        with exports[0].open(encoding='utf-8-sig', newline='') as stream:
            records = list(csv.DictReader(stream))
        self.assertEqual([int(r['timestamp_us']) for r in records], values)
        self.assertEqual(path.read_bytes(), original)

    def test_multidevice_analysis_keeps_raw_depth_and_wrist_sources_separate(self):
        from ego_checker.app.analyzer import analyze_part
        from ego_checker.data.discovery import discover_parts
        values = [self.timestamp, self.timestamp + 33333]
        source = self.recording([raw_image_message(t) for t in values])
        main, wrist = self.root / 'main', self.root / 'wrist'
        for directory, name, serial in ((main, 'EGO-D3B', 'AZT_TEST'),
                                        (wrist, 'WristCam-L', 'BM2_TEST')):
            (directory / 'part0001').mkdir(parents=True)
            (directory / 'meta_device.json').write_text(json.dumps({
                'device': {'name': name, 'serial_number': serial},
                'recording': {'uuid': 'fixture-session'},
            }), encoding='utf-8')
        depth = main / 'part0001/EGO-D3B_TEST_depth_part0001.mcap'
        source.rename(depth)  # Only the temporary synthetic fixture is moved.
        camera = wrist / 'part0001/WristCam-L_TEST_part0001_pts.csv'
        camera.write_text('timestamp_us\n' + '\n'.join(map(str, values)) + '\n', encoding='utf-8')
        parts, error = discover_parts(self.root, input_mode='multi')
        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0]['_multi_device'])
        result = analyze_part(parts[0])
        self.assertFalse(result.error)
        self.assertEqual(result.camera_device_by_role['depth'], 'EGO-D3B')
        self.assertEqual(result.camera_device_by_role['wrist_left'], 'WristCam-L')
        self.assertEqual(result.cameras['depth'].timestamps, values)
        self.assertEqual(result.cameras['depth'].file, depth)
        self.assertEqual(result.cameras['wrist_left'].file, camera)

    def test_capture_does_not_feed_raw_pixels_to_video_decoder(self):
        from ego_checker.media.video import capture_mcap_frames
        path = self.recording([raw_image_message(self.timestamp)])
        logs = []
        with patch('ego_checker.media.video._decode_mcap_positions', side_effect=AssertionError('raw image decoder')):
            result = capture_mcap_frames(path, {'depth': [self.timestamp]}, {},
                                         [{'depth': 0}], self.root / 'images', log=logs.append)
        self.assertEqual(result, {'oos': {}, 'synced': {}})
        self.assertIn('原始像素', ''.join(logs))


if __name__ == '__main__':
    unittest.main()
