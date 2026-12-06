"""
验证顺序读取的单遍摘要与页缓存回收建议。
"""

import hashlib
import mmap
import os
from pathlib import Path

import pytest

from app.adapters.system import fileio
from app.adapters.system.fileio import DropBehindReader, drop_page_cache, streaming_digests

PAGE = mmap.PAGESIZE
SEQUENTIAL = 2
DONTNEED = 4


@pytest.fixture
def fadvise_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int, int, int]]:
    """
    以记录函数替换 os.posix_fadvise，跨平台提供 Linux 建议常量。
    """
    calls: list[tuple[int, int, int, int]] = []

    def record(fd: int, offset: int, length: int, advice: int) -> None:
        """
        记录一次建议调用。
        """
        calls.append((fd, offset, length, advice))

    monkeypatch.setattr(os, "posix_fadvise", record, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_SEQUENTIAL", SEQUENTIAL, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", DONTNEED, raising=False)
    return calls


def _write(tmp_path: Path, size: int) -> tuple[Path, bytes]:
    """
    写入确定性的伪随机内容。
    """
    content = (hashlib.sha256(b"seed").digest() * (size // 32 + 1))[:size]
    path = tmp_path / f"sample-{size}.bin"
    path.write_bytes(content)
    return path, content


@pytest.mark.parametrize("size", [0, 1, 4095, 4096, 10_000, 65_537])
@pytest.mark.parametrize("prefix", [1, 4096, 5000, 1_000_000])
def test_streaming_digests_match_hashlib_for_full_and_prefix(tmp_path, size, prefix):
    """
    完整与前缀摘要和 hashlib 一次性计算一致，覆盖空文件、前缀长于文件及非整缓冲区大小。
    """
    path, content = _write(tmp_path, size)

    digests = streaming_digests(
        path,
        {"sha1": hashlib.sha1, "md5": hashlib.md5, "prefix": hashlib.sha1},
        {"prefix": prefix},
        buffer_size=4096,
        drop_lag=PAGE,
    )

    assert digests == {
        "sha1": hashlib.sha1(content).hexdigest(),
        "md5": hashlib.md5(content).hexdigest(),
        "prefix": hashlib.sha1(content[:prefix]).hexdigest(),
    }


def test_streaming_digests_zero_prefix_means_full_and_prefix_only_stops_early(tmp_path):
    """
    前缀为 0 等同完整摘要；只有前缀摘要时读到最长前缀即停止。
    """
    path, content = _write(tmp_path, 50_000)

    assert streaming_digests(path, {"a": hashlib.sha1}, {"a": 0})["a"] == (
        hashlib.sha1(content).hexdigest()
    )

    reads: list[int] = []
    original = DropBehindReader.readinto

    def counting_readinto(self, buffer):
        """
        记录实际读取量。
        """
        count = original(self, buffer)
        reads.append(count)
        return count

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(DropBehindReader, "readinto", counting_readinto)
        digests = streaming_digests(
            path, {"a": hashlib.sha1}, {"a": 5000}, buffer_size=4096
        )
    assert digests["a"] == hashlib.sha1(content[:5000]).hexdigest()
    assert sum(reads) == 8192


def test_streaming_digests_rejects_unknown_prefix_name(tmp_path):
    """
    前缀映射引用未知摘要名称时直接报错。
    """
    path, _content = _write(tmp_path, 10)
    with pytest.raises(KeyError):
        streaming_digests(path, {"a": hashlib.sha1}, {"b": 1})


def test_streaming_digests_drop_page_aligned_ranges_behind_cursor(tmp_path, fadvise_calls):
    """
    顺序预读建议先发出；回收区间按页对齐、连续且始终落后读取游标，最后回收整个文件。
    """
    lag = 4 * PAGE
    size = 40 * PAGE + 123
    path, content = _write(tmp_path, size)

    digests = streaming_digests(
        path, {"sha1": hashlib.sha1}, buffer_size=PAGE, drop_lag=lag
    )

    assert digests["sha1"] == hashlib.sha1(content).hexdigest()
    assert fadvise_calls[0][1:] == (0, 0, SEQUENTIAL)
    assert fadvise_calls[-1][1:] == (0, 0, DONTNEED)
    behind = fadvise_calls[1:-1]
    assert behind, "读取过程中应回收已消费页"
    expected_start = 0
    for _fd, offset, length, advice in behind:
        assert advice == DONTNEED
        assert offset % PAGE == 0 and length % PAGE == 0 and length >= lag
        assert offset == expected_start
        expected_start = offset + length
    # 每次回收时游标至少领先回收终点一个滞后距离，结束前不会回收最后 lag 字节
    assert expected_start <= size - lag


def test_drop_page_cache_aligns_consumed_range(fadvise_calls):
    """
    起点向下对齐以包含上一段遗留的不完整页，终点向下对齐，不足一页时不调用。
    """
    drop_page_cache(7, PAGE + 10, 3 * PAGE)
    drop_page_cache(7, 10, PAGE - 20)
    drop_page_cache(7, 5, 0)

    assert fadvise_calls == [
        (7, PAGE, 3 * PAGE, DONTNEED),
        (7, 0, 0, DONTNEED),
    ]


def test_reader_release_and_seek_back_for_retry(tmp_path, fadvise_calls):
    """
    分片确认后回收全部已消费页；重试回退后重读的页在下次确认时再次回收。
    """
    path, content = _write(tmp_path, 10 * PAGE)
    with DropBehindReader(open(path, "rb"), drop_lag=64 * PAGE) as reader:
        fd = reader.fileno()
        assert reader.read(3 * PAGE + 5) == content[: 3 * PAGE + 5]
        reader.seek(PAGE)
        assert reader.tell() == PAGE
        assert reader.read(4 * PAGE) == content[PAGE : 5 * PAGE]
        reader.release_consumed()
        reader.release_consumed()
    assert fadvise_calls == [
        (fd, 0, 0, SEQUENTIAL),
        (fd, 0, 5 * PAGE, DONTNEED),
        (fd, 0, 0, DONTNEED),
    ]


def test_missing_posix_fadvise_is_noop(tmp_path, monkeypatch):
    """
    macOS/Windows 等没有 posix_fadvise 的平台上读取结果不变。
    """
    monkeypatch.delattr(os, "posix_fadvise", raising=False)
    path, content = _write(tmp_path, 3 * PAGE + 1)

    digests = streaming_digests(path, {"sha1": hashlib.sha1}, buffer_size=PAGE, drop_lag=PAGE)

    assert digests["sha1"] == hashlib.sha1(content).hexdigest()
    drop_page_cache(0, 0, PAGE)
    fileio.advise_sequential(0)


def test_posix_fadvise_oserror_is_ignored(tmp_path, monkeypatch):
    """
    建议调用失败时静默忽略，不影响摘要。
    """
    calls: list[int] = []

    def fail(_fd: int, _offset: int, _length: int, advice: int) -> None:
        """
        模拟不支持建议的文件系统。
        """
        calls.append(advice)
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(os, "posix_fadvise", fail, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_SEQUENTIAL", SEQUENTIAL, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", DONTNEED, raising=False)
    path, content = _write(tmp_path, 8 * PAGE)

    digests = streaming_digests(path, {"sha1": hashlib.sha1}, buffer_size=PAGE, drop_lag=PAGE)

    assert digests["sha1"] == hashlib.sha1(content).hexdigest()
    assert SEQUENTIAL in calls and DONTNEED in calls
