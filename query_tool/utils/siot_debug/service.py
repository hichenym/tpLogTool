from __future__ import annotations

import json
import locale
import re
import threading
import time
import hashlib
from collections import OrderedDict
from typing import Dict, Tuple

from PyQt5.QtCore import QObject, pyqtSignal, pyqtSlot

from query_tool.utils.logger import logger
from query_tool.utils.runtime_credential_cache import get_shared_device_query

from .command_catalog import is_getsystemcfg_command
from .connect_payload import build_lookup_payload
from .config import DEFAULT_COMMAND_TIMEOUT_MS, DEVICE_USERNAME, SESSION_DISCONNECTED_MESSAGE
from .models import DeviceCredentials
from .session import fetch_cloud_credentials
from .session_process import SessionProcess

ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
DEVICE_LOOKUP_TIMEOUT_S = 45
_DEVICE_CONTEXT_CACHE = OrderedDict()
_DEVICE_CONTEXT_CACHE_LOCK = threading.RLock()
_DEVICE_CONTEXT_CACHE_TTL_S = 30 * 60
_DEVICE_CONTEXT_CACHE_MAX_ENTRIES = 5000
_DEVICE_CONTEXT_CACHE_SWEEP_INTERVAL_S = 30
_device_context_cache_last_sweep = float("-inf")


def _prune_expired_device_contexts(now: float) -> None:
    global _device_context_cache_last_sweep

    # 单条读取检查有效期，整表清理间隔执行，避免批量查询反复遍历缓存。
    if now - _device_context_cache_last_sweep < _DEVICE_CONTEXT_CACHE_SWEEP_INTERVAL_S:
        return
    _device_context_cache_last_sweep = now
    expired_keys = [
        key for key, entry in _DEVICE_CONTEXT_CACHE.items()
        if now - entry["created_at"] >= _DEVICE_CONTEXT_CACHE_TTL_S
    ]
    for key in expired_keys:
        del _DEVICE_CONTEXT_CACHE[key]


def clear_device_context_cache(env: str) -> None:
    with _DEVICE_CONTEXT_CACHE_LOCK:
        for key, entry in list(_DEVICE_CONTEXT_CACHE.items()):
            if entry["context"]["env"] == env:
                del _DEVICE_CONTEXT_CACHE[key]


def _is_wakeup_failed_message(message: str) -> bool:
    text = (message or "").strip().lower()
    return any(
        keyword in text
        for keyword in (
            "device wakeup timed out",
            "wakeup helper timed out",
            "wakeup helper failed",
            "唤醒失败",
            "轮唤醒失败",
        )
    )


def _normalize_user_message(message: str) -> str:
    if _is_wakeup_failed_message(message):
        return "唤醒失败"
    return str(message or "").strip()


def validate_seetong_login(username: str, password: str, env: str = 'pro') -> Tuple[bool, str]:
    """校验 Seetong 账号是否可登录。"""
    username = username.strip()
    password = password.strip()
    if not username or not password:
        return False, "请输入账号和密码"

    try:
        fetch_cloud_credentials(username, password, force_refresh=True, env=env)
        return True, "验证成功"
    except Exception as exc:
        logger.error(f"Seetong 账号验证失败: {exc}")
        return False, str(exc)


def _read_device_online_state(query, sn, dev_id):
    try:
        return query.query_device_online_state(sn, dev_id=dev_id)
    except Exception as exc:
        logger.warning("查询设备在线状态失败 %s: %s", sn, exc)
        return None


def _credentials_from_context(context):
    return DeviceCredentials(
        sn=context["sn"],
        username=DEVICE_USERNAME,
        password=context["device_password"],
        dev_id=context["dev_id"],
        is_siot=context["is_siot"],
        protocol=context["protocol"],
        env=context["env"],
        console_online=context["online_state"] if context["is_siot"] is True else None,
    )


