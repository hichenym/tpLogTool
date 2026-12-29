"""
设备状态查询页面
提供设备信息查询、唤醒、导出等功能
"""
import os
from datetime import datetime
from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTableWidget,
    QTableWidgetItem, QHeaderView, QCheckBox, QSplitter, QFrame,
    QFileDialog, QMessageBox, QWidget, QComboBox, QSizePolicy, QStyledItemDelegate, QStyleOptionViewItem, QStyle
)
from PyQt5.QtCore import Qt, QSize, QTimer
from PyQt5.QtGui import QIcon, QColor, QPalette, QBrush

from .base_page import BasePage
from .page_registry import register_page
from query_tool.utils import (
    ButtonManager, MessageManager, ThreadManager, StyleManager, TableHelper,
    get_account_config, config_manager, DeviceQuery, check_device_online
)
from query_tool.utils.theme_manager import t, theme_manager
from query_tool.utils.runtime_credential_cache import get_shared_device_query
from query_tool.utils.workers import QueryThread, WakeThread
from query_tool.utils.device_operation_events import device_operation_events
from query_tool.widgets import PlainTextEdit, ClickableLineEdit, show_question_box, prompt_configure_account


ACCESS_NODE_COLUMN = 6
VERSION_COLUMN = 7
ONLINE_STATUS_COLUMN = 8
LAST_HEARTBEAT_COLUMN = 9


class DeviceStatusDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        status, separator, _ = (index.data() or '').partition(' (')
        if not separator:
            return super().paint(painter, option, index)

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style()
        rect = style.subElementRect(QStyle.SE_ItemViewItemText, opt, opt.widget)
        margin = style.pixelMetric(QStyle.PM_FocusFrameHMargin, opt, opt.widget) + 1
        rect.adjust(margin, 0, -margin, 0)
        text = opt.fontMetrics.elidedText(opt.text, opt.textElideMode, max(0, rect.width()))
        opt.text = ''
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)

        prefix = text[:min(len(status), len(text))]
        painter.save()
        painter.setClipRect(rect, Qt.IntersectClip)
        painter.setFont(opt.font)
        painter.setPen(QBrush(index.data(Qt.ForegroundRole)).color())
        painter.drawText(rect, Qt.AlignLeft | Qt.AlignVCenter, prefix)
        rect.setLeft(rect.left() + opt.fontMetrics.horizontalAdvance(prefix))
        role = QPalette.HighlightedText if opt.state & QStyle.State_Selected else QPalette.Text
        battery = index.data(Qt.UserRole)
        default_color = option.palette.color(role)
        suffix = text[len(prefix):]
        painter.setPen(default_color)
        if battery is not None and battery <= 15:
            # Draw only the numeric percentage in red, including when the cell is elided.
            start = suffix.find('(') + 1
            end = start
            while end < len(suffix) and suffix[end] in '0123456789.%':
                end += 1
            for part, color in ((suffix[:start], default_color), (suffix[start:end], Qt.red),
                                (suffix[end:], default_color)):
                painter.setPen(color)
                painter.drawText(rect, Qt.AlignLeft | Qt.AlignVCenter, part)
                rect.setLeft(rect.left() + opt.fontMetrics.horizontalAdvance(part))
        else:
            painter.drawText(rect, Qt.AlignLeft | Qt.AlignVCenter, suffix)
        painter.restore()


class NoWheelComboBox(QComboBox):
    """禁用鼠标滚轮切换的下拉框"""
    def wheelEvent(self, event):
        """禁用鼠标滚轮事件"""
        event.ignore()


