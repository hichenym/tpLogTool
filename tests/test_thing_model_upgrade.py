import json
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

from query_tool.pages import firmware_page
from query_tool.utils import device_query as device_query_module
from query_tool.utils import firmware_api, thing_model_api, upgrade_service
from query_tool.utils.device_query import (
    DEVICE_COMMAND_PATH,
    DeviceQuery,
    PROTOCOL_MODULE_MISSING_MESSAGE,
    command_dispatch_receipt,
)
from query_tool.widgets import batch_upgrade_dialog, upgrade_dialog


HOST = "console-test.example.test"
FILE_URL = "http://firmware.example.test/firmware.bin"
MD5 = "0123456789abcdef0123456789abcdef"


class UpgradeRoutingTests(unittest.TestCase):
    def make_device_query(self):
        query = Mock(spec=DeviceQuery, token="test-token", host=HOST, init_error=None)
        query.get_device_detail.side_effect = lambda dev_id: {
            "code": 200,
            "data": {
                "devSN": {"101": "MODEL-SN", "102": "LEGACY-SN"}.get(dev_id, "UNKNOWN-SN"),
                "feature": {"101": "37298", "102": "4530"}.get(dev_id, ""),
                "isSiotPlatform": 1,
            },
        }
        query.get_device_header.side_effect = lambda sn: {
            "code": 200,
            "data": {"devSN": sn, "productName": {
                "MODEL-SN": "TD53E32", "LEGACY-SN": "TD53E50",
            }.get(sn, "")},
        }
        return query

    def test_feature_mask_ignores_other_capabilities(self):
        for field in ("37298", 0x191B2):
            self.assertIs(thing_model_api.supports_thing_model(field), True)
        for field in ("4530", 0x111B2, "0"):
            self.assertIs(thing_model_api.supports_thing_model(field), False)
        for field in (None, "", "invalid", -1, True, 32768.5):
            self.assertIsNone(thing_model_api.supports_thing_model(field))

    def test_cached_device_model_uses_the_latest_registry_list_without_refetching(self):
        query = Mock(spec=DeviceQuery, token="test-token", host=HOST)
        query.get_cached_device_model.return_value = "TD53E32"
        with patch.object(
            thing_model_api,
            "load_supported_thing_model_models",
            side_effect=[["TD53E32"], ["TD53E50"]],
        ):
            self.assertEqual(
                ("101", True),
                thing_model_api.resolve_configured_thing_model_support(
                    "MODEL-SN", "101", query, HOST,
                ),
            )
            self.assertEqual(
                ("101", False),
                thing_model_api.resolve_configured_thing_model_support(
                    "MODEL-SN", "101", query, HOST,
                ),
            )

        query.get_device_detail.assert_not_called()
        query.get_device_header.assert_not_called()

    def test_missing_protocol_module_has_a_specific_error_instead_of_offline(self):
        module_error = Mock(status_code=200)
        module_error.json.return_value = {
            "code": 20001,
            "success": False,
            "msg": "该产品无此模块",
        }
        self.assertEqual(
            ("failed", PROTOCOL_MODULE_MISSING_MESSAGE, None),
            command_dispatch_receipt(module_error, "升级命令已发送"),
        )

        offline = Mock(status_code=200)
        offline.json.return_value = {"code": 20001, "success": False, "msg": "设备不在线"}
        self.assertEqual(
            ("offline", "设备不在线，操作失败", None),
            command_dispatch_receipt(offline, "升级命令已发送"),
        )

    def test_missing_module_registers_the_cached_exact_model(self):
        module_error = Mock(status_code=200)
        module_error.json.return_value = {
            "code": 20001,
            "success": False,
            "msg": "该产品无此模块",
        }
        query = Mock(spec=DeviceQuery)
        query.get_cached_device_model.return_value = "TD53E32"

        with patch.object(device_query_module, "register_supported_thing_model", return_value=True) as register:
            receipt = command_dispatch_receipt(
                module_error,
                "升级命令已发送",
                sn="DEVICE-SN",
                device_query=query,
            )

        self.assertEqual(("failed", PROTOCOL_MODULE_MISSING_MESSAGE, None), receipt)
        query.get_cached_device_model.assert_called_once_with("DEVICE-SN")
        register.assert_called_once_with("TD53E32")

    def test_legacy_upgrade_falls_back_to_thing_model_on_missing_module(self):
        query = self.make_device_query()
        with (
            patch.object(
                upgrade_service, "resolve_configured_thing_model_support",
                return_value=("101", False),
            ),
            patch.object(
                upgrade_service, "prepare_and_send_upgrade",
                return_value=("failed", PROTOCOL_MODULE_MISSING_MESSAGE),
            ) as legacy,
            patch.object(upgrade_service, "send_thing_model_upgrade", return_value=("success", "")) as model,
        ):
            result = upgrade_service.dispatch_firmware_upgrade(
                "MODEL-SN", "101", "FW-123", FILE_URL, device_query=query, firmware_md5=MD5,
            )

        self.assertEqual(("success", ""), result)
        legacy.assert_called_once()
        model.assert_called_once_with(
            "MODEL-SN", "FW-123", FILE_URL, MD5,
            token=query.token, host=HOST, timeout=10, device_query=query,
        )

    def test_legacy_upgrade_does_not_fall_back_for_offline_response(self):
        query = self.make_device_query()
        with (
            patch.object(
                upgrade_service, "resolve_configured_thing_model_support",
                return_value=("101", False),
            ),
            patch.object(
                upgrade_service, "prepare_and_send_upgrade",
                return_value=("offline", "设备不在线，操作失败"),
            ) as legacy,
            patch.object(upgrade_service, "send_thing_model_upgrade") as model,
        ):
            result = upgrade_service.dispatch_firmware_upgrade(
                "MODEL-SN", "101", "FW-123", FILE_URL, device_query=query,
            )

        self.assertEqual(("offline", "设备不在线，操作失败"), result)
        legacy.assert_called_once()
        model.assert_not_called()

    def test_mixed_batch_sends_each_protocol_and_resolves_firmware_md5_once(self):
        query = self.make_device_query()
        model_session, legacy_session = Mock(), Mock()
        for session in (model_session, legacy_session):
            session.post.return_value = Mock(status_code=200)
            session.post.return_value.json.return_value = {"code": 200, "success": True}
        worker = batch_upgrade_dialog.BatchUpgradeWorker(
            [("MODEL-SN", "101"), ("LEGACY-SN", "102")], "FW-123", FILE_URL,
            device_query=query, firmware_id="firmware-123", max_workers=2,
        )
        results = []
        worker.single_result.connect(lambda *args: results.append(args))
        with (
            patch.object(firmware_api, "get_firmware_detail", return_value={"file_md5": MD5}) as details,
            patch.object(thing_model_api, "load_supported_thing_model_models", return_value=["TD53E32"]),
            patch.object(upgrade_service, "ensure_device_online_for_upgrade", return_value=(True, "online", "")),
            patch.object(thing_model_api.session_manager, "get_session", return_value=model_session) as model_transport,
            patch.object(upgrade_service.SessionManager, "get_console_session", return_value=legacy_session),
        ):
            worker.run()

        details.assert_called_once_with("firmware-123")
        query.get_device_detail.assert_has_calls([call("101"), call("102")], any_order=True)
        query.get_device_header.assert_has_calls([call("MODEL-SN"), call("LEGACY-SN")], any_order=True)
        model_transport.assert_called_once_with((HOST, "thing_model_command"), max_retries=0)
        for session, module, sn, extra_params in (
            (model_session, "system", "MODEL-SN", {"md5": MD5}),
            (legacy_session, "default", "LEGACY-SN", {}),
        ):
            session.post.assert_called_once()
            args, kwargs = session.post.call_args
            self.assertEqual(args, (f"https://{HOST}{DEVICE_COMMAND_PATH}",))
            payload = kwargs["json"]
            self.assertEqual(
                {k: v for k, v in payload.items() if k != "params"},
                {"sn": sn, "moduleCode": module, "sourceType": "1", "code": "upgrade"},
            )
            self.assertEqual(json.loads(payload["params"]), {
                "device_identify": "FW-123", "file_url": FILE_URL, **extra_params,
            })
            self.assertEqual(kwargs["headers"]["Seetong-Auth"], "test-token")
        self.assertCountEqual([item[:2] for item in results], [
            ("MODEL-SN", "success"), ("LEGACY-SN", "success"),
        ])

    def test_missing_model_does_not_reach_either_sender(self):
        query = self.make_device_query()
        query.get_device_detail.side_effect = None
        query.get_device_detail.return_value = {"data": {"feature": ""}}
        query.get_device_header.return_value = {"code": 200, "data": {}}
        with (
            patch.object(thing_model_api, "load_supported_thing_model_models", return_value=["TD53E32"]),
            patch.object(upgrade_service, "prepare_and_send_upgrade") as legacy,
            patch.object(upgrade_service, "send_thing_model_upgrade") as model,
        ):
            status, message = upgrade_service.dispatch_firmware_upgrade(
                "UNKNOWN-SN", "101", "FW-123", FILE_URL, device_query=query,
            )
        self.assertEqual(status, "failed")
        self.assertIn("型号", message)
        legacy.assert_not_called()
        model.assert_not_called()

    def test_firmware_page_sn_lookup_uses_details_even_when_list_feature_is_empty(self):
        query = self.make_device_query()
        query.get_device_info.return_value = {"data": {"records": [
            {"devId": 999, "devSN": "UNRELATED-SN"},
            {"devId": 101, "devSN": "MODEL-SN", "feature": ""},
        ]}}
        worker = batch_upgrade_dialog.BatchUpgradeWorker(
            [("MODEL-SN", "")], "FW-123", FILE_URL, device_query=query, firmware_md5=MD5,
        )
        with (
            patch.object(thing_model_api, "load_supported_thing_model_models", return_value=["TD53E32"]),
            patch.object(upgrade_service, "ensure_device_online_for_upgrade", return_value=(True, "online", "")) as ready,
            patch.object(upgrade_service, "send_thing_model_upgrade", return_value=("success", "")) as model,
        ):
            self.assertEqual(worker.upgrade_single_device("MODEL-SN", "")[1], "success")
        query.get_device_info.assert_called_once_with(dev_sn="MODEL-SN")
        query.get_device_detail.assert_called_once_with("101")
        ready.assert_called_once_with(
            "101", "MODEL-SN", query, HOST, max_wake_times=3, operation_id=ANY,
        )
        model.assert_called_once_with(
            "MODEL-SN", "FW-123", FILE_URL, MD5,
            token="test-token", host=HOST, timeout=10, device_query=query,
        )

    def test_optional_md5_is_omitted_if_firmware_platform_has_no_checksum(self):
        response = Mock(status_code=200)
        response.json.return_value = {"code": 200, "success": True}
        with patch.object(upgrade_service, "invoke_function", return_value=response) as invoke:
            self.assertEqual(upgrade_service.send_thing_model_upgrade(
                "MODEL-SN", "FW-123", FILE_URL, "", token="test-token", host=HOST,
            )[0], "success")
        invoke.assert_called_once_with(
            "MODEL-SN", "system", "upgrade", {"file_url": FILE_URL, "device_identify": "FW-123"},
            token="test-token", host=HOST, timeout=10,
        )


