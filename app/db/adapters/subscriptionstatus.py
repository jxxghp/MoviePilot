"""
订阅执行状态的请求级异步 SQLAlchemy 适配器。
"""

from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.application.subscription.execution import SearchBatchSnapshot, SearchTaskSnapshot
from app.db.models.subscribeactivity import SubscribeActivity
from app.db.models.subscriptionsearch import SubscriptionSearchBatch, SubscriptionSearchTask


def _download_counts(counts: dict[str, Any]) -> dict[str, int]:
    """
    从活动计数中取出成功提交的分类计数。
    """
    return {key: value for key, value in counts.items()
            if key in {"submitted", "initial_submitted", "upgrade_submitted", "full_upgrade_submitted"}
            and isinstance(value, int)}


def _rejection_summary(activity: Optional[SubscribeActivity]) -> tuple[int, dict[str, int]]:
    """
    提取单任务活动中的过滤拒绝计数与原因分布，兼容仅含资源明细的历史活动记录。
    """
    if activity is None:
        return 0, {}
    details = activity.details if isinstance(activity.details, dict) else {}
    stored_reasons = details.get("rejection_reasons")
    if isinstance(stored_reasons, dict):
        reasons = {
            str(reason): count
            for reason, count in stored_reasons.items()
            if reason and isinstance(count, int) and count > 0
        }
    else:
        resources = details.get("resources", [])
        counter = Counter(
            str(resource.get("reason") or "不符合订阅筛选条件")
            for resource in (resources if isinstance(resources, list) else [])
            if isinstance(resource, dict) and resource.get("decision") == "rejected"
        )
        reasons = dict(counter)
    ordered_reasons = {
        reason: count
        for reason, count in sorted(reasons.items(), key=lambda item: (-item[1], item[0]))
    }
    counts = activity.counts if isinstance(activity.counts, dict) else {}
    rejected_count = counts.get("rejected")
    if not isinstance(rejected_count, int) or rejected_count < 0:
        rejected_count = sum(ordered_reasons.values())
    return rejected_count, ordered_reasons


def _task(record: SubscriptionSearchTask, activity: Optional[SubscribeActivity] = None) -> SearchTaskSnapshot:
    """
    复制可脱离 AsyncSession 使用的搜索任务快照。
    """
    rejected_count, rejection_reasons = _rejection_summary(activity)
    return SearchTaskSnapshot(
        download_counts=_download_counts(activity.counts if activity else {}),
        downloads=tuple({**resource, "subscription_id": record.subscription_id, "task_id": record.task_id}
                        for resource in (activity.details.get("resources", []) if activity else [])
                        if isinstance(resource, dict) and resource.get("decision") == "submitted"),
        rejected_count=rejected_count,
        rejection_reasons=rejection_reasons,
        task_id=record.task_id,
        batch_id=record.batch_id,
        subscription_id=record.subscription_id,
        source=record.source,
        priority=record.priority,
        position=record.position,
        state=record.state,
        phase=record.phase,
        attempt_count=record.attempt_count,
        cancel_requested=bool(record.cancel_requested),
        lease_token=record.lease_token,
        created_at=record.created_at,
        updated_at=record.updated_at,
        available_at=record.available_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        last_error=record.last_error,
        current_site_id=record.current_site_id,
    )


def _batch(record: SubscriptionSearchBatch) -> SearchBatchSnapshot:
    """
    复制可脱离 AsyncSession 使用的搜索批次快照。
    """
    return SearchBatchSnapshot(
        batch_id=record.batch_id,
        source=record.source,
        state=record.state,
        priority=record.priority,
        total_count=record.total_count,
        finished_count=record.finished_count,
        failed_count=record.failed_count,
        cancelled_count=record.cancelled_count,
        skipped_count=record.skipped_count,
        cancel_requested=bool(record.cancel_requested),
        created_at=record.created_at,
        updated_at=record.updated_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        last_error=record.last_error,
    )


