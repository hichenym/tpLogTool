import unittest
import threading
from types import SimpleNamespace
from unittest import mock

from query_tool.pages import log_page
from query_tool.pages.log_page import BatchLogFetchThread, LogPage


class LogPageOverviewTests(unittest.TestCase):
    def test_single_syscmd_payload_is_inlined_from_current_command(self):
        payload = {
            "total_commands": 1,
            "current_command": "syscmd uname -a",
            "detail": "执行命令: syscmd uname -a",
        }

        self.assertTrue(LogPage._should_inline_single_syscmd_overview(payload))

    def test_single_syscmd_payload_is_inlined_from_final_detail(self):
        payload = {
            "total_commands": 1,
            "current_command": "",
            "detail": "syscmd cat /tmp/test.txt: hello world",
        }

        self.assertEqual("syscmd cat /tmp/test.txt", LogPage._extract_single_syscmd_command(payload))
        self.assertTrue(LogPage._should_inline_single_syscmd_overview(payload))

    def test_getsystemcfg_payload_is_not_inlined(self):
        payload = {
            "total_commands": 1,
            "current_command": "GetSystemCfg /tmp/test.log",
            "detail": "GetSystemCfg /tmp/test.log: 成功",
        }

        self.assertFalse(LogPage._should_inline_single_syscmd_overview(payload))

    def test_multiple_commands_are_not_inlined(self):
        payload = {
            "total_commands": 2,
            "current_command": "syscmd uname -a",
            "detail": "syscmd uname -a: hello world",
        }

        self.assertFalse(LogPage._should_inline_single_syscmd_overview(payload))

    def test_inline_syscmd_overview_omits_command_prefix(self):
        payload = {
            "total_commands": 1,
            "current_command": "syscmd cat /tmp/test.txt",
            "detail": "syscmd cat /tmp/test.txt: hello world\nline2",
        }

        self.assertEqual("hello world\nline2", LogPage._extract_inline_syscmd_result_text(payload))

    def test_inline_syscmd_overview_ignores_command_only_progress_line(self):
        payload = {
            "total_commands": 1,
            "current_command": "syscmd uname -a",
            "detail": "执行命令: syscmd uname -a",
        }

        self.assertEqual("", LogPage._extract_inline_syscmd_result_text(payload))


class BatchDownloadResultTests(unittest.TestCase):
    def _run_download(self, events):
        clock = SimpleNamespace(now=0.0)
        pending_events = iter(events)

        def next_event(queue, timeout_s):
            at, event = next(pending_events)
            if at > clock.now + timeout_s:
                raise RuntimeError("等待设备响应超时")
            clock.now = at
            return event

        worker = SimpleNamespace(
            timeout_ms=30_000,
            download_root="downloads",
            _send_payload=mock.Mock(),
            _get_next_event=next_event,
            _is_missing_file_message=BatchLogFetchThread._is_missing_file_message,
        )
        with mock.patch.object(log_page, "time", SimpleNamespace(monotonic=lambda: clock.now)):
            process = SimpleNamespace(staging_directory=lambda _: "downloads/staging")
            return BatchLogFetchThread._run_command(worker, process, None, "GetSystemCfg /tmp/config.bin")

    def test_progress_extends_batch_wait_and_saved_path_confirms_success(self):
        result = self._run_download([
            (25, {"event": "progress", "received_bytes": 100}),
            (50, {"event": "progress", "received_bytes": 200}),
            (70, {"event": "output", "saved_file": "downloads/SN001/config.bin"}),
            (71, {"event": "command_finished"}),
        ])
        self.assertTrue(result["success"])
        self.assertEqual("config.bin", result["saved_file"])

    def test_command_finished_without_saved_file_is_a_failure(self):
        result = self._run_download([
            (1, {"event": "output", "message": "文件已下载到: downloads/SN001/config.bin"}),
            (2, {"event": "command_finished"}),
        ])
        self.assertFalse(result["success"])
        self.assertEqual("", result["saved_file"])

    @staticmethod
    def _worker(commands):
        return BatchLogFetchThread(
            ["SN-1"], commands, "downloads", "pro", "user", "password", "cloud", "password", max_workers=1
        )

    def test_completed_download_logs_out_before_releasing_process(self):
        worker = self._worker(["/tmp/config.bin"])
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch.object(log_page, "SessionProcess", return_value=process), mock.patch.object(
            worker, "_wait_for_connect"
        ), mock.patch.object(worker, "_run_command", return_value={"saved_file": "config.bin"}), mock.patch.object(
            worker, "_drain_until_disconnected"
        ):
            result = worker._process_single_device("SN-1", mock.Mock(), {})
        actions = [call.args[0]["action"] for call in process.send.call_args_list]
        self.assertEqual(["connect", "disconnect"], actions)
        self.assertEqual("close", process.mock_calls[-1][0])
        self.assertEqual(1, result["downloaded_file_count"])
        self.assertFalse(worker._active_processes)

    def test_connect_timeout_and_initial_write_failure_close_process(self):
        for stage in ("connect", "send"):
            with self.subTest(stage=stage):
                worker = self._worker(["/tmp/config.bin"])
                process = mock.Mock()
                if stage == "send":
                    process.send.side_effect = OSError("broken pipe")
                with mock.patch.object(log_page, "SessionProcess", return_value=process), mock.patch.object(
                    worker, "_wait_for_connect", side_effect=RuntimeError("connect timeout")
                ):
                    result = worker._process_single_device("SN-1", mock.Mock(), {})
                self.assertEqual("失败", result["status"])
                process.close.assert_called_once()
                self.assertFalse(worker._active_processes)

    def test_cancel_waits_until_running_pool_task_finishes(self):
        worker = self._worker(["/tmp/config.bin"])
        started, release = threading.Event(), threading.Event()
        finished = threading.Event()

        def operation(sn, credentials, context):
            started.set()
            release.wait(5)
            return {"status": "已取消"}

        def run():
            with mock.patch.object(log_page, "resolve_device_credentials", return_value=(mock.Mock(), {})):
                worker.run()
            finished.set()

        worker._process_single_device = operation
        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            worker.cancel()
            self.assertFalse(finished.wait(0.3))
        finally:
            release.set()
            thread.join(5)
        self.assertTrue(finished.is_set())


if __name__ == "__main__":
    unittest.main()
