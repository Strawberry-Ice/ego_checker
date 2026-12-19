"""IMU nearest-neighbor details must point back to the source CSV row."""
from pathlib import Path
import json
import sys
import tempfile
import unittest


_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / "src"), str(_REPOSITORY)]

from ego_checker.app.analyzer import analyze_part
from ego_checker.reporting.outputs import detail_rows


class ImuSyncSourceRowTests(unittest.TestCase):
    def test_duplicate_sensor_rows_resolve_to_original_imu_data_row(self):
        base = 1_793_146_439_000_000
        with tempfile.TemporaryDirectory(prefix="imu-sync-source-row-") as temporary:
            root = Path(temporary)
            camera = root / "EGO_camera_left_part0001_pts.csv"
            camera.write_text(
                "timestamp_us\n"
                f"{base + 2_400}\n"
                f"{base + 6_400}\n",
                encoding="utf-8",
            )
            imu = root / "EGO_imu_part0001.csv"
            imu.write_text(
                "timestamp_us,x,y,z,type\n"
                f"{base},0,0,0,accel\n"
                f"{base},0,0,0,gyro\n"
                f"{base + 1_000},0,0,0,accel\n"
                f"{base + 1_000},0,0,0,gyro\n"
                f"{base + 5_000},0,0,0,accel\n"
                f"{base + 5_000},0,0,0,gyro\n",
                encoding="utf-8",
            )
            (root / "meta_EGO.json").write_text(json.dumps({
                "streams": {"imu": {
                    "accel_enabled": True, "accel_sample_rate_hz": 1000,
                    "gyro_enabled": True, "gyro_sample_rate_hz": 1000,
                    "file": imu.name,
                }}
            }), encoding="utf-8")
            part = {
                "name": "part0001",
                "path": root,
                "cameras": {"left_rgb": [camera]},
                "imu": [imu],
                "extra": {},
                "mcap": None,
            }

            result = analyze_part(part)
            abnormal = result.imu_sync["left_rgb"].abnormal[0]

            self.assertEqual(base + 1_000, abnormal.ts_b)
            # timestamp base+1000 is the third data row (zero-based index 2),
            # not index 1 in the sorted/deduplicated timestamp pool.
            self.assertEqual(2, abnormal.b_row_index)
            self.assertEqual(4, abnormal.b_csv_line)
            _title, headers, rows = detail_rows(
                ("imu_sync", (result.imu_sync["left_rgb"], "left_rgb")))
            self.assertEqual("IMU行号", headers[3])
            self.assertEqual(1, rows[0][0])
            self.assertEqual(3, rows[0][3])
            self.assertEqual(base + 2_400, rows[0][1])


if __name__ == "__main__":
    unittest.main()