def resolve_device_credentials(sn: str, env: str, username: str, password: str) -> Tuple[DeviceCredentials, Dict[str, object]]:
    """通过设备查询接口按 SN 获取设备密码，并组装调试连接所需凭据。"""
    password_digest = hashlib.sha256((password or "").encode("utf-8")).hexdigest()
    cache_key = f"{env}|{username}|{password_digest}|{sn.strip().upper()}"
    cached_context = None
    with _DEVICE_CONTEXT_CACHE_LOCK:
        now = time.monotonic()
        _prune_expired_device_contexts(now)
        entry = _DEVICE_CONTEXT_CACHE.get(cache_key)
        if entry is not None:
            if now - entry["created_at"] >= _DEVICE_CONTEXT_CACHE_TTL_S:
                del _DEVICE_CONTEXT_CACHE[cache_key]
            else:
                _DEVICE_CONTEXT_CACHE.move_to_end(cache_key)
                cached_context = dict(entry["context"])

    query = get_shared_device_query(env, username, password)
    if query.init_error:
        raise RuntimeError(query.init_error)
    if cached_context is not None:
        cached_context["online_state"] = (
            _read_device_online_state(query, cached_context["sn"], cached_context["dev_id"])
            if cached_context["is_siot"] is True else None
        )
        return _credentials_from_context(cached_context), cached_context

    response = query.get_device_info(dev_sn=sn)
    records = response.get("data", {}).get("records", [])
    if not records:
        raise RuntimeError(f"未找到设备：{sn}")

    record = records[0]
    dev_id = str(record.get("devId") or "").strip()
    real_sn = str(record.get("devSN") or sn).strip()
    is_siot = query.is_siot_platform_device(dev_id=dev_id, sn=real_sn)
    online_state = _read_device_online_state(query, real_sn, dev_id) if is_siot is not None else None
    if is_siot is True:
        protocol = "siot"
    elif is_siot is False:
        protocol = "p2p_then_siot" if online_state is True else "p2p"
    else:
        protocol = "auto"
    model = str(
        record.get("devModel")
        or record.get("deviceModel")
        or record.get("model")
        or ""
    ).strip()
    if not model:
        try:
            header = query.get_device_header(real_sn) or {}
            model = str((header.get("data") or {}).get("productName") or "").strip()
        except Exception as exc:
            logger.warning("查询设备型号失败 %s: %s", real_sn, exc)
    if not dev_id:
        raise RuntimeError("设备ID为空，无法获取设备密码")

    device_password = (query.get_cloud_password(dev_id) or "").strip()
    if not device_password:
        raise RuntimeError(f"未获取到设备密码：{real_sn}")

    try:
        device_name = (query.get_device_name(dev_id) or "").strip()
    except Exception as exc:
        logger.warning("查询设备名称失败 %s: %s", real_sn, exc)
        device_name = ""

    context = {
        "sn": real_sn,
        "model": model,
        "device_name": device_name,
        "dev_id": dev_id,
        "device_password": device_password,
        "is_siot": is_siot,
        "online_state": online_state,
        "protocol": protocol,
        "env": env,
    }
    if is_siot is not False:
        with _DEVICE_CONTEXT_CACHE_LOCK:
            now = time.monotonic()
            _prune_expired_device_contexts(now)
            _DEVICE_CONTEXT_CACHE[cache_key] = {
                "context": {key: value for key, value in context.items() if key != "online_state"},
                "created_at": now,
            }
            _DEVICE_CONTEXT_CACHE.move_to_end(cache_key)
            if len(_DEVICE_CONTEXT_CACHE) > _DEVICE_CONTEXT_CACHE_MAX_ENTRIES:
                _DEVICE_CONTEXT_CACHE.popitem(last=False)

    return _credentials_from_context(context), context


