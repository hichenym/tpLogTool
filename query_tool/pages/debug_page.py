"""
设备调试页面
提供 Seetong 登录、设备登录和命令交互功能
"""
from datetime import datetime
import locale
from pathlib import Path
import re
import time
import weakref

from PyQt5.QtCore import QEvent, QMimeData, QPoint, QRect, QSize, QThread, QTimer, Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices, QDrag, QFontMetrics, QIcon, QImage, QKeySequence, QPixmap, QTextCharFormat, QTextCursor
from PyQt5.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QListWidget,
    QListWidgetItem,
    QScrollBar,
    QScrollArea,
    QStackedWidget,
    QTabBar,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .base_page import BasePage
from .page_registry import register_page
from query_tool.utils import StyleManager, config_manager, get_account_config, get_seetong_account_config
from query_tool.utils.theme_manager import t
from query_tool.utils.siot_debug import (
    DEFAULT_COMMAND_TIMEOUT_MS,
    SESSION_DISCONNECTED_MESSAGE,
    SiotDebugWorker,
    is_getsystemcfg_command,
    is_startlogp2p_command,
    is_syscmd_family_command,
    parse_startlogp2p_level,
)
from query_tool.widgets.adaptive_dialog import AdaptiveDialog
from query_tool.widgets.custom_widgets import prompt_configure_account, set_dark_title_bar


class FlowLayout(QLayout):
    """支持自动换行的流式布局。"""

    def __init__(self, parent=None, margin=0, h_spacing=4, v_spacing=4):
        super().__init__(parent)
        self._items = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientations(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        margins = self.contentsMargins()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def horizontalSpacing(self):
        return self._h_spacing

    def verticalSpacing(self):
        return self._v_spacing

    def _do_layout(self, rect, test_only):
        left, top, right, bottom = self.getContentsMargins()
        effective_rect = rect.adjusted(left, top, -right, -bottom)
        x = effective_rect.x()
        y = effective_rect.y()
        line_height = 0

        for item in self._items:
            space_x = self.horizontalSpacing()
            space_y = self.verticalSpacing()
            hint = item.sizeHint()
            next_x = x + hint.width() + space_x

            if line_height > 0 and next_x - space_x > effective_rect.right() + 1:
                x = effective_rect.x()
                y = y + line_height + space_y
                next_x = x + hint.width() + space_x
                line_height = 0

            if not test_only:
                item.setGeometry(QRect(x, y, hint.width(), hint.height()))

            x = next_x
            line_height = max(line_height, hint.height())

        return y + line_height - rect.y() + bottom


class SessionTabBar(QTabBar):
    close_requested = pyqtSignal(str)

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self._owner = owner
        self.setMouseTracking(True)
        self.setUsesScrollButtons(False)
        self.setExpanding(False)
        self.setElideMode(Qt.ElideNone)
        self._hovered_index = -1

    def add_close_button(self, index: int, device_sn: str):
        button = QToolButton(self)
        button.setObjectName("debugSessionCloseButton")
        button.setProperty("session_status", "disconnected")
        button.setAutoRaise(True)
        button.setFixedSize(18, 18)
        button.installEventFilter(self)
        button.clicked.connect(
            lambda _checked=False, sn=device_sn, action_button=button:
                self._handle_tab_action_click(action_button, sn)
        )
        self.setTabButton(index, QTabBar.RightSide, button)
        self._update_tab_action_button(index, button)
        self._owner._refresh_after_tab_change()

    def mouseMoveEvent(self, event):
        self._show_close_button(self.tabAt(event.pos()))
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._show_close_button(-1)
        super().leaveEvent(event)

    def eventFilter(self, watched, event):
        if (
            watched.objectName() == "debugSessionCloseButton"
            and event.type() == QEvent.Enter
        ):
            hovered_index = next(
                (
                    index
                    for index in range(self.count())
                    if self.tabButton(index, QTabBar.RightSide) is watched
                ),
                -1,
            )
            self._show_close_button(hovered_index)
        return super().eventFilter(watched, event)

    def _show_close_button(self, visible_index: int):
        self._hovered_index = visible_index
        for index in range(self.count()):
            button = self.tabButton(index, QTabBar.RightSide)
            if button is not None:
                self._update_tab_action_button(index, button)

    def set_tab_status(self, index: int, state: str):
        button = self.tabButton(index, QTabBar.RightSide)
        if button is None:
            return
        button.setProperty("session_status", state)
        self._update_tab_action_button(index, button)

    def _handle_tab_action_click(self, button: QToolButton, device_sn: str):
        if button.property("close_visible"):
            self.close_requested.emit(device_sn)

    def refresh_action_buttons(self):
        for index in range(self.count()):
            button = self.tabButton(index, QTabBar.RightSide)
            if button is not None:
                self._update_tab_action_button(index, button)

    def _update_tab_action_button(self, index: int, button: QToolButton):
        state = button.property("session_status") or "disconnected"
        show_close = index == self._hovered_index
        button.setText("×" if show_close else "●")
        if show_close:
            button.setToolTip("断开并关闭此设备")
        else:
            status_labels = {
                "connecting": "连接中",
                "connected": "已连接",
                "failed": "连接失败",
                "disconnected": "未登录",
            }
            button.setToolTip(status_labels.get(state, status_labels["disconnected"]))
        button.setStyleSheet(
            DebugPage._get_session_tab_action_stylesheet(state, show_close)
        )
        button.setProperty("close_visible", show_close)
        button.setCursor(Qt.PointingHandCursor if show_close else Qt.ArrowCursor)
        button.setVisible(True)

    def wheelEvent(self, event):
        vertical_delta = event.angleDelta().y()
        horizontal_delta = event.angleDelta().x()
        delta = vertical_delta or horizontal_delta
        if delta:
            scroll_bar = self._owner.tab_scroll_area.horizontalScrollBar()
            step = max(60, scroll_bar.singleStep())
            movement = round(delta * step / 120)
            if vertical_delta:
                movement = -movement
            scroll_bar.setValue(scroll_bar.value() + movement)
            event.accept()
            return
        super().wheelEvent(event)


class SessionTabWidget(QWidget):
    currentChanged = pyqtSignal(int)
    SCROLL_INDICATOR_HEIGHT = 6

    def __init__(self, parent=None):
        super().__init__(parent)
        self._corner_widget = None
        self._syncing_scroll_indicator = False

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.header_layout = QHBoxLayout()
        self.header_layout.setContentsMargins(0, 0, 0, 0)
        self.header_layout.setSpacing(0)
        root_layout.addLayout(self.header_layout)

        self.tabs_column = QWidget(self)
        tabs_column_layout = QVBoxLayout(self.tabs_column)
        tabs_column_layout.setContentsMargins(0, 0, 0, 0)
        tabs_column_layout.setSpacing(0)

        self.tab_scroll_area = QScrollArea(self.tabs_column)
        self.tab_scroll_area.setObjectName("debugSessionTabScrollArea")
        self.tab_scroll_area.setFrameShape(QFrame.NoFrame)
        self.tab_scroll_area.setWidgetResizable(False)
        self.tab_scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tab_scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.session_tab_bar = SessionTabBar(self, self.tab_scroll_area)
        self.session_tab_bar.setObjectName("debugSessionTabBar")
        self.tab_scroll_area.setWidget(self.session_tab_bar)
        tabs_column_layout.addWidget(self.tab_scroll_area)
        self.header_layout.addWidget(self.tabs_column, 1)

        self.scroll_indicator = QScrollBar(Qt.Horizontal, self.tabs_column)
        self.scroll_indicator.setObjectName("debugSessionScrollIndicator")
        self.scroll_indicator.setFixedHeight(self.SCROLL_INDICATOR_HEIGHT)
        self.scroll_indicator.setFocusPolicy(Qt.NoFocus)
        self.scroll_indicator.setStyleSheet(self._get_scroll_indicator_stylesheet())
        self.scroll_indicator.hide()
        tabs_column_layout.addWidget(self.scroll_indicator)

        self.stack = QStackedWidget(self)
        self.stack.setObjectName("debugSessionStack")
        root_layout.addWidget(self.stack, 1)

        self.session_tab_bar.currentChanged.connect(self._on_tab_changed)
        native_scroll_bar = self.tab_scroll_area.horizontalScrollBar()
        native_scroll_bar.setSingleStep(80)
        native_scroll_bar.valueChanged.connect(self._sync_scroll_indicator)
        native_scroll_bar.rangeChanged.connect(self._sync_scroll_indicator)
        self.scroll_indicator.valueChanged.connect(self._on_scroll_indicator_changed)

    @staticmethod
    def _get_scroll_indicator_stylesheet():
        return f"""
        QScrollBar:horizontal {{
            border: none;
            background: {t('bg_mid')};
            height: {SessionTabWidget.SCROLL_INDICATOR_HEIGHT}px;
            margin: 0px;
        }}
        QScrollBar::handle:horizontal {{
            background: {t('border_hover')};
            border-radius: 2px;
            min-width: 18px;
        }}
        QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
            width: 0px;
            background: transparent;
        }}
        QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
            background: {t('bg_mid')};
        }}
        """

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self._refresh_tab_strip)

    def _refresh_tab_strip(self):
        natural_size = self.session_tab_bar.sizeHint()
        tab_height = max(1, natural_size.height())
        viewport_width = self.tab_scroll_area.viewport().width()
        self.session_tab_bar.setMinimumWidth(0)
        self.session_tab_bar.setMinimumHeight(tab_height)
        self.session_tab_bar.resize(max(natural_size.width(), viewport_width), tab_height)
        last_tab_width = (
            self.session_tab_bar.tabRect(self.session_tab_bar.count() - 1).right() + 1
            if self.session_tab_bar.count()
            else 0
        )
        tab_width = max(viewport_width, last_tab_width)
        self.session_tab_bar.setMinimumWidth(tab_width)
        self.session_tab_bar.resize(tab_width, tab_height)
        self.tab_scroll_area.setFixedHeight(tab_height)
        self._sync_scroll_indicator()

    def _refresh_after_tab_change(self):
        self._refresh_tab_strip()
        QTimer.singleShot(0, self._refresh_tab_strip)

    def _sync_scroll_indicator(self, *_args):
        if self._syncing_scroll_indicator:
            return

        native_scroll_bar = self.tab_scroll_area.horizontalScrollBar()
        overflows = native_scroll_bar.maximum() > native_scroll_bar.minimum()
        self._syncing_scroll_indicator = True
        self.scroll_indicator.setRange(
            native_scroll_bar.minimum(), native_scroll_bar.maximum()
        )
        self.scroll_indicator.setPageStep(native_scroll_bar.pageStep())
        self.scroll_indicator.setSingleStep(native_scroll_bar.singleStep())
        self.scroll_indicator.setValue(native_scroll_bar.value())
        self.scroll_indicator.setVisible(overflows)
        self.scroll_indicator.setEnabled(overflows)
        self._syncing_scroll_indicator = False

    def _on_scroll_indicator_changed(self, value):
        if not self._syncing_scroll_indicator:
            self.tab_scroll_area.horizontalScrollBar().setValue(value)

    def _on_tab_changed(self, index):
        if 0 <= index < self.stack.count():
            self.stack.setCurrentIndex(index)
            QTimer.singleShot(0, lambda selected=index: self._ensure_tab_visible(selected))
        self.currentChanged.emit(index)

    def _ensure_tab_visible(self, index):
        if index < 0 or index >= self.session_tab_bar.count():
            return
        tab_rect = self.session_tab_bar.tabRect(index)
        scroll_bar = self.tab_scroll_area.horizontalScrollBar()
        viewport_width = self.tab_scroll_area.viewport().width()
        if tab_rect.left() < scroll_bar.value():
            scroll_bar.setValue(tab_rect.left())
        elif tab_rect.right() >= scroll_bar.value() + viewport_width:
            scroll_bar.setValue(tab_rect.right() - viewport_width + 1)

    def addTab(self, widget, title):
        index = self.stack.addWidget(widget)
        self.session_tab_bar.insertTab(index, title)
        self._refresh_after_tab_change()
        return index

    def removeTab(self, index):
        widget = self.stack.widget(index)
        self.stack.removeWidget(widget)
        self.session_tab_bar.removeTab(index)
        self._refresh_after_tab_change()

    def setCornerWidget(self, widget, _corner=Qt.TopRightCorner):
        if self._corner_widget is not None:
            self.header_layout.removeWidget(self._corner_widget)
            self._corner_widget.hide()
        self._corner_widget = widget
        if widget is not None:
            widget.setParent(self)
            self.header_layout.addWidget(widget)

    def tabBar(self):
        return self.session_tab_bar

    def widget(self, index):
        return self.stack.widget(index)

    def currentWidget(self):
        return self.stack.currentWidget()

    def indexOf(self, widget):
        return self.stack.indexOf(widget)

    def currentIndex(self):
        return self.session_tab_bar.currentIndex()

    def setCurrentIndex(self, index):
        self.session_tab_bar.setCurrentIndex(index)

    def setCurrentWidget(self, widget):
        index = self.indexOf(widget)
        if index >= 0:
            self.setCurrentIndex(index)

    def tabText(self, index):
        return self.session_tab_bar.tabText(index)

    def setTabText(self, index, title):
        self.session_tab_bar.setTabText(index, title)
        self._refresh_after_tab_change()

    def setTabToolTip(self, index, tool_tip):
        self.session_tab_bar.setTabToolTip(index, tool_tip)


class HistoryLineEdit(QLineEdit):
    """支持上下键切换历史命令的输入框。"""

    history_prev_requested = pyqtSignal()
    history_next_requested = pyqtSignal()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Up:
            self.history_prev_requested.emit()
            return
        if event.key() == Qt.Key_Down:
            self.history_next_requested.emit()
            return
        super().keyPressEvent(event)


class PathDisplayLabel(QLabel):
    """支持双击打开目录的路径标签。"""

    double_clicked = pyqtSignal()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.double_clicked.emit()
        super().mouseDoubleClickEvent(event)


class NoWheelComboBox(QComboBox):
    """禁用滚轮切换，避免误操作。"""

    def wheelEvent(self, event):
        event.ignore()


class DraggableShortcutButton(QPushButton):
    """支持拖拽排序的快捷按钮。"""

    reorder_requested = pyqtSignal(str, str)

    MIME_TYPE = "application/x-tplogtool-shortcut"

    def __init__(self, command: str, parent=None):
        super().__init__(command, parent)
        self.command = command
        self._drag_start_pos = None
        self.setAcceptDrops(True)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_start_pos = event.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if not (event.buttons() & Qt.LeftButton):
            super().mouseMoveEvent(event)
            return
        if self._drag_start_pos is None:
            super().mouseMoveEvent(event)
            return
        if (event.pos() - self._drag_start_pos).manhattanLength() < QApplication.startDragDistance():
            super().mouseMoveEvent(event)
            return

        drag = QDrag(self)
        mime_data = QMimeData()
        mime_data.setData(self.MIME_TYPE, self.command.encode("utf-8"))
        drag.setMimeData(mime_data)
        drag.exec_(Qt.MoveAction)
        self._drag_start_pos = None

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(self.MIME_TYPE):
            dragged_command = bytes(event.mimeData().data(self.MIME_TYPE)).decode("utf-8", errors="ignore")
            if dragged_command and dragged_command != self.command:
                event.acceptProposedAction()
                return
        event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat(self.MIME_TYPE):
            dragged_command = bytes(event.mimeData().data(self.MIME_TYPE)).decode("utf-8", errors="ignore")
            if dragged_command and dragged_command != self.command:
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event):
        if not event.mimeData().hasFormat(self.MIME_TYPE):
            event.ignore()
            return

        dragged_command = bytes(event.mimeData().data(self.MIME_TYPE)).decode("utf-8", errors="ignore")
        if not dragged_command or dragged_command == self.command:
            event.ignore()
            return

        self.reorder_requested.emit(dragged_command, self.command)
        event.acceptProposedAction()


