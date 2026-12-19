"""左侧导航默认顺序、拖动排序与分析页定时入口。"""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QImage, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolButton

from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.export_view import ExportView
from ego_checker.ui.window import MainWindow, NAV_ITEMS, _navigation_icon


class NavigationOrderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.refresh_calls = []

        def record_refresh(_view, auto=False):
            self.refresh_calls.append(auto)

        patcher = patch.object(ExportView, "_refresh_roots", record_refresh)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.window = MainWindow()
        self.addCleanup(_destroy_main_window, self.window)
        self.addCleanup(self.window.close)

    def _show(self):
        self.window.resize(1280, 820)
        self.window.show()
        self.app.processEvents()

    def _labels(self):
        return [button.text() for button in self.window._nav_buttons]

    def _drag(self, button, global_point):
        start = button.rect().center()
        global_start = button.mapToGlobal(start)
        QApplication.sendEvent(button, QMouseEvent(
            QEvent.MouseButtonPress, QPointF(start), QPointF(global_start),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        local = QPointF(button.mapFromGlobal(global_point.toPoint()))
        QApplication.sendEvent(button, QMouseEvent(
            QEvent.MouseMove, local, QPointF(global_point),
            Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(button, QMouseEvent(
            QEvent.MouseButtonRelease, local, QPointF(global_point),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        self.app.processEvents()

    def test_export_is_first_by_default_and_selected(self):
        self._show()
        self.assertEqual([label for label, _view in NAV_ITEMS],
                         ["导出", "分析", "结果", "日志", "记录"])
        self.assertEqual(self._labels(), ["导出", "分析", "结果", "日志", "记录"])
        checked = [button.text() for button in self.window._nav_buttons
                   if button.isChecked()]
        self.assertEqual(checked, ["导出"])
        page = self.window._pages.get("export")
        self.assertIsNotNone(page)
        self.assertIs(self.window.workspace_stack.currentWidget(), page)
        self.assertEqual("日志导出", self.window.page_title.text())
        self.assertIn(True, self.refresh_calls)

    def test_every_navigation_item_has_a_visible_icon(self):
        """导航视图键与图标分支必须一一对应，不能出现空图标."""
        for label, view in NAV_ITEMS:
            image = _navigation_icon(view).pixmap(22, 22).toImage()
            image = image.convertToFormat(QImage.Format_Alpha8)
            ink = sum(
                image.pixelColor(x, y).alpha() > 30
                for y in range(image.height())
                for x in range(image.width())
            )
            self.assertGreater(ink, 0, f"{label}({view}) 图标为空")

    def test_dragging_navigation_button_reorders_without_switching_page(self):
        self._show()
        export = self.window.findChild(QToolButton, "navigation-export")
        host = self.window.nav_buttons_host
        bottom = QPointF(
            export.mapToGlobal(export.rect().center()).x(),
            host.mapToGlobal(host.rect().bottomLeft()).y() - 2)
        self._drag(export, bottom)
        self.assertEqual(self._labels(), ["分析", "结果", "日志", "记录", "导出"])
        self.assertEqual(
            [button.text() for button in self.window._nav_buttons if button.isChecked()],
            ["导出"])
        self.assertIs(self.window.workspace_stack.currentWidget(),
                      self.window._pages["export"])

        top = QPointF(
            export.mapToGlobal(export.rect().center()).x(),
            host.mapToGlobal(host.rect().topLeft()).y() - 2)
        self._drag(export, top)
        self.assertEqual(self._labels(), ["导出", "分析", "结果", "日志", "记录"])

    def test_clicking_navigation_still_switches_views(self):
        self._show()
        logs = self.window.findChild(QToolButton, "navigation-logs")
        logs.click()
        self.app.processEvents()
        self.assertTrue(logs.isChecked())
        self.assertTrue(self.window.log_views.isVisibleTo(self.window))
        self.assertFalse(self.window.card_cond.isVisible())

        configuration = self.window.findChild(
            QToolButton, "navigation-configuration")
        configuration.click()
        self.app.processEvents()
        self.assertTrue(configuration.isChecked())
        self.assertTrue(self.window.card_cond.isVisible())

    def test_mouse_clicking_navigation_switches_views(self):
        """真实鼠标按下/释放必须切换页面；eventFilter 不能吞掉普通点击."""
        self._show()
        logs = self.window.findChild(QToolButton, "navigation-logs")
        QTest.mouseClick(logs, Qt.LeftButton, Qt.NoModifier,
                         logs.rect().center())
        self.app.processEvents()
        self.assertTrue(logs.isChecked())
        self.assertTrue(self.window.log_views.isVisibleTo(self.window))
        self.assertFalse(self.window.card_cond.isVisible())

        configuration = self.window.findChild(
            QToolButton, "navigation-configuration")
        QTest.mouseClick(configuration, Qt.LeftButton, Qt.NoModifier,
                         configuration.rect().center())
        self.app.processEvents()
        self.assertTrue(configuration.isChecked())
        self.assertTrue(self.window.card_cond.isVisible())

    def test_navigation_click_survives_pointer_jitter(self):
        """按下后轻微移动未超过拖动距离时仍按普通点击处理."""
        self._show()
        export = self.window.findChild(QToolButton, "navigation-export")
        start = export.rect().center()
        global_start = export.mapToGlobal(start)
        QApplication.sendEvent(export, QMouseEvent(
            QEvent.MouseButtonPress, QPointF(start), QPointF(global_start),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        jitter = QPointF(start) + QPointF(3, 2)
        QApplication.sendEvent(export, QMouseEvent(
            QEvent.MouseMove, jitter,
            QPointF(export.mapToGlobal(jitter.toPoint())),
            Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        QApplication.sendEvent(export, QMouseEvent(
            QEvent.MouseButtonRelease, jitter,
            QPointF(export.mapToGlobal(jitter.toPoint())),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        self.app.processEvents()
        self.assertTrue(export.isChecked())
        self.assertEqual("日志导出", self.window.page_title.text())

    def test_schedule_entry_is_in_analysis_config_not_global_header(self):
        self._show()
        self.window.findChild(QToolButton, "navigation-configuration").click()
        self.app.processEvents()
        self.assertTrue(self.window.card_cond.isAncestorOf(
            self.window.btn_schedule))
        self.assertTrue(self.window.card_cond.isAncestorOf(
            self.window.lbl_schedule))
        self.assertTrue(self.window.schedule_panel.isVisibleTo(self.window))
        self.assertTrue(self.window.btn_schedule.isVisibleTo(self.window))
        self.assertEqual("未启用", self.window.lbl_schedule.text())
        self.assertEqual("按设定时间自动分析目录",
                         self.window.lbl_schedule_detail.text())

        self.window.findChild(QToolButton, "navigation-logs").click()
        self.app.processEvents()
        self.assertFalse(self.window.card_cond.isVisible())
        self.assertFalse(self.window.btn_schedule.isVisibleTo(self.window))
        self.assertFalse(self.window.lbl_schedule.isVisibleTo(self.window))

        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            self.window.findChild(QToolButton, "navigation-export").click()
        self.app.processEvents()
        self.assertFalse(self.window.btn_schedule.isVisibleTo(self.window))
        self.assertFalse(self.window.schedule_panel.isVisibleTo(self.window))
        page = self.window._pages.get("export")
        if page is not None:
            self.addCleanup(page.shutdown)


if __name__ == "__main__":
    unittest.main()