class UpgradeEntryPointTests(unittest.TestCase):
    def test_device_dialogs_forward_selected_firmware_metadata(self):
        query = Mock()
        dialog = SimpleNamespace(
            selected_firmware={"id": "firmware-123", "identifier": "FW-123", "download_url": FILE_URL, "file_md5": MD5},
            sn="MODEL-SN", dev_id="101", devices=[("MODEL-SN", "101", "", "")],
            thread_count=2, device_query=query, thread_mgr=Mock(), parent_window=None,
        )
        with patch.object(upgrade_dialog, "UpgradeThread") as single:
            self.assertTrue(upgrade_dialog.UpgradeDialog.start_background_upgrade(dialog))
        single.assert_called_once_with(
            "MODEL-SN", "101", "FW-123", FILE_URL, query, firmware_id="firmware-123", firmware_md5=MD5,
        )
        with patch.object(batch_upgrade_dialog, "BatchUpgradeThread") as batch:
            self.assertTrue(batch_upgrade_dialog.BatchUpgradeDialog.start_background_batch_upgrade(dialog))
        batch.assert_called_once_with(
            [("MODEL-SN", "101")], "FW-123", FILE_URL,
            device_query=query, max_workers=2, firmware_id="firmware-123", firmware_md5=MD5,
        )

    def test_single_upgrade_worker_forwards_md5_to_router(self):
        query = Mock()
        thread = upgrade_dialog.UpgradeThread(
            "MODEL-SN", "101", "FW-123", FILE_URL, query, firmware_id="firmware-123",
        )
        with (
            patch.object(firmware_api, "get_firmware_detail", return_value={"file_md5": MD5}),
            patch.object(upgrade_dialog, "dispatch_firmware_upgrade", return_value=("success", "")) as dispatch,
        ):
            thread.run()
        dispatch.assert_called_once_with(
            "MODEL-SN", "101", "FW-123", FILE_URL, device_query=query, max_wake_times=3, firmware_md5=MD5,
        )

    def test_immediate_upgrade_forwards_saved_firmware_metadata(self):
        query = Mock(init_error=None, token="test-token")
        page = Mock()
        with (
            patch.object(firmware_page, "get_account_config", return_value=("test", "user", "password")),
            patch.object(firmware_page, "get_shared_device_query", return_value=query),
            patch.object(firmware_page, "BatchUpgradeThread") as batch,
        ):
            firmware_page.FirmwarePage.start_immediate_batch_upgrade(page, {
                "id": "firmware-123", "device_identify": "FW-123", "file_url": FILE_URL, "file_md5": MD5,
                "support_sn": "MODEL-SN\nLEGACY-SN\nMODEL-SN",
            })
        batch.assert_called_once_with(
            [("MODEL-SN", ""), ("LEGACY-SN", "")], "FW-123", FILE_URL,
            device_query=query, max_workers=2, firmware_id="firmware-123", firmware_md5=MD5,
        )
