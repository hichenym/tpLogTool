import json
import os
import subprocess
import time
from concurrent.futures import CancelledError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict
from urllib.parse import urlencode
from uuid import UUID

import requests


# 本地验证时可填写默认值。每项留空时读取同名环境变量。
_NT_DEFAULTS = {
    "NT_TOKEN": "",
    "NT_DBID": "",
    "NT_CFID": "",
}

_API_URL = "https://api.notion.com/v1"
_API_VERSION = "2026-12-01"
_UPDATE_CONFIG_KEYS = frozenset({"methd", "check_interval", "version", "update_strategy", "show_change", "changelog",
                                 "show_model", "download_url", "file_size_bytes", "file_hash"})
_BEIJING_TIME = timezone(timedelta(hours=8))
MATCH_FIELDS = ("User", "Seetong", "Update")
_TEXT_FIELDS = (*MATCH_FIELDS, "Version")
_SUPPORTED_FIELD_TYPES = {
    "User": ("title", "rich_text"),
    "Seetong": ("rich_text",),
    "Update": ("rich_text",),
    "Version": ("rich_text",),
    "Count": ("number",),
    "Date": ("date", "rich_text"),
}


class _NotionTransportError(requests.RequestException):
    """A transport failure with the Notion operation attached to its message."""


def _wait_or_cancel(cancel_event, delay=0):
    if cancel_event is not None:
        if cancel_event.wait(delay):
            raise CancelledError()
    elif delay:
        time.sleep(delay)


