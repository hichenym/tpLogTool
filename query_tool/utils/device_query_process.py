"""Run a device page query in a process that can be stopped during network I/O."""

import json
import sys

from PyQt5.QtCore import QProcess, pyqtSignal

from .internal_launch import build_internal_command


class DeviceQueryProcess(QProcess):
    result_event = pyqtSignal(str, list)
    query_finished = pyqtSignal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self._request = b""
        self._cancelled = False
        self._error = ""
        self.setStandardErrorFile(self.nullDevice())
        self.started.connect(self._send_request)
        self.readyReadStandardOutput.connect(self._read_results)
        self.errorOccurred.connect(self._on_process_error)
        self.finished.connect(self._on_process_finished)

    def start_query(self, kind, **params):
        self._request = json.dumps({"kind": kind, "params": params}).encode("utf-8") + b"\n"
        self._cancelled = False
        self._error = ""
        program, *args = build_internal_command("--device-query-runner")
        self.start(program, args)

    def cancel(self):
        self._cancelled = True
        self._request = b""
        self.kill()

    def _send_request(self):
        if self._cancelled:
            self.kill()
            return
        request, self._request = self._request, b""
        if self.write(request) != len(request):
            self._error = "无法发送查询请求"
            self.kill()
            return
        self.closeWriteChannel()

    def _read_results(self):
        if self._cancelled:
            self.readAllStandardOutput()
            return
        while self.canReadLine():
            try:
                event = json.loads(bytes(self.readLine()))
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("name"), str) and isinstance(event.get("args"), list):
                self.result_event.emit(event["name"], event["args"])

    def _on_process_error(self, error):
        if error == QProcess.FailedToStart:
            self._request = b""
            message = "" if self._cancelled else f"无法启动查询进程：{self.errorString()}"
            self.query_finished.emit(message)
        elif not self._cancelled and error != QProcess.Crashed:
            self._error = f"查询进程通信失败：{self.errorString()}"
            self.kill()

    def _on_process_finished(self, exit_code, exit_status):
        self._request = b""
        self._read_results()
        self.readAllStandardOutput()  # 丢弃退出时可能留下的半行。
        message = self._error
        if not message and (exit_code != 0 or exit_status == QProcess.CrashExit):
            message = f"查询进程已退出（退出码 {exit_code}）"
        self.query_finished.emit("" if self._cancelled else message)


def run_device_query():
    from .logger import logger
    from .session_manager import session_manager
    from .workers import PhoneQueryWorker, QueryWorker

    def send(name, *args):
        data = json.dumps({"name": name, "args": args}).encode("utf-8")
        sys.stdout.buffer.write(data + b"\n")
        sys.stdout.buffer.flush()

    logger.get_logger().disabled = True
    try:
        request = json.loads(sys.stdin.buffer.readline())
        kind = request["kind"]
        if kind == "device":
            worker = QueryWorker(**request["params"])
            worker.init_success.connect(lambda: send("init"))
            worker.single_result.connect(lambda row, result: send("item", row, result))
            worker.all_done.connect(lambda: send("complete"))
        elif kind == "account":
            worker = PhoneQueryWorker(**request["params"])
            worker.success.connect(lambda results, models: send("complete", results, models))
        else:
            raise ValueError("未知的设备查询类型")
        worker.progress.connect(lambda message: send("progress", message))
        worker.error.connect(lambda message: send("error", message))
        worker.run()
        return 0
    except Exception as exc:
        send("error", str(exc))
        return 1
    finally:
        session_manager.close_all()
