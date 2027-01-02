"""
插件市场展示快照的 HTTP 和数据库契约。
"""

import asyncio
import time
from importlib import import_module
from unittest.mock import AsyncMock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.endpoints import plugin as endpoint
from app.application.plugin.market import PartialMarket, PluginMarketPager, PluginMarketUnavailableError
from app.db.adapters.pluginmarket import PluginMarketStore
from app.db.oper.pluginmarket import PluginMarketOper
from app.runtime.tasks import TaskRegistry
from app.schemas.plugin import Plugin
from app.schemas.pluginmarket import PluginMarketPage, PluginMarketQuery


def _upgrade(connection):
    """
    在空库及已存在表的初始化路径上复用真实升级脚本。
    """
    migration = import_module("database.versions.d13c4e7b82af_plugin_market")
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        migration.upgrade()


@pytest.mark.asyncio
async def test_persisted_market_pages(tmp_path):
    """
    验证跨会话重用、排序、精确筛选、更新分离和上游失败保护。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'market.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(_upgrade)
    plugins = [Plugin(id=f"P{i}", plugin_name=f"示例{i:02}", plugin_label="整理器", add_time=25-i) for i in range(24)]
    plugins.extend([
        Plugin(id="P24", plugin_name="示例24", plugin_label="整理，电影 工具", plugin_author="甲, 乙",
               plugin_desc="100%_Needle", repo_url="local://secret", add_time=1),
        Plugin(id="Installed", installed=True, has_update=True),
    ])
    load = AsyncMock(return_value=plugins)
    metrics = AsyncMock()
    metrics.statistic.return_value = {"p23": 99, "P23": 0}
    metrics.ratings.return_value = {"p24": {"average_rating": 4.7, "rating_count": 2}}
    scope = AsyncMock(return_value="one")
    async with AsyncSession(engine) as db:
        pager = PluginMarketPager(PluginMarketStore(PluginMarketOper(db)), scope)
        # 滚动和首屏同时请求时，只有第一个请求拉取目录和全局指标。
        first, concurrent = await asyncio.gather(
            pager.page(PluginMarketQuery(), load, metrics),
            pager.page(PluginMarketQuery(page=2), load, metrics),
        )
        assert concurrent.revision == first.revision and len(concurrent.items) == 5
        metrics.statistic.assert_awaited_once_with()
        metrics.ratings.assert_awaited_once_with(None)
        assert first.total == 25 and len(first.items) == 20 and first.items[0].id == "P23"
        assert first.options.repos == ["local://"]
        assert first.options.updates[0].id == "Installed" and "电影" in first.options.labels
        await db.commit()
    async with AsyncSession(engine) as db:
        pager = PluginMarketPager(PluginMarketStore(PluginMarketOper(db)), scope)

        async def page(**params):
            """
            从重新创建的服务读取同一数据库。
            """
            return await pager.page(PluginMarketQuery(**params), load, metrics)

        second = await page(page=2)
        assert second.options is None and second.revision == first.revision
        assert len({item.id for item in first.items + second.items}) == 25
        assert (await page(view="all")).total == 26
        assert (await page(view="updates")).items[0].id == "Installed"
        assert (await page(sort_by="average_rating")).items[0].average_rating == 4.7
        assert (await page(sort_by="add_time")).items[0].id == "P24"
        assert (await page(sort_by="plugin_name", page=25, count=1)).items[0].id == "P24"
        assert (await page(label=["整理"])).total == 1
        assert (await page(keyword="%_needLE", author=["乙", "丁"], repo=["local://"], label=["工具"])).total == 1
        assert (await page(keyword="%_", label=["整理器"])).total == 0
        load.assert_awaited_once_with(False)
        load.return_value = PartialMarket(plugins[:1])
        assert (await page(force=True)).stale
        load.side_effect = PluginMarketUnavailableError("网络错误")
        assert (await page(force=True)).total == 25
        attempts = load.await_count
        fallback = await page(page=2)
        assert fallback.stale and fallback.revision == first.revision
        assert load.await_count == attempts
        scope.return_value = "two"
        with pytest.raises(PluginMarketUnavailableError):
            await page()
        load.side_effect = None
        load.return_value = []
        assert (await page()).total == 0
    await engine.dispose()


def test_page_route(monkeypatch):
    """
    重复参数按列表读入，未知排序和过大页长在调用服务前拒绝。
    """
    catalog = AsyncMock()
    catalog.market_page.return_value = PluginMarketPage(revision="v", items=[], total=0, refreshing=True)
    monkeypatch.setattr(endpoint, "get_plugin_catalog_query", lambda: catalog)
    monkeypatch.setattr(endpoint, "get_plugin_rating_service", lambda: None)
    api = FastAPI()
    api.include_router(endpoint.router, prefix="/plugin")
    api.dependency_overrides[endpoint.get_current_active_superuser_async] = lambda: None
    with TestClient(api) as client:
        response = client.get("/plugin/market/page?author=a&author=b&label=c&wait=true")
        assert response.status_code == 200
        assert response.json()["data"]["refreshing"] is True
        query = catalog.market_page.await_args.args[0]
        assert query.author == ["a", "b"] and query.label == ["c"] and query.wait is True
        assert client.get("/plugin/market/page?count=201").status_code == 422
        assert client.get("/plugin/market/page?sort_by=other").status_code == 422
        catalog.market_page.side_effect = PluginMarketUnavailableError("网络错误")
        assert client.get("/plugin/market/page").status_code == 424


@pytest.mark.asyncio
async def test_expired_snapshot_returns_cached_page_and_refreshes_in_background(tmp_path):
    """
    重启后已有持久化快照过期时先立即返回旧目录，并在后台单飞刷新完成后供 wait 请求静默获取。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'market-bg.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(_upgrade)
    metrics = AsyncMock()
    metrics.statistic.return_value = {"oldplugin": 10, "newplugin": 20}
    metrics.ratings.return_value = {}
    scope = AsyncMock(return_value="same-scope")
    tasks = TaskRegistry()

    async with AsyncSession(engine) as db:
        initial_load = AsyncMock(return_value=[Plugin(id="OldPlugin", plugin_name="旧插件")])
        initial_pager = PluginMarketPager(
            PluginMarketStore(PluginMarketOper(db)),
            scope,
            tasks=lambda: tasks,
        )
        seeded = await initial_pager.page(PluginMarketQuery(), initial_load, metrics)
        assert seeded.refreshing is False and seeded.items[0].id == "OldPlugin"
        await db.commit()

    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[bool] = []

    async def slow_load(force: bool) -> list[Plugin]:
        """
        阻塞后台刷新直至测试显式放行，用于验证旧快照先返回与单飞去重。
        """
        calls.append(force)
        started.set()
        await release.wait()
        return [Plugin(id="NewPlugin", plugin_name="新插件")]

    now = [seeded_time := time.time() + 301.0]
    async with AsyncSession(engine) as db:
        pager = PluginMarketPager(
            PluginMarketStore(PluginMarketOper(db)),
            scope,
            tasks=lambda: tasks,
            wall_clock=lambda: now[0],
        )
        cached = await pager.page(PluginMarketQuery(), slow_load, metrics)
        assert cached.refreshing is True and cached.stale is False
        assert cached.revision == seeded.revision and cached.items[0].id == "OldPlugin"

        await asyncio.wait_for(started.wait(), timeout=2.0)
        # 后台刷新进行期间，其它筛选或翻页请求仍从数据库立即返回且不重复发起远程拉取。
        filtered = await pager.page(PluginMarketQuery(keyword="旧插件"), slow_load, metrics)
        assert filtered.refreshing is True and filtered.total == 1 and calls == [False]

        waiting = asyncio.create_task(pager.page(PluginMarketQuery(wait=True), slow_load, metrics))
        await asyncio.sleep(0.02)
        assert not waiting.done()

        release.set()
        refreshed = await asyncio.wait_for(waiting, timeout=2.0)
        assert refreshed.refreshing is False and refreshed.stale is False
        assert refreshed.revision != cached.revision
        assert refreshed.items[0].id == "NewPlugin"
        assert calls == [False]

        # 刷新结束后再收到 wait=True，直接返回最新快照且不再触发第二轮拉取。
        now[0] = seeded_time - 301.0 + 1.0
        settled = await pager.page(PluginMarketQuery(wait=True), slow_load, metrics)
        assert settled.refreshing is False and settled.revision == refreshed.revision
        assert calls == [False]
    await tasks.shutdown(timeout_seconds=2.0)
    await engine.dispose()


