from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field, replace
from typing import BinaryIO, Callable, Optional

from query_tool.utils.internal_launch import build_internal_command
from query_tool.utils.runtime_credential_cache import (
    invalidate_cached_cloud_credentials,
    load_cached_cloud_credentials,
    save_cached_cloud_credentials,
)

from .command_catalog import (
    get_command_keyword,
    is_getsystemcfg_command,
    is_startlogp2p_command,
    is_syscmd_family_command,
    parse_startlogp2p_level,
)
from .config import (
    CLOUD_ACCESS_URL,
    CLOUD_AUTH_BASIC,
    CLOUD_LOGIN_URL,
    DEFAULT_COMMAND_TIMEOUT_MS,
    DEFAULT_EMPTY_RESULT_SETTLE_S,
    DEFAULT_WAKEUP_INTERVAL_MS,
    DEFAULT_WAKEUP_RETRY_COUNT,
    SDK_BIN_DIR,
    FILE_INLINE_OUTPUT_MAX_BYTES,
    DEFAULT_QUERY_DEVICE_DELAY_S,
    DEFAULT_TEXT_RESULT_SETTLE_S,
    DEVICE_GATEWAY_ID,
    SESSION_DISCONNECTED_MESSAGE,
    resolve_sdk_bin_dir,
)
from .models import CloudCredentials, CommandResult, DeviceCredentials, ParsedPayload, ProgressCallback, TransferProgress


def _safe_log_text(value) -> str:
    text = str(value or "")
    return text.encode("utf-8", errors="backslashreplace").decode("utf-8")
from .protocol import (
    PAYLOAD_TYPE_JSON,
    build_auth_xml,
    build_system_log_xml,
    decode_secret_key,
    extract_printable_text,
    make_text_output,
    pack_message,
    parse_device_payload,
    unpack_message,
)
from .siot_client import (
    SdkLibraries,
    SiotError,
    TPSIOT_DeviceMessage,
    TPSIOT_EventCallback,
    TPSRTC_PeerEventCallback,
    TPSRTC_RecvDataCallback,
    TPSRTC_SendSDPCallback,
)


TPSIOT_ROLE_APP = 2
TPSIOT_PROTOCOL_TCP = 2
TPSIOT_TERMINAL_NORMAL = 0

TPSIOT_CONN_CLOSED = 0
TPSIOT_CONN_FAILED = 2
TPSIOT_CONN_HANDSHAKED = 4
TPSIOT_CONN_HANDSHAKED_FAILED = 5
TPSIOT_CONN_APP_RECEIVED_DATA = 10
TPSIOT_CONN_RECONNECT_THRESHOLD = 12

TPSIOT_FB_QUERY_DEVICE = 0x1
TPSIOT_FB_UNREACHABLE_DEVICE = 0x2

TPSRTC_NET_MODE_AUTO = 0
TPSRTC_PEER_EVENT_DATA_CHANNEL_CONNECTED = 1
TPSRTC_PEER_EVENT_DATA_CHANNEL_TIMEOUT = 2
TPSRTC_PEER_EVENT_DATA_CHANNEL_CLOSED = 3
TPSRTC_PEER_DATATYPE_MSG = 0
TPSRTC_FILE_STREAM = 0

TPSIOT_PROPERTY_ACCESS_ADDR = 0
TPSIOT_PROPERTY_ACCESS_PROTOCOL = 1
TPSIOT_PROPERTY_CLIENT_ID = 2
TPSIOT_PROPERTY_TOKEN = 4
TPSIOT_PROPERTY_KEY_INDEX = 5

TPSRTC_PROPERTY_ENDPOINT = 0
TPSRTC_PROPERTY_LOGLEVEL = 1
TPSRTC_PROPERTY_ASSIGN_RELAY_SERVER = 4
TPSRTC_PROPERTY_RELAY_TOKEN = 6
TPSRTC_PROPERTY_RELAY_KEY_INDEX = 7
TPSRTC_PROPERTY_ICE_GATHER_TIMEOUT = 8
TPSRTC_PROPERTY_P2P_TIMEOUT = 10
TPSRTC_PROPERTY_P2P_KEEPALIVE = 11
TPSRTC_PROPERTY_AUTO_TRANSPORT = 36

ERR_P2P_USER_NOT_AUTH = 8
HEARTBEAT_INTERVAL_S = 10.0
SIOT_PROBE_TIMEOUT_S = 40
SIOT_PROBE_STAGES = {
    "load": "加载 SDK",
    "startup": "初始化 SDK",
    "connect": "建立信令连接",
    "handshake": "等待信令握手",
    "query_send": "发送设备状态查询",
    "query_wait": "等待设备状态响应",
    "close": "关闭信令连接",
    "cleanup": "清理 SDK",
}
MAX_CLOUD_CREDENTIAL_REFRESH_RETRIES = 2
INTERACTIVE_COMMAND_START_TIMEOUT_MS = 5_000


class CloudCredentialRefreshRequired(SiotError):
    def __init__(self, stage: str, reason: str, message: str, user_message: str | None = None) -> None:
        super().__init__(message)
        self.stage = stage
        self.reason = reason
        self.user_message = user_message or message


def _build_heartbeat_xml() -> bytes:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<XML_TOPSEE>\n"
        '  <MESSAGE_HEADER Msg_type="TPS_HEARTBEAT_MESSAGE" Msg_code="CMD_HEARTBEAT" Msg_flag="0"/>\n'
        "  <MESSAGE_BODY></MESSAGE_BODY>\n"
        "</XML_TOPSEE>"
    )
    return xml.encode("utf-8")


def _describe_payload_error(payload: ParsedPayload) -> str:
    message_type = (payload.message_type or "").strip()
    msg_flag = (payload.msg_flag or "").strip()
    if not msg_flag or msg_flag == "0":
        return ""
    if msg_flag == str(ERR_P2P_USER_NOT_AUTH):
        return "设备认证已失效，请重新连接。"
    if message_type == "TPS_COMMON_MESSAGE" and msg_flag == "-100":
        return "设备交互会话已失效，已尝试自动重建。"
    if message_type:
        return f"{message_type} 返回错误，flag={msg_flag}"
    return f"设备返回错误，flag={msg_flag}"


