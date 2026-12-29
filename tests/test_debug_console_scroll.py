import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEvent, QMimeData, QPoint, Qt
from PyQt5.QtGui import QKeyEvent
from PyQt5.QtTest import QTest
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

    def test_stream_append_preserves_selected_log_text(self):
        self.console.set_input_enabled(True)
        self.console.append_stream_log_batch("\n".join(f"LOG-{index:03}" for index in range(60)))
        self.app.processEvents()
        content = self.console.toPlainText()
        selection_start = content.index("LOG-020")
        cursor = self.console.textCursor()
        cursor.setPosition(selection_start)
        cursor.setPosition(selection_start + len("LOG-020"), cursor.KeepAnchor)
        self.console.setTextCursor(cursor)

        self.console.append_stream_log_batch("NEW-LOG-ENTRY")
        self.app.processEvents()

        self.assertEqual("LOG-020", self.console.textCursor().selectedText())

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

    def test_empty_enter_at_bottom_outputs_blank_line_without_submitting(self):
        self.console.set_input_enabled(True)
        self.console.append_stream_log_batch("LIVE-LOG-ENTRY")
        self.app.processEvents()
        blocks_before = self.console.document().blockCount()
        submitted = []
        self.console.command_submitted.connect(submitted.append)

        event = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        self.app.sendEvent(self.console, event)
        self.app.processEvents()

        self.assertEqual(blocks_before + 1, self.console.document().blockCount())
        self.assertIn("LIVE-LOG-ENTRY", self.console.toPlainText())
        self.assertEqual("", self.console.current_input())
        self.assertEqual([], submitted)

    def test_selecting_log_text_copies_and_emits_success(self):
        self.console.append_stream_log_batch("LOG-COPY-ME")
        content = self.console.toPlainText()
        start = content.index("LOG-COPY-ME")
        cursor = self.console.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(start + len("LOG-COPY-ME"), cursor.KeepAnchor)
        copied = []
        self.console.copy_succeeded.connect(lambda: copied.append(True))
        QApplication.clipboard().clear()

        self.console.setTextCursor(cursor)
        QTest.qWait(300)

        self.assertEqual("LOG-COPY-ME", QApplication.clipboard().text())
        self.assertEqual([True], copied)

    def test_right_click_pastes_clipboard_text_to_bottom_input(self):
        self.console.set_input_enabled(True)
        self.console.append_stream_log_batch("\n".join(f"LOG-{index:03}" for index in range(60)))
        self.app.processEvents()
        self.console.verticalScrollBar().setValue(0)
        QApplication.clipboard().setText("pwd")

        QTest.mouseClick(self.console.viewport(), Qt.RightButton, pos=QPoint(20, 20))
        self.app.processEvents()

        self.assertEqual("pwd", self.console.current_input())
        self.assertEqual(self.console.verticalScrollBar().maximum(), self.console.verticalScrollBar().value())

    def test_multiline_paste_submits_newline_terminated_commands_and_keeps_final_text(self):
        self.console.set_input_enabled(True)
        pasted_batches = []
        self.console.console_commands_pasted.connect(
            lambda commands, trailing: pasted_batches.append((commands, trailing))
        )
        QApplication.clipboard().setText("ls\npwd")

        QTest.mouseClick(self.console.viewport(), Qt.RightButton, pos=QPoint(20, 20))
        self.app.processEvents()

        self.assertEqual([(["ls"], "pwd")], pasted_batches)
        self.assertEqual("", self.console.current_input())

    def test_multiline_paste_with_trailing_newline_submits_every_command(self):
        self.console.set_input_enabled(True)
        pasted_batches = []
        self.console.console_commands_pasted.connect(
            lambda commands, trailing: pasted_batches.append((commands, trailing))
        )
        QApplication.clipboard().setText("ls\npwd\n")

        QTest.mouseClick(self.console.viewport(), Qt.RightButton, pos=QPoint(20, 20))
        self.app.processEvents()

        self.assertEqual([(["ls", "pwd"], "")], pasted_batches)

    def test_multiline_paste_dispatches_completed_lines_and_retains_unterminated_tail(self):
        self.console.set_input_enabled(True)
        page = SimpleNamespace(
            _pending_console_commands=[],
            _pending_console_input="",
            _submit_command=MagicMock(),
        )
        self.console.console_commands_pasted.connect(
            lambda commands, trailing: DebugPage.on_console_commands_pasted(page, commands, trailing)
        )
        mime_data = QMimeData()
        mime_data.setText("ls\npwd\nwhoami")

        self.console.insertFromMimeData(mime_data)

        page._submit_command.assert_called_once_with("ls", source="console")
        self.assertEqual(["pwd"], page._pending_console_commands)
        self.assertEqual("whoami", page._pending_console_input)

    def test_empty_console_submission_does_not_rebuild_stream_document(self):
        page = SimpleNamespace(
            connected=True,
            _pending_console_commands=[],
            _split_console_command_batch=DebugPage._split_console_command_batch,
            _normalize_display_command=lambda command: "",
            console_edit=MagicMock(),
        )

        DebugPage._submit_command(page, "", source="console")

        page.console_edit.scroll_to_prompt.assert_called_once_with()
        page.console_edit.append_command.assert_not_called()

    def test_console_batch_splits_pasted_commands_by_line(self):
        self.assertEqual(
            ["ls", "pwd", "whoami"],
            DebugPage._split_console_command_batch("\r\nls\r\npwd\n\nwhoami\n"),
        )

    def test_console_batch_submits_first_command_and_queues_the_rest(self):
        page = SimpleNamespace(
            connected=True,
            _pending_console_commands=[],
            _split_console_command_batch=DebugPage._split_console_command_batch,
            _normalize_display_command=lambda command: command.strip(),
            _build_backend_command=lambda command: f"syscmd {command}",
            _hide_history_suggestions=MagicMock(),
            _queue_stream_log_state_update=MagicMock(),
            _executing_command="",
            _executing_backend_command="",
            _pending_auto_open_download_paths=[],
            last_command_source="input",
            _last_command_failed=False,
            command_running=False,
            default_timeout_ms=1000,
            command_input=SimpleNamespace(clear=MagicMock()),
            console_edit=SimpleNamespace(
                set_input_locked_quietly=MagicMock(),
                commit_console_submission_live=MagicMock(),
            ),
            request_command=SimpleNamespace(emit=MagicMock()),
            download_root="",
        )

        with patch("query_tool.pages.debug_page.QTimer.singleShot", side_effect=lambda _delay, callback: callback()):
            DebugPage._submit_command(page, "ls\npwd\nwhoami", source="console")

        page.console_edit.commit_console_submission_live.assert_called_once_with("ls")
        self.assertEqual(["pwd", "whoami"], page._pending_console_commands)
        page.request_command.emit.assert_called_once_with("syscmd ls", 1000, "")

    def test_command_finished_flushes_result_before_dispatching_next_console_command(self):
        sequence = []
        page = SimpleNamespace(
            command_running=True,
            _last_command_failed=False,
            _executing_command="ls",
            _executing_backend_command="syscmd ls",
            _pending_stream_log_state=None,
            _stream_log_active=False,
            _record_successful_command=lambda command: sequence.append(("record", command)),
            _auto_open_pending_downloads=lambda: None,
            connected=True,
            _pending_console_commands=["pwd"],
            _flush_pending_output=lambda: sequence.append(("flush", "output")),
            _flush_pending_stream_logs=lambda: sequence.append(("flush", "stream")),
            _submit_command=lambda command, source, **_kwargs: sequence.append(("submit", command, source)),
        )

        DebugPage.on_command_finished(page)

        self.assertEqual(
            [("record", "ls"), ("flush", "output"), ("flush", "stream"), ("submit", "pwd", "console")],
            sequence,
        )

    def test_command_finished_restores_unterminated_paste_tail_for_manual_enter(self):
        console_events = []
        console = SimpleNamespace(
            _input_enabled=True,
            set_input_locked_quietly=lambda locked: console_events.append(("locked", locked)),
            set_current_input=lambda text: console_events.append(("input", text)),
            setFocus=lambda *_args: None,
        )
        page = SimpleNamespace(
            command_running=True,
            _last_command_failed=False,
            _executing_command="pwd",
            _executing_backend_command="syscmd pwd",
            _pending_stream_log_state=None,
            _stream_log_active=False,
            _record_successful_command=lambda _command: None,
            _auto_open_pending_downloads=lambda: None,
            connected=True,
            _pending_console_commands=[],
            _pending_console_input="whoami",
            console_edit=console,
            last_command_source="console",
        )

        DebugPage.on_command_finished(page)

        self.assertEqual([("locked", False), ("input", "whoami")], console_events)
        self.assertEqual("", page._pending_console_input)


if __name__ == "__main__":
    unittest.main()
