import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEvent, Qt
from PyQt5.QtGui import QKeyEvent
from PyQt5.QtWidgets import QApplication

from query_tool.pages.debug_page import DebugConsoleEdit, DebugPage


class DebugConsoleScrollTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.console = DebugConsoleEdit()
        self.console.resize(600, 180)
        self.console.show()
        self.app.processEvents()

    def tearDown(self):
        self.console.close()
        self.app.processEvents()

    def _visible_anchor_text(self):
        scroll_state = self.console._capture_scroll_state()
        block = self.console.document().findBlockByNumber(scroll_state["block_number"])
        return block.text()

    def test_stream_log_limit_is_fifty_thousand_lines(self):
        self.assertEqual(50000, self.console.MAX_STREAM_LOG_LINES)

    def test_stream_append_preserves_viewed_line_when_scrolled_up(self):
        self.console.append_stream_log_batch("\n".join(f"LOG-{index:03}" for index in range(60)))
        self.app.processEvents()
        self.console.verticalScrollBar().setValue(180)
        self.app.processEvents()
        viewed_line = self._visible_anchor_text()

        self.console.append_stream_log_batch("\n".join(f"NEW-{index}" for index in range(5)))
        self.app.processEvents()

        self.assertEqual(viewed_line, self._visible_anchor_text())

    def test_stream_trim_keeps_anchor_when_anchored_line_is_retained(self):
        self.console.MAX_STREAM_LOG_BLOCKS = 40
        self.console.append_stream_log_batch("\n".join(f"LOG-{index:03}" for index in range(30)))
        self.app.processEvents()
        self.console.verticalScrollBar().setValue(150)
        self.app.processEvents()
        viewed_line = self._visible_anchor_text()

        self.console.append_stream_log_batch("\n".join(f"NEW-{index}" for index in range(10)))
        self.app.processEvents()

        self.assertEqual(viewed_line, self._visible_anchor_text())

    def test_stream_append_continues_following_when_at_bottom(self):
        self.console.append_stream_log_batch("\n".join(f"LOG-{index:03}" for index in range(60)))
        self.app.processEvents()
        self.console.verticalScrollBar().setValue(self.console.verticalScrollBar().maximum())

        self.console.append_stream_log_batch("LATEST")
        self.app.processEvents()

        self.assertEqual(self.console.verticalScrollBar().maximum(), self.console.verticalScrollBar().value())

    def test_regular_output_refresh_preserves_viewed_line(self):
        self.console.append_message("\n".join(f"LOG-{index:03}" for index in range(60)))
        self.app.processEvents()
        self.console.verticalScrollBar().setValue(180)
        self.app.processEvents()
        viewed_line = self._visible_anchor_text()

        self.console.append_message("NEW-OUTPUT")
        self.app.processEvents()

        self.assertEqual(viewed_line, self._visible_anchor_text())

    def test_enter_while_scrolled_up_returns_to_live_bottom_without_submitting(self):
        self.console.set_input_enabled(True)
        self.console.append_stream_log_batch("\n".join(f"LOG-{index:03}" for index in range(60)))
        self.app.processEvents()
        self.console.verticalScrollBar().setValue(100)
        self.app.processEvents()
        submitted = []
        self.console.command_submitted.connect(submitted.append)

        event = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        self.app.sendEvent(self.console, event)
        self.app.processEvents()

        self.assertEqual(self.console.verticalScrollBar().maximum(), self.console.verticalScrollBar().value())
        self.assertEqual([], submitted)

    def test_enter_while_input_is_locked_returns_to_live_bottom(self):
        self.console.set_input_enabled(True)
        self.console.set_input_locked_quietly(True)
        self.console.append_stream_log_batch("\n".join(f"LOG-{index:03}" for index in range(60)))
        self.app.processEvents()
        self.console.verticalScrollBar().setValue(100)

        event = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        self.app.sendEvent(self.console, event)
        self.app.processEvents()

        self.assertEqual(self.console.verticalScrollBar().maximum(), self.console.verticalScrollBar().value())

    def test_empty_enter_at_bottom_does_not_rebuild_or_clear_stream_logs(self):
        self.console.set_input_enabled(True)
        self.console.append_stream_log_batch("LIVE-LOG-ENTRY")
        self.app.processEvents()
        contents_before = self.console.toPlainText()
        submitted = []
        self.console.command_submitted.connect(submitted.append)

        event = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        self.app.sendEvent(self.console, event)
        self.app.processEvents()

        self.assertEqual(contents_before, self.console.toPlainText())
        self.assertEqual([], submitted)

    def test_empty_console_submission_does_not_rebuild_stream_document(self):
        page = SimpleNamespace(
            connected=True,
            _normalize_display_command=lambda command: "",
            console_edit=MagicMock(),
        )

        DebugPage._submit_command(page, "", source="console")

        page.console_edit.scroll_to_prompt.assert_called_once_with()
        page.console_edit.append_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
