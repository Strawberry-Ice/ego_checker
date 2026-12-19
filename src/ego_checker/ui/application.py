"""ui.application 的实现。"""
import gc
import signal
import sys
import PySide6
from PySide6.QtCore import (
    QCoreApplication, QEvent, Qt, QtMsgType, qInstallMessageHandler, qVersion,
)
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import QApplication
from ego_checker.runtime.paths import resource_path
from ego_checker.runtime.run_log import restore_python_exception_logging
from ego_checker.runtime.version import application_title


_QT_MESSAGE_HANDLER = None

# Windows 任务栏按进程的显式 AppUserModelID 归组；源码运行没有可执行文件的
# 图标资源，未设置时会退回 python.exe 的图标。
APP_USER_MODEL_ID = "EGOChecker"

SCROLLBAR_STYLE = """
QScrollBar {
    background: #f4f6fb; border: 0; border-radius: 4px; margin: 0;
}
QScrollBar:vertical { width: 8px; }
QScrollBar:horizontal { height: 8px; }
QScrollBar::handle {
    background: #c1bae4; border-radius: 3px;
}
QScrollBar::handle:vertical { min-height: 28px; margin: 0 1px; }
QScrollBar::handle:horizontal { min-width: 28px; margin: 1px 0; }
QScrollBar::handle:hover { background: #a397d7; }
QScrollBar::handle:pressed { background: #786abf; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QAbstractScrollArea::corner { background: transparent; }
"""


def _safe_log(writer, message):
    if writer is None:
        return
    try:
        writer.write(message)
    except Exception:
        pass


def _force_light_theme(app):
    """固定浅色配色, 避免系统深色模式下界面变黑 / 文字不可见.

    Qt 6.5+ 的 Fusion 风格会自动跟随 Windows 深色主题: 深色 WindowText
    画在白色卡片上导致标签/复选框文字不可见, QLineEdit/QTableWidget
    底色 (Base) 变黑。这里双保险:
      1) QStyleHints.setColorScheme(Light)  (Qt 6.8+, 声明应用只用浅色)
      2) 显式设置浅色 QPalette              (对所有 Qt6 版本生效的兜底)
    """
    try:
        app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    except Exception:
        pass
    pal = QPalette()
    text = QColor("#1f2329")
    disabled = QColor("#a9aeb8")
    pal.setColor(QPalette.Window, QColor("#f7f8fa"))
    pal.setColor(QPalette.WindowText, text)
    pal.setColor(QPalette.Base, QColor("#ffffff"))
    pal.setColor(QPalette.AlternateBase, QColor("#f0f1f3"))
    pal.setColor(QPalette.Text, text)
    pal.setColor(QPalette.Button, QColor("#f0f1f3"))
    pal.setColor(QPalette.ButtonText, text)
    pal.setColor(QPalette.ToolTipBase, QColor("#ffffff"))
    pal.setColor(QPalette.ToolTipText, text)
    pal.setColor(QPalette.Highlight, QColor("#3370ff"))
    pal.setColor(QPalette.HighlightedText, QColor("#ffffff"))
    pal.setColor(QPalette.PlaceholderText, QColor("#86909c"))
    pal.setColor(QPalette.BrightText, QColor("#f53f3f"))
    pal.setColor(QPalette.Link, QColor("#3370ff"))
    pal.setColor(QPalette.LinkVisited, QColor("#3370ff"))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, disabled)
    app.setPalette(pal)


