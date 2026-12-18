"""
验证订阅匹配阶段的重识别失败次数会回写资源快照，使「失败 3 次后跳过」跨轮次生效。
"""

import copy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import app.chain.subscribe.match as match_module
from app.application.subscription.contract import SubscriptionSnapshot
from app.application.subscription.observability import MatchExecutionSummary
from app.chain.subscribe.match import SubscribeMatchOwner, _prepare_match_torrents
from app.chain.torrents import TorrentsChain
from app.domain.context import Context, MediaInfo, TorrentInfo
from app.domain.metainfo import MetaInfo
from app.schemas.types import MediaType


def _context(title: str, fail_count: int = 1, category: str = MediaType.TV.value) -> Context:
    """
    构造一个尚未识别出媒体身份的 RSS 资源上下文。
    """
    torrent = TorrentInfo(
        site=1, site_name="站点", title=title, description="描述",
        enclosure=f"https://tracker.example/{title}.torrent", category=category,
    )
    context = Context(meta_info=MetaInfo(title), torrent_info=torrent, media_info=MediaInfo())
    context.media_recognize_fail_count = fail_count
    return context


@pytest.fixture
def snapshot_chain(monkeypatch):
    """
    用内存字典模拟影视资源快照，记录每次落盘内容。
    """
    store: dict[str, dict] = {}
    chain = object.__new__(TorrentsChain)
    chain._cache_type = lambda stype=None: "rss"
    chain._cache_file_pair = lambda stype: ("video.dat", "music.dat")
    chain._spider_file = "video.dat"
    chain.filecache = SimpleNamespace(
        get=lambda filename: chain._encode_cache(filename, store[filename]) if filename in store else None,
        set=lambda filename, data: store.__setitem__(filename, chain._decode_cache(filename, data)),
    )
    chain.save_cache = Mock(wraps=chain.save_cache)
    return chain, store


def test_prepare_collects_failed_and_recovered_recognitions(monkeypatch):
    """
    重识别失败与成功的上下文都进入收集器，已达上限的资源不再识别也不收集。
    """
    failed, recovered, exhausted = _context("失败资源"), _context("成功资源"), _context("已放弃资源", 3)
    media = MediaInfo(tmdb_id=1, title="成功", type=MediaType.TV)
    recognize = Mock(side_effect=lambda meta, **_kw: media if "成功" in meta.org_string else None)
    monkeypatch.setattr(match_module, "MediaChain", Mock(return_value=Mock(recognize_by_meta=recognize)))

    changed: list[Context] = []
    _prepare_match_torrents({"site": [failed, recovered, exhausted]}, changed)

    assert changed == [failed, recovered]
    assert failed.media_recognize_fail_count == 2
    assert recovered.media_recognize_fail_count == 0
    assert exhausted.media_recognize_fail_count == 3
    assert recognize.call_count == 2


def test_persist_writes_fail_count_back_to_latest_snapshot(snapshot_chain):
    """
    回写只覆盖标题未变的同一资源，保留快照中其他站点并行写入的新条目。
    """
    chain, store = snapshot_chain
    target, untouched = _context("目标资源"), _context("其他资源")
    store["video.dat"] = {"site.test": [copy.deepcopy(target), copy.deepcopy(untouched)]}
    target.media_recognize_fail_count = 2

    assert chain.persist_recognition_state([target]) == 1
    saved = {c.torrent_info.title: c for c in store["video.dat"]["site.test"]}
    assert saved["目标资源"].media_recognize_fail_count == 2
    assert saved["其他资源"].media_recognize_fail_count == 1


def test_persist_skips_changed_titles_music_and_noop(snapshot_chain):
    """
    标题已被刷新替换、音乐资源或状态无变化时不改写快照、不落盘。
    """
    chain, store = snapshot_chain
    renamed = _context("旧标题")
    store["video.dat"] = {"site.test": [copy.deepcopy(_context("同一资源"))]}
    stale = _context("同一资源")
    stale.torrent_info.description = "已变化的描述"
    stale.media_recognize_fail_count = 2
    music = _context("音乐资源", category=MediaType.MUSIC.value)
    music.media_recognize_fail_count = 2

    assert chain.persist_recognition_state([renamed, stale, music]) == 0
    assert chain.persist_recognition_state([_context("同一资源")]) == 0
    chain.save_cache.assert_not_called()


@pytest.mark.parametrize('packed', [False, True])
def test_three_refresh_rounds_reach_the_skip_limit(monkeypatch, snapshot_chain, packed):
    """
    多轮刷新各自从快照重新读取候选时，失败次数持续累计，第 3 轮后不再请求识别源。
    """
    chain, store = snapshot_chain
    store["video.dat"] = {"site.test": [_context("永远无法识别的资源")]}
    recognize = Mock(return_value=None)
    monkeypatch.setattr(match_module, "MediaChain", Mock(return_value=Mock(recognize_by_meta=recognize)))
    monkeypatch.setattr("app.chain.torrents.TorrentsChain", Mock(return_value=chain))
    owner = object.__new__(SubscribeMatchOwner)

    subscribe = SubscriptionSnapshot(id=1, name="需要识别的订阅", type=MediaType.TV.value, state="R")
    for _ in range(4):
        current = copy.deepcopy(store["video.dat"])
        if packed:
            summary = MatchExecutionSummary()
            candidates = owner._prepare_match_sites(current.items(), [subscribe], summary)
            assert summary.candidate_count == summary.site_count == 1
            assert candidates["site.test"][0].unpack().media_recognize_fail_count == (
                store["video.dat"]["site.test"][0].media_recognize_fail_count
            )
        else:
            owner._prepare_match_torrents(current)

    assert recognize.call_count == 2
    assert store["video.dat"]["site.test"][0].media_recognize_fail_count == 3


def test_persist_failure_does_not_break_matching(monkeypatch):
    """
    快照回写异常只记录告警，本轮匹配仍返回预识别结果。
    """
    context = _context("回写失败资源")
    monkeypatch.setattr(match_module, "MediaChain", Mock(return_value=Mock(recognize_by_meta=Mock(return_value=None))))
    broken = Mock(persist_recognition_state=Mock(side_effect=RuntimeError("disk full")))
    monkeypatch.setattr("app.chain.torrents.TorrentsChain", Mock(return_value=broken))

    result = object.__new__(SubscribeMatchOwner)._prepare_match_torrents({"site": [context]})

    assert result == {"site": [context]}
    assert context.media_recognize_fail_count == 2
