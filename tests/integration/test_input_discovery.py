"""Unrelated recording files must not affect source discovery or analysis."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from mcap.writer import Writer

from tests.fixtures.recording_fixture import create_recording_fixture

import ego_checker.app.api as core


class InputDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def write_csv(self, name, timestamps):
        path = self.root / name
        with path.open("w") as f:
            writer = csv.writer(f)
            writer.writerow(["frame_index", "timestamp_us"])
            writer.writerows(enumerate(timestamps))
        return path

    def assert_same_results(self, before, after):
        self.assertEqual(len(before), len(after))
        for first, second in zip(before, after):
            self.assertEqual(first.name, second.name)
            self.assertEqual(first.error, second.error)
            self.assertEqual(first.checks, second.checks)
            self.assertEqual(first.imu, second.imu)
            self.assertEqual({k: v.timestamps for k, v in first.cameras.items()},
                             {k: v.timestamps for k, v in second.cameras.items()})

    @staticmethod
    def strict_camera_message(topic, timestamp):
        def varint(value):
            encoded = bytearray()
            while value > 0x7f:
                encoded.append((value & 0x7f) | 0x80)
                value >>= 7
            encoded.append(value)
            return bytes(encoded)

        def blob(field, value):
            return varint(field << 3 | 2) + varint(len(value)) + value

        seconds, micros = divmod(timestamp, 1_000_000)
        stamp = b"\x08" + varint(seconds) + b"\x10" + varint(micros * 1000)
        frame_id = topic.strip("/").replace("/", "_") + "_optical_frame"
        sei = (b"\x00\x00\x00\x01\x06timestamp_us="
               + str(timestamp).encode() + b"\x80")
        return (blob(1, stamp) + blob(2, frame_id.encode())
                + blob(3, sei) + blob(4, b"h264"))

    def create_umi_recording(self, parent, serial, recording_uuid, start_time):
        device_dir = parent / f"UMI_{serial}_session"
        part_dir = device_dir / "part0001"
        meta_dir = device_dir / "calib"
        part_dir.mkdir(parents=True)
        meta_dir.mkdir()
        recording = {}
        if recording_uuid is not None:
            recording["uuid"] = recording_uuid
        if start_time is not None:
            recording["start_time"] = start_time
        (meta_dir / f"meta_UMI_{serial}.json").write_text(
            json.dumps({
                "device": {"name": "UMI", "serial_number": serial},
                "recording": recording,
            }), encoding="utf-8")
        camera = part_dir / f"UMI_{serial}_camera_color_part0001_pts.csv"
        with camera.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["frame_index", "timestamp_us"])
            writer.writerows(enumerate((1_790_000_000_000_000,
                                        1_790_000_000_033_333)))
        return device_dir

    def create_android_mcap(self, serial, suffix_ms, camera_topics, start_offset_us=0,
                            capture="20261015_150306", recording_group_id="",
                            with_grip=False):
        recording = f"{serial}-MCAP-{capture}_{suffix_ms:03d}"
        directory = self.root / recording
        directory.mkdir()
        path = directory / f"{recording}.mcap"
        base = 1_792_047_786_400_000 + start_offset_us
        with path.open("wb") as stream:
            writer = Writer(stream)
            writer.start()
            if recording_group_id:
                writer.add_metadata(
                    "recording_session",
                    {"recording_group_id": recording_group_id},
                )
            video_schema = writer.register_schema(
                "foxglove.CompressedVideo", "protobuf", b"")
            imu_schema = writer.register_schema("orbbec.ImuSample", "jsonschema", b"{}")
            cameras = [(topic, writer.register_channel(topic, "protobuf", video_schema))
                       for topic in camera_topics]
            imu = writer.register_channel("/imu/accel", "json", imu_schema)
            grip = (writer.register_channel("/grip", "json", imu_schema)
                    if with_grip else None)
            for index in range(35):
                timestamp = base + index * 1000
                writer.add_message(
                    imu, timestamp * 1000,
                    json.dumps({"timestamp_us": timestamp}).encode(), timestamp * 1000)
                if grip is not None:
                    writer.add_message(
                        grip, timestamp * 1000,
                        json.dumps({"timestamp_us": timestamp}).encode(), timestamp * 1000)
                if index in (0, 33):
                    for topic, camera in cameras:
                        writer.add_message(
                            camera, timestamp * 1000,
                            self.strict_camera_message(topic, timestamp),
                            timestamp * 1000)
            writer.finish()
        return path

    def create_android_mp4(self, serial, suffix_ms, device_name, start_time,
                           camera_roles, timestamp_base,
                           capture="20261015_103210", recording_group_id="",
                           recording_uuid=""):
        recording = f"{serial}-H264-{capture}_{suffix_ms:03d}"
        directory = self.root / recording
        directory.mkdir()
        prefix = f"EGO_{serial}_{capture}"
        recording_meta = {"start_time": start_time}
        if recording_uuid:
            recording_meta["uuid"] = recording_uuid
        metadata = {
            "device": {
                "name": device_name,
                "serial_number": serial,
                "firmware_version": "1.1.11",
            },
            "recording": recording_meta,
        }
        if recording_group_id:
            metadata["session"] = {"recording_group_id": recording_group_id}
        (directory / f"meta_{prefix}.json").write_text(
            json.dumps(metadata), encoding="utf-8")
        cameras = []
        for role in camera_roles:
            camera = directory / f"{prefix}_camera_{role}_pts.csv"
            with camera.open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["frame_index", "timestamp_us"])
                writer.writerows(enumerate((timestamp_base,
                                            timestamp_base + 33_333)))
            cameras.append(camera)
        imu = directory / f"{prefix}_accel_imu.csv"
        with imu.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["frame_index", "timestamp_us"])
            imu_timestamps = sorted({
                *range(timestamp_base, timestamp_base + 34_000, 1_000),
                timestamp_base + 33_333,
            })
            writer.writerows(enumerate(imu_timestamps))
        return directory, cameras, imu

    def test_wrist_mp4_exact_pair_deduplicates_case_insensitive_extension(self):
        from ego_checker.media.video import resolve_camera_mp4s

        directory = self.root / "BM2H864001K-H264-20261015_103210_067"
        directory.mkdir()
        source = directory / "EGO_BM2H864001K_20261015_103210_camera_left_pts.csv"
        source.write_text("frame_index,timestamp_us\n0,1\n", encoding="utf-8")
        video = directory / "EGO_BM2H864001K_20261015_103210_camera_left.mp4"
        video.write_bytes(b"video")
        real_is_file = Path.is_file

        def case_insensitive_is_file(path):
            if real_is_file(path):
                return True
            if path.suffix == ".MP4":
                return real_is_file(path.with_suffix(".mp4"))
            return False

        with patch.object(Path, "is_file", case_insensitive_is_file), \
                patch("ego_checker.media.video.os.path.normcase",
                      side_effect=lambda value: str(value).casefold()):
            resolved = resolve_camera_mp4s({"wrist_left": source})

        self.assertEqual(resolved, {"wrist_left": [video]})

    def test_mp4_analysis_does_not_export_sei_without_gui_option(self):
        directory, _cameras, _imu = self.create_android_mp4(
            "AZLR8600001", 0, "EGO", "2026-10-15T10:32:10.000",
            ("left", "right"), 1_792_047_786_400_000)

        results, error = core.run_analysis(directory)

        self.assertFalse(error)
        self.assertEqual(len(results), 1)
        self.assertEqual(list(directory.glob("*_sei.csv")), [])

    def test_extra_files_do_not_change_sample_analysis(self):
        create_recording_fixture(self.root)
        before, error = core.run_analysis(self.root)
        self.assertFalse(error)
        extras = [
            "EGO-4B_AZLR86000D5_20261001_151859_audio_part0001_packets .csv",
            "part0001_camera_left_packets.csv",
            "part0001_camera_right_PACKETS .CSV",
            "part0001_imu_packets.csv",
            "WristCam-L_part0001_packets.csv",
            "WristCam-R_packets_part0001.csv",
            "part0001_audio_frames.csv",
            "part0001_camera_audio_frames.csv",
            "temperature_frames.csv",
            "notes.csv",
            "camera_left_sei.csv",
            "camera_left_field1.csv",
        ]
        for directory in [self.root, *[p for p in self.root.iterdir() if p.is_dir()]]:
            for name in extras:
                # Deliberately malformed auxiliary files must never reach the CSV reader.
                (directory / name).write_text("this is not frame data\ninvalid\n")
            (directory / "recording.log").write_text("log")
            (directory / "notes.txt").write_text("notes")
        after, error = core.run_analysis(self.root)
        self.assertFalse(error)
        self.assert_same_results(before, after)

    def test_packets_do_not_switch_mcap_to_csv_mode(self):
        mcap = self.root / "recording.mcap"
        mcap.write_bytes(b"discovery only")
        before, error = core.discover_parts(self.root, input_mode="multi")
        self.assertFalse(error)
        for name in ("camera_left_packets.csv", "COLOR_LEFT_audio_frames.csv",
                     "WristCam-L_packets.csv", "imu_packets .csv"):
            (self.root / name).write_text("timestamp_us\n1700000000000000\n")
        after, error = core.discover_parts(self.root, input_mode="multi")
        self.assertFalse(error)
        self.assertEqual(after, before)
        self.assertEqual(after[0]["mcap"], mcap)

    def test_required_legacy_frames_and_wrist_sources_are_kept(self):
        timestamps = [1700000000000000 + i * 33333 for i in range(5)]
        sources = {
            "camera_left_part0001.csv": "left_rgb",
            "part0001_camera_right_pts.csv": "right_rgb",
            "EGO_COLOR_SIDE_LEFT_part0001_frames.csv": "side_left",
            "EGO_COLOR_SIDE_RIGHT_part0001_frames.csv": "side_right",
            "WristCam-L_part0001_frames.csv": "wrist_left",
            "WristCam-R_part0001_frames.csv": "wrist_right",
            "camera5_part0001.csv": "camera5",
        }
        for name in sources:
            self.write_csv(name, timestamps)
        imu = self.write_csv("WristCam-L_imu_part0001.csv", timestamps)
        parts, error = core.discover_parts(self.root, input_mode="multi")
        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertEqual(set(parts[0]["cameras"]), set(sources.values()))
        self.assertEqual(parts[0]["imu"], [imu])
        accepted = {p.name for paths in parts[0]["cameras"].values() for p in paths}
        self.assertEqual(accepted, set(sources))

    def test_valid_wrist_csv_keeps_mcap_as_auxiliary_source(self):
        self.write_csv("WristCam-L_part0001_frames.csv", [1700000000000000])
        mcap = self.root / "depth_part0001.mcap"
        mcap.write_bytes(b"discovery only")
        parts, error = core.discover_parts(self.root, input_mode="multi")
        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertIsNone(parts[0]["mcap"])
        self.assertEqual(set(parts[0]["cameras"]), {"wrist_left", "depth"})

    def test_numbered_camera_identity_does_not_depend_on_sort_position(self):
        timestamps = [1700000000000000]
        self.write_csv("camera5_part0001.csv", timestamps)
        self.write_csv("camera17_part0001.csv", timestamps)
        parts, error = core.discover_parts(self.root, input_mode="multi")
        self.assertFalse(error)
        self.assertEqual(set(parts[0]["cameras"]), {"camera5", "camera17"})

    def test_auxiliary_files_alone_do_not_create_parts(self):
        for name in ("audio_part0001_packets .csv", "camera_left_packets.csv",
                     "WristCam-L_packets.csv", "imu_packets.csv", "temperature_frames.csv"):
            (self.root / name).write_text("timestamp_us\n1700000000000000\n")
        parts, error = core.discover_parts(self.root, input_mode="multi")
        self.assertEqual(parts, [])
        self.assertTrue(error)

    def test_malformed_required_file_is_not_silently_ignored(self):
        (self.root / "camera_left.csv").write_text("timestamp_us\ninvalid\n")
        results, error = core.run_analysis(self.root)
        self.assertFalse(error)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].error)

    def test_calib_metadata_pairs_ego_and_two_umi_devices_and_disambiguates_roles(self):
        base = 1_790_000_000_000_000
        devices = [
            ("EGO-4B_EGO123_session", "EGO-4B", "EGO123", False),
            ("UMI_UMI123_session", "UMI", "UMI123", True),
            ("UMI_UMI456_session", "UMI", "UMI456", True),
        ]
        for directory_name, device_name, serial, meta_in_calib in devices:
            device_dir = self.root / directory_name
            part_dir = device_dir / "part0001"
            part_dir.mkdir(parents=True)
            meta_dir = device_dir / "calib" if meta_in_calib else device_dir
            meta_dir.mkdir(exist_ok=True)
            (meta_dir / f"meta_{device_name}_{serial}.json").write_text(
                json.dumps({
                    "device": {"name": device_name, "serial_number": serial,
                               "firmware_version": f"fw-{serial}"},
                    "recording": {
                        "uuid": "shared-session",
                        "start_time": "2026-10-23T12:14:05.776",
                    },
                }), encoding="utf-8")
            prefix = f"{device_name}_{serial}"
            roles = ("left", "right") if device_name == "EGO-4B" else ("color", "left", "right")
            for role in roles:
                path = part_dir / f"{prefix}_camera_{role}_part0001_pts.csv"
                with path.open("w", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["frame_index", "timestamp_us"])
                    writer.writerows(enumerate((base, base + 33333)))
            with (part_dir / f"{prefix}_imu_part0001.csv").open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["frame_index", "timestamp_us"])
                writer.writerows(enumerate(range(base, base + 34000, 1000)))

        parts, error = core.discover_parts(self.root, input_mode="multi")
        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0]["_multi_device"])
        self.assertEqual(len(parts[0]["camera_entries"]), 8)

        result = core.analyze_part(parts[0])
        self.assertEqual(len(result.cameras), 8)
        self.assertEqual(set(result.imu_by_device),
                         {"EGO-4B", "UMI[UMI123]", "UMI[UMI456]"})
        self.assertIn("EGO-4B 左目", {camera.label for camera in result.cameras.values()})
        self.assertIn("UMI[UMI123] 左目", {camera.label for camera in result.cameras.values()})
        self.assertIn("UMI[UMI456] 左目", {camera.label for camera in result.cameras.values()})
        self.assertEqual(result.firmware,
                         "EGO-4B:fw-EGO123；UMI[UMI123]:fw-UMI123；"
                         "UMI[UMI456]:fw-UMI456")

    def test_same_uuid_and_start_time_pair_same_model_devices(self):
        self.create_umi_recording(
            self.root, "UMI123", "shared-session", "2026-10-23T12:14:05.776")
        self.create_umi_recording(
            self.root, "UMI456", "shared-session", "2026-10-23T12:14:05.776")

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0]["_multi_device"])
        self.assertEqual(len(parts[0]["camera_entries"]), 2)

    def test_uuid_splits_batches_and_start_conflict_is_reported(self):
        cases = (
            ("uuid_conflict", ("session-a", "session-b"),
             ("2026-10-23T12:14:05.776", "2026-10-23T12:14:05.776")),
            ("start_conflict", ("shared-session", "shared-session"),
             ("2026-10-23T12:14:05.776", "2026-10-23T12:15:05.776")),
        )
        for case_name, uuids, starts in cases:
            with self.subTest(case=case_name):
                case_root = self.root / case_name
                case_root.mkdir()
                self.create_umi_recording(case_root, "UMI123", uuids[0], starts[0])
                self.create_umi_recording(case_root, "UMI456", uuids[1], starts[1])

                parts, error = core.discover_parts(case_root, input_mode="multi")

                self.assertFalse(error)
                if case_name == "uuid_conflict":
                    self.assertEqual(len(parts), 2)
                    self.assertTrue(all(not part.get("_multi_device") for part in parts))
                else:
                    # 新规则：uuid 相同但开始时间偏差超出 10s 阈值时不合并。
                    self.assertEqual(len(parts), 2)
                    self.assertTrue(all(not part.get("_multi_device") for part in parts))

    def test_android_mcap_ego_and_wrist_are_one_multidevice_session(self):
        ego = self.create_android_mcap(
            "AK7J8640088", 396, ("/camera/left", "/camera/right"), 6000)
        right = self.create_android_mcap(
            "BM13864000K", 392, ("/camera/left",), 0)
        left = self.create_android_mcap(
            "BM2H864008E", 402, ("/camera/left",), 4000)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        part = parts[0]
        self.assertTrue(part["_multi_device"])
        self.assertEqual(set(part["mcaps"]), {ego, right, left})
        self.assertEqual(
            part["device_name_by_source"],
            {ego: "EGO", right: "WristCam-R", left: "WristCam-L"},
        )

        result = core.analyze_part(part)
        self.assertEqual(list(result.cameras),
                         ["left_rgb", "right_rgb", "wrist_left", "wrist_right"])
        self.assertEqual(set(result.imu_by_device),
                         {"EGO", "WristCam-L", "WristCam-R"})
        self.assertEqual(result.camera_device_by_role["wrist_left"], "WristCam-L")
        self.assertEqual(result.camera_device_by_role["wrist_right"], "WristCam-R")
        self.assertTrue(all(sync.matched_frames for sync in result.imu_sync.values()))
        wrist_audio = [e for e in result.audio_evidence
                       if e.device in ("WristCam-L", "WristCam-R")]
        self.assertTrue(wrist_audio)
        self.assertTrue(all(e.status == "N/A" for e in wrist_audio))
        for source in (ego, right, left):
            stem = source.stem
            self.assertTrue(source.with_name(f"{stem}_camera_left_field1.csv").is_file())
            self.assertTrue(source.with_name(f"{stem}_imu_log_time.csv").is_file())
        rediscovered, rediscovery_error = core.discover_parts(self.root, input_mode="multi")
        self.assertFalse(rediscovery_error)
        self.assertEqual(len(rediscovered), 1)
        self.assertTrue(rediscovered[0]["_multi_device"])

    def test_broken_mcap_is_explicit_session_error(self):
        for recording in (
                "AK7J8640088-MCAP-20261015_150306_396",
                "BM13864000K-MCAP-20261015_150306_392"):
            directory = self.root / recording
            directory.mkdir()
            (directory / f"{recording}.mcap").write_bytes(b"broken")

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertEqual(core.analyze_part(parts[0]).business_status, "ERROR")

    def test_android_mp4_near_start_times_pair_and_keep_device_local_imu(self):
        base = 1_792_047_786_400_000
        _ego_dir, ego_cameras, ego_imu = self.create_android_mp4(
            "AZEL764006P", 70, "EGO", "2026-10-15T10:32:10.171",
            ("left", "right"), base)
        _right_dir, right_cameras, right_imu = self.create_android_mp4(
            "BM1H864003T", 46, "EGO", "2026-10-15T10:32:10.106",
            ("left",), base + 10_000)
        _left_dir, left_cameras, left_imu = self.create_android_mp4(
            "BM2H864001K", 67, "EGO", "2026-10-15T10:32:10.108",
            ("left",), base + 20_000)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        part = parts[0]
        self.assertTrue(part["_multi_device"])
        expected_sources = {
            **{path: "EGO" for path in [*ego_cameras, ego_imu]},
            **{path: "WristCam-R" for path in [*right_cameras, right_imu]},
            **{path: "WristCam-L" for path in [*left_cameras, left_imu]},
        }
        self.assertEqual(part["device_name_by_source"], expected_sources)

        result = core.analyze_part(part)
        self.assertEqual(list(result.cameras),
                         ["left_rgb", "right_rgb", "wrist_left", "wrist_right"])
        self.assertEqual(set(result.imu_by_device),
                         {"EGO", "WristCam-L", "WristCam-R"})
        self.assertEqual(result.camera_device_by_role["left_rgb"], "EGO")
        self.assertEqual(result.camera_device_by_role["right_rgb"], "EGO")
        self.assertEqual(result.camera_device_by_role["wrist_left"], "WristCam-L")
        self.assertEqual(result.camera_device_by_role["wrist_right"], "WristCam-R")
        self.assertTrue(all(sync.max_diff_us == 0
                            for sync in result.imu_sync.values()))

    def test_android_mp4_start_time_spread_below_one_second_pairs(self):
        base = 1_792_047_786_400_000
        self.create_android_mp4(
            "AZEL764006P", 0, "EGO", "2026-10-15T10:32:10.000",
            ("left", "right"), base)
        self.create_android_mp4(
            "BM1H864003T", 999, "WristCam-R", "2026-10-15T10:32:10.999",
            ("left",), base)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0]["_multi_device"])

    def test_explicit_mp4_parent_does_not_depend_on_start_time_window(self):
        base = 1_792_047_786_400_000
        self.create_android_mp4(
            "AZEL764006P", 0, "EGO", "2026-10-15T10:32:10.000",
            ("left", "right"), base)
        self.create_android_mp4(
            "BM1H864003T", 999, "WristCam-R", "2026-10-15T10:32:11.000",
            ("left",), base)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0]["_multi_device"])
        self.assertIn("directory=", parts[0]["session_info"]["basis"])

    def test_azl_four_camera_structure_confirms_ego4b_despite_legacy_name(self):
        base = 1_792_047_786_400_000
        self.create_android_mp4(
            "AZL98610043", 0, "xiaohei_0911", "2026-10-15T10:32:10.000",
            ("left", "right", "side_left", "side_right"), base)
        self.create_android_mp4(
            "BM1H864003T", 1, "WristCam-R", "2026-10-15T10:32:10.001",
            ("color",), base)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0]["_multi_device"])
        self.assertIn("EGO-4B", set(parts[0]["device_name_by_source"].values()))

    def test_azl_without_complete_four_camera_structure_is_not_ego4b(self):
        base = 1_792_047_786_400_000
        self.create_android_mp4(
            "AZL98610043", 0, "xiaohei_0911", "2026-10-15T10:32:10.000",
            ("left", "right", "side_left"), base)
        self.create_android_mp4(
            "BM1H864003T", 1, "WristCam-R", "2026-10-15T10:32:10.001",
            ("color",), base)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertNotIn("EGO-4B", parts[0]["device_name_by_source"].values())

    def test_four_camera_legacy_name_without_azl_serial_is_not_ego4b(self):
        base = 1_792_047_786_400_000
        self.create_android_mp4(
            "OTHER610043", 0, "xiaohei_0911", "2026-10-15T10:32:10.000",
            ("left", "right", "side_left", "side_right"), base)
        self.create_android_mp4(
            "BM1H864003T", 1, "WristCam-R", "2026-10-15T10:32:10.001",
            ("color",), base)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertNotIn("EGO-4B", parts[0]["device_name_by_source"].values())

    def test_ego4b_and_wrist_mp4_keep_main_identity_and_local_imu(self):
        base = 1_792_047_786_400_000
        self.create_android_mp4(
            "AZLV961006K", 70, "EGO-4B", "2026-10-15T10:32:10.070",
            ("left", "right", "side_left", "side_right"), base)
        self.create_android_mp4(
            "BM1H864003T", 46, "WristCam-R", "2026-10-15T10:32:10.046",
            ("color",), base + 10_000)
        self.create_android_mp4(
            "BM2H864001K", 67, "WristCam-L", "2026-10-15T10:32:10.067",
            ("color",), base + 20_000)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        result = core.analyze_part(parts[0])
        self.assertEqual(list(result.cameras), [
            "left_rgb", "right_rgb", "side_left", "side_right",
            "wrist_left", "wrist_right",
        ])
        self.assertEqual(set(result.imu_by_device),
                         {"EGO-4B", "WristCam-L", "WristCam-R"})
        self.assertEqual(result.camera_device_by_role["side_left"], "EGO-4B")
        self.assertEqual(result.camera_device_by_role["side_right"], "EGO-4B")
        self.assertTrue(all(sync.max_diff_us == 0
                            for sync in result.imu_sync.values()))

    def test_ego4b_and_two_umi_mp4_pair_by_product_and_near_start_time(self):
        base = 1_792_047_786_400_000
        self.create_android_mp4(
            "AZLV961006K", 70, "EGO-4B", "2026-10-15T10:32:10.070",
            ("left", "right", "side_left", "side_right"), base)
        self.create_android_mp4(
            "BF7M96000B1", 46, "UMI", "2026-10-15T10:32:10.046",
            ("color", "left", "right"), base + 10_000)
        self.create_android_mp4(
            "YANXIAO12345", 67, "UMI", "2026-10-15T10:32:10.067",
            ("color", "left", "right"), base + 20_000)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        result = core.analyze_part(parts[0])
        self.assertEqual(set(result.imu_by_device), {
            "EGO-4B", "UMI[BF7M96000B1]", "UMI[YANXIAO12345]",
        })
        self.assertEqual(set(result.camera_device_by_role.values()), {
            "EGO-4B", "UMI[BF7M96000B1]", "UMI[YANXIAO12345]",
        })
        self.assertTrue(all(sync.max_diff_us == 0
                            for sync in result.imu_sync.values()))

    def test_ego4b_and_two_umi_mcap_use_camera_and_grip_product_identity(self):
        main = self.create_android_mcap(
            "AZLV961006K", 70,
            ("/camera/left", "/camera/right",
             "/camera/side_left", "/camera/side_right"), 2000)
        first = self.create_android_mcap(
            "BF7M96000B1", 46,
            ("/camera/color", "/camera/left", "/camera/right"), 0,
            with_grip=True)
        second = self.create_android_mcap(
            "YANXIAO12345", 67,
            ("/camera/color", "/camera/left", "/camera/right"), 1000,
            with_grip=True)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]["device_name_by_source"], {
            main: "EGO-4B",
            first: "UMI[BF7M96000B1]",
            second: "UMI[YANXIAO12345]",
        })
        result = core.analyze_part(parts[0])
        self.assertEqual(set(result.imu_by_device), {
            "EGO-4B", "UMI[BF7M96000B1]", "UMI[YANXIAO12345]",
        })
        self.assertEqual(set(result.grip_by_device),
                         {"UMI[BF7M96000B1]", "UMI[YANXIAO12345]"})

    def test_ego4b_and_wrist_mcap_keep_four_camera_main_identity(self):
        main = self.create_android_mcap(
            "AZLV961006K", 70,
            ("/camera/left", "/camera/right",
             "/camera/side_left", "/camera/side_right"), 2000)
        right = self.create_android_mcap(
            "BM1H864003T", 46, ("/camera/color",), 0)
        left = self.create_android_mcap(
            "BM2H864001K", 67, ("/camera/color",), 1000)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]["device_name_by_source"], {
            main: "EGO-4B", right: "WristCam-R", left: "WristCam-L",
        })
        result = core.analyze_part(parts[0])
        self.assertEqual(list(result.cameras), [
            "left_rgb", "right_rgb", "side_left", "side_right",
            "wrist_left", "wrist_right",
        ])
        self.assertEqual(set(result.imu_by_device),
                         {"EGO-4B", "WristCam-L", "WristCam-R"})

    def test_android_mcap_start_time_spread_below_one_second_pairs(self):
        main = self.create_android_mcap(
            "AZLV961006K", 0,
            ("/camera/left", "/camera/right",
             "/camera/side_left", "/camera/side_right"), 0)
        right = self.create_android_mcap(
            "BM1H864003T", 999, ("/camera/color",), 999_999)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertEqual(set(parts[0]["mcaps"]), {main, right})
        self.assertTrue(parts[0]["_multi_device"])

    def test_explicit_mcap_parent_does_not_depend_on_start_time_window(self):
        self.create_android_mcap(
            "AZLV961006K", 0,
            ("/camera/left", "/camera/right",
             "/camera/side_left", "/camera/side_right"), 0)
        self.create_android_mcap(
            "BM1H864003T", 999, ("/camera/color",), 1_000_000)

        # 用户明确选择多设备后，目录组合不使用包名时间窗口。
        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertTrue(parts[0]["_multi_device"])
        self.assertIn("directory=", parts[0]["session_info"]["basis"])

    def test_ios_mp4_shared_recording_group_is_high_priority_session_identity(self):
        base = 1_792_033_490_944_355
        self.create_android_mp4(
            "AK8896100DT", 7, "EGO", "2026-10-15T03:04:50.008Z",
            ("left", "right"), base, capture="20261015_110450",
            recording_group_id="shared-ios-session")
        self.create_android_mp4(
            "BM179610050", 985, "WristCam-R", "2026-10-15T03:04:49.986Z",
            ("color",), base + 10_000, capture="20261015_110449",
            recording_group_id="shared-ios-session")
        self.create_android_mp4(
            "BM24961007V", 952, "WristCam-L", "2026-10-15T03:04:49.955Z",
            ("color",), base + 20_000, capture="20261015_110449",
            recording_group_id="shared-ios-session")

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        result = core.analyze_part(parts[0])
        self.assertTrue(result.multi_device)
        self.assertEqual(list(result.cameras),
                         ["left_rgb", "right_rgb", "wrist_left", "wrist_right"])
        self.assertEqual(set(result.imu_by_device),
                         {"EGO", "WristCam-L", "WristCam-R"})
        self.assertTrue(all(sync.max_diff_us == 0
                            for sync in result.imu_sync.values()))

    def test_ios_mcap_shared_recording_group_overrides_capture_time_heuristic(self):
        group_id = "shared-ios-mcap-session"
        ego = self.create_android_mcap(
            "AK8896100DT", 7, ("/camera/left", "/camera/right"), 400_000,
            capture="20261015_110450", recording_group_id=group_id)
        right = self.create_android_mcap(
            "BM179610050", 985, ("/camera/color",), 0,
            capture="20261015_110449", recording_group_id=group_id)
        left = self.create_android_mcap(
            "BM24961007V", 952, ("/camera/color",), 200_000,
            capture="20261015_110449", recording_group_id=group_id)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 1)
        self.assertEqual(set(parts[0]["mcaps"]), {ego, right, left})
        self.assertEqual(
            parts[0]["device_name_by_source"],
            {ego: "EGO", right: "WristCam-R", left: "WristCam-L"},
        )

    def test_high_confidence_group_conflict_blocks_near_time_mp4_pairing(self):
        base = 1_792_047_786_400_000
        self.create_android_mp4(
            "AZEL764006P", 0, "EGO", "2026-10-15T10:32:10.000",
            ("left", "right"), base, recording_group_id="group-a")
        self.create_android_mp4(
            "BM1H864003T", 1, "WristCam-R", "2026-10-15T10:32:10.001",
            ("left",), base, recording_group_id="group-b")

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(not part.get("_multi_device") for part in parts))

    def test_high_confidence_uuid_conflict_blocks_near_time_mp4_pairing(self):
        base = 1_792_047_786_400_000
        self.create_android_mp4(
            "AZEL764006P", 0, "EGO", "2026-10-15T10:32:10.000",
            ("left", "right"), base, recording_uuid="recording-a")
        self.create_android_mp4(
            "BM1H864003T", 1, "WristCam-R", "2026-10-15T10:32:10.001",
            ("left",), base, recording_uuid="recording-b")

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(not part.get("_multi_device") for part in parts))

    def test_high_confidence_group_conflict_blocks_mcap_time_pairing(self):
        self.create_android_mcap(
            "AK8896100DT", 7, ("/camera/left", "/camera/right"), 1000,
            recording_group_id="group-a")
        self.create_android_mcap(
            "BM179610050", 8, ("/camera/color",), 0,
            recording_group_id="group-b")

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(not part.get("_multi_device") for part in parts))

    def _write_camera_mcap(self, path, base, frames=3):
        with path.open("wb") as stream:
            writer = Writer(stream)
            writer.start()
            schema = writer.register_schema("foxglove.CompressedVideo", "protobuf", b"")
            camera = writer.register_channel("/camera/left", "protobuf", schema)
            for index in range(frames):
                ts = base + index * 33333
                writer.add_message(camera, ts * 1000,
                                   self.strict_camera_message("/camera/left", ts), ts * 1000)
            writer.finish()

    def test_corrupt_mcap_metadata_warns_without_blocking_intact_parts(self):
        # 单设备多 part：part0002 容器损坏。其元数据读取失败应降级为告警，
        # 不升级为设备级错误；完好 part0001 仍能确定会话身份并继续分析。
        device = self.root / "EGO-4B_AZL001_20261112_211003"
        device.mkdir()
        (device / "meta_device.json").write_text(json.dumps({
            "device": {"name": "EGO-4B", "serial_number": "AZL001"},
            "recording": {"uuid": "session-uuid", "start_time": "2026-11-12T21:10:03"},
        }), encoding="utf-8")
        p1 = device / "part0001"; p1.mkdir()
        self._write_camera_mcap(p1 / "EGO-4B_AZL001_20261112_211003_part0001.mcap",
                                1_792_047_786_400_000)
        p2 = device / "part0002"; p2.mkdir()
        (p2 / "EGO-4B_AZL001_20261112_211003_part0002.mcap").write_bytes(
            b"\x89MCAP0\r\n" + b"\xff" * 256)

        parts, error = core.discover_parts(self.root, input_mode="multi")

        self.assertFalse(error)
        self.assertEqual(len(parts), 2)
        good = next(p for p in parts if p["name"].endswith("part0001"))
        # 损坏文件的元数据失败只作告警，不进入 session_error，不阻断完好分段。
        self.assertNotIn("MCAP会话元数据读取失败", good.get("session_error", ""))
        self.assertTrue(any("MCAP会话元数据读取失败" in w and "仅该文件受影响" in w
                            for w in good["session_info"]["warnings"]))
        result = core.analyze_part(good)
        self.assertNotIn("MCAP会话元数据读取失败", result.error or "")
        self.assertTrue(result.cameras, "完好分段应正常提取相机数据")


if __name__ == "__main__":
    unittest.main()
