"""会话记录页：分析历史的筛选、回看、重跑与删除。"""
from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Qt, Signal, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QHeaderView,
    QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QStackedWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ego_checker import history
from .theme import divider, heading, panel

COLUMNS = [
    ("time", "时间"),
    ("status", "结论"),
    ("parts", "Part 数"),
    ("abnormal", "异常"),
    ("devices", "设备"),
    ("root", "输入根目录"),
    ("report", "报告"),
    ("note", "备注"),
]
STATUS_TEXT = {"finished": "完成", "partial": "部分报告", "failed": "失败"}
STATUS_ORDER = ["finished", "partial", "failed"]
STATUS_COLOR = {
    "finished": "#166548",
    "partial": "#98521a",
    "failed": "#b42318",
}


def _fmt_time(text):
    text = str(text or "")
    if not text:
        return "-"
    try:
        from datetime import datetime
        return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return text


def _basename(path):
    text = str(path or "").strip()
    return Path(text).name if text else "-"


class HistoryView(QWidget):
    """会话记录页。"""

    open_analysis_requested = Signal(str)
    status_message = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows = []
        self._current = None
        self._build_ui()
        self.reload()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_list())
        self.stack.addWidget(self._build_detail())
        root.addWidget(self.stack, 1)

    def _build_list(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        bar = panel()
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(14, 10, 14, 10)
        bar_layout.setSpacing(8)
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("搜索设备 / 数据目录 / 备注")
        self.ed_search.setClearButtonEnabled(True)
        self.ed_search.textChanged.connect(self._apply_filters)
        bar_layout.addWidget(self.ed_search, 1)
        self.cmb_status = QComboBox()
        self.cmb_status.addItem("全部结论", "")
        for key in STATUS_ORDER:
            self.cmb_status.addItem(STATUS_TEXT[key], key)
        self.cmb_status.currentIndexChanged.connect(self._apply_filters)
        bar_layout.addWidget(self.cmb_status)
        self.cmb_device = QComboBox()
        self.cmb_device.addItem("全部设备", "")
        self.cmb_device.currentIndexChanged.connect(self._apply_filters)
        bar_layout.addWidget(self.cmb_device)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self.reload)
        bar_layout.addWidget(self.btn_refresh)
        layout.addWidget(bar)

        table_panel = panel()
        table_layout = QVBoxLayout(table_panel)
        table_layout.setContentsMargins(0, 8, 0, 8)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setObjectName("resultTable")
        self.table.setHorizontalHeaderLabels([column[1] for column in COLUMNS])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.doubleClicked.connect(lambda _index: self._open_selected())
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.Stretch)
        table_layout.addWidget(self.table, 1)
        self.lbl_empty = QLabel(
            "暂无会话记录。在分析页完成一次分析后，这里会自动出现一条记录。")
        self.lbl_empty.setObjectName("fieldHint")
        self.lbl_empty.setAlignment(Qt.AlignCenter)
        table_layout.addWidget(self.lbl_empty)
        layout.addWidget(table_panel, 1)
        return page

    def _build_detail(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        back = QHBoxLayout()
        btn_back = QPushButton("← 返回列表")
        btn_back.setObjectName("textAction")
        btn_back.clicked.connect(lambda: self.stack.setCurrentIndex(0))
        back.addWidget(btn_back)
        back.addStretch(1)
        layout.addLayout(back)

        summary_panel = panel()
        summary_layout = QVBoxLayout(summary_panel)
        summary_layout.setContentsMargins(18, 12, 18, 14)
        summary_layout.setSpacing(6)
        self.lbl_detail_title = heading("", "sectionTitle")
        summary_layout.addWidget(self.lbl_detail_title)
        self.lbl_detail_meta = QLabel("")
        self.lbl_detail_meta.setObjectName("fieldHint")
        self.lbl_detail_meta.setWordWrap(True)
        summary_layout.addWidget(self.lbl_detail_meta)
        self.lbl_detail_summary = QLabel("")
        self.lbl_detail_summary.setWordWrap(True)
        summary_layout.addWidget(self.lbl_detail_summary)
        actions = QHBoxLayout()
        self.btn_open_report = QPushButton("打开报告")
        self.btn_open_report.clicked.connect(self._open_report)
        self.btn_open_dir = QPushButton("打开输出目录")
        self.btn_open_dir.clicked.connect(self._open_out_dir)
        self.btn_rerun = QPushButton("按此目录重新分析")
        self.btn_rerun.clicked.connect(self._rerun)
        self.ed_note = QPushButton("编辑备注")
        self.ed_note.clicked.connect(self._edit_note)
        self.btn_delete = QPushButton("删除记录")
        self.btn_delete.clicked.connect(self._delete)
        for button in (self.btn_open_report, self.btn_open_dir, self.btn_rerun,
                       self.ed_note, self.btn_delete):
            actions.addWidget(button)
        actions.addStretch(1)
        summary_layout.addLayout(actions)
        layout.addWidget(summary_panel)

        parts_panel = panel()
        parts_layout = QVBoxLayout(parts_panel)
        parts_layout.setContentsMargins(0, 8, 0, 8)
        parts_layout.addWidget(heading("Part 明细"), 0, Qt.AlignLeft)
        self.table_parts = QTableWidget(0, 7)
        self.table_parts.setObjectName("resultTable")
        self.table_parts.setHorizontalHeaderLabels(
            ["Part", "数据文件夹", "结论", "相机", "设备", "FPS", "时长(s)"])
        self.table_parts.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table_parts.verticalHeader().setVisible(False)
        self.table_parts.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        parts_layout.addWidget(self.table_parts, 1)
        layout.addWidget(parts_panel, 1)
        return page

    # ------------------------------------------------------------- data
    def reload(self):
        try:
            self._rows = history.load_sessions()
            missing = history.prune_missing(self._rows)
        except Exception as exc:  # noqa: BLE001
            self._rows = []
            missing = 0
            self.status_message.emit(f"读取会话记录失败：{exc}")
        self._refresh_devices()
        self._apply_filters()
        if missing:
            self.status_message.emit(f"有 {missing} 条记录的报告文件已缺失")

    def _refresh_devices(self):
        devices = []
        for row in self._rows:
            for label in row.get("device_labels") or []:
                text = str(label or "").strip()
                if text and text not in devices:
                    devices.append(text)
        current = self.cmb_device.currentData()
        self.cmb_device.blockSignals(True)
        self.cmb_device.clear()
        self.cmb_device.addItem("全部设备", "")
        for device in devices:
            self.cmb_device.addItem(device, device)
        if current:
            index = self.cmb_device.findData(current)
            if index >= 0:
                self.cmb_device.setCurrentIndex(index)
        self.cmb_device.blockSignals(False)

    def _filtered_rows(self):
        text = self.ed_search.text().strip().lower()
        status = self.cmb_status.currentData() or ""
        device = self.cmb_device.currentData() or ""
        result = []
        for row in self._rows:
            if status and row.get("status") != status:
                continue
            labels = [str(label) for label in row.get("device_labels") or []]
            if device and device not in labels:
                continue
            haystack = " ".join([
                str(row.get("root") or ""), str(row.get("note") or ""),
                str(row.get("out_root") or ""), " ".join(labels),
            ]).lower()
            if text and text not in haystack:
                continue
            result.append(row)
        return result

    def _apply_filters(self, _index=None):
        rows = self._filtered_rows()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            summary = row.get("summary") or {}
            cells = [
                _fmt_time(row.get("created_at")),
                STATUS_TEXT.get(str(row.get("status")), str(row.get("status") or "-")),
                str(summary.get("total", len(row.get("parts") or []))),
                str(summary.get("abnormal", "-")),
                "、".join(row.get("device_labels") or []) or "-",
                str(row.get("root") or "-"),
                _basename(row.get("html_path")),
                str(row.get("note") or ""),
            ]
            for column, value in enumerate(cells):
                item = QTableWidgetItem(value)
                if column == 1:
                    item.setForeground(QColor(
                        STATUS_COLOR.get(str(row.get("status")), "#535f77")))
                if row.get("_html_missing") and column == 6:
                    item.setText("报告缺失")
                    item.setForeground(QColor("#b42318"))
                if row.get("_root_missing") and column == 5:
                    item.setForeground(QColor("#b42318"))
                self.table.setItem(index, column, item)
        self.lbl_empty.setVisible(not rows)

    def _selected_row(self):
        index = self.table.currentRow()
        rows = self._filtered_rows()
        if 0 <= index < len(rows):
            return rows[index]
        return None

    def _open_selected(self):
        row = self._selected_row()
        if row is None:
            return
        self._current = row
        summary = row.get("summary") or {}
        self.lbl_detail_title.setText(
            f"{_fmt_time(row.get('created_at'))}  "
            f"{STATUS_TEXT.get(str(row.get('status')), '-')}")
        parts = row.get("parts") or []
        data_dirs = []
        for part in parts:
            candidates = part.get("data_dirs") or []
            if not candidates and part.get("data_path"):
                candidates = [part.get("data_path")]
            for path in candidates:
                text = str(path or "").strip()
                if text and text not in data_dirs:
                    data_dirs.append(text)
        meta = [f"输入根目录：{row.get('root') or '-'}"]
        if data_dirs:
            shown = "；".join(data_dirs[:3])
            if len(data_dirs) > 3:
                shown += f"；等 {len(data_dirs)} 个目录"
            meta.append(f"实际数据目录：{shown}")
        meta.append(f"设备：{'、'.join(row.get('device_labels') or []) or '-'}")
        meta.append(f"输出目录：{row.get('out_root') or '-'}")
        if row.get("duration_s") is not None:
            meta.append(f"耗时：{row.get('duration_s')} 秒")
        self.lbl_detail_meta.setText("\n".join(meta))
        self.lbl_detail_summary.setText(
            f"Part 总数 {summary.get('total', '-')} ｜ 正常 {summary.get('normal', '-')} ｜ "
            f"异常 {summary.get('abnormal', '-')} ｜ 执行异常 {summary.get('errors', '-')} ｜ "
            f"未验证 {summary.get('unverified', '-')} ｜ "
            f"合格时长 {summary.get('pass_s', '-')}s ｜ 不合格时长 {summary.get('fail_s', '-')}s")
        self.table_parts.setRowCount(len(parts))
        for index, part in enumerate(parts):
            values = [
                str(part.get("name") or ""),
                str(part.get("data_folder") or ""),
                str(part.get("status") or ""),
                str(part.get("cameras") or ""),
                "、".join(part.get("devices") or []) or "-",
                str(part.get("fps") or ""),
                str(part.get("duration_s") or ""),
            ]
            for column, value in enumerate(values):
                self.table_parts.setItem(index, column, QTableWidgetItem(value))
        self.btn_open_report.setEnabled(bool(row.get("html_paths") or row.get("html_path")))
        self.stack.setCurrentIndex(1)

    def _open_report(self):
        row = self._current or {}
        paths = [path for path in (row.get("html_paths") or [row.get("html_path")])
                 if path]
        if not paths:
            return
        target = Path(paths[0])
        if len(paths) > 1:
            target = target.parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _open_out_dir(self):
        row = self._current or {}
        path = str(row.get("out_root") or row.get("root") or "")
        if path and os.path.isdir(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _rerun(self):
        row = self._current or {}
        root = str(row.get("root") or "")
        if root:
            self.open_analysis_requested.emit(root)

    def _edit_note(self):
        row = self._current or {}
        if not row:
            return
        text, ok = QInputDialog.getText(
            self, "编辑备注", "备注：", text=str(row.get("note") or ""))
        if not ok:
            return
        try:
            history.update_session(row.get("id"), note=text)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self.reload()

    def _delete(self):
        row = self._current or {}
        if not row:
            return
        answer = QMessageBox.question(
            self, "删除记录",
            "删除这条会话记录？\n\n是：同时删除报告文件\n否：只删除记录，保留报告\n取消：不删除",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
        if answer == QMessageBox.Cancel:
            return
        try:
            history.delete_session(row.get("id"),
                                   delete_files=answer == QMessageBox.Yes)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "删除失败", str(exc))
            return
        self.stack.setCurrentIndex(0)
        self.reload()


__all__ = ["HistoryView"]
