"""
复用调用方会话的订阅业务活动读写原语。
"""

from typing import Any, Optional, cast

from sqlalchemy import ColumnElement, delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Delete

from app.db.base import execute_dml
from app.db.models.subscribe import Subscribe
from app.db.models.subscribeactivity import SubscribeActivity
from app.db.models.subscribehistory import SubscribeHistory


class SubscribeActivityOper:
    """
    不自行提交事务的订阅活动存取器。
    """

    def __init__(self, session: Session | AsyncSession) -> None:
        """
        绑定调用方事务拥有的数据库会话。
        """
        self.session = session

    def stage(self, payload: dict[str, Any]) -> None:
        """
        暂存仍有订阅或完成历史归属的生命周期事实。

        写入前先刷新同事务中的主记录，保证 autoflush 关闭时也能看到新归属。

        :param payload: 已通过应用层定义的活动字段
        """
        if not isinstance(self.session, Session):
            raise RuntimeError("同步活动暂存需要调用方提供 Session")
        self.session.flush()
        if self._has_owner(self.session, payload["activity_key"]):
            self.session.add(SubscribeActivity(**payload))

    async def async_stage(self, payload: dict[str, Any]) -> None:
        """
        在异步调用方事务中暂存仍有主记录归属的生命周期事实。

        :param payload: 已通过应用层定义的活动字段
        """
        if not isinstance(self.session, AsyncSession):
            raise RuntimeError("异步活动暂存需要调用方提供 AsyncSession")
        await self.session.run_sync(lambda session: SubscribeActivityOper(session).stage(payload))

    def save(self, payload: dict[str, Any]) -> None:
        """
        同步保存轮次快照；无主记录时跳过迟到写入。

        :param payload: 已通过应用层定义的活动快照字段
        """
        if not isinstance(self.session, Session):
            raise RuntimeError("轮次快照需要同步会话")
        self.session.flush()
        if not self._has_owner(self.session, payload["activity_key"]):
            return
        row = self.session.execute(select(SubscribeActivity).where(SubscribeActivity.event_id == payload["event_id"])).scalar_one_or_none()
        if row is None:
            self.session.add(SubscribeActivity(**payload))
        elif row.activity_key == payload["activity_key"]:
            for key, value in payload.items():
                setattr(row, key, value)

    @staticmethod
    def _has_owner(session: Session, activity_key: Optional[str]) -> bool:
        """
        判断同步会话内是否存在订阅或完成历史归属。

        :param session: 当前调用方持有的同步会话
        :param activity_key: 活动归属键；空值不拥有活动
        :return: 任一主记录仍引用该键时返回 True
        """
        return bool(activity_key) and bool(session.scalar(select(
            exists(select(Subscribe.id).where(Subscribe.activity_key == activity_key))
            | exists(select(SubscribeHistory.id).where(SubscribeHistory.activity_key == activity_key))
        )))

    @staticmethod
    def reclaim_key(session: Session, activity_key: Optional[str]) -> int:
        """
        仅在两张归属表都不再引用时回收指定键的活动。

        :param session: 当前调用方持有的同步会话
        :param activity_key: 待检查的活动归属键
        :return: 实际删除的活动行数
        """
        if not activity_key:
            return 0
        return SubscribeActivityOper.reclaim_keys(session, [activity_key])

    @staticmethod
    async def async_reclaim_key(session: AsyncSession, activity_key: Optional[str]) -> int:
        """
        异步回收已没有任何订阅或历史归属的活动。

        :param session: 当前调用方持有的异步会话
        :param activity_key: 待检查的活动归属键
        :return: 实际删除的活动行数
        """
        if not activity_key:
            return 0
        return cast(int, await session.run_sync(
            lambda sync_session: SubscribeActivityOper.reclaim_key(sync_session, activity_key)
        ))

    @staticmethod
    def reclaim_keys(session: Session, activity_keys: list[Optional[str]]) -> int:
        """
        按一批已删除主记录的键回收无归属活动。

        :param session: 当前调用方持有的同步会话
        :param activity_keys: 本事务删除的主记录原有归属键
        :return: 实际删除的活动行数
        """
        keys = {key for key in activity_keys if key}
        if not keys:
            return 0
        session.flush()
        return execute_dml(session, _unowned_activity_delete(keys))

    @staticmethod
    def reclaim_orphans(session: Session, limit: int) -> int:
        """
        有界扫描无归属活动，并在 DELETE 中重新校验两张归属表。

        先通过 ``ix_subscribeactivity_key_event`` 仅索引扫描定位少量孤儿归属键，再按
        ``ix_subscribeactivity_key_time`` 取有界主键批次，避免全表回表与嵌套循环反连接。

        :param session: 当前调用方持有的同步会话
        :param limit: 本批最多选取并删除的活动行数
        :return: 实际删除的活动行数
        """
        if limit <= 0:
            return 0
        session.flush()
        orphan_keys = session.scalars(
            select(SubscribeActivity.activity_key)
            .distinct()
            .where(*_activity_orphan_conditions())
            .limit(limit)
        ).all()
        if not orphan_keys:
            return 0
        ids = session.scalars(
            select(SubscribeActivity.id)
            .where(SubscribeActivity.activity_key.in_(orphan_keys))
            .order_by(
                SubscribeActivity.activity_key.asc(),
                SubscribeActivity.started_at.asc(),
                SubscribeActivity.id.asc(),
            )
            .limit(limit)
        ).all()
        if not ids:
            return 0
        return execute_dml(
            session,
            delete(SubscribeActivity).where(SubscribeActivity.id.in_(ids), *_activity_orphan_conditions()),
        )

    def get(self, activity_key: str, event_id: str) -> SubscribeActivity | None:
        """
        在当前同步会话内读取指定订阅拥有的轮次。
        """
        if not isinstance(self.session, Session):
            raise RuntimeError("读取轮次进度需要同步会话")
        return cast(SubscribeActivity | None, self.session.execute(select(SubscribeActivity).where(
            SubscribeActivity.activity_key == activity_key, SubscribeActivity.event_id == event_id,
        )).scalar_one_or_none())

    def get_event(self, event_id: str) -> SubscribeActivity | None:
        """
        按唯一事件身份读取队列对应的活动，仅用于数据库内部结算。
        """
        if not isinstance(self.session, Session):
            raise RuntimeError("读取活动事件需要同步会话")
        return cast(SubscribeActivity | None, self.session.execute(select(SubscribeActivity).where(SubscribeActivity.event_id == event_id)).scalar_one_or_none())

    async def page(self, activity_key: str, *, kind: str | None, since: str | None,
                   until: str | None, before: str | None, limit: int) -> list[SubscribeActivity]:
        """
        异步按不可复用的递增行游标返回活动，避免并发新增导致翻页重复。
        """
        if not isinstance(self.session, AsyncSession):
            raise RuntimeError("活动分页需要异步会话")
        statement = select(SubscribeActivity).where(SubscribeActivity.activity_key == activity_key)
        if kind:
            statement = statement.where(SubscribeActivity.kind == kind)
        if since:
            statement = statement.where(SubscribeActivity.started_at >= since)
        if until:
            statement = statement.where(SubscribeActivity.started_at < until)
        if before is not None:
            cursor = select(SubscribeActivity.id).where(SubscribeActivity.activity_key == activity_key, SubscribeActivity.event_id == before).scalar_subquery()
            statement = statement.where(SubscribeActivity.id < cursor)
        rows = (await self.session.execute(statement.order_by(SubscribeActivity.id.desc()).limit(limit))).scalars().all()
        return list(rows)

    async def async_get(self, activity_key: str, event_id: str) -> SubscribeActivity | None:
        """
        在异步会话内读取同订阅拥有的完整活动。
        """
        if not isinstance(self.session, AsyncSession):
            raise RuntimeError("活动详情需要异步会话")
        return cast(SubscribeActivity | None, (await self.session.execute(select(SubscribeActivity).where(
            SubscribeActivity.activity_key == activity_key, SubscribeActivity.event_id == event_id,
        ))).scalar_one_or_none())


def _activity_orphan_conditions() -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """
    构造与当前活动行相关的双表无归属谓词。

    :return: 订阅与完成历史均不引用当前活动键时成立的两个 NOT EXISTS
    """
    return (
        ~exists(select(Subscribe.id).where(Subscribe.activity_key == SubscribeActivity.activity_key)),
        ~exists(select(SubscribeHistory.id).where(SubscribeHistory.activity_key == SubscribeActivity.activity_key)),
    )


def _unowned_activity_delete(activity_keys: set[str]) -> Delete:
    """
    构造带双表 NOT EXISTS 重新校验的活动删除语句。

    :param activity_keys: 本批待回收的有限活动键集合
    :return: 仅删除无订阅且无历史归属活动的 SQL DELETE
    """
    return delete(SubscribeActivity).where(
        SubscribeActivity.activity_key.in_(activity_keys), *_activity_orphan_conditions(),
    )
