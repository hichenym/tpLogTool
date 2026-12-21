"""Own a remote session, its subprocess tree, pipes and download staging files."""
from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

from query_tool.utils.internal_launch import build_internal_command


class _JobLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
    ]


class _ExtendedJobLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _JobLimits), ("io_counters", ctypes.c_uint64 * 6),
        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
    ]


class _JobAccounting(ctypes.Structure):
    _fields_ = [
        ("times", ctypes.c_int64 * 4), ("page_faults", wintypes.DWORD),
        ("total_processes", wintypes.DWORD), ("active_processes", wintypes.DWORD),
        ("terminated_processes", wintypes.DWORD),
    ]


def _create_windows_job(process_handle):
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    api.CreateJobObjectW.restype = wintypes.HANDLE
    api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    api.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
    ]
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    job = api.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = _ExtendedJobLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)) or not (
        api.AssignProcessToJobObject(job, process_handle)
    ):
        error = ctypes.WinError(ctypes.get_last_error())
        api.CloseHandle(job)
        raise error
    return api, job


class SessionProcess:
    def __init__(self):
        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._closing = False
        self._closed = False
        self._job = None
        self._reader = None
        self._staging = {}
        self._stopped = False
        windows = os.name == "nt"
        self._process = subprocess.Popen(
            build_internal_command("--siot-subprocess-runner"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if windows else 0,
            start_new_session=not windows,
        )
        try:
            if windows:
                # The runner cannot start a device helper before the first stdin request.
                self._job = _create_windows_job(int(self._process._handle))
        except Exception:
            self._process.kill()
            self._process.communicate()
            raise

    @property
    def stdout(self):
        return self._process.stdout

    def poll(self):
        return self._process.poll()

    def start_reader(self, target, *args):
        self._reader = threading.Thread(target=target, args=(self, *args), daemon=True)
        try:
            self._reader.start()
        except Exception:
            self._reader = None
            raise

    def send(self, payload):
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock:
            if self._stopped or self._closing:
                raise RuntimeError("远程会话已停止")
            self._process.stdin.write(data)
            self._process.stdin.flush()

    def staging_directory(self, download_root):
        root = Path(download_root).expanduser().resolve()
        with self._lock:
            if self._stopped or self._closing:
                raise RuntimeError("远程会话已停止")
            if root not in self._staging:
                root.mkdir(parents=True, exist_ok=True)
                self._staging[root] = tempfile.TemporaryDirectory(prefix=".tp-download-", dir=root)
            return self._staging[root].name

    def stop(self):
        """Terminate only the tree belonging to this session."""
        with self._lock:
            if self._stopped:
                return
            if self._job:
                api, job = self._job
                if not api.TerminateJobObject(job, 1):
                    raise ctypes.WinError(ctypes.get_last_error())
            elif os.name != "nt":
                try:
                    os.killpg(self._process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self._stopped = True

    def _release_windows_job(self, *, wait_for_exit):
        with self._lock:
            api, job = self._job
            try:
                if wait_for_exit:
                    deadline = time.monotonic() + 2
                    accounting = _JobAccounting()
                    while api.QueryInformationJobObject(job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
                        if not accounting.active_processes or time.monotonic() >= deadline:
                            break
                        time.sleep(0.01)
            finally:
                if not api.CloseHandle(job):
                    raise ctypes.WinError(ctypes.get_last_error())
                self._job = None
                self._stopped = True

    def close(self, grace=0):
        with self._close_lock:
            if self._closed:
                return
            with self._lock:
                self._closing = True
            self._close_resources(grace)
            self._closed = True

    def _close_resources(self, grace):
        errors = []

        def attempt(operation, *args, **kwargs):
            try:
                operation(*args, **kwargs)
            except Exception as exc:
                errors.append(exc)
                return False
            return True

        if grace:
            try:
                self._process.wait(timeout=grace)
            except Exception:
                pass

        try:
            self.stop()
        except Exception as exc:
            if self._job is None:
                errors.append(exc)

        if self._job is not None:
            attempt(self._release_windows_job, wait_for_exit=self._stopped)
        if not self._stopped:
            attempt(self._process.kill)

        attempt(self._process.stdin.close)
        exited = attempt(self._process.wait, timeout=3)
        if exited and os.name == "nt":
            attempt(self._process._handle.Close)

        if self._reader is not None:
            if self._reader is threading.current_thread():
                self._reader = None
            else:
                attempt(self._reader.join, timeout=2)
                if self._reader.is_alive():
                    errors.append(TimeoutError("远程会话输出线程尚未结束"))
                else:
                    self._reader = None
        if self._reader is None:
            attempt(self._process.stdout.close)

        if exited and self._job is None and self._reader is None:
            for root, directory in list(self._staging.items()):
                if attempt(directory.cleanup):
                    del self._staging[root]
        if errors:
            raise RuntimeError(f"清理远程会话失败: {errors[0]}") from errors[0]
