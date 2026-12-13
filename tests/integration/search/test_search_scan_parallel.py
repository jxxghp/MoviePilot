"""
分页搜索的来源取页并发：不同站点同时取页，同一站点串行，处理与落库仍按来源顺序。
"""

import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any, Callable, Optional

import pytest

from app.application.site.observation import report_site_search_outcome, report_site_search_page
from app.application.subscription.sitebudget import SubscriptionSearchDeferred
from app.chain.search import scan as scan_module
from app.chain.search.execution import MediaSearchPlan
from app.chain.search.facade import SearchChain
from app.chain.search.result import TorrentHelper
from app.chain.search.scan import SearchScan
from app.domain.context import MediaInfo, TorrentInfo
from app.schemas.mediaserver import NotExistMediaInfo
from app.schemas.types import MediaSource, MediaType

SITE_IDS = (1, 2, 3)
# 并发窗口：等待这个时长仍未出现重叠就按串行判定，足以覆盖线程池调度抖动。
OVERLAP_TIMEOUT = 5.0
# 让同站两次请求有机会重叠的停留时长，远小于并发窗口。
HOLD_SECONDS = 0.05


@pytest.fixture
def owner(monkeypatch):
    """
    构造已隔离站点、插件和过滤依赖的搜索链，固定三个站点。
    """
    chain = SearchChain()
    monkeypatch.setattr(chain, "_sync_indexers", lambda _sites, *, media_type: [
        {"id": site_id, "name": f"site-{site_id}", "parser": "mTorrent"} for site_id in SITE_IDS])
    monkeypatch.setattr(chain, "search_plugin_torrents", lambda **_params: [])
    monkeypatch.setattr(chain, "get_search_page_size", lambda **_params: 100)
    monkeypatch.setattr(TorrentHelper, "match_torrent", staticmethod(lambda **_params: True))
    monkeypatch.setattr(TorrentHelper, "requires_identity_disambiguation", staticmethod(lambda **_params: False))
    monkeypatch.setattr(TorrentHelper, "sort_torrents", staticmethod(lambda items: items))
    return chain


def plan(episodes: list[int]) -> MediaSearchPlan:
    """
    为指定缺集编号创建固定剧集身份的搜索计划。
    """
    media = MediaInfo(media_source=MediaSource.TMDB, media_id="1", tmdb_id=1, type=MediaType.TV,
                      title="Show", original_title="Show", names=["Show"], season=1, year="2026")
    return MediaSearchPlan(media, keyword="Show", no_exists={"tmdb:1": {1: NotExistMediaInfo(episodes=episodes)}},
                           rule_groups=[])


def torrent(site: int, episode: int, version: int = 1) -> TorrentInfo:
    """
    按站点、集数和版本构造可区分的候选资源。
    """
    return TorrentInfo(site=site, description=f"{site}-{episode}-{version}",
                       title=f"Show S01E{episode:02d} 2026 1080p",
                       enclosure=f"https://site-{site}.example/download?id={episode}{version}")


def two_keyword_scan(owner: SearchChain, episodes: list[int], **params: Any) -> SearchScan:
    """
    创建同时持有两个关键词的搜索轮次，使同一站点出现多个来源。
    """
    scan = SearchScan(owner=owner, plan=plan(episodes), **params)
    scan.sources.keywords = ["Show", "Alias"]
    scan._add_sources(all_names=True)
    return scan


class _ConcurrencyWatch:
    """
    记录站点请求的实际重叠情况，用于判定并发与同站互斥。
    """

    def __init__(self) -> None:
        """
        初始化在途集合与观察结果。
        """
        self._lock = threading.Lock()
        self._active: dict[int, int] = {}
        self.calls: list[tuple[int, int]] = []
        self.max_parallel = 0
        self.same_site_overlap = False

    def enter(self, site_id: int, page: int) -> None:
        """
        登记一次请求开始，并记录同站重叠与最大并发。
        """
        with self._lock:
            self.calls.append((site_id, page))
            self._active[site_id] = self._active.get(site_id, 0) + 1
            if self._active[site_id] > 1:
                self.same_site_overlap = True
            self.max_parallel = max(self.max_parallel, sum(self._active.values()))

    def leave(self, site_id: int) -> None:
        """
        登记一次请求结束。
        """
        with self._lock:
            self._active[site_id] -= 1


