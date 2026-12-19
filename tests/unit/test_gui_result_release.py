"""新一轮开始时释放上一轮结果与表格，避免新旧结果同时驻留内存."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QTableWidgetItem
from ego_checker.domain.models import PartResult
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow


class GuiResultReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()

    def tearDown(self):
        self.window.worker = None
        self.window.close()
        _destroy_main_window(self.window)

    def _seed_previous_results(self):
        self.window._results = [PartResult(name='part0001', path=Path('.'))]
        self.window.table.setRowCount(1)
        self.window.table.setColumnCount(1)
        self.window.table.setItem(0, 0, QTableWidgetItem('old'))
        self.window.lbl_summary.setText('old summary')
        self.window.lbl_summary.setVisible(True)

    def test_clear_previous_results_drops_results_and_table(self):
        self._seed_previous_results()
        self.window._clear_previous_results()
        self.assertEqual([], self.window._results)
        self.assertEqual(0, self.window.table.rowCount())
        self.assertEqual(0, self.window.table.columnCount())
        self.assertEqual('', self.window.lbl_summary.text())
        self.assertTrue(self.window.lbl_summary.isHidden())

    def test_launch_worker_clears_previous_results_before_start(self):
        self._seed_previous_results()
        self.window._run_log = Mock(path=ROOT / 'build' / 'test_gui_result_release.log')
        with patch('ego_checker.ui.window.AnalysisWorker') as worker_cls:
            self.window._launch_worker('.', '.', {}, {})
            worker_cls.return_value.start.assert_called_once()
        self.assertEqual([], self.window._results)
        self.assertEqual(0, self.window.table.rowCount())
        self.assertEqual(0, self.window.table.columnCount())
        self.assertEqual('', self.window.lbl_summary.text())
        self.assertTrue(self.window.lbl_summary.isHidden())

    def test_launch_worker_releases_previous_task_results(self):
        class StubTask:
            def __init__(self):
                self.released = False

            def release_results(self):
                self.released = True

        class StubWorker:
            def __init__(self):
                self.task = StubTask()

            def isRunning(self):
                return False

        previous = StubWorker()
        self.window.worker = previous
        self.window._run_log = Mock(path=ROOT / 'build' / 'test_gui_result_release.log')
        with patch('ego_checker.ui.window.AnalysisWorker'):
            self.window._launch_worker('.', '.', {}, {})
        self.assertTrue(previous.task.released)


if __name__ == '__main__':
    unittest.main()