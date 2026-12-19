"""定时分析批次推进：多目录顺序、独立输出目录、无效目录跳过。"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow


class ScheduledBatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root_a = self.base / "root_a"
        self.root_b = self.base / "root_b"
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.out = self.base / "out"
        self.window = MainWindow()
        self.addCleanup(_destroy_main_window, self.window)
        self.addCleanup(self.window.close)
        self.calls = []

    def tearDown(self):
        self._tmp.cleanup()

    def _batch(self, roots):
        return {
            "occurrence": "2026-12-03T02:00:00",
            "roots": [str(path) for path in roots],
            "index": 0, "runs": [], "started": time.monotonic(),
            "batch_stamp": "20261203_020000", "source": "scheduled",
            "out_base": str(self.out), "independent_output": True,
            "params": {"input_mode": "single"},
            "options": {"capture_oos": False},
        }

    def _capture(self, root, out, params, options, run_ctx=None):
        self.calls.append((root, out, params, options, run_ctx))

    def test_two_roots_run_sequentially_with_independent_output(self):
        self.window._schedule_batch = self._batch([self.root_a, self.root_b])
        with patch.object(self.window, "_launch_worker", side_effect=self._capture):
            self.window._start_next_scheduled()
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.calls[0][0], str(self.root_a))
            self.assertTrue(os.path.isdir(self.calls[0][1]))
            self.window._finish_schedule("finished", "a.html")
            self.assertEqual(len(self.calls), 2)
            self.assertEqual(self.calls[1][0], str(self.root_b))
            self.assertNotEqual(self.calls[0][1], self.calls[1][1])
            self.window._finish_schedule("finished", "b.html")
        self.assertIsNone(self.window._schedule_batch)

    def test_missing_root_is_skipped(self):
        self.window._schedule_batch = self._batch(
            [self.base / "missing", self.root_a])
        with patch.object(self.window, "_launch_worker", side_effect=self._capture):
            self.window._start_next_scheduled()
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.calls[0][0], str(self.root_a))
            self.assertEqual(self.window._schedule_batch["runs"][0]["status"],
                             "failed_to_start")

    def test_partial_finishes_batch(self):
        self.window._schedule_batch = self._batch([self.root_a, self.root_b])
        with patch.object(self.window, "_launch_worker", side_effect=self._capture):
            self.window._start_next_scheduled()
            self.window._finish_schedule("partial", "a.html")
        self.assertIsNone(self.window._schedule_batch)
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
