"""Qt GUI shutdown ownership and native-crash regression contracts."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication
import ego_checker.ui.application as application
from ego_checker.ui.window import MainWindow


class _Worker:
    def __init__(self, finished):
        self.finished = finished
        self.stopped = False
        self.waited = []

    def isRunning(self):
        return True

    def stop(self):
        self.stopped = True

    def wait(self, *args):
        self.waited.append(args)
        return self.finished


class QtShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_window(self):
        window = MainWindow()
        window._append_log = MagicMock()
        return window

    def test_close_waits_for_worker_before_accepting(self):
        window = self.make_window()
        worker = _Worker(finished=True)
        window.worker = worker
        event = QCloseEvent()
        try:
            window.closeEvent(event)
            self.assertTrue(worker.stopped)
            self.assertEqual(worker.waited, [(window.CLOSE_WAIT_MS,)])
            self.assertTrue(event.isAccepted())
        finally:
            window.worker = None
            window.close()
            application._destroy_main_window(window)

    def test_close_timeout_keeps_window_and_never_forces_thread(self):
        window = self.make_window()
        worker = _Worker(finished=False)
        window.worker = worker
        event = QCloseEvent()
        try:
            with patch("ego_checker.ui.window.QMessageBox.warning") as warning:
                window.closeEvent(event)
            self.assertTrue(worker.stopped)
            self.assertEqual(worker.waited, [(window.CLOSE_WAIT_MS,)])
            self.assertFalse(event.isAccepted())
            warning.assert_called_once()
        finally:
            window.worker = None
            window.close()
            application._destroy_main_window(window)

    def test_application_destroys_window_before_restoring_hooks_and_closing_log(self):
        events = []
        hooks = object()

        class Writer:
            def write(self, message):
                events.append(("write", str(message)))

            def close(self):
                events.append("close_log")

        writer = Writer()

        class App:
            def platformName(self):
                return "offscreen"

            def exec(self):
                events.append("exec")
                return 0

        class Window:
            _run_log = writer
            _python_exception_hooks = hooks

            def show(self):
                events.append("show")

            def _stop_worker_for_close(self, timeout_ms):
                events.append(("stop_worker", timeout_ms))
                return True

            def close(self):
                events.append("close_window")
                return True

        window = Window()
        with patch.object(application.signal, "signal"), patch.object(
                application, "_install_qt_message_logging",
                side_effect=lambda _: events.append("install_qt") or "previous"), patch.object(
                    application, "create_application", return_value=App()), patch(
                        "ego_checker.ui.window.MainWindow", return_value=window), patch.object(
                            application, "_destroy_main_window",
                            side_effect=lambda _: events.append("destroy_window")), patch.object(
                                application, "_restore_qt_message_logging",
                                side_effect=lambda _: events.append("restore_qt")), patch.object(
                                    application, "restore_python_exception_logging",
                                    side_effect=lambda _: events.append("restore_python")), patch.object(
                                        application.gc, "collect",
                                        side_effect=lambda: events.append("gc")):
            self.assertEqual(application.main(writer, python_exception_hooks=hooks), 0)

        self.assertLess(events.index("exec"), events.index("close_window"))
        self.assertLess(events.index("close_window"), events.index("destroy_window"))
        self.assertLess(events.index("destroy_window"), events.index("restore_qt"))
        self.assertLess(events.index("restore_qt"), events.index("restore_python"))
        self.assertLess(events.index("restore_python"), events.index("close_log"))
        self.assertIn(("stop_worker", None), events)

    @unittest.skipUnless(sys.platform == "win32", "Windows native-exit regression")
    def test_repeated_real_gui_exit_has_no_native_process_failure(self):
        script = r'''
import ctypes
import os
from pathlib import Path
ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)
import ego_checker.runtime.run_log as run_log
run_log.application_directory = lambda: Path(os.environ["EGO_LOG_TEST_ROOT"])
import ego_checker.ui.application as application
original_create = application.create_application
def create_application(argv=None):
    app = original_create(argv)
    from PySide6.QtCore import QTimer
    QTimer.singleShot(10, app.quit)
    return app
application.create_application = create_application
from ego_checker.app.cli import main
raise SystemExit(main())
'''
        with tempfile.TemporaryDirectory() as directory:
            for attempt in range(20):
                root = Path(directory) / str(attempt)
                env = dict(
                    os.environ,
                    QT_QPA_PLATFORM="offscreen",
                    EGO_LOG_TEST_ROOT=str(root),
                    PYTHONDONTWRITEBYTECODE="1",
                )
                env["PYTHONPATH"] = os.pathsep.join(
                    [str(ROOT / "src"), str(ROOT), env.get("PYTHONPATH", "")])
                completed = subprocess.run(
                    [sys.executable, "-c", script],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=10,
                )
                self.assertEqual(
                    completed.returncode,
                    0,
                    f"attempt={attempt}: {completed.stdout}{completed.stderr}",
                )


if __name__ == "__main__":
    unittest.main()
