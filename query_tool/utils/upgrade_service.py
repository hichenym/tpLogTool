from __future__ import annotations

import json

from .device_query import (
    DEVICE_COMMAND_PATH,
    DeviceQuery,
    PROTOCOL_MODULE_MISSING_MESSAGE,
    _build_auth_headers,
    command_dispatch_result,
    ensure_device_online_for_upgrade,
)
from .device_operation_events import device_operation_events
from .logger import logger
from .session_manager import SessionManager
from .thing_model_api import invoke_function, resolve_configured_thing_model_support


def query_device_version(device_query: DeviceQuery, dev_id: str) -> str:
    """Query the current firmware version of a device."""
    try:
        return (device_query.get_device_version(dev_id) or "").strip()
    except Exception as exc:
        logger.warning(f"查询设备版本失败 {dev_id}: {exc}")
        return ""


def send_upgrade_command(
    sn: str,
    device_identify: str,
    file_url: str,
    device_query: DeviceQuery | None = None,
    token: str | None = None,
    host: str | None = None,
    timeout: int = 10,
) -> tuple[str, str]:
    """Send the existing upgrade command and return (status, message)."""
    current_token = token or (device_query.token if device_query else None)
    current_host = host or (device_query.host if device_query else "console.seetong.com")

    if not current_token:
        return "failed", "缺少访问令牌"

    session = SessionManager().get_console_session(current_host, 'upgrade')
    url = f"https://{current_host}{DEVICE_COMMAND_PATH}"
    params_dict = {
        "device_identify": device_identify,
        "file_url": file_url,
    }
    payload = {
        "moduleCode": "default",
        "code": "upgrade",
        "params": json.dumps(params_dict),
        "sn": sn,
        "sourceType": "1",
    }

    response = session.post(
        url, json=payload, headers=_build_auth_headers(current_token), verify=False, timeout=timeout,
    )
    return command_dispatch_result(
        response, "升级命令已发送", sn=sn, device_query=device_query,
    )


def send_thing_model_upgrade(
    sn: str,
    device_identify: str,
    file_url: str,
    firmware_md5: str,
    *,
    token: str,
    host: str,
    timeout: int = 10,
    device_query: DeviceQuery | None = None,
) -> tuple[str, str]:
    """下发物模型 system/upgrade 功能指令。"""
    if not token:
        return "failed", "缺少访问令牌"

    file_url = file_url.strip()
    if not file_url or len(file_url.encode('utf-8')) >= 1024:
        return "failed", "物模型升级需要非空且小于 1024 字节的固件下载地址"

    params = {"file_url": file_url}
    if device_identify and device_identify.strip():
        params["device_identify"] = device_identify.strip()
    if firmware_md5 and firmware_md5.strip():
        params["md5"] = firmware_md5.strip()
    response = invoke_function(sn, "system", "upgrade", params, token=token, host=host, timeout=timeout)
    return command_dispatch_result(
        response, "升级命令已发送", sn=sn, device_query=device_query,
    )


def prepare_and_send_upgrade(
    sn: str,
    dev_id: str,
    device_identify: str,
    file_url: str,
    device_query: DeviceQuery | None = None,
    token: str | None = None,
    host: str | None = None,
    max_wake_times: int = 3,
    timeout: int = 10,
    operation_id: int | None = None,
) -> tuple[str, str]:
    """按原有升级协议检查在线状态并下发指令。"""
    return _prepare_upgrade(
        sn, dev_id, device_query, token, host, max_wake_times,
        lambda auth_token, console_host: send_upgrade_command(
            sn, device_identify, file_url, device_query=device_query,
            token=auth_token, host=console_host, timeout=timeout,
        ),
        operation_id=operation_id,
    )


def dispatch_firmware_upgrade(
    sn: str,
    dev_id: str,
    device_identify: str,
    file_url: str,
    device_query: DeviceQuery | None = None,
    token: str | None = None,
    host: str | None = None,
    max_wake_times: int = 3,
    timeout: int = 10,
    *,
    firmware_md5: str = "",
) -> tuple[str, str]:
    """根据设备详情，选择对应的升级协议。"""
    sn = str(sn or '').strip()
    auth_context = device_query if device_query is not None else token
    current_host = host or (device_query.host if device_query else "console.seetong.com")
    if not (device_query.token if device_query is not None else token):
        return "failed", "缺少访问令牌"

    operation_id = device_operation_events.begin(sn)

    try:
        dev_id, support = resolve_configured_thing_model_support(sn, dev_id, auth_context, current_host)
    except Exception as exc:
        message = f"无法查询设备型号：{exc}"
        logger.warning(f"升级设备 {sn} 失败：{message}")
        return _finish_upgrade(sn, operation_id, ("failed", message))

    if not support:
        legacy_result = prepare_and_send_upgrade(
            sn, dev_id, device_identify, file_url, device_query=device_query, token=token,
            host=current_host, max_wake_times=max_wake_times, timeout=timeout,
            operation_id=operation_id,
        )
        if legacy_result != ("failed", PROTOCOL_MODULE_MISSING_MESSAGE):
            return _finish_upgrade(sn, operation_id, legacy_result)

        current_token = device_query.token if device_query is not None else token
        try:
            device_operation_events.update(sn, operation_id, "下发中")
            result = send_thing_model_upgrade(
                sn, device_identify, file_url, firmware_md5,
                token=current_token, host=current_host, timeout=timeout,
                device_query=device_query,
            )
            return _finish_upgrade(sn, operation_id, result)
        except Exception as exc:
            logger.error(f"升级设备 {sn} 的物模型兜底下发失败：{exc}")
            return _finish_upgrade(sn, operation_id, ("failed", str(exc)))

    result = _prepare_upgrade(
        sn, dev_id, device_query, token, current_host, max_wake_times,
        lambda auth_token, console_host: send_thing_model_upgrade(
            sn, device_identify, file_url, firmware_md5,
            token=auth_token, host=console_host, timeout=timeout,
            device_query=device_query,
        ),
        operation_id=operation_id,
    )
    return _finish_upgrade(sn, operation_id, result)


def _prepare_upgrade(
    sn,
    dev_id,
    device_query,
    token,
    host,
    max_wake_times,
    send_command,
    operation_id=None,
):
    auth_context = device_query if device_query is not None else token
    current_host = host or (device_query.host if device_query else "console.seetong.com")
    can_upgrade, status, message = ensure_device_online_for_upgrade(
        dev_id,
        sn,
        auth_context,
        current_host,
        max_wake_times=max_wake_times,
        operation_id=operation_id,
    )
    if not can_upgrade:
        return status, message

    try:
        device_operation_events.update(sn, operation_id, "下发中")
        current_token = device_query.token if device_query is not None else token
        return send_command(current_token, current_host)
    except Exception as exc:
        logger.error(f"升级设备 {sn} 出错: {exc}")
        return "failed", str(exc)


def _finish_upgrade(sn, operation_id, result):
    device_operation_events.finish(sn, operation_id, result[0])
    return result

