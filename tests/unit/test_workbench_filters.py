"""Verify that filtering keeps detail rows and logs associated with their source."""
import os
from pathlib import Path
import sys
from time import monotonic
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QToolButton
from PySide6.QtCore import QAbstractAnimation, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest

from ego_checker.domain.models import PartResult
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow


class WorkbenchFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()
        self.addCleanup(_destroy_main_window, self.window)
        self.addCleanup(self.window.close)

    def test_result_filters_keep_original_row_indices_and_show_empty_state(self):
        window = self.window
        passing = PartResult('part0001', ROOT, checks={'sync': True})
        failed = PartResult('part0002', ROOT, error='测试读取错误')
        stopped = PartResult('part0003', ROOT, error='用户停止，未执行分析', stopped_before_analysis=True)
        unverified = PartResult('part0004', ROOT)
        results = [passing, failed, stopped, unverified]
        window._on_done(results, str(ROOT), '')
        self.assertEqual(['4', '3', '1', '1'],
                         [label.text() for label in window.metric_values.values()])
        self.assertEqual('状态', window.table.horizontalHeaderItem(1).text())
        self.assertEqual('未完成', window.table.item(2, 1).text())

        for status, wanted in [('all', {0, 1, 2, 3}), ('issue', {1}), ('pass', {0}), ('pending', {2, 3})]:
            with self.subTest(status=status):
                window.result_filter.setCurrentIndex(window.result_filter.findData(status))
                self.assertEqual(wanted, {i for i in range(4) if not window.table.isRowHidden(i)})
                self.assertEqual(f'显示 {len(wanted)} / 4 个 Part', window.result_count.text())

        window.result_filter.setCurrentIndex(window.result_filter.findData('issue'))
        window.result_search.setText('PART0002')
        with patch('ego_checker.reporting.columns.ReportColumns.row_details', return_value=[[('detail', None)]]) as details:
            with patch('ego_checker.ui.window.rep.detail_blocks', return_value=[('标题', [], [])]):
                with patch.object(window, '_show_detail_dialog') as show:
                    window._on_cell_double_clicked(1, 0)
        details.assert_called_once_with(failed)
        show.assert_called_once_with(failed.name, [('标题', [], [])])
        window.result_search.setText('part0001')
        self.assertIs(window.result_body.currentWidget(), window.result_empty)
        self.assertEqual('显示 0 / 4 个 Part', window.result_count.text())
        self.assertEqual(results, window._results)

    def test_live_part_results_show_active_and_completed_states(self):
        window = self.window
        window._on_parts_discovered(['part0001', 'part0002'])
        self.assertEqual(2, window.table.rowCount())
        self.assertEqual(['等待中', '等待中'],
                         [window.table.item(row, 1).text() for row in range(2)])

        window._on_part_started(0, 'part0001')
        self.assertEqual('分析中', window.table.item(0, 1).text())
        self.assertEqual('等待中', window.table.item(1, 1).text())

        completed = PartResult('part0001', ROOT, checks={'sync': True})
        window._on_part_updated(0, completed)
        self.assertEqual('通过', window.table.item(0, 1).text())
        self.assertEqual('查看', window.table.item(0, 5).text())
        self.assertEqual('等待中', window.table.item(1, 1).text())
        self.assertEqual(['part0001', 'part0002'],
                         [window.table.item(row, 0).text() for row in range(2)])
        with patch('ego_checker.ui.window.QDialog.exec', return_value=0) as show_details:
            window._show_part_details(0)
        show_details.assert_called_once()

        failed = PartResult('part0002', ROOT, error='读取失败')
        window._on_part_started(1, 'part0002')
        window._on_part_updated(1, failed)
        self.assertEqual('有异常', window.table.item(1, 1).text())
        self.assertEqual(['2', '2', '1', '1'],
                         [label.text() for label in window.metric_values.values()])

    def test_log_filter_keeps_multiline_errors_and_accepts_updates_when_collapsed(self):
        window = self.window
        window._display_log('[阶段完成] 输入扫描')
        window.btn_log_toggle.click()
        self.assertTrue(window.log_views.isHidden())
        window._display_log('[读取异常] 测试文件\n详细原因')
        window.findChild(QToolButton, "navigation-logs").click()
        self.assertFalse(window.log_views.isHidden())
        window.log_filter.setCurrentIndex(1)
        self.assertIs(window.log_views.currentWidget(), window.txt_log_warnings)
        self.assertEqual('[读取异常] 测试文件\n详细原因', window.txt_log_warnings.toPlainText())
        window.log_filter.setCurrentIndex(0)
        self.assertIn('[阶段完成] 输入扫描', window.txt_log.toPlainText())
        window.findChild(QToolButton, "navigation-configuration").click()
        self.assertTrue(window.log_views.isHidden())

    def test_combo_boxes_ignore_wheel_until_an_option_is_clicked(self):
        window = self.window
        window.resize(1280, 820)
        window.show()
        self.app.processEvents()
        combos = window.findChildren(type(window.analysis_workers))
        self.assertEqual(6, len(combos))

        original_indexes = [combo.currentIndex() for combo in combos]
        for combo in combos:
            local = QPointF(combo.width() / 2, combo.height() / 2)
            wheel = QWheelEvent(
                local, QPointF(combo.mapToGlobal(local.toPoint())),
                QPoint(), QPoint(0, -120), Qt.NoButton, Qt.NoModifier,
                Qt.ScrollUpdate, False)
            self.app.sendEvent(combo, wheel)

        self.assertEqual(original_indexes, [combo.currentIndex() for combo in combos])

        combo = window.analysis_workers
        combo.showPopup()
        self.app.processEvents()
        item = combo.model().index(1, 0)
        option_rect = combo.view().visualRect(item)
        self.assertTrue(combo.view().isVisible())
        self.assertTrue(option_rect.isValid())
        QTest.mouseClick(combo.view().viewport(), Qt.LeftButton,
                         pos=option_rect.center())
        self.app.processEvents()
        self.assertEqual(1, combo.currentIndex())

    def test_navigation_expands_the_selected_panels_and_retains_filters(self):
        window = self.window
        window.resize(1280, 820)
        window.show()
        window.findChild(QToolButton, "navigation-configuration").click()
        self.app.processEvents()
        original_width = window.card_res.width()
        original_log_height = window.card_log.height()
        window.ed_root.setText(str(ROOT))
        window.result_search.setText("part")
        window.log_filter.setCurrentIndex(1)

        def select(view):
            button = window.findChild(QToolButton, f"navigation-{view}")
            button.click()
            self.app.processEvents()
            self.assertTrue(button.isChecked())

        self.assertEqual(["分析", "结果", "日志"],
                         [window.findChild(QToolButton, f"navigation-{view}").text()
                          for view in ("configuration", "results", "logs")])
        select("results")
        self.assertFalse(window.card_cond.isVisible())
        self.assertFalse(window.card_log.isVisible())
        self.assertTrue(window.result_banner.isVisible())
        self.assertTrue(window.result_metrics.isVisible())
        self.assertGreater(window.card_res.width(), original_width)

        select("logs")
        self.assertFalse(window.result_banner.isVisible())
        self.assertFalse(window.result_metrics.isVisible())
        self.assertFalse(window.card_res.isVisible())
        self.assertFalse(window.card_cond.isVisible())
        self.assertTrue(window.log_views.isVisible())
        self.assertGreater(window.card_log.height(), original_log_height)
        self.assertEqual(1, window.log_filter.currentIndex())
        window._on_progress("分析分段", 1, 2)
        window._display_log("[读取异常] 后台更新")

        select("configuration")
        self.assertTrue(window.card_cond.isVisible())
        self.assertTrue(window.card_res.isVisible())
        self.assertTrue(window.card_log.isVisible())
        self.assertEqual(original_width, window.card_res.width())
        self.assertEqual(original_log_height, window.card_log.height())
        self.assertEqual(str(ROOT), window.ed_root.text())
        self.assertEqual("part", window.result_search.text())
        self.assertEqual("50%", window.progress_text.text())
        self.assertIn("后台更新", window.txt_log_warnings.toPlainText())

    def test_runtime_header_reports_worker_count_and_current_memory(self):
        window = self.window
        with patch('ego_checker.ui.window.resident_memory_bytes', return_value=438 * 1024**2) as memory:
            window._on_execution_mode((123, 456))
            self.assertEqual('并发（2 进程） · 内存 438 MiB', window.log_runtime.text())
            memory.assert_called_once_with((123, 456))
            window._on_execution_mode(())
            self.assertEqual('串行 · 内存 438 MiB', window.log_runtime.text())
            window._reset_run_buttons()
            self.assertEqual('待机 · 内存 438 MiB', window.log_runtime.text())
        with patch('ego_checker.ui.window.resident_memory_bytes', return_value=None):
            window._refresh_log_runtime()
            self.assertEqual('待机 · 内存 未取得', window.log_runtime.text())

    def test_progress_animates_towards_real_value_and_stops_on_pause(self):
        window = self.window
        window.show()
        window.findChild(QToolButton, "navigation-configuration").click()
        self.app.processEvents()
        bar = window.progress
        self.assertEqual(14, bar.height())
        bar.set_running(True)
        window._on_progress('分析分段', 2, 4)
        self.assertEqual('50%', window.progress_text.text())
        self.assertEqual(0, bar.value())
        self.assertEqual(QAbstractAnimation.Running, bar._sheen.state())
        QTest.qWait(260)
        self.assertEqual(2, bar.value())
        window._on_progress('分析分段', 3, 4)
        bar.set_running(False)
        self.assertEqual(3, bar.value())
        self.assertEqual(QAbstractAnimation.Stopped, bar._fill.state())
        self.assertEqual(QAbstractAnimation.Stopped, bar._sheen.state())

    def test_preparation_indicator_shows_phase_elapsed_and_switches_to_analysis(self):
        window = self.window
        window.show()
        window.findChild(QToolButton, "navigation-configuration").click()
        self.app.processEvents()
        window._preparation_active = True
        window._preparation_started = monotonic() - 65
        window._preparation_phase = '扫描数据目录'
        window.progress.set_running(True)
        window.progress.set_busy(True)
        window._refresh_preparation_indicator()

        self.assertEqual('准备中 · 已用 01:05', window.progress_text.text())
        self.assertEqual('正在准备分析 · 扫描数据目录',
                         window.statusBar().currentMessage())
        self.assertEqual(QAbstractAnimation.Running,
                         window.progress._busy_motion.state())

        window._on_progress('整次录制视频文件校验（1/2）', 0, 10)
        self.assertTrue(window.progress._busy)
        self.assertIn('整次录制视频文件校验', window.statusBar().currentMessage())
        window._on_progress('分析 part0001', 2, 10)
        self.assertFalse(window.progress._busy)
        self.assertEqual('20%', window.progress_text.text())
