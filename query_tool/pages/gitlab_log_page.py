"""
GitLab 日志导出页面
提供 GitLab 提交日志查询和导出功能
"""
import os
from collections import OrderedDict
from threading import Event
from datetime import datetime
from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QLineEdit,
    QDateEdit, QGroupBox, QScrollArea, QWidget,
    QFileDialog, QFrame, QPlainTextEdit, QShortcut, QSizePolicy, QTextEdit, QTabWidget
)
from PyQt5.QtCore import Qt, QDate, QThread, pyqtSignal, QSize, QEvent
from PyQt5.QtGui import QIcon, QTextCursor, QTextDocument, QKeySequence, QColor, QTextCharFormat

from .base_page import BasePage
from .gitlab_version_page import GitLabVersionPage
from .page_registry import register_page
from query_tool.utils import ButtonManager, ThreadManager, config_manager
from query_tool.utils.style_manager import StyleManager
from query_tool.utils.theme_manager import t, theme_manager
from query_tool.utils.logger import logger
from query_tool.utils.gitlab_api import GitLabAPI
from query_tool.utils.excel_helper import create_gitlab_xlsx
from query_tool.widgets import ClickableLineEdit
from query_tool.widgets.searchable_combo import SearchableComboBox


class AuthorComboBox(SearchableComboBox):
    opened = pyqtSignal()

    def showPopup(self):
        self.opened.emit()
        super().showPopup()


class GitLabWorkerThread(QThread):
    """GitLab 后台工作线程"""
    finished_signal = pyqtSignal(object)
    error_signal = pyqtSignal(str)
    progress_signal = pyqtSignal(str)
    
    def __init__(self, func, *args, **kwargs):
        super().__init__()
        self.func = func
        self.args = args
        self.kwargs = kwargs
    
    def run(self):
        try:
            result = self.func(*self.args, **self.kwargs)
            self.finished_signal.emit(result)
        except Exception as e:
            self.error_signal.emit(str(e))


class SearchablePlainTextEdit(QPlainTextEdit):
    """支持快捷搜索的纯文本框"""
    find_requested = pyqtSignal()
    find_next_requested = pyqtSignal()
    find_previous_requested = pyqtSignal()
    
    def keyPressEvent(self, event):
        if event.matches(QKeySequence.Find):
            self.find_requested.emit()
            event.accept()
            return
        if event.matches(QKeySequence.FindNext):
            self.find_next_requested.emit()
            event.accept()
            return
        if event.matches(QKeySequence.FindPrevious):
            self.find_previous_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


