"""
插件市场展示快照，独立于安装、来源选择及强制检查库存。
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Protocol, cast

from app.application.plugin.rating import PluginRatingService
from app.runtime.log import logger
from app.runtime.tasks import TaskRegistry, get_task_registry
from app.schemas.plugin import Plugin
from app.schemas.pluginmarket import PluginMarketPage, PluginMarketQuery

# 展示快照的默认有效期，单位秒；超过后先返回旧快照并在后台单飞刷新。
_SNAPSHOT_TTL: Final = 300.0
# 刷新失败后的退避窗口，单位秒；窗口内直接返回旧快照并标记 stale。
_FAILURE_RETRY_DELAY: Final = 60.0
# wait 请求单次等待后台刷新的上限，单位秒；超时后返回当前快照并保留 refreshing=True。
_WAIT_TIMEOUT: Final = 25.0
# 范围切换或非强制任务交接时的最大重新规划轮次，防止配置高频变化时死循环。
_MAX_PLAN_ROUNDS: Final = 3


class PluginMarketUnavailableError(RuntimeError):
    """
    有市场索引读取失败，且未取得可用候选，无法确认市场为空。
    """


class PartialMarket(list[Plugin]):
    """
    保留旧列表行为，同时通知持久化层本轮存在未成功读取的仓库索引。
    """


@dataclass(frozen=True, slots=True)
class _RefreshOutcome:
    """
    描述单次市场快照刷新的终态，避免业务失败经由任务登记器重复报告。

    :param stale: 本轮刷新失败并保留旧快照时为 True
    :param error: 无旧快照或需向外传播的业务异常；正常完成时为 None
    """

    stale: bool = False
    error: Exception | None = None


@dataclass(frozen=True, slots=True)
class _WaitPlan:
    """
    描述请求在释放锁后需要等待的在途刷新任务。

    :param task: 正在执行的后台刷新任务
    :param timeout: 等待上限，单位秒；None 表示一直等到任务结束
    :param incompatible: 当前任务属于旧范围或非强制模式，结束后需重新规划
    :param propagate_error: 任务返回业务异常时是否直接抛给当前调用方
    """

    task: asyncio.Task[_RefreshOutcome]
    timeout: float | None
    incompatible: bool
    propagate_error: bool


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


async def _collect_metrics(
    metrics: PluginRatingService,
) -> tuple[dict[str, int], dict[str, tuple[float, int]]]:
    """
    并发拉取插件安装统计与平均评分，并归一化为小写插件标识映射。

    :param metrics: 插件统计和评分应用服务
    :return: 安装量字典与 `(平均评分, 评分人数)` 字典
    """
    statistics, ratings = await asyncio.gather(metrics.statistic(), metrics.ratings(None))
    counts: dict[str, int] = {}
    for key, value in statistics.items():
        counts.setdefault(key.lower(), int(value or 0))
    averages = {
        key.lower(): (float(value.get("average_rating") or 0), int(value.get("rating_count") or 0))
        for key, value in ratings.items()
    }
    return counts, averages


class PluginMarketPager:
    """
    复用五分钟内的展示快照，过期后先返回已有快照并在后台单飞刷新。

    无可用快照、配置范围变化或显式要求刷新时同步等待；刷新失败时保留同配置下的旧目录并短暂退避。
    """

    def __init__(
        self,
        store: MarketStore,
        scope: Callable[[], Awaitable[str]],
        *,
        tasks: Callable[[], TaskRegistry] = get_task_registry,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        wait_timeout: float = _WAIT_TIMEOUT,
    ) -> None:
        """
        每个应用生命周期独立协调并发刷新，不持有完整候选清单。

        :param store: 持久化快照读写端口
        :param scope: 计算当前配置与来源指纹的异步工厂
        :param tasks: 托管后台刷新任务的登记器工厂
        :param wall_clock: 用于判断快照是否过期的挂钟函数，单位秒
        :param monotonic_clock: 用于计算失败退避窗口的单调时钟，单位秒
        :param wait_timeout: wait 请求单次等待后台刷新的上限，单位秒
        """
        self._store = store
        self._scope = scope
        self._tasks = tasks
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock
        self._wait_timeout = wait_timeout
        self._lock = asyncio.Lock()
        self._retry_after = 0.0
        self._failed_scope = ""
        self._refresh_task: asyncio.Task[_RefreshOutcome] | None = None
        self._refresh_scope = ""
        self._refresh_force = False

    async def page(
        self, query: PluginMarketQuery, load: Callable[[bool], Awaitable[list[Plugin]]], metrics: PluginRatingService,
    ) -> PluginMarketPage:
        """
        同一时刻只让一个后台任务刷新快照，已有快照过期时先返回旧页并后台刷新。

        :param query: 市场分页、筛选、排序与刷新控制参数
        :param load: 读取市场候选列表的异步回调，参数表示是否强制跳过索引缓存
        :param metrics: 插件安装量与评分服务
        :return: 当前页市场展示结果及后台刷新状态
        :raises PluginMarketUnavailableError: 无可用快照且刷新失败，或刷新期间配置变化
        """
        for _ in range(_MAX_PLAN_ROUNDS):
            async with self._lock:
                plan = await self._step_locked(query, load, metrics)
            if isinstance(plan, PluginMarketPage):
                return plan
            outcome = await self._await_task(plan.task, timeout=plan.timeout)
            if outcome is None:
                async with self._lock:
                    return await self._read_page_locked(await self._scope(), query)
            if plan.propagate_error and outcome.error is not None:
                raise outcome.error
            if not plan.incompatible:
                async with self._lock:
                    result = await self._read_page_or_none_locked(await self._scope(), query)
                    if result is not None:
                        return result
        raise PluginMarketUnavailableError("插件市场配置已变化，请重新加载")

    async def _step_locked(
        self, query: PluginMarketQuery, load: Callable[[bool], Awaitable[list[Plugin]]], metrics: PluginRatingService,
    ) -> PluginMarketPage | _WaitPlan:
        """
        在短锁内读取快照时间和在途状态，决定直接返回旧页还是等待刷新任务。
        """
        scope = await self._scope()
        refreshed = await self._store.refreshed_at(scope)
        has_snapshot = refreshed is not None
        stale = self._is_stale_locked(scope)
        expired = refreshed is None or self._wall_clock() - refreshed >= _SNAPSHOT_TTL
        blocking = not has_snapshot or query.force or query.refresh
        active = self._active_task_locked()

        if active is not None:
            return await self._handle_active_locked(scope, query, active, blocking)

        if not blocking and (not expired or stale):
            return await self._read_page_locked(scope, query)

        background = has_snapshot and not blocking
        task = self._start_refresh_locked(
            scope,
            has_snapshot=has_snapshot,
            force=query.force,
            background=background,
            load=load,
            metrics=metrics,
        )
        if task is None:
            return await self._read_page_locked(scope, query)
        if blocking or query.wait:
            return _WaitPlan(
                task=task,
                timeout=None if blocking else self._wait_timeout,
                incompatible=False,
                propagate_error=blocking,
            )
        return await self._read_page_locked(scope, query)

    async def _handle_active_locked(
        self,
        scope: str,
        query: PluginMarketQuery,
        active: asyncio.Task[_RefreshOutcome],
        blocking: bool,
    ) -> PluginMarketPage | _WaitPlan:
        """
        已有刷新任务在途时，普通请求直接读旧快照，显式等待或强制刷新按兼容性汇合。
        """
        compatible = self._refresh_scope == scope and (not query.force or self._refresh_force)
        if blocking or query.wait:
            return _WaitPlan(
                task=active,
                timeout=None if blocking else self._wait_timeout,
                incompatible=not compatible,
                propagate_error=blocking and compatible,
            )
        return await self._read_page_locked(scope, query)

    def _is_stale_locked(self, scope: str) -> bool:
        """
        判断当前配置是否处于上次刷新失败后的退避窗口内。
        """
        return scope == self._failed_scope and self._monotonic_clock() < self._retry_after

    def _active_task_locked(self) -> asyncio.Task[_RefreshOutcome] | None:
        """
        返回尚未结束的在途刷新任务，并在完成后及时清理引用。
        """
        if self._refresh_task is not None and self._refresh_task.done():
            self._refresh_task = None
            self._refresh_scope = ""
            self._refresh_force = False
        return self._refresh_task

    def _clear_task(self, task: asyncio.Task[_RefreshOutcome]) -> None:
        """
        在任务终态清理在途引用，避免首次调度前被取消时残留旧状态。
        """
        if self._refresh_task is task:
            self._refresh_task = None
            self._refresh_scope = ""
            self._refresh_force = False

    def _start_refresh_locked(
        self,
        scope: str,
        *,
        has_snapshot: bool,
        force: bool,
        background: bool,
        load: Callable[[bool], Awaitable[list[Plugin]]],
        metrics: PluginRatingService,
    ) -> asyncio.Task[_RefreshOutcome] | None:
        """
        通过任务登记器启动单飞刷新任务；关停期间拒绝创建时按有无旧快照降级或报错。
        """
        coro = self._run_refresh(
            scope,
            has_snapshot=has_snapshot,
            force=force,
            background=background,
            load=load,
            metrics=metrics,
        )
        try:
            task = cast(
                asyncio.Task[_RefreshOutcome],
                self._tasks().create(coro, owner="plugin.market.refresh"),
            )
        except RuntimeError as error:
            coro.close()
            if background and has_snapshot:
                return None
            raise PluginMarketUnavailableError("服务正在关闭，无法刷新插件市场") from error
        self._refresh_task = task
        self._refresh_scope = scope
        self._refresh_force = force
        task.add_done_callback(self._clear_task)
        return task

    async def _read_page_or_none_locked(
        self, scope: str, query: PluginMarketQuery,
    ) -> PluginMarketPage | None:
        """
        从持久化快照读取指定页，并附带当前 stale 与 refreshing 状态。
        """
        result = await self._store.page(scope, query)
        if result is None:
            return None
        result.stale = self._is_stale_locked(scope)
        result.refreshing = self._active_task_locked() is not None
        return result

    async def _read_page_locked(
        self, scope: str, query: PluginMarketQuery,
    ) -> PluginMarketPage:
        """
        读取当前配置对应的展示页，快照缺失时抛出配置变化错误。
        """
        result = await self._read_page_or_none_locked(scope, query)
        if result is None:
            raise PluginMarketUnavailableError("插件市场配置已变化，请重新加载")
        return result

    @staticmethod
    async def _await_task(
        task: asyncio.Task[_RefreshOutcome], *, timeout: float | None,
    ) -> _RefreshOutcome | None:
        """
        等待后台刷新任务结束；请求取消或超时不影响后台任务继续完成。

        :param task: 在途的后台刷新任务
        :param timeout: 等待超时时间，单位秒；None 表示无限等待
        :return: 任务终态结果；等待超时返回 None
        :raises PluginMarketUnavailableError: 后台刷新任务被宿主关停取消
        """
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except TimeoutError:
            return None
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and (current is None or current.cancelling() == 0):
                # 后台刷新因宿主关停被取消，而非当前请求断开，不能把关停伪装为请求取消。
                raise PluginMarketUnavailableError("插件市场刷新已取消，请重新加载") from None
            raise

    async def _run_refresh(
        self,
        scope: str,
        *,
        has_snapshot: bool,
        force: bool,
        background: bool,
        load: Callable[[bool], Awaitable[list[Plugin]]],
        metrics: PluginRatingService,
    ) -> _RefreshOutcome:
        """
        拉取远程目录与公开指标并在短锁内发布快照；网络阶段不占用本地读锁。
        """
        try:
            plugins = await load(force)
            if has_snapshot and isinstance(plugins, PartialMarket):
                raise PluginMarketUnavailableError("部分插件仓库读取失败")
            counts, averages = await _collect_metrics(metrics)
            return await self._publish_refresh(
                scope, plugins, counts, averages, background=background,
            )
        except PluginMarketUnavailableError as error:
            return await self._record_failure(scope, error, has_snapshot=has_snapshot)
        except Exception as error:  # noqa: BLE001 - 后台任务需收口非预期异常，避免重复上报并保护旧快照
            if not background:
                return _RefreshOutcome(error=error)
            logger.warning("后台刷新插件市场快照失败：%s", error)
            return await self._record_failure(scope, error, has_snapshot=has_snapshot)

    async def _publish_refresh(
        self,
        scope: str,
        plugins: list[Plugin],
        counts: dict[str, int],
        averages: dict[str, tuple[float, int]],
        *,
        background: bool,
    ) -> _RefreshOutcome:
        """
        在短锁内复核范围并替换快照，防止刷新期间配置变化后写入旧数据。
        """
        async with self._lock:
            if scope != await self._scope():
                if background:
                    return _RefreshOutcome(stale=False)
                return _RefreshOutcome(
                    error=PluginMarketUnavailableError("刷新期间插件市场配置已变化，请重新加载"),
                )
            await self._store.publish(scope, plugins, counts, averages)
            if self._failed_scope == scope:
                self._failed_scope = ""
            return _RefreshOutcome(stale=False)

    async def _record_failure(
        self, scope: str, error: Exception, *, has_snapshot: bool,
    ) -> _RefreshOutcome:
        """
        记录已有快照场景下的失败退避；无旧快照时把业务异常返回给等待中的调用方。
        """
        if not has_snapshot:
            return _RefreshOutcome(error=error)
        async with self._lock:
            self._failed_scope = scope
            self._retry_after = self._monotonic_clock() + _FAILURE_RETRY_DELAY
        return _RefreshOutcome(stale=True)