def site_pages(owner: SearchChain, monkeypatch: pytest.MonkeyPatch, data: dict[tuple[int, int], list[TorrentInfo]],
               *, hold: Optional[Callable[[int, int], None]] = None) -> _ConcurrencyWatch:
    """
    用内存页面替换站点请求，返回实际请求与重叠观察。

    :param data: 按站点和页号提供的原始资源
    :param hold: 请求期间的停留回调，用于构造并发窗口
    """
    watch = _ConcurrencyWatch()

    def request(**params: Any) -> list[TorrentInfo]:
        """
        返回本页内存数据，并在停留期间保持请求在途。
        """
        site_id, page = int(params["site"]["id"]), int(params["page"])
        watch.enter(site_id, page)
        try:
            if hold:
                hold(site_id, page)
            values = data.get((site_id, page), [])
            report_site_search_outcome(attempted=True, outcome="success")
            report_site_search_page(raw_count=len(values))
            return list(values)
        finally:
            watch.leave(site_id)

    monkeypatch.setattr(owner, "search_site_torrents", request)
    return watch


def committed(scan: SearchScan) -> dict[str, Any]:
    """
    投影与时间无关的落库事实，用于比较并发与串行的结果是否一致。
    """
    return {
        "settled": sorted(scan.collection.settled),
        "remaining": sorted(scan.collection.remaining),
        "candidates": sorted(scan.candidates),
        "attempted": sorted(scan.attempted),
        "ended": scan.ended,
        "sources": {key: (source.next_page, source.exhausted, source.failed, source.limit_reached,
                          sorted(source.seen), sorted(source.closed))
                    for key, source in scan.collection.sources.items()},
    }


def test_different_sites_fetch_pages_at_the_same_time(owner, monkeypatch):
    """
    不同站点的来源同时取页：两个站点必须在同一时刻都在途，串行实现会卡住屏障。
    """
    barrier = threading.Barrier(2, timeout=OVERLAP_TIMEOUT)
    paired = {"ok": False}

    def hold(site_id: int, _page: int) -> None:
        """
        后两个站点互相等待，证明两次请求确实同时在途。
        """
        if site_id == 1:
            return
        barrier.wait()
        paired["ok"] = True

    watch = site_pages(owner, monkeypatch,
                       {(site_id, 0): [torrent(site_id, 1)] for site_id in SITE_IDS}, hold=hold)
    scan = SearchScan(owner=owner, plan=plan([1]))
    scan.run(lambda _items, ready: ready)

    assert paired["ok"] is True
    assert watch.max_parallel >= 2
    assert not watch.same_site_overlap
    assert sorted(watch.calls) == [(site_id, 0) for site_id in SITE_IDS]
    assert not any(source.failed for source in scan.collection.sources.values())
    assert scan.collection.settled == {"1:1"}


def test_same_site_sources_are_never_fetched_at_the_same_time(owner, monkeypatch):
    """
    同一站点的多个关键词来源始终串行，不同站点仍然并发。
    """
    data = {(site_id, page): [torrent(site_id, 1)] if page == 0 else []
            for site_id in SITE_IDS for page in (0, 1)}
    watch = site_pages(owner, monkeypatch, data, hold=lambda _site, _page: time.sleep(HOLD_SECONDS))
    scan = two_keyword_scan(owner, [1, 2])
    scan.run(lambda _items, ready: ready)

    assert watch.same_site_overlap is False
    assert watch.max_parallel >= 2
    assert len({call[0] for call in watch.calls}) == len(SITE_IDS)


