"""
自动更新检查模块
"""
import re
import requests
import threading
from time import monotonic
from urllib.parse import urlsplit
import shutil
from pathlib import Path
from typing import Optional, Tuple, Dict, Any

from .nt_sn import read_nt_update_config

def _flag_is_true(value: Any, default: bool = False) -> bool:
    """Only bool True or string 'true' should be treated as enabled."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value is True
    return str(value).strip().lower() == "true"


def _normalize_update_strategy(value: Any, default: str = "prompt") -> str:
    """Normalize update strategy and fallback to auto for invalid values."""
    if value is None:
        return default

    normalized = str(value).strip().lower()
    valid_values = {"manual", "prompt", "silent", "auto"}
    if normalized in valid_values:
        return normalized
    return "auto"


class VersionInfo:
    """版本信息"""
    
    def __init__(self, data: Dict[str, Any]):
        self.version = data.get('version', '')
        self.build_date = data.get('build_date', '')
        self.download_url = data.get('download_url', '')
        self.file_size_mb = data.get('file_size_mb', 0)
        self.file_size_bytes = data.get('file_size_bytes', 0)
        self.file_hash = data.get('file_hash', '')
        self.hash_algorithm = data.get('hash_algorithm', 'sha256')
        self.checksum_url = data.get('checksum_url', '')
        self.release_notes_url = data.get('release_notes_url', '')
        self.update_strategy = _normalize_update_strategy(
            data.get('update_strategy'),
            default='prompt',
        )
        self.show_change = _flag_is_true(data.get('show_change'), default=True)
        # 兼容远程返回的 changelog 可能为字符串或列表。
        # 需要保证 self.changelog 为字符串列表，UI 侧按条目展示。
        changelog = data.get('changelog', [])
        if isinstance(changelog, str):
            # 按行拆分，忽略空行并去除首尾空白
            lines = [line.strip() for line in changelog.splitlines()]
            self.changelog = [ln for ln in lines if ln]
        elif isinstance(changelog, list):
            # 确保每个元素为字符串，去除空元素并做 strip
            processed = []
            for item in changelog:
                try:
                    s = str(item).strip()
                    if s:
                        processed.append(s)
                except Exception:
                    continue
            self.changelog = processed
        else:
            # 兜底：将其转换为字符串并按行拆分
            try:
                s = str(changelog)
                lines = [line.strip() for line in s.splitlines()]
                self.changelog = [ln for ln in lines if ln]
            except Exception:
                self.changelog = []
    
    def __str__(self):
        return f"V{self.version} ({self.build_date})"


class UpdateChecker:
    """更新检查器"""
    
    # GitHub Raw URL
    VERSION_URL = "https://raw.githubusercontent.com/hichenym/tpLogTool/main/version.json"
    
    # 仅用于清理历史版本留下的磁盘缓存；新版本绝不创建该目录或文件。
    LEGACY_CACHE_DIR = Path.home() / '.TPQueryTool' / 'update'
    LEGACY_CACHE_FILE = LEGACY_CACHE_DIR / 'version_cache.json'
    
    DEFAULT_INTERVAL_MS = 6 * 60 * 60 * 1000
    _memory_cache_data: Optional[Dict[str, Any]] = None
    _memory_cache_at: Optional[float] = None
    _memory_cache_lock = threading.Lock()
    
    def __init__(self, current_version: str):
        """
        初始化更新检查器
        
        Args:
            current_version: 当前版本号，如 "3.1.0"
        """
        self.current_version = current_version
        self.clear_legacy_cache()

    @classmethod
    def clear_legacy_cache(cls):
        """删除旧版落盘更新缓存，避免在用户目录留下更新信息。"""
        try:
            shutil.rmtree(cls.LEGACY_CACHE_DIR, ignore_errors=True)
        except Exception:
            pass
    
    def _compare_version(self, version1: str, version2: str) -> int:
        """
        比较两个版本号
        
        Args:
            version1: 版本号1
            version2: 版本号2
        
        Returns:
            int: 1 表示 version1 > version2
                 0 表示 version1 == version2
                -1 表示 version1 < version2
        """
        try:
            v1_parts = [int(x) for x in version1.split('.')]
            v2_parts = [int(x) for x in version2.split('.')]
            
            # 补齐长度
            while len(v1_parts) < 3:
                v1_parts.append(0)
            while len(v2_parts) < 3:
                v2_parts.append(0)
            
            for i in range(3):
                if v1_parts[i] > v2_parts[i]:
                    return 1
                elif v1_parts[i] < v2_parts[i]:
                    return -1
            
            return 0
        except Exception:
            return 0
    
    def _fetch_version_info(self, *, fresh=False) -> Optional[VersionInfo]:
        """
        从远程获取版本信息
        
        Returns:
            VersionInfo: 版本信息，失败返回 None
        """
        # 只使用 GitHub Raw URL
        url = self.VERSION_URL
        
        try:
            headers = {'User-Agent': 'TPQueryTool/3.1.0'}
            if fresh:
                headers['Cache-Control'] = 'no-cache'
            response = requests.get(url, timeout=10, headers=headers)
            response.raise_for_status()
            
            data = response.json()
            version_info = VersionInfo(data)

            # 仅缓存到当前进程内存，绝不写入用户目录。
            self._save_cache(data)
            
            return version_info
            
        except Exception:
            # 仓库不可访问或响应异常时静默失效，不影响主程序。
            return None
    
    def _get_version_info_with_cache(self) -> Optional[VersionInfo]:
        """
        获取版本信息（优先使用缓存）
        
        Returns:
            VersionInfo: 版本信息，失败返回 None
        """
        # 优先使用当前进程内存中的版本信息。
        cached_info = self._load_cache()
        if cached_info:
            return cached_info
        return self._fetch_version_info()
    
    def _save_cache(self, data: Dict[str, Any]):
        """保存到进程内存。"""
        with self._memory_cache_lock:
            type(self)._memory_cache_data = dict(data)
            type(self)._memory_cache_at = monotonic()

    @staticmethod
    def _parse_interval_ms(value):
        """0 表示关闭定时检查，None 表示本次没有可用的间隔。"""
        raw = str(value).strip()
        if not re.fullmatch(r'(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)', raw):
            return None
        if not raw.strip('0.'):
            return 0
        milliseconds = float(raw) * 3_600_000
        if milliseconds < 5 * 60_000:
            return 60_000
        # Qt5 定时器使用有符号 32 位毫秒数。
        if milliseconds > 2_147_483_647:
            return None
        return round(milliseconds)

    @classmethod
    def check_interval_ms(cls):
        interval = cls._parse_interval_ms((cls._session_config or {}).get('check_interval'))
        return cls.DEFAULT_INTERVAL_MS if interval is None else interval

    @classmethod
    def _cache_valid(cls, saved_at):
        if saved_at is None:
            return False
        interval = cls.check_interval_ms()
        return interval == 0 or monotonic() - saved_at < interval / 1000

    @classmethod
    def get_memory_cache_data(cls) -> Dict[str, Any]:
        """返回未过期的进程内存缓存副本。"""
        with cls._memory_cache_lock:
            if not cls._memory_cache_data or not cls._cache_valid(cls._memory_cache_at):
                return {}
            return dict(cls._memory_cache_data)

    def _load_cache(self) -> Optional[VersionInfo]:
        data = self.get_memory_cache_data()
        return VersionInfo(data) if data else None

    _session_config = None
    _session_config_at = None
    _config_lock = threading.Lock()

    @staticmethod
    def uses_nt_config(config):
        return config.get('methd', '').strip().lower() == 'nt'

    @staticmethod
    def _valid_nt_release(config):
        version = config.get('version', '').strip()
        url = config.get('download_url', '').strip()
        size = config.get('file_size_bytes', '').strip()
        digest = config.get('file_hash', '').strip()
        try:
            parsed = urlsplit(url)
            return bool(
                re.fullmatch(r'[vV]?[0-9]+[.][0-9]+[.][0-9]+', version)
                and parsed.scheme in ('http', 'https') and parsed.hostname
                and parsed.port != 0 and not any(char.isspace() for char in url)
                and re.fullmatch(r'[0-9]{1,20}', size) and int(size) > 0
                and re.fullmatch(r'[a-fA-F0-9]{64}', digest)
            )
        except ValueError:
            return False

    @classmethod
    def _fallback_config(cls):
        previous = cls._session_config or {}
        return dict(previous) if cls.uses_nt_config(previous) else {}

    @classmethod
    def get_session_config(cls, *, refresh=False):
        with cls._config_lock:
            if not refresh and cls._cache_valid(cls._session_config_at):
                return dict(cls._session_config or {})

            config = read_nt_update_config()
            method = config.get('methd', '').strip().lower()
            if method != 'vs' and not (method == 'nt' and cls._valid_nt_release(config)):
                return cls._fallback_config()
            config = dict(config)
            previous = (cls._session_config or {}).get('check_interval')
            if cls._parse_interval_ms(config.get('check_interval')) is None and cls._parse_interval_ms(previous) is not None:
                config['check_interval'] = previous
            cls._session_config = config
            cls._session_config_at = monotonic()
            return dict(config)

    @classmethod
    def get_cached_session_config(cls):
        """Return the last startup/update config snapshot without network I/O or waiting."""
        config = cls._session_config
        return dict(config) if isinstance(config, dict) else {}

    @classmethod
    def show_manual_check_button(cls, config=None):
        if config is None:
            # The worker publishes a complete snapshot. Never wait for network I/O on the UI thread.
            config = cls._session_config or {}
        if not cls.uses_nt_config(config):
            config = cls.get_memory_cache_data()
        return _normalize_update_strategy(config.get('update_strategy')) == 'manual'

    def _get_nt_version_info(self, config, *, automatic):
        target = config.get('version', '').strip().lower().removeprefix('v')
        if not target or self._compare_version(target, self.current_version) <= 0:
            return False, None, "当前已是最新版本"

        strategy = _normalize_update_strategy(config.get('update_strategy'))
        if automatic and strategy == 'manual':
            return False, None, ""

        url = config.get('download_url', '').strip()
        digest = config.get('file_hash', '').strip().lower()
        size_text = config.get('file_size_bytes', '').strip()
        size = int(size_text)
        data = dict(config, version=target, download_url=url, file_hash=digest,
                    file_size_bytes=size, file_size_mb=round(size / (1024 ** 2), 2),
                    update_strategy=strategy)
        changelog = data.get('changelog')
        if isinstance(changelog, str):
            data['changelog'] = [
                item.strip() for item in re.split(r'[\r\n]+|[；;]', changelog) if item.strip()
            ]
        if not _flag_is_true(config.get('show_change'), default=True):
            data['changelog'] = ''
        version_info = VersionInfo(data)
        return self._check_available_version(version_info)

    def _check_available_version(self, version_info):
        if self._compare_version(version_info.version, self.current_version) <= 0:
            return False, None, "当前已是最新版本"
        if self._is_version_skipped(version_info.version):
            return False, None, f"版本 {version_info.version} 已被跳过"
        return True, version_info, f"发现新版本 V{version_info.version}"

    def _check_update(self, *, force_refresh, automatic, config):
        try:
            if config is None:
                config = self.get_session_config(refresh=force_refresh)
            elif self.uses_nt_config(config) and not self._valid_nt_release(config):
                config = self._fallback_config()
            if self.uses_nt_config(config):
                return self._get_nt_version_info(config, automatic=automatic)

            if automatic and not force_refresh and not self.should_auto_check():
                return False, None, ""
            version_info = self._fetch_version_info() if force_refresh and config else self._get_version_info_with_cache()
            if not version_info or (automatic and not self.should_auto_check(version_info)):
                return False, None, ""
            return self._check_available_version(version_info)
        except Exception:
            return False, None, ""

    def check_update(self, *, automatic=False, config=None) -> Tuple[bool, Optional[VersionInfo], str]:
        return self._check_update(force_refresh=False, automatic=automatic, config=config)

    def check_update_force_refresh(self, *, automatic=False, config=None) -> Tuple[bool, Optional[VersionInfo], str]:
        return self._check_update(force_refresh=True, automatic=automatic, config=config)
    
    def check_update_async(self, callback, *, automatic=False, config=None):
        """
        异步检查更新（使用缓存）
        
        Args:
            callback: 回调函数，参数为 (has_update, version_info, message)
        """
        def _check():
            try:
                callback(*self.check_update(automatic=automatic, config=config))
            except Exception:
                pass
        
        thread = threading.Thread(target=_check, daemon=True)
        thread.start()
    
    def check_update_async_force_refresh(self, callback, *, automatic=False, config=None):
        """
        异步检查更新（强制刷新，忽略缓存）
        
        Args:
            callback: 回调函数，参数为 (has_update, version_info, message)
        """
        def _check():
            try:
                callback(*self.check_update_force_refresh(automatic=automatic, config=config))
            except Exception:
                pass
        
        thread = threading.Thread(target=_check, daemon=True)
        thread.start()
    
    def should_auto_check(self, version_info: Optional[VersionInfo] = None) -> bool:
        """
        根据更新策略判断是否应该自动检查
        
        Args:
            version_info: 版本信息（可选）
        
        Returns:
            bool: True 应该自动检查，False 不应该
        """
        if version_info is None:
            # 如果没有版本信息，尝试从缓存加载
            version_info = self._load_cache()
        
        if version_info is None:
            # 没有缓存，默认自动检查
            return True
        
        strategy = version_info.update_strategy
        
        if strategy == 'manual':
            return False  # 手动更新，不自动检查
        elif strategy in ['prompt', 'silent', 'auto']:
            return True   # 提示、静默下载、自动更新，自动检查
        else:
            return True   # 默认自动检查
    
    def skip_version(self, version: str):
        """
        跳过指定版本（保存到注册表）
        
        Args:
            version: 要跳过的版本号
        """
        try:
            import winreg
            
            # 打开或创建注册表键
            reg_key = winreg.CreateKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\TPQueryTool\Update"
            )
            
            try:
                # 设置跳过的版本号
                winreg.SetValueEx(reg_key, "SkippedVersion", 0, winreg.REG_SZ, version)
            finally:
                winreg.CloseKey(reg_key)
            
        except Exception:
            pass
    
    def _is_version_skipped(self, version: str) -> bool:
        """
        检查版本是否被跳过（从注册表读取）
        
        Args:
            version: 版本号
        
        Returns:
            bool: True 已跳过，False 未跳过
        """
        try:
            import winreg
            
            # 打开注册表键
            reg_key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\TPQueryTool\Update",
                0,
                winreg.KEY_READ
            )
            
            try:
                # 读取跳过的版本号
                skipped_version, _ = winreg.QueryValueEx(reg_key, "SkippedVersion")
                
                if skipped_version == version:
                    return True
                else:
                    return False
                    
            finally:
                winreg.CloseKey(reg_key)
                
        except FileNotFoundError:
            # 注册表键不存在，说明没有跳过任何版本
            return False
        except Exception:
            return False
    
    def clear_skipped_version(self):
        """清除跳过的版本记录（从注册表删除）"""
        try:
            import winreg
            
            # 打开注册表键
            reg_key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\TPQueryTool\Update",
                0,
                winreg.KEY_WRITE
            )
            
            try:
                # 删除跳过版本的值
                winreg.DeleteValue(reg_key, "SkippedVersion")
            except FileNotFoundError:
                pass
            finally:
                winreg.CloseKey(reg_key)
                
        except FileNotFoundError:
            pass
        except Exception:
            pass
    
    def get_skipped_version(self) -> Optional[str]:
        """
        获取当前跳过的版本号
        
        Returns:
            str: 跳过的版本号，如果没有则返回 None
        """
        try:
            import winreg
            
            reg_key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\TPQueryTool\Update",
                0,
                winreg.KEY_READ
            )
            
            try:
                skipped_version, _ = winreg.QueryValueEx(reg_key, "SkippedVersion")
                return skipped_version
            finally:
                winreg.CloseKey(reg_key)
                
        except FileNotFoundError:
            return None
        except Exception:
            return None
