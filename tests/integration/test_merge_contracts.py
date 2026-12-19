"""合并后从输入枚举到 CSV/HTML 保留新增流和既有报告契约。"""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ego_checker.app.api as core
import ego_checker.media.video as extra
import ego_checker.reporting.outputs as report
from ego_checker.data.discovery import _csv_source_kind
from ego_checker.data.mcap import (ImuTimeline, TIMESTAMP_BASIS_FIELD1,
                                   TIMESTAMP_BASIS_LOG_TIME,
                                   iter_mcap_messages_file_order,
                                   save_depth_timestamp_csv,
                                   save_mcap_stream_timestamp_csv)


def _timeline(values, basis):
    item = ImuTimeline()
    item.extend(values)
    item.timestamp_bases.add(basis)
    return item
from ego_checker.domain.audio import AudioEvidence
from tests.fixtures.raw_image_fixture import RAW_IMAGE_SCHEMA, raw_image_message


def _varint(value):
    encoded = bytearray()
    while value > 0x7f:
        encoded.append((value & 0x7f) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _protobuf_blob(field, value):
    return _varint(field << 3 | 2) + _varint(len(value)) + value


def _protobuf_number(field, value):
    return _varint(field << 3) + _varint(value)


def _timestamp_message_field(timestamp):
    seconds, micros = divmod(timestamp, 1_000_000)
    nested = b"\x08" + _varint(seconds) + b"\x10" + _varint(micros * 1000)
    return _protobuf_blob(1, nested)


def _strict_camera_message(topic, timestamp, format_name="h264", payload=None):
    if payload is None:
        payload = (b"\x00\x00\x00\x01\x06timestamp_us="
                   + str(timestamp).encode() + b"\x80")
    frame_id = topic.strip("/").replace("/", "_") + "_optical_frame"
    return (_timestamp_message_field(timestamp) + _protobuf_blob(2, frame_id.encode())
            + _protobuf_blob(3, payload) + _protobuf_blob(4, format_name.encode()))


def _strict_imu_message(timestamp):
    return (_timestamp_message_field(timestamp)
            + _protobuf_blob(2, b"imu")
            + _protobuf_number(4, 1)
            + _protobuf_number(5, 1))


def _strict_audio_message(timestamp):
    return (_timestamp_message_field(timestamp)
            + _protobuf_blob(2, bytes(16))
            + _protobuf_blob(3, b"pcm-s16")
            + _protobuf_number(4, 48_000)
            + _protobuf_number(5, 1))


class MergeContracts(unittest.TestCase):
    def test_grip_camera_sync_uses_strict_theoretical_period_threshold(self):
        base = 1_790_000_000_000_000
        grip = [base + offset for offset in range(0, 220_000, 20_000)]
        passing = core.CameraData(
            "color_rgb", "RGB", Path("color.csv"),
            [base + 10_000, base + 30_000], [0, 1], 2)
        failing = core.CameraData(
            "color_rgb", "RGB", Path("color.csv"),
            [base - 20_000, base + 10_000], [0, 1], 2)

        passed = core.check_grip_sync({passing.role: passing}, grip, frequency_hz=50)[passing.role]
        failed = core.check_grip_sync({failing.role: failing}, grip, frequency_hz=50)[failing.role]

        self.assertEqual(passed.threshold_us, 20_000)
        self.assertEqual(passed.max_diff_us, 10_000)
        self.assertTrue(passed.passed)
        self.assertEqual(failed.max_diff_us, 20_000)
        self.assertFalse(failed.passed)  # 等于理论周期也不通过，必须严格小于。
        self.assertEqual(failed.over_count, 1)

    def test_rgb_continuity_keeps_backsteps_and_duplicates_visible(self):
        camera = core.CameraData(
            "left_rgb", "左目", Path("camera.csv"),
            [100_000, 133_333, 120_000, 120_000, 153_333],
            [0, 1, 2, 3, 4], 5)

        result = core.check_rgb_drop(camera, 33_333)

        self.assertFalse(result.passed)
        self.assertEqual(result.total_lost_frames, 0)
        self.assertEqual(result.backstep_count, 1)
        self.assertEqual(result.duplicate_count, 1)
        self.assertEqual([item.anomaly_type for item in result.abnormal],
                         ["倒退", "重复"])

    def test_camera_summary_only_lists_streams_owned_by_each_part(self):
        ego = core.PartResult(name="part0001", path=Path("EGO"), cameras={
            "left_rgb": core.CameraData("left_rgb", "左目", Path("ego_left.csv")),
            "side_left": core.CameraData("side_left", "左侧目RGB", Path("ego_side.csv")),
            "right_rgb": core.CameraData("right_rgb", "右目", Path("ego_right.csv")),
            "side_right": core.CameraData("side_right", "右侧目RGB", Path("ego_right_side.csv")),
        })
        umi = core.PartResult(name="part0001", path=Path("UMI"), cameras={
            # 真实目录中文件名排序使 camera_color 早于 camera_left/right。
            "color_rgb": core.CameraData("color_rgb", "RGB", Path("umi_color.csv")),
            "left_rgb": core.CameraData("left_rgb", "左目", Path("umi_left.csv")),
            "right_rgb": core.CameraData("right_rgb", "右目", Path("umi_right.csv")),
        })

        columns = report.ReportColumns([ego, umi])
        camera_column = columns.headers().index("相机")

        self.assertEqual(columns.row_cells(ego)[camera_column],
                         "左目/左侧目RGB/右目/右侧目RGB")
        self.assertEqual(columns.row_cells(umi)[camera_column], "左目/右目/RGB")

    def test_mixed_depth_report_does_not_call_generic_cameras_fisheye(self):
        generic = core.PartResult(name="part0001", path=Path("generic"), cameras={
            "left_rgb": core.CameraData("left_rgb", "左目", Path("left.csv")),
            "right_rgb": core.CameraData("right_rgb", "右目", Path("right.csv")),
        })
        generic.cam_sync = {"left_rgb": core.SyncResult(base_role="left_rgb")}

        depth = core.PartResult(name="part0001", path=Path("depth"), cameras={
            role: core.CameraData(role, role, Path(f"{role}.csv"))
            for role in ("left_rgb", "right_rgb", "up_rgb", "depth", "depth_rgb")
        })
        depth.frame_count_groups = {
            "fisheye": core.FrameCountResult(),
            "depth": core.FrameCountResult(),
        }
        depth.cam_sync_groups = {
            "depth": {"depth": core.SyncResult(base_role="depth")},
            "depth_rgb": {"depth_rgb": core.SyncResult(base_role="depth_rgb")},
            "fisheye": {"left_rgb": core.SyncResult(base_role="left_rgb")},
        }

        mixed_headers = report.ReportColumns([generic, depth]).headers()
        self.assertIn("相机/鱼眼三目帧数对齐", mixed_headers)
        self.assertIn("相机/鱼眼三目同步", mixed_headers)
        self.assertNotIn("鱼眼三目帧数对齐", mixed_headers)
        self.assertNotIn("鱼眼三目同步", mixed_headers)

        depth_only_headers = report.ReportColumns([depth]).headers()
        self.assertIn("鱼眼三目帧数对齐", depth_only_headers)
        self.assertIn("鱼眼三目同步", depth_only_headers)

    def test_d3b_mcap_roles_and_raw_depth_message_timestamp(self):
        from mcap.writer import Writer

        self.assertEqual(extra._mcap_topic_role("/camera/up"), "up_rgb")
        self.assertEqual(extra._mcap_topic_role("/camera/depth_rgb"), "depth_rgb")
        self.assertEqual(extra._mcap_topic_role("/camera/depth"), "depth")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "EGO-D3B_TEST_part0001.mcap"
            timestamp = 1_790_000_000_000_000
            with path.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                schema = writer.register_schema("foxglove.RawImage", "protobuf", RAW_IMAGE_SCHEMA)
                channel = writer.register_channel("/camera/depth", "protobuf", schema)
                writer.add_message(
                    channel, timestamp * 1000,
                    raw_image_message(timestamp, encoding=b"32FC1", step=8),
                    timestamp * 1000)
                writer.finish()
            cameras, _imu, _grip = extra.extract_mcap_sensor_timestamps(path)
            self.assertEqual(cameras, {"depth": [timestamp]})

        seconds, nanos = divmod(timestamp * 1000, 1_000_000_000)
        def varint(value):
            encoded = bytearray()
            while value > 0x7f:
                encoded.append((value & 0x7f) | 0x80)
                value >>= 7
            encoded.append(value)
            return bytes(encoded)
        nested = b"\x08" + varint(seconds) + b"\x10" + varint(nanos)
        payload = b"\x0a" + varint(len(nested)) + nested + b"\x12\x10camera_depth_rgb"
        self.assertEqual(extra.extract_foxglove_timestamp(payload), timestamp)

    def test_depth_h264_sei_beyond_tolerance_is_audited_not_rejected(self):
        from mcap.writer import Writer

        def varint(value):
            encoded = bytearray()
            while value > 0x7f:
                encoded.append((value & 0x7f) | 0x80)
                value >>= 7
            encoded.append(value)
            return bytes(encoded)

        timestamp = 1_790_000_000_123_456
        seconds, micros = divmod(timestamp, 1_000_000)
        nested = b"\x08" + varint(seconds) + b"\x10" + varint(micros * 1000)
        image = b"\x00\x00\x00\x01\x06timestamp_us=42\x80"
        frame_id = b"camera_depth_optical_frame"
        payload = (b"\x0a" + varint(len(nested)) + nested
                   + b"\x12" + varint(len(frame_id)) + frame_id
                   + b"\x1a" + varint(len(image)) + image + b"\x22\x04h264")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "depth.mcap"
            with path.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                schema = writer.register_schema("foxglove.CompressedVideo", "protobuf", b"")
                channel = writer.register_channel("/camera/depth", "protobuf", schema)
                writer.add_message(channel, 999_000, payload, 999_000)
                writer.finish()

            depth, rows, error = extra.extract_depth_timestamps(path)
            self.assertFalse(error)
            self.assertEqual(depth, [timestamp])
            self.assertEqual(rows, [0])
            self.assertEqual(depth.sei_align_audit['depth']['out_of_tolerance'], 1)
            cameras, samples, _grip = extra.extract_mcap_sensor_timestamps(path)
            self.assertEqual(cameras['depth'], [timestamp])
            self.assertEqual(samples.sei_align_audit['depth']['out_of_tolerance'], 1)

    def test_indexed_raw_depth_mcap_is_streamed_before_later_chunks(self):
        from mcap.writer import CompressionType, Writer

        output = io.BytesIO()
        writer = Writer(output, chunk_size=1024, compression=CompressionType.NONE)
        writer.start()
        schema = writer.register_schema("foxglove.RawImage", "protobuf", RAW_IMAGE_SCHEMA)
        channel = writer.register_channel("/camera/depth", "protobuf", schema)
        base = 1_790_000_000_000_000_000
        for index in range(32):
            writer.add_message(channel, base + index,
                               raw_image_message(base // 1000 + index, width=450, step=900),
                               base + index)
        writer.finish()
        content = output.getvalue()

        class CountingStream(io.BytesIO):
            def __init__(self, value):
                super().__init__(value)
                self.bytes_read = 0

            def read(self, size=-1):
                value = super().read(size)
                self.bytes_read += len(value)
                return value

        stream = CountingStream(content)
        messages = iter_mcap_messages_file_order(stream)
        _schema, read_channel, message = next(messages)

        self.assertEqual(read_channel.topic, "/camera/depth")
        self.assertEqual(message.log_time, base)
        self.assertLess(stream.bytes_read, len(content) // 2,
                        "首帧前不应读取并滞留后续全部 chunk")

    def test_mcap_camera_timestamps_preserve_message_order_and_duplicates(self):
        from mcap.writer import Writer

        def varint(value):
            encoded = bytearray()
            while value > 0x7f:
                encoded.append((value & 0x7f) | 0x80)
                value >>= 7
            encoded.append(value)
            return bytes(encoded)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ordered.mcap"
            with path.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                schema = writer.register_schema("CompressedVideo", "protobuf", b"")
                channel = writer.register_channel("/camera/left", "protobuf", schema)
                for index, timestamp in enumerate((200_000, 100_000, 100_000)):
                    writer.add_message(channel, (index + 1) * 1_000,
                                       _strict_camera_message(
                                           "/camera/left", timestamp),
                                       (index + 1) * 1_000)
                writer.finish()

            cameras, _imu, _grip = extra.extract_mcap_sensor_timestamps(path)

        self.assertEqual(cameras["left_rgb"], [200_000, 100_000, 100_000])

    def test_camera_info_message_is_not_a_video_timestamp(self):
        from mcap.writer import Writer

        def varint(value):
            encoded = bytearray()
            while value > 0x7f:
                encoded.append((value & 0x7f) | 0x80)
                value >>= 7
            encoded.append(value)
            return bytes(encoded)

        timestamp = 1_790_000_000_123_456
        seconds, micros = divmod(timestamp, 1_000_000)
        nested = b"\x08" + varint(seconds) + b"\x10" + varint(micros * 1000)
        video_payload = _strict_camera_message("/camera/left", timestamp)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "camera_info.mcap"
            with path.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                video_schema = writer.register_schema(
                    "foxglove.CompressedVideo", "protobuf", b"")
                info_schema = writer.register_schema("ego.CameraInfo", "protobuf", b"")
                video = writer.register_channel("/camera/left", "protobuf", video_schema)
                info = writer.register_channel(
                    "/camera/left/camera_info", "protobuf", info_schema)
                writer.add_message(video, 1_000, video_payload, 1_000)
                writer.add_message(info, 2_000, b"", 2_000)
                writer.finish()

            cameras, _imu, _grip = extra.extract_mcap_sensor_timestamps(path)

        self.assertEqual(cameras, {"left_rgb": [timestamp]})

    def test_mcap_exports_use_each_protocol_message_timestamp_in_source_order(self):
        from mcap.writer import Writer

        camera_timestamps = [1_790_000_000_000_000, 1_790_000_000_033_333]
        imu_timestamps = [1_790_000_000_000_100, 1_790_000_000_001_100]
        audio_timestamps = [1_790_000_000_000_200, 1_790_000_000_020_200]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "protocol_timestamps.mcap"
            with path.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                camera_schema = writer.register_schema(
                    "foxglove.CompressedVideo", "protobuf", b"")
                imu_schema = writer.register_schema("sensors.imu", "protobuf", b"")
                info_schema = writer.register_schema("ego.ImuInfo", "protobuf", b"")
                audio_schema = writer.register_schema(
                    "foxglove.RawAudio", "protobuf", b"")
                camera = writer.register_channel(
                    "/camera/left", "protobuf", camera_schema)
                imu = writer.register_channel("/imu", "protobuf", imu_schema)
                imu_info = writer.register_channel(
                    "/imu/accel/imu_info", "protobuf", info_schema)
                audio = writer.register_channel("/audio", "protobuf", audio_schema)
                for index, timestamp in enumerate(camera_timestamps):
                    writer.add_message(
                        camera, (timestamp + 900) * 1000,
                        _strict_camera_message("/camera/left", timestamp),
                        (timestamp + 900) * 1000)
                    writer.add_message(
                        imu, (imu_timestamps[index] + 800) * 1000,
                        _strict_imu_message(imu_timestamps[index]),
                        (imu_timestamps[index] + 800) * 1000)
                    writer.add_message(
                        audio, (audio_timestamps[index] + 700) * 1000,
                        _strict_audio_message(audio_timestamps[index]),
                        (audio_timestamps[index] + 700) * 1000)
                writer.add_message(
                    imu_info, camera_timestamps[0] * 1000,
                    _protobuf_number(1, 1), camera_timestamps[0] * 1000)
                writer.finish()

            result = core.analyze_part({
                "name": "protocol_timestamps",
                "path": root,
                "mcap": path,
                "cameras": {},
                "imu": [],
                "extra": {},
            })

            def exported(name, suffix="_sei"):
                with path.with_name(
                        f"{path.stem}_{name}{suffix}.csv").open(
                            encoding="utf-8", newline="") as source:
                    return [int(row["timestamp_us"])
                            for row in csv.DictReader(source)]

            self.assertEqual(exported("camera_left", "_field1"), camera_timestamps)
            self.assertFalse(
                path.with_name(f"{path.stem}_camera_left_sei.csv").exists())
            self.assertEqual(exported("imu", "_field1"), imu_timestamps)
            self.assertEqual(exported("audio", "_field1"), audio_timestamps)
            self.assertEqual(result.imu, imu_timestamps)
            self.assertEqual(result.audio_evidence[0].timestamps, audio_timestamps)

    def test_sensors_imu_malformed_timestamp_does_not_fallback_to_log_time(self):
        from ego_checker.data.mcap import extract_imu_ts

        timestamp = 1_790_000_000_000_000
        duplicate = (_strict_imu_message(timestamp)
                     + _timestamp_message_field(timestamp + 1))
        with self.assertRaisesRegex(ValueError, "重复"):
            extract_imu_ts(duplicate, timestamp * 1000, "sensors.imu")
        with self.assertRaisesRegex(ValueError, "截断"):
            extract_imu_ts(b"\x0a\x05\x08\x01", timestamp * 1000, "sensors.imu")

    def test_depth_timestamp_csv_is_atomic_and_not_rediscovered(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_depth_part0001.mcap"
            mcap.write_bytes(b"source")
            output = save_depth_timestamp_csv(mcap, [100, 200, 300])

            self.assertEqual(output, mcap.with_name("EGO-D3B_depth_part0001_sei.csv"))
            self.assertEqual(output.read_text(encoding="utf-8").splitlines(), [
                "frame_index,timestamp_us", "1,100", "2,200", "3,300",
            ])
            self.assertIsNone(_csv_source_kind(output))
            self.assertFalse(output.with_name(f"{output.name}.tmp").exists())

    def test_named_mcap_stream_timestamp_csv_is_atomic_and_not_rediscovered(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_part0001.mcap"
            mcap.write_bytes(b"source")
            output = save_mcap_stream_timestamp_csv(
                mcap, "left_rgb", [100, 200, 300], "field1")

            self.assertEqual(
                output,
                mcap.with_name("EGO-D3B_part0001_camera_left_field1.csv"),
            )
            self.assertEqual(output.read_text(encoding="utf-8").splitlines(), [
                "frame_index,timestamp_us", "1,100", "2,200", "3,300",
            ])
            self.assertIsNone(_csv_source_kind(output))
            self.assertFalse(output.with_name(f"{output.name}.tmp").exists())

    def test_depth_mcap_analysis_writes_timestamp_csv_beside_source(self):
        with tempfile.TemporaryDirectory() as directory:
            part_dir = Path(directory) / "part0001"
            part_dir.mkdir()
            mcap = part_dir / "EGO-D3B_depth_part0001.mcap"
            mcap.write_bytes(b"source")
            part = {
                "name": "part0001",
                "path": part_dir,
                "cameras": {"depth": [mcap]},
                "imu": [],
                "extra": {},
            }

            with patch("ego_checker.media.video.extract_depth_timestamps",
                       return_value=([100, 200], [0, 1], "")):
                core.analyze_part(part)

            output = mcap.with_name("EGO-D3B_depth_part0001_depth_field1.csv")
            self.assertEqual(output.read_text(encoding="utf-8").splitlines(), [
                "frame_index,timestamp_us", "1,100", "2,200",
            ])
            self.assertFalse(
                mcap.with_name("EGO-D3B_depth_part0001_depth_sei.csv").exists())

    def test_combined_mcap_analysis_writes_depth_timestamp_csv_beside_source(self):
        with tempfile.TemporaryDirectory() as directory:
            part_dir = Path(directory) / "part0001"
            part_dir.mkdir()
            mcap = part_dir / "EGO-D3B_part0001.mcap"
            mcap.write_bytes(b"source")
            part = {
                "name": "part0001",
                "path": part_dir,
                "mcap": mcap,
                "cameras": {},
                "imu": [],
                "extra": {},
            }

            audio = AudioEvidence(f"{mcap}#/audio[7]")
            audio.timestamps = [500, 600]
            with patch("ego_checker.media.video.extract_mcap_sensor_timestamps",
                       return_value=({"left_rgb": [10, 20],
                                      "depth_rgb": [90, 190],
                                      "depth": [100, 200]},
                                     _timeline([300, 301], TIMESTAMP_BASIS_FIELD1),
                                     _timeline([400], TIMESTAMP_BASIS_LOG_TIME))), \
                    patch("ego_checker.app.audio.analyze_mcap",
                          return_value=[audio]):
                result = core.analyze_part(part)

            self.assertFalse(result.error)
            expected = {
                "camera_left": ([10, 20], "_field1"),
                "camera_depth_rgb": ([90, 190], "_field1"),
                "depth": ([100, 200], "_field1"),
                # 非相机流按实际读取的字段标识命名，不再使用 _sei。
                "imu": ([300, 301], "_field1"),
                "grip": ([400], "_log_time"),
                "audio": ([500, 600], "_field1"),
            }
            for stream_name, (timestamps, suffix) in expected.items():
                output = mcap.with_name(
                    f"EGO-D3B_part0001_{stream_name}{suffix}.csv")
                self.assertEqual(
                    output.read_text(encoding="utf-8").splitlines(),
                    ["frame_index,timestamp_us",
                     *[f"{index},{timestamp}" for index, timestamp
                       in enumerate(timestamps, 1)]],
                )
                self.assertIsNone(
                    _csv_source_kind(output, {mcap.stem.lower()}))
                self.assertFalse(output.with_name(f"{output.name}.tmp").exists())
                if suffix == "_field1":
                    self.assertFalse(
                        mcap.with_name(
                            f"EGO-D3B_part0001_{stream_name}_sei.csv").exists())

    def test_mcap_sei_comparison_export_uses_field1_sei_and_delta(self):
        from mcap.writer import Writer
        from ego_checker.app.workflow import AnalysisTask

        timestamps = [1_790_000_000_000_000, 1_790_000_000_033_333]
        sei_values = [timestamps[0] + 80, timestamps[1] + 5_000]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "EGO-D3B_part0001.mcap"
            with path.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                schema = writer.register_schema(
                    "foxglove.CompressedVideo", "protobuf", b"")
                channel = writer.register_channel(
                    "/camera/left", "protobuf", schema)
                for timestamp, sei in zip(timestamps, sei_values):
                    payload = (b"\x00\x00\x00\x01\x06timestamp_us="
                               + str(sei).encode() + b"\x80")
                    writer.add_message(
                        channel, timestamp * 1000,
                        _strict_camera_message("/camera/left", timestamp, payload=payload),
                        timestamp * 1000)
                writer.finish()

            result = core.analyze_part({
                "name": "part0001",
                "path": root,
                "mcap": path,
                "cameras": {},
                "imu": [],
                "extra": {},
            })
            self.assertFalse(result.error)
            self.assertEqual(result.mcap_sei_comparisons, [dict(
                mcap=str(path), stream="left_rgb",
                timestamps=timestamps, sei=sei_values)])

            task = AnalysisTask(root, root / "out", {}, {}, log=lambda *a: None,
                                progress=lambda *a: None, done=lambda *a: None,
                                failed=lambda *a: None, stopped=lambda *a: None)
            task._export_sei(result, root / "sei")

            output = root / "EGO-D3B_part0001_camera_left_sei.csv"
            self.assertEqual(output.read_text(encoding="utf-8").splitlines(), [
                "frame_index,timestamp_us,sei_timestamp_us,delta_us",
                f"1,{timestamps[0]},{sei_values[0]},80",
                f"2,{timestamps[1]},{sei_values[1]},5000",
            ])
            # 3列对照旁路文件同样不能被后续输入发现。
            self.assertIsNone(_csv_source_kind(output))

    def test_enabled_but_empty_mcap_imu_is_a_data_failure(self):
        from mcap.writer import Writer

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recording = root / "EGO-D3B_TEST"
            part = recording / "part0001"
            part.mkdir(parents=True)
            path = part / "EGO-D3B_TEST_part0001.mcap"
            (recording / "meta_EGO-D3B_TEST.json").write_text(json.dumps({
                "streams": {
                    "color_left": {"enabled": True},
                    "depth": {"enabled": True},
                    "depth_rgb": {"enabled": True},
                    "imu": {"enabled": True},
                    "audio": {"enabled": False},
                }
            }))
            base = 1_790_000_000_000_000
            with path.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                schema = writer.register_schema("CompressedVideo", "protobuf", b"")
                channel = writer.register_channel("/camera/left", "protobuf", schema)
                for offset in (0, 33_333, 66_666):
                    timestamp = base + offset
                    writer.add_message(channel, timestamp * 1000,
                                       _strict_camera_message(
                                           "/camera/left", timestamp), timestamp * 1000)
                writer.finish()

            results, error = core.run_analysis(recording)
            self.assertFalse(error)
            self.assertEqual(len(results), 1)
            result = results[0]
            self.assertEqual(result.business_status, "FAIL")
            self.assertEqual(result.required_streams_missing, ["depth_rgb", "depth", "imu"])
            columns = report.ReportColumns(results)
            cells = columns.row_cells(result)
            self.assertIn("FAIL 元数据要求 IMU，但 MCAP 无消息", cells)
            depth_column = columns.headers().index("Depth/Depth RGB帧数对齐")
            self.assertIn("缺少必需流:深度RGB/深度", cells[depth_column])
            self.assertFalse(list(path.parent.glob(
                "EGO-D3B_TEST_part0001_imu_*.csv")))

    def test_declared_empty_mcap_imu_writes_header_only_but_grip_does_not(self):
        from mcap.writer import Writer

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "EGO-D3B_TEST_part0001.mcap"
            base = 1_790_000_000_000_000
            with path.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                video_schema = writer.register_schema(
                    "CompressedVideo", "protobuf", b"")
                imu_schema = writer.register_schema("Imu", "jsonschema", b"{}")
                grip_schema = writer.register_schema(
                    "ego.MagEncoder", "jsonschema", b"{}")
                video = writer.register_channel(
                    "/camera/left", "protobuf", video_schema)
                writer.register_channel("/imu", "json", imu_schema)
                writer.register_channel("/mag_encoder", "json", grip_schema)
                timestamp = base
                writer.add_message(video, timestamp * 1000,
                                   _strict_camera_message(
                                       "/camera/left", timestamp),
                                   timestamp * 1000)
                writer.finish()

            results, error = core.run_analysis(root)

            self.assertFalse(error)
            self.assertEqual(len(results), 1)
            self.assertIsNone(results[0].imu)
            self.assertIsNone(results[0].grip)
            imu_output = path.with_name(
                "EGO-D3B_TEST_part0001_imu_empty.csv")
            self.assertEqual(imu_output.read_text(encoding="utf-8").splitlines(),
                             ["frame_index,timestamp_us"])
            self.assertFalse(list(path.parent.glob(
                "EGO-D3B_TEST_part0001_grip_*.csv")))

    def test_mcap_mag_encoder_is_reported_as_grip(self):
        from mcap.writer import Writer

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "UMI_Finger_TEST_part0001.mcap"
            (root / "meta_UMI_Finger_TEST.json").write_text(json.dumps({"streams": {
                "grip": {"enabled": True, "angle_sample_rate_hz": 50},
                "imu": {"accel_sample_rate_hz": 1000, "gyro_sample_rate_hz": 1000},
            }}), encoding="utf-8")
            base = 1_790_000_000_000_000
            with path.open("wb") as stream:
                writer = Writer(stream)
                writer.start()
                video_schema = writer.register_schema("CompressedVideo", "protobuf", b"")
                imu_schema = writer.register_schema("Imu", "jsonschema", b"{}")
                grip_schema = writer.register_schema("ego.MagEncoder", "jsonschema", b"{}")
                video = writer.register_channel("/camera/left", "protobuf", video_schema)
                imu = writer.register_channel("/imu", "json", imu_schema)
                grip = writer.register_channel("/mag_encoder", "json", grip_schema)
                for offset in (0, 33_333, 66_666):
                    timestamp = base + offset
                    writer.add_message(video, timestamp * 1000,
                                       _strict_camera_message(
                                           "/camera/left", timestamp), timestamp * 1000)
                for offset in range(0, 67_000, 1_000):
                    timestamp = base + offset
                    payload = json.dumps({"timestamp_us": timestamp}).encode()
                    writer.add_message(imu, timestamp * 1000, payload, timestamp * 1000)
                for offset in (0, 20_000, 40_000, 60_000):
                    timestamp = base + offset
                    payload = json.dumps({"timestamp_us": timestamp, "angle_deg": 90.0}).encode()
                    writer.add_message(grip, timestamp * 1000, payload, timestamp * 1000)
                writer.finish()

            results, error = core.run_analysis(root)
            self.assertFalse(error)
            self.assertEqual(len(results), 1)
            result = results[0]
            self.assertIsNotNone(result.grip_drop)
            self.assertEqual(result.grip_drop.total_frames, 4)
            self.assertTrue(result.grip_drop.passed)
            columns = report.ReportColumns(results)
            self.assertEqual(columns.grip_roles, ["left_rgb"])
            sync_column = columns.headers().index("夹爪与左目同步")
            self.assertIn("PASS", columns.row_cells(result)[sync_column])
            self.assertEqual(result.grip_sync["left_rgb"].threshold_us, 20_000)
            cells = columns.row_cells(result)
            self.assertIn("PASS 0", cells)
            self.assertTrue(path.with_name(
                "UMI_Finger_TEST_part0001_grip_log_time.csv").exists())

    def test_extra_streams_and_auxiliary_packets_have_distinct_report_results(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = 1790937856238938
            for name, step in (("camera_color", 33333), ("imu", 1000),
                               ("grip", 20000), ("audio_pts", 21333)):
                with (root / f"{name}_part0001.csv" if name != "audio_pts" else
                      root / "audio_part0001_pts.csv").open("w") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["frame_index", "timestamp_us"])
                    writer.writerows(enumerate(range(base, base + 200000, step)))
            (root / "camera_color_part0001_packets.csv").write_text("invalid packet data\n")
            results, error = core.run_analysis(root)
            self.assertFalse(error)
            self.assertEqual(len(results), 1)
            result = results[0]
            self.assertFalse(result.error)
            self.assertEqual(set(result.cameras), {"color_rgb"})
            self.assertIsNone(result.audio_drop)  # Variable PCM packets are not fixed-period frames.
            self.assertEqual(result.audio_evidence[0].status, "UNVERIFIED")
            self.assertIsNotNone(result.grip_drop)
            columns = report.ReportColumns(results)
            self.assertEqual(len(columns.headers()), len(columns.row_cells(result)))
            self.assertEqual(len(columns.headers()), len(columns.row_details(result)))
            path = report.generate_result_csv(results, root / "result.csv")
            with path.open(encoding="utf-8-sig") as stream:
                row = next(csv.DictReader(stream))
            self.assertIn("UNVERIFIED", row["音频包完整性"])
            self.assertIn("UNVERIFIED", row["音频丢帧结果"])
            self.assertIn("UNVERIFIED", row["音频时长"])
            self.assertNotEqual(row["夹爪丢帧"], "-")
            self.assertNotIn("IMU同步跨段参考", row)
            html = report.generate_html(
                results, root / "report.html", root
            ).read_text(encoding="utf-8")
            self.assertIn("夹爪丢帧", html)
            self.assertIn("音频包完整性", html)
            self.assertIn("音频丢帧结果", html)
            self.assertNotIn("音频完整性与连续性诊断", html)
