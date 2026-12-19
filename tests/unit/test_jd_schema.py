"""JD原始时间、schema及损坏输入；不启动程序或生成构建产物。"""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from ego_checker.data.jd import seconds_us, fields, video
from ego_checker.data.mcap import _mcap_topic_role, parse_compressed_video, extract_imu_ts
from ego_checker.data.csv_readers import _read_imu_timestamps_once
from ego_checker.data.jd import read_camera_pts, CAMERA_ROLES
from ego_checker.data.discovery import discover_parts


def varint(value):
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def number(field, value):
    return varint(field << 3) + varint(value)


def blob(field, value):
    return varint((field << 3) | 2) + varint(len(value)) + value


class JdSchemaTests(unittest.TestCase):
    def test_integer_microseconds_are_exact(self):
        self.assertEqual(seconds_us("1790000000.123456"), 1790000000123456)
        self.assertEqual(seconds_us("0.000000"), 0)
        for bad in ("1", "1.2", "1.0000000", "-1.000000", "1e9.000000", "1,000001"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                seconds_us(bad)

    def test_video_schema_does_not_reuse_foxglove_field_numbers(self):
        packet = (number(1, 1790000000123456) + number(2, 4)
                  + blob(6, b"h265") + blob(7, b"\0\0\0\1\x26\x01data"))
        value = parse_compressed_video(packet, "jd.CompressedVideo")
        self.assertEqual(value["format"], "h265")
        self.assertEqual(value["h264_data"], b"\0\0\0\1\x26\x01data")
        self.assertEqual(value["timestamp_us"], 1790000000123456)
        with self.assertRaises(ValueError):
            parse_compressed_video(
                blob(3, b"image") + blob(4, b"h264"),
                "foxglove.CompressedVideo", "/camera/left")

    def test_exact_topic_roles(self):
        self.assertEqual(_mcap_topic_role("camra/bottom_left"), "side_left")
        self.assertEqual(_mcap_topic_role("camra/bottom_right"), "side_right")
        self.assertEqual(_mcap_topic_role("camra/left"), "left_rgb")
        self.assertEqual(_mcap_topic_role("/camera/left"), "left_rgb")
        self.assertIsNone(_mcap_topic_role("pts"))

    def test_imu_uses_source_message_not_log_time(self):
        self.assertEqual(extract_imu_ts(number(1,1234567), 9999999999, "jd.Imu"), 1234567)
        with self.assertRaises(ValueError):
            extract_imu_ts(b"", 9999999999, "jd.Imu")

    def test_corrupt_protobuf_is_not_a_partial_success(self):
        for data in (b"\x08\x80", b"\x00", b"\x0a\x03x", b"\x0f", number(1,1)+number(1,2), b"\x08"+b"\xff"*10):
            with self.subTest(data=data), self.assertRaises(ValueError):
                fields(data)
        with self.assertRaises(ValueError):
            video(number(1,1)+number(2,1)+blob(6,b"h264"))

    def test_imu_csv_preserves_original_records_and_rows(self):
        with tempfile.TemporaryDirectory(prefix="jd-csv-") as temporary:
            path = Path(temporary) / "capture_imu.csv"
            path.write_text("1790000000.123456,1,2,3,4,5,6\n"
                            "1790000000.123456,1,2,3,4,5,6\n"
                            "1790000000.123455,1,2,3,4,5,6\n", encoding="utf-8")
            times, rows, error = _read_imu_timestamps_once(path)
            self.assertFalse(error)
            self.assertEqual(list(times), [1790000000123456,1790000000123456,1790000000123455])
            self.assertEqual(rows, [0,1,2])
            self.assertFalse(times.order_valid)
            path.write_text("1790000000.123456,1,2,nan,4,5,6\n", encoding="utf-8")
            self.assertTrue(_read_imu_timestamps_once(path)[2])

    def test_shared_pts_uses_camera_identity_and_physical_rows(self):
        with tempfile.TemporaryDirectory(prefix="jd-pts-") as temporary:
            root = Path(temporary)
            base = "JDE00000001WL001261102V00000001"
            video = root / (base + "_3.mp4")
            pts = root / (base + "_pts.csv")
            pts.write_text("1,0,1790000000.000001\n3,0,1790000000.000003\n"
                           "3,1,1790000000.000003\n2,0,1790000000.000002\n", encoding="utf-8")
            times, rows, error = read_camera_pts(video)
            self.assertFalse(error)
            self.assertEqual(times, [1790000000000003, 1790000000000003])
            self.assertEqual(rows, [1, 2])
            for bad in ("3,1,1790000000.000003\n", "3,0,1790000000.0\n",
                        "5,0,1790000000.000003\n", "camera,index,time\n"):
                pts.write_text(bad, encoding="utf-8")
                self.assertTrue(read_camera_pts(video)[2])

    def test_task_groups_and_mcap_names_stay_separate(self):
        with tempfile.TemporaryDirectory(prefix="jd-discovery-") as temporary:
            root = Path(temporary)
            task = root / "enc_mnt" / "Task_001"
            task.mkdir(parents=True)
            for number in (1, 2):
                base = f"JDE00000001WL001261102V{number:08d}"
                for camera in (1, 2, 3, 4):
                    (task / f"{base}_{camera}.mp4").touch()
                (task / f"{base}_imu.csv").touch()
                (task / f"{base}_pts.csv").touch()
            parts, error = discover_parts(root)
            self.assertFalse(error)
            self.assertEqual(len(parts), 2)
            for part in parts:
                self.assertEqual(set(part["cameras"]), set(CAMERA_ROLES.values()))
                self.assertEqual(part["imu"], [task / (part["name"] + "_imu.csv")])
            mcap = root / "RecordData" / "Task_001"
            mcap.mkdir(parents=True)
            for number in (3, 4):
                (mcap / f"JDE00000001WL001261102V{number:08d}.mcap").touch()
            parts, _ = discover_parts(root)
            self.assertEqual(len(parts), 4)
            self.assertEqual(len({part["name"] for part in parts}), 4)

    def test_sei_evaluation_retains_duplicates_and_only_reads_selected_group(self):
        from unittest.mock import patch
        from ego_checker.media.video import run_sei_alignment, resolve_camera_mp4s
        with tempfile.TemporaryDirectory(prefix="jd-sei-") as temporary:
            root = Path(temporary)
            video = root / "JDE00000001WL001261102V00000001_1.mp4"
            other = root / "JDE00000001WL001261102V00000002_1.mp4"
            video.touch(); other.touch()
            selected = resolve_camera_mp4s({"left_rgb": video})
            self.assertEqual(selected, {"left_rgb": [video]})
            with patch("ego_checker.media.video.extract_sei_timestamps", return_value=[10, 10, 11]) as extract:
                result = run_sei_alignment(root, {"left_rgb": [10, 11]}, root / "derived",
                                           video_by_role=selected)
                extract.assert_called_once_with(video)
            self.assertFalse(result["left_rgb"]["pass"])
            self.assertEqual(result["left_rgb"]["sei_ts"], [10, 10, 11])
            with patch("ego_checker.media.video.extract_sei_timestamps", return_value=[]):
                result = run_sei_alignment(root, {"left_rgb": [10]}, root / "derived", video_by_role=selected)
            self.assertFalse(result["left_rgb"]["pass"])

    def test_actual_mcap_container_uses_jd_fields_and_rejects_sei_mismatch(self):
        from mcap.writer import Writer
        from ego_checker.media.video import extract_mcap_sensor_timestamps
        with tempfile.TemporaryDirectory(prefix="jd-mcap-") as temporary:
            source = Path(temporary) / "recording.mcap"
            timestamp = 1790000000123456
            for bad in (False, True):
                with source.open("wb") as stream:
                    writer = Writer(stream)
                    writer.start()
                    schema = writer.register_schema("jd.CompressedVideo", "protobuf", b"synthetic-schema")
                    camera = writer.register_channel("camra/left", "protobuf", schema)
                    schema = writer.register_schema("jd.Imu", "protobuf", b"synthetic-schema")
                    imu = writer.register_channel("imu", "protobuf", schema)
                    for offset in (0, 0, 1):
                        # Real MCAP IO with synthetic timestamp payloads, not
                        # a decoder or descriptor conformance fixture.
                        sei = b"\0\0\0\1\x06timestamp_us=" + str(timestamp + offset + int(bad)).encode() + b"\x80"
                        packet = (number(1, timestamp + offset) + number(2, 1)
                                  + blob(6, b"h264") + blob(7, sei) + number(12, 0))
                        writer.add_message(camera, 42, packet, 42)
                    writer.add_message(imu, 99, number(1, timestamp) + number(9, 0), 99)
                    writer.finish()
                if bad:
                    with self.assertRaisesRegex(OSError, "SEI"):
                        extract_mcap_sensor_timestamps(source)
                else:
                    cameras, samples, _ = extract_mcap_sensor_timestamps(source)
                    self.assertEqual(cameras["left_rgb"], [timestamp, timestamp, timestamp + 1])
                    self.assertEqual(list(samples), [timestamp])

    def test_jd_mcap_requires_four_cameras_and_imu_even_without_external_meta(self):
        from mcap.writer import Writer
        from ego_checker.app.analyzer import analyze_part
        with tempfile.TemporaryDirectory(prefix="jd-required-streams-") as temporary:
            source = Path(temporary) / "renamed.mcap"
            topics = ("camra/left", "camra/right", "camra/bottom_left", "camra/bottom_right")
            for cameras, with_imu in ((1, False), (4, False), (3, True), (4, True)):
                with self.subTest(cameras=cameras, with_imu=with_imu):
                    with source.open("wb") as stream:
                        writer = Writer(stream)
                        writer.start()
                        schema = writer.register_schema("jd.CompressedVideo", "protobuf", b"synthetic-schema")
                        channels = [writer.register_channel(topic, "protobuf", schema)
                                    for topic in topics[:cameras]]
                        if with_imu:
                            schema = writer.register_schema("jd.Imu", "protobuf", b"synthetic-schema")
                            imu = writer.register_channel("imu", "protobuf", schema)
                        for frame in range(12):
                            timestamp = 1790000000000000 + frame * 33333
                            for index, channel in enumerate(channels):
                                sei = b"\0\0\0\1\x06timestamp_us=" + str(timestamp).encode() + b"\x80"
                                payload = (number(1, timestamp) + number(2, index + 1)
                                           + blob(6, b"h264") + blob(7, sei))
                                writer.add_message(channel, timestamp * 1000, payload, timestamp * 1000)
                            if with_imu:
                                writer.add_message(imu, timestamp * 1000, number(1, timestamp), timestamp * 1000)
                        writer.finish()
                    parts, error = discover_parts(Path(temporary))
                    self.assertFalse(error)
                    result = analyze_part(next(part for part in parts if part.get("mcap") == source))
                    expected = set(CAMERA_ROLES.values()) - set(CAMERA_ROLES[index + 1] for index in range(cameras))
                    if not with_imu:
                        expected.add("imu")
                    self.assertEqual(set(result.required_streams_missing), expected)
                    if expected:
                        self.assertNotEqual(result.business_status, "PASS")

    def test_jd_mcap_camera_identity_must_match_topic(self):
        from mcap.writer import Writer
        from ego_checker.app.analyzer import analyze_part
        with tempfile.TemporaryDirectory(prefix="jd-camera-identity-") as temporary:
            source = Path(temporary) / "recording.mcap"
            topics = ("camra/left", "camra/right", "camra/bottom_left", "camra/bottom_right")
            for swapped in (False, True):
                with self.subTest(swapped=swapped):
                    with source.open("wb") as stream:
                        writer = Writer(stream)
                        writer.start()
                        schema = writer.register_schema("jd.CompressedVideo", "protobuf", b"synthetic-schema")
                        channels = [writer.register_channel(topic, "protobuf", schema) for topic in topics]
                        schema = writer.register_schema("jd.Imu", "protobuf", b"synthetic-schema")
                        imu = writer.register_channel("imu", "protobuf", schema)
                        for frame in range(12):
                            timestamp = 1790000000000000 + frame * 33333
                            for index, channel in enumerate(channels):
                                camera = 2 - index if swapped and index < 2 else index + 1
                                sei = b"\0\0\0\1\x06timestamp_us=" + str(timestamp).encode() + b"\x80"
                                payload = number(1, timestamp) + number(2, camera) + blob(6, b"h264") + blob(7, sei)
                                writer.add_message(channel, timestamp * 1000, payload, timestamp * 1000)
                            writer.add_message(imu, timestamp * 1000, number(1, timestamp), timestamp * 1000)
                        writer.finish()
                    parts, error = discover_parts(Path(temporary))
                    self.assertFalse(error)
                    result = analyze_part(next(part for part in parts if part.get("mcap") == source))
                    if swapped:
                        self.assertEqual(result.business_status, "ERROR")
                        self.assertIn("camera_id", result.error)
                        from unittest.mock import patch
                        from ego_checker.media.video import capture_mcap_frames
                        messages = []
                        with patch("ego_checker.media.video._decode_mcap_positions") as decode:
                            captured = capture_mcap_frames(
                                source, {"left_rgb": [1790000000000000]}, {},
                                [{"left_rgb": 0}], Path(temporary) / "derived", log=messages.append)
                        decode.assert_not_called()
                        self.assertEqual(captured, {"oos": {}, "synced": {}})
                        self.assertTrue(any("camera_id" in message for message in messages))
                    else:
                        self.assertEqual(result.business_status, "PASS", result.error)


if __name__ == "__main__":
    unittest.main()
