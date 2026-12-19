"""ui.window 的实现。"""
import os
import re
import time
from pathlib import Path
from time import monotonic
from PySide6.QtCore import QEasingCurve, QEvent, QLineF, QPropertyAnimation, QRect, QRectF, QSize, Qt, QTimer, QUrl, QVariantAnimation
from PySide6.QtGui import (
    QColor, QDesktopServices, QDoubleValidator, QFontDatabase, QIcon, QIntValidator,
    QKeySequence, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRegion, QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QStackedWidget,
    QStyledItemDelegate, QStyle, QStyleOptionComboBox, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)
import ego_checker.reporting.outputs as rep
import ego_checker.media.video as fe
from ego_checker import history as analysis_history
from ego_checker.analysis_schedule import (
    MODE_SCHEDULED, REPEAT_DAILY, REPEAT_ONCE, ScheduleController,
    ScheduleSettings, STATUS_LABELS, format_dt, schedule_path,
)
from ego_checker.runtime.run_log import RunLogWriter, install_python_exception_logging
from ego_checker.runtime.user_data import data_directory
from ego_checker.runtime.version import APP_VERSION, application_title
from ego_checker.runtime.errors import describe_exception
from ego_checker.runtime.parallel_diagnostics import resident_memory_bytes
from ego_checker.app.parallel import ANALYSIS_WORKER_CHOICES
from ego_checker.app.workflow import report_open_target
from ego_checker.ui.worker import AnalysisWorker, parse_capture_part_limit, parse_oos_group_limit
from ego_checker.ui.application import create_application
from ego_checker.reporting.columns import RESULT_FILTERS, result_filter_status

LOG_WARNING = re.compile(
    r"\[[^\]\r\n]*(?:异常|错误|告警|警告|失败)[^\]\r\n]*\]"
    r"|(?:^|[\s：:])(?:ERROR|WARN(?:ING)?|FAIL|SUSPECTED)\b|失败[：:，,]",
    re.IGNORECASE | re.MULTILINE,
)

# 默认顺序把日志导出放在首位；运行时可在左侧栏拖动调整。
NAV_ITEMS = (
    ("导出", "export"),
    ("分析", "configuration"),
    ("结果", "results"),
    ("日志", "logs"),
    ("记录", "history"),
)
WORKSPACE_VIEWS = frozenset({"configuration", "results", "logs"})

WORKBENCH_STYLE = """
QWidget#workbench { background: #f4f6fb; color: #171c34; font-size: 13px; }
QFrame#rail { background: #171831; }
QFrame#brandMark { background: #6254e5; border-radius: 13px; }
QFrame#brandBar { background: white; border-radius: 2px; }
QFrame#rail QToolButton { background: transparent; border: 1px solid transparent; border-radius: 11px; color: #b7b9d2; }
QFrame#rail QToolButton:hover, QFrame#rail QToolButton:checked { background: #323154; color: white; }
QFrame#rail QToolButton:focus { border-color: #a99ff8; }
QLabel#railVersion { color: #b7b9d2; font-size: 11px; }
QFrame#panel, QFrame#banner, QFrame#metric { background: white; border: 1px solid #e1e5ef; border-radius: 14px; }
QFrame#banner { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #ede9ff, stop:0.7 #f7f5ff, stop:1 #f1f0ff); border-color: #e0dbfc; }
QFrame#statusDot { background: #493ac8; border-radius: 4px; }
QFrame#schedulePanel { background: transparent; border: 0; border-radius: 0; }
QFrame#scheduleDot { background: #a4abbc; border-radius: 3px; }
QLabel#scheduleStatus { color: #454a63; font-size: 12px; font-weight: 600; }
QLabel#scheduleDetail { color: #7a8094; font-size: 11px; }
QFrame#divider { background: #e1e5ef; }
QFrame#logPanel QFrame#divider { background: #363853; }
QWidget#configurationFields { background: white; }
QFrame#checkPanel { background: #f6f5ff; border-radius: 8px; }
QFrame#logPanel { background: #1b1d36; border: 1px solid #1b1d36; border-radius: 14px; }
QFrame#logPanel QLabel { color: #edf0ff; }
QFrame#logPanel QLabel#logPath { color: #b9bddb; font-size: 11px; }
QFrame#logPanel QPlainTextEdit { background: #1b1d36; color: #edf0ff; border: 0; }
QLabel#workbenchTitle { font-size: 29px; font-weight: 700; color: #171c34; }
QLabel#sectionTitle { font-size: 16px; font-weight: 700; }
QLabel#groupTitle, QLabel#statusLabel { font-size: 13px; font-weight: 700; }
QLabel#fieldLabel { font-size: 12px; font-weight: 600; }
QLabel#fieldHint { color: #606981; font-size: 12px; }
QLabel#metricValue { font-size: 27px; font-weight: 700; }
QPushButton {
    background: white; color: #242942; border: 1px solid #dce1ec; border-radius: 6px;
    padding: 6px 10px; min-height: 19px;
}
QPushButton:hover { background: #f1efff; border-color: #c7c0fa; }
QPushButton:disabled { color: #62708a; background: #f4f6fb; }
QPushButton#primaryAction { background: #493ac8; border-color: #493ac8; color: white; font-weight: 700; }
QPushButton#primaryAction:hover { background: #3729a6; }
QPushButton#primaryAction:disabled { background: #eeeafc; border-color: #eeeafc; color: #685e91; }
QPushButton#textAction { color: #5042b1; background: transparent; border-color: transparent; padding: 3px 0; }
QPushButton#textAction:hover { text-decoration: underline; }
QPushButton#textAction:focus { border-color: #695aec; }
QFrame#logPanel QPushButton#textAction { color: #c4baff; }
QPushButton:focus, QToolButton:focus, QLineEdit:focus, QComboBox:focus { border: 1px solid #695aec; }
QLineEdit, QSpinBox {
    background: #fbfcff; border: 1px solid #dce1ec; border-radius: 6px; padding: 4px 6px; min-height: 21px;
}
QLineEdit:disabled, QSpinBox:disabled { color: #68748a; background: #f1f3f8; }
QComboBox {
    color: #171c34; background: #fbfcff; border: 1px solid #dce1ec;
    border-radius: 7px; padding: 6px 24px 6px 9px; min-height: 21px;
}
QComboBox:hover { border-color: #c7c0fa; }
QComboBox:disabled { color: #727b91; background: #fcfdff; border-color: #e8ebf2; }
QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: center right; width: 24px; border: 0; }
QComboBox::down-arrow { image: none; width: 0; height: 0; }
QComboBox QAbstractItemView {
    color: #171c34; background: #fbfcff; border: 1px solid #dce1ec;
    border-radius: 7px; padding: 3px; outline: 0;
    selection-background-color: #ede9ff; selection-color: #171c34;
}
QComboBox QAbstractItemView::item { min-height: 24px; padding: 2px 8px; }
QComboBox#resultFilter { min-height: 18px; }
QComboBox#logFilter { color: #edf0ff; background: #2a2c48; border-color: #505371; min-height: 16px; }
QComboBox#logFilter:focus, QComboBox#logFilter:hover { border-color: #a99ff8; }
QComboBox#logFilter QAbstractItemView {
    color: #edf0ff; background: #2a2c48; border-color: #505371;
    selection-background-color: #493f77; selection-color: white;
}
QToolButton#disclosure { color: #171c34; background: transparent; border: 1px solid transparent; font-weight: 600; padding: 5px 0; }
QToolButton#disclosure:hover { background: #f6f5ff; }
QToolButton#disclosure:focus { border-color: #695aec; }
QTableWidget { border: 1px solid #e1e5ef; border-radius: 6px; gridline-color: #edf0f7; alternate-background-color: #f8f9ff; }
QHeaderView::section { background: #f2f3fb; color: #43506b; border: 0; border-bottom: 1px solid #e1e5ef; padding: 6px; }
QTableWidget#resultTable { border: 0; background: white; gridline-color: #edf0f7; selection-background-color: #eeebff; selection-color: #171c34; }
QTableWidget#resultTable::item { padding-left: 8px; border-bottom: 1px solid #edf0f7; }
QTableWidget#resultTable QHeaderView::section { padding-left: 15px; }
"""


def _heading(text, name="sectionTitle"):
    label = QLabel(text)
    label.setObjectName(name)
    return label


def _panel(name="panel"):
    panel = QFrame()
    panel.setObjectName(name)
    return panel


def _divider():
    line = _panel("divider")
    line.setFixedHeight(1)
    return line


class WorkbenchComboBox(QComboBox):
    LABEL_LEFT = 10
    LABEL_RIGHT = 25

    def __init__(self):
        super().__init__()
        self.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        metrics = self.fontMetrics()
        text_width = max((metrics.horizontalAdvance(self.itemText(i)) for i in range(self.count())), default=0)
        size.setWidth(max(size.width(), text_width + self.LABEL_LEFT + self.LABEL_RIGHT + 2))
        return size

    def sizeHint(self):
        return super().sizeHint().expandedTo(self.minimumSizeHint())

    def wheelEvent(self, event):
        event.ignore()

    def showPopup(self):
        super().showPopup()
        popup = self.view().window()
        if popup is self.window() or not popup.isVisible():
            return
        # Qt draws the list inside a rectangular popup window on some styles.
        outline = QPainterPath()
        outline.addRoundedRect(popup.rect(), 7, 7)
        popup.setMask(QRegion(outline.toFillPolygon().toPolygon()))

    def paintEvent(self, event):
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        color = "#edf0ff" if self.objectName() == "logFilter" else "#171c34"
        if not self.isEnabled():
            color = "#727b91"
        x = self.width() - 13
        y = self.height() / 2
        with QPainter(self) as painter:
            self.style().drawComplexControl(QStyle.CC_ComboBox, option, painter, self)
            label = self.rect().adjusted(self.LABEL_LEFT, 0, -self.LABEL_RIGHT, 0)
            painter.setPen(QColor(color))
            text = self.fontMetrics().elidedText(self.currentText(), Qt.ElideRight, label.width())
            painter.drawText(label, Qt.AlignLeft | Qt.AlignVCenter, text)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(QColor(color), 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.drawLine(QLineF(x - 3, y - 1, x, y + 2))
            painter.drawLine(QLineF(x, y + 2, x + 3, y - 1))


def _navigation_glyph(view, color):
    """在 24×24 网格上绘制线性图标，缩放到 22px 以适配左侧导航。"""
    pixmap = QPixmap(44, 44)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.Antialiasing)
        painter.scale(22 / 24, 22 / 24)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(color), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        if view == "configuration":
            for y, left, right, knob in ((4, 14, 10, 14), (12, 12, 8, 8), (20, 16, 12, 16)):
                painter.drawLine(QLineF(21, y, right, y))
                painter.drawLine(QLineF(left, y, 3, y))
                painter.drawLine(QLineF(knob, y - 2, knob, y + 2))
        elif view == "results":
            outline = QPainterPath()
            outline.moveTo(15, 2.5)
            outline.lineTo(6.5, 2.5)
            outline.quadTo(4.5, 2.5, 4.5, 4.5)
            outline.lineTo(4.5, 19.5)
            outline.quadTo(4.5, 21.5, 6.5, 21.5)
            outline.lineTo(17.5, 21.5)
            outline.quadTo(19.5, 21.5, 19.5, 19.5)
            outline.lineTo(19.5, 7)
            outline.closeSubpath()
            painter.drawPath(outline)
            fold = QPainterPath()
            fold.moveTo(15, 2.5)
            fold.lineTo(15, 6.5)
            fold.quadTo(15, 9, 17.5, 9)
            fold.lineTo(19.5, 9)
            painter.drawPath(fold)
            painter.drawLine(QLineF(8, 11.5, 16, 11.5))
            painter.drawLine(QLineF(8, 15, 16, 15))
            painter.drawLine(QLineF(8, 18.5, 13, 18.5))
        elif view == "export":
            tray = QPainterPath()
            tray.moveTo(21, 15)
            tray.lineTo(21, 19)
            tray.quadTo(21, 21, 19, 21)
            tray.lineTo(5, 21)
            tray.quadTo(3, 21, 3, 19)
            tray.lineTo(3, 15)
            painter.drawPath(tray)
            painter.drawLine(QLineF(17, 8, 12, 3))
            painter.drawLine(QLineF(12, 3, 7, 8))
            painter.drawLine(QLineF(12, 3, 12, 15))
        elif view == "logs":
            painter.drawRoundedRect(QRectF(3.5, 3.5, 17, 17), 2.5, 2.5)
            prompt = QPainterPath()
            prompt.moveTo(7, 11)
            prompt.lineTo(9, 13)
            prompt.lineTo(7, 15)
            painter.drawPath(prompt)
            painter.drawLine(QLineF(12, 15, 16, 15))
        elif view == "history":
            painter.drawRoundedRect(QRectF(2.5, 3, 19, 5), 1.5, 1.5)
            body = QPainterPath()
            body.moveTo(4.5, 8)
            body.lineTo(4.5, 19)
            body.quadTo(4.5, 21, 6.5, 21)
            body.lineTo(17.5, 21)
            body.quadTo(19.5, 21, 19.5, 19)
            body.lineTo(19.5, 8)
            painter.drawPath(body)
            painter.drawLine(QLineF(10, 12.5, 14, 12.5))
    return pixmap


