"""
配置管理器
统一管理应用程序配置（注册表）
"""
import winreg
import base64
import hashlib
import json
import os
from dataclasses import dataclass, field
from threading import RLock
from typing import Dict, List
from .environment import normalize_environment

# 注册表路径
REGISTRY_PATH = r"Software\TPQueryTool"
SUPPORTED_THING_MODEL_MODELS_KEY = 'supported_thing_model_models'
SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY = 'supported_thing_model_defaults_version'
SUPPORTED_THING_MODEL_DEFAULTS_VERSION = '2'
DEFAULT_SUPPORTED_THING_MODEL_MODELS = ('TD53E32', 'TD53E31', 'TA531', 'TD53E325')
NEW_SUPPORTED_THING_MODEL_DEFAULTS = ('TD53E31', 'TA531', 'TD53E325')
_SUPPORTED_THING_MODEL_LOCK = RLock()


def normalize_supported_thing_model_models(models):
    """Normalize model names for storage and exact matching."""
    if isinstance(models, str):
        models = [models]
    if not isinstance(models, (list, tuple, set)):
        return []

    normalized = []
    seen = set()
    for model in models:
        model = str(model or '').strip().upper()
        if model and model not in seen:
            normalized.append(model)
            seen.add(model)
    return normalized


@dataclass
class AccountConfig:
    """账号配置"""
    env: str = 'pro'
    username: str = ''
    password: str = ''


@dataclass
class FirmwareAccountConfig:
    """固件账号配置"""
    username: str = ''
    password: str = ''


@dataclass
class SeetongAccountConfig:
    """Seetong 账号配置"""
    username: str = ''
    password: str = ''
    env: str = 'pro'


@dataclass
class AppConfig:
    """应用配置"""
    export_path: str = ''
    phone_history: List[str] = field(default_factory=list)
    debug_shortcuts: List[str] = field(default_factory=list)
    debug_shortcuts_initialized: bool = False
    debug_command_history: List[str] = field(default_factory=list)
    debug_command_history_by_sn: Dict[str, List[str]] = field(default_factory=dict)
    debug_session_tabs: List[Dict[str, str]] = field(default_factory=list)
    last_debug_sn: str = ''
    debug_download_path: str = ''
    last_log_sn: str = ''
    log_download_path: str = ''
    log_commands: List[str] = field(default_factory=list)
    log_commands_initialized: bool = False
    last_page_index: int = 0
    theme: str = 'dark'  # 'dark' 或 'light'
    tray_minimize_tip_shown: bool = False


