"""按设备能力下发重启命令。"""
import json

from .device_query import (
    DEVICE_COMMAND_PATH,
    PROTOCOL_MODULE_MISSING_MESSAGE,
    command_dispatch_result,
    ensure_device_online_for_upgrade,
)
from .device_operation_events import device_operation_events
from .logger import logger
from .thing_model_api import invoke_function, resolve_configured_thing_model_support


def _send_legacy_reboot(device_query, sn, reboot_time):
    payload = {
        "sn": sn,
        "sourceType": "1",
        "moduleCode": "default",
        "code": "reboot",
        "params": json.dumps({"reboot_time": reboot_time}),
    }
    return device_query.session.post(
        f"https://{device_query.host}{DEVICE_COMMAND_PATH}",
        json=payload, headers=device_query._build_auth_headers(), verify=False, timeout=10,
    )


def dispatch_reboot(device_query, dev_id, reboot_time, *, sn=None):
    if not device_query.token:
        return "failed", "缺少访问令牌"
    if reboot_time not in ("now", "after_five_minute"):
        return "failed", "无效的重启时间"

    sn = str(sn or "").strip()
    operation_id = None

    try:
        if not sn:
            if not dev_id:
                return "failed", "缺少设备 SN 和设备 ID"
            info = device_query.get_device_info(dev_id=dev_id)
            records = ((info or {}).get("data") or {}).get("records") or []
            if not records:
                return "failed", "未找到设备信息"
            sn = str(records[0].get("devSN") or "").strip()
        operation_id = device_operation_events.begin(sn)
        _, support = resolve_configured_thing_model_support(sn, dev_id, device_query, device_query.host)
    except Exception as exc:
        message = f"无法查询设备型号：{exc}"
        logger.warning(f"重启设备 {sn or dev_id} 失败：{message}")
        if operation_id is not None:
            return _finish_reboot(sn, operation_id, ("failed", message))
        return "failed", message

    can_reboot, status, message = ensure_device_online_for_upgrade(
        dev_id, sn, device_query, device_query.host, operation_id=operation_id,
    )
    if not can_reboot:
        return _finish_reboot(sn, operation_id, (status, message))

    try:
        if not support:
            device_operation_events.update(sn, operation_id, "下发中")
            legacy_response = _send_legacy_reboot(device_query, sn, reboot_time)
            status, message = command_dispatch_result(
                legacy_response, "重启命令已发送", sn=sn, device_query=device_query,
            )
            if message != PROTOCOL_MODULE_MISSING_MESSAGE:
                return _finish_reboot(sn, operation_id, (status, message))

        device_operation_events.update(sn, operation_id, "下发中")
        response = invoke_function(
            sn, "system", "reboot", {"reboot_time": reboot_time},
            token=device_query.token, host=device_query.host,
        )
        result = command_dispatch_result(
            response, "重启命令已发送", sn=sn, device_query=device_query,
        )
        return _finish_reboot(sn, operation_id, result)
    except Exception as exc:
        logger.error(f"发送设备 {sn} 的重启命令失败：{exc}")
        return _finish_reboot(sn, operation_id, ("failed", str(exc)))


def _finish_reboot(sn, operation_id, result):
    device_operation_events.finish(sn, operation_id, result[0])
    return result
