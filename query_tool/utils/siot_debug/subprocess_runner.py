from __future__ import annotations

import json
import logging
import queue
import sys
import tempfile
import threading
import time
from typing import Callable
from datetime import datetime
from pathlib import Path

from .command_catalog import is_getsystemcfg_command, is_startlogp2p_command, is_syscmd_family_command, parse_startlogp2p_level
from .config import DEFAULT_COMMAND_TIMEOUT_MS, SESSION_DISCONNECTED_MESSAGE
from .models import CloudCredentials, CommandResult, DeviceCredentials, TransferProgress
from .p2p_session import P2PConnectionError, P2PDeviceSession
from .session import DeviceSession

CONNECT_WAKEUP_ATTEMPTS = 1
AUTH_RETRY_ATTEMPTS = 2
AUTH_RETRY_DELAY_S = 0.8
INIT_START_TIMEOUT_MS = 5_000
STREAM_LOG_FLUSH_INTERVAL_S = 0.2
STREAM_LOG_MAX_BATCH = 50
P2P_THEN_SIOT_PROTOCOL = "p2p_then_siot"
DISCONNECT_CHECK_INTERVAL_S = 1.0


def _is_auth_failed_message(message: str) -> bool:
    return (message or "").strip().lower() == "device authentication failed"


def _is_empty_start_result(result: CommandResult) -> bool:
    """syscmd start 常见为空应答；这类结果不应直接打成登录失败。"""
    return (
        not result.success
        and not result.acknowledged
        and not result.display_text
        and not result.responses
        and result.streamed_packets == 0
        and not result.binary_payload
    )


class _StreamLogEmitter:
    def __init__(self):
        self._lock = threading.Lock()
        self._buffer = []
        self._last_flush_at = 0.0
        self._file_path = None
        self._file_handle = None

    def start(self, device_sn: str, download_root: str):
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_sn = (device_sn or "unknown").strip() or "unknown"
        root_text = (download_root or "").strip()
        if not root_text:
            self.stop(flush=False)
            return ""
        root = Path(root_text).expanduser()
        stream_log_dir = root / safe_sn
        stream_log_dir.mkdir(parents=True, exist_ok=True)
        self.stop(flush=False)
        self._file_path = stream_log_dir / f"{safe_sn}_serial_{timestamp}.log"
        self._file_handle = self._file_path.open("a", encoding="utf-8", buffering=1)
        self._last_flush_at = 0.0
        return str(self._file_path)

    def emit(self, message: str):
        text = str(message or "").strip()
        if not text:
            return
        payload = None
        now = time.monotonic()
        self._write_lines(text)
        with self._lock:
            self._buffer.append(text)
            if len(self._buffer) >= STREAM_LOG_MAX_BATCH or (now - self._last_flush_at) >= STREAM_LOG_FLUSH_INTERVAL_S:
                payload = "\n".join(self._buffer)
                self._buffer.clear()
                self._last_flush_at = now
        if payload:
            _emit("output", message=payload, stream_log=True)

    def flush(self):
        payload = None
        with self._lock:
            if self._buffer:
                payload = "\n".join(self._buffer)
                self._buffer.clear()
                self._last_flush_at = time.monotonic()
        if payload:
            _emit("output", message=payload, stream_log=True)

    def stop(self, flush: bool = True):
        if flush:
            self.flush()
        file_path = self._file_path
        handle = self._file_handle
        self._file_handle = None
        self._file_path = None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass
        return str(file_path) if file_path else ""

    def _write_lines(self, text: str):
        handle = self._file_handle
        if handle is None:
            return
        try:
            handle.write(text + "\n")
        except Exception:
            logging.exception("Write stream log file failed")


_STREAM_LOG_EMITTER = _StreamLogEmitter()


def _configure_runtime_logging():
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(logging.CRITICAL + 1)
    root_logger.addHandler(logging.NullHandler())


def _emit(event: str, **payload):
    message = {"event": event}
    message.update(payload)
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def _format_file_progress(progress: TransferProgress) -> str:
    filename = progress.filename or "(unknown)"
    size_kb = progress.received_bytes / 1024
    return f"正在下载 {filename}: {size_kb:.1f} kb，包#{progress.packet_index}"


def _format_prepare_download_message(command: str) -> str:
    filename = _resolve_requested_filename(command)
    return f"正在准备下载 {filename}..."


