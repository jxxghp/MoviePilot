"""
插件市场展示快照的 HTTP 和数据库契约。
"""

import asyncio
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
    catalog.market_page.return_value = PluginMarketPage(revision="v", items=[], total=0)
    monkeypatch.setattr(endpoint, "get_plugin_catalog_query", lambda: catalog)
    monkeypatch.setattr(endpoint, "get_plugin_rating_service", lambda: None)
    api = FastAPI()
    api.include_router(endpoint.router, prefix="/plugin")
    api.dependency_overrides[endpoint.get_current_active_superuser_async] = lambda: None
    with TestClient(api) as client:
        assert client.get("/plugin/market/page?author=a&author=b&label=c").status_code == 200
        query = catalog.market_page.await_args.args[0]
        assert query.author == ["a", "b"] and query.label == ["c"]
        assert client.get("/plugin/market/page?count=201").status_code == 422
        assert client.get("/plugin/market/page?sort_by=other").status_code == 422
        catalog.market_page.side_effect = PluginMarketUnavailableError("网络错误")
        assert client.get("/plugin/market/page").status_code == 424
