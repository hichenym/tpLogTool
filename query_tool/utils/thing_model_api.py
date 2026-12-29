"""物模型能力判定与功能调用。"""
import json

from .config import load_supported_thing_model_models
from .device_query import (
    DEVICE_COMMAND_PATH,
    _build_auth_headers,
    _request_with_token,
    _resolve_auth_context,
    get_device_detail_for_command,
)
from .session_manager import session_manager


THING_MODEL_FEATURE = 0x8000
DEVICE_HEADER_PATH = '/api/seetong-siot-device/console/device/header'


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


def _normalize_model_name(model):
    return str(model or '').strip().upper()


def _model_name_from_response(data):
    if not isinstance(data, dict):
        return ''
    for field in ('productName', 'modelName', 'deviceModel', 'model'):
        model = _normalize_model_name(data.get(field))
        if model:
            return model
    file_version = str(data.get('fileVersion') or '').strip()
    if '-' in file_version:
        return _normalize_model_name(file_version.split('-', 1)[0])
    return ''


def resolve_configured_thing_model_support(sn, dev_id, token_or_query, host):
    """Classify the target by its exact model name in the settings allowlist."""
    token, current_host, query = _resolve_auth_context(token_or_query, host)
    resolved_id = str(dev_id or '').strip()
    cached_model = ''
    if query is not None and resolved_id:
        get_cached_model = getattr(query, 'get_cached_device_model', None)
        if callable(get_cached_model):
            cached_value = get_cached_model(sn)
            if isinstance(cached_value, str):
                cached_model = _normalize_model_name(cached_value)

    if cached_model:
        configured_models = {
            _normalize_model_name(item) for item in load_supported_thing_model_models()
        }
        return resolved_id, cached_model in configured_models

    resolved_id, detail = get_device_detail_for_command(sn, resolved_id, token_or_query, current_host)
    header = None
    header_error = None
    try:
        if query is not None:
            header = query.get_device_header(sn)
        else:
            header = _request_with_token(
                DEVICE_HEADER_PATH,
                token,
                current_host,
                params={'sn': str(sn or '').strip()},
            )
    except Exception as exc:
        header_error = exc

    header_data = (header or {}).get('data') if isinstance(header, dict) else None
    header_sn = ''
    if isinstance(header_data, dict):
        header_sn = str(
            header_data.get('devSN') or header_data.get('deviceSn') or header_data.get('sn') or ''
        ).strip()
    if header_sn and header_sn.upper() != str(sn or '').strip().upper():
        raise ValueError('设备型号信息的 SN 与指令目标不一致')

    model = _model_name_from_response(header_data) or _model_name_from_response(detail)
    if not model:
        message = '平台未返回有效的设备型号'
        if header_error:
            message = f'{message}：{header_error}'
        raise ValueError(message)

    if query is not None:
        cache_model = getattr(query, 'cache_device_model', None)
        if callable(cache_model):
            cache_model(sn, model)

    configured_models = {
        _normalize_model_name(item) for item in load_supported_thing_model_models()
    }
    return resolved_id, model in configured_models


def invoke_function(sn, module_code, code, params, *, token, host, timeout=10):
    """通过平台下发一条物模型功能指令。"""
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