class HistorySuggestionPopup(QFrame):
    """璋冭瘯鍛戒护鍘嗗彶鍊欓€夊脊灞傘€?"""

    command_clicked = pyqtSignal(str)
    delete_requested = pyqtSignal(str)

    MAX_VISIBLE_ITEMS = 5
    MIN_WIDTH = 140
    MAX_WIDTH = 420
    HORIZONTAL_PADDING = 22
    VERTICAL_PADDING = 6

    def __init__(self, parent=None):
        super().__init__(parent, Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFrameShape(QFrame.StyledPanel)
        self.setObjectName("historySuggestionPopup")
        self.setFocusPolicy(Qt.NoFocus)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)

        self.list_widget = QListWidget(self)
        self.list_widget.setFocusPolicy(Qt.NoFocus)
        self.list_widget.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list_widget.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list_widget.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list_widget.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list_widget.setTextElideMode(Qt.ElideMiddle)
        self.list_widget.itemClicked.connect(self._on_item_clicked)
        self.list_widget.itemActivated.connect(self._on_item_clicked)
        self.list_widget.currentRowChanged.connect(self._refresh_row_styles)
        layout.addWidget(self.list_widget)

        self.refresh_theme()
        self.hide()

    def refresh_theme(self):
        self.setStyleSheet(
            f"""
            QFrame#historySuggestionPopup {{
                background-color: {t('bg_mid')};
                border: 1px solid {t('border')};
                border-radius: 4px;
            }}
            QListWidget {{
                background-color: transparent;
                color: {t('text_primary')};
                border: none;
                outline: none;
                padding: 2px;
                show-decoration-selected: 0;
            }}
            QListWidget::item {{
                padding: 0px;
                margin: 0px;
                border: none;
            }}
            QListWidget::item:selected {{
                background-color: transparent;
                color: {t('text_primary')};
                padding: 0px;
                margin: 0px;
                border: none;
            }}
            """
        )
        self._refresh_row_styles()

    def set_suggestions(self, suggestions):
        self.list_widget.clear()
        for command in suggestions:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, command)
            self.list_widget.addItem(item)
            row_widget = self._create_row_widget(command, item)
            item.setSizeHint(row_widget.sizeHint())
            self.list_widget.setItemWidget(item, row_widget)
        self.list_widget.setCurrentRow(-1)
        self.list_widget.clearSelection()
        self._refresh_row_styles()

    def current_value(self):
        if not self.has_active_selection():
            return ""
        item = self.list_widget.currentItem()
        return self._item_command(item)

    def has_suggestions(self):
        return self.list_widget.count() > 0

    def has_active_selection(self):
        return self.list_widget.currentItem() is not None and self.list_widget.currentRow() >= 0

    def select_next(self):
        count = self.list_widget.count()
        if count <= 0:
            return
        current_row = self.list_widget.currentRow()
        next_row = 0 if current_row < 0 else min(count - 1, current_row + 1)
        next_item = self.list_widget.item(next_row)
        self.list_widget.setCurrentRow(next_row)
        if next_item is not None:
            self.list_widget.setCurrentItem(next_item)
            self.list_widget.scrollToItem(next_item)
        self._refresh_row_styles()

    def select_prev(self):
        count = self.list_widget.count()
        if count <= 0:
            return
        current_row = self.list_widget.currentRow()
        prev_row = count - 1 if current_row < 0 else max(0, current_row - 1)
        prev_item = self.list_widget.item(prev_row)
        self.list_widget.setCurrentRow(prev_row)
        if prev_item is not None:
            self.list_widget.setCurrentItem(prev_item)
            self.list_widget.scrollToItem(prev_item)
        self._refresh_row_styles()

    def show_popup(self, anchor_pos: QPoint, width_hint: int):
        if not self.has_suggestions():
            self.hide()
            return

        popup_size = self._popup_size(width_hint)
        popup_width = popup_size.width()
        popup_height = popup_size.height()
        parent_widget = self.parentWidget()
        x = anchor_pos.x()
        y = anchor_pos.y()
        if parent_widget is not None:
            max_x = max(4, parent_widget.width() - popup_width - 4)
            x = max(4, min(x, max_x))
            if y + popup_height > parent_widget.height() - 4:
                y = max(4, anchor_pos.y() - popup_height - 6)

        self.resize(popup_width, popup_height)
        self.move(x, y)
        self.show()
        self.raise_()

    def _popup_size(self, width_hint: int) -> QSize:
        row_height = self.list_widget.sizeHintForRow(0)
        if row_height <= 0:
            row_height = max(self.list_widget.fontMetrics().height() + 6, 22)
        visible_rows = min(self.list_widget.count(), self.MAX_VISIBLE_ITEMS)
        max_text_width = 0
        for index in range(self.list_widget.count()):
            item = self.list_widget.item(index)
            if item is None:
                continue
            row_widget = self.list_widget.itemWidget(item)
            if row_widget is not None:
                max_text_width = max(max_text_width, row_widget.sizeHint().width())
            else:
                max_text_width = max(max_text_width, self.list_widget.fontMetrics().horizontalAdvance(self._item_command(item)))

        popup_width = max_text_width + self.HORIZONTAL_PADDING
        popup_width = max(self.MIN_WIDTH, popup_width)
        popup_width = min(popup_width, int(width_hint or self.MAX_WIDTH), self.MAX_WIDTH)
        popup_height = row_height * visible_rows + self.VERTICAL_PADDING
        return QSize(popup_width, popup_height)

    def _on_item_clicked(self, item):
        if item is not None:
            self.list_widget.setCurrentItem(item)
            self.command_clicked.emit(self._item_command(item))

    def _create_row_widget(self, command, item):
        row_widget = HistorySuggestionRowWidget(command, self.list_widget)
        row_widget.command_clicked.connect(lambda _cmd, list_item=item: self._on_row_command_clicked(list_item))
        row_widget.delete_requested.connect(lambda cmd: self.delete_requested.emit(cmd))
        return row_widget

    def _on_row_command_clicked(self, item):
        if item is not None:
            self.list_widget.setCurrentItem(item)
            self.command_clicked.emit(self._item_command(item))

    def _refresh_row_styles(self, _row=None):
        current_item = self.list_widget.currentItem()
        for index in range(self.list_widget.count()):
            item = self.list_widget.item(index)
            row_widget = self.list_widget.itemWidget(item)
            if row_widget is not None:
                row_widget.refresh_theme(selected=item is current_item)

    @staticmethod
    def _item_command(item):
        if item is None:
            return ""
        return item.data(Qt.UserRole) or item.text() or ""


class HistorySuggestionRowWidget(QWidget):
    """鍘嗗彶鍛戒护鍊欓€夎锛屾敮鎸侀€夋嫨鍜屽垹闄ゃ€?"""

    command_clicked = pyqtSignal(str)
    delete_requested = pyqtSignal(str)

    def __init__(self, command: str, parent=None):
        super().__init__(parent)
        self.command = command
        self.setObjectName("historySuggestionRow")
        self.setAttribute(Qt.WA_StyledBackground, True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(4)

        self.command_button = QPushButton(command, self)
        self.command_button.setObjectName("historySuggestionCommandButton")
        self.command_button.setFocusPolicy(Qt.NoFocus)
        self.command_button.setFlat(True)
        self.command_button.clicked.connect(self._emit_command_clicked)

        self.delete_button = QPushButton("x", self)
        self.delete_button.setObjectName("historySuggestionDeleteButton")
        self.delete_button.setFocusPolicy(Qt.NoFocus)
        self.delete_button.setFixedSize(18, 18)
        self.delete_button.setToolTip("Delete history command")
        self.delete_button.clicked.connect(self._emit_delete_requested)

        layout.addWidget(self.command_button, 1)
        layout.addWidget(self.delete_button, 0)

        self.refresh_theme(selected=False)

    def refresh_theme(self, selected=False):
        row_background = t("selection_bg") if selected else "transparent"
        delete_hover_background = t("bg_hover") if not selected else t("border")
        self.setStyleSheet(
            f"""
            QWidget#historySuggestionRow {{
                background-color: {row_background};
                border: none;
                border-radius: 3px;
            }}
            QPushButton#historySuggestionCommandButton {{
                border: none;
                background-color: {row_background};
                color: {t('text_primary')};
                padding: 0px;
                margin: 0px;
                text-align: left;
            }}
            QPushButton#historySuggestionCommandButton:hover {{
                background-color: {row_background};
            }}
            QPushButton#historySuggestionCommandButton:pressed {{
                background-color: {row_background};
            }}
            QPushButton#historySuggestionDeleteButton {{
                border: none;
                background-color: {row_background};
                color: {t('text_hint')};
                padding: 0px;
                margin: 0px;
                text-align: center;
                font-weight: bold;
                border-radius: 9px;
            }}
            QPushButton#historySuggestionDeleteButton:hover {{
                color: {t('status_offline')};
                background-color: {delete_hover_background};
            }}
            QPushButton#historySuggestionDeleteButton:pressed {{
                background-color: {delete_hover_background};
            }}
            """
        )

    def _emit_command_clicked(self):
        self.command_clicked.emit(self.command)

    def _emit_delete_requested(self):
        self.delete_requested.emit(self.command)


class DebugConsoleEdit(QTextEdit):
    """支持在交互区直接输入并发送命令的控制台文本框。"""

    MAX_ENTRIES = 3000
    MAX_STREAM_LOG_LINES = 50000

    command_submitted = pyqtSignal(str)
    history_prev_requested = pyqtSignal()
    history_next_requested = pyqtSignal()
    input_text_changed = pyqtSignal(str)
    copy_succeeded = pyqtSignal()
    console_commands_pasted = pyqtSignal(object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._input_enabled = False
        self._input_locked = False
        self._prompt_text = "~ # "
        self._input_prompt_start = 0
        self._input_start = 0
        self._show_timestamps = True
        self._entries = []
        self._pressed_in_input_line = False
        self._mouse_selecting = False
        self._browse_mode = False
        self._visible_cursor_width = 2
        self.setAcceptRichText(False)
        self.setUndoRedoEnabled(False)
        self.setLineWrapMode(QTextEdit.NoWrap)
        self.setPlaceholderText("登录后可直接输入命令，回车发送指令...")
        self.setContextMenuPolicy(Qt.NoContextMenu)
        self._copy_feedback_timer = QTimer(self)
        self._copy_feedback_timer.setSingleShot(True)
        self._copy_feedback_timer.setInterval(250)
        self._copy_feedback_timer.timeout.connect(self._copy_selected_text)
        self.selectionChanged.connect(self._on_selection_changed)
        self.setCursorWidth(self._visible_cursor_width)

    def set_input_enabled(self, enabled: bool):
        self._input_enabled = enabled
        self.viewport().setCursor(Qt.IBeamCursor if enabled else Qt.ArrowCursor)
        if not enabled:
            self._browse_mode = False
        self._rebuild_document_with_scroll_restore()

    def set_input_locked(self, locked: bool):
        self._input_locked = locked
        if locked:
            self._browse_mode = False
        if self._input_enabled:
            self._rebuild_document_with_scroll_restore()

    def set_input_locked_quietly(self, locked: bool):
        self._input_locked = locked
        if locked:
            self._browse_mode = False
            self._hide_input_cursor()
        else:
            self._show_input_cursor()

    def clear_console(self):
        self._entries = []
        self.clear()
        self._input_prompt_start = 0
        self._input_start = 0
        self._browse_mode = False
        if self._input_enabled:
            self._rebuild_document()

    def set_show_timestamps(self, visible: bool):
        visible = bool(visible)
        if self._show_timestamps == visible:
            return
        scroll_state = self._capture_scroll_state()
        self._show_timestamps = visible
        self._rebuild_document_with_scroll_restore(scroll_state=scroll_state)

    def append_message(self, message: str, color: str = None, label: str = ""):
        color_role = self._infer_color_role(color)
        for line in (message or "").splitlines() or [""]:
            self._entries.append(
                {
                    "timestamp": datetime.now(),
                    "text": line,
                    "color": color,
                    "color_role": color_role,
                    "label": label,
                }
            )
        removed_blocks = self._trim_entries()
        self._rebuild_document_with_scroll_restore(removed_blocks)

    def append_command(self, command: str):
        self._entries.append(
            {
                "timestamp": datetime.now(),
                "text": command or "",
                "color_role": "status_info",
                "kind": "command",
            }
        )
        removed_blocks = self._trim_entries()
        self._rebuild_document_with_scroll_restore(removed_blocks)

    def commit_command_submission(self, command: str):
        """一次重绘内完成命令回显和输入锁定，减少回车时的顿感。"""
        self._entries.append(
            {
                "timestamp": datetime.now(),
                "text": command or "",
                "color_role": "status_info",
                "kind": "command",
            }
        )
        removed_blocks = self._trim_entries()
        self._input_locked = True
        self._browse_mode = False
        self._rebuild_document_with_scroll_restore(removed_blocks)

    def commit_console_submission_live(self, command: str):
        """控制台直接回车时，原地追加命令和新提示行，避免整页重绘。"""
        if not self._input_enabled:
            self.commit_command_submission(command)
            return

        self._entries.append(
            {
                "timestamp": datetime.now(),
                "text": command or "",
                "color_role": "status_info",
                "kind": "command",
            }
        )
        self._trim_entries()

        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.End)

        command_fmt = QTextCharFormat()
        command_fmt.setForeground(QColor(t("status_info")))
        cursor.insertText(command or "", command_fmt)
        cursor.insertBlock()

        self._input_prompt_start = cursor.position()
        self._render_input_prompt(cursor, "")
        self.setTextCursor(cursor)
        self.scroll_to_prompt()

    def update_progress(self, progress_id: str, message: str):
        progress_id = (progress_id or "").strip()
        if not progress_id or message is None:
            return

        for entry in self._entries:
            if entry.get("kind") == "progress" and entry.get("progress_id") == progress_id:
                entry["timestamp"] = datetime.now()
                entry["text"] = str(message)
                self._rebuild_document_with_scroll_restore()
                return

        self._entries.append(
            {
                "timestamp": datetime.now(),
                "text": str(message),
                "kind": "progress",
                "progress_id": progress_id,
            }
        )
        removed_blocks = self._trim_entries()
        self._rebuild_document_with_scroll_restore(removed_blocks)

    def refresh_content_style(self):
        if self._entries or self._input_enabled:
            self._rebuild_document_with_scroll_restore()

    def current_input(self) -> str:
        plain_text = self.toPlainText()
        if self._input_start > len(plain_text):
            self._input_start = len(plain_text)
        return plain_text[self._input_start:]

    def set_current_input(self, text: str):
        self._replace_current_input(text)
        self._move_cursor_to_end()
        self.input_text_changed.emit(self.current_input())

    def clear_current_input(self):
        self._replace_current_input("")
        self._move_cursor_to_end()
        self.input_text_changed.emit("")

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.Copy) or event.matches(QKeySequence.SelectAll):
            super().keyPressEvent(event)
            return

        if not self._input_enabled or self._input_locked:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not self._is_scrolled_to_bottom():
                self.scroll_to_prompt()
                return
            if event.key() in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Left, Qt.Key_Right, Qt.Key_PageUp, Qt.Key_PageDown):
                super().keyPressEvent(event)
            return

        cursor = self.textCursor()
        is_in_input_line = cursor.position() >= self._input_start and cursor.anchor() >= self._input_prompt_start

        if event.key() == Qt.Key_Up and is_in_input_line:
            self.history_prev_requested.emit()
            return

        if event.key() == Qt.Key_Down and is_in_input_line:
            self.history_next_requested.emit()
            return

        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if cursor.position() < self._input_prompt_start or self._browse_mode or not self._is_scrolled_to_bottom():
                self.scroll_to_prompt()
                self._show_input_cursor()
                return
            command = self.current_input()
            if not command.strip():
                self._replace_current_input("")
                self.input_text_changed.emit("")
                self.commit_console_submission_live("")
                return
            self._replace_current_input("")
            self.input_text_changed.emit("")
            self.command_submitted.emit(command)
            return

        if event.key() == Qt.Key_Backspace and cursor.position() <= self._input_start:
            return

        if event.key() == Qt.Key_Left and cursor.position() <= self._input_start:
            return

        if event.key() == Qt.Key_Home:
            cursor = self.textCursor()
            cursor.setPosition(self._input_start)
            self.setTextCursor(cursor)
            return

        if event.key() == Qt.Key_Delete and cursor.position() < self._input_start:
            return

        if event.text() or event.key() in (Qt.Key_Backspace, Qt.Key_Delete) or event.matches(QKeySequence.Paste):
            self._protect_cursor()
        super().keyPressEvent(event)
        if event.text() or event.key() in (Qt.Key_Backspace, Qt.Key_Delete) or event.matches(QKeySequence.Paste):
            self.input_text_changed.emit(self.current_input())

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self._paste_clipboard_into_input()
            event.accept()
            return

        cursor = self.cursorForPosition(event.pos())
        self._pressed_in_input_line = cursor.position() >= self._input_prompt_start
        self._mouse_selecting = event.button() == Qt.LeftButton
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._mouse_selecting = False
        self._copy_feedback_timer.stop()
        if self.textCursor().hasSelection():
            self._copy_selected_text()
        if not self._input_enabled or self._input_locked:
            return
        if self.textCursor().hasSelection():
            self._browse_mode = True
            self._hide_input_cursor()
            return
        if self._pressed_in_input_line or self._is_scrolled_to_bottom():
            self._browse_mode = False
            self._move_cursor_to_end(ensure_visible=False, preserve_scroll=not self._is_scrolled_to_bottom())
            self._show_input_cursor()
            return

        self._browse_mode = True
        self._move_cursor_to_end(ensure_visible=False, preserve_scroll=True)
        self._hide_input_cursor()

    def focusInEvent(self, event):
        super().focusInEvent(event)

    def contextMenuEvent(self, event):
        event.accept()

    def insertFromMimeData(self, source: QMimeData):
        if not self._input_enabled or self._input_locked or not source.hasText():
            super().insertFromMimeData(source)
            return

        pasted_text = source.text()
        normalized_text = pasted_text.replace("\r\n", "\n").replace("\r", "\n")
        if "\n" not in normalized_text:
            super().insertFromMimeData(source)
            return

        current_input = self.current_input()
        cursor = self.textCursor()
        selection_start = max(0, min(cursor.position(), cursor.anchor()) - self._input_start)
        selection_end = max(0, max(cursor.position(), cursor.anchor()) - self._input_start)
        selection_start = min(selection_start, len(current_input))
        selection_end = min(selection_end, len(current_input))
        combined_text = (
            current_input[:selection_start]
            + normalized_text
            + current_input[selection_end:]
        )

        lines = combined_text.split("\n")
        trailing_input = "" if combined_text.endswith("\n") else lines[-1]
        complete_lines = lines[:-1]
        commands = [line.strip() for line in complete_lines if line.strip()]

        self._replace_current_input("")
        self._browse_mode = False
        self.input_text_changed.emit("")
        if commands:
            self.console_commands_pasted.emit(commands, trailing_input)
        else:
            self.set_current_input(trailing_input)
        self.scroll_to_prompt()

    def _paste_clipboard_into_input(self):
        if not self._input_enabled or self._input_locked:
            return
        mime_data = QApplication.clipboard().mimeData()
        if not mime_data.hasText():
            return
        self._protect_cursor(force_end=True)
        self.insertFromMimeData(mime_data)
        self.input_text_changed.emit(self.current_input())
        self.scroll_to_prompt()

    def _rebuild_document(self):
        current_input = self.current_input() if self._input_enabled else ""

        self.clear()
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.Start)

        for entry in self._entries:
            self._render_entry(cursor, entry)

        self._input_prompt_start = cursor.position()
        if self._input_enabled:
            self._render_input_prompt(cursor, current_input)
        else:
            self._input_start = self._input_prompt_start

        self.setTextCursor(cursor)
        if self._input_enabled and not self._browse_mode and not self._input_locked:
            self._show_input_cursor()
            self.ensureCursorVisible()
        else:
            self._hide_input_cursor()

    def _capture_scroll_state(self):
        anchor = self.cursorForPosition(QPoint(1, 1))
        anchor_block = anchor.block()
        return {
            "follow_bottom": self._is_scrolled_to_bottom() and not self._browse_mode,
            "block_number": anchor_block.blockNumber(),
            "block_offset": anchor.position() - anchor_block.position(),
            "anchor_y": self.cursorRect(anchor).top(),
            "horizontal_value": self.horizontalScrollBar().value(),
        }

    def _restore_scroll_state(self, scroll_state, removed_blocks=0):
        scroll_bar = self.verticalScrollBar()
        if scroll_state["follow_bottom"]:
            scroll_bar.setValue(scroll_bar.maximum())
        else:
            block_number = max(0, scroll_state["block_number"] - removed_blocks)
            block = self.document().findBlockByNumber(block_number)
            if block.isValid():
                block_offset = min(scroll_state["block_offset"], max(0, block.length() - 1))
                anchor = QTextCursor(block)
                anchor.setPosition(block.position() + block_offset)
                scroll_bar.setValue(scroll_bar.value() + self.cursorRect(anchor).top() - scroll_state["anchor_y"])
            self.horizontalScrollBar().setValue(
                min(scroll_state["horizontal_value"], self.horizontalScrollBar().maximum())
            )

    def _rebuild_document_with_scroll_restore(self, removed_blocks=0, scroll_state=None):
        if scroll_state is None:
            scroll_state = self._capture_scroll_state()
        self._rebuild_document()
        self._restore_scroll_state(scroll_state, removed_blocks)

    def _render_entry(self, cursor: QTextCursor, entry: dict):
        timestamp_fmt = QTextCharFormat()
        timestamp_fmt.setForeground(QColor(t("text_hint")))

        content_fmt = QTextCharFormat()
        content_fmt.setForeground(QColor(self._resolve_entry_color(entry)))

        if self._show_timestamps:
            cursor.insertText(f"{self._format_timestamp(entry.get('timestamp'))} ", timestamp_fmt)
        if entry.get("kind") == "command":
            prompt_fmt = QTextCharFormat()
            prompt_fmt.setForeground(QColor("#39b54a"))
            cursor.insertText(self._prompt_text, prompt_fmt)
        elif entry.get("label"):
            label_fmt = QTextCharFormat()
            label_fmt.setForeground(QColor(entry.get("color") or t("text_primary")))
            cursor.insertText(entry["label"], label_fmt)
        cursor.insertText(entry.get("text", ""), content_fmt)
        cursor.insertBlock()

    def _render_input_prompt(self, cursor: QTextCursor, current_input: str):
        if self._show_timestamps:
            timestamp_fmt = QTextCharFormat()
            timestamp_fmt.setForeground(QColor(t("text_hint")))
            cursor.insertText(f"{self._format_timestamp(self._input_line_timestamp())} ", timestamp_fmt)

        prompt_fmt = QTextCharFormat()
        prompt_fmt.setForeground(QColor("#39b54a"))

        input_fmt = QTextCharFormat()
        input_fmt.setForeground(QColor("#39b54a"))

        cursor.insertText(self._prompt_text, prompt_fmt)
        self._input_start = cursor.position()
        if current_input:
            cursor.insertText(current_input, input_fmt)

    def _trim_entries(self):
        overflow = len(self._entries) - self.MAX_ENTRIES
        if overflow > 0:
            removed_blocks = sum(
                entry.get("text", "").replace("\r\n", "\n").replace("\r", "\n").count("\n") + 1
                for entry in self._entries[:overflow]
            )
            del self._entries[:overflow]
            return removed_blocks
        return 0

    def append_stream_log_batch(self, message: str):
        if not message:
            return
        scroll_state = self._capture_scroll_state()
        preserve_selection = self._mouse_selecting or self.textCursor().hasSelection()
        current_input = self.current_input() if self._input_enabled else ""
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.End)

        if self._input_enabled:
            cursor.setPosition(self._input_prompt_start)
            cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
            cursor.removeSelectedText()

        timestamp_fmt = QTextCharFormat()
        timestamp_fmt.setForeground(QColor(t("text_hint")))
        content_fmt = QTextCharFormat()
        content_fmt.setForeground(QColor(t("text_primary")))

        for line in (message or "").splitlines() or [""]:
            if self._show_timestamps:
                cursor.insertText(f"{self._format_timestamp(datetime.now())} ", timestamp_fmt)
            cursor.insertText(line, content_fmt)
            cursor.insertBlock()

        removed_blocks = self._trim_stream_blocks()
        self._input_prompt_start = cursor.position()
        if self._input_enabled:
            self._render_input_prompt(cursor, current_input)
        else:
            self._input_start = self._input_prompt_start

        if not preserve_selection:
            self.setTextCursor(cursor)
        self._restore_scroll_state(scroll_state, removed_blocks)

    def _trim_stream_blocks(self):
        doc = self.document()
        excess = doc.blockCount() - (self.MAX_STREAM_LOG_LINES + 1)
        if excess <= 0:
            return 0
        cursor = QTextCursor(doc)
        cursor.movePosition(QTextCursor.Start)
        for _ in range(excess):
            cursor.select(QTextCursor.BlockUnderCursor)
            cursor.removeSelectedText()
            cursor.deleteChar()
        return excess

    def _replace_current_input(self, text: str):
        cursor = self.textCursor()
        cursor.setPosition(self._input_start)
        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        cursor.removeSelectedText()
        cursor.insertText(text)
        self.setTextCursor(cursor)

    def _move_cursor_to_end(self, ensure_visible: bool = False, preserve_scroll: bool = False):
        v_scroll = self.verticalScrollBar().value()
        h_scroll = self.horizontalScrollBar().value()
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.End)
        if cursor.position() < self._input_start:
            cursor.setPosition(self._input_start)
        self.setTextCursor(cursor)
        if preserve_scroll:
            self.verticalScrollBar().setValue(v_scroll)
            self.horizontalScrollBar().setValue(h_scroll)
        elif ensure_visible:
            self.ensureCursorVisible()

    def scroll_to_prompt(self):
        self._browse_mode = False
        self._move_cursor_to_end(ensure_visible=True)
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def _protect_cursor(self, force_end: bool = False):
        cursor = self.textCursor()
        if force_end or cursor.position() < self._input_start or cursor.anchor() < self._input_prompt_start:
            self._browse_mode = False
            self._move_cursor_to_end(ensure_visible=True)
            self._show_input_cursor()

    def _show_input_cursor(self):
        if self.textCursor().hasSelection():
            self.setCursorWidth(0)
            return
        self.setCursorWidth(self._visible_cursor_width if self._input_enabled and not self._input_locked else 0)

    def _hide_input_cursor(self):
        self.setCursorWidth(0)

    def _on_selection_changed(self):
        if self.textCursor().hasSelection():
            self._hide_input_cursor()
            if not self._mouse_selecting:
                self._copy_feedback_timer.start()
        elif self._browse_mode:
            self._copy_feedback_timer.stop()
            self._hide_input_cursor()
        else:
            self._copy_feedback_timer.stop()
            self._show_input_cursor()

    def _copy_selected_text(self):
        if not self.textCursor().hasSelection():
            return
        self.copy()
        self.copy_succeeded.emit()

    def _input_line_timestamp(self) -> datetime:
        if self._entries:
            return self._entries[-1].get("timestamp") or datetime.now()
        return datetime.now()

    def _is_scrolled_to_bottom(self) -> bool:
        scroll_bar = self.verticalScrollBar()
        return scroll_bar.value() >= scroll_bar.maximum()

    @staticmethod
    def _infer_color_role(color: str):
        if not color:
            return None
        for role in ("status_offline", "status_info", "text_primary", "text_hint"):
            if color == t(role):
                return role
        return None

    @staticmethod
    def _resolve_entry_color(entry: dict):
        color_role = entry.get("color_role")
        if color_role:
            return t(color_role)
        return entry.get("color") or t("text_primary")

    @staticmethod
    def _format_timestamp(timestamp: datetime) -> str:
        if not timestamp:
            timestamp = datetime.now()
        return timestamp.strftime("%m-%d %H:%M:%S")


