"""会话记录页：不重复主窗口标题，刷新按钮位于筛选栏。"""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from ego_checker.ui.history_view import HistoryView  # noqa: E402


class HistoryViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _make_view(self):
        with patch("ego_checker.ui.history_view.history.load_sessions",
                   return_value=[]), \
                patch("ego_checker.ui.history_view.history.prune_missing",
                      return_value=0):
            return HistoryView()

    def test_page_does_not_repeat_window_title(self):
        view = self._make_view()
        self.addCleanup(view.deleteLater)
        texts = [label.text() for label in view.findChildren(QLabel)]
        self.assertNotIn("会话记录", texts)
        self.assertFalse(any("记录每次分析的数据目录" in text
                             for text in texts))

    def test_refresh_button_is_in_filter_bar(self):
        view = self._make_view()
        self.addCleanup(view.deleteLater)
        self.assertIs(view.ed_search.parentWidget(),
                      view.btn_refresh.parentWidget())
        self.assertGreaterEqual(view.btn_refresh.x(), view.cmb_device.x())

    def test_detail_shows_actual_dirs_and_devices(self):
        record = {
            "id": "abc",
            "created_at": "2026-12-04T14:55:11+08:00",
            "status": "finished",
            "root": "E:/data/06",
            "out_root": "E:/data/06",
            "device_labels": ["EGO", "UMI_Finger-L"],
            "summary": {"total": 1},
            "parts": [{
                "name": "part0001",
                "data_folder": "06",
                "data_dirs": ["E:/data/06/EGO_AZEC", "E:/data/06/UMI_L"],
                "devices": ["EGO", "UMI_Finger-L"],
            }],
        }
        with patch("ego_checker.ui.history_view.history.load_sessions",
                   return_value=[record]), \
                patch("ego_checker.ui.history_view.history.prune_missing",
                      return_value=0):
            view = HistoryView()
        self.addCleanup(view.deleteLater)
        self.assertEqual("输入根目录",
                         view.table.horizontalHeaderItem(5).text())
        view.table.setCurrentCell(0, 0)
        view._open_selected()
        text = view.lbl_detail_meta.text()
        self.assertIn("输入根目录：E:/data/06", text)
        self.assertIn("实际数据目录：E:/data/06/EGO_AZEC；E:/data/06/UMI_L", text)
        self.assertIn("设备：EGO、UMI_Finger-L", text)


if __name__ == "__main__":
    unittest.main()
