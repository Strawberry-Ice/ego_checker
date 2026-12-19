"""GUI threshold mode selection contract."""
from pathlib import Path
import os
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from ego_checker.ui.window import MainWindow
from ego_checker.ui.application import _destroy_main_window


class ThresholdModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()
        self.addCleanup(_destroy_main_window, self.window)
        self.addCleanup(self.window.close)

    def test_default_mode_is_adaptive(self):
        self.assertTrue(self.window.chk_adaptive.isChecked())
        self.assertFalse(self.window.chk_fixed.isChecked())
        self.assertTrue(self.window._validate_threshold_mode())

    def test_start_warns_and_stops_when_neither_mode_is_selected(self):
        self.window.chk_adaptive.setChecked(False)
        self.window.chk_fixed.setChecked(False)

        with patch("ego_checker.ui.window.QMessageBox.warning") as warning, \
                patch.object(self.window, "_collect_params") as collect:
            self.window._start()

        warning.assert_called_once_with(
            self.window, "提示", "请选择“阈值自适应”或“阈值固定输入”后再开始分析")
        collect.assert_not_called()
        self.assertTrue(self.window.btn_run.isEnabled())

    def test_selecting_one_mode_keeps_the_other_unselected(self):
        self.window.chk_fixed.setChecked(True)
        self.assertFalse(self.window.chk_adaptive.isChecked())
        self.assertTrue(self.window.chk_fixed.isChecked())
        self.assertTrue(all(edit.isEnabled() for edit in self.window._params.values()))

        self.window.chk_adaptive.setChecked(True)
        self.assertTrue(self.window.chk_adaptive.isChecked())
        self.assertFalse(self.window.chk_fixed.isChecked())
        self.assertTrue(all(not edit.isEnabled() for edit in self.window._params.values()))

    def test_reset_restores_adaptive_as_default_mode(self):
        self.window.chk_fixed.setChecked(True)
        self.window._reset_params()
        self.assertTrue(self.window.chk_adaptive.isChecked())
        self.assertFalse(self.window.chk_fixed.isChecked())
        self.assertTrue(all(not edit.isEnabled() for edit in self.window._params.values()))


if __name__ == "__main__":
    unittest.main()
