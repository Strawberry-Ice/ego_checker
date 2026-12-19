"""定时分析设置对话框（EGO 工作台风格）。"""
from __future__ import annotations

import os
from datetime import datetime

from PySide6.QtCore import QDate, QTime, Qt
from PySide6.QtWidgets import (
    QCheckBox, QDateEdit, QDialog, QDialogButtonBox, QFileDialog,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMessageBox,
    QPushButton, QSpinBox, QTimeEdit, QVBoxLayout,
)

from ego_checker.analysis_schedule import (
    MODE_SCHEDULED, REPEAT_DAILY, REPEAT_ONCE, ScheduleSettings,
    schedule_field_defaults,
)
from ego_checker.runtime.user_data import data_directory
from .theme import WORKBENCH_STYLE, WorkbenchComboBox, divider, heading, panel


_DIALOG_STYLE = WORKBENCH_STYLE + """
QTimeEdit, QDateEdit {
    background: #fbfcff; border: 1px solid #dce1ec; border-radius: 6px;
    padding: 4px 6px; min-height: 21px;
}
QTimeEdit:hover, QDateEdit:hover { border-color: #c7c0fa; }
QTimeEdit:focus, QDateEdit:focus { border-color: #695aec; }
QListWidget {
    background: #fbfcff; border: 1px solid #e1e5ef; border-radius: 8px;
    padding: 4px; outline: 0;
}
QListWidget::item { padding: 5px 7px; border-radius: 5px; }
QListWidget::item:selected { background: #ede9ff; color: #171c34; }
"""


