"""
验证 NFO 保存成功后的刷新项收集、去重与异步提交。
"""

import asyncio
from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import schemas
from app.chain import scraping as scraping_module
from app.chain.scraping import ScrapingChain
from app.domain.context import MediaInfo
from app.schemas.mediaserver import RefreshMediaItem
from app.schemas.types import MediaType, ScrapingTarget


@pytest.fixture
def scraping_chain() -> Generator[ScrapingChain, None, None]:
    """
    构造隔离的刮削链，避免单例状态影响批次测试。
    """
    key = (ScrapingChain, (), frozenset())
    previous = ScrapingChain._instances.pop(key, None)
    chain = ScrapingChain()
    try:
        yield chain
    finally:
        ScrapingChain._instances.pop(key, None)
        if previous is not None:
            ScrapingChain._instances[key] = previous


def test_nfo_refresh_batch_deduplicates_and_submits_once(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    同一批次内重复的媒体刷新项只保留一次，并在最外层提交一次。
    """
    submit = MagicMock()
    monkeypatch.setattr(scraping_chain, "_submit_mediaserver_refresh", submit)
    movie = schemas.FileItem(path="/movies/Avatar (2009)", name="Avatar (2009)", type="dir", storage="local")
    episode = schemas.FileItem(
        path="/tv/Show/Season 1/S01E01.mkv", name="S01E01.mkv", type="file", storage="local"
    )
    movie_info = MediaInfo(title="Avatar", year="2009")
    show_info = MediaInfo(title="Show", year="2026")

    with scraping_chain._nfo_refresh_batch():
        with scraping_chain._nfo_refresh_batch():
            scraping_chain._record_nfo_refresh(movie, movie_info, ScrapingTarget.MOVIE)
            scraping_chain._record_nfo_refresh(movie, movie_info, ScrapingTarget.MOVIE)
            scraping_chain._record_nfo_refresh(
                episode, show_info, ScrapingTarget.EPISODE, season=1, episode=1
            )

    submit.assert_called_once()
    items = submit.call_args.args[0]
    assert items == [
        RefreshMediaItem(
            title="Avatar",
            year="2009",
            type=MediaType.MOVIE,
            target_path=Path("/movies/Avatar (2009)"),
        ),
        RefreshMediaItem(
            title="Show",
            year="2026",
            type=MediaType.TV,
            season=1,
            episode=1,
            target_path=Path("/tv/Show/Season 1/S01E01.mkv"),
        ),
    ]


def test_nfo_refresh_batch_keeps_distinct_storage_accounts(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    同名同路径按存储实例分别通知，本机维持原有未指定存储的语义，跨批次仍能正确去重。
    """
    submit = MagicMock()
    monkeypatch.setattr(scraping_chain, "_submit_mediaserver_refresh", submit)
    movie = MediaInfo(title="电影", year="2026")
    with scraping_chain._nfo_refresh_batch():
        for account in ("local", "smb-a", "smb-b", "smb-a"):
            folder = schemas.FileItem(path="/movies/电影", name="电影", type="dir", storage=account)
            scraping_chain._record_nfo_refresh(folder, movie, ScrapingTarget.MOVIE)
    submit.assert_called_once()
    items = submit.call_args.args[0]
    assert [item.target_storage for item in items] == [None, "smb-a", "smb-b"]
    explicit_local = items[0].model_copy(update={"target_storage": "local"})
    scraping_chain._enqueue_mediaserver_refresh_locked([*items, explicit_local, *items])
    assert scraping_chain._mediaserver_refresh_pending == items


def test_nfo_refresh_batch_skips_incomplete_or_unsupported_items(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    缺少身份信息或非影视目标时不提交媒体服务器刷新。
    """
    submit = MagicMock()
    monkeypatch.setattr(scraping_chain, "_submit_mediaserver_refresh", submit)
    fileitem = schemas.FileItem(path="/music/Album/01.flac", name="01.flac", type="file", storage="local")

    with scraping_chain._nfo_refresh_batch():
        scraping_chain._record_nfo_refresh(fileitem, MediaInfo(title="Track"), ScrapingTarget.MUSIC)
        scraping_chain._record_nfo_refresh(fileitem, MediaInfo(title="Track"), ScrapingTarget.MOVIE)
        scraping_chain._record_nfo_refresh(
            schemas.FileItem(storage="local", type="dir"),
            MediaInfo(title="Movie", year="2020"),
            ScrapingTarget.MOVIE,
        )

    submit.assert_not_called()


def test_submit_mediaserver_refresh_dispatches_module_method(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    异步刷新任务通过模块调度提交条目刷新请求。
    """
    async_run_module = AsyncMock()
    monkeypatch.setattr(scraping_chain, "async_run_module", async_run_module)
    monkeypatch.setattr(scraping_module, "MEDIASERVER_REFRESH_COALESCE_SECONDS", 0)

    class _TaskRegistry:
        """
        在当前线程执行提交的协程，替代真实事件循环。
        """

        def submit_threadsafe(self, coroutine, *, loop, owner):
            """
            同步运行协程并校验调用方传入的任务归属。
            """
            assert owner == "chain.scraping.mediaserver_refresh"
            return asyncio.run(coroutine)

    class _LoopRegistry:
        """
        提供最小的事件循环占位对象。
        """

        @staticmethod
        def require():
            """
            返回非空循环占位。
            """
            return object()

    monkeypatch.setattr(scraping_module, "get_task_registry", lambda: _TaskRegistry())
    monkeypatch.setattr(scraping_module, "main_loop_registry", _LoopRegistry())
    items = [RefreshMediaItem(title="Avatar", year="2009", type=MediaType.MOVIE, target_path=Path("/movies/Avatar"))]

    scraping_chain._submit_mediaserver_refresh(items)

    async_run_module.assert_awaited_once_with("mediaserver_refresh_items", items=items)


def test_submit_mediaserver_refresh_coalesces_pending_window(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    合并窗口内多次提交只调度一次刷新任务，并跨批次去重。
    """
    async_run_module = AsyncMock()
    monkeypatch.setattr(scraping_chain, "async_run_module", async_run_module)
    monkeypatch.setattr(scraping_module, "MEDIASERVER_REFRESH_COALESCE_SECONDS", 0)
    submitted = []

    class _TaskRegistry:
        """
        暂存提交的协程，待断言后再显式运行。
        """

        def submit_threadsafe(self, coroutine, *, loop, owner):
            """
            记录提交的协程并校验任务归属。
            """
            assert owner == "chain.scraping.mediaserver_refresh"
            submitted.append(coroutine)

    class _LoopRegistry:
        """
        提供最小的事件循环占位对象。
        """

        @staticmethod
        def require():
            """
            返回非空循环占位。
            """
            return object()

    monkeypatch.setattr(scraping_module, "get_task_registry", lambda: _TaskRegistry())
    monkeypatch.setattr(scraping_module, "main_loop_registry", _LoopRegistry())
    movie = RefreshMediaItem(
        title="Avatar", year="2009", type=MediaType.MOVIE, target_path=Path("/movies/Avatar")
    )
    episode = RefreshMediaItem(
        title="Show", year="2026", type=MediaType.TV, season=1, episode=1,
        target_path=Path("/tv/Show/S01E01.mkv"),
    )

    scraping_chain._submit_mediaserver_refresh([movie])
    scraping_chain._submit_mediaserver_refresh([movie, episode])

    assert len(submitted) == 1
    asyncio.run(submitted[0])
    async_run_module.assert_awaited_once_with("mediaserver_refresh_items", items=[movie, episode])


def test_submit_mediaserver_refresh_resets_schedule_after_dispatch_failure(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    后台任务提交失败后释放调度标记，下一次提交仍可触发刷新。
    """
    async_run_module = AsyncMock()
    monkeypatch.setattr(scraping_chain, "async_run_module", async_run_module)
    monkeypatch.setattr(scraping_module, "MEDIASERVER_REFRESH_COALESCE_SECONDS", 0)
    state = {"fail": True}

    class _TaskRegistry:
        """
        首次提交模拟登记器关闭，后续提交正常运行协程。
        """

        def submit_threadsafe(self, coroutine, *, loop, owner):
            """
            按当前状态拒绝或执行提交的协程。
            """
            if state["fail"]:
                state["fail"] = False
                coroutine.close()
                raise RuntimeError("后台任务登记器正在关闭")
            return asyncio.run(coroutine)

    class _LoopRegistry:
        """
        提供最小的事件循环占位对象。
        """

        @staticmethod
        def require():
            """
            返回非空循环占位。
            """
            return object()

    monkeypatch.setattr(scraping_module, "get_task_registry", lambda: _TaskRegistry())
    monkeypatch.setattr(scraping_module, "main_loop_registry", _LoopRegistry())
    items = [RefreshMediaItem(title="Avatar", year="2009", type=MediaType.MOVIE, target_path=Path("/movies/Avatar"))]

    scraping_chain._submit_mediaserver_refresh(items)
    async_run_module.assert_not_awaited()

    scraping_chain._submit_mediaserver_refresh(items)
    async_run_module.assert_awaited_once_with("mediaserver_refresh_items", items=items)


def test_flush_mediaserver_refresh_requeues_pending_and_schedules_retry(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    模块调度异常时回填未提交请求，并在退避后重新调度成功。
    """
    async_run_module = AsyncMock(side_effect=[RuntimeError("refresh failed"), None])
    monkeypatch.setattr(scraping_chain, "async_run_module", async_run_module)
    monkeypatch.setattr(scraping_module, "MEDIASERVER_REFRESH_COALESCE_SECONDS", 0)
    monkeypatch.setattr(scraping_module, "MEDIASERVER_REFRESH_RETRY_DELAY_SECONDS", 0)
    submitted = []

    class _TaskRegistry:
        """
        暂存提交的协程，便于断言后显式运行重试任务。
        """

        def submit_threadsafe(self, coroutine, *, loop, owner):
            """
            记录提交的协程并校验任务归属。
            """
            assert owner == "chain.scraping.mediaserver_refresh"
            submitted.append(coroutine)

    class _LoopRegistry:
        """
        提供最小的事件循环占位对象。
        """

        @staticmethod
        def require():
            """
            返回非空循环占位。
            """
            return object()

    monkeypatch.setattr(scraping_module, "get_task_registry", lambda: _TaskRegistry())
    monkeypatch.setattr(scraping_module, "main_loop_registry", _LoopRegistry())
    items = [RefreshMediaItem(title="Avatar", year="2009", type=MediaType.MOVIE, target_path=Path("/movies/Avatar"))]
    with scraping_chain._mediaserver_refresh_lock:
        scraping_chain._mediaserver_refresh_pending.extend(items)
        scraping_chain._mediaserver_refresh_flush_scheduled = True

    asyncio.run(scraping_chain._flush_mediaserver_refresh())

    assert scraping_chain._mediaserver_refresh_pending == items
    assert scraping_chain._mediaserver_refresh_retry_count == 1
    assert scraping_chain._mediaserver_refresh_flush_scheduled is True
    assert len(submitted) == 1

    asyncio.run(submitted[0])

    assert async_run_module.await_count == 2
    assert scraping_chain._mediaserver_refresh_pending == []
    assert scraping_chain._mediaserver_refresh_retry_count == 0
    assert scraping_chain._mediaserver_refresh_flush_scheduled is False


def test_flush_mediaserver_refresh_cancelled_keeps_pending_and_schedules_retry(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    刷新任务被取消时保留尚未提交的请求，并在退避后重新调度。
    """
    monkeypatch.setattr(scraping_module, "MEDIASERVER_REFRESH_RETRY_DELAY_SECONDS", 0)
    submitted = []

    class _TaskRegistry:
        """
        暂存提交的协程，便于断言重试已被调度。
        """

        def submit_threadsafe(self, coroutine, *, loop, owner):
            """
            记录提交的协程并校验任务归属。
            """
            assert owner == "chain.scraping.mediaserver_refresh"
            submitted.append(coroutine)

    class _LoopRegistry:
        """
        提供最小的事件循环占位对象。
        """

        @staticmethod
        def require():
            """
            返回非空循环占位。
            """
            return object()

    monkeypatch.setattr(scraping_module, "get_task_registry", lambda: _TaskRegistry())
    monkeypatch.setattr(scraping_module, "main_loop_registry", _LoopRegistry())
    items = [RefreshMediaItem(title="Avatar", year="2009", type=MediaType.MOVIE, target_path=Path("/movies/Avatar"))]
    with scraping_chain._mediaserver_refresh_lock:
        scraping_chain._mediaserver_refresh_pending.extend(items)
        scraping_chain._mediaserver_refresh_flush_scheduled = True

    async def cancel_sleep(_delay: float) -> None:
        """
        模拟任务在合并窗口等待期间收到取消信号。
        """
        raise asyncio.CancelledError

    monkeypatch.setattr(
        scraping_module,
        "asyncio",
        SimpleNamespace(sleep=cancel_sleep, CancelledError=asyncio.CancelledError),
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scraping_chain._flush_mediaserver_refresh())

    assert scraping_chain._mediaserver_refresh_pending == items
    assert scraping_chain._mediaserver_refresh_retry_count == 1
    assert scraping_chain._mediaserver_refresh_flush_scheduled is True
    assert len(submitted) == 1
    submitted[0].close()


def test_flush_mediaserver_refresh_drops_pending_after_max_retries(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    连续失败达到重试上限后丢弃待提交请求，不再调度刷新任务。
    """
    async_run_module = AsyncMock(side_effect=RuntimeError("refresh failed"))
    monkeypatch.setattr(scraping_chain, "async_run_module", async_run_module)
    monkeypatch.setattr(scraping_module, "MEDIASERVER_REFRESH_COALESCE_SECONDS", 0)
    submitted = []

    class _TaskRegistry:
        """
        记录本不该再次出现的刷新任务提交。
        """

        def submit_threadsafe(self, coroutine, *, loop, owner):
            """
            记录提交的协程并校验任务归属。
            """
            assert owner == "chain.scraping.mediaserver_refresh"
            submitted.append(coroutine)

    class _LoopRegistry:
        """
        提供最小的事件循环占位对象。
        """

        @staticmethod
        def require():
            """
            返回非空循环占位。
            """
            return object()

    monkeypatch.setattr(scraping_module, "get_task_registry", lambda: _TaskRegistry())
    monkeypatch.setattr(scraping_module, "main_loop_registry", _LoopRegistry())
    items = [RefreshMediaItem(title="Avatar", year="2009", type=MediaType.MOVIE, target_path=Path("/movies/Avatar"))]
    with scraping_chain._mediaserver_refresh_lock:
        scraping_chain._mediaserver_refresh_pending.extend(items)
        scraping_chain._mediaserver_refresh_flush_scheduled = True
        scraping_chain._mediaserver_refresh_retry_count = scraping_module.MEDIASERVER_REFRESH_MAX_RETRIES

    asyncio.run(scraping_chain._flush_mediaserver_refresh())

    assert scraping_chain._mediaserver_refresh_pending == []
    assert scraping_chain._mediaserver_refresh_flush_scheduled is False
    assert scraping_chain._mediaserver_refresh_retry_count == 0
    assert submitted == []


def test_flush_mediaserver_refresh_keeps_new_pending_after_retry_limit(
    scraping_chain: ScrapingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    达到重试上限时只丢弃已尝试请求，退避期间新入队的请求保留并重新调度。
    """
    attempted = RefreshMediaItem(
        title="Avatar", year="2009", type=MediaType.MOVIE, target_path=Path("/movies/Avatar")
    )
    fresh = RefreshMediaItem(
        title="Show", year="2026", type=MediaType.TV, target_path=Path("/tv/Show")
    )
    calls = []

    async def run_module(*args, **kwargs):
        """
        首次提交时模拟新请求入队后抛出失败，第二次正常完成。
        """
        calls.append(kwargs.get("items"))
        if len(calls) == 1:
            with scraping_chain._mediaserver_refresh_lock:
                scraping_chain._enqueue_mediaserver_refresh_locked([fresh])
            raise RuntimeError("refresh failed")

    async_run_module = AsyncMock(side_effect=run_module)
    monkeypatch.setattr(scraping_chain, "async_run_module", async_run_module)
    monkeypatch.setattr(scraping_module, "MEDIASERVER_REFRESH_COALESCE_SECONDS", 0)
    submitted = []

    class _TaskRegistry:
        """
        暂存提交的协程，便于断言后显式运行新窗口任务。
        """

        def submit_threadsafe(self, coroutine, *, loop, owner):
            """
            记录提交的协程并校验任务归属。
            """
            assert owner == "chain.scraping.mediaserver_refresh"
            submitted.append(coroutine)

    class _LoopRegistry:
        """
        提供最小的事件循环占位对象。
        """

        @staticmethod
        def require():
            """
            返回非空循环占位。
            """
            return object()

    monkeypatch.setattr(scraping_module, "get_task_registry", lambda: _TaskRegistry())
    monkeypatch.setattr(scraping_module, "main_loop_registry", _LoopRegistry())
    with scraping_chain._mediaserver_refresh_lock:
        scraping_chain._mediaserver_refresh_pending.append(attempted)
        scraping_chain._mediaserver_refresh_pending_keys.add(
            scraping_chain._mediaserver_refresh_item_key(attempted)
        )
        scraping_chain._mediaserver_refresh_flush_scheduled = True
        scraping_chain._mediaserver_refresh_retry_count = scraping_module.MEDIASERVER_REFRESH_MAX_RETRIES

    asyncio.run(scraping_chain._flush_mediaserver_refresh())

    assert calls == [[attempted]]
    assert scraping_chain._mediaserver_refresh_pending == [fresh]
    assert scraping_chain._mediaserver_refresh_pending_keys == {
        scraping_chain._mediaserver_refresh_item_key(fresh)
    }
    assert scraping_chain._mediaserver_refresh_retry_count == 0
    assert scraping_chain._mediaserver_refresh_flush_scheduled is True
    assert len(submitted) == 1

    asyncio.run(submitted[0])

    assert calls == [[attempted], [fresh]]
    assert scraping_chain._mediaserver_refresh_pending == []
    assert scraping_chain._mediaserver_refresh_flush_scheduled is False
