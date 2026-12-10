from __future__ import annotations

import threading
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Dict, Optional

from query_tool.utils.config import config_manager
from query_tool.utils.device_query import DeviceQuery
from query_tool.utils.environment import normalize_environment

if TYPE_CHECKING:
    from query_tool.utils.siot_debug.models import CloudCredentials


DEVICE_QUERY_TTL_S = 90 * 60
SEETONG_CLOUD_CACHE_TTL_S = 60 * 60

_cache_lock = threading.RLock()
_device_query_cache: Dict[tuple[str, str], dict] = {}
_cloud_credentials_cache: Dict[tuple[str, str], dict] = {}


def clear_environment_cache(env: str) -> None:
    env = normalize_environment(env)
    with _cache_lock:
        for cache in (_device_query_cache, _cloud_credentials_cache):
            for key in list(cache):
                if key[0] == env:
                    del cache[key]


def _account_key(env: str, username: str, password: str) -> tuple[str, str]:
    return normalize_environment(env), config_manager._build_scoped_key("runtime_account", env, username, password)


def _cloud_key(username: str, password: str, env: str = 'pro') -> tuple[str, str]:
    return normalize_environment(env), config_manager._build_scoped_key("runtime_cloud", env, username, password)


def get_shared_device_query(
    env: str,
    username: str,
    password: str,
    *,
    ttl_seconds: float = DEVICE_QUERY_TTL_S,
) -> DeviceQuery:
    """获取进程内共享的 DeviceQuery，避免各页面重复登录。"""
    key = _account_key(env, username, password)
    now = time.time()

    with _cache_lock:
        entry = _device_query_cache.get(key)
        if (
            entry
            and (now - entry["created_at"]) < ttl_seconds
            and not getattr(entry["query"], "init_error", None)
        ):
            return entry["query"]

    query = DeviceQuery(env, username, password)
    with _cache_lock:
        _device_query_cache[key] = {
            "query": query,
            "created_at": now,
        }
    return query


def load_cached_cloud_credentials(
    username: str,
    password: str,
    *,
    env: str = 'pro',
    ttl_seconds: float = SEETONG_CLOUD_CACHE_TTL_S,
) -> Optional["CloudCredentials"]:
    """优先从进程内，其次从注册表加载 Seetong 云凭证缓存。"""
    key = _cloud_key(username, password, env)
    now = time.time()

    with _cache_lock:
        entry = _cloud_credentials_cache.get(key)
        if entry and (now - entry["created_at"]) < ttl_seconds:
            return entry["credentials"]

    payload = config_manager.load_seetong_cloud_cache(username, password, ttl_seconds, env=env)
    if not payload:
        return None

    try:
        from query_tool.utils.siot_debug.models import CloudCredentials

        credentials = CloudCredentials(**payload)
        if credentials.env != env:
            config_manager.clear_seetong_cloud_cache(username, password, env=env)
            return None
    except Exception as exc:
        config_manager.clear_seetong_cloud_cache(username, password, env=env)
        return None

    with _cache_lock:
        _cloud_credentials_cache[key] = {
            "credentials": credentials,
            "created_at": now,
        }
    return credentials


def save_cached_cloud_credentials(username: str, password: str, credentials: "CloudCredentials", env: str = 'pro') -> None:
    """保存 Seetong 云凭证到进程内和注册表。"""
    key = _cloud_key(username, password, env)
    now = time.time()
    with _cache_lock:
        _cloud_credentials_cache[key] = {
            "credentials": credentials,
            "created_at": now,
        }
    config_manager.save_seetong_cloud_cache(username, password, asdict(credentials), env=env)


def invalidate_cached_cloud_credentials(username: str, password: str, env: str = 'pro') -> None:
    """清理 Seetong 云凭证缓存。"""
    key = _cloud_key(username, password, env)
    with _cache_lock:
        _cloud_credentials_cache.pop(key, None)
    config_manager.clear_seetong_cloud_cache(username, password, env=env)
