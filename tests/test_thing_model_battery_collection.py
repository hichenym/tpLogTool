import copy
import unittest
from unittest.mock import Mock, patch

from query_tool.utils import data_collect_api, telemetry_service
from query_tool.utils.data_collect_api import (
    BatchDataCollectThread,
    BatchDataCollectWorker,
    DataCollectAPI,
    DataCollectThread,
)
from query_tool.utils.device_query import DeviceQuery
from query_tool.utils.session_manager import session_manager as shared_session_manager
from query_tool.widgets import batch_battery_collect_dialog, battery_collect_dialog


HOST = "console.example.test"
START = "2026-12-09 00:00:00"
END = "2026-12-15 23:59:59"


def response(status=200, payload=None):
    reply = Mock(status_code=status)
    reply.json.return_value = payload
    reply.raise_for_status.side_effect = (
        RuntimeError(f"HTTP {status}") if status >= 400 else None
    )
    return reply


def telemetry_page(records, total=None, size=None):
    data = {"records": records}
    if total is not None:
        data["total"] = total
    if size is not None:
        data["size"] = size
    return response(payload={"code": 200, "success": True, "data": data})


class Control:
    def __init__(self):
        self.enabled = True
        self.text = ""
        self.rows = 0
    def setEnabled(self, enabled):
        self.enabled = enabled
    def setText(self, text):
        self.text = text
    def setRowCount(self, count):
        self.rows = count
    def rowCount(self):
        return self.rows
    def isEnabled(self):
        return self.enabled
    def setValue(self, _value):
        pass
    def setItem(self, *_args):
        pass
    def item(self, *_args):
        return None


class BatteryTelemetryServiceTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        transport = patch.object(
            shared_session_manager, "get_session", return_value=self.session
        )
        self.transport = transport.start()
        self.addCleanup(transport.stop)

    def test_request_shape_and_exact_filters(self):
        self.session.post.return_value = telemetry_page([], total=0)
        result = telemetry_service.query_battery_telemetry(
            "0D6690E62CD4412A", START, END, token="token-1", host=HOST
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["data"], [])
        args, kwargs = self.session.post.call_args
        self.assertEqual(
            args, (f"https://{HOST}{telemetry_service.TELEMETRY_LIST_PATH}",)
        )
        self.assertEqual(kwargs["headers"]["Seetong-Auth"], "token-1")
        self.assertEqual(kwargs["json"], {
            "sn": "0D6690E62CD4412A",
            "moduleCode": "power",
            "attrCode": "batteryPercent",
            "startTime": START,
            "endTime": END,
            "pageNo": 1,
            "pageSize": 100,
        })
        self.assertEqual(kwargs["timeout"], 30)
        self.assertIs(kwargs["verify"], False)
        self.transport.assert_called_once_with((HOST, "thing_model_telemetry"), max_retries=0)

    def test_reads_all_pages_and_keeps_event_time_even_when_receive_time_repeats(self):
        records = [
            {"eventTime": "2026-12-15 10:00:02", "receiveTime": "2026-12-15 10:01:00", "value": "100", "msgId": "m3"},
            {"eventTime": "2026-12-15 10:00:01", "receiveTime": "2026-12-15 10:01:00", "value": "87.5", "msgId": "m2"},
            {"eventTime": "2026-12-15 10:00:00", "receiveTime": "2026-12-15 10:01:00", "value": "0", "msgId": "m1"},
        ]
        self.session.post.side_effect = [
            telemetry_page(records[:2], total=3),
            telemetry_page(records[2:], total=3),
        ]
        result = telemetry_service.query_battery_telemetry(
            "MODEL-SN", START, END, token="token-1", host=HOST, page_size=2
        )
        self.assertEqual(result, {
            "success": True,
            "data": [
                {"time": "2026-12-15 10:00:02", "battery": 100},
                {"time": "2026-12-15 10:00:01", "battery": 87.5},
                {"time": "2026-12-15 10:00:00", "battery": 0},
            ],
            "message": "查询成功，共 3 条记录",
        })
        payloads = [call.kwargs["json"] for call in self.session.post.call_args_list]
        self.assertEqual([p["pageNo"] for p in payloads], [1, 2])
        self.assertTrue(all(p["pageSize"] == 2 for p in payloads))

    def test_unknown_total_stops_on_short_page_and_rejects_extra_repeated_page(self):
        record = {"eventTime": "2026-12-15 10:00:00", "value": "80", "msgId": "m1"}
        self.session.post.return_value = telemetry_page([record], size=10)
        result = telemetry_service.query_battery_telemetry(
            "MODEL-SN", START, END, token="token-1", host=HOST, page_size=10
        )
        self.assertTrue(result["success"])
        self.assertEqual(self.session.post.call_count, 1)

        self.session.post.reset_mock()
        self.session.post.side_effect = None
        self.session.post.return_value = Mock()
        self.session.post.return_value.raise_for_status.return_value = None
        repeated = telemetry_page([record] * 2, total=4)
        self.session.post.return_value.json.return_value = repeated.json.return_value
        result = telemetry_service.query_battery_telemetry(
            "MODEL-SN", START, END, token="token-1", host=HOST, page_size=2
        )
        self.assertFalse(result["success"])
        self.assertIn("重复", result["message"])
        self.assertEqual(self.session.post.call_count, 2)

        self.session.post.reset_mock()
        unique_pages = [
            telemetry_page([
                {"eventTime": f"2026-12-15 10:00:0{page_no * 2 + offset}", "value": "80", "msgId": f"m{page_no}-{offset}"}
                for offset in range(2)
            ], size=2)
            for page_no in range(1, 3)
        ]
        self.session.post.side_effect = unique_pages
        result = telemetry_service.query_battery_telemetry(
            "MODEL-SN", START, END, token="token-1", host=HOST, page_size=2, max_pages=2
        )
        self.assertFalse(result["success"])
        self.assertIn("上限", result["message"])
        self.assertEqual(self.session.post.call_count, 2)

    def test_early_empty_page_and_invalid_total_fail(self):
        first = telemetry_page([{"eventTime": "2026-12-15 10:00:00", "value": "80", "msgId": "m1"}], total=2)
        for pages in (
            [first, telemetry_page([], total=2)],
            [first, telemetry_page([], total="bad")],
            [first, telemetry_page([{"eventTime": "2026-12-15 09:00:00", "value": "80", "msgId": "m2"}], total="bad")],
        ):
            with self.subTest(pages=[p.json.return_value["data"] for p in pages]):
                self.session.post.reset_mock()
                self.session.post.side_effect = pages
                result = telemetry_service.query_battery_telemetry(
                    "MODEL-SN", START, END, token="token-1", host=HOST, page_size=1
                )
                self.assertFalse(result["success"])
                self.assertEqual(result["data"], [])
                self.assertNotIn("token_expired", result["message"])
        self.session.post.reset_mock()
        self.session.post.side_effect = None
        self.session.post.return_value = Mock(status_code=200)
        self.session.post.return_value.json.return_value = {"code": 500, "success": False, "message": "bad ticket"}
        self.session.post.return_value.raise_for_status.return_value = None
        result = telemetry_service.query_battery_telemetry(
            "MODEL-SN", START, END, token="token-1", host=HOST
        )
        self.assertEqual((result["success"], result["message"]), (False, "bad ticket"))

    def test_http_401_and_transport_errors_are_returned_without_retries(self):
        for status, expected in ((401, "token_expired"), (500, "HTTP 500")):
            with self.subTest(status=status):
                self.session.post.reset_mock()
                self.session.post.return_value = response(status=status)
                result = telemetry_service.query_battery_telemetry(
                    "MODEL-SN", START, END, token="token-1", host=HOST
                )
                self.assertFalse(result["success"])
                self.assertIn(expected, result["message"])
                self.assertEqual(self.session.post.call_count, 1)
        self.session.post.side_effect = TimeoutError("timeout")
        self.session.post.reset_mock()
        result = telemetry_service.query_battery_telemetry(
            "MODEL-SN", START, END, token="token-1", host=HOST
        )
        self.assertFalse(result["success"])
        self.assertIn("timeout", result["message"])
        self.session.post.assert_called_once()

    def test_battery_values_are_parsed_safely_and_bad_samples_are_skipped(self):
        records = [
            {"eventTime": "2026-12-15 10:00:00", "value": "100", "msgId": "m1"},
            {"eventTime": "2026-12-15 10:01:00", "value": " 87.5 ", "msgId": "m2"},
            {"eventTime": "2026-12-15 10:02:00", "value": None, "msgId": "m3"},
            {"eventTime": "2026-12-15 10:03:00", "value": True, "msgId": "m4"},
            {"eventTime": "2026-12-15 10:04:00", "value": "NaN", "msgId": "m5"},
            {"eventTime": "", "value": "50", "msgId": "m6"},
            {"eventTime": "2026-12-15 10:05:00", "value": "50", "msgId": "m7"},
        ]
        self.session.post.return_value = telemetry_page(records, total=len(records))
        result = telemetry_service.query_battery_telemetry(
            "MODEL-SN", START, END, token="token-1", host=HOST
        )
        self.assertEqual(result["data"], [
            {"time": "2026-12-15 10:00:00", "battery": 100},
            {"time": "2026-12-15 10:01:00", "battery": 87.5},
            {"time": "2026-12-15 10:05:00", "battery": 50},
        ])
        self.assertEqual(result["message"], "查询成功，共 3 条记录")


