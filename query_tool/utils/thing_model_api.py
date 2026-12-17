"""物模型能力判定与功能调用。"""
import json
from functools import cache
from pathlib import Path

from .device_query import DEVICE_COMMAND_PATH, _build_auth_headers, get_device_detail_for_command
from .session_manager import session_manager


THING_MODEL_FEATURE = 0x8000
PROTOCOL_PATH = Path(__file__).resolve().parents[2] / 'resources' / 'protocols' / 'thing_model_protocols-full.json'


def supports_thing_model(feature: object) -> bool | None:
    """读取设备详情中的十进制能力位，无法解析时返回 None。"""
    if isinstance(feature, str):
        feature = feature.strip()
        if not feature.isascii() or not feature.isdecimal():
            return None
        try:
            feature = int(feature, 10)
        except ValueError:
            return None
    if type(feature) is not int or feature < 0:
        return None
    return bool(feature & THING_MODEL_FEATURE)


def resolve_thing_model_support(sn, dev_id, token_or_query, host):
    """返回已核对的设备 ID 和物模型能力，无法判定时由调用方报告错误。"""
    resolved_id, detail = get_device_detail_for_command(sn, dev_id, token_or_query, host)
    support = supports_thing_model(detail.get("feature"))
    if support is None:
        raise ValueError("设备详情缺少有效的 feature")
    return resolved_id, support


@cache
def _function_inputs() -> dict[tuple[str, str], frozenset[str]]:
    with PROTOCOL_PATH.open(encoding='utf-8-sig') as protocol_file:
        protocol = json.load(protocol_file)
    return {
        (module['code'], function['code']): frozenset(field['code'] for field in function.get('inputData') or ())
        for module in protocol['modules']
        for function in module.get('functions') or ()
    }


def invoke_function(sn, module_code, code, params, *, token, host, timeout=10):
    """按协议检查入参并通过平台下发一条物模型功能指令。"""
    inputs = _function_inputs().get((module_code, code))
    if inputs is None:
        raise ValueError(f'物模型协议未定义功能 {module_code}/{code}')
    unexpected = params.keys() - inputs
    if unexpected:
        raise ValueError(f'物模型功能 {module_code}/{code} 不支持参数：{", ".join(sorted(unexpected))}')

    payload = {
        'sn': sn,
        'sourceType': '1',
        'moduleCode': module_code,
        'code': code,
        'params': json.dumps(params, ensure_ascii=False),
    }
    # 指令可能已经受理，超时或错误响应时避免自动重复下发。
    session = session_manager.get_session((host.lower(), 'thing_model_command'), max_retries=0)
    return session.post(
        f'https://{host}{DEVICE_COMMAND_PATH}',
        json=payload,
        headers=_build_auth_headers(token),
        verify=False,
        timeout=timeout,
    )
