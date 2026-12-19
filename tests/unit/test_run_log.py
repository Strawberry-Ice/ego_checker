"""Persistent analysis log contracts."""

from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from ego_checker.runtime.run_log import (
    RunLogWriter, install_python_exception_logging,
    restore_python_exception_logging,
)
import ego_checker.app.cli as app_cli
from ego_checker.app.workflow import AnalysisTask
from ego_checker.ui.window import MainWindow
from ego_checker.ui.worker import AnalysisWorker


class RunLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_source_run_creates_tool_log_and_flushes_each_message(self):
        with tempfile.TemporaryDirectory() as directory, patch(
                "ego_checker.runtime.run_log.application_directory",
                return_value=Path(directory)):
            writer = RunLogWriter.create(now=datetime(2026, 10, 31, 12, 34, 56))
            try:
                writer.write("开始分析")
                writer.write("异常首行\ntraceback 详情")

                self.assertEqual(writer.path.parent, Path(directory) / "log")
                self.assertEqual(writer.path.name, "analysis_20261031_123456_000000.log")
                content = writer.path.read_text(encoding="utf-8-sig")
                self.assertIn("开始分析", content)
                self.assertIn("异常首行", content)
                self.assertIn("traceback 详情", content)
                self.assertEqual(len(content.splitlines()), 3)
            finally:
                writer.close()

    def test_repeated_timestamp_uses_a_new_file_without_overwrite(self):
        when = datetime(2026, 10, 31, 12, 34, 56)
        with tempfile.TemporaryDirectory() as directory, patch(
                "ego_checker.runtime.run_log.application_directory",
                return_value=Path(directory)):
            first = RunLogWriter.create(now=when)
            second = RunLogWriter.create(now=when)
            try:
                first.write("first")
                second.write("second")
                self.assertNotEqual(first.path, second.path)
                self.assertIn("first", first.path.read_text(encoding="utf-8-sig"))
                self.assertNotIn("first", second.path.read_text(encoding="utf-8-sig"))
            finally:
                first.close()
                second.close()

    def test_frozen_run_writes_beside_executable(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(sys, "frozen", True, create=True), \
                patch.object(sys, "executable", str(Path(directory) / "EGOChecker.exe")):
            writer = RunLogWriter.create(now=datetime(2026, 10, 31, 12, 34, 56))
            try:
                self.assertEqual(writer.path.parent.resolve(),
                                 (Path(directory) / "log").resolve())
            finally:
                writer.close()

    def test_worker_persists_before_emitting_gui_log(self):
        with tempfile.TemporaryDirectory() as directory, patch(
                "ego_checker.runtime.run_log.application_directory",
                return_value=Path(directory)):
            writer = RunLogWriter.create()
            try:
                worker = AnalysisWorker(directory, directory, {}, {},
                                        log_sink=writer.write)
                worker.task._log("worker message")
                self.assertIn(
                    "worker message", writer.path.read_text(encoding="utf-8-sig"))
            finally:
                writer.close()

    def test_analysis_failure_persists_traceback_before_failed_callback(self):
        with tempfile.TemporaryDirectory() as directory, patch(
                "ego_checker.runtime.run_log.application_directory",
                return_value=Path(directory)):
            writer = RunLogWriter.create()
            failures = []
            task = AnalysisTask(
                directory, directory, {}, {}, log=writer.write,
                progress=lambda *_: None, done=lambda *_: None,
                failed=failures.append, stopped=lambda: None)
            try:
                with patch("ego_checker.app.workflow.fc.discover_parts",
                           side_effect=RuntimeError("diagnostic boom")):
                    task.run()
                content = writer.path.read_text(encoding="utf-8-sig")
                self.assertEqual(len(failures), 1)
                self.assertIn("RuntimeError：diagnostic boom", failures[0])
                self.assertIn("发生阶段：扫描数据目录", failures[0])
                self.assertIn("Traceback (most recent call last)", content)
                self.assertIn("RuntimeError: diagnostic boom", content)
            finally:
                writer.close()

    def test_uncaught_exception_hook_forwards_traceback_to_window(self):
        import threading
        old_sys_hook = sys.excepthook
        old_thread_hook = threading.excepthook
        old_unraisable_hook = sys.unraisablehook
        sys.excepthook = lambda *_: None
        threading.excepthook = lambda *_: None
        sys.unraisablehook = lambda *_: None
        with tempfile.TemporaryDirectory() as directory, patch(
                "ego_checker.runtime.run_log.application_directory",
                return_value=Path(directory)):
            writer = RunLogWriter.create()
            try:
                install_python_exception_logging(writer)
                try:
                    raise ValueError("uncaught diagnostic")
                except ValueError:
                    sys.excepthook(*sys.exc_info())
                    exc_type, exc_value, exc_traceback = sys.exc_info()
                threading.excepthook(SimpleNamespace(
                    exc_type=exc_type, exc_value=exc_value,
                    exc_traceback=exc_traceback,
                    thread=SimpleNamespace(name="diagnostic-worker")))
                sys.unraisablehook(SimpleNamespace(
                    exc_type=exc_type, exc_value=exc_value,
                    exc_traceback=exc_traceback, object="diagnostic-object",
                    err_msg="diagnostic-unraisable"))
                content = writer.path.read_text(encoding="utf-8-sig")
                self.assertIn("未捕获Python异常", content)
                self.assertIn("ValueError: uncaught diagnostic", content)
                self.assertIn("未捕获线程异常", content)
                self.assertIn("线程: diagnostic-worker", content)
                self.assertIn("无法传播的Python异常", content)
                self.assertIn("diagnostic-unraisable", content)
            finally:
                writer.close()
                sys.excepthook = old_sys_hook
                threading.excepthook = old_thread_hook
                sys.unraisablehook = old_unraisable_hook

    def test_runtime_header_records_tool_and_process_identity(self):
        with tempfile.TemporaryDirectory() as directory, patch(
                "ego_checker.runtime.run_log.application_directory",
                return_value=Path(directory)):
            writer = RunLogWriter.create()
            try:
                writer.write_runtime_header()
                content = writer.path.read_text(encoding="utf-8-sig")
                self.assertIn("[工具启动] 数采分析工具", content)
                self.assertIn("应用版本:", content)
                self.assertIn("进程: PID=", content)
                self.assertIn("操作系统:", content)
                self.assertIn("Python:", content)
                self.assertIn("工具目录:", content)
                self.assertIn("日志文件:", content)
            finally:
                writer.close()

    def test_gui_entry_creates_log_before_starting_application(self):
        class Writer:
            events = []

            def enable_fault_handler(self):
                self.events.append("fault")

            def write_runtime_header(self):
                self.events.append("header")

            def write(self, message):
                self.events.append(str(message))

        writer = Writer()
        with patch.object(sys, "argv", ["EGOChecker.exe"]), patch(
                "ego_checker.runtime.run_log.RunLogWriter.create",
                return_value=writer) as create, patch(
                    "ego_checker.runtime.run_log.install_python_exception_logging") as hooks, patch(
                        "ego_checker.ui.application.main", return_value=17) as gui_main:
            result = app_cli.main()

        self.assertEqual(result, 17)
        create.assert_called_once_with()
        hooks.assert_called_once_with(writer)
        self.assertEqual(writer.events, ["fault", "header"])
        gui_main.assert_called_once_with(
            run_log=writer,
            log_error="",
            python_exception_hooks=hooks.return_value,
        )

    def test_gui_lifecycle_writes_startup_qt_and_normal_exit(self):
        script = r'''
import os
from pathlib import Path
import ego_checker.runtime.run_log as run_log
run_log.application_directory = lambda: Path(os.environ["EGO_LOG_TEST_ROOT"])
import ego_checker.ui.application as application
original_create = application.create_application
def create_application(argv=None):
    app = original_create(argv)
    from PySide6.QtCore import QTimer
    QTimer.singleShot(100, app.quit)
    return app
application.create_application = create_application
from ego_checker.app.cli import main
raise SystemExit(main())
'''
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
                       EGO_LOG_TEST_ROOT=directory,
                       PYTHONDONTWRITEBYTECODE="1")
            env["PYTHONPATH"] = os.pathsep.join(
                [str(ROOT / "src"), str(ROOT), env.get("PYTHONPATH", "")])
            completed = subprocess.run(
                [sys.executable, "-c", script], cwd=ROOT, env=env,
                capture_output=True, text=True, encoding="utf-8", timeout=20)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            logs = list((Path(directory) / "log").glob("*.log"))
            self.assertEqual(len(logs), 1)
            content = logs[0].read_text(encoding="utf-8-sig")
            self.assertIn("[工具启动] 数采分析工具", content)
            self.assertIn("Qt运行环境: PySide6=", content)
            self.assertIn("[GUI] 主窗口组件初始化完成", content)
            self.assertIn("[GUI] 主窗口已显示，进入Qt事件循环", content)
            self.assertIn("[工具退出] Qt事件循环正常结束，exit_code=0", content)

    def test_gui_analysis_automatically_writes_tool_log(self):
        with tempfile.TemporaryDirectory() as directory, patch(
                "ego_checker.runtime.run_log.application_directory",
                return_value=Path(directory)), patch(
                "ego_checker.history.HISTORY_DIR", Path(directory) / "history"), patch(
                "ego_checker.history.SESSIONS_JSON",
                Path(directory) / "history" / "sessions.json"):
            data = Path(directory) / "data"
            output = Path(directory) / "reports"
            data.mkdir()
            (data / "camera_left_part0001_pts.csv").write_text(
                "timestamp_us\n1790000000000000\n1790000000033333\n",
                encoding="utf-8")
            window = MainWindow()
            try:
                window.ed_root.setText(str(data))
                window.ed_out.setText(str(output))
                window._start()
                self.assertTrue(window.worker.wait(10_000))
                self.app.processEvents()
                log_path = window._run_log.path
                content = log_path.read_text(encoding="utf-8-sig")
                self.assertEqual(log_path.parent, Path(directory) / "log")
                self.assertIn("—— 新任务 ——", content)
                self.assertIn(f"数据根目录: {data}", content)
                self.assertIn("分析完成", content)
            finally:
                restore_python_exception_logging(window._python_exception_hooks)
                window._python_exception_hooks = None
                if window._run_log is not None:
                    window._run_log.close()
                    window._run_log = None
                window.close()

    def test_same_gui_window_creates_a_separate_log_for_each_analysis(self):
        from tests.fixtures.recording_fixture import create_recording_fixture
        from ego_checker.ui.application import _destroy_main_window
        with tempfile.TemporaryDirectory() as directory, patch(
                'ego_checker.runtime.run_log.application_directory', return_value=Path(directory)/'tool'), patch(
                'ego_checker.history.HISTORY_DIR', Path(directory)/'history'), patch(
                'ego_checker.history.SESSIONS_JSON', Path(directory)/'history'/'sessions.json'):
            roots = [create_recording_fixture(Path(directory)/name, include_drops=False)
                     for name in ('first-input', 'second-input')]
            window = MainWindow()
            paths = []
            try:
                for n, root in enumerate(roots):
                    window.ed_root.setText(str(root))
                    window.ed_out.setText(str(Path(directory)/f'out{n}'))
                    window._start()
                    self.assertTrue(window.worker.wait(10_000))
                    self.app.processEvents()
                    paths.append(window.worker.task.log_path)
                    self.assertTrue(window.btn_run.isEnabled())
                self.assertNotEqual(*paths)
                for n, path in enumerate(paths):
                    content = path.read_text(encoding='utf-8-sig')
                    self.assertEqual(content.count('[分析开始]'), 1)
                    self.assertEqual(content.count('[分析结束]'), 1)
                    self.assertIn(str(roots[n]), content)
                    self.assertNotIn(str(roots[1-n]), content)
                    self.assertIn('工具启动及原生异常日志:', content)
            finally:
                window.close()
                restore_python_exception_logging(window._python_exception_hooks)
                if window._run_log is not None:
                    window._run_log.close()
                _destroy_main_window(window)

    def test_gui_does_not_start_when_default_log_cannot_be_created(self):
        with tempfile.TemporaryDirectory() as directory:
            window = MainWindow()
            try:
                window.ed_root.setText(directory)
                with patch("ego_checker.ui.window.RunLogWriter.create",
                           side_effect=PermissionError("read only")), patch(
                               "ego_checker.ui.window.QMessageBox.critical") as critical:
                    window._start()
                critical.assert_called_once()
                self.assertIn("log 文件夹无法写入", critical.call_args.args[2])
                self.assertTrue(window.btn_run.isEnabled())
                self.assertFalse(hasattr(window, "worker"))
            finally:
                window.close()


if __name__ == "__main__":
    unittest.main()