class ShortcutEditDialog(AdaptiveDialog):
    """快捷命令编辑对话框。"""

    def __init__(self, command: str, parent=None):
        super().__init__(parent)
        self.command_input = None
        self._build_ui(command)

    def showEvent(self, event):
        super().showEvent(event)
        set_dark_title_bar(self)

    def _build_ui(self, command: str):
        self.setWindowTitle("编辑快捷方式")
        self.setWindowFlags(Qt.Dialog | Qt.WindowCloseButtonHint)

        layout = self.init_dialog_layout(
            (280, 140),
            min_size=(260, 140),
            layout_margins=(16, 14, 16, 14),
            spacing=12,
            max_width_ratio=0.55,
            max_height_ratio=0.45,
        )

        label = QLabel("命令:")
        label.setStyleSheet(f"color: {t('text_primary')};")
        layout.addWidget(label)

        self.command_input = QLineEdit()
        self.command_input.setText(command)
        self.command_input.setClearButtonEnabled(False)
        self.command_input.setStyleSheet(self._get_input_stylesheet())
        self.command_input.returnPressed.connect(self.accept)
        layout.addWidget(self.command_input)

        button_layout = QHBoxLayout()
        button_layout.addStretch()

        confirm_btn = QPushButton()
        confirm_btn.setIcon(QIcon(":/icons/common/ok.png"))
        confirm_btn.setIconSize(QSize(18, 18))
        confirm_btn.setToolTip("确认")
        confirm_btn.setFixedSize(60, 32)
        confirm_btn.setStyleSheet(StyleManager.get_ACTION_BUTTON())
        confirm_btn.clicked.connect(self.accept)

        cancel_btn = QPushButton()
        cancel_btn.setIcon(QIcon(":/icons/common/cancel.png"))
        cancel_btn.setIconSize(QSize(18, 18))
        cancel_btn.setToolTip("取消")
        cancel_btn.setFixedSize(60, 32)
        cancel_btn.setStyleSheet(StyleManager.get_ACTION_BUTTON())
        cancel_btn.clicked.connect(self.reject)

        button_layout.addWidget(confirm_btn)
        button_layout.addWidget(cancel_btn)
        layout.addLayout(button_layout)

    def command_text(self) -> str:
        return self.command_input.text().strip()

    @staticmethod
    def _get_input_stylesheet():
        return f"""
        QLineEdit {{
            background-color: {t('bg_light')};
            color: {t('text_primary')};
            border: 1px solid {t('border')};
            border-radius: 3px;
            padding: 5px 6px;
            selection-background-color: {t('selection_bg')};
        }}
        QLineEdit:focus {{
            border: 1px solid {t('border_hover')};
        }}
        """