class BatteryHistoryRoutingTests(unittest.TestCase):
    def setUp(self):
        self.query = Mock(spec=DeviceQuery, host=HOST, token="token-1", init_error=None)
        self.query.get_device_detail.side_effect = lambda dev_id: {
            "code": 200,
            "data": {"feature": {"101": "37298", "102": "4530", "103": "", "104": "bad"}[dev_id]},
        }
        self.session_patch = patch.object(
            shared_session_manager,
            "get_session",
            return_value=Mock(),
        )
        self.transport = self.session_patch.start()
        self.addCleanup(self.session_patch.stop)

    def test_model_device_uses_telemetry_only(self):
        with (
            patch.object(telemetry_service, "query_battery_telemetry", return_value={"success": True, "data": [], "message": "ok"}) as model,
            patch.object(data_collect_api.DataCollectAPI, "query_battery_history") as legacy,
        ):
            result = DataCollectAPI.query_data_history(
                "MODEL-SN", "101", "battery", START, END, "token-1", HOST, device_query=self.query
            )
        self.assertTrue(result["success"])
        self.query.get_device_detail.assert_called_once_with("101")
        model.assert_called_once_with("MODEL-SN", START, END, token="token-1", host=HOST)
        legacy.assert_not_called()

    def test_non_model_device_uses_legacy_only_and_unknown_uses_neither(self):
        with (
            patch.object(telemetry_service, "query_battery_telemetry") as model,
            patch.object(data_collect_api.DataCollectAPI, "query_battery_history", return_value={"success": True, "data": [], "message": "ok"}) as legacy,
        ):
            result = DataCollectAPI.query_data_history(
                "LEGACY-SN", "102", "battery", START, END, "token-1", HOST, device_query=self.query
            )
        self.assertTrue(result["success"])
        model.assert_not_called()
        legacy.assert_called_once_with("LEGACY-SN", "102", START, END, "token-1", HOST)

        for dev_id in ("103", "104"):
            with (
                patch.object(telemetry_service, "query_battery_telemetry") as model,
                patch.object(data_collect_api.DataCollectAPI, "query_battery_history") as legacy,
            ):
                result = DataCollectAPI.query_data_history(
                    "UNKNOWN-SN", dev_id, "battery", START, END, "token-1", HOST, device_query=self.query
                )
            self.assertFalse(result["success"])
            self.assertIn("无法判定设备物模型能力", result["message"])
            model.assert_not_called()
            legacy.assert_not_called()

    def test_refreshed_token_during_capability_lookup_is_used_for_data_request(self):
        self.query.token = "old-token"
        def lookup(*_args):
            self.query.token = "fresh-token"
            return "102", False
        with (
            patch.object(data_collect_api, "resolve_thing_model_support", side_effect=lookup),
            patch.object(data_collect_api.DataCollectAPI, "query_battery_history", return_value={"success": True, "data": [], "message": "ok"}) as legacy,
        ):
            DataCollectAPI.query_data_history(
                "LEGACY-SN", "102", "battery", START, END, "old-token", HOST, device_query=self.query
            )
        legacy.assert_called_once_with("LEGACY-SN", "102", START, END, "fresh-token", HOST)

    def test_capability_lookup_failure_and_unsupported_collect_type_never_query_data(self):
        self.query.get_device_detail.side_effect = TimeoutError("timeout")
        with (
            patch.object(telemetry_service, "query_battery_telemetry") as model,
            patch.object(data_collect_api.DataCollectAPI, "query_battery_history") as legacy,
        ):
            result = DataCollectAPI.query_data_history(
                "SN", "101", "battery", START, END, "token-1", HOST, device_query=self.query
            )
        self.assertFalse(result["success"])
        self.assertIn("无法判定设备物模型能力", result["message"])
        model.assert_not_called()
        legacy.assert_not_called()

        self.query.get_device_detail.reset_mock()
        result = DataCollectAPI.query_data_history(
            "SN", "101", "other", START, END, "token-1", HOST, device_query=self.query
        )
        self.assertFalse(result["success"])
        self.query.get_device_detail.assert_not_called()


