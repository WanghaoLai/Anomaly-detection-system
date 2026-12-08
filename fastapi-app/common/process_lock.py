"""仅使用标准库实现的跨平台进程文件锁。"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator

try:  # POSIX
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows 分支覆盖
    _fcntl = None

try:  # Windows
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX 分支覆盖
    _msvcrt = None


def _acquire(stream: BinaryIO) -> None:
    if _fcntl is not None:
        _fcntl.flock(stream.fileno(), _fcntl.LOCK_EX)
        return
    if _msvcrt is not None:
        # msvcrt.locking 从当前文件位置开始锁定指定字节；锁文件必须至少
        # 含一个字节。非阻塞重试保持与 POSIX flock 的等待语义一致。
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
            os.fsync(stream.fileno())
        while True:
            stream.seek(0)
            try:
                _msvcrt.locking(stream.fileno(), _msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                time.sleep(0.05)
    raise RuntimeError("当前平台不支持进程文件锁")


def _release(stream: BinaryIO) -> None:
    if _fcntl is not None:
        _fcntl.flock(stream.fileno(), _fcntl.LOCK_UN)
        return
    if _msvcrt is not None:
        stream.seek(0)
        _msvcrt.locking(stream.fileno(), _msvcrt.LK_UNLCK, 1)
        return
    raise RuntimeError("当前平台不支持进程文件锁")


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    """阻塞取得文件锁，并保证异常路径也会释放。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        _acquire(stream)
        try:
            yield
        finally:
            _release(stream)
