"""
验证 RSS 订阅刷新按有界并发处理不同站点，同时保持结果顺序、回调串行与停止语义。
"""

import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.chain import torrents as torrents_module
from app.chain.torrents import TorrentsChain
from app.domain.context import Context

SITES = [{"id": i, "name": f"站点{i}", "domain": f"site{i}.test"} for i in range(1, 6)]


class _InlinePool:
    """
    把提交的任务放到真实后台线程执行，模拟共享线程池。
    """

    def submit(self, func, *args, **kwargs):
        future: Future = Future()

        def run():
            try:
                future.set_result(func(*args, **kwargs))
            except BaseException as err:  # pragma: no cover - 测试辅助
                future.set_exception(err)

        threading.Thread(target=run, daemon=True).start()
        return future


class _SaturatedPool:
    """
    模拟线程池已满：提交的任务永远不会被执行。
    """

    def submit(self, func, *args, **kwargs):
        future: Future = Future()
        future.set_result(None)
        return future


@pytest.fixture
def chain(monkeypatch):
    """
    隔离站点列表，refresh_site 由各用例替换。
    """
    instance = object.__new__(TorrentsChain)
    instance._cache_type = lambda stype=None: "rss"
    monkeypatch.setattr(TorrentsChain, "refresh_indexers", staticmethod(lambda sites: list(SITES)))
    stop = SimpleNamespace(is_system_stopped=False)
    monkeypatch.setattr(torrents_module, "runtime_stop_state", stop)
    instance.stop_state = stop
    return instance


def test_sites_run_concurrently_and_results_keep_site_order(chain, monkeypatch):
    """
    前两个站点必须同时处于处理中（串行实现会在屏障处超时）；结果按站点原顺序返回，观察者事实完整。
    """
    monkeypatch.setattr(torrents_module, "ThreadHelper", Mock(return_value=_InlinePool()))
    barrier = threading.Barrier(2, timeout=5)
    threads: set[str] = set()

    def refresh_site(indexer, _stype, _music):
        threads.add(threading.current_thread().name)
        if indexer["id"] in (1, 2):
            barrier.wait()
        return indexer["domain"], [Context()], {"id": indexer["id"]}

    chain.refresh_site = refresh_site
    facts: list = []
    progress = Mock()
    result = chain.refresh(site_observer=facts.append, progress_callback=progress)

    assert list(result) == [site["domain"] for site in SITES]
    assert sorted(fact["id"] for fact in facts) == [1, 2, 3, 4, 5]
    assert len(threads) == 2
    assert progress.call_args.kwargs["value"] == 100


def test_saturated_pool_cannot_deadlock(chain, monkeypatch):
    """
    共享线程池已满、额外工作永远不执行时，当前线程仍独立完成全部站点。
    """
    monkeypatch.setattr(torrents_module, "ThreadHelper", Mock(return_value=_SaturatedPool()))
    chain.refresh_site = lambda indexer, _stype, _music: (indexer["domain"], [], {"id": indexer["id"]})

    result = chain.refresh()

    assert list(result) == [site["domain"] for site in SITES]


def test_stop_prevents_claiming_new_sites(chain, monkeypatch):
    """
    系统停止后不再领取新站点，已开始的站点照常收尾。
    """
    monkeypatch.setattr(torrents_module, "ThreadHelper", Mock(return_value=_SaturatedPool()))
    calls: list[int] = []

    def refresh_site(indexer, _stype, _music):
        calls.append(indexer["id"])
        if len(calls) == 2:
            chain.stop_state.is_system_stopped = True
        return indexer["domain"], [], {"id": indexer["id"]}

    chain.refresh_site = refresh_site
    result = chain.refresh()

    assert calls == [1, 2]
    assert list(result) == ["site1.test", "site2.test"]


def test_site_failure_propagates_after_other_workers_finish(chain, monkeypatch):
    """
    单站异常与原串行实现一致向上抛出，但会等待已提交的并发工作结束，不遗留后台线程。
    """
    monkeypatch.setattr(torrents_module, "ThreadHelper", Mock(return_value=_InlinePool()))
    finished: list[int] = []

    def refresh_site(indexer, _stype, _music):
        if indexer["id"] == 1:
            raise RuntimeError("site down")
        time.sleep(0.02)
        finished.append(indexer["id"])
        return indexer["domain"], [], {"id": indexer["id"]}

    chain.refresh_site = refresh_site
    with pytest.raises(RuntimeError, match="site down"):
        chain.refresh()
    assert finished  # 另一个 worker 已完成其领取的站点后才返回