class SessionSubscriptionExecutionStatusRepository:
    """
    复用请求 AsyncSession 批量读取搜索执行事实。
    """

    def __init__(self, session: AsyncSession) -> None:
        """
        绑定请求持有的异步会话。
        """
        self._session = session

    async def latest_search_tasks(
        self,
        subscription_ids: tuple[int, ...],
    ) -> dict[int, SearchTaskSnapshot]:
        """
        在库内选取每条订阅最新的任务，同一时间按主键倒序决胜。只关联活动计数。

        :param subscription_ids: 本次已授权的订阅编号
        :return: 每个有搜索记录的订阅对应的最近任务
        """
        if not subscription_ids:
            return {}
        task = SubscriptionSearchTask
        order = (task.updated_at.desc(), task.id.desc())
        ranked = select(
            task.id, func.row_number().over(partition_by=task.subscription_id, order_by=order).label("rank_in_sub")
        ).where(task.subscription_id.in_(subscription_ids)).subquery()
        result = await self._session.execute(
            select(task, SubscribeActivity.counts)
            .outerjoin(SubscribeActivity, SubscribeActivity.event_id == task.task_id)
            .where(task.id.in_(select(ranked.c.id).where(ranked.c.rank_in_sub == 1)))
            .order_by(*order)
        )
        return {record.subscription_id: replace(_task(record), download_counts=_download_counts(counts or {}))
                for record, counts in result}

    async def list_batches(self, *, limit: int) -> list[SearchBatchSnapshot]:
        """
        返回最近更新的批次，访问范围由应用服务依据任务校验。
        """
        result = await self._session.execute(
            select(SubscriptionSearchBatch)
            .where(SubscriptionSearchBatch.total_count > 0)
            .order_by(
                SubscriptionSearchBatch.updated_at.desc(),
                SubscriptionSearchBatch.id.desc(),
            )
            .limit(limit)
        )
        return [_batch(record) for record in result.scalars().all()]

    async def get_batch(self, batch_id: str) -> Optional[SearchBatchSnapshot]:
        """
        按稳定批次 ID 返回状态快照。
        """
        result = await self._session.execute(
            select(SubscriptionSearchBatch).where(
                SubscriptionSearchBatch.batch_id == batch_id
            )
        )
        record = result.scalars().first()
        return _batch(record) if record else None

    async def list_batch_tasks(self, batch_id: str) -> list[SearchTaskSnapshot]:
        """
        按持久位置返回批次任务，供访问校验和当前阶段投影。

        :param batch_id: 持久搜索批次编号
        :return: 批次内的有序任务
        """
        return [task async for _, tasks in self.iter_batch_tasks((batch_id,)) for task in tasks]

    async def iter_batch_tasks(self, batch_ids: tuple[str, ...]) -> AsyncIterator[tuple[str, list[SearchTaskSnapshot]]]:
        """
        一次查询有序任务和投影所需的活动字段。分段消费结果，不同时持有所有批次的活动明细。

        :param batch_ids: 当前页选中的批次编号
        :yield: 批次编号和该批次的全部任务，无任务的批次不产生结果
        """
        if not batch_ids:
            return
        task = SubscriptionSearchTask
        stream = await self._session.stream(
            select(SubscriptionSearchTask, SubscribeActivity)
            .options(load_only(SubscribeActivity.counts, SubscribeActivity.details))
            .outerjoin(SubscribeActivity, SubscribeActivity.event_id == task.task_id)
            .where(task.batch_id.in_(batch_ids))
            .order_by(task.batch_id, task.position, task.id)
            .execution_options(yield_per=128)
        )
        tasks: list[SearchTaskSnapshot] = []
        try:
            async for rows in stream.partitions():
                for record, activity in rows:
                    if tasks and record.batch_id != tasks[0].batch_id:
                        yield tasks[0].batch_id, tasks
                        tasks = []
                    tasks.append(_task(record, activity))
            if tasks:
                yield tasks[0].batch_id, tasks
        finally:
            await stream.close()