def _set_windows_taskbar_identity():
    """让任务栏使用程序图标而不是解释器图标，须在创建窗口前调用。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            APP_USER_MODEL_ID)
    except Exception:
        pass


def create_application(argv=None):
    # X11 WM_CLASS 是传统字符串字段，使用 ASCII 标识，避免桌面顶栏
    # 将中文可执行文件名当作 Latin-1 解码；中文只用作显示名称。
    _set_windows_taskbar_identity()
    arguments = sys.argv if argv is None else argv
    app = QApplication(["EGOChecker", *arguments[1:]])
    app.setApplicationName("EGOChecker")
    # Qt/X11 appends a different display name to the native window title.
    # Use the same full caption for both fields to avoid duplicating the name.
    app.setApplicationDisplayName(application_title())
    app.setDesktopFileName("EGOChecker")
    app.setWindowIcon(QIcon(str(resource_path("app_icon.png"))))
    app.setStyle("Fusion")
    _force_light_theme(app)             # 固定浅色, 避免深色模式界面不可见
    app.setStyleSheet(SCROLLBAR_STYLE)
    f = app.font()
    f.setPointSize(f.pointSize() + 2)   # 全部字符统一加大 2 号
    app.setFont(f)
    return app


def _install_qt_message_logging(writer):
    """Persist Qt diagnostics that are otherwise invisible in a windowed EXE."""
    global _QT_MESSAGE_HANDLER
    labels = {
        QtMsgType.QtDebugMsg: "DEBUG",
        QtMsgType.QtInfoMsg: "INFO",
        QtMsgType.QtWarningMsg: "WARNING",
        QtMsgType.QtCriticalMsg: "CRITICAL",
        QtMsgType.QtFatalMsg: "FATAL",
    }

    def handler(message_type, context, message):
        location = ""
        if context is not None and (context.file or context.function):
            location = f" ({context.file or '-'}:{context.line} {context.function or '-'})"
        try:
            writer.write(f"[Qt/{labels.get(message_type, str(message_type))}] {message}{location}")
        except Exception:
            pass

    _QT_MESSAGE_HANDLER = handler
    return qInstallMessageHandler(handler)


def _restore_qt_message_logging(previous_handler):
    global _QT_MESSAGE_HANDLER
    qInstallMessageHandler(previous_handler)
    _QT_MESSAGE_HANDLER = None


def _destroy_main_window(window):
    """Delete the native widget tree while QApplication is still alive."""
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def main(run_log=None, log_error="", python_exception_hooks=None):
    # Qt 的原生事件循环可能不返回 Python 信号处理器；终端 Ctrl+C
    # 仍需终止空闲 GUI 或正在分析的进程。
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    previous_qt_handler = None
    if run_log is not None:
        previous_qt_handler = _install_qt_message_logging(run_log)
        _safe_log(run_log, "[GUI] 开始创建 QApplication")
    app = None
    win = None
    exit_code = None
    active_log = run_log
    active_python_hooks = python_exception_hooks
    try:
        app = create_application()
        if run_log is not None:
            _safe_log(run_log,
                f"Qt运行环境: PySide6={PySide6.__version__}，Qt={qVersion()}，"
                f"平台插件={app.platformName()}")
        from ego_checker.ui.window import MainWindow
        win = MainWindow(
            run_log=run_log,
            python_exception_hooks=python_exception_hooks,
        )
        if log_error:
            win.statusBar().showMessage(f"运行日志创建失败: {log_error}")
        win.show()
        try:
            win.start_services()
        except Exception as exc:  # noqa: BLE001 - scheduling must not block startup
            if run_log is not None:
                _safe_log(run_log, f"[定时分析] 启动失败：{exc}")
        if run_log is not None:
            _safe_log(run_log, "[GUI] 主窗口已显示，进入Qt事件循环")
        exit_code = app.exec()
        return exit_code
    finally:
        if win is not None:
            # A direct app.quit() does not send a close event.  Wait without a
            # timeout here because the event loop has already ended and a live
            # QThread must never be destroyed with its window.
            if hasattr(win, "stop_services"):
                win.stop_services()
            pages = getattr(win, "_pages", {}) or {}
            export_view = pages.get("export")
            if export_view is not None:
                try:
                    export_view.shutdown()
                except Exception:
                    pass
            win._stop_worker_for_close(timeout_ms=None)
            win.close()
            active_log = win._run_log or active_log
            active_python_hooks = win._python_exception_hooks or active_python_hooks
            _destroy_main_window(win)
            win = None
            gc.collect()
        if run_log is not None:
            _restore_qt_message_logging(previous_qt_handler)
        restore_python_exception_logging(active_python_hooks)
        if active_log is not None:
            if exit_code is not None:
                _safe_log(
                    active_log,
                    f"[工具退出] Qt事件循环正常结束，exit_code={exit_code}",
                )
            else:
                _safe_log(active_log, "[工具退出] GUI 初始化或事件循环异常结束")
            try:
                active_log.close()
            except Exception:
                pass