class BatteryCollectionFlowTests(unittest.TestCase):
    def setUp(self):
        self.query = Mock(spec=DeviceQuery, host=HOST, token="token-1", init_error=None)
        self.legacy = DeviceQuery.__new__(DeviceQuery)
        self.legacy.get_device_detail = Mock()
        self.legacy.host = HOST
        self.legacy.token = "token-1"
        self.legacy.init_error = None
        self.legacy.get_device_detail.side_effect = lambda dev_id: {"code": 200, "data": {
            "feature": {"101": "37298", "102": "4530"}[dev_id],
        }}
        # The mock session is replaced per test for telemetry service.
        self.model_session = Mock()
        self.model_session.post.side_effect = lambda *args, **kwargs: telemetry_page([
            {"eventTime": "2026-12-15 10:00:00", "value": "80", "msgId": kwargs["json"]["sn"]},
        ], total=1)

    def test_thread_refreshes_once_and_retries_telemetry_with_new_token(self):
        self.legacy.token = "old-token"
        self.model_session.post.side_effect = [
            response(status=401),
            telemetry_page([{"eventTime": "2026-12-15 10:00:00", "value": "80", "msgId": "m1"}], total=1),
        ]
        with patch.object(
            shared_session_manager, "get_session", return_value=self.model_session
        ) as transport:
            thread = DataCollectThread("MODEL-SN", "101", "battery", START, END, "old-token", HOST, device_query=self.legacy)
            with patch.object(thread, "_refresh_token", return_value="new-token") as refresh:
                thread.run()
        refresh.assert_called_once()
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(
            transport.call_args_list,
            [unittest.mock.call((HOST, "thing_model_telemetry"), max_retries=0)] * 2,
        )
        self.assertEqual(self.model_session.post.call_count, 2)
        tokens = [call.kwargs["headers"]["Seetong-Auth"] for call in self.model_session.post.call_args_list]
        self.assertEqual(tokens, ["old-token", "new-token"])
        self.assertEqual(thread.token, "new-token")
        self.assertEqual(self.legacy.token, "new-token")

    def test_batch_accepts_both_routes(self):
        self.legacy.token = "current"
        self.legacy.get_device_detail.side_effect = lambda dev_id: {"code": 200, "data": {
            "feature": {"101": "37298", "102": "4530"}[dev_id],
        }}
        with (
            patch.object(data_collect_api.DataCollectAPI, "query_device_history", return_value={"success": True, "data": [], "message": "ok"}) as routes,
        ):
            worker = BatchDataCollectWorker(
                [{"sn": "MODEL-SN", "dev_id": "101"}, {"sn": "LEGACY-SN", "dev_id": "102"}],
                "battery", START, END, "current", HOST, 2, device_query=self.legacy,
            )
            worker.run()
        self.assertEqual(routes.call_count, 2)
        self.assertIn("MODEL-SN", str(routes.call_args_list))

    def test_batch_end_to_end_mixed_devices_hit_distinct_endpoints(self):
        self.legacy.token = "current"
        legacy_response = response(payload={"code": 200, "success": True, "data": {"dates": ["2026-12-15 10:00:00"], "batteryLevels": [77]}})
        with (
            patch.object(telemetry_service, "query_battery_telemetry", side_effect=lambda sn, *args, **kwargs: {"success": True, "data": [{"time": "2026-12-15 10:00:00", "battery": 88}], "message": "ok"}),
            patch.object(data_collect_api.DataCollectAPI, "query_battery_history", return_value={"success": True, "data": [{"time": "2026-12-15 10:00:00", "battery": 77}], "message": "ok"}) as old,
        ):
            worker = BatchDataCollectWorker(
                [{"sn": "MODEL-SN", "dev_id": "101", "device_name": "model"}, {"sn": "LEGACY-SN", "dev_id": "102", "device_name": "legacy"}],
                "battery", START, END, "current", HOST, 2, device_query=self.legacy,
            )
            results = []
            worker.finished_callback = lambda *args: results.extend(args[3])
            worker.run()
        self.assertEqual({r["sn"]: r["data"][0]["battery"] for r in results}, {"MODEL-SN": 88, "LEGACY-SN": 77})
        old.assert_called_once_with("LEGACY-SN", "102", START, END, "current", HOST)

        with patch.object(data_collect_api.DataCollectAPI, "query_battery_history") as old:
            worker = BatchDataCollectWorker([{"sn": "MODEL-SN", "dev_id": "101"}], "battery", START, END, "current", HOST, device_query=self.legacy)
            worker.run()
        old.assert_not_called()

    def test_batch_thread_preserves_optional_device_query_compatibility(self):
        query = Mock(spec=DeviceQuery, host=HOST, token="token-1", init_error=None)
        thread = BatchDataCollectThread([], "battery", START, END, "token-1", HOST, 2, device_query=query)
        self.assertIs(thread.worker.device_query, query)


