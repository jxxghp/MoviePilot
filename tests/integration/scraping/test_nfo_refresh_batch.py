"""
验证 NFO 保存成功后的刷新项收集、去重与异步提交。
"""

import asyncio
from collections.abc import Generator
from pathlib import Path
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
