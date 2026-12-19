"""GUI丢帧阈值输入与分析判定契约。"""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QGridLayout
from ego_checker.analysis.context import _imu_drop_limit_us
from ego_checker.app.analyzer import _run_checks
from ego_checker.domain.models import CameraData, DropResult, PartResult
from ego_checker.reporting.outputs import generate_html
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow

BASE = 1793156449100000
THRESHOLD_KEYS = ("rgb_drop_ms", "imu_drop_ms", "grip_drop_ms")
FIELD_ORDER = ["interval_ms", "row_align_ms", "cam_sync_ms", "depth_sync_ms",
               "imu_sync_ms", "rgb_drop_ms", "imu_drop_ms", "grip_drop_ms"]


class DropThresholdGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()
        self.addCleanup(_destroy_main_window, self.window)
        self.addCleanup(self.window.close)

    def test_defaults_are_absolute_ms_and_disabled_until_fixed_mode(self):
        for key, default in zip(THRESHOLD_KEYS, ("50", "1.5", "30")):
            edit = self.window._params[key]
            self.assertEqual(default, edit.text())
            self.assertFalse(edit.isEnabled())
        self.window.chk_fixed.setChecked(True)
        for key in THRESHOLD_KEYS:
            self.assertTrue(self.window._params[key].isEnabled())

    def test_fixed_mode_collects_ms_values_and_adaptive_sends_none(self):
        self.window.chk_fixed.setChecked(True)
        for key, value in zip(THRESHOLD_KEYS, ("70", "2.5", "45.125")):
            self.window._params[key].setText(value)
        params = self.window._collect_params()
        self.assertEqual(70.0, params["rgb_drop_ms"])
        self.assertEqual(2.5, params["imu_drop_ms"])
        self.assertEqual(45.125, params["grip_drop_ms"])

        self.window.chk_adaptive.setChecked(True)
        params = self.window._collect_params()
        for key in THRESHOLD_KEYS:
            self.assertIsNone(params[key])

    def test_fixed_input_checkbox_follows_adaptive_and_fields_follow_imu_sync(self):
        layout = self.window.chk_fixed.parentWidget().layout()
        self.assertEqual(0, layout.itemAt(0).layout().indexOf(self.window.chk_adaptive))
        self.assertEqual(1, layout.indexOf(self.window.chk_fixed))
        grid = layout.itemAt(2).layout()
        self.assertIsInstance(grid, QGridLayout)
        for row, key in enumerate(FIELD_ORDER):
            self.assertIs(self.window._params[key], grid.itemAtPosition(row, 1).widget())
        self.assertEqual(FIELD_ORDER, list(self.window._params))

    def test_reset_restores_threshold_defaults(self):
        self.window.chk_fixed.setChecked(True)
        for key in THRESHOLD_KEYS:
            self.window._params[key].setText("2.75")
        self.window._reset_params()
        for key, default in zip(THRESHOLD_KEYS, ("50", "1.5", "30")):
            self.assertEqual(default, self.window._params[key].text())

    def test_invalid_threshold_prevents_start(self):
        self.window.chk_fixed.setChecked(True)
        for value in ('', '0', '-1', '0.0005', 'nan', 'inf', 'bad'):
            with self.subTest(value=value):
                self.window._params["grip_drop_ms"].setText(value)
                with patch('ego_checker.ui.window.QMessageBox.warning') as warning, \
                        patch.object(self.window, '_collect_params') as collect:
                    self.window._start()
                warning.assert_called_once()
                self.assertIn('夹爪丢帧阈值', warning.call_args.args[2])
                collect.assert_not_called()

    def test_worker_receives_threshold_snapshot(self):
        self.window.chk_fixed.setChecked(True)
        for key, value in zip(THRESHOLD_KEYS, ("70", "2.5", "45")):
            self.window._params[key].setText(value)
        self.window.ed_root.setText(str(ROOT))
        with patch('ego_checker.ui.window.AnalysisWorker.start'):
            self.window._start()
        params = self.window.worker.task.params
        self.assertEqual(70.0, params["rgb_drop_ms"])
        self.assertEqual(2.5, params["imu_drop_ms"])
        self.assertEqual(45.0, params["grip_drop_ms"])
        self.window._params["grip_drop_ms"].setText("99")
        self.assertEqual(45.0, self.window.worker.task.params["grip_drop_ms"])


