"""Exercise terminal Ctrl+C through run.sh with an idle or busy Qt GUI."""
from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]
import os
from pathlib import Path
import select
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


TOOL = Path(__file__).resolve().parents[2]


@unittest.skipUnless(sys.platform.startswith("linux"), "requires a Linux terminal")
class TerminalInterruptTests(unittest.TestCase):
    def interrupt_gui(self, busy):
        import fcntl
        import pty
        import termios

        with tempfile.TemporaryDirectory() as directory:
            # Exercise the real launcher without installing packages implicitly.
            # Only the environment provisioner is replaced by the test interpreter.
            launcher = Path(directory) / 'tool'
            (launcher / '.venv/bin').mkdir(parents=True)
            shutil.copy2(TOOL / 'run.sh', launcher / 'run.sh')
            (launcher / 'main.py').symlink_to(TOOL / 'main.py')
            interpreter = launcher / '.venv/bin/python'
            interpreter.write_text('#!/bin/sh\nexec "$FSYNC_TEST_PYTHON" "$@"\n')
            interpreter.chmod(0o755)
            # Announce readiness from inside the event loop / analysis thread.
            # Run the real shell entrypoint without changing production files.
            Path(directory, "sitecustomize.py").write_text('''
import os
import time
from pathlib import Path
from PySide6.QtCore import QTimer
import ego_checker.ui.window as fsync_gui

original_show = fsync_gui.MainWindow.show
def show(window):
    original_show(window)
    def ready():
        if os.environ["FSYNC_INTERRUPT_BUSY"] == "1":
            root = Path(os.environ["FSYNC_INTERRUPT_ROOT"])
            __import__("ego_checker.app.workflow", fromlist=["fc"]).fc.discover_parts = lambda _: ([{"name": "blocked", "path": root}], "")
            def analyze(*args):
                print("TERMINAL_INTERRUPT_READY", flush=True)
                time.sleep(60)
            __import__("ego_checker.app.workflow", fromlist=["fc"]).fc.analyze_part = analyze
            window.worker = fsync_gui.AnalysisWorker(root, root / "output", {}, {})
            window.worker.start()
        else:
            print("TERMINAL_INTERRUPT_READY", flush=True)
    QTimer.singleShot(0, ready)
fsync_gui.MainWindow.show = show
''')
            env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
                       PYTHONDONTWRITEBYTECODE="1",
                       FSYNC_TEST_PYTHON=sys.executable,
                       FSYNC_INTERRUPT_BUSY=str(int(busy)),
                       FSYNC_INTERRUPT_ROOT=directory)
            env["PYTHONPATH"] = os.pathsep.join(
                [directory, str(TOOL), env.get("PYTHONPATH", "")])
            master, slave = pty.openpty()

            def terminal_session():
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
                os.tcsetpgrp(slave, os.getpgrp())

            try:
                process = subprocess.Popen(
                    [str(launcher / "run.sh")], env=env,
                    stdin=slave, stdout=slave, stderr=slave,
                    preexec_fn=terminal_session)
                try:
                    output = b""
                    deadline = time.monotonic() + 10
                    while b"TERMINAL_INTERRUPT_READY" not in output:
                        self.assertIsNone(process.poll(), output.decode(errors="replace"))
                        self.assertLess(time.monotonic(), deadline,
                                        output.decode(errors="replace"))
                        if select.select([master], [], [], 0.1)[0]:
                            output += os.read(master, 65536)
                    os.write(master, b"\x03")
                    self.assertEqual(process.wait(timeout=3), -signal.SIGINT)
                finally:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=3)
            finally:
                os.close(master)
                os.close(slave)

    def test_ctrl_c_stops_idle_gui(self):
        self.interrupt_gui(busy=False)

    def test_ctrl_c_stops_running_analysis(self):
        self.interrupt_gui(busy=True)


if __name__ == "__main__":
    unittest.main()
