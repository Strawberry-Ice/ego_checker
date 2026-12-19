"""日志导出页（EGO v0.1.9）：设备日志收集、固件/手机导出与打包。

界面按数采分析工具的紫色工作台风格实现；业务逻辑位于
``ego_checker.relay.exporter`` 与 ``ego_checker.relay.evlog_pack``。
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QDateTime, Qt, QTime, QTimer, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDateTimeEdit, QDialog,
    QDialogButtonBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QScrollArea, QSpinBox, QSplitter,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)
from PySide6.QtCore import QUrl

from ego_checker.relay import (
    config, evlog_pack, exporter, export_state, mobile_adb, wifi,
)
from ego_checker.runtime.user_data import ensure_data_directory
from .export_workers import (
    BleProvisionWorker, BleScanWorker, CountWorker, DiscoverWorker,
    ExportWorker, FirmwareScanWorker, MobileScanWorker, PackWorker,
    RootScanWorker, WifiScanWorker,
)
from .theme import divider, heading, panel


# 指环/手表等从设备的 BLE 广播名前缀；配网只需要选主设备。
_SLAVE_BLE_PREFIXES = ("umifinger", "umi_finger", "wristcam", "umigripper")


def _tag_export_input(widget, editable=False):
    """统一本页输入控件的 QSS 名称，保证文字左边距一致。

    可编辑 QComboBox 内部还会嵌一层 QLineEdit，左边再多 2px；用单独的
    名称把它的左侧内边距收到 7px，内部 lineEdit 再补 3px，最终文字与
    普通输入框的起点一致。
    """
    widget.setObjectName("exportEditableInput" if editable else "exportInput")
    return widget


class _FixedCombo(QComboBox):
    """筛选与日志来源下拉框：只通过点击切换，滚轮交给外层页面滚动，不改当前值。"""

    def wheelEvent(self, event):
        event.ignore()


class _RangeDateTimeEdit(QDateTimeEdit):
    """时间段输入框：滚轮交给外层页面滚动，不改当前值；弹层可加「此刻」。"""

    def __init__(self, value, parent=None):
        super().__init__(value, parent)
        self.setCalendarPopup(True)
        self.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.setMinimumWidth(150)
        self._popup_button = None

    def wheelEvent(self, event):
        event.ignore()

    def add_popup_action(self, text, callback):
        """在日历弹层底部追加按钮；点击后执行回调并关闭弹层。"""
        calendar = self.calendarWidget()
        if calendar is None or calendar.layout() is None:
            return None
        button = QPushButton(text, calendar)
        button.clicked.connect(lambda: self._trigger_popup_action(callback))
        calendar.layout().addWidget(button)
        self._popup_button = button
        self._update_calendar_height()
        return button

    def showEvent(self, event):
        super().showEvent(event)
        # 工作台样式在页面挂到主窗口后才生效，显示时按实际按钮高度重算。
        self._update_calendar_height()

    def _update_calendar_height(self):
        """QCalendarWidget 的 sizeHint 不含后加控件，显式补足按钮高度，避免挤占日期。"""
        calendar = self.calendarWidget()
        button = self._popup_button
        if calendar is None or button is None:
            return
        button.ensurePolished()
        needed = calendar.sizeHint().height() + button.sizeHint().height()
        if calendar.minimumHeight() != needed:
            calendar.setMinimumHeight(needed)

    def _trigger_popup_action(self, callback):
        callback()
        calendar = self.calendarWidget()
        if calendar is None:
            return
        popup = calendar.window()
        if popup is not calendar and popup is not self.window():
            popup.close()


class _PopupScanCombo(QComboBox):
    """展开下拉列表时发出信号，用于按需自动扫描 BLE / Wi-Fi。"""

    popup_requested = Signal()

    def showPopup(self):
        self.popup_requested.emit()
        super().showPopup()


class FirmwareDeviceDialog(QDialog):
    """勾选要从电脑端补拉固件日志的设备。"""

    def __init__(self, devices, selected, parent=None):
        super().__init__(parent)
        self.setWindowTitle("选择固件设备")
        self.resize(620, 420)
        layout = QVBoxLayout(self)
        hint = QLabel("不勾选表示自动模式（优先导出历史使用过的设备）。")
        hint.setObjectName("fieldHint")
        layout.addWidget(hint)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["设备", "序列号", "连接", "IP"])
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QAbstractItemView.NoSelection)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        chosen = set(selected or [])
        for device in devices:
            serial = str(device.get("serial") or "")
            item = QTreeWidgetItem([
                str(device.get("name") or "(未命名)"), serial,
                str(device.get("connection") or ""), str(device.get("ip") or ""),
            ])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(0, Qt.Checked if serial and serial in chosen else Qt.Unchecked)
            item.setData(0, Qt.UserRole, serial)
            self.tree.addTopLevelItem(item)
        layout.addWidget(self.tree, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确定")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected_serials(self):
        result = []
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            if item.checkState(0) == Qt.Checked:
                serial = str(item.data(0, Qt.UserRole) or "").strip()
                if serial:
                    result.append(serial)
        return result


class ManualLogDialog(QDialog):
    """按分类勾选具体日志文件。"""

    def __init__(self, discovered, parent=None):
        super().__init__(parent)
        self.setWindowTitle("手动选择日志文件")
        self.resize(760, 520)
        layout = QVBoxLayout(self)
        hint = QLabel("按文件名中的时间戳选择日志，避免不同会话混包。")
        hint.setObjectName("fieldHint")
        layout.addWidget(hint)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["名称", "大小", "时间"])
        self.tree.setSelectionMode(QAbstractItemView.NoSelection)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        labels = {category["key"]: category["label"] for category in evlog_pack.CATEGORIES}
        for key, files in (discovered or {}).items():
            if not files:
                continue
            top = QTreeWidgetItem([labels.get(key, key), "", ""])
            top.setFlags(top.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
            top.setCheckState(0, Qt.Unchecked)
            self.tree.addTopLevelItem(top)
            for entry in files:
                item = QTreeWidgetItem([
                    entry.get("rel") or os.path.basename(entry.get("abs", "")),
                    _human_size(entry.get("size")),
                    _stamp_text(entry.get("stamp")),
                ])
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(0, Qt.Unchecked)
                item.setData(0, Qt.UserRole, (key, entry.get("abs")))
                top.addChild(item)
            top.setExpanded(True)
        layout.addWidget(self.tree, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确定")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected(self):
        result = {}
        for index in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(index)
            for child_index in range(top.childCount()):
                item = top.child(child_index)
                if item.checkState(0) != Qt.Checked:
                    continue
                key, path = item.data(0, Qt.UserRole)
                result.setdefault(str(key), []).append(str(path))
        return result


def _human_size(value) -> str:
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f}{unit}" if unit != "B" else f"{int(size)}B"
        size /= 1024.0
    return f"{size:.1f}GB"


def _stamp_text(value) -> str:
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "-"


def _system_now() -> QDateTime:
    """当前系统时间，截到秒；独立函数便于离线用例固定时间。"""
    now = QDateTime.currentDateTime()
    now.setTime(QTime(now.time().hour(), now.time().minute(),
                      now.time().second()))
    return now


class ExportView(QWidget):
    """日志导出工作台。"""

    status_message = Signal(str)
    exported = Signal(str)

    def __init__(self, log=None, parent=None):
        super().__init__(parent)
        self._log = log or (lambda _message: None)
        self._root_scan = None
        self._mobile_scan = None
        self._firmware_scan = None
        self._ble_scan = None
        self._ble_worker = None
        self._wifi_scan = None
        self._discover = None
        self._export_worker = None
        self._pack_worker = None
        self._firmware_serials: list[str] = []
        self._manual_selection: dict = {}
        self._incremental_ctx = None
        self._device_ip = ""
        self._export_target = ""
        self._count_worker = None
        self._count_pending = False
        self._widen_worker = None
        self._retry_widen = ""
        self._count_timer = QTimer(self)
        self._count_timer.setSingleShot(True)
        self._count_timer.setInterval(300)
        self._count_timer.timeout.connect(self._refresh_counts)
        settings = config.load_export_settings()
        self._saved_root = str(settings.get("ego_viewer_root") or "").strip()
        self._known_roots = []
        self._known_roots_before = []
        self._scan_auto = True
        self._build_ui()
        self._refresh_roots(auto=True)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(18)
        root.addWidget(split, 1)

        left = panel()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(16, 12, 16, 14)
        left_layout.setSpacing(9)
        config_header = QHBoxLayout()
        config_header.setSpacing(8)
        config_header.addWidget(heading("导出配置"), 1)
        self.btn_rescan = QPushButton("重新检查 EGOViewer")
        self.btn_rescan.setToolTip("重新识别本机 EGOViewer 安装目录")
        self.btn_rescan.clicked.connect(lambda: self._refresh_roots(auto=False))
        config_header.addWidget(self.btn_rescan)
        left_layout.addLayout(config_header)
        left_layout.addWidget(divider())
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        body.setObjectName("configurationFields")
        scroll.setWidget(body)
        left_layout.addWidget(scroll, 1)
        form = QVBoxLayout(body)
        form.setContentsMargins(0, 4, 4, 4)
        form.setSpacing(9)
        self._build_ble(form)
        self._build_source(form)
        self._build_filters(form)
        self._build_output(form)
        self._build_actions(form)
        split.addWidget(left)

        right = QVBoxLayout()
        right.setSpacing(12)
        status = panel()
        status_layout = QVBoxLayout(status)
        status_layout.setContentsMargins(18, 12, 18, 14)
        status_layout.setSpacing(6)
        status_layout.addWidget(heading("导出状态"))
        self.lbl_phase = QLabel("就绪")
        self.lbl_phase.setObjectName("groupTitle")
        status_layout.addWidget(self.lbl_phase)
        self.lbl_path = QLabel("尚未导出")
        self.lbl_path.setObjectName("fieldHint")
        self.lbl_path.setWordWrap(True)
        self.lbl_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        status_layout.addWidget(self.lbl_path)
        self.lbl_detail = QLabel("")
        self.lbl_detail.setObjectName("fieldHint")
        self.lbl_detail.setWordWrap(True)
        status_layout.addWidget(self.lbl_detail)
        row = QHBoxLayout()
        self.btn_open_export = QPushButton("打开导出目录")
        self.btn_open_export.setEnabled(False)
        self.btn_open_export.clicked.connect(self._open_export_dir)
        row.addWidget(self.btn_open_export)
        row.addStretch(1)
        status_layout.addLayout(row)
        right.addWidget(status)

        log_panel = panel("logPanel")
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(18, 10, 18, 12)
        log_layout.setSpacing(6)
        log_layout.addWidget(heading("导出日志"))
        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumBlockCount(5000)
        self.txt_log.setPlaceholderText("等待导出")
        log_layout.addWidget(self.txt_log, 1)
        right.addWidget(log_panel, 1)
        right_widget = QWidget()
        right_widget.setLayout(right)
        split.addWidget(right_widget)
        split.setSizes([400, 760])
        # 本页单独统一输入控件的内边距：地址下拉（可编辑 QComboBox）默认会在
        # 内部再套一层 QLineEdit 边距，文字比输出路径多缩进约 5px；这里普通
        # 输入框用 9px、可编辑下拉用 7px + 内部 3px，使两者文字起点一致，
        # 同时把控件高度统一为 33px。
        self.setStyleSheet("""