def test_parallel_fetch_commits_the_same_state_as_serial_processing(owner, monkeypatch):
    """
    并发取页只改变请求时机：提交批次、各来源页进度与落库结果和串行完全一致。
    """
    data = {(site_id, page): [torrent(site_id, episode) for episode in range(page * 2 + 1, page * 2 + 3)]
            for site_id in SITE_IDS for page in (0, 1, 2)}
    results = {}
    for mode, concurrency in (("serial", 0), ("parallel", scan_module.SOURCE_FETCH_CONCURRENCY)):
        with monkeypatch.context() as patch:
            patch.setattr(scan_module, "SOURCE_FETCH_CONCURRENCY", concurrency)
            watch = site_pages(owner, patch, data)
            scan = two_keyword_scan(owner, [1, 2, 3, 4], full=True)
            batches: list[list[str]] = []
            scan.run(lambda items, ready: batches.append(
                [item.torrent_info.description for item in items]) or ready)
            per_site = {site_id: [page for site, page in watch.calls if site == site_id] for site_id in SITE_IDS}
            results[mode] = (committed(scan), batches, per_site)

    assert results["parallel"][0] == results["serial"][0]
    assert results["parallel"][1] == results["serial"][1]
    # 每个站点的页号顺序不变，只有站点之间的请求时机发生重叠。
    assert results["parallel"][2] == results["serial"][2]
    assert results["serial"][1]


def test_saturated_shared_pool_completes_without_deadlock(owner, monkeypatch):
    """
    共享线程池被占满、提交的任务始终不开始时，调用线程自己补做请求，不会相互等待。
    """
    submitted: list[Any] = []

    class _FullPool:
        """
        模拟已占满的共享线程池：接受提交但永不执行。
        """

        def submit(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Future:
            """
            返回永不开始的任务，调用方只能自己完成请求。
            """
            submitted.append((func, args, kwargs))
            return Future()

    data = {(site_id, 0): [torrent(site_id, 1)] for site_id in SITE_IDS}
    monkeypatch.setattr(scan_module, "ThreadHelper", _FullPool)
    watch = site_pages(owner, monkeypatch, data)
    scan = two_keyword_scan(owner, [1])
    scan.run(lambda _items, ready: ready)

    assert submitted
    assert watch.max_parallel == 1
    assert scan.ended
    assert scan.collection.settled == {"1:1"}


def test_stop_request_drops_prefetched_pages_without_leaking_requests(owner, monkeypatch):
    """
    停止请求在来源边界生效：已并发取回的页不再处理，在途请求也不会悬空。
    """
    data = {(site_id, 0): [torrent(site_id, 1)] for site_id in SITE_IDS}
    watch = site_pages(owner, monkeypatch, data)

    def should_stop() -> bool:
        """
        第一个来源取回页面后立即要求停止。
        """
        return (1, 0) in watch.calls

    execution = SimpleNamespace(task_id="task", task_lease="lease", should_stop=should_stop,
                                is_cancel_requested=lambda: False)
    scan = SearchScan(owner=owner, plan=plan([1]), execution=execution)
    scan.run(lambda _items, ready: pytest.fail("停止前不应提交"))

    assert not scan.ended
    assert scan.collection.sources["1:Show"].next_page == 1
    # 其余来源本轮一页都没处理，并发取回的页随本轮丢弃。
    assert all(scan.collection.sources[f"{site_id}:Show"].next_page == 0 for site_id in SITE_IDS[1:])
    assert not scan._inflight
    assert watch.max_parallel >= 1


def test_time_slice_deferral_stops_before_starting_more_requests(owner, monkeypatch):
    """
    时间片到点在来源边界交还队列，并且不再为后续来源多发请求。
    """
    monkeypatch.setattr(scan_module, "SEARCH_SLICE_SECONDS", 0)
    data = {(site_id, 0): [torrent(site_id, 1)] for site_id in SITE_IDS}
    watch = site_pages(owner, monkeypatch, data)
    execution = SimpleNamespace(task_id="task", task_lease="lease", should_stop=lambda: False,
                                is_cancel_requested=lambda: False)
    scan = SearchScan(owner=owner, plan=plan([1]), execution=execution)

    with pytest.raises(SubscriptionSearchDeferred):
        scan.run(lambda _items, ready: ready)

    assert watch.calls == [(1, 0)]
    assert not scan._inflight
