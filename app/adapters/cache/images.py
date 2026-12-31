"""
代理图片的容量回收。只处理能按完整 URL 重新获取的缓存文件，保留原有按天清理策略。
"""

import os
import re
import stat
from concurrent.futures import Future
from contextlib import suppress
from contextvars import Context
from functools import lru_cache
from pathlib import Path
from threading import Lock

from app.runtime.thread import ThreadHelper

_IMAGE = re.compile(r"proxy_[0-9a-f]{16}\.[a-zA-Z0-9_-]{1,32}")
_BYTE_LIMIT = 512 * 1024 * 1024
_FILE_LIMIT = 16_384
_REVIEW_BYTES = 16 * 1024 * 1024
_REVIEW_FILES = 256


def trim(directory: Path) -> None:
    """
    超过容量时按最近使用时间淘汰至九成，给下一批写入留出余量。读写失败留待下次核算。

    :param directory: 只检查该层的普通代理图片文件
    """
    rows = []
    try:
        if directory.is_symlink():
            return
        with os.scandir(directory) as entries:
            for entry in entries:
                if not _IMAGE.fullmatch(entry.name):
                    continue
                with suppress(OSError):
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        rows.append((max(info.st_atime_ns, info.st_mtime_ns), entry.path, info))
    except OSError:
        return
    size = sum(info.st_size for _, _, info in rows)
    count = len(rows)
    if size <= _BYTE_LIMIT and count <= _FILE_LIMIT:
        return
    for _, path, info in sorted(rows):
        if size <= _BYTE_LIMIT * 9 // 10 and count <= _FILE_LIMIT * 9 // 10:
            break
        with suppress(OSError):
            # 跳过扫描后被读过、重写、替换或清理的文件。
            current = os.lstat(path)
            if current != info or current.st_atime_ns != info.st_atime_ns or directory.is_symlink():
                continue
            os.unlink(path)
            size -= info.st_size
            count -= 1


class _Usage:
    """
    同一缓存目录的同步和异步写入共享计数，限制后台扫描频率和并发。
    """

    def __init__(self) -> None:
        """
        初次写入时核算已有缓存，后续达到新增字节或文件门槛后再核算。
        """
        self._lock = Lock()
        self._bytes = 0
        self._writes = _REVIEW_FILES
        self._pending: Future[None] | None = None

    def record(self, directory: Path, size: int) -> None:
        """
        仅传递目录给宿主线程池，不保留图片内容和成员上下文。

        :param directory: 当前图片缓存目录
        :param size: 本次落盘的字节数
        """
        with self._lock:
            self._bytes += size
            self._writes += 1
            if self._bytes < _REVIEW_BYTES and self._writes < _REVIEW_FILES:
                return
            if self._pending and not self._pending.done():
                return
            try:
                self._pending = Context().run(ThreadHelper().submit, trim, directory)
                self._writes = self._bytes = 0
            except RuntimeError:
                # 宿主关闭期间不再调度，已成功写入的图片仍然可用。
                return


@lru_cache(maxsize=8)
def _usage(_directory: Path) -> _Usage:
    """
    按目录隔离容量计数器，同时限制已失效配置的占用。

    :param _directory: 缓存目录
    :return: 该目录的共享计数器
    """
    return _Usage()


def record_write(base: Path, region: str, key: str, size: int) -> None:
    """
    仅为代理图片的直系文件名登记容量，不处理其它缓存或嵌套路径。

    :param base: 缓存根目录
    :param region: 文件缓存区域
    :param key: 缓存文件名
    :param size: 已成功写入的字节数
    """
    if region == "images" and _IMAGE.fullmatch(key):
        directory = base / region
        _usage(directory).record(directory, size)