class ConfigManager:
    """配置管理器"""
    
    def __init__(self, registry_path=REGISTRY_PATH):
        self.registry_path = registry_path
        self._active_environment = None

    def get_active_environment(self):
        if getattr(self, '_active_environment', None) is None:
            try:
                self._active_environment = normalize_environment(self._get_value('active_environment', 'pro'))
            except ValueError:
                self._active_environment = 'pro'
        return self._active_environment

    def set_active_environment(self, env):
        selected = normalize_environment(env)
        if not self._set_value('active_environment', selected):
            return False
        self._active_environment = selected
        return True

    def _load_platform_credentials(self, account_type, env):
        username = self._get_value(f'{account_type}_{env}_username')
        encoded = self._get_value(f'{account_type}_{env}_password', '')
        if username is None:
            legacy_env = self._get_value('account_env', 'pro') if account_type == 'account' else 'pro'
            if legacy_env == env:
                username = self._get_value(f'{account_type}_username', '')
                encoded = self._get_value(f'{account_type}_password', '')
        password = ''
        if encoded:
            try:
                password = base64.b64decode(encoded.encode()).decode()
            except (ValueError, UnicodeDecodeError):
                from .logger import logger
                logger.warning(f'{env} 平台账号密码解码失败')
        return username or '', password

    def _save_platform_credentials(self, account_type, env, username, password):
        if account_type == 'account' and env == 'pro' and self._get_value('account_env', 'pro') == 'test' and self._get_value('account_test_username') is None:
            migrated = [
                self._set_value('account_test_username', self._get_value('account_username', '')),
                self._set_value('account_test_password', self._get_value('account_password', '')),
            ]
            if not all(migrated):
                return False
        encoded = base64.b64encode(password.encode()).decode()
        results = [self._set_value(f'{account_type}_{env}_username', username), self._set_value(f'{account_type}_{env}_password', encoded)]
        if env == 'pro':
            results.extend([self._set_value(f'{account_type}_username', username), self._set_value(f'{account_type}_password', encoded)])
            if account_type == 'account':
                results.append(self._set_value('account_env', 'pro'))
        return all(results)

    @staticmethod
    def _build_scoped_key(prefix, *parts):
        joined = "|".join(str(part or "") for part in parts)
        digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()
        return f"{prefix}_{digest}"
    
    def _get_value(self, key, default=None):
        """从注册表读取值"""
        reg_key = None
        try:
            reg_key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.registry_path, 0, winreg.KEY_READ)
            value, _ = winreg.QueryValueEx(reg_key, key)
            return value
        except (WindowsError, FileNotFoundError, OSError):
            return default
        finally:
            if reg_key:
                try:
                    winreg.CloseKey(reg_key)
                except Exception as e:
                    from query_tool.utils.logger import logger
                    logger.debug(f"关闭注册表键失败: {e}")
    
    def _set_value(self, key, value, value_type=winreg.REG_SZ):
        """写入值到注册表"""
        reg_key = None
        try:
            reg_key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.registry_path)
            winreg.SetValueEx(reg_key, key, 0, value_type, value)
            return True
        except (WindowsError, OSError) as e:
            from query_tool.utils.logger import logger
            logger.error(f"注册表写入失败: {e}")
            return False
        finally:
            if reg_key:
                try:
                    winreg.CloseKey(reg_key)
                except Exception as e:
                    from query_tool.utils.logger import logger
                    logger.debug(f"关闭注册表键失败: {e}")
    
    def load_account_config(self, env=None) -> AccountConfig:
        """加载账号配置"""
        from query_tool.utils.logger import logger
        
        logger.debug("加载运维账号配置")
        env = normalize_environment(env or self.get_active_environment())
        username, password = self._load_platform_credentials('account', env)
        
        if username:
            logger.info(f"运维账号配置已加载: {username}@{env}")
        else:
            logger.debug("运维账号未配置")
        
        return AccountConfig(env=env, username=username, password=password)
    
    def save_account_config(self, config: AccountConfig) -> bool:
        """保存账号配置"""
        from query_tool.utils.logger import logger
        
        logger.debug(f"保存运维账号配置: {config.username}@{config.env}")
        try:
            env = normalize_environment(config.env)
            if not self._save_platform_credentials('account', env, config.username, config.password):
                return False
            logger.info(f"运维账号配置已保存: {config.username}@{config.env}")
            return True
        except Exception as e:
            logger.error(f"保存运维账号配置失败: {e}")
            print(f"保存配置失败: {e}")
            return False
    
    def load_firmware_account_config(self) -> FirmwareAccountConfig:
        """加载固件账号配置"""
        from query_tool.utils.logger import logger
        
        logger.debug("加载固件账号配置")
        username = self._get_value('firmware_username', '')
        password_encoded = self._get_value('firmware_password', '')
        
        password = ''
        if password_encoded:
            try:
                password = base64.b64decode(password_encoded.encode()).decode()
            except (ValueError, UnicodeDecodeError) as e:
                logger.error(f"固件密码解码失败: {e}")
                print(f"密码解码失败: {e}")
        
        if username:
            logger.info(f"固件账号配置已加载: {username}")
        else:
            logger.debug("固件账号未配置")
        
        return FirmwareAccountConfig(username=username, password=password)
    
    def save_firmware_account_config(self, config: FirmwareAccountConfig) -> bool:
        """保存固件账号配置"""
        from query_tool.utils.logger import logger
        
        logger.debug(f"保存固件账号配置: {config.username}")
        try:
            self._set_value('firmware_username', config.username)
            password_encoded = base64.b64encode(config.password.encode()).decode()
            self._set_value('firmware_password', password_encoded)
            logger.info(f"固件账号配置已保存: {config.username}")
            return True
        except Exception as e:
            logger.error(f"保存固件账号配置失败: {e}")
            print(f"保存固件配置失败: {e}")
            return False

    def load_firmware_file_dialog_dir(self) -> str:
        """加载固件文件选择框的起始目录。"""
        directory = str(self._get_value('firmware_file_dialog_dir', '') or '').strip()
        if directory and os.path.isdir(directory):
            return directory
        return ''

    def save_firmware_file_dialog_dir(self, directory: str) -> bool:
        """保存固件文件选择框的起始目录。"""
        normalized_dir = os.path.abspath(str(directory or '').strip())
        if not normalized_dir or not os.path.isdir(normalized_dir):
            return False
        return self._set_value('firmware_file_dialog_dir', normalized_dir)

    def load_supported_thing_model_models(self):
        """Load model names and add newly shipped defaults to existing installations once."""
        with _SUPPORTED_THING_MODEL_LOCK:
            stored_models = self._get_value(SUPPORTED_THING_MODEL_MODELS_KEY)
            if stored_models is None:
                models = list(DEFAULT_SUPPORTED_THING_MODEL_MODELS)
                if self._set_value(
                    SUPPORTED_THING_MODEL_MODELS_KEY,
                    json.dumps(models, ensure_ascii=False),
                ):
                    self._set_value(
                        SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY,
                        SUPPORTED_THING_MODEL_DEFAULTS_VERSION,
                    )
                return models

            try:
                decoded_models = json.loads(stored_models)
            except (TypeError, ValueError):
                return list(DEFAULT_SUPPORTED_THING_MODEL_MODELS)
            if not isinstance(decoded_models, list):
                return list(DEFAULT_SUPPORTED_THING_MODEL_MODELS)

            models = normalize_supported_thing_model_models(decoded_models)
            defaults_version = self._get_value(SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY, '')
            if defaults_version == SUPPORTED_THING_MODEL_DEFAULTS_VERSION:
                return models

            if models:
                migrated_models = normalize_supported_thing_model_models(
                    [*models, *NEW_SUPPORTED_THING_MODEL_DEFAULTS]
                )
                if migrated_models != models and not self._set_value(
                    SUPPORTED_THING_MODEL_MODELS_KEY,
                    json.dumps(migrated_models, ensure_ascii=False),
                ):
                    return models
                models = migrated_models

            self._set_value(
                SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY,
                SUPPORTED_THING_MODEL_DEFAULTS_VERSION,
            )
            return models

    def save_supported_thing_model_models(self, models):
        """Save the supported model allowlist as JSON in the current user's registry."""
        normalized_models = normalize_supported_thing_model_models(models)
        with _SUPPORTED_THING_MODEL_LOCK:
            if not self._set_value(
                SUPPORTED_THING_MODEL_MODELS_KEY,
                json.dumps(normalized_models, ensure_ascii=False),
            ):
                return False
            return self._set_value(
                SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY,
                SUPPORTED_THING_MODEL_DEFAULTS_VERSION,
            )

    def register_supported_thing_model(self, model):
        """Add a model once, preserving exact model-name boundaries."""
        normalized = normalize_supported_thing_model_models(model)
        if not normalized:
            return False

        model_name = normalized[0]
        with _SUPPORTED_THING_MODEL_LOCK:
            models = self.load_supported_thing_model_models()
            if model_name in models:
                return True
            if not self.save_supported_thing_model_models([*models, model_name]):
                return False

        from .thing_model_registry_events import thing_model_registry_events
        thing_model_registry_events.changed.emit()
        return True

    def remove_supported_thing_model(self, model):
        """Remove only the exact normalized model name from the registry list."""
        normalized = normalize_supported_thing_model_models(model)
        if not normalized:
            return False

        model_name = normalized[0]
        with _SUPPORTED_THING_MODEL_LOCK:
            models = self.load_supported_thing_model_models()
            updated_models = [item for item in models if item != model_name]
            if updated_models == models:
                return True
            if not self.save_supported_thing_model_models(updated_models):
                return False

        from .thing_model_registry_events import thing_model_registry_events
        thing_model_registry_events.changed.emit()
        return True

    def load_seetong_account_config(self, env=None) -> SeetongAccountConfig:
        """加载 Seetong 账号配置"""
        from query_tool.utils.logger import logger

        logger.debug("加载 Seetong 账号配置")
        env = normalize_environment(env or self.get_active_environment())
        username, password = self._load_platform_credentials('seetong', env)

        if username:
            logger.info(f"Seetong 账号配置已加载: {username}")
        else:
            logger.debug("Seetong 账号未配置")

        return SeetongAccountConfig(username=username, password=password, env=env)

    def save_seetong_account_config(self, config: SeetongAccountConfig) -> bool:
        """保存 Seetong 账号配置"""
        from query_tool.utils.logger import logger

        logger.debug(f"保存 Seetong 账号配置: {config.username}")
        try:
            env = normalize_environment(config.env)
            if not self._save_platform_credentials('seetong', env, config.username, config.password):
                return False
            logger.info(f"Seetong 账号配置已保存: {config.username}")
            return True
        except Exception as e:
            logger.error(f"保存 Seetong 账号配置失败: {e}")
            print(f"保存 Seetong 配置失败: {e}")
            return False
    
    def load_app_config(self) -> AppConfig:
        """加载应用配置"""
        export_path = self._get_value('export_path', '')
        phone_history_str = self._get_value('phone_history', '')
        phone_history = phone_history_str.split('|')[:5] if phone_history_str else []
        debug_shortcuts_str = self._get_value('debug_shortcuts', '')
        debug_shortcuts = self._decode_string_list(debug_shortcuts_str)
        debug_shortcuts_initialized = self._get_value('debug_shortcuts_initialized', '0') == '1'
        debug_command_history_str = self._get_value('debug_command_history', '')
        debug_command_history = self._decode_string_list(debug_command_history_str)
        debug_command_history_by_sn = self._decode_string_map_of_lists(
            self._get_value('debug_command_history_by_sn', '')
        )
        debug_session_tabs = []
        try:
            stored_session_tabs = json.loads(self._get_value('debug_session_tabs', '') or '[]')
            if isinstance(stored_session_tabs, list):
                debug_session_tabs = [
                    {
                        'sn': str(tab.get('sn', '') or '').strip(),
                        'title': str(tab.get('title', '') or '').strip(),
                    }
                    for tab in stored_session_tabs[:10]
                    if isinstance(tab, dict)
                ]
        except (TypeError, ValueError):
            pass
        last_debug_sn = self._get_value('last_debug_sn', '')
        debug_download_path = self._get_value('debug_download_path', '')
        last_log_sn = self._get_value('last_log_sn', '')
        log_download_path = self._get_value('log_download_path', '')
        log_commands_str = self._get_value('log_commands', '')
        log_commands = self._decode_string_list(log_commands_str)
        log_commands_initialized = self._get_value('log_commands_initialized', '0') == '1'
        last_page_index = int(self._get_value('last_page_index', '0'))
        theme = self._get_value('theme', 'dark')
        tray_minimize_tip_shown = self._get_value('tray_minimize_tip_shown', '0') == '1'
        
        return AppConfig(
            export_path=export_path,
            phone_history=phone_history,
            debug_shortcuts=debug_shortcuts,
            debug_shortcuts_initialized=debug_shortcuts_initialized,
            debug_command_history=debug_command_history,
            debug_command_history_by_sn=debug_command_history_by_sn,
            debug_session_tabs=debug_session_tabs,
            last_debug_sn=last_debug_sn,
            debug_download_path=debug_download_path,
            last_log_sn=last_log_sn,
            log_download_path=log_download_path,
            log_commands=log_commands,
            log_commands_initialized=log_commands_initialized,
            last_page_index=last_page_index,
            theme=theme,
            tray_minimize_tip_shown=tray_minimize_tip_shown
        )
    
    def save_app_config(self, config: AppConfig) -> bool:
        """保存应用配置"""
        try:
            self._set_value('export_path', config.export_path)
            phone_history_str = '|'.join(config.phone_history[:5])
            self._set_value('phone_history', phone_history_str)
            debug_shortcuts_str = json.dumps(config.debug_shortcuts[:50], ensure_ascii=False)
            self._set_value('debug_shortcuts', debug_shortcuts_str)
            self._set_value('debug_shortcuts_initialized', '1' if config.debug_shortcuts_initialized else '0')
            debug_command_history_str = json.dumps(config.debug_command_history[:100], ensure_ascii=False)
            self._set_value('debug_command_history', debug_command_history_str)
            history_by_sn = {
                str(device_sn).strip().upper(): [str(command) for command in commands[-100:]]
                for device_sn, commands in config.debug_command_history_by_sn.items()
                if str(device_sn).strip()
            }
            if len(history_by_sn) > 20:
                history_by_sn = dict(list(history_by_sn.items())[-20:])
            self._set_value(
                'debug_command_history_by_sn',
                json.dumps(history_by_sn, ensure_ascii=False),
            )
            session_tabs = [
                {
                    'sn': str(tab.get('sn', '') or '').strip(),
                    'title': str(tab.get('title', '') or '').strip(),
                }
                for tab in config.debug_session_tabs[:10]
                if isinstance(tab, dict)
            ]
            self._set_value(
                'debug_session_tabs',
                json.dumps(session_tabs, ensure_ascii=False),
            )
            self._set_value('last_debug_sn', config.last_debug_sn)
            self._set_value('debug_download_path', config.debug_download_path)
            self._set_value('last_log_sn', config.last_log_sn)
            self._set_value('log_download_path', config.log_download_path)
            log_commands_str = json.dumps(config.log_commands[:50], ensure_ascii=False)
            self._set_value('log_commands', log_commands_str)
            self._set_value('log_commands_initialized', '1' if config.log_commands_initialized else '0')
            self._set_value('last_page_index', str(config.last_page_index))
            self._set_value('theme', config.theme)
            self._set_value('tray_minimize_tip_shown', '1' if config.tray_minimize_tip_shown else '0')
            return True
        except Exception as e:
            print(f"保存配置失败: {e}")
            return False
    
    def save_token_cache(self, env, username, token, refresh_token):
        """保存token缓存"""
        import time
        try:
            scoped_key = self._build_scoped_key("device_token", env, username)
            self._set_value(f"{scoped_key}_token", token)
            self._set_value(f"{scoped_key}_refresh_token", refresh_token)
            self._set_value(f"{scoped_key}_timestamp", str(time.time()))
            self._set_value('env', env)
            self._set_value('username', username)
            self._set_value('token', token)
            self._set_value('refresh_token', refresh_token)
            self._set_value('timestamp', str(time.time()))
            return True
        except Exception as e:
            from query_tool.utils.logger import logger
            logger.error(f"保存Token缓存失败: {e}")
            print(f"保存token缓存失败: {e}")
            return False
    
    def load_token_cache(self, env, username):
        """加载token缓存"""
        import time
        
        reg_key = None
        try:
            reg_key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                self.registry_path,
                0,
                winreg.KEY_READ
            )
            
            scoped_key = self._build_scoped_key("device_token", env, username)
            token = self._get_value(f"{scoped_key}_token")
            refresh_token = self._get_value(f"{scoped_key}_refresh_token")
            timestamp = self._get_value(f"{scoped_key}_timestamp")

            if token and timestamp and time.time() - float(timestamp) < 7200:
                return token, refresh_token

            cached_env = self._get_value('env')
            cached_username = self._get_value('username')
            token = self._get_value('token')
            refresh_token = self._get_value('refresh_token')
            timestamp = self._get_value('timestamp')

            if cached_env == env and cached_username == username:
                if timestamp and time.time() - float(timestamp) < 7200:
                    return token, refresh_token
        except (ValueError, TypeError) as e:
            from query_tool.utils.logger import logger
            logger.debug(f"加载Token缓存失败: {e}")
        finally:
            if reg_key:
                try:
                    winreg.CloseKey(reg_key)
                except Exception as e:
                    from query_tool.utils.logger import logger
                    logger.debug(f"关闭注册表键失败: {e}")
        return None, None

    @staticmethod
    def _decode_string_list(raw_value):
        """兼容读取 JSON 数组和旧版竖线分隔列表。"""
        if not raw_value:
            return []
        text = str(raw_value).strip()
        if not text:
            return []
        try:
            payload = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, list):
            return [str(item) for item in payload if str(item).strip()]
        return [item for item in text.split('|') if item]

    @staticmethod
    def _decode_string_map_of_lists(raw_value):
        if not raw_value:
            return {}
        try:
            payload = json.loads(str(raw_value))
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        if not isinstance(payload, dict):
            return {}
        return {
            str(device_sn).strip().upper(): [str(item) for item in commands if str(item).strip()][-100:]
            for device_sn, commands in payload.items()
            if str(device_sn).strip() and isinstance(commands, list)
        }

    def save_seetong_cloud_cache(self, username, password, payload, env='pro'):
        """保存 Seetong 云登录缓存。"""
        import time
        try:
            scoped_key = self._build_scoped_key(
                "seetong_cloud",
                normalize_environment(env),
                username,
                hashlib.sha256((password or "").encode("utf-8")).hexdigest(),
            )
            payload_text = json.dumps(payload or {}, ensure_ascii=False)
            payload_encoded = base64.b64encode(payload_text.encode("utf-8")).decode("ascii")
            self._set_value(f"{scoped_key}_payload", payload_encoded)
            self._set_value(f"{scoped_key}_timestamp", str(time.time()))
            return True
        except Exception as e:
            from query_tool.utils.logger import logger
            logger.error(f"保存 Seetong 云缓存失败: {e}")
            return False

    def load_seetong_cloud_cache(self, username, password, max_age_seconds, env='pro'):
        """加载 Seetong 云登录缓存。"""
        import time

        try:
            scoped_key = self._build_scoped_key(
                "seetong_cloud",
                normalize_environment(env),
                username,
                hashlib.sha256((password or "").encode("utf-8")).hexdigest(),
            )
            payload_encoded = self._get_value(f"{scoped_key}_payload")
            timestamp = self._get_value(f"{scoped_key}_timestamp")
            if not payload_encoded or not timestamp:
                return None
            if time.time() - float(timestamp) >= float(max_age_seconds):
                return None
            payload_text = base64.b64decode(payload_encoded.encode("ascii")).decode("utf-8")
            payload = json.loads(payload_text)
            if isinstance(payload, dict):
                return payload
        except Exception as e:
            from query_tool.utils.logger import logger
            logger.debug(f"加载 Seetong 云缓存失败: {e}")
        return None

    def clear_seetong_cloud_cache(self, username, password, env='pro'):
        """清理 Seetong 云登录缓存。"""
        reg_key = None
        try:
            scoped_key = self._build_scoped_key(
                "seetong_cloud",
                normalize_environment(env),
                username,
                hashlib.sha256((password or "").encode("utf-8")).hexdigest(),
            )
            reg_key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                self.registry_path,
                0,
                winreg.KEY_WRITE
            )
            for suffix in ("payload", "timestamp"):
                try:
                    winreg.DeleteValue(reg_key, f"{scoped_key}_{suffix}")
                except FileNotFoundError:
                    pass
            return True
        except Exception as e:
            from query_tool.utils.logger import logger
            logger.debug(f"清理 Seetong 云缓存失败: {e}")
            return False
        finally:
            if reg_key:
                try:
                    winreg.CloseKey(reg_key)
                except Exception:
                    pass


