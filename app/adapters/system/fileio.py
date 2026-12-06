"""
大文件顺序读取的页缓存回收与单遍摘要。

上传前的校验摘要和分片上传都会完整顺序读取源文件；默认情况下读过的干净页留在
页缓存中，受内存限制的容器会因此反复触达 cgroup 上限，并把进程匿名内存挤进交换区。
本模块在读取游标之后按固定滞后距离调用 ``POSIX_FADV_DONTNEED`` 回收已消费的页，
读完再回收整个文件的干净缓存。

建议性调用遵循以下约束：
- ``DONTNEED`` 忽略不完整的页，且不会回收脏页，因此只对已消费区间按页对齐后调用；
- ``SEQUENTIAL`` 让内核对整个文件加倍预读；``NOREUSE`` 自 Linux 6.3 起只影响映射页，不能替代回收；
- 建议不具约束力，``os.posix_fadvise`` 在 macOS/Windows 上不存在，此时全部退化为空操作。

这些都是阻塞的常规文件读取，调用方必须在工作线程或同步端点中执行，不得放到事件循环上。
"""

import io
import mmap
import os
from collections.abc import Buffer, Callable, Mapping
from pathlib import Path
from types import TracebackType
from typing import Optional, Protocol, Self, Union

# 单遍摘要复用的读取缓冲区大小为 4 MiB，大于 2047 字节的更新会让 hashlib 释放 GIL。
DEFAULT_BUFFER_SIZE = 4 * 1024 * 1024
# 回收位置落后读取游标 32 MiB，避免刚预读、尚未消费的页被提前丢弃。
DEFAULT_DROP_LAG = 32 * 1024 * 1024

# 可包装的二进制只读文件：带缓冲的 open(path, "rb") 或无缓冲的 FileIO。
ReadableFile = Union[io.BufferedIOBase, io.RawIOBase]


class Digest(Protocol):
    """
    单遍摘要所需的 hashlib 兼容摘要对象。
    """

    def update(self, data: Buffer, /) -> None:
        """
        追加摘要内容。
        """

    def hexdigest(self) -> str:
        """
        返回十六进制摘要。
        """


def _page_size() -> int:
    """
    返回系统内存页字节数，页缓存回收区间按此对齐。
    """
    return mmap.PAGESIZE


def _fadvise(fd: int, offset: int, length: int, advice_name: str) -> None:
    """
    在支持的平台上发出文件访问建议，不支持或调用失败时静默忽略。

    :param fd: 已打开文件的描述符
    :param offset: 建议区间起点
    :param length: 建议区间长度；0 表示直到文件末尾
    :param advice_name: ``os`` 模块中的建议常量名
    """
    fadvise = getattr(os, "posix_fadvise", None)
    advice = getattr(os, advice_name, None)
    if fadvise is None or advice is None:
        return
    try:
        fadvise(fd, offset, length, advice)
    except OSError:
        # 建议性调用失败（如管道、不支持的文件系统）不影响读取结果。
        return


def advise_sequential(fd: int) -> None:
    """
    提示内核整个文件将被顺序读取，以加大预读窗口。

    :param fd: 已打开文件的描述符
    """
    _fadvise(fd, 0, 0, "POSIX_FADV_SEQUENTIAL")


def drop_page_cache(fd: int, offset: int, length: int) -> None:
    """
    回收已消费区间的干净页缓存。

    起点向下对齐到整页，使上一段遗留的不完整页一并回收；终点向下对齐，未读完的尾页留给
    后续回收。长度为 0 时按 POSIX 语义回收到文件末尾（含最后一个不完整页）。
    脏页不会被回收，调用只是建议；不支持的平台上为空操作。

    :param fd: 已打开文件的描述符
    :param offset: 已消费区间起点
    :param length: 已消费区间长度；0 表示直到文件末尾
    """
    page = _page_size()
    start = max(offset, 0) // page * page
    if length == 0:
        _fadvise(fd, start, 0, "POSIX_FADV_DONTNEED")
        return
    end = (offset + length) // page * page
    if end <= start:
        return
    _fadvise(fd, start, end - start, "POSIX_FADV_DONTNEED")


