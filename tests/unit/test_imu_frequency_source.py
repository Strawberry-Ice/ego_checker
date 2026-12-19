"""IMU rates prefer recording JSON and otherwise use rounded timestamp spacing."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from ego_checker.app.analyzer import _record_imu_frequency, _run_checks, analyze_part
from ego_checker.data.imu_frequency import resolve_imu_frequency
from ego_checker.domain.models import CameraData, PartResult


class ImuFrequencySourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.part = self.root / "recording" / "part0001"
        self.part.mkdir(parents=True)
        self.imu = self.part / "device_imu_part0001.csv"
        self.imu.write_text("timestamp_us\n1000000\n1001000\n1002000\n", encoding="utf-8")

    def write_meta(self, accel=500, gyro=500):
        path = self.part.parent / "meta_device.json"
        path.write_text(json.dumps({"streams": {"imu": {
            "enabled": True, "accel_enabled": True, "accel_sample_rate_hz": accel,
            "gyro_enabled": True, "gyro_sample_rate_hz": gyro,
            "file": "part0001/device_imu_part0001.csv",
        }}}), encoding="utf-8")
        return path

    def test_metadata_rate_has_priority_over_timestamp_spacing(self):
        meta = self.write_meta(500, 500)
        result = resolve_imu_frequency(self.imu, [1_000_000, 1_001_000])
        self.assertEqual(result.rate_hz, 500)
        self.assertIn(str(meta), result.source)

    def test_calib_recording_json_supplies_theoretical_rate(self):
        calib = self.part.parent / "calib"
        calib.mkdir()
        meta = calib / "meta_device.json"
        meta.write_text(json.dumps({"streams": {"imu": {
            "accel_enabled": True, "accel_sample_rate_hz": 1000,
            "gyro_enabled": True, "gyro_sample_rate_hz": 1000,
            "segments": [{"file": self.imu.name}],
        }}}), encoding="utf-8")
        result = resolve_imu_frequency(
            self.imu, [1_000_000, 1_000_985, 1_001_970])
        self.assertEqual(result.rate_hz, 1000)
        self.assertIn(str(meta), result.source)

    def test_recording_root_json_precedes_calib_copy(self):
        direct = self.write_meta(500, 500)
        calib = self.part.parent / "calib"
        calib.mkdir()
        (calib / "meta_device.json").write_text(json.dumps({"streams": {"imu": {
            "accel_sample_rate_hz": 1000, "gyro_sample_rate_hz": 1000,
            "file": self.imu.name,
        }}}), encoding="utf-8")
        result = resolve_imu_frequency(self.imu, [1_000_000, 1_001_000])
        self.assertEqual(result.rate_hz, 500)
        self.assertIn(str(direct), result.source)

    def test_calibration_yaml_is_not_recording_frequency_configuration(self):
        config = self.part.parent / "device_params_imu_1600x1200.yaml"
        config.write_text("imu0:\n   update_rate: 400 # Hz\n", encoding="utf-8")
        result = resolve_imu_frequency(self.imu, [1_000_000, 1_001_000])
        self.assertEqual(result.rate_hz, 1000)
        self.assertIn("时间戳间隔计算", result.source)

    def test_matching_json_without_frequency_is_not_hidden_by_timestamps(self):
        (self.part.parent / "meta_device.json").write_text(
            json.dumps({"streams": {"imu": {"enabled": True}}}), encoding="utf-8")
        result = resolve_imu_frequency(self.imu, [1_000_000, 1_001_000])
        self.assertIsNone(result.rate_hz)
        self.assertIn("JSON", result.error)

    def test_missing_json_uses_rounded_timestamp_spacing(self):
        result = resolve_imu_frequency(
            self.imu, [1_000_000, 1_002_004, 1_004_006])
        self.assertEqual(result.rate_hz, 500)
        self.assertIn("±15Hz", result.source)

    def test_timestamp_rate_snaps_at_inclusive_fifteen_hz_boundary(self):
        result = resolve_imu_frequency(
            self.imu, [1_000_000, 1_000_985, 1_001_970])
        self.assertEqual(result.rate_hz, 1000)
        self.assertIn("实测=1015Hz", result.source)

    def test_timestamp_rate_outside_fifteen_hz_is_not_guessed(self):
        result = resolve_imu_frequency(
            self.imu, [1_000_000, 1_000_984, 1_001_968])
        self.assertEqual(result.rate_hz, 1016)
        self.assertIn("最终=1016Hz", result.source)

    def test_timestamp_sensor_rates_must_round_to_the_same_frequency(self):
        class TimestampSequences(list):
            pass
        timestamps = TimestampSequences()
        timestamps.source_sequences = [
            [1_000_000, 1_001_000, 1_002_000],
            [1_000_000, 1_002_000, 1_004_000],
        ]
        result = resolve_imu_frequency(self.imu, timestamps)
        self.assertIsNone(result.rate_hz)
        self.assertIn("频率冲突", result.error)

    def test_foreign_metadata_is_not_used_for_source(self):
        (self.part.parent / "meta_OTHER.json").write_text(json.dumps({
            "streams": {"imu": {
                "accel_sample_rate_hz": 500, "gyro_sample_rate_hz": 500,
                "file": "OTHER_imu.csv",
            }}
        }), encoding="utf-8")
        result = resolve_imu_frequency(self.imu, [1_000_000, 1_004_000])
        self.assertEqual(result.rate_hz, 250)
        self.assertIn("时间戳间隔计算", result.source)

    def test_conflicting_metadata_is_error_not_timestamp_or_config_fallback(self):
        self.write_meta(500, 1000)
        result = resolve_imu_frequency(self.imu, [1_000_000, 1_001_000])
        self.assertIsNone(result.rate_hz)
        self.assertIn("频率冲突", result.error)

    def test_analysis_uses_declared_rate_for_drop_period(self):
        meta = self.write_meta(500, 500)
        camera = self.part / "device_camera_left_part0001_pts.csv"
        camera.write_text("timestamp_us\n1000000\n1033333\n", encoding="utf-8")
        # Actual timestamp spacing is 1 ms, but the declared 500 Hz rate must set
        # the theoretical period to 2 ms and the 1.5x drop threshold to 3 ms.
        result = analyze_part({
            "name": "part0001", "path": self.part,
            "cameras": {"left_rgb": [camera]}, "imu": [self.imu],
            "extra": {}, "mcap": None,
        }, {"adaptive_thresholds": True})
        self.assertEqual(result.imu_frequency_hz, 500)
        self.assertIn(str(meta), result.imu_frequency_source)
        self.assertEqual(result.imu_drop.threshold_us, 3000)
        self.assertEqual(result.imu_sync["left_rgb"].threshold_us, 2000)

    def test_multi_device_rates_stay_with_their_own_metadata(self):
        result = PartResult(name="part0001", path=self.root, multi_device=True)
        base = 1_790_000_000_000_000
        for device, rate in (("EGO", 500), ("WristCam-R", 1000)):
            directory = self.root / device
            directory.mkdir()
            source = directory / f"{device}_imu.csv"
            source.write_text("timestamp_us\n", encoding="utf-8")
            (directory / f"meta_{device}.json").write_text(json.dumps({
                "streams": {"imu": {
                    "accel_enabled": True, "accel_sample_rate_hz": rate,
                    "gyro_enabled": True, "gyro_sample_rate_hz": rate,
                    "file": source.name,
                }}
            }), encoding="utf-8")
            timestamps = [base + index * 1000 for index in range(20)]
            _record_imu_frequency(result, source, timestamps, device)
            result.imu_by_device[device] = timestamps
            result.imu_drop_sources_by_device[device] = [timestamps]
            role = "left_rgb" if device == "EGO" else "wrist_right"
            result.cameras[role] = CameraData(
                role, role, self.root / f"{role}.csv", [base, base + 10_000], [0, 1], 2)
            result.camera_device_by_role[role] = device
        result.imu = sorted(timestamp for values in result.imu_by_device.values()
                            for timestamp in values)
        _run_checks(result, {"adaptive_thresholds": True})
        self.assertEqual(result.imu_frequency_hz_by_device,
                         {"EGO": 500, "WristCam-R": 1000})
        self.assertEqual(result.imu_drop_by_device["EGO"].threshold_us, 3000)
        self.assertEqual(result.imu_drop_by_device["WristCam-R"].threshold_us, 1500)
        self.assertEqual(result.imu_sync["left_rgb"].threshold_us, 2000)
        self.assertEqual(result.imu_sync["wrist_right"].threshold_us, 1000)


if __name__ == "__main__":
    unittest.main()
