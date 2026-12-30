"""
插件市场展示快照，独立于安装、来源选择及强制检查库存。
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from app.application.plugin.rating import PluginRatingService
from app.schemas.plugin import Plugin
from app.schemas.pluginmarket import PluginMarketPage, PluginMarketQuery


class PluginMarketUnavailableError(RuntimeError):
    """
    有市场索引读取失败，且未取得可用候选，无法确认市场为空。
    """


class PartialMarket(list[Plugin]):
    """
    保留旧列表行为，同时通知持久化层本轮存在未成功读取的仓库索引。
    """


class MarketStore(Protocol):
    """
    展示快照的短事务持久化端口。
    """

    async def refreshed_at(self, scope: str) -> float | None:
        """
        查询当前配置的快照时间。

        :param scope: 仓库、运行环境和安装身份的指纹
        :return: 上次发布的时间戳，未命中返回空
        """
        ...

    async def publish(
        self, scope: str, plugins: list[Plugin], counts: dict[str, int], ratings: dict[str, tuple[float, int]],
    ) -> None:
        """
        原子替换展示快照。

        :param scope: 当前配置指纹
        :param plugins: 来源合并和权限过滤后的市场清单
        :param counts: 以小写插件标识为键的安装量
        :param ratings: 以小写插件标识为键的平均评分
        """
        ...

    async def page(self, scope: str, query: PluginMarketQuery) -> PluginMarketPage | None:
        """
        查询指定快照的展示页。

        :param scope: 当前配置指纹
        :param query: 分页、排序和筛选参数
        :return: 对应展示页，配置已变化时返回空
        """
        ...


class PluginMarketPager:
    """
    复用五分钟内的展示快照，刷新失败时保留相同配置下的旧目录并短暂退避。
    """

    def __init__(self, store: MarketStore, scope: Callable[[], Awaitable[str]]) -> None:
        """
        每个应用生命周期独立协调并发刷新，不持有完整候选清单。
        """
        self._store = store
        self._scope = scope
        self._lock = asyncio.Lock()
        self._retry_after = 0.0
        self._failed_scope = ""

    async def page(
        self, query: PluginMarketQuery, load: Callable[[bool], Awaitable[list[Plugin]]], metrics: PluginRatingService,
    ) -> PluginMarketPage:
        """
        同一时刻只让一个请求建立快照，普通翻页不经过远程读取。
        """
        async with self._lock:
            scope = await self._scope()
            refreshed = await self._store.refreshed_at(scope)
            stale = scope == self._failed_scope and time.monotonic() < self._retry_after
            if query.force or query.refresh or refreshed is None or (not stale and time.time() - refreshed >= 300):
                stale = await self._refresh(scope, refreshed is not None, query.force, load, metrics)
            result = await self._store.page(scope, query)
            if result is None:
                raise PluginMarketUnavailableError("插件市场配置已变化，请重新加载")
            result.stale = stale
            return result

    async def _refresh(
        self, scope: str, has_snapshot: bool, force: bool,
        load: Callable[[bool], Awaitable[list[Plugin]]], metrics: PluginRatingService,
    ) -> bool:
        """
        只有同一配置下完整的结果可以替换已有快照。首次加载允许展示部分可用仓库。
        """
        try:
            plugins = await load(force)
            if has_snapshot and isinstance(plugins, PartialMarket):
                raise PluginMarketUnavailableError("部分插件仓库读取失败")
        except PluginMarketUnavailableError:
            if not has_snapshot:
                raise
            self._failed_scope = scope
            self._retry_after = time.monotonic() + 60
            return True
        statistics, ratings = await asyncio.gather(metrics.statistic(), metrics.ratings(None))
        counts: dict[str, int] = {}
        for key, value in statistics.items():
            counts.setdefault(key.lower(), int(value or 0))
        averages = {
            key.lower(): (float(value.get("average_rating") or 0), int(value.get("rating_count") or 0))
            for key, value in ratings.items()
        }
        if scope != await self._scope():
            raise PluginMarketUnavailableError("刷新期间插件市场配置已变化，请重新加载")
        await self._store.publish(scope, plugins, counts, averages)
        self._failed_scope = ""
        return False