class ScheduleDialog(QDialog):
    """编辑定时规则并返回给主窗口保存。"""

    def __init__(self, settings: ScheduleSettings, *, from_disk=False, parent=None):
        super().__init__(parent)
        self.setWindowTitle("定时分析")
        self.setObjectName("workbench")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(_DIALOG_STYLE)
        self.resize(680, 660)
        self._run_now = False
        self._build_ui(settings, from_disk)

    def _build_ui(self, settings, from_disk):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(heading("定时分析", "sectionTitle"))
        hint = QLabel(
            "定时分析使用保存时的分析参数快照；需要本工具保持运行（可最小化）。")
        hint.setObjectName("fieldHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        # 分析目录与输出
        sources = panel()
        sources_layout = QVBoxLayout(sources)
        sources_layout.setContentsMargins(16, 13, 16, 14)
        sources_layout.setSpacing(9)
        sources_layout.addWidget(heading("分析目录", "groupTitle"))
        roots_row = QHBoxLayout()
        roots_row.setSpacing(8)
        self.lst_roots = QListWidget()
        self.lst_roots.setMinimumHeight(112)
        roots = list(settings.data_roots)
        if not roots and settings.data_root:
            roots = [settings.data_root]
        for path in roots:
            self.lst_roots.addItem(path)
        roots_row.addWidget(self.lst_roots, 1)
        roots_actions = QVBoxLayout()
        roots_actions.setSpacing(6)
        self.btn_add = QPushButton("添加…")
        self.btn_add.clicked.connect(self._add_root)
        roots_actions.addWidget(self.btn_add)
        self.btn_remove = QPushButton("移除")
        self.btn_remove.clicked.connect(self._remove_root)
        roots_actions.addWidget(self.btn_remove)
        roots_actions.addStretch(1)
        roots_row.addLayout(roots_actions)
        sources_layout.addLayout(roots_row)

        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        out_label = QLabel("输出根目录")
        out_label.setObjectName("fieldLabel")
        out_row.addWidget(out_label)
        self.ed_out = QLineEdit(
            settings.out_root or str(data_directory() / "reports"))
        out_row.addWidget(self.ed_out, 1)
        self.btn_out = QPushButton("浏览…")
        self.btn_out.clicked.connect(self._pick_out)
        out_row.addWidget(self.btn_out)
        sources_layout.addLayout(out_row)
        layout.addWidget(sources)

        # 触发规则与运行选项
        rules = panel()
        rules_layout = QVBoxLayout(rules)
        rules_layout.setContentsMargins(16, 13, 16, 14)
        rules_layout.setSpacing(10)
        rules_layout.addWidget(heading("触发规则", "groupTitle"))

        rule_grid = QGridLayout()
        rule_grid.setHorizontalSpacing(10)
        rule_grid.setVerticalSpacing(9)
        repeat_label = QLabel("重复方式")
        repeat_label.setObjectName("fieldLabel")
        rule_grid.addWidget(repeat_label, 0, 0)
        self.cmb_repeat = WorkbenchComboBox()
        self.cmb_repeat.addItem("每天", REPEAT_DAILY)
        self.cmb_repeat.addItem("仅一次", REPEAT_ONCE)
        index = self.cmb_repeat.findData(settings.repeat)
        self.cmb_repeat.setCurrentIndex(max(0, index))
        rule_grid.addWidget(self.cmb_repeat, 0, 1)

        time_label = QLabel("触发时间")
        time_label.setObjectName("fieldLabel")
        rule_grid.addWidget(time_label, 0, 2)
        time_row = QHBoxLayout()
        time_row.setSpacing(8)
        self.ed_time = QTimeEdit()
        self.ed_time.setMinimumWidth(110)
        time_text, date_text = schedule_field_defaults(
            settings, from_disk=from_disk)
        parsed_time = QTime.fromString(time_text, "HH:mm")
        self.ed_time.setTime(parsed_time if parsed_time.isValid() else QTime(2, 0))
        time_row.addWidget(self.ed_time)
        self.ed_date = QDateEdit()
        self.ed_date.setCalendarPopup(True)
        one_day = QDate.fromString(
            date_text or QDate.currentDate().toString("yyyy-MM-dd"),
            "yyyy-MM-dd")
        self.ed_date.setDate(
            one_day if one_day.isValid() else QDate.currentDate())
        time_row.addWidget(self.ed_date, 1)
        rule_grid.addLayout(time_row, 0, 3)
        rule_grid.setColumnStretch(1, 1)
        rule_grid.setColumnStretch(3, 1)
        rules_layout.addLayout(rule_grid)
        self.cmb_repeat.currentIndexChanged.connect(self._sync_date_visible)
        self._sync_date_visible()

        rules_layout.addWidget(divider())
        options_label = QLabel("运行选项")
        options_label.setObjectName("fieldLabel")
        rules_layout.addWidget(options_label)
        self.chk_enabled = QCheckBox("启用定时分析")
        self.chk_enabled.setChecked(bool(settings.enabled))
        self.chk_catchup = QCheckBox("错过后在宽限时间内补跑")
        self.chk_catchup.setChecked(bool(settings.catch_up))
        self.chk_independent = QCheckBox("每次运行使用独立时间戳目录")
        self.chk_independent.setChecked(bool(settings.independent_output))
        for box in (self.chk_enabled, self.chk_catchup, self.chk_independent):
            rules_layout.addWidget(box)

        grace_row = QHBoxLayout()
        grace_row.setSpacing(8)
        grace_label = QLabel("补跑宽限期")
        grace_label.setObjectName("fieldLabel")
        grace_row.addWidget(grace_label)
        self.sp_grace = QSpinBox()
        self.sp_grace.setRange(0, 1440)
        self.sp_grace.setValue(int(settings.grace_minutes or 120))
        grace_row.addWidget(self.sp_grace)
        grace_row.addWidget(QLabel("分钟"))
        grace_row.addStretch(1)
        rules_layout.addLayout(grace_row)
        layout.addWidget(rules)
        layout.addStretch(1)

        layout.addWidget(divider())
        buttons = QHBoxLayout()
        self.btn_run_now = QPushButton("立即运行一次")
        self.btn_run_now.clicked.connect(self._accept_run_now)
        buttons.addWidget(self.btn_run_now)
        self.btn_pause = QPushButton("暂停定时")
        self.btn_pause.clicked.connect(self._accept_pause)
        buttons.addWidget(self.btn_pause)
        buttons.addStretch(1)
        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.button(QDialogButtonBox.Ok).setText("保存并启用")
        box.button(QDialogButtonBox.Ok).setObjectName("primaryAction")
        box.button(QDialogButtonBox.Cancel).setText("取消")
        box.accepted.connect(self._accept_save)
        box.rejected.connect(self.reject)
        buttons.addWidget(box)
        layout.addLayout(buttons)

    def _sync_date_visible(self, _index=None):
        once = self.cmb_repeat.currentData() == REPEAT_ONCE
        self.ed_date.setVisible(once)

    def _add_root(self):
        path = QFileDialog.getExistingDirectory(self, "添加定时分析目录")
        if not path:
            return
        if not self.lst_roots.findItems(path, Qt.MatchExactly):
            self.lst_roots.addItem(path)

    def _remove_root(self):
        row = self.lst_roots.currentRow()
        if row >= 0:
            self.lst_roots.takeItem(row)

    def _pick_out(self):
        path = QFileDialog.getExistingDirectory(self, "选择输出根目录")
        if path:
            self.ed_out.setText(path)

    def roots(self):
        return [self.lst_roots.item(index).text()
                for index in range(self.lst_roots.count())]

    def _accept_save(self):
        self.chk_enabled.setChecked(True)
        if not self._validate():
            return
        self._run_now = False
        self.accept()

    def _accept_run_now(self):
        if not self._validate():
            return
        self._run_now = True
        self.accept()

    def _accept_pause(self):
        self.chk_enabled.setChecked(False)
        self._run_now = False
        self.accept()

    def _validate(self):
        roots = self.roots()
        if not roots:
            QMessageBox.warning(self, "提示", "请至少添加一个定时数据目录")
            return False
        missing = [path for path in roots if not os.path.isdir(path)]
        if missing:
            QMessageBox.warning(self, "提示",
                                "以下目录不存在：\n" + "\n".join(missing))
            return False
        if self.cmb_repeat.currentData() == REPEAT_ONCE:
            day = self.ed_date.date().toPython()
            clock = self.ed_time.time().toPython()
            if datetime.combine(day, clock) <= datetime.now():
                QMessageBox.warning(self, "提示", "「仅一次」的触发时间必须晚于当前时间")
                return False
        return True

    def values(self):
        repeat = self.cmb_repeat.currentData()
        date_text = None
        if repeat == REPEAT_ONCE:
            date_text = self.ed_date.date().toString("yyyy-MM-dd")
        return {
            "run_now": self._run_now,
            "enabled": self.chk_enabled.isChecked(),
            "repeat": repeat,
            "time": self.ed_time.time().toString("HH:mm"),
            "date": date_text,
            "data_roots": self.roots(),
            "out_root": self.ed_out.text().strip(),
            "independent_output": self.chk_independent.isChecked(),
            "catch_up": self.chk_catchup.isChecked(),
            "grace_minutes": int(self.sp_grace.value()),
        }


__all__ = ["ScheduleDialog"]
