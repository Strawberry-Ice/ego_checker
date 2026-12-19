"""GUI frame-capture option layout contract."""
from pathlib import Path
import os
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow


class CaptureOptionLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()
        self.addCleanup(_destroy_main_window, self.window)
        self.addCleanup(self.window.close)

    @staticmethod
    def _widgets(layout):
        return [layout.itemAt(index).widget() for index in range(layout.count())]

    def test_capture_options_are_grouped_with_their_inputs(self):
        self.assertEqual(
            self._widgets(self.window.oos_capture_layout),
            [self.window.chk_oos, self.window.ed_oos_groups,
             self.window.oos_group_unit],
        )
        self.assertEqual(self.window.oos_group_unit.text(), "组")
        self.assertEqual(
            self._widgets(self.window.syn_capture_layout),
            [self.window.chk_syn, self.window.sp_syn_groups,
             self.window.syn_group_unit],
        )
        self.assertEqual(self.window.syn_group_unit.text(), "组")

    def test_capture_part_scope_is_on_the_capture_options_row(self):
        self.assertEqual(
            self._widgets(self.window.capture_parts_layout),
            [self.window.capture_parts_label, self.window.ed_capture_parts],
        )
        self.assertEqual(self.window.capture_parts_label.text(), "截取帧Part数")

    def test_sei_label_omits_optional_suffix(self):
        self.assertEqual(self.window.chk_sei.text(), "SEI 时间戳对齐")

    def test_existing_enablement_contract_is_preserved(self):
        self.assertFalse(self.window.ed_oos_groups.isEnabled())
        self.assertFalse(self.window.sp_syn_groups.isEnabled())
        self.assertFalse(self.window.ed_capture_parts.isEnabled())

        self.window.chk_oos.setChecked(True)
        self.assertTrue(self.window.ed_oos_groups.isEnabled())
        self.assertTrue(self.window.ed_capture_parts.isEnabled())

        self.window.chk_oos.setChecked(False)
        self.window.chk_syn.setChecked(True)
        self.assertTrue(self.window.sp_syn_groups.isEnabled())
        self.assertTrue(self.window.ed_capture_parts.isEnabled())


if __name__ == "__main__":
    unittest.main()