@register_page("调试", order=2, icon=":/icons/system/console.png")
class DebugPage(BasePage):
    """设备调试页面"""

    MAX_SESSIONS = 10
    MAX_SHORTCUTS = 50
    MAX_HISTORY = 100
    PENDING_RECONNECT_DELAY_MS = 800
    DEFAULT_SHORTCUT_COMMANDS = [
        'startlogp2p 31',
        'startlogp2p 0',
        'ls /mnt/nand/',
        'echo "70 27" > /tmp/battery_power',
    ]
    SHORTCUT_EXPANDED_HEIGHT = 96
    SHORTCUT_CHIP_HEIGHT = 24
    SHORTCUT_MIN_BUTTON_WIDTH = 78
    COMMAND_TYPES = [("syscmd", "syscmd")]
    SUPPRESSED_CONNECT_MESSAGES = {
        "正在查询设备密码...",
    }
    SUPPRESSED_CONNECT_PREFIXES = (
        "已识别为非SIOT设备，使用P2P协议连接",
        "检测到SIOT设备，使用TPSRTC协议连接",
        "检测到非SIOT设备，使用P2P协议连接",
        "检测到非SIOT设备，正在使用P2P协议连接",
        "P2P登录请求已发送，正在等待设备响应",
        "P2P服务器登录成功，正在建立设备通道",
        "P2P设备连接成功，正在初始化交互",
    )
    DOWNLOAD_OUTPUT_PREFIX = "文件已下载到:"
    AUTO_OPEN_TEXT_SUFFIXES = {
        ".txt",
        ".log",
        ".cfg",
        ".conf",
        ".ini",
        ".json",
        ".xml",
        ".csv",
        ".yaml",
        ".yml",
        ".data",
        ".md",
    }

    request_connect = pyqtSignal(str, str, str, str, str, str)
    request_command = pyqtSignal(str, int, str)
    request_disconnect = pyqtSignal()
    session_state_changed = pyqtSignal(str)

    def __init__(self, parent=None, *, session_tab=False, session_sn=""):
        super().__init__(parent)
        self.page_name = "调试"
        self._session_tab_mode = bool(session_tab)
        self._session_coordinator_ref = None
        self._session_sn = str(session_sn or "").strip()
        self._session_closing = False
        self._session_state = "disconnected"
        self._history_event_filter_installed = False
        self.default_timeout_ms = DEFAULT_COMMAND_TIMEOUT_MS
        self.connected = False
        self.connecting = False
        self.canceling_connect = False
        self.command_running = False
        self._command_bar_disabled_for_command = False
        self._executing_command = ""
        self._executing_backend_command = ""
        self._pending_console_commands = []
        self._pending_console_command_broadcasts = []
        self._pending_console_command_sources = []
        self._pending_console_input = ""
        self._shortcut_geometry_refresh_pending = False
        self.current_context = {}
        self.shortcut_commands = []
        self.shortcut_collapsed = False
        self.command_history = []
        self.history_index = None
        self.history_draft = ""
        self._active_suggestion_context = None
        self._history_suggestion_suppressed_contexts = set()
        self._history_programmatic_update_contexts = set()
        self.command_type_prefix = self.COMMAND_TYPES[0][1]
        self.last_command_source = "input"
        self.download_root = self._default_download_root()
        self.pending_target_sn = ""
        self._timestamp_on_icon = QIcon(":/icons/common/timestamp.png")
        self._timestamp_off_icon = self._create_gray_icon(":/icons/common/timestamp.png")
        self._console_suppress_until = 0.0
        self._pending_output_entries = []
        self._pending_stream_log_entries = []
        self._stream_log_active = False
        self._pending_stream_log_state = None
        self._last_command_failed = False
        self._pending_auto_open_download_paths = []
        self.history_popup = None
        self._output_flush_timer = QTimer(self)
        self._output_flush_timer.setInterval(120)
        self._output_flush_timer.timeout.connect(self._flush_pending_output)
        self._stream_log_flush_timer = QTimer(self)
        self._stream_log_flush_timer.setInterval(180)
        self._stream_log_flush_timer.timeout.connect(self._flush_pending_stream_logs)

        if self._session_tab_mode:
            self.init_ui()
            self.load_config()
            self.init_worker()
        else:
            self._sessions = {}
            self._closing_sessions = {}
            self._closing_session_threads = {}
            self.init_coordinator_ui()

    def init_coordinator_ui(self):
        self._send_all_enabled = False
        page_layout = QVBoxLayout(self)
        self._coordinator_page_layout = page_layout
        self._shared_controls_frame = None
        page_layout.setContentsMargins(5, 5, 5, 5)
        page_layout.setSpacing(2)

        self.session_tabs = SessionTabWidget()
        self.session_tabs.setObjectName("debugSessionTabs")
        self.session_tabs.tabBar().setObjectName("debugSessionTabBar")
        self.session_tabs.setStyleSheet(self._get_session_tabs_stylesheet())
        self.session_tabs.session_tab_bar.close_requested.connect(self.close_session_tab)
        self.session_tabs.currentChanged.connect(self._on_session_tab_changed)

        self.session_toolbar = QFrame(self.session_tabs)
        self._apply_plain_toolbar_style(self.session_toolbar)
        toolbar_layout = QHBoxLayout(self.session_toolbar)
        toolbar_layout.setContentsMargins(4, 0, 4, 0)
        toolbar_layout.setSpacing(4)
        self.add_session_button = QPushButton(self.session_tabs)
        self.add_session_button.setObjectName("debugSessionAddButton")
        self.add_session_button.setIcon(QIcon(":/icons/common/add.png"))
        self.add_session_button.setIconSize(QSize(16, 16))
        self.add_session_button.setFixedSize(28, 28)
        self.add_session_button.setToolTip("添加调试标签页")
        self.add_session_button.setStyleSheet(self._get_add_button_stylesheet())
        self.add_session_button.clicked.connect(self.add_session_tab)
        toolbar_layout.addWidget(self.add_session_button)
        separator_label = QLabel("|", self.session_toolbar)
        separator_label.setFixedHeight(32)
        separator_label.setAlignment(Qt.AlignCenter)
        toolbar_layout.addWidget(separator_label)

        self.download_path_label = PathDisplayLabel()
        self.download_path_label.setFixedSize(190, 32)
        self.download_path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.download_path_label.setToolTip("双击打开下载目录")
        self.download_path_label.double_clicked.connect(self.open_download_directory)
        self.download_path_label.setStyleSheet(self._get_download_path_label_stylesheet())
        self.choose_download_path_btn = QPushButton()
        self.choose_download_path_btn.setFixedSize(26, 32)
        self.choose_download_path_btn.setIcon(QIcon(":/icons/common/dir.png"))
        self.choose_download_path_btn.setIconSize(QSize(14, 14))
        self.choose_download_path_btn.setToolTip("选择下载目录")
        self.choose_download_path_btn.clicked.connect(self.choose_download_directory)
        self.choose_download_path_btn.setStyleSheet(self._get_download_path_button_stylesheet())
        toolbar_layout.addWidget(self.download_path_label)
        toolbar_layout.addWidget(self.choose_download_path_btn)
        self.session_tabs.setCornerWidget(self.session_toolbar, Qt.TopRightCorner)
        self.session_tabs.tabBar().setVisible(True)
        page_layout.addWidget(self.session_tabs, 1)
        self._shared_controls_frame = QFrame(self)
        self._shared_controls_frame.setObjectName("debugSharedControlsFrame")
        self._apply_plain_toolbar_style(self._shared_controls_frame)
        self._shared_controls_layout = QVBoxLayout(self._shared_controls_frame)
        self._shared_controls_layout.setContentsMargins(0, 0, 0, 0)
        self._shared_controls_layout.setSpacing(4)
        page_layout.addWidget(self._shared_controls_frame, 0)
        self.update_download_path_label()
        saved_tabs = config_manager.load_app_config().debug_session_tabs
        if saved_tabs:
            blank_tab_number = 0
            for tab in saved_tabs[:self.MAX_SESSIONS]:
                device_sn = str(tab.get("sn", "") or "").strip()
                title = str(tab.get("title", "") or "").strip()
                if not title:
                    if device_sn:
                        title = device_sn
                    else:
                        blank_tab_number += 1
                        title = "标签页" if blank_tab_number == 1 else f"标签页{blank_tab_number}"
                self._create_session_tab(device_sn, initial_title=title)
            if self.session_tabs.tabBar().count() == 0:
                self._create_session_tab("", initial_title="标签页")
        else:
            self._create_session_tab("", initial_title="标签页")
        self.session_tabs.setCurrentIndex(0)
        self._next_session_label = 2
        for index in range(self.session_tabs.tabBar().count()):
            title = self.session_tabs.tabText(index)
            match = re.fullmatch(r"标签页(\d+)", title)
            if match:
                self._next_session_label = max(self._next_session_label, int(match.group(1)) + 1)

    @staticmethod
    def _parse_device_sn_list(text):
        """解析批量输入的设备 SN，并按首次出现顺序去重。"""
        device_sns = []
        seen = set()
        for item in re.split(r"[\s,，;；]+", str(text or "")):
            device_sn = item.strip()
            key = device_sn.upper()
            if device_sn and key not in seen:
                seen.add(key)
                device_sns.append(device_sn)
        return device_sns

    def _occupied_debug_login_count(self):
        sessions = list(self._sessions.values()) + list(self._closing_sessions.values())
        return sum(
            bool(str(getattr(session, "_session_sn", "") or "").strip())
            for session in sessions
        )

    def _get_debug_session_tabs_config(self):
        saved_tabs = []
        for index in range(self.session_tabs.tabBar().count()):
            session = self.session_tabs.widget(index)
            device_sn = str(session.sn_input.text() or "").strip()
            saved_tabs.append({
                "sn": device_sn,
                "title": str(self.session_tabs.tabText(index) or "").strip(),
            })
        return saved_tabs[:self.MAX_SESSIONS]

    def _persist_session_tabs(self):
        if self._session_tab_mode or not hasattr(self, "session_tabs"):
            return
        app_config = config_manager.load_app_config()
        app_config.debug_session_tabs = self._get_debug_session_tabs_config()
        config_manager.save_app_config(app_config)

    def available_debug_login_slots(self):
        if self._session_tab_mode:
            return 0
        return max(0, self.MAX_SESSIONS - self._occupied_debug_login_count())

    def _update_session_count(self):
        count = len(self._sessions) + len(self._closing_sessions)
        if hasattr(self, "add_session_button"):
            self.add_session_button.setEnabled(count < self.MAX_SESSIONS)

    def add_session_tab(self):
        if self._session_tab_mode:
            return
        if len(self._sessions) + len(self._closing_sessions) >= self.MAX_SESSIONS:
            self.show_warning("最多同时登录10台设备")
            return
        session = self._create_session_tab("", initial_title=f"标签页{self._next_session_label}")
        self._next_session_label += 1
        self.session_tabs.setCurrentWidget(session)
        self._persist_session_tabs()
        session.sn_input.setFocus()

    def is_environment_busy(self):
        if self._session_tab_mode:
            return super().is_environment_busy()
        sessions = list(self._sessions.values()) + list(self._closing_sessions.values())
        return any(
            session.connected or session.connecting or session.canceling_connect or session.command_running
            for session in sessions
        ) or bool(self._closing_sessions)

    def _on_session_tab_changed(self, index):
        current_session = self.session_tabs.widget(index) if index >= 0 else None
        for session in self._sessions.values():
            session._set_session_event_filter_active(session is current_session)
            if session is not current_session:
                session._hide_history_suggestions()
        if current_session is not None and hasattr(self, "_shared_controls_layout"):
            self._bind_shared_controls(current_session)
        self._update_session_count()
        QTimer.singleShot(0, self.session_tabs._sync_scroll_indicator)

    def _attach_shared_controls(self, session):
        """Move command entry and shortcuts into the coordinator-owned shared area."""
        is_first_shared_session = self._shared_controls_layout.count() == 0
        if is_first_shared_session:
            for widget in (session.command_input_frame, session.shortcut_frame):
                session.command_group.layout().removeWidget(widget)
                widget.setParent(self._shared_controls_frame)
                self._shared_controls_layout.addWidget(widget)
            self._shared_command_widgets = {
                name: getattr(session, name)
                for name in (
                    "command_input_frame", "show_timestamp_checkbox", "command_type_combo",
                    "command_input", "send_btn", "send_all_toggle", "add_shortcut_btn",
                    "toggle_shortcut_btn", "shortcut_frame", "shortcut_scroll",
                    "shortcut_hint_label", "shortcut_container", "shortcut_flow_layout",
                )
            }
            self._shared_shortcut_commands = session.shortcut_commands
            self._shared_shortcut_collapsed = session.shortcut_collapsed
        else:
            for widget in (session.command_input_frame, session.shortcut_frame):
                session.command_group.layout().removeWidget(widget)
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
            for name, widget in self._shared_command_widgets.items():
                setattr(session, name, widget)
            session._command_input_frame = self._shared_command_widgets["command_input_frame"]
            session._shortcut_frame = self._shared_command_widgets["shortcut_frame"]
            session.shortcut_commands = self._shared_shortcut_commands
            session.shortcut_collapsed = self._shared_shortcut_collapsed
        if is_first_shared_session:
            session.refresh_shortcut_buttons()

    def _bind_shared_controls(self, session):
        """Route shared controls to the currently selected device session."""
        controls = self._shared_command_widgets
        if getattr(self, "_shared_controls_bound_session", None) is session:
            return
        session.shortcut_collapsed = self._shared_shortcut_collapsed
        previous_session = getattr(self, "_shared_controls_bound_session", None)
        if previous_session is not None:
            controls["command_input"].removeEventFilter(previous_session)
            controls["shortcut_scroll"].viewport().removeEventFilter(previous_session)
        for name in (
            "show_timestamp_checkbox", "send_btn", "send_all_toggle", "add_shortcut_btn",
            "toggle_shortcut_btn",
        ):
            widget = controls[name]
            try:
                widget.clicked.disconnect()
            except (TypeError, RuntimeError):
                pass
        command_input = controls["command_input"]
        for signal_name in ("returnPressed", "history_prev_requested", "history_next_requested", "textChanged"):
            signal = getattr(command_input, signal_name)
            try:
                signal.disconnect()
            except (TypeError, RuntimeError):
                pass
        combo = controls["command_type_combo"]
        try:
            combo.currentIndexChanged.disconnect()
        except (TypeError, RuntimeError):
            pass
        timestamp = controls["show_timestamp_checkbox"]
        try:
            timestamp.toggled.disconnect()
        except (TypeError, RuntimeError):
            pass
        try:
            controls["shortcut_scroll"].customContextMenuRequested.disconnect()
            controls["shortcut_container"].customContextMenuRequested.disconnect()
        except (TypeError, RuntimeError):
            pass

        command_input.returnPressed.connect(session.on_send_button_clicked)
        command_input.history_prev_requested.connect(session.on_history_prev_requested_from_input)
        command_input.history_next_requested.connect(session.on_history_next_requested_from_input)
        command_input.textChanged.connect(session.on_command_input_text_changed)
        controls["send_btn"].clicked.connect(session.on_send_button_clicked)
        controls["send_all_toggle"].toggled.connect(session.on_send_all_toggled)
        controls["add_shortcut_btn"].clicked.connect(session.on_add_shortcut_clicked)
        controls["toggle_shortcut_btn"].clicked.connect(session.on_toggle_shortcuts_clicked)
        combo.currentIndexChanged.connect(session.on_command_type_changed)
        timestamp.toggled.connect(session.on_show_timestamp_toggled)
        controls["shortcut_scroll"].customContextMenuRequested.connect(session.on_shortcut_scroll_context_menu)
        controls["shortcut_container"].customContextMenuRequested.connect(session.on_shortcut_blank_context_menu)
        session._set_session_event_filter_active(True)
        command_input.installEventFilter(session)
        controls["shortcut_scroll"].viewport().installEventFilter(session)
        self._shared_controls_bound_session = session
        session.on_command_type_changed()
        session.console_edit.set_show_timestamps(controls["show_timestamp_checkbox"].isChecked())
        controls["command_input"].setEnabled(not session.connecting and not session.command_running)
        controls["command_type_combo"].setEnabled(not session.connecting and not session.command_running)
        controls["send_all_toggle"].setEnabled(not session.connecting and not session.command_running)
        session.update_shortcut_controls()
        session.update_send_button()

    def _dispatch_shared_shortcut(self, method_name, *args):
        session = self.session_tabs.currentWidget()
        if session is None:
            return
        getattr(session, method_name)(*args)

    def _create_session_tab(self, device_sn, *, initial_title=None):
        key = device_sn.upper() if device_sn else f"__EMPTY_{id(self)}_{time.monotonic_ns()}"
        session = DebugPage(self, session_tab=True, session_sn=device_sn)
        session._session_coordinator_ref = weakref.ref(self)
        session.download_root = self.download_root
        session.update_download_path_label()
        session.status_message.connect(
            lambda message, message_type, duration, tab_session=session:
                self.status_message.emit(
                    f"{tab_session._session_sn}: {message}" if tab_session._session_sn else message,
                    message_type,
                    duration,
                )
        )
        session.session_state_changed.connect(
            lambda state, tab_session=session: self._on_session_state_changed(tab_session, state)
        )

        self._sessions[key] = session
        self._attach_shared_controls(session)
        session._set_send_all_toggle_state(self._send_all_enabled)
        tab_title = initial_title or device_sn or "标签页"
        index = self.session_tabs.addTab(session, tab_title)
        session._session_key = key
        self.session_tabs.session_tab_bar.add_close_button(index, key)
        if self.session_tabs.currentWidget() is session:
            self._bind_shared_controls(session)
        self._set_session_tab_status(key, "disconnected")
        self._update_session_count()
        return session

    def _set_session_tab_status(self, device_sn, state):
        session = self._sessions.get(device_sn)
        if session is None:
            return
        index = self.session_tabs.indexOf(session)
        if index < 0:
            return
        labels = {
            "connecting": "连接中",
            "connected": "已连接",
            "failed": "连接失败",
            "disconnected": "已断开",
        }
        color_tokens = {
            "connecting": "status_connecting",
            "connected": "status_success",
            "failed": "status_failed",
            "disconnected": "text_hint",
        }
        tab_title = self.session_tabs.tabText(index)
        self.session_tabs.setTabToolTip(index, f"{tab_title} · {labels.get(state, state)}")
        self.session_tabs.tabBar().setTabTextColor(index, QColor(t(color_tokens.get(state, "text_hint"))))
        self.session_tabs.session_tab_bar.set_tab_status(index, state)

    def _on_session_state_changed(self, session, state):
        index = self.session_tabs.indexOf(session)
        if index < 0:
            return
        if session._session_sn:
            self.session_tabs.setTabText(index, session._session_sn)
            QTimer.singleShot(0, self.session_tabs._sync_scroll_indicator)
        self._set_session_tab_status(session._session_key, state)
        self._persist_session_tabs()

    def _get_login_credentials(self):
        seetong_username, seetong_password = get_seetong_account_config()
        seetong_username = (seetong_username or "").strip()
        seetong_password = (seetong_password or "").strip()
        if not seetong_username or not seetong_password:
            prompt_configure_account(self, account_type="seetong")
            return None

        env, device_username, device_password = get_account_config()
        if not device_username or not device_password:
            prompt_configure_account(self, account_type="device")
            return None
        return env, device_username, device_password, seetong_username, seetong_password

    def _connect_device_sns(self, device_sns):
        if self._session_tab_mode:
            return
        device_sns = self._parse_device_sn_list("\n".join(device_sns))
        if len(device_sns) > self.MAX_SESSIONS:
            self.show_warning("最多只能同时登录10台设备")
            return
        if not device_sns:
            self.show_warning("请输入设备SN")
            return

        new_sns = []
        retry_sessions = []
        existing_sessions = []
        blank_assignments = []
        unused_blank_sessions = [
            session for session in self._sessions.values()
            if not session._session_sn and not session.connected and not session.connecting
        ]
        for device_sn in device_sns:
            key = device_sn.upper()
            if any(session._session_sn.upper() == key for session in self._closing_sessions.values()):
                self.show_info(f"设备 {device_sn} 正在关闭，请稍后重试")
                continue
            session = next(
                (candidate for candidate in self._sessions.values() if candidate._session_sn.upper() == key),
                None,
            )
            if session is None:
                if unused_blank_sessions:
                    session = unused_blank_sessions.pop(0)
                    existing_sessions.append((session._session_key, session))
                    blank_assignments.append((device_sn, session))
                else:
                    new_sns.append(device_sn)
            else:
                existing_sessions.append((session._session_key, session))
                if not session.connected and not session.connecting:
                    retry_sessions.append((device_sn, session))

        current_login_count = self._occupied_debug_login_count()
        requested_new_count = len(blank_assignments) + len(new_sns)
        if current_login_count + requested_new_count > self.MAX_SESSIONS:
            remaining = max(0, self.MAX_SESSIONS - current_login_count)
            self.show_warning(
                f"调试页还能登录 {remaining} 台设备，请在调试页关闭标签"
            )
            return

        needs_connection = bool(new_sns or retry_sessions or blank_assignments)
        credentials = self._get_login_credentials() if needs_connection else None
        if needs_connection and credentials is None:
            return

        for device_sn, session in blank_assignments:
            session._session_sn = device_sn
            session.sn_input.blockSignals(True)
            session.sn_input.setText(device_sn)
            session.sn_input.blockSignals(False)
            index = self.session_tabs.indexOf(session)
            if index >= 0:
                self.session_tabs.setTabText(index, device_sn)
            retry_sessions.append((device_sn, session))

        first_session = existing_sessions[0][1] if existing_sessions else None
        for device_sn, session in retry_sessions:
            session._begin_connection(device_sn, *credentials)

        for device_sn in new_sns:
            session = self._create_session_tab(device_sn)
            first_session = first_session or session
            session._begin_connection(device_sn, *credentials)

        if first_session is not None:
            index = self.session_tabs.indexOf(first_session)
            if index >= 0:
                self.session_tabs.setCurrentIndex(index)
        self._update_session_count()
        self._persist_session_tabs()

    def close_session_tab(self, device_sn):
        key = str(device_sn or "").strip().upper()
        session = self._sessions.pop(key, None)
        if session is None:
            return

        session._session_closing = True
        session._set_session_event_filter_active(False)
        session._hide_history_suggestions()
        session.pending_target_sn = ""
        session._pending_console_commands.clear()
        session._pending_console_command_broadcasts.clear()
        session._pending_console_command_sources.clear()
        session._pending_console_input = ""
        session._pending_auto_open_download_paths.clear()
        session._pending_output_entries.clear()
        session._pending_stream_log_entries.clear()
        session._output_flush_timer.stop()
        session._stream_log_flush_timer.stop()
        session.console_edit._copy_feedback_timer.stop()
        index = self.session_tabs.indexOf(session)
        if index >= 0:
            self.session_tabs.removeTab(index)
            QTimer.singleShot(0, self.session_tabs._sync_scroll_indicator)
        if self.session_tabs.tabBar().count() == 0:
            self._next_session_label = 2
            self._create_session_tab("", initial_title="标签页")
        self._persist_session_tabs()
        self._closing_sessions[key] = session

        thread = session.worker_thread
        self._closing_session_threads[thread] = (key, session)
        thread.finished.connect(self._on_session_worker_finished)
        try:
            session.worker.shutdown()
        except Exception:
            pass
        thread.quit()
        if not thread.isRunning():
            self._finish_session_close(key, session)
        self._update_session_count()

    def _on_session_worker_finished(self):
        thread = self.sender()
        closing = self._closing_session_threads.pop(thread, None)
        if closing is not None:
            self._finish_session_close(*closing)

    def _finish_session_close(self, device_sn, session):
        key = str(device_sn).upper()
        if self._closing_sessions.get(key) is not session:
            return
        self._closing_sessions.pop(key, None)
        session.deleteLater()
        self._update_session_count()

    def _shutdown_all_sessions(self):
        sessions = list(self._sessions.values()) + list(self._closing_sessions.values())
        for session in sessions:
            session._session_closing = True
            session._set_session_event_filter_active(False)
            try:
                session.worker.shutdown()
            except Exception:
                pass
        for session in sessions:
            session.worker_thread.quit()
        deadline = time.monotonic() + 3
        for session in sessions:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            session.worker_thread.wait(remaining_ms)

    def init_ui(self):
        page_layout = QVBoxLayout(self)
        page_layout.setContentsMargins(5, 5, 5, 5)
        page_layout.setSpacing(2)

        self.debug_content_frame = QFrame()
        self.debug_content_frame.setObjectName("debugContentFrame")
        self.debug_content_frame.setStyleSheet(
            f"QFrame#debugContentFrame {{ border: 1px solid {t('border')}; "
            "border-radius: 4px; background: transparent; }"
        )
        content_layout = QVBoxLayout(self.debug_content_frame)
        content_layout.setContentsMargins(8, 6, 8, 8)
        content_layout.setSpacing(4)

        self.connect_group = QGroupBox()
        self.connect_group.setStyleSheet(self._get_compact_group_box_stylesheet())
        connect_layout = QVBoxLayout(self.connect_group)
        connect_layout.setContentsMargins(4, 2, 4, 2)
        connect_layout.setSpacing(4)

        connect_frame = QFrame()
        self._apply_plain_toolbar_style(connect_frame)
        self._connect_frame = connect_frame
        connect_frame.setFixedHeight(34)
        connect_frame_layout = QHBoxLayout(connect_frame)
        connect_frame_layout.setContentsMargins(2, 2, 2, 2)
        connect_frame_layout.setSpacing(8)

        login_panel = QFrame()
        login_panel.setFrameShape(QFrame.NoFrame)
        login_panel_layout = QHBoxLayout(login_panel)
        login_panel_layout.setContentsMargins(0, 0, 0, 0)
        login_panel_layout.setSpacing(10)

        sn_label = QLabel("设备SN:")
        sn_label.setFixedWidth(52)

        self.sn_input = QLineEdit()
        self.sn_input.setPlaceholderText("支持SIOT和非SIOT设备")
        self.sn_input.returnPressed.connect(self.on_connect_button_clicked)
        self.sn_input.textChanged.connect(self.on_sn_input_changed)

        self.connect_btn = QPushButton()
        self.connect_btn.clicked.connect(self.on_connect_button_clicked)
        self.connect_btn.setFixedSize(72, 28)
        self.connect_btn.setIconSize(QSize(16, 16))

        self.clear_console_button = QPushButton("清空窗口")
        self.clear_console_button.setFixedSize(82, 28)
        self.clear_console_button.setCursor(Qt.PointingHandCursor)
        self.clear_console_button.setToolTip("清空交互窗口内容")
        self.clear_console_button.clicked.connect(self.on_console_clear_requested)

        login_panel_layout.addWidget(sn_label)
        login_panel_layout.addWidget(self.sn_input, 1)
        login_panel_layout.addWidget(self.connect_btn)
        login_panel_layout.addWidget(self.clear_console_button)

        download_panel = QFrame()
        download_panel.setFrameShape(QFrame.NoFrame)
        download_panel_layout = QHBoxLayout(download_panel)
        download_panel_layout.setContentsMargins(0, 0, 0, 0)
        download_panel_layout.setSpacing(10)

        download_label = QLabel("下载位置:")
        download_label.setFixedWidth(64)

        self.download_path_label = PathDisplayLabel()
        self.download_path_label.setMinimumHeight(28)
        self.download_path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.download_path_label.setToolTip("双击打开目录")
        self.download_path_label.double_clicked.connect(self.open_download_directory)
        self.download_path_label.setStyleSheet(self._get_download_path_label_stylesheet())

        self.choose_download_path_btn = QPushButton()
        self.choose_download_path_btn.setFixedSize(32, 28)
        self.choose_download_path_btn.setIcon(QIcon(":/icons/common/dir.png"))
        self.choose_download_path_btn.setIconSize(QSize(16, 16))
        self.choose_download_path_btn.setToolTip("选择下载目录")
        self.choose_download_path_btn.clicked.connect(self.choose_download_directory)

        download_panel_layout.addWidget(download_label)
        download_panel_layout.addWidget(self.download_path_label, 1)
        download_panel_layout.addWidget(self.choose_download_path_btn)

        connect_frame_layout.addWidget(login_panel, 1)
        connect_frame_layout.addWidget(download_panel, 1)
        if self._session_tab_mode:
            download_panel.hide()
        connect_layout.addWidget(connect_frame)

        self.command_group = QGroupBox()
        self.command_group.setStyleSheet(self._get_compact_group_box_stylesheet())
        command_layout = QVBoxLayout(self.command_group)
        command_layout.setContentsMargins(4, 2, 4, 2)
        command_layout.setSpacing(4)

        self.console_edit = DebugConsoleEdit()
        self.console_edit.setStyleSheet(self._get_console_stylesheet())
        self.console_edit.set_input_enabled(False)
        self.console_edit.command_submitted.connect(self.on_console_command_submitted)
        self.console_edit.history_prev_requested.connect(self.on_history_prev_requested_from_console)
        self.console_edit.history_next_requested.connect(self.on_history_next_requested_from_console)
        self.console_edit.copy_succeeded.connect(lambda: self.show_success("复制成功", 1000))
        self.console_edit.console_commands_pasted.connect(self.on_console_commands_pasted)
        self.console_edit.input_text_changed.connect(self.on_console_input_text_changed)
        self.console_edit.installEventFilter(self)
        command_layout.addWidget(self.console_edit, 1)

        command_input_frame = QFrame()
        self._apply_plain_toolbar_style(command_input_frame)
        self.command_input_frame = command_input_frame
        self._command_input_frame = command_input_frame
        command_input_frame.setFixedHeight(34)
        command_input_layout = QHBoxLayout(command_input_frame)
        command_input_layout.setContentsMargins(2, 2, 2, 2)
        command_input_layout.setSpacing(8)

        self.show_timestamp_checkbox = QPushButton()
        self.show_timestamp_checkbox.setCheckable(True)
        self.show_timestamp_checkbox.setChecked(True)
        self.show_timestamp_checkbox.setFixedSize(32, 28)
        self.show_timestamp_checkbox.setIconSize(QSize(18, 18))
        self.show_timestamp_checkbox.setToolTip("显示/隐藏时间戳")
        self.show_timestamp_checkbox.toggled.connect(self.on_show_timestamp_toggled)
        self._update_timestamp_toggle_icon(True)

        self.command_type_combo = NoWheelComboBox()
        self.command_type_combo.setFixedSize(92, 28)
        self.command_type_combo.setStyleSheet(StyleManager.get_COMBOBOX())
        for text, prefix in self.COMMAND_TYPES:
            self.command_type_combo.addItem(text, prefix)
        self.command_type_combo.currentIndexChanged.connect(self.on_command_type_changed)

        self.command_input = HistoryLineEdit()
        self.command_input.setPlaceholderText("直接输入命令内容，回车发送...")
        self.command_input.setClearButtonEnabled(True)
        self.command_input.returnPressed.connect(self.on_send_button_clicked)
        self.command_input.history_prev_requested.connect(self.on_history_prev_requested_from_input)
        self.command_input.history_next_requested.connect(self.on_history_next_requested_from_input)
        self.command_input.textChanged.connect(self.on_command_input_text_changed)
        self.command_input.installEventFilter(self)

        self.send_btn = QPushButton()
        self.send_btn.setFixedSize(84, 28)
        self.send_btn.setIcon(QIcon(":/icons/common/send.png"))
        self.send_btn.setIconSize(QSize(16, 16))
        self.send_btn.setToolTip("发送命令")
        self.send_btn.clicked.connect(self.on_send_button_clicked)

        self.send_all_toggle = QPushButton()
        self.send_all_toggle.setObjectName("debugSendAllToggle")
        self.send_all_toggle.setCheckable(True)
        self.send_all_toggle.setChecked(False)
        self.send_all_toggle.setFixedSize(32, 28)
        self.send_all_toggle.setIconSize(QSize(18, 18))
        self.send_all_toggle.toggled.connect(self.on_send_all_toggled)
        self._update_send_all_toggle_icon(False)

        self.add_shortcut_btn = QPushButton()
        self.add_shortcut_btn.setFixedSize(28, 28)
        self.add_shortcut_btn.setIcon(QIcon(":/icons/common/add.png"))
        self.add_shortcut_btn.setIconSize(QSize(16, 16))
        self.add_shortcut_btn.setToolTip("添加到快捷方式")
        self.add_shortcut_btn.setStyleSheet(self._get_add_button_stylesheet())
        self.add_shortcut_btn.clicked.connect(self.on_add_shortcut_clicked)

        self.toggle_shortcut_btn = QPushButton()
        self.toggle_shortcut_btn.setFixedSize(28, 28)
        self.toggle_shortcut_btn.setIcon(QIcon(":/icons/common/expand.png"))
        self.toggle_shortcut_btn.setIconSize(QSize(16, 16))
        self.toggle_shortcut_btn.setToolTip("收起快捷方式")
        self.toggle_shortcut_btn.clicked.connect(self.on_toggle_shortcuts_clicked)

        command_input_layout.addWidget(self.show_timestamp_checkbox)
        command_input_layout.addWidget(self.command_type_combo)
        command_input_layout.addWidget(self.command_input, 1)
        command_input_layout.addWidget(self.send_btn)
        command_input_layout.addWidget(self.send_all_toggle)
        command_input_layout.addWidget(self.add_shortcut_btn)
        command_input_layout.addWidget(self.toggle_shortcut_btn)
        command_layout.addWidget(command_input_frame, 0)

        self.shortcut_frame = QFrame()
        self.shortcut_frame.setFrameShape(QFrame.StyledPanel)
        self.shortcut_frame.setStyleSheet(StyleManager.get_QUERY_FRAME())
        self._shortcut_frame = self.shortcut_frame
        self.shortcut_frame.setFixedHeight(self.SHORTCUT_EXPANDED_HEIGHT)
        shortcut_layout = QVBoxLayout(self.shortcut_frame)
        shortcut_layout.setContentsMargins(4, 4, 4, 4)
        shortcut_layout.setSpacing(4)

        self.shortcut_scroll = QScrollArea()
        self.shortcut_scroll.setWidgetResizable(False)
        self.shortcut_scroll.setFrameShape(QFrame.NoFrame)
        self.shortcut_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.shortcut_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.shortcut_scroll.setStyleSheet(StyleManager.get_SCROLL_AREA())
        self.shortcut_scroll.viewport().installEventFilter(self)
        self.shortcut_scroll.setContextMenuPolicy(Qt.CustomContextMenu)
        self.shortcut_scroll.customContextMenuRequested.connect(self.on_shortcut_scroll_context_menu)
        self.shortcut_scroll.viewport().setContextMenuPolicy(Qt.CustomContextMenu)
        self.shortcut_scroll.viewport().customContextMenuRequested.connect(self.on_shortcut_scroll_context_menu)

        self.shortcut_hint_label = QLabel(
            "长按快捷按钮拖动排序，右键按钮编辑/删除，右键空白区恢复默认/清空",
            self.shortcut_scroll.viewport(),
        )
        self.shortcut_hint_label.setObjectName("shortcutHintLabel")
        self.shortcut_hint_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.shortcut_hint_label.setStyleSheet(self._get_shortcut_hint_stylesheet())

        self.shortcut_container = QWidget()
        self.shortcut_flow_layout = FlowLayout(self.shortcut_container, margin=0, h_spacing=4, v_spacing=4)
        self.shortcut_container.setLayout(self.shortcut_flow_layout)
        self.shortcut_container.setContextMenuPolicy(Qt.CustomContextMenu)
        self.shortcut_container.customContextMenuRequested.connect(self.on_shortcut_blank_context_menu)

        self.shortcut_scroll.setWidget(self.shortcut_container)
        self.shortcut_hint_label.lower()
        shortcut_layout.addWidget(self.shortcut_scroll)
        command_layout.addWidget(self.shortcut_frame, 0)

        content_layout.addWidget(self.connect_group, 0)
        content_layout.addWidget(self.command_group, 1)
        page_layout.addWidget(self.debug_content_frame, 1)

        self.history_popup = HistorySuggestionPopup(self)
        self.history_popup.command_clicked.connect(self.on_history_popup_command_clicked)
        self.history_popup.delete_requested.connect(self.on_history_popup_delete_requested)
        if not self._session_tab_mode:
            self._set_session_event_filter_active(True)

        self.on_command_type_changed()
        self.update_send_button()
        self._hide_history_suggestions()
        self.update_connect_button()

    def _set_session_event_filter_active(self, active):
        if not self._session_tab_mode:
            return
        app = QApplication.instance()
        if app is None or self._history_event_filter_installed == bool(active):
            return
        if active:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)
        self._history_event_filter_installed = bool(active)

    def _apply_plain_toolbar_style(self, frame):
        """工具条容器不显示外层边框。"""
        frame.setFrameShape(QFrame.NoFrame)
        frame.setFrameShadow(QFrame.Plain)
        frame.setStyleSheet("QFrame { border: none; background: transparent; }")

    @staticmethod
    def _get_compact_group_box_stylesheet():
        return f"""
        QGroupBox {{
            color: {t('text_primary')};
            font-size: 12px;
            font-weight: bold;
            border: none;
            margin-top: 2px;
            margin-bottom: 4px;
            padding-top: 0px;
            background-color: transparent;
        }}
        QGroupBox::title {{
            subcontrol-origin: margin;
            subcontrol-position: top left;
            left: 10px;
            padding: 0 5px;
        }}
        """

    @staticmethod
    def _get_session_tabs_stylesheet():
        return f"""
        QWidget#debugSessionTabs {{
            background-color: {t('bg_dark')};
            border: none;
        }}
        QScrollArea#debugSessionTabScrollArea {{
            background-color: {t('bg_dark')};
            border: none;
        }}
        QStackedWidget#debugSessionStack {{
            background-color: {t('bg_dark')};
        }}
        QTabBar#debugSessionTabBar {{
            background-color: {t('bg_dark')};
        }}
        QTabBar#debugSessionTabBar::tab {{
            color: {t('text_secondary')};
            background-color: {t('bg_mid')};
            border: 1px solid {t('border')};
            border-bottom: 1px solid {t('border')};
            border-top-left-radius: 4px;
            border-top-right-radius: 4px;
            padding: 5px 2px 5px 5px;
            min-height: 20px;
            margin-right: 3px;
        }}
        QTabBar#debugSessionTabBar::tab:selected {{
            color: {t('text_primary')};
            background-color: {t('bg_dark')};
            border-bottom-color: {t('bg_dark')};
        }}
        QTabBar#debugSessionTabBar::tab:hover:!selected {{
            color: {t('text_primary')};
            background-color: {t('bg_hover')};
        }}
        """

    @staticmethod
    def _get_session_tab_action_stylesheet(state="disconnected", show_close=False):
        color_tokens = {
            "connecting": "text_hint",
            "connected": "status_success",
            "failed": "status_failed",
            "disconnected": "text_hint",
        }
        color = t("text_secondary") if show_close else t(color_tokens.get(state, "text_hint"))
        font_size = 12 if show_close else 9
        return f"""
        QToolButton#debugSessionCloseButton {{
            color: {color};
            background-color: transparent;
            border: 1px solid transparent;
            border-radius: 3px;
            padding: 0px;
            font-size: {font_size}px;
        }}
        QToolButton#debugSessionCloseButton:hover {{
            color: {t('text_primary')};
            background-color: {t('bg_hover')};
            border-color: {t('border_hover')};
        }}
        QToolButton#debugSessionCloseButton:disabled {{
            color: {t('text_disabled')};
            background-color: transparent;
            border-color: transparent;
        }}
        """

    @staticmethod
    def _get_add_button_stylesheet():
        return f"""
        QPushButton {{
            color: {t('text_primary')};
            background-color: {t('bg_mid')};
            border: 1px solid {t('border')};
            border-radius: 3px;
            padding: 0px;
        }}
        QPushButton:hover {{
            background-color: {t('bg_hover')};
            border-color: {t('border_hover')};
        }}
        QPushButton:disabled {{
            color: {t('text_disabled')};
            background-color: {t('bg_mid')};
            border-color: {t('border')};
        }}
        """

    def init_worker(self):
        self.worker_thread = QThread(self)
        self.worker = SiotDebugWorker()
        self.worker.moveToThread(self.worker_thread)
        self.worker_thread.finished.connect(self.worker.deleteLater)

        self.request_connect.connect(self.worker.connect_with_accounts)
        self.request_command.connect(self.worker.execute_command)
        self.request_disconnect.connect(self.worker.disconnect_device)

        self.worker.status_message.connect(self.on_worker_status_message)
        self.worker.connected.connect(self.on_connected)
        self.worker.connect_failed.connect(self.on_connect_failed)
        self.worker.connect_cancelled.connect(self.on_connect_cancelled)
        self.worker.disconnected.connect(self.on_disconnected)
        self.worker.command_output.connect(self.append_output)
        self.worker.stream_log_output.connect(self.append_stream_log_output)
        self.worker.command_progress.connect(self.on_command_progress)
        self.worker.command_failed.connect(self.on_command_failed)
        self.worker.command_finished.connect(self.on_command_finished)

        self.worker_thread.start()

    def eventFilter(self, watched, event):
        if (
            hasattr(self, "shortcut_scroll")
            and watched is self.shortcut_scroll.viewport()
            and event.type() == QEvent.Resize
        ):
            self._schedule_shortcut_area_geometry_refresh()

        if self.history_popup is not None and self.history_popup.isVisible():
            if event.type() == QEvent.MouseButtonPress:
                if self._should_hide_history_popup_on_click(watched, event):
                    self._hide_history_suggestions()

        if event.type() == QEvent.KeyPress:
            if watched is self.command_input:
                if self._handle_history_popup_key_event("input", self.command_input.text(), event):
                    return True
            elif watched is self.console_edit:
                if self._handle_history_popup_key_event("console", self.console_edit.current_input(), event):
                    return True
        return super().eventFilter(watched, event)

    def on_page_show(self):
        self.show_info("调试页面")
        if self._session_tab_mode:
            self._schedule_shortcut_area_geometry_refresh()
            self._set_session_event_filter_active(True)
        else:
            current_session = self.session_tabs.currentWidget()
            if current_session is not None:
                current_session._set_session_event_filter_active(True)

    def on_page_hide(self):
        if self._session_tab_mode:
            self._set_session_event_filter_active(False)
            self._hide_history_suggestions()
            return
        for session in self._sessions.values():
            session._set_session_event_filter_active(False)
            session._hide_history_suggestions()

    def load_config(self):
        app_config = config_manager.load_app_config()
        if self._session_tab_mode:
            self.sn_input.blockSignals(True)
            self.sn_input.setText(self._session_sn)
            self.sn_input.blockSignals(False)
        self.download_root = self._normalize_download_root(app_config.debug_download_path)
        self.update_download_path_label()
        if not app_config.debug_shortcuts_initialized:
            if app_config.debug_shortcuts:
                app_config.debug_shortcuts_initialized = True
            else:
                app_config.debug_shortcuts = list(self.DEFAULT_SHORTCUT_COMMANDS)
                app_config.debug_shortcuts_initialized = True
            config_manager.save_app_config(app_config)
        self.shortcut_commands = [
            normalized
            for cmd in app_config.debug_shortcuts[:self.MAX_SHORTCUTS]
            if cmd.strip()
            for normalized in [self._normalize_display_command(cmd)]
            if normalized
        ]
        history_key = self._session_sn.upper()
        configured_history = (
            app_config.debug_command_history_by_sn.get(history_key, app_config.debug_command_history)
            if self._session_tab_mode
            else app_config.debug_command_history
        )
        self.command_history = [
            normalized
            for cmd in configured_history[:self.MAX_HISTORY]
            if cmd.strip()
            for normalized in [self._normalize_history_command(cmd)]
            if normalized
        ]
        self.history_index = None
        self.history_draft = ""
        if self._session_tab_mode:
            self.refresh_shortcut_buttons()

    def save_config(self):
        app_config = config_manager.load_app_config()
        app_config.debug_download_path = self.download_root
        if self._session_tab_mode:
            app_config.debug_shortcuts = self.shortcut_commands[:self.MAX_SHORTCUTS]
            app_config.debug_shortcuts_initialized = True
            coordinator = DebugPage._get_session_coordinator(self)
            if coordinator is not None:
                app_config.debug_session_tabs = coordinator._get_debug_session_tabs_config()
            if self._session_sn.strip():
                history_by_sn = dict(app_config.debug_command_history_by_sn)
                history_by_sn[self._session_sn.upper()] = self.command_history[-self.MAX_HISTORY:]
                app_config.debug_command_history_by_sn = history_by_sn
        else:
            app_config.debug_session_tabs = self._get_debug_session_tabs_config()
        config_manager.save_app_config(app_config)

    def _normalize_history_command(self, command):
        return self._normalize_display_command(command)

    def _persist_command_history(self):
        self.save_config()

    def _record_successful_command(self, command):
        command = self._normalize_history_command(command)
        if not command:
            return

        if command in self.command_history:
            self.command_history.remove(command)
        self.command_history.append(command)
        if len(self.command_history) > self.MAX_HISTORY:
            self.command_history = self.command_history[-self.MAX_HISTORY:]
        self.history_index = None
        self.history_draft = ""
        self._persist_command_history()

    def on_sn_input_changed(self, _text):
        self.save_config()

    def connect_to_device_sn(self, sn: str):
        if not self._session_tab_mode:
            self._connect_device_sns([sn])
            return

        sn = (sn or "").strip()
        if not sn:
            self.show_warning("设备SN为空，无法连接")
            return

        self.pending_target_sn = sn
        self.sn_input.setText(sn)

        if self.connecting and not self.connected:
            self.on_cancel_connect_clicked()
            return

        if self.connected:
            current_sn = str(self.current_context.get("sn") or self.sn_input.text() or "").strip()
            if current_sn == sn:
                self.pending_target_sn = ""
                self.show_info(f"设备 {sn} 已连接")
                return
            self.on_disconnect_clicked()
            return

        self._start_pending_connect()

    def connect_to_device_sns(self, sns):
        if not self._session_tab_mode:
            self._connect_device_sns(sns)

    def _start_pending_connect(self):
        if self._session_closing:
            self.pending_target_sn = ""
            return
        target_sn = (self.pending_target_sn or "").strip()
        if not target_sn or self.connected or self.connecting:
            return

        self.sn_input.setText(target_sn)
        self.pending_target_sn = ""
        self.on_connect_button_clicked()

    def _schedule_pending_connect(self):
        if self._session_closing or not (self.pending_target_sn or "").strip():
            return
        QTimer.singleShot(self.PENDING_RECONNECT_DELAY_MS, self._start_pending_connect)

    def on_environment_changed(self, env):
        if not self._session_tab_mode:
            for device_sn in list(self._sessions):
                self.close_session_tab(device_sn)
            return
        self.current_context = {}
        self.pending_target_sn = ''
        self.on_console_clear_requested()

    def on_connect_button_clicked(self):
        if self.connecting and not self.connected:
            self.on_cancel_connect_clicked()
            return

        if self.connected:
            self.on_disconnect_clicked()
            return

        seetong_username, seetong_password = get_seetong_account_config()
        seetong_username = (seetong_username or "").strip()
        seetong_password = (seetong_password or "").strip()
        if not seetong_username or not seetong_password:
            prompt_configure_account(self, account_type="seetong")
            return

        sn = self.sn_input.text().strip()
        if not sn:
            self.show_warning("请输入设备SN")
            return

        env, device_username, device_password = get_account_config()
        if not device_username or not device_password:
            prompt_configure_account(self, account_type="device")
            return

        self._begin_connection(
            sn,
            env,
            device_username,
            device_password,
            seetong_username,
            seetong_password,
        )

    def _begin_connection(
        self,
        sn,
        env,
        device_username,
        device_password,
        seetong_username,
        seetong_password,
    ):
        self._session_sn = str(sn or "").strip()
        if self._session_tab_mode:
            app_config = config_manager.load_app_config()
            commands = app_config.debug_command_history_by_sn.get(
                self._session_sn.upper(), app_config.debug_command_history
            )
            self.command_history = [
                normalized
                for command in commands[-self.MAX_HISTORY:]
                if command.strip()
                for normalized in [self._normalize_history_command(command)]
                if normalized
            ]
            self.history_index = None
            self.history_draft = ""
        self.sn_input.blockSignals(True)
        self.sn_input.setText(self._session_sn)
        self.sn_input.blockSignals(False)
        self.pending_target_sn = ""
        self.set_connecting_state(True)
        self.append_output("开始连接...")
        self.worker.prepare_connect()
        self._session_state = "connecting"
        self.session_state_changed.emit(self._session_state)
        self.request_connect.emit(
            sn,
            env,
            device_username,
            device_password,
            seetong_username,
            seetong_password,
        )

    def choose_download_directory(self):
        selected_dir = QFileDialog.getExistingDirectory(
            self,
            "选择文件下载目录",
            self.download_root,
            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks,
        )
        if not selected_dir:
            return
        self.download_root = self._normalize_download_root(selected_dir)
        self.update_download_path_label()
        if not self._session_tab_mode:
            for session in self._sessions.values():
                session.download_root = self.download_root
                session.update_download_path_label()
        self.save_config()

    def open_download_directory(self):
        directory = Path(self.download_root)
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def update_download_path_label(self):
        label_width = self.download_path_label.width()
        if label_width <= 0:
            label_width = 190
        path_metrics = QFontMetrics(self.download_path_label.font())
        display_path = path_metrics.elidedText(
            self.download_root,
            Qt.ElideMiddle,
            max(0, label_width - 14),
        )
        self.download_path_label.setText(display_path)
        self.download_path_label.setToolTip(f"{self.download_root}\n双击打开目录")

    def _update_timestamp_toggle_icon(self, checked: bool):
        self.show_timestamp_checkbox.setIcon(self._timestamp_on_icon if checked else self._timestamp_off_icon)

    @staticmethod
    def _create_gray_icon(resource_path: str) -> QIcon:
        pixmap = QPixmap(resource_path)
        if pixmap.isNull():
            return QIcon()

        image = pixmap.toImage().convertToFormat(QImage.Format_ARGB32)
        for y in range(image.height()):
            for x in range(image.width()):
                color = image.pixelColor(x, y)
                alpha = color.alpha()
                gray = int(color.red() * 0.299 + color.green() * 0.587 + color.blue() * 0.114)
                color.setRgb(gray, gray, gray, alpha)
                image.setPixelColor(x, y, color)
        return QIcon(QPixmap.fromImage(image))

    def on_cancel_connect_clicked(self):
        if not self.connecting or self.connected or self.canceling_connect:
            return

        self.canceling_connect = True
        self.update_connect_button()
        self.worker.cancel_pending_connect()

    def on_connect_cancelled(self):
        if not self.canceling_connect:
            return
        self.connecting = False
        self.canceling_connect = False
        self.current_context = {}
        self._session_state = "disconnected"
        self.session_state_changed.emit(self._session_state)
        self.sn_input.setEnabled(True)
        self.console_edit.set_input_enabled(False)
        self.console_edit.set_input_locked(False)
        self.command_input.setEnabled(True)
        self.command_type_combo.setEnabled(True)
        self.update_shortcut_controls()
        self.update_send_button()
        self.update_connect_button()
        self.append_output("已取消连接")
        self.show_info("已取消连接")
        self._schedule_pending_connect()

    def on_disconnect_clicked(self):
        if not self.connected:
            return

        self.connecting = True
        self.console_edit.set_input_enabled(False)
        self.console_edit.set_input_locked(True)
        self.update_connect_button()
        self.append_output("正在断开连接...")
        self.request_disconnect.emit()

    def on_console_command_submitted(self, command):
        self._submit_command(command, source="console")

    def on_console_commands_pasted(self, commands, trailing_input):
        if not commands:
            self.console_edit.set_current_input(trailing_input)
            return
        self._pending_console_commands = list(commands[1:])
        self._pending_console_command_broadcasts = [
            DebugPage._is_send_all_enabled(self)
        ] * len(self._pending_console_commands)
        self._pending_console_command_sources = ["console"] * len(self._pending_console_commands)
        self._pending_console_input = trailing_input
        self._submit_command(commands[0], source="console")

    def on_send_button_clicked(self):
        command = self._normalize_display_command(self.command_input.text())
        if not command:
            return
        self._submit_command(command, source="input")

    def on_add_shortcut_clicked(self):
        command = self._normalize_display_command(self.command_input.text())
        if not command:
            self.show_warning("请输入命令后再添加快捷方式")
            return

        if len(self.shortcut_commands) >= self.MAX_SHORTCUTS and command not in self.shortcut_commands:
            self.show_warning(f"最多只能添加 {self.MAX_SHORTCUTS} 个快捷方式")
            return

        if command in self.shortcut_commands:
            self.shortcut_commands.remove(command)

        self.shortcut_commands.append(command)
        self.shortcut_commands = self.shortcut_commands[:self.MAX_SHORTCUTS]
        self.refresh_shortcut_buttons()
        self.save_config()
        self.show_success("快捷方式已添加", 1500)

    def on_toggle_shortcuts_clicked(self):
        self.shortcut_collapsed = not self.shortcut_collapsed
        coordinator = DebugPage._get_session_coordinator(self)
        if coordinator is not None:
            coordinator._shared_shortcut_collapsed = self.shortcut_collapsed
        self.shortcut_frame.setVisible(not self.shortcut_collapsed)
        self.toggle_shortcut_btn.setToolTip("展开快捷方式" if self.shortcut_collapsed else "收起快捷方式")
        if not self.shortcut_collapsed:
            self._schedule_shortcut_area_geometry_refresh()

    def on_show_timestamp_toggled(self, checked):
        self._update_timestamp_toggle_icon(checked)
        self.console_edit.set_show_timestamps(checked)

    def on_send_all_toggled(self, checked):
        coordinator = DebugPage._get_session_coordinator(self)
        if coordinator is None:
            self._set_send_all_toggle_state(checked)
            return

        coordinator._send_all_enabled = bool(checked)
        for session in coordinator._sessions.values():
            session._set_send_all_toggle_state(checked)

    def _set_send_all_toggle_state(self, checked):
        toggle = self.send_all_toggle
        previous_blocked = toggle.blockSignals(True)
        toggle.setChecked(bool(checked))
        toggle.blockSignals(previous_blocked)
        self._update_send_all_toggle_icon(checked)

    def _update_send_all_toggle_icon(self, checked):
        icon_name = "send_all_on.png" if checked else "send_all_off.png"
        self.send_all_toggle.setIcon(QIcon(f":/icons/common/{icon_name}"))
        self.send_all_toggle.setToolTip(
            "已开启：命令和快捷方式发送到所有已登录窗口"
            if checked
            else "关闭：命令和快捷方式仅发送到当前窗口"
        )

    def _is_send_all_enabled(self):
        if not getattr(self, "_session_tab_mode", False):
            return False
        coordinator = DebugPage._get_session_coordinator(self)
        if coordinator is not None:
            return bool(coordinator._send_all_enabled)
        toggle = getattr(self, "send_all_toggle", None)
        return bool(toggle is not None and toggle.isChecked())

    @staticmethod
    def _get_session_coordinator(session):
        coordinator_ref = getattr(
            session,
            "_session_coordinator_ref",
            getattr(session, "_session_coordinator", None),
        )
        if isinstance(coordinator_ref, weakref.ReferenceType):
            return coordinator_ref()
        return coordinator_ref

    def on_command_type_changed(self):
        self.command_type_prefix = self.current_command_prefix()
        self.console_edit.setPlaceholderText(
            f"登录后可直接输入命令，回车发送指令..."
        )

    def on_shortcut_clicked(self, command):
        self._submit_command(command, source="shortcut")

    def on_delete_shortcut_clicked(self, command):
        if command not in self.shortcut_commands:
            return
        self.shortcut_commands.remove(command)
        self.refresh_shortcut_buttons()
        self.save_config()

    def on_clear_shortcuts_clicked(self):
        if not self.shortcut_commands:
            return
        self.shortcut_commands = []
        self.refresh_shortcut_buttons()
        self.save_config()
        self.show_success("快捷方式已清空", 1500)

    def on_restore_default_shortcuts_clicked(self):
        self.shortcut_commands = list(self.DEFAULT_SHORTCUT_COMMANDS[:self.MAX_SHORTCUTS])
        self.refresh_shortcut_buttons()
        self.save_config()
        self.show_success("已恢复默认快捷方式", 1500)

    def on_shortcut_reorder_requested(self, dragged_command, target_command):
        if dragged_command not in self.shortcut_commands or target_command not in self.shortcut_commands:
            return
        if dragged_command == target_command:
            return

        dragged_index = self.shortcut_commands.index(dragged_command)
        target_index = self.shortcut_commands.index(target_command)
        command = self.shortcut_commands.pop(dragged_index)

        if dragged_index < target_index:
            target_index -= 1

        self.shortcut_commands.insert(target_index, command)
        self.refresh_shortcut_buttons()
        self.save_config()

    def on_edit_shortcut_clicked(self, command):
        if command not in self.shortcut_commands:
            return

        dialog = ShortcutEditDialog(command, self)
        if dialog.exec_() != QDialog.Accepted:
            return

        new_command = dialog.command_text()
        new_command = self._normalize_display_command(new_command)
        if not new_command:
            self.show_warning("快捷命令不能为空")
            return

        if new_command == command:
            return

        if new_command in self.shortcut_commands:
            self.show_warning("该快捷命令已存在")
            return

        index = self.shortcut_commands.index(command)
        self.shortcut_commands[index] = new_command
        self.refresh_shortcut_buttons()
        self.save_config()
        self.show_success("快捷方式已更新", 1500)

    def show_shortcut_context_menu(self, button, pos, command):
        menu = QMenu(button)
        menu.setStyleSheet(self._get_shortcut_context_menu_stylesheet())
        edit_action = menu.addAction("编辑")
        delete_action = menu.addAction("删除")
        menu.ensurePolished()
        menu.adjustSize()
        selected_action = menu.exec_(button.mapToGlobal(pos))

        if selected_action == edit_action:
            self.on_edit_shortcut_clicked(command)
        elif selected_action == delete_action:
            self.on_delete_shortcut_clicked(command)

    def on_shortcut_blank_context_menu(self, pos):
        child = self.shortcut_container.childAt(pos)
        if isinstance(child, QPushButton):
            return

        self._show_shortcut_blank_context_menu(self.shortcut_container.mapToGlobal(pos))

    def on_shortcut_scroll_context_menu(self, pos):
        viewport = self.shortcut_scroll.viewport()
        global_pos = viewport.mapToGlobal(pos)
        container_pos = self.shortcut_container.mapFromGlobal(global_pos)
        child = self.shortcut_container.childAt(container_pos)
        if isinstance(child, QPushButton):
            return

        self._show_shortcut_blank_context_menu(global_pos)

    def _show_shortcut_blank_context_menu(self, global_pos):
        menu = QMenu(self.shortcut_container)
        menu.setStyleSheet(self._get_shortcut_context_menu_stylesheet())
        restore_action = menu.addAction("恢复默认快捷方式")
        clear_action = menu.addAction("清空快捷方式")
        clear_action.setEnabled(bool(self.shortcut_commands))
        selected_action = menu.exec_(global_pos)

        if selected_action == restore_action:
            self.on_restore_default_shortcuts_clicked()
        elif selected_action == clear_action:
            self.on_clear_shortcuts_clicked()

    def on_history_prev_requested_from_input(self):
        current_text = self.command_input.text()
        if self._should_handle_popup_navigation("input", current_text):
            self.history_popup.select_prev()
            return
        value = self._navigate_history(current_text, previous=True)
        if value is not None:
            self._prepare_history_navigation_update("input")
            self.command_input.setText(value)
            self.command_input.setCursorPosition(len(value))

    def on_history_next_requested_from_input(self):
        current_text = self.command_input.text()
        if self._should_handle_popup_navigation("input", current_text):
            self.history_popup.select_next()
            return
        value = self._navigate_history(current_text, previous=False)
        if value is not None:
            self._prepare_history_navigation_update("input")
            self.command_input.setText(value)
            self.command_input.setCursorPosition(len(value))

    def on_history_prev_requested_from_console(self):
        current_text = self.console_edit.current_input()
        if self._should_handle_popup_navigation("console", current_text):
            self.history_popup.select_prev()
            return
        value = self._navigate_history(current_text, previous=True)
        if value is not None:
            self._prepare_history_navigation_update("console")
            self.console_edit.set_current_input(value)

    def on_history_next_requested_from_console(self):
        current_text = self.console_edit.current_input()
        if self._should_handle_popup_navigation("console", current_text):
            self.history_popup.select_next()
            return
        value = self._navigate_history(current_text, previous=False)
        if value is not None:
            self._prepare_history_navigation_update("console")
            self.console_edit.set_current_input(value)

    def on_command_input_text_changed(self, text):
        self._handle_history_input_changed("input", text)

    def on_console_input_text_changed(self, text):
        self._handle_history_input_changed("console", text)

    def on_history_popup_command_clicked(self, command):
        self._apply_history_suggestion(self._active_suggestion_context, command, submit=False)

    def on_history_popup_delete_requested(self, command):
        self._delete_history_suggestion(self._active_suggestion_context, command)

    def _prepare_history_navigation_update(self, context):
        self._history_suggestion_suppressed_contexts.add(context)
        self._history_programmatic_update_contexts.add(context)
        if self._active_suggestion_context == context:
            self._hide_history_suggestions()

    def _handle_history_input_changed(self, context, text):
        if context in self._history_programmatic_update_contexts:
            self._history_programmatic_update_contexts.discard(context)
            return

        if context in self._history_suggestion_suppressed_contexts:
            self._history_suggestion_suppressed_contexts.discard(context)

        self._update_history_suggestions(context, text)

    def _should_handle_popup_navigation(self, context, current_text):
        return (
            bool(str(current_text or "").strip())
            and self._active_suggestion_context == context
            and self.history_popup is not None
            and self.history_popup.isVisible()
            and self.history_popup.has_suggestions()
        )

    def _match_command_history(self, text):
        query = self._normalize_history_command(text)
        if not query:
            return []

        lowered_query = query.lower()
        prefix_matches = []
        for command in reversed(self.command_history):
            lowered_command = command.lower()
            if lowered_command.startswith(lowered_query):
                prefix_matches.append(command)
        return prefix_matches

    def _update_history_suggestions(self, context, text):
        normalized_text = self._normalize_history_command(text)
        if not normalized_text:
            if self._active_suggestion_context == context:
                self._hide_history_suggestions()
            return

        suggestions = self._match_command_history(normalized_text)
        if not suggestions:
            if self._active_suggestion_context == context:
                self._hide_history_suggestions()
            return

        self._active_suggestion_context = context
        self.history_popup.set_suggestions(suggestions)
        self.history_popup.show_popup(
            self._history_popup_position(context),
            self._history_popup_available_width(context),
        )

    def _history_popup_position(self, context):
        if context == "console":
            cursor_rect = self.console_edit.cursorRect()
            popup_origin = cursor_rect.bottomLeft() + QPoint(0, 4)
            return self.console_edit.viewport().mapTo(self, popup_origin)
        # The command input is shared outside this session widget.
        global_pos = self.command_input.mapToGlobal(
            QPoint(0, self.command_input.height() + 2)
        )
        return self.mapFromGlobal(global_pos)

    def _history_popup_available_width(self, context):
        if context == "console":
            viewport_width = self.console_edit.viewport().width()
            cursor_rect = self.console_edit.cursorRect()
            return max(HistorySuggestionPopup.MIN_WIDTH, viewport_width - cursor_rect.x() - 20)
        return self.command_input.width()

    def _hide_history_suggestions(self):
        self._active_suggestion_context = None
        if self.history_popup is not None:
            self.history_popup.hide()

    def _remove_command_history_entry(self, command):
        normalized_command = self._normalize_history_command(command)
        if not normalized_command or normalized_command not in self.command_history:
            return False

        self.command_history = [cmd for cmd in self.command_history if cmd != normalized_command]
        self.history_index = None
        self.history_draft = ""
        self._persist_command_history()
        return True

    def _delete_history_suggestion(self, context, command):
        if not self._remove_command_history_entry(command):
            return

        if not context:
            self._hide_history_suggestions()
            return

        self._update_history_suggestions(context, self._current_history_input(context))

    def _current_history_input(self, context):
        if context == "console":
            return self.console_edit.current_input()
        return self.command_input.text()

    def _apply_history_suggestion(self, context, command, submit=False):
        if not context or not command:
            return

        if context == "console":
            if submit:
                self.console_edit.clear_current_input()
                self._hide_history_suggestions()
                self._submit_command(command, source="console")
                return
            self.console_edit.set_current_input(command)
        else:
            self.command_input.setText(command)
            self.command_input.setCursorPosition(len(command))
            if submit:
                self._hide_history_suggestions()
                self._submit_command(command, source="input")
                return

        self._hide_history_suggestions()

    def _handle_history_popup_key_event(self, context, current_text, event):
        if not self._should_handle_popup_navigation(context, current_text):
            return False
        if context == "console" and self.console_edit.textCursor().position() < self.console_edit._input_start:
            return False

        key = event.key()
        if key == Qt.Key_Up:
            self.history_popup.select_prev()
            return True
        if key == Qt.Key_Down:
            self.history_popup.select_next()
            return True
        if key in (Qt.Key_Return, Qt.Key_Enter):
            if not self.history_popup.has_active_selection():
                return False
            selected_command = self.history_popup.current_value()
            if selected_command:
                self._apply_history_suggestion(context, selected_command, submit=True)
                return True
            return False
        if key == Qt.Key_Delete:
            if not self.history_popup.has_active_selection():
                return False
            selected_command = self.history_popup.current_value()
            if selected_command:
                self._delete_history_suggestion(context, selected_command)
                return True
            return False
        if key == Qt.Key_Tab:
            selected_command = self.history_popup.current_value()
            if selected_command:
                self._apply_history_suggestion(context, selected_command, submit=False)
            return True
        if key == Qt.Key_Escape:
            self._hide_history_suggestions()
            return True
        return False

    def _should_hide_history_popup_on_click(self, watched, event):
        if self._is_history_popup_widget(watched):
            return False

        if watched in (self.command_input, self.console_edit):
            return False

        widget = watched if isinstance(watched, QWidget) else None
        if self.history_popup is not None and hasattr(event, "globalPos"):
            popup_global_rect = QRect(
                self.history_popup.mapToGlobal(QPoint(0, 0)),
                self.history_popup.size(),
            )
            if popup_global_rect.contains(event.globalPos()):
                return False

        if widget is None or event is None or not hasattr(event, "pos"):
            return True

        global_pos = widget.mapToGlobal(event.pos())
        popup_pos = self.mapFromGlobal(global_pos)
        return not self.history_popup.geometry().contains(popup_pos)

    def _is_history_popup_widget(self, widget):
        current = widget if isinstance(widget, QWidget) else None
        while current is not None:
            if current is self.history_popup:
                return True
            current = current.parentWidget()
        return False

    def _hide_history_suggestions_if_inactive(self):
        if self.history_popup is None or not self.history_popup.isVisible():
            return
        if self.command_input.hasFocus() or self.console_edit.hasFocus():
            return
        self._hide_history_suggestions()

    def _navigate_history(self, current_text, previous=True):
        if not self.command_history:
            return None

        if self.history_index is None:
            self.history_draft = current_text
            self.history_index = len(self.command_history)

        if previous:
            if self.history_index > 0:
                self.history_index -= 1
            return self.command_history[self.history_index]

        if self.history_index < len(self.command_history) - 1:
            self.history_index += 1
            return self.command_history[self.history_index]

        self.history_index = None
        return self.history_draft

    def _submit_command(self, command, source="input", record_history=True, broadcast=True):
        if not self.connected:
            self.show_warning("请先登录设备")
            return

        should_broadcast = (
            broadcast
            and source in {"console", "input", "shortcut"}
            and DebugPage._is_send_all_enabled(self)
        )
        raw_command = command if command is not None else ""
        if source == "console":
            commands = self._split_console_command_batch(raw_command)
            if len(commands) > 1:
                commands = [line for line in commands if self._normalize_display_command(line)]
                self._pending_console_commands = commands[1:]
                self._pending_console_command_broadcasts = [should_broadcast] * len(commands[1:])
                self._pending_console_command_sources = [source] * len(commands[1:])
                raw_command = commands[0] if commands else ""
        command = self._normalize_display_command(raw_command)
        if not command and source == "console":
            self.console_edit.scroll_to_prompt()
            self.console_edit.setFocus(Qt.OtherFocusReason)
            return

        if not command:
            return

        if should_broadcast:
            self._broadcast_command_to_sessions(command, record_history)

        backend_command = self._build_backend_command(command)
        self._hide_history_suggestions()
        self._queue_stream_log_state_update(backend_command)
        self._executing_command = command if record_history else ""
        self._executing_backend_command = backend_command
        self._pending_auto_open_download_paths = []
        self.last_command_source = source
        self._last_command_failed = False
        self.command_running = True
        should_freeze_command_bar = source != "console"
        if should_freeze_command_bar:
            self._command_bar_disabled_for_command = True
            self.command_input.setEnabled(False)
            self.command_type_combo.setEnabled(False)
            self.send_all_toggle.setEnabled(False)
            self.add_shortcut_btn.setEnabled(False)
            self.toggle_shortcut_btn.setEnabled(False)
            self.update_send_button()
        if source == "console":
            self.console_edit.set_input_locked_quietly(True)
            self.console_edit.commit_console_submission_live(command)
        else:
            self.console_edit.commit_command_submission(command)
        QTimer.singleShot(
            0,
            lambda cmd=backend_command, timeout_ms=self.default_timeout_ms, download_root=self.download_root:
                self.request_command.emit(cmd, timeout_ms, download_root),
        )
        if source != "auto":
            self.command_input.clear()

    def _broadcast_command_to_sessions(self, command, record_history):
        coordinator = DebugPage._get_session_coordinator(self)
        if coordinator is None:
            return

        for session in tuple(coordinator._sessions.values()):
            if session is self or not session.connected or session._session_closing:
                continue
            if session.command_running or session._pending_console_commands:
                session._pending_console_commands.append(command)
                session._pending_console_command_broadcasts.append(False)
                session._pending_console_command_sources.append("auto")
                continue
            session._submit_command(
                command,
                source="auto",
                record_history=record_history,
                broadcast=False,
            )

    @staticmethod
    def _split_console_command_batch(command):
        return [line.strip() for line in str(command or "").splitlines() if line.strip()]

    def on_worker_status_message(self, message):
        if not self._should_suppress_output(message):
            self.append_output(message)
        self.show_progress(message)

    def _format_connect_result_message(self, result: str, sn: str = "", detail: str = "", model: str = "") -> str:
        model = str(model or self.current_context.get("model") or "").strip()
        sn = str(sn or self.current_context.get("sn") or self.sn_input.text() or "").strip()
        if model and sn:
            suffix = f" [{model}] {sn}"
        elif sn:
            suffix = f" {sn}"
        elif model:
            suffix = f" [{model}]"
        else:
            suffix = ""
        detail = (detail or "").strip()
        if detail and sn:
            detail = detail.replace(f"设备：{sn}不在线", "设备不在线")
            detail = detail.replace(f"设备:{sn}不在线", "设备不在线")
            detail = detail.replace(f"设备 {sn} 不在线", "设备不在线")
            if detail == f"未找到设备：{sn}":
                detail = "未找到设备"
        if detail == "设备不在线":
            detail = "设备离线"
        if detail:
            return f"{result}{suffix}: {detail}"
        return f"{result}{suffix}"

    def on_connected(self, context):
        self.connected = True
        self.connecting = False
        self._session_state = "connected"
        self.session_state_changed.emit(self._session_state)
        self.pending_target_sn = ""
        self.current_context = context
        self.sn_input.setText(context.get("sn", self.sn_input.text().strip()))
        self.sn_input.setEnabled(False)
        self.update_connect_button()
        self.console_edit.set_input_enabled(True)
        self.console_edit.set_input_locked(False)
        self.command_input.setEnabled(True)
        self.command_type_combo.setEnabled(True)
        self.update_shortcut_controls()
        self.update_send_button()
        sn = self.sn_input.text().strip()
        success_message = f"连接成功 {sn}".rstrip()
        self.append_output(success_message)
        self._flush_pending_output()
        self.show_success(success_message)

    def on_connect_failed(self, message):
        failure_message = self._format_connect_result_message("连接失败", detail=message)
        self.connected = False
        self.connecting = False
        self._session_state = "failed"
        self.session_state_changed.emit(self._session_state)
        self.current_context = {}
        self._pending_stream_log_state = None
        self._last_command_failed = False
        self.sn_input.setEnabled(True)
        self.update_connect_button()
        self.console_edit.set_input_enabled(False)
        self.console_edit.set_input_locked(False)
        self.command_input.setEnabled(True)
        self.command_type_combo.setEnabled(True)
        self.update_shortcut_controls()
        self.update_send_button()
        self.append_output(failure_message, color=t("status_offline"))
        self.show_error(failure_message)

    def on_disconnected(self, message):
        disconnected_message = message or "连接断开"
        if disconnected_message != SESSION_DISCONNECTED_MESSAGE:
            sn = str(self.current_context.get("sn") or self.sn_input.text() or "").strip()
            if sn:
                disconnected_message += f" {sn}"
        self.connected = False
        self.connecting = False
        self._session_state = "disconnected"
        self.session_state_changed.emit(self._session_state)
        self.command_running = False
        self._executing_command = ""
        self._executing_backend_command = ""
        self._pending_console_commands = []
        self._pending_console_command_broadcasts = []
        self._pending_console_command_sources = []
        self._pending_console_input = ""
        self.current_context = {}
        self._stream_log_active = False
        self._pending_stream_log_state = None
        self._last_command_failed = False
        self._pending_auto_open_download_paths = []
        self._pending_output_entries = []
        self._pending_stream_log_entries = []
        self._output_flush_timer.stop()
        self._stream_log_flush_timer.stop()
        self.sn_input.setEnabled(True)
        if hasattr(self, "send_all_toggle"):
            self.send_all_toggle.setEnabled(True)
        self._command_bar_disabled_for_command = False
        self.update_connect_button()
        self.console_edit.set_input_enabled(False)
        self.console_edit.set_input_locked(False)
        self.command_input.setEnabled(True)
        self.command_type_combo.setEnabled(True)
        self.update_shortcut_controls()
        self.update_send_button()
        self._hide_history_suggestions()
        self.append_output(disconnected_message)
        self.show_info(disconnected_message)
        self._schedule_pending_connect()

    def on_command_failed(self, message):
        self._last_command_failed = True
        self._hide_history_suggestions()
        self.append_output(message, color=t("status_offline"))
        self.show_error(message)

    def on_command_progress(self, progress_id, message):
        if not message:
            return
        self.console_edit.update_progress(progress_id, message)

    def on_command_finished(self):
        self.command_running = False
        if not self._last_command_failed:
            self._record_successful_command(self._executing_command)
            self._auto_open_pending_downloads()
        self._executing_command = ""
        self._executing_backend_command = ""
        if self._pending_stream_log_state is not None and not self._last_command_failed:
            self._stream_log_active = self._pending_stream_log_state
        self._pending_stream_log_state = None
        self._last_command_failed = False
        if self._pending_console_commands and self.connected:
            self._flush_pending_output()
            self._flush_pending_stream_logs()
            next_command = self._pending_console_commands.pop(0)
            broadcast_queue = getattr(self, "_pending_console_command_broadcasts", [])
            next_broadcast = (
                broadcast_queue.pop(0)
                if broadcast_queue
                else False
            )
            source_queue = getattr(self, "_pending_console_command_sources", [])
            next_source = (
                source_queue.pop(0)
                if source_queue
                else "console"
            )
            self._submit_command(
                next_command,
                source=next_source,
                broadcast=next_broadcast,
            )
            return
        self._pending_console_commands.clear()
        if hasattr(self, "_pending_console_command_broadcasts"):
            self._pending_console_command_broadcasts.clear()
        if hasattr(self, "_pending_console_command_sources"):
            self._pending_console_command_sources.clear()
        if self.connected:
            pending_console_input = self._pending_console_input
            self._pending_console_input = ""
            if not self.console_edit._input_enabled:
                self.console_edit.set_input_enabled(True)
            else:
                self.console_edit.set_input_locked_quietly(False)
            if pending_console_input:
                self.console_edit.set_current_input(pending_console_input)
            if getattr(
                self,
                "_command_bar_disabled_for_command",
                getattr(self, "last_command_source", "input") != "console",
            ):
                self.command_input.setEnabled(True)
                self.command_type_combo.setEnabled(True)
                if hasattr(self, "send_all_toggle"):
                    self.send_all_toggle.setEnabled(True)
                self.update_shortcut_controls()
                self.update_send_button()
                self._command_bar_disabled_for_command = False
            if self.last_command_source in ("console", "auto"):
                self.console_edit.setFocus(Qt.OtherFocusReason)
            else:
                self.command_input.setFocus(Qt.OtherFocusReason)

    def on_console_clear_requested(self):
        self._console_suppress_until = time.monotonic() + 0.2
        self._hide_history_suggestions()
        self.console_edit.clear_console()
        self._pending_output_entries = []
        self._pending_stream_log_entries = []
        self._output_flush_timer.stop()
        self._stream_log_flush_timer.stop()

    def append_output(self, text, color=None):
        if not text:
            return
        self._collect_auto_open_download_path(text)
        if time.monotonic() < self._console_suppress_until:
            return
        self._pending_output_entries.append((str(text), color))
        if len(self._pending_output_entries) >= 20:
            self._flush_pending_output()
            return
        if not self._output_flush_timer.isActive():
            self._output_flush_timer.start()

    def append_stream_log_output(self, text):
        if not text:
            return
        if time.monotonic() < self._console_suppress_until:
            return
        self._pending_stream_log_entries.append(str(text))
        if len(self._pending_stream_log_entries) >= 10:
            self._flush_pending_stream_logs()
            return
        if not self._stream_log_flush_timer.isActive():
            self._stream_log_flush_timer.start()

    def _collect_auto_open_download_path(self, text):
        if not self._should_auto_open_downloads_for_current_command():
            return

        output_text = str(text or "").strip()
        if not output_text.startswith(self.DOWNLOAD_OUTPUT_PREFIX):
            return

        saved_path = output_text.split(":", 1)[1].strip()
        if not saved_path:
            return

        normalized_path = str(Path(saved_path).expanduser())
        if normalized_path not in self._pending_auto_open_download_paths:
            self._pending_auto_open_download_paths.append(normalized_path)

    def _should_auto_open_downloads_for_current_command(self):
        source = str(self.last_command_source or "").strip().lower()
        if source not in {"console", "input", "shortcut", "auto"}:
            return False
        return self._is_download_command(self._executing_backend_command)

    @staticmethod
    def _is_download_command(command: str) -> bool:
        parts = str(command or "").strip().split(None, 1)
        return bool(parts) and parts[0] == "GetSystemCfg"

    def _auto_open_pending_downloads(self):
        pending_paths = list(self._pending_auto_open_download_paths)
        self._pending_auto_open_download_paths = []
        for raw_path in pending_paths:
            path = Path(raw_path)
            if not path.is_file():
                self.append_output(f"自动打开文件失败: 文件不存在 {path}")
                continue
            if not self._is_text_download_file_path(path):
                continue
            if not self._open_downloaded_file_with_default_viewer(path):
                self.append_output(f"自动打开文件失败: {path}")

    def _is_text_download_file_path(self, path: Path) -> bool:
        suffix = path.suffix.lower()
        if suffix in self.AUTO_OPEN_TEXT_SUFFIXES:
            return True

        try:
            with path.open("rb") as handle:
                sample = handle.read(4096)
        except OSError:
            return False

        if not sample:
            return True
        if b"\x00" in sample:
            return False

        encodings = ("utf-8", "utf-8-sig", locale.getpreferredencoding(False), "gbk")
        for encoding in encodings:
            if not encoding:
                continue
            try:
                decoded = sample.decode(encoding)
            except UnicodeDecodeError:
                continue
            return self._looks_like_text_content(decoded)
        return False

    @staticmethod
    def _looks_like_text_content(content: str) -> bool:
        if not content:
            return True
        allowed_controls = {"\n", "\r", "\t", "\f", "\b"}
        suspicious = sum(1 for char in content if ord(char) < 32 and char not in allowed_controls)
        return suspicious <= max(1, len(content) // 50)

    @staticmethod
    def _open_downloaded_file_with_default_viewer(path: Path) -> bool:
        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))))

    def _flush_pending_output(self):
        if time.monotonic() < self._console_suppress_until:
            self._pending_output_entries = []
            self._output_flush_timer.stop()
            return
        if not self._pending_output_entries:
            self._output_flush_timer.stop()
            return
        should_follow = self.console_edit._is_scrolled_to_bottom() and not self.console_edit._browse_mode
        pending = self._pending_output_entries
        self._pending_output_entries = []
        self._output_flush_timer.stop()
        for text, color in pending:
            self.console_edit.append_message(text, color=color)
        if should_follow:
            self.console_edit.scroll_to_prompt()

    def _flush_pending_stream_logs(self):
        if time.monotonic() < self._console_suppress_until:
            self._pending_stream_log_entries = []
            self._stream_log_flush_timer.stop()
            return
        if not self._pending_stream_log_entries:
            self._stream_log_flush_timer.stop()
            return
        pending = self._pending_stream_log_entries
        self._pending_stream_log_entries = []
        self._stream_log_flush_timer.stop()
        self.console_edit.append_stream_log_batch("\n".join(pending))

    def _queue_stream_log_state_update(self, command: str):
        if not is_startlogp2p_command(command):
            self._pending_stream_log_state = None
            return
        log_level = parse_startlogp2p_level(command)
        if log_level is None:
            self._pending_stream_log_state = None
            return
        self._pending_stream_log_state = log_level != 0

    def _should_suppress_output(self, message):
        message = (message or "").strip()
        if not message:
            return False
        if message in self.SUPPRESSED_CONNECT_MESSAGES:
            return True
        if any(message.startswith(prefix) for prefix in self.SUPPRESSED_CONNECT_PREFIXES):
            return True
        if message.startswith("开始连接设备:"):
            return True
        if message.startswith("已获取设备密码"):
            return True
        if message.startswith("设备：") and message.endswith("不在线"):
            return True
        return False

    def current_command_prefix(self):
        return str(self.command_type_combo.currentData() or self.command_type_combo.currentText() or "").strip()

    def _build_backend_command(self, command):
        command = (command or "").strip()
        prefix = self.current_command_prefix()
        if not prefix or not command:
            return command
        if is_syscmd_family_command(command) or is_getsystemcfg_command(command) or is_startlogp2p_command(command):
            return command
        if command == prefix or command.startswith(f"{prefix} "):
            return command
        return f"{prefix} {command}"

    def _normalize_display_command(self, command):
        command = (command or "").strip()
        if not command:
            return ""

        for _, prefix in self.COMMAND_TYPES:
            prefix = prefix.strip()
            if not prefix:
                continue
            if command == prefix:
                return ""
            if command.startswith(f"{prefix} "):
                return command[len(prefix):].strip()
        return command

    def refresh_shortcut_buttons(self):
        coordinator = DebugPage._get_session_coordinator(self)
        if coordinator is not None and hasattr(coordinator, "_shared_shortcut_commands"):
            coordinator._shared_shortcut_commands = self.shortcut_commands
            for session in coordinator._sessions.values():
                session.shortcut_commands = self.shortcut_commands
        while self.shortcut_flow_layout.count() > 0:
            item = self.shortcut_flow_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

        for command in self.shortcut_commands:
            btn = DraggableShortcutButton(command)
            btn.setFixedHeight(self.SHORTCUT_CHIP_HEIGHT)
            btn.setFixedWidth(
                max(
                    self.SHORTCUT_MIN_BUTTON_WIDTH,
                    btn.fontMetrics().horizontalAdvance(command) + 24,
                )
            )
            btn.setToolTip(f"{command}\n左键发送，拖动可排序，右键可编辑或删除")
            btn.setContextMenuPolicy(Qt.CustomContextMenu)
            if coordinator is None:
                btn.clicked.connect(lambda checked=False, cmd=command: self.on_shortcut_clicked(cmd))
                btn.customContextMenuRequested.connect(
                    lambda pos, widget=btn, cmd=command: self.show_shortcut_context_menu(widget, pos, cmd)
                )
                btn.reorder_requested.connect(self.on_shortcut_reorder_requested)
            else:
                coordinator_ref = weakref.ref(coordinator)
                btn.clicked.connect(
                    lambda checked=False, cmd=command, owner_ref=coordinator_ref:
                        owner_ref() and owner_ref()._dispatch_shared_shortcut("on_shortcut_clicked", cmd)
                )
                btn.customContextMenuRequested.connect(
                    lambda pos, widget=btn, cmd=command, owner_ref=coordinator_ref:
                        owner_ref() and owner_ref()._dispatch_shared_shortcut(
                            "show_shortcut_context_menu", widget, pos, cmd
                        )
                )
                btn.reorder_requested.connect(
                    lambda dragged, target, owner_ref=coordinator_ref:
                        owner_ref() and owner_ref()._dispatch_shared_shortcut(
                            "on_shortcut_reorder_requested", dragged, target
                        )
                )
            btn.setStyleSheet(self._get_shortcut_button_stylesheet())
            self.shortcut_flow_layout.addWidget(btn)

        self.update_shortcut_controls()
        self._schedule_shortcut_area_geometry_refresh()

    def _schedule_shortcut_area_geometry_refresh(self):
        if (
            not hasattr(self, "shortcut_scroll")
            or getattr(self, "shortcut_collapsed", False)
            or getattr(self, "_shortcut_geometry_refresh_pending", False)
        ):
            return
        self._shortcut_geometry_refresh_pending = True
        QTimer.singleShot(0, self._run_shortcut_area_geometry_refresh)

    def _run_shortcut_area_geometry_refresh(self):
        self._shortcut_geometry_refresh_pending = False
        self.refresh_shortcut_area_geometry()

    def refresh_shortcut_area_geometry(self):
        if not hasattr(self, "shortcut_scroll") or self.shortcut_collapsed:
            return

        viewport = self.shortcut_scroll.viewport()
        viewport_width = max(1, viewport.width())
        viewport_height = max(1, viewport.height())
        self.shortcut_flow_layout.invalidate()
        content_height = max(1, self.shortcut_flow_layout.heightForWidth(viewport_width))

        self.shortcut_container.setMinimumSize(0, 0)
        self.shortcut_container.setMaximumSize(16777215, 16777215)
        self.shortcut_container.setFixedSize(viewport_width, content_height)
        self.shortcut_container.updateGeometry()
        self.shortcut_scroll.updateGeometry()
        scroll_bar = self.shortcut_scroll.verticalScrollBar()
        scroll_bar.setPageStep(viewport_height)
        scroll_bar.setRange(0, max(0, content_height - viewport_height))
        self._update_shortcut_hint_position()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedule_shortcut_area_geometry_refresh()

    def update_shortcut_controls(self):
        can_add = len(self.shortcut_commands) < self.MAX_SHORTCUTS and not self.connecting and not self.command_running
        self.add_shortcut_btn.setEnabled(can_add)
        self.toggle_shortcut_btn.setEnabled(not self.connecting and not self.command_running)

    def update_send_button(self):
        if self.command_running:
            self.send_btn.setEnabled(False)
            self.send_btn.setText("取消")
            self.send_btn.setToolTip("命令执行中")
            return

        self.send_btn.setEnabled(not self.connecting)
        self.send_btn.setText("发送")
        self.send_btn.setToolTip("发送命令")

    def update_connect_button(self):
        if self.canceling_connect:
            self.connect_btn.setEnabled(False)
            self.connect_btn.setText("取消")
            self.connect_btn.setIcon(QIcon(":/icons/common/connectting.png"))
            self.connect_btn.setToolTip("取消中...")
            return

        if self.connecting:
            self.connect_btn.setEnabled(True)
            self.connect_btn.setText("取消")
            self.connect_btn.setIcon(QIcon(":/icons/common/connectting.png"))
            self.connect_btn.setToolTip("取消")
            return

        self.connect_btn.setEnabled(True)
        self.connect_btn.setText("登出" if self.connected else "登录")
        self.connect_btn.setIcon(
            QIcon(":/icons/common/disconnect.png") if self.connected else QIcon(":/icons/common/connect.png")
        )
        self.connect_btn.setToolTip("注销" if self.connected else "登录")

    def set_connecting_state(self, connecting):
        self.connecting = connecting
        if not connecting:
            self.canceling_connect = False
        self.sn_input.setEnabled(not connecting and not self.connected)
        self.console_edit.set_input_enabled(self.connected and not connecting)
        self.console_edit.set_input_locked(connecting or self.command_running)
        self.command_input.setEnabled(not connecting and not self.command_running)
        self.command_type_combo.setEnabled(not connecting and not self.command_running)
        self.update_shortcut_controls()
        self.update_send_button()
        self.update_connect_button()

    def cleanup(self):
        if not self._session_tab_mode:
            self._shutdown_all_sessions()
            return
        try:
            if hasattr(self, "worker"):
                self.worker.shutdown()
        except Exception:
            pass

        if hasattr(self, "worker_thread"):
            self.worker_thread.quit()
            self.worker_thread.wait(3000)

    def fast_cleanup(self):
        self.cleanup()

    def refresh_theme(self):
        if not self._session_tab_mode:
            if hasattr(self, "download_path_label"):
                self.download_path_label.setStyleSheet(self._get_download_path_label_stylesheet())
            if hasattr(self, "choose_download_path_btn"):
                self.choose_download_path_btn.setStyleSheet(self._get_download_path_button_stylesheet())
            if hasattr(self, "session_tabs"):
                self.session_tabs.setStyleSheet(self._get_session_tabs_stylesheet())
                self.session_tabs.scroll_indicator.setStyleSheet(
                    SessionTabWidget._get_scroll_indicator_stylesheet()
                )
                self.session_tabs._refresh_tab_strip()
                for session in self._sessions.values():
                    self._set_session_tab_status(session._session_key, session._session_state)
                self.session_tabs.session_tab_bar.refresh_action_buttons()
            if hasattr(self, "add_session_button"):
                self.add_session_button.setStyleSheet(self._get_add_button_stylesheet())
            if hasattr(self, "session_toolbar"):
                self._apply_plain_toolbar_style(self.session_toolbar)
            for session in self._sessions.values():
                session.refresh_theme()
            return
        if hasattr(self, "connect_group"):
            self.connect_group.setStyleSheet(self._get_compact_group_box_stylesheet())
        if hasattr(self, "command_group"):
            self.command_group.setStyleSheet(self._get_compact_group_box_stylesheet())
        for attr in ("_connect_frame", "_command_input_frame"):
            if hasattr(self, attr):
                self._apply_plain_toolbar_style(getattr(self, attr))
        if hasattr(self, "_shortcut_frame"):
            self._shortcut_frame.setStyleSheet(StyleManager.get_QUERY_FRAME())

        if hasattr(self, "console_edit"):
            self.console_edit.setStyleSheet(self._get_console_stylesheet())
            self.console_edit.refresh_content_style()
        if hasattr(self, "command_type_combo"):
            self.command_type_combo.setStyleSheet(StyleManager.get_COMBOBOX())
        if hasattr(self, "add_shortcut_btn"):
            self.add_shortcut_btn.setStyleSheet(self._get_add_button_stylesheet())
        if hasattr(self, "download_path_label"):
            self.download_path_label.setStyleSheet(self._get_download_path_label_stylesheet())
        if hasattr(self, "shortcut_hint_label"):
            self.shortcut_hint_label.setStyleSheet(self._get_shortcut_hint_stylesheet())
        if hasattr(self, "shortcut_scroll"):
            self.shortcut_scroll.setStyleSheet(StyleManager.get_SCROLL_AREA())
        if hasattr(self, "history_popup") and self.history_popup is not None:
            self.history_popup.refresh_theme()
        self.refresh_shortcut_buttons()

    def _update_shortcut_hint_position(self):
        if not hasattr(self, "shortcut_hint_label") or not hasattr(self, "shortcut_scroll"):
            return
        label_size = self.shortcut_hint_label.sizeHint()
        self.shortcut_hint_label.setGeometry(2, 2, label_size.width(), label_size.height())

    @staticmethod
    def _get_shortcut_hint_stylesheet():
        return f"""
        QLabel#shortcutHintLabel {{
            color: {t('text_hint')};
            background: transparent;
            border: none;
            padding: 0px;
            margin: 0px;
        }}
        QLabel#shortcutHintLabel:hover {{
            border: none;
        }}
        """

    @staticmethod
    def _default_download_root() -> str:
        desktop = Path.home() / "Desktop"
        if desktop.exists():
            return str(desktop)
        return str(Path.home())

    def _normalize_download_root(self, path: str) -> str:
        path = (path or "").strip()
        if not path:
            return self._default_download_root()
        return str(Path(path).expanduser())

    @staticmethod
    def _get_console_stylesheet():
        return f"""
        QTextEdit {{
            background-color: {t('bg_light')};
            color: {t('text_primary')};
            border: 1px solid {t('border')};
            border-radius: 0px;
            font-family: Consolas, 'Courier New', monospace;
            font-size: 12px;
        }}
        QTextEdit:focus {{
            border: 1px solid {t('border_hover')};
            outline: none;
        }}
        QScrollBar:vertical {{
            background-color: {t('bg_dark')};
            width: 12px;
            border: none;
            margin: 0px;
        }}
        QScrollBar::handle:vertical {{
            background-color: {t('border')};
            border-radius: 6px;
            min-height: 20px;
        }}
        QScrollBar::handle:vertical:hover {{
            background-color: {t('border_hover')};
        }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
            height: 0px;
        }}
        """

    @staticmethod
    def _get_download_path_label_stylesheet():
        return f"""
        QLabel {{
            background-color: {t('bg_light')};
            color: {t('text_primary')};
            border: 1px solid {t('border')};
            border-radius: 3px;
            padding: 4px 6px;
        }}
        QLabel:hover {{
            border: 1px solid {t('border_hover')};
        }}
        """

    @staticmethod
    def _get_download_path_button_stylesheet():
        return f"""
        QPushButton {{
            color: {t('text_secondary')};
            background-color: {t('bg_mid')};
            border: 1px solid {t('border')};
            border-radius: 3px;
            padding: 0px;
        }}
        QPushButton:hover {{
            color: {t('text_primary')};
            background-color: {t('bg_hover')};
            border-color: {t('border_hover')};
        }}
        QPushButton:pressed {{
            background-color: {t('bg_pressed')};
        }}
        """

    @staticmethod
    def _get_shortcut_button_stylesheet():
        return f"""
        QPushButton {{
            background-color: {t('bg_light')};
            color: {t('text_primary')};
            border: 1px solid {t('border')};
            border-radius: 3px;
            padding: 2px 10px;
            text-align: left;
            font-size: 11px;
        }}
        QPushButton:hover {{
            background-color: {t('bg_hover')};
            border: 1px solid {t('border_hover')};
        }}
        """

    @staticmethod
    def _get_shortcut_context_menu_stylesheet():
        return f"""
        QMenu {{
            background-color: {t('bg_mid')};
            color: {t('text_primary')};
            border: 1px solid {t('border')};
            padding: 2px;
        }}
        QMenu::item {{
            padding: 6px 18px 6px 8px;
            margin: 1px 2px;
            border-radius: 2px;
        }}
        QMenu::item:selected {{
            background-color: {t('selection_bg')};
            color: {t('text_primary')};
        }}
        """
