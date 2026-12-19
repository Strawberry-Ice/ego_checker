"""分析完成/停止后写入会话记录，并支持多份报告。"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from ego_checker import history
from ego_checker.domain.models import PartResult
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow


class HistoryRecordingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "recordings"
        self.out = Path(self._tmp.name) / "reports"
        self.root.mkdir()
        self.out.mkdir()
        self.history_dir = Path(self._tmp.name) / "history"
        self.sessions = self.history_dir / "sessions.json"
        self.patches = [
            patch.object(history, "HISTORY_DIR", self.history_dir),
            patch.object(history, "SESSIONS_JSON", self.sessions),
        ]
        for item in self.patches:
            item.start()
        self.window = MainWindow()
        self.addCleanup(_destroy_main_window, self.window)
        self.addCleanup(self.window.close)

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self._tmp.cleanup()

    def test_finished_run_records_single_report(self):
        report = self.out / "report.html"
        report.write_text("<html></html>")
        self.window._run_ctx = {
            "root": str(self.root), "out": str(self.out),
            "started": time.monotonic(), "source": "manual",
        }
        result = PartResult("part0001", self.root, checks={"sync": True})
        self.window._on_done([result], str(self.out), str(report))
        rows = history.load_sessions()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "finished")
        self.assertEqual(rows[0]["html_path"], str(report.resolve()))
        self.assertEqual(rows[0]["summary"]["total"], 1)

    def test_flat_run_records_all_reports(self):
        reports = [self.out / "a.html", self.out / "b.html"]
        for report in reports:
            report.write_text("<html></html>")
        self.window._run_ctx = {
            "root": str(self.root), "out": str(self.out),
            "started": time.monotonic(), "source": "manual",
        }
        result = PartResult("part0001", self.root, checks={"sync": True})
        self.window._on_done([result], str(self.out), [str(path) for path in reports])
        row = history.load_sessions()[0]
        self.assertEqual(len(row["html_paths"]), 2)
        self.assertEqual(row["html_path"], str(reports[0].resolve()))

    def test_stop_records_partial(self):
        report = self.out / "partial.html"
        report.write_text("<html></html>")
        self.window._run_ctx = {
            "root": str(self.root), "out": str(self.out),
            "started": time.monotonic(), "source": "scheduled",
            "scheduled_for": "2026-12-03T02:00:00",
        }
        self.window._results = []
        self.window._out_root = str(self.out)
        self.window._html_path = str(report)
        self.window._on_stopped()
        row = history.load_sessions()[0]
        self.assertEqual(row["status"], "partial")
        self.assertEqual(row["note"], "定时任务")

    def test_no_run_context_does_not_write(self):
        self.window._run_ctx = {}
        result = PartResult("part0001", self.root, checks={"sync": True})
        self.window._on_done([result], str(self.out), "")
        self.assertEqual(history.load_sessions(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