def _navigation_icon(view):
    icon = QIcon()
    for mode, state, color in (
        (QIcon.Normal, QIcon.Off, "#b9b7d4"),
        (QIcon.Normal, QIcon.On, "#ffffff"),
        (QIcon.Active, QIcon.Off, "#ffffff"),
        (QIcon.Active, QIcon.On, "#ffffff"),
        (QIcon.Selected, QIcon.Off, "#ffffff"),
        (QIcon.Selected, QIcon.On, "#ffffff"),
        (QIcon.Disabled, QIcon.Off, "#5f617c"),
    ):
        icon.addPixmap(_navigation_glyph(view, color), mode, state)
    return icon


def _disclosure(label, contents, *, opened=False):
    button = QToolButton()
    button.setObjectName("disclosure")
    button.setText(label)
    button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
    button.setArrowType(Qt.RightArrow)
    button.setCheckable(True)
    button.setSizePolicy(contents.sizePolicy().horizontalPolicy(), button.sizePolicy().verticalPolicy())
    contents.hide()
    button.toggled.connect(contents.setVisible)
    button.toggled.connect(lambda opened: button.setArrowType(Qt.DownArrow if opened else Qt.RightArrow))
    button.setChecked(opened)
    return button


STATUS_COLORS = {
    "pass": ("#166548", "#e8f6ef"),
    "issue": ("#98521a", "#fff0df"),
    "pending": ("#535f77", "#eceef5"),
    "analyzing": ("#245fa5", "#e8f1ff"),
}
DETAIL_COLUMN = 5


def _check_summary(statuses, anomaly):
    if "ERROR" in statuses:
        return "读取异常"
    if "FAIL" in statuses:
        return anomaly
    if "SUSPECTED" in statuses:
        return "疑似异常"
    if "UNVERIFIED" in statuses:
        return "未验证"
    return "通过" if "PASS" in statuses else "—"


def _part_checks(result):
    if result.stopped_before_analysis or (result.error and not result.checks_completed):
        return ("—", "—", "—")

    def sync_status(checks, prefix):
        statuses = {"PASS" if check.passed else "FAIL" for check in checks}
        if any(key.startswith(prefix) for key in result.unavailable_checks):
            statuses.add("ERROR")
        return statuses

    camera_checks = (
        (check for group in result.cam_sync_groups.values() for check in group.values())
        if result.cam_sync_groups else (check for check in result.cam_sync.values() if check.matched_frames)
    )
    imu = sync_status((check for check in result.imu_sync.values() if check.matched_frames), "imu_sync_")
    if result.imu_error:
        imu.add("ERROR")
    audio = {stream.continuity for stream in result.audio_evidence} if result.audio_enabled else set()
    return (
        _check_summary(sync_status(camera_checks, "cam_sync"), "同步异常"),
        _check_summary(imu, "同步异常"),
        _check_summary(audio, "连续性异常"),
    )


class ResultStatusDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        foreground, background = STATUS_COLORS[index.data(Qt.UserRole)]
        option.widget.style().drawPrimitive(QStyle.PE_PanelItemViewItem, option, painter, option.widget)
        text = index.data(Qt.DisplayRole)
        width = option.fontMetrics.horizontalAdvance(text) + 25
        pill = QRect(option.rect.x() + 9, option.rect.center().y() - 10, width, 21)
        painter.save()
        painter.setClipRect(option.rect)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(pill, 6, 6)
        painter.setBrush(QColor(foreground))
        painter.drawEllipse(pill.x() + 7, pill.center().y() - 2, 5, 5)
        painter.setPen(QColor(foreground))
        painter.drawText(pill.adjusted(16, 0, -5, 0), Qt.AlignVCenter, text)
        painter.restore()


class AnalysisProgressBar(QProgressBar):
    def __init__(self):
        super().__init__()
        self.setFixedHeight(14)
        self.setTextVisible(False)
        self._running = False
        self._target = 0
        self._fill = QPropertyAnimation(self, b"value", self)
        self._fill.setDuration(200)
        self._fill.setEasingCurve(QEasingCurve.OutCubic)
        self._sheen = QVariantAnimation(self, startValue=0.0, endValue=1.0,
                                        duration=1600, loopCount=-1)
        self._sheen.valueChanged.connect(self.update)
        self._busy = False
        self._busy_motion = QVariantAnimation(self, startValue=0.0, endValue=1.0,
                                              duration=1100, loopCount=-1)
        self._busy_motion.valueChanged.connect(self.update)

    def set_running(self, running):
        self._running = running
        if running:
            self._update_sheen()
            self._update_busy_motion()
        else:
            self._fill.stop()
            self._sheen.stop()
            self._busy_motion.stop()
            self.setValue(self._target)
            self.update()

    def set_busy(self, busy):
        self._busy = busy
        self._update_sheen()
        self._update_busy_motion()

    def advance(self, value):
        if value == self._target and self._fill.state() == QPropertyAnimation.Running:
            return
        self._target = value
        self._fill.stop()
        if self._running and self.value() >= self.minimum() and value > self.value():
            self._fill.setStartValue(self.value())
            self._fill.setEndValue(value)
            self._fill.start()
        else:
            self.setValue(value)
        self._update_sheen()

    def _update_sheen(self):
        if (self._running and not self._busy and self.isVisible()
                and self.minimum() < self._target < self.maximum()):
            if self._sheen.state() != QVariantAnimation.Running:
                self._sheen.start()
        else:
            self._sheen.stop()
        self.update()

    def _update_busy_motion(self):
        if self._running and self._busy and self.isVisible():
            if self._busy_motion.state() != QVariantAnimation.Running:
                self._busy_motion.start()
        else:
            self._busy_motion.stop()
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        self._update_sheen()
        self._update_busy_motion()

    def hideEvent(self, event):
        self._sheen.stop()
        self._busy_motion.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        track = QRectF(self.rect())
        fraction = (self.value() - self.minimum()) / max(1, self.maximum() - self.minimum())
        width = track.width() * min(1, max(0, fraction))
        radius = track.height() / 2
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#ded9fa"))
            painter.drawRoundedRect(track, radius, radius)
            if self._busy:
                width = max(38, track.width() * 0.28)
                position = self._busy_motion.currentValue()
                left = (track.width() + width) * position - width
                painter.save()
                painter.setClipRect(track)
                painter.setBrush(QColor("#5848d5"))
                painter.drawRoundedRect(
                    QRectF(left, 0, width, track.height()), radius, radius)
                painter.restore()
                return
            if not width:
                return
            filled = QRectF(0, 0, width, track.height())
            clip = QPainterPath()
            clip.addRoundedRect(filled, min(radius, width / 2), radius)
            painter.fillPath(clip, QColor("#5848d5"))
            if self._sheen.state() == QVariantAnimation.Running:
                center = (width + 96) * self._sheen.currentValue() - 48
                glow = QLinearGradient(center - 48, 0, center + 48, 0)
                glow.setColorAt(0, QColor(255, 255, 255, 0))
                glow.setColorAt(0.5, QColor(255, 255, 255, 105))
                glow.setColorAt(1, QColor(255, 255, 255, 0))
                painter.fillPath(clip, glow)