class _ProgressEmitter:
    """限制文件下载进度输出频率，避免大量 UI 刷新导致卡顿。"""

    def __init__(self, progress_id: str, total_bytes: int = 0):
        self.progress_id = progress_id
        self.total_bytes = max(int(total_bytes or 0), 0)
        self._last_emit_at = 0.0
        self._last_packet_index = 0
        self._last_bucket = -1

    def emit(self, progress: TransferProgress):
        now = time.monotonic()
        if self.total_bytes > 0:
            bucket = min(10, int(progress.received_bytes * 10 / max(self.total_bytes, 1)))
            should_emit = progress.finished or bucket != self._last_bucket
        else:
            bucket = -1
            should_emit = (
                progress.finished
                or progress.packet_index <= 1
                or progress.packet_index - self._last_packet_index >= 32
                or now - self._last_emit_at >= 0.5
            )
        if not should_emit:
            return

        self._last_emit_at = now
        self._last_packet_index = progress.packet_index
        self._last_bucket = bucket
        _emit(
            "progress",
            progress_id=self.progress_id,
            message=self._format_progress_text(progress),
            received_bytes=progress.received_bytes,
        )

    def emit_message(self, message: str):
        if message is None:
            return
        _emit(
            "progress",
            progress_id=self.progress_id,
            message=str(message),
        )

    def _format_progress_text(self, progress: TransferProgress) -> str:
        filename = progress.filename or "(unknown)"
        if self.total_bytes > 0:
            current = min(progress.received_bytes, self.total_bytes)
            filled = min(10, int(current * 10 / max(self.total_bytes, 1)))
            bar = "#" * filled + "-" * (10 - filled)
            return f"{filename} [{bar}] {self._format_size(current)}/{self._format_size(self.total_bytes)}"
        return _format_file_progress(progress)

    @staticmethod
    def _format_size(size: int) -> str:
        if size >= 1024:
            return f"{size / 1024:.1f}kb"
        return f"{size}b"


def _format_command_result(command: str, result: CommandResult) -> str:
    if result.display_text:
        return result.display_text

    if result.success and result.streamed_packets:
        filename = result.filename or command.split(maxsplit=1)[-1]
        return (
            f"文件接收完成: {filename}, 总长度={result.received_bytes} 字节, "
            f"共 {result.streamed_packets} 个数据包。"
        )

    if result.success and result.acknowledged:
        return ""

    return "无返回内容。"


def _resolve_output_filename(command: str, result: CommandResult) -> str:
    candidate = (result.filename or "").strip()
    if not candidate:
        parts = command.split(maxsplit=1)
        candidate = parts[1].strip() if len(parts) > 1 else "download.bin"
    return Path(candidate).name or "download.bin"


def _resolve_requested_filename(command: str) -> str:
    requested_path = _extract_getsystemcfg_path(command)
    if not requested_path:
        return "download.bin"
    return Path(requested_path).name or "download.bin"


