"""GUI depth synchronization defaults and immutable per-run parameters."""
from pathlib import Path
import os
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow


class DepthSyncGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow(run_log=Mock(path=ROOT / "build" / "test.log"))
        self.addCleanup(_destroy_main_window, self.window)
        self.addCleanup(self.window.close)

    def test_depth_sync_is_off_on_open_and_after_reset(self):
        self.assertEqual("Depth 同步测试", self.window.chk_depth_sync.text())
        self.assertFalse(self.window.chk_depth_sync.isChecked())
        self.assertFalse(self.window._collect_params()["depth_sync"])
        self.window.chk_depth_sync.setChecked(True)
        self.window._reset_params()
        self.assertFalse(self.window._collect_params()["depth_sync"])

    def test_worker_receives_current_selection_and_keeps_run_snapshot(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.window.chk_depth_sync.setChecked(enabled)
                self.window.ed_root.setText(str(ROOT))
                with patch("ego_checker.ui.window.AnalysisWorker.start") as start:
                    self.window._start()
                start.assert_called_once_with()
                task = self.window.worker.task
                self.assertIs(task.params["depth_sync"], enabled)
                self.window.chk_depth_sync.setChecked(not enabled)
                self.assertIs(task.params["depth_sync"], enabled)
                self.assertIs(self.window._collect_params()["depth_sync"], not enabled)

    def test_shared_threshold_default_mode_and_reset(self):
        edit = self.window._params['depth_sync_ms']
        self.assertEqual('5', edit.text())
        self.assertFalse(edit.isEnabled())
        self.window.chk_fixed.setChecked(True)
        self.assertTrue(edit.isEnabled())
        edit.setText('2.345')
        self.assertEqual(2.345, self.window._collect_params()['depth_sync_ms'])
        self.window._reset_params()
        self.assertEqual('5', edit.text())
        self.window.chk_adaptive.setChecked(True)
        self.assertFalse(edit.isEnabled())

    def test_worker_receives_shared_threshold_snapshot(self):
        self.window.chk_fixed.setChecked(True)
        self.window._params['depth_sync_ms'].setText('3')
        self.window.ed_root.setText(str(ROOT))
        with patch('ego_checker.ui.window.AnalysisWorker.start'):
            self.window._start()
        self.assertEqual(3, self.window.worker.task.params['depth_sync_ms'])
        self.window._params['depth_sync_ms'].setText('7')
        self.assertEqual(3, self.window.worker.task.params['depth_sync_ms'])

    def test_invalid_fixed_depth_threshold_prevents_start(self):
        self.window.chk_fixed.setChecked(True)
        for value in ('', '0', '-1', 'nan', 'inf', 'bad', '0.0005'):
            with self.subTest(value=value):
                self.window._params['depth_sync_ms'].setText(value)
                with patch('ego_checker.ui.window.QMessageBox.warning') as warning, \
                        patch.object(self.window, '_collect_params') as collect:
                    self.window._start()
                warning.assert_called_once()
                collect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
