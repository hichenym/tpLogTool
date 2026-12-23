"""
数据同步模块
"""

import logging
import time
from concurrent.futures import CancelledError
from threading import Event
from typing import Dict, Optional

from PyQt5.QtCore import QThread
from requests import HTTPError, RequestException

from query_tool.utils.internal_launch import _is_compiled_app
from query_tool.utils.nt_sn import MATCH_FIELDS, get_nt_connection, sn_version_to_nt


_logger = logging.getLogger("QueryTool.data_sn")
_SN_INTERVAL = 60
_last_sn_time = float("-inf")
_active_sn_thread = None
_pending_sn_request = None
_sn_stopping = False


def _warn_in_development(message, *args):
    if not _is_compiled_app():
        _logger.warning(message, *args)


def _normalize_sn_value(value) -> str:
    return str(value or "").strip()


def _load_account_snapshot() -> Dict[str, str]:
    from query_tool.utils.config import (
        get_account_config,
        get_firmware_account_config,
        get_seetong_account_config,
    )

    seetong_username, _ = get_seetong_account_config("pro")
    firmware_username, _ = get_firmware_account_config()
    _, device_username, _ = get_account_config("pro")
    return {
        "device_username": device_username,
        "seetong_username": seetong_username,
        "firmware_username": firmware_username,
    }


def _build_sn_fields(account_snapshot: Optional[Dict[str, str]] = None, version: str = "") -> Dict[str, str]:
    snapshot = _load_account_snapshot() if account_snapshot is None else account_snapshot

    if not version:
        from query_tool.version import get_version_string

        version = get_version_string()

    return {
        "User": _normalize_sn_value(snapshot.get("device_username")),
        "Seetong": _normalize_sn_value(snapshot.get("seetong_username")),
        "Update": _normalize_sn_value(snapshot.get("firmware_username")),
        "Version": _normalize_sn_value(version),
    }


def _has_account(fields: Dict[str, str]) -> bool:
    return any(_normalize_sn_value(fields.get(field)) for field in MATCH_FIELDS)


def _build_sn_request(account_snapshot: Optional[Dict[str, str]] = None, version: str = "", force: bool = False):
    fields = _build_sn_fields(account_snapshot=account_snapshot, version=version)
    return {
        "fields": fields,
        "force": bool(force),
    }


class _SnThread(QThread):
    def __init__(self, fields: Dict[str, str]):
        super().__init__()
        self.fields = dict(fields)
        self.cancel_event = Event()

    def run(self):
        try:
            token, data_source_id = get_nt_connection()
            if not token and not data_source_id:
                return
            if not token or not data_source_id:
                _warn_in_development("NT 同步需要同时设置 NT_TOKEN 和 NT_DBID")
                return
            sn_version_to_nt(token, data_source_id, self.fields, cancel_event=self.cancel_event)
        except CancelledError:
            pass
        except HTTPError as exc:
            if exc.response is not None:
                _warn_in_development("NT 同步失败（HTTP %s）", exc.response.status_code)
            else:
                _warn_in_development("NT 同步失败（HTTPError）")
        except RequestException as exc:
            _warn_in_development("NT sync request failed (%s)", str(exc) or type(exc).__name__)
        except Exception as exc:
            _warn_in_development("NT 同步失败（%s）", type(exc).__name__)


def _finish_sn_request():
    global _active_sn_thread, _pending_sn_request

    thread, _active_sn_thread = _active_sn_thread, None
    request, _pending_sn_request = _pending_sn_request, None
    thread.deleteLater()
    if request is not None and not _sn_stopping:
        _start_sn_request(request)


def _start_sn_request(request) -> bool:
    global _active_sn_thread, _last_sn_time

    thread = _SnThread(request["fields"])
    thread.finished.connect(_finish_sn_request)
    _active_sn_thread = thread
    try:
        thread.start()
    except Exception as exc:
        _active_sn_thread = None
        thread.deleteLater()
        _warn_in_development("NT 同步失败（%s）", type(exc).__name__)
        return False
    _last_sn_time = time.monotonic()
    return True


def stop_sn() -> bool:
    global _pending_sn_request, _sn_stopping

    _sn_stopping = True
    _pending_sn_request = None
    if _active_sn_thread is None:
        return True
    _active_sn_thread.cancel_event.set()
    return not _active_sn_thread.isRunning()


def sn_user_version(account_snapshot: Optional[Dict[str, str]] = None, version: str = "", force: bool = False):
    global _pending_sn_request

    try:
        if _sn_stopping:
            return
        request = _build_sn_request(account_snapshot=account_snapshot, version=version, force=force)
        if not _has_account(request["fields"]):
            return

        if _active_sn_thread is not None:
            if request["force"]:
                _pending_sn_request = request
            return

        if not request["force"] and time.monotonic() - _last_sn_time < _SN_INTERVAL:
            return

        _start_sn_request(request)
    except Exception:
        pass
