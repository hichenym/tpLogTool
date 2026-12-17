"""按版本构建时间定位多仓库提交。"""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from PyQt5.QtCore import QDate, QPoint, QSettings, Qt, pyqtSignal
from PyQt5.QtGui import QCursor
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog,
    QCalendarWidget, QLabel, QMenu, QMessageBox, QPushButton,
    QTableWidget, QToolTip, QVBoxLayout, QWidget, QWidgetAction,
)

from query_tool.utils.style_manager import StyleManager
from query_tool.utils.theme_manager import t
from query_tool.widgets.searchable_combo import SearchableComboBox


class VersionDateComboBox(QComboBox):
    calendar_requested = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.setCompleter(None)
        self.setMinimumHeight(28)

    def showPopup(self):
        self.calendar_requested.emit()


class CommitLabel(QLabel):
    def show_result(self, message="", sha="", date=""):
        self.sha = sha.lower()
        self.setTextFormat(Qt.PlainText)
        self.setText(self.sha or message)
        self.setToolTip(f"{self.sha}\n提交时间 {date}\n双击复制完整 ID" if sha else message)

    def mouseDoubleClickEvent(self, event):
        if self.sha and event.button() == Qt.LeftButton:
            QApplication.clipboard().setText(self.sha)
            QToolTip.showText(QCursor.pos(), "已复制完整 Commit ID", self)
        else:
            super().mouseDoubleClickEvent(event)


class ProjectRow:
    def __init__(self):
        self.project = SearchableComboBox()
        self.branch = SearchableComboBox()
        for combo, kind in ((self.project, "项目"), (self.branch, "分支")):
            combo.lineEdit().setPlaceholderText(f"选择或输入{kind}")
        self.result = CommitLabel()
        self.result.setIndent(5)
        self.result.show_result()
        self.remove = QPushButton("删除")
        self.branch_request = 0
        self.commit_request = 0

    def selection(self):
        return [self.project.currentText(), self.branch.currentText()]

    def invalidate(self):
        self.commit_request += 1
        self.result.show_result()


