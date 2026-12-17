import json
import unittest
from unittest.mock import Mock, patch

from query_tool.utils import thing_model_api
from query_tool.utils.device_query import DEVICE_COMMAND_PATH, DeviceQuery
from query_tool.widgets import reboot_dialog
from query_tool.widgets.batch_reboot_dialog import BatchRebootWorker


class ThingModelRebootTests(unittest.TestCase):
    def setUp(self):
        self.query = DeviceQuery.__new__(DeviceQuery)
        self.query.host = "console.example.test"
        self.query.token = "test-token"
        self.query.get_device_info = Mock()
        self.query.get_device_detail = Mock(side_effect=lambda dev_id: {"code": 200, "data": {
            "devSN": f"SN-{dev_id}", "feature": {"101": "37298", "102": "4530", "103": ""}[dev_id],
            "isSiotPlatform": 1,
        }})
        self.query.session = Mock()
        self.model_session = Mock()
        sessions = patch.object(thing_model_api.session_manager, "get_session", return_value=self.model_session)
        self.model_transport = sessions.start()
        self.addCleanup(sessions.stop)
        for session in (self.model_session, self.query.session):
            session.post.return_value.status_code = 200
            session.post.return_value.json.return_value = {"code": 200, "success": True, "data": "msg-id"}

    def assert_reboot_request(self, session, sn, module, when):
        args, kwargs = session.post.call_args
        self.assertEqual(args, (f"https://{self.query.host}{DEVICE_COMMAND_PATH}",))
        self.assertEqual(kwargs["headers"]["Seetong-Auth"], self.query.token)
        payload = kwargs["json"].copy()
        self.assertEqual(json.loads(payload.pop("params")), {"reboot_time": when})
        self.assertEqual(payload, {
            "sn": sn, "sourceType": "1", "moduleCode": module, "code": "reboot",
        })

    def test_right_click_immediate_and_delayed_reboot(self):
        for immediate, when in ((True, "now"), (False, "after_five_minute")):
            with self.subTest(when=when):
                dialog = Mock(sn="SN-101", dev_id="101", device_query=self.query)
                dialog.radio_now.isChecked.return_value = immediate
                with patch.object(reboot_dialog.RebootThread, "start", reboot_dialog.RebootThread.run):
                    reboot_dialog.RebootDialog.send_reboot_command(dialog)
                dialog.on_reboot_finished.assert_called_once_with(True, "重启命令已发送")
                self.assert_reboot_request(self.model_session, "SN-101", "system", when)
        self.assertEqual(self.model_session.post.call_count, 2)
        self.query.session.post.assert_not_called()

    def test_mixed_batch_routes_per_device_and_reports_unknown_separately(self):
        for when in ("now", "after_five_minute"):
            with self.subTest(when=when):
                devices = [(f"SN-{dev_id}", dev_id) for dev_id in ("101", "102", "103")]
                worker = BatchRebootWorker(devices, when, self.query, max_workers=3)
                results = {}
                worker.single_result.connect(lambda sn, status, msg: results.update({sn: status}))
                worker.run()
                self.assertEqual(results, {"SN-101": "success", "SN-102": "success", "SN-103": "failed"})
                self.assert_reboot_request(self.model_session, "SN-101", "system", when)
                self.assert_reboot_request(self.query.session, "SN-102", "default", when)
        self.assertEqual(self.model_session.post.call_count, 2)
        self.assertEqual(self.query.session.post.call_count, 2)
        self.query.get_device_info.assert_not_called()

    def test_id_only_api_keeps_boolean_and_detailed_results(self):
        self.query.get_device_info.return_value = {"data": {"records": [{"devSN": "SN-102"}]}}
        self.assertIs(self.query.send_reboot_command("102", "now"), True)
        self.query.session.post.return_value.json.return_value = {"code": 20001, "success": False}
        self.assertEqual(self.query.send_reboot_command("102", "now", True), ("offline", "设备不在线，操作失败"))
        self.assertIs(self.query.send_reboot_command("102", "now"), False)

    def test_model_failure_does_not_send_a_second_reboot(self):
        self.model_session.post.side_effect = TimeoutError("timeout")
        status, message = self.query.send_reboot_command("101", "now", True, sn="SN-101")
        self.assertEqual((status, message), ("failed", "timeout"))
        self.model_transport.assert_called_once_with((self.query.host, "thing_model_command"), max_retries=0)
        self.model_session.post.assert_called_once()
        self.query.session.post.assert_not_called()

    def test_bad_timing_mismatched_sn_and_failed_detail_skip_dispatch(self):
        self.assertFalse(self.query.send_reboot_command("101", "later", sn="SN-101"))
        self.assertFalse(self.query.send_reboot_command("101", "now", sn="SN-102"))
        self.query.get_device_detail.side_effect = TimeoutError("timeout")
        self.assertFalse(self.query.send_reboot_command("101", "now", sn="SN-101"))
        self.model_session.post.assert_not_called()
        self.query.session.post.assert_not_called()
