"""
逐站刷新以真实序列化计数缓存读写与反序列化，验证减少整包读写后仍保留并发写入和返回候选。
"""

import dataclasses
import pickle
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from app.application.configuration import ChainRuntimeConfig
from app.chain import torrents as torrents_module
from app.chain.base import ChainBase
from app.chain.torrents import TorrentsChain
from app.domain.context import Context, MediaInfo, TorrentInfo
from app.runtime.cache import cache_mutation
from app.schemas.types import MediaType

DOMAIN = "site1.example"
VIDEO_FILE, MUSIC_FILE = "__rss_cache__", "__rss_music_cache__"


def _site() -> dict[str, Any]:
    """
    构造单个合成站点。
    """
    return {"id": 1, "name": "站点1", "domain": f"https://{DOMAIN}/"}


def _torrent(torrent_id: int, *, site: int = 1, music: bool = False, seeders: int = 0) -> TorrentInfo:
    """
    使用稳定详情页 ID 的影视或音乐资源。
    """
    return TorrentInfo(
        site=site, title=f"Resource {site}-{torrent_id}", seeders=seeders,
        category=MediaType.MUSIC.value if music else MediaType.TV.value,
        enclosure=f"https://site{site}.example/download.php?id={torrent_id}",
        page_url=f"https://site{site}.example/details.php?id={torrent_id}",
    )


def _titles(contexts: list[Context]) -> list[str | None]:
    """
    以标题投影候选，便于比较顺序和内容。
    """
    return [context.torrent_info.title if context.torrent_info else None for context in contexts]


@pytest.fixture
def storage() -> dict[str, bytes]:
    """
    以真实 pickle 字节保存的缓存后端存储。
    """
    return {}


@pytest.fixture
def chain(monkeypatch, storage):
    """
    仅替换缓存后端与外部识别边界，并以 Mock 包装真实反序列化与保存以统计调用次数。
    """
    owner = object.__new__(TorrentsChain)
    owner.filecache = SimpleNamespace(get=storage.get, set=storage.__setitem__)
    owner.runtime_config = ChainRuntimeConfig(media_extensions=())
    owner._build_refresh_context = Mock(side_effect=lambda torrent, _stype: Context(torrent_info=torrent))
    # 只统计种子链读取快照时的整包反序列化，用例自身通过 ChainBase 读写不计入
    owner.decodes = Mock(side_effect=pickle.loads)
    monkeypatch.setattr(torrents_module, "pickle", SimpleNamespace(loads=owner.decodes))
    owner.save_cache = Mock(side_effect=lambda cache, filename, **kwargs: ChainBase.save_cache(
        owner, cache, filename, **kwargs))
    monkeypatch.setattr(TorrentsChain, "_refresh_sites_lock", threading.Lock())
    monkeypatch.setattr(TorrentsChain, "_refreshing_sites", set())
    monkeypatch.setattr(torrents_module.TorrentHelper, "is_invalid", lambda _self, url: "invalid" in (url or ""))
    monkeypatch.setattr(torrents_module, "site_request_cooldown", lambda _site: 0)
    return owner


def _seed(storage: dict[str, bytes], video: dict[str, list[Context]], music: dict[str, list[Context]]) -> None:
    """
    写入初始影视与音乐快照。
    """
    storage[VIDEO_FILE] = pickle.dumps(video)
    storage[MUSIC_FILE] = pickle.dumps(music)


def _saved_files(chain) -> list[str]:
    """
    返回本次刷新实际保存的缓存键。
    """
    return [call.args[1] for call in chain.save_cache.call_args_list]