# 全局配置管理器实例
config_manager = ConfigManager()


# 向后兼容的函数
def get_active_environment():
    return config_manager.get_active_environment()


def get_account_config(env=None):
    """获取账号配置（向后兼容）"""
    config = config_manager.load_account_config(env)
    return config.env, config.username, config.password


def save_account_config(env, username, password):
    """保存账号配置（向后兼容）"""
    config = AccountConfig(env=env, username=username, password=password)
    return config_manager.save_account_config(config)


def get_firmware_account_config():
    """获取固件账号配置"""
    config = config_manager.load_firmware_account_config()
    return config.username, config.password


def save_firmware_account_config(username, password):
    """保存固件账号配置"""
    config = FirmwareAccountConfig(username=username, password=password)
    return config_manager.save_firmware_account_config(config)


def get_firmware_file_dialog_dir():
    """获取固件文件选择框起始目录。"""
    return config_manager.load_firmware_file_dialog_dir()


def save_firmware_file_dialog_dir(directory):
    """保存固件文件选择框起始目录。"""
    return config_manager.save_firmware_file_dialog_dir(directory)


def load_supported_thing_model_models():
    """读取支持物模型的型号清单。"""
    return config_manager.load_supported_thing_model_models()


def save_supported_thing_model_models(models):
    """保存支持物模型的型号清单。"""
    return config_manager.save_supported_thing_model_models(models)


