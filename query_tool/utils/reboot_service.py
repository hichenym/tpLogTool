"""按设备能力下发重启命令。"""
import json

from .device_query import DEVICE_COMMAND_PATH, command_dispatch_result
from .logger import logger
from .thing_model_api import invoke_function, resolve_thing_model_support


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

    try:
        sn = str(sn or "").strip()
        if not sn:
            if not dev_id:
                return "failed", "缺少设备 SN 和设备 ID"
            info = device_query.get_device_info(dev_id=dev_id)
            records = ((info or {}).get("data") or {}).get("records") or []
            if not records:
                return "failed", "未找到设备信息"
            sn = str(records[0].get("devSN") or "").strip()
        _, support = resolve_thing_model_support(sn, dev_id, device_query, device_query.host)
    except Exception as exc:
        message = f"无法判定设备物模型能力：{exc}"
        logger.warning(f"重启设备 {sn or dev_id} 失败：{message}")
        return "failed", message

    try:
        if support:
            response = invoke_function(
                sn, "system", "reboot", {"reboot_time": reboot_time},
                token=device_query.token, host=device_query.host,
            )
        else:
            response = _send_legacy_reboot(device_query, sn, reboot_time)
        return command_dispatch_result(response, "重启命令已发送")
    except Exception as exc:
        logger.error(f"发送设备 {sn} 的重启命令失败：{exc}")
        return "failed", str(exc)