def test_video_only_refresh_decodes_each_snapshot_once_and_skips_unchanged_music(chain, storage):
    """
    仅有影视资源时不预读音乐快照，也不重写本站未变化的音乐快照；影视快照提交时内容未变，复用预读结果。
    """
    _seed(storage, {DOMAIN: [Context(torrent_info=_torrent(1))]},
          {DOMAIN: [Context(torrent_info=_torrent(9, music=True))], "other.example": []})
    music_bytes = storage[MUSIC_FILE]
    chain.rss = Mock(return_value=[_torrent(1, seeders=5), _torrent(2)])
    _, contexts, fact = chain.refresh_site(_site(), stype="rss")
    assert chain.decodes.call_count == 2
    assert _saved_files(chain) == [VIDEO_FILE]
    assert storage[MUSIC_FILE] is music_bytes
    assert _titles(contexts) == ["Resource 1-1", "Resource 1-2", "Resource 1-9"]
    assert contexts[0].torrent_info.seeders == 5
    assert fact["new_candidates"] == 1
    assert chain._build_refresh_context.call_count == 1


def test_empty_fetch_reads_only_under_lock_and_writes_nothing(chain, storage):
    """
    空页无资源变化时跳过预读，两个快照都不重写。
    """
    _seed(storage, {DOMAIN: [Context(torrent_info=_torrent(1))]}, {DOMAIN: []})
    chain.rss = Mock(return_value=[])
    _, contexts, _ = chain.refresh_site(_site(), stype="rss")
    assert chain.decodes.call_count == 2
    assert chain.save_cache.call_count == 0
    assert _titles(contexts) == ["Resource 1-1"]


def test_missing_domain_key_is_still_persisted_once(chain, storage):
    """
    快照缺少本站键时仍写入空列表，持久化结果与逐轮整包保存一致。
    """
    chain.rss = Mock(return_value=[])
    chain.refresh_site(_site(), stype="rss")
    assert sorted(_saved_files(chain)) == sorted([VIDEO_FILE, MUSIC_FILE])
    assert pickle.loads(storage[MUSIC_FILE]) == {DOMAIN: []}
    chain.save_cache.reset_mock()
    chain.refresh_site(_site(), stype="rss")
    assert chain.save_cache.call_count == 0


def test_music_cleanup_trim_and_no_cache_still_rewrite_music(chain, storage):
    """
    无音乐资源时，无效链接清理、容量裁剪与免缓存清空仍会保存音乐快照。
    """
    invalid = _torrent(8, music=True)
    invalid.enclosure = "https://site1.example/invalid"
    _seed(storage, {DOMAIN: []}, {DOMAIN: [Context(torrent_info=invalid), Context(torrent_info=_torrent(9, music=True))]})
    chain.rss = Mock(return_value=[])
    _, contexts, _ = chain.refresh_site(_site(), stype="rss")
    assert _saved_files(chain) == [MUSIC_FILE]
    assert _titles(pickle.loads(storage[MUSIC_FILE])[DOMAIN]) == ["Resource 1-9"]
    assert _titles(contexts) == ["Resource 1-9"]

    _seed(storage, {DOMAIN: []}, {DOMAIN: [Context(torrent_info=_torrent(i, music=True)) for i in range(3)]})
    chain.runtime_config = dataclasses.replace(chain.runtime_config, torrent_cache_size=2)
    chain.save_cache.reset_mock()
    chain.refresh_site(_site(), stype="rss")
    assert _saved_files(chain) == [MUSIC_FILE]
    assert len(pickle.loads(storage[MUSIC_FILE])[DOMAIN]) == 2

    chain.runtime_config = dataclasses.replace(chain.runtime_config, no_cache_site_key="site1")
    chain.save_cache.reset_mock()
    chain.rss = Mock(return_value=[_torrent(1)])
    _, contexts, _ = chain.refresh_site(_site(), stype="rss")
    assert sorted(_saved_files(chain)) == sorted([VIDEO_FILE, MUSIC_FILE])
    assert pickle.loads(storage[MUSIC_FILE])[DOMAIN] == []
    assert _titles(contexts) == ["Resource 1-1"]


def test_music_resources_decode_once_and_write_both_files(chain, storage):
    """
    含音乐资源时两类快照均预读并保存，提交时复用未变化的预读结果，返回影视在前、音乐在后的候选。
    """
    _seed(storage, {DOMAIN: []}, {DOMAIN: [Context(torrent_info=_torrent(9, music=True))]})
    chain.rss = Mock(return_value=[_torrent(1), _torrent(9, music=True), _torrent(10, music=True)])
    _, contexts, fact = chain.refresh_site(_site(), stype="rss")
    assert chain.decodes.call_count == 2
    assert sorted(_saved_files(chain)) == sorted([VIDEO_FILE, MUSIC_FILE])
    assert _titles(contexts) == ["Resource 1-1", "Resource 1-9", "Resource 1-10"]
    assert fact["new_candidates"] == 2


