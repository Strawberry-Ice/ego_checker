"""日志导出编排与进度映射（不依赖真机）。"""
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ego_checker.relay import exporter, export_state
from ego_checker.relay.export_progress import (
    PROGRESS_STAGES, ProgressMeter, stage_map, sub_progress,
)


class TestProgress(unittest.TestCase):
    def test_ranges_are_contiguous(self):
        previous = None
        for name in ("firmware", "stage", "mobile", "pack", "import"):
            low, high = PROGRESS_STAGES[name]
            self.assertLess(low, high)
            if previous is not None:
                self.assertGreaterEqual(low, previous)
            previous = high
        self.assertEqual(PROGRESS_STAGES["import"][1], 100)

    def test_sub_progress_stays_inside_range(self):
        for name, (low, high) in PROGRESS_STAGES.items():
            values = [stage_map(name, pct) for pct in range(0, 101, 5)]
            self.assertEqual(values[0], low)
            self.assertLess(values[-1], high)
            self.assertEqual(values, sorted(values))

    def test_shared_meter_switches_stage(self):
        meter = ProgressMeter([("stage", 60), ("pack", 40)])
        sequence = [meter(pct) for pct in (0, 30, 60, 61, 80, 100)]
        self.assertEqual(sequence, sorted(sequence))
        self.assertGreaterEqual(sequence[3], PROGRESS_STAGES["pack"][0])

    def test_alias_matches(self):
        self.assertEqual(sub_progress([("stage", 60), ("pack", 40)])(62),
                         ProgressMeter([("stage", 60), ("pack", 40)])(62))


class TestIncremental(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "EGOViewer"
        self.root.mkdir()
        self.state = Path(self._tmp.name) / "state.json"
        self.patch = patch.object(export_state, "state_path", lambda: self.state)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self._tmp.cleanup()

    def test_first_run_full_then_watermark(self):
        filters = {"start": 1_600_000_000.0, "end": 1_700_000_000.0}
        effective, ctx = exporter.apply_incremental(
            dict(filters), ["app", "sdk"], str(self.root), True)
        self.assertIsNotNone(ctx)
        self.assertEqual(effective["start"], filters["start"])
        exporter.commit_incremental(ctx, "D:/out/export")
        marks = export_state.get_watermarks(str(self.root), ["app", "sdk"])
        self.assertEqual(marks["app"], filters["end"])

        effective, ctx = exporter.apply_incremental(
            {"end": 1_700_000_100.0}, ["app", "sdk"], str(self.root), True)
        self.assertEqual(effective["start"], filters["end"])

    def test_manual_mode_skips_incremental(self):
        effective, ctx = exporter.apply_incremental(
            {"manual": {"app": ["x"]}}, ["app"], str(self.root), True)
        self.assertIsNone(ctx)
        self.assertIn("manual", effective)


class TestOneClickExport(unittest.TestCase):
    def test_cancel_event_adapter_exposes_event_api(self):
        state = {"cancel": False}
        event = exporter._CancelEvent(lambda: state["cancel"])
        self.assertFalse(event.is_set())
        self.assertFalse(event.wait(0.05))
        state["cancel"] = True
        self.assertTrue(event.is_set())
        self.assertTrue(event.wait(0.05))

    def test_collects_app_and_sdk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "EGOViewer"
            (root / "Log").mkdir(parents=True)
            (root / "Log" / "EGOViewer_20261203_120000.log").write_text("app")
            (root / "Log" / "OrbbecSDK.20261203.log.txt").write_text("sdk")
            out = Path(temporary) / "out"
            out.mkdir()
            request = exporter.ExportRequest(
                str(root), str(out), ["app", "sdk"],
                stage_kwargs={"max_age_days": 3})
            status = []
            outcome = exporter.run_one_click_export(
                request, status=status.append, progress=lambda _p: None)
            self.assertEqual(outcome.collected_files, 2)
            self.assertEqual(outcome.missing, [])
            files = sorted(
                path.relative_to(outcome.export_dir).as_posix()
                for path in Path(outcome.export_dir).rglob("*") if path.is_file())
            self.assertIn("app/EGOViewer_20261203_120000.log", files)
            self.assertIn("sdk/OrbbecSDK.20261203.log.txt", files)

    def test_covered_serials_include_phone_firmware_dirs(self):
        """手机固件已在 firmware/ 落盘时，SDK 不再重复拉同一台设备。"""
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            fw = base / "firmware" / "AK859610001"
            fw.mkdir(parents=True)
            (fw / "ota.log").write_text("x")
            (base / "firmware" / "EMPTY").mkdir()
            summary = {"phones": [{
                "bundles": [{"devices": [
                    {"group": "SLAVE1-20261109_153234_000-aaaa"}]}]}]}
            got = exporter._mobile_covered_serials(summary, str(base))
            self.assertIn("SLAVE1", got)
            self.assertIn("AK859610001", got)
            self.assertNotIn("EMPTY", got)

    def test_mobile_bundle_firmware_lands_in_export_firmware_dir(self):
        """手机导出包里的主设备固件落导出根 firmware/，不落机型目录。"""
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            bundle = base / "ego-logs-group-20261204_120000_000.zip"
            with zipfile.ZipFile(bundle, "w") as z:
                z.writestr(
                    "firmware/AK859610001-20261204_113517_000-aaaa/"
                    "EGO_20261204_113517.log", "fw")
                z.writestr(
                    "firmware/AK859610001-20261204_113517_000-aaaa/"
                    "app/ego-viewer-2026-12-04.log", "app")
            out = base / "out"
            out.mkdir()
            request = exporter.ExportRequest(
                str(base / "EGOViewer"), str(out), ["mobile"],
                mobile_bundle=str(bundle))
            with patch.object(exporter.mobile_adb, "find_adb", return_value=""):
                outcome = exporter.run_one_click_export(
                    request, status=lambda _m: None,
                    progress=lambda _p: None)
            files = sorted(
                path.relative_to(outcome.export_dir).as_posix()
                for path in Path(outcome.export_dir).rglob("*") if path.is_file())
            self.assertIn(
                "firmware/AK859610001/EGO_20261204_113517.log", files)
            self.assertIn(
                "手机/app/ego-viewer-2026-12-04.log", files)
            self.assertNotIn(
                "手机/AK859610001/EGO_20261204_113517.log", files)
            self.assertEqual(outcome.missing, [])

    def test_cancel_removes_partial_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "EGOViewer"
            (root / "Log").mkdir(parents=True)
            (root / "Log" / "EGOViewer_20261203_120000.log").write_text("app")
            out = Path(temporary) / "out"
            out.mkdir()
            request = exporter.ExportRequest(str(root), str(out), ["app"])
            with self.assertRaises(exporter.ExportCancelled):
                exporter.run_one_click_export(
                    request, status=lambda _m: None,
                    progress=lambda _p: None,
                    should_cancel=lambda: True)
            remaining = [path for path in out.iterdir()
                         if path.is_dir() and path.name.startswith("EGO_export_")]
            self.assertEqual(remaining, [])

    def test_precheck_reports_missing_dll(self):
        with patch.object(exporter.orbbec_sdk, "find_sdk_dll", return_value=""):
            message = exporter.precheck_firmware("", "")
        self.assertIn("OrbbecSDK.dll", message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
