"""导出页、分析页定时面板与定时对话框的离线构建和默认值检查。"""
import json
import os
from datetime import datetime
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QDateTime, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import (
    QApplication, QLabel, QMessageBox, QPushButton, QToolButton,
)

from ego_checker.analysis_schedule import (
    MODE_SCHEDULED, REPEAT_DAILY, REPEAT_ONCE, ScheduleSettings,
)
from ego_checker.relay import config
from ego_checker.relay.exporter import ExportOutcome
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.export_view import ExportView
from ego_checker.ui.export_workers import CountWorker
from ego_checker.ui.schedule_dialog import ScheduleDialog
from ego_checker.ui.window import MainWindow


class ExportViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._settings_tmp = tempfile.TemporaryDirectory(prefix="export-settings-")
        self.addCleanup(self._settings_tmp.cleanup)
        self.settings_path = Path(self._settings_tmp.name) / "export_settings.json"
        patcher = patch.object(config, "EXPORT_SETTINGS", self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_export_page_builds_with_expected_defaults(self):
        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            view = ExportView()
        self.addCleanup(view.shutdown)
        self.addCleanup(view.deleteLater)
        self.assertTrue(view.chk_app.isChecked())
        self.assertTrue(view.chk_sdk.isChecked())
        self.assertTrue(view.chk_firmware.isChecked())
        self.assertFalse(view.chk_mobile.isChecked())
        self.assertTrue(view.chk_zip.isChecked())
        self.assertFalse(view.chk_incremental.isChecked())
        self.assertEqual("range", view.cmb_filter.currentData())
        self.assertTrue(view.filter_range.isVisibleTo(view))
        self.assertFalse(view.filter_all.isVisibleTo(view))
        self.assertEqual(0, view.dt_start.dateTime().time().hour())
        self.assertEqual(0, view.dt_start.dateTime().time().minute())
        self.assertTrue(view.cmb_ble.isVisibleTo(view))
        self.assertEqual("就绪", view.lbl_phase.text())
        self.assertFalse(view.btn_cancel.isEnabled())
        self.assertFalse(view.btn_open_export.isEnabled())
        self.assertTrue(view.btn_export.isEnabled())

        texts = [label.text() for label in view.findChildren(QLabel)]
        self.assertNotIn("日志导出", texts)
        self.assertNotIn("密码", texts)
        self.assertFalse(any(
            text.startswith("收集 EGOViewer 本机日志") for text in texts))
        self.assertFalse(any(
            text.startswith("扫描只列出 EGO 设备") for text in texts))
        self.assertTrue(any(
            "扫描只列出 EGO 设备" in label.toolTip()
            for label in view.findChildren(QLabel)))
        self.assertEqual("扫描设备", view.btn_ble_scan.text())
        self.assertEqual("Wi-Fi 密码（开放网络留空）",
                         view.ed_password.placeholderText())

        index = view.cmb_filter.findData("days")
        view.cmb_filter.setCurrentIndex(index)
        self.app.processEvents()
        self.assertTrue(view.filter_days.isVisibleTo(view))
        self.assertFalse(view.filter_all.isVisibleTo(view))

        view.chk_mobile.setChecked(True)
        self.app.processEvents()
        self.assertTrue(view.cmb_mobile.isEnabled())
        self.assertTrue(view.btn_scan_mobile.isEnabled())
        self.assertFalse(hasattr(view, "btn_bundle"))

    def test_ble_provisioning_is_above_the_log_source(self):
        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            view = ExportView()
        self.addCleanup(view.shutdown)
        self.addCleanup(view.deleteLater)
        view.resize(720, 1200)
        view.show()
        self.app.processEvents()
        ble_y = view.cmb_ble.mapTo(view, view.cmb_ble.rect().topLeft()).y()
        root_y = view.cmb_root.mapTo(view, view.cmb_root.rect().topLeft()).y()
        self.assertLess(ble_y, root_y)

    def test_filter_combo_wheel_does_not_change_selection(self):
        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            view = ExportView()
        self.addCleanup(view.shutdown)
        self.addCleanup(view.deleteLater)
        start = view.cmb_filter.currentIndex()
        event = QWheelEvent(
            QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, -120),
            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        self.app.sendEvent(view.cmb_filter, event)
        self.assertEqual(start, view.cmb_filter.currentIndex())
        up = QWheelEvent(
            QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, 120),
            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        self.app.sendEvent(view.cmb_filter, up)
        self.assertEqual(start, view.cmb_filter.currentIndex())

    def test_log_source_combos_ignore_wheel(self):
        view = self._make_view()
        view.cmb_root.addItem(r"C:/EGOViewer/A", r"C:/EGOViewer/A")
        view.cmb_root.addItem(r"C:/EGOViewer/B", r"C:/EGOViewer/B")
        view.cmb_root.setCurrentIndex(0)
        view.cmb_mobile.addItem("phone-1", "phone-1")
        view.cmb_mobile.addItem("phone-2", "phone-2")
        view.cmb_mobile.setCurrentIndex(0)

        def wheel(delta):
            return QWheelEvent(
                QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, delta),
                Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)

        for widget in (view.cmb_root, view.cmb_root.lineEdit(),
                       view.cmb_mobile):
            for delta in (-120, 120):
                self.app.sendEvent(widget, wheel(delta))
        self.assertEqual(0, view.cmb_root.currentIndex())
        self.assertEqual(r"C:/EGOViewer/A", view.cmb_root.currentText())
        self.assertEqual(0, view.cmb_mobile.currentIndex())

    def test_time_range_now_actions_and_clock_follow(self):
        view = self._make_view()
        view.resize(720, 1200)
        view.show()
        self.app.processEvents()
        fixed = QDateTime(2026, 12, 4, 16, 52, 31)
        with patch("ego_checker.ui.export_view._system_now",
                   return_value=fixed):
            view._on_range_start_now()
            view._on_range_end_now()
        self.assertEqual(fixed, view.dt_start.dateTime())
        self.assertEqual(fixed, view.dt_end.dateTime())
        self.assertTrue(view._range_follow)

        later = QDateTime(2026, 12, 4, 17, 5, 0)
        with patch("ego_checker.ui.export_view._system_now",
                   return_value=later), \
                patch.object(view, "_schedule_counts") as schedule:
            view._refresh_range_end()
        self.assertEqual(later, view.dt_end.dateTime())
        self.assertTrue(view._range_follow)
        self.assertTrue(schedule.called)

    def test_manual_end_change_stops_follow_until_now_action(self):
        view = self._make_view()
        with patch("ego_checker.ui.export_view._system_now",
                   return_value=QDateTime(2026, 12, 4, 16, 52, 31)):
            view._on_range_end_now()
        manual = QDateTime(2026, 12, 3, 9, 0, 0)
        view.dt_end.setDateTime(manual)
        self.assertFalse(view._range_follow)

        later = QDateTime(2026, 12, 4, 18, 0, 0)
        with patch("ego_checker.ui.export_view._system_now",
                   return_value=later):
            view._refresh_range_end()
            self.assertEqual(manual, view.dt_end.dateTime())
            view._on_range_end_now()
        self.assertTrue(view._range_follow)
        self.assertEqual(later, view.dt_end.dateTime())

    def test_range_follow_continues_while_end_field_has_focus(self):
        """焦点停在结束时间输入框时也要继续跟随，不能停在旧时间。"""
        view = self._make_view()
        view.resize(720, 1200)
        view.show()
        self.app.processEvents()
        view.dt_end.setFocus()
        self.app.processEvents()
        self.assertTrue(view.dt_end.hasFocus())
        later = QDateTime(2026, 12, 4, 18, 0, 0)
        with patch("ego_checker.ui.export_view._system_now",
                   return_value=later), \
                patch.object(view, "_schedule_counts"):
            view._refresh_range_end()
        self.assertEqual(later, view.dt_end.dateTime())

    def test_range_follow_updates_while_range_is_hidden(self):
        """切到其它筛选方式或其它页面时也继续取最新系统时间。"""
        view = self._make_view()
        view.cmb_filter.setCurrentIndex(view.cmb_filter.findData("days"))
        self.app.processEvents()
        self.assertFalse(view.filter_range.isVisibleTo(view))
        later = QDateTime(2026, 12, 4, 18, 0, 0)
        with patch("ego_checker.ui.export_view._system_now",
                   return_value=later), \
                patch.object(view, "_schedule_counts"):
            view._refresh_range_end()
        self.assertEqual(later, view.dt_end.dateTime())

    def test_time_range_fields_use_aligned_form_rows(self):
        view = self._make_view()
        view.resize(720, 1200)
        view.show()
        self.app.processEvents()
        self.assertIs(view.filter_range, view.dt_start.parentWidget())
        self.assertIs(view.filter_range, view.dt_end.parentWidget())
        self.assertEqual(view.dt_start.width(), view.dt_end.width())
        start_x = view.dt_start.mapTo(
            view, view.dt_start.rect().topLeft()).x()
        end_x = view.dt_end.mapTo(view, view.dt_end.rect().topLeft()).x()
        self.assertEqual(start_x, end_x)
        self.assertFalse(hasattr(view, "chk_range_follow"))
        self.assertFalse(any("结束时间跟随系统时间" in label.text()
                             for label in view.filter_range.findChildren(QLabel)))
        labels = [label.text() for label in view.filter_range.findChildren(QLabel)]
        self.assertIn("起始时间", labels)
        self.assertIn("结束时间", labels)

    def test_time_range_edits_ignore_wheel(self):
        """滚轮滚动页面时，起始/结束时间不能被改变。"""
        view = self._make_view()
        view.resize(720, 1200)
        view.show()
        self.app.processEvents()
        view._range_follow_timer.stop()

        def wheel(delta):
            return QWheelEvent(
                QPointF(10, 10), QPointF(10, 10), QPoint(0, 0),
                QPoint(0, delta), Qt.NoButton, Qt.NoModifier,
                Qt.NoScrollPhase, False)

        for edit in (view.dt_start, view.dt_end):
            before = edit.dateTime()
            edit.setFocus()
            self.app.processEvents()
            for delta in (-120, 120):
                self.app.sendEvent(edit, wheel(delta))
            self.assertEqual(before, edit.dateTime())

    def test_start_time_popup_offers_now_action(self):
        """起始时间日历弹层提供「此刻」，点击定位到当前系统时间。"""
        view = self._make_view()
        view.resize(720, 1200)
        view.show()
        self.app.processEvents()
        calendar = view.dt_start.calendarWidget()
        start_buttons = [button for button in calendar.findChildren(QPushButton)
                         if button.text() == "此刻"]
        self.assertEqual(1, len(start_buttons))
        self.assertIs(calendar, start_buttons[0].parentWidget())
        self.assertGreaterEqual(
            calendar.minimumHeight(),
            calendar.sizeHint().height() + start_buttons[0].sizeHint().height())
        end_buttons = [button for button in
                       view.dt_end.calendarWidget().findChildren(QPushButton)
                       if button.text() == "此刻"]
        self.assertEqual([], end_buttons)

        fixed = QDateTime(2026, 12, 4, 18, 30, 5)
        with patch("ego_checker.ui.export_view._system_now",
                   return_value=fixed):
            start_buttons[0].click()
        self.assertEqual(fixed, view.dt_start.dateTime())

    def test_ble_and_wifi_scan_rows_are_aligned(self):
        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            view = ExportView()
        self.addCleanup(view.shutdown)
        self.addCleanup(view.deleteLater)
        view.resize(720, 1200)
        view.show()
        self.app.processEvents()
        self.assertEqual(view.cmb_ble.width(), view.cmb_ssid.width())
        self.assertEqual(view.btn_ble_scan.width(), view.btn_wifi_scan.width())
        ble_x = view.btn_ble_scan.mapTo(
            view, view.btn_ble_scan.rect().topLeft()).x()
        wifi_x = view.btn_wifi_scan.mapTo(
            view, view.btn_wifi_scan.rect().topLeft()).x()
        self.assertEqual(ble_x, wifi_x)
        self.assertEqual(view.btn_ble_scan.width(),
                         view.btn_wifi_scan.width())
        self.assertEqual(
            view.cmb_ble.width() + view.btn_ble_scan.width() + 6,
            view.ed_password.width())

    def test_root_path_starts_at_beginning_with_full_tooltip(self):
        long_path = r"D:\2_projects\EGOViewer\build\deep\nested\EGOViewer"
        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            view = ExportView()
        self.addCleanup(view.shutdown)
        self.addCleanup(view.deleteLater)
        view._on_roots([long_path])
        self.app.processEvents()
        self.assertEqual(0, view.cmb_root.lineEdit().cursorPosition())
        self.assertEqual(long_path, view.cmb_root.toolTip())

    def test_rescan_selects_newest_ego_viewer_version(self):
        view = self._make_view()
        with tempfile.TemporaryDirectory(prefix="ego-viewer-") as tmp:
            old = Path(tmp) / "EGOViewer_v2.0.17_202610152231_6f55ace5_win_x64"
            new = Path(tmp) / "EGOViewer_v2.0.18_202610202306_1addb669_win_x64"
            for path in (old, new):
                path.mkdir()
                (path / "EGOViewer.exe").write_bytes(b"")
            view._scan_auto = True
            view._known_roots_before = []
            view._on_roots([str(old)])
            self.assertEqual(str(old), view.cmb_root.currentText())
            view._scan_auto = False
            view._known_roots_before = list(view._known_roots)
            view._on_roots([str(old), str(new)])
        self.assertEqual(str(new), view.cmb_root.currentText())

    def test_selected_ego_viewer_root_is_saved_and_restored(self):
        with tempfile.TemporaryDirectory(prefix="ego-viewer-") as tmp:
            old = Path(tmp) / "EGOViewer_v2.0.17_202610152231_6f55ace5_win_x64"
            new = Path(tmp) / "EGOViewer_v2.0.18_202610202306_1addb669_win_x64"
            for path in (old, new):
                path.mkdir()
                (path / "EGOViewer.exe").write_bytes(b"")
            view = self._make_view()
            view._scan_auto = False
            view._known_roots_before = []
            view._on_roots([str(old), str(new)])
            self.assertEqual(str(new), view.cmb_root.currentText())
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            self.assertEqual(str(new), saved["ego_viewer_root"])

            restored = self._make_view()
            restored._scan_auto = True
            restored._known_roots_before = []
            restored._on_roots([str(old)])
            self.assertEqual(str(new), restored.cmb_root.currentText())

    def test_provisioned_device_ip_is_passed_to_export(self):
        with tempfile.TemporaryDirectory(prefix="export-view-") as scratch:
            root = Path(scratch) / "EGOViewer"
            root.mkdir()
            (root / "EGOViewer.exe").write_bytes(b"")
            with patch.object(ExportView, "_refresh_roots",
                              lambda self, auto=False: None):
                view = ExportView()
            self.addCleanup(view.shutdown)
            self.addCleanup(view.deleteLater)
            view.cmb_root.addItem(str(root), str(root))
            view.cmb_root.setCurrentIndex(0)
            view.ed_out.setText(str(Path(scratch) / "out"))
            view.chk_firmware.setChecked(False)
            view._device_ip = "10.9.82.9"
            request = view._build_request()
            self.assertIsNotNone(request)
            self.assertEqual("10.9.82.9", request.device_host)

    def _make_view(self):
        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            view = ExportView()
        self.addCleanup(view.shutdown)
        self.addCleanup(view.deleteLater)
        return view

    def test_category_count_labels_show_filtered_number(self):
        view = self._make_view()
        view._on_counts({"app": 2, "sdk": 0})
        self.assertEqual("[2 个]", view.lbl_count_app.text())
        self.assertEqual("[未找到]", view.lbl_count_sdk.text())

    def test_count_worker_applies_range_filter(self):
        with tempfile.TemporaryDirectory(prefix="export-count-") as scratch:
            root = Path(scratch) / "EGOViewer"
            logdir = root / "Log"
            logdir.mkdir(parents=True)
            (root / "EGOViewer.exe").write_bytes(b"")
            log = logdir / "EGOViewer_20261203_142200.log"
            log.write_text("app log\n", encoding="utf-8")
            stamp = time.mktime(datetime(2026, 12, 3, 14, 22).timetuple())
            os.utime(log, (stamp, stamp))
            today0 = time.mktime(datetime(2026, 12, 4, 0, 0).timetuple())
            worker = CountWorker(
                str(root), {"start": today0, "end": time.time()},
                ["app"], False)
            results = []
            worker.result.connect(results.append)
            worker.run()   # 直接同步执行，不启动事件循环
            self.assertEqual([{"app": 0, "sdk": 0}], results)

    def test_export_done_asks_and_reveals_zip(self):
        view = self._make_view()
        outcome = ExportOutcome(
            export_dir="C:/tmp/EGO_export_x",
            zip_path="C:/tmp/EGO_export_x.zip",
            collected_files=1, size_bytes=10)
        with patch("ego_checker.ui.export_view.QMessageBox.question",
                   return_value=QMessageBox.Yes) as question, \
                patch.object(view, "_reveal_target") as reveal, \
                patch("ego_checker.ui.export_view.exporter.commit_incremental"):
            view._on_export_done(outcome)
        self.assertTrue(question.called)
        reveal.assert_called_once_with("C:/tmp/EGO_export_x.zip")

    def test_pack_done_asks_and_reveals_zip(self):
        view = self._make_view()
        with patch("ego_checker.ui.export_view.QMessageBox.question",
                   return_value=QMessageBox.Yes) as question, \
                patch.object(view, "_reveal_target") as reveal, \
                patch("ego_checker.ui.export_view.exporter.commit_incremental"):
            view._on_pack_done("C:/tmp/pkg.zip")
        self.assertTrue(question.called)
        reveal.assert_called_once_with("C:/tmp/pkg.zip")

    def test_no_logs_failure_offers_widening(self):
        view = self._make_view()
        with patch("ego_checker.ui.export_view.QMessageBox.question",
                   return_value=QMessageBox.Yes) as question, \
                patch("ego_checker.ui.export_view.QMessageBox.critical") as critical:
            view._on_failed(
                "在所选时间段（2026-12-04 00:00:00 ～ 2026-12-04 10:00:00）"
                "内未找到任何日志。请把「时间段」放宽（起点可往前调），"
                "或改用「手动勾选文件」。", "export")
        self.assertTrue(question.called)
        critical.assert_not_called()
        self.assertEqual("export", view._retry_widen)

    def test_widened_range_uses_earliest_stamp_and_retries(self):
        view = self._make_view()
        view.dt_end.setDateTime(QDateTime(2026, 1, 1, 0, 0, 0))
        self.assertFalse(view._range_follow)
        fixed = QDateTime(2026, 12, 4, 17, 0, 0)
        with patch.object(view, "_start_export") as start_export, \
                patch("ego_checker.ui.export_view._system_now",
                      return_value=fixed):
            view._apply_widened_range(
                {"app": [{"stamp": 1000.0}], "sdk": []}, "export")
        start_export.assert_called_once_with()
        self.assertEqual("range", view.cmb_filter.currentData())
        self.assertEqual(999, view.dt_start.dateTime().toSecsSinceEpoch())
        self.assertEqual(fixed, view.dt_end.dateTime())
        self.assertTrue(view._range_follow)

    def test_widened_range_without_stamps_falls_back_to_all(self):
        view = self._make_view()
        with patch.object(view, "_start_export") as start_export:
            view._apply_widened_range({}, "export")
        start_export.assert_called_once_with()
        self.assertEqual("all", view.cmb_filter.currentData())

    def test_worker_finished_triggers_pending_widen_retry(self):
        view = self._make_view()
        with patch.object(view, "_widen_range_and_retry") as widen:
            view._retry_widen = "pack"
            view._on_worker_finished()
        widen.assert_called_once_with("pack")
        self.assertEqual("", view._retry_widen)

    def test_no_logs_retry_survives_finished_before_answer(self):
        view = self._make_view()

        def answer(*_args):
            # 模拟：弹窗还开着时后台 worker 已发出 finished
            view._on_worker_finished()
            return QMessageBox.Yes

        with patch("ego_checker.ui.export_view.QMessageBox.question",
                   side_effect=answer), \
                patch.object(view, "_busy", return_value=False), \
                patch.object(view, "_widen_range_and_retry") as widen:
            view._on_failed(
                "在所选时间段内未找到任何日志。请把「时间段」放宽。", "export")
            self.app.processEvents()
        widen.assert_called_once_with("export")

    def test_main_window_opens_export_page_without_schedule_entry(self):
        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            window = MainWindow()
        self.addCleanup(_destroy_main_window, window)
        self.addCleanup(window.close)
        window.resize(1280, 820)
        window.show()
        self.app.processEvents()
        page = window._pages.get("export")
        self.assertIsInstance(page, ExportView)
        self.addCleanup(page.shutdown)
        self.assertIs(window.workspace_stack.currentWidget(), page)
        self.assertTrue(window.findChild(
            QToolButton, "navigation-export").isChecked())
        self.assertEqual("日志导出", window.page_title.text())
        self.assertFalse(window.btn_schedule.isVisibleTo(window))
        self.assertFalse(window.schedule_panel.isVisibleTo(window))

    def test_analysis_page_schedule_panel_shows_status_summary(self):
        class FakeScheduler:
            def __init__(self, settings):
                self.settings = settings
                self.available = True

            def last_run_text(self):
                return "上次运行：—"

            def stop(self):
                pass

        with patch.object(ExportView, "_refresh_roots",
                          lambda self, auto=False: None):
            window = MainWindow()
        self.addCleanup(_destroy_main_window, window)
        self.addCleanup(window.close)
        window.resize(1280, 820)
        window.show()
        window.findChild(QToolButton, "navigation-configuration").click()
        self.app.processEvents()
        self.assertTrue(window.card_cond.isAncestorOf(window.schedule_panel))
        self.assertTrue(window.schedule_panel.isVisibleTo(window))
        self.assertEqual("未启用", window.lbl_schedule.text())
        self.assertEqual("按设定时间自动分析目录",
                         window.lbl_schedule_detail.text())

        settings = ScheduleSettings(
            mode=MODE_SCHEDULED,
            enabled=True,
            repeat=REPEAT_DAILY,
            time="03:30",
            data_roots=["D:/recordings/a", "D:/recordings/b"],
            data_root="D:/recordings/a",
            next_run="2026-12-04T03:30:00",
        )
        scheduler = FakeScheduler(settings)
        window._scheduler = scheduler
        window._update_schedule_labels()
        self.assertEqual("下次 2026-12-04 03:30",
                         window.lbl_schedule.text())
        self.assertEqual("每天 · 2 个目录",
                         window.lbl_schedule_detail.text())

        settings.enabled = False
        window._update_schedule_labels()
        self.assertEqual("已暂停", window.lbl_schedule.text())
        self.assertEqual("每天 03:30 · 2 个目录",
                         window.lbl_schedule_detail.text())

        settings.enabled = True
        scheduler.available = False
        window._update_schedule_labels()
        self.assertEqual("另一实例负责定时", window.lbl_schedule.text())
        self.assertEqual("本实例不执行；保存的配置不变",
                         window.lbl_schedule_detail.text())


class ScheduleDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="schedule-ui-")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name) / "recordings"
        self.root.mkdir()
        self.settings = ScheduleSettings(
            mode="scheduled",
            enabled=False,
            repeat=REPEAT_DAILY,
            time="03:30",
            data_roots=[str(self.root)],
            data_root=str(self.root),
            out_root=str(Path(self.scratch.name) / "reports"),
            independent_output=True,
            catch_up=False,
            grace_minutes=45,
        )

    def test_dialog_uses_workbench_theme(self):
        dialog = ScheduleDialog(self.settings, from_disk=True)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual("workbench", dialog.objectName())
        self.assertIn("QWidget#workbench", dialog.styleSheet())
        self.assertGreaterEqual(len(dialog.findChildren(QLabel)), 5)

    def test_saved_values_and_once_date_visibility(self):
        dialog = ScheduleDialog(self.settings, from_disk=True)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual([str(self.root)], dialog.roots())
        self.assertEqual("03:30", dialog.ed_time.time().toString("HH:mm"))
        self.assertEqual(REPEAT_DAILY, dialog.cmb_repeat.currentData())
        self.assertFalse(dialog.ed_date.isVisibleTo(dialog))
        self.assertFalse(dialog.chk_enabled.isChecked())
        self.assertFalse(dialog.chk_catchup.isChecked())
        self.assertTrue(dialog.chk_independent.isChecked())
        self.assertEqual(45, dialog.sp_grace.value())

        values = dialog.values()
        self.assertEqual([str(self.root)], values["data_roots"])
        self.assertEqual(REPEAT_DAILY, values["repeat"])
        self.assertEqual("03:30", values["time"])
        self.assertIsNone(values["date"])
        self.assertFalse(values["enabled"])
        self.assertFalse(values["run_now"])

        index = dialog.cmb_repeat.findData(REPEAT_ONCE)
        dialog.cmb_repeat.setCurrentIndex(index)
        self.app.processEvents()
        self.assertTrue(dialog.ed_date.isVisibleTo(dialog))
        self.assertIsNotNone(dialog.values()["date"])

    def test_save_enables_schedule_and_pause_keeps_configuration(self):
        dialog = ScheduleDialog(self.settings, from_disk=True)
        self.addCleanup(dialog.deleteLater)
        dialog._accept_save()
        self.assertTrue(dialog.chk_enabled.isChecked())
        self.assertTrue(dialog.values()["enabled"])

        paused = ScheduleDialog(self.settings, from_disk=True)
        self.addCleanup(paused.deleteLater)
        paused.chk_enabled.setChecked(True)
        paused._accept_pause()
        self.assertFalse(paused.chk_enabled.isChecked())
        self.assertFalse(paused.values()["enabled"])
        self.assertEqual([str(self.root)], paused.values()["data_roots"])


if __name__ == "__main__":
    unittest.main()
