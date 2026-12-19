"""iOS directory-only segment identifiers and auxiliary CSVs."""
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from ego_checker.app.analyzer import analyze_part
from ego_checker.data.discovery import discover_parts, _csv_source_kind
from ego_checker.domain.identity import _part_token_of
from ego_checker.analysis.context import _imu_segment_identity, _cam_segment_identity
from ego_checker.reporting.outputs import generate_html, generate_result_csv


class IosSegmentedSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "Joint_3"
        self.root.mkdir()
        self.base = 1793166517359744

    def fixture(self, parts=2, group="same-group"):
        for serial, device, roles in (("AK8M96100GG", "EGO", ("left", "right")),
                                      ("BM2H8640023", "WristCam-L", ("color",)),
                                      ("BM13864001F", "WristCam-R", ("color",))):
            directory = self.root / f"{serial}-H264-20261028_134836_858"
            directory.mkdir()
            prefix = (serial if device == "EGO" else device + "_" + serial) + "_20261028_134836"
            (directory / f"meta_{prefix}.json").write_text(json.dumps({
                "device": {"name": device, "serial_number": serial},
                "session": {"recording_group_id": group},
                "recording": {"start_time": "2026-10-28T05:48:36.859Z"},
            }), encoding="utf-8")
            (directory / f"{prefix}_summary.csv").write_text("stream,frames_written\nCOLOR,2\n")
            for n in range(1, parts + 1):
                part = directory / f"part_{n:03d}"
                part.mkdir()
                start = self.base + (n-1)*66666
                for role in roles:
                    with (part / f"{prefix}_camera_{role}_pts.csv").open("w", newline="") as f:
                        writer = csv.writer(f)
                        writer.writerow(["device_timestamp_us", "presentation_time_us"])
                        writer.writerows([(start, 0), (start+33333, 33333)])
                for sensor in ("accel", "gyro"):
                    with (part / f"{prefix}_{sensor}_imu.csv").open("w", newline="") as f:
                        writer = csv.writer(f)
                        writer.writerow(["timestamp_us", "x", "y", "z"])
                        writer.writerows((start+i*1000, 0, 0, 0) for i in range(67))
                (part / f"{prefix}_summary.csv").write_text("stream,frames_written\nCOLOR,2\n")

    def test_real_ios_layout_keeps_four_cameras_in_each_of_fourteen_parts(self):
        self.fixture(parts=14)
        parts, error = discover_parts(self.root, input_mode="multi")
        self.assertFalse(error)
        self.assertEqual(14, len(parts))
        self.assertEqual([f"part{n:03d}" for n in range(1,15)], [p["name"] for p in parts])
        for part in parts:
            self.assertTrue(part["_multi_device"])
            self.assertEqual(4, len(part["camera_entries"]))
            self.assertTrue(all(len(files)==1 for role, files in part["camera_entries"]))
            self.assertEqual(6, len(part["imu"]))
            self.assertEqual(1, len({p.parent.name for p in part["imu"]}))
        results = [analyze_part(p, {"adaptive_thresholds": True}) for p in parts]
        for i, result in enumerate(results):
            self.assertFalse(result.error)
            self.assertEqual(4, len(result.cameras))
            self.assertEqual({2}, {c.count for c in result.cameras.values()})
            self.assertEqual({self.base+i*66666}, {c.timestamps[0] for c in result.cameras.values()})
            self.assertEqual({"EGO", "WristCam-L", "WristCam-R"}, set(result.camera_device_by_role.values()))

    def test_summary_is_not_a_camera_but_invalid_required_camera_is_retained(self):
        self.assertIsNone(_csv_source_kind(Path("WristCam-L_SN_summary.csv")))
        self.assertIsNone(_csv_source_kind(Path("WristCam-R_SN_summary.csv")))
        self.assertEqual("camera", _csv_source_kind(Path("WristCam-L_SN_camera_color_pts.csv")))

    def test_directory_only_identity_supports_boundary_matching(self):
        part = {"name": "part_002", "path": self.root/"part_002",
                "cameras": {"left_rgb": [self.root/"part_002"/"EGO_camera_left_pts.csv"]},
                "imu": [self.root/"part_002"/"EGO_imu.csv"], "mcap": None}
        self.assertEqual("part002", _part_token_of(part))
        self.assertEqual(2, _imu_segment_identity(part)[1])
        self.assertEqual(2, _cam_segment_identity(part)[1])

    def test_same_device_camera_collision_is_an_explicit_error(self):
        self.fixture(parts=1)
        parts, _ = discover_parts(self.root, input_mode="multi")
        part = parts[0]
        # Two declared sources for the very same camera must not overwrite each other.
        entry = part["camera_entries"][0]
        part["camera_entries"].append(entry)
        result = analyze_part(part, {})
        self.assertIn("相机来源冲突", result.error)
        self.assertIn(str(entry[1][0]), result.error)
        self.assertEqual("ERROR", result.business_status)
        self.assertFalse(result.imu_sync)
        html = generate_html([result], self.root/"report.html", self.root).read_text(encoding="utf-8")
        self.assertIn("相机来源冲突", html)
        output = generate_result_csv([result], self.root/"result.csv")
        with output.open(encoding="utf-8-sig", newline="") as f:
            row = next(csv.DictReader(f))
        self.assertIn("相机来源冲突", row["业务结论"])
        self.assertFalse(any(value.startswith("PASS") for value in row.values()))

    def test_multiple_files_in_one_camera_entry_cannot_be_concatenated(self):
        self.fixture(parts=1)
        parts, _ = discover_parts(self.root, input_mode="multi")
        part = parts[0]
        role, files = part["camera_entries"][0]
        other = files[0].with_name("another_camera_left_pts.csv")
        other.write_bytes(files[0].read_bytes())
        part["device_name_by_source"][other] = part["device_name_by_source"][files[0]]
        files.append(other)
        result = analyze_part(part, {})
        self.assertIn("相机来源冲突", result.error)
        self.assertIn(str(other), result.error)

    def test_conflicting_group_ids_are_not_merged(self):
        self.fixture(parts=2)
        path = next(self.root.glob("BM138*/meta*.json"))
        data = json.loads(path.read_text())
        data["session"]["recording_group_id"] = "different-group"
        path.write_text(json.dumps(data))
        parts, error = discover_parts(self.root, input_mode="multi")
        self.assertFalse(error)
        self.assertEqual(4, len(parts))
        self.assertEqual(2, sum(bool(p.get("_multi_device")) for p in parts))
        self.assertTrue(all(len(p["device_dirs"]) == 2 for p in parts if p.get("_multi_device")))

    def test_missing_device_segment_does_not_borrow_other_segment(self):
        self.fixture(parts=2)
        directory = next(self.root.glob("BM138*/part_002"))
        # Move this generated fixture outside discovery; no source recordings are changed.
        directory.rename(directory.with_name(".missing_part_002"))
        parts, error = discover_parts(self.root, input_mode="multi")
        self.assertFalse(error)
        self.assertEqual(2, len(parts))
        self.assertEqual(4, len(parts[0]["camera_entries"]))
        self.assertEqual(3, len(parts[1]["camera_entries"]))
        self.assertTrue(all(p.parent.name=="part_002" for p in parts[1]["imu"]))

        self.assertIn("缺少设备分段", parts[1]["session_error"])
        self.assertEqual(analyze_part(parts[1]).business_status, "ERROR")


if __name__ == "__main__":
    unittest.main()