@register_page("GIT", order=6, icon=":/icons/system/git.png")
class GitLabLogPage(BasePage):
    """GitLab 日志导出页面"""
    authors_found = pyqtSignal(object, str, str, object)
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.page_name = "GIT"
        
        # 管理器
        self.btn_manager = ButtonManager()
        self.thread_mgr = ThreadManager()
        
        # 数据
        self.api = None
        self.projects = []
        self.branches = []
        self.is_connected = False
        self.current_project = None
        
        # 配置
        self.gitlab_server = ""
        self.gitlab_token = ""
        self.save_path = ""
        self.recent_projects = []
        self.recent_branches = {}
        self.query_conditions_collapsed = False
        self.last_search_keyword = ""
        self.base_commits_cache = OrderedDict()
        self.hydrated_commits_cache = OrderedDict()
        self.authors_cache = OrderedDict()
        self.complete_author_lists = set()
        self.author_request = None
        
        self.authors_found.connect(self._remember_authors)
        self.init_ui()
        self.load_config()
    
    def init_ui(self):
        """初始化UI"""
        # 主布局
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(5, 5, 5, 5)
        main_layout.setSpacing(5)
        
        # 使用滚动区域
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area = scroll
        
        # 内容容器
        content_widget = QWidget()
        content_layout = QVBoxLayout(content_widget)
        content_layout.setContentsMargins(9, 9, 9, 9)
        content_layout.setSpacing(8)
        self.content_widget = content_widget
        self.content_layout = content_layout
        
        # 1. 服务器连接区
        self.create_connection_area(main_layout)
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet(StyleManager.get_TAB_WIDGET())
        main_layout.addWidget(self.tabs)
        self.version_page = GitLabVersionPage(self._run_gitlab_request)
        self.server_input.textChanged.connect(self.version_page.preview_server)
        self.tabs.addTab(self.version_page, "版本定位")
        self.tabs.addTab(scroll, "提交记录")
        
        # 2. 查询条件区
        self.create_query_area(content_layout)
        
        # 3. 时间范围和导出区
        self.create_export_area(content_layout)
        
        scroll.setWidget(content_widget)
        
        # 创建按钮组
        self.main_buttons = self.btn_manager.create_group("main")
        self.main_buttons.add(
            self.connect_btn, self.browse_btn, self.export_btn, self.query_btn
        )
        self.scroll_area.viewport().installEventFilter(self)
        
        # 初始状态
        self.set_controls_enabled(False)
        self._lock_static_group_heights()
        self._update_result_area_height()
    
    def _run_gitlab_request(self, function, args, callback):
        thread = GitLabWorkerThread(function, *args)
        thread.finished_signal.connect(lambda result: callback(result, ""))
        thread.error_signal.connect(lambda error: callback(None, error))
        self.thread_mgr.add(f"gitlab-{id(thread)}", thread)
        thread.start()

    def create_connection_area(self, parent_layout):
        """创建服务器连接区域"""
        self.connection_group = QGroupBox("服务器连接")
        self.connection_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = QVBoxLayout(self.connection_group)
        layout.setSpacing(8)
        layout.setContentsMargins(10, 15, 10, 10)
        
        # 服务器地址
        server_layout = QHBoxLayout()
        server_label = QLabel("服务器:")
        server_label.setFixedWidth(70)
        server_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.server_input = QLineEdit()
        self.server_input.setPlaceholderText("https://gitlab.example.com")
        self.server_input.setMinimumHeight(28)
        server_layout.addWidget(server_label)
        server_layout.addWidget(self.server_input, 1)
        layout.addLayout(server_layout)
        
        # Token
        token_layout = QHBoxLayout()
        token_label = QLabel("Token:")
        token_label.setFixedWidth(70)
        token_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.token_input = QLineEdit()
        self.token_input.setPlaceholderText("请输入 GitLab Token")
        self.token_input.setEchoMode(QLineEdit.Password)
        self.token_input.setMinimumHeight(28)
        
        self.connect_btn = QPushButton("连接")
        self.connect_btn.setIcon(QIcon(":/icons/gitlab/connect.png"))
        self.connect_btn.setIconSize(QSize(16, 16))
        self.connect_btn.setFixedSize(80, 28)
        self.connect_btn.clicked.connect(self.on_connect)
        
        token_layout.addWidget(token_label)
        token_layout.addWidget(self.token_input, 1)
        token_layout.addWidget(self.connect_btn)
        layout.addLayout(token_layout)
        
        parent_layout.addWidget(self.connection_group)
    
    def create_query_area(self, parent_layout):
        """创建查询条件区域"""
        self.query_group = QGroupBox("查询条件")
        self.query_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = QVBoxLayout(self.query_group)
        layout.setSpacing(8)
        layout.setContentsMargins(10, 15, 10, 10)
        
        # 项目
        project_layout = QHBoxLayout()
        project_label = QLabel("项目:")
        project_label.setFixedWidth(70)
        project_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.project_combo = SearchableComboBox()
        self.project_combo.setMinimumHeight(28)
        self.project_combo.setFocusPolicy(Qt.StrongFocus)  # 禁用滚轮改变值
        # 初始不显示占位文字
        self.project_combo.lineEdit().setPlaceholderText("")
        
        # 设置项目下拉框 lineEdit 初始样式（透明背景）
        project_line_edit = self.project_combo.lineEdit()
        if project_line_edit:
            project_line_edit.setStyleSheet(StyleManager.get_COMBO_LINE_EDIT_INACTIVE())
        
        # 禁用滚轮事件
        self.project_combo.wheelEvent = lambda event: event.ignore()
        
        self.project_combo.activated.connect(self.on_project_selected)
        project_layout.addWidget(project_label)
        project_layout.addWidget(self.project_combo, 1)
        layout.addLayout(project_layout)
        
        # 分支
        branch_layout = QHBoxLayout()
        branch_label = QLabel("分支:")
        branch_label.setFixedWidth(70)
        branch_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.branch_combo = SearchableComboBox()
        self.branch_combo.setMinimumHeight(28)
        self.branch_combo.setFocusPolicy(Qt.StrongFocus)  # 禁用滚轮改变值
        
        # 禁用滚轮事件
        self.branch_combo.wheelEvent = lambda event: event.ignore()
        
        self.branch_combo.editTextChanged.connect(self._reset_author_choices)
        branch_layout.addWidget(branch_label)
        branch_layout.addWidget(self.branch_combo, 1)
        layout.addLayout(branch_layout)
        
        # 提交者
        author_layout = QHBoxLayout()
        author_label = QLabel("提交者:")
        author_label.setFixedWidth(70)
        author_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.author_combo = AuthorComboBox()
        self.author_combo.opened.connect(self._request_author_choices)
        self.author_combo.lineEdit().textEdited.connect(self._request_author_choices)
        self.author_combo.setMinimumHeight(28)
        self.author_combo.setFocusPolicy(Qt.StrongFocus)  # 禁用滚轮改变值
        # 初始不显示占位文字
        self.author_combo.lineEdit().setPlaceholderText("")
        
        # 设置提交者下拉框 lineEdit 初始样式（透明背景）
        author_line_edit = self.author_combo.lineEdit()
        if author_line_edit:
            author_line_edit.setStyleSheet(StyleManager.get_COMBO_LINE_EDIT_INACTIVE())
        
        # 禁用滚轮事件
        self.author_combo.wheelEvent = lambda event: event.ignore()
        
        author_layout.addWidget(author_label)
        author_layout.addWidget(self.author_combo, 1)
        layout.addLayout(author_layout)
        
        # 关键词
        keyword_layout = QHBoxLayout()
        keyword_label = QLabel("关键词:")
        keyword_label.setFixedWidth(70)
        keyword_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.keyword_input = QLineEdit()
        self.keyword_input.setPlaceholderText("多个关键词用分号隔开，导出后高亮")
        self.keyword_input.setMinimumHeight(28)
        keyword_layout.addWidget(keyword_label)
        keyword_layout.addWidget(self.keyword_input, 1)
        layout.addLayout(keyword_layout)
        
        parent_layout.addWidget(self.query_group)
    
    def create_export_area(self, parent_layout):
        """创建时间范围和导出区域"""
        self.export_group = QGroupBox("时间范围与导出")
        self.export_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = QVBoxLayout(self.export_group)
        layout.setSpacing(8)
        layout.setContentsMargins(10, 15, 10, 10)
        
        # 时间范围（水平排列）
        time_layout = QHBoxLayout()
        
        # 开始时间
        start_label = QLabel("开始时间:")
        start_label.setFixedWidth(70)
        start_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.start_date = QDateEdit()
        self.start_date.setCalendarPopup(True)
        self.start_date.setDisplayFormat("yyyy-MM-dd")
        self.start_date.setDate(QDate.currentDate().addDays(-30))
        self.start_date.setMinimumHeight(28)
        time_layout.addWidget(start_label)
        time_layout.addWidget(self.start_date, 1)
        
        # 添加间距
        time_layout.addSpacing(20)
        
        # 结束时间
        end_label = QLabel("结束时间:")
        end_label.setFixedWidth(70)
        end_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.end_date = QDateEdit()
        self.end_date.setCalendarPopup(True)
        self.end_date.setDisplayFormat("yyyy-MM-dd")
        self.end_date.setDate(QDate.currentDate())
        self.end_date.setMinimumHeight(28)
        time_layout.addWidget(end_label)
        time_layout.addWidget(self.end_date, 1)
        
        layout.addLayout(time_layout)
        
        # 保存路径
        path_layout = QHBoxLayout()
        path_label = QLabel("保存路径:")
        path_label.setFixedWidth(70)
        path_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.path_input = ClickableLineEdit()
        self.path_input.setPlaceholderText("点击浏览选择保存目录（双击可打开目录）")
        self.path_input.setReadOnly(True)
        self.path_input.setFocusPolicy(Qt.NoFocus)
        self.path_input.setMinimumHeight(28)
        
        self.browse_btn = QPushButton("浏览")
        self.browse_btn.setIcon(QIcon(":/icons/gitlab/browser.png"))
        self.browse_btn.setIconSize(QSize(16, 16))
        self.browse_btn.setFixedSize(80, 28)
        self.browse_btn.clicked.connect(self.on_browse)
        
        self.export_btn = QPushButton("导出")
        self.export_btn.setIcon(QIcon(":/icons/gitlab/export.png"))
        self.export_btn.setIconSize(QSize(16, 16))
        self.export_btn.setFixedSize(80, 28)
        self.export_btn.clicked.connect(self.on_export)

        self.query_btn = QPushButton("查询")
        self.query_btn.setFixedSize(80, 28)
        self.query_btn.clicked.connect(self.on_query)

        self.toggle_conditions_btn = QPushButton("收起")
        self.toggle_conditions_btn.setFixedSize(80, 28)
        self.toggle_conditions_btn.clicked.connect(self.toggle_query_conditions)
        
        path_layout.addWidget(path_label)
        path_layout.addWidget(self.path_input, 1)
        path_layout.addWidget(self.browse_btn)
        path_layout.addWidget(self.export_btn)
        path_layout.addWidget(self.query_btn)
        path_layout.addWidget(self.toggle_conditions_btn)
        layout.addLayout(path_layout)
        
        parent_layout.addWidget(self.export_group)

        self.create_result_area(parent_layout)

    def create_result_area(self, parent_layout):
        """创建查询结果区域"""
        self.result_group = QGroupBox("Git 记录")
        self.result_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout = QVBoxLayout(self.result_group)
        layout.setSpacing(8)
        layout.setContentsMargins(10, 15, 10, 10)

        self.search_bar = QWidget()
        self.search_bar.setVisible(False)
        search_layout = QHBoxLayout(self.search_bar)
        search_layout.setContentsMargins(0, 0, 0, 0)
        search_layout.setSpacing(6)

        search_label = QLabel("搜索:")
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("输入关键字后回车，支持 Ctrl+F / F3 / Shift+F3")
        self.search_input.returnPressed.connect(self.find_next_in_result)
        self.search_input.textChanged.connect(self.update_search_highlights)

        self.prev_match_btn = QPushButton("上一条")
        self.prev_match_btn.setFixedSize(80, 28)
        self.prev_match_btn.clicked.connect(self.find_previous_in_result)

        self.next_match_btn = QPushButton("下一条")
        self.next_match_btn.setFixedSize(80, 28)
        self.next_match_btn.clicked.connect(self.find_next_in_result)

        self.close_search_btn = QPushButton("关闭搜索")
        self.close_search_btn.setFixedSize(90, 28)
        self.close_search_btn.clicked.connect(self.hide_search_bar)

        search_layout.addWidget(search_label)
        search_layout.addWidget(self.search_input, 1)
        search_layout.addWidget(self.prev_match_btn)
        search_layout.addWidget(self.next_match_btn)
        search_layout.addWidget(self.close_search_btn)
        layout.addWidget(self.search_bar)

        self.result_text = SearchablePlainTextEdit()
        self.result_text.setReadOnly(True)
        self.result_text.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.result_text.setMinimumHeight(260)
        self.result_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.result_text.setPlaceholderText("点击“查询”后，这里会展示 Git 提交记录。")
        self.result_text.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.result_text.setStyleSheet(StyleManager.get_PLAINTEXT_EDIT_TABLE())
        self.result_text.find_requested.connect(self.show_search_bar)
        self.result_text.find_next_requested.connect(self.find_next_in_result)
        self.result_text.find_previous_requested.connect(self.find_previous_in_result)
        layout.addWidget(self.result_text)

        self.find_shortcut = QShortcut(QKeySequence.Find, self.result_group)
        self.find_shortcut.activated.connect(self.show_search_bar)

        parent_layout.addWidget(self.result_group)
        if hasattr(self, 'content_layout'):
            self.content_layout.setStretchFactor(self.result_group, 1)

    def _lock_static_group_heights(self):
        """锁定顶部筛选区域高度，避免随窗口拉伸"""
        for group in (self.connection_group, self.query_group, self.export_group):
            group.setFixedHeight(group.sizeHint().height())

    def eventFilter(self, watched, event):
        if hasattr(self, 'scroll_area') and watched is self.scroll_area.viewport():
            if event.type() in (QEvent.Resize, QEvent.Show, QEvent.LayoutRequest):
                self._update_result_area_height()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_result_area_height()

    def _sum_visible_group_heights(self, widgets):
        """计算可见分组高度之和"""
        visible_widgets = [widget for widget in widgets if widget.isVisible()]
        if not visible_widgets:
            return 0
        return (
            sum(widget.sizeHint().height() for widget in visible_widgets)
            + max(0, len(visible_widgets) - 1) * self.content_layout.spacing()
        )

    def _update_result_area_height(self):
        """根据窗口高度自动调整 Git 记录区高度"""
        if not hasattr(self, 'scroll_area') or not hasattr(self, 'result_group'):
            return

        viewport_height = self.scroll_area.viewport().height()
        margins = self.content_layout.contentsMargins()
        used_height = margins.top() + margins.bottom()
        used_height += self._sum_visible_group_heights([
            self.query_group,
            self.export_group
        ])
        used_height += self.content_layout.spacing()

        available_height = max(320, viewport_height - used_height)
        self.result_group.setMinimumHeight(available_height)

    def update_search_highlights(self):
        """更新搜索高亮"""
        if not hasattr(self, 'result_text'):
            return

        keyword = self.search_input.text().strip()
        selections = []

        if keyword:
            document = self.result_text.document()
            cursor = QTextCursor(document)
            normal_format = QTextCharFormat()
            normal_format.setBackground(QColor("#8a6d00"))
            normal_format.setForeground(QColor("#fff7bf"))

            while True:
                cursor = document.find(keyword, cursor)
                if cursor.isNull():
                    break
                selection = QTextEdit.ExtraSelection()
                selection.cursor = cursor
                selection.format = normal_format
                selections.append(selection)

        current_cursor = self.result_text.textCursor()
        if keyword and current_cursor.hasSelection() and current_cursor.selectedText() == keyword:
            current_format = QTextCharFormat()
            current_format.setBackground(QColor("#d8a300"))
            current_format.setForeground(QColor("#1f1f1f"))
            current_selection = QTextEdit.ExtraSelection()
            current_selection.cursor = current_cursor
            current_selection.format = current_format
            selections.append(current_selection)

        self.result_text.setExtraSelections(selections)

    
    def set_controls_enabled(self, enabled):
        """设置控件启用状态"""
        self.project_combo.setEnabled(enabled)
        self.branch_combo.setEnabled(enabled)
        self.author_combo.setEnabled(enabled)
        self.keyword_input.setEnabled(enabled)
        self.start_date.setEnabled(enabled)
        self.end_date.setEnabled(enabled)
        self.export_btn.setEnabled(enabled)
        self.query_btn.setEnabled(enabled)
    
    def on_connect(self):
        """连接/断开服务器"""
        if self.is_connected:
            self.disconnect_server()
            return
        
        server = self.server_input.text().strip()
        token = self.token_input.text().strip()
        
        if not server or not token:
            self.show_warning("请填写服务器地址和Token")
            return
        
        self.show_progress(f"正在连接服务器: {server}")
        self.connect_btn.setEnabled(False)
        self.server_input.setEnabled(False)
        self.token_input.setEnabled(False)
        
        self.api = GitLabAPI(server, token)
        thread = GitLabWorkerThread(self.api.get_all_projects)
        thread.finished_signal.connect(self.on_projects_loaded)
        thread.error_signal.connect(self.on_connect_error)
        thread.finished.connect(lambda: thread.deleteLater())
        self.thread_mgr.add("connect", thread)
        thread.start()
    
    def disconnect_server(self):
        """断开服务器连接"""
        self.api = None
        self.is_connected = False
        self.version_page.set_connection(None, [], self.server_input.text())
        self.projects = []
        self.branches = []
        self.base_commits_cache.clear()
        self.hydrated_commits_cache.clear()
        self.authors_cache.clear()
        self.complete_author_lists.clear()
        self._cancel_author_request()
        
        # 更新按钮
        self.connect_btn.setText("连接")
        self.main_buttons.set_text(self.connect_btn, "连接")
        self.connect_btn.setIcon(QIcon(":/icons/gitlab/connect.png"))
        
        # 清空并禁用控件
        self.project_combo.clear()
        self.branch_combo.clear()
        self.author_combo.clear()
        
        # 清空占位文字
        self.project_combo.lineEdit().setPlaceholderText("")
        self.author_combo.lineEdit().setPlaceholderText("")
        
        # 移除背景色（设置为透明/禁用样式）
        self.project_combo.lineEdit().setStyleSheet(StyleManager.get_COMBO_LINE_EDIT_INACTIVE())
        
        # 分支下拉框也需要设置透明背景
        # 如果分支下拉框是可编辑的，需要设置 lineEdit 样式
        if self.branch_combo.lineEdit():
            self.branch_combo.lineEdit().setStyleSheet(StyleManager.get_COMBO_LINE_EDIT_INACTIVE())
        
        self.author_combo.lineEdit().setStyleSheet(StyleManager.get_COMBO_LINE_EDIT_INACTIVE())
        
        self.set_controls_enabled(False)
        self.result_text.clear()
        self.result_text.setExtraSelections([])
        self.search_input.clear()
        self.last_search_keyword = ""
        self.search_bar.setVisible(False)
        self.result_text.setPlaceholderText("点击“查询”后，这里会展示 Git 提交记录。")
        self._update_result_area_height()
        
        # 启用输入框
        self.server_input.setEnabled(True)
        self.token_input.setEnabled(True)
        
        self.show_info("已断开服务器连接")
    
    def on_projects_loaded(self, projects):
        """项目列表加载完成"""
        self.projects = projects
        self.is_connected = True
        self.version_page.set_connection(self.api, projects)
        
        self.show_success(f"连接成功! 获取到 {len(projects)} 个项目")
        
        # 更新按钮
        self.connect_btn.setText("断开")
        self.main_buttons.set_text(self.connect_btn, "断开")
        self.connect_btn.setIcon(QIcon(":/icons/gitlab/disconnect.png"))
        self.connect_btn.setEnabled(True)
        
        # 恢复项目下拉框的样式和占位文字
        self.project_combo.lineEdit().setStyleSheet(StyleManager.get_COMBO_LINE_EDIT_ACTIVE())
        self.project_combo.lineEdit().setPlaceholderText("请选择或输入项目名...")
        
        # 填充项目列表
        self.project_combo.clear()
        
        # 添加最近使用的项目
        added_recent = []
        for rp in self.recent_projects:
            if any(p['path_with_namespace'] == rp for p in projects):
                self.project_combo.addItem(f"★ {rp}", rp)
                added_recent.append(rp)
        
        # 添加分隔符
        if added_recent:
            self.project_combo.insertSeparator(len(added_recent))
        
        # 添加所有项目
        for p in projects:
            path = p['path_with_namespace']
            if path not in added_recent:
                self.project_combo.addItem(path, path)
        
        self.project_combo.setCurrentIndex(-1)
        self.project_combo.setEnabled(True)
        
        # 保存配置
        self.save_config()
    
    def on_connect_error(self, error):
        """连接失败"""
        self.show_error(f"连接失败: {error}")
        self.connect_btn.setEnabled(True)
        self.server_input.setEnabled(True)
        self.token_input.setEnabled(True)

    def toggle_query_conditions(self):
        """收起/展开服务器连接和查询条件区域"""
        self.query_conditions_collapsed = not self.query_conditions_collapsed
        self.query_group.setVisible(not self.query_conditions_collapsed)
        self.toggle_conditions_btn.setText("展开" if self.query_conditions_collapsed else "收起")
        self._update_result_area_height()
    
    def on_project_selected(self, index):
        """项目选择"""
        if index < 0:
            return
        
        project_path = self.project_combo.currentData()
        if not project_path:
            project_path = self.project_combo.currentText().replace("★ ", "")
        
        if not project_path:
            return
        
        self.current_project = project_path
        self.show_progress(f"正在获取项目 [{project_path}] 的分支...")
        
        self.project_combo.setEnabled(False)
        self.branch_combo.clear()
        self.branch_combo.setEnabled(False)
        self.set_controls_enabled(False)
        
        thread = GitLabWorkerThread(self.api.get_branches, project_path)
        thread.finished_signal.connect(self.on_branches_loaded)
        thread.error_signal.connect(self.on_branch_error)
        thread.finished.connect(lambda: thread.deleteLater())
        self.thread_mgr.add("branches", thread)
        thread.start()
    
    def on_branches_loaded(self, branches):
        """分支列表加载完成"""
        self.branches = branches
        self.show_success(f"获取到 {len(branches)} 个分支")
        
        # 设置 lineEdit 的样式（恢复正常背景色）
        line_edit = self.branch_combo.lineEdit()
        if line_edit:
            line_edit.setStyleSheet(StyleManager.get_COMBO_LINE_EDIT_ACTIVE())
        
        self.branch_combo.clear()
        
        # 默认分支放前面
        default_branch = next((b for b in branches if b.get('default')), None)
        if default_branch:
            branches.remove(default_branch)
            branches.insert(0, default_branch)
        
        # 获取最近使用的分支
        recent_branches = self.recent_branches.get(self.current_project, [])
        added_recent = []
        
        for rb in recent_branches:
            if any(b['name'] == rb for b in branches):
                self.branch_combo.addItem(f"★ {rb}", rb)
                added_recent.append(rb)
        
        if added_recent:
            self.branch_combo.insertSeparator(len(added_recent))
        
        for b in branches:
            name = b['name']
            if name not in added_recent:
                display = name + (" (默认)" if b.get('default') else "")
                self.branch_combo.addItem(display, name)
        
        self.project_combo.setEnabled(True)
        self.branch_combo.setEnabled(True)
        
        self._reset_author_choices()
        self.author_combo.lineEdit().setStyleSheet(StyleManager.get_COMBO_LINE_EDIT_ACTIVE())
        self.author_combo.lineEdit().setPlaceholderText("全部提交者（可输入姓名）")
        self.set_controls_enabled(True)

    def on_branch_error(self, error):
        """分支加载失败"""
        self.show_error(f"获取分支失败: {error}")
        self.project_combo.setEnabled(True)
    
    def _selected_branch(self):
        text = self.branch_combo.currentText().strip()
        index = self.branch_combo.findText(text)
        return self.branch_combo.itemData(index) if index >= 0 else text

    def _reset_author_choices(self):
        self._cancel_author_request()
        self.author_combo.lineEdit().setPlaceholderText("全部提交者（可输入姓名）")
        key = (self.current_project, self._selected_branch())
        self._set_author_choices(self._cache_get_authors(key) or [], "")

    def _cancel_author_request(self):
        if self.author_request is not None:
            self.author_request.set()
            self.author_request = None

    def _request_author_choices(self):
        api = self.api
        project, branch = self.current_project, self._selected_branch()
        key = (project, branch)
        if (not self.is_connected or not project or not branch or
                self.author_request is not None or key in self.complete_author_lists):
            return
        request = self.author_request = Event()
        self.author_combo.lineEdit().setPlaceholderText("正在加载当前分支的提交者…")

        def found(names):
            self.authors_found.emit(api, project, branch, names)

        def loaded(_, error):
            if self.author_request is not request:
                return
            self.author_request = None
            self.author_combo.lineEdit().setPlaceholderText("全部提交者（可输入姓名）")
            if error:
                self.show_warning("提交者列表加载失败，可重新展开或直接输入姓名查询")
            else:
                if key not in self.authors_cache:
                    self._cache_set_authors(key, [])
                self.complete_author_lists.add(key)

        self._run_gitlab_request(api.get_branch_authors, (project, branch, request, found), loaded)

    def _set_author_choices(self, names, text):
        self.author_combo.clear()
        self.author_combo.addItems(names)
        self.author_combo.setCurrentIndex(-1)
        self.author_combo.setEditText(text)

    def _remember_authors(self, api, project, branch, names):
        if api is not self.api:
            return
        key = (project, branch)
        authors = sorted(set(self._cache_get_authors(key) or []).union(names))
        self._cache_set_authors(key, authors)
        if key == (self.current_project, self._selected_branch()):
            text = self.author_combo.currentText()
            was_empty = self.author_combo.count() == 0
            editor = self.author_combo.lineEdit()
            cursor = editor.cursorPosition()
            self._set_author_choices(authors, text)
            editor.setCursorPosition(cursor)
            if text and editor.hasFocus() and self.author_combo.findText(text) < 0:
                completer = self.author_combo.completer()
                completer.setCompletionPrefix(text)
                completer.complete()
            elif was_empty and authors and not text and editor.hasFocus():
                self.author_combo.showPopup()

    def on_browse(self):
        """选择保存目录"""
        current_path = self.path_input.text().strip()
        if not current_path:
            current_path = os.path.expanduser("~")
        
        folder = QFileDialog.getExistingDirectory(
            self,
            "选择保存目录",
            current_path
        )
        
        if folder:
            self.path_input.setText(folder)
            self.save_path = folder
            self.save_config()
            self.show_success(f"保存路径已设置")

    def _get_query_context(self, require_save_dir=False):
        """获取当前查询上下文"""
        project_text = self.project_combo.currentText().strip()
        project_index = self.project_combo.findText(project_text)
        project_path = self.project_combo.itemData(project_index) if project_index >= 0 else project_text
        branch_name = self._selected_branch()

        author_filter = self.author_combo.currentText().strip()
        keyword = self.keyword_input.text().strip()
        since_date = self.start_date.date().toString("yyyy-MM-dd")
        until_date = self.end_date.date().toString("yyyy-MM-dd")
        save_dir = self.path_input.text().strip()

        if not self.is_connected or not self.api:
            self.show_warning("请先连接服务器")
            return None

        if not project_path or project_path != self.current_project:
            self.show_warning("请选择项目")
            return None

        if not branch_name:
            self.show_warning("请选择分支")
            return None

        if self.start_date.date() > self.end_date.date():
            self.show_warning("开始时间不能晚于结束时间")
            return None

        if require_save_dir and not save_dir:
            self.show_warning("请先设置保存路径")
            return None

        return {
            'project_path': project_path,
            'branch_name': branch_name,
            'author_filter': author_filter,
            'keyword': keyword,
            'since_date': since_date,
            'until_date': until_date,
            'save_dir': save_dir
        }

    def _split_keywords(self, keyword_text):
        """拆分关键词"""
        return [item.strip().lower() for item in keyword_text.replace('；', ';').split(';') if item.strip()]

    @staticmethod
    def _clone_commit_list(commits):
        """复制提交列表，避免缓存对象被外部修改"""
        return [dict(commit) for commit in commits]

    def _cache_get_commits(self, cache, key):
        """获取提交缓存并刷新顺序"""
        value = cache.get(key)
        if value is None:
            return None
        cache.move_to_end(key)
        return self._clone_commit_list(value)

    def _cache_set_commits(self, cache, key, commits, limit=8):
        """写入提交缓存并限制大小"""
        cache[key] = self._clone_commit_list(commits)
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)

    def _cache_get_authors(self, key):
        """获取作者缓存并刷新顺序"""
        value = self.authors_cache.get(key)
        if value is None:
            return None
        self.authors_cache.move_to_end(key)
        return list(value)

    def _cache_set_authors(self, key, authors, limit=12):
        """写入作者缓存并限制大小"""
        self.authors_cache[key] = list(authors)
        self.authors_cache.move_to_end(key)
        while len(self.authors_cache) > limit:
            evicted, _ = self.authors_cache.popitem(last=False)
            self.complete_author_lists.discard(evicted)

    def _get_base_commit_key(self, project_path, branch_name, since_date, until_date):
        """基础提交缓存键"""
        return (project_path, branch_name or '', since_date, until_date or '')

    def _get_hydrated_commit_key(self, project_path, branch_name, since_date, until_date, author_filter):
        """带文件变化的提交缓存键"""
        return (project_path, branch_name or '', since_date, until_date or '', author_filter or '')

    def _get_base_commits(self, project_path, branch_name, since_date, until_date):
        """获取基础提交列表，命中时直接走缓存"""
        cache_key = self._get_base_commit_key(project_path, branch_name, since_date, until_date)
        cached = self._cache_get_commits(self.base_commits_cache, cache_key)
        if cached is not None:
            return cached

        commits = self.api.get_commits(project_path, since_date, until_date, branch_name)
        self._cache_set_commits(self.base_commits_cache, cache_key, commits)
        return self._clone_commit_list(commits)

    def _fill_commit_changes(self, project_path, commits):
        """补充提交涉及的文件变化"""
        for commit in commits:
            if commit.get('files_changed'):
                continue
            try:
                diff = self.api.get_commit_diff(project_path, commit['id'])
                files = []

                for item in diff:
                    if item.get('new_file'):
                        files.append(f"[新增] {item['new_path']}")
                    elif item.get('deleted_file'):
                        files.append(f"[删除] {item['old_path']}")
                    elif item.get('renamed_file'):
                        files.append(f"[重命名] {item['old_path']} -> {item['new_path']}")
                    else:
                        files.append(f"[修改] {item['new_path']}")

                commit['files_changed'] = '\n'.join(files) if files else '(无文件变化)'
            except Exception:
                commit['files_changed'] = '(获取失败)'

        return commits

    def _filter_commits_by_keywords(self, commits, keyword_text):
        """根据关键词筛选提交记录"""
        keywords = self._split_keywords(keyword_text)
        if not keywords:
            return commits

        filtered = []
        for commit in commits:
            searchable_text = '\n'.join([
                commit.get('title', ''),
                commit.get('message', ''),
                commit.get('author_name', ''),
                commit.get('files_changed', '')
            ]).lower()
            if all(keyword in searchable_text for keyword in keywords):
                filtered.append(commit)
        return filtered

    def _collect_commits(self, project_path, branch_name, since_date, until_date, author_filter="", keyword=""):
        """获取并筛选提交记录"""
        api = self.api
        commits = self._get_base_commits(project_path, branch_name, since_date, until_date)
        authors = {c["author_name"] for c in commits if c.get("author_name")}
        self.authors_found.emit(api, project_path, branch_name, authors)
        if not commits:
            return []

        hydrated_key = self._get_hydrated_commit_key(
            project_path, branch_name, since_date, until_date, author_filter
        )
        hydrated_commits = self._cache_get_commits(self.hydrated_commits_cache, hydrated_key)
        if hydrated_commits is None:
            if author_filter:
                commits = [commit for commit in commits if commit.get('author_name') == author_filter]
            if not commits:
                self._cache_set_commits(self.hydrated_commits_cache, hydrated_key, [])
                return []

            self._fill_commit_changes(project_path, commits)
            self._cache_set_commits(self.hydrated_commits_cache, hydrated_key, commits)
            hydrated_commits = self._clone_commit_list(commits)

        commits = hydrated_commits
        commits = self._filter_commits_by_keywords(commits, keyword)
        return commits

    def _format_commit_date(self, date_text):
        """格式化提交时间"""
        if not date_text:
            return ""
        try:
            dt = datetime.fromisoformat(date_text.replace("Z", "+00:00"))
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return date_text.replace("T", " ").replace("Z", "")

    def _format_commit_records(self, commits):
        """格式化提交记录文本"""
        lines = []
        for index, commit in enumerate(commits, 1):
            commit_id = commit.get('id', '') or commit.get('short_id', '')
            title = (commit.get('title') or '').strip() or '(无标题)'
            message = (commit.get('message') or '').strip() or '(无提交说明)'
            files_changed = commit.get('files_changed', '(无文件变化)')

            lines.append("=" * 80)
            lines.append(f"{index}. {title}")
            lines.append(f"提交者: {commit.get('author_name', '')}")
            lines.append(f"提交时间: {self._format_commit_date(commit.get('committed_date', ''))}")
            lines.append(f"Commit: {commit_id}")
            lines.append("提交说明:")
            lines.extend(message.splitlines())
            lines.append("文件变化:")
            lines.extend(files_changed.splitlines())
            lines.append("")

        return "\n".join(lines).strip()

    def _show_query_result_area(self):
        """显示查询结果区域"""
        self._update_result_area_height()

    def on_query(self):
        """查询日志并展示文本结果"""
        context = self._get_query_context()
        if not context:
            return

        self.add_recent_project(context['project_path'])
        self.add_recent_branch(context['project_path'], context['branch_name'])
        self.save_config()

        self._show_query_result_area()
        self.result_text.clear()
        self.result_text.setExtraSelections([])
        self.last_search_keyword = ""
        self.show_progress("正在查询 Git 提交记录...")
        self.main_buttons.disable()
        self.query_btn.setText("查询中...")

        thread = GitLabWorkerThread(
            self.do_query,
            context['project_path'],
            context['branch_name'],
            context['since_date'],
            context['until_date'],
            context['keyword'],
            context['author_filter']
        )
        thread.finished_signal.connect(self.on_query_finished)
        thread.error_signal.connect(self.on_query_error)
        thread.finished.connect(lambda: thread.deleteLater())
        self.thread_mgr.add("query", thread)
        thread.start()

    def do_query(self, project_path, branch_name, since_date, until_date, keyword, author_filter):
        """执行查询操作"""
        commits = self._collect_commits(
            project_path, branch_name, since_date, until_date, author_filter, keyword
        )
        if not commits:
            return None

        return {
            'count': len(commits),
            'content': self._format_commit_records(commits)
        }

    def on_query_finished(self, result):
        """查询完成"""
        self.main_buttons.enable()

        if result is None:
            self.result_text.setPlainText("")
            self.show_warning("没有找到符合条件的提交记录")
            return

        self._show_query_result_area()
        self.result_text.setPlainText(result['content'])
        self.last_search_keyword = ""
        cursor = self.result_text.textCursor()
        cursor.movePosition(QTextCursor.Start)
        self.result_text.setTextCursor(cursor)
        self.update_search_highlights()
        self._update_result_area_height()
        self.show_success(f"查询完成! 共 {result['count']} 条记录")

    def on_query_error(self, error):
        """查询失败"""
        self.main_buttons.enable()
        self.show_error(f"查询失败: {error}")

    def show_search_bar(self):
        """显示结果搜索栏"""
        self.search_bar.setVisible(True)
        self._update_result_area_height()
        self.search_input.setFocus(Qt.ShortcutFocusReason)
        self.search_input.selectAll()

    def hide_search_bar(self):
        """隐藏结果搜索栏"""
        self.search_bar.setVisible(False)
        self.search_input.clear()
        self.last_search_keyword = ""
        self.result_text.setExtraSelections([])
        self._update_result_area_height()
        self.result_text.setFocus(Qt.ShortcutFocusReason)

    def _find_in_result(self, backward=False):
        """在查询结果中查找关键字"""
        keyword = self.search_input.text().strip()
        if not keyword:
            self.show_warning("请输入搜索关键字")
            return False

        if keyword != self.last_search_keyword:
            self.last_search_keyword = keyword
            cursor = self.result_text.textCursor()
            cursor.movePosition(QTextCursor.End if backward else QTextCursor.Start)
            self.result_text.setTextCursor(cursor)

        flags = QTextDocument.FindBackward if backward else QTextDocument.FindFlags()
        found = self.result_text.find(keyword, flags)
        if found:
            self.update_search_highlights()
            return True

        cursor = self.result_text.textCursor()
        cursor.movePosition(QTextCursor.End if backward else QTextCursor.Start)
        self.result_text.setTextCursor(cursor)
        found = self.result_text.find(keyword, flags)
        if not found:
            self.show_info(f"未找到：{keyword}")
        self.update_search_highlights()
        return found

    def find_next_in_result(self):
        """查找下一条"""
        self._find_in_result(backward=False)

    def find_previous_in_result(self):
        """查找上一条"""
        self._find_in_result(backward=True)

    def on_export(self):
        """导出日志"""
        context = self._get_query_context(require_save_dir=True)
        if not context:
            return
        
        # 生成文件名
        filename = (
            f"gitlog_{context['project_path'].replace('/', '_')}_{context['branch_name']}_"
            f"{context['since_date']}_to_{context['until_date']}.xlsx"
        )
        save_path = os.path.join(context['save_dir'], filename)
        
        # 如果文件已存在，添加序号
        counter = 1
        base_path = save_path[:-5]
        while os.path.exists(save_path):
            save_path = f"{base_path}_{counter}.xlsx"
            counter += 1
        
        # 保存最近使用记录
        self.add_recent_project(context['project_path'])
        self.add_recent_branch(context['project_path'], context['branch_name'])
        self.save_config()
        
        self.show_progress("开始导出日志...")
        self.main_buttons.disable()
        self.export_btn.setText("导出中...")
        
        thread = GitLabWorkerThread(
            self.do_export,
            context['project_path'],
            context['branch_name'],
            context['since_date'],
            context['until_date'],
            context['keyword'],
            context['author_filter'],
            save_path
        )
        thread.finished_signal.connect(self.on_export_finished)
        thread.error_signal.connect(self.on_export_error)
        thread.progress_signal.connect(lambda msg: self.show_progress(msg))
        thread.finished.connect(lambda: thread.deleteLater())
        self.thread_mgr.add("export", thread)
        thread.start()
    
    def do_export(self, project_path, branch_name, since_date, until_date, keyword, author_filter, save_path):
        """执行导出操作"""
        commits = self._collect_commits(
            project_path, branch_name, since_date, until_date, author_filter, keyword
        )
        if not commits:
            return None

        # 创建 Excel 文件
        create_gitlab_xlsx(commits, save_path, keyword)
        
        return {'count': len(commits), 'file': save_path}
    
    def on_export_finished(self, result):
        """导出完成"""
        self.main_buttons.enable()
        
        if result is None:
            self.show_warning("没有找到符合条件的提交记录")
        else:
            filename = os.path.basename(result['file'])
            self.show_success(f"导出完成! 共 {result['count']} 条记录，文件: {filename}")
    
    def on_export_error(self, error):
        """导出失败"""
        self.main_buttons.enable()
        self.show_error(f"导出失败: {error}")
    
    def add_recent_project(self, project_path):
        """添加最近使用的项目"""
        if project_path in self.recent_projects:
            self.recent_projects.remove(project_path)
        self.recent_projects.insert(0, project_path)
        self.recent_projects = self.recent_projects[:6]
    
    def add_recent_branch(self, project_path, branch_name):
        """添加最近使用的分支"""
        if project_path not in self.recent_branches:
            self.recent_branches[project_path] = []
        
        branches = self.recent_branches[project_path]
        if branch_name in branches:
            branches.remove(branch_name)
        branches.insert(0, branch_name)
        self.recent_branches[project_path] = branches[:6]
    
    def on_page_show(self):
        """页面显示时"""
        self.tabs.setCurrentWidget(self.version_page)
        self.show_info("GIT日志页面")
    
    def load_config(self):
        """加载配置"""
        reg_key = None
        try:
            # 从注册表加载 GitLab 配置
            import winreg
            reg_key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\TPQueryTool\GitLab",
                0,
                winreg.KEY_READ
            )
            
            try:
                self.gitlab_server, _ = winreg.QueryValueEx(reg_key, "server")
                self.server_input.setText(self.gitlab_server)
            except (WindowsError, FileNotFoundError):
                pass
            
            try:
                import base64
                token_encoded, _ = winreg.QueryValueEx(reg_key, "token")
                self.gitlab_token = base64.b64decode(token_encoded.encode()).decode()
                self.token_input.setText(self.gitlab_token)
            except (WindowsError, FileNotFoundError, ValueError, UnicodeDecodeError):
                pass
            
            try:
                self.save_path, _ = winreg.QueryValueEx(reg_key, "save_path")
                self.path_input.setText(self.save_path)
            except (WindowsError, FileNotFoundError):
                pass
            
            try:
                import json
                recent_projects_str, _ = winreg.QueryValueEx(reg_key, "recent_projects")
                self.recent_projects = json.loads(recent_projects_str) if recent_projects_str else []
            except (WindowsError, FileNotFoundError, json.JSONDecodeError):
                pass
            
            try:
                import json
                recent_branches_str, _ = winreg.QueryValueEx(reg_key, "recent_branches")
                self.recent_branches = json.loads(recent_branches_str) if recent_branches_str else {}
            except (WindowsError, FileNotFoundError, json.JSONDecodeError):
                pass
            
        except (WindowsError, FileNotFoundError, OSError):
            pass
        finally:
            if reg_key:
                try:
                    winreg.CloseKey(reg_key)
                except Exception as e:
                    from query_tool.utils.logger import logger
                    logger.debug(f"关闭注册表键失败: {e}")
    
    def save_config(self):
        """保存配置"""
        reg_key = None
        try:
            import winreg
            import base64
            import json
            from query_tool.utils.logger import logger
            
            reg_key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\TPQueryTool\GitLab")
            
            # 保存服务器地址
            server = self.server_input.text().strip()
            if server:
                winreg.SetValueEx(reg_key, "server", 0, winreg.REG_SZ, server)
            
            # 保存 Token（加密）
            token = self.token_input.text().strip()
            if token:
                token_encoded = base64.b64encode(token.encode()).decode()
                winreg.SetValueEx(reg_key, "token", 0, winreg.REG_SZ, token_encoded)
            
            # 保存路径
            if self.save_path:
                winreg.SetValueEx(reg_key, "save_path", 0, winreg.REG_SZ, self.save_path)
            
            # 保存最近项目
            recent_projects_str = json.dumps(self.recent_projects[:6])
            winreg.SetValueEx(reg_key, "recent_projects", 0, winreg.REG_SZ, recent_projects_str)
            
            # 保存最近分支
            recent_branches_str = json.dumps(self.recent_branches)
            winreg.SetValueEx(reg_key, "recent_branches", 0, winreg.REG_SZ, recent_branches_str)
            
        except (WindowsError, OSError) as e:
            from query_tool.utils.logger import logger
            logger.error(f"保存配置失败: {e}")
        finally:
            if reg_key:
                try:
                    winreg.CloseKey(reg_key)
                except Exception as e:
                    from query_tool.utils.logger import logger
                    logger.debug(f"关闭注册表键失败: {e}")
    
    def cleanup(self):
        """清理资源"""
        self._cancel_author_request()
        self.thread_mgr.stop_all()

    def fast_cleanup(self):
        """更新重启时快速结束后台线程。"""
        self._cancel_author_request()
        self.thread_mgr.stop_all(wait_ms=300, force=True)

    def refresh_theme(self):
        """刷新页签和查询控件的主题样式。"""
        self.tabs.setStyleSheet(StyleManager.get_TAB_WIDGET())
        self.version_page.refresh_theme()
        inactive = StyleManager.get_COMBO_LINE_EDIT_INACTIVE()
        active = StyleManager.get_COMBO_LINE_EDIT_ACTIVE()
        if hasattr(self, 'project_combo') and self.project_combo.lineEdit():
            style = active if self.is_connected else inactive
            self.project_combo.lineEdit().setStyleSheet(style)
        if hasattr(self, 'author_combo') and self.author_combo.lineEdit():
            style = active if self.is_connected else inactive
            self.author_combo.lineEdit().setStyleSheet(style)
        if hasattr(self, 'branch_combo') and self.branch_combo.lineEdit():
            style = active if self.is_connected else inactive
            self.branch_combo.lineEdit().setStyleSheet(style)
        if hasattr(self, 'result_text'):
            self.result_text.setStyleSheet(StyleManager.get_PLAINTEXT_EDIT_TABLE())

