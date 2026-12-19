from pathlib import Path
import sys
_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_REPOSITORY / 'src'), str(_REPOSITORY)]


def main():
    # -*- coding: utf-8 -*-
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import sys
    from PySide6.QtWidgets import QApplication
    import ego_checker.ui.window as g

    app = QApplication([])
    app.setStyle("Fusion")
    _f = app.font(); _f.setPointSize(_f.pointSize() + 2); app.setFont(_f)
    w = g.MainWindow()
    w.show()
    app.processEvents()
    cw = w.centralWidget()
    ch = cw.height()
    cards = [("分析条件", w.card_cond), ("分析结果", w.card_res),
             ("运行日志", w.card_log)]
    print("central height=", ch, " window=", w.width(), "x", w.height())
    for name, c in cards:
        y2 = c.geometry().y() + c.geometry().height()
        status = "OK" if y2 <= ch else "OVERFLOW by %d" % (y2 - ch)
        print("%-6s y=%d h=%d bottom=%d  %s" % (name, c.geometry().y(), c.geometry().height(), y2, status))


if __name__ == '__main__':
    main()
