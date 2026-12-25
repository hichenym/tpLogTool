import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from query_tool.pages.debug_page import DebugPage


class _DummyLineEdit:
    def __init__(self, text=""):
        self._text = text

    def text(self):
        return self._text


class DebugPageMessageTests(unittest.TestCase):
    def _make_page_stub(self, sn=""):
        return SimpleNamespace(
            current_context={},
            sn_input=_DummyLineEdit(sn),
            SUPPRESSED_CONNECT_MESSAGES=DebugPage.SUPPRESSED_CONNECT_MESSAGES,
            SUPPRESSED_CONNECT_PREFIXES=DebugPage.SUPPRESSED_CONNECT_PREFIXES,
        )

    def test_offline_failure_message_is_normalized_to_device_offline(self):
        sn = "0BBB5E6EEC0339BA"
        page = self._make_page_stub(sn=sn)

        message = DebugPage._format_connect_result_message(
            page,
            "连接失败",
            detail=f"设备：{sn}不在线",
        )

        self.assertEqual(f"连接失败 {sn}: 设备离线", message)

    def test_device_not_found_failure_shows_sn_once(self):
        sn = "0D1FBOD8AF5B40EE"
        page = self._make_page_stub(sn=sn)

        message = DebugPage._format_connect_result_message(page, "连接失败", detail=f"未找到设备：{sn}")

        self.assertEqual(f"连接失败 {sn}: 未找到设备", message)

    def test_legacy_p2p_noise_messages_are_suppressed(self):
        page = self._make_page_stub()

        self.assertTrue(
            DebugPage._should_suppress_output(
                page,
                "检测到非SIOT设备，正在使用P2P协议连接...",
            )
        )
        self.assertTrue(
            DebugPage._should_suppress_output(
                page,
                "P2P服务器登录成功，正在建立设备通道...",
            )
        )

    def test_query_and_p2p_login_success_messages_remain_visible(self):
        page = self._make_page_stub()

        self.assertFalse(DebugPage._should_suppress_output(page, "查询到非SIOT设备"))
        self.assertFalse(DebugPage._should_suppress_output(page, "P2P服务器登录成功"))

    def test_connection_output_shows_stages_without_password_messages(self):
        page = self._make_page_stub()
        messages = [
            "正在查询设备密码...",
            "查询到SIOT设备",
            "已获取设备密码，正在连接设备...",
            "检查设备状态...",
            "唤醒休眠设备...",
            "正在连接设备...",
        ]
        visible = [message for message in messages if not DebugPage._should_suppress_output(page, message)]
        self.assertEqual(
            ["查询到SIOT设备", "检查设备状态...", "唤醒休眠设备...", "正在连接设备..."],
            visible,
        )

    def test_connected_message_does_not_include_protocol_detail(self):
        page = SimpleNamespace(
            sn_input=MagicMock(),
            console_edit=MagicMock(),
            command_input=MagicMock(),
            command_type_combo=MagicMock(),
            update_connect_button=MagicMock(),
            update_shortcut_controls=MagicMock(),
            update_send_button=MagicMock(),
            append_output=MagicMock(),
            _flush_pending_output=MagicMock(),
            show_success=MagicMock(),
            session_state_changed=SimpleNamespace(emit=MagicMock()),
        )
        page.sn_input.text.return_value = "0C2811E3A2983A9C"
        DebugPage.on_connected(
            page,
            {"sn": "0C2811E3A2983A9C", "model": "TD53E32", "connected_protocol": "tpsrtc"},
        )

        page.append_output.assert_called_once_with("连接成功 0C2811E3A2983A9C")

    def test_disconnect_shows_only_sn_when_model_is_known(self):
        page = MagicMock()
        page.current_context = {"sn": "SN001", "model": "TD53E32"}

        DebugPage.on_disconnected(page, "连接断开")

        page.append_output.assert_called_once_with("连接断开 SN001")
        page.show_info.assert_called_once_with("连接断开 SN001")

    def test_unexpected_disconnect_shows_exact_message_and_returns_to_login(self):
        page = MagicMock()
        page.connected = True
        page.command_running = True
        page.current_context = {"sn": "SN001", "model": "model"}
        page.pending_target_sn = ""
        page._schedule_pending_connect.side_effect = lambda: DebugPage._schedule_pending_connect(page)

        DebugPage.on_disconnected(page, "连接已断开，请重新登录")

        self.assertFalse(page.connected)
        self.assertFalse(page.command_running)
        self.assertEqual({}, page.current_context)
        page.sn_input.setEnabled.assert_called_once_with(True)
        page.console_edit.set_input_enabled.assert_called_once_with(False)
        page.update_connect_button.assert_called_once_with()
        page._start_pending_connect.assert_not_called()
        page.append_output.assert_called_once_with("连接已断开，请重新登录")
        page.show_info.assert_called_once_with("连接已断开，请重新登录")


if __name__ == "__main__":
    unittest.main()
