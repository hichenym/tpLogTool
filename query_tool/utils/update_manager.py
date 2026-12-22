"""
更新管理器
统一管理更新检查、下载和安装
"""
import json
import threading
from pathlib import Path
from typing import Optional
from PyQt5.QtCore import QObject, pyqtSignal

from query_tool.utils.logger import logger
from query_tool.utils.update_checker import UpdateChecker, VersionInfo
from query_tool.utils.update_downloader import DownloadThread, UpdateDownloader, UpdateInstaller


class UpdateManager(QObject):
    """更新管理器"""

    METADATA_SUFFIX = ".meta.json"
    
    # 信号
    update_available = pyqtSignal(object)  # VersionInfo
    startup_config_ready = pyqtSignal(dict)
    update_strategy_ready = pyqtSignal()
    download_progress = pyqtSignal(int, int)  # (已下载, 总大小)
    download_finished = pyqtSignal(bool, str)  # (是否成功, 消息/文件路径)
    
    def __init__(self, current_version: str, parent=None):
        super().__init__(parent)
        
        self.current_version = current_version
        self.checker = UpdateChecker(current_version)
        self.downloader = UpdateDownloader()
        
        self.latest_version_info: Optional[VersionInfo] = None
        self.downloaded_file_path: Optional[str] = None
    
    def read_startup_config_async(self):
        def read_config():
            config = self.checker.get_session_config()
            try:
                self.startup_config_ready.emit(config)
            except RuntimeError:
                pass

        threading.Thread(target=read_config, daemon=True).start()

    def check_update_async(self, *, force_refresh=False, config=None, strategy_only=False):
        """异步检查更新"""
        # 定时刷新仍需获取策略，正在进行的下载继续使用原始版本信息。
        strategy_only = strategy_only or self.downloader.is_downloading()

        def callback(has_update, version_info, message):
            self.update_strategy_ready.emit()
            if has_update and not strategy_only and not self.downloader.is_downloading():
                # 在检查线程中校验，避免大文件哈希阻塞界面。
                path = self.downloader.DOWNLOAD_DIR / self._package_name(version_info)
                reusable = DownloadThread.matches_package(
                    path, int(version_info.file_size_bytes or 0), version_info.file_hash, version_info.hash_algorithm
                )
                if self.downloader.is_downloading():
                    return
                self.latest_version_info = version_info
                if reusable:
                    self._on_download_finished(True, str(path))
                else:
                    self.update_available.emit(version_info)

        check = self.checker.check_update_async_force_refresh if force_refresh else self.checker.check_update_async
        check(callback, automatic=True, config=config)
    
    def check_update_sync(self):
        """同步检查更新"""
        has_update, version_info, message = self.checker.check_update()
        
        if has_update:
            self.latest_version_info = version_info
            return True, version_info, message
        else:
            return False, None, message
    
    @staticmethod
    def _package_name(version_info):
        return f"TPQueryTool_{version_info.version}.exe"

    def download_update(self, version_info: VersionInfo):
        """
        下载更新
        
        如果已有下载在进行中，则不重复下载。
        
        Args:
            version_info: 版本信息
        """
        # 检查是否已有下载在进行中
        if self.downloader.is_downloading():
            logger.warning(f"已有下载在进行中，忽略重复下载请求")
            return

        self.latest_version_info = version_info
        
        filename = self._package_name(version_info)
        
        logger.info(f"开始下载更新: {filename}")
        
        # 获取期望的哈希值
        expected_hash = version_info.file_hash if hasattr(version_info, 'file_hash') else None
        hash_algorithm = version_info.hash_algorithm if hasattr(version_info, 'hash_algorithm') else 'sha256'
        
        if expected_hash:
            logger.info(f"将使用 {hash_algorithm.upper()} 验证文件完整性")
            logger.info(f"期望哈希: {expected_hash}")
        else:
            logger.warning("未提供文件哈希值，将跳过完整性验证")
        
        self.downloader.download(
            url=version_info.download_url,
            filename=filename,
            expected_hash=expected_hash,
            hash_algorithm=hash_algorithm,
            expected_size_bytes=int(getattr(version_info, 'file_size_bytes', 0) or 0),
            progress_callback=self._on_download_progress,
            finished_callback=self._on_download_finished
        )
    
    def _on_download_progress(self, downloaded: int, total: int):
        """下载进度回调"""
        self.download_progress.emit(downloaded, total)
    
    def _on_download_finished(self, success: bool, result: str):
        """下载完成回调"""
        if success:
            self.downloaded_file_path = result
            if self.latest_version_info:
                self.save_download_metadata(result, self.latest_version_info)
            logger.info(f"下载完成: {result}")
        
        self.download_finished.emit(success, result)
    
    def cancel_download(self):
        """取消下载"""
        self.downloader.cancel_download()
    
    def apply_update(self, restart: bool = True):
        """
        应用更新
        
        Args:
            restart: 是否重启程序
        """
        if not self.downloaded_file_path:
            logger.error("没有可用的更新文件")
            return
        
        try:
            UpdateInstaller.apply_update(self.downloaded_file_path, restart)
        except Exception as e:
            logger.error(f"应用更新失败: {e}")
            raise
    
    def get_update_strategy(self) -> str:
        """
        获取更新策略
        
        Returns:
            str: manual, prompt, silent, 或 auto
        """
        if self.latest_version_info:
            return self.latest_version_info.update_strategy
        
        # 尝试从缓存加载
        cached_info = self.checker._load_cache()
        if cached_info:
            return cached_info.update_strategy
        
        return 'prompt'  # 默认策略
    
    def should_auto_check(self) -> bool:
        """是否应该自动检查更新"""
        return self.checker.should_auto_check(self.latest_version_info)
    
    def skip_version(self, version: str):
        """
        跳过指定版本
        
        Args:
            version: 要跳过的版本号
        """
        self.checker.skip_version(version)
    
    def clean_old_downloads(self):
        """清理旧的下载文件"""
        self.downloader.clean_old_downloads()

    @classmethod
    def get_metadata_path(cls, file_path: str) -> Path:
        file = Path(file_path)
        return file.with_name(file.name + cls.METADATA_SUFFIX)

    @classmethod
    def save_download_metadata(cls, file_path: str, version_info: VersionInfo):
        """为下载完成的安装包保存本地元数据。"""
        metadata = {
            "version": version_info.version,
            "build_date": version_info.build_date,
            "download_url": version_info.download_url,
            "file_size_mb": version_info.file_size_mb,
            "file_size_bytes": version_info.file_size_bytes,
            "file_hash": version_info.file_hash,
            "hash_algorithm": version_info.hash_algorithm or "sha256",
            "checksum_url": version_info.checksum_url,
            "release_notes_url": version_info.release_notes_url,
            "update_strategy": version_info.update_strategy,
            "show_change": version_info.show_change,
            "changelog": version_info.changelog,
        }

        metadata_path = cls.get_metadata_path(file_path)
        try:
            metadata_path.parent.mkdir(parents=True, exist_ok=True)
            with open(metadata_path, "w", encoding="utf-8") as f:
                json.dump(metadata, f, ensure_ascii=False, indent=2)
            logger.info(f"已写入更新包元数据: {metadata_path}")
        except Exception as e:
            logger.error(f"保存更新包元数据失败: {e}")

    @classmethod
    def load_download_metadata(cls, file_path: str) -> Optional[VersionInfo]:
        """读取下载包对应的本地元数据。"""
        metadata_path = cls.get_metadata_path(file_path)
        try:
            if not metadata_path.exists():
                return None
            with open(metadata_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return VersionInfo(data)
        except Exception as e:
            logger.error(f"读取更新包元数据失败 {metadata_path}: {e}")
            return None

    @classmethod
    def remove_download_metadata(cls, file_path: str):
        """删除下载包的本地元数据。"""
        metadata_path = cls.get_metadata_path(file_path)
        try:
            if metadata_path.exists():
                metadata_path.unlink()
                logger.info(f"已删除更新包元数据: {metadata_path}")
        except Exception as e:
            logger.warning(f"删除更新包元数据失败 {metadata_path}: {e}")