class DropThresholdAnalysisTests(unittest.TestCase):
    def test_rgb_camera_drop_uses_absolute_threshold(self):
        timestamps = [BASE, BASE + 33333, BASE + 66666, BASE + 133332]
        for threshold_ms, passed in ((50.0, False), (70.0, True)):
            with self.subTest(threshold_ms=threshold_ms):
                result = PartResult(
                    name="part0001", path=Path("part0001"),
                    cameras={"left_rgb": CameraData(
                        "left_rgb", "左目", Path("camera.csv"),
                        list(timestamps), [0, 1, 2, 3], 4)})
                _run_checks(result, {"rgb_drop_ms": threshold_ms})
                self.assertEqual(threshold_ms * 1000,
                                 result.rgb_drop["left_rgb"].threshold_us)
                self.assertEqual(passed, result.rgb_drop["left_rgb"].passed)

    def test_imu_drop_uses_absolute_threshold(self):
        timestamps = [BASE + offset for offset in (0, 1000, 2000, 4000, 5000, 6000)]
        for threshold_ms, passed in ((1.5, False), (2.5, True)):
            with self.subTest(threshold_ms=threshold_ms):
                result = PartResult(
                    name="part0001", path=Path("part0001"),
                    imu=list(timestamps), imu_frequency_hz=1000)
                _run_checks(result, {"imu_drop_ms": threshold_ms})
                self.assertEqual(threshold_ms * 1000, result.imu_drop.threshold_us)
                self.assertEqual(passed, result.imu_drop.passed)

    def test_grip_drop_uses_absolute_threshold(self):
        # 50 Hz 节拍(20ms)，第 7 个间隔为 60ms。
        offsets = [0, 1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13]
        timestamps = [BASE + value * 20000 for value in offsets]
        for threshold_ms, passed in ((45.0, False), (70.0, True)):
            with self.subTest(threshold_ms=threshold_ms):
                result = PartResult(
                    name="part0001", path=Path("part0001"), grip=list(timestamps))
                _run_checks(result, {"grip_drop_ms": threshold_ms,
                                     "imu_drop_mult": 1.5})
                self.assertEqual(threshold_ms * 1000, result.grip_drop.threshold_us)
                self.assertEqual(passed, result.grip_drop.passed)

    def test_adaptive_mode_ignores_fixed_threshold_inputs(self):
        timestamps = [BASE, BASE + 33333, BASE + 66666, BASE + 133332]
        result = PartResult(
            name="part0001", path=Path("part0001"),
            cameras={"left_rgb": CameraData(
                "left_rgb", "左目", Path("camera.csv"),
                list(timestamps), [0, 1, 2, 3], 4)})
        _run_checks(result, {"rgb_drop_ms": 70, "adaptive_thresholds": True})
        self.assertEqual(50000.0, result.rgb_drop["left_rgb"].threshold_us)
        self.assertFalse(result.rgb_drop["left_rgb"].passed)

    def test_multiplier_fallback_still_works_for_cli(self):
        timestamps = [BASE, BASE + 33333, BASE + 66666, BASE + 133332]
        result = PartResult(
            name="part0001", path=Path("part0001"),
            cameras={"left_rgb": CameraData(
                "left_rgb", "左目", Path("camera.csv"),
                list(timestamps), [0, 1, 2, 3], 4)})
        _run_checks(result, {"rgb_drop_mult": 3.0})
        self.assertEqual(100000.0, result.rgb_drop["left_rgb"].threshold_us)
        self.assertTrue(result.rgb_drop["left_rgb"].passed)

    def test_cross_segment_imu_limit_uses_fixed_threshold_only(self):
        self.assertEqual(3000.0, _imu_drop_limit_us({"imu_drop_ms": 3}, 1000))
        self.assertEqual(1500.0, _imu_drop_limit_us({}, 1000))
        self.assertEqual(1500.0, _imu_drop_limit_us(
            {"imu_drop_ms": 3, "adaptive_thresholds": True}, 1000))


class DropThresholdReportTests(unittest.TestCase):
    def test_report_shows_absolute_rgb_threshold_from_result(self):
        result = PartResult(
            name="part0001", path=Path("part0001"),
            rgb_drop={"left_rgb": DropResult(threshold_us=70000, passed=True)})
        with tempfile.TemporaryDirectory(prefix="drop-threshold-report-") as temporary:
            root = Path(temporary)
            path = generate_html([result], root / "report.html", root,
                                 {"rgb_drop_ms": 70})
            html = path.read_text(encoding="utf-8")
        self.assertIn("相机丢帧阈值</div><div class='v'>70.000 ms", html)


if __name__ == "__main__":
    unittest.main()