def _save_getsystemcfg_file(command, result, download_root, device_sn, staged_path=None) -> str:
    root = Path(download_root).expanduser()
    sn_dir = root / device_sn
    sn_dir.mkdir(parents=True, exist_ok=True)
    file_path = sn_dir / _resolve_output_filename(command, result)
    if staged_path is not None:
        if staged_path.stat().st_size != result.received_bytes:
            raise OSError("下载临时文件长度不符")
        staged_path.replace(file_path)
        return str(file_path)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=sn_dir, prefix=".download-", suffix=".part", delete=False) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(result.binary_payload)
        temp_path.replace(file_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return str(file_path)


def _extract_getsystemcfg_path(command: str) -> str:
    parts = command.split(maxsplit=1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


def _is_missing_file_result(command: str, result: CommandResult) -> bool:
    if not is_getsystemcfg_command(command):
        return False
    text = (result.display_text or "").strip().lower()
    return text == "file fail" or "file fail" in text


def _format_missing_file_message(command: str, result: CommandResult) -> str:
    filename = _resolve_output_filename(command, result)
    return f"{filename} 不存在"


def _is_wakeup_failed_message(message: str) -> bool:
    text = (message or "").strip().lower()
    return any(
        keyword in text
        for keyword in (
            "device wakeup timed out",
            "wakeup helper timed out",
            "wakeup helper failed",
            "唤醒失败",
        )
    )


def _normalized_protocol(credentials: DeviceCredentials) -> str:
    protocol = (credentials.protocol or "").strip().lower()
    if protocol in {"siot", "p2p", "auto", P2P_THEN_SIOT_PROTOCOL}:
        return protocol
    if credentials.is_siot is True:
        return "siot"
    if credentials.is_siot is False:
        return "p2p"
    return "auto"


def _build_session_factories(
    credentials: DeviceCredentials,
    cloud_username: str,
    cloud_password: str,
    prefetched_cloud_credentials: CloudCredentials | None = None,
) -> list[tuple[str, Callable[[], object]]]:
    protocol = _normalized_protocol(credentials)
    factories: list[tuple[str, Callable[[], object]]] = []

    if protocol == "p2p":
        factories.append(("p2p", P2PDeviceSession))
        return factories

    if protocol == P2P_THEN_SIOT_PROTOCOL:
        factories.append(("p2p", P2PDeviceSession))
        if cloud_username and cloud_password:
            factories.append(
                (
                    "siot",
                    lambda: DeviceSession(
                        cloud_username,
                        cloud_password,
                        prefetched_cloud_credentials=prefetched_cloud_credentials,
                    ),
                )
            )
        return factories

    if protocol == "siot":
        if not cloud_username or not cloud_password:
                from query_tool.utils.environment import environment_label
                raise RuntimeError(f"当前设备为SIOT设备，请先在设置中配置{environment_label(credentials.env)}Seetong账号")
        factories.append(
            (
                "siot",
                lambda: DeviceSession(
                    cloud_username,
                    cloud_password,
                    prefetched_cloud_credentials=prefetched_cloud_credentials,
                ),
            )
        )
        return factories

    if cloud_username and cloud_password:
        factories.append(
            (
                "siot",
                lambda: DeviceSession(
                    cloud_username,
                    cloud_password,
                    prefetched_cloud_credentials=prefetched_cloud_credentials,
                ),
            )
        )
    factories.append(("p2p", P2PDeviceSession))
    return factories


def _handle_command(session, payload: dict):
    command = str(payload.get("command") or "").strip()
    timeout_ms = int(payload.get("timeout_ms") or DEFAULT_COMMAND_TIMEOUT_MS)
    download_root = str(payload.get("download_root") or "").strip()
    staging_dir = payload.get("staging_dir")
    is_download = is_getsystemcfg_command(command)
    staged_path = None
    stream_log_level = None

    if not command:
        _emit("command_finished")
        return

    if not (is_syscmd_family_command(command) or is_download or is_startlogp2p_command(command)):
        _emit("command_failed", message="当前仅支持 syscmd / syscmdEx / GetSystemCfg / startlogp2p 命令。")
        _emit("command_finished")
        return

    try:
        stream_log_level = parse_startlogp2p_level(command)
        stream_log_path = ""
        if is_startlogp2p_command(command) and stream_log_level and stream_log_level != 0:
            stream_log_path = _STREAM_LOG_EMITTER.start(
                session.device.sn if session.device else "unknown",
                download_root,
            )
            if stream_log_path:
                _emit("output", message=f"已开启 P2P 实时日志监听，开始写入: {stream_log_path}")
            else:
                _emit("output", message="已开启 P2P 实时日志监听")
        progress_emitter = _ProgressEmitter(
            progress_id=f"{command}:{time.monotonic_ns()}",
            total_bytes=0,
        )
        if is_download:
            progress_emitter.emit_message(_format_prepare_download_message(command))
        options = dict(
            timeout_ms=timeout_ms,
            progress_callback=progress_emitter.emit,
            stream_log_callback=_STREAM_LOG_EMITTER.emit,
        )
        if is_download and staging_dir:
            with tempfile.NamedTemporaryFile(dir=staging_dir, suffix=".part", delete=False) as stream:
                staged_path = Path(stream.name)
                result = session.execute_command(command, download_stream=stream, **options)
        else:
            result = session.execute_command(command, **options)
        if not is_startlogp2p_command(command) or stream_log_level == 0:
            _STREAM_LOG_EMITTER.flush()
        if is_download:
            if not result.success:
                message = result.display_text or "文件下载未完成"
                if _is_missing_file_result(command, result):
                    message = _format_missing_file_message(command, result)
                _emit("command_failed", message=message)
                return
            if not download_root:
                _emit("command_failed", message="未配置文件下载目录")
                return
            saved_path = _save_getsystemcfg_file(
                command,
                result,
                download_root=download_root,
                device_sn=session.device.sn if session.device else "",
                staged_path=staged_path,
            )
            _emit("output", message=f"文件已下载到: {saved_path}", saved_file=saved_path)
            return
        if not result.success and session.connection_lost.is_set():
            _emit("command_failed", message=result.display_text or "调试命令已中断")
            return
        message = _format_command_result(command, result)
        if message:
            _emit("output", message=message)
        if is_startlogp2p_command(command):
            if stream_log_level is None:
                _emit("command_failed", message="startlogp2p 参数无效，支持 0 / 8 / 12 / 16 / 24 / 31。")
                return
            if stream_log_level == 0:
                saved_log_path = _STREAM_LOG_EMITTER.stop(flush=True)
                if saved_log_path:
                    _emit("output", message=f"已关闭 P2P 实时日志监听，保存成功：{saved_log_path}")
                else:
                    _emit("output", message="已关闭 P2P 实时日志监听")
    except Exception as exc:
        _STREAM_LOG_EMITTER.flush()
        message = str(exc)
        _emit("command_failed", message="调试命令已中断" if message == SESSION_DISCONNECTED_MESSAGE else message)
    finally:
        if staged_path is not None:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError:
                logging.exception("Could not remove the staged download")
        if not is_startlogp2p_command(command) or stream_log_level == 0:
            _STREAM_LOG_EMITTER.flush()
        _emit("command_finished")


def _connect_with_retries(session_factory: Callable[[], object], credentials: DeviceCredentials):
    wakeup_failures = []
    last_connect_error = ""

    for attempt in range(1, CONNECT_WAKEUP_ATTEMPTS + 1):
        for auth_retry_index in range(AUTH_RETRY_ATTEMPTS):
            session = session_factory()
            try:
                session.connect(credentials, status_callback=lambda msg: _emit("status", message=msg))
                try:
                    init_result = session.execute_command(
                        "syscmd start",
                        timeout_ms=INIT_START_TIMEOUT_MS,
                        progress_callback=None,
                        stream_log_callback=None,
                    )
                except P2PConnectionError as exc:
                    # TPSRTC fallback is reserved for the initial P2P login only.
                    raise RuntimeError(str(exc)) from exc
                if not init_result.success and not _is_empty_start_result(init_result):
                    init_message = (init_result.display_text or _format_command_result("syscmd start", init_result)).strip()
                    raise RuntimeError(init_message or "初始化交互终端失败")
                if _is_empty_start_result(init_result):
                    logging.warning("syscmd start returned empty result during connect; treating as soft success")
                return session
            except Exception as exc:
                last_connect_error = str(exc)
                try:
                    session.close()
                except Exception:
                    pass

                if _is_auth_failed_message(last_connect_error) and auth_retry_index < AUTH_RETRY_ATTEMPTS - 1:
                    time.sleep(AUTH_RETRY_DELAY_S)
                    continue

                if not _is_wakeup_failed_message(last_connect_error):
                    raise

                wakeup_failures.append(f"第{attempt}轮唤醒失败")
                if attempt < CONNECT_WAKEUP_ATTEMPTS:
                    _emit("status", message=f"第{attempt}轮唤醒失败，准备第{attempt + 1}轮重试...")
                    continue
                raise RuntimeError("\n".join(wakeup_failures) or "唤醒失败")

    raise RuntimeError(last_connect_error or "登录设备失败")


def _connect_with_protocol_fallback(
    credentials: DeviceCredentials,
    cloud_username: str,
    cloud_password: str,
    prefetched_cloud_credentials: CloudCredentials | None = None,
):
    protocol = _normalized_protocol(credentials)
    session_factories = _build_session_factories(
        credentials,
        cloud_username,
        cloud_password,
        prefetched_cloud_credentials=prefetched_cloud_credentials,
    )
    if protocol != P2P_THEN_SIOT_PROTOCOL and len(session_factories) > 1:
        protocol_names = " -> ".join(name.upper() for name, _ in session_factories)
        _emit("status", message=f"设备类型未明确，按 {protocol_names} 顺序尝试连接...")

    connect_errors = []
    for index, (protocol_name, session_factory) in enumerate(session_factories):
        try:
            session = _connect_with_retries(session_factory, credentials)
            return session, protocol_name, "p2p" if index > 0 else ""
        except Exception as exc:
            connect_errors.append(str(exc))
            if protocol == P2P_THEN_SIOT_PROTOCOL:
                if protocol_name != "p2p" or not isinstance(exc, P2PConnectionError):
                    raise
                if index < len(session_factories) - 1:
                    _emit("status", message="P2P连接失败，切换TPSRTC")
                    continue
                raise RuntimeError(
                    f"{exc}\\n设备已确认在线，但未配置Seetong账号，无法尝试TPSRTC兼容连接。"
                ) from exc

            if index < len(session_factories) - 1:
                _emit("status", message=f"{protocol_name.upper()}连接失败，正在尝试备用协议...")
                continue
            if len(connect_errors) > 1:
                raise RuntimeError("\\n".join(connect_errors))
            raise

    raise RuntimeError("登录设备失败")


def _read_actions(actions):
    try:
        # An unbuffered pipe read can remain blocked when the session exits.
        with open(sys.stdin.fileno(), "rb", buffering=0, closefd=False) as stream:
            for line in stream:
                actions.put(line)
    finally:
        actions.put(b"")


def main():
    session = None
    connected = False

    try:
        _configure_runtime_logging()
        # Windows 下阻塞读 stdin 会妨碍首次加载 NumPy 等原生库。
        # 只读取首条请求，避免预读后续命令，连接就绪后再启动读取线程。
        with open(sys.stdin.fileno(), "rb", buffering=0, closefd=False) as stream:
            first_line = stream.readline()
        if not first_line:
            return 1

        first_payload = json.loads(first_line)
        action = first_payload.get("action")
        if action not in ("connect", "lookup_connect"):
            _emit("connect_failed", message="invalid initial action")
            return 2

        cloud = first_payload.get("cloud") or {}
        context = {}
        if action == "lookup_connect":
            from .service import resolve_device_credentials

            credentials, context = resolve_device_credentials(**first_payload["lookup"])
            if context.get("is_siot") is not None:
                device_type = "SIOT" if context["is_siot"] else "非SIOT"
                model = context.get("model") or ""
                parts = [f"查询到{device_type}设备"]
                if model:
                    parts.append(f"[{model}]")
                if context.get("device_name"):
                    parts.append(context["device_name"])
                _emit("status", message=" ".join(parts))
            _emit("lookup_done")
        else:
            device = first_payload.get("device") or {}
            credentials = DeviceCredentials(
                sn=str(device.get("sn") or "").strip(),
                username=str(device.get("username") or "").strip(),
                password=str(device.get("password") or "").strip(),
                dev_id=str(device.get("dev_id") or "").strip(),
                is_siot=device.get("is_siot"),
                protocol=str(device.get("protocol") or "").strip() or "auto",
                env=str(device.get("env") or 'pro'),
                console_online=device.get("console_online"),
            )

        cloud_username = str(cloud.get("username") or "").strip()
        cloud_password = str(cloud.get("password") or "").strip()
        prefetched_cloud_credentials = None
        cloud_credentials_payload = cloud.get("credentials")
        if isinstance(cloud_credentials_payload, dict):
            try:
                prefetched_cloud_credentials = CloudCredentials(**cloud_credentials_payload)
            except Exception:
                prefetched_cloud_credentials = None
        session, connected_protocol, fallback_from = _connect_with_protocol_fallback(
            credentials,
            cloud_username,
            cloud_password,
            prefetched_cloud_credentials=prefetched_cloud_credentials,
        )
        if session.connection_lost.is_set():
            raise RuntimeError(SESSION_DISCONNECTED_MESSAGE)
        actions = queue.SimpleQueue()
        threading.Thread(target=_read_actions, args=(actions,), name="siot-debug-input", daemon=True).start()
        connected = True
        _emit("connected", protocol=connected_protocol, fallback_from=fallback_from, context=context)

        while not session.connection_lost.is_set():
            try:
                line = actions.get(timeout=DISCONNECT_CHECK_INTERVAL_S)
            except queue.Empty:
                continue
            if not line or session.connection_lost.is_set():
                break

            payload = json.loads(line)
            action = payload.get("action")

            if action == "command":
                _handle_command(session, payload)
                continue

            if action in ("disconnect", "shutdown"):
                break

        return 0
    except Exception as exc:
        event = "connect_failed" if not connected else "command_failed"
        _emit(event, message=str(exc))
        if connected:
            _emit("command_finished")
        return 1
    finally:
        if session is not None:
            connection_lost = session.connection_lost.is_set()
            try:
                _STREAM_LOG_EMITTER.stop(flush=True)
            except Exception:
                logging.exception("Could not flush the debug log")
            if connected and connection_lost:
                _emit("disconnected", message=SESSION_DISCONNECTED_MESSAGE)
            try:
                session.close()
            except Exception:
                logging.exception("Could not close the debug session")
            if connected and not connection_lost:
                _emit("disconnected", message="连接断开")


if __name__ == "__main__":
    raise SystemExit(main())
