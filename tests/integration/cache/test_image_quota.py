"""
同步与异步代理图片文件缓存的容量回收测试。
"""

import asyncio
import os
from concurrent.futures import Future
from unittest.mock import Mock

from app.adapters.cache import images
from app.adapters.cache.backends import AsyncFileBackend, FileBackend


def test_only_proxy_images_enter_accounting(tmp_path, monkeypatch):
    """
    普通分区和自定义图片不触发容量统计，代理图片在原子写入后按字节登记。

    :param tmp_path: 隔离的缓存根目录
    :param monkeypatch: 观察同步和异步文件写入共用的统计入口
    """
    record = Mock()
    monkeypatch.setattr(images, "record_write", record)
    sync = FileBackend(tmp_path)
    asynchronous = AsyncFileBackend(tmp_path)
    name = "proxy_1234567890abcdef.jpg"
    sync.set(name, b"metadata", region="local-media")
    asyncio.run(asynchronous.set("custom.jpg", b"custom", region="images"))
    record.assert_not_called()
    sync.set(name, b"one", region="images")
    record.assert_called_once_with(tmp_path, "images", name, 3)
    record.reset_mock()
    asyncio.run(asynchronous.set(name, b"second", region="images"))
    record.assert_called_once_with(tmp_path, "images", name, 6)


def test_reclaim_only_cold_proxy_files(tmp_path, monkeypatch):
    """
    容量不足时只回收冷代理图。自定义文件、软链接、子目录、近期访问和其它区域保持原状。
    """
    directory = tmp_path / "images"
    directory.mkdir()
    files = [directory / f"proxy_{index:016x}.jpg" for index in range(4)]
    for number, path in enumerate(files, 1):
        path.write_bytes(b"data")
        os.utime(path, (number, number))
    os.utime(files[0], (100, 1))
    other = directory / "custom.jpg"
    other.write_bytes(b"custom")
    link = directory / "proxy_abcdef0123456789.jpg"
    link.symlink_to(other)
    nested = directory / "proxy_ffeeddcc00112233.jpg"
    nested.mkdir()
    monkeypatch.setattr(images, "_BYTE_LIMIT", 14)
    images.trim(directory)
    assert [path.exists() for path in files] == [True, False, True, True]
    assert link.is_symlink() and other.read_bytes() == b"custom" and nested.is_dir()
    monkeypatch.setattr(images, "_FILE_LIMIT", 2)
    images.trim(directory)
    assert [path.exists() for path in files] == [True, False, False, False]
    assert link.is_symlink() and nested.is_dir()


def test_shared_image_write_budget_and_repopulation(tmp_path, monkeypatch):
    """
    共用写入门槛，确认两种读者在回收后都能正常未命中、回填。
    """
    pending = []

    class Pool:
        """
        保留待核算目录，让用例控制清理与读写交错。
        """

        def submit(self, callback, directory):
            """
            记录一次后台任务及完成通知。
            """
            future = Future()
            pending.append((callback, directory, future))
            return future

    monkeypatch.setattr(images, "ThreadHelper", Pool)
    monkeypatch.setattr(images, "_REVIEW_FILES", 2)
    monkeypatch.setattr(images, "_BYTE_LIMIT", 5)
    backend = FileBackend(tmp_path)
    reader = AsyncFileBackend(tmp_path)
    first = "proxy_1234567890abcdef.jpg"
    second = "proxy_fedcba0987654321.png"
    backend.set(first, b"only", region="plugins")
    backend.set("custom.jpg", b"other", region="images")
    assert not pending
    backend.set(first, b"one", region="images")
    os.utime(tmp_path / "images" / first, (1, 1))
    asyncio.run(reader.set(second, b"two", region="images"))
    assert len(pending) == 1
    callback, directory, future = pending.pop()
    callback(directory)
    future.set_result(None)
    assert backend.get(first, region="images") is None
    assert asyncio.run(reader.get(first, region="images")) is None
    assert backend.get(second, region="images") == b"two"
    assert backend.get(first, region="plugins") == b"only"
    assert backend.get("custom.jpg", region="images") == b"other"
    asyncio.run(reader.set(first, b"new", region="images"))
    assert backend.get(first, region="images") == b"new"
    assert len(pending) == 1
