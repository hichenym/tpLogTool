import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from PyQt5.QtCore import QThread
from PyQt5.QtGui import QCloseEvent
from PyQt5.QtWidgets import QApplication

from query_tool.utils import firmware_api, task_center, thing_model_api, upgrade_service
from query_tool.utils import upgrade_stress_runner as runner
from query_tool.utils.device_query import DeviceQuery
from query_tool.widgets.upgrade_stress_dialog import UpgradeStressDialog


class UpgradeStressRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.query = Mock(spec=DeviceQuery, host="console.example.test", token="test-token", init_error=None)
        self.first = {"id": "A", "identifier": "FW-A", "download_url": "http://example.test/a.bin", "file_md5": "a" * 32}
        self.second = {"id": "B", "identifier": "FW-B", "download_url": "http://example.test/b.bin", "file_md5": "b" * 32}
        self.device = {"sn": "TEST-SN", "dev_id": "101"}

    def test_finished_firmware_query_thread_is_cleared(self):
        class FinishedThread(QThread):
            def run(self):
                return

        dialog = UpgradeStressDialog(
            [("SN-1", "1", "Device 1", "MODEL-A"), ("SN-2", "2", "Device 2", "MODEL-B")],
            thread_count=1,
        )
        dialog.show()
        self.app.processEvents()

        thread = FinishedThread()
        dialog.query_thread = thread
        dialog._firmware_query_threads.append(thread)
        thread.finished.connect(dialog._on_firmware_query_thread_finished)
        thread.finished.connect(thread.deleteLater)
        thread.start()
        self.assertTrue(thread.wait(1000))
        self.app.processEvents()

        self.assertIsNone(dialog.query_thread)
        self.assertEqual(dialog._firmware_query_threads, [])
        dialog.close()

    def test_close_event_tolerates_a_deleted_firmware_query_thread(self):
        dialog = UpgradeStressDialog(
            [("SN-1", "1", "Device 1", "MODEL-A"), ("SN-2", "2", "Device 2", "MODEL-B")],
            thread_count=1,
        )
        deleted_thread = Mock()
        deleted_thread.isRunning.side_effect = RuntimeError(
            "wrapped C/C++ object of type FirmwareQueryThread has been deleted"
        )
        dialog.query_thread = deleted_thread
        dialog._firmware_query_threads.append(deleted_thread)
        event = QCloseEvent()

        UpgradeStressDialog.closeEvent(dialog, event)

        self.assertTrue(event.isAccepted())
        self.assertIsNone(dialog.query_thread)
        self.app.processEvents()

    def test_dialog_keeps_checksum_with_each_selected_firmware(self):
        dialog = SimpleNamespace(firmware_list=[self.first, self.second], selected_rows=[1, 0])
        self.assertEqual(UpgradeStressDialog._selected_firmwares(dialog), [self.second, self.first])

    def test_single_mode_rechecks_configured_model_each_round(self):
        self.query.get_device_version.return_value = "FW-A"
        self.query.get_device_detail.side_effect = [
            {"data": {"devSN": "TEST-SN"}} for _ in range(3)
        ]
        self.query.get_device_header.side_effect = [
            {"code": 200, "data": {"devSN": "TEST-SN", "productName": model}}
            for model in ("TD53E32", "TD53E50", "")
        ]
        with (
            patch.object(thing_model_api, "load_supported_thing_model_models", return_value=["TD53E32"]),
            patch.object(upgrade_service, "ensure_device_online_for_upgrade", return_value=(True, "online", "")),
            patch.object(upgrade_service, "send_upgrade_command", return_value=("success", "")) as legacy,
            patch.object(upgrade_service, "send_thing_model_upgrade", return_value=("success", "")) as model,
        ):
            records = [
                runner._process_single_device("stress", cycle, "single", self.query, self.device, [self.second])
                for cycle in (1, 2, 3)
            ]
        self.assertEqual([r["result"] for r in records], ["success", "success", "failed"])
        self.assertIn("型号", records[-1]["message"])
        legacy.assert_called_once()
        model.assert_called_once_with(
            "TEST-SN", "FW-B", self.second["download_url"], self.second["file_md5"],
            token=self.query.token, host=self.query.host, timeout=10, device_query=self.query,
        )

    def test_resumed_dual_task_loads_missing_md5_once_and_sends_each_target(self):
        # 旧任务只保存固件 ID、标识和下载地址。
        firmwares = [{k: v for k, v in fw.items() if k != "file_md5"} for fw in (self.first, self.second)]
        self.query.get_device_version.side_effect = ["FW-A", "FW-B"]
        with (
            TemporaryDirectory() as directory,
            patch.object(task_center, "get_app_data_dir", return_value=Path(directory)),
            patch.object(task_center, "_load_store", return_value={"tasks": []}),
            patch.object(task_center, "_save_store"),
            patch.object(runner, "DeviceQuery", return_value=self.query),
            patch.object(firmware_api, "get_firmware_detail", side_effect=lambda key: {"file_md5": key.lower() * 32}) as fetch,
            patch.object(runner, "dispatch_firmware_upgrade", return_value=("success", "已下发")) as dispatch,
        ):
            task = task_center.create_task("升级压测", "stress", {
                "env": "test", "username": "test", "password": "test", "mode": "dual",
                "total_cycles": 3, "devices": [self.device], "firmwares": firmwares,
            }, directory)
            task_center.update_task(task["task_id"], status=task_center.TASK_STATUS_PAUSED, progress_current=1)
            self.assertEqual(runner.run_task(task["task_id"]), 0)
        self.assertCountEqual(fetch.call_args_list, [call("A"), call("B")])
        self.assertEqual(dispatch.call_args_list, [
            call("TEST-SN", "101", fw["identifier"], fw["download_url"],
                 device_query=self.query, max_wake_times=3, firmware_md5=fw["file_md5"])
            for fw in (self.second, self.first)
        ])
