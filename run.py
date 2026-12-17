"""
Query Tool - Launcher Script
启动查询工具
"""
from __future__ import annotations

import os
import sys

# 添加项目根目录到 Python 路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _set_windows_appusermodel_id() -> None:
    """为 GUI 进程设置稳定的 Windows 任务栏身份。"""
    if sys.platform != "win32":
        return

    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("TPQueryTool.Desktop")
    except Exception:
        pass


def _restore_windows_standard_streams() -> None:
    """Expose redirected pipes to packaged workers using the Windows GUI launcher."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return

    import _winapi
    import msvcrt

    process = _winapi.GetCurrentProcess()
    for name, handle_id, mode, flags in (
        ("stdin", _winapi.STD_INPUT_HANDLE, "r", os.O_RDONLY),
        ("stdout", _winapi.STD_OUTPUT_HANDLE, "w", os.O_WRONLY),
        ("stderr", _winapi.STD_ERROR_HANDLE, "w", os.O_WRONLY),
    ):
        if getattr(sys, name) is not None:
            continue

        stream = None
        try:
            handle = _winapi.GetStdHandle(handle_id)
            if handle not in (None, 0, _winapi.INVALID_HANDLE_VALUE):
                duplicate = _winapi.DuplicateHandle(process, handle, process, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
                try:
                    fd = msvcrt.open_osfhandle(duplicate, flags | os.O_BINARY)
                except OSError:
                    _winapi.CloseHandle(duplicate)
                    raise
                stream = os.fdopen(fd, mode, encoding="utf-8")
        except OSError:
            pass

        if stream is None:
            stream = open(os.devnull, mode, encoding="utf-8")
        setattr(sys, name, stream)


def _dispatch_internal_command() -> int | None:
    from query_tool.utils.siot_debug.internal_cli import dispatch_internal_command

    return dispatch_internal_command(sys.argv[1:])


if __name__ == "__main__":
    _restore_windows_standard_streams()
    _set_windows_appusermodel_id()
    exit_code = _dispatch_internal_command()
    if exit_code is not None:
        raise SystemExit(exit_code)

    from query_tool.main import main

    main()
