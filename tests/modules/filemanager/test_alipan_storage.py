"""
验证阿里云盘秒传摘要与分片上传的页缓存回收。
"""

import hashlib
import mmap
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

import pytest

from app.modules.filemanager.storages.alipan import AliPan
from app.schemas.file import FileItem

# 阿里云盘上传固定按 10 MiB 分片。
ALIPAN_CHUNK_SIZE = 10 * 1024 * 1024


def _legacy_sha1(filepath: Path, size: Optional[int] = None) -> str:
    """
    重现改造前的完整或前缀 SHA1 计算，作为兼容基准。
    """
    sha1 = hashlib.sha1()
    with open(filepath, "rb") as f:
        if size:
            sha1.update(f.read(size))
        else:
            while chunk := f.read(8192):
                sha1.update(chunk)
    return sha1.hexdigest()


@pytest.mark.parametrize("size", [None, 0, 1, 1000, 10_000_000])
def test_sha1_helpers_match_legacy_digests(tmp_path, size):
    """
    完整摘要、前缀摘要与秒传内容摘要和改造前一致。
    """
    local_file = tmp_path / "sample.mkv"
    local_file.write_bytes(hashlib.sha256(b"alipan").digest() * 40_000)

    assert AliPan._calc_sha1(local_file, size) == _legacy_sha1(local_file, size)
    assert AliPan._calculate_content_hash(local_file) == _legacy_sha1(local_file)


def test_upload_drops_page_cache_after_each_part_read(tmp_path, monkeypatch):
    """
    每个分片读入内存后回收其页缓存，重试复用内存数据，关闭时回收整个文件。
    """
    page = mmap.PAGESIZE
    content = (hashlib.sha256(b"parts").digest() * (ALIPAN_CHUNK_SIZE // 16 + page))[
        : 2 * ALIPAN_CHUNK_SIZE + 2 * page + 7
    ]
    local_file = tmp_path / "Test.Movie.mkv"
    local_file.write_bytes(content)
    events: list[tuple[Any, ...]] = []

    def record(_fd: int, offset: int, length: int, advice: int) -> None:
        """
        记录页缓存建议调用。
        """
        events.append(("fadvise", offset, length, advice))

    monkeypatch.setattr(os, "posix_fadvise", record, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_SEQUENTIAL", 2, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)

    attempts: dict[int, int] = {}

    def upload_part(upload_url: str, data: bytes):
        """
        第一个分片首次失败，验证重试使用同一份内存数据。
        """
        part_num = int(upload_url.rsplit("/", 1)[-1])
        attempts[part_num] = attempts.get(part_num, 0) + 1
        events.append(("part", part_num, data))
        status = 500 if part_num == 1 and attempts[part_num] == 1 else 200
        return SimpleNamespace(status_code=status, text="retry")

    storage = object.__new__(AliPan)
    part_info_list = [
        {"part_number": number, "upload_url": f"https://upload/{number}"} for number in (1, 2, 3)
    ]
    storage._create_file = lambda **_kwargs: {
        "file_id": "file",
        "upload_id": "upload",
        "part_info_list": part_info_list,
    }
    storage._list_uploaded_parts = lambda **_kwargs: {"uploaded_parts": []}
    storage._refresh_upload_urls = lambda **kwargs: [
        {"upload_url": f"https://upload/{kwargs['part_numbers'][0]}"}
    ]
    storage._upload_part = upload_part
    storage._complete_upload = lambda **_kwargs: {"file_id": "file", "name": local_file.name, "type": "file"}
    target_dir = FileItem(storage="alipan", type="dir", path="/movies/", fileid="root", drive_id="drive")

    with patch(
        "app.modules.filemanager.storages.alipan.transfer_process",
        return_value=lambda _progress: None,
    ):
        assert storage.upload(target_dir, local_file) is not None

    parts = [event for event in events if event[0] == "part"]
    assert [event[1] for event in parts] == [1, 1, 2, 3]
    assert parts[0][2] is parts[1][2]
    assert b"".join(event[2] for event in parts[1:]) == content
    assert events[0] == ("fadvise", 0, 0, 2)
    assert events[-1] == ("fadvise", 0, 0, 4)
    consumed = 0
    first_attempts = [index for index, event in enumerate(events) if event[0] == "part"]
    first_attempts = [first_attempts[0], first_attempts[2], first_attempts[3]]
    for index in first_attempts:
        consumed += len(events[index][2])
        drop = events[index - 1]
        assert drop[0] == "fadvise" and drop[3] == 4
        assert drop[1] % page == 0 and drop[2] % page == 0
        assert drop[1] + drop[2] == consumed // page * page
