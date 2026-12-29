import os
import sys
import textwrap
import unittest
from types import MethodType
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtTest import QSignalSpy
from PyQt5.QtCore import Qt, QProcess
from PyQt5.QtWidgets import QApplication
from PyQt5.QtGui import QColor

from query_tool.pages.device_status_page import DeviceStatusPage
from query_tool.utils.config import config_manager
from query_tool.utils.device_query import DeviceQuery
from query_tool.utils.device_operation_events import device_operation_events
from query_tool.utils.workers import PhoneQueryThread, PhoneQueryWorker, QueryWorker
import query_tool.widgets as widgets


class DeviceQueryResultDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.read_patch = mock.patch.object(config_manager, '_get_value', side_effect=lambda key, default=None: default)
        self.write_patch = mock.patch.object(config_manager, '_set_value', return_value=True)
        self.read_patch.start()
        self.write_patch.start()
        self.addCleanup(self.read_patch.stop)
        self.addCleanup(self.write_patch.stop)
        self.env_patch = mock.patch.object(config_manager, '_active_environment', 'pro')
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.page = DeviceStatusPage()
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.cleanup)
        self.page.phone_input.setCurrentText('example-account')

    @staticmethod
    def results(env):
        return [
            {'env': env, 'device_name': '设备一', 'model': 'Demo', 'sn': 'SN-1', 'id': '101', 'password': 'example', 'node': 'node-1', 'version': 'Demo-1.0', 'online': 1, 'is_siot': True, 'last_heartbeat': '2026-11-16 12:00:00'},
            {'env': env, 'device_name': '设备二', 'model': 'Demo', 'sn': 'SN-2', 'id': '102', 'password': 'example', 'node': 'node-2', 'version': 'Demo-1.0', 'online': 0, 'is_siot': True, 'last_heartbeat': '2026-11-16 11:00:00'},
        ]

    def assert_delivered(self):
        self.assertEqual(2, self.page.result_table.rowCount())
        self.assertEqual('SN-1', self.page.result_table.item(0, 3).text())
        self.assertEqual('SN-2', self.page.result_table.item(1, 3).text())
        self.assertEqual('node-1', self.page.result_table.item(0, 6).text())
        self.assertEqual('node-2', self.page.result_table.item(1, 6).text())
        self.assertEqual(2, self.page.total_count)
        self.assertTrue(self.page.phone_query_btn.isEnabled())
        self.assertEqual('账号查询', self.page.phone_query_btn.text())
        self.assertIn('2 / 2', self.page.match_count_label.text())

    def test_formal_account_results_update_table_and_restore_button(self):
        self.page.phone_query_btn.setEnabled(False)
        self.page.phone_query_btn.setText('查询中...')
        self.page.on_phone_query_success(self.results('pro'), ['Demo'])
        self.assert_delivered()

    def test_test_platform_account_results_update_table_and_restore_button(self):
        config_manager.set_active_environment('test')
        self.page.phone_query_btn.setEnabled(False)
        self.page.phone_query_btn.setText('查询中...')
        self.page.on_phone_query_success(self.results('test'), ['Demo'])
        self.assert_delivered()

    def test_account_thread_success_signal_reaches_real_table(self):
        thread = PhoneQueryThread('example-account', 'pro', 'example-user', 'example-password')
        thread.success.connect(self.page.on_phone_query_success)
        self.page.phone_query_btn.setEnabled(False)
        thread.success.emit(self.results('pro'), ['Demo'])
        self.app.processEvents()
        self.assert_delivered()

    def test_single_device_result_with_platform_is_rendered(self):
        self.page.total_count = 1
        self.page.on_query_init_success()
        self.page.on_single_result(0, self.results('pro')[0])
        self.assertEqual('SN-1', self.page.result_table.item(0, 3).text())
        self.assertEqual('node-1', self.page.result_table.item(0, 6).text())

    def test_context_refresh_queries_only_the_selected_device_and_updates_its_result(self):
        self.page.total_count = 2
        self.page.on_query_init_success()
        original_results = self.results('pro')
        for row, result in enumerate(original_results):
            self.page.on_single_result(row, result)
        self.page.on_query_complete()

        class FakeSignal:
            def __init__(self):
                self.callbacks = []

            def connect(self, callback):
                self.callbacks.append(callback)

            def emit(self, *args):
                for callback in self.callbacks:
                    callback(*args)

        class FakeQueryThread:
            def __init__(self, sn_list, id_list, env, username, password, max_workers):
                self.args = (sn_list, id_list, env, username, password, max_workers)
                self.single_result = FakeSignal()
                self.error = FakeSignal()
                self.finished = FakeSignal()
                self.started = False
                self.deleted = False

            def start(self):
                self.started = True

            def deleteLater(self):
                self.deleted = True

        page_module = sys.modules[DeviceStatusPage.__module__]
        thread_manager = mock.Mock()
        self.page.thread_mgr = thread_manager
        query_threads = []

        def make_query_thread(*args, **kwargs):
            thread = FakeQueryThread(*args, **kwargs)
            query_threads.append(thread)
            return thread

        with (
            mock.patch.object(page_module, 'QueryThread', side_effect=make_query_thread),
            mock.patch.object(page_module, 'get_account_config', return_value=('pro', 'user', 'password')),
        ):
            self.page.refresh_device_data(0)

        thread = query_threads[0]
        self.assertEqual((['SN-1'], [], 'pro', 'user', 'password', 1), thread.args)
        self.assertTrue(thread.started)

        refreshed = {
            **original_results[0],
            'device_name': 'Updated device',
            'model': 'Updated model',
            'online': 0,
            'version': 'Updated model-2.0',
        }
        thread.single_result.emit(0, refreshed)

        self.assertEqual('Updated device', self.page.result_table.item(0, 1).text())
        self.assertEqual('Updated model', self.page.result_table.item(0, 2).text())
        self.assertEqual('SN-2', self.page.result_table.item(1, 3).text())
        self.assertEqual('node-2', self.page.result_table.item(1, 6).text())
        self.assertEqual(0, self.page.online_count)
        self.assertEqual(2, self.page.offline_count)

        thread.finished.emit()
        thread_manager.cleanup.assert_called_once()
        self.assertNotIn('SN-1', self.page._refreshing_device_sns)
        self.assertTrue(thread.deleted)

    def test_single_reboot_does_not_replace_operation_status_on_dialog_return(self):
        self.page.on_phone_query_success([self.results('pro')[0]], ['Demo'])
        query = mock.Mock(init_error=None)
        query.cache_device_model = mock.Mock()
        self.page.ensure_device_query = mock.Mock(return_value=query)
        self.page.refresh_selected_devices_status = mock.Mock()
        dialog = mock.Mock()

        with (
            mock.patch.object(
                sys.modules[DeviceStatusPage.__module__],
                'get_account_config',
                return_value=('pro', 'user', 'password'),
            ),
            mock.patch.object(widgets, 'RebootDialog', return_value=dialog),
        ):
            self.page.on_reboot_single(0)

        dialog.exec_.assert_called_once_with()
        self.page.refresh_selected_devices_status.assert_not_called()

    def test_single_port_mapping_does_not_replace_operation_status_on_dialog_return(self):
        self.page.on_phone_query_success([self.results('pro')[0]], ['Demo'])
        query = mock.Mock(init_error=None)
        query.cache_device_model = mock.Mock()
        self.page.ensure_device_query = mock.Mock(return_value=query)
        self.page.refresh_selected_devices_status = mock.Mock()
        dialog = mock.Mock()

        with (
            mock.patch.object(
                sys.modules[DeviceStatusPage.__module__],
                'get_account_config',
                return_value=('pro', 'user', 'password'),
            ),
            mock.patch.object(widgets, 'PortMappingDialog', return_value=dialog),
        ):
            self.page.on_port_mapping_single(0)

        dialog.exec_.assert_called_once_with()
        self.page.refresh_selected_devices_status.assert_not_called()

    def test_operation_progress_uses_status_column_and_preserves_battery_on_success(self):
        device = self.results('pro')[0]
        device['battery'] = 83
        self.page.on_phone_query_success([device], ['Demo'])
        self.assertEqual('状态', self.page.result_table.horizontalHeaderItem(8).text())

        operation_id = device_operation_events.begin('SN-1')
        device_operation_events.update('SN-1', operation_id, '唤醒中')
        self.app.processEvents()
        self.assertEqual('唤醒中', self.page.result_table.item(0, 8).text())

        device_operation_events.update('SN-1', operation_id, '在线', 'success')
        self.app.processEvents()
        self.assertEqual('在线 (83%)', self.page.result_table.item(0, 8).text())
        self.assertEqual(
            QColor(Qt.green),
            self.page.result_table.item(0, 8).data(Qt.ForegroundRole),
        )

        command_operation = device_operation_events.begin('SN-1')
        device_operation_events.update('SN-1', command_operation, '下发中')
        device_operation_events.finish('SN-1', command_operation, 'success')
        self.app.processEvents()
        self.assertEqual('下发成功', self.page.result_table.item(0, 8).text())
        self.assertEqual(
            QColor(Qt.green),
            self.page.result_table.item(0, 8).data(Qt.ForegroundRole),
        )

        failed_operation = device_operation_events.begin('SN-1')
        device_operation_events.finish('SN-1', failed_operation, 'failed')
        self.app.processEvents()
        self.assertEqual('下发失败', self.page.result_table.item(0, 8).text())
        self.assertEqual(
            QColor(Qt.red),
            self.page.result_table.item(0, 8).data(Qt.ForegroundRole),
        )

        wake_operation = device_operation_events.begin('SN-1', '唤醒中')
        device_operation_events.finish('SN-1', wake_operation, 'wake_failed')
        self.app.processEvents()
        self.assertEqual('唤醒失败', self.page.result_table.item(0, 8).text())

        offline_operation = device_operation_events.begin('SN-1')
        device_operation_events.finish('SN-1', offline_operation, 'offline')
        self.app.processEvents()
        self.assertEqual('设备离线', self.page.result_table.item(0, 8).text())

    def test_newer_device_operation_ignores_late_status_from_older_operation(self):
        device = self.results('pro')[0]
        self.page.on_phone_query_success([device], ['Demo'])
        older_operation = device_operation_events.begin('SN-1')
        newer_operation = device_operation_events.begin('SN-1')

        self.assertFalse(
            device_operation_events.update('SN-1', older_operation, '下发失败', 'failure')
        )
        self.assertTrue(
            device_operation_events.update('SN-1', newer_operation, '下发中')
        )
        self.app.processEvents()

        self.assertEqual('下发中', self.page.result_table.item(0, 8).text())

    def test_filtered_row_displays_access_node_and_adjacent_columns(self):
        self.page.on_phone_query_success(self.results('pro'), ['Demo'])
        self.page.sn_filter_input.setText('SN-2')

        table = self.page.result_table
        self.assertEqual(1, table.rowCount())
        self.assertEqual(10, table.columnCount())
        self.assertEqual('SN-2', table.item(0, 3).text())
        self.assertEqual(
            ['接入节点', '版本号', '状态', '最后心跳'],
            [table.horizontalHeaderItem(column).text() for column in range(6, 10)],
        )
        self.assertEqual(
            ['node-2', 'Demo-1.0', '离线', '2026-11-16 11:00:00'],
            [table.item(0, column).text() for column in range(6, 10)],
        )

    def test_p2p_node_reaches_table_through_device_and_account_queries(self):
        api = mock.Mock(spec=DeviceQuery, init_error=None)
        api.get_device_status_snapshot = MethodType(DeviceQuery.get_device_status_snapshot, api)
        api.is_siot_platform_device.return_value = False
        api.get_device_running_status.return_value = {
            'p2PServerDomain': 'p2p.example.com',
            'p2PServerIP': '192.0.2.1',
            'p2PServerPort': 10088,
        }
        api.get_non_siot_online_status.return_value = 1
        api.get_device_info.return_value = {'data': {'records': [{'devId': '101', 'devSN': 'SN-1'}]}}
        api.get_device_version.return_value = 'Demo-1.0'
        api.get_device_header.return_value = {'code': 20001}
        api.get_device_name.return_value = 'Demo'
        api.get_cloud_password.return_value = 'sample'
        api.get_user_by_account.return_value = {'data': {'records': [{'id': 'user-id'}]}}
        api.get_user_bind_devices.return_value = {'data': [{'deviceSn': 'SN-1', 'deviceName': 'Demo'}]}

        self.page.total_count = 1
        self.page.on_query_init_success()
        device_worker = QueryWorker(['SN-1'], [], 'pro', 'user', 'password')
        device_worker.query = api
        row, result = device_worker.query_single_device(0, 'sn', 'SN-1')
        self.page.on_single_result(row, result)
        table = self.page.result_table
        self.assertEqual('p2p.example.com:10088', table.item(0, 6).text())

        account_worker = PhoneQueryWorker('account', 'pro', 'user', 'password')
        account_worker.success.connect(self.page.on_phone_query_success)
        self.page.result_table.setRowCount(0)
        with mock.patch('query_tool.utils.workers.DeviceQuery', return_value=api):
            account_worker.run()
        self.page.sn_filter_input.setText('SN-1')
        self.assertEqual('p2p.example.com:10088', table.item(0, 6).text())
        api.get_access_node.assert_not_called()

    def test_results_from_other_platform_are_ignored(self):
        config_manager.set_active_environment('test')
        self.page.on_phone_query_success(self.results('pro'), ['Demo'])
        self.assertEqual(0, self.page.result_table.rowCount())

    def test_platform_change_resets_finished_account_query_button(self):
        self.page.phone_query_btn.setEnabled(False)
        self.page.phone_query_btn.setText('查询中...')
        config_manager.set_active_environment('test')
        self.page.on_environment_changed('test')
        self.assertTrue(self.page.phone_query_btn.isEnabled())
        self.assertEqual('账号查询', self.page.phone_query_btn.text())

    def test_empty_account_results_restore_button(self):
        self.page.phone_query_btn.setEnabled(False)
        self.page.phone_query_btn.setText('查询中...')
        self.page.on_phone_query_success([], [])
        self.assertTrue(self.page.phone_query_btn.isEnabled())
        self.assertEqual('账号查询', self.page.phone_query_btn.text())
        self.assertEqual(0, self.page.result_table.rowCount())

    def test_none_result_uses_existing_error_handler(self):
        messages = QSignalSpy(self.page.status_message)
        self.page.on_single_result(0, None)
        self.assertTrue(messages)
        self.assertIn('数据为空', messages[-1][0])

    def test_cancel_both_lookup_buttons_and_reuse_process_after_exit(self):
        blocked_query = textwrap.dedent("""
            import json
            import sys
            import threading
            from concurrent.futures import ThreadPoolExecutor

            def send(name, *args):
                print(json.dumps({"name": name, "args": args}), flush=True)

            request = json.loads(sys.stdin.buffer.readline())
            started = threading.Event()
            def block():
                started.set()
                threading.Event().wait()

            with ThreadPoolExecutor() as executor:
                executor.submit(block)
                started.wait()
                if request["kind"] == "device":
                    send("init")
                    send("item", 0, {"sn": "SN-1", "id": "101", "env": "pro"})
                send("progress", "request blocked")
        """)
        process = self.page._lookup_process
        for kind, button, other in (
            ("device", self.page.query_btn, self.page.phone_query_btn),
            ("account", self.page.phone_query_btn, self.page.query_btn),
        ):
            with self.subTest(kind=kind), mock.patch(
                "query_tool.utils.device_query_process.build_internal_command",
                return_value=[sys.executable, "-c", blocked_query],
            ), mock.patch("query_tool.pages.device_status_page.get_account_config", return_value=("pro", "user", "password")):
                self.page.sn_input.setPlainText("SN-1\nSN-2")
                self.page.id_input.clear()
                self.page.phone_input.setCurrentText("example-account")
                messages = QSignalSpy(self.page.status_message)
                finished = QSignalSpy(process.query_finished)
                button.click()
                self.assertEqual("取消", button.text())
                self.assertTrue(button.isEnabled())
                self.assertFalse(other.isEnabled())
                self.assertTrue(self.page.is_environment_busy())
                self.assertTrue(messages.wait(3000))
                self.assertEqual("request blocked", messages[-1][0])
                self.assertGreater(process.processId(), 0)
                button.click()
                process.result_event.emit("item", [1, {"sn": "LATE"}])
                if not finished:
                    self.assertTrue(finished.wait(3000))
                self.assertEqual(QProcess.NotRunning, process.state())
                self.assertEqual(0, process.processId())
                self.assertFalse(self.page.is_environment_busy())
                self.assertEqual("设备查询" if kind == "device" else "账号查询", button.text())
                self.assertTrue(button.isEnabled())
                self.assertTrue(other.isEnabled())
                self.assertEqual("已取消查询", messages[-1][0])
                self.assertEqual(1 if kind == "device" else 0, self.page.result_table.rowCount())
                if kind == "device":
                    self.assertEqual("SN-1", self.page.result_table.item(0, 3).text())
                    self.assertEqual("SN-1\nSN-2", self.page.sn_input.toPlainText())

    def test_lookup_start_failure_restores_buttons(self):
        with mock.patch("query_tool.utils.device_query_process.build_internal_command", return_value=["missing-query-worker.exe"]), mock.patch(
            "query_tool.pages.device_status_page.get_account_config", return_value=("pro", "user", "password")
        ):
            messages = QSignalSpy(self.page.status_message)
            finished = QSignalSpy(self.page._lookup_process.query_finished)
            self.page.phone_query_btn.click()
            if not finished:
                self.assertTrue(finished.wait(3000))
            self.assertIn("无法启动查询进程", messages[-1][0])
            self.assertEqual("账号查询", self.page.phone_query_btn.text())
            self.assertTrue(self.page.phone_query_btn.isEnabled())
            self.assertTrue(self.page.query_btn.isEnabled())

    def test_cancel_on_start_then_complete_a_new_lookup(self):
        query = textwrap.dedent("""
            import sys
            from unittest.mock import patch
            from query_tool.utils.siot_debug.internal_cli import dispatch_internal_command

            with patch("query_tool.utils.workers.DeviceQuery") as query:
                api = query.return_value
                api.init_error = None
                api.get_device_info.return_value = {"data": {"records": []}}
                api.get_user_by_account.return_value = {"data": {"records": [{"id": "100"}]}}
                api.get_user_bind_devices.return_value = {"data": [{"deviceSn": "SN-2"}]}
                api.get_device_status_snapshot.return_value = {}
                api.get_device_header.return_value = {}
                raise SystemExit(dispatch_internal_command(sys.argv[1:]))
        """)
        with mock.patch(
            "query_tool.utils.device_query_process.build_internal_command",
            return_value=[sys.executable, "-c", query, "--device-query-runner"],
        ), mock.patch("query_tool.pages.device_status_page.get_account_config", return_value=("pro", "user", "password")):
            process = self.page._lookup_process
            self.page.sn_input.setPlainText("SN-1")
            messages = QSignalSpy(self.page.status_message)
            finished = QSignalSpy(process.query_finished)
            self.page.query_btn.click()
            self.page.query_btn.click()
            if not finished:
                self.assertTrue(finished.wait(3000))
            self.assertEqual("已取消查询", messages[-1][0])
            self.assertEqual(QProcess.NotRunning, process.state())
            self.page.query_btn.click()
            self.assertTrue(finished.wait(5000))
            self.assertIn("查询完成", messages[-1][0])
            self.assertEqual("SN-1", self.page.result_table.item(0, 3).text())
            self.assertEqual("设备查询", self.page.query_btn.text())
            self.page.phone_query_btn.click()
            self.assertTrue(finished.wait(5000))
            self.assertIn("账号查询完成", messages[-1][0])
            self.assertEqual("SN-2", self.page.result_table.item(0, 3).text())
            self.assertEqual("账号查询", self.page.phone_query_btn.text())


if __name__ == '__main__':
    unittest.main()