class BatteryDialogTests(unittest.TestCase):
    def test_single_dialog_uses_existing_device_query_and_does_not_change_display(self):
        dialog = battery_collect_dialog.BatteryCollectDialog.__new__(battery_collect_dialog.BatteryCollectDialog)
        dialog.sn, dialog.dev_id = "MODEL-SN", "101"
        dialog.device_query = Mock(spec=DeviceQuery, host=HOST, token="token-1", init_error=None)
        class OrderedTime:
            def __init__(self, value):
                self.value = value
            def __lt__(self, other):
                return self.value < other.value
            def __ge__(self, other):
                return self.value >= other.value
            def toString(self, _format):
                return f"2026-12-09 00:00:0{self.value}"
        dialog.start_time_edit, dialog.end_time_edit = Mock(), Mock()
        dialog.start_time_edit.dateTime.return_value = OrderedTime(1)
        dialog.end_time_edit.dateTime.return_value = OrderedTime(2)
        dialog.query_btn = Control()
        dialog.result_table = Control()
        dialog.export_btn = Control()
        dialog._emit_log = Mock()
        dialog.update_result_table = Mock()
        dialog.query_results = []
        with (
            patch.object(battery_collect_dialog, "DataCollectThread") as thread,
            patch.object(battery_collect_dialog, "QMessageBox"),
        ):
            dialog.on_query()
        self.assertIs(thread.call_args.kwargs["device_query"], dialog.device_query)

    def test_batch_dialog_forwards_existing_query(self):
        dialog = batch_battery_collect_dialog.BatchBatteryCollectDialog.__new__(batch_battery_collect_dialog.BatchBatteryCollectDialog)
        dialog.devices = [{"sn": "MODEL-SN", "dev_id": "101"}]
        dialog.device_query = Mock(spec=DeviceQuery, host=HOST, token="token-1", init_error=None)
        dialog.thread_count = 2
        dialog.device_status = {}
        class OrderedTime:
            def __init__(self, value):
                self.value = value
            def __lt__(self, other):
                return self.value < other.value
            def __ge__(self, other):
                return self.value >= other.value
            def toString(self, _format):
                return f"2026-12-09 00:00:0{self.value}"
        dialog.start_time_edit, dialog.end_time_edit = Mock(), Mock()
        dialog.start_time_edit.dateTime.return_value = OrderedTime(1)
        dialog.end_time_edit.dateTime.return_value = OrderedTime(2)
        dialog.query_btn, dialog.progress_bar = Control(), Control()
        dialog.device_table = Control()
        dialog.all_results = []
        dialog._emit_log = Mock()
        with (
            patch.object(batch_battery_collect_dialog, "BatchDataCollectThread") as thread,
            patch.object(batch_battery_collect_dialog, "QMessageBox"),
        ):
            dialog.on_query()
        self.assertIs(thread.call_args.kwargs["device_query"], dialog.device_query)


if __name__ == "__main__":
    unittest.main()
