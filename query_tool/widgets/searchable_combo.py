from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QComboBox, QCompleter


class SearchableComboBox(QComboBox):
    """输入时弹出包含该片段的候选项，区分大小写。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        completer = self.completer()
        completer.setCompletionMode(QCompleter.PopupCompletion)
        completer.setCaseSensitivity(Qt.CaseSensitive)
        completer.setFilterMode(Qt.MatchContains)
