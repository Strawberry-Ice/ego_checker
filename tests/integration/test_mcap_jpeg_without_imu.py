"""MCAP JPEG timestamps use the same optional-IMU verdict as MP4 sessions."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcap.writer import Writer

import ego_checker.app.api as core
from ego_checker.app.parallel import PartAnalyzer, MIB
from ego_checker.media.video import extract_mcap_timestamps


def _varint(value):
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _field(number, data):
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def _video_message(timestamp_us, format_name, payload, frame_id):
    stamp = b"" if timestamp_us is None else _field(1,
        _varint(8) + _varint(timestamp_us // 1_000_000)
        + _varint(16) + _varint(timestamp_us % 1_000_000 * 1000))
    return (stamp + _field(2, frame_id.encode()) + _field(3, payload)
            + _field(4, format_name.encode()))


class McapJpegWithoutImuTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def recording(self, schema="foxglove.CompressedImage", format_name="jpeg",
                  imu_enabled=None, payload=b"\xff\xd8\xff\xd9",
                  message_timestamp=True, frame_id_override=None, part_number=1):
        part = self.root / f"part{part_number:04d}"
        part.mkdir()
        path = part / f"WristDualRGB_SN_{part.name}.mcap"
        meta = {"streams": {
            "color_left": {"enabled": True},
            "color_right": {"enabled": True},
            "audio": {"enabled": False},
        }}
        if imu_enabled is not None:
            meta["streams"]["imu"] = {"enabled": imu_enabled}
        (self.root / "meta_WristDualRGB_SN.json").write_text(json.dumps(meta))
        timestamps = [1_700_000_000_000_000 + frame * 16_667 for frame in range(12)]
        with path.open("wb") as stream:
            writer = Writer(stream)
            writer.start()
            schema_id = writer.register_schema(schema, "protobuf", b"fixture")
            channels = [(side, writer.register_channel(
                "/camera/" + side, "protobuf", schema_id))
                        for side in ("left", "right")]
            for timestamp in timestamps:
                for side, channel in channels:
                    frame_payload = payload(timestamp) if callable(payload) else payload
                    frame_id = (frame_id_override
                                or f"camera_{side}_optical_frame")
                    writer.add_message(channel, (timestamp + 123) * 1000,
                                       _video_message(timestamp if message_timestamp else None,
                                                       format_name, frame_payload, frame_id),
                                       (timestamp + 123) * 1000)
            writer.finish()
        return path, timestamps

    def test_jpeg_without_imu_passes_and_uses_embedded_timestamps(self):
        path, timestamps = self.recording()
        cameras, imu = extract_mcap_timestamps(path)
        self.assertEqual(cameras, {"left_rgb": timestamps, "right_rgb": timestamps})
        self.assertEqual(imu, [])
        parts, error = core.discover_parts(self.root)
        self.assertFalse(error)
        result = core.analyze_part(parts[0])
        self.assertEqual(result.business_status, "PASS")
        self.assertEqual(len(result.notices), 2)
        self.assertTrue(all("jpeg 无SEI" in notice and "非错误" in notice
                            for notice in result.notices))
        from ego_checker.reporting.outputs import _render_analysis_notices
        # 报告不再渲染分段告警框；告警仍保留在结果对象中供排查。
        self.assertEqual(_render_analysis_notices([result]), "")
        self.assertTrue(any("jpeg 无SEI" in n for n in result.notices))
        self.assertEqual(result.imu_sync, {})
        self.assertTrue(result.checks["imu_drop"])

    def test_jpeg_payload_timestamp_text_is_not_used_as_sei_fallback(self):
        path, timestamps = self.recording(payload=b"timestamp_us=42")
        cameras, _imu = extract_mcap_timestamps(path)
        self.assertEqual(cameras["left_rgb"], timestamps)

    def test_declared_imu_still_fails_when_missing(self):
        self.recording(imu_enabled=True)
        parts, error = core.discover_parts(self.root)
        self.assertFalse(error)
        result = core.analyze_part(parts[0])
        self.assertEqual(result.business_status, "FAIL")
        self.assertEqual(result.required_streams_missing, ["imu"])

    def test_old_mjpeg_schema_uses_message_timestamp(self):
        path, timestamps = self.recording(schema="foxglove.CompressedVideo",
                                          format_name="mjpeg")
        cameras, _ = extract_mcap_timestamps(path)
        self.assertEqual(cameras["left_rgb"], timestamps)

    def test_jpeg_without_message_timestamp_is_rejected_without_log_time_fallback(self):
        path, _timestamps = self.recording(message_timestamp=False)
        with self.assertRaisesRegex(OSError, "字段1"):
            extract_mcap_timestamps(path)

    def test_h264_matching_message_timestamp_and_sei_passes(self):
        path, timestamps = self.recording(
            schema="foxglove.CompressedVideo", format_name="h264",
            payload=lambda timestamp: (b"\x00\x00\x00\x01\x06timestamp_us="
                                       + str(timestamp).encode() + b"\x80"))
        cameras, _ = extract_mcap_timestamps(path)
        self.assertEqual(cameras["left_rgb"], timestamps)

    def test_spawned_h264_analysis_exports_field1_and_sei_comparisons(self):
        sources = {}
        for number, offset in ((1, 80), (2, 101)):
            path, timestamps = self.recording(
                schema="foxglove.CompressedVideo", format_name="h264",
                payload=lambda timestamp: (b"\x00\x00\x00\x01\x06timestamp_us="
                                           + str(timestamp + offset).encode() + b"\x80"),
                part_number=number)
            sources[path] = (path.read_bytes(), timestamps, offset)

        parts, error = core.discover_parts(self.root)
        self.assertFalse(error)
        self.assertEqual(2, len(parts))

        def run(workers):
            with patch('ego_checker.app.parallel.available_memory', return_value=8192*MIB), \
                    patch('ego_checker.app.parallel.available_commit_memory', return_value=8192*MIB), \
                    patch('ego_checker.app.parallel.os.cpu_count', return_value=2):
                with PartAnalyzer(parts, {'analysis_workers': workers,
                                          '_sei_output_root': self.root / 'sei_extracted'},
                                  analyze=core.analyze_part) as batch:
                    self.assertEqual(workers, batch.workers)
                    results = [batch.get(index) for index in range(len(parts))]
            self.assertTrue(all(not item.error for item in results))
            exports = {}
            for path, (original, timestamps, offset) in sources.items():
                self.assertEqual(original, path.read_bytes())
                for side in ('left', 'right'):
                    csv_path = path.with_name(f'{path.stem}_camera_{side}_sei.csv')
                    content = csv_path.read_text(encoding='utf-8')
                    self.assertEqual(content.splitlines(), [
                        'frame_index,timestamp_us,sei_timestamp_us,delta_us',
                        *(f'{row},{ts},{ts + offset},{offset}'
                          for row, ts in enumerate(timestamps, 1)),
                    ])
                    exports[csv_path] = content
                    csv_path.unlink()
            return [item.checks['sei_align'] for item in results], exports

        serial = run(1)
        parallel = run(2)
        self.assertEqual([True, False], serial[0])
        self.assertEqual(serial, parallel)

    def test_h265_matching_message_timestamp_and_sei_passes(self):
        path, timestamps = self.recording(
            schema="foxglove.CompressedVideo", format_name="h265",
            payload=lambda timestamp: (b"\x00\x00\x00\x01\x4e timestamp_us="
                                       + str(timestamp).encode() + b"\x80"))
        cameras, _ = extract_mcap_timestamps(path)
        self.assertEqual(cameras["right_rgb"], timestamps)

    def test_h264_without_sei_is_audited_without_blocking(self):
        path, timestamps = self.recording(
            schema="foxglove.CompressedVideo", format_name="h264",
            payload=b"\x00\x00\x00\x01\x65")
        cameras, samples = extract_mcap_timestamps(path)
        self.assertEqual(cameras["left_rgb"], timestamps)
        audit = samples.sei_align_audit
        self.assertEqual(audit["left_rgb"]["missing"], len(timestamps))
        self.assertEqual(audit["left_rgb"]["out_of_tolerance"], 0)
        self.assertEqual(len(audit["left_rgb"]["samples"]), len(timestamps))

    def test_h264_sei_beyond_tolerance_is_audited_without_blocking(self):
        path, timestamps = self.recording(
            schema="foxglove.CompressedVideo", format_name="h264",
            payload=b"\x00\x00\x00\x01\x06timestamp_us=42\x80")
        cameras, samples = extract_mcap_timestamps(path)
        self.assertEqual(cameras["left_rgb"], timestamps)
        audit = samples.sei_align_audit["left_rgb"]
        self.assertEqual(audit["out_of_tolerance"], len(timestamps))
        self.assertEqual(audit["missing"], 0)

    def test_h264_sei_within_tolerance_is_not_an_anomaly(self):
        path, timestamps = self.recording(
            schema="foxglove.CompressedVideo", format_name="h264",
            payload=lambda timestamp: (b"\x00\x00\x00\x01\x06timestamp_us="
                                       + str(timestamp + 80).encode() + b"\x80"))
        cameras, samples = extract_mcap_timestamps(path)
        self.assertEqual(cameras["left_rgb"], timestamps)
        audit = samples.sei_align_audit["left_rgb"]
        self.assertEqual((audit["missing"], audit["out_of_tolerance"]), (0, 0))
        self.assertEqual(audit["max_abs_delta_us"], 80)

    def test_h264_without_message_timestamp_is_rejected(self):
        path, _timestamps = self.recording(
            schema="foxglove.CompressedVideo", format_name="h264",
            payload=b"\x00\x00\x00\x01\x65", message_timestamp=False)
        with self.assertRaisesRegex(OSError, "字段1"):
            extract_mcap_timestamps(path)

    def test_camera_frame_id_mismatch_no_longer_blocks_parsing(self):
        # 非JD分支暂时屏蔽frame_id一致性校验；身份不参与分析，时间戳照常读取。
        path, timestamps = self.recording(frame_id_override="camera_other_optical_frame")
        cameras, _imu = extract_mcap_timestamps(path)
        self.assertEqual(cameras, {"left_rgb": timestamps, "right_rgb": timestamps})

    def test_malformed_duplicate_truncated_and_bad_wire_fields_are_rejected(self):
        from ego_checker.data.mcap import parse_compressed_video

        timestamp = 1_700_000_000_000_000
        valid = _video_message(
            timestamp, "jpeg", b"image", "camera_left_optical_frame")
        malformed = {
            "重复": valid + _field(2, b"camera_left_optical_frame"),
            "截断": b"\x0a\x05\x08\x01",
            "wire": b"\x0f",
        }
        for label, payload in malformed.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                parse_compressed_video(
                    payload, "foxglove.CompressedImage", "/camera/left")

    def test_sei_parser_only_searches_matching_h264_h265_nal_types(self):
        from ego_checker.data.mcap import extract_sei_mcap

        self.assertIsNone(extract_sei_mcap(
            b"\x00\x00\x00\x01\x65timestamp_us=11", "h264"))
        self.assertEqual(extract_sei_mcap(
            b"\x00\x00\x01\x06timestamp_us=12\x80", "h264"), 12)
        self.assertIsNone(extract_sei_mcap(
            b"\x00\x00\x00\x01\x26\x01timestamp_us=13", "h265"))
        self.assertEqual(extract_sei_mcap(
            b"\x00\x00\x00\x01\x4e\x01timestamp_us=14\x80", "h265"), 14)
        self.assertEqual(extract_sei_mcap(
            b"\x00\x00\x00\x01\x50\x01timestamp_us=15\x80", "h265"), 15)
        self.assertIsNone(extract_sei_mcap(
            b"\x00\x00\x00\x01\x06timestamp_us=16\x80", "jpeg"))

    def test_multiple_sei_timestamps_are_rejected_as_duplicate_or_conflict(self):
        from ego_checker.data.mcap import extract_sei_mcap

        with self.assertRaisesRegex(ValueError, "重复"):
            extract_sei_mcap(
                b"\x00\x00\x01\x06timestamp_us=20,timestamp_us=20\x80", "h264")
        with self.assertRaisesRegex(ValueError, "冲突"):
            extract_sei_mcap(
                b"\x00\x00\x01\x06timestamp_us=20\x80"
                b"\x00\x00\x01\x06timestamp_us=21\x80", "h264")


if __name__ == "__main__":
    unittest.main()
