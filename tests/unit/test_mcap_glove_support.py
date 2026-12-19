"""MCAP metadata and D3B glove stream contract tests."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from mcap.writer import IndexType, Writer
from ego_checker.app.analyzer import _check_glove_streams, analyze_part
from ego_checker.data.mcap import _parse_glove_message, extract_mcap_sensor_timestamps
from ego_checker.data.mcap_metadata import read_mcap_metadata
from tests.fixtures.glove_mcap_fixture import glove_message
from tests.fixtures.raw_image_fixture import RAW_IMAGE_SCHEMA, blob, raw_image_message


class McapGloveSupportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / "build")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write_mcap(self, *, attachment=None, info_metadata=None, glove=True):
        path = self.root / "record.mcap"
        with path.open("wb") as stream:
            writer = Writer(stream, use_statistics=True, use_summary_offsets=True,
                            repeat_channels=True, repeat_schemas=True,
                            index_types=IndexType.ALL)
            writer.start()
            camera_schema = writer.register_schema(
                "foxglove.RawImage", "protobuf", RAW_IMAGE_SCHEMA)
            camera = writer.register_channel("/camera/depth", "protobuf", camera_schema)
            writer.add_message(camera, 1, raw_image_message(1_000_000), 1, sequence=0)
            imu_schema = writer.register_schema("sensors.imu", "protobuf", b"schema")
            imu_channel = writer.register_channel("/imu", "protobuf", imu_schema)
            imu_ts = bytes((10, 4, 8, 1, 16, 0))
            writer.add_message(imu_channel, 1, imu_ts, 1, sequence=1)
            if glove:
                glove_schema = writer.register_schema("ego.GloveImu", "protobuf", b"schema")
                left = writer.register_channel("/glove/L/imu", "protobuf", glove_schema)
                right = writer.register_channel("/glove/R/imu", "protobuf", glove_schema)
                messages = [
                    (left, glove_message(1_000_100, board_id=1, node_id=1,
                                         sensor_type=0, valid=0, status=0)),
                    (left, glove_message(1_010_100, board_id=1, node_id=13,
                                         sensor_type=1, valid=1, status=0)),
                    (right, glove_message(1_000_100, board_id=2, node_id=1,
                                          sensor_type=0, valid=0, status=0)),
                    (right, glove_message(1_010_100, board_id=2, node_id=13,
                                          sensor_type=1, valid=1, status=0)),
                ]
                for index, (channel, payload) in enumerate(messages, 2):
                    writer.add_message(channel, index, payload, index, sequence=index)
            if info_metadata is not None:
                schema = writer.register_schema("ego.Metadata", "protobuf", b"schema")
                channel = writer.register_channel("/info/metadata", "protobuf", schema)
                encoded = json.dumps(info_metadata, separators=(",", ":")).encode()
                payload = blob(1, encoded)
                writer.add_message(channel, 10, payload, 10, sequence=10)
            if attachment is not None:
                writer.add_attachment(10, 10, "meta_record.json", "application/json",
                                      json.dumps(attachment).encode())
            writer.finish()
        return path

    def metadata(self):
        return {
            "device": {"name": "EGO-D3B", "serial_number": "SN", "firmware_version": "1.1.3"},
            "files": {}, "recording": {"uuid": "r", "start_time": "s", "end_time": "e"},
            "statistics": {},
            "streams": {"imu": {"enabled": True, "accel_enabled": True,
                                  "accel_sample_rate_hz": 500, "gyro_enabled": True,
                                  "gyro_sample_rate_hz": 500, "mag_enabled": True,
                                  "mag_sample_rate_hz": 500}},
            "timebase": {"clock_source": "d", "precision": "us", "unit": "us"},
            "glove": {"enabled": True, "written_left": 1, "written_right": 1,
                      "force_written_left": 1, "force_written_right": 1},
        }

    def test_attachment_metadata_is_read_without_sidecar(self):
        metadata = self.metadata()
        path = self.write_mcap(attachment=metadata)
        actual, source = read_mcap_metadata(path)
        self.assertEqual(actual, metadata)
        self.assertIn("#attachment:meta_record.json", source)

    def test_info_metadata_fallback(self):
        metadata = self.metadata()
        path = self.write_mcap(info_metadata=metadata, glove=False)
        actual, source = read_mcap_metadata(path)
        self.assertEqual(actual, metadata)
        self.assertTrue(source.endswith("#/info/metadata"))

    def test_meta_attachment_is_ambiguous_on_multiple_matching_records(self):
        path = self.write_mcap(attachment=self.metadata())
        from mcap.writer import IndexType, Writer
        duplicate = self.root / "duplicate.mcap"
        with duplicate.open("wb") as stream:
            writer = Writer(stream, use_statistics=True, use_summary_offsets=True,
                            repeat_channels=True, repeat_schemas=True,
                            index_types=IndexType.ALL)
            writer.start()
            writer.add_attachment(1, 1, "meta_one.json", "application/json",
                                  json.dumps(self.metadata()).encode())
            writer.add_attachment(2, 2, "meta_two.json", "application/json",
                                  json.dumps(self.metadata()).encode())
            writer.finish()
        with self.assertRaisesRegex(ValueError, "不唯一"):
            read_mcap_metadata(duplicate)

    def test_node_id_selects_task_and_status_does_not_gate(self):
        imu = _parse_glove_message(glove_message(
            1_000_000, node_id=1, sensor_type=0, valid=0, status=0), "/glove/L/imu")
        force = _parse_glove_message(glove_message(
            1_000_000, node_id=13, sensor_type=1, valid=1, status=0), "/glove/L/imu")
        self.assertEqual((imu["task"], imu["expected_sensor_type"]), ("imu", 0))
        self.assertEqual((force["task"], force["expected_sensor_type"]), ("force", 1))
        self.assertEqual(imu["valid"], 0)

    def test_extractor_keeps_glove_out_of_body_imu_and_source_readonly(self):
        path = self.write_mcap(attachment=self.metadata())
        original = path.read_bytes()
        cameras, imu, _grip = extract_mcap_sensor_timestamps(path)
        self.assertEqual(len(imu), 1)
        self.assertEqual(len(imu.glove_streams), 4)
        self.assertEqual({stream["sensor"] for stream in imu.glove_streams}, {"imu", "force"})
        self.assertEqual(imu.topic_counts["/imu"], 1)
        self.assertEqual(imu.topic_counts["/glove/L/imu"], 2)
        self.assertEqual(imu.topic_counts["/glove/R/imu"], 2)
        self.assertEqual(cameras["depth"], [1_000_000])
        self.assertEqual(path.read_bytes(), original)

    def test_unknown_node_is_reported_without_crashing_extraction(self):
        parsed = _parse_glove_message(
            glove_message(1_000_000, node_id=99, sensor_type=0), "/glove/L/imu")
        self.assertEqual("unknown", parsed["task"])
        self.assertIsNone(parsed["expected_sensor_type"])
        stream = {"side": "L", "sensor": "unknown", "node_id": 99,
                  "channel": "/glove/L/imu", "timestamps": [100, 200],
                  "usb_seq_values": [4, 8], "sync_count_values": [1, 2],
                  "sensor_type_values": {0}, "sensor_type_mismatches": 0,
                  "valid_values": {0}, "force_invalid": 0}
        summaries, checks = _check_glove_streams([stream], {})
        self.assertEqual(summaries[0]["node_status"], "FAIL")
        self.assertTrue(any(item["status"] == "FAIL" for item in checks))

    def test_force_valid_and_sensor_task_mismatch_fail_but_status_is_ignored(self):
        force = {"side": "L", "sensor": "force", "node_id": 13,
                 "channel": "/glove/L/imu", "timestamps": [100, 200],
                 "usb_seq_values": [4, 8], "sync_count_values": [1, 2],
                 "sensor_type_values": {1}, "sensor_type_mismatches": 0,
                 "valid_values": {0}, "force_invalid": 2}
        imu = {"side": "L", "sensor": "imu", "node_id": 1,
               "channel": "/glove/L/imu", "timestamps": [100, 200],
               "usb_seq_values": [4, 8], "sync_count_values": [1, 2],
               "sensor_type_values": {0}, "sensor_type_mismatches": 0,
               "valid_values": {0}, "force_invalid": 0}
        summaries, checks = _check_glove_streams([force, imu], {})
        self.assertEqual(summaries[0]["task_status"], "FAIL")
        self.assertEqual(summaries[1]["task_status"], "PASS")
        self.assertTrue(any(item["status"] == "FAIL" for item in checks))

    def test_sequence_gap_is_suspected_not_hard_failure(self):
        stream = {"side": "L", "sensor": "imu", "node_id": 1,
                  "channel": "/glove/L/imu", "timestamps": [100, 200, 300, 400],
                  "usb_seq_values": [4, 8, 16, 20],
                  "sync_count_values": [1, 2, 4, 5],
                  "sensor_type_values": {0}, "sensor_type_mismatches": 0,
                  "valid_values": {0}, "force_invalid": 0}
        summaries, checks = _check_glove_streams([stream], {})
        self.assertEqual(summaries[0]["usb_seq_gaps"], 1)
        self.assertEqual(summaries[0]["sync_count_gaps"], 1)
        self.assertEqual(summaries[0]["sequence_status"], "SUSPECTED")
        self.assertEqual(summaries[0]["node_status"], "SUSPECTED")
        self.assertTrue(any(item["status"] == "SUSPECTED" for item in checks))

    def test_duplicate_timestamp_is_a_failure(self):
        stream = {"side": "L", "sensor": "imu", "node_id": 1,
                  "channel": "/glove/L/imu", "timestamps": [100, 100, 200],
                  "usb_seq_values": [4, 8, 12],
                  "sync_count_values": [1, 2, 3],
                  "sensor_type_values": {0}, "sensor_type_mismatches": 0,
                  "valid_values": {0}, "force_invalid": 0}
        summaries, checks = _check_glove_streams([stream], {})
        self.assertEqual(summaries[0]["timing_status"], "FAIL")
        self.assertEqual(summaries[0]["node_status"], "FAIL")
        self.assertTrue(any(item["status"] == "FAIL" for item in checks))

    def test_multi_device_session_reports_device_tagged_glove(self):
        path = self.write_mcap(attachment=self.metadata())
        result = analyze_part({
            "name": "session", "path": self.root, "_multi_device": True,
            "mcaps": [path], "cameras": {}, "imu": [], "extra": {},
            "camera_entries": [], "device_dirs": [self.root],
        }, {"adaptive_thresholds": True})
        self.assertEqual(4, len(result.glove_streams))
        self.assertTrue(all(item["report_summary"]["device"] == "record"
                            for item in result.glove_streams))
        self.assertTrue(all(item["device"] == "record" for item in result.glove_checks))
        self.assertIn("record", result.device_metadata_by_device)

    def test_analyze_part_reports_glove_and_writes_no_glove_csv(self):
        path = self.write_mcap(attachment=self.metadata())
        result = analyze_part({
            "name": "record", "path": self.root, "cameras": {}, "imu": [],
            "extra": {}, "mcap": path,
        }, {})
        self.assertFalse(result.error)
        self.assertEqual(result.firmware, "1.1.3")
        self.assertEqual(result.imu_frequency_hz, 500)
        self.assertEqual(len(result.glove_streams), 4)
        self.assertTrue(any(item["sensor"] == "force" for item in result.glove_checks))
        self.assertTrue(all(item["status"] == "PASS"
                            for item in result.glove_checks
                            if item["sensor"] in ("imu", "force", "total")))
        self.assertEqual(list(self.root.glob("*_glove_*.csv")), [])


if __name__ == "__main__":
    unittest.main()
