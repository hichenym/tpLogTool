"""
更新下载模块
"""
import errno
import http.client
import os
import socket
import ssl
import sys
import shutil
import subprocess
import tempfile
import hashlib
import time
from pathlib import Path
from typing import Optional, Callable, Union, List, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import HTTPHandler, HTTPSHandler, Request, build_opener
from PyQt5.QtCore import QThread, pyqtSignal

from query_tool.utils.logger import logger


def _read_download_lock_info(lock_path: Union[str, Path]) -> Tuple[Optional[int], Optional[str]]:
    """读取锁文件里的进程信息，便于判断是否为陈旧锁。"""
    try:
        with open(lock_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = [line.strip() for line in f.readlines()]
    except FileNotFoundError:
        return None, None
    except Exception as e:
        logger.warning(f"读取下载锁失败 {lock_path}: {e}")
        return None, None

    pid = None
    if lines:
        try:
            pid = int(lines[0])
        except (TypeError, ValueError):
            pid = None

    save_path = lines[1] if len(lines) > 1 and lines[1] else None
    return pid, save_path


def _is_process_active(pid: Optional[int]) -> bool:
    """通过 PID 判断进程是否仍然存活。"""
    if not pid or pid <= 0:
        return False

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as e:
        if e.errno == errno.EPERM:
            return True
        if e.errno in (errno.ESRCH, errno.EINVAL):
            return False

        winerror = getattr(e, 'winerror', None)
        if winerror == 5:
            return True
        if winerror in (87, 128):
            return False
        logger.warning(f"判断下载锁进程状态失败(pid={pid}): {e}")
        return False
    return True


class _DownloadHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        if self.sock is not None:
            self.sock.settimeout(300)


class _DownloadHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        if self.sock is not None:
            self.sock.settimeout(300)


class _DownloadHTTPHandler(HTTPHandler):
    def http_open(self, request):
        return self.do_open(_DownloadHTTPConnection, request)


class _DownloadHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(
            _DownloadHTTPSConnection,
            request,
            context=self._context,
            check_hostname=self._check_hostname,
        )


class DownloadThread(QThread):
    """下载线程"""
    
    # 信号
    progress = pyqtSignal(int, int)  # (已下载, 总大小)
    finished = pyqtSignal(bool, str)  # (是否成功, 消息/文件路径)
    
    def __init__(
        self,
        url: str,
        save_path: str,
        expected_hash: Optional[str] = None,
        hash_algorithm: str = 'sha256',
        expected_size_bytes: int = 0,
    ):
        super().__init__()
        self.url = url
        self.save_path = save_path
        self.expected_hash = expected_hash  # 期望的文件哈希值
        self.hash_algorithm = hash_algorithm  # 哈希算法（sha256, md5等）
        self.expected_size_bytes = int(expected_size_bytes or 0)
        self._is_cancelled = False
        self.lock_path = self.save_path + '.lock'
        self._lock_fd = None
    
    def cancel(self):
        """取消下载"""
        self._is_cancelled = True

    def _acquire_download_lock(self) -> bool:
        """获取下载锁，避免多个进程同时写入同一个临时文件。"""
        try:
            if os.path.exists(self.lock_path):
                stale_lock_removed = False
                pid, locked_save_path = _read_download_lock_info(self.lock_path)
                if pid is None or not _is_process_active(pid):
                    try:
                        reason = (
                            f"持有进程 {pid} 已退出"
                            if pid is not None else
                            "锁文件缺少有效 PID"
                        )
                        if locked_save_path and os.path.normcase(locked_save_path) != os.path.normcase(self.save_path):
                            reason += f"，锁目标为 {locked_save_path}"
                        logger.warning(f"发现陈旧下载锁（{reason}），自动清理: {self.lock_path}")
                        os.remove(self.lock_path)
                        stale_lock_removed = True
                    except Exception as e:
                        logger.warning(f"清理陈旧下载锁失败: {e}")

                if not stale_lock_removed and os.path.exists(self.lock_path):
                    lock_age = time.time() - os.path.getmtime(self.lock_path)
                    logger.info(
                        f"检测到活跃下载锁，保留现有锁文件: {self.lock_path} "
                        f"(age={lock_age:.1f}s, pid={pid})"
                    )

            self._lock_fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            lock_payload = f"{os.getpid()}\n{self.save_path}\n"
            os.write(self._lock_fd, lock_payload.encode('utf-8', errors='ignore'))
            return True
        except FileExistsError:
            logger.error(f"检测到另一个实例正在下载同一更新包，跳过当前下载: {self.save_path}")
            return False
        except Exception as e:
            logger.error(f"创建下载锁失败: {e}")
            return False

    def _release_download_lock(self):
        """释放下载锁。"""
        try:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None
        except Exception as e:
            logger.warning(f"关闭下载锁失败: {e}")

        try:
            if os.path.exists(self.lock_path):
                os.remove(self.lock_path)
        except Exception as e:
            logger.warning(f"删除下载锁失败: {e}")
    
    @staticmethod
    def _calculate_file_hash(file_path: str, algorithm: str = 'sha256') -> str:
        """
        计算文件哈希值
        
        Args:
            file_path: 文件路径
            algorithm: 哈希算法（sha256, md5等）
        
        Returns:
            str: 哈希值（十六进制字符串）
        """
        try:
            hash_obj = hashlib.new(algorithm)
            
            with open(file_path, 'rb') as f:
                while True:
                    chunk = f.read(8192)
                    if not chunk:
                        break
                    hash_obj.update(chunk)
            
            return hash_obj.hexdigest()
        except Exception as e:
            logger.error(f"计算文件哈希失败: {e}")
            return ""
    
    @classmethod
    def matches_package(cls, path, size, digest, algorithm='sha256'):
        if not digest or size <= 0:
            return False
        try:
            if not os.path.isfile(path) or os.path.getsize(path) != size:
                return False
        except OSError:
            return False
        return cls._calculate_file_hash(path, algorithm).lower() == digest.lower()

    def _verify_partial_file(self, temp_path: str) -> bool:
        """
        验证部分下载的文件是否有效（用于断点续传）
        
        如果提供了期望的哈希值，会尝试验证部分文件。
        由于无法验证部分文件的完整哈希，这里只做基本检查。
        
        Args:
            temp_path: 临时文件路径
        
        Returns:
            bool: True 表示可以继续下载，False 表示需要重新下载
        """
        if not os.path.exists(temp_path):
            return True  # 文件不存在，可以开始下载
        
        file_size = os.path.getsize(temp_path)

        if self.expected_size_bytes > 0 and file_size > self.expected_size_bytes:
            logger.warning(
                f"临时文件大小超过预期 ({file_size} > {self.expected_size_bytes})，"
                "说明续传文件已损坏，将重新下载"
            )
            try:
                os.remove(temp_path)
            except Exception as e:
                logger.error(f"删除异常临时文件失败: {e}")
            return True
        
        # 如果文件太小（小于1KB），可能是损坏的，重新下载
        if file_size < 1024:
            logger.warning(f"临时文件太小 ({file_size} 字节)，可能已损坏，将重新下载")
            try:
                os.remove(temp_path)
            except Exception as e:
                logger.error(f"删除损坏的临时文件失败: {e}")
            return True
        
        logger.info(f"临时文件大小: {file_size / 1024 / 1024:.2f} MB，将尝试断点续传")
        return True
    
    def _verify_complete_file(self, file_path: str) -> bool:
        """
        验证完整下载的文件哈希值
        
        Args:
            file_path: 文件路径
        
        Returns:
            bool: True 表示验证通过，False 表示验证失败
        """
        if not self.expected_hash:
            logger.info("未提供期望的哈希值，跳过验证")
            return True
        
        logger.info(f"开始验证文件哈希 ({self.hash_algorithm})...")
        
        actual_hash = self._calculate_file_hash(file_path, self.hash_algorithm)
        
        if not actual_hash:
            logger.error("计算文件哈希失败")
            return False
        
        logger.info(f"期望哈希: {self.expected_hash}")
        logger.info(f"实际哈希: {actual_hash}")
        
        if actual_hash.lower() == self.expected_hash.lower():
            logger.info("✓ 文件哈希验证通过")
            return True
        else:
            logger.error("✗ 文件哈希验证失败，文件可能已损坏")
            return False
    
    def run(self):
        """执行下载（带重试机制、断点续传和哈希验证）"""
        max_retries = 10
        retry_delay = 5  # 秒
        if not self._acquire_download_lock():
            self.finished.emit(False, "检测到另一个实例正在下载更新，请关闭重复程序后重试")
            return

        try:
            if self.matches_package(self.save_path, self.expected_size_bytes, self.expected_hash, self.hash_algorithm):
                if not self._is_cancelled:
                    self.finished.emit(True, self.save_path)
                return
            opener = build_opener(_DownloadHTTPHandler, _DownloadHTTPSHandler)
            for attempt in range(max_retries):
                response = None
                try:
                    if attempt > 0:
                        logger.info(f"重试下载 (第 {attempt + 1}/{max_retries} 次)")
                        import time
                        time.sleep(retry_delay)
                    
                    # 使用临时文件，下载完成后再重命名
                    temp_path = self.save_path + '.tmp'
                    
                    # 验证部分下载的文件
                    if not self._verify_partial_file(temp_path):
                        logger.warning("部分文件验证失败，将重新下载")
                        downloaded = 0
                    else:
                        # 检查是否有未完成的下载（断点续传）
                        downloaded = 0
                        if os.path.exists(temp_path):
                            downloaded = os.path.getsize(temp_path)
                            logger.info(f"发现未完成的下载，已下载 {downloaded / 1024 / 1024:.2f} MB，尝试断点续传")
                        else:
                            logger.info(f"开始下载...")
                    
                    # 设置请求头支持断点续传
                    headers = {
                        'User-Agent': 'TPQueryTool/3.1.0',
                        'Accept': 'application/octet-stream'
                    }
                    
                    # 如果有已下载的部分，添加 Range 头
                    if downloaded > 0:
                        headers['Range'] = f'bytes={downloaded}-'
                    
                    # 使用更长的超时时间
                    # connect timeout: 10秒, read timeout: 300秒(5分钟)
                    request = Request(self.url, headers=headers)
                    response = opener.open(request, timeout=10)
                    
                    # 检查是否支持断点续传
                    if downloaded > 0:
                        if response.status == 206:
                            # 206 Partial Content - 支持断点续传
                            logger.info("服务器支持断点续传，继续下载")
                            mode = 'ab'  # 追加模式
                        elif response.status == 200:
                            # 200 OK - 不支持断点续传，重新下载
                            logger.warning("服务器不支持断点续传，重新下载")
                            downloaded = 0
                            mode = 'wb'  # 覆盖模式
                            # 删除旧的临时文件
                            if os.path.exists(temp_path):
                                os.remove(temp_path)
                        else:
                            mode = 'wb'
                    else:
                        mode = 'wb'
                    
                    # 获取总大小
                    content_range = response.headers.get('Content-Range')
                    if content_range:
                        # Content-Range: bytes 1000-2000/3000
                        total_size = int(content_range.split('/')[-1])
                    elif response.headers.get('Content-Length'):
                        content_length = int(response.headers['Content-Length'])
                        total_size = downloaded + content_length
                    else:
                        total_size = downloaded

                    if self.expected_size_bytes > 0 and total_size > 0 and total_size != self.expected_size_bytes:
                        logger.warning(
                            f"远端返回文件大小与版本元数据不一致: 响应 {total_size}，"
                            f"元数据 {self.expected_size_bytes}"
                        )
                    
                    logger.info(f"总大小: {total_size / 1024 / 1024:.2f} MB, 已下载: {downloaded / 1024 / 1024:.2f} MB")
                    
                    # 确保目录存在
                    os.makedirs(os.path.dirname(self.save_path), exist_ok=True)
                    
                    # 下载文件
                    with open(temp_path, mode) as f:
                        while True:
                            chunk = response.read(8192)
                            if self._is_cancelled:
                                logger.info("下载已取消")
                                # 不删除临时文件，保留用于断点续传
                                self.finished.emit(False, "下载已取消")
                                return

                            if not chunk:
                                break

                            f.write(chunk)
                            downloaded += len(chunk)
                            self.progress.emit(downloaded, total_size)

                    actual_size = os.path.getsize(temp_path) if os.path.exists(temp_path) else 0
                    expected_size = self.expected_size_bytes or total_size
                    if expected_size > 0 and actual_size != expected_size:
                        logger.error(
                            f"下载文件大小不完整，期望 {expected_size} 字节，实际 {actual_size} 字节"
                        )
                        try:
                            os.remove(temp_path)
                        except Exception as e:
                            logger.error(f"删除不完整文件失败: {e}")

                        if attempt < max_retries - 1:
                            logger.info("将重新下载完整文件...")
                            continue
                        self.finished.emit(False, "下载文件不完整，请重试")
                        return

                    logger.info(f"下载完成，开始验证文件...")
                    
                    # 验证文件哈希
                    if not self._verify_complete_file(temp_path):
                        # 哈希验证失败
                        logger.error("文件哈希验证失败，删除损坏的文件")
                        try:
                            os.remove(temp_path)
                        except Exception as e:
                            logger.error(f"删除损坏文件失败: {e}")
                        
                        # 如果还有重试机会，继续重试
                        if attempt < max_retries - 1:
                            logger.info("将重新下载...")
                            continue
                        else:
                            self.finished.emit(False, "文件哈希验证失败，文件可能已损坏")
                            return
                    
                    # 下载完成且验证通过，重命名临时文件
                    if os.path.exists(self.save_path):
                        os.remove(self.save_path)
                    os.rename(temp_path, self.save_path)
                    
                    logger.info(f"下载完成: {self.save_path} ({downloaded / 1024 / 1024:.2f} MB)")
                    self.finished.emit(True, self.save_path)
                    return  # 成功，退出重试循环
                    
                except (TimeoutError, socket.timeout) as e:
                    logger.error(f"下载超时 (尝试 {attempt + 1}/{max_retries}): {e}")
                    if attempt == max_retries - 1:
                        self.finished.emit(False, f"下载超时，已重试 {max_retries} 次")
                
                except HTTPError as e:
                    logger.error(f"HTTP 错误: {e}")
                    self.finished.emit(False, f"下载失败: {e}")
                    return

                except URLError as e:
                    if isinstance(e.reason, (TimeoutError, socket.timeout)):
                        logger.error(f"下载超时 (尝试 {attempt + 1}/{max_retries}): {e}")
                        if attempt == max_retries - 1:
                            self.finished.emit(False, f"下载超时，已重试 {max_retries} 次")
                        continue

                    logger.error(f"连接失败 (尝试 {attempt + 1}/{max_retries}): {e}")
                    if attempt == max_retries - 1:
                        self.finished.emit(False, f"网络连接失败，请检查网络连接或稍后重试")
                
                except (ssl.SSLError, ConnectionError) as e:
                    logger.error(f"连接失败 (尝试 {attempt + 1}/{max_retries}): {e}")
                    if attempt == max_retries - 1:
                        self.finished.emit(False, "网络连接失败，请检查网络连接或稍后重试")
                
                except Exception as e:
                    logger.error(f"下载失败 (尝试 {attempt + 1}/{max_retries}): {e}")
                    if attempt == max_retries - 1:
                        self.finished.emit(False, f"下载失败: {str(e)}")
                finally:
                    try:
                        if response is not None:
                            response.close()
                    except Exception:
                        pass
        finally:
            self._release_download_lock()


class UpdateDownloader:
    """更新下载器"""
    
    # 下载目录
    DOWNLOAD_DIR = Path.home() / '.TPQueryTool' / 'downloads'
    
    def __init__(self):
        self._remove_empty_download_dir()
        self.download_thread: Optional[DownloadThread] = None
        self._is_downloading = False  # 标记是否正在下载
        self._current_download_url = None  # 当前下载的 URL
    
    def _ensure_download_dir(self):
        """在实际开始下载前创建下载目录。"""
        self.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    def _remove_empty_download_dir(self):
        """仅删除空下载目录，保留任何用户或更新残留文件。"""
        try:
            if self.DOWNLOAD_DIR.is_dir() and not any(self.DOWNLOAD_DIR.iterdir()):
                self.DOWNLOAD_DIR.rmdir()
        except Exception:
            pass
    
    def _clean_temp_files(self):
        """清理残留的临时文件（可选：保留用于断点续传）"""
        try:
            temp_files = list(self.DOWNLOAD_DIR.glob('*.tmp'))
            if temp_files:
                logger.info(f"发现 {len(temp_files)} 个临时文件")
                for temp_file in temp_files:
                    # 检查文件大小和修改时间
                    file_size = temp_file.stat().st_size
                    file_age_hours = (Path(temp_file).stat().st_mtime - 
                                     __import__('time').time()) / -3600
                    
                    # 只删除超过 24 小时的临时文件（保留最近的用于断点续传）
                    if file_age_hours > 24:
                        try:
                            temp_file.unlink()
                            logger.info(f"已删除过期临时文件: {temp_file.name} (已存在 {file_age_hours:.1f} 小时)")
                        except Exception as e:
                            logger.warning(f"删除临时文件失败 {temp_file.name}: {e}")
                    else:
                        logger.info(f"保留临时文件用于断点续传: {temp_file.name} ({file_size / 1024 / 1024:.1f} MB)")
        except Exception as e:
            logger.error(f"清理临时文件失败: {e}")

    def _clean_stale_lock_files(self):
        """启动时清理异常退出留下的死锁文件，避免阻塞断点续传。"""
        try:
            for lock_file in self.DOWNLOAD_DIR.glob('*.lock'):
                pid, _ = _read_download_lock_info(lock_file)
                if pid is not None and _is_process_active(pid):
                    logger.info(f"保留活跃下载锁: {lock_file.name} (pid={pid})")
                    continue

                try:
                    logger.warning(f"清理陈旧下载锁: {lock_file}")
                    lock_file.unlink()
                except FileNotFoundError:
                    continue
                except Exception as e:
                    logger.warning(f"删除下载锁失败 {lock_file.name}: {e}")
        except Exception as e:
            logger.error(f"清理下载锁失败: {e}")
    
    def download(
        self,
        url: str,
        filename: str,
        expected_hash: Optional[str] = None,
        hash_algorithm: str = 'sha256',
        expected_size_bytes: int = 0,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        finished_callback: Optional[Callable[[bool, str], None]] = None
    ) -> DownloadThread:
        """
        下载文件
        
        如果已有相同 URL 的下载在进行中，则复用现有下载线程。
        
        Args:
            url: 下载链接
            filename: 保存的文件名
            expected_hash: 期望的文件哈希值（可选）
            hash_algorithm: 哈希算法（默认 sha256）
            progress_callback: 进度回调 (已下载, 总大小)
            finished_callback: 完成回调 (是否成功, 消息/文件路径)
        
        Returns:
            DownloadThread: 下载线程
        """
        # 检查是否已有相同 URL 的下载在进行中
        if self._is_downloading and self._current_download_url == url:
            logger.info(f"相同 URL 的下载已在进行中，复用现有下载线程")
            
            # 连接新的回调
            if progress_callback:
                self.download_thread.progress.connect(progress_callback)
            
            if finished_callback:
                self.download_thread.finished.connect(finished_callback)
            
            return self.download_thread
        
        # 如果有其他下载在进行中，先取消
        if self._is_downloading and self.download_thread:
            logger.warning(f"取消之前的下载，开始新的下载")
            self.cancel_download()

        self._ensure_download_dir()
        
        save_path = str(self.DOWNLOAD_DIR / filename)
        
        self.download_thread = DownloadThread(
            url,
            save_path,
            expected_hash,
            hash_algorithm,
            expected_size_bytes,
        )
        self._is_downloading = True
        self._current_download_url = url
        
        # 连接完成信号以更新下载状态
        def on_finished(success, result):
            self._is_downloading = False
            self._current_download_url = None
            try:
                if finished_callback:
                    finished_callback(success, result)
            finally:
                self._remove_empty_download_dir()
        
        if progress_callback:
            self.download_thread.progress.connect(progress_callback)
        
        self.download_thread.finished.connect(on_finished)
        
        self.download_thread.start()
        
        return self.download_thread
    
    def cancel_download(self):
        """取消下载"""
        if self.download_thread and self.download_thread.isRunning():
            self.download_thread.cancel()
            # 不等待线程完成，避免阻塞主线程
            # 线程会在下一次检查 _is_cancelled 时自动停止
            # 使用 wait(timeout) 设置超时，避免无限等待
            if not self.download_thread.wait(timeout=1000):  # 最多等待1秒
                logger.warning("下载线程未能在1秒内停止，强制分离")
                self.download_thread.quit()
        
        self._is_downloading = False
        self._current_download_url = None
        self._remove_empty_download_dir()
    
    def is_downloading(self) -> bool:
        """
        检查是否正在下载
        
        Returns:
            bool: True 表示正在下载，False 表示没有下载
        """
        return self._is_downloading and self.download_thread and self.download_thread.isRunning()
    
    def get_downloaded_file(self, filename: str) -> Optional[Path]:
        """
        获取已下载的文件
        
        Args:
            filename: 文件名
        
        Returns:
            Path: 文件路径，不存在返回 None
        """
        file_path = self.DOWNLOAD_DIR / filename
        return file_path if file_path.exists() else None
    
    def clean_old_downloads(self, keep_latest: int = 1):
        """
        清理旧的下载文件
        
        Args:
            keep_latest: 保留最新的几个文件
        """
        try:
            files = sorted(
                self.DOWNLOAD_DIR.glob('*.exe'),
                key=lambda x: x.stat().st_mtime,
                reverse=True
            )
            
            # 删除旧文件
            for file in files[keep_latest:]:
                try:
                    file.unlink()
                    logger.info(f"已删除旧文件: {file}")
                    metadata_file = file.with_name(file.name + '.meta.json')
                    if metadata_file.exists():
                        metadata_file.unlink()
                        logger.info(f"已删除旧元数据文件: {metadata_file}")
                except Exception as e:
                    logger.error(f"删除文件失败 {file}: {e}")
        
        except Exception as e:
            logger.error(f"清理下载目录失败: {e}")
    
    def clean_all_temp_files(self):
        """清理所有临时文件（不考虑时间）"""
        try:
            temp_files = list(self.DOWNLOAD_DIR.glob('*.tmp'))
            if temp_files:
                logger.info(f"清理所有临时文件: {len(temp_files)} 个")
                for temp_file in temp_files:
                    try:
                        temp_file.unlink()
                        logger.info(f"已删除临时文件: {temp_file.name}")
                    except Exception as e:
                        logger.warning(f"删除临时文件失败 {temp_file.name}: {e}")
        except Exception as e:
            logger.error(f"清理临时文件失败: {e}")


class UpdateInstaller:
    """更新安装器"""

    RUNTIME_DIR_NAME = '.tpquerytool-onefile'

    @staticmethod
    def can_apply_update() -> bool:
        """判断当前运行方式是否支持自动覆盖安装。"""
        if getattr(sys, 'frozen', False):
            return True
        if "__compiled__" in globals() or hasattr(sys, "nuitka_binary_dir"):
            return True

        launcher_program = UpdateInstaller.get_launcher_executable_path()
        basename = os.path.basename(launcher_program).lower()
        return launcher_program.lower().endswith('.exe') and basename not in ("python.exe", "pythonw.exe")

    @staticmethod
    def _is_real_executable(path_like: Optional[Union[str, Path]]) -> bool:
        if not path_like:
            return False
        try:
            path = Path(path_like).resolve()
        except Exception:
            return False
        return path.suffix.lower() == '.exe' and path.name.lower() not in ("python.exe", "pythonw.exe")

    @staticmethod
    def _is_runtime_executable(path_like: Optional[Union[str, Path]]) -> bool:
        if not UpdateInstaller._is_real_executable(path_like):
            return False
        try:
            path = Path(path_like).resolve()
        except Exception:
            return False
        runtime_dir_name = UpdateInstaller.RUNTIME_DIR_NAME.lower()
        return any(part.lower() == runtime_dir_name for part in path.parts)

    @staticmethod
    def _get_runtime_root_from_executable(path_like: Optional[Union[str, Path]]) -> Optional[Path]:
        """从当前 onefile 运行体路径回溯到最外层运行目录。"""
        if not UpdateInstaller._is_runtime_executable(path_like):
            return None
        try:
            runtime_dir = Path(path_like).resolve().parent
        except Exception:
            return None

        runtime_dir_name = UpdateInstaller.RUNTIME_DIR_NAME.lower()
        while runtime_dir.parent != runtime_dir and runtime_dir.parent.name.lower() == runtime_dir_name:
            runtime_dir = runtime_dir.parent
        return runtime_dir

    @staticmethod
    def _get_runtime_dir_depth(path_like: Optional[Union[str, Path]]) -> int:
        """统计路径中 onefile 运行目录出现的层级数。"""
        if not UpdateInstaller._is_runtime_executable(path_like):
            return 0
        try:
            path = Path(path_like).resolve()
        except Exception:
            return 0

        runtime_dir_name = UpdateInstaller.RUNTIME_DIR_NAME.lower()
        return sum(1 for part in path.parts if part.lower() == runtime_dir_name)

    @staticmethod
    def _is_relative_to(path: Path, other: Path) -> bool:
        """兼容 Python 3.8 的 Path.is_relative_to 替代实现。"""
        try:
            path.relative_to(other)
            return True
        except ValueError:
            return False

    @staticmethod
    def get_runtime_executable_path() -> Optional[str]:
        """获取当前 onefile 展开的运行体路径。"""
        for candidate in (sys.executable, sys.argv[0] if sys.argv else ""):
            if UpdateInstaller._is_runtime_executable(candidate):
                return str(Path(candidate).resolve())
        return None

    @staticmethod
    def get_runtime_directory_path() -> Optional[str]:
        runtime_exe = UpdateInstaller.get_runtime_executable_path()
        if not runtime_exe:
            return None
        runtime_root = UpdateInstaller._get_runtime_root_from_executable(runtime_exe)
        if runtime_root is not None:
            return str(runtime_root)
        try:
            return str(Path(runtime_exe).resolve().parent)
        except Exception:
            return None

    @staticmethod
    def get_runtime_nesting_depth() -> int:
        """获取当前 onefile 运行体的嵌套层级。"""
        runtime_exe = UpdateInstaller.get_runtime_executable_path()
        return UpdateInstaller._get_runtime_dir_depth(runtime_exe)

    @staticmethod
    def get_runtime_repair_package_path() -> Optional[str]:
        """
        获取可用于自愈的 onefile 安装包路径。

        当运行体已经出现“.tpquerytool-onefile/.tpquerytool-onefile”套娃时，
        最外层运行目录下的同名 exe 就是误拷进去的 onefile 包，可用来回填外层 launcher。
        """
        runtime_exe = UpdateInstaller.get_runtime_executable_path()
        if not runtime_exe:
            return None

        if UpdateInstaller._get_runtime_dir_depth(runtime_exe) <= 1:
            return None

        runtime_root = UpdateInstaller._get_runtime_root_from_executable(runtime_exe)
        if runtime_root is None:
            return None

        candidate = (runtime_root / Path(runtime_exe).name).resolve()
        if not UpdateInstaller._is_real_executable(candidate):
            return None
        if not candidate.exists():
            return None
        if candidate == Path(runtime_exe).resolve():
            return None
        return str(candidate)

    @staticmethod
    def find_stale_nested_runtime_dirs() -> List[str]:
        """查找最外层运行目录中残留的套娃 onefile 目录。"""
        runtime_root_path = UpdateInstaller.get_runtime_directory_path()
        if not runtime_root_path:
            return []

        try:
            runtime_root = Path(runtime_root_path).resolve()
        except Exception:
            return []

        if not runtime_root.exists():
            return []

        nested_dirs: List[Path] = []
        for candidate in runtime_root.rglob(UpdateInstaller.RUNTIME_DIR_NAME):
            try:
                resolved = candidate.resolve()
            except Exception:
                continue

            if resolved == runtime_root:
                continue

            if any(
                resolved == existing or UpdateInstaller._is_relative_to(resolved, existing)
                for existing in nested_dirs
            ):
                continue

            nested_dirs = [
                existing
                for existing in nested_dirs
                if not UpdateInstaller._is_relative_to(existing, resolved)
            ]
            nested_dirs.append(resolved)

        nested_dirs.sort(key=lambda path: len(path.parts))
        return [str(path) for path in nested_dirs]

    @staticmethod
    def cleanup_stale_nested_runtime_dirs() -> List[str]:
        """清理不再使用的套娃 onefile 目录。"""
        if UpdateInstaller.get_runtime_nesting_depth() > 1:
            logger.warning("当前运行体仍处于套娃 onefile 目录中，跳过残留目录清理")
            return []

        removed_dirs: List[str] = []
        for dir_path in UpdateInstaller.find_stale_nested_runtime_dirs():
            try:
                shutil.rmtree(dir_path)
                removed_dirs.append(dir_path)
                logger.warning(f"已清理残留的套娃 onefile 目录: {dir_path}")
            except FileNotFoundError:
                continue
            except Exception as e:
                logger.warning(f"清理残留套娃 onefile 目录失败 {dir_path}: {e}")

        return removed_dirs

    @staticmethod
    def get_launcher_executable_path() -> str:
        """获取真正需要被替换和重启的外层 launcher exe。"""
        candidates = []

        try:
            main_module = sys.modules.get("__main__")
            compiled_info = getattr(main_module, "__compiled__", None)
            original_argv0 = getattr(compiled_info, "original_argv0", None)
            if original_argv0:
                candidates.append(Path(original_argv0).resolve())
        except Exception:
            pass

        if sys.executable:
            candidates.append(Path(sys.executable).resolve())
        if sys.argv and sys.argv[0]:
            candidates.append(Path(sys.argv[0]).resolve())

        runtime_fallback = None
        for candidate in candidates:
            if not UpdateInstaller._is_real_executable(candidate):
                continue
            if UpdateInstaller._is_runtime_executable(candidate):
                runtime_fallback = candidate
                runtime_root = UpdateInstaller._get_runtime_root_from_executable(candidate)
                if runtime_root is None:
                    continue
                inferred_launcher = runtime_root.parent / candidate.name
                if inferred_launcher != candidate and inferred_launcher.suffix.lower() == '.exe':
                    return str(inferred_launcher)
                continue
            return str(candidate)

        if runtime_fallback is not None:
            runtime_root = UpdateInstaller._get_runtime_root_from_executable(runtime_fallback)
            if runtime_root is not None:
                inferred_launcher = runtime_root.parent / runtime_fallback.name
                return str(inferred_launcher)
        if candidates:
            return str(candidates[0])
        return sys.executable

    @staticmethod
    def launch_runtime_self_heal(restart: bool = True) -> bool:
        """检测并修复套娃 onefile 现场，成功拉起外部自愈流程后返回 True。"""
        runtime_depth = UpdateInstaller.get_runtime_nesting_depth()
        if runtime_depth <= 1:
            return False

        runtime_exe = UpdateInstaller.get_runtime_executable_path()
        runtime_root = UpdateInstaller.get_runtime_directory_path()
        launcher_exe = UpdateInstaller.get_launcher_executable_path()
        repair_package = UpdateInstaller.get_runtime_repair_package_path()

        if not repair_package:
            logger.error(
                "检测到套娃 onefile 运行体，但未找到可用于自愈的安装包。"
                f" runtime_exe={runtime_exe}, launcher={launcher_exe}"
            )
            return False

        logger.warning(
            "检测到套娃 onefile 运行体，准备执行自愈。"
            f" runtime_depth={runtime_depth}, runtime_exe={runtime_exe}"
        )
        logger.warning(f"自愈目标 launcher: {launcher_exe}")
        logger.warning(f"自愈安装包: {repair_package}")
        if runtime_root:
            logger.warning(f"待清理运行体根目录: {runtime_root}")

        try:
            UpdateInstaller.launch_update_installer(
                repair_package,
                restart=restart,
                parent_pid=os.getpid(),
            )
            return True
        except Exception as e:
            logger.error(f"启动 onefile 自愈流程失败: {e}", exc_info=True)
            return False

    @staticmethod
    def get_current_executable_path() -> str:
        """向后兼容别名，返回外层 launcher exe。"""
        return UpdateInstaller.get_launcher_executable_path()

    @staticmethod
    def _quote_ps(value: str) -> str:
        return value.replace("'", "''")

    @staticmethod
    def create_update_script(
        new_exe_path: str,
        current_exe_path: str,
        restart: bool = True,
        parent_pid: Optional[int] = None,
    ) -> str:
        """
        创建 PowerShell 更新脚本。
        
        Args:
            new_exe_path: 新版本 exe 路径
            current_exe_path: 当前 exe 路径
            restart: 是否重启程序
            parent_pid: 需要等待退出的主进程 PID
        
        Returns:
            str: 脚本文件路径
        """
        runtime_dir = UpdateInstaller.get_runtime_directory_path() or ""
        managed_download_dir = str(UpdateDownloader.DOWNLOAD_DIR)
        script_path = os.path.join(tempfile.gettempdir(), 'tpquerytool_update.ps1')

        script_content = f"""$ErrorActionPreference = 'Stop'
$ParentPid = {int(parent_pid or 0)}
$LauncherExe = '{UpdateInstaller._quote_ps(current_exe_path)}'
$PackageExe = '{UpdateInstaller._quote_ps(new_exe_path)}'
$BackupExe = '{UpdateInstaller._quote_ps(current_exe_path)}.bak'
$MetadataPath = '{UpdateInstaller._quote_ps(str(Path(new_exe_path).with_name(Path(new_exe_path).name + ".meta.json")))}'
$Restart = {'$true' if restart else '$false'}
$RuntimeDir = '{UpdateInstaller._quote_ps(runtime_dir)}'
$ManagedDownloadDir = '{UpdateInstaller._quote_ps(managed_download_dir)}'
$DownloadDir = Split-Path -Path $PackageExe -Parent

function Write-Log([string]$message) {{
    return
}}

function Wait-ParentExit([int]$targetPid, [int]$timeoutSeconds) {{
    if ($targetPid -le 0) {{
        return $true
    }}
    $deadline = (Get-Date).AddSeconds($timeoutSeconds)
    while ((Get-Date) -lt $deadline) {{
        $process = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
        if (-not $process) {{
            return $true
        }}
        Start-Sleep -Milliseconds 250
    }}
    return $false
}}

function Wait-And-MoveLauncher([string]$launcherPath, [string]$backupPath, [int]$timeoutSeconds) {{
    $deadline = (Get-Date).AddSeconds($timeoutSeconds)
    while ((Get-Date) -lt $deadline) {{
        try {{
            if (-not (Test-Path -LiteralPath $launcherPath)) {{
                Write-Log "launcher 文件当前不存在，跳过备份移动: $launcherPath"
                return $true
            }}
            if (Test-Path -LiteralPath $backupPath) {{
                Remove-Item -LiteralPath $backupPath -Force -ErrorAction SilentlyContinue
            }}
            Move-Item -LiteralPath $launcherPath -Destination $backupPath -Force
            return $true
        }} catch {{
            Start-Sleep -Milliseconds 500
        }}
    }}
    return $false
}}

try {{
    Write-Log "开始安装更新，目标: $LauncherExe"

    if (-not (Test-Path -LiteralPath $PackageExe)) {{
        throw "更新包不存在: $PackageExe"
    }}

    if (-not (Wait-ParentExit -targetPid $ParentPid -timeoutSeconds 12)) {{
        Write-Log "主进程未按时退出，尝试强制结束 PID=$ParentPid"
        Stop-Process -Id $ParentPid -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 1
    }}

    if (-not (Wait-And-MoveLauncher -launcherPath $LauncherExe -backupPath $BackupExe -timeoutSeconds 20)) {{
        throw "等待 launcher 可替换超时: $LauncherExe"
    }}

    Copy-Item -LiteralPath $PackageExe -Destination $LauncherExe -Force
    if (-not (Test-Path -LiteralPath $LauncherExe)) {{
        throw "复制新版本失败: $LauncherExe"
    }}

    if ($RuntimeDir) {{
        try {{
            Remove-Item -LiteralPath $RuntimeDir -Recurse -Force -ErrorAction Stop
            Write-Log "已清理 onefile 运行体目录: $RuntimeDir"
        }} catch {{
            Write-Log "清理 onefile 运行体目录失败(忽略): $RuntimeDir ; $($_.Exception.Message)"
        }}
    }}

    if ($Restart) {{
        Start-Process -FilePath $LauncherExe -WorkingDirectory (Split-Path -Path $LauncherExe -Parent)
    }}

    if (Test-Path -LiteralPath $BackupExe) {{
        Remove-Item -LiteralPath $BackupExe -Force -ErrorAction SilentlyContinue
    }}
    if (Test-Path -LiteralPath $PackageExe) {{
        Remove-Item -LiteralPath $PackageExe -Force -ErrorAction SilentlyContinue
    }}
    if (Test-Path -LiteralPath $MetadataPath) {{
        Remove-Item -LiteralPath $MetadataPath -Force -ErrorAction SilentlyContinue
    }}
    if (
        [string]::Equals($DownloadDir, $ManagedDownloadDir, [System.StringComparison]::OrdinalIgnoreCase) -and
        (Test-Path -LiteralPath $DownloadDir) -and
        -not (Get-ChildItem -LiteralPath $DownloadDir -Force -ErrorAction SilentlyContinue | Select-Object -First 1)
    ) {{
        Remove-Item -LiteralPath $DownloadDir -Force -ErrorAction SilentlyContinue
    }}
    Write-Log "更新安装完成"
}} catch {{
    Write-Log "更新安装失败: $($_.Exception.Message)"
    if ((Test-Path -LiteralPath $BackupExe) -and (-not (Test-Path -LiteralPath $LauncherExe))) {{
        Move-Item -LiteralPath $BackupExe -Destination $LauncherExe -Force -ErrorAction SilentlyContinue
        Write-Log "已回滚 launcher 备份"
    }}
}} finally {{
    Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
}}
"""

        with open(script_path, 'w', encoding='utf-8') as f:
            f.write(script_content)

        logger.info(f"更新脚本已创建: {script_path}")
        return script_path

    @staticmethod
    def launch_update_installer(new_exe_path: str, restart: bool = True, parent_pid: Optional[int] = None) -> str:
        """启动外部 PowerShell 更新脚本，但不在此处退出主程序。"""
        current_exe_path = UpdateInstaller.get_launcher_executable_path()
        logger.info(f"更新目标 launcher: {current_exe_path}")
        runtime_exe = UpdateInstaller.get_runtime_executable_path()
        if runtime_exe:
            logger.info(f"当前运行体: {runtime_exe}")
        runtime_dir = UpdateInstaller.get_runtime_directory_path()
        if runtime_dir:
            logger.info(f"onefile运行体根目录: {runtime_dir}")

        script_path = UpdateInstaller.create_update_script(
            new_exe_path,
            current_exe_path,
            restart=restart,
            parent_pid=parent_pid or os.getpid(),
        )

        subprocess.Popen(
            [
                'powershell',
                '-NoProfile',
                '-ExecutionPolicy', 'Bypass',
                '-WindowStyle', 'Hidden',
                '-File', script_path,
            ],
            creationflags=subprocess.CREATE_NO_WINDOW
        )
        logger.info("更新脚本已启动，等待主程序退出")
        return script_path

    @staticmethod
    def apply_update(new_exe_path: str, restart: bool = True):
        """
        应用更新
        
        Args:
            new_exe_path: 新版本 exe 路径
            restart: 是否重启程序
        """
        try:
            logger.info("=" * 60)
            logger.info("开始应用更新")
            logger.info(f"新版本文件: {new_exe_path}")
            logger.info(f"是否重启: {restart}")
            
            # 检查文件是否存在
            if not os.path.exists(new_exe_path):
                error_msg = f"更新文件不存在: {new_exe_path}"
                logger.error(error_msg)
                raise FileNotFoundError(error_msg)
            
            # 获取文件大小
            file_size = os.path.getsize(new_exe_path)
            logger.info(f"文件大小: {file_size / 1024 / 1024:.2f} MB")
            
            # 获取当前 exe 路径
            if not UpdateInstaller.can_apply_update():
                logger.warning("=" * 60)
                logger.warning("当前运行方式不支持自动覆盖安装，跳过更新")
                logger.warning(f"当前程序: {UpdateInstaller.get_current_executable_path()}")
                logger.warning("=" * 60)
                raise RuntimeError("当前运行方式不支持自动更新")

            logger.info(f"当前程序: {UpdateInstaller.get_current_executable_path()}")

            logger.info("创建并启动更新脚本...")
            script_path = UpdateInstaller.launch_update_installer(
                new_exe_path,
                restart=restart,
                parent_pid=os.getpid(),
            )

            logger.info(f"更新脚本: {script_path}")
            logger.info("=" * 60)
            
            # 退出当前程序
            sys.exit(0)
            
        except Exception as e:
            logger.error(f"应用更新失败: {e}", exc_info=True)
            raise