def test_writes_between_fetch_and_commit_are_preserved(chain, storage):
    """
    抓取与识别期间其他站点和人工修正写入的快照，在提交时重读合并而不被覆盖。
    """
    _seed(storage, {DOMAIN: [Context(torrent_info=_torrent(1), media_info=MediaInfo(title="原识别"))]},
          {DOMAIN: []})

    def rss(**_kwargs):
        """
        抓取期间另一站点并行写入影视与音乐快照。
        """
        with cache_mutation("torrent-snapshots"):
            video, music = ChainBase.load_cache(chain, VIDEO_FILE), ChainBase.load_cache(chain, MUSIC_FILE)
            video["site2.example"] = [Context(torrent_info=_torrent(1, site=2))]
            music["site2.example"] = [Context(torrent_info=_torrent(2, site=2, music=True))]
            ChainBase.save_cache(chain, video, VIDEO_FILE)
            ChainBase.save_cache(chain, music, MUSIC_FILE)
        return [_torrent(1, seeders=7), _torrent(2)]

    def identify(torrent, _stype):
        """
        预读之后、提交之前人工修正本站已有资源的识别结果。
        """
        with cache_mutation("torrent-snapshots"):
            video = ChainBase.load_cache(chain, VIDEO_FILE)
            video[DOMAIN][0].media_info = MediaInfo(title="人工修正")
            ChainBase.save_cache(chain, video, VIDEO_FILE)
        return Context(torrent_info=torrent)

    chain.rss = rss
    chain._build_refresh_context.side_effect = identify
    _, contexts, _ = chain.refresh_site(_site(), stype="rss")
    # 影视快照在预读后被修改，提交时内容摘要不同而重新反序列化；音乐快照未预读
    assert chain.decodes.call_count == 3
    video, music = pickle.loads(storage[VIDEO_FILE]), pickle.loads(storage[MUSIC_FILE])
    assert _titles(video["site2.example"]) == ["Resource 2-1"]
    assert _titles(music["site2.example"]) == ["Resource 2-2"]
    assert video[DOMAIN][0].media_info.title == "人工修正"
    assert video[DOMAIN][0].torrent_info.seeders == 7
    assert _titles(contexts) == ["Resource 1-1", "Resource 1-2"]


def test_refresh_reuses_preread_snapshot_across_sequential_cycles(chain, storage):
    """
    连续多轮刷新时每轮每个快照最多反序列化一次，前一轮保存的新内容在下一轮可见。
    """
    _seed(storage, {DOMAIN: []}, {DOMAIN: []})
    for cycle in range(3):
        chain.decodes.reset_mock()
        chain.rss = Mock(return_value=[_torrent(cycle + 1), _torrent(cycle + 10, music=True)])
        _, contexts, _ = chain.refresh_site(_site(), stype="rss")
        assert chain.decodes.call_count == 2
        assert len(contexts) == 2 * (cycle + 1)
    assert _titles(pickle.loads(storage[VIDEO_FILE])[DOMAIN]) == ["Resource 1-1", "Resource 1-2", "Resource 1-3"]


def test_corrupt_snapshot_is_not_reused_and_is_rewritten(chain, storage):
    """
    无法解析的快照按空缓存处理且不参与复用，提交时重新读取并写入有效快照。
    """
    storage[VIDEO_FILE] = b"not a pickle"
    storage[MUSIC_FILE] = pickle.dumps({DOMAIN: []})
    chain.rss = Mock(return_value=[_torrent(1)])
    _, contexts, _ = chain.refresh_site(_site(), stype="rss")
    assert chain.decodes.call_count == 3
    assert _titles(contexts) == ["Resource 1-1"]
    assert _titles(pickle.loads(storage[VIDEO_FILE])[DOMAIN]) == ["Resource 1-1"]