def _http_post(url: str, data: str, headers: dict[str, str]) -> dict:
    body = data.encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(request, context=context, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _http_get(url: str, headers: dict[str, str]) -> dict:
    request = urllib.request.Request(url, headers=headers, method="GET")
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(request, context=context, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_cloud_credentials(username: str, password: str, force_refresh: bool = False, env: str = 'pro') -> CloudCredentials:
    from query_tool.utils.environment import cloud_endpoints, normalize_environment
    env = normalize_environment(env)
    login_url, access_url = cloud_endpoints(env)
    if not force_refresh:
        cached_credentials = load_cached_cloud_credentials(username, password, env=env)
        if cached_credentials is not None:
            logging.info("Using cached SIOT cloud credentials")
            return cached_credentials

    client_id = f"windows-siot-{uuid.uuid4().hex}"
    login_headers = {
        "Authorization": CLOUD_AUTH_BASIC,
        "Content-Type": "application/x-www-form-urlencoded",
        "Seetong-os": "and",
        "Seetong-Lang": "zh_CN",
        "Seetong-Phone-Brand": "windows",
        "Seetong-Phone-Type": "pc",
        "Seetong-App-Name": "seetong",
        "Seetong-App-Version": "1.4",
        "Seetong-Client-Id": client_id,
    }

    login_body = urllib.parse.urlencode(
        {
            "grant_type": "seetong_password",
            "username": username,
            "password": hashlib.md5(password.encode("utf-8")).hexdigest(),
        }
    )

    logging.info("Logging in to cloud platform...")
    login_response = _http_post(login_url, login_body, login_headers)
    if login_response.get("code") != 200:
        raise SiotError(f"cloud login failed: {login_response.get('msg', login_response)}")

    access_token = login_response["access_token"]
    access_headers = {
        "Seetong-Auth": f"bearer {access_token}",
        "Seetong-os": "and",
        "Seetong-Lang": "zh_CN",
        "Seetong-Phone-Brand": "windows",
        "Seetong-Phone-Type": "pc",
        "Seetong-App-Name": "seetong",
        "Seetong-App-Version": "1.4",
        "Seetong-Client-Id": client_id,
    }

    logging.info("Fetching SIOT access credentials...")
    access_response = _http_get(access_url, access_headers)
    if access_response.get("code") != 200:
        raise SiotError(f"cloud access-node fetch failed: {access_response.get('msg', access_response)}")

    data = access_response["data"]
    relay_nodes = ",".join(f"{item['relayNode']}:{item['netType']}" for item in data.get("relayNodes", []))
    vip_relay_nodes = ",".join(f"{item['relayNode']}:{item['netType']}" for item in data.get("vipRelayNodes", []))
    credentials = CloudCredentials(
        client_id=client_id,
        access_node=data.get("accessNode", ""),
        access_jwt_token=data.get("accessJwtToken", ""),
        relay_jwt_token=data.get("relayJwtToken", ""),
        relay_nodes=relay_nodes,
        vip_relay_nodes=vip_relay_nodes,
        jwt_key_version=int(data.get("signKeyVer", 0)),
        env=env,
    )
    save_cached_cloud_credentials(username, password, credentials, env=env)
    logging.info("SIOT credentials obtained successfully")
    logging.info("  Access node: %s", credentials.access_node)
    return credentials


@dataclass
class _CommandWaiter:
    command: str
    command_kind: str
    expects_file: bool = False
    progress_callback: Optional[ProgressCallback] = None
    responses: list[ParsedPayload] = field(default_factory=list)
    text_parts: list[str] = field(default_factory=list)
    file_chunks: dict[int, bytes | int] = field(default_factory=dict)
    download_stream: Optional[BinaryIO] = None
    filename: Optional[str] = None
    file_finished: bool = False
    file_end_offset: Optional[int] = None
    file_error: str = ""
    transport_error: str = ""
    has_error: bool = False
    packet_count: int = 0
    received_bytes: int = 0
    last_activity: float = field(default_factory=time.monotonic)
    last_progress: Optional[float] = None
    event: threading.Event = field(default_factory=threading.Event)
    _file_lock: threading.Lock = field(default_factory=threading.Lock)

    def feed(self, payload: ParsedPayload) -> None:
        if self.expects_file:
            with self._file_lock:
                if self.file_finished or self.file_error or self.transport_error:
                    return
                self.responses.append(
                    replace(payload, binary_payload=b"") if self.download_stream is not None and payload.binary_payload else payload
                )
                self._feed_file(payload)
                self.event.set()
            return

        self.responses.append(payload)
        self.last_activity = time.monotonic()

        if payload.filename:
            self.filename = payload.filename

        if payload.message_type == "SYSTEM_LOG_DATA" or (payload.data_len or 0) > 0:
            self.event.set()
            return

        text = extract_printable_text(payload).strip()
        if text:
            if not self.text_parts or self.text_parts[-1] != text:
                self.text_parts.append(text)
            if payload.msg_flag and payload.msg_flag != "0":
                self.has_error = True
            self.event.set()
            return

        if payload.msg_flag and payload.msg_flag != "0":
            self.has_error = True
            self.event.set()
            return

        self.event.set()

    def _feed_file(self, payload: ParsedPayload) -> None:
        text = extract_printable_text(payload).strip()
        if (payload.msg_flag and payload.msg_flag != "0") or "file fail" in text.lower():
            self.has_error = True
            self.file_error = text or _describe_payload_error(payload) or "设备返回文件下载失败"
            return

        data_len = payload.data_len
        offset = payload.start_pos
        if payload.message_type != "SYSTEM_LOG_DATA" and (data_len or 0) <= 0:
            return
        if data_len is None or data_len != len(payload.binary_payload):
            self.file_error = "文件数据包长度无效或数据不完整"
            return
        if payload.filename:
            self.filename = payload.filename

        if data_len == 0:
            if offset is not None and offset < 0:
                self.file_error = "文件结束包偏移无效"
                return
            self.file_end_offset = offset
            self.file_finished = True
            return

        if offset is None or offset < 0:
            self.file_error = "文件数据包缺少有效偏移"
            return
        existing = self.file_chunks.get(offset)
        try:
            if self.download_stream is not None:
                self.download_stream.seek(offset)
                if isinstance(existing, int):
                    existing = self.download_stream.read(existing)
                if existing is None:
                    if self.download_stream.write(payload.binary_payload) != data_len:
                        raise OSError("写入临时文件不完整")
                    self.file_chunks[offset] = data_len
            elif existing is None:
                self.file_chunks[offset] = payload.binary_payload
        except (OSError, OverflowError) as exc:
            self.file_error = f"写入下载临时文件失败：{exc}"
            return
        if existing is not None:
            if existing != payload.binary_payload:
                self.file_error = "相同偏移的文件数据包内容不一致"
            return
        self.received_bytes += data_len
        self.packet_count += 1
        self.last_progress = time.monotonic()
        self._notify_progress(offset, data_len)

    def set_transport_error(self, message: str) -> None:
        with self._file_lock:
            if not self.file_finished:
                self.transport_error = message
            self.event.set()

    def wait_for_file(self, timeout_ms: int) -> CommandResult:
        started_at = time.monotonic()
        timeout = timeout_ms / 1000.0
        while True:
            with self._file_lock:
                self.event.clear()
                if self.file_finished or self.file_error or self.transport_error:
                    break
                latest_activity = max(started_at, self.last_progress or started_at)
                remaining = latest_activity + timeout - time.monotonic()
                if remaining <= 0:
                    self.file_error = (
                        "下载超时：未收到文件结束包"
                        if self.file_chunks else "下载超时：设备未返回文件数据"
                    )
                    break
            self.event.wait(timeout=remaining)
        result = self.build_result()
        if result.success:
            self._notify_progress(result.received_bytes, 0, finished=True)
        return result

    def has_text(self) -> bool:
        return bool(self.text_parts)

    def has_ack_only(self) -> bool:
        return bool(self.responses) and not self.text_parts and not self.has_error

    def build_result(self) -> CommandResult:
        if self.expects_file:
            return self._build_file_result()

        if self.text_parts and not self.transport_error:
            text = "\n".join(self.text_parts)
            return CommandResult(
                command=self.command,
                command_kind=self.command_kind,
                success=not self.has_error,
                display_text=text,
                acknowledged=True,
                received_bytes=self.received_bytes,
                streamed_packets=self.packet_count,
                responses=self.responses,
            )

        if self.has_error or self.transport_error:
            return CommandResult(
                command=self.command,
                command_kind=self.command_kind,
                success=False,
                display_text=self.transport_error or self._build_error_text(),
                acknowledged=bool(self.responses),
                filename=self.filename,
                received_bytes=self.received_bytes,
                streamed_packets=self.packet_count,
                responses=self.responses,
            )

        return CommandResult(
            command=self.command,
            command_kind=self.command_kind,
            success=bool(self.responses) and not self.has_error,
            display_text="",
            acknowledged=bool(self.responses),
            filename=self.filename,
            received_bytes=self.received_bytes,
            streamed_packets=self.packet_count,
            responses=self.responses,
        )

    def _build_file_result(self) -> CommandResult:
        error = self.file_error or self.transport_error
        binary = b""
        if not error:
            if not self.file_finished:
                error = "下载未完成：未收到文件结束包"
            else:
                expected_offset = 0
                chunks = []
                for offset, chunk in sorted(self.file_chunks.items()):
                    if offset != expected_offset:
                        error = f"文件数据包偏移不连续：预期 {expected_offset}，收到 {offset}"
                        break
                    if isinstance(chunk, int):
                        expected_offset += chunk
                    else:
                        chunks.append(chunk)
                        expected_offset += len(chunk)
                # 非零结束偏移可用于核对总大小。未提供大小时，依赖结束包和连续的数据范围。
                if not error and self.file_end_offset and self.file_end_offset != expected_offset:
                    error = f"文件长度不符：结束包偏移 {self.file_end_offset}，收到 {expected_offset} 字节"
                if not error:
                    binary = b"".join(chunks)

        suppress_content = self.download_stream is not None or len(binary) > FILE_INLINE_OUTPUT_MAX_BYTES
        return CommandResult(
            command=self.command,
            command_kind=self.command_kind,
            success=not error,
            display_text=error or ("" if suppress_content else make_text_output(binary)),
            acknowledged=bool(self.responses),
            binary_payload=binary,
            filename=self.filename,
            received_bytes=self.received_bytes,
            streamed_packets=self.packet_count,
            content_suppressed=suppress_content,
            responses=self.responses,
        )

    def _build_error_text(self) -> str:
        for payload in reversed(self.responses):
            text = extract_printable_text(payload).strip()
            if text:
                return text
            fallback = _describe_payload_error(payload)
            if fallback:
                return fallback
        return "命令执行失败。"

    def _notify_progress(self, offset: int, chunk_size: int, finished: bool = False) -> None:
        if self.progress_callback is None:
            return
        try:
            self.progress_callback(
                TransferProgress(
                    command=self.command,
                    filename=self.filename or "",
                    start_pos=offset,
                    chunk_size=chunk_size,
                    received_bytes=self.received_bytes,
                    packet_index=self.packet_count,
                    finished=finished,
                )
            )
        except Exception:
            logging.exception("Progress callback failed for %s", self.command)


class DeviceSession:
    def __init__(
        self,
        cloud_username: str,
        cloud_password: str,
        prefetched_cloud_credentials: Optional[CloudCredentials] = None,
    ) -> None:
        self.sdk = SdkLibraries()
        self.lib = self.sdk.lib
        self.crypt = self.sdk.crypt
        self.device: Optional[DeviceCredentials] = None
        self.cloud_credentials: Optional[CloudCredentials] = None
        self.cloud_username = cloud_username
        self.cloud_password = cloud_password
        self._prefetched_cloud_credentials = prefetched_cloud_credentials

        self._siot_conn = None
        self._peer_conn = None

        self._signal_ready = threading.Event()
        self._status_ready = threading.Event()
        self._auth_ready = threading.Event()
        self._peer_ready = threading.Event()
        self.connection_lost = threading.Event()
        self._stop_event = threading.Event()
        self._state_lock = threading.RLock()

        self._signal_connected = False
        self._device_online = False
        self._device_unreachable = False
        self._device_is_4g = False
        self._authenticated = False
        self._peer_connected = False
        self._session_id = ""
        self._encrypt_method = 0
        self._secret_key = b""
        self._gateway_id = DEVICE_GATEWAY_ID
        self._gateway_id_4g = ""
        self._cloud_protocol = -1
        self._cloud_net_type = -1

        self._active_waiter: Optional[_CommandWaiter] = None
        self._waiter_lock = threading.Lock()
        self._stream_log_listener: Optional[Callable[[str], None]] = None
        self._stream_log_enabled = False
        self._interactive_command_ready = False
        self._interactive_command_keyword = ""

        self._heartbeat_thread: Optional[threading.Thread] = None
        self._status_callback: Optional[Callable[[str], None]] = None

        self._cb_siot_event = TPSIOT_EventCallback(self._on_siot_event)
        self._cb_peer_event = TPSRTC_PeerEventCallback(self._on_peer_event)
        self._cb_recv_data = TPSRTC_RecvDataCallback(self._on_peer_data)
        self._cb_send_sdp = TPSRTC_SendSDPCallback(self._on_send_sdp)

    def _load_cloud_credentials_for_connect(self, force_refresh: bool) -> CloudCredentials:
        env = getattr(getattr(self, 'device', None), 'env', 'pro')
        if not force_refresh and self._prefetched_cloud_credentials is not None and self._prefetched_cloud_credentials.env == env:
            credentials = self._prefetched_cloud_credentials
            self._prefetched_cloud_credentials = None
            logging.info("Using prefetched SIOT cloud credentials")
            return credentials
        return fetch_cloud_credentials(
            self.cloud_username,
            self.cloud_password,
            force_refresh=force_refresh,
            env=env,
        )

    def _query_device_wait_timeout(self) -> float:
        if self._current_gateway_id != DEVICE_GATEWAY_ID or self._device_online:
            return 0.0
        return DEFAULT_QUERY_DEVICE_DELAY_S

    def connect(self, device: DeviceCredentials, status_callback: Optional[Callable[[str], None]] = None) -> None:
        self.device = device
        self._status_callback = status_callback
        for retry_index in range(MAX_CLOUD_CREDENTIAL_REFRESH_RETRIES + 1):
            force_refresh = retry_index > 0
            try:
                self._connect_once(force_refresh=force_refresh)
                return
            except CloudCredentialRefreshRequired as exc:
                self.close()
                self.device = device
                self._status_callback = status_callback
                invalidate_cached_cloud_credentials(self.cloud_username, self.cloud_password, env=device.env)
                if retry_index >= MAX_CLOUD_CREDENTIAL_REFRESH_RETRIES:
                    raise SiotError(exc.user_message)
                logging.warning(
                    "Cloud credentials refresh retry %s/%s, stage=%s reason=%s message=%s",
                    retry_index + 1,
                    MAX_CLOUD_CREDENTIAL_REFRESH_RETRIES,
                    exc.stage,
                    exc.reason,
                    str(exc),
                )
                self._emit_status(
                    f"云凭证已刷新，正在进行第{retry_index + 1}次重试..."
                )
            except Exception:
                raise

    def _connect_once(self, force_refresh: bool) -> None:
        if self.device is None:
            raise SiotError("device credentials are missing")

        self.connection_lost.clear()
        self._stop_event.clear()
        self._gateway_id = DEVICE_GATEWAY_ID
        self._gateway_id_4g = ""
        self._cloud_protocol = -1
        self._cloud_net_type = -1
        self._device_online = False
        self._device_unreachable = False
        self._device_is_4g = False
        self._emit_status("正在检查设备状态...")
        self.cloud_credentials = self._load_cloud_credentials_for_connect(force_refresh)
        status = self._probe_device_status_via_siot_helper(self.cloud_credentials)
        self._apply_device_status(status)
        sleeping = self._is_device_sleeping(status)
        if self._is_device_offline(status) or (self.device.console_online is False and not sleeping):
            self._emit_status(f"设备：{self.device.sn}不在线")
            raise SiotError(f"设备：{self.device.sn}不在线")
        if sleeping:
            self._emit_status("设备休眠，正在唤醒...")
            self._prepare_device_via_siot_helper()
            self._emit_status("唤醒成功")
        self._emit_status("正在连接设备...")
        self._connect_signaling()
        self._query_device(wait_timeout=self._query_device_wait_timeout())
        self._authenticate_via_signaling()
        self._connect_peer()
        self._invalidate_interactive_command_session()
        self._start_heartbeat_loop()

    def _raise_cloud_refresh_required(
        self,
        stage: str,
        reason: str,
        message: str,
        user_message: str,
    ) -> None:
        raise CloudCredentialRefreshRequired(
            stage=stage,
            reason=reason,
            message=message,
            user_message=user_message,
        )

    def execute_command(
        self,
        command: str,
        timeout_ms: int = DEFAULT_COMMAND_TIMEOUT_MS,
        progress_callback: Optional[ProgressCallback] = None,
        stream_log_callback: Optional[Callable[[str], None]] = None,
        download_stream=None,
    ) -> CommandResult:
        command = command.strip()
        if not command:
            raise SiotError("empty command")
        if not (is_syscmd_family_command(command) or is_getsystemcfg_command(command) or is_startlogp2p_command(command)):
            return CommandResult(command=command, command_kind="ignored", success=False, display_text="")

        self._ensure_ready()
        if self._should_prepare_interactive_command(command):
            self._ensure_interactive_command_session(command)

        result = self._execute_p2p_command(
            command, timeout_ms, progress_callback, stream_log_callback,
            **({"download_stream": download_stream} if download_stream is not None else {}),
        )
        self._update_interactive_command_state(command, result)

        if self._should_retry_with_interactive_restart(command, result):
            logging.info("Interactive command session appears stale, retrying command after restart: %s", _safe_log_text(command))
            self._invalidate_interactive_command_session()
            self._ensure_ready()
            self._ensure_interactive_command_session(command)
            result = self._execute_p2p_command(command, timeout_ms, progress_callback, stream_log_callback)
            self._update_interactive_command_state(command, result)

        return result

    def _ensure_ready(self) -> None:
        if self.device is None or self.cloud_credentials is None:
            raise SiotError("device session is not initialized")
        if self.connection_lost.is_set() or not (
            self._signal_connected and self._authenticated and self._peer_connected
        ):
            raise SiotError(SESSION_DISCONNECTED_MESSAGE)

    @staticmethod
    def _is_interactive_start_command(command: str) -> bool:
        parts = command.strip().split(None, 1)
        if len(parts) != 2:
            return False
        keyword = parts[0]
        action = parts[1].strip().lower()
        return keyword in ("syscmd", "syscmdEx") and action == "start"

    def _should_prepare_interactive_command(self, command: str) -> bool:
        return is_syscmd_family_command(command) and not self._is_interactive_start_command(command)

    def _ensure_interactive_command_session(self, command: str) -> None:
        keyword = get_command_keyword(command)
        if keyword not in ("syscmd", "syscmdEx"):
            return
        if self._interactive_command_ready and self._interactive_command_keyword == keyword:
            return

        start_command = f"{keyword} start"
        logging.info("Initializing interactive command session via P2P: %s", start_command)
        init_result = self._execute_p2p_command(
            start_command,
            INTERACTIVE_COMMAND_START_TIMEOUT_MS,
            progress_callback=None,
            stream_log_callback=None,
        )
        self._update_interactive_command_state(start_command, init_result)
        if self._is_interactive_start_success(init_result):
            return

        message = (init_result.display_text or "").strip() or "初始化交互终端失败"
        raise SiotError(message)

    def _update_interactive_command_state(self, command: str, result: CommandResult) -> None:
        keyword = get_command_keyword(command)
        if keyword not in ("syscmd", "syscmdEx"):
            return
        if not self._is_interactive_start_command(command):
            if self._looks_like_interactive_session_lost(result):
                self._invalidate_interactive_command_session()
            return

        if self._is_interactive_start_success(result):
            self._interactive_command_keyword = keyword
            self._interactive_command_ready = True
        else:
            self._invalidate_interactive_command_session()

    def _should_retry_with_interactive_restart(self, command: str, result: CommandResult) -> bool:
        return self._should_prepare_interactive_command(command) and self._looks_like_interactive_session_lost(result)

    @staticmethod
    def _is_interactive_start_success(result: CommandResult) -> bool:
        return result.success or (
            not result.success
            and not result.acknowledged
            and not result.display_text
            and not result.responses
            and result.streamed_packets == 0
            and not result.binary_payload
        )

    @staticmethod
    def _looks_like_interactive_session_lost(result: CommandResult) -> bool:
        if result.success:
            return False
        if any(
            payload.message_type == "TPS_COMMON_MESSAGE" and payload.msg_flag == "-100"
            for payload in result.responses
        ):
            return True
        return not result.acknowledged and not (result.display_text or "").strip() and not result.responses

    def _invalidate_interactive_command_session(self) -> None:
        self._interactive_command_ready = False
        self._interactive_command_keyword = ""

    def _connect_signaling(self) -> None:
        if self.cloud_credentials is None:
            raise SiotError("cloud credentials are missing")

        with self._state_lock:
            if self._siot_conn and self._signal_connected:
                return
            if self._siot_conn and not self._signal_connected:
                try:
                    self.lib.TPSIOT_Close(self._siot_conn)
                finally:
                    self._siot_conn = None
            if self._peer_conn and not self._peer_connected:
                try:
                    self.lib.TPSRTC_DisconnectPeer(self._peer_conn)
                finally:
                    self._peer_conn = None
            self.lib.TPSRTC_Cleanup()

            self._signal_ready.clear()
            self._configure_rtc_properties(self.cloud_credentials)
            ret = self.lib.TPSRTC_Startup(None, None, None, 0, 0)
            if ret != 0:
                raise SiotError(f"TPSRTC_Startup failed: {ret}")

            self._configure_tpsiot_properties(self.cloud_credentials)
            logging.info("Connecting to signaling server: %s", self.cloud_credentials.access_node)
            self._siot_conn = self.lib.TPSIOT_Connect(
                TPSIOT_ROLE_APP,
                TPSIOT_PROTOCOL_TCP,
                TPSIOT_TERMINAL_NORMAL,
                self._cb_siot_event,
                None,
            )
            if not self._siot_conn:
                self.lib.TPSRTC_Cleanup()
                self._raise_cloud_refresh_required(
                    "signaling",
                    "connect_null",
                    "TPSIOT_Connect returned NULL",
                    "连接信令服务失败",
                )

        if not self._signal_ready.wait(15.0) or not self._signal_connected:
            self.close()
            self._raise_cloud_refresh_required(
                "signaling",
                "connect_timeout",
                "failed to connect signaling server",
                "连接信令服务失败",
            )

        ret = self.lib.TPSRTC_Init(None, self._cb_send_sdp, None, None, None)
        if ret != 0:
            self.close()
            raise SiotError(f"TPSRTC_Init failed: {ret}")

    def _configure_rtc_properties(self, credentials: CloudCredentials) -> None:
        self.lib.TPSRTC_SetProperties(TPSRTC_PROPERTY_ENDPOINT, credentials.client_id.encode("utf-8"))
        self.lib.TPSRTC_SetProperties(TPSRTC_PROPERTY_LOGLEVEL, b"off")
        if credentials.relay_jwt_token:
            self.lib.TPSRTC_SetProperties(TPSRTC_PROPERTY_RELAY_TOKEN, credentials.relay_jwt_token.encode("utf-8"))
            self.lib.TPSRTC_SetProperties(
                TPSRTC_PROPERTY_RELAY_KEY_INDEX,
                str(credentials.jwt_key_version).encode("utf-8"),
            )
        if credentials.relay_nodes:
            self.lib.TPSRTC_SetProperties(
                TPSRTC_PROPERTY_ASSIGN_RELAY_SERVER,
                credentials.relay_nodes.encode("utf-8"),
            )
        self.lib.TPSRTC_SetProperties(TPSRTC_PROPERTY_ICE_GATHER_TIMEOUT, b"1000")
        self.lib.TPSRTC_SetProperties(TPSRTC_PROPERTY_P2P_TIMEOUT, b"3000")
        self.lib.TPSRTC_SetProperties(TPSRTC_PROPERTY_P2P_KEEPALIVE, b"5000")
        self.lib.TPSRTC_SetProperties(TPSRTC_PROPERTY_AUTO_TRANSPORT, b"2")

    def _configure_tpsiot_properties(self, credentials: CloudCredentials) -> None:
        self.lib.TPSIOT_SetProperties(TPSIOT_PROPERTY_ACCESS_ADDR, credentials.access_node.encode("utf-8"))
        self.lib.TPSIOT_SetProperties(TPSIOT_PROPERTY_ACCESS_PROTOCOL, b"2")
        self.lib.TPSIOT_SetProperties(TPSIOT_PROPERTY_CLIENT_ID, credentials.client_id.encode("utf-8"))
        self.lib.TPSIOT_SetProperties(TPSIOT_PROPERTY_TOKEN, credentials.access_jwt_token.encode("utf-8"))
        self.lib.TPSIOT_SetProperties(
            TPSIOT_PROPERTY_KEY_INDEX,
            str(credentials.jwt_key_version).encode("utf-8"),
        )

    def _query_device(self, wait_timeout: float = DEFAULT_QUERY_DEVICE_DELAY_S) -> None:
        if not self._siot_conn or self.device is None:
            raise SiotError("signaling connection is not ready")
        self._status_ready.clear()
        logging.info("Querying device status for %s", self.device.sn)
        ret = self.lib.TPSIOT_AppSend(
            self._siot_conn,
            TPSIOT_PROTOCOL_TCP,
            self.device.sn.encode("utf-8"),
            DEVICE_GATEWAY_ID.encode("utf-8"),
            None,
            0,
            b"query_dev",
            0,
            TPSIOT_FB_QUERY_DEVICE,
        )
        if ret != 0:
            logging.warning("TPSIOT_AppSend(query_dev) failed: %s", ret)
        if wait_timeout > 0:
            self._status_ready.wait(wait_timeout)

    def _authenticate_via_signaling(self) -> None:
        if not self._siot_conn or self.device is None:
            raise SiotError("signaling connection is not ready")

        self._auth_ready.clear()
        if self._device_unreachable:
            raise SiotError(f"设备：{self.device.sn}不在线")
        auth_xml = build_auth_xml(self.device.password, self.device.sn, self.device.username, self.crypt)
        packed = pack_message(
            auth_xml,
            payload_type=0x01,
            encrypt=False,
            method=0,
            key=b"",
            crypt_lib=self.crypt,
        )
        buffer = ctypes.create_string_buffer(packed, len(packed))
        logging.info("Authenticating device %s via signaling", self.device.sn)
        ret = self.lib.TPSIOT_AppSend(
            self._siot_conn,
            TPSIOT_PROTOCOL_TCP,
            self.device.sn.encode("utf-8"),
            self._current_gateway_id.encode("utf-8"),
            ctypes.cast(buffer, ctypes.c_void_p),
            len(packed),
            b"",
            0,
            0,
        )
        if ret != 0:
            raise SiotError(f"failed to send auth message: {ret}")

        auth_ready = self._auth_ready.wait(10.0)
        if self._device_unreachable:
            raise SiotError(f"设备：{self.device.sn}不在线")
        if not auth_ready or not self._authenticated:
            raise SiotError("device authentication failed")

    def _connect_peer(self) -> None:
        if self.cloud_credentials is None or self.device is None:
            raise SiotError("session is not initialized")

        with self._state_lock:
            if self._peer_conn:
                self.lib.TPSRTC_DisconnectPeer(self._peer_conn)
                self._peer_conn = None
            self._peer_ready.clear()
            logging.info("Connecting P2P data channel for %s", self.device.sn)
            self._peer_conn = self.lib.TPSRTC_ConnectPeer(
                TPSRTC_NET_MODE_AUTO,
                self._cloud_net_type if self._cloud_net_type > 0 else 1,
                self.device.sn.encode("utf-8"),
                self._current_gateway_id.encode("utf-8"),
                self._cb_peer_event,
                self._cb_recv_data,
                self.cloud_credentials.vip_relay_nodes.encode("utf-8")
                if self.cloud_credentials.vip_relay_nodes
                else None,
                self.cloud_credentials.relay_jwt_token.encode("utf-8"),
                self.cloud_credentials.jwt_key_version,
                None,
                None,
                0,
                True,
                False,
            )
            if not self._peer_conn:
                self._raise_cloud_refresh_required(
                    "p2p",
                    "connect_null",
                    "TPSRTC_ConnectPeer returned NULL",
                    "建立P2P通道失败",
                )

        if not self._peer_ready.wait(20.0) or not self._peer_connected:
            self._raise_cloud_refresh_required(
                "p2p",
                "connect_timeout",
                "failed to establish P2P data channel",
                "建立P2P通道失败",
            )

    def _execute_p2p_command(
        self,
        command: str,
        timeout_ms: int,
        progress_callback: Optional[ProgressCallback],
        stream_log_callback: Optional[Callable[[str], None]],
        download_stream=None,
    ) -> CommandResult:
        if not self._peer_conn:
            raise SiotError("peer connection is not ready")

        xml = build_system_log_xml(command)
        packed = pack_message(
            xml,
            payload_type=0x01,
            encrypt=self._encrypt_method > 0 and bool(self._secret_key),
            method=self._encrypt_method,
            key=self._secret_key,
            crypt_lib=self.crypt,
        )
        send_buffer = ctypes.create_string_buffer(packed, len(packed))
        is_file_command = is_getsystemcfg_command(command)
        waiter = _CommandWaiter(
            command=command,
            command_kind="system_log",
            expects_file=is_file_command,
            progress_callback=progress_callback,
            download_stream=download_stream,
        )
        log_level = parse_startlogp2p_level(command)
        enable_stream_log = is_startlogp2p_command(command) and log_level is not None and log_level != 0
        disable_stream_log = is_startlogp2p_command(command) and log_level == 0

        with self._waiter_lock:
            self._active_waiter = waiter

        try:
            if self.connection_lost.is_set():
                raise SiotError(SESSION_DISCONNECTED_MESSAGE)
            logging.info("Executing device command via P2P: %s", _safe_log_text(command))
            ret = self.lib.TPSRTC_SendData(
                self._peer_conn,
                ctypes.cast(send_buffer, ctypes.c_void_p),
                len(packed),
                TPSRTC_FILE_STREAM,
                b"",
            )
            if ret != 0:
                raise SiotError(f"TPSRTC_SendData failed: {ret}")

            if is_file_command:
                result = waiter.wait_for_file(timeout_ms)
                if not result.success and not (waiter.file_finished or waiter.has_error):
                    # Late file packets could otherwise be received by the next transfer.
                    self._handle_disconnect(result.display_text)
                return result

            deadline = time.monotonic() + timeout_ms / 1000.0
            lowered = command.lower()

            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                waiter.event.wait(timeout=min(0.5, max(remaining, 0.0)))
                waiter.event.clear()

                if waiter.transport_error:
                    return waiter.build_result()

                if waiter.has_text():
                    settle_deadline = time.monotonic() + DEFAULT_TEXT_RESULT_SETTLE_S
                    while time.monotonic() < settle_deadline and not waiter.transport_error:
                        settle_remaining = settle_deadline - time.monotonic()
                        waiter.event.wait(timeout=min(0.1, max(settle_remaining, 0.0)))
                        waiter.event.clear()
                    result = waiter.build_result()
                    if enable_stream_log:
                        self._stream_log_listener = stream_log_callback
                        self._stream_log_enabled = True
                        result.keep_listening = True
                    elif disable_stream_log:
                        self._stream_log_listener = None
                        self._stream_log_enabled = False
                    return result

                if waiter.has_ack_only():
                    settle_s = DEFAULT_EMPTY_RESULT_SETTLE_S
                    if lowered == "syscmd start":
                        settle_s = DEFAULT_TEXT_RESULT_SETTLE_S
                    if time.monotonic() - waiter.last_activity >= settle_s:
                        return waiter.build_result()

                if lowered == "syscmd start" and waiter.responses:
                    result = waiter.build_result()
                    if enable_stream_log:
                        self._stream_log_listener = stream_log_callback
                        self._stream_log_enabled = True
                        result.keep_listening = True
                    elif disable_stream_log:
                        self._stream_log_listener = None
                        self._stream_log_enabled = False
                    return result

            result = waiter.build_result()
            if enable_stream_log:
                self._stream_log_listener = stream_log_callback
                self._stream_log_enabled = True
                result.keep_listening = True
            elif disable_stream_log:
                self._stream_log_listener = None
                self._stream_log_enabled = False
            return result
        finally:
            with self._waiter_lock:
                if self._active_waiter is waiter:
                    self._active_waiter = None

    def _handle_transport_packet(self, raw: bytes, source: str) -> None:
        payload_type = self._get_payload_type(raw)
        unpacked = unpack_message(
            raw,
            method=self._encrypt_method,
            key=self._secret_key,
            crypt_lib=self.crypt,
        )
        if unpacked is None:
            unpacked = raw

        if payload_type == PAYLOAD_TYPE_JSON:
            self._handle_json_payload(unpacked)
            return

        if self._looks_like_json(unpacked):
            self._handle_device_status_payload(unpacked)
            return

        if not self._looks_like_xml(unpacked):
            return

        parsed = parse_device_payload(unpacked)
        logging.info(
            "Received %s payload type=%s flag=%s source=%s",
            parsed.message_type,
            parsed.msg_code,
            parsed.msg_flag,
            source,
        )
        self._handle_xml_payload(parsed)

    def _handle_json_payload(self, payload: bytes) -> None:
        try:
            message = json.loads(payload.decode("utf-8"))
        except Exception:
            logging.debug("Ignoring invalid signaling JSON payload")
            return

        if not isinstance(message, dict):
            return

        if {"online", "online4g", "devGatewayId", "devGatewayId4g"} & message.keys():
            self._apply_device_status(message)
            return

        payload_type = int(message.get("type", 0))
        if payload_type not in (2, 3) or "value" not in message or not self._siot_conn:
            return

        body = json.dumps(message["value"]).encode("utf-8")
        if payload_type == 2:
            self.lib.TPSRTC_ParseAnswer(self._siot_conn, body, len(body))
        else:
            self.lib.TPSRTC_ParseCandidates(self._siot_conn, body, len(body))

    def _handle_device_status_payload(self, payload: bytes) -> None:
        try:
            message = json.loads(payload.decode("utf-8"))
        except Exception:
            return
        if isinstance(message, dict):
            self._apply_device_status(message)

    def _apply_device_status(self, message: dict) -> None:
        online = self._probe_status_value(message.get("online"))
        online4g = self._probe_status_value(message.get("online4g"))
        protocol = message.get("protocol")
        net_type = message.get("netType")
        dev_gateway_id = message.get("devGatewayId") or ""
        dev_gateway_id_4g = message.get("devGatewayId4g") or ""

        self._device_online = online is not None and online > 0
        self._device_is_4g = self._device_is_4g or bool(online4g and online4g > 0) or bool(dev_gateway_id_4g)
        if isinstance(protocol, int):
            self._cloud_protocol = protocol
        if isinstance(net_type, int):
            self._cloud_net_type = net_type
        if dev_gateway_id:
            self._gateway_id = dev_gateway_id
        if dev_gateway_id_4g:
            self._gateway_id_4g = dev_gateway_id_4g
        elif dev_gateway_id and not self._gateway_id_4g:
            self._gateway_id_4g = dev_gateway_id

        logging.info(
            "Device status: online=%s online4g=%s gateway=%s gateway4g=%s protocol=%s netType=%s",
            online,
            online4g,
            self._gateway_id,
            self._gateway_id_4g,
            self._cloud_protocol,
            self._cloud_net_type,
        )
        self._status_ready.set()

    def _handle_xml_payload(self, parsed: ParsedPayload) -> None:
        if parsed.message_type == "TPS_COMMON_MESSAGE":
            if parsed.msg_flag == str(ERR_P2P_USER_NOT_AUTH):
                logging.warning("Device reported auth expired")
                self._handle_disconnect("设备认证已失效")
                return
            with self._waiter_lock:
                waiter = self._active_waiter
            if waiter is not None:
                waiter.feed(parsed)
            return

        if parsed.message_type == "IOT_CAMERA_MESSAGE":
            return

        if parsed.message_type == "USER_AUTH_MESSAGE":
            self._handle_auth_response(parsed)
            return

        if parsed.message_type in ("SYSTEM_LOG_MESSAGE", "SYSTEM_LOG_DATA", "SYSTEM_CONTROL_MESSAGE"):
            with self._waiter_lock:
                waiter = self._active_waiter
            if waiter is not None:
                waiter.feed(parsed)
                return
            self._handle_stream_log_payload(parsed)

    def _handle_stream_log_payload(self, parsed: ParsedPayload) -> None:
        if not self._stream_log_enabled:
            return
        if parsed.message_type != "SYSTEM_LOG_MESSAGE":
            return
        text = extract_printable_text(parsed).strip()
        if not text:
            return
        listener = self._stream_log_listener
        if listener is None:
            return
        try:
            listener(text)
        except Exception:
            logging.exception("Stream log callback failed")

    def _handle_auth_response(self, parsed: ParsedPayload) -> None:
        if parsed.msg_flag and parsed.msg_flag != "0":
            logging.error("Authentication failed with flag=%s", parsed.msg_flag)
            self._authenticated = False
            self._auth_ready.set()
            return

        session_id = self._extract_attr(parsed.xml_text, "USER_AUTH_RESPONSE", "Sessionid")
        rand_key = self._extract_attr(parsed.xml_text, "USER_AUTH_RESPONSE", "RandKey")
        encrypt_version_text = self._extract_attr(parsed.xml_text, "ENCRYPT", "Version")
        remote_version = int(encrypt_version_text) if encrypt_version_text.isdigit() else 0

        self._session_id = session_id
        if hasattr(self.crypt, "TpsProtocolEncryptVersionNegotiate"):
            self._encrypt_method = self.crypt.TpsProtocolEncryptVersionNegotiate(remote_version)
        else:
            self._encrypt_method = remote_version
        self._secret_key = decode_secret_key(rand_key, self.device.sn, self.crypt) if rand_key and self.device else b""
        if not self._secret_key and rand_key:
            self._secret_key = rand_key.encode("latin-1", errors="ignore")
        self._authenticated = True
        logging.info(
            "Authentication successful, session_id=%s encrypt_method=%s",
            self._session_id,
            self._encrypt_method,
        )
        self._auth_ready.set()

    def _start_heartbeat_loop(self) -> None:
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            return
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name="siot-heartbeat",
            daemon=True,
        )
        self._heartbeat_thread.start()

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(HEARTBEAT_INTERVAL_S):
            try:
                self._send_heartbeat()
            except Exception as exc:  # pragma: no cover
                logging.warning("Heartbeat failed: %s", exc)

    def _send_heartbeat(self) -> None:
        if self._stop_event.is_set() or not self._siot_conn or not self._authenticated or self.device is None:
            return
        heartbeat_xml = _build_heartbeat_xml()
        packed = pack_message(
            heartbeat_xml,
            payload_type=0x01,
            encrypt=False,
            method=0,
            key=b"",
            crypt_lib=self.crypt,
        )
        buffer = ctypes.create_string_buffer(packed, len(packed))
        ret = self.lib.TPSIOT_AppSend(
            self._siot_conn,
            TPSIOT_PROTOCOL_TCP,
            self.device.sn.encode("utf-8"),
            self._current_gateway_id.encode("utf-8"),
            ctypes.cast(buffer, ctypes.c_void_p),
            len(packed),
            b"",
            0,
            0,
        )
        if ret == 0:
            logging.info("Heartbeat sent")
        else:
            logging.warning("TPSIOT_AppSend(heartbeat) failed: %s", ret)

    def _on_siot_event(self, conn, event, err_code, data_ptr, data_len, arg) -> None:
        if self._stop_event.is_set():
            return

        if event == TPSIOT_CONN_HANDSHAKED:
            self._signal_connected = True
            self._signal_ready.set()
            logging.info("Signaling handshake successful")
            return

        if event in (TPSIOT_CONN_HANDSHAKED_FAILED, TPSIOT_CONN_FAILED, TPSIOT_CONN_CLOSED):
            self._signal_connected = False
            self._handle_disconnect("设备信令连接已断开")
            self._signal_ready.set()
            logging.warning("Signaling event failed/closed: event=%s err=%s", event, err_code)
            return

        if event == TPSIOT_CONN_RECONNECT_THRESHOLD and self.cloud_credentials and self._siot_conn:
            logging.warning("Signaling reconnect threshold reached, refreshing access point")
            self._refresh_redirect_access()
            return

        if event != TPSIOT_CONN_APP_RECEIVED_DATA or not data_ptr:
            return

        message = ctypes.cast(data_ptr, ctypes.POINTER(TPSIOT_DeviceMessage)).contents
        if message.feedbackCode == TPSIOT_FB_UNREACHABLE_DEVICE:
            if self.device and message.deviceSN and message.deviceSN != self.device.sn.encode("utf-8"):
                return
            self._device_online = False
            if self._peer_connected:
                self._log_unreachable_signaling(keep_session=True)
                self._status_ready.set()
                return
            self._authenticated = False
            self._peer_connected = False
            self._device_unreachable = True
            self._log_unreachable_signaling(keep_session=False)
            self._status_ready.set()
            self._auth_ready.set()
            return
        if not message.buffer or message.len == 0:
            return
        raw = ctypes.string_at(message.buffer, message.len)
        if message.feedbackCode == TPSIOT_FB_QUERY_DEVICE:
            self._handle_device_status_payload(raw)
            return
        self._handle_transport_packet(raw, source="signaling")

    def _on_peer_event(self, conn, event, err_code, data_ptr, data_len, arg) -> None:
        if self._stop_event.is_set():
            return

        if event == TPSRTC_PEER_EVENT_DATA_CHANNEL_CONNECTED:
            self._peer_connected = True
            self._peer_ready.set()
            logging.info("P2P data channel connected")
            return

        if event in (TPSRTC_PEER_EVENT_DATA_CHANNEL_TIMEOUT, TPSRTC_PEER_EVENT_DATA_CHANNEL_CLOSED):
            self._handle_disconnect("P2P 数据通道已断开或超时")
            self._peer_ready.set()
            logging.warning("P2P data channel closed or timeout: event=%s err=%s", event, err_code)
            return

    def _on_peer_data(self, conn, stream_id, data_type, data_ptr, data_len, arg) -> None:
        if data_type != TPSRTC_PEER_DATATYPE_MSG or not data_ptr or data_len == 0:
            return
        raw = ctypes.string_at(data_ptr, data_len)
        self._handle_transport_packet(raw, source="p2p")

    def _on_send_sdp(self, sdp_type, sdp_ptr, sdp_len, peer_id, usr_routing, arg) -> None:
        if not self._siot_conn or not sdp_ptr or sdp_len == 0 or self.device is None:
            return
        sdp_text = ctypes.string_at(sdp_ptr, sdp_len)
        try:
            sdp_json = json.loads(sdp_text.decode("utf-8"))
        except Exception:
            return

        body = json.dumps({"type": int(sdp_type), "value": sdp_json}).encode("utf-8")
        packet = (
            (0x51589158).to_bytes(4, "little")
            + len(body).to_bytes(4, "little")
            + bytes([PAYLOAD_TYPE_JSON, 0, 0, 0])
            + body
        )
        buffer = ctypes.create_string_buffer(packet, len(packet))
        target_peer = peer_id.decode("utf-8") if peer_id else self.device.sn
        target_route = usr_routing.decode("utf-8") if usr_routing else self._current_gateway_id
        self.lib.TPSIOT_AppSend(
            self._siot_conn,
            TPSIOT_PROTOCOL_TCP,
            target_peer.encode("utf-8"),
            target_route.encode("utf-8"),
            ctypes.cast(buffer, ctypes.c_void_p),
            len(packet),
            b"",
            0,
            0,
        )

    @staticmethod
    def _get_payload_type(raw: bytes) -> int:
        if len(raw) < 9:
            return 0
        lead_code = int.from_bytes(raw[:4], "little")
        if lead_code not in (0x51589158, 0x52598157):
            return 0
        return raw[8]

    @staticmethod
    def _looks_like_xml(raw: bytes) -> bool:
        stripped = raw.lstrip()
        return stripped.startswith(b"<?xml") or b"<XML_TOPSEE>" in raw

    @staticmethod
    def _extract_attr(xml: str, element: str, attr: str) -> str:
        marker = f"<{element}"
        start = xml.find(marker)
        if start < 0:
            return ""
        end = xml.find(">", start)
        if end < 0:
            return ""
        segment = xml[start:end + 1]
        key = f'{attr}="'
        pos = segment.find(key)
        if pos < 0:
            return ""
        value_start = pos + len(key)
        value_end = segment.find('"', value_start)
        return segment[value_start:value_end] if value_end >= 0 else ""

    def _handle_disconnect(self, message: str) -> None:
        if self._peer_connected:
            self._stop_event.set()
            self.connection_lost.set()
        self._authenticated = False
        self._peer_connected = False
        self._invalidate_interactive_command_session()
        self._abort_active_command(message)

    def _abort_active_command(self, message: str) -> None:
        with self._waiter_lock:
            waiter = self._active_waiter
        if waiter is not None:
            if waiter.expects_file and not message.startswith("下载"):
                message = f"下载中断：{message}"
            waiter.set_transport_error(message)

    def close(self) -> None:
        self._stop_event.set()
        self._abort_active_command("设备连接已关闭")
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            self._heartbeat_thread.join()
        self._heartbeat_thread = None

        with self._waiter_lock:
            self._active_waiter = None

        if self._peer_conn:
            try:
                self.lib.TPSRTC_DisconnectPeer(self._peer_conn)
            except Exception:
                logging.exception("Could not disconnect the peer")
            finally:
                self._peer_conn = None

        if self._siot_conn:
            try:
                self.lib.TPSIOT_Close(self._siot_conn)
            except Exception:
                logging.exception("Could not close the signaling connection")
            finally:
                self._siot_conn = None

        self.lib.TPSRTC_Cleanup()
        self._signal_connected = False
        self._authenticated = False
        self._peer_connected = False
        self._invalidate_interactive_command_session()
        self._session_id = ""
        self._encrypt_method = 0
        self._secret_key = b""
        self._gateway_id = DEVICE_GATEWAY_ID
        self._gateway_id_4g = ""
        self._cloud_protocol = -1
        self._cloud_net_type = -1
        self._device_online = False
        self._device_is_4g = False
        self._status_callback = None
        self._stream_log_listener = None
        self._stream_log_enabled = False

    def __enter__(self) -> "DeviceSession":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def _current_gateway_id(self) -> str:
        if self._device_is_4g and self._gateway_id_4g:
            return self._gateway_id_4g
        return self._gateway_id or DEVICE_GATEWAY_ID

    def _build_prepare_params(self):
        if self.device is None or self.cloud_credentials is None:
            raise SiotError('device session is not initialized')
        credentials = self.cloud_credentials
        if credentials.env != self.device.env:
            raise SiotError('设备与调试节点所属平台不一致，已停止连接')
        return {
            'access_node': credentials.access_node,
            'access_token': credentials.access_jwt_token,
            'client_id': credentials.client_id,
            'key_version': credentials.jwt_key_version,
            'relay_token': credentials.relay_jwt_token,
            'relay_nodes': credentials.relay_nodes,
            'vip_relay_nodes': credentials.vip_relay_nodes,
            'gateway_id': self._current_gateway_id,
            "is_4g": True,
            "status_timeout_ms": 10_000,
            "login_timeout_ms": 30_000,
            "command_timeout_ms": DEFAULT_COMMAND_TIMEOUT_MS,
            "wakeup_interval_ms": DEFAULT_WAKEUP_INTERVAL_MS,
            "wakeup_retry_count": DEFAULT_WAKEUP_RETRY_COUNT,
            "debug": False,
        }

    def _prepare_device_via_siot_helper(self) -> None:
        params = self._build_prepare_params()
        logging.info("Preparing device via libsiot helper: %s", self.device.sn)
        command = build_internal_command(
            "--siot-helper-prepare",
            str(resolve_sdk_bin_dir(SDK_BIN_DIR)),
            json.dumps(params, separators=(",", ":")),
            self.device.sn,
            self.device.username,
            self.device.password,
        )
        # On Windows, the session runner's pending stdin read can block a child
        # that inherits that pipe. The prepare helper takes its arguments via argv.
        with tempfile.TemporaryFile() as output:
            try:
                process = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    timeout=90,
                )
            except subprocess.TimeoutExpired as exc:
                raise SiotError("wakeup helper timed out") from exc
            if process.returncode:
                output.seek(max(0, output.tell() - 16_384))
                helper_error = output.read().decode("utf-8", errors="replace").strip()
                raise SiotError(f"wakeup helper failed: {helper_error or process.returncode}")
        logging.info("libsiot prepare/login helper succeeded for %s", self.device.sn)

    def _probe_device_status_via_siot_helper(self, credentials: CloudCredentials) -> dict:
        if self.device is None:
            raise SiotError("device session is not initialized")

        logging.info("Probing device status via signaling helper: %s", self.device.sn)
        probe_params = {
            "access_node": credentials.access_node,
            "access_token": credentials.access_jwt_token,
            "client_id": credentials.client_id,
            "key_version": credentials.jwt_key_version,
            "sn": self.device.sn,
        }
        timed_out = False
        # Preserve flushed diagnostics if Windows kills a timed-out helper.
        with tempfile.TemporaryFile() as output:
            try:
                process = subprocess.run(
                    build_internal_command("--siot-helper-probe", str(resolve_sdk_bin_dir(SDK_BIN_DIR))),
                    input=json.dumps(probe_params).encode("utf-8"),
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    timeout=SIOT_PROBE_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                timed_out = True

            output.seek(0)
            lines = output.read().decode("utf-8", errors="replace").splitlines()

        stage = "启动探测进程"
        result = None
        for line in lines:
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            probe_stage = payload.get("probe_stage")
            if isinstance(probe_stage, str) and probe_stage in SIOT_PROBE_STAGES:
                stage = SIOT_PROBE_STAGES[probe_stage]
            elif "probe_error" in payload or "online" in payload or "online4g" in payload:
                result = payload

        if result is not None and "probe_error" in result:
            raise SiotError(str(result["probe_error"]))
        if timed_out:
            raise SiotError(f"设备状态探测超时（{stage}，{SIOT_PROBE_TIMEOUT_S} 秒）")
        if process.returncode != 0:
            raise SiotError(f"设备状态探测失败（{stage}，退出码 {process.returncode}）")
        if result is None:
            raise SiotError("探测进程未返回有效设备状态")
        return result

    @staticmethod
    def _probe_status_value(value) -> Optional[int]:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _is_device_sleeping(cls, status: dict) -> bool:
        online4g = cls._probe_status_value(status.get("online4g"))
        return cls._probe_status_value(status.get("online", 0)) == 0 and online4g is not None and online4g > 0

    @classmethod
    def _is_device_offline(cls, status: dict) -> bool:
        return cls._probe_status_value(status.get("online")) == 0 and cls._probe_status_value(status.get("online4g", 0)) == 0

    def _emit_status(self, message: str) -> None:
        if self._status_callback is None:
            return
        try:
            self._status_callback(message)
        except Exception:
            logging.exception("Status callback failed: %s", message)

    def _refresh_redirect_access(self) -> None:
        if not self._siot_conn:
            return
        try:
            self.cloud_credentials = fetch_cloud_credentials(
                self.cloud_username,
                self.cloud_password,
                force_refresh=True,
                env=self.device.env if self.device else 'pro',
            )
            ret = self.lib.TPSIOT_RedirectAccess(
                self._siot_conn,
                self.cloud_credentials.access_node.encode("utf-8"),
                self.cloud_credentials.access_jwt_token.encode("utf-8"),
                self.cloud_credentials.jwt_key_version,
            )
            if ret != 0:
                logging.warning("TPSIOT_RedirectAccess failed after refresh: %s", ret)
        except Exception as exc:
            logging.warning("Refresh redirect access failed: %s", exc)

    def _log_unreachable_signaling(self, keep_session: bool) -> None:
        if keep_session:
            return
        logging.warning("Device is unreachable via signaling")

    @staticmethod
    def _looks_like_json(raw: bytes) -> bool:
        stripped = raw.lstrip()
        return stripped.startswith(b"{") or stripped.startswith(b"[")