@register_page("设备", order=1, icon=":/icons/system/device.png")
class DeviceStatusPage(BasePage):
    """设备状态查询页面"""
    ACCOUNT_QUERY_TYPES = [
        ("手机号", "mobile"),
        ("ID", "id"),
        ("用户名", "username"),
        ("邮箱", "email"),
    ]
    STATUS_FILTER_OPTIONS = ("全部", "在线", "离线")
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.page_name = "设备"
        
        # 管理器
        self.btn_manager = ButtonManager()
        self.thread_mgr = ThreadManager()
        self._refreshing_device_sns = set()
        from query_tool.utils.device_query_process import DeviceQueryProcess

        self._lookup_process = DeviceQueryProcess(self)
        self._lookup_process.result_event.connect(self._on_lookup_event)
        self._lookup_process.query_finished.connect(self._on_lookup_finished)
        self._lookup_kind = None
        self._lookup_cancelled = False
        self._lookup_outcome = None
        
        # 线程数设置
        self.thread_count = 40  # 默认线程数改为 40
        self.thread_count_combo = None  # 线程数下拉框
        
        # 数据
        self.query_results = {}
        self.query_input_type = None
        self.query_input_list = []
        self.export_path = ""
        self.total_count = 0
        self.online_count = 0
        self.offline_count = 0
        
        # 账号查询相关
        self.phone_query_results = []
        
        # 筛选相关
        self.all_models = set()  # 所有型号
        self.all_versions = set()  # 所有版本
        self.current_sn_filter = ""  # 当前SN筛选
        self.current_model_filter = None  # 当前型号筛选
        self.current_status_filter = None  # 当前状态筛选
        self.current_version_filter = None  # 当前版本筛选
        self.filtered_results = {}  # 存储过滤后的结果
        self.display_row_to_original = {}  # 映射显示行号到原始行号
        
        # 保存原始的 SN/ID 输入框内容
        self.original_sn_text = ""
        self.original_id_text = ""
        self.original_sn_list = []  # 原始 SN 列表
        self.original_id_list = []  # 原始 ID 列表
        
        # 列宽管理
        self.column_width_ratios = {}
        self.resize_timer = None
        self._splitter_ratio_initialized = False
        self._splitter_ratio_pending = False
        self._splitter_user_resized = False
        self._applying_splitter_ratio = False
        
        # 缓存的 DeviceQuery 对象
        self._device_query = None
        self._device_query_env = None
        self._device_query_username = None
        self._device_query_password = None
        self._device_query_timestamp = None  # 记录创建时间
        
        self.init_ui()
        device_operation_events.status_changed.connect(
            self.on_device_operation_status_changed,
            Qt.QueuedConnection,
        )
    
    def ensure_device_query(self, env, username, password):
        """
        确保 DeviceQuery 对象已初始化（使用缓存）
        如果凭证相同，则复用已有对象；否则创建新对象
        Token 超过 90 分钟时主动重建对象，避免 2 小时后 Token 过期导致 401
        """
        self._device_query = get_shared_device_query(env, username, password)
        self._device_query_env = env
        self._device_query_username = username
        self._device_query_password = password
        return self._device_query
    
    def init_ui(self):
        """初始化UI"""
        page_layout = QVBoxLayout(self)
        page_layout.setContentsMargins(5, 5, 5, 5)
        page_layout.setSpacing(8)

        # 使用QSplitter实现可拖拽调整高度
        splitter = QSplitter(Qt.Vertical)
        self._splitter = splitter  # 保存引用供主题刷新使用
        StyleManager.apply_to_widget(splitter, "SPLITTER")
        splitter.setChildrenCollapsible(True)
        splitter.splitterMoved.connect(self.on_splitter_moved)
        
        # 设置分割线样式：增加上下边距，使用柔和的颜色提示可拖动
        splitter.setHandleWidth(1)
        splitter.setStyleSheet(f"""
            QSplitter::handle {{
                background-color: {t('border_hover')};
                margin: 6px 0px;
            }}
            QSplitter::handle:hover {{
                background-color: {t('text_hint')};
            }}
            QSplitter::handle:pressed {{
                background-color: {t('text_secondary')};
            }}
        """)
        
        # 顶部查询区
        top_widget = self.create_query_group()
        self._query_widget = top_widget
        
        # 底部结果与导出区
        bottom_widget = self.create_result_group()
        top_widget.setMinimumHeight(0)
        bottom_widget.setMinimumHeight(0)
        top_widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bottom_widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        
        splitter.addWidget(top_widget)
        splitter.addWidget(bottom_widget)
        splitter.setCollapsible(0, True)
        splitter.setCollapsible(1, True)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 6)
        
        page_layout.addWidget(splitter)
    
    def create_query_group(self):
        """创建设备查询分组"""
        from PyQt5.QtWidgets import QGroupBox

        group = QGroupBox("查询")
        group_layout = QVBoxLayout(group)
        group_layout.setContentsMargins(8, 8, 8, 6)
        group_layout.setSpacing(6)

        side_width = 135
        control_width = side_width
        control_height = 28
        side_spacing = 6
        side_content_height = control_height * 3 + side_spacing * 2

        content_layout = QHBoxLayout()
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(8)

        # ===== 左侧账号查询区 =====
        left_widget = QWidget()
        left_widget.setFixedWidth(side_width)
        left_widget.setFixedHeight(side_content_height)
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(side_spacing)

        self.account_type_combo = NoWheelComboBox()
        for label, value in self.ACCOUNT_QUERY_TYPES:
            self.account_type_combo.addItem(label, value)
        self.account_type_combo.setCurrentIndex(0)
        self.account_type_combo.setFixedWidth(control_width)
        self.account_type_combo.setFixedHeight(control_height)
        self.account_type_combo.currentIndexChanged.connect(self.on_account_query_type_changed)

        self.phone_input = NoWheelComboBox()
        self.phone_input.setEditable(True)
        self.phone_input.setInsertPolicy(QComboBox.NoInsert)
        self.phone_input.setFocusPolicy(Qt.StrongFocus)
        self.phone_input.lineEdit().setPlaceholderText("请输入账号...")
        self.phone_input.setFixedWidth(control_width)
        self.phone_input.setFixedHeight(control_height)

        self.phone_query_btn = QPushButton("账号查询")
        self.phone_query_btn.setIcon(QIcon(":/icons/common/search.png"))
        self.phone_query_btn.setIconSize(QSize(16, 16))
        self.phone_query_btn.setFixedSize(control_width, control_height)
        self.phone_query_btn.clicked.connect(self.on_phone_query)

        left_layout.addStretch()
        left_layout.addWidget(self.account_type_combo)
        left_layout.addWidget(self.phone_input)
        left_layout.addWidget(self.phone_query_btn, 0, Qt.AlignHCenter)
        left_layout.addStretch()

        # ===== 中间 SN/ID 输入区 =====
        center_widget = QWidget()
        center_layout = QHBoxLayout(center_widget)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(8)

        sn_widget = QWidget()
        sn_widget.setFixedHeight(side_content_height)
        sn_layout = QVBoxLayout(sn_widget)
        sn_layout.setContentsMargins(0, 0, 0, 0)
        sn_layout.setSpacing(4)
        sn_label = QLabel("输入SN（每行一个）")
        sn_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        label_height = sn_label.sizeHint().height()
        text_edit_height = max(24, side_content_height - label_height - sn_layout.spacing())

        self.sn_input = PlainTextEdit()
        self.sn_input.setFixedHeight(text_edit_height)
        self.sn_input.setPlaceholderText("")
        self.sn_input.selectionChanged.connect(self.on_text_selection_changed)
        self.sn_input.setStyleSheet(StyleManager.get_PLAINTEXT_EDIT_TABLE())
        self.sn_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        sn_layout.addWidget(sn_label)
        sn_layout.addWidget(self.sn_input, 1)

        id_widget = QWidget()
        id_widget.setFixedHeight(side_content_height)
        id_layout = QVBoxLayout(id_widget)
        id_layout.setContentsMargins(0, 0, 0, 0)
        id_layout.setSpacing(4)
        id_label = QLabel("输入ID（每行一个）")
        id_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        self.id_input = PlainTextEdit()
        self.id_input.setFixedHeight(text_edit_height)
        self.id_input.setPlaceholderText("")
        self.id_input.selectionChanged.connect(self.on_text_selection_changed)
        self.id_input.setStyleSheet(StyleManager.get_PLAINTEXT_EDIT_TABLE())
        self.id_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        id_layout.addWidget(id_label)
        id_layout.addWidget(self.id_input, 1)

        separator1 = QFrame()
        separator1.setFrameShape(QFrame.VLine)
        separator1.setFrameShadow(QFrame.Plain)
        separator1.setFixedWidth(1)
        separator1.setStyleSheet(f"QFrame {{ background-color: {t('border')}; border: none; }}")
        self._separator1 = separator1

        center_layout.addWidget(sn_widget, 1)
        center_layout.addWidget(separator1)
        center_layout.addWidget(id_widget, 1)

        # ===== 右侧设备查询操作区 =====
        right_widget = QWidget()
        right_widget.setFixedWidth(side_width)
        right_widget.setFixedHeight(side_content_height)
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(side_spacing)

        self.on_account_query_type_changed()

        self.thread_count_combo = NoWheelComboBox()
        for i in range(10, 71, 10):
            self.thread_count_combo.addItem(str(i))
        self.thread_count_combo.setCurrentText("40")
        self.thread_count_combo.setFixedHeight(control_height)
        self.thread_count_combo.setFixedWidth(control_width)
        self.thread_count_combo.currentTextChanged.connect(self.on_thread_count_changed)

        self.query_btn = QPushButton("设备查询")
        self.query_btn.setIcon(QIcon(":/icons/common/search.png"))
        self.query_btn.setIconSize(QSize(16, 16))
        self.query_btn.setFixedSize(control_width, control_height)
        self.query_btn.clicked.connect(self.on_query)

        self.clear_btn = QPushButton("清空结果")
        self.clear_btn.setIcon(QIcon(":/icons/common/clean.png"))
        self.clear_btn.setIconSize(QSize(16, 16))
        self.clear_btn.setFixedSize(control_width, control_height)
        self.clear_btn.clicked.connect(self.on_clear)

        right_layout.addStretch()
        right_layout.addWidget(self.thread_count_combo, 0, Qt.AlignHCenter)
        right_layout.addWidget(self.clear_btn, 0, Qt.AlignHCenter)
        right_layout.addWidget(self.query_btn, 0, Qt.AlignHCenter)
        right_layout.addStretch()

        separator2 = QFrame()
        separator2.setFrameShape(QFrame.VLine)
        separator2.setFrameShadow(QFrame.Plain)
        separator2.setFixedWidth(1)
        separator2.setStyleSheet(f"QFrame {{ background-color: {t('border')}; border: none; }}")
        self._separator2 = separator2

        separator3 = QFrame()
        separator3.setFrameShape(QFrame.VLine)
        separator3.setFrameShadow(QFrame.Plain)
        separator3.setFixedWidth(1)
        separator3.setStyleSheet(f"QFrame {{ background-color: {t('border')}; border: none; }}")
        self._separator3 = separator3

        content_layout.addWidget(left_widget)
        content_layout.addWidget(separator2)
        content_layout.addWidget(center_widget, 1)
        content_layout.addWidget(separator3)
        content_layout.addWidget(right_widget)
        group_layout.addLayout(content_layout)
        group.setFixedHeight(group.sizeHint().height())

        return group
    
    def create_result_group(self):
        """创建查询结果与导出分组"""
        from PyQt5.QtWidgets import QGroupBox, QLineEdit
        
        group = QGroupBox("结果")
        group_layout = QVBoxLayout(group)
        group_layout.setContentsMargins(8, 10, 8, 8)
        group_layout.setSpacing(4)
        
        # ===== 筛选条件区 =====
        filter_frame = QFrame()
        self._apply_plain_result_toolbar_style(filter_frame)
        self._filter_frame = filter_frame
        filter_frame.setFixedHeight(34)
        filter_layout = QHBoxLayout(filter_frame)  # 改为水平布局，单行显示
        filter_layout.setContentsMargins(2, 2, 2, 2)
        filter_layout.setSpacing(8)
        
        # SN筛选
        sn_filter_label = QLabel("SN:")
        sn_filter_label.setFixedWidth(30)
        sn_filter_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        sn_filter_label.setStyleSheet("border: none;")  # 去掉边框
        self.sn_filter_input = QLineEdit()
        self.sn_filter_input.setFixedHeight(28)
        self.sn_filter_input.setPlaceholderText("输入SN筛选...")
        self.sn_filter_input.textChanged.connect(self.on_filter_changed)
        self.sn_filter_input.setStyleSheet(StyleManager.get_READONLY_INPUT())
        
        # 型号筛选
        model_filter_label = QLabel("型号:")
        model_filter_label.setFixedWidth(40)
        model_filter_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        model_filter_label.setStyleSheet("border: none;")  # 去掉边框
        self.model_combo = NoWheelComboBox()
        self.model_combo.setFixedHeight(28)
        self.model_combo.addItem("全部")
        self.model_combo.setEnabled(False)
        self.model_combo.currentTextChanged.connect(self.on_filter_changed)

        # 状态筛选
        status_filter_label = QLabel("状态:")
        status_filter_label.setFixedWidth(40)
        status_filter_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        status_filter_label.setStyleSheet("border: none;")  # 去掉边框
        self.status_combo = NoWheelComboBox()
        self.status_combo.setFixedHeight(28)
        for status in self.STATUS_FILTER_OPTIONS:
            self.status_combo.addItem(status)
        self.status_combo.setEnabled(False)
        self.status_combo.currentTextChanged.connect(self.on_filter_changed)

        # 版本筛选
        version_filter_label = QLabel("版本:")
        version_filter_label.setFixedWidth(40)
        version_filter_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        version_filter_label.setStyleSheet("border: none;")  # 去掉边框
        self.version_combo = NoWheelComboBox()
        self.version_combo.setFixedHeight(28)
        self.version_combo.addItem("全部")
        self.version_combo.setEnabled(False)
        self.version_combo.currentTextChanged.connect(self.on_filter_changed)
        
        # 数量显示
        self.match_count_label = QLabel("数量: 0 / 0")
        self.match_count_label.setStyleSheet(f"color: {t('text_primary')}; font-size: 12px; border: none;")
        
        # 按比例分配筛选控件宽度
        filter_layout.addWidget(sn_filter_label)
        filter_layout.addWidget(self.sn_filter_input, 1)
        filter_layout.addSpacing(10)
        filter_layout.addWidget(model_filter_label)
        filter_layout.addWidget(self.model_combo, 1)
        filter_layout.addSpacing(10)
        filter_layout.addWidget(status_filter_label)
        filter_layout.addWidget(self.status_combo, 1)
        filter_layout.addSpacing(10)
        filter_layout.addWidget(version_filter_label)
        filter_layout.addWidget(self.version_combo, 2)
        filter_layout.addSpacing(20)
        filter_layout.addWidget(self.match_count_label)
        
        group_layout.addWidget(filter_frame)
        
        # ===== 批量操作区 =====
        batch_frame = QFrame()
        self._apply_plain_result_toolbar_style(batch_frame)
        self._batch_frame = batch_frame
        batch_frame.setFixedHeight(34)
        batch_layout = QHBoxLayout(batch_frame)
        batch_layout.setContentsMargins(2, 2, 2, 2)
        batch_layout.setSpacing(8)
        
        self.select_all_checkbox = QCheckBox("全选")
        self.select_all_checkbox.stateChanged.connect(self.on_select_all)
        self.select_all_checkbox.setEnabled(False)  # 初始禁用
        
        self.batch_wake_btn = QPushButton("批量唤醒")
        self.batch_wake_btn.setIcon(QIcon(":/icons/device/werk_up_all.png"))
        self.batch_wake_btn.setIconSize(QSize(16, 16))
        self.batch_wake_btn.setFixedSize(100, 28)
        self.batch_wake_btn.clicked.connect(self.on_batch_wake)
        self.batch_wake_btn.setEnabled(False)  # 初始禁用
        
        # 预留的批量操作按钮
        self.batch_reboot_btn = QPushButton("批量重启")
        self.batch_reboot_btn.setIcon(QIcon(":/icons/device/reboot.png"))
        self.batch_reboot_btn.setIconSize(QSize(16, 16))
        self.batch_reboot_btn.setFixedSize(100, 28)
        self.batch_reboot_btn.setEnabled(False)
        self.batch_reboot_btn.clicked.connect(self.on_batch_reboot)
        
        self.batch_upgrade_btn = QPushButton("批量升级")
        self.batch_upgrade_btn.setIcon(QIcon(":/icons/device/upgrade.png"))
        self.batch_upgrade_btn.setIconSize(QSize(16, 16))
        self.batch_upgrade_btn.setFixedSize(100, 28)
        self.batch_upgrade_btn.setEnabled(False)
        self.batch_upgrade_btn.clicked.connect(self.on_batch_upgrade)

        self.upgrade_stress_btn = QPushButton("升级压测")
        self.upgrade_stress_btn.setIcon(QIcon(":/icons/device/updata_test.png"))
        self.upgrade_stress_btn.setIconSize(QSize(16, 16))
        self.upgrade_stress_btn.setFixedSize(100, 28)
        self.upgrade_stress_btn.setEnabled(False)
        self.upgrade_stress_btn.clicked.connect(self.on_upgrade_stress)
        
        self.batch_collect_btn = QPushButton("批量采集")
        self.batch_collect_btn.setIcon(QIcon(":/icons/device/collect.png"))
        self.batch_collect_btn.setIconSize(QSize(16, 16))
        self.batch_collect_btn.setFixedSize(100, 28)
        self.batch_collect_btn.setEnabled(False)
        self.batch_collect_btn.clicked.connect(self.on_batch_collect)

        self.batch_debug_btn = QPushButton("批量登录")
        self.batch_debug_btn.setIcon(QIcon(":/icons/common/connect.png"))
        self.batch_debug_btn.setIconSize(QSize(16, 16))
        self.batch_debug_btn.setFixedSize(100, 28)
        self.batch_debug_btn.setEnabled(False)
        self.batch_debug_btn.clicked.connect(self.on_batch_debug)
        
        # 提示文本
        result_tip = QLabel("提示: 双击单元格可复制内容，右击设备行展开操作")
        result_tip.setStyleSheet(f"color: {t('text_hint')}; font-size: 11px; border: none;")
        
        batch_layout.addWidget(self.select_all_checkbox)
        batch_layout.addWidget(self.batch_wake_btn)
        batch_layout.addWidget(self.batch_reboot_btn)
        batch_layout.addWidget(self.batch_upgrade_btn)
        batch_layout.addWidget(self.batch_collect_btn)
        batch_layout.addWidget(self.batch_debug_btn)
        batch_layout.addWidget(self.upgrade_stress_btn)
        batch_layout.addStretch()
        batch_layout.addWidget(result_tip)  # 添加提示到右侧
        group_layout.addWidget(batch_frame)

        # ===== 结果表格 =====
        self.result_table = QTableWidget()
        headers = ["选择", "设备名称", "型号", "SN", "ID", "密码", "接入节点", "版本号", "状态", "最后心跳"]
        self.result_table.setColumnCount(len(headers))
        self.result_table.setItemDelegateForColumn(ONLINE_STATUS_COLUMN, DeviceStatusDelegate(self.result_table))
        self.result_table.setHorizontalHeaderLabels(headers)
        self.result_table.setFocusPolicy(Qt.StrongFocus)
        self.result_table.setSelectionMode(QTableWidget.SingleSelection)
        self.result_table.setSelectionBehavior(QTableWidget.SelectRows)  # 改为选择整行
        self.result_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.result_table.setShowGrid(True)
        self.result_table.setFrameShape(QTableWidget.NoFrame)
        StyleManager.apply_to_widget(self.result_table, "TABLE")
        
        # 启用右键菜单
        self.result_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.result_table.customContextMenuRequested.connect(self.on_context_menu)
        
        # 设置列宽
        header = self.result_table.horizontalHeader()
        header.setMinimumSectionSize(50)
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        for col in range(1, self.result_table.columnCount()):
            header.setSectionResizeMode(col, QHeaderView.Interactive)
        
        # 设置初始列宽（根据内容调整）
        self.result_table.setColumnWidth(0, 50)  # 选择
        self.column_width_ratios = {
            1: 100, 2: 80, 3: 140, 4: 100, 5: 80,
            ACCESS_NODE_COLUMN: 165,
            VERSION_COLUMN: 100,
            ONLINE_STATUS_COLUMN: 106,
            LAST_HEARTBEAT_COLUMN: 150,
        }
        for column, width in self.column_width_ratios.items():
            self.result_table.setColumnWidth(column, width)
        
        # 连接列宽变化事件
        header.sectionResized.connect(self.on_column_resized)
        
        # 连接双击复制事件
        self.result_table.cellDoubleClicked.connect(self.on_cell_double_clicked)
        
        # 连接单击事件
        self.result_table.cellClicked.connect(self.on_cell_clicked)
        
        self.result_table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.result_table.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        group_layout.addWidget(self.result_table)
        
        # ===== 导出区域（带边框） =====
        export_frame = QFrame()
        self._apply_plain_result_toolbar_style(export_frame)
        self._export_frame = export_frame
        export_frame.setFixedHeight(38)
        export_layout = QHBoxLayout(export_frame)
        export_layout.setContentsMargins(4, 4, 4, 4)
        export_layout.setSpacing(8)
        
        export_label = QLabel("保存位置:")
        export_label.setFixedWidth(60)
        export_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        export_label.setStyleSheet("border: none;")  # 去掉边框
        
        self.export_path_input = ClickableLineEdit()
        self.export_path_input.setPlaceholderText("点击导出按钮选择保存位置（双击可打开目录）...")
        self.export_path_input.setReadOnly(True)
        self.export_path_input.setFocusPolicy(Qt.NoFocus)
        self.export_path_input.setFixedHeight(28)
        self.export_path_input.setStyleSheet(StyleManager.get_READONLY_INPUT())
        
        self.export_btn = QPushButton("导出CSV")
        self.export_btn.setIcon(QIcon(":/icons/common/export.png"))
        self.export_btn.setIconSize(QSize(16, 16))
        self.export_btn.setFixedSize(100, 28)
        self.export_btn.clicked.connect(self.on_export_csv)
        
        self.export_json_btn = QPushButton("导出JSON")
        self.export_json_btn.setIcon(QIcon(":/icons/common/export.png"))
        self.export_json_btn.setIconSize(QSize(16, 16))
        self.export_json_btn.setFixedSize(100, 28)
        self.export_json_btn.clicked.connect(self.on_export_json)
        
        export_layout.addWidget(export_label)
        export_layout.addWidget(self.export_path_input, 1)
        export_layout.addWidget(self.export_btn)
        export_layout.addWidget(self.export_json_btn)
        group_layout.addWidget(export_frame)
        
        # 创建按钮组
        self.main_buttons = self.btn_manager.create_group("main")
        self.main_buttons.add(
            self.query_btn, self.clear_btn, self.phone_query_btn, self.batch_wake_btn,
            self.batch_reboot_btn, self.batch_upgrade_btn, self.batch_collect_btn, 
            self.upgrade_stress_btn,
            self.select_all_checkbox, self.export_btn, self.export_json_btn
        )
        
        return group

    def create_status_item(self, text, color, device=None):
        """创建状态项，颜色不受选中状态影响"""
        item = QTableWidgetItem(text)
        battery = (device or {}).get('battery')
        if text in ("在线", "离线") and type(battery) in (int, float):
            item.setText(f"{text} ({battery}%)")
            item.setData(Qt.UserRole, battery)
        # 使用 setData 设置前景色，这样选中时颜色不会改变
        item.setData(Qt.ForegroundRole, QColor(color) if isinstance(color, str) else color)
        return item

    def on_device_operation_status_changed(self, sn, operation_id, status, result):
        """Apply a command progress event to the visible device row on the UI thread."""
        if not device_operation_events.is_current(sn, operation_id):
            return

        updated = False
        for row in range(self.result_table.rowCount()):
            sn_item = self.result_table.item(row, 3)
            if not sn_item or sn_item.text().strip().upper() != sn:
                continue

            if status == "在线":
                status_item = self.create_status_item(
                    status, QColor(Qt.green), self._get_row_query_item(row),
                )
            elif result == "failure":
                status_item = self.create_status_item(status, QColor(Qt.red))
            elif result == "success":
                status_item = self.create_status_item(status, QColor(Qt.green))
            else:
                status_item = self.create_status_item(status, QColor(t("text_primary")))
            self.result_table.setItem(row, ONLINE_STATUS_COLUMN, status_item)
            updated = True

        if updated and status in ("在线", "唤醒失败", "设备离线", "下发成功", "下发失败"):
            if self._has_active_filters():
                self.update_filtered_status_summary()
            else:
                self.update_device_status_summary()

    def _apply_plain_result_toolbar_style(self, frame):
        """结果区顶部工具行不显示外层边框，尽量给表格留更多空间。"""
        frame.setFrameShape(QFrame.NoFrame)
        frame.setFrameShadow(QFrame.Plain)
        frame.setStyleSheet("QFrame { border: none; background: transparent; }")
    
    def on_page_show(self):
        """页面显示时"""
        self.schedule_initial_splitter_ratio()
        self.show_info("设备页面")
        # 调整表格列宽以适应当前窗口
        self.adjust_table_columns()

    def schedule_initial_splitter_ratio(self):
        """在页面真实完成布局后应用首屏上下分区比例。"""
        if self._splitter_user_resized or self._splitter_ratio_pending:
            return
        self._splitter_ratio_pending = True
        QTimer.singleShot(0, self.apply_initial_splitter_ratio)

    def apply_initial_splitter_ratio(self):
        """首屏显示时设置上下区域初始比例，后续保留用户拖拽结果。"""
        self._splitter_ratio_pending = False
        if self._splitter_user_resized or not hasattr(self, '_splitter'):
            return

        splitter_height = self._splitter.height()
        if splitter_height <= 0 or not self.isVisible():
            self.schedule_initial_splitter_ratio()
            return

        query_hint_height = 0
        if hasattr(self, '_query_widget'):
            query_hint_height = self._query_widget.sizeHint().height()
            if query_hint_height <= 0:
                query_hint_height = self._query_widget.minimumSizeHint().height()

        top_height = max(1, min(query_hint_height, splitter_height - 1))
        bottom_height = max(1, splitter_height - top_height)
        self._applying_splitter_ratio = True
        try:
            self._splitter.setSizes([top_height, bottom_height])
        finally:
            self._applying_splitter_ratio = False
        self._splitter_ratio_initialized = True

    def on_splitter_moved(self, pos, index):
        """记录用户已经手动调整过分割比例，避免后续被自动重置。"""
        if self._applying_splitter_ratio:
            return
        self._splitter_user_resized = True
    
    def resizeEvent(self, event):
        """窗口大小改变事件"""
        super().resizeEvent(event)
        if not self._splitter_ratio_initialized and not self._splitter_user_resized:
            self.schedule_initial_splitter_ratio()
        self.adjust_table_columns()
    
    def on_column_resized(self, logicalIndex):
        """列宽被用户调节时，使用防抖机制延迟调整其他列"""
        # 跳过固定列
        if logicalIndex == 0:
            return
        
        # 如果已有待处理的调整，取消它
        if self.resize_timer is not None:
            self.resize_timer.stop()
        
        # 创建新的防抖计时器（200ms 延迟）
        self.resize_timer = QTimer()
        self.resize_timer.setSingleShot(True)
        self.resize_timer.timeout.connect(lambda: self._do_column_resize(logicalIndex))
        self.resize_timer.start(200)
    
    def _do_column_resize(self, logicalIndex):
        """实际执行列宽调整"""
        # 获取表格内容区可用宽度，避免把边框/表头宽度误算进列宽
        table_width = self.result_table.viewport().width()
        fixed_width = 50  # 选择列
        available_width = table_width - fixed_width
        
        if available_width <= 0:
            return
        
        # 计算当前内容列的总宽度
        columns = range(1, self.result_table.columnCount())
        current_total = sum(self.result_table.columnWidth(col) for col in columns)
        
        # 如果总宽度不等于可用宽度，调整其他列
        if current_total != available_width:
            # 计算差值
            diff = available_width - current_total
            
            # 从其他列均匀调整
            other_cols = [col for col in columns if col != logicalIndex]
            if other_cols:
                adjustment_per_col = diff / len(other_cols)
                for col in other_cols:
                    current_width = self.result_table.columnWidth(col)
                    new_width = max(50, int(current_width + adjustment_per_col))
                    self.result_table.setColumnWidth(col, new_width)
        
        # 更新该列的比例
        new_width = self.result_table.columnWidth(logicalIndex)
        if logicalIndex in self.column_width_ratios:
            self.column_width_ratios[logicalIndex] = new_width
    
    def adjust_table_columns(self):
        """根据窗口宽度调整表格列宽，保持表格宽度与窗口一致"""
        # 获取表格内容区可用宽度，避免横向滚动条因宽度误差出现
        table_width = self.result_table.viewport().width()
        fixed_width = 50  # 选择列
        available_width = table_width - fixed_width
        
        if available_width <= 0:
            return
        
        # 计算当前内容列的总宽度
        columns = range(1, self.result_table.columnCount())
        current_total = sum(self.result_table.columnWidth(col) for col in columns)
        
        # 如果当前总宽度不等于可用宽度，需要调整
        if current_total != available_width:
            # 计算缩放因子
            if current_total > 0:
                scale_factor = available_width / current_total
                
                # 按比例调整每列宽度
                for col in columns:
                    current_width = self.result_table.columnWidth(col)
                    new_width = max(50, int(current_width * scale_factor))
                    self.result_table.setColumnWidth(col, new_width)
    
    def on_text_selection_changed(self):
        """文本选中状态改变"""
        sn_cursor = self.sn_input.textCursor()
        sn_selected_text = sn_cursor.selectedText().replace('\u2029', '\n')
        sn_lines = len([line for line in sn_selected_text.split('\n') if line.strip()]) if sn_selected_text else 0
        
        id_cursor = self.id_input.textCursor()
        id_selected_text = id_cursor.selectedText().replace('\u2029', '\n')
        id_lines = len([line for line in id_selected_text.split('\n') if line.strip()]) if id_selected_text else 0
        
        total_lines = sn_lines + id_lines
        if total_lines > 0:
            self.show_info(f"已选中 {total_lines} 行数据")
        else:
            self.show_info("就绪")
    
    def on_cell_double_clicked(self, row, column):
        """表格单元格双击复制"""
        # 跳过选择列
        if column == 0:
            return
        
        item = self.result_table.item(row, column)
        if item:
            text = item.text()
            if text and text not in ["查询中...", ""]:
                from PyQt5.QtWidgets import QApplication
                clipboard = QApplication.clipboard()
                clipboard.setText(text)
                
                # 选中当前行
                self.result_table.selectRow(row)
                
                self.show_success(f"已复制: {text}", 2000)
    
    def on_cell_clicked(self, row, column):
        """表格单元格单击"""
        # 跳过选择列
        if column == 0:
            # 清除选中状态
            self.result_table.clearSelection()
            return
        
        # 选中当前行
        self.result_table.selectRow(row)

    def _get_row_query_item(self, row):
        """按当前显示行获取原始查询结果。"""
        original_row = self.display_row_to_original.get(row, row)
        return self.query_results.get(original_row) or self.filtered_results.get(original_row)

    def _is_non_siot_row(self, row):
        """当前行是否为明确的非 SIOT 设备。"""
        item = self._get_row_query_item(row)
        return bool(item and item.get('is_siot') is False)

    def _get_checked_rows(self):
        """获取当前勾选的显示行号。"""
        checked_rows = []
        for row in range(self.result_table.rowCount()):
            checkbox_widget = self.result_table.cellWidget(row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox) if checkbox_widget else None
            if checkbox and checkbox.isChecked():
                checked_rows.append(row)
        return checked_rows

    def _split_siot_rows(self, rows):
        """拆分出可处理的 SIOT 行和需要跳过的非 SIOT 行。"""
        siot_rows = []
        skipped_rows = []
        for row in rows:
            if self._is_non_siot_row(row):
                skipped_rows.append(row)
            else:
                siot_rows.append(row)
        return siot_rows, skipped_rows

    def _get_supported_checked_rows(self, empty_warning):
        """获取勾选的可处理设备行；非 SIOT 设备会被跳过。"""
        checked_rows = self._get_checked_rows()
        if not checked_rows:
            self.show_warning(empty_warning)
            return []

        siot_rows, skipped_rows = self._split_siot_rows(checked_rows)
        if not siot_rows:
            self.show_warning("所选设备均为非SIOT设备，不支持该操作")
            return []

        if skipped_rows:
            self._show_skipped_non_siot_warning(len(skipped_rows))
        return siot_rows

    def _show_non_siot_unsupported_warning(self):
        self.show_warning("非SIOT设备不支持该操作")

    def _show_skipped_non_siot_warning(self, count):
        self.show_warning(f"已跳过 {count} 台非SIOT设备，仅处理SIOT设备")
    
    def on_context_menu(self, pos):
        """显示右键菜单"""
        from PyQt5.QtWidgets import QMenu, QAction
        
        # 获取点击位置的行
        index = self.result_table.indexAt(pos)
        if not index.isValid():
            return
        
        row = index.row()
        
        # 跳过选择列
        if index.column() == 0:
            return
        
        # 获取设备信息
        if row >= self.result_table.rowCount():
            return
        
        # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
        sn_item = self.result_table.item(row, 3)
        id_item = self.result_table.item(row, 4)
        
        if not sn_item or not id_item:
            return
        
        sn = sn_item.text()
        dev_id = id_item.text()
        
        if not sn or not dev_id:
            return
        
        # 高亮当前行
        self.result_table.selectRow(row)
        
        # 创建右键菜单
        menu = QMenu(self.result_table)
        menu.setStyleSheet(f"""
            QMenu {{
                min-width: 120px;
                background-color: {t('bg_mid')};
                color: {t('text_primary')};
                border: 1px solid {t('border')};
                padding: 2px;
            }}
            QMenu::item {{
                padding: 6px 30px 6px 6px;
                margin: 1px 2px;
                border-radius: 2px;
            }}
            QMenu::item:selected {{
                background-color: {t('selection_bg')};
                color: {t('text_primary')};
            }}
            QMenu::separator {{
                height: 1px;
                background-color: {t('border')};
                margin: 3px 5px;
            }}
        """)

        refresh_action = QAction(QIcon(":/icons/device/flush.png"), "刷新数据", self)
        normalized_sn = sn.strip().upper()
        refresh_action.setEnabled(normalized_sn not in self._refreshing_device_sns)
        refresh_action.triggered.connect(
            lambda checked=False, target_row=row: self.refresh_device_data(target_row)
        )
        menu.addAction(refresh_action)
        menu.addSeparator()
        
        # 唤醒操作
        wake_action = QAction(QIcon(":/icons/device/werk_up_all.png"), "唤醒设备", self)
        wake_action.triggered.connect(lambda: self.on_wake_single(row))
        menu.addAction(wake_action)
        
        # 重启操作
        reboot_action = QAction(QIcon(":/icons/device/reboot.png"), "重启设备", self)
        reboot_action.triggered.connect(lambda: self.on_reboot_single(row))
        menu.addAction(reboot_action)
        
        # 升级操作
        upgrade_action = QAction(QIcon(":/icons/device/upgrade.png"), "升级设备", self)
        upgrade_action.triggered.connect(lambda: self.on_upgrade_single(row))
        menu.addAction(upgrade_action)
        
        # 端口穿透操作
        port_mapping_action = QAction(QIcon(":/icons/device/nat.png"), "端口穿透", self)
        port_mapping_action.triggered.connect(lambda: self.on_port_mapping_single(row))
        menu.addAction(port_mapping_action)

        # 调试连接
        debug_action = QAction(QIcon(":/icons/system/console.png"), "连接调试", self)
        debug_action.triggered.connect(lambda: self.on_debug_single(row))
        menu.addAction(debug_action)

        # 添加分隔符
        menu.addSeparator()
        
        # 数据采集子菜单
        collect_menu = QMenu("数据采集", self)
        collect_menu.setIcon(QIcon(":/icons/device/collect.png"))
        collect_menu.setStyleSheet(menu.styleSheet())
        
        # 动态生成采集类型菜单项
        from query_tool.utils.data_collect_api import get_enabled_collect_types
        collect_types = get_enabled_collect_types()
        
        for type_id, type_info in collect_types.items():
            action = QAction(type_info['name'], self)
            if type_info.get('icon'):
                action.setIcon(QIcon(type_info['icon']))
            action.triggered.connect(
                lambda checked, tid=type_id, r=row: self.on_collect_single(r, tid)
            )
            collect_menu.addAction(action)
        
        menu.addMenu(collect_menu)
        
        # 显示菜单
        menu.exec_(self.result_table.viewport().mapToGlobal(pos))

    def refresh_device_data(self, row):
        """重新查询一台设备，并仅更新该设备对应的原始查询结果。"""
        device = self._get_row_query_item(row)
        if not device:
            self.show_warning("未获取到设备数据，无法刷新")
            return

        sn = str(device.get('sn') or '').strip()
        normalized_sn = sn.upper()
        if not sn:
            self.show_warning("设备 SN 为空，无法刷新")
            return
        if normalized_sn in self._refreshing_device_sns:
            self.show_info(f"设备 {sn} 正在刷新")
            return

        env, username, password = get_account_config()
        if not username or not password:
            prompt_configure_account(self.window(), account_type="device")
            return

        original_row = self.display_row_to_original.get(row, row)
        source_results = self.query_results
        self._refreshing_device_sns.add(normalized_sn)
        self.show_progress(f"正在刷新设备 {sn} 的数据...")

        thread = None
        thread_key = None
        try:
            thread = QueryThread([sn], [], env, username, password, max_workers=1)
            thread_key = f"device_refresh_{id(thread)}"
            thread.single_result.connect(
                lambda _result_row, result, target_sn=sn, target_row=original_row, result_set=source_results:
                    self._on_single_device_refresh_result(
                        target_sn, target_row, result_set, result,
                    )
            )
            thread.error.connect(
                lambda message, target_sn=sn, result_set=source_results:
                    self._on_single_device_refresh_error(target_sn, result_set, message)
            )
            thread.finished.connect(
                lambda target_sn=normalized_sn, key=thread_key:
                    self._on_single_device_refresh_finished(target_sn, key)
            )
            thread.finished.connect(thread.deleteLater)
            self.thread_mgr.add(thread_key, thread)
            thread.start()
        except Exception as exc:
            self._refreshing_device_sns.discard(normalized_sn)
            if thread is not None:
                try:
                    thread_running = thread.isRunning()
                except RuntimeError:
                    thread_running = False
                if not thread_running:
                    if thread_key is not None:
                        self.thread_mgr.cleanup(thread_key)
                    thread.deleteLater()
            self.show_error(f"刷新设备 {sn} 失败：{exc}")

    def _on_single_device_refresh_result(self, sn, original_row, source_results, result):
        if source_results is not self.query_results:
            return
        if not isinstance(result, dict) or result.get('error'):
            error_message = result.get('error') if isinstance(result, dict) else "返回数据格式错误"
            self._on_single_device_refresh_error(
                sn, source_results, str(error_message or "返回数据格式错误"),
            )
            return

        refreshed_sn = str(result.get('sn') or '').strip().upper()
        if refreshed_sn != sn.strip().upper() or not result.get('id'):
            self.show_warning(f"未查询到设备 {sn}，已保留原数据")
            return
        if result.get('env') and result['env'] != config_manager.get_active_environment():
            return

        old_result = source_results.get(original_row)
        if not old_result or str(old_result.get('sn') or '').strip().upper() != refreshed_sn:
            return

        device_operation_events.invalidate(refreshed_sn)
        if old_result.get('online') == 1:
            self.online_count = max(0, self.online_count - 1)
        elif old_result.get('online') == 0:
            self.offline_count = max(0, self.offline_count - 1)

        source_results[original_row] = result
        if result.get('online') == 1:
            self.online_count += 1
        elif result.get('online') == 0:
            self.offline_count += 1

        selected_sns = set()
        vertical_scroll_position = self.result_table.verticalScrollBar().value()
        horizontal_scroll_position = self.result_table.horizontalScrollBar().value()
        for current_row in range(self.result_table.rowCount()):
            sn_item = self.result_table.item(current_row, 3)
            checkbox_widget = self.result_table.cellWidget(current_row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox) if checkbox_widget else None
            if sn_item and checkbox and checkbox.isChecked():
                selected_sns.add(sn_item.text().strip().upper())

        sn_filter = self.sn_filter_input.text().strip().lower()
        selected_model = self.model_combo.currentText()
        selected_status = self.status_combo.currentText()
        selected_version = self.version_combo.currentText()
        self.update_filter_combos()
        self._restore_combo_selection(self.model_combo, selected_model)
        self._restore_combo_selection(self.status_combo, selected_status)
        self._restore_combo_selection(self.version_combo, selected_version)
        self.apply_filters(
            sn_filter,
            self.model_combo.currentText(),
            self.status_combo.currentText(),
            self.version_combo.currentText(),
        )
        self.result_table.verticalScrollBar().setValue(vertical_scroll_position)
        self.result_table.horizontalScrollBar().setValue(horizontal_scroll_position)

        for current_row in range(self.result_table.rowCount()):
            sn_item = self.result_table.item(current_row, 3)
            checkbox_widget = self.result_table.cellWidget(current_row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox) if checkbox_widget else None
            if sn_item and checkbox and sn_item.text().strip().upper() in selected_sns:
                checkbox.setChecked(True)
        self.update_batch_wake_button_state()
        self.show_success(f"设备 {sn} 的数据已刷新")

    @staticmethod
    def _restore_combo_selection(combo, value):
        index = combo.findText(value)
        signals_were_blocked = combo.blockSignals(True)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(signals_were_blocked)

    def _on_single_device_refresh_error(self, sn, source_results, message):
        if source_results is self.query_results:
            self.show_error(f"刷新设备 {sn} 失败：{message}")

    def _on_single_device_refresh_finished(self, normalized_sn, thread_key):
        self._refreshing_device_sns.discard(normalized_sn)
        self.thread_mgr.cleanup(thread_key)

    def on_debug_single(self, row):
        """切换到调试页并连接当前设备"""
        sn_item = self.result_table.item(row, 3)
        if not sn_item:
            self.show_warning("未获取到设备SN")
            return

        sn = sn_item.text().strip()
        if not sn:
            self.show_warning("设备SN为空，无法连接调试")
            return

        main_window = self.window()
        if not hasattr(main_window, "open_debug_page_for_sn"):
            self.show_warning("当前窗口不支持跳转到调试页")
            return

        if main_window.open_debug_page_for_sn(sn):
            self.show_info(f"正在切换到调试页连接设备: {sn}")
        else:
            self.show_warning("未找到调试页面")

    def on_reboot_single(self, row):
        """单个设备重启"""
        if self._is_non_siot_row(row):
            self._show_non_siot_unsupported_warning()
            return

        # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
        model = self.result_table.item(row, 2).text()
        sn = self.result_table.item(row, 3).text()
        dev_id = self.result_table.item(row, 4).text()
        
        if not sn or not dev_id:
            self.show_warning("设备信息不完整，无法重启")
            return
        
        # 获取 DeviceQuery 对象
        env, username, password = get_account_config()
        device_query = self.ensure_device_query(env, username, password)
        
        if device_query.init_error:
            self.show_error(device_query.init_error)
            return

        device_query.cache_device_model(sn, model)
        
        # 显示重启对话框
        from query_tool.widgets import RebootDialog
        dialog = RebootDialog(sn, dev_id, device_query, self)
        dialog.exec_()
    
    def on_upgrade_single(self, row):
        """单个设备升级"""
        if self._is_non_siot_row(row):
            self._show_non_siot_unsupported_warning()
            return

        # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
        device_name = self.result_table.item(row, 1).text()
        model = self.result_table.item(row, 2).text()
        sn = self.result_table.item(row, 3).text()
        dev_id = self.result_table.item(row, 4).text()
        
        if not sn or not dev_id or not model:
            self.show_warning("设备信息不完整，无法升级")
            return
        
        # 获取 DeviceQuery 对象
        env, username, password = get_account_config()
        device_query = self.ensure_device_query(env, username, password)
        
        if device_query.init_error:
            self.show_error(device_query.init_error)
            return

        device_query.cache_device_model(sn, model)
        
        # 检查固件账号是否配置
        from query_tool.utils.config import get_firmware_account_config
        firmware_username, firmware_password = get_firmware_account_config()
        
        if not firmware_username or not firmware_password:
            prompt_configure_account(self, account_type="firmware")
            return
        
        # 显示升级对话框
        from query_tool.widgets import UpgradeDialog
        dialog = UpgradeDialog(sn, dev_id, device_name, model, device_query, self)
        dialog.exec_()
    
    def on_port_mapping_single(self, row):
        """单个设备端口穿透"""
        if self._is_non_siot_row(row):
            self._show_non_siot_unsupported_warning()
            return

        # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
        device_name = self.result_table.item(row, 1).text()
        model = self.result_table.item(row, 2).text()
        sn = self.result_table.item(row, 3).text()
        dev_id = self.result_table.item(row, 4).text()
        
        if not sn or not dev_id:
            self.show_warning("设备信息不完整，无法进行端口穿透")
            return
        
        # 获取 DeviceQuery 对象
        env, username, password = get_account_config()
        device_query = self.ensure_device_query(env, username, password)
        
        if device_query.init_error:
            self.show_error(device_query.init_error)
            return

        device_query.cache_device_model(sn, model)
        
        # 显示端口穿透对话框
        from query_tool.widgets import PortMappingDialog
        dialog = PortMappingDialog(sn, dev_id, device_name, device_query, self)
        dialog.exec_()
    
    def on_collect_single(self, row, collect_type_id):
        """单设备数据采集"""
        if self._is_non_siot_row(row):
            self._show_non_siot_unsupported_warning()
            return

        # 获取设备信息
        device_name_item = self.result_table.item(row, 1)
        model_item = self.result_table.item(row, 2)
        sn_item = self.result_table.item(row, 3)
        id_item = self.result_table.item(row, 4)
        
        if not all([device_name_item, model_item, sn_item, id_item]):
            self.show_warning("无法获取设备信息")
            return
        
        device_name = device_name_item.text()
        model = model_item.text()
        sn = sn_item.text()
        dev_id = id_item.text()
        
        # 获取复用的DeviceQuery对象
        env, username, password = get_account_config()
        device_query = self.ensure_device_query(env, username, password)
        
        # 根据采集类型打开对应对话框
        if collect_type_id == 'battery':
            from query_tool.widgets.battery_collect_dialog import BatteryCollectDialog
            dialog = BatteryCollectDialog(sn, dev_id, device_name, model, device_query, self)
            # 将日志信号连接到主界面左下角
            dialog.log_message.connect(lambda msg: self.show_progress(msg))
            dialog.exec_()
    
    def on_thread_count_changed(self, text):
        """线程数改变事件"""
        self.thread_count = int(text)

    @staticmethod
    def _dedupe_query_values(text):
        """按输入顺序去重，保留首个有效值。"""
        values = []
        seen = set()
        for line in text.split('\n'):
            value = line.strip()
            if not value or value in seen:
                continue
            seen.add(value)
            values.append(value)
        return values
    
    def on_query(self):
        """查询按钮点击"""
        if self._lookup_kind is not None:
            if self._lookup_kind == "device":
                self._cancel_lookup()
            return

        sn_text = self.sn_input.toPlainText().strip()
        id_text = self.id_input.toPlainText().strip()
        
        if not sn_text and not id_text:
            self.show_warning("请输入SN/ID信息")
            return
        
        # 检查账号密码
        env, username, password = get_account_config()
        if not username or not password:
            prompt_configure_account(self.window(), account_type="device")
            return
        
        # 解析输入并去重（保留输入顺序）
        sn_list = self._dedupe_query_values(sn_text)
        id_list = self._dedupe_query_values(id_text)

        if sn_text:
            self.sn_input.setPlainText('\n'.join(sn_list))
        if id_text:
            self.id_input.setPlainText('\n'.join(id_list))
        
        # 判断查询类型
        if self.query_input_type == 'sn' and sn_list:
            id_list = []
            self.query_input_list = sn_list
        elif self.query_input_type == 'id' and id_list:
            sn_list = []
            self.query_input_list = id_list
        else:
            if sn_list and not id_list:
                self.query_input_type = 'sn'
                self.query_input_list = sn_list
            elif id_list and not sn_list:
                self.query_input_type = 'id'
                self.query_input_list = id_list
            else:
                self.query_input_type = None
                self.query_input_list = []
        
        self._reset_query_results(len(sn_list) + len(id_list))
        self._start_lookup("device", sn_list=sn_list, id_list=id_list, env=env, username=username, password=password)

    def _reset_query_results(self, total=0):
        self.result_table.setRowCount(0)
        self.display_row_to_original = {}
        self.select_all_checkbox.setChecked(False)
        self.query_results = {}
        self.phone_query_results = []
        self.total_count = total
        self.online_count = 0
        self.offline_count = 0
        self.original_sn_text = ""
        self.original_id_text = ""
        self.original_sn_list = []
        self.original_id_list = []
        self._reset_filter_controls()

    def _start_lookup(self, kind, **params):
        self._lookup_kind = kind
        self._lookup_cancelled = False
        self._lookup_outcome = None
        self.main_buttons.disable()
        self._set_lookup_inputs_enabled(False)
        button = self.query_btn if kind == "device" else self.phone_query_btn
        button.setText("取消")
        button.setIcon(QIcon(":/icons/common/connectting.png"))
        button.setToolTip("取消本次查询")
        button.setEnabled(True)
        self.show_progress("正在查询...")
        self._lookup_process.start_query(kind, max_workers=self.thread_count, **params)

    def _set_lookup_inputs_enabled(self, enabled):
        self.sn_input.setReadOnly(not enabled)
        self.id_input.setReadOnly(not enabled)
        for widget in (self.result_table, self.account_type_combo, self.phone_input, self.thread_count_combo):
            widget.setEnabled(enabled)

    def _cancel_lookup(self):
        if self._lookup_cancelled:
            return
        self._lookup_cancelled = True
        button = self.query_btn if self._lookup_kind == "device" else self.phone_query_btn
        button.setEnabled(False)
        button.setToolTip("取消中...")
        self.show_progress("正在取消查询...")
        self._lookup_process.cancel()

    def _on_lookup_event(self, name, args):
        if self._lookup_kind is None or self._lookup_cancelled or self._lookup_outcome is not None:
            return
        if name == "progress":
            self.show_progress(*args)
        elif name == "init" and self._lookup_kind == "device":
            self.on_query_init_success()
        elif name == "item" and self._lookup_kind == "device":
            self.on_single_result(*args)
        elif name in ("complete", "error"):
            self._lookup_outcome = name, args

    def _on_lookup_finished(self, process_error):
        kind = self._lookup_kind
        if kind is None:
            return
        outcome, self._lookup_outcome = self._lookup_outcome, None
        self._lookup_kind = None
        self.main_buttons.enable()
        self._set_lookup_inputs_enabled(True)
        button = self.query_btn if kind == "device" else self.phone_query_btn
        button.setIcon(QIcon(":/icons/common/search.png"))
        button.setToolTip("")

        if not self._lookup_cancelled and not process_error and outcome and outcome[0] == "complete":
            if kind == "device":
                self.on_query_complete()
            else:
                self.on_phone_query_success(*outcome[1])
            return

        # 保留已收到的设备结果，移除仍在查询中的占位行。
        self.refresh_table_display()
        self._refresh_query_actions()
        if self._lookup_cancelled:
            self.show_info("已取消查询")
        else:
            message = outcome[1][0] if outcome and outcome[0] == "error" else process_error or "查询进程未返回结果"
            self.show_error(f"查询失败：{message}")

    def is_environment_busy(self):
        return self._lookup_kind is not None or super().is_environment_busy()

    def on_query_init_success(self):
        """查询初始化成功"""
        self.result_table.setRowCount(self.total_count)
        self.display_row_to_original = {}
        
        # 初始化行号映射
        for row in range(self.total_count):
            self.display_row_to_original[row] = row
        
        # 批量创建行（每 50 行一批）
        batch_size = 50
        for batch_start in range(0, self.total_count, batch_size):
            batch_end = min(batch_start + batch_size, self.total_count)
            
            for row in range(batch_start, batch_end):
                # 复选框
                checkbox = QCheckBox()
                checkbox.stateChanged.connect(self.on_checkbox_state_changed)
                checkbox_widget = QWidget()
                checkbox_widget.setStyleSheet("background-color: transparent;")
                checkbox_layout = QHBoxLayout(checkbox_widget)
                checkbox_layout.addWidget(checkbox)
                checkbox_layout.setAlignment(Qt.AlignCenter)
                checkbox_layout.setContentsMargins(0, 0, 0, 0)
                self.result_table.setCellWidget(row, 0, checkbox_widget)
                
                # 占位
                self.result_table.setItem(row, 1, QTableWidgetItem("查询中..."))
                for col in range(2, self.result_table.columnCount()):
                    self.result_table.setItem(row, col, QTableWidgetItem(""))
        
        # 重新启用表格更新
        self.result_table.setUpdatesEnabled(True)
        self.result_table.viewport().update()
    
    def on_single_result(self, row, item):
        """单个设备查询完成"""
        # 添加空指针检查
        if item is None:
            self.show_error(f"第 {row} 行数据为空")
            return
        
        if not isinstance(item, dict):
            self.show_error(f"第 {row} 行数据格式错误")
            return
        if item.get('env') and item['env'] != config_manager.get_active_environment():
            return
        
        self.query_results[row] = item
        
        # 安全地获取值，提供默认值
        device_name = item.get('device_name', '')
        model = item.get('model', '')  # 型号
        sn = item.get('sn', '')
        device_operation_events.invalidate(sn)
        dev_id = item.get('id', '')
        password = item.get('password', '')
        node = str(item.get('node') or item.get('p2p_node') or '')
        version = item.get('version', '')
        last_heartbeat = item.get('last_heartbeat', '')
        
        # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
        self.result_table.setItem(row, 1, QTableWidgetItem(device_name))
        self.result_table.setItem(row, 2, QTableWidgetItem(model))
        self.result_table.setItem(row, 3, QTableWidgetItem(sn))
        self.result_table.setItem(row, 4, QTableWidgetItem(dev_id))
        self.result_table.setItem(row, 5, QTableWidgetItem(password))
        self.result_table.setItem(row, ACCESS_NODE_COLUMN, QTableWidgetItem(node))
        self.result_table.setItem(row, VERSION_COLUMN, QTableWidgetItem(version))
        
        # 在线状态
        online_status = item.get('online', -1)
        if online_status == 1:
            status_text = "在线"
            status_color = QColor(Qt.green)
            self.online_count += 1
        elif online_status == 0:
            status_text = "离线"
            status_color = QColor(Qt.red)
            self.offline_count += 1
        elif online_status == -1:
            status_text = "未找到"
            status_color = QColor(Qt.gray)
        else:
            status_text = "查询失败"
            status_color = QColor(Qt.darkYellow)
        
        status_item = self.create_status_item(status_text, status_color, item)
        self.result_table.setItem(row, ONLINE_STATUS_COLUMN, status_item)
        
        # 最后心跳
        self.result_table.setItem(row, LAST_HEARTBEAT_COLUMN, QTableWidgetItem(last_heartbeat))
    
    def on_query_complete(self):
        """查询完成"""
        self.main_buttons.enable()
        
        # 填充对应的输入框并保存原始列表
        if self.query_input_type == 'sn':
            id_results = []
            for input_sn in self.query_input_list:
                found = False
                for row, result in self.query_results.items():
                    if result['sn'] == input_sn:
                        id_results.append(result['id'])
                        found = True
                        break
                if not found:
                    id_results.append("不存在")
            self.id_input.setPlainText('\n'.join(id_results))
            # 保存原始列表
            self.original_sn_list = self.query_input_list.copy()
            self.original_id_list = id_results.copy()
            self.original_sn_text = self.sn_input.toPlainText()
            self.original_id_text = self.id_input.toPlainText()
        elif self.query_input_type == 'id':
            sn_results = []
            for input_id in self.query_input_list:
                found = False
                for row, result in self.query_results.items():
                    if result['id'] == input_id:
                        sn_results.append(result['sn'])
                        found = True
                        break
                if not found:
                    sn_results.append("不存在")
            self.sn_input.setPlainText('\n'.join(sn_results))
            # 保存原始列表
            self.original_sn_list = sn_results.copy()
            self.original_id_list = self.query_input_list.copy()
            self.original_sn_text = self.sn_input.toPlainText()
            self.original_id_text = self.id_input.toPlainText()
        
        self.show_success(
            f"查询完成：共 {self.total_count} 台设备，在线 {self.online_count} 台，离线 {self.offline_count} 台"
        )
        
        self._refresh_query_actions()

    def _refresh_query_actions(self):
        self.select_all_checkbox.setEnabled(self.result_table.rowCount() > 0)
        self.update_batch_wake_button_state()
        self.update_filter_combos()
        self.match_count_label.setText(f"数量: {self.result_table.rowCount()} / {self.total_count}")

    def on_environment_changed(self, env):
        if self._lookup_kind is not None:
            self._cancel_lookup()
        sn_text = self.sn_input.toPlainText()
        id_text = self.id_input.toPlainText()
        self.on_clear()
        self.sn_input.setPlainText(sn_text)
        self.id_input.setPlainText(id_text)
        self._device_query = None
        self._device_query_env = None
        if self._lookup_kind is None:
            self.phone_query_btn.setEnabled(True)
            self.phone_query_btn.setText('账号查询')

    def on_clear(self):
        """清空按钮点击"""
        self.sn_input.clear()
        self.id_input.clear()
        self.query_input_type = None
        self.query_input_list = []
        self._reset_query_results()
        
        # 清空后禁用全选框和批量操作按钮
        self.select_all_checkbox.setEnabled(False)
        self.batch_wake_btn.setEnabled(False)
        self.batch_reboot_btn.setEnabled(False)
        self.batch_upgrade_btn.setEnabled(False)
        self.upgrade_stress_btn.setEnabled(False)
        self.batch_collect_btn.setEnabled(False)
        
        self.show_success("清空完成")
    
    def on_select_all(self, state):
        """全选/取消全选"""
        # 阻止所有复选框的信号，避免每个复选框变化都触发 on_checkbox_state_changed
        for row in range(self.result_table.rowCount()):
            checkbox_widget = self.result_table.cellWidget(row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox)
            if checkbox:
                checkbox.blockSignals(True)
                checkbox.setChecked(state == Qt.Checked)
                checkbox.blockSignals(False)
        
        # 只在最后更新一次批量唤醒按钮状态
        self.update_batch_wake_button_state()
    
    def on_checkbox_state_changed(self):
        """单个复选框状态改变"""
        # 更新批量唤醒按钮状态
        self.update_batch_wake_button_state()
        
        # 检查是否所有复选框都被选中，更新全选框状态
        total_rows = self.result_table.rowCount()
        if total_rows == 0:
            return
        
        checked_count = 0
        for row in range(total_rows):
            checkbox_widget = self.result_table.cellWidget(row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox)
            if checkbox and checkbox.isChecked():
                checked_count += 1
        
        # 阻止信号，避免触发 on_select_all
        self.select_all_checkbox.blockSignals(True)
        if checked_count == 0:
            self.select_all_checkbox.setCheckState(Qt.Unchecked)
        elif checked_count == total_rows:
            self.select_all_checkbox.setCheckState(Qt.Checked)
        else:
            self.select_all_checkbox.setCheckState(Qt.PartiallyChecked)
        self.select_all_checkbox.blockSignals(False)
    
    def update_batch_wake_button_state(self):
        """更新批量操作按钮状态"""
        # 检查是否有任何设备被选中
        has_checked = False
        for row in range(self.result_table.rowCount()):
            checkbox_widget = self.result_table.cellWidget(row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox)
            if checkbox and checkbox.isChecked():
                has_checked = True
                break
        
        self.batch_wake_btn.setEnabled(has_checked)
        self.batch_reboot_btn.setEnabled(has_checked)
        self.batch_upgrade_btn.setEnabled(has_checked)
        self.upgrade_stress_btn.setEnabled(has_checked)
        self.batch_collect_btn.setEnabled(has_checked)
        self.batch_debug_btn.setEnabled(has_checked)

    def on_batch_debug(self):
        selected_sns = []
        seen_sns = set()
        for row in range(self.result_table.rowCount()):
            checkbox_widget = self.result_table.cellWidget(row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox) if checkbox_widget else None
            if checkbox is None or not checkbox.isChecked():
                continue
            sn_item = self.result_table.item(row, 3)
            sn = sn_item.text().strip() if sn_item else ""
            normalized_sn = sn.upper()
            if sn and normalized_sn not in seen_sns:
                seen_sns.add(normalized_sn)
                selected_sns.append(sn)

        if not selected_sns:
            self.show_warning("请先选择要登录的设备")
            return
        main_window = self.window()
        if not hasattr(main_window, "open_debug_page_for_sns"):
            self.show_warning("当前窗口不支持批量跳转到调试页")
            return

        if len(selected_sns) > 10:
            self.show_warning("最多只能同时登录10台设备")
            return

        get_page_by_name = getattr(main_window, "get_page_by_name", None)
        if callable(get_page_by_name):
            _, debug_page = get_page_by_name("调试")
            available_slots = getattr(debug_page, "available_debug_login_slots", None)
            if callable(available_slots):
                remaining = available_slots()
                if len(selected_sns) > remaining:
                    self.show_warning(
                        f"调试页还能登录 {remaining} 台设备，请在调试页关闭标签"
                    )
                    return

        if main_window.open_debug_page_for_sns(selected_sns):
            self.show_info(f"正在批量登录 {len(selected_sns)} 台设备")
        else:
            self.show_warning("未找到调试页面")
    
    def on_wake_single(self, row):
        """单个设备唤醒"""
        if self._is_non_siot_row(row):
            self._show_non_siot_unsupported_warning()
            return
        
        # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
        sn = self.result_table.item(row, 3).text()
        dev_id = self.result_table.item(row, 4).text()
        
        if not sn or not dev_id:
            self.show_warning("设备信息不完整，无法唤醒")
            return
        
        self.result_table.clearSelection()
        
        # 在状态列显示唤醒进度
        status_item = self.create_status_item("唤醒中", QColor(t('text_primary')))
        self.result_table.setItem(row, ONLINE_STATUS_COLUMN, status_item)
        
        # 显示开始唤醒的提示
        self.show_progress(f"正在唤醒 {sn}...")
        
        # 唤醒
        try:
            env, username, password = get_account_config()
            # 使用缓存的 DeviceQuery 对象
            query = self.ensure_device_query(env, username, password)
            if query.init_error:
                # 恢复状态显示
                status_item = self.create_status_item("查询失败", QColor(Qt.darkYellow))
                self.result_table.setItem(row, ONLINE_STATUS_COLUMN, status_item)
                self.show_error(query.init_error)
                return
            
            wake_thread = WakeThread([(dev_id, sn)], query, max_workers=1)
            thread_key = f"wake_single_{row}_{dev_id}_{id(wake_thread)}"
            wake_thread.finished.connect(wake_thread.deleteLater)
            wake_thread.finished.connect(lambda key=thread_key: self.thread_mgr.cleanup(key))
            self.thread_mgr.add(thread_key, wake_thread)
            wake_thread.start()
        except Exception as e:
            # 恢复状态显示
            status_item = self.create_status_item("唤醒失败", QColor(Qt.red))
            self.result_table.setItem(row, ONLINE_STATUS_COLUMN, status_item)
            self.show_error(f"唤醒失败: {str(e)}")
    
    def on_batch_wake(self):
        """批量唤醒"""
        selected_devices = []
        selected_rows = self._get_supported_checked_rows("请先选择要唤醒的设备")

        if not selected_rows:
            return

        for row in selected_rows:
            # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
            sn = self.result_table.item(row, 3).text()
            dev_id = self.result_table.item(row, 4).text()
            if sn and dev_id:
                selected_devices.append((dev_id, sn))

        if not selected_devices:
            self.show_warning("请先选择要唤醒的设备")
            return
        
        # 禁用按钮
        self.main_buttons.disable()
        self.batch_wake_btn.setText("唤醒中...")
        
        # 禁用所有复选框
        for row in range(self.result_table.rowCount()):
            checkbox_widget = self.result_table.cellWidget(row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox)
            if checkbox:
                checkbox.setEnabled(False)
        
        # 在状态列显示唤醒进度
        for row in selected_rows:
            status_item = self.create_status_item("唤醒中", QColor(t('text_primary')))
            self.result_table.setItem(row, ONLINE_STATUS_COLUMN, status_item)
        
        # 启动唤醒线程
        try:
            env, username, password = get_account_config()
            
            # 使用缓存的 DeviceQuery 对象
            query = self.ensure_device_query(env, username, password)
            
            if query.init_error:
                self.main_buttons.enable()
                # 重新启用所有复选框
                for row in range(self.result_table.rowCount()):
                    checkbox_widget = self.result_table.cellWidget(row, 0)
                    checkbox = checkbox_widget.findChild(QCheckBox)
                    if checkbox:
                        checkbox.setEnabled(True)
                # 恢复状态显示
                for row in selected_rows:
                    status_item = self.create_status_item("未知", QColor(Qt.gray))
                    self.result_table.setItem(row, ONLINE_STATUS_COLUMN, status_item)
                self.show_error(query.init_error)
                return
            
            wake_thread = WakeThread(selected_devices, query, max_workers=self.thread_count)
            wake_thread.all_done.connect(self.on_wake_complete)
            wake_thread.progress.connect(lambda msg: self.show_progress(msg))
            wake_thread.error.connect(lambda msg: self.on_batch_wake_error(msg, selected_rows))

            wake_thread.finished.connect(wake_thread.deleteLater)
            self.thread_mgr.add(f"wake_batch_{id(wake_thread)}", wake_thread)
            wake_thread.start()
        except Exception as e:
            self.main_buttons.enable()
            # 重新启用所有复选框
            for row in range(self.result_table.rowCount()):
                checkbox_widget = self.result_table.cellWidget(row, 0)
                checkbox = checkbox_widget.findChild(QCheckBox)
                if checkbox:
                    checkbox.setEnabled(True)
            # 恢复状态显示
            for row in selected_rows:
                status_item = self.create_status_item("未知", QColor(Qt.gray))
                self.result_table.setItem(row, ONLINE_STATUS_COLUMN, status_item)
            self.show_error(f"初始化失败: {str(e)}")
    
    def on_wake_complete(self):
        """唤醒完成"""
        self.main_buttons.enable()
        
        # 启用所有复选框
        for row in range(self.result_table.rowCount()):
            checkbox_widget = self.result_table.cellWidget(row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox)
            if checkbox:
                checkbox.setEnabled(True)
        
        # 唤醒完成后，重新统计在线离线数量并显示
        self.update_device_status_summary()
    
    def on_batch_wake_error(self, error_msg, selected_rows):
        """批量唤醒出错"""
        self.main_buttons.enable()
        
        # 启用所有复选框
        for row in range(self.result_table.rowCount()):
            checkbox_widget = self.result_table.cellWidget(row, 0)
            checkbox = checkbox_widget.findChild(QCheckBox)
            if checkbox:
                checkbox.setEnabled(True)
        
        self.show_error(f"唤醒失败: {error_msg}")
    
    def on_batch_reboot(self):
        """批量重启"""
        # 获取所有选中的设备
        selected_devices = []
        selected_models = []
        selected_rows = self._get_supported_checked_rows("请先选择要重启的设备")
        if not selected_rows:
            return

        for row in selected_rows:
            # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
            device_name = self.result_table.item(row, 1).text()
            model = self.result_table.item(row, 2).text()
            sn = self.result_table.item(row, 3).text()
            dev_id = self.result_table.item(row, 4).text()
            if sn and dev_id:
                selected_devices.append((sn, dev_id, device_name))
                selected_models.append((sn, model))

        if not selected_devices:
            self.show_warning("请先选择要重启的设备")
            return
        
        # 获取 DeviceQuery 对象
        env, username, password = get_account_config()
        device_query = self.ensure_device_query(env, username, password)
        
        if device_query.init_error:
            self.show_error(device_query.init_error)
            return

        for sn, model in selected_models:
            device_query.cache_device_model(sn, model)
        
        # 显示批量重启对话框
        from query_tool.widgets import BatchRebootDialog
        dialog = BatchRebootDialog(selected_devices, device_query, self.thread_count, self)
        dialog.exec_()
    
    def refresh_selected_devices_status(self, devices):
        """刷新选中设备的在线状态"""
        # 使用线程池并发查询状态
        from concurrent.futures import ThreadPoolExecutor, as_completed
        
        def query_status(sn, dev_id):
            try:
                env, username, password = get_account_config()
                query = self.ensure_device_query(env, username, password)
                if not query.init_error:
                    is_online = check_device_online(sn, query, dev_id=dev_id)
                    return sn, is_online
            except Exception as e:
                from query_tool.utils.logger import logger
                logger.warning(f"查询设备{sn}在线状态失败: {e}")
            return sn, None
        
        with ThreadPoolExecutor(max_workers=self.thread_count) as executor:
            futures = {executor.submit(query_status, sn, dev_id): sn for sn, dev_id, _ in devices}
            
            for future in as_completed(futures):
                sn, is_online = future.result()
                if is_online is not None:
                    device_operation_events.invalidate(sn)
                    normalized_sn = sn.strip().upper()
                    row = next(
                        (
                            current_row
                            for current_row in range(self.result_table.rowCount())
                            if self.result_table.item(current_row, 3)
                            and self.result_table.item(current_row, 3).text().strip().upper() == normalized_sn
                        ),
                        None,
                    )
                    if row is None:
                        continue
                    status_text = "在线" if is_online else "离线"
                    status_color = QColor(Qt.green) if is_online else QColor(Qt.red)
                    status_item = self.create_status_item(status_text, status_color, self._get_row_query_item(row))
                    self.result_table.setItem(row, ONLINE_STATUS_COLUMN, status_item)

        if self._has_active_filters():
            self.update_filtered_status_summary()
        else:
            self.update_device_status_summary()
    
    def on_batch_upgrade(self):
        """批量升级"""
        # 获取所有选中的设备
        selected_devices = []
        selected_rows = self._get_supported_checked_rows("请先选择要升级的设备")
        if not selected_rows:
            return

        for row in selected_rows:
            # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
            device_name = self.result_table.item(row, 1).text()
            model = self.result_table.item(row, 2).text()
            sn = self.result_table.item(row, 3).text()
            dev_id = self.result_table.item(row, 4).text()
            if sn and dev_id and model:
                selected_devices.append((sn, dev_id, device_name, model))

        if not selected_devices:
            self.show_warning("请先选择要升级的设备")
            return
        
        # 检查设备型号是否一致
        models = set(model for _, _, _, model in selected_devices)
        if len(models) > 1:
            self.show_error("所选设备型号不一致，无法进行批量升级。请筛选相同型号的设备后再试。")
            return
        
        # 获取 DeviceQuery 对象
        env, username, password = get_account_config()
        device_query = self.ensure_device_query(env, username, password)
        
        if device_query.init_error:
            self.show_error(device_query.init_error)
            return

        for sn, _, _, model in selected_devices:
            device_query.cache_device_model(sn, model)
        
        # 检查固件账号是否配置
        from query_tool.utils.config import get_firmware_account_config
        firmware_username, firmware_password = get_firmware_account_config()
        
        if not firmware_username or not firmware_password:
            prompt_configure_account(self, account_type="firmware")
            return
        
        # 显示批量升级对话框
        from query_tool.widgets import BatchUpgradeDialog
        dialog = BatchUpgradeDialog(selected_devices, device_query, self.thread_count, self)
        dialog.exec_()

    def on_upgrade_stress(self):
        """升级压测"""
        selected_devices = []
        selected_rows = self._get_supported_checked_rows("请先选择要进行升级压测的设备")
        if not selected_rows:
            return

        for row in selected_rows:
            device_name = self.result_table.item(row, 1).text()
            model = self.result_table.item(row, 2).text()
            sn = self.result_table.item(row, 3).text()
            dev_id = self.result_table.item(row, 4).text()
            if sn and dev_id and model:
                selected_devices.append((sn, dev_id, device_name, model))

        if not selected_devices:
            self.show_warning("请先选择要进行升级压测的设备")
            return

        models = set(model for _, _, _, model in selected_devices)
        if len(models) > 1:
            self.show_error("所选设备型号不一致，无法进行升级压测。请筛选相同型号的设备后再试。")
            return

        from query_tool.utils.config import get_firmware_account_config

        firmware_username, firmware_password = get_firmware_account_config()
        if not firmware_username or not firmware_password:
            opened = prompt_configure_account(
                self,
                account_type="firmware",
            )
            if not opened:
                return

        from query_tool.widgets import UpgradeStressDialog

        dialog = UpgradeStressDialog(selected_devices, self.thread_count, self)
        dialog.exec_()

    def on_batch_collect(self):
        """批量数据采集 - 先选择采集类型"""
        from query_tool.widgets.collect_type_selector_dialog import CollectTypeSelectorDialog
        
        # 获取选中的设备
        selected_devices = []
        selected_rows = self._get_supported_checked_rows("请先选择要采集数据的设备")
        if not selected_rows:
            return

        for row in selected_rows:
            device_name = self.result_table.item(row, 1).text()
            model = self.result_table.item(row, 2).text()
            sn = self.result_table.item(row, 3).text()
            dev_id = self.result_table.item(row, 4).text()

            selected_devices.append({
                'device_name': device_name,
                'model': model,
                'sn': sn,
                'dev_id': dev_id
            })

        if not selected_devices:
            self.show_warning("请先选择要采集数据的设备")
            return
        
        # 获取复用的DeviceQuery对象
        env, username, password = get_account_config()
        device_query = self.ensure_device_query(env, username, password)
        
        # 打开采集类型选择对话框
        dialog = CollectTypeSelectorDialog(selected_devices, self.thread_count, device_query, self)
        dialog.exec_()

    def on_export_csv(self):
        """导出CSV"""
        if self.result_table.rowCount() == 0:
            self.show_warning("没有可导出的数据")
            return
        
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            default_filename = f"设备信息_{timestamp}.csv"
            initial_dir = self.export_path if self.export_path else os.path.expanduser("~")
            default_path = os.path.join(initial_dir, default_filename)
            
            file_path, _ = QFileDialog.getSaveFileName(
                self, "保存CSV文件", default_path, "CSV文件 (*.csv);;所有文件 (*.*)"
            )
            
            if not file_path:
                return
            
            if not file_path.lower().endswith('.csv'):
                file_path += '.csv'
            
            self.export_path = os.path.dirname(file_path)
            self.export_path_input.setText(self.export_path)
            
            count = TableHelper.export_to_csv(
                self.result_table,
                file_path=file_path,
                columns={
                    1: "设备名称", 2: "型号", 3: "SN", 4: "ID", 5: "密码",
                    LAST_HEARTBEAT_COLUMN: "最后心跳",
                },
                skip_text=["查询中..."]
            )
            
            filename = os.path.basename(file_path)
            self.show_success(f"导出成功：{filename}（共{count}条数据）")
        except Exception as e:
            self.show_error(f"导出失败：{str(e)}")
    
    def on_export_json(self):
        """导出JSON"""
        import json
        if self.result_table.rowCount() == 0:
            self.show_warning("没有可导出的数据")
            return
        
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            default_filename = f"collect-dev-info_{timestamp}.json"
            initial_dir = self.export_path if self.export_path else os.path.expanduser("~")
            default_path = os.path.join(initial_dir, default_filename)
            
            file_path, _ = QFileDialog.getSaveFileName(
                self, "保存JSON文件", default_path, "JSON文件 (*.json);;所有文件 (*.*)"
            )
            
            if not file_path:
                return
            
            if not file_path.lower().endswith('.json'):
                file_path += '.json'
            
            self.export_path = os.path.dirname(file_path)
            self.export_path_input.setText(self.export_path)
            
            records = []
            for row in range(self.result_table.rowCount()):
                sn_item = self.result_table.item(row, 3)
                pwd_item = self.result_table.item(row, 5)
                if not sn_item:
                    continue
                sn = sn_item.text()
                password = pwd_item.text() if pwd_item else ""
                if not sn or sn == "查询中...":
                    continue
                query_item = self._get_row_query_item(row) or {}
                records.append({
                    "firmware": "",
                    "gatewayId": query_item.get("node") or "",
                    "sn": sn,
                    "password": password,
                    "upgradeState": 0
                })
            
            with open(file_path, 'w', encoding='utf-8') as f:
                lines = [json.dumps(r, ensure_ascii=False) for r in records]
                f.write('{"RECORDS": [\n    ')
                f.write(',\n    '.join(lines))
                f.write('\n]}')
            
            filename = os.path.basename(file_path)
            self.show_success(f"导出成功：{filename}（共{len(records)}条数据）")
        except Exception as e:
            self.show_error(f"导出失败：{str(e)}")

    def update_device_status_summary(self):
        """更新设备状态统计信息"""
        total = self.result_table.rowCount()
        online = 0
        offline = 0
        
        # 遍历表格统计在线离线数量
        for row in range(total):
            status_item = self.result_table.item(row, ONLINE_STATUS_COLUMN)
            if status_item:
                status_text = status_item.text().partition(" (")[0]
                if status_text == "在线":
                    online += 1
                elif status_text == "离线":
                    offline += 1
        
        # 显示统计信息
        self.show_success(f"查询完成：共 {total} 台设备，在线 {online} 台，离线 {offline} 台")
    
    def update_filtered_status_summary(self):
        """更新过滤后的设备状态统计信息"""
        total = self.result_table.rowCount()
        online = 0
        offline = 0
        
        # 遍历表格统计在线离线数量
        for row in range(total):
            status_item = self.result_table.item(row, ONLINE_STATUS_COLUMN)
            if status_item:
                status_text = status_item.text().partition(" (")[0]
                if status_text == "在线":
                    online += 1
                elif status_text == "离线":
                    offline += 1
        
        # 显示过滤后的统计信息
        self.show_success(f"筛选完成：共 {total} 台设备，在线 {online} 台，离线 {offline} 台")
    
    def refresh_table_display(self):
        """刷新表格显示"""
        # 确定要显示的数据
        display_data = self.filtered_results if self._has_active_filters() else self.query_results
        
        # 清空表格
        self.result_table.setRowCount(0)
        self.display_row_to_original = {}
        
        if not display_data:
            return
        
        # 重新填充表格
        self.result_table.setRowCount(len(display_data))
        
        for display_row, (original_row, item) in enumerate(sorted(display_data.items())):
            # 保存行号映射
            self.display_row_to_original[display_row] = original_row
            
            # 复选框
            checkbox = QCheckBox()
            checkbox.stateChanged.connect(self.on_checkbox_state_changed)
            checkbox_widget = QWidget()
            checkbox_widget.setStyleSheet("background-color: transparent;")
            checkbox_layout = QHBoxLayout(checkbox_widget)
            checkbox_layout.addWidget(checkbox)
            checkbox_layout.setAlignment(Qt.AlignCenter)
            checkbox_layout.setContentsMargins(0, 0, 0, 0)
            self.result_table.setCellWidget(display_row, 0, checkbox_widget)
            
            # 数据
            device_name = item.get('device_name', '')
            model = item.get('model', '')  # 型号
            sn = item.get('sn', '')
            dev_id = item.get('id', '')
            password = item.get('password', '')
            node = str(item.get('node') or item.get('p2p_node') or '')
            version = item.get('version', '')
            last_heartbeat = item.get('last_heartbeat', '')
            
            # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
            self.result_table.setItem(display_row, 1, QTableWidgetItem(device_name))
            self.result_table.setItem(display_row, 2, QTableWidgetItem(model))
            self.result_table.setItem(display_row, 3, QTableWidgetItem(sn))
            self.result_table.setItem(display_row, 4, QTableWidgetItem(dev_id))
            self.result_table.setItem(display_row, 5, QTableWidgetItem(password))
            self.result_table.setItem(display_row, ACCESS_NODE_COLUMN, QTableWidgetItem(node))
            self.result_table.setItem(display_row, VERSION_COLUMN, QTableWidgetItem(version))
            
            # 在线状态
            online_status = item.get('online', -1)
            if online_status == 1:
                status_text = "在线"
                status_color = QColor(Qt.green)
            elif online_status == 0:
                status_text = "离线"
                status_color = QColor(Qt.red)
            elif online_status == -1:
                status_text = "未找到"
                status_color = QColor(Qt.gray)
            else:
                status_text = "查询失败"
                status_color = QColor(Qt.darkYellow)
            
            status_item = self.create_status_item(status_text, status_color, item)
            self.result_table.setItem(display_row, ONLINE_STATUS_COLUMN, status_item)
            
            # 最后心跳
            self.result_table.setItem(display_row, LAST_HEARTBEAT_COLUMN, QTableWidgetItem(last_heartbeat))
        
        # 重新启用表格更新
        self.result_table.setUpdatesEnabled(True)
        self.result_table.viewport().update()
    
    def update_input_boxes_from_table(self):
        """根据表格内容更新输入框"""
        sn_list = []
        id_list = []
        
        for row in range(self.result_table.rowCount()):
            # 列顺序：选择 | 设备名称 | 型号 | SN | ID | 密码 | 接入节点 | 版本号 | 在线状态 | 最后心跳
            sn_item = self.result_table.item(row, 3)
            id_item = self.result_table.item(row, 4)
            
            if sn_item:
                sn = sn_item.text()
                if sn:
                    sn_list.append(sn)
            
            if id_item:
                dev_id = id_item.text()
                if dev_id:
                    id_list.append(dev_id)
        
        # 根据原始查询类型更新对应的输入框
        if self.query_input_type == 'sn':
            self.id_input.setPlainText('\n'.join(id_list))
        elif self.query_input_type == 'id':
            self.sn_input.setPlainText('\n'.join(sn_list))
    
    def update_input_boxes_from_filtered_table(self):
        """根据筛选后的表格内容实时更新输入框"""
        # 检查是否有筛选条件
        sn_filter = self.sn_filter_input.text().strip().lower()
        selected_model = self.model_combo.currentText()
        selected_status = self.status_combo.currentText()
        selected_version = self.version_combo.currentText()
        has_filter = self._has_active_filters(
            sn_filter,
            selected_model,
            selected_status,
            selected_version,
        )
        
        # 如果没有筛选条件，恢复原始数据
        if not has_filter:
            if self.query_input_type == 'sn':
                self.sn_input.setPlainText(self.original_sn_text)
                self.id_input.setPlainText(self.original_id_text)
            elif self.query_input_type == 'id':
                self.sn_input.setPlainText(self.original_sn_text)
                self.id_input.setPlainText(self.original_id_text)
            return
        
        # 有筛选条件时，从筛选结果中提取SN和ID（可能为空）
        sn_list = []
        id_list = []
        
        for row, result in sorted(self.filtered_results.items()):
            sn = result.get('sn', '')
            dev_id = result.get('id', '')
            if sn:
                sn_list.append(sn)
            if dev_id:
                id_list.append(dev_id)
        
        # 筛选后，两个输入框都更新为筛选结果（如果没有匹配则为空）
        self.sn_input.setPlainText('\n'.join(sn_list))
        self.id_input.setPlainText('\n'.join(id_list))
    
    def load_config(self):
        """加载配置"""
        from query_tool.utils import config_manager
        app_config = config_manager.load_app_config()
        if app_config.export_path:
            self.export_path = app_config.export_path
            self.export_path_input.setText(app_config.export_path)
        # 加载账号历史
        if app_config.phone_history:
            self.phone_input.addItems(app_config.phone_history)
            from PyQt5.QtWidgets import QCompleter
            completer = self.phone_input.completer()
            completer.setCompletionMode(QCompleter.PopupCompletion)
            completer.setCaseSensitivity(Qt.CaseInsensitive)
    
    def save_config(self):
        """保存配置"""
        from query_tool.utils import config_manager
        app_config = config_manager.load_app_config()
        app_config.export_path = self.export_path
        config_manager.save_app_config(app_config)
    
    def cleanup(self):
        """清理资源"""
        self._stop_lookup_for_exit()
        self.thread_mgr.stop_all()

    def fast_cleanup(self):
        """更新重启时快速回收后台线程。"""
        self._stop_lookup_for_exit()
        self.thread_mgr.stop_all(wait_ms=300, force=True)

    def _stop_lookup_for_exit(self):
        if self._lookup_kind is None:
            return
        self._lookup_kind = None
        self._lookup_outcome = None
        self._lookup_process.cancel()
        self._lookup_process.waitForFinished(1000)

    def refresh_theme(self):
        """主题切换时刷新样式"""
        from query_tool.utils import StyleManager
        StyleManager.apply_to_widget(self.result_table, "TABLE")
        if hasattr(self, '_splitter'):
            StyleManager.apply_to_widget(self._splitter, "SPLITTER")
        # 刷新各 Frame 样式
        for attr in ('_account_frame', '_filter_frame', '_batch_frame', '_export_frame'):
            if hasattr(self, attr):
                self._apply_plain_result_toolbar_style(getattr(self, attr))
        # 刷新输入框
        if hasattr(self, 'sn_input'):
            self.sn_input.setStyleSheet(StyleManager.get_PLAINTEXT_EDIT_TABLE())
        if hasattr(self, 'id_input'):
            self.id_input.setStyleSheet(StyleManager.get_PLAINTEXT_EDIT_TABLE())
        if hasattr(self, 'sn_filter_input'):
            self.sn_filter_input.setStyleSheet(StyleManager.get_READONLY_INPUT())
        if hasattr(self, 'export_path_input'):
            self.export_path_input.setStyleSheet(StyleManager.get_READONLY_INPUT())
        if hasattr(self, 'match_count_label'):
            self.match_count_label.setStyleSheet(f"color: {t('text_primary')}; font-size: 12px; border: none;")
        # 刷新分割线
        if hasattr(self, '_separator1'):
            self._separator1.setStyleSheet(f"QFrame {{ background-color: {t('border')}; border: none; }}")
        if hasattr(self, '_separator2'):
            self._separator2.setStyleSheet(f"QFrame {{ background-color: {t('border')}; border: none; }}")
        if hasattr(self, '_separator3'):
            self._separator3.setStyleSheet(f"QFrame {{ background-color: {t('border')}; border: none; }}")
    
    # ===== 账号查询相关方法 =====
    
    def on_phone_query(self):
        """账号查询按钮点击"""
        if self._lookup_kind is not None:
            if self._lookup_kind == "account":
                self._cancel_lookup()
            return

        phone = self.phone_input.currentText().strip()
        account_type = self.get_selected_account_query_type()
        
        if not phone:
            self.show_warning("请输入账号")
            return
        
        # 检查账号密码
        env, username, password = get_account_config()
        if not username or not password:
            prompt_configure_account(self, account_type="device")
            return
        
        # 清空SN和ID文本框
        self.sn_input.clear()
        self.id_input.clear()
        
        self.query_input_type = None
        self.query_input_list = []
        self._reset_query_results()
        self._start_lookup(
            "account",
            phone=phone,
            env=env,
            username=username,
            password=password,
            account_type=account_type,
        )
    
    def on_phone_query_success(self, results, models):
        """账号查询成功"""
        if results and results[0].get('env') and results[0]['env'] != config_manager.get_active_environment():
            return
        self.phone_query_results = results
        
        # 添加账号到历史
        phone = self.phone_input.currentText().strip()
        self.add_phone_to_history(phone)
        
        # 恢复按钮
        self.phone_query_btn.setEnabled(True)
        self.phone_query_btn.setText("账号查询")
        
        if not results:
            self.show_warning("该账号暂无绑定设备")
            return
        
        # 提取SN和ID列表
        sn_list = [device.get('sn', '') for device in results if device.get('sn')]
        id_list = [device.get('id', '') for device in results if device.get('id')]
        
        # 填充到输入框
        self.sn_input.setPlainText('\n'.join(sn_list))
        self.id_input.setPlainText('\n'.join(id_list))
        
        # 设置查询类型和输入列表
        self.query_input_type = 'sn'
        self.query_input_list = sn_list
        
        # 保存查询结果到 self.query_results（使用行号作为key）
        self.query_results = {}
        for row, device in enumerate(results):
            self.query_results[row] = device
        
        # 设置总数和初始化计数
        self.total_count = len(results)
        self.online_count = 0
        self.offline_count = 0
        
        # 清空筛选条件
        self._reset_filter_controls()
        
        # 保存原始SN和ID列表
        self.original_sn_list = sn_list.copy()
        self.original_id_list = id_list.copy()
        self.original_sn_text = self.sn_input.toPlainText()
        self.original_id_text = self.id_input.toPlainText()
        
        # 初始化表格
        self.on_query_init_success()
        
        # 填充每一行数据
        for row, device in enumerate(results):
            self.on_single_result(row, device)
        
        # 完成查询流程
        self.on_query_complete()
        
        self.show_success(f"账号查询完成，共找到 {len(results)} 台设备")
    
    def add_phone_to_history(self, phone):
        """添加账号到历史"""
        from query_tool.utils import config_manager
        app_config = config_manager.load_app_config()
        
        if phone in app_config.phone_history:
            app_config.phone_history.remove(phone)
        
        app_config.phone_history.insert(0, phone)
        app_config.phone_history = app_config.phone_history[:5]
        
        self.phone_input.clear()
        self.phone_input.addItems(app_config.phone_history)
        
        config_manager.save_app_config(app_config)

    def get_selected_account_query_type(self):
        """获取当前账号查询类型"""
        if not hasattr(self, 'account_type_combo'):
            return "mobile"
        return self.account_type_combo.currentData() or "mobile"

    def on_account_query_type_changed(self, *_args):
        """账号查询类型切换"""
        placeholder_map = {
            "mobile": "请输入手机号...",
            "id": "请输入用户ID...",
            "username": "请输入用户名...",
            "email": "请输入邮箱...",
        }
        account_type = self.get_selected_account_query_type()
        self.phone_input.lineEdit().setPlaceholderText(
            placeholder_map.get(account_type, "请输入账号...")
        )
    
    # ===== 筛选相关方法 =====

    def _update_filter_control_enabled_states(self):
        """根据当前查询结果刷新筛选控件启用状态。"""
        has_results = bool(self.query_results)
        self.sn_filter_input.setEnabled(has_results)
        self.model_combo.setEnabled(bool(self.all_models))
        self.status_combo.setEnabled(has_results)
        self.version_combo.setEnabled(bool(self.all_versions))

    def _reset_filter_controls(self):
        """重置筛选控件及其状态。"""
        self.sn_filter_input.blockSignals(True)
        self.sn_filter_input.clear()
        self.sn_filter_input.blockSignals(False)

        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItem("全部")
        self.model_combo.blockSignals(False)

        self.status_combo.blockSignals(True)
        self.status_combo.clear()
        for status in self.STATUS_FILTER_OPTIONS:
            self.status_combo.addItem(status)
        self.status_combo.blockSignals(False)

        self.version_combo.blockSignals(True)
        self.version_combo.clear()
        self.version_combo.addItem("全部")
        self.version_combo.blockSignals(False)

        self.all_models = set()
        self.all_versions = set()
        self.current_sn_filter = ""
        self.current_model_filter = None
        self.current_status_filter = None
        self.current_version_filter = None
        self.filtered_results = {}
        self.match_count_label.setText("数量: 0 / 0")
        self._update_filter_control_enabled_states()

    def _has_active_filters(
        self,
        sn_filter=None,
        selected_model=None,
        selected_status=None,
        selected_version=None,
    ):
        """判断当前是否存在有效筛选条件。"""
        if sn_filter is None:
            sn_filter = self.sn_filter_input.text().strip().lower()
        if selected_model is None:
            selected_model = self.model_combo.currentText()
        if selected_status is None:
            selected_status = self.status_combo.currentText()
        if selected_version is None:
            selected_version = self.version_combo.currentText()
        return (
            bool(sn_filter)
            or selected_model != "全部"
            or selected_status != "全部"
            or selected_version != "全部"
        )

    @staticmethod
    def _matches_status_filter(result, selected_status):
        """判断设备是否匹配状态筛选条件。"""
        if selected_status == "在线":
            return result.get('online', -1) == 1
        if selected_status == "离线":
            return result.get('online', -1) == 0
        return True
    
    def update_filter_combos(self):
        """更新型号、状态和版本下拉框"""
        # 收集所有型号和版本号
        self.all_models = set()
        self.all_versions = set()
        
        for row, result in self.query_results.items():
            model = result.get('model', '')
            if model:
                self.all_models.add(model)
            version = result.get('version', '')
            if version:
                self.all_versions.add(version)
        
        # 更新型号下拉框
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItem("全部")
        for model in sorted(self.all_models):
            self.model_combo.addItem(model)
        self.model_combo.blockSignals(False)

        # 更新状态下拉框
        self.status_combo.blockSignals(True)
        self.status_combo.clear()
        for status in self.STATUS_FILTER_OPTIONS:
            self.status_combo.addItem(status)
        self.status_combo.blockSignals(False)
        
        # 更新版本下拉框
        self.version_combo.blockSignals(True)
        self.version_combo.clear()
        self.version_combo.addItem("全部")
        for version in sorted(self.all_versions):
            self.version_combo.addItem(version)
        self.version_combo.blockSignals(False)
        
        # 重置筛选
        self.current_sn_filter = ""
        self.current_model_filter = None
        self.current_status_filter = None
        self.current_version_filter = None
        self.filtered_results = {}
        self._update_filter_control_enabled_states()
    
    def on_filter_changed(self):
        """筛选条件变化"""
        sender = self.sender()
        
        # 获取当前筛选条件
        sn_filter = self.sn_filter_input.text().strip().lower()
        selected_model = self.model_combo.currentText()
        selected_status = self.status_combo.currentText()
        selected_version = self.version_combo.currentText()
        
        # 根据触发源处理逻辑
        if sender == self.sn_filter_input:
            # SN筛选时，型号、状态和版本自动选择"全部"
            if sn_filter:
                self.model_combo.blockSignals(True)
                self.model_combo.setCurrentText("全部")
                self.model_combo.blockSignals(False)

                self.status_combo.blockSignals(True)
                self.status_combo.setCurrentText("全部")
                self.status_combo.blockSignals(False)
                
                self.version_combo.blockSignals(True)
                self.version_combo.setCurrentText("全部")
                self.version_combo.blockSignals(False)
                
                selected_model = "全部"
                selected_status = "全部"
                selected_version = "全部"
        
        elif sender == self.model_combo:
            # 选择型号时，清空SN筛选
            if selected_model != "全部":
                self.sn_filter_input.blockSignals(True)
                self.sn_filter_input.clear()
                self.sn_filter_input.blockSignals(False)
                sn_filter = ""
            
            # 更新版本下拉框以匹配当前筛选条件下的版本
            self.update_version_combo_by_filters(selected_model, selected_status)
            selected_version = self.version_combo.currentText()

        elif sender == self.status_combo:
            # 选择状态时，清空SN筛选
            if selected_status != "全部":
                self.sn_filter_input.blockSignals(True)
                self.sn_filter_input.clear()
                self.sn_filter_input.blockSignals(False)
                sn_filter = ""

            # 更新版本下拉框以匹配当前筛选条件下的版本
            self.update_version_combo_by_filters(selected_model, selected_status)
            selected_version = self.version_combo.currentText()
        
        elif sender == self.version_combo:
            # 选择版本时，清空SN筛选
            if selected_version != "全部":
                self.sn_filter_input.blockSignals(True)
                self.sn_filter_input.clear()
                self.sn_filter_input.blockSignals(False)
                sn_filter = ""
        
        # 应用筛选
        self.apply_filters(sn_filter, selected_model, selected_status, selected_version)
    
    def update_version_combo_by_filters(self, selected_model, selected_status):
        """根据型号和状态更新版本下拉框"""
        # 获取当前选中的版本
        current_version = self.version_combo.currentText()
        
        # 阻止信号
        self.version_combo.blockSignals(True)
        self.version_combo.clear()
        self.version_combo.addItem("全部")
        
        # 提取对应型号的所有版本号
        versions = set()
        
        for row, result in self.query_results.items():
            # 按型号筛选
            if selected_model != "全部":
                if result.get('model', '') != selected_model:
                    continue

            # 按状态筛选
            if not self._matches_status_filter(result, selected_status):
                continue
            
            # 提取版本号
            version = result.get('version', '')
            if version:
                versions.add(version)
        
        # 添加版本号到下拉框
        for version in sorted(versions):
            self.version_combo.addItem(version)
        
        # 恢复之前选中的版本（如果存在）
        index = self.version_combo.findText(current_version)
        if index >= 0:
            self.version_combo.setCurrentIndex(index)
        else:
            self.version_combo.setCurrentIndex(0)
        
        self.version_combo.blockSignals(False)
    
    def apply_filters(self, sn_filter, selected_model, selected_status, selected_version):
        """应用筛选条件"""
        # 检查是否有任何筛选条件
        has_filter = self._has_active_filters(
            sn_filter,
            selected_model,
            selected_status,
            selected_version,
        )
        self.current_sn_filter = sn_filter
        self.current_model_filter = None if selected_model == "全部" else selected_model
        self.current_status_filter = None if selected_status == "全部" else selected_status
        self.current_version_filter = None if selected_version == "全部" else selected_version
        
        # 筛选设备
        self.filtered_results = {}
        
        if has_filter:
            for row, result in self.query_results.items():
                # 按SN筛选（按位匹配，从开头匹配）
                if sn_filter:
                    sn = result.get('sn', '').lower()
                    if not sn.startswith(sn_filter):
                        continue
                
                # 按型号筛选
                if selected_model != "全部":
                    if result.get('model', '') != selected_model:
                        continue

                # 按状态筛选
                if not self._matches_status_filter(result, selected_status):
                    continue
                
                # 按版本筛选
                if selected_version != "全部":
                    if result.get('version', '') != selected_version:
                        continue
                
                self.filtered_results[row] = result
        
        # 清除全选框状态
        self.select_all_checkbox.blockSignals(True)
        self.select_all_checkbox.setChecked(False)
        self.select_all_checkbox.blockSignals(False)
        
        # 更新表格显示
        self.refresh_table_display()
        
        # 更新数量显示
        if has_filter:
            filtered_count = len(self.filtered_results)
            total_count = len(self.query_results)
            self.match_count_label.setText(f"数量: {filtered_count} / {total_count}")
        else:
            total_count = len(self.query_results)
            self.match_count_label.setText(f"数量: {total_count} / {total_count}")
        
        # 实时更新SN和ID文本框数据
        self.update_input_boxes_from_filtered_table()
        
        # 更新统计信息
        if has_filter:
            self.update_filtered_status_summary()
        else:
            self.update_device_status_summary()