class SiotDebugWorker(QObject):
    """运行在后台线程中的 SIOT 调试工作器。"""

    status_message = pyqtSignal(str)
    connected = pyqtSignal(dict)
    disconnected = pyqtSignal(str)
    connect_failed = pyqtSignal(str)
    connect_cancelled = pyqtSignal()
    command_output = pyqtSignal(str)
    stream_log_output = pyqtSignal(str)
    command_progress = pyqtSignal(str, str)
    command_failed = pyqtSignal(str)
    command_finished = pyqtSignal()

    def __init__(self):
        super().__init__()
        self._process = None
        self._process_lock = threading.Lock()
        self._context = {}
        self._connected = False
        self._command_active = False
        self._exit_message = ""
        self._cancel_connect_event = threading.Event()
        self._lookup_process = None

    @pyqtSlot(str, str, str, str, str, str)
    def connect_with_accounts(
        self,
        sn: str,
        env: str,
        device_username: str,
        device_password: str,
        seetong_username: str,
        seetong_password: str,
    ):
        try:
            self._close_process(wait=True)
            with self._process_lock:
                if self._is_connect_cancelled():
                    self.connect_cancelled.emit()
                    return
                process = SessionProcess()
                self._process = process
                self._exit_message = ""
            process.send(build_lookup_payload(
                sn, env, device_username, device_password, seetong_username, seetong_password,
            ))
            process.start_reader(self._read_process_output)
        except Exception as exc:
            self._close_process(wait=False)
            if self._is_connect_cancelled():
                self.connect_cancelled.emit()
                return
            logger.error(f"连接调试设备失败: {exc}")
            self.connect_failed.emit(_normalize_user_message(str(exc)))

    def prepare_connect(self):
        self._cancel_connect_event.clear()

    @pyqtSlot(str, int, str)
    def execute_command(self, command: str, timeout_ms: int = DEFAULT_COMMAND_TIMEOUT_MS, download_root: str = ""):
        command = command.strip()
        if not command:
            self.command_finished.emit()
            return

        process = self._process
        if process is None or process.poll() is not None or not self._connected:
            self.command_failed.emit("设备尚未连接，请先登录。")
            self.command_finished.emit()
            return

        try:
            staging_dir = process.staging_directory(download_root) if download_root and is_getsystemcfg_command(command) else ""
            self._command_active = True
            process.send(
                {
                    "action": "command",
                    "command": command,
                    "timeout_ms": timeout_ms,
                    "download_root": download_root or "",
                    "staging_dir": staging_dir,
                }
            )
        except Exception as exc:
            self._command_active = False
            logger.error(f"发送调试命令失败: {exc}")
            self.command_failed.emit(str(exc))
            self.command_finished.emit()

    @pyqtSlot()
    def disconnect_device(self):
        self._close_process(wait=not self._command_active)
        self.disconnected.emit("连接断开")

    @pyqtSlot()
    def shutdown(self):
        self._cancel_connect_event.set()
        self._close_process(wait=False)

    def cancel_pending_connect(self):
        self._cancel_connect_event.set()
        with self._process_lock:
            process = self._process
        if process is not None:
            process.stop()

    def _expire_lookup(self, process):
        with self._process_lock:
            if process is not self._process or process is not self._lookup_process:
                return
            self._lookup_process = None
            self._exit_message = "查询设备资料超时，请检查网络后重试"
        process.stop()

    def _read_process_output(self, process):
        with self._process_lock:
            if process is not self._process:
                return
            self._lookup_process = process
        timer = threading.Timer(DEVICE_LOOKUP_TIMEOUT_S, self._expire_lookup, args=(process,))
        timer.daemon = True
        timer.start()
        try:
            # 获取系统默认编码，用于正确读取子进程输出
            encoding = locale.getpreferredencoding(False)
            for raw_line in iter(process.stdout.readline, b''):
                try:
                    line = raw_line.decode(encoding).strip()
                except UnicodeDecodeError:
                    # 如果解码失败，尝试使用 GBK（Windows 中文环境常见）
                    try:
                        line = raw_line.decode('gbk').strip()
                    except UnicodeDecodeError:
                        # 如果还是失败，跳过这一行
                        continue
                line = self._sanitize_output_line(line)
                if not line:
                    continue
                if self._should_ignore_output_line(line):
                    continue
                if self._handle_process_line(process, line):
                    break
        except Exception as exc:
            logger.error(f"读取调试子进程输出失败: {exc}")
        finally:
            timer.cancel()
            with self._process_lock:
                if process is not self._process:
                    return
                self._lookup_process = None
                was_connected, message = self._connected, self._exit_message
                self._process = None
                self._connected = False
                self._command_active = False
                self._context = {}
            try:
                process.close(grace=1)
            except Exception as exc:
                logger.warning(f"回收调试进程失败: {exc}")
            if self._is_connect_cancelled():
                self.connect_cancelled.emit()
                return
            if was_connected:
                self.disconnected.emit(message or SESSION_DISCONNECTED_MESSAGE)
            else:
                self.connect_failed.emit(message or "连接进程已退出")

    def _handle_process_line(self, process, line: str):
        if process is not self._process:
            return
        line = self._sanitize_output_line(line)
        if not line or self._should_ignore_output_line(line):
            return

        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            if self._is_connect_cancelled() and not self._connected:
                return
            self.command_output.emit(line)
            return

        event = payload.get("event")
        raw_message = str(payload.get("message") or "")
        message = _normalize_user_message(raw_message)

        if self._is_connect_cancelled():
            return

        if event in ("lookup_done", "connected", "connect_failed"):
            with self._process_lock:
                if process is not self._process or self._exit_message:
                    return True
                self._lookup_process = None
            if event == "lookup_done":
                return

        if event == "status":
            self.status_message.emit(message)
            return

        if event == "output":
            if payload.get("stream_log"):
                self.stream_log_output.emit(message)
            else:
                self.command_output.emit(message)
            return

        if event == "progress":
            self.command_progress.emit(str(payload.get("progress_id") or ""), message)
            return

        if event == "command_failed":
            self.command_failed.emit(message)
            return

        if event == "command_finished":
            self._command_active = False
            self.command_finished.emit()
            return

        if event == "connected":
            self._connected = True
            self._context = dict(payload.get("context") or {})
            protocol = str(payload.get("protocol") or "").strip().lower()
            if protocol:
                self._context["connected_protocol"] = "tpsrtc" if protocol == "siot" else protocol
            fallback_from = str(payload.get("fallback_from") or "").strip().lower()
            if fallback_from:
                self._context["fallback_from"] = "tpsrtc" if fallback_from == "siot" else fallback_from
            self.connected.emit(self._context)
            return

        if event in ("connect_failed", "disconnected"):
            self._exit_message = message
            return True

    def _is_connect_cancelled(self) -> bool:
        return self._cancel_connect_event.is_set()

    @staticmethod
    def _sanitize_output_line(line: str) -> str:
        line = ANSI_ESCAPE_RE.sub("", line or "")
        return line.replace("\r", "").strip()

    @staticmethod
    def _should_ignore_output_line(line: str) -> bool:
        lowered = (line or "").strip().lower()
        if not lowered:
            return True
        if lowered.startswith("mem: calloc(") and lowered.endswith("ok"):
            return True
        return False

    def _close_process(self, wait: bool):
        with self._process_lock:
            self._lookup_process = None
            process, self._process = self._process, None
            was_connected, self._connected = self._connected, False
            self._command_active = False
            self._context = {}
        if process is None:
            return
        try:
            if wait and was_connected and process.poll() is None:
                process.send({"action": "disconnect"})
        except (OSError, RuntimeError):
            wait = False
        finally:
            process.close(grace=2 if wait and was_connected else 0)
