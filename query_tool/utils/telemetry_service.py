"""Thing-model telemetry queries for data collection."""

from decimal import Decimal, InvalidOperation

from .device_query import _build_auth_headers
from .logger import logger
from .session_manager import session_manager


TELEMETRY_LIST_PATH = '/api/seetong-siot-device/console/collect/telemetry/list'
TELEMETRY_SESSION_NAME = 'thing_model_telemetry'
DEFAULT_PAGE_SIZE = 100
MAX_PAGES = 10000


def _failure(message):
    return {'success': False, 'data': [], 'message': message}


def _parse_nonnegative_int(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _page_signature(records):
    parts = []
    for record in records:
        if not isinstance(record, dict):
            parts.append(repr(record))
            continue
        identity = record.get('msgId')
        if identity:
            parts.append(('msgId', str(identity)))
        else:
            parts.append(tuple(
                str(record.get(field, ''))
                for field in ('eventTime', 'receiveTime', 'attrCode', 'value')
            ))
    return tuple(parts)


def query_telemetry(sn, module_code, attr_code, start_time, end_time, *,
                    token, host, page_size=DEFAULT_PAGE_SIZE, timeout=30, max_pages=MAX_PAGES):
    if not token:
        return _failure('缺少访问令牌')
    if not all(isinstance(value, str) and value.strip() for value in (sn, module_code, attr_code)):
        return _failure('遥测查询缺少设备或属性标识')
    if type(page_size) is not int or page_size <= 0:
        return _failure('遥测分页大小无效')
    if type(max_pages) is not int or max_pages <= 0:
        return _failure('遥测分页上限无效')

    url = f'https://{host}{TELEMETRY_LIST_PATH}'
    headers = _build_auth_headers(token)
    session = session_manager.get_session((host.lower(), TELEMETRY_SESSION_NAME), max_retries=0)
    records = []
    fetched_count = 0
    page_signatures = set()

    for page_no in range(1, max_pages + 1):
        payload = {
            'sn': sn.strip(),
            'moduleCode': module_code.strip(),
            'attrCode': attr_code.strip(),
            'startTime': start_time,
            'endTime': end_time,
            'pageNo': page_no,
            'pageSize': page_size,
        }
        try:
            response = session.post(url, json=payload, headers=headers, verify=False, timeout=timeout)
            if response.status_code == 401:
                return _failure('token_expired')
            response.raise_for_status()
            result = response.json()
        except Exception as exc:
            logger.warning(f'查询物模型遥测失败 {sn}/{module_code}/{attr_code} 第 {page_no} 页: {exc}')
            return _failure(f'遥测查询失败: {exc}')

        if not isinstance(result, dict) or result.get('code') != 200 or result.get('success') is not True:
            message = (
                result.get('msg') or result.get('message') or '遥测查询失败'
            ) if isinstance(result, dict) else '遥测响应格式错误'
            return _failure(message)
        data = result.get('data')
        page_records = data.get('records') if isinstance(data, dict) else None
        if not isinstance(page_records, list):
            return _failure('遥测响应缺少记录列表')
        if not page_records:
            total = data.get('total')
            parsed_total = _parse_nonnegative_int(total)
            if total is not None and (parsed_total is None or fetched_count < parsed_total):
                return _failure('遥测分页结果不完整，平台提前返回空页')
            break

        signature = _page_signature(page_records)
        if signature in page_signatures:
            return _failure('遥测分页结果重复，已停止查询')
        page_signatures.add(signature)
        records.extend(page_records)
        fetched_count += len(page_records)

        total = data.get('total')
        parsed_total = _parse_nonnegative_int(total) if total is not None else None
        if total is not None:
            if parsed_total is None:
                return _failure('遥测响应中的记录总数无效')
            if fetched_count >= parsed_total:
                break
        else:
            reported_size = _parse_nonnegative_int(data.get('size'))
            expected_size = reported_size if reported_size is not None and reported_size > 0 else page_size
            if len(page_records) < expected_size:
                break
    else:
        return _failure('遥测分页数量超过上限')

    return {'success': True, 'data': records, 'message': f'查询成功，共 {len(records)} 条记录'}


def _parse_battery_value(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def query_battery_telemetry(sn, start_time, end_time, *, token, host, **options):
    result = query_telemetry(
        sn, 'power', 'batteryPercent', start_time, end_time,
        token=token, host=host, **options,
    )
    if not result['success']:
        return result

    samples = []
    skipped = 0
    for record in result['data']:
        event_time = record.get('eventTime') if isinstance(record, dict) else None
        battery = _parse_battery_value(record.get('value')) if isinstance(record, dict) else None
        if not isinstance(event_time, str) or not event_time.strip() or battery is None:
            skipped += 1
            continue
        samples.append({'time': event_time, 'battery': battery})
    if skipped:
        logger.warning(f'设备 {sn} 遥测电量有 {skipped} 条记录缺少有效时间或数值，已跳过')
    return {'success': True, 'data': samples, 'message': f'查询成功，共 {len(samples)} 条记录'}
