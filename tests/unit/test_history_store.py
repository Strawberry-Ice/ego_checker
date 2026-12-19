"""会话记录登记簿：多报告、去重、缺失标记、删除边界。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ego_checker import history


class HistoryStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.history_dir = self.root / "history"
        self.sessions = self.history_dir / "sessions.json"
        self.patches = [
            patch.object(history, "HISTORY_DIR", self.history_dir),
            patch.object(history, "SESSIONS_JSON", self.sessions),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self._tmp.cleanup()

    def test_record_load_and_multi_report(self):
        report1 = self.root / "a.html"
        report2 = self.root / "b.html"
        report1.write_text("a")
        report2.write_text("b")
        first = history.record_analysis(
            kind="flat", root=str(self.root), out_root=str(self.root),
            html_path=str(report1), html_paths=[str(report1), str(report2)],
            status="finished", created_at="2026-12-03T10:00:00+08:00")
        second = history.record_analysis(
            kind="single", root=str(self.root / "other"),
            out_root=str(self.root / "other"), html_path="",
            status="partial", created_at="2026-12-03T11:00:00+08:00")
        rows = history.load_sessions()
        self.assertEqual([row["id"] for row in rows], [second["id"], first["id"]])
        self.assertEqual(len(rows[1]["html_paths"]), 2)
        self.assertEqual(rows[1]["html_path"], str(report1.resolve()))
        history.prune_missing(rows)
        by_id = {row["id"]: row for row in rows}
        self.assertFalse(by_id[first["id"]]["_html_missing"])
        self.assertFalse(by_id[first["id"]]["_root_missing"])
        self.assertTrue(by_id[second["id"]]["_html_missing"])
        self.assertTrue(by_id[second["id"]]["_root_missing"])

    def test_duplicate_callback_is_deduped(self):
        stamp = "2026-12-03T10:00:00+08:00"
        first = history.record_analysis(
            kind="single", root="D:/a", out_root="D:/a",
            html_path="D:/a/r.html", status="finished", created_at=stamp)
        second = history.record_analysis(
            kind="single", root="D:/a", out_root="D:/a",
            html_path="D:/a/r.html", status="finished", created_at=stamp)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(history.load_sessions()), 1)

    def test_update_note_and_reject_unknown_field(self):
        row = history.record_analysis(
            kind="single", root="D:/a", out_root="D:/a",
            html_path="D:/a/r.html", status="finished")
        updated = history.update_session(row["id"], note="复测")
        self.assertEqual(updated["note"], "复测")
        with self.assertRaises(ValueError):
            history.update_session(row["id"], unknown_field="bad")

    def test_delete_with_files_removes_reports_but_not_root(self):
        report = self.root / "report.html"
        report.write_text("x")
        row = history.record_analysis(
            kind="single", root=str(self.root), out_root=str(self.root),
            html_path=str(report), status="finished")
        self.assertTrue(history.delete_session(row["id"], delete_files=True))
        self.assertFalse(report.exists())
        self.assertTrue(self.root.is_dir())
        self.assertEqual(history.load_sessions(), [])

    def test_corrupt_file_is_archived(self):
        self.history_dir.mkdir(parents=True)
        self.sessions.write_text("{bad", encoding="utf-8")
        self.assertEqual(history.load_sessions(), [])
        self.assertFalse(self.sessions.exists())
        self.assertTrue(list(self.history_dir.glob("sessions.bad-*.json")))

    def test_find_sessions_filters(self):
        history.record_analysis(
            kind="single", root="D:/a", out_root="D:/out",
            html_path="", status="finished")
        history.record_analysis(
            kind="single", root="D:/b", out_root="D:/out",
            html_path="", status="partial")
        self.assertEqual(len(history.find_sessions(root="D:/a")), 1)
        self.assertEqual(len(history.find_sessions(out_root="D:/out")), 2)
        self.assertEqual(len(history.find_sessions(status="partial")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