class GitLabVersionPage(QWidget):
    def __init__(self, run_request):
        super().__init__()
        self.run_request = run_request
        self.settings = QSettings("TPQueryTool", "GitLab")
        self.rows = []
        self.api = None
        self.paths = []
        self.plans = {}
        self.cutoff = None
        self.server_url = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(9, 9, 9, 9)
        group = QGroupBox("项目与分支")
        body = QVBoxLayout(group)
        bar = QHBoxLayout()
        self.version_combo = VersionDateComboBox()
        self.version = self.version_combo.lineEdit()
        self.version.setAccessibleName("版本信息")
        self.version.setPlaceholderText("版本号(含build时间) 或 日期")
        self.version.setToolTip("输入含 build 时间的版本信息，或选择日期（YYYY-MM-DD）")
        self.version_combo.calendar_requested.connect(self.show_calendar)
        self.calendar_menu = QMenu(self.version_combo)
        self.calendar_menu.aboutToHide.connect(self.version_combo.hidePopup)
        self.calendar = QCalendarWidget()
        calendar_action = QWidgetAction(self.calendar_menu)
        calendar_action.setDefaultWidget(self.calendar)
        self.calendar_menu.addAction(calendar_action)
        self.calendar.clicked.connect(self.select_date)
        self.calendar.activated.connect(self.select_date)
        self.add = QPushButton("添加分支")
        self.query = QPushButton("查询")
        self.plan = QComboBox()
        self.plan.setFixedWidth(180)
        self.save = QPushButton("保存方案")
        self.delete = QPushButton("删除方案")
        bar.addWidget(self.version_combo, 4)
        bar.addWidget(self.plan)
        bar.addWidget(self.query)
        bar.addStretch(1)
        for widget in (self.add, self.save, self.delete):
            bar.addWidget(widget)
        body.addLayout(bar)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["项目", "分支", "Commit ID", "操作"])
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(72)
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.Fixed)
        self.table.setColumnWidth(2, self.table.fontMetrics().horizontalAdvance("0" * 40) + 16)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(3, 72)
        body.addWidget(self.table)
        self.copy_hint = QLabel("提示: 双击 Commit ID 复制完整值")
        self.copy_hint.setFixedHeight(22)
        self.copy_hint.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        body.addWidget(self.copy_hint)
        layout.addWidget(group, 1)
        self.add.clicked.connect(lambda: self.add_row())
        self.query.clicked.connect(self.lookup)
        self.save.clicked.connect(self.save_plan)
        self.delete.clicked.connect(self.delete_plan)
        self.plan.activated.connect(self.select_plan)
        self.version.textChanged.connect(self.parse_time)
        self.set_connection(None, [])
        self.refresh_theme()

    def refresh_theme(self):
        self.copy_hint.setStyleSheet(f"color: {t('text_hint')}; font-size: 11px;")
        # 行内控件占满各自的单元格，避免通用文字表格的右内边距造成列间空条。
        self.table.setStyleSheet(StyleManager.get_TABLE() + "QTableWidget::item { padding: 0; }")

    def preview_server(self, url):
        if self.api is None and url.strip().rstrip("/") != self.server_url:
            self.set_connection(None, [], url)

    def set_connection(self, api, projects, url=""):
        server_url = (api.url if api else url).strip().rstrip("/")
        selected = None
        self.server_url = server_url
        self.api = api
        self.paths = sorted(p["path_with_namespace"] for p in projects)
        self.plans = {}
        if server_url:
            server = hashlib.sha256(server_url.encode()).hexdigest()
            self.key = f"versionPlans/{server}"
            self.selection_key = f"selectedVersionPlan/{server}"
            self.plans = json.loads(self.settings.value(self.key, "{}"))
            selected = self.settings.value(self.selection_key, "")
        self.table.setEnabled(bool(api))
        self.add.setEnabled(bool(api))
        self.populate_plans(selected)
        self.apply_plan(self.plan.currentIndex())

    def show_calendar(self):
        date = QDate(self.cutoff.date()) if self.cutoff else QDate.currentDate()
        self.calendar.setSelectedDate(date)
        self.calendar.showSelectedDate()
        self.calendar_menu.popup(self.version_combo.mapToGlobal(QPoint(0, self.version_combo.height())))
        self.calendar.setFocus()

    def select_date(self, date):
        self.version.setText(date.toString("yyyy-MM-dd"))
        self.calendar_menu.close()

    def parse_time(self, text):
        self.cutoff = None
        text = text.strip()
        match = re.search(r"\bbuild\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?!\d)", text, re.I)
        timestamp = None
        if match:
            timestamp = match[1]
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            timestamp = f"{text} 23:59:59"
        if timestamp:
            try:
                self.cutoff = datetime.fromisoformat(timestamp).replace(tzinfo=timezone(timedelta(hours=8)))
            except ValueError:
                pass
        self.version.setToolTip(f"查询截止时间  {timestamp}（UTC+8）" if self.cutoff else
                                "请输入有效日期 YYYY-MM-DD，或含 build YYYY-MM-DD HH:mm:ss 的版本信息")
        for row in self.rows:
            if self.ready(row):
                row.invalidate()
        self.refresh()

    def clear_rows(self):
        self.rows.clear()
        self.table.setRowCount(0)

    def add_row(self, path=None, branch=""):
        row = ProjectRow()
        index = len(self.rows)
        self.rows.append(row)
        self.table.insertRow(index)
        for column, widget in enumerate((row.project, row.branch, row.result, row.remove)):
            self.table.setCellWidget(index, column, widget)
        row.project.addItems(self.paths)
        row.project.setCurrentIndex(-1)
        row.project.setEditText(path or "")
        row.remove.clicked.connect(lambda: self.remove_row(row))
        row.project.editTextChanged.connect(lambda: self.load_branches(row))
        row.branch.editTextChanged.connect(lambda: self.branch_changed(row))
        self.load_branches(row, branch)

    def remove_row(self, row):
        index = self.rows.index(row)
        self.rows.pop(index)
        self.table.removeRow(index)
        self.refresh()

    def branch_changed(self, row):
        row.invalidate()
        self.refresh()

    def load_branches(self, row, selected=""):
        row.branch_request += 1
        request = row.branch_request
        path = row.project.currentText()
        row.invalidate()
        row.branch.clear()
        if selected:
            row.branch.setEditText(selected)
        row.branch.setEnabled(False)
        self.refresh()
        if self.api is None:
            return
        if path not in self.paths:
            if path and selected:
                row.result.show_result("项目不可用")
            return
        row.result.show_result("正在加载分支…")

        def loaded(branches, error):
            if row not in self.rows or row.branch_request != request:
                return
            if error:
                row.result.show_result("分支加载失败：" + error)
                return
            names = [b["name"] for b in branches]
            row.branch.clear()
            row.branch.addItems(names)
            row.branch.setCurrentIndex(-1)
            row.branch.setEditText(selected)
            if selected and selected not in names:
                row.result.show_result("分支不存在，请重新选择")
            else:
                row.result.show_result()
            row.branch.setEnabled(True)
            self.refresh()

        self.run_request(self.api.get_branches, (path,), loaded)

    def lookup(self):
        for row in self.rows:
            if not self.ready(row):
                continue
            row.invalidate()
            row.result.show_result("查询中…")
            request = row.commit_request

            def finished(commit, error, row=row, request=request):
                if row not in self.rows or row.commit_request != request:
                    return
                if commit:
                    row.result.show_result(sha=commit["id"], date=commit["committed_date"])
                    width = row.result.fontMetrics().horizontalAdvance(row.result.sha) + 16
                    if width > self.table.columnWidth(2):
                        self.table.setColumnWidth(2, width)
                else:
                    row.result.show_result(error)
                    if not error:
                        row.result.setToolTip("该时间前无提交")

            self.run_request(self.api.get_commit_at, (*row.selection(), self.cutoff), finished)

    def ready(self, row):
        return (row.branch.isEnabled() and row.project.currentText() in self.paths
                and row.branch.findText(row.branch.currentText(), Qt.MatchExactly | Qt.MatchCaseSensitive) >= 0)

    def refresh(self):
        valid = [self.ready(row) for row in self.rows]
        complete = bool(valid) and all(valid)
        name = self.plan.currentData()
        dirty = bool(name and self.selections() != self.plans.get(name))
        if name:
            self.plan.setItemText(self.plan.currentIndex(), name + ("（已修改）" if dirty else ""))
        self.query.setEnabled(bool(self.cutoff and any(valid)))
        self.save.setEnabled(complete and (not name or dirty))
        self.delete.setEnabled(self.api is not None and bool(name))

    def selections(self):
        return [row.selection() for row in self.rows]

    def populate_plans(self, selected=None):
        self.plan.clear()
        self.plan.addItem("新建方案", None)
        for name in self.plans:
            self.plan.addItem(name, name)
        self.plan.setCurrentIndex(max(0, self.plan.findData(selected)))

    def select_plan(self, index):
        self.apply_plan(index)
        if self.server_url:
            self.settings.setValue(self.selection_key, self.plan.currentData() or "")
            self.settings.sync()

    def apply_plan(self, index):
        name = self.plan.itemData(index)
        for other in range(1, self.plan.count()):
            self.plan.setItemText(other, self.plan.itemData(other))
        self.clear_rows()
        if name:
            for path, branch in self.plans[name]:
                self.add_row(path, branch)
        else:
            self.add_row()
        self.refresh()

    def persist(self, plans, selected=None):
        self.settings.setValue(self.key, json.dumps(plans, ensure_ascii=False))
        self.settings.setValue(self.selection_key, selected or "")
        self.settings.sync()
        if self.settings.status() != QSettings.NoError:
            QMessageBox.warning(self, "保存失败", "无法写入本机方案配置")
            return
        self.plans = plans
        self.populate_plans(selected)
        self.refresh()

    def save_plan(self):
        name = self.plan.currentData()
        if not name:
            name, ok = QInputDialog.getText(self, "新建方案", "方案备注名称")
            name = name.strip()
            if not ok or not name:
                return
            if name in self.plans:
                QMessageBox.warning(self, "新建方案", "该方案名称已存在")
                return
        self.persist({**self.plans, name: self.selections()}, name)

    def delete_plan(self):
        name = self.plan.currentData()
        if QMessageBox.question(self, "删除方案", f"删除方案「{name}」？",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            plans = self.plans.copy()
            del plans[name]
            self.persist(plans)
