"""User-visible failures retain the actual exception and failing stage."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox
from ego_checker.app.workflow import AnalysisTask
from ego_checker.runtime.run_log import RunLogWriter
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow
from tests.fixtures.recording_fixture import create_recording_fixture


class FailureMessageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = create_recording_fixture(self.root / 'input', include_drops=False)
        self.failures, self.done, self.logs, self.progress, self.stopped = [], [], [], [], []
        self.task = AnalysisTask(
            self.data, self.root / 'reports', {}, {}, log=self.logs.append,
            progress=lambda *args: self.progress.append(args),
            done=lambda *args: self.done.append(args), failed=self.failures.append,
            stopped=lambda: self.stopped.append(True))

    def test_report_memory_error_names_stage_and_does_not_complete(self):
        with patch('ego_checker.reporting.outputs.generate_html', side_effect=MemoryError()):
            self.task.run()
        self.assertEqual(len(self.failures), 1)
        self.assertIn('MemoryError', self.failures[0])
        self.assertIn('内存不足', self.failures[0])
        self.assertIn('生成合并 HTML 报告', self.failures[0])
        self.assertFalse(self.done)
        self.assertTrue(all(done < total for _, done, total in self.progress))
        self.assertIn('MemoryError', '\n'.join(self.logs))

    def test_context_memory_error_stops_before_later_stages(self):
        # GUI 默认走流式口径：分段分析完成后立即固化固定边界样本以便释放。
        # 该步骤内存不足必须中止整次分析，不执行相机跨段同步与报告。
        with patch('ego_checker.app.workflow.fc.extract_boundary_samples', side_effect=MemoryError()), \
                patch('ego_checker.app.workflow.fc.apply_cam_segment_context') as cameras, \
                patch('ego_checker.reporting.outputs.generate_html') as report:
            self.task.run()
        self.assertEqual(len(self.failures), 1)
        self.assertIn('分析 part', self.failures[0])
        self.assertIn('MemoryError', self.failures[0])
        cameras.assert_not_called()
        report.assert_not_called()
        self.assertFalse(self.done)

    def test_part_memory_error_stops_at_first_failed_part(self):
        with patch('ego_checker.app.workflow.fc.analyze_part', side_effect=MemoryError()) as analyze:
            self.task.run()
        self.assertEqual(analyze.call_count, 1)
        self.assertEqual(len(self.failures), 1)
        self.assertIn('MemoryError', self.failures[0])
        self.assertIn('分析 part', self.failures[0])
        self.assertFalse(self.done)

    def test_blank_exception_and_permission_error_keep_type_and_stage(self):
        for exc in (RuntimeError(), PermissionError('report permission denied'), TimeoutError()):
            with self.subTest(exception=type(exc).__name__):
                self.failures.clear()
                with patch('ego_checker.app.workflow.fc.discover_parts', side_effect=exc):
                    self.task.run()
                self.assertEqual(len(self.failures), 1)
                self.assertIn(type(exc).__name__, self.failures[0])
                self.assertIn('扫描数据目录', self.failures[0])
                if str(exc):
                    self.assertIn(str(exc), self.failures[0])

    def test_logging_failure_still_reaches_failed_callback(self):
        def broken_log(message):
            raise OSError('log write failed')
        self.task._emit_log = broken_log
        self.task.run()
        self.assertEqual(len(self.failures), 1)
        self.assertIn('OSError', self.failures[0])
        self.assertIn('log write failed', self.failures[0])

    def test_stopped_report_memory_error_reports_failure_not_success(self):
        self.task.stop()
        with patch('ego_checker.reporting.outputs.generate_html', side_effect=MemoryError()):
            self.task.run()
        self.assertEqual(len(self.failures), 1)
        self.assertIn('MemoryError', self.failures[0])
        self.assertIn('用户停止后生成报告失败', self.failures[0])
        self.assertFalse(self.done)
        self.assertFalse(self.stopped)

    def test_dialog_has_plain_selectable_text_log_path_and_empty_fallback(self):
        writer = RunLogWriter(self.root / 'run.log')
        window = MainWindow(run_log=writer)
        window.ed_root.setText(str(self.data))
        shown = []
        def inspect(dialog):
            shown.append(dialog.text())
            self.assertEqual(dialog.textFormat(), Qt.PlainText)
            self.assertTrue(dialog.textInteractionFlags() & Qt.TextSelectableByMouse)
            return QMessageBox.Ok
        try:
            with patch.object(QMessageBox, 'exec', inspect):
                for message in ('', '   ', 'RuntimeError: <report> failed'):
                    window._on_failed(message)
            self.assertEqual(len(shown), 3)
            for message in shown:
                self.assertIn(str(writer.path), message)
                self.assertIn(str(self.data), message)
                self.assertIn('错误', message)
            self.assertIn('未知异常', shown[0])
            self.assertIn('发生阶段：未提供', shown[0])
            self.assertIn('未知异常', shown[1])
            self.assertIn('<report> failed', shown[2])
            self.assertTrue(window.btn_run.isEnabled())
            self.assertFalse(window.btn_pause.isEnabled())
            self.assertFalse(window.btn_stop.isEnabled())
            self.assertIn('分析失败', window.statusBar().currentMessage())
        finally:
            window.close()
            _destroy_main_window(window)
            writer.close()

    def test_memory_error_marks_task_retryable_and_other_errors_do_not(self):
        with patch('ego_checker.app.workflow.fc.analyze_part', side_effect=MemoryError()):
            self.task.run()
        self.assertTrue(self.task.retryable)
        self.failures.clear()
        with patch('ego_checker.app.workflow.fc.discover_parts', side_effect=RuntimeError('x')):
            self.task.run()
        self.assertFalse(self.task.retryable)

    def test_dialog_offers_retry_for_memory_error_and_relaunches_same_task(self):
        with patch('ego_checker.app.workflow.fc.analyze_part', side_effect=MemoryError()):
            self.task.run()
        window = MainWindow()
        launched = []
        waits = []

        class StubWorker:
            def __init__(self, task):
                self.task = task

            def isRunning(self):
                return True

            def wait(self, timeout=None):
                waits.append(timeout)
                return True

        window.worker = StubWorker(self.task)
        try:
            def inspect(dialog):
                self.assertTrue(dialog.standardButtons() & QMessageBox.Retry)
                self.assertEqual(dialog.button(QMessageBox.Retry).text(), '重试')
                return QMessageBox.Retry
            with patch.object(QMessageBox, 'exec', inspect), \
                    patch.object(window, '_launch_worker',
                                 side_effect=lambda *args: launched.append(args)):
                window._on_failed(self.failures[0])
            self.assertEqual(len(waits), 1)
            self.assertEqual(launched, [(self.task.root, self.task.out_root,
                                         self.task.params, self.task.options)])
        finally:
            window.worker = None
            window.close()
            _destroy_main_window(window)

    def test_dialog_without_retryable_failure_keeps_single_ok_button(self):
        window = MainWindow()
        try:
            def inspect(dialog):
                self.assertEqual(dialog.standardButtons(), QMessageBox.Ok)
                return QMessageBox.Ok
            with patch.object(QMessageBox, 'exec', inspect), \
                    patch.object(window, '_launch_worker') as launch:
                window._on_failed('发生阶段：分析 part\n错误：RuntimeError：x')
            launch.assert_not_called()
        finally:
            window.close()
            _destroy_main_window(window)

    def test_retry_not_started_when_worker_still_running(self):
        with patch('ego_checker.app.workflow.fc.analyze_part', side_effect=MemoryError()):
            self.task.run()
        window = MainWindow()

        class StubWorker:
            def __init__(self, task):
                self.task = task

            def isRunning(self):
                return True

            def wait(self, timeout=None):
                return False

        window.worker = StubWorker(self.task)
        try:
            with patch.object(QMessageBox, 'exec', lambda dialog: QMessageBox.Retry), \
                    patch.object(window, '_launch_worker') as launch:
                window._on_failed(self.failures[0])
            launch.assert_not_called()
            self.assertTrue(window.btn_run.isEnabled())
        finally:
            window.worker = None
            window.close()
            _destroy_main_window(window)

    def test_dialog_survives_log_widget_failure_without_claiming_log_saved(self):
        window = MainWindow()
        shown = []
        try:
            with patch.object(window, '_append_log', side_effect=MemoryError()), \
                    patch.object(QMessageBox, 'exec', lambda dialog: shown.append(dialog.text())):
                window._on_failed('发生阶段：生成合并 HTML 报告\n错误：MemoryError：内存不足')
            self.assertEqual(len(shown), 1)
            self.assertIn('内存不足', shown[0])
            self.assertIn('界面日志更新失败', shown[0])
            self.assertIn('日志文件不可用', shown[0])
        finally:
            window.close()
            _destroy_main_window(window)


if __name__ == '__main__':
    unittest.main()
