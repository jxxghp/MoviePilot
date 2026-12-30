"""
插件与技能市场共用的有界制品下载、归档校验及成员复制。
"""

import io
import shutil
import stat
import struct
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryFile
from typing import Any, BinaryIO

import anyio

CHUNK = 65536
_MAX_DOWNLOAD = 256 * 1024**2
_MAX_MEMBER = 128 * 1024**2
_MAX_TOTAL = 512 * 1024**2
_MAX_ENTRIES = 16384


class Download:
    """
    使用匿名临时文件持有成功响应，转交消费者前关闭网络连接。
    """

    def __init__(self, status: int):
        """
        非成功响应无需分配文件。
        """
        self.status_code = status
        self.file = TemporaryFile() if status == 200 else None

    def append(self, chunk: bytes) -> None:
        """
        按实际接收字节限制写入，包括 HTTP 解压后的内容。
        """
        if self.file is None or self.file.tell() + len(chunk) > _MAX_DOWNLOAD:
            raise ValueError("市场制品超出下载上限")
        self.file.write(chunk)

    def close(self) -> None:
        """
        释放匿名文件，可重复调用。
        """
        if self.file is not None:
            self.file.close()


def download(client: Any, url: str) -> Download:
    """
    同步流式接收制品，异常时回收部分下载。
    """
    with client.get_stream(url=url, raise_exception=True) as response:
        result = Download(response.status_code)
        try:
            if result.file is not None:
                for block in response.iter_content(chunk_size=CHUNK):
                    result.append(block)
            return result
        except BaseException:
            result.close()
            raise


async def async_download(client: Any, url: str) -> Download:
    """
    异步读取网络并等待每次磁盘写入，取消时清理候选。
    """
    async with client.get_stream(url=url, raise_exception=True) as response:
        result: Download = await anyio.to_thread.run_sync(Download, response.status_code)
        try:
            if result.file is not None:
                async for block in response.aiter_bytes(chunk_size=CHUNK):
                    await anyio.to_thread.run_sync(result.append, block)
            return result
        except BaseException:
            result.close()
            raise


def payload(response: Any) -> BinaryIO:
    """
    接管临时文件，兼容注入的旧字节响应。调用方负责关闭。
    """
    if isinstance(response, Download):
        if response.file is None:
            raise ValueError("制品下载失败")
        response.file.seek(0)
        return response.file
    return io.BytesIO(response if isinstance(response, bytes) else response.content)


def save(response: Any, target: Path) -> None:
    """
    将非归档制品流式复制到安装暂存目录。
    """
    with payload(response) as source:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as output:
            shutil.copyfileobj(source, output, CHUNK)


def _check_directory(stream: BinaryIO) -> None:
    """
    在 ZipFile 构造全部成员之前限制中央目录大小和成员数。市场制品不需要超大 ZIP64。
    """
    size = stream.seek(0, 2)
    if size > _MAX_DOWNLOAD:
        raise ValueError("市场制品过大")
    stream.seek(max(0, size - 65557))
    end = stream.read(65557)
    offset = end.rfind(b"PK\x05\x06")
    if offset < 0 or offset + 22 > len(end):
        raise ValueError("压缩包不完整")
    count, length = struct.unpack_from("<HI", end, offset + 10)
    if count > _MAX_ENTRIES or length > 4 * 1024**2 or end[max(0, offset - 20):offset - 16] == b"PK\x06\x07":
        raise ValueError("压缩包目录超出上限")
    stream.seek(0)


def _validate(zf: zipfile.ZipFile) -> None:
    """
    校验所有路径和成员类型，禁止父目录、链接、盘符、重复成员和异常展开量。
    """
    names = set()
    total = 0
    for info in zf.infolist():
        name = info.orig_filename
        parts = name.removesuffix("/").split("/")
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (name in names or "\\" in name or "\x00" in name or ":" in name or PureWindowsPath(name).drive
                or any(part in ("", ".", "..") for part in parts) or kind not in (0, stat.S_IFREG, stat.S_IFDIR)):
            raise ValueError(f"非法 Release 压缩包成员：{name}")
        names.add(name)
        total += info.file_size
        if info.file_size > _MAX_MEMBER or total > _MAX_TOTAL or len(names) > _MAX_ENTRIES:
            raise ValueError("压缩包展开量超出上限")


@contextmanager
def open_archive(response: Any) -> Iterator[zipfile.ZipFile]:
    """
    先预检所有成员再允许安装。调用完成、提前返回或异常时都关闭源文件。
    """
    with payload(response) as source:
        _check_directory(source)
        with zipfile.ZipFile(source) as zf:
            _validate(zf)
            yield zf


def extract(zf: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path) -> None:
    """
    在已校验的目标树中写入单一成员，复核可用空间、实际字节数和 ZIP CRC。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if info.file_size > min(shutil.disk_usage(target.parent).free, _MAX_MEMBER):
        raise ValueError("制品过大或磁盘空间不足")
    with zf.open(info) as source, target.open("wb") as output:
        shutil.copyfileobj(source, output, CHUNK)
        if output.tell() != info.file_size:
            raise ValueError("压缩包成员不完整")