QComboBox#exportInput { padding: 5px 24px 5px 9px; }
QComboBox#exportEditableInput { padding: 5px 24px 5px 7px; }
QLineEdit#exportInput { padding: 5px 9px; }
QDateTimeEdit#exportInput {
    background: #fbfcff; border: 1px solid #dce1ec; border-radius: 6px;
    padding: 4px 6px; min-height: 21px;
}
QDateTimeEdit#exportInput:hover { border-color: #c7c0fa; }
QDateTimeEdit#exportInput:focus { border-color: #695aec; }
""")
        # 可编辑 QComboBox 的内部 QLineEdit 不继承上面的后代选择器，
        # 需单独设置左侧内边距，才能与普通输入框的文字起点一致。
        for combo in (self.cmb_root, self.cmb_ssid):
            combo.lineEdit().setStyleSheet(
                "padding: 0px 0px 0px 3px; border: 0px; background: transparent;")

    def _section(self, form, text):
        caption = heading(text, "groupTitle")
        form.addWidget(caption)
        return caption

    def _build_source(self, form):
        self._section(form, "日志来源")
        row = QHBoxLayout()
        self.cmb_root = _tag_export_input(_FixedCombo(), editable=True)
        self.cmb_root.setEditable(True)
        self.cmb_root.setMinimumWidth(200)
        self.cmb_root.editTextChanged.connect(self.cmb_root.setToolTip)
        self.cmb_root.editTextChanged.connect(self._schedule_counts)
        self.cmb_root.activated.connect(
            lambda _index: self._show_root_path_start())
        self.cmb_root.activated.connect(self._schedule_counts)
        self.cmb_root.activated.connect(lambda _index: self._remember_root())
        self.cmb_root.lineEdit().editingFinished.connect(self._remember_root)
        row.addWidget(self.cmb_root, 1)
        btn = QPushButton("浏览…")
        btn.clicked.connect(self._pick_root)
        row.addWidget(btn)
        form.addLayout(row)
        hint = QLabel("自动识别已安装的 EGOViewer；也可手动选择包含 EGOViewer.exe 的目录。")
        hint.setObjectName("fieldHint")
        hint.setWordWrap(True)
        form.addWidget(hint)

        self.chk_app = QCheckBox("EGOViewer 应用日志（app）")
        self.chk_sdk = QCheckBox("Orbbec SDK 日志（sdk）")
        self.chk_firmware = QCheckBox("设备固件日志（firmware，实时拉取）")
        self.chk_app.setChecked(True)
        self.chk_sdk.setChecked(True)
        self.chk_firmware.setChecked(True)
        self.lbl_count_app = QLabel("")
        self.lbl_count_sdk = QLabel("")
        self.lbl_count_firmware = QLabel("")
        for checkbox, label in (
                (self.chk_app, self.lbl_count_app),
                (self.chk_sdk, self.lbl_count_sdk),
                (self.chk_firmware, self.lbl_count_firmware)):
            label.setObjectName("fieldHint")
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(checkbox)
            row.addWidget(label)
            row.addStretch(1)
            form.addLayout(row)
            checkbox.toggled.connect(self._schedule_counts)
        self.lbl_count_firmware.setText("[实时拉取]")

        mobile_row = QHBoxLayout()
        self.chk_mobile = QCheckBox("手机日志（Android/adb）")
        mobile_row.addWidget(self.chk_mobile)
        mobile_row.addStretch(1)
        form.addLayout(mobile_row)
        mobile_line = QHBoxLayout()
        self.cmb_mobile = _tag_export_input(_FixedCombo())
        self.cmb_mobile.setMinimumWidth(150)
        self.cmb_mobile.setEnabled(False)
        mobile_line.addWidget(self.cmb_mobile, 1)
        self.btn_scan_mobile = QPushButton("扫描手机")
        self.btn_scan_mobile.setEnabled(False)
        self.btn_scan_mobile.clicked.connect(self._scan_mobile)
        mobile_line.addWidget(self.btn_scan_mobile)
        form.addLayout(mobile_line)
        self.chk_mobile.toggled.connect(self._on_mobile_toggled)

        fw_row = QHBoxLayout()
        fw_row.addWidget(QLabel("固件设备"))
        self.btn_fw_devices = QPushButton("选择设备…")
        self.btn_fw_devices.setEnabled(False)
        self.btn_fw_devices.clicked.connect(self._scan_firmware)
        fw_row.addWidget(self.btn_fw_devices)
        self.lbl_fw_mode = QLabel("自动（历史优先）")
        self.lbl_fw_mode.setObjectName("fieldHint")
        self.lbl_fw_mode.setWordWrap(True)
        fw_row.addWidget(self.lbl_fw_mode, 1)
        form.addLayout(fw_row)
        self.chk_firmware.toggled.connect(self._sync_firmware_row)
        self.chk_mobile.toggled.connect(self._sync_firmware_row)
        self._sync_firmware_row()

    def _build_filters(self, form):
        self._section(form, "筛选")
        self.cmb_filter = _tag_export_input(_FixedCombo())
        self.cmb_filter.addItem("全部日志", "all")
        self.cmb_filter.addItem("最近 N 天", "days")
        self.cmb_filter.addItem("时间段", "range")
        self.cmb_filter.addItem("手动勾选文件", "manual")
        self.cmb_filter.currentIndexChanged.connect(self._on_filter_changed)
        form.addWidget(self.cmb_filter)
        self.stack_filter = QWidget()
        self.stack_layout = QVBoxLayout(self.stack_filter)
        self.stack_layout.setContentsMargins(0, 0, 0, 0)
        self.stack_layout.setSpacing(6)
        form.addWidget(self.stack_filter)

        self.filter_all = QLabel("导出当前来源下全部日志。")
        self.filter_all.setObjectName("fieldHint")
        self.filter_all.setWordWrap(True)
        days = QWidget()
        days_layout = QHBoxLayout(days)
        days_layout.setContentsMargins(0, 0, 0, 0)
        days_layout.addWidget(QLabel("最近"))
        self.sp_days = QSpinBox()
        self.sp_days.setRange(1, 3650)
        self.sp_days.setValue(3)
        self.sp_days.valueChanged.connect(self._schedule_counts)
        days_layout.addWidget(self.sp_days)
        days_layout.addWidget(QLabel("天"))
        days_layout.addStretch(1)
        self.filter_days = days
        range_widget = QWidget()
        range_layout = QGridLayout(range_widget)
        range_layout.setContentsMargins(0, 2, 0, 0)
        range_layout.setHorizontalSpacing(8)
        range_layout.setVerticalSpacing(6)
        self._range_follow = True
        now = _system_now()
        self.dt_start = self._make_range_edit(QDateTime(now.date(), QTime(0, 0)))
        self.dt_start.add_popup_action("此刻", self._on_range_start_now)
        self.dt_end = self._make_range_edit(now)
        self.dt_start.dateTimeChanged.connect(self._schedule_counts)
        self.dt_end.dateTimeChanged.connect(self._on_range_end_changed)
        for row, (text, edit) in enumerate((("起始时间", self.dt_start),
                                            ("结束时间", self.dt_end))):
            label = QLabel(text)
            label.setObjectName("fieldLabel")
            label.setMinimumWidth(52)
            range_layout.addWidget(label, row, 0)
            range_layout.addWidget(edit, row, 1)
        range_layout.setColumnStretch(1, 1)
        QWidget.setTabOrder(self.dt_start, self.dt_end)
        self._range_follow_timer = QTimer(self)
        self._range_follow_timer.setInterval(1000)
        self._range_follow_timer.timeout.connect(self._refresh_range_end)
        self._range_follow_timer.start()
        self.filter_range = range_widget
        manual = QWidget()
        manual_layout = QHBoxLayout(manual)
        manual_layout.setContentsMargins(0, 0, 0, 0)
        self.btn_manual = QPushButton("选择日志文件…")
        self.btn_manual.clicked.connect(self._pick_manual)
        manual_layout.addWidget(self.btn_manual)
        self.lbl_manual = QLabel("未选择")
        self.lbl_manual.setObjectName("fieldHint")
        self.lbl_manual.setWordWrap(True)
        manual_layout.addWidget(self.lbl_manual, 1)
        self.filter_manual = manual
        for widget in (self.filter_all, self.filter_days,
                       self.filter_range, self.filter_manual):
            self.stack_layout.addWidget(widget)
        self.cmb_filter.setCurrentIndex(self.cmb_filter.findData("range"))
        self._on_filter_changed()

    def _build_output(self, form):
        self._section(form, "输出与选项")
        row = QHBoxLayout()
        self.ed_out = _tag_export_input(QLineEdit(str(config.EXPORT_DIR)))
        row.addWidget(self.ed_out, 1)
        btn = QPushButton("浏览…")
        btn.clicked.connect(self._pick_out)
        row.addWidget(btn)
        form.addLayout(row)
        self.chk_zip = QCheckBox("先压缩再导出 zip（不保留原目录）")
        self.chk_zip.setChecked(True)
        self.chk_zip.setToolTip(
            "勾选后「开始一键导出」只保留同名 zip，不再保留原导出目录；\n"
            "取消勾选则保留导出目录，便于直接检查文件。")
        form.addWidget(self.chk_zip)
        self.chk_incremental = QCheckBox("只导新增日志（app/SDK）")
        self.chk_incremental.setToolTip(
            "仅对 app/SDK 本机日志生效：只导出上次成功导出之后新增的部分。\n"
            "手机日志和设备固件日志仍全量拉取；首次导出会全量并记录起点。")
        self.chk_incremental.toggled.connect(self._schedule_counts)
        self.lbl_incr = QLabel("增量起点：—")
        self.lbl_incr.setObjectName("fieldHint")
        self.lbl_incr.setWordWrap(True)
        inc_row = QHBoxLayout()
        inc_row.addWidget(self.chk_incremental)
        inc_row.addStretch(1)
        self.btn_clear_incr = QPushButton("清除记录")
        self.btn_clear_incr.clicked.connect(self._clear_incremental)
        inc_row.addWidget(self.btn_clear_incr)
        form.addLayout(inc_row)
        form.addWidget(self.lbl_incr)

    def _build_actions(self, form):
        self._section(form, "执行")
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        form.addWidget(self.progress)
        row = QHBoxLayout()
        self.btn_export = QPushButton("开始一键导出")
        self.btn_export.setObjectName("primaryAction")
        self.btn_export.setMinimumHeight(38)
        self.btn_export.clicked.connect(self._start_export)
        row.addWidget(self.btn_export, 1)
        self.btn_pack = QPushButton("打包导出")
        self.btn_pack.setMinimumHeight(38)
        self.btn_pack.clicked.connect(self._start_pack)
        row.addWidget(self.btn_pack)
        self.btn_cancel = QPushButton("取消任务")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._cancel)
        row.addWidget(self.btn_cancel)
        form.addLayout(row)

    def _build_ble(self, form):
        caption = self._section(form, "蓝牙配网 · 发现设备并接入局域网")
        caption.setToolTip(
            "扫描只列出 EGO 设备（按广播名称 / 厂商 OUI 过滤），按信号强度排序。\n"
            "配网请选择主设备（广播名形如 EGO-4B_…）；指环、手表等从设备不需要配网。\n"
            "配网成功后记录的设备 IP 会作为导出固件日志时的优先目标。")

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.cmb_ble = _tag_export_input(_PopupScanCombo())
        self.cmb_ble.setMinimumWidth(160)
        self.cmb_ble.setToolTip("点击下拉会自动扫描附近 EGO BLE 设备")
        self.cmb_ble.popup_requested.connect(self._scan_ble_if_empty)
        self.btn_ble_scan = QPushButton("扫描设备")
        self.btn_ble_scan.clicked.connect(self._scan_ble)
        self.cmb_ssid = _tag_export_input(_PopupScanCombo(), editable=True)
        self.cmb_ssid.setEditable(True)
        self.cmb_ssid.setToolTip("电脑可见的 Wi-Fi；电脑当前连接的网络会自动选中")
        self.cmb_ssid.popup_requested.connect(self._scan_wifi_if_empty)
        self.btn_wifi_scan = QPushButton("搜索 WiFi")
        self.btn_wifi_scan.clicked.connect(self._scan_wifi)
        self.ed_password = _tag_export_input(QLineEdit())
        self.ed_password.setEchoMode(QLineEdit.Password)
        self.ed_password.setPlaceholderText("Wi-Fi 密码（开放网络留空）")
        self.ed_password.setAccessibleName("Wi-Fi 密码")
        self.ed_password.setToolTip("要连接的 Wi-Fi 密码；开放网络留空")
        self.btn_provision = QPushButton("配置 Wi-Fi 并添加设备")
        self.btn_provision.clicked.connect(self._provision)
        self.lbl_ble = QLabel("空闲")
        self.lbl_ble.setObjectName("fieldHint")
        self.lbl_ble.setWordWrap(True)

        scan_grid = QGridLayout()
        scan_grid.setContentsMargins(0, 0, 0, 0)
        scan_grid.setHorizontalSpacing(6)
        scan_grid.setVerticalSpacing(6)
        scan_grid.setColumnStretch(0, 1)
        scan_grid.addWidget(self.cmb_ble, 0, 0)
        scan_grid.addWidget(self.btn_ble_scan, 0, 1)
        scan_grid.addWidget(self.cmb_ssid, 1, 0)
        scan_grid.addWidget(self.btn_wifi_scan, 1, 1)
        scan_grid.addWidget(self.ed_password, 2, 0, 1, 2)
        layout.addLayout(scan_grid)
        layout.addWidget(self.btn_provision)
        layout.addWidget(self.lbl_ble)
        form.addWidget(container)

    # ------------------------------------------------------------- helpers
    def _append(self, text: str):
        stamp = datetime.now().strftime("%H:%M:%S")
        self.txt_log.appendPlainText(f"[{stamp}] {text}")
        self._log(text)
        self.status_message.emit(text)

    def _refresh_roots(self, auto=False):
        if self._root_scan is not None and self._root_scan.isRunning():
            return
        self._scan_auto = bool(auto)
        self._known_roots_before = list(self._known_roots)
        self.btn_rescan.setEnabled(False)
        if auto:
            self._append("正在识别本机 EGOViewer 安装目录…")
        self._root_scan = RootScanWorker(deep=not auto, parent=self)
        self._root_scan.result.connect(self._on_roots)
        self._root_scan.failed.connect(self._on_root_scan_failed)
        self._root_scan.finished.connect(lambda: self.btn_rescan.setEnabled(True))
        self._root_scan.start()

    def _on_roots(self, roots):
        roots = [str(path) for path in (roots or []) if str(path).strip()]
        current = self.cmb_root.currentText().strip()
        saved = self._saved_root
        if saved and saved not in roots and evlog_pack.is_ego_viewer_root(saved):
            roots.append(saved)
        if roots:
            roots = evlog_pack.sort_ego_viewer_roots(roots)
        auto = bool(self._scan_auto)
        previous = list(self._known_roots_before)
        self._known_roots = list(roots)
        self.cmb_root.clear()
        for path in roots:
            self.cmb_root.addItem(path, path)
        selected = ""
        if roots:
            if auto:
                # 启动：优先恢复上次选择；保存路径失效时回落到最新版本。
                if saved and self.cmb_root.findData(saved) >= 0:
                    selected = saved
                if not selected:
                    selected = roots[0]
            elif current and current not in previous:
                # 手工输入的目录不因重新检查被覆盖，仍保存在候选中。
                if self.cmb_root.findData(current) >= 0:
                    selected = current
                else:
                    self.cmb_root.setEditText(current)
                    selected = current
            else:
                # 重新检查（含深扫描）完成后选择识别到的最新版本。
                selected = roots[0]
            if selected and self.cmb_root.findData(selected) >= 0:
                self.cmb_root.setCurrentIndex(self.cmb_root.findData(selected))
        elif current:
            self.cmb_root.setEditText(current)
        self._show_root_path_start()
        if roots:
            if auto and saved and selected == saved:
                self._append(f"识别到 {len(roots)} 个 EGOViewer 目录，已恢复上次选择")
            elif selected == roots[0]:
                self._append(f"识别到 {len(roots)} 个 EGOViewer 目录，已选择最新版本")
            else:
                self._append(f"识别到 {len(roots)} 个 EGOViewer 目录")
        else:
            self._append("未自动识别到 EGOViewer 目录，可手动浏览选择")
        if selected:
            self._remember_root()
        self._update_incremental_label()
        self._schedule_counts()

    def _remember_root(self):
        path = self.cmb_root.currentText().strip()
        if not path or path == self._saved_root:
            return
        self._saved_root = path
        settings = config.load_export_settings()
        settings["ego_viewer_root"] = path
        config.save_export_settings(settings)

    def _on_root_scan_failed(self, message):
        self.btn_rescan.setEnabled(True)
        self._append(f"EGOViewer 目录识别失败：{message}")

    def _show_root_path_start(self):
        """地址框从路径开头显示；完整路径放到悬停提示，避免只看到末尾。"""
        text = self.cmb_root.currentText().strip()
        self.cmb_root.setToolTip(text)
        line = self.cmb_root.lineEdit()
        if line is not None and not line.hasFocus():
            line.setCursorPosition(0)
            line.deselect()

    def _pick_root(self):
        path = QFileDialog.getExistingDirectory(self, "选择 EGOViewer 安装目录")
        if path:
            index = self.cmb_root.findData(path)
            if index >= 0:
                self.cmb_root.setCurrentIndex(index)
            else:
                self.cmb_root.setEditText(path)
            self._show_root_path_start()
            self._remember_root()

    def _pick_out(self):
        path = QFileDialog.getExistingDirectory(self, "选择导出目录")
        if path:
            self.ed_out.setText(path)

    def _on_mobile_toggled(self, checked):
        self.cmb_mobile.setEnabled(checked)
        self.btn_scan_mobile.setEnabled(checked)
        self._schedule_counts()
        if checked:
            self._scan_mobile()

    def _sync_firmware_row(self, _checked=None):
        enabled = self.chk_firmware.isChecked() or self.chk_mobile.isChecked()
        self.btn_fw_devices.setEnabled(enabled)
        self.lbl_fw_mode.setEnabled(enabled)

    def _on_filter_changed(self, _index=None):
        mode = self.cmb_filter.currentData()
        for widget, key in ((self.filter_all, "all"), (self.filter_days, "days"),
                            (self.filter_range, "range"),
                            (self.filter_manual, "manual")):
            widget.setVisible(mode == key)
        if mode == "range":
            self._refresh_range_end()
        self._schedule_counts()

    @staticmethod
    def _make_range_edit(value):
        return _tag_export_input(_RangeDateTimeEdit(value))

    def _on_range_end_changed(self, _value=None):
        if self._range_follow:
            self._range_follow = False

    def _refresh_range_end(self):
        if not self._range_follow:
            return
        now = _system_now()
        previous = self.dt_end.dateTime()
        if previous == now:
            return
        self.dt_end.blockSignals(True)
        self.dt_end.setDateTime(now)
        self.dt_end.blockSignals(False)
        if (self.cmb_filter.currentData() == "range"
                and self.isVisible()
                and previous.toString("yyyy-MM-dd HH:mm")
                != now.toString("yyyy-MM-dd HH:mm")):
            self._schedule_counts()

    def _set_range_start(self, value):
        self.dt_start.blockSignals(True)
        self.dt_start.setDateTime(value)
        self.dt_start.blockSignals(False)
        self._schedule_counts()

    def _set_range_end(self, value, follow=None):
        self.dt_end.blockSignals(True)
        self.dt_end.setDateTime(value)
        self.dt_end.blockSignals(False)
        if follow is not None:
            self._range_follow = bool(follow)

    def _on_range_start_now(self):
        self._set_range_start(_system_now())

    def _on_range_end_now(self):
        self._set_range_end(_system_now(), follow=True)
        self._schedule_counts()

    def _current_root(self):
        return self.cmb_root.currentData() or self.cmb_root.currentText().strip()

    def _current_sdk_root(self):
        root = self._current_root()
        return root if root and os.path.isdir(root) else ""

    def _collect_keys(self):
        keys = []
        if self.chk_app.isChecked():
            keys.append("app")
        if self.chk_sdk.isChecked():
            keys.append("sdk")
        if self.chk_firmware.isChecked():
            keys.append("firmware")
        if self.chk_mobile.isChecked():
            keys.append("mobile")
        return keys

    def _current_filters(self):
        mode = self.cmb_filter.currentData()
        if mode == "days":
            return {"max_age_days": int(self.sp_days.value())}
        if mode == "range":
            return {
                "start": float(self.dt_start.dateTime().toSecsSinceEpoch()),
                "end": float(self.dt_end.dateTime().toSecsSinceEpoch()),
            }
        if mode == "manual":
            return {"manual": self._manual_selection or {}}
        return {}

    def _mobile_serials(self):
        data = self.cmb_mobile.currentData()
        return [str(data)] if data else []

    def _replace_mobile_serial(self, old_serial, new_serial):
        """自动改连无线调试后，把下拉框里的旧序列号同步成新端点。"""
        for index in range(self.cmb_mobile.count()):
            if str(self.cmb_mobile.itemData(index)) == old_serial:
                self.cmb_mobile.setItemData(index, new_serial)
                self.cmb_mobile.setItemText(index, new_serial)
                return

    def _validate_mobile_serials(self, serials):
        """导出前确认下拉框里的手机仍在线，返回可用的序列号列表。

        断开时先尝试自动连接同一台手机的无线调试（已配对才成功）；仍不可用
        才中止并重新扫描。返回 None 表示导出应取消。
        """
        adb = mobile_adb.find_adb()
        if not adb:
            QMessageBox.warning(
                self, "未找到 adb",
                "未找到 adb，无法读取手机日志。\n"
                "请安装 Android platform-tools 并加入 PATH 后重试。")
            return None
        states = mobile_adb.device_state_map(adb, timeout=8)
        resolved = []
        missing = []
        for serial in serials:
            if states.get(serial) == "device":
                resolved.append(serial)
                continue
            replacement = mobile_adb.ensure_wireless_serial(
                adb, serial, note=self._append)
            if replacement:
                resolved.append(replacement)
                if replacement != serial:
                    self._replace_mobile_serial(serial, replacement)
            else:
                missing.append(serial)
        if not missing:
            return resolved
        hint = "\n\n".join(
            mobile_adb.device_problem_hint(serial, states) for serial in missing)
        QMessageBox.warning(
            self, "手机连接已变化",
            f"{hint}\n\n已重新扫描手机列表，请选择当前在线的手机后再导出。")
        self._scan_mobile()
        return None

    def _scan_mobile(self):
        if self._mobile_scan is not None and self._mobile_scan.isRunning():
            return
        self._append("扫描已授权的 adb 手机…")
        self._mobile_scan = MobileScanWorker(self)
        self._mobile_scan.result.connect(self._on_mobile_devices)
        self._mobile_scan.failed.connect(lambda msg: self._append(f"手机扫描失败：{msg}"))
        self._mobile_scan.note.connect(self._append)
        self._mobile_scan.start()

    def _on_mobile_devices(self, devices):
        self.cmb_mobile.clear()
        for device in devices or []:
            label = " · ".join(part for part in (
                device.get("model"), device.get("serial")) if part)
            self.cmb_mobile.addItem(label or device.get("serial", ""), device.get("serial"))
        if devices:
            self._append(f"发现 {len(devices)} 台已授权手机")
        else:
            self._append("未发现已授权的 adb 手机；请 USB 连接手机并允许 USB 调试"
                         "（或保持无线调试连接）后重试")

    def _scan_firmware(self):
        if self._firmware_scan is not None and self._firmware_scan.isRunning():
            return
        self.btn_fw_devices.setEnabled(False)
        self.btn_fw_devices.setText("扫描中…")
        self._append("正在枚举 Orbbec SDK 设备…")
        self._firmware_scan = FirmwareScanWorker(self._current_sdk_root(), self)
        self._firmware_scan.result.connect(self._on_firmware_devices)
        self._firmware_scan.failed.connect(self._on_firmware_scan_failed)
        self._firmware_scan.finished.connect(self._on_firmware_scan_finished)
        self._firmware_scan.start()

    def _on_firmware_devices(self, devices):
        if not devices:
            QMessageBox.information(self, "没有设备", "当前没有枚举到任何设备。")
            return
        dialog = FirmwareDeviceDialog(devices, self._firmware_serials, self)
        if dialog.exec() == QDialog.Accepted:
            self._firmware_serials = dialog.selected_serials()
            self.lbl_fw_mode.setText(
                "手动：" + "、".join(self._firmware_serials)
                if self._firmware_serials else "自动（历史优先）")
            self._append(f"固件设备：{self.lbl_fw_mode.text()}")

    def _on_firmware_scan_failed(self, message):
        self._append(f"固件设备枚举失败：{message}")
        QMessageBox.warning(self, "枚举失败", message)

    def _on_firmware_scan_finished(self):
        self.btn_fw_devices.setEnabled(
            self.chk_firmware.isChecked() or self.chk_mobile.isChecked())
        self.btn_fw_devices.setText("选择设备…")

    def _pick_manual(self):
        root = self._current_root()
        if not root or not os.path.isdir(root):
            QMessageBox.warning(self, "提示", "请先选择有效的 EGOViewer 根目录")
            return
        keys = [key for key in self._collect_keys() if key in ("app", "sdk", "firmware")]
        if not keys:
            QMessageBox.warning(self, "提示", "请先勾选要导出的日志类型")
            return
        self.btn_manual.setEnabled(False)
        self._append("正在扫描日志文件…")
        self._discover = DiscoverWorker(root, keys, self)
        self._discover.result.connect(self._on_discovered)
        self._discover.failed.connect(lambda msg: self._append(f"日志扫描失败：{msg}"))
        self._discover.finished.connect(lambda: self.btn_manual.setEnabled(True))
        self._discover.start()

    def _on_discovered(self, discovered):
        dialog = ManualLogDialog(discovered, self)
        if dialog.exec() == QDialog.Accepted:
            self._manual_selection = dialog.selected()
            count = sum(len(items) for items in self._manual_selection.values())
            self.lbl_manual.setText(f"已选 {count} 个文件" if count else "未选择")
            self._schedule_counts()

    # ------------------------------------------------------------- incremental
    def _update_incremental_label(self):
        root = self._current_root()
        if not root:
            self.lbl_incr.setText("增量起点：—")
            return
        try:
            mark = export_state.effective_watermark(root, ["app", "sdk"])
        except Exception:  # noqa: BLE001
            mark = None
        self.lbl_incr.setText(
            f"增量起点：{export_state.format_stamp(mark)}" if mark
            else "增量起点：无记录（本次全量）")

    def _clear_incremental(self):
        root = self._current_root()
        if not root:
            return
        try:
            removed = export_state.clear_root(root)
        except OSError as exc:
            self._append(f"清除增量记录失败：{exc}")
            return
        self._append("已清除增量记录" if removed else "当前目录没有增量记录")
        self._update_incremental_label()
        self._schedule_counts()

    # ------------------------------------------------------------- counts
    def _schedule_counts(self, *_args):
        if self._count_timer is not None:
            self._count_timer.start()

    @staticmethod
    def _set_count_label(label, text, active=False):
        label.setText(text or "")
        label.setStyleSheet(
            "color:#2563eb;" if active else "color:#7a8094;")

    def _update_firmware_count(self):
        if not self.chk_firmware.isChecked():
            self._set_count_label(self.lbl_count_firmware, "")
            return
        filters = self._current_filters()
        start = filters.get("start")
        if (self.cmb_filter.currentData() == "range"
                and start is not None and time.time() < float(start)):
            self._set_count_label(self.lbl_count_firmware, "[时间段不命中]")
            return
        self._set_count_label(self.lbl_count_firmware, "[实时拉取]", True)

    def _refresh_counts(self):
        """按当前筛选统计 app/SDK 实际会收集的文件数（EGOCourier 同款反馈）。"""
        if self._busy():
            return
        self._update_firmware_count()
        root = self._current_root()
        if not root or not os.path.isdir(root):
            self._set_count_label(self.lbl_count_app, "")
            self._set_count_label(self.lbl_count_sdk, "")
            return
        if (self.cmb_filter.currentData() == "manual"
                and not self._manual_selection):
            self._set_count_label(self.lbl_count_app, "[未选择]")
            self._set_count_label(self.lbl_count_sdk, "[未选择]")
            return
        if self._count_worker is not None and self._count_worker.isRunning():
            self._count_pending = True
            return
        incremental_keys = [key for key in self._collect_keys()
                            if key in ("app", "sdk")]
        worker = CountWorker(
            root, self._current_filters(), incremental_keys,
            self.chk_incremental.isChecked(), self)
        worker.result.connect(self._on_counts)
        worker.failed.connect(self._on_counts_failed)
        worker.finished.connect(lambda w=worker: self._on_counts_finished(w))
        self._count_worker = worker
        worker.start()

    def _on_counts(self, counts):
        counts = counts or {}
        if self.chk_mobile.isChecked():
            self._set_count_label(self.lbl_count_app, "[手机 Android]", True)
        else:
            number = int(counts.get("app") or 0)
            self._set_count_label(
                self.lbl_count_app,
                f"[{number} 个]" if number else "[未找到]", bool(number))
        number = int(counts.get("sdk") or 0)
        self._set_count_label(
            self.lbl_count_sdk,
            f"[{number} 个]" if number else "[未找到]", bool(number))

    def _on_counts_failed(self, message):
        self._append(f"日志计数失败：{message}")
        self._set_count_label(self.lbl_count_app, "[统计失败]")
        self._set_count_label(self.lbl_count_sdk, "[统计失败]")

    def _on_counts_finished(self, worker):
        if self._count_worker is worker:
            self._count_worker = None
        worker.deleteLater()
        if self._count_pending:
            self._count_pending = False
            self._count_timer.start()

    # ------------------------------------------------------------- BLE
    def _scan_ble_if_empty(self):
        if self.cmb_ble.count() == 0:
            self._scan_ble()

    def _scan_ble(self):
        if self._ble_scan is not None and self._ble_scan.isRunning():
            return
        self.btn_ble_scan.setEnabled(False)
        self.lbl_ble.setText("正在扫描蓝牙设备…")
        self._ble_scan = BleScanWorker(self)
        self._ble_scan.result.connect(self._on_ble_devices)
        self._ble_scan.failed.connect(lambda msg: self.lbl_ble.setText(msg))
        self._ble_scan.note.connect(self.lbl_ble.setText)
        self._ble_scan.finished.connect(lambda: self.btn_ble_scan.setEnabled(True))
        self._ble_scan.start()

    def _on_ble_devices(self, devices):
        self.cmb_ble.clear()
        for device in devices or []:
            name = device.get("name") or "(未命名)"
            address = device.get("address", "")
            low = name.lower()
            role = "  · 从设备" if low.startswith(_SLAVE_BLE_PREFIXES) else ""
            self.cmb_ble.addItem(f"{name}{role}  {address}", address)
            self.cmb_ble.setItemData(
                self.cmb_ble.count() - 1,
                f"{name}\n{address}\nRSSI {device.get('rssi', '?')} dBm",
                Qt.ToolTipRole)
        if devices:
            self.lbl_ble.setText(
                f"发现 {len(devices)} 台 BLE 设备；请选择主设备（EGO-4B_… 等）后下发配网")
        else:
            self.lbl_ble.setText(
                "未发现 EGO BLE 设备：请确认设备已上电、电脑蓝牙已开启，再点「扫描设备」")

    def _scan_wifi_if_empty(self):
        if self.cmb_ssid.count() == 0:
            self._scan_wifi()

    def _scan_wifi(self):
        if self._wifi_scan is not None and self._wifi_scan.isRunning():
            return
        self.btn_wifi_scan.setEnabled(False)
        self._wifi_scan = WifiScanWorker(self)
        self._wifi_scan.result.connect(self._on_wifi)
        self._wifi_scan.failed.connect(lambda msg: self.lbl_ble.setText(msg))
        self._wifi_scan.finished.connect(lambda: self.btn_wifi_scan.setEnabled(True))
        self._wifi_scan.start()

    def _on_wifi(self, data):
        data = data or {}
        networks = data.get("networks", [])
        self.cmb_ssid.clear()
        connected = ""
        for network in networks:
            ssid = (network.get("ssid") or "").strip()
            if not ssid:
                continue
            is_current = bool(network.get("connected"))
            label = f"{ssid}  [电脑已连接]" if is_current else ssid
            self.cmb_ssid.addItem(label, ssid)
            if is_current:
                connected = ssid
                self.cmb_ssid.setCurrentIndex(self.cmb_ssid.count() - 1)
        if connected:
            self.lbl_ble.setText(
                f"发现 {len(networks)} 个 Wi-Fi，已选中电脑当前连接：{connected}")
        else:
            self.lbl_ble.setText(
                f"发现 {len(networks)} 个 Wi-Fi；请选择或输入要配网的网络名称")

    def _current_ssid(self):
        """取 Wi-Fi 名称：选中列表项时用原始 SSID，手动输入时用输入文本。"""
        text = self.cmb_ssid.currentText().strip()
        index = self.cmb_ssid.currentIndex()
        if index >= 0 and self.cmb_ssid.itemText(index).strip() == text:
            data = self.cmb_ssid.itemData(index)
            if data:
                return str(data).strip()
        return text

    def _provision(self):
        address = self.cmb_ble.currentData()
        ssid = self._current_ssid()
        password = self.ed_password.text()
        if not address:
            QMessageBox.warning(self, "提示", "请先扫描并选择 BLE 设备")
            return
        if not ssid:
            try:
                current = str((wifi.status() or {}).get("ssid") or "").strip()
            except Exception:  # noqa: BLE001
                current = ""
            if current:
                ssid = current
                index = self.cmb_ssid.findData(current)
                if index < 0:
                    self.cmb_ssid.addItem(f"{current}  [电脑已连接]", current)
                    index = self.cmb_ssid.count() - 1
                self.cmb_ssid.setCurrentIndex(index)
                self._append(f"未选择 Wi-Fi，自动使用电脑当前连接：{current}")
            else:
                QMessageBox.warning(self, "提示", "请选择或输入 Wi-Fi 名称")
                return
        # 配网按钮被禁用时，Qt 会把焦点沿 Tab 链交给上方的「日志来源」地址框，
        # 页面会自己滚回顶部；先把焦点留在配网区，避免每次配网都跳走。
        self.cmb_ble.setFocus(Qt.OtherFocusReason)
        self.btn_provision.setEnabled(False)
        self.lbl_ble.setText("正在配网…")
        self._ble_worker = BleProvisionWorker(address, ssid, password, self)
        self._ble_worker.status.connect(self.lbl_ble.setText)
        self._ble_worker.done.connect(self._on_provision_done)
        self._ble_worker.failed.connect(self._on_provision_failed)
        self._ble_worker.finished.connect(lambda: self.btn_provision.setEnabled(True))
        self._ble_worker.start()

    def _on_provision_done(self, ip):
        self._device_ip = str(ip or "").strip()
        self.lbl_ble.setText(
            f"配网完成，设备 IP：{self._device_ip}"
            "（导出固件日志时优先拉取该设备）")
        self._append(f"BLE 配网完成：{self._device_ip}")

    def _on_provision_failed(self, message):
        self.lbl_ble.setText(f"配网失败：{message}")
        self._append(f"BLE 配网失败：{message}")

    # ------------------------------------------------------------- export
    def _reset_progress(self):
        self.progress.setValue(0)
        self.lbl_phase.setText("准备中…")
        self.lbl_detail.clear()

    def _set_running(self, running):
        self.btn_export.setEnabled(not running)
        self.btn_pack.setEnabled(not running)
        self.btn_cancel.setEnabled(running)

    def _build_request(self, zip_first=False):
        root = self._current_root()
        keys = self._collect_keys()
        if not keys:
            QMessageBox.warning(self, "提示", "请至少勾选一种日志")
            return None
        needs_root = any(key != "mobile" for key in keys)
        if needs_root and (not root or not os.path.isdir(root)):
            QMessageBox.warning(self, "提示", "请先选择有效的 EGOViewer 安装根目录")
            return None
        mobile_serials = self._mobile_serials() if self.chk_mobile.isChecked() else []
        if self.chk_mobile.isChecked():
            if not mobile_serials:
                QMessageBox.warning(
                    self, "提示",
                    "已勾选「手机日志」但没有可用手机。\n"
                    "请 USB 连接手机并允许 USB 调试（或保持无线调试连接），"
                    "再点「扫描手机」。")
                return None
            resolved = self._validate_mobile_serials(mobile_serials)
            if resolved is None:
                return None
            mobile_serials = resolved
        filters = self._current_filters()
        if self.cmb_filter.currentData() == "manual" and not self._manual_selection:
            QMessageBox.warning(self, "提示", "请先点击「选择日志文件…」勾选文件")
            return None
        local_keys = [key for key in keys if key != "mobile"]
        if self.chk_mobile.isChecked() and "app" in local_keys:
            local_keys.remove("app")
        filters, inc_ctx = exporter.apply_incremental(
            filters, local_keys, root, self.chk_incremental.isChecked(),
            status=self._append)
        self._incremental_ctx = inc_ctx
        out_dir = self.ed_out.text().strip() or str(config.EXPORT_DIR)
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "提示", f"输出目录不可写：{exc}")
            return None
        if "firmware" in keys:
            warning = exporter.precheck_firmware(self._current_sdk_root(),
                                                 self._device_ip)
            if warning and "OrbbecSDK.dll" in warning:
                QMessageBox.warning(self, "未找到 Orbbec SDK", warning)
                return None
        return exporter.ExportRequest(
            root=root or "", out_dir=out_dir, keys=keys,
            stage_kwargs=filters,
            device_host=self._device_ip,
            sdk_root=self._current_sdk_root(),
            sdk_port=config.ORBBEC_SDK_PORT,
            mobile_serials=mobile_serials,
            firmware_serials=list(self._firmware_serials),
            zip_first=bool(zip_first),
            incremental_since=(inc_ctx or {}).get("since"),
        )

    def _start_export(self):
        if self._busy():
            QMessageBox.information(self, "提示", "已有导出任务进行中")
            return
        request = self._build_request(zip_first=self.chk_zip.isChecked())
        if request is None:
            return
        self._reset_progress()
        self._set_running(True)
        self.txt_log.clear()
        self._append(f"开始一键导出：{request.root or '(仅手机)'} → {request.out_dir}"
                     f"（勾选 {'/'.join(request.keys)}）")
        self._export_worker = ExportWorker(request, self)
        self._export_worker.progress.connect(self.progress.setValue)
        self._export_worker.status.connect(self._append)
        self._export_worker.done.connect(self._on_export_done)
        self._export_worker.cancelled.connect(self._on_cancelled)
        self._export_worker.failed.connect(
            lambda msg: self._on_failed(msg, "export"))
        self._export_worker.finished.connect(self._on_worker_finished)
        self._export_worker.start()

    def _start_pack(self):
        if self._busy():
            QMessageBox.information(self, "提示", "已有导出任务进行中")
            return
        request = self._build_request(zip_first=True)
        if request is None:
            return
        if "mobile" in request.keys:
            request.keys = [key for key in request.keys if key != "mobile"]
            if not request.keys:
                QMessageBox.warning(
                    self, "提示", "打包导出暂不包含手机日志，请再勾选 app/SDK/固件日志")
                return
            self._append("打包导出不包含手机日志；手机请使用「开始一键导出」")
        if not request.root or not os.path.isdir(request.root):
            QMessageBox.warning(self, "提示", "打包导出需要有效的 EGOViewer 根目录")
            return
        self._reset_progress()
        self._set_running(True)
        self.txt_log.clear()
        self._append(f"开始打包导出：{request.root} → {request.out_dir}")
        self._pack_worker = PackWorker(request, self)
        self._pack_worker.progress.connect(self.progress.setValue)
        self._pack_worker.status.connect(self._append)
        self._pack_worker.done.connect(self._on_pack_done)
        self._pack_worker.cancelled.connect(self._on_cancelled)
        self._pack_worker.failed.connect(
            lambda msg: self._on_failed(msg, "pack"))
        self._pack_worker.finished.connect(self._on_worker_finished)
        self._pack_worker.start()

    def _busy(self):
        return ((self._export_worker is not None and self._export_worker.isRunning())
                or (self._pack_worker is not None and self._pack_worker.isRunning()))

    def _cancel(self):
        for worker in (self._export_worker, self._pack_worker):
            if worker is not None and worker.isRunning():
                worker.cancel()
                self._append("正在取消导出…")
                return
        self._append("当前没有运行中的导出任务")

    def _on_export_done(self, outcome):
        self.progress.setValue(100)
        self.lbl_phase.setText("导出完成")
        target = outcome.zip_path or outcome.export_dir
        self.lbl_path.setText(target)
        details = f"电脑端 {outcome.collected_files} 个日志文件"
        if outcome.mobile_summary.get("phones"):
            details += "，含手机日志"
        details += f"，大小 {_human_size(outcome.size_bytes)}"
        if outcome.zip_path:
            if os.path.isdir(outcome.export_dir):
                details += f"\n（导出目录未清理：{outcome.export_dir}）"
            else:
                details += "\n（已按「先压缩再导出 zip」只保留压缩包）"
        if outcome.missing:
            details += f"\n缺失：{'；'.join(outcome.missing)}"
        self.lbl_detail.setText(details)
        self.btn_open_export.setEnabled(bool(target))
        self._export_target = target
        exporter.commit_incremental(self._incremental_ctx, target, status=self._append)
        self._incremental_ctx = None
        self._update_incremental_label()
        self._append(f"导出完成：{target}")
        self._schedule_counts()
        self.exported.emit(target)
        title = "导出完成（文件缺失）" if outcome.missing else "导出完成"
        self._ask_open_folder(
            target, title,
            f"日志已导出：\n{target}\n\n{details}\n\n是否打开所在文件夹？",
            missing=bool(outcome.missing))

    def _on_pack_done(self, zip_path):
        self.progress.setValue(100)
        self.lbl_phase.setText("打包完成")
        self.lbl_path.setText(zip_path)
        self.btn_open_export.setEnabled(True)
        self._export_target = zip_path
        exporter.commit_incremental(self._incremental_ctx, zip_path, status=self._append)
        self._incremental_ctx = None
        self._update_incremental_label()
        self._append(f"打包完成：{zip_path}")
        self._schedule_counts()
        self.exported.emit(zip_path)
        self._ask_open_folder(
            zip_path, "打包完成",
            f"已生成日志包：\n{zip_path}\n\n是否打开所在文件夹？")

    def _on_cancelled(self):
        self.lbl_phase.setText("已取消")
        self._set_running(False)

    def _on_failed(self, message, action="export"):
        label = "打包失败" if action == "pack" else "导出失败"
        self.lbl_phase.setText(label)
        self._append(f"[错误] {label}：{message}")
        self._set_running(False)
        if ("内未找到任何日志" in message
                or "按当前筛选未找到任何日志" in message):
            ret = QMessageBox.question(
                self, "时间段内没有日志",
                f"{message}\n\n"
                "是否把时间段起点放宽到全部日志的最早时间后重试？",
                QMessageBox.Yes | QMessageBox.No)
            if ret == QMessageBox.Yes:
                self._retry_widen = action
                QTimer.singleShot(0, self._run_pending_widen_retry)
            return
        QMessageBox.critical(self, label, message)

    def _on_worker_finished(self):
        self._set_running(False)
        self._schedule_counts()
        self._run_pending_widen_retry()

    def _run_pending_widen_retry(self):
        action = self._retry_widen
        if not action:
            return
        if self._busy():
            QTimer.singleShot(100, self._run_pending_widen_retry)
            return
        self._retry_widen = ""
        self._widen_range_and_retry(action)

    def _widen_range_and_retry(self, action):
        """按 EGOCourier 的做法，把时间段起点放宽到全部日志的最早时间后重试。"""
        root = self._current_root()
        if not root or not os.path.isdir(root):
            return
        if self._widen_worker is not None and self._widen_worker.isRunning():
            return
        keys = [key for key in self._collect_keys() if key in ("app", "sdk")]
        if not keys:
            keys = ["app", "sdk"]
        self._append("正在查找全部日志的最早时间，准备放宽时间段…")
        self._widen_worker = DiscoverWorker(root, keys, self)
        self._widen_worker.result.connect(
            lambda discovered, act=action: self._apply_widened_range(discovered, act))
        self._widen_worker.failed.connect(
            lambda msg: self._append(f"查找日志最早时间失败：{msg}"))
        self._widen_worker.start()

    def _apply_widened_range(self, discovered, action):
        stamps = [entry.get("stamp")
                  for files in (discovered or {}).values()
                  for entry in files if entry.get("stamp") is not None]
        if not stamps:
            self.cmb_filter.setCurrentIndex(self.cmb_filter.findData("all"))
            self._append("没有可统计的本机日志时间，已切换为「全部日志」后重试")
            if action == "pack":
                self._start_pack()
            else:
                self._start_export()
            return
        start = float(min(stamps)) - 1.0
        self.cmb_filter.setCurrentIndex(self.cmb_filter.findData("range"))
        self._set_range_start(QDateTime.fromSecsSinceEpoch(int(start)))
        self._set_range_end(_system_now(), follow=True)
        self._schedule_counts()
        self._append(
            "已把时间段起点放宽到 "
            f"{datetime.fromtimestamp(start):%Y-%m-%d %H:%M:%S}，重新开始"
            + ("打包导出" if action == "pack" else "一键导出"))
        if action == "pack":
            self._start_pack()
        else:
            self._start_export()

    def _ask_open_folder(self, target, title, text, missing=False):
        box = QMessageBox.warning if missing else QMessageBox.question
        ret = box(self, title, text, QMessageBox.Yes | QMessageBox.No)
        if ret == QMessageBox.Yes:
            self._reveal_target(target)

    def _reveal_target(self, target):
        path = Path(str(target))
        if os.name == "nt" and path.exists():
            import subprocess
            subprocess.Popen(["explorer", "/select,", str(path)])
            return
        directory = path if path.is_dir() else path.parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _open_export_dir(self):
        target = getattr(self, "_export_target", "")
        if not target:
            return
        path = Path(target)
        directory = path if path.is_dir() else path.parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def shutdown(self, timeout_ms=10_000):
        self._count_timer.stop()
        if getattr(self, "_range_follow_timer", None) is not None:
            self._range_follow_timer.stop()
        for worker in (self._export_worker, self._pack_worker):
            if worker is not None and worker.isRunning():
                worker.cancel()
                worker.wait(timeout_ms)
        for name in ("_root_scan", "_mobile_scan", "_firmware_scan",
                     "_ble_scan", "_ble_worker", "_wifi_scan", "_discover",
                     "_count_worker", "_widen_worker"):
            worker = getattr(self, name, None)
            if worker is not None and worker.isRunning():
                worker.wait(timeout_ms)

    def _append_placeholder(self):
        pass


__all__ = ["ExportView", "FirmwareDeviceDialog", "ManualLogDialog"]
