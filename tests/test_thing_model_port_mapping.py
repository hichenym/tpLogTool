import json
import unittest
from unittest.mock import Mock, patch

from query_tool.utils import port_mapping_service as service
from query_tool.utils.device_query import DEVICE_COMMAND_PATH, DeviceQuery
from query_tool.widgets import port_mapping_dialog as ui


class PortMappingTests(unittest.TestCase):
    def setUp(self):
        self.sn = "PORTMAP-SN"
        self.ip = "192.0.2.10"
        self.query = DeviceQuery.__new__(DeviceQuery)
        self.query.host = "console.example.test"
        self.query.token = "test-token"
        self.query.get_device_detail = Mock(return_value={
            "code": 200, "data": {"devSN": self.sn, "feature": "37298", "isSiotPlatform": 1},
        })
        self.model_session = Mock()
        self.legacy_session = Mock()
        for method, session in (("get_session", self.model_session), ("get_console_session", self.legacy_session)):
            transport = patch.object(service.session_manager, method, return_value=session)
            transport.start()
            self.addCleanup(transport.stop)
            session.post.return_value.status_code = 200
            session.post.return_value.json.return_value = {"code": 200, "success": True, "data": "message-id"}

    def dispatch(self, ip=None, port="9000"):
        return service.dispatch_port_mapping(self.query, self.sn, "101", self.ip if ip is None else ip, port)

    def test_dialog_submits_correct_module_and_string_port_for_each_device_type(self):
        for feature, module, session in (
            ("37298", "network", self.model_session), ("4530", "default", self.legacy_session),
        ):
            with self.subTest(module=module):
                self.query.get_device_detail.return_value["data"]["feature"] = feature
                dialog = Mock(sn=self.sn, dev_id="101", device_query=self.query)
                with patch.object(ui.PortMappingThread, "start", ui.PortMappingThread.run):
                    ui.PortMappingDialog.send_port_mapping_command(dialog, self.ip, "9000")
                dialog.on_port_mapping_finished.assert_called_once_with(True, "端口穿透命令已发送", "message-id")
                args, kwargs = session.post.call_args
                self.assertEqual(args, (f"https://{self.query.host}{DEVICE_COMMAND_PATH}",))
                self.assertEqual(kwargs["headers"]["Seetong-Auth"], self.query.token)
                payload = kwargs["json"].copy()
                self.assertEqual(json.loads(payload.pop("params")), {"ip": self.ip, "port": "9000"})
                self.assertEqual(payload, {"sn": self.sn, "sourceType": "1", "moduleCode": module, "code": "portmapDebug"})
        self.model_session.post.assert_called_once()
        self.legacy_session.post.assert_called_once()

    def test_model_validates_address_and_decimal_string_port(self):
        invalid = [
            ("host.example.test", "9000"), ("2001:db8::1", "9000"), ("192.0.2.256", "9000"),
            ("192.0.2.10:9000", "9000"), (self.ip, 9000), (self.ip, ""), (self.ip, "0"),
            (self.ip, "65536"), (self.ip, "9000x"), (self.ip, "²"), (self.ip, "9" * 5000),
        ]
        for ip, port in invalid:
            with self.subTest(ip=ip, port=str(port)[:10]):
                self.assertEqual(self.dispatch(ip, port)[0], "failed")
        self.query.get_device_detail.assert_not_called()
        self.model_session.post.assert_not_called()
        self.legacy_session.post.assert_not_called()
        for port in ("1", "65535"):
            self.assertEqual(self.dispatch("192.000.002.010", port)[0], "success")
            params = json.loads(self.model_session.post.call_args.kwargs["json"]["params"])
            self.assertEqual(params, {"ip": self.ip, "port": port})

    def test_missing_capability_or_wrong_device_prevents_dispatch(self):
        for detail in ({"devSN": self.sn}, {"devSN": "OTHER", "feature": "37298"}):
            self.query.get_device_detail.return_value = {"code": 200, "data": detail}
            status, message, _ = self.dispatch()
            self.assertEqual(status, "failed")
            self.assertIn("无法判定设备物模型能力", message)
        self.model_session.post.assert_not_called()
        self.legacy_session.post.assert_not_called()

    def test_platform_acknowledgement_and_device_result_have_distinct_meanings(self):
        reply = self.model_session.post.return_value
        for data, status, message in (
            (12345, "success", "端口穿透命令已发送"),
            ({"result": 0}, "success", "设备已设置端口映射调试服务器"),
            ({"result": 2}, "failed", "设备设置调试服务器失败（result=2）"),
        ):
            with self.subTest(data=data):
                reply.json.return_value = {"code": 200, "success": True, "data": data}
                self.assertEqual(self.dispatch(), (status, message, data))
        reply.json.return_value = {"code": 20001, "success": False}
        self.assertEqual(self.dispatch()[0], "offline")
        self.model_session.post.side_effect = TimeoutError("timeout")
        self.assertEqual(self.dispatch(), ("failed", "timeout", None))
        self.legacy_session.post.assert_not_called()
