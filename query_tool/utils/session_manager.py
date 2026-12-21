"""
Session管理器
统一管理HTTP会话，复用连接，提高性能
"""
import time
from concurrent.futures import CancelledError
from contextlib import contextmanager
from contextvars import ContextVar

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from urllib3.util.timeout import Timeout
from threading import Lock
from .environment import console_host
from .logger import logger


_console_request_budget = ContextVar("console_request_budget", default=None)


class ConsoleRequestTimeout(TimeoutError):
    pass


@contextmanager
def console_request_budget(cancel_event, timeout):
    scope = _console_request_budget.set((cancel_event, time.monotonic() + timeout))
    try:
        check_console_request_budget()
        yield
        check_console_request_budget()
    finally:
        _console_request_budget.reset(scope)


def check_console_request_budget():
    budget = _console_request_budget.get()
    if budget is None:
        return None
    cancel_event, deadline = budget
    if cancel_event.is_set():
        raise CancelledError()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ConsoleRequestTimeout("查询设备资料超时")
    return remaining


def wait_for_console_retry(delay):
    remaining = check_console_request_budget()
    if remaining is None:
        time.sleep(delay)
    else:
        cancel_event, _ = _console_request_budget.get()
        cancel_event.wait(min(delay, remaining))
        check_console_request_budget()


@contextmanager
def console_request_lock(lock):
    remaining = check_console_request_budget()
    if remaining is None:
        with lock:
            yield
        return
    while not lock.acquire(timeout=min(remaining, 0.2)):
        remaining = check_console_request_budget()
    try:
        check_console_request_budget()
        yield
    finally:
        lock.release()


class _ConsoleRetry(Retry):
    def increment(self, *args, **kwargs):
        if check_console_request_budget() is not None:
            # 设备查询层负责重试，每次都会重新计算剩余时间。
            return Retry(total=0).increment(*args, **kwargs)
        return super().increment(*args, **kwargs)


class SessionManager:
    """Session管理器（单例）"""
    
    _instance = None
    _lock = Lock()
    
    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance
    
    def __init__(self):
        if hasattr(self, '_initialized'):
            return
        
        self._initialized = True
        self._sessions = {}
        self._sessions_lock = Lock()
        
        # 禁用SSL警告
        requests.packages.urllib3.disable_warnings()
    
    def get_session(self, key='default', max_retries=3, pool_connections=10, pool_maxsize=20):
        """
        获取或创建Session
        
        Args:
            key: Session标识
            max_retries: 最大重试次数
            pool_connections: 连接池大小
            pool_maxsize: 连接池最大连接数
        """
        with self._sessions_lock:
            if key not in self._sessions:
                session = requests.Session()
                
                retry_strategy = 0
                if max_retries:
                    retry_kwargs = {
                        "total": max_retries,
                        "backoff_factor": 1,
                        "status_forcelist": [429, 500, 502, 503, 504],
                    }
                    allowed_methods = ["HEAD", "GET", "PUT", "DELETE", "OPTIONS", "TRACE", "POST"]
                    try:
                        retry_strategy = _ConsoleRetry(allowed_methods=allowed_methods, **retry_kwargs)
                    except TypeError:
                        retry_strategy = _ConsoleRetry(method_whitelist=allowed_methods, **retry_kwargs)
                
                # 配置适配器 - 增加连接池大小以避免连接耗尽
                adapter = HTTPAdapter(
                    max_retries=retry_strategy,
                    pool_connections=pool_connections,
                    pool_maxsize=pool_maxsize,
                    pool_block=False  # 不阻塞，避免连接池满时的死锁
                )
                
                session.mount("http://", adapter)
                session.mount("https://", adapter)
                
                # 设置默认超时
                session.request = self._add_timeout(session.request)
                
                self._sessions[key] = session
                logger.debug(f"创建新Session: {key}")
            
            return self._sessions[key]
    
    def get_console_session(self, host, key):
        return self.get_session((host.lower(), key))

    def close_environment(self, env):
        host = console_host(env)
        with self._sessions_lock:
            for key in list(self._sessions):
                if isinstance(key, tuple) and key[0] == host:
                    self._close_session(key)

    def _add_timeout(self, request_func, default_timeout=10):
        """为请求添加默认超时"""
        def wrapper(*args, **kwargs):
            if 'timeout' not in kwargs:
                kwargs['timeout'] = default_timeout
            remaining = check_console_request_budget()
            if remaining is not None:
                kwargs['timeout'] = Timeout(total=remaining, connect=3.05, read=8)
            response = request_func(*args, **kwargs)
            try:
                check_console_request_budget()
            except (CancelledError, ConsoleRequestTimeout):
                response.close()
                raise
            return response
        return wrapper
    
    def close_session(self, key='default'):
        """关闭指定Session"""
        with self._sessions_lock:
            self._close_session(key)

    def _close_session(self, key):
        session = self._sessions.pop(key, None)
        if session is None:
            return
        try:
            session.close()
        except Exception as exc:
            logger.error(f"关闭Session失败 {key}: {exc}")
    
    def close_all(self):
        """关闭所有Session"""
        with self._sessions_lock:
            for key in list(self._sessions):
                self._close_session(key)
    
    def reset_session(self, key='default'):
        """重置指定Session（关闭并重新创建）"""
        self.close_session(key)
        # 下次调用 get_session 时会创建新的
        logger.debug(f"已重置Session: {key}")


# 全局Session管理器实例
session_manager = SessionManager()