class DropBehindReader:
    """
    顺序读取文件并在游标之后滞后回收页缓存的文件对象包装。

    提供 ``read``、``readinto``、``seek``、``tell`` 和 ``fileno``，可直接交给
    ``oss2.SizedFileAdapter`` 或 requests 流式上传。回退定位（如分片失败重试）只会让
    重新读取的数据来自磁盘，不影响内容；关闭时回收整个文件的干净缓存并关闭底层文件。
    """

    def __init__(self, raw: ReadableFile, *, drop_lag: int = DEFAULT_DROP_LAG) -> None:
        """
        接管已打开的二进制文件，并提示内核顺序预读。

        :param raw: 以二进制只读方式打开的文件，所有权转交本对象并在 close 时关闭
        :param drop_lag: 回收位置落后读取游标的字节数，同时作为批量回收的最小粒度
        """
        self._raw = raw
        self._fd = raw.fileno()
        self._drop_lag = max(drop_lag, _page_size())
        self._position = raw.tell()
        self._dropped = self._position // _page_size() * _page_size()
        advise_sequential(self._fd)

    def __enter__(self) -> Self:
        """
        进入上下文并返回自身。
        """
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        """
        退出上下文时回收缓存并关闭文件。
        """
        self.close()

    def fileno(self) -> int:
        """
        返回底层文件描述符。
        """
        return self._fd

    def tell(self) -> int:
        """
        返回当前读取位置。
        """
        return self._position

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        """
        移动读取位置；回退到已回收区间时同步回退回收水位。

        :param offset: 偏移量
        :param whence: 偏移基准，同 ``io.IOBase.seek``
        :return: 新的绝对位置
        """
        self._position = self._raw.seek(offset, whence)
        page = _page_size()
        self._dropped = min(self._dropped, self._position // page * page)
        return self._position

    def read(self, size: Optional[int] = -1) -> bytes:
        """
        读取数据并按滞后距离回收已消费的页缓存。

        :param size: 最多读取的字节数；None 或负数表示读取剩余内容
        :return: 读取到的字节；到达文件末尾返回空字节
        """
        data = self._raw.read(-1 if size is None else size) or b""
        self._advance(len(data))
        return data

    def readinto(self, buffer: Buffer) -> int:
        """
        读取数据到调用方缓冲区并按滞后距离回收已消费的页缓存。

        :param buffer: 可写缓冲区
        :return: 实际读取的字节数
        """
        count = self._raw.readinto(buffer) or 0
        self._advance(count)
        return count

    def release_consumed(self) -> None:
        """
        立即回收当前位置之前尚未回收的全部已消费页，用于分片确认上传后。
        """
        if self._position > self._dropped:
            drop_page_cache(self._fd, self._dropped, self._position - self._dropped)
            self._dropped = self._position // _page_size() * _page_size()

    def close(self) -> None:
        """
        回收整个文件的干净缓存并关闭底层文件；重复调用安全。
        """
        if self._raw.closed:
            return
        try:
            drop_page_cache(self._fd, 0, 0)
        finally:
            self._raw.close()

    def _advance(self, count: int) -> None:
        """
        推进读取位置，滞后部分累计满一个滞后距离时批量回收。

        :param count: 本次读取的字节数
        """
        self._position += count
        target = self._position - self._drop_lag
        if target - self._dropped >= self._drop_lag:
            drop_page_cache(self._fd, self._dropped, target - self._dropped)
            self._dropped = target // _page_size() * _page_size()


def streaming_digests(
    path: Path,
    factories: Mapping[str, Callable[[], Digest]],
    prefix_bytes: Optional[Mapping[str, int]] = None,
    *,
    buffer_size: int = DEFAULT_BUFFER_SIZE,
    drop_lag: int = DEFAULT_DROP_LAG,
) -> dict[str, str]:
    """
    单遍读取文件，同时计算多个完整摘要与前缀摘要。

    复用同一缓冲区读取，读取游标之后按滞后距离回收已消费页，结束时回收整个文件的干净缓存。
    只请求前缀摘要时读到最长前缀即停止。

    :param path: 待读取的本地文件
    :param factories: 摘要名称到摘要对象工厂的映射，如 ``hashlib.sha1``
    :param prefix_bytes: 摘要名称到前缀字节数的映射；未列出、None 或非正数表示整个文件，
        前缀长于文件时等同完整摘要
    :param buffer_size: 每次读取的缓冲区字节数
    :param drop_lag: 回收位置落后读取游标的字节数
    :return: 摘要名称到小写十六进制摘要的映射
    :raises KeyError: prefix_bytes 包含 factories 中不存在的名称
    :raises OSError: 文件无法打开或读取
    """
    limits: dict[str, Optional[int]] = {name: None for name in factories}
    for name, prefix in (prefix_bytes or {}).items():
        if name not in limits:
            raise KeyError(name)
        limits[name] = prefix if prefix and prefix > 0 else None
    stop_at: Optional[int] = None
    if limits and all(limit is not None for limit in limits.values()):
        stop_at = max(limit for limit in limits.values() if limit is not None)

    digests = {name: factory() for name, factory in factories.items()}
    view = memoryview(bytearray(max(buffer_size, 1)))
    position = 0
    with DropBehindReader(open(path, "rb", buffering=0), drop_lag=drop_lag) as reader:
        while stop_at is None or position < stop_at:
            count = reader.readinto(view)
            if not count:
                break
            chunk = view[:count]
            for name, digest in digests.items():
                limit = limits[name]
                if limit is None:
                    digest.update(chunk)
                elif position < limit:
                    digest.update(chunk[: limit - position])
            position += count
    return {name: digest.hexdigest() for name, digest in digests.items()}
