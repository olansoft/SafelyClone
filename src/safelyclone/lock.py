"""跨平台单实例运行锁（ContextManager）。

锁是 <backup_root>/safelyclone-lock 目录（os.mkdir 原子创建），owner 文件记录
持有者 PID。持有者进程存活 → 抛 LockError；持有者已退出或 owner 内容非法 →
视为残留锁，记 WARNING 后清除并接管。退出上下文时删除锁目录。
"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
from pathlib import Path

__all__ = ["LOCK_DIR_NAME", "LockError", "RunLock", "process_alive"]

LOCK_DIR_NAME = "safelyclone-lock"
OWNER_FILE_NAME = "owner"

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


class LockError(Exception):
    """无法获取运行锁（另一实例正在运行，或锁目录无法创建）。"""


def process_alive(pid: int) -> bool:
    """判断 PID 对应的进程是否仍在运行。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # 进程存在但当前用户无权发信号
        return True
    except OSError:
        return False
    return True


def _windows_process_alive(pid: int) -> bool:
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    except AttributeError:
        return False

    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_bool
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


class RunLock:
    """<backup_root>/safelyclone-lock 运行锁，用法：`with RunLock(root, logger):`。"""

    def __init__(self, backup_root: Path, logger: logging.Logger) -> None:
        self.lock_dir = Path(backup_root) / LOCK_DIR_NAME
        self.logger = logger
        self._acquired = False

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self.release()
        return False

    def acquire(self) -> None:
        try:
            os.mkdir(self.lock_dir)
        except FileExistsError:
            self._take_over_stale_lock()
        except OSError as exc:
            self.logger.error("无法创建运行锁目录 %s: %s", self.lock_dir, exc)
            raise LockError(f"无法创建运行锁目录 {self.lock_dir}: {exc}") from exc

        try:
            with open(self.lock_dir / OWNER_FILE_NAME, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(f"{os.getpid()}\n")
        except OSError as exc:
            self.logger.error("无法写入运行锁 owner 文件: %s", exc)
            shutil.rmtree(self.lock_dir, ignore_errors=True)
            raise LockError(f"无法写入运行锁 owner 文件: {exc}") from exc

        self._acquired = True

    def _take_over_stale_lock(self) -> None:
        pid = self._read_owner_pid()
        if pid is not None and process_alive(pid):
            self.logger.error("获取运行锁失败：另一实例正在运行（PID %s），本轮退出", pid)
            raise LockError(f"另一实例正在运行（PID {pid}）")

        self.logger.warning("发现残留运行锁（PID %s 已退出），自动清除后接管", "未知" if pid is None else pid)
        shutil.rmtree(self.lock_dir, ignore_errors=True)
        try:
            os.mkdir(self.lock_dir)
        except OSError as exc:
            self.logger.error("无法重建运行锁目录 %s: %s", self.lock_dir, exc)
            raise LockError(f"无法重建运行锁目录 {self.lock_dir}: {exc}") from exc

    def _read_owner_pid(self) -> int | None:
        try:
            raw = (self.lock_dir / OWNER_FILE_NAME).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        tokens = raw.split()
        if not tokens or not tokens[0].isdigit():
            return None
        try:
            return int(tokens[0])
        except ValueError:
            return None

    def release(self) -> None:
        if not self._acquired:
            return
        shutil.rmtree(self.lock_dir, ignore_errors=True)
        self._acquired = False
