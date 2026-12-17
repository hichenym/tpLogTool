"""选择设备支持的端口映射调试协议并下发服务器地址。"""
from __future__ import annotations

import json
import re

from .device_query import DEVICE_COMMAND_PATH, command_dispatch_receipt
from .logger import logger
from .session_manager import session_manager
from .thing_model_api import invoke_function, resolve_thing_model_support


def normalize_server_ipv4(ip: str) -> str | None:
    """按点分十进制解析对话框输入，返回标准 IPv4 地址。"""
    if not isinstance(ip, str) or not re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}", ip):
        return None
    octets = [int(part) for part in ip.split(".")]
    if max(octets) > 255:
        return None
    return ".".join(str(octet) for octet in octets)


def is_valid_server_port(port: str) -> bool:
    if not isinstance(port, str) or not port.isascii() or not port.isdecimal():
        return False
    digits = port.lstrip("0")
    return 0 < len(digits) <= 5 and int(digits) <= 65535


def _send_legacy_port_mapping(device_query, sn, ip, port):
    session = session_manager.get_console_session(device_query.host, "port_mapping")
    payload = {
        "sn": sn,
        "moduleCode": "default",
        "code": "portmapDebug",
        "sourceType": "1",
        "params": json.dumps({"ip": ip, "port": port}),
    }
    return session.post(
        f"https://{device_query.host}{DEVICE_COMMAND_PATH}",
        json=payload, headers=device_query._build_auth_headers(), verify=False, timeout=10,
    )


def dispatch_port_mapping(device_query, sn, dev_id, ip, port):
    """返回下发状态、提示以及平台回执数据。"""
    if not device_query.token:
        return "failed", "缺少访问令牌", None
    normalized_ip = normalize_server_ipv4(ip)
    if normalized_ip is None:
        return "failed", "请输入有效的服务器 IPv4 地址", None
    if not is_valid_server_port(port):
        return "failed", "服务器端口须为 1 至 65535 的十进制字符串", None

    sn = str(sn or "").strip()
    try:
        _, support = resolve_thing_model_support(sn, dev_id, device_query, device_query.host)
    except Exception as exc:
        message = f"无法判定设备物模型能力：{exc}"
        logger.warning(f"设备 {sn} 端口穿透失败：{message}")
        return "failed", message, None

    try:
        if support:
            response = invoke_function(
                sn, "network", "portmapDebug", {"ip": normalized_ip, "port": port},
                token=device_query.token, host=device_query.host,
            )
        else:
            response = _send_legacy_port_mapping(device_query, sn, ip, port)
        status, message, data = command_dispatch_receipt(response, "端口穿透命令已发送")
        if support and isinstance(data, dict) and "result" in data:
            result = data["result"]
            if type(result) is not int:
                return "failed", "设备返回的端口映射处理结果无效", data
            if result != 0:
                return "failed", f"设备设置调试服务器失败（result={result}）", data
            message = "设备已设置端口映射调试服务器"
        return status, message, data
    except Exception as exc:
        logger.error(f"设备 {sn} 端口穿透命令下发失败：{exc}")
        return "failed", str(exc), None
