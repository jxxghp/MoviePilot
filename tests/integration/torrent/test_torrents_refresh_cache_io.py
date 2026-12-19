"""
使用真实缓存格式验证单站读写、旧数据迁移及并发合并。
"""

import asyncio
import dataclasses
import pickle
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.configuration import ChainRuntimeConfig
from app.chain import torrents as torrents_module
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
    将同步及异步缓存后端接到同一份字节存储，隔离外部识别。
    """
    owner = object.__new__(TorrentsChain)
    owner.filecache = SimpleNamespace(get=storage.get, set=storage.__setitem__)
    owner.async_filecache = SimpleNamespace(
        get=AsyncMock(side_effect=storage.get),
        set=AsyncMock(side_effect=storage.__setitem__),
    )
    owner.runtime_config = ChainRuntimeConfig(media_extensions=())
    owner._build_refresh_context = Mock(side_effect=lambda torrent, _stype: Context(torrent_info=torrent))
    owner.save_cache = Mock(wraps=owner.save_cache)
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


def test_video_refresh_migrates_legacy_snapshot_and_skips_unchanged_music(chain, storage):
    """
    旧影视快照写回时迁移为分站格式，其他站点候选完整保留，未变的音乐文件不重写。
    """
    other = Context(torrent_info=_torrent(8, site=2), media_info=MediaInfo(title="保留旧识别"))
    _seed(storage, {DOMAIN: [Context(torrent_info=_torrent(1))], "site2.example": [other]},
          {DOMAIN: [Context(torrent_info=_torrent(9, music=True))], "other.example": []})
    music_bytes = storage[MUSIC_FILE]
    chain.rss = Mock(return_value=[_torrent(1, seeders=5), _torrent(2)])
    _, contexts, fact = chain.refresh_site(_site(), stype="rss")
    assert _saved_files(chain) == [VIDEO_FILE]
    assert all(
        isinstance(value, bytes) or (
            isinstance(value, tuple)
            and len(value) == 2
            and all(isinstance(item, bytes) for item in value)
        )
        for value in chain._load_snapshot(VIDEO_FILE).cache.values()
    )
    assert chain.load_cache(VIDEO_FILE)["site2.example"] == [other]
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
    assert chain.save_cache.call_count == 0
    assert _titles(contexts) == ["Resource 1-1"]


def test_missing_domain_key_is_still_persisted_once(chain, storage):
    """
    快照缺少本站键时仍写入空列表，持久化结果与逐轮整包保存一致。
    """
    chain.rss = Mock(return_value=[])
    chain.refresh_site(_site(), stype="rss")
    assert sorted(_saved_files(chain)) == sorted([VIDEO_FILE, MUSIC_FILE])
    assert chain.load_cache(MUSIC_FILE) == {DOMAIN: []}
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
    assert _titles(chain.load_cache(MUSIC_FILE)[DOMAIN]) == ["Resource 1-9"]
    assert _titles(contexts) == ["Resource 1-9"]

    _seed(storage, {DOMAIN: []}, {DOMAIN: [Context(torrent_info=_torrent(i, music=True)) for i in range(3)]})
    chain.runtime_config = dataclasses.replace(chain.runtime_config, torrent_cache_size=2)
    chain.save_cache.reset_mock()
    chain.refresh_site(_site(), stype="rss")
    assert _saved_files(chain) == [MUSIC_FILE]
    assert len(chain.load_cache(MUSIC_FILE)[DOMAIN]) == 2

    chain.runtime_config = dataclasses.replace(chain.runtime_config, no_cache_site_key="site1")
    chain.save_cache.reset_mock()
    chain.rss = Mock(return_value=[_torrent(1)])
    _, contexts, _ = chain.refresh_site(_site(), stype="rss")
    assert sorted(_saved_files(chain)) == sorted([VIDEO_FILE, MUSIC_FILE])
    assert chain.load_cache(MUSIC_FILE)[DOMAIN] == []
    assert _titles(contexts) == ["Resource 1-1"]


def test_music_resources_write_both_files(chain, storage):
    """
    含音乐资源时两类快照均预读并保存，提交时复用未变化的预读结果，返回影视在前、音乐在后的候选。
    """
    _seed(storage, {DOMAIN: []}, {DOMAIN: [Context(torrent_info=_torrent(9, music=True))]})
    chain.rss = Mock(return_value=[_torrent(1), _torrent(9, music=True), _torrent(10, music=True)])
    _, contexts, fact = chain.refresh_site(_site(), stype="rss")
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
            video, music = chain.load_cache(VIDEO_FILE), chain.load_cache(MUSIC_FILE)
            video["site2.example"] = [Context(torrent_info=_torrent(1, site=2))]
            music["site2.example"] = [Context(torrent_info=_torrent(2, site=2, music=True))]
            chain.save_cache(video, VIDEO_FILE)
            chain.save_cache(music, MUSIC_FILE)
        return [_torrent(1, seeders=7), _torrent(2)]

    def identify(torrent, _stype):
        """
        预读之后、提交之前人工修正本站已有资源的识别结果。
        """
        with cache_mutation("torrent-snapshots"):
            video = chain.load_cache(VIDEO_FILE)
            video[DOMAIN][0].media_info = MediaInfo(title="人工修正")
            chain.save_cache(video, VIDEO_FILE)
        return Context(torrent_info=torrent)

    chain.rss = rss
    chain._build_refresh_context.side_effect = identify
    _, contexts, _ = chain.refresh_site(_site(), stype="rss")
    video, music = chain.load_cache(VIDEO_FILE), chain.load_cache(MUSIC_FILE)
    assert _titles(video["site2.example"]) == ["Resource 2-1"]
    assert _titles(music["site2.example"]) == ["Resource 2-2"]
    assert video[DOMAIN][0].media_info.title == "人工修正"
    assert video[DOMAIN][0].torrent_info.seeders == 7
    assert _titles(contexts) == ["Resource 1-1", "Resource 1-2"]


def test_refresh_reuses_preread_snapshot_across_sequential_cycles(chain, storage):
    """
    连续刷新只展开本站影视和音乐各一次，其他站点的数据连字节都保持原样。
    """
    chain.save_cache({DOMAIN: [], "site2.example": [Context(torrent_info=_torrent(8, site=2))]}, VIDEO_FILE)
    chain.save_cache({DOMAIN: [], "site2.example": [Context(torrent_info=_torrent(9, site=2, music=True))]},
                     MUSIC_FILE)
    untouched = {key: chain._load_snapshot(key).cache["site2.example"] for key in (VIDEO_FILE, MUSIC_FILE)}
    decode_site = Mock(wraps=chain._decode_site)
    chain._decode_site = decode_site
    for cycle in range(3):
        decode_site.reset_mock()
        chain.rss = Mock(return_value=[_torrent(cycle + 1), _torrent(cycle + 10, music=True)])
        _, contexts, _ = chain.refresh_site(_site(), stype="rss")
        assert [(call.args[0], call.args[1]) for call in decode_site.call_args_list] == [
            (VIDEO_FILE, DOMAIN), (MUSIC_FILE, DOMAIN),
        ]
        assert all(chain._load_snapshot(key).cache["site2.example"] == value for key, value in untouched.items())
        assert len(contexts) == 2 * (cycle + 1)
    assert _titles(chain.load_cache(VIDEO_FILE)[DOMAIN]) == ["Resource 1-1", "Resource 1-2", "Resource 1-3"]


def test_corrupt_snapshot_is_not_reused_and_is_rewritten(chain, storage):
    """
    无法解析的快照按空缓存处理且不参与复用，提交时重新读取并写入有效快照。
    """
    storage[VIDEO_FILE] = b"not a pickle"
    storage[MUSIC_FILE] = pickle.dumps({DOMAIN: []})
    chain.rss = Mock(return_value=[_torrent(1)])
    _, contexts, _ = chain.refresh_site(_site(), stype="rss")
    assert _titles(contexts) == ["Resource 1-1"]
    assert _titles(chain.load_cache(VIDEO_FILE)[DOMAIN]) == ["Resource 1-1"]


def test_corrupt_site_does_not_discard_other_sites(chain):
    """
    损坏的单站条目可在下次本站刷新时恢复，其他站点的数据完整保留。
    """
    other = Context(torrent_info=_torrent(8, site=2))
    chain.save_cache({DOMAIN: b"broken", "site2.example": [other]}, VIDEO_FILE)
    untouched = chain._load_snapshot(VIDEO_FILE).cache["site2.example"]
    assert chain.load_cache(VIDEO_FILE) == {DOMAIN: [], "site2.example": [other]}

    chain.rss = Mock(return_value=[_torrent(1)])
    _, contexts, _ = chain.refresh_site(_site(), stype="rss")

    assert _titles(contexts) == ["Resource 1-1"]
    assert chain._load_snapshot(VIDEO_FILE).cache["site2.example"] == untouched


def test_file_cache_sync_and_async_read_the_same_candidates(chain, storage):
    """
    同步订阅读取与异步管理入口共享完整候选，并能读取原有快照。
    """
    saved = {DOMAIN: [Context(torrent_info=_torrent(1))]}
    _seed(storage, saved, {})
    assert asyncio.run(chain.async_get_torrents("rss")) == saved

    saved[DOMAIN].append(Context(torrent_info=_torrent(2)))
    asyncio.run(chain.async_save_cache(saved, VIDEO_FILE))
    assert chain.get_torrents("rss") == saved

    chain.save_cache(saved, VIDEO_FILE)
    assert asyncio.run(chain.async_get_torrents("rss")) == saved
