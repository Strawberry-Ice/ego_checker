"""User-facing concurrency options reach the analysis configuration."""
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'src'), str(ROOT)]
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow
from ego_checker.app.cli import run_cli


class ConcurrencyOptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_gui_default_selection_and_reset(self):
        window = MainWindow()
        try:
            self.assertEqual(0, window._collect_params()['analysis_workers'])
            self.assertEqual(6, window.analysis_workers.count())
            for index, workers in enumerate((0, 1, 2, 4, 6, 8)):
                window.analysis_workers.setCurrentIndex(index)
                self.assertEqual(workers, window._collect_params()['analysis_workers'])
            window._reset_params()
            self.assertEqual(0, window._collect_params()['analysis_workers'])
        finally:
            window.close()
            _destroy_main_window(window)

    def test_cli_rejects_invalid_workers_and_timeout_before_analysis(self):
        for extra in (['--analysis-workers', '3'], ['--analysis-workers', '-1'],
                      ['--analysis-workers', '7'], ['--analysis-workers', '9'],
                      ['--analysis-timeout-s', '-1'], ['--analysis-timeout-s', 'nan'],
                      ['--analysis-timeout-s', 'inf']):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    run_cli(['missing-input', *extra])
                self.assertEqual(2, raised.exception.code)

    def test_cli_accepts_six_and_eight_before_checking_input(self):
        for workers in (6, 8):
            with self.subTest(workers=workers), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                self.assertEqual(1, run_cli(['missing-input', '--analysis-workers', str(workers)]))


if __name__ == '__main__':
    unittest.main()
