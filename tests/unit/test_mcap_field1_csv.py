"""MCAP 旁路时间戳 CSV：字段1默认文件、可选三列SEI对照与输入发现隔离。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ego_checker.app.analyzer import _save_mcap_sensor_timelines, _save_mcap_timeline
from ego_checker.data.discovery import _csv_source_kind
from ego_checker.data.mcap import (ImuTimeline, TIMESTAMP_BASIS_FIELD1,
                                   TIMESTAMP_BASIS_LOG_TIME,
                                   TIMESTAMP_BASIS_TEXT,
                                   basis_file_token,
                                   save_mcap_stream_field1_csv,
                                   save_mcap_stream_sei_comparison_csv,
                                   save_mcap_stream_timestamp_csv)
from ego_checker.domain.models import PartResult


class McapField1CsvTests(unittest.TestCase):
    def test_field1_csv_name_and_content_keep_source_order(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_part0001.mcap"
            mcap.write_bytes(b"source")
            output = save_mcap_stream_field1_csv(
                mcap, "left_rgb", [100, 100, 200])

            self.assertEqual(
                output,
                mcap.with_name("EGO-D3B_part0001_camera_left_field1.csv"))
            self.assertEqual(output.read_text(encoding="utf-8").splitlines(), [
                "frame_index,timestamp_us", "1,100", "2,100", "3,200",
            ])
            self.assertIsNone(_csv_source_kind(output))
            self.assertFalse(output.with_name(f"{output.name}.tmp").exists())

    def test_depth_field1_csv_uses_depth_export_name(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_depth_part0001.mcap"
            mcap.write_bytes(b"source")
            output = save_mcap_stream_field1_csv(mcap, "depth", [10, 20])

            self.assertEqual(
                output,
                mcap.with_name("EGO-D3B_depth_part0001_depth_field1.csv"))
            self.assertIsNone(_csv_source_kind(output))

    def test_basis_token_names_the_field_actually_read(self):
        self.assertEqual(basis_file_token({TIMESTAMP_BASIS_FIELD1}), "field1")
        self.assertEqual(basis_file_token({TIMESTAMP_BASIS_TEXT}), "timestamp_us")
        self.assertEqual(basis_file_token({TIMESTAMP_BASIS_LOG_TIME}), "log_time")
        self.assertEqual(basis_file_token(
            {TIMESTAMP_BASIS_FIELD1, TIMESTAMP_BASIS_LOG_TIME}), "mixed")
        self.assertEqual(basis_file_token(()), "empty")

    def test_sensor_timeline_file_uses_basis_token_and_mcap_sibling_rule(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_part0001.mcap"
            mcap.write_bytes(b"source")
            output = save_mcap_stream_timestamp_csv(
                mcap, "imu", [1, 2], "log_time")

            self.assertEqual(
                output, mcap.with_name("EGO-D3B_part0001_imu_log_time.csv"))
            self.assertIsNone(
                _csv_source_kind(output, {"ego-d3b_part0001"}))
            # 没有同目录 MCAP 证据时不能把真实 IMU 输入误判为派生文件。
            self.assertEqual(_csv_source_kind(output), "imu")

    def test_camera_streams_write_field1_only_and_sensor_files_use_basis(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_part0001.mcap"
            mcap.write_bytes(b"source")
            result = PartResult(name="part0001", path=Path(directory))
            imu = ImuTimeline()
            imu.extend([30, 31])
            imu.timestamp_bases.add(TIMESTAMP_BASIS_FIELD1)
            grip = ImuTimeline()
            grip.extend([40])
            grip.timestamp_bases.add(TIMESTAMP_BASIS_TEXT)

            _save_mcap_sensor_timelines(
                result, mcap, {"left_rgb": [10, 20]}, imu, grip,
                {"left_rgb": [11, 20]})

            self.assertFalse(result.error)
            self.assertTrue((mcap.parent / "EGO-D3B_part0001_camera_left_field1.csv").is_file())
            self.assertFalse((mcap.parent / "EGO-D3B_part0001_camera_left_sei.csv").exists())
            self.assertTrue((mcap.parent / "EGO-D3B_part0001_imu_field1.csv").is_file())
            self.assertFalse((mcap.parent / "EGO-D3B_part0001_imu_sei.csv").exists())
            self.assertTrue((mcap.parent / "EGO-D3B_part0001_grip_timestamp_us.csv").is_file())
            self.assertFalse((mcap.parent / "EGO-D3B_part0001_grip_sei.csv").exists())
            self.assertEqual(result.mcap_sei_comparisons, [dict(
                mcap=str(mcap), stream="left_rgb",
                timestamps=[10, 20], sei=[11, 20])])

    def test_depth_timeline_writes_field1_and_keeps_comparison_for_export(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_depth_part0001.mcap"
            mcap.write_bytes(b"source")
            result = PartResult(name="part0001", path=Path(directory))

            _save_mcap_timeline(result, mcap, "depth", [10, 20], field1=True,
                                sei_timestamps=[10, 25])

            self.assertFalse(result.error)
            self.assertTrue((mcap.parent / "EGO-D3B_depth_part0001_depth_field1.csv").is_file())
            self.assertFalse((mcap.parent / "EGO-D3B_depth_part0001_depth_sei.csv").exists())
            self.assertEqual(result.mcap_sei_comparisons[0]["stream"], "depth")

    def test_field1_export_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_part0001.mcap"
            mcap.write_bytes(b"source")
            result = PartResult(name="part0001", path=Path(directory))

            with patch(
                    "ego_checker.app.analyzer.save_mcap_stream_field1_csv",
                    side_effect=PermissionError("injected field1 failure")):
                _save_mcap_timeline(result, mcap, "left_rgb", [10, 20], field1=True)

            self.assertIn("EGO-D3B_part0001.mcap/left_rgb", result.error)
            self.assertIn("injected field1 failure", result.error)


class McapSeiComparisonCsvTests(unittest.TestCase):
    def test_comparison_csv_has_field1_sei_and_delta(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_part0001.mcap"
            mcap.write_bytes(b"source")
            output = save_mcap_stream_sei_comparison_csv(
                mcap, "left_rgb", [1_790_000_000_000_000, 1_790_000_000_033_333],
                [1_790_000_000_000_080, 1_790_000_000_033_333])

            self.assertEqual(
                output,
                mcap.with_name("EGO-D3B_part0001_camera_left_sei.csv"))
            self.assertEqual(output.read_text(encoding="utf-8").splitlines(), [
                "frame_index,timestamp_us,sei_timestamp_us,delta_us",
                "1,1790000000000000,1790000000000080,80",
                "2,1790000000033333,1790000000033333,0",
            ])
            self.assertIsNone(_csv_source_kind(output))
            self.assertFalse(output.with_name(f"{output.name}.tmp").exists())

    def test_missing_sei_keeps_row_and_leaves_delta_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_depth_part0001.mcap"
            mcap.write_bytes(b"source")
            output = save_mcap_stream_sei_comparison_csv(
                mcap, "depth", [100, 200], [None, 250])

            self.assertEqual(output.read_text(encoding="utf-8").splitlines(), [
                "frame_index,timestamp_us,sei_timestamp_us,delta_us",
                "1,100,,",
                "2,200,250,50",
            ])

    def test_axis_length_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            mcap = Path(directory) / "EGO-D3B_part0001.mcap"
            mcap.write_bytes(b"source")
            with self.assertRaisesRegex(ValueError, "长度不一致"):
                save_mcap_stream_sei_comparison_csv(
                    mcap, "left_rgb", [100, 200], [100])


if __name__ == "__main__":
    unittest.main()