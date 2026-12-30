"""
市场制品的有界下载、文件校验和异常回收。
"""

import io
import stat
import zipfile
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import pytest

from app.adapters.system import archive


@pytest.mark.parametrize("name", ["/root", "../outside", "repo/../bad", "C:/bad", "a\\bad", "symlink"])
def test_market_archive_rejects_unsafe_members(name):
    """
    在提取任何一个文件之前拒绝路径越界和链接。
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        entry = zipfile.ZipInfo(name)
        if name == "symlink":
            entry.external_attr = stat.S_IFLNK << 16
        package.writestr(entry, b"text")
    with pytest.raises(ValueError, match="非法"), archive.open_archive(buffer.getvalue()):
        pytest.fail("不允许读取非法文件")


def test_market_archive_checks_limits_and_closes_stream(tmp_path, monkeypatch):
    """
    原文及压缩包均按块写入，并限制 ZIP 目录与展开体积。
    """
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("demo.bin", b"x" * 170000)
    response = archive.Download(200)
    response.append(data.getvalue())
    target = tmp_path / "demo.bin"
    with archive.open_archive(response) as package:
        archive.extract(package, package.infolist()[0], target)
    assert response.file.closed and target.stat().st_size == 170000
    archive.save(b"test", target)
    assert target.read_bytes() == b"test"
    with pytest.raises(ValueError, match="下载失败"):
        archive.payload(archive.Download(404))
    for key in ("_MAX_ENTRIES", "_MAX_MEMBER", "_MAX_TOTAL", "_MAX_DOWNLOAD"):
        with monkeypatch.context() as changes:
            changes.setattr(archive, key, 0)
            with pytest.raises(ValueError), archive.open_archive(data.getvalue()):
                pytest.fail("拒绝超限数据")


@pytest.mark.asyncio
async def test_market_download_interrupted(monkeypatch):
    """
    同异步传输中途超限时回收候选文件。
    """
    files = []

    def temporary():
        """
        记录临时文件所有权。
        """
        files.append(io.BytesIO())
        return files[-1]

    @contextmanager
    def get(**_):
        """
        同步读取多个小块。
        """
        yield SimpleNamespace(status_code=200, iter_content=lambda **_: [b"a", b"bc"])

    @asynccontextmanager
    async def async_get(**_):
        """
        异步读取多个小块。
        """
        async def blocks(**_):
            """
            模拟第二块溢出。
            """
            yield b"a"
            yield b"bc"

        yield SimpleNamespace(status_code=200, aiter_bytes=blocks)

    monkeypatch.setattr(archive, "TemporaryFile", temporary)
    monkeypatch.setattr(archive, "_MAX_DOWNLOAD", 2)
    with pytest.raises(ValueError, match="上限"):
        archive.download(SimpleNamespace(get_stream=get), "test")
    with pytest.raises(ValueError, match="上限"):
        await archive.async_download(SimpleNamespace(get_stream=async_get), "test")
    assert len(files) == 2 and all(stream.closed for stream in files)
