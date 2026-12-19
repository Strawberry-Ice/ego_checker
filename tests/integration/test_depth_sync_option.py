"""Depth synchronization opt-out must survive analysis, context and reporting."""
from pathlib import Path
import sys
import tempfile
import unittest

from mcap.writer import Writer

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from ego_checker.app.analyzer import analyze_part
from ego_checker.analysis.context import apply_cam_segment_context
from ego_checker.reporting.columns import ReportColumns
from ego_checker.reporting.outputs import generate_html
from tests.fixtures.raw_image_fixture import RAW_IMAGE_SCHEMA, raw_image_message


class DepthSyncOptionTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / "build" / "depth_sync_tests"
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def part(self, number=0, *, depth_offset=0, depth_rgb_offset=None, fish_offset=0,
             roles=("left_rgb", "right_rgb", "up_rgb", "depth", "depth_rgb")):
        directory = self.root / f"part{number:04d}"
        directory.mkdir(exist_ok=True)
        cameras = {}
        for role in roles:
            offset = depth_offset if role in ("depth", "depth_rgb") else 0
            if role == "depth_rgb" and depth_rgb_offset is not None:
                offset = depth_rgb_offset
            if role == "right_rgb":
                offset += fish_offset
            path = directory / f"{role}_pts.csv"
            path.write_text("timestamp_us\n" + "".join(
                f"{1_700_000_000_000_000 + (number * 12 + i) * 33333 + offset}\n"
                for i in range(12)), encoding="utf-8")
            cameras[role] = [path]
        return dict(name=directory.name, path=directory, cameras=cameras, imu=[], extra={})

    def assert_depth_skipped(self, result):
        self.assertEqual({"depth_rgb", "fisheye"}, set(result.cam_sync_groups))
        self.assertEqual({"depth_rgb", "left_rgb", "right_rgb", "up_rgb"}, set(result.cam_sync))
        self.assertNotIn("cam_sync_depth", result.checks)
        self.assertNotIn("cam_sync_group_depth", result.checks)
        self.assertNotIn("cam_sync_depth", result.over_frames_by_check)
        self.assertEqual(result.cam_sync["depth_rgb"].passed,
                         result.checks["cam_sync_group_depth_rgb"])
        columns = ReportColumns([result])
        cells = dict(zip(columns.headers(), columns.row_cells(result)))
        details = dict(zip(columns.headers(), columns.row_details(result)))
        self.assertEqual("未测试（用户关闭）", cells["Depth与另外四目同步"])
        self.assertIsNone(details["Depth与另外四目同步"])
        self.assertTrue(cells[columns.depth_rgb_sync_label].startswith(
            "PASS" if result.cam_sync["depth_rgb"].passed else "FAIL"))
        self.assertIn("不含Depth", cells[columns.depth_rgb_sync_label])
        self.assertEqual(36, result.cam_sync["depth_rgb"].matched_frames)

    def test_default_and_explicit_enable_keep_depth_failures(self):
        part = self.part(depth_offset=6000)
        for options in ({}, {"depth_sync": True}):
            with self.subTest(options=options):
                result = analyze_part(part, options)
                self.assertFalse(result.checks["cam_sync_group_depth"])
                self.assertFalse(result.checks["cam_sync_group_depth_rgb"])
                self.assertTrue(result.checks["cam_sync_group_fisheye"])
                self.assertEqual("FAIL", result.business_status)

    def test_disable_excludes_only_depth_sync_and_preserves_sources(self):
        part = self.part(depth_offset=6000)
        originals = {p: p.read_bytes() for paths in part["cameras"].values() for p in paths}
        result = analyze_part(part, {"depth_sync": False})
        self.assert_depth_skipped(result)
        self.assertEqual("FAIL", result.business_status)
        self.assertFalse(result.checks["cam_sync_group_depth_rgb"])
        columns = ReportColumns([result])
        details = dict(zip(columns.headers(), columns.row_details(result)))
        self.assertIsNotNone(details[columns.depth_rgb_sync_label])
        for role in ("depth", "depth_rgb"):
            self.assertIn(role, result.intervals)
            self.assertIn(role, result.rgb_drop)
        self.assertIn("frame_count_depth", result.checks)
        report = generate_html([result], self.root / "report.html", self.root,
                               {"depth_sync": False})
        content = report.read_text(encoding="utf-8")
        self.assertIn("未测试（用户关闭）", content)
        self.assertIn("Depth RGB与鱼眼三目同步", content)
        self.assertIn("不含 Depth", content)
        self.assertNotIn("Depth RGB与另外四目同步", content)
        self.assertTrue(all(p.read_bytes() == data for p, data in originals.items()))

    def test_disabled_depth_sync_does_not_hide_fisheye_failure(self):
        result = analyze_part(self.part(fish_offset=2000), {"depth_sync": False})
        self.assert_depth_skipped(result)
        self.assertFalse(result.checks["cam_sync_group_fisheye"])
        self.assertEqual("FAIL", result.business_status)

    def test_segment_context_keeps_depth_disabled(self):
        parts = [self.part(i, depth_offset=6000) for i in range(2)]
        results = [analyze_part(part, {"depth_sync": False}) for part in parts]
        apply_cam_segment_context(parts, results, {"depth_sync": False})
        for result in results:
            self.assert_depth_skipped(result)
            self.assertFalse(result.checks["cam_sync_group_depth_rgb"])
            self.assertEqual("FAIL", result.business_status)

    def test_disabled_depth_keeps_normal_depth_rgb_checks(self):
        result = analyze_part(self.part(), {"depth_sync": False})
        self.assert_depth_skipped(result)
        self.assertTrue(result.checks["cam_sync_group_depth_rgb"])
        self.assertEqual("PASS", result.business_status)

    def test_depth_rgb_excludes_depth_when_switch_is_off(self):
        result = analyze_part(self.part(depth_offset=6000, depth_rgb_offset=0),
                              {"depth_sync": False})
        self.assert_depth_skipped(result)
        sync = result.cam_sync["depth_rgb"]
        self.assertTrue(sync.passed)
        self.assertFalse(sync.abnormal)
        self.assertEqual(36, sync.matched_frames)

    def test_depth_rgb_includes_depth_when_switch_is_on(self):
        part = self.part(depth_offset=6000, depth_rgb_offset=0)
        for options in ({}, {"depth_sync": True}):
            with self.subTest(options=options):
                result = analyze_part(part, options)
                sync = result.cam_sync["depth_rgb"]
                self.assertFalse(sync.passed)
                self.assertEqual({"depth"}, {frame.b_role for frame in sync.abnormal})
                self.assertEqual(48, sync.matched_frames)

    def test_mixed_report_retains_each_parts_actual_comparison_scope(self):
        enabled = analyze_part(self.part(0, depth_offset=6000, depth_rgb_offset=0))
        disabled = analyze_part(self.part(1, depth_offset=6000, depth_rgb_offset=0),
                                {"depth_sync": False})
        columns = ReportColumns([enabled, disabled])
        self.assertEqual("Depth RGB与其它相机同步", columns.depth_rgb_sync_label)
        cells = [dict(zip(columns.headers(), columns.row_cells(result)))
                 for result in (enabled, disabled)]
        self.assertTrue(cells[0][columns.depth_rgb_sync_label].startswith("FAIL"))
        self.assertNotIn("不含Depth", cells[0][columns.depth_rgb_sync_label])
        self.assertTrue(cells[1][columns.depth_rgb_sync_label].startswith("PASS"))
        self.assertIn("不含Depth", cells[1][columns.depth_rgb_sync_label])
        report = generate_html([enabled, disabled], self.root / "mixed.html", self.root)
        self.assertIn("按各分段开关设置", report.read_text(encoding="utf-8"))

    def test_depth_rgb_only_input_is_unaffected_by_depth_switch(self):
        part = self.part(roles=("left_rgb", "right_rgb", "depth_rgb"))
        enabled = analyze_part(part)
        disabled = analyze_part(part, {"depth_sync": False})
        self.assertEqual(enabled.checks, disabled.checks)
        self.assertIn("depth_rgb", disabled.cam_sync)

    def test_depth_rgb_excludes_adjacent_depth_samples_when_switch_is_off(self):
        parts = [self.part(i) for i in range(2)]
        base = 1_700_000_000_000_000
        for part, indexes in zip(parts, (range(11), range(11, 24))):
            part["cameras"]["depth"][0].write_text(
                "timestamp_us\n" + "".join(f"{base + i * 33333}\n" for i in indexes),
                encoding="utf-8")
        results = [analyze_part(part, {"depth_sync": False}) for part in parts]
        self.assertTrue(results[0].checks["cam_sync_group_depth_rgb"])
        apply_cam_segment_context(parts, results, {"depth_sync": False})
        for result in results:
            self.assert_depth_skipped(result)
            self.assertTrue(result.checks["cam_sync_group_depth_rgb"])
        matches = results[0].cam_sync["depth_rgb"].context_matches
        self.assertFalse(matches)
        self.assertFalse(results[0].cam_sync_context)

    def test_depth_rgb_still_uses_adjacent_rgb_samples_when_switch_is_off(self):
        parts = [self.part(i) for i in range(2)]
        base = 1_700_000_000_000_000
        for part, indexes in zip(parts, (range(11), range(11, 24))):
            part["cameras"]["left_rgb"][0].write_text(
                "timestamp_us\n" + "".join(f"{base + i * 33333}\n" for i in indexes),
                encoding="utf-8")
        results = [analyze_part(part, {"depth_sync": False}) for part in parts]
        self.assertFalse(results[0].checks["cam_sync_group_depth_rgb"])
        apply_cam_segment_context(parts, results, {"depth_sync": False})
        for result in results:
            self.assert_depth_skipped(result)
            self.assertTrue(result.checks["cam_sync_group_depth_rgb"])
        matches = results[0].cam_sync["depth_rgb"].context_matches
        self.assertEqual({"left_rgb"}, {frame.b_role for frame in matches})
        self.assertIn("next", results[0].cam_sync_context)

    def test_fisheye_boundary_compensation_still_executes_when_depth_is_disabled(self):
        parts = [self.part(i) for i in range(2)]
        base = 1_700_000_000_000_000
        for part, indexes in zip(parts, (range(11), range(11, 24))):
            part["cameras"]["right_rgb"][0].write_text(
                "timestamp_us\n" + "".join(f"{base + i * 33333}\n" for i in indexes),
                encoding="utf-8")
        results = [analyze_part(part, {"depth_sync": False}) for part in parts]
        self.assertTrue(all(not r.checks["cam_sync_group_fisheye"] for r in results))
        # The result records the run's selection; omitted context options cannot re-enable it.
        apply_cam_segment_context(parts, results)
        for result in results:
            self.assert_depth_skipped(result)
            self.assertTrue(result.checks["cam_sync_group_fisheye"])
            self.assertTrue(result.cam_sync_context)

    def test_mcap_depth_source_uses_same_switch_in_single_and_multi_entry(self):
        part = self.part(depth_offset=6000)
        path = self.root / "depth.mcap"
        with path.open("wb") as stream:
            writer = Writer(stream)
            writer.start()
            schema = writer.register_schema("foxglove.RawImage", "protobuf", RAW_IMAGE_SCHEMA)
            channel = writer.register_channel("/camera/depth", "protobuf", schema)
            for i in range(12):
                packet = raw_image_message(1_700_000_000_006_000 + i * 33333)
                writer.add_message(channel, 123, packet, 456)
            writer.finish()
        original = path.read_bytes()
        part["cameras"]["depth"] = [path]
        for multi in (False, True):
            with self.subTest(multi=multi):
                result = analyze_part(dict(part, _multi_device=multi), {"depth_sync": False})
                self.assertFalse(result.error)
                self.assert_depth_skipped(result)
                self.assertIn("depth", result.intervals)
        self.assertEqual(original, path.read_bytes())

    def test_disabled_depth_does_not_hide_source_read_errors(self):
        part = self.part()
        part["cameras"]["depth"][0].write_text("timestamp_us\ninvalid\n", encoding="utf-8")
        result = analyze_part(part, {"depth_sync": False})
        self.assertEqual("ERROR", result.business_status)
        columns = ReportColumns([result])
        cells = dict(zip(columns.headers(), columns.row_cells(result)))
        self.assertEqual("未测试（用户关闭）", cells["Depth与另外四目同步"])
        self.assertTrue(cells[columns.depth_rgb_sync_label].startswith("PASS"))
        self.assertTrue(result.checks["cam_sync_group_depth_rgb"])
        self.assertTrue(result.checks["cam_sync_group_fisheye"])

    def test_disabled_partial_depth_input_keeps_rgb_sync(self):
        result = analyze_part(self.part(depth_offset=6000,
            roles=("left_rgb", "right_rgb", "depth")), {"depth_sync": False})
        self.assertEqual({"left_rgb", "right_rgb"}, set(result.cam_sync))
        self.assertNotIn("cam_sync_depth", result.checks)

    def test_disabled_partial_depth_cannot_relax_adaptive_rgb_threshold(self):
        part = self.part(fish_offset=2000, roles=("left_rgb", "right_rgb", "depth"))
        result = analyze_part(part, {"depth_sync": False, "adaptive_thresholds": True})
        self.assertEqual({1000}, {sync.threshold_us for sync in result.cam_sync.values()})
        self.assertTrue(all(not sync.passed for sync in result.cam_sync.values()))

    def test_rgb_only_input_has_same_checks_with_either_setting(self):
        part = self.part(roles=("left_rgb", "right_rgb", "up_rgb"))
        enabled = analyze_part(part, {})
        disabled = analyze_part(part, {"depth_sync": False})
        self.assertEqual(enabled.checks, disabled.checks)
        columns = ReportColumns([disabled])
        self.assertNotIn("未测试（用户关闭）", " ".join(columns.row_cells(disabled)))


if __name__ == "__main__":
    unittest.main()