def register_supported_thing_model(model):
    """将型号加入注册表中的支持物模型清单，已存在时不重写。"""
    return config_manager.register_supported_thing_model(model)


def remove_supported_thing_model(model):
    """从注册表中的支持物模型清单删除完整匹配的型号。"""
    return config_manager.remove_supported_thing_model(model)


def get_seetong_account_config(env=None):
    """获取 Seetong 账号配置"""
    config = config_manager.load_seetong_account_config(env)
    return config.username, config.password


def save_seetong_account_config(username, password, env=None):
    """保存 Seetong 账号配置"""
    config = SeetongAccountConfig(username=username, password=password, env=env or config_manager.get_active_environment())
    return config_manager.save_seetong_account_config(config)


def get_registry_value(key_name, value_name, default=None):
    """从注册表读取值（向后兼容）"""
    return config_manager._get_value(value_name, default)


def set_registry_value(key_name, value_name, value, value_type=winreg.REG_SZ):
    """写入值到注册表（向后兼容）"""
    return config_manager._set_value(value_name, value, value_type)



def get_log_config():
    """获取日志配置
    
    Returns:
        bool: 是否启用文件日志
    """
    try:
        value = config_manager._get_value('enable_file_log', '0')
        return value == '1'
    except Exception:
        return False


def save_log_config(enable_file_log):
    """保存日志配置
    
    Args:
        enable_file_log: 是否启用文件日志
    
    Returns:
        bool: 是否保存成功
    """
    try:
        value = '1' if enable_file_log else '0'
        return config_manager._set_value('enable_file_log', value)
    except Exception as e:
        from query_tool.utils.logger import logger
        logger.error(f"保存日志配置失败: {e}")
        return False
