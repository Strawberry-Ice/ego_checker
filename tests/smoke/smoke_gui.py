"""Offscreen GUI: real analysis completion must populate rows, summary and actions."""
from pathlib import Path
import os
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QDialog, QTableWidget
from PySide6.QtGui import QTextDocument
from ego_checker.ui.application import _destroy_main_window
from ego_checker.ui.window import MainWindow, AnalysisWorker
from ego_checker.reporting.columns import ReportColumns
from tests.fixtures.recording_fixture import create_recording_fixture


def main():
    scratch = ROOT / 'build' / 'smoke'
    scratch.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    try:
        with tempfile.TemporaryDirectory(prefix='gui-', dir=scratch) as temporary:
            root = create_recording_fixture(Path(temporary) / 'recordings')
            out = Path(temporary) / 'reports'
            failures, completed = [], []
            worker = AnalysisWorker(str(root), str(out), {}, {})
            worker.failed.connect(failures.append)
            worker.done.connect(lambda *args: completed.append(args))
            worker.done.connect(window._on_done)
            worker.run()
            assert not failures and len(completed) == 1, failures
            assert len(completed[0]) == 3, completed
            results, output, html = completed[0]
            assert [r.business_status for r in results] == ['PASS', 'FAIL']
            assert Path(output) == out and Path(html).is_file()
            assert list(out.iterdir()) == [Path(html)]
            columns = ReportColumns(results)
            assert window.table.rowCount() == 2
            assert window.table.columnCount() == 6
            assert window.table.horizontalHeaderItem(1).text() == '状态'
            assert [window.table.item(row, 1).text() for row in range(2)] == ['通过', '有异常']

            def verify_detail(dialog):
                table = dialog.findChild(QTableWidget)
                assert table.rowCount() == len(columns.headers())
                assert [table.item(index, 0).text() for index in range(table.rowCount())] == columns.headers()
                assert [table.item(index, 1).text() for index in range(table.rowCount())] == expected

            for row, result in enumerate(results):
                expected = columns.row_cells(result)
                with patch.object(QDialog, 'exec', verify_detail):
                    window.table.cellClicked.emit(row, 5)
            summary = QTextDocument()
            summary.setHtml(window.lbl_summary.text())
            fields = {field.strip() for field in summary.toPlainText().split('｜')}
            assert {'Part 总数: 2', '正常: 1', '异常: 1'} <= fields, fields
            assert window.summary_button.isEnabled()
            assert window.btn_open_html.isEnabled() and window.btn_open_dir.isEnabled()
    finally:
        window.close()
        _destroy_main_window(window)
        app.processEvents()
    print('GUI completion: PASS/FAIL rows, summary, HTML and actions verified')


if __name__ == '__main__':
    main()