class MainWindow(QMainWindow):
    CLOSE_WAIT_MS = 30_000

    def __init__(self, run_log=None, python_exception_hooks=None):
        super().__init__()
        self.setWindowTitle(application_title())
        self.resize(1360, 880)
        self._results = []
        self._part_names = []
        self._part_states = []
        self._result_rows = []
        self._visible_result_count = 0
        self._live_part_counts = (0, 0, 0, 0)
        self._out_root = ""
        self._html_path = ""
        self._preparation_active = False
        self._preparation_started = None
        self._preparation_phase = ""
        self._paused_in_preparation = False
        self._run_log = run_log
        self._python_exception_hooks = python_exception_hooks
        self._run_ctx = {}
        self._history_pending = False
        self._stop_requested = False
        self._scheduler = None
        self._services_started = False
        self._schedule_batch = None
        self._pages = {}
        self._last_analysis_view = "configuration"
        self._nav_buttons = []
        self._nav_drag_button = None
        self._nav_drag_origin = None
        self._nav_drag_moved = False
        self._build_ui()
        self._show_top_page("export")
        if self._run_log is not None:
            self._display_log(f"工具运行日志: {self._run_log.path}")
            self._append_log("[GUI] 主窗口组件初始化完成")

    # ---- UI ----
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        central.setObjectName("workbench")
        central.setStyleSheet(WORKBENCH_STYLE)
        shell = QHBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        rail = _panel("rail")
        rail.setFixedWidth(88)
        navigation = QVBoxLayout(rail)
        navigation.setContentsMargins(11, 23, 11, 22)
        navigation.setSpacing(10)
        mark = _panel("brandMark")
        mark.setFixedSize(42, 42)
        bars = QHBoxLayout(mark)
        bars.setContentsMargins(11, 0, 11, 0)
        bars.setSpacing(4)
        for height in (11, 21, 15):
            bar = _panel("brandBar")
            bar.setFixedSize(4, height)
            bars.addWidget(bar, 0, Qt.AlignVCenter)
        navigation.addWidget(mark, 0, Qt.AlignHCenter)
        navigation.addSpacing(26)
        shell.addWidget(rail)

        workspace = QVBoxLayout()
        workspace.setContentsMargins(30, 28, 30, 22)
        workspace.setSpacing(23)
        header = QHBoxLayout()
        header.setSpacing(18)
        intro = QVBoxLayout()
        intro.setSpacing(7)
        self.page_title = _heading("分析工作台", "workbenchTitle")
        self.page_subtitle = _heading(
            "配置采集目录，检查相机、IMU 和音频数据。", "fieldHint")
        intro.addWidget(self.page_title)
        intro.addWidget(self.page_subtitle)
        header.addLayout(intro, 1)
        workspace.addLayout(header)
        shell.addLayout(workspace, 1)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(22)
        self.card_cond = _panel()
        self._build_cond(self.card_cond)
        split.addWidget(self.card_cond)

        results_area = QWidget()
        results_layout = QVBoxLayout(results_area)
        results_layout.setContentsMargins(0, 0, 0, 0)
        results_layout.setSpacing(16)

        banner = self.result_banner = _panel("banner")
        banner_layout = QVBoxLayout(banner)
        banner_layout.setContentsMargins(19, 13, 19, 14)
        banner_layout.setSpacing(10)
        banner_row = QHBoxLayout()
        dot = _panel("statusDot")
        dot.setFixedSize(8, 8)
        banner_row.addWidget(dot)
        self.lbl_status = _heading("就绪", "statusLabel")
        self.lbl_status.setTextFormat(Qt.PlainText)
        self.lbl_status.setWordWrap(True)
        banner_row.addWidget(self.lbl_status, 1)
        self.progress_text = _heading("等待开始", "fieldHint")
        banner_row.addWidget(self.progress_text)
        banner_layout.addLayout(banner_row)
        self.progress = AnalysisProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        banner_layout.addWidget(self.progress)
        results_layout.addWidget(banner)

        self.result_metrics = QWidget()
        metrics = QHBoxLayout(self.result_metrics)
        metrics.setContentsMargins(0, 0, 0, 0)
        metrics.setSpacing(12)
        self.metric_values = {}
        for key, title, color in (
            ("total", "总 Part", "#9188b8"),
            ("analyzed", "已分析 Part", "#7465e8"),
            ("pass", "通过", "#64ae8f"),
            ("issue", "有异常", "#e4ab6c"),
        ):
            tile = _panel("metric")
            tile.setStyleSheet(f"QFrame#metric {{border-top: 3px solid {color};}}")
            tile.setMinimumHeight(81)
            layout = QVBoxLayout(tile)
            layout.setContentsMargins(16, 10, 16, 10)
            layout.setSpacing(1)
            layout.addWidget(_heading(title, "fieldHint"))
            value = _heading("0", "metricValue")
            layout.addWidget(value)
            self.metric_values[key] = value
            metrics.addWidget(tile, 1)
        results_layout.addWidget(self.result_metrics)

        result_split = QSplitter(Qt.Vertical)
        result_split.setHandleWidth(16)
        result_split.setChildrenCollapsible(False)
        self.card_res = _panel()
        self._build_res(self.card_res)
        result_split.addWidget(self.card_res)
        self.card_log = _panel("logPanel")
        self._build_log(self.card_log)
        result_split.addWidget(self.card_log)
        result_split.setStretchFactor(0, 3)
        result_split.setStretchFactor(1, 1)
        result_split.setSizes([355, 175])
        results_layout.addWidget(result_split, 1)
        split.addWidget(results_area)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([346, 800])

        self.analysis_page = QWidget()
        analysis_layout = QVBoxLayout(self.analysis_page)
        analysis_layout.setContentsMargins(0, 0, 0, 0)
        analysis_layout.setSpacing(0)
        analysis_layout.addWidget(split, 1)
        self.workspace_stack = QStackedWidget()
        self.workspace_stack.addWidget(self.analysis_page)
        workspace.addWidget(self.workspace_stack, 1)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons_host = QWidget()
        self.nav_buttons_layout = QVBoxLayout(self.nav_buttons_host)
        self.nav_buttons_layout.setContentsMargins(0, 0, 0, 0)
        self.nav_buttons_layout.setSpacing(10)
        for label, view in NAV_ITEMS:
            button = QToolButton()
            button.setText(label)
            button.setIcon(_navigation_icon(view))
            button.setIconSize(QSize(22, 22))
            button.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            button.clicked.connect(
                lambda _checked, view=view: self._on_navigation(view))
            button.setObjectName(f"navigation-{view}")
            button.setCheckable(True)
            button.setChecked(view == "export")
            button.setAccessibleName(label)
            button.setAccessibleDescription("拖动可调整导航顺序")
            button.setToolTip(f"{label}（拖动可调整顺序）")
            button.setFixedHeight(58)
            button.installEventFilter(self)
            self.nav_group.addButton(button)
            self.nav_buttons_layout.addWidget(button)
            self._nav_buttons.append(button)
        navigation.addWidget(self.nav_buttons_host)
        navigation.addStretch()
        navigation.addWidget(_heading(APP_VERSION, "railVersion"), 0, Qt.AlignHCenter)

        status = self.statusBar()
        status.messageChanged.connect(self.lbl_status.setText)
        status.hide()
        status.showMessage("就绪")

    def _on_navigation(self, view):
        if view in WORKSPACE_VIEWS:
            self._show_workspace_view(view)
        else:
            self._show_top_page(view)

    def eventFilter(self, watched, event):
        """左侧导航按钮的拖动排序；普通点击仍交给按钮自身处理。"""
        if watched in self._nav_buttons:
            kind = event.type()
            if kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                self._nav_drag_button = watched
                self._nav_drag_origin = event.globalPosition().toPoint()
                self._nav_drag_moved = False
            elif kind == QEvent.MouseMove and self._nav_drag_button is watched:
                if event.buttons() & Qt.LeftButton:
                    offset = (event.globalPosition().toPoint()
                              - self._nav_drag_origin)
                    if not self._nav_drag_moved:
                        if offset.manhattanLength() < QApplication.startDragDistance():
                            return False
                        self._nav_drag_moved = True
                        watched.setDown(False)
                        watched.setCursor(Qt.ClosedHandCursor)
                    self._reorder_nav(watched, event)
                    event.accept()
                    return True
            elif kind == QEvent.MouseButtonRelease and self._nav_drag_button is watched:
                moved = self._nav_drag_moved
                self._nav_drag_button = None
                self._nav_drag_origin = None
                self._nav_drag_moved = False
                watched.unsetCursor()
                if moved:
                    # 拖动后的释放只负责结束拖动，不能触发导航点击。
                    watched.setDown(False)
                    event.accept()
                    return True
                # 普通点击必须继续交给按钮处理：这里若提前 setDown(False)，
                # QAbstractButton 会认为按钮已抬起而不再发出 clicked。
        return super().eventFilter(watched, event)

    def _reorder_nav(self, button, event):
        position = self.nav_buttons_host.mapFromGlobal(
            event.globalPosition().toPoint())
        order = [self.nav_buttons_layout.itemAt(index).widget()
                 for index in range(self.nav_buttons_layout.count())]
        current = order.index(button)
        others = [item for item in order if item is not button]
        target = len(others)
        for index, item in enumerate(others):
            if position.y() < item.geometry().center().y():
                target = index
                break
        if target != current:
            self.nav_buttons_layout.removeWidget(button)
            self.nav_buttons_layout.insertWidget(target, button)
            self.nav_buttons_layout.activate()
            self._nav_buttons = [
                self.nav_buttons_layout.itemAt(index).widget()
                for index in range(self.nav_buttons_layout.count())
            ]

    def _show_workspace_view(self, view):
        self._last_analysis_view = view
        self.workspace_stack.setCurrentWidget(self.analysis_page)
        self.page_title.setText("分析工作台")
        self.page_subtitle.setText("配置采集目录，检查相机、IMU 和音频数据。")
        configuration = view == "configuration"
        logs_only = view == "logs"
        self.card_cond.setVisible(configuration)
        self.result_banner.setVisible(not logs_only)
        self.result_metrics.setVisible(not logs_only)
        self.card_res.setVisible(not logs_only)
        self.card_log.setVisible(configuration or logs_only)
        self.btn_log_toggle.setVisible(not logs_only)
        self._set_log_expanded(logs_only or not self._log_collapsed)

    def _show_top_page(self, page):
        widget = self._ensure_page(page)
        if widget is None:
            return
        self.workspace_stack.setCurrentWidget(widget)
        if page == "export":
            self.page_title.setText("日志导出")
            self.page_subtitle.setText(
                "收集 EGOViewer、设备固件与手机日志，导出到独立时间戳目录。")
        else:
            self.page_title.setText("会话记录")
            self.page_subtitle.setText(
                "查看历史分析结果、打开报告，或按原目录重新分析。")
            if hasattr(widget, "reload"):
                widget.reload()

    def _ensure_page(self, page):
        if page in self._pages:
            return self._pages[page]
        try:
            if page == "export":
                from ego_checker.ui.export_view import ExportView
                widget = ExportView(log=self._append_log)
                widget.status_message.connect(
                    lambda message: self.statusBar().showMessage(message))
            elif page == "history":
                from ego_checker.ui.history_view import HistoryView
                widget = HistoryView()
                widget.open_analysis_requested.connect(self._select_analysis_root)
                widget.status_message.connect(
                    lambda message: self.statusBar().showMessage(message))
            else:
                return None
        except Exception as exc:  # noqa: BLE001 - never break the analysis window
            self._append_log(f"[页面初始化失败] {page}: {type(exc).__name__}: {exc}")
            QMessageBox.critical(self, "页面初始化失败",
                                 f"无法打开页面 {page}：\n{type(exc).__name__}: {exc}")
            return None
        self._pages[page] = widget
        self.workspace_stack.addWidget(widget)
        return widget

    def _select_analysis_root(self, root):
        self.ed_root.setText(str(root or ""))
        button = self.findChild(QToolButton, "navigation-configuration")
        if button is not None:
            button.setChecked(True)
        self._show_workspace_view("configuration")
        self.statusBar().showMessage(f"已填入数据目录：{root}")

    def _build_cond(self, box):
        panel = QVBoxLayout(box)
        panel.setContentsMargins(18, 12, 18, 15)
        panel.setSpacing(8)
        heading = QHBoxLayout()
        heading.addWidget(_heading("分析配置"), 1)
        self.btn_reset = self._btn("恢复默认参数", self._reset_params)
        self.btn_reset.setObjectName("textAction")
        heading.addWidget(self.btn_reset)
        panel.addLayout(heading)
        panel.addWidget(_divider())

        self.config_scroll = QScrollArea()
        self.config_scroll.setWidgetResizable(True)
        self.config_scroll.setFrameShape(QFrame.NoFrame)
        config = QWidget()
        config.setObjectName("configurationFields")
        self.config_scroll.setWidget(config)
        panel.addWidget(self.config_scroll, 1)
        v = QVBoxLayout(config)
        v.setContentsMargins(0, 8, 0, 6)
        v.setSpacing(8)
        v.addWidget(_heading("输入与输出", "groupTitle"))

        self.ed_root = QLineEdit()
        self.ed_root.setPlaceholderText("选择或输入采集目录")
        self.ed_out = QLineEdit()
        self.ed_out.setPlaceholderText("留空时使用数据根目录")
        self.ed_private_key = QLineEdit()
        self.ed_private_key.setPlaceholderText("留空时自动查找加密录制的 PEM 私钥")
        for label, edit, browse in (
            ("数据根目录", self.ed_root, self._pick_root),
            ("输出目录", self.ed_out, self._pick_out),
            ("RSA 私钥", self.ed_private_key, self._pick_private_key),
        ):
            caption = _heading(label, "fieldLabel")
            caption.setBuddy(edit)
            v.addWidget(caption)
            row = QHBoxLayout()
            row.addWidget(edit, 1)
            row.addWidget(self._btn("浏览…", browse))
            v.addLayout(row)

        v.addWidget(_heading("留空时，报告保存到数据根目录。", "fieldHint"))
        v.addSpacing(5)
        v.addWidget(_heading("会话与并发", "groupTitle"))
        modes = QGridLayout()
        modes.setColumnStretch(0, 1)
        modes.setColumnStretch(1, 1)
        v.addLayout(modes)

        def add_mode(label, combo, index):
            field = QVBoxLayout()
            caption = _heading(label, "fieldLabel")
            caption.setBuddy(combo)
            field.addWidget(caption)
            field.addWidget(combo)
            modes.addLayout(field, *divmod(index, 2))

        self.input_mode = WorkbenchComboBox()
        self.input_mode.addItem("单设备", "single")
        self.input_mode.addItem("多设备", "multi")
        self.input_mode.setToolTip("单设备：各设备独立分析；多设备：按录制批次组合，可选择包含多个会话的父目录")
        add_mode("会话数据类型", self.input_mode, 0)
        self.layout_mode = WorkbenchComboBox()
        self.layout_mode.addItem("录制独立目录", "separate")
        self.layout_mode.addItem("多次录制平铺", "flat")
        self.layout_mode.setToolTip(
            "录制独立目录：每次录制占用各自的设备目录（默认）。"
            "多次录制平铺：同一设备目录下并存多次录制并共用 part 目录，"
            "按 meta 声明的文件拆分会话，每次录制单独出一份报告")
        add_mode("落盘格式", self.layout_mode, 1)
        self.pairing_level = WorkbenchComboBox()
        self.pairing_level.addItem("meta校验配对", "meta")
        self.pairing_level.addItem("父目录配对", "parent")
        self.pairing_level.setToolTip(
            "仅多设备生效。meta校验配对：按 UUID/录制组ID/开始时间/主从引用校验配对（默认）。"
            "父目录配对：直接按设备父目录组合，不校验 UUID、开始时间与主从引用，差异仅作告警")
        add_mode("配对等级", self.pairing_level, 2)
        self.input_mode.currentIndexChanged.connect(self._sync_pairing_enabled)
        self._sync_pairing_enabled()

        self.analysis_workers = WorkbenchComboBox()
        for value in ANALYSIS_WORKER_CHOICES:
            label = "自动" if value == 0 else "串行" if value == 1 else f"{value} 个进程"
            self.analysis_workers.addItem(label, value)
        self.analysis_workers.setToolTip(
            "自动根据核心数、数据量及可用内存选择最多 8 个进程，预留 512MiB 系统内存；"
            "小数据优先串行，工作量较少时减少进程数。"
            "SD 卡可选择串行或 2 个进程。"
            "SEI 对齐可随 Part 并行执行；帧截取或关闭流式释放时使用串行分析。")
        add_mode("分析并发", self.analysis_workers, 3)
        v.addSpacing(3)
        v.addWidget(_divider())
        check_panel = _panel("checkPanel")
        checks = QGridLayout(check_panel)
        v.addWidget(_disclosure("检查项目", check_panel, opened=True))
        v.addWidget(check_panel)

        v.addWidget(_divider())
        capture = QWidget()
        opt = QVBoxLayout(capture)
        opt.setContentsMargins(4, 0, 6, 6)
        self.capture_disclosure = _disclosure("帧截取与音频留证", capture)
        v.addWidget(self.capture_disclosure)
        v.addWidget(capture)
        self.chk_oos = QCheckBox("不同步帧图片截取")
        self.chk_oos.setChecked(False)
        self.chk_syn = QCheckBox("同步帧图片截取")
        self.chk_syn.setChecked(False)
        self.chk_sei = QCheckBox("SEI 时间戳对齐")
        self.chk_sei.setChecked(False)

        self.ed_oos_groups = QLineEdit()
        self.ed_oos_groups.setPlaceholderText("ALL")
        self.ed_oos_groups.setValidator(QIntValidator(1, 1_000_000, self))
        self.ed_oos_groups.setFixedWidth(70)
        self.ed_oos_groups.setMinimumHeight(26)
        self.ed_oos_groups.setEnabled(False)
        self.ed_oos_groups.setToolTip("留空（ALL）截取全部不同步组；填写正整数则最多截取该组数")
        self.chk_oos.toggled.connect(self.ed_oos_groups.setEnabled)

        # 同步帧组数 (默认 10 组, 随机截取); 仅勾选「同步帧图片截取」后才可编辑
        self.sp_syn_groups = QSpinBox()
        self.sp_syn_groups.setButtonSymbols(QSpinBox.NoButtons)
        self.sp_syn_groups.setRange(1, 1000)
        self.sp_syn_groups.setValue(10)
        self.sp_syn_groups.setFixedWidth(70)
        self.sp_syn_groups.setEnabled(False)
        self.chk_syn.toggled.connect(self.sp_syn_groups.setEnabled)

        self.ed_capture_parts = QLineEdit()
        self.ed_capture_parts.setPlaceholderText("ALL")
        self.ed_capture_parts.setValidator(QIntValidator(-1_000_000, 1_000_000, self))
        self.ed_capture_parts.setFixedWidth(70)
        self.ed_capture_parts.setMinimumHeight(26)
        self.ed_capture_parts.setEnabled(False)
        self.ed_capture_parts.setToolTip(
            "留空（ALL）截取全部 Part；填写整数时首尾 Part 必选，"
            "中间优先随机选择有不同步情况的 Part；多 Part 数据最少截取首尾 2 个")

        def update_capture_part_enabled(_checked=False):
            self.ed_capture_parts.setEnabled(
                self.chk_oos.isChecked() or self.chk_syn.isChecked())

        self.chk_oos.toggled.connect(update_capture_part_enabled)
        self.chk_syn.toggled.connect(update_capture_part_enabled)

        # 同类控件内部紧凑排列，不同设置组之间保留可辨识的间距。
        self.oos_capture_layout = QHBoxLayout()
        self.oos_capture_layout.setSpacing(6)
        self.oos_capture_layout.addWidget(self.chk_oos)
        self.oos_capture_layout.addWidget(self.ed_oos_groups)
        self.oos_group_unit = QLabel("组")
        self.oos_capture_layout.addWidget(self.oos_group_unit)
        opt.addLayout(self.oos_capture_layout)

        self.syn_capture_layout = QHBoxLayout()
        self.syn_capture_layout.setSpacing(6)
        self.syn_capture_layout.addWidget(self.chk_syn)
        self.syn_capture_layout.addWidget(self.sp_syn_groups)
        self.syn_group_unit = QLabel("组")
        self.syn_capture_layout.addWidget(self.syn_group_unit)
        opt.addLayout(self.syn_capture_layout)

        self.capture_parts_layout = QHBoxLayout()
        self.capture_parts_layout.setSpacing(6)
        self.capture_parts_label = QLabel("截取帧Part数")
        self.capture_parts_layout.addWidget(self.capture_parts_label)
        self.capture_parts_layout.addWidget(self.ed_capture_parts)
        opt.addLayout(self.capture_parts_layout)

        self.chk_depth_sync = QCheckBox("Depth 同步测试")
        self.chk_depth_sync.setToolTip(
            "检查 Depth 与其它相机的同步；取消后 Depth 不参与相机间同步及其跨段补偿。"
            "Depth RGB 仅与左、右、上三目比较；鱼眼内部同步及其它检查照常执行")
        checks.addWidget(self.chk_depth_sync, 0, 0)
        checks.addWidget(self.chk_sei, 1, 1)
        self.chk_audio = QCheckBox("音频测试")
        self.chk_audio.setChecked(True)
        self.chk_audio.setToolTip(
            "检查音频时长、包完整性、连续性及音视频时间范围；取消后不读取音频")
        checks.addWidget(self.chk_audio, 0, 1)
        self.chk_meta = QCheckBox("元数据完整性测试")
        self.chk_meta.setChecked(True)
        self.chk_meta.setToolTip(
            "检查元数据、录制起止时间及相机视频文件。音频包裹视频按音频开关单独执行")
        checks.addWidget(self.chk_meta, 1, 0)
        audio = QGridLayout()
        opt.addLayout(audio)
        audio.addWidget(QLabel("音频目标时长（s）"), 0, 0)
        self.ed_audio_target = QLineEdit()
        self.ed_audio_target.setPlaceholderText("可选")
        self.ed_audio_target.setValidator(QDoubleValidator(0.000001, 1_000_000_000, 6, self))
        self.ed_audio_target.setFixedWidth(76)
        self.ed_audio_target.setToolTip("按每个音频流判定；必须同时填写实测时钟漂移 ppm")
        audio.addWidget(self.ed_audio_target, 0, 1)
        audio.addWidget(QLabel("实测漂移（ppm）"), 1, 0)
        self.ed_audio_drift = QLineEdit()
        self.ed_audio_drift.setPlaceholderText("可选")
        self.ed_audio_drift.setValidator(QDoubleValidator(0, 1_000_000, 6, self))
        self.ed_audio_drift.setFixedWidth(76)
        self.ed_audio_drift.setToolTip("留空时目标时长只展示，不输出 PASS/FAIL")
        audio.addWidget(self.ed_audio_drift, 1, 1)
        self.chk_audio_sha256 = QCheckBox("音频SHA256留证")
        self.chk_audio_sha256.setChecked(False)
        self.chk_audio_sha256.setToolTip("可审计但会完整读取音频文件，批量大文件分析耗时会增加")
        opt.addWidget(self.chk_audio_sha256)

        threshold = QWidget()
        threshold_layout = QVBoxLayout(threshold)
        threshold_layout.setContentsMargins(4, 0, 6, 6)
        self.threshold_disclosure = _disclosure("阈值设置", threshold)
        v.addWidget(_divider())
        v.addWidget(self.threshold_disclosure)
        v.addWidget(threshold)
        v.addStretch()

        # 第一行: 阈值自适应 (默认勾选) + 注释 (点开查看自适应取阈规则)
        row_adaptive = QHBoxLayout()
        self.chk_adaptive = QCheckBox("阈值自适应")
        self.chk_adaptive.setChecked(True)
        self.chk_fixed = QCheckBox("阈值固定输入")
        self.chk_fixed.setChecked(False)
        row_adaptive.addWidget(self.chk_adaptive)
        btn_note = QToolButton()
        btn_note.setText("ⓘ")
        btn_note.setCursor(Qt.PointingHandCursor)
        btn_note.setAutoRaise(True)
        btn_note.setStyleSheet("QToolButton{color:#2563eb;font-size:15px;font-weight:700;}")
        btn_note.setToolTip("点击查看阈值自适应取阈规则")
        btn_note.clicked.connect(self._show_adaptive_note)
        row_adaptive.addWidget(btn_note)
        row_adaptive.addStretch(1)
        threshold_layout.addLayout(row_adaptive)

        # 固定阈值：深度同步由 Depth 和 Depth RGB 共用一个输入。
        pg = QGridLayout()
        pg.setColumnStretch(0, 1)
        self._params = {}
        threshold_fields = [
            ("interval_ms", "帧间隔波动阈值(ms)", "10"),
            ("row_align_ms", "同行对齐阈值(ms)", "10"),
            ("cam_sync_ms", "相机同步阈值(ms)", "1"),
            ("depth_sync_ms", "深度同步阈值(ms)", "5"),
            ("imu_sync_ms", "IMU同步阈值(ms)", "1"),
            ("rgb_drop_ms", "RGB丢帧阈值(ms)", "50"),
            ("imu_drop_ms", "IMU丢帧阈值(ms)", "1.5"),
            ("grip_drop_ms", "夹爪丢帧阈值(ms)", "30"),
        ]
        threshold_layout.addWidget(self.chk_fixed)
        for row, (key, lab, default) in enumerate(threshold_fields):
            e = QLineEdit(default)
            e.setFixedWidth(56)
            e.setMinimumHeight(26)
            e.setEnabled(False)      # 阈值自适应时置灰
            if key == 'depth_sync_ms' or key.endswith('_drop_ms'):
                e.setValidator(QDoubleValidator(0.001, 1_000_000, 3, self))
            if key == 'depth_sync_ms':
                e.setToolTip('Depth、Depth RGB 与其它相机同步共用；偏差必须严格小于输入值。'
                             '自适应模式使用5 ms；关闭 Depth 测试后 Depth RGB 仍使用本阈值')
            elif key.endswith('_drop_ms'):
                e.setToolTip('固定输入模式使用此毫秒阈值，自适应模式按理论周期的1.5倍判定')
            self._params[key] = e
            pg.addWidget(QLabel(lab), row, 0)
            pg.addWidget(e, row, 1)
        threshold_layout.addLayout(pg)

        # 互斥联动: 自适应(默认) ↔ 固定输入
        def _on_adaptive(checked):
            if checked and self.chk_fixed.isChecked():
                self.chk_fixed.setChecked(False)
            self._apply_threshold_mode()
        def _on_fixed(checked):
            if checked and self.chk_adaptive.isChecked():
                self.chk_adaptive.setChecked(False)
            self._apply_threshold_mode()
        self.chk_adaptive.toggled.connect(_on_adaptive)
        self.chk_fixed.toggled.connect(_on_fixed)
        self._apply_threshold_mode()

        # 定时分析是另一种运行方式，入口放在分析配置卡内，紧邻“开始分析”。
        self.schedule_panel = _panel("schedulePanel")
        schedule_layout = QVBoxLayout(self.schedule_panel)
        schedule_layout.setContentsMargins(0, 6, 0, 2)
        schedule_layout.setSpacing(4)
        schedule_heading = QHBoxLayout()
        schedule_heading.setSpacing(6)
        schedule_heading.addWidget(_heading("定时分析", "groupTitle"))
        schedule_heading.addStretch(1)
        self.btn_schedule = self._btn("设置…", self._open_schedule_dialog)
        self.btn_schedule.setObjectName("textAction")
        self.btn_schedule.setAccessibleName("设置定时分析")
        self.btn_schedule.setToolTip("定时分析使用保存时的分析参数快照")
        schedule_heading.addWidget(self.btn_schedule)
        schedule_layout.addLayout(schedule_heading)
        schedule_status = QHBoxLayout()
        schedule_status.setSpacing(7)
        self.schedule_dot = _panel("scheduleDot")
        self.schedule_dot.setFixedSize(7, 7)
        schedule_status.addWidget(self.schedule_dot, 0, Qt.AlignTop)
        schedule_text = QVBoxLayout()
        schedule_text.setSpacing(1)
        self.lbl_schedule = _heading("未启用", "scheduleStatus")
        self.lbl_schedule.setAccessibleName("定时分析状态")
        self.lbl_schedule.setWordWrap(True)
        self.lbl_schedule.setToolTip("上次运行：—")
        schedule_text.addWidget(self.lbl_schedule)
        self.lbl_schedule_detail = _heading(
            "按设定时间自动分析目录", "scheduleDetail")
        self.lbl_schedule_detail.setWordWrap(True)
        self.lbl_schedule_detail.setToolTip("上次运行：—")
        schedule_text.addWidget(self.lbl_schedule_detail)
        schedule_status.addLayout(schedule_text, 1)
        schedule_layout.addLayout(schedule_status)

        self.btn_run = self._btn("开始分析", self._start)
        self.btn_run.setObjectName("primaryAction")
        self.btn_run.setMinimumHeight(40)
        panel.addWidget(_divider())
        panel.addWidget(self.schedule_panel)
        panel.addWidget(_divider())
        panel.addWidget(self.btn_run)

        self.btn_pause = self._btn("暂停", self._toggle_pause)
        self.btn_pause.setEnabled(False)
        self.btn_stop = self._btn("停止", self._stop_run)
        self.btn_stop.setEnabled(False)
        actions = QHBoxLayout()
        actions.addWidget(self.btn_pause, 1)
        actions.addWidget(self.btn_stop, 1)
        panel.addLayout(actions)

    def _build_res(self, box):
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 12, 0, 9)
        v.setSpacing(7)
        heading = QHBoxLayout()
        heading.setContentsMargins(19, 0, 19, 5)
        heading.addWidget(_heading("分析结果"), 1)
        v.addLayout(heading)
        btns = QHBoxLayout()
        self.btn_open_html = QPushButton("打开 HTML 报告")
        self.btn_open_dir = QPushButton("输出文件夹")
        self.btn_open_html.setEnabled(False)
        self.btn_open_dir.setEnabled(False)
        self.btn_open_html.clicked.connect(self._open_html)
        self.btn_open_dir.clicked.connect(self._open_outdir)
        self.result_search = QLineEdit()
        self.result_search.setMaximumWidth(170)
        self.result_search.setPlaceholderText("搜索分段")
        self.result_search.setAccessibleName("搜索分段")
        self.result_search.setClearButtonEnabled(True)
        self.result_filter = WorkbenchComboBox()
        self.result_filter.setObjectName("resultFilter")
        self.result_filter.setAccessibleName("结果状态")
        for key, label in RESULT_FILTERS:
            self.result_filter.addItem(label, key)
        btns.addWidget(self.result_search, 1)
        btns.addWidget(self.result_filter)
        btns.addWidget(self.btn_open_html)
        btns.addWidget(self.btn_open_dir)
        heading.addLayout(btns)

        result_body = QStackedWidget()
        self.result_body = result_body
        self.table = QTableWidget(0, 0)
        self.table.setObjectName("resultTable")
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(43)
        self.table.horizontalHeader().setMinimumHeight(36)
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setItemDelegateForColumn(1, ResultStatusDelegate(self.table))
        self.table.cellClicked.connect(self._open_detail_cell)
        for key in (Qt.Key_Return, Qt.Key_Enter):
            shortcut = QShortcut(QKeySequence(key), self.table)
            shortcut.setContext(Qt.WidgetShortcut)
            shortcut.activated.connect(lambda: self._show_part_details(self.table.currentRow()))
        result_body.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        result_body.setMinimumHeight(42)
        result_body.addWidget(self.table)
        self.result_empty = _heading("分析完成后，分段明细将显示在此处", "fieldHint")
        self.result_empty.setAlignment(Qt.AlignCenter)
        self.result_empty.setWordWrap(True)
        result_body.addWidget(self.result_empty)
        v.addWidget(result_body, 1)
        v.addWidget(_divider())
        footer = QHBoxLayout()
        footer.setContentsMargins(19, 0, 19, 0)
        self.result_count = _heading("", "fieldHint")
        footer.addWidget(self.result_count, 1)
        self.summary_button = self._btn("统计详情", self._show_statistics)
        self.summary_button.setObjectName("textAction")
        self.summary_button.setEnabled(False)
        footer.addWidget(self.summary_button)
        v.addLayout(footer)
        self.lbl_summary = QLabel("", box)
        self.lbl_summary.hide()
        self.result_search.textChanged.connect(self._filter_results)
        self.result_filter.currentIndexChanged.connect(self._filter_results)
        self._filter_results()

    def _build_log(self, box):
        self._expanded_log_max_height = box.maximumHeight()
        self._log_collapsed = False
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 10, 0, 12)
        v.setSpacing(7)
        heading = QHBoxLayout()
        heading.setContentsMargins(19, 0, 19, 0)
        heading.addWidget(_heading("运行日志"))
        self.log_runtime = _heading("", "fieldHint")
        self.log_runtime.setWordWrap(True)
        self.log_runtime.setToolTip(
            "内存为主进程及分析子进程的驻留内存之和，共享页可能重复计入。")
        heading.addWidget(self.log_runtime, 1)
        self._worker_pids = ()
        self._execution_label = "待机"
        self._memory_timer = QTimer(self, interval=1000)
        self._memory_timer.timeout.connect(self._refresh_log_runtime)
        self._refresh_log_runtime()
        self.log_filter = WorkbenchComboBox()
        self.log_filter.setObjectName("logFilter")
        self.log_filter.setAccessibleName("日志筛选")
        self.log_filter.addItems(["全部日志", "仅异常"])
        heading.addWidget(self.log_filter)
        self.btn_log_toggle = self._btn("收起", self._toggle_log)
        self.btn_log_toggle.setObjectName("textAction")
        heading.addWidget(self.btn_log_toggle)
        v.addLayout(heading)
        v.addWidget(_divider())
        self.log_path = _heading("", "logPath")
        self.log_path.setTextFormat(Qt.PlainText)
        self.log_path.setWordWrap(True)
        self.log_path.setContentsMargins(19, 0, 19, 0)
        self.log_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.log_path.hide()
        v.addWidget(self.log_path)
        self.log_views = QStackedWidget()
        self.log_views.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.log_views.setMinimumHeight(24)
        fixed_font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        self.txt_log = QPlainTextEdit()
        self.txt_log_warnings = QPlainTextEdit()
        for view, placeholder in (
            (self.txt_log, "等待分析日志"),
            (self.txt_log_warnings, "暂无异常日志"),
        ):
            view.setReadOnly(True)
            view.setFont(fixed_font)
            view.setPlaceholderText(placeholder)
            view.setMaximumBlockCount(5000)
            view.setViewportMargins(15, 0, 15, 0)
            view.setMinimumHeight(65)
            self.log_views.addWidget(view)
        v.addWidget(self.log_views)
        self.log_filter.currentIndexChanged.connect(self.log_views.setCurrentIndex)

    def _toggle_log(self):
        self._log_collapsed = not self._log_collapsed
        self._set_log_expanded(not self._log_collapsed)

    def _set_log_expanded(self, expanded):
        self.log_views.setVisible(expanded)
        self.log_path.setVisible(expanded and bool(self.log_path.text()))
        self.log_filter.setEnabled(expanded)
        self.btn_log_toggle.setText("收起" if expanded else "展开")
        self.card_log.setMaximumHeight(
            self._expanded_log_max_height if expanded else self.card_log.sizeHint().height())

    def _focus_config(self, field, disclosure=None):
        if disclosure is not None:
            disclosure.setChecked(True)
        field.setFocus()
        self.config_scroll.ensureWidgetVisible(field)

    def _btn(self, text, slot):
        b = QPushButton(text)
        b.clicked.connect(slot)
        return b

    # ---- 文件选择 ----
    def _pick_root(self):
        d = QFileDialog.getExistingDirectory(
            self, "选择数据路径", self.ed_root.text(),
            QFileDialog.ShowDirsOnly)
        if d:
            self.ed_root.setText(d)

    def _pick_out(self):
        d = QFileDialog.getExistingDirectory(
            self, "选择输出路径", self.ed_out.text(),
            QFileDialog.ShowDirsOnly)
        if d:
            self.ed_out.setText(d)

    def _pick_private_key(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 RSA 私钥", self.ed_private_key.text(), "PEM 私钥 (*.pem);;所有文件 (*)")
        if path:
            self.ed_private_key.setText(path)

    # ---- 参数 ----
    def _apply_threshold_mode(self):
        """选固定输入时启用手填阈值。"""
        fixed = self.chk_fixed.isChecked()
        for e in self._params.values():
            e.setEnabled(fixed)

    def _validate_threshold_mode(self):
        """分析前强制用户在自适应和固定输入中选择一种阈值模式。"""
        if self.chk_adaptive.isChecked() or self.chk_fixed.isChecked():
            if self.chk_fixed.isChecked():
                for key, label in (('depth_sync_ms', '深度同步阈值'),
                                   ('rgb_drop_ms', 'RGB丢帧阈值'),
                                   ('imu_drop_ms', 'IMU丢帧阈值'),
                                   ('grip_drop_ms', '夹爪丢帧阈值')):
                    edit = self._params[key]
                    try:
                        valid = (edit.hasAcceptableInput()
                                 and 0.001 <= float(edit.text().strip()) <= 1_000_000)
                    except ValueError:
                        valid = False
                    if not valid:
                        QMessageBox.warning(self, '提示', f'{label}须为0.001～1000000 ms，最多3位小数')
                        self._focus_config(edit, self.threshold_disclosure)
                        return False
            return True
        QMessageBox.warning(
            self, "提示", "请选择“阈值自适应”或“阈值固定输入”后再开始分析")
        self._focus_config(self.chk_adaptive, self.threshold_disclosure)
        return False

    def _show_adaptive_note(self):
        """阈值自适应取阈规则说明 (点 ⓘ 弹出, 非阻塞)."""
        text = (
            "帧间隔波动阈值，30FPS 为 10ms，60FPS 为 5ms；\n"
            "同行对齐阈值，30FPS 为 10ms，60FPS 为 5ms；\n"
            "相机同步阈值，RGB&IR 相机是 1ms，depth 与 depth_rgb 是 5ms，"
            "depth_rgb 与 RGB 是 5ms；固定输入模式下，Depth 和 Depth RGB 共用深度同步阈值；\n"
            "自适应模式下，IMU 同步阈值按当前录制JSON声明频率计算：400Hz 为 2.5ms，"
            "500Hz 为 2ms，1000Hz 为 1ms；没有匹配的录制JSON时，"
            "按IMU时间戳计算，并在±15Hz内吸附到标称频率；固定输入模式使用"
            "IMU同步阈值框中的数值。\n"
            "自适应模式按各流理论周期的1.5倍判定RGB、IMU和夹爪丢帧，"
            "固定输入模式使用对应的毫秒阈值。"
        )
        dlg = QDialog(self)
        dlg.setWindowTitle("阈值自适应说明")
        dlg.resize(560, 260)
        lay = QVBoxLayout(dlg)
        lab = QLabel(text)
        lab.setWordWrap(True)
        lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lab.setStyleSheet("font-size:14px;line-height:170%;")
        lay.addWidget(lab)
        btn = QPushButton("关闭")
        btn.setFixedWidth(96)
        btn.clicked.connect(dlg.accept)
        lay.addWidget(btn, alignment=Qt.AlignRight)
        dlg.setAttribute(Qt.WA_DeleteOnClose)
        dlg.show()

    def _sync_pairing_enabled(self):
        self.pairing_level.setEnabled(self.input_mode.currentData() == "multi")

    def _reset_params(self):
        self.input_mode.setCurrentIndex(0)
        self.layout_mode.setCurrentIndex(0)
        self.pairing_level.setCurrentIndex(0)
        self.analysis_workers.setCurrentIndex(0)
        self._sync_pairing_enabled()
        defaults = {"interval_ms": "10", "row_align_ms": "10",
                    "cam_sync_ms": "1", "depth_sync_ms": "5", "imu_sync_ms": "1",
                    "rgb_drop_ms": "50", "imu_drop_ms": "1.5", "grip_drop_ms": "30"}
        for k, v in defaults.items():
            if k in self._params:
                self._params[k].setText(v)
        self.chk_adaptive.setChecked(True)
        self.chk_fixed.setChecked(False)
        for check in (self.chk_depth_sync, self.chk_oos, self.chk_syn, self.chk_sei):
            check.setChecked(False)
        self.ed_capture_parts.clear()
        self.ed_oos_groups.clear()
        self.sp_syn_groups.setValue(10)
        self.chk_audio.setChecked(True)
        self.chk_meta.setChecked(True)
        self.ed_audio_target.clear()
        self.ed_audio_drift.clear()
        self.chk_audio_sha256.setChecked(False)
        self.statusBar().showMessage("已恢复默认参数")

    def _collect_params(self):
        def fv(key, cast, default):
            e = self._params.get(key)
            if e is None:
                return default
            try:
                return cast(e.text().strip()) or default
            except ValueError:
                return default
        def optional_float(edit):
            text = edit.text().strip()
            return float(text) if text else None

        fixed = self.chk_fixed.isChecked()
        return {
            "input_mode": self.input_mode.currentData(),
            "layout_mode": self.layout_mode.currentData(),
            "pairing_level": self.pairing_level.currentData(),
            "analysis_workers": self.analysis_workers.currentData(),
            "private_key": self.ed_private_key.text().strip() or None,
            "adaptive_thresholds": self.chk_adaptive.isChecked(),
            "depth_sync": self.chk_depth_sync.isChecked(),
            "frame_count_ms": fv("frame_count_ms", float, 1.0),
            "interval_ms": fv("interval_ms", float, 10.0),
            "row_align_ms": fv("row_align_ms", float, 10.0),
            "cam_sync_ms": fv("cam_sync_ms", float, 1.0),
            "depth_sync_ms": fv("depth_sync_ms", float, 5.0),
            "imu_sync_ms": fv("imu_sync_ms", float, 1.0),
            "rgb_drop_ms": fv("rgb_drop_ms", float, 50.0) if fixed else None,
            "imu_drop_ms": fv("imu_drop_ms", float, 1.5) if fixed else None,
            "grip_drop_ms": fv("grip_drop_ms", float, 30.0) if fixed else None,
            "audio": self.chk_audio.isChecked(),
            "meta_check": self.chk_meta.isChecked(),
            "audio_target_s": optional_float(self.ed_audio_target),
            "audio_drift_ppm": optional_float(self.ed_audio_drift),
            "audio_sha256": self.chk_audio_sha256.isChecked(),
        }

    def _collect_options(self, *, warn_capture=True):
        """Collect and validate post-processing options shared by manual and scheduled runs."""
        try:
            oos_group_limit = parse_oos_group_limit(self.ed_oos_groups.text())
            capture_part_limit = parse_capture_part_limit(self.ed_capture_parts.text())
        except ValueError as exc:
            if warn_capture:
                QMessageBox.warning(self, "提示", describe_exception(exc))
                if "Part" in str(exc):
                    self._focus_config(self.ed_capture_parts, self.capture_disclosure)
                else:
                    self._focus_config(self.ed_oos_groups, self.capture_disclosure)
            return None
        options = {
            "whitelist": None,   # GUI 不提供白名单输入; 命令行 --wl 仍可用
            "capture_oos": self.chk_oos.isChecked(),
            "oos_group_limit": oos_group_limit,
            "capture_synced": self.chk_syn.isChecked(),
            "capture_part_limit": capture_part_limit,
            "sei_align": self.chk_sei.isChecked(),
            "synced_groups": int(self.sp_syn_groups.value()),
        }
        if (self.chk_oos.isChecked() or self.chk_syn.isChecked()) and not fe.ffmpeg_available():
            if warn_capture:
                QMessageBox.warning(self, "提示",
                                    "勾选了帧截取但未找到 ffmpeg，将跳过帧截取功能。")
            options["capture_oos"] = False
            options["capture_synced"] = False
        return options

    def _ensure_run_log(self):
        if self._run_log is not None:
            return True
        try:
            self._run_log = RunLogWriter.create()
        except OSError as exc:
            QMessageBox.critical(
                self, "无法保存运行日志",
                f"工具目录下的 log 文件夹无法写入，分析未启动：\n{exc}")
            return False
        self._python_exception_hooks = install_python_exception_logging(self._run_log)
        try:
            self._run_log.enable_fault_handler()
        except Exception as exc:  # noqa: BLE001
            self._run_log.write(f"[faulthandler初始化异常] {exc}")
        try:
            self._run_log.write_runtime_header()
        except Exception:  # noqa: BLE001
            import traceback
            self._run_log.write(f"[启动信息记录异常]\n{traceback.format_exc()}")
        return True

    # ---- 运行 ----
    def _start(self):
        if not self._validate_threshold_mode():
            return
        root = self.ed_root.text().strip()
        if not root or not os.path.isdir(root):
            QMessageBox.warning(self, "提示", "请先选择有效的数据路径")
            return
        out = self.ed_out.text().strip() or root   # 未指定输出目录时默认用数据根目录
        params = self._collect_params()
        if (params["audio"] and params["audio_drift_ppm"] is not None
                and params["audio_target_s"] is None):
            QMessageBox.warning(self, "提示", "实测音频时钟漂移 ppm 必须与目标时长同时填写")
            self._focus_config(self.ed_audio_target, self.capture_disclosure)
            return
        options = self._collect_options()
        if options is None:
            return
        if not self._ensure_run_log():
            return
        self._stop_requested = False
        self._run_ctx = {"root": root, "out": out, "started": time.monotonic(),
                         "source": "manual"}
        self._launch_worker(root, out, params, options)

    def _launch_worker(self, root, out, params, options, run_ctx=None):
        if not self._ensure_run_log():
            return
        if run_ctx is not None:
            self._run_ctx = dict(run_ctx)
        previous = getattr(self, "worker", None)
        if previous is not None and not previous.isRunning():
            previous_task = getattr(previous, "task", None)
            if previous_task is not None:
                previous_task.release_results()
        self._clear_previous_results()
        self.btn_run.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_pause.setText("暂停")
        self.btn_stop.setEnabled(True)
        self.progress.setRange(0, 1)
        self.progress.advance(0)
        self._preparation_active = True
        self._preparation_started = monotonic()
        self._preparation_phase = "启动分析线程"
        self._paused_in_preparation = False
        self.progress.set_running(True)
        self.progress.set_busy(True)
        self._refresh_preparation_indicator()
        self.log_path.clear()
        self.log_path.hide()
        self.statusBar().showMessage("正在准备分析…")
        self._append_log("\n—— 新任务 ——")
        self._append_log(f"运行日志: {self._run_log.path}")

        self.worker = AnalysisWorker(
            root, out, params, options, log_sink=self._run_log.write)
        self.worker.log.connect(self._display_log)
        self.worker.progress.connect(self._on_progress)
        self.worker.part_counts.connect(self._show_part_counts)
        self.worker.parts_discovered.connect(self._on_parts_discovered)
        self.worker.part_started.connect(self._on_part_started)
        self.worker.part_updated.connect(self._on_part_updated)
        self.worker.execution_mode.connect(self._on_execution_mode)
        self.worker.done.connect(self._on_done)
        self.worker.failed.connect(self._on_failed)
        self.worker.stopped.connect(self._on_stopped)
        self._on_execution_mode(())
        self._memory_timer.start()
        self.worker.start()

    def _clear_previous_results(self):
        self._results = []
        self._part_names = []
        self._part_states = []
        self._result_rows = []
        self._visible_result_count = 0
        self._live_part_counts = (0, 0, 0, 0)
        self._html_path = ""
        self._out_root = ""
        self._fill_table([])
        self.table.setColumnCount(0)
        self.lbl_summary.clear()
        self.lbl_summary.hide()
        self.summary_button.setEnabled(False)
        self.btn_open_html.setEnabled(False)
        self.btn_open_dir.setEnabled(False)

    def _stop_worker_for_close(self, timeout_ms=CLOSE_WAIT_MS):
        """Request cooperative cancellation and keep Qt objects alive until it ends."""
        worker = getattr(self, "worker", None)
        if worker is None or not worker.isRunning():
            return True
        self._append_log("[工具退出] 正在停止后台分析并等待部分报告收尾…")
        worker.stop()
        finished = worker.wait() if timeout_ms is None else worker.wait(timeout_ms)
        if finished:
            self._append_log("[工具退出] 后台分析线程已结束")
        else:
            self._append_log(
                f"[工具退出] 等待后台分析线程超过 {timeout_ms / 1000:g} 秒，已取消关闭")
        return finished

    def closeEvent(self, event):
        self.stop_services()
        export_view = self._pages.get("export")
        if export_view is not None:
            try:
                export_view.shutdown()
            except Exception:
                pass
        if not self._stop_worker_for_close():
            event.ignore()
            self.statusBar().showMessage("后台分析仍在停止，请稍后再次关闭")
            QMessageBox.warning(
                self,
                "正在停止分析",
                "后台分析尚未在 30 秒内安全结束，程序未强制退出。\n"
                "请等待当前读取或报告写入结束后再次关闭。",
            )
            return
        event.accept()
        super().closeEvent(event)

    def _toggle_pause(self):
        w = getattr(self, "worker", None)
        if w is None or not w.isRunning():
            return
        if w.is_paused():
            w.resume()
            self.progress.set_running(True)
            self._paused_in_preparation = False
            self.btn_pause.setText("暂停")
            if self._preparation_active:
                self._refresh_preparation_indicator()
            else:
                self.statusBar().showMessage("已继续")
            self._append_log("[已继续]")
        else:
            w.pause()
            self.progress.set_running(False)
            self._paused_in_preparation = self._preparation_active
            self.btn_pause.setText("继续")
            self.statusBar().showMessage("已暂停")
            self._append_log("[已暂停]")

    def _stop_run(self):
        w = getattr(self, "worker", None)
        if w is None or not w.isRunning():
            return
        self._stop_requested = True
        w.stop()
        self._preparation_active = False
        self.progress.set_busy(False)
        self.progress.set_running(False)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.statusBar().showMessage("正在停止…")
        self._append_log("[正在停止…]")

    def _on_progress(self, name, i, total):
        if getattr(self, "_preparation_active", False) is True:
            if name.startswith("分析 "):
                self._preparation_active = False
                self.progress.set_busy(False)
            else:
                self._preparation_phase = name
                self._refresh_preparation_indicator()
                return
        self.progress.setRange(0, max(1, total))
        self.progress.advance(i)
        percent = min(100, max(0, 100 * i // max(1, total)))
        self.progress_text.setText(f"{percent}%")
        self.statusBar().showMessage(f"分析中 · {name}")

    def _reset_run_buttons(self):
        self._preparation_active = False
        self._paused_in_preparation = False
        self.progress.set_busy(False)
        self.progress.set_running(False)
        self._memory_timer.stop()
        self._worker_pids = ()
        self._execution_label = "待机"
        self._refresh_log_runtime()
        self.btn_run.setEnabled(True)
        self.btn_pause.setEnabled(False)
        self.btn_pause.setText("暂停")
        self.btn_stop.setEnabled(False)

    def _on_done(self, results, out_root, html_path):
        self._results = results
        self._out_root = out_root
        self._html_path = html_path
        self._reset_run_buttons()
        self.statusBar().showMessage("分析已完成")
        finished = sum(not result.stopped_before_analysis for result in results)
        self.progress_text.setText(f"{finished} / {len(results)} Part")
        stats = rep.compute_stats(results)
        self.lbl_summary.setText(
            f"Part 总数: <b>{stats['total']}</b> ｜ 正常: <b style='color:#16a34a'>{stats['normal']}</b> ｜ "
            f"异常: <b style='color:#dc2626'>{stats['abnormal']}</b> ｜ 白名单: <b>{stats['whitelisted']}</b> ｜ "
            f"执行异常: <b>{stats['errors']}</b> ｜ 必需证据未验证: <b>{stats['unverified']}</b> ｜ "
            f"音频证据未验证(诊断): <b>{stats['audio_unverified']}</b> ｜ "
            f"音频节拍疑似异常(诊断): <b style='color:#d97706'>{stats['audio_suspected']}</b> ｜ "
            f"合格时长: <b>{stats['pass_s']:.1f}s</b> ｜ 不合格时长: <b style='color:#dc2626'>{stats['fail_s']:.1f}s</b>")
        self.summary_button.setEnabled(True)
        self._fill_table(results)
        self.btn_open_html.setEnabled(True)
        self.btn_open_dir.setEnabled(True)
        worker = getattr(self, "worker", None)
        stopped = self._stop_requested or bool(
            getattr(worker, "was_stopped", lambda: False)())
        if stopped:
            return
        self._record_history("finished", results, out_root, html_path)
        self._finish_schedule("finished", html_path, results=results)

    def _on_failed(self, msg):
        self._mark_incomplete_parts("分析失败", "未执行")
        message = str(msg or "").strip() or "错误：未知异常，后台未提供详细原因，请查看运行日志。"
        if "错误：" not in message:
            message = "错误：" + message
        if "发生阶段：" not in message:
            message = "发生阶段：未提供\n" + message
        worker = getattr(self, "worker", None)
        task = getattr(worker, "task", None)
        root = str(task.root) if task is not None else self.ed_root.text().strip()
        out = str(task.out_root) if task is not None else (self.ed_out.text().strip() or root)
        if root:
            message += f"\n数据目录：{root}"
        if out:
            message += f"\n输出目录：{out}"
        try:
            self._append_log(f"[分析失败] {message}")
        except Exception:
            # Low memory can also prevent the log widget from allocating text.
            # Still attempt to display the short failure dialog.
            message += "\n界面日志更新失败。"
        task_log_path = getattr(task, 'log_path', None)
        if task_log_path is not None or self._run_log is not None:
            message += f"\n运行日志：{task_log_path or self._run_log.path}"
        else:
            message += "\n运行日志文件不可用，请复制界面下方的运行日志。"
        self._reset_run_buttons()
        self.statusBar().showMessage("分析失败，请查看错误提示及运行日志")
        scheduled = str(self._run_ctx.get("source") or "").startswith("scheduled")
        if scheduled:
            self._finish_schedule("failed", "", error=message)
            return
        retryable = bool(getattr(task, "retryable", False))
        buttons = QMessageBox.Ok | QMessageBox.Retry if retryable else QMessageBox.Ok
        dialog = QMessageBox(QMessageBox.Critical, "分析失败", message, buttons, self)
        dialog.setTextFormat(Qt.PlainText)
        dialog.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        if retryable:
            dialog.button(QMessageBox.Retry).setText("重试")
            dialog.button(QMessageBox.Ok).setText("关闭")
            dialog.setDefaultButton(QMessageBox.Retry)
        try:
            clicked = dialog.exec()
        finally:
            dialog.deleteLater()
        if retryable and clicked == QMessageBox.Retry:
            self._retry_failed_task(task)

    def _retry_failed_task(self, task):
        worker = getattr(self, "worker", None)
        if worker is not None and worker.isRunning() and not worker.wait(5000):
            self._append_log("[重试] 后台分析线程尚未结束，本次未启动重试")
            self.statusBar().showMessage("重试未启动：后台分析尚未结束，请稍后点击开始")
            return
        try:
            self._append_log("[重试] 内存不足失败后，按原任务参数重新分析")
        except Exception:  # 低内存下日志控件可能仍无法分配
            pass
        self._launch_worker(task.root, task.out_root, task.params, task.options)

    def _on_stopped(self):
        self._mark_incomplete_parts("已停止", "未执行")
        self._append_log("[分析已停止]")
        self._reset_run_buttons()
        self.statusBar().showMessage("已停止（部分报告已生成）")
        summary = self.lbl_summary.text()
        self.lbl_summary.setText(
            "<b style='color:#b45309'>分析已停止，已生成部分报告</b>"
            + (f" ｜ {summary}" if summary else ""))
        self._record_history("partial", self._results, self._out_root, self._html_path)
        self._finish_schedule("partial", self._html_path, results=self._results)

    # ------------------------------------------------------------ 会话记录
    def _record_history(self, status, results, out_root, html_path):
        ctx = dict(self._run_ctx or {})
        if not str(ctx.get("root") or "").strip():
            # Direct _on_done() calls from tests/embedding have no analysis run
            # context; do not write a meaningless history record.
            return
        if self._history_pending:
            return
        self._history_pending = True
        duration = None
        if ctx.get("started"):
            duration = round(time.monotonic() - ctx["started"], 1)
        if isinstance(html_path, (list, tuple)):
            paths = [str(path) for path in html_path if path]
        else:
            paths = [str(html_path)] if html_path else []
        try:
            summary = analysis_history.summarize_results(results) if results else {}
            parts = analysis_history.summarize_parts(results) if results else []
            labels = analysis_history.device_labels_of(results) if results else []
            kind = "flat" if len(paths) > 1 or len(parts) > 1 else "single"
            analysis_history.record_analysis(
                kind=kind, root=ctx.get("root", ""),
                out_root=out_root or ctx.get("out", ""),
                html_path=paths[0] if paths else "", html_paths=paths,
                status=status, summary=summary, parts=parts,
                device_labels=labels, duration_s=duration,
                note="定时任务" if str(ctx.get("source", "")).startswith("scheduled") else "",
            )
        except Exception as exc:  # noqa: BLE001 - history must not break analysis
            self._append_log(f"[会话记录] 写入失败：{exc}")
        finally:
            self._history_pending = False
        view = self._pages.get("history")
        if view is not None:
            try:
                view.reload()
            except Exception:
                pass

    # ------------------------------------------------------------ 定时分析
    def start_services(self):
        """Start the scheduler after the window is shown (not in __init__)."""
        if self._services_started:
            return
        self._scheduler = ScheduleController(self)
        self._scheduler.due.connect(self._on_schedule_due)
        self._scheduler.status_changed.connect(self._on_schedule_status)
        self._scheduler.log.connect(self._append_log)
        self._scheduler.start()
        self._services_started = True
        self._update_schedule_labels()

    def stop_services(self):
        if self._scheduler is not None:
            self._scheduler.stop()
            self._scheduler = None
        self._services_started = False

    def _open_schedule_dialog(self):
        if self._scheduler is None:
            self.start_services()
        if self._scheduler is None:
            return
        from ego_checker.ui.schedule_dialog import ScheduleDialog
        settings = self._scheduler.settings
        dialog = ScheduleDialog(settings, from_disk=schedule_path().is_file(), parent=self)
        if dialog.exec() != QDialog.Accepted:
            return
        values = dialog.values()
        if values.get("run_now"):
            self._run_schedule_now(values)
            return
        params = self._collect_params()
        if (params["audio"] and params["audio_drift_ppm"] is not None
                and params["audio_target_s"] is None):
            QMessageBox.warning(self, "提示", "实测音频时钟漂移 ppm 必须与目标时长同时填写")
            return
        options = self._collect_options(warn_capture=False)
        if options is None:
            return
        roots = values["data_roots"]
        new = ScheduleSettings(
            mode=MODE_SCHEDULED,
            enabled=bool(values["enabled"]),
            repeat=values["repeat"],
            time=values["time"],
            date=values["date"],
            data_roots=list(roots),
            data_root=roots[0] if roots else "",
            out_root=values["out_root"],
            independent_output=bool(values["independent_output"]),
            catch_up=bool(values["catch_up"]),
            grace_minutes=int(values["grace_minutes"]),
            params=params,
            options=options,
            last_trigger_for=settings.last_trigger_for,
            last_run=settings.last_run,
        )
        self._scheduler.update_settings(new)
        self._update_schedule_labels()
        self._append_log(f"[定时] 设置已保存：{len(roots)} 个目录；"
                         f"{self._scheduler.status_text()}")

    def _run_schedule_now(self, values):
        if self._schedule_batch:
            QMessageBox.warning(self, "提示", "已有定时批量分析正在进行")
            return
        worker = getattr(self, "worker", None)
        if worker is not None and worker.isRunning():
            QMessageBox.warning(self, "提示", "已有分析任务在运行")
            return
        roots = list(values.get("data_roots") or [])
        if not roots:
            QMessageBox.warning(self, "提示", "请先添加至少一个定时数据目录")
            return
        missing = [path for path in roots if not os.path.isdir(path)]
        if missing:
            QMessageBox.warning(self, "提示", "以下目录不存在：\n" + "\n".join(missing))
            return
        params = self._collect_params()
        options = self._collect_options()
        if options is None:
            return
        self._schedule_batch = {
            "occurrence": None, "roots": roots, "index": 0, "runs": [],
            "started": time.monotonic(),
            "batch_stamp": time.strftime("%Y%m%d_%H%M%S"),
            "source": "scheduled_now", "out_base": values.get("out_root", ""),
            "independent_output": bool(values.get("independent_output", True)),
            "params": params, "options": options,
        }
        self._append_log(f"[定时] 立即运行 {len(roots)} 个目录")
        self._start_next_scheduled()

    def _on_schedule_due(self, payload):
        data = payload if isinstance(payload, dict) else {}
        occurrence = data.get("occurrence")
        try:
            raw = data.get("settings") if isinstance(data.get("settings"), dict) else {}
            roots = raw.get("data_roots")
            if not isinstance(roots, list):
                roots = [raw.get("data_root")] if raw.get("data_root") else []
            roots = [str(item).strip() for item in roots
                     if isinstance(item, str) and str(item).strip()]
            seen = set()
            roots = [item for item in roots if not (item in seen or seen.add(item))]
            if not roots:
                self._append_log("[定时] 没有配置定时数据目录，本次跳过")
                self._scheduler.mark_finished(
                    "failed_to_start", occurrence=occurrence,
                    error="没有配置定时数据目录")
                self._update_schedule_labels()
                return
            if self._schedule_batch:
                self._scheduler.mark_finished(
                    "skipped_busy", occurrence=occurrence, error="上一批仍在进行")
                self._update_schedule_labels()
                return
            worker = getattr(self, "worker", None)
            if worker is not None and worker.isRunning():
                self._scheduler.mark_finished(
                    "skipped_busy", occurrence=occurrence, error="已有分析任务")
                self._update_schedule_labels()
                return
            self._schedule_batch = {
                "occurrence": occurrence, "roots": roots, "index": 0, "runs": [],
                "started": time.monotonic(),
                "batch_stamp": time.strftime("%Y%m%d_%H%M%S"),
                "source": "scheduled",
                "out_base": str(raw.get("out_root") or "").strip(),
                "independent_output": bool(raw.get("independent_output", True)),
                "params": raw.get("params") if isinstance(raw.get("params"), dict) else {},
                "options": raw.get("options") if isinstance(raw.get("options"), dict) else {},
            }
            self._append_log(f"[定时] 到达计划时刻，共 {len(roots)} 个目录")
            self._start_next_scheduled()
        except Exception as exc:  # noqa: BLE001 - Qt slot must not raise
            self._schedule_batch = None
            self._append_log(f"[定时] 触发失败：{exc}")
            self._scheduler.mark_finished(
                "failed_to_start", occurrence=occurrence, error=str(exc))
            self._update_schedule_labels()

    def _scheduled_out_dir(self, batch, index, root):
        base = batch.get("out_base") or str(data_directory() / "reports")
        if not batch.get("independent_output", True):
            os.makedirs(base, exist_ok=True)
            return base
        stamp = batch.get("batch_stamp") or time.strftime("%Y%m%d_%H%M%S")
        total = len(batch.get("roots") or [])
        if total <= 1:
            name = f"scheduled_{stamp}"
        else:
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_",
                          os.path.basename(str(root).rstrip("\\/"))) or "root"
            name = f"scheduled_{stamp}_{index + 1:02d}_{safe[:40]}"
        out = os.path.join(base, name)
        try:
            os.makedirs(out, exist_ok=True)
        except OSError as exc:  # noqa: BLE001
            self._append_log(f"[定时] 创建输出目录失败，改用 {base}：{exc}")
            os.makedirs(base, exist_ok=True)
            return base
        return out

    def _start_next_scheduled(self):
        batch = self._schedule_batch
        if not batch:
            return
        while batch["index"] < len(batch["roots"]):
            index = batch["index"]
            root = batch["roots"][index]
            batch["index"] += 1
            if not root or not os.path.isdir(root):
                batch["runs"].append({
                    "root": root, "status": "failed_to_start",
                    "error": "数据目录不存在", "report": "",
                })
                self._append_log(f"[定时] 目录不存在，跳过：{root or '(空)'}")
                continue
            out = self._scheduled_out_dir(batch, index, root)
            ctx = {
                "root": root, "out": out, "started": time.monotonic(),
                "source": batch.get("source", "scheduled"),
                "scheduled_for": batch.get("occurrence"),
                "batch_index": index, "batch_total": len(batch["roots"]),
            }
            self.statusBar().showMessage(
                f"定时分析 {index + 1}/{len(batch['roots'])}：{root}")
            self._stop_requested = False
            try:
                self._launch_worker(root, out, batch.get("params") or {},
                                    batch.get("options") or {}, run_ctx=ctx)
                return
            except Exception as exc:  # noqa: BLE001
                batch["runs"].append({
                    "root": root, "status": "failed_to_start",
                    "error": str(exc), "report": "",
                })
                self._append_log(f"[定时] 启动失败：{root}：{exc}")
        self._finalize_schedule_batch()

    def _finalize_schedule_batch(self):
        batch = self._schedule_batch
        if not batch:
            return
        self._schedule_batch = None
        runs = batch.get("runs") or []
        duration = time.monotonic() - (batch.get("started") or time.monotonic())
        if not runs:
            overall = "failed_to_start"
        elif any(item.get("status") == "partial" for item in runs):
            overall = "partial"
        elif all(item.get("status") == "finished" for item in runs):
            overall = "finished"
        elif any(item.get("status") == "finished" for item in runs):
            overall = "partial_success"
        elif any(item.get("status") == "skipped_busy" for item in runs):
            overall = "skipped_busy"
        else:
            overall = "failed"
        report = ""
        for item in reversed(runs):
            if item.get("report"):
                report = item["report"]
                break
        error = next((item.get("error") for item in runs if item.get("error")), "")
        if self._scheduler is not None:
            self._scheduler.mark_finished(
                overall, occurrence=batch.get("occurrence"), duration_s=duration,
                report=report, error=error,
                runs=[{key: value for key, value in item.items() if key != "problems"}
                      for item in runs] if len(runs) > 1 else None)
        self._update_schedule_labels()
        ok = sum(1 for item in runs if item.get("status") == "finished")
        self._append_log(f"[定时] 批次结束：{ok}/{len(runs)} 个目录成功")
        self.statusBar().showMessage(f"定时分析结束：{ok}/{len(runs)} 个目录成功")

    def _finish_schedule(self, status, report="", error="", results=None):
        ctx = self._run_ctx if isinstance(self._run_ctx, dict) else {}
        occurrence = ctx.get("scheduled_for")
        duration = None
        if ctx.get("started"):
            duration = time.monotonic() - ctx["started"]
        batch = self._schedule_batch
        if batch:
            batch["runs"].append({
                "root": ctx.get("root", ""), "status": status,
                "report": report or "", "error": error or "",
                "duration_s": round(duration, 1) if duration is not None else None,
                "out_root": ctx.get("out", ""),
            })
            if status == "partial":
                self._finalize_schedule_batch()
            else:
                self._start_next_scheduled()
            return
        if self._scheduler is not None:
            self._scheduler.mark_finished(
                status, occurrence=occurrence, duration_s=duration,
                report=report or "", error=error)
            self._update_schedule_labels()

    def _on_schedule_status(self, text):
        self.statusBar().showMessage(text)
        self._update_schedule_labels()

    def _set_schedule_tone(self, tone):
        colors = {"active": "#4f9d7c", "warning": "#d08a3e", "idle": "#a4abbc"}
        color = colors.get(tone, colors["idle"])
        self.schedule_dot.setStyleSheet(
            f"QFrame#scheduleDot {{ background: {color}; border-radius: 3px; }}")

    def _update_schedule_labels(self):
        if not hasattr(self, "lbl_schedule"):
            return
        if self._scheduler is None:
            self.lbl_schedule.setText("未启用")
            self.lbl_schedule_detail.setText("按设定时间自动分析目录")
            self._set_schedule_tone("idle")
            return
        settings = self._scheduler.settings
        roots = list(settings.data_roots or [])
        if not roots and settings.data_root:
            roots = [settings.data_root]
        count = f"{len(roots)} 个目录" if roots else "未配置数据目录"
        repeat = "仅一次" if settings.repeat == REPEAT_ONCE else "每天"
        if settings.mode != MODE_SCHEDULED:
            status = "未启用"
            detail = "按设定时间自动分析目录"
            tone = "idle"
        elif not self._scheduler.available:
            status = "另一实例负责定时"
            detail = "本实例不执行；保存的配置不变"
            tone = "warning"
        elif not settings.enabled:
            status = "已暂停"
            when = settings.time
            if settings.repeat == REPEAT_ONCE and settings.date:
                when = f"{settings.date[5:]} {settings.time}"
            detail = f"{repeat} {when} · {count}"
            tone = "idle"
        elif settings.next_run:
            next_run = format_dt(settings.next_run)
            if len(next_run) > 16 and next_run[16:17] == ":":
                next_run = next_run[:16]
            status = f"下次 {next_run}"
            detail = f"{repeat} · {count}"
            tone = "active"
        else:
            status = "等待触发"
            detail = f"{repeat} · {count}"
            tone = "active"
        self.lbl_schedule.setText(status)
        self.lbl_schedule_detail.setText(detail)
        last_run = self._scheduler.last_run_text()
        self.lbl_schedule.setToolTip(last_run)
        self.lbl_schedule_detail.setToolTip(last_run)
        self._set_schedule_tone(tone)

    def _show_statistics(self):
        QMessageBox.information(self, "统计详情", self.lbl_summary.text())

    def _show_part_counts(self, total, analyzed, passed, issues):
        self._live_part_counts = (total, analyzed, passed, issues)
        for key, count in zip(("total", "analyzed", "pass", "issue"), (total, analyzed, passed, issues)):
            self.metric_values[key].setText(str(count))

    def _on_execution_mode(self, worker_pids):
        self._worker_pids = worker_pids
        count = len(worker_pids)
        self._execution_label = f"并发（{count} 进程）" if count else "串行"
        self._refresh_log_runtime()

    def _refresh_log_runtime(self):
        size = resident_memory_bytes(self._worker_pids)
        memory = f"{size / (1024 * 1024):,.0f} MiB" if size is not None else "未取得"
        self.log_runtime.setText(f"{self._execution_label} · 内存 {memory}")
        if self._preparation_active:
            self._refresh_preparation_indicator()

    def _refresh_preparation_indicator(self):
        if not self._preparation_active or self._paused_in_preparation:
            return
        elapsed = max(0, int(monotonic() - self._preparation_started))
        minutes, seconds = divmod(elapsed, 60)
        self.progress_text.setText(f"准备中 · 已用 {minutes:02d}:{seconds:02d}")
        self.statusBar().showMessage(f"正在准备分析 · {self._preparation_phase}")

    def _on_parts_discovered(self, names):
        self._part_names = list(names)
        self._results = [None] * len(self._part_names)
        self._part_states = ["waiting"] * len(self._part_names)
        self._show_part_counts(len(self._part_names), 0, 0, 0)
        self._render_result_table()

    def _on_part_started(self, index, name):
        if not 0 <= index < len(self._part_names) or self._part_names[index] != name:
            return
        self._part_states[index] = "analyzing"
        self._render_result_row(index)

    def _on_part_updated(self, index, result):
        if not 0 <= index < len(self._part_names) or result.name != self._part_names[index]:
            return
        previous = self._results[index]
        self._results[index] = result
        self._part_states[index] = "not_run" if result.stopped_before_analysis else "completed"
        self._render_result_row(index)
        self._update_live_part_counts(previous, result)

    def _mark_incomplete_parts(self, active_state, waiting_state):
        for index, result in enumerate(self._results):
            if result is not None:
                continue
            self._part_states[index] = (
                active_state if self._part_states[index] == "analyzing" else waiting_state)
            self._render_result_row(index)

    def _fill_table(self, results):
        self._results = list(results)
        self._part_names = [result.name for result in self._results]
        self._part_states = [
            "not_run" if result.stopped_before_analysis else "completed"
            for result in self._results
        ]
        self._render_result_table()

    def _render_result_table(self):
        headers = ["分段", "状态", "相机同步", "IMU 同步", "音频连续性", "详情"]
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(0)
            self.table.setColumnCount(len(headers))
            self.table.setHorizontalHeaderLabels(headers)
            self.table.setRowCount(len(self._part_names))
            self.table.setColumnHidden(
                4, bool(self._results)
                and not any(result is not None and result.audio_enabled
                            for result in self._results))
            self._result_rows = [
                (name.casefold(), self._row_filter_status(index))
                for index, name in enumerate(self._part_names)
            ]
            for row in range(len(self._part_names)):
                self._render_result_row(row, update_filter=False)
        finally:
            self.table.setUpdatesEnabled(True)
        self._refresh_live_part_counts()
        self._filter_results()

    def _row_filter_status(self, row):
        result = self._results[row]
        return result_filter_status(result) if result is not None else "pending"

    def _render_result_row(self, row, *, update_filter=True):
        result = self._results[row]
        state = self._part_states[row]
        if result is not None and result.audio_enabled:
            self.table.setColumnHidden(4, False)
        if result is None:
            status_labels = {
                "waiting": "等待中",
                "analyzing": "分析中",
                "failed": "分析失败",
                "stopped": "已停止",
                "not_run": "未执行",
            }
            status = "pending" if state in ("waiting", "analyzing", "stopped", "not_run") else "issue"
            display_status = "analyzing" if state == "analyzing" else status
            status_label = status_labels[state]
            checks = ("—", "—", "—")
            details = "—"
        else:
            status = result_filter_status(result)
            display_status = status
            status_label = dict(RESULT_FILTERS)[status]
            checks = _part_checks(result)
            details = "查看"

        self._result_rows[row] = self._part_names[row].casefold(), status
        cells = (self._part_names[row], status_label, *checks, details)
        for column, value in enumerate(cells):
            item = QTableWidgetItem(value)
            if column == 1:
                item.setData(Qt.UserRole, display_status)
            elif column == DETAIL_COLUMN and details == "查看":
                item.setForeground(QColor("#5042b1"))
            self.table.setItem(row, column, item)
        if update_filter:
            self._update_result_row_visibility(row)

    def _refresh_live_part_counts(self):
        results = [result for result in self._results if result is not None]
        self._show_part_counts(
            len(self._part_names),
            sum(not result.stopped_before_analysis for result in results),
            sum(result_filter_status(result) == "pass" for result in results),
            sum(result_filter_status(result) == "issue" for result in results))

    @staticmethod
    def _result_count_delta(result):
        if result is None or result.stopped_before_analysis:
            return 0, 0, 0
        status = result_filter_status(result)
        return 1, int(status == "pass"), int(status == "issue")

    def _update_live_part_counts(self, previous, result):
        total, analyzed, passed, issues = self._live_part_counts
        old = self._result_count_delta(previous)
        new = self._result_count_delta(result)
        self._show_part_counts(
            total,
            analyzed + new[0] - old[0],
            passed + new[1] - old[1],
            issues + new[2] - old[2])

    def _completed_results(self):
        return [result for result in self._results if result is not None]

    def _filter_results(self):
        query = self.result_search.text().strip().casefold()
        selected = self.result_filter.currentData()
        rows = getattr(self, "_result_rows", ())
        visible = 0
        for row, (name, status) in enumerate(rows):
            matches = query in name and (selected == "all" or selected == status)
            self.table.setRowHidden(row, not matches)
            visible += matches
        self._visible_result_count = visible
        self._update_result_filter_summary()

    def _update_result_row_visibility(self, row):
        query = self.result_search.text().strip().casefold()
        selected = self.result_filter.currentData()
        name, status = self._result_rows[row]
        visible = query in name and (selected == "all" or selected == status)
        was_visible = not self.table.isRowHidden(row)
        self.table.setRowHidden(row, not visible)
        if visible != was_visible:
            self._visible_result_count += 1 if visible else -1
        self._update_result_filter_summary()

    def _update_result_filter_summary(self):
        total = len(self._result_rows)
        self.result_count.setText(
            f"显示 {self._visible_result_count} / {total} 个 Part" if total else "")
        empty_text = ("没有符合当前条件的分段" if total
                      else "分析完成后，分段明细将显示在此处")
        self.result_empty.setText(empty_text)
        self.result_body.setCurrentWidget(
            self.table if self._visible_result_count else self.result_empty)

    def _open_detail_cell(self, row, column):
        if column == DETAIL_COLUMN:
            self._show_part_details(row)

    def _show_part_details(self, row):
        if not 0 <= row < len(self._results):
            return
        result = self._results[row]
        if result is None:
            return
        columns = rep.ReportColumns(self._completed_results())
        dialog = QDialog(self)
        dialog.setWindowTitle(f"分段详情 — {result.name}")
        dialog.resize(820, 600)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("双击带详情的检查项可查看源记录。"))
        headers = columns.headers()
        cells = columns.row_cells(result)
        table = QTableWidget(len(headers), 2)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setHorizontalHeaderLabels(["检查项", "结果"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        for index, (header, value) in enumerate(zip(headers, cells)):
            table.setItem(index, 0, QTableWidgetItem(header))
            table.setItem(index, 1, QTableWidgetItem(value))
        table.resizeRowsToContents()
        table.cellDoubleClicked.connect(lambda index, _: self._on_cell_double_clicked(row, index))
        for key in (Qt.Key_Return, Qt.Key_Enter):
            shortcut = QShortcut(QKeySequence(key), table)
            shortcut.setContext(Qt.WidgetShortcut)
            shortcut.activated.connect(lambda: self._on_cell_double_clicked(row, table.currentRow()))
        layout.addWidget(table)
        layout.addWidget(self._btn("关闭", dialog.accept), 0, Qt.AlignRight)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _on_cell_double_clicked(self, row, col):
        """双击单元格 → 弹出该列异常详情 (内容与 HTML 报告折叠详情一致)."""
        if not self._results or row < 0 or row >= len(self._results):
            return
        r = self._results[row]
        if r is None:
            return
        cols = rep.ReportColumns(self._completed_results())
        details = cols.row_details(r)
        if not 0 <= col < len(details) or not details[col]:
            self._append_log(f"Part {r.name} 该单元格无展开详情")
            return
        blocks = rep.detail_blocks(details[col])
        if not blocks:
            self._append_log(f"Part {r.name} 该单元格无展开详情")
            return
        self._show_detail_dialog(f"{r.name}", blocks)

    def _show_detail_dialog(self, name, blocks):
        """blocks: [(标题, 表头, 行列表), ...] — 同一格多块详情堆叠显示."""
        dlg = QDialog(self)
        titles = " · ".join(t for t, _h, _r in blocks if t)
        dlg.setWindowTitle(f"详情 — {name}{' — ' + titles if titles else ''}")
        dlg.resize(820, 520)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("数据行号从 1 开始；CSV 表头不计入，第一条时间戳记录为第 1 行。"))
        for title, headers, rows in blocks:
            if title:
                cap = QLabel(title)
                cap.setStyleSheet("font-weight:600;")
                lay.addWidget(cap)
            tbl = QTableWidget(len(rows), len(headers))
            tbl.setEditTriggers(QTableWidget.NoEditTriggers)
            tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
            tbl.setAlternatingRowColors(True)
            tbl.setHorizontalHeaderLabels(headers)
            tbl.horizontalHeader().setStretchLastSection(False)
            tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
            for ri, rowvals in enumerate(rows):
                for ci, v in enumerate(rowvals):
                    item = QTableWidgetItem(str(v))
                    if isinstance(v, (int, float)):
                        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    tbl.setItem(ri, ci, item)
            lay.addWidget(tbl)
        close_btn = QPushButton("关闭")
        close_btn.setFixedWidth(96)
        close_btn.clicked.connect(dlg.accept)
        lay.addWidget(close_btn, alignment=Qt.AlignRight)
        dlg.exec()

    # ---- 动作 ----
    def _open_html(self):
        target = report_open_target(self._html_path)
        if target is not None and (target.is_file() or target.is_dir()):
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _open_outdir(self):
        if os.path.isdir(self._out_root):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._out_root))

    def _display_log(self, msg):
        prefix = "[分析开始] 本次分析日志: "
        if msg.startswith(prefix):
            self.log_path.setText(msg.removeprefix(prefix))
            self.log_path.setVisible(not self.log_views.isHidden())
        self.txt_log.appendPlainText(msg)
        if LOG_WARNING.search(msg):
            self.txt_log_warnings.appendPlainText(msg)

    def _append_log(self, msg):
        """Persist GUI-originated messages before displaying them."""
        if self._run_log is not None:
            try:
                self._run_log.write(msg)
            except Exception as exc:  # noqa: BLE001 - keep the GUI responsive
                self._run_log = None
                self._display_log(f"[运行日志写入失败] {exc}")
        self._display_log(msg)

    def persist_unhandled_exception(self, detail):
        """Best-effort emergency write that is safe from non-GUI threads."""
        writer = self._run_log
        if writer is not None:
            try:
                writer.write(f"[未捕获异常]\n{detail}")
            except Exception:
                pass