def _windows_curl_request(session, method, url, *, cancel_event=None, **kwargs):
    request = requests.Request(
        method,
        url,
        headers=session.headers,
        params=kwargs.get("params"),
        json=kwargs.get("json"),
    )
    prepared = session.prepare_request(request)

    def config_value(value):
        return json.dumps(str(value), ensure_ascii=False)

    config = [f"url = {config_value(prepared.url)}", f"request = {config_value(method.upper())}"]
    for name, value in prepared.headers.items():
        if name.lower() not in {"host", "content-length", "accept-encoding"}:
            config.append(f"header = {config_value(f'{name}: {value}')}")
    if prepared.body:
        body = prepared.body.decode("utf-8") if isinstance(prepared.body, bytes) else prepared.body
        config.append(f"data-binary = {config_value(body)}")

    curl = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
    result = subprocess.run(
        [str(curl), "--disable", "--config", "-", "--silent", "--show-error",
         "--max-time", "20", "--proto", "=https", "--write-out", "\nHTTP_STATUS:%{http_code}"],
        input=("\n".join(config) + "\n").encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=22,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        raise requests.ConnectionError("Windows curl request failed")

    body, marker, status = result.stdout.rpartition(b"\nHTTP_STATUS:")
    if not marker:
        raise requests.RequestException("Windows curl returned no HTTP status")

    response = requests.Response()
    response.status_code = int(status)
    response._content = body
    response.url = prepared.url
    response.encoding = "utf-8"
    return response


def _request(session, method, path, *, read_only=False, retry_safe=False, cancel_event=None, **kwargs):
    last_error = None
    for attempt in range(3):
        _wait_or_cancel(cancel_event)
        try:
            if os.name == "nt":
                response = _windows_curl_request(
                    session, method, _API_URL + path, cancel_event=cancel_event, **kwargs
                )
            else:
                response = session.request(method, _API_URL + path, timeout=(3.05, 8), **kwargs)
        except (requests.ConnectionError, requests.Timeout, subprocess.SubprocessError, OSError, ValueError) as exc:
            last_error = exc
            if not (read_only or retry_safe):
                raise _NotionTransportError(
                    f"Notion {method.upper()} {path} failed ({type(exc).__name__})"
                ) from exc
            if attempt == 2:
                raise _NotionTransportError(
                    f"Notion {method.upper()} {path} failed ({type(last_error).__name__})"
                ) from last_error
            else:
                _wait_or_cancel(cancel_event, 2 ** attempt)
                continue

        if response.status_code not in (429, 529) or attempt == 2:
            break

        # 写入只在服务端明确限流时重试，避免重复新增或计数。
        try:
            delay = int(response.headers.get("Retry-After", ""))
        except ValueError:
            delay = 2 ** attempt
        if not 0 <= delay <= 10:
            break
        _wait_or_cancel(cancel_event, delay)

    response.raise_for_status()
    return response.json()


def _query_pages(session, source_path, query_filter, cancel_event=None):
    query = {"filter": query_filter, "result_type": "page"}
    params = {"filter_properties": [*MATCH_FIELDS, "Count"]}
    while True:
        result = _request(
            session, "POST", f"{source_path}/query", read_only=True, cancel_event=cancel_event,
            json=query, params=params,
        )
        yield from result["results"]
        if not result["has_more"]:
            return
        query = {**query, "start_cursor": result["next_cursor"]}


def _account_values(page, field_types):
    properties = page["properties"]
    return tuple(
        "".join(part["plain_text"] for part in properties[name][field_types[name]]).strip()
        for name in MATCH_FIELDS
    )


def _find_record(session, source_path, fields, field_types, cancel_event=None):
    expected = tuple(fields[name] for name in MATCH_FIELDS)
    exact_filters = []
    shared_value_filters = []
    for name, value in zip(MATCH_FIELDS, expected):
        condition = {"equals": value} if value else {"is_empty": True}
        field_filter = {"property": name, "rich_text": condition}
        exact_filters.append(field_filter)
        if value:
            shared_value_filters.append(field_filter)

    for page in _query_pages(session, source_path, {"and": exact_filters}, cancel_event):
        if _account_values(page, field_types) == expected:
            return page

    # 单个非空值的记录只有完全匹配，才可能与旧记录兼容。
    if len(shared_value_filters) < 2:
        return None

    compatible_page = None
    for page in _query_pages(session, source_path, {"or": shared_value_filters}, cancel_event):
        actual = _account_values(page, field_types)
        if not any(actual) or any(old and old != new for old, new in zip(actual, expected)):
            continue
        if compatible_page is not None and compatible_page["id"] != page["id"]:
            return None
        compatible_page = page
    return compatible_page


def _rich_text(value):
    return [{"type": "text", "text": {"content": value}}] if value else []


def _read_field_types(schema):
    field_types = {name: schema.get(name, {}).get("type") for name in _SUPPORTED_FIELD_TYPES}
    invalid = [name for name, allowed in _SUPPORTED_FIELD_TYPES.items() if field_types[name] not in allowed]
    if invalid:
        raise ValueError(f"同步字段缺失或类型不符：{', '.join(invalid)}")
    return field_types


def get_nt_connection(*, config: bool = False) -> tuple[str, str]:
    def setting(key: str) -> str:
        return _NT_DEFAULTS[key].strip() or os.getenv(key, "").strip()

    source_key = "NT_CFID" if config else "NT_DBID"
    return setting("NT_TOKEN"), setting(source_key)


def read_nt_update_config() -> Dict[str, str]:
    token, source_id = get_nt_connection(config=True)
    if not token or any(char.isspace() for char in token):
        return {}

    try:
        source_id = str(UUID(source_id))
    except ValueError:
        return {}

    params = urlencode({"filter_properties": ["key", "value"]}, doseq=True)
    url = f"{_API_URL}/data_sources/{source_id}/query?{params}"
    headers = {"Authorization": f"Bearer {token}", "Notion-Version": _API_VERSION}
    query = {"result_type": "page", "page_size": 100}
    try:
        try:
            with requests.Session() as session:
                response = session.post(url, headers=headers, json=query, timeout=(3.05, 6))
                response.raise_for_status()
                result = response.json()
        except requests.exceptions.SSLError:
            if os.name != "nt":
                raise
            result = _read_nt_config_with_windows_tls(url, headers, query)

        values = {}
        if result["has_more"]:
            return {}
        for page in result["results"]:
            props = page["properties"]
            key = "".join(part["plain_text"] for part in props["key"]["rich_text"]).strip().lower()
            if key not in _UPDATE_CONFIG_KEYS:
                continue
            if key in values:
                return {}
            values[key] = "".join(part["plain_text"] for part in props["value"]["rich_text"])
        return values
    except (requests.RequestException, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return {}


def _read_nt_config_with_windows_tls(url, headers, query):
    # 系统 curl 使用 Windows TLS，凭据通过标准输入传入。
    curl = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
    header_lines = [f"{name}: {value}" for name, value in headers.items()]
    header_lines.append("Content-Type: application/json")
    result = subprocess.run(
        [str(curl), "--disable", "--fail", "--silent", "--max-time", "8", "--proto", "=https",
         "--header", "@-", "--data", json.dumps(query), url],
        input=("\n".join(header_lines) + "\n").encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
        timeout=9, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return json.loads(result.stdout)


def sn_version_to_nt(token: str, data_source_id: str, fields: Dict[str, str], *, cancel_event=None) -> dict:
    data_source_id = str(UUID(data_source_id))
    source_path = f"/data_sources/{data_source_id}"
    with requests.Session() as session:
        session.headers.update({
            "Authorization": f"Bearer {token}",
            "Notion-Version": _API_VERSION,
        })
        schema = _request(session, "GET", source_path, read_only=True, cancel_event=cancel_event)["properties"]
        field_types = _read_field_types(schema)
        title_field = next(name for name, prop in schema.items() if prop["type"] == "title")
        record = _find_record(session, source_path, fields, field_types, cancel_event)
        old_count = record["properties"]["Count"]["number"] if record else 0
        properties = {name: {field_types[name]: _rich_text(fields[name])} for name in _TEXT_FIELDS}
        if title_field not in properties:
            title = next(fields[name] for name in MATCH_FIELDS if fields[name])
            properties[title_field] = {"title": _rich_text(title)}
        properties["Count"] = {"number": int(old_count or 0) + 1}
        sn_at = datetime.now(timezone.utc)
        if field_types["Date"] == "rich_text":
            date_text = sn_at.astimezone(_BEIJING_TIME).strftime("%Y-%m-%d %H:%M:%S")
            properties["Date"] = {"rich_text": _rich_text(date_text)}
        else:
            properties["Date"] = {"date": {"start": sn_at.isoformat(timespec="milliseconds")}}

        if record:
            return _request(
                session, "PATCH", f"/pages/{record['id']}", retry_safe=True,
                cancel_event=cancel_event, json={"properties": properties},
            )
        try:
            return _request(session, "POST", "/pages", cancel_event=cancel_event, json={
                "parent": {"data_source_id": data_source_id},
                "properties": properties,
            })
        except _NotionTransportError as create_error:
            try:
                created_record = _find_record(session, source_path, fields, field_types, cancel_event)
            except Exception:
                raise create_error
            if created_record is not None:
                return created_record
            raise
