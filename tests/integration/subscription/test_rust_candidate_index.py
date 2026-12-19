"""
验证 Rust 候选索引的可选接入和站点缓存恢复路径。
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.adapters.system import rust as rust_accel
from app.application.subscription.candidates import (
    CacheCandidateIndex,
    configure_candidate_index_accelerator,
    reset_candidate_index_accelerator,
)
from app.chain.torrents import TorrentsChain
from app.domain.context import Context, TorrentInfo
from app.runtime.config import settings
from app.schemas.types import MediaSource


@pytest.fixture(autouse=True)
def _candidate_index_port():
    """
    为每个用例装配统一 Rust 端口，并在结束时撤销全局状态。
    """
    configure_candidate_index_accelerator(rust_accel)
    yield
    reset_candidate_index_accelerator()


class _FakeRustIndex:
    """
    模拟 Rust 紧凑索引，用于验证宿主适配不依赖本机扩展版本。
    """

    def __init__(self, rows: list[tuple[list[tuple[str, str]], list[str]]]) -> None:
        """
        保存测试行并提供与 PyO3 绑定相同的最小方法。
        """
        self.rows = rows

    def positions(self, source: str | None, media_id: str | None, title: str) -> list[int]:
        """
        按测试行复现身份和标题位置查询。
        """
        result = []
        for position, (identities, titles) in enumerate(self.rows):
            if source and media_id and (source, media_id) in identities:
                result.append(position)
            elif title and any(title in candidate for candidate in titles):
                result.append(position)
        return result

    def to_bytes(self) -> bytes:
        """
        返回可放入缓存条目的测试字节串。
        """
        return b"fake-index"

    def identity_count(self) -> int:
        """
        返回测试身份键数量。
        """
        return sum(len({identity for identity, _ in identities}) for identities, _ in self.rows)

    def title_row_count(self) -> int:
        """
        返回测试标题行数量。
        """
        return sum(bool(titles) for _, titles in self.rows)


class _FakeRustModule:
    """
    提供候选索引构建与恢复函数的测试模块。
    """

    @staticmethod
    def is_available() -> bool:
        """
        声明测试扩展可用。
        """
        return True

    @staticmethod
    def build_cache_candidate_index(rows: list[tuple[list[tuple[str, str]], list[str]]]) -> _FakeRustIndex:
        """
        构造测试索引。
        """
        return _FakeRustIndex(rows)

    @staticmethod
    def load_cache_candidate_index(_payload: bytes) -> _FakeRustIndex:
        """
        从测试字节串恢复固定索引。
        """
        return _FakeRustIndex([([("themoviedb", "100")], [])])


class _BrokenRustIndex:
    """
    模拟 Rust 句柄异常，用于验证 Python 兜底不会把异常扩散到业务链。
    """

    def positions(self, _source: str | None, _media_id: str | None, _title: str) -> list[int]:
        """
        抛出查询错误。
        """
        raise RuntimeError("broken positions")

    def to_bytes(self) -> bytes:
        """
        抛出序列化错误。
        """
        raise RuntimeError("broken serialization")


class _BrokenRustModule:
    """
    提供失败构建、恢复和查询句柄的测试模块。
    """

    @staticmethod
    def is_available() -> bool:
        """
        声明测试扩展可用以进入异常路径。
        """
        return True

    @staticmethod
    def build_cache_candidate_index(_rows: object) -> _BrokenRustIndex:
        """
        构造会失败的测试句柄。
        """
        raise RuntimeError("broken builder")

    @staticmethod
    def load_cache_candidate_index(_payload: bytes) -> _BrokenRustIndex:
        """
        返回会失败的恢复句柄。
        """
        raise RuntimeError("broken loader")


def _context() -> Context:
    """
    构造包含身份和标题的最小候选上下文。
    """
    return Context(
        meta_info=None,
        media_info=SimpleNamespace(media_source=MediaSource.TMDB, media_id="100"),
        torrent_info=TorrentInfo(title="测试剧 S01E01"),
    )


def test_cache_candidate_index_uses_optional_rust_index(monkeypatch):
    """
    Rust 扩展可用时，索引查询和序列化都走紧凑句柄。
    """
    monkeypatch.setattr(settings, "RUST_ACCEL", True)
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: True)
    monkeypatch.setattr(rust_accel, "_moviepilot_rust", _FakeRustModule())

    index = CacheCandidateIndex([_context()])

    assert index.positions(("themoviedb", "100"), "") == [0]
    assert index.serialize() == b"fake-index"
    assert index._identities == {}


def test_candidate_snapshot_restores_serialized_index_without_site_decode(monkeypatch):
    """
    已持久化 Rust 索引的站点目录读取时不再反序列化完整候选列表。
    """
    monkeypatch.setattr(settings, "RUST_ACCEL", True)
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: True)
    monkeypatch.setattr(rust_accel, "_moviepilot_rust", _FakeRustModule())
    chain = object.__new__(TorrentsChain)
    chain.filecache = SimpleNamespace(get=lambda filename: storage.get(filename))
    storage: dict[str, bytes] = {}
    filename = TorrentsChain._rss_file
    storage[filename] = chain._encode_cache(filename, {"site": [_context()]})
    assert isinstance(chain._decode_site_directory(storage[filename])["site"], tuple)
    assert CacheCandidateIndex.from_serialized(b"fake-index") is not None
    decode_site = Mock(wraps=chain._decode_site)
    monkeypatch.setattr(chain, "_decode_site", decode_site)

    snapshot = chain._load_candidate_snapshot(filename, None)

    assert decode_site.call_count == 0
    assert snapshot.indexes["site"].positions(("themoviedb", "100"), "") == [0]


def test_cache_candidate_index_keeps_python_fallback_when_rust_is_missing_or_fails(monkeypatch):
    """
    Rust 能力缺失或异常时沿用 Python 索引，查询错误不污染订阅主流程。
    """
    no_rust = SimpleNamespace()
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: False)
    monkeypatch.setattr(rust_accel, "_moviepilot_rust", no_rust)
    title_context = _context()
    title_context.media_info = None
    fallback = CacheCandidateIndex([title_context])
    assert fallback.positions(None, "测试剧") == [0]
    assert fallback.serialize() is None
    assert CacheCandidateIndex.from_serialized(b"missing") is None

    broken = _BrokenRustModule()
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: True)
    monkeypatch.setattr(rust_accel, "_moviepilot_rust", broken)
    failed_build = CacheCandidateIndex([_context()])
    assert failed_build.positions(("themoviedb", "100"), "") == [0]
    assert CacheCandidateIndex.from_serialized(b"broken") is None

    broken_index = _BrokenRustIndex()
    failed_query = CacheCandidateIndex.__new__(CacheCandidateIndex)
    failed_query._rust_index = broken_index
    failed_query._identities = {}
    failed_query._titles = {}
    assert failed_query.positions(("themoviedb", "100"), "") == []
    assert failed_query.serialize() is None


def test_cache_candidate_index_respects_rust_accel_global_toggle(monkeypatch):
    """
    关闭 RUST_ACCEL 后，候选索引不调用扩展并保留 Python 查询路径。
    """
    monkeypatch.setattr(settings, "RUST_ACCEL", False)
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: False)
    monkeypatch.setattr(rust_accel, "_moviepilot_rust", _FakeRustModule())
    title_context = _context()
    title_context.media_info = None

    index = CacheCandidateIndex([title_context])

    assert index._rust_index is None
    assert index.positions(None, "测试剧") == [0]
    assert index.serialize() is None
