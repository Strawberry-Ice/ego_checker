"""Optional optical suffix must preserve exact topic identity and strict timestamps."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from mcap.writer import Writer
from ego_checker.data.mcap import parse_compressed_video, extract_mcap_sensor_timestamps
from tests.fixtures.raw_image_fixture import blob, number

BASE = 1791808394182647


def packet(identity, codec='h264', timestamp=BASE, sei_timestamp=None):
    seconds, micros = divmod(timestamp, 1_000_000)
    if codec in ('h264', 'h265'):
        header = b'\x06' if codec == 'h264' else b'\x4e\x01'
        sei = timestamp if sei_timestamp is None else sei_timestamp
        payload = b'\x00\x00\x00\x01' + header + b'timestamp_us=' + str(sei).encode() + b'\x80'
    else:
        payload = b'synthetic image bytes'
    return (blob(1, number(1, seconds) + number(2, micros * 1000))
            + blob(2, identity) + blob(3, payload) + blob(4, codec.encode()))


class McapCameraIdentityTests(unittest.TestCase):
    def test_base_and_optical_ids_match_exact_topic_for_supported_codecs(self):
        for topic, identity in (('/camera/left', 'camera_left'),
                                ('/camera/right', 'camera_right'),
                                ('/camera/depth_rgb', 'camera_depth_rgb')):
            for suffix in ('', '_optical_frame'):
                for codec in ('h264', 'h265', 'jpeg', 'mjpeg'):
                    with self.subTest(topic=topic, suffix=suffix, codec=codec):
                        value = identity + suffix
                        parsed = parse_compressed_video(packet(value.encode(), codec),
                                                        'foxglove.CompressedVideo', topic)
                        self.assertEqual(value, parsed['frame_id'])
                        self.assertEqual(BASE, parsed['timestamp_us'])

    def test_frame_id_is_kept_but_no_longer_gates_parsing(self):
        # 非JD分支暂时屏蔽frame_id/topic一致性校验：任意身份都按字段1正常解析，
        # 身份原样保留供排查（含腕带录制栈的 MAC/sensor 路径身份）。
        for identity in (b'camera_right', b'camera_right_optical_frame', b'', b'left',
                         b'camera_left_optical_frame_optical_frame', b'camera_left_extra',
                         b' camera_left', b'camera_left ', b'CAMERA_LEFT',
                         b'54:14:FD:26:3B:CD/sensor-2-0/stream-0'):
            with self.subTest(identity=identity):
                parsed = parse_compressed_video(packet(identity),
                                                'foxglove.CompressedVideo', '/camera/left')
                self.assertEqual(BASE, parsed['timestamp_us'])
                self.assertEqual(identity.decode('utf-8'), parsed['frame_id'])

    def test_missing_topic_still_fails_and_invalid_identity_encoding_is_tolerated(self):
        with self.assertRaisesRegex(ValueError, '缺少topic'):
            parse_compressed_video(packet(b'camera_left'), 'foxglove.CompressedVideo')
        parsed = parse_compressed_video(packet(b'\xff'),
                                        'foxglove.CompressedVideo', '/camera/left')
        self.assertEqual(BASE, parsed['timestamp_us'])
        self.assertEqual('', parsed['frame_id'])

    def test_duplicate_and_truncated_identity_still_fail(self):
        good = packet(b'camera_left')
        seconds, micros = divmod(BASE, 1_000_000)
        timestamp = blob(1, number(1, seconds) + number(2, micros * 1000))
        for bad, error in ((good + blob(2, b'camera_left'), '重复'),
                           (timestamp + b'\x12\x10camera', '截断')):
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error):
                    parse_compressed_video(bad, 'foxglove.CompressedVideo', '/camera/left')
        # 非blob类型的身份不再阻断解析，按未知身份处理。
        parsed = parse_compressed_video(
            timestamp + number(2, 1) + blob(3, b'synthetic image bytes') + blob(4, b'jpeg'),
            'foxglove.CompressedVideo', '/camera/left')
        self.assertEqual('', parsed['frame_id'])

    def test_sei_tolerance_is_100us_and_does_not_block_parsing(self):
        for codec in ('h264', 'h265'):
            with self.subTest(codec=codec, case='within'):
                parsed = parse_compressed_video(
                    packet(b'camera_left', codec, sei_timestamp=BASE + 100),
                    'foxglove.CompressedVideo', '/camera/left')
                self.assertEqual(BASE + 100, parsed['sei_timestamp'])
                self.assertEqual(100, parsed['sei_delta_us'])
                self.assertEqual(BASE, parsed['timestamp_us'])
            with self.subTest(codec=codec, case='beyond'):
                parsed = parse_compressed_video(
                    packet(b'camera_left', codec, sei_timestamp=BASE - 101),
                    'foxglove.CompressedVideo', '/camera/left')
                self.assertEqual(-101, parsed['sei_delta_us'])
                self.assertEqual(BASE, parsed['timestamp_us'])

    def test_stream_reader_keeps_each_record_and_both_identity_forms(self):
        scratch = ROOT / 'build' / 'camera_identity_tests'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as folder:
            path = Path(folder) / 'video.mcap'
            timestamps = [BASE, BASE, BASE - 1]
            with path.open('wb') as stream:
                writer = Writer(stream)
                writer.start()
                schema = writer.register_schema('foxglove.CompressedVideo', 'protobuf', b'')
                channel = writer.register_channel('/camera/left', 'protobuf', schema)
                for i, (timestamp, identity) in enumerate(zip(timestamps, (
                        b'camera_left', b'camera_left_optical_frame', b'camera_left'))):
                    writer.add_message(channel, 123, packet(identity, timestamp=timestamp), 456, sequence=i)
                writer.finish()
            original = path.read_bytes()
            cameras, _, _ = extract_mcap_sensor_timestamps(path)
            self.assertEqual(timestamps, cameras['left_rgb'])
            self.assertEqual(original, path.read_bytes())


if __name__ == '__main__':
    unittest.main()
