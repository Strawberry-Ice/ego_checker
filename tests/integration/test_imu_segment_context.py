"""分段边界匹配使用真实相邻样本，并保留缺样、跨会话及阈值异常。"""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import csv
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import ego_checker.app.api as core
import ego_checker.reporting.outputs as report


class ImuSegmentContextTests(unittest.TestCase):
    base = 1790952400014073

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def part(self, number, camera, imu, *, session="session", serial="SN_A", flat=False):
        directory = self.root / session
        if not flat:
            directory /= f"part{number:04d}"
        directory.mkdir(parents=True, exist_ok=True)
        prefix = f"EGO_{serial}_20261002_214239"
        for role, delta in (("left", 0), ("right", -7)):
            path = directory / f"{prefix}_camera_{role}_part{number:04d}_pts.csv"
            with path.open("w") as f:
                f.write("timestamp_us\n")
                f.writelines(f"{t + delta}\n" for t in camera)
        path = directory / f"{prefix}_imu_part{number:04d}.csv"
        with path.open("w") as f:
            f.write("timestamp_us,x,y,z,type\n")
            for t in imu:
                f.write(f"{t},0,0,0,accel\n{t},0,0,0,gyro\n")
        return directory

    def pair(self, *, previous_number=64, previous_session="session",
             previous_serial="SN_A", flat=False, previous_offset=-29):
        b = self.base
        self.part(previous_number, [b-66666, b-33333],
                  range(b-67000+previous_offset, b+previous_offset+1, 1000),
                  session=previous_session, serial=previous_serial, flat=flat)
        return self.part(65, [b, b+33333], range(b+1017, b+35000, 1000), flat=flat)

    def analyze(self, root=None, options=None):
        results, error = core.run_analysis(root or self.root, options)
        self.assertFalse(error)
        return results

    def current(self, **kwargs):
        return next(r for r in self.analyze(**kwargs) if "0065" in r.name)

    def test_reproduces_real_first_frame_without_changing_stored_imu(self):
        directory = self.pair()
        standalone = self.analyze(directory)[0]
        self.assertEqual(standalone.imu_sync["left_rgb"].max_diff_us, 1017)
        self.assertFalse(standalone.imu_sync["right_rgb"].passed)
        combined = self.current()
        self.assertTrue(all(v.passed for v in combined.imu_sync.values()))
        self.assertEqual(combined.imu, standalone.imu)
        self.assertEqual(combined.imu_drop, standalone.imu_drop)
        self.assertEqual(combined.frame_count, standalone.frame_count)
        self.assertEqual(combined.imu_sync_context["previous"].timestamp_us, self.base-29)
        self.assertEqual(combined.over_frames_by_check["imu_sync_left_rgb"], [])

    def test_next_segment_supplies_tail_nearest_sample(self):
        b = self.base
        self.part(65, [b+700, b+34033], range(b+17, b+33018, 1000))
        self.part(66, [b+67360, b+100693], range(b+34063, b+102000, 1000))
        r = self.current()
        self.assertTrue(all(v.passed for v in r.imu_sync.values()))
        self.assertEqual(r.imu_sync_context["next"].timestamp_us, b+34063)

    def test_neighbor_supplies_whole_tail_window_not_only_first_sample(self):
        b = self.base
        self.part(65, [b, b+10000, b+20000, b+30000], range(b-500, b+10500, 1000))
        self.part(66, [b+40000, b+50000], range(b+10500, b+52000, 1000))
        r = self.current()
        self.assertTrue(r.imu_sync["left_rgb"].passed)
        self.assertGreater(len(r.imu_sync_context["next"].timestamps_us), 10)
        self.assertEqual(r.imu_sync_context["next"].row_indices[0], 0)
        # 原始序列保留口径只在全量驻留模式成立；流式模式释放后仅留边界样本。
        full = next(x for x in self.analyze(options={"stream_release": False})
                    if "0065" in x.name)
        self.assertEqual(len(full.imu), 22)  # Both accel and gyro records retained.

    def test_previous_context_is_always_a_suffix_and_reports_source_rows(self):
        b = self.base
        previous_imu = list(range(b-67000, b+50001, 1000))
        current_imu = list(range(b+51000, b+80001, 1000))
        self.part(64, [b-66666, b-33333], previous_imu)
        self.part(65, [b, b+10000], current_imu)
        r = self.current()
        sample = r.imu_sync_context["previous"]
        self.assertEqual(sample.timestamps_us[-1], previous_imu[-1])
        source_lines = sample.source.read_text().splitlines()[1:]
        expected = [next(i for i, line in enumerate(source_lines)
                         if line.split(",")[0] == str(t))
                    for t in sample.timestamps_us]
        self.assertEqual(sample.row_indices, expected)
        self.assertEqual(sample.row_indices[-1], 2 * (len(previous_imu) - 1))

    def test_independent_imu_files_are_not_a_concatenated_source_clock(self):
        directory = self.pair()
        parts, error = core.discover_parts(directory)
        self.assertFalse(error)
        source = parts[0]["imu"][0]
        other = directory / "separate_gyro.csv"
        other.write_text(source.read_text())
        parts[0]["imu"].append(other)
        self.assertTrue(core.analyze_part(parts[0]).imu_order_valid)
        rows = other.read_text().splitlines()
        other.write_text("\n".join([rows[0]] + list(reversed(rows[1:]))) + "\n")
        self.assertFalse(core.analyze_part(parts[0]).imu_order_valid)

    def test_gap_inside_borrowed_window_is_not_bridged(self):
        b = self.base
        self.part(65, [b, b+10000, b+20000, b+30000], range(b-500, b+10500, 1000))
        self.part(66, [b+40000, b+50000],
                  [t for t in range(b+10500, b+52000, 1000) if not b+18000 < t < b+22000])
        r = self.current()
        self.assertFalse(r.imu_sync["left_rgb"].passed)
        self.assertNotIn("next", r.imu_sync_context)

    def test_same_directory_numbered_files_are_supported(self):
        self.pair(flat=True)
        self.assertTrue(self.current().imu_sync["left_rgb"].passed)

    def test_other_session_is_not_a_neighbor(self):
        self.pair(previous_session="other_session")
        self.assertFalse(self.current().imu_sync["left_rgb"].passed)

    def test_different_serial_is_not_a_neighbor(self):
        self.pair(previous_serial="SN_B")
        self.assertFalse(self.current().imu_sync["left_rgb"].passed)

    def test_missing_part_is_not_bridged(self):
        self.pair(previous_number=63)
        self.assertFalse(self.current().imu_sync["left_rgb"].passed)

    def test_overlapping_or_reset_timestamps_are_not_bridged(self):
        self.pair(previous_offset=1018)
        self.assertFalse(self.current().imu_sync["left_rgb"].passed)

    def test_real_gap_at_boundary_remains_failed(self):
        self.pair(previous_offset=-4029)
        self.assertFalse(self.current().imu_sync["left_rgb"].passed)

    def test_real_gap_inside_part_remains_failed(self):
        self.pair()
        b = self.base
        self.part(65, [b, b+33333],
                  [t for t in range(b+1017, b+38000, 1000) if abs(t-(b+33333))>2000])
        r = self.current()
        self.assertFalse(r.imu_sync["left_rgb"].passed)
        self.assertFalse(r.checks["imu_drop"])
        self.assertEqual([a.row_index for a in r.imu_sync["left_rgb"].abnormal], [1])

    def test_custom_threshold_is_not_relaxed(self):
        self.pair()
        r = self.current(options={"imu_sync_ms": 0.1})
        self.assertFalse(r.imu_sync["left_rgb"].passed)
        self.assertEqual(r.imu_sync["left_rgb"].threshold_us, 100)

    def test_broken_neighbor_does_not_supply_context(self):
        self.pair()
        for path in (self.root/"session"/"part0064").glob("*camera*.csv"):
            path.write_text("timestamp_us\ninvalid\n")
        self.assertFalse(self.current().imu_sync["left_rgb"].passed)

    def test_rechecking_without_neighbor_restores_local_failure(self):
        self.pair()
        parts, error = core.discover_parts(self.root)
        self.assertFalse(error)
        results = self.analyze()
        core.apply_imu_segment_context(parts[-1:], results[-1:])
        self.assertFalse(results[-1].imu_sync["left_rgb"].passed)
        self.assertEqual(results[-1].imu_sync_context, {})

    def test_mcap_segments_use_the_same_boundary_rule(self):
        b = self.base
        sources = {}
        for n, cs, its in ((64, [b-66666, b-33333], range(b-67029, b-28, 1000)),
                           (65, [b, b+33333], range(b+1017, b+35000, 1000))):
            directory = self.root/"session"/f"part{n:04d}"
            directory.mkdir(parents=True)
            path = directory/f"EGO_SN_A_part{n:04d}.mcap"
            path.touch()
            sources[path] = ({"left_rgb": cs, "right_rgb": [t-7 for t in cs]}, list(its))
        with patch("ego_checker.media.video.extract_mcap_sensor_timestamps",
                   side_effect=lambda p, *, isolate_camera_errors=False: (*sources[p], [])):
            r = self.current()
        self.assertTrue(r.imu_sync["left_rgb"].passed)
        self.assertEqual(r.imu_sync_context["previous"].source.suffix, ".mcap")

    def test_reports_identify_cross_part_evidence(self):
        self.pair()
        results = self.analyze()
        csv_path = report.generate_result_csv(results, self.root/"result.csv")
        with csv_path.open(encoding="utf-8-sig") as f:
            row = next(row for row in csv.DictReader(f) if row["Part数据名称"] == "part0065")
        self.assertTrue(row["IMU与左目同步"].startswith("PASS"))
        self.assertNotIn("IMU同步跨段参考", row)
        html = report.generate_html(
            results, self.root/"report.html", self.root
        ).read_text(encoding="utf-8")
        self.assertNotIn("IMU同步跨段参考", html)
        self.assertIn("跨段样本来源", html)
        self.assertIn("相机时间戳(µs)", html)
        self.assertIn("IMU时间戳(µs)", html)
        # 现行报告以“前一段/后一段 + 源分段名”标识相邻连续分段来源。
        self.assertIn("前一段", html)
        self.assertIn("part0064", html)
        current = next(r for r in results if r.name == "part0065")
        columns = report.ReportColumns(results)
        imu_index = columns.headers().index("IMU与左目同步")
        blocks = report.detail_blocks(columns.row_details(current)[imu_index])
        title, headers, rows = next(block for block in blocks if block[0] == "跨段样本来源")
        self.assertEqual(title, "跨段样本来源")
        self.assertIn("相机时间戳(µs)", headers)
        self.assertIn("IMU时间戳(µs)", headers)
        self.assertIn("当前Part相机行号", headers)
        self.assertIn("源IMU数据行号(1基)", headers)
        self.assertEqual(len(headers), len(rows[0]))
        self.assertEqual(rows[0][headers.index("源分段")], "part0064")
        self.assertEqual(rows[0][headers.index("IMU时间戳(µs)")], self.base-29)
        source = current.imu_sync_context["previous"].source
        lines = source.read_text().splitlines()
        expected = next(i for i, line in enumerate(lines)
                        if line.split(",")[0] == str(self.base-29))
        self.assertEqual(rows[0][headers.index("源IMU数据行号(1基)")], expected)
        self.assertEqual(rows[0][headers.index("当前Part相机行号")], 1)

    def test_unused_neighbor_candidate_is_not_reported(self):
        b = self.base
        self.part(64, [b-66666, b-33333], range(b-67029, b-28, 1000))
        self.part(65, [b+500, b+33833], range(b+17, b+35000, 1000))
        results = self.analyze()
        current = next(r for r in results if r.name == "part0065")
        self.assertFalse(current.imu_sync_context)
        self.assertFalse(current.imu_sync["left_rgb"].context_matches)
        columns = report.ReportColumns(results)
        imu_index = columns.headers().index("IMU与左目同步")
        blocks = report.detail_blocks(columns.row_details(current)[imu_index])
        self.assertNotIn("跨段样本来源", [block[0] for block in blocks])

    def test_gui_and_cli_share_the_corrected_results(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        import ego_checker.ui.window as fsync_gui
        app = QApplication.instance() or QApplication([])
        self.pair()
        done, failed = [], []
        counts = []
        worker = fsync_gui.AnalysisWorker(str(self.root), str(self.root/"output"), {}, {})
        worker.done.connect(lambda *args: done.append(args))
        worker.failed.connect(failed.append)
        worker.part_counts.connect(lambda *event: counts.append(event))
        worker.run()
        self.assertFalse(failed)
        self.assertEqual(len(done), 1)
        self.assertEqual([r.checks for r in done[0][0]], [r.checks for r in self.analyze()])
        self.assertTrue(done[0][0][1].imu_sync["left_rgb"].passed)
        self.assertIn((2, 2, 1, 1), counts)
        self.assertEqual((2, 2, 2, 0), counts[-1])


if __name__ == "__main__":
    unittest.main()