@pytest.mark.asyncio
async def test_wait_timeout_failure_backoff_and_force_handoff(tmp_path):
    """
    验证 wait 超时不取消后台刷新、后台失败保留旧目录进入退避，以及手动强制刷新接力执行。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'market-edge.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(_upgrade)
    metrics = AsyncMock()
    metrics.statistic.return_value = {}
    metrics.ratings.return_value = {}
    scope = AsyncMock(return_value="edge-scope")
    tasks = TaskRegistry()

    async with AsyncSession(engine) as db:
        seed_pager = PluginMarketPager(PluginMarketStore(PluginMarketOper(db)), scope, tasks=lambda: tasks)
        seeded = await seed_pager.page(
            PluginMarketQuery(),
            AsyncMock(return_value=[Plugin(id="Initial", plugin_name="初始插件")]),
            metrics,
        )
        await db.commit()

    base_time = time.time()
    wall = [base_time + 301.0]
    mono = [100.0]
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[bool] = []

    async def gated_load(force: bool) -> list[Plugin]:
        """
        记录 force 参数并在非强制后台刷新阶段等待测试放行。
        """
        calls.append(force)
        if not force and len(calls) == 1:
            started.set()
            await release.wait()
            return [Plugin(id="Background", plugin_name="后台更新插件")]
        return [Plugin(id="Forced", plugin_name="强制更新插件")]

    async with AsyncSession(engine) as db:
        pager = PluginMarketPager(
            PluginMarketStore(PluginMarketOper(db)),
            scope,
            tasks=lambda: tasks,
            wall_clock=lambda: wall[0],
            monotonic_clock=lambda: mono[0],
            wait_timeout=0.02,
        )
        first = await pager.page(PluginMarketQuery(), gated_load, metrics)
        assert first.refreshing is True and first.items[0].id == "Initial"
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # wait 超时仅返回旧快照并保持 refreshing=True，不能取消正在执行的后台刷新。
        timed_out = await pager.page(PluginMarketQuery(wait=True), gated_load, metrics)
        assert timed_out.refreshing is True and timed_out.revision == seeded.revision

        # 后台非强制刷新进行期间触发手动强制刷新，需待旧任务收口后再以 force=True 执行。
        forced_task = asyncio.create_task(pager.page(PluginMarketQuery(force=True), gated_load, metrics))
        await asyncio.sleep(0.02)
        assert not forced_task.done()
        release.set()
        forced = await asyncio.wait_for(forced_task, timeout=2.0)
        assert forced.refreshing is False and forced.stale is False
        assert forced.items[0].id == "Forced"
        assert calls == [False, True]

        # 下一次快照过期后后台刷新失败：先返回旧快照，待失败结束后返回 stale=True 并进入退避。
        wall[0] = base_time + 1000.0
        fail_load = AsyncMock(side_effect=PluginMarketUnavailableError("网络异常"))
        cached_before_fail = await pager.page(PluginMarketQuery(), fail_load, metrics)
        assert cached_before_fail.items[0].id == "Forced"
        after_fail = await pager.page(PluginMarketQuery(wait=True), fail_load, metrics)
        assert after_fail.stale is True and after_fail.refreshing is False
        assert after_fail.items[0].id == "Forced"
        assert fail_load.await_count == 1

        # 退避窗口内普通请求直接返回旧目录并标记 stale，不再重复触发后台刷新。
        mono[0] = 130.0
        in_backoff = await pager.page(PluginMarketQuery(), fail_load, metrics)
        assert in_backoff.stale is True and in_backoff.refreshing is False
        assert fail_load.await_count == 1
    await tasks.shutdown(timeout_seconds=2.0)
    await engine.dispose()


@pytest.mark.asyncio
async def test_background_refresh_isolates_caller_cancel_unexpected_error_and_shutdown(tmp_path):
    """
    验证 wait 请求取消不影响后台刷新，后台非预期异常不丢失旧快照，以及关停阶段降级读旧页。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'market-resilience.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(_upgrade)
    metrics = AsyncMock()
    metrics.statistic.return_value = {}
    metrics.ratings.return_value = {}
    scope = AsyncMock(return_value="resilience-scope")
    tasks = TaskRegistry()

    async with AsyncSession(engine) as db:
        seed = PluginMarketPager(PluginMarketStore(PluginMarketOper(db)), scope, tasks=lambda: tasks)
        await seed.page(PluginMarketQuery(), AsyncMock(return_value=[Plugin(id="Keep", plugin_name="保留插件")]), metrics)
        await db.commit()

    base_time = time.time()
    wall = [base_time + 301.0]
    mono = [100.0]
    started = asyncio.Event()
    release = asyncio.Event()

    async def shielded_load(_force: bool) -> list[Plugin]:
        """
        等待请求取消后再放行，验证 asyncio.shield 保护后台刷新任务。
        """
        started.set()
        await release.wait()
        return [Plugin(id="Updated", plugin_name="更新后插件")]

    async with AsyncSession(engine) as db:
        pager = PluginMarketPager(
            PluginMarketStore(PluginMarketOper(db)),
            scope,
            tasks=lambda: tasks,
            wall_clock=lambda: wall[0],
            monotonic_clock=lambda: mono[0],
        )
        first = await pager.page(PluginMarketQuery(), shielded_load, metrics)
        assert first.refreshing is True
        await asyncio.wait_for(started.wait(), timeout=2.0)

        wait_task = asyncio.create_task(pager.page(PluginMarketQuery(wait=True), shielded_load, metrics))
        await asyncio.sleep(0.02)
        wait_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wait_task

        release.set()
        settled = await pager.page(PluginMarketQuery(wait=True), shielded_load, metrics)
        assert settled.refreshing is False and settled.items[0].id == "Updated"

        # 后台刷新抛出非预期异常时保留旧目录并进入退避窗口，不把异常泄露给前端。
        wall[0] = base_time + 1000.0
        boom_load = AsyncMock(side_effect=RuntimeError("unexpected"))
        assert (await pager.page(PluginMarketQuery(), boom_load, metrics)).items[0].id == "Updated"
        after_boom = await pager.page(PluginMarketQuery(wait=True), boom_load, metrics)
        assert after_boom.stale is True and after_boom.refreshing is False
        assert after_boom.items[0].id == "Updated"

        # 退避过期后，若后台任务登记器已关停，仍直接返回数据库中的已有快照。
        mono[0] = 200.0
        await tasks.shutdown(timeout_seconds=2.0)
        degraded = await pager.page(PluginMarketQuery(), boom_load, metrics)
        assert degraded.refreshing is False and degraded.items[0].id == "Updated"
    await engine.dispose()
