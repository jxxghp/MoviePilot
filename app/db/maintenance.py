"""
数据维护用例的 SQLAlchemy 适配器。
"""

from typing import Any, Callable, ContextManager

from sqlalchemy import delete, exists, select
from sqlalchemy.orm import aliased

from app.db.base import execute_dml
from app.db.models.agentchat import AgentChat
from app.db.models.agentinvocation import AgentInvocation
from app.db.models.agenttask import AgentTask
from app.db.models.agenttaskrun import AgentTaskRun
from app.db.models.downloadfailure import DownloadFailure
from app.db.models.downloadhistory import DownloadFiles, DownloadHistory
from app.db.models.message import Message
from app.db.models.outbox import OutboxMessage
from app.db.models.siteuserdata import SiteUserData
from app.db.models.subscribeactivity import SubscribeActivity
from app.db.models.subscribehistory import SubscribeHistory
from app.db.models.subscriptionsearch import SubscriptionSearchBatch, SubscriptionSearchTask
from app.db.models.transferhistory import TransferHistory
from app.db.oper.subscribeactivity import SubscribeActivityOper
from app.db.uow import SqlAlchemyUnitOfWork

_SEARCH_TASK_TERMINAL_STATES = ("completed", "failed", "cancelled", "skipped")


class DatabaseCleanupRepository:
    """
    把应用层清理端口映射到现有模型批量删除方法。
    """

    def __init__(self, *, session_factory: Callable[[], ContextManager[Any]]) -> None:
        """
        保存会话工厂，使测试和不同数据库后端可以显式注入。
        """
        self._session_factory = session_factory

    def session(self) -> ContextManager[Any]:
        """
        创建一次维护运行共用的数据库会话。
        """
        return self._session_factory()

    @staticmethod
    def unit_of_work(db: Any) -> SqlAlchemyUnitOfWork:
        """
        把当前维护 Session 适配成显式批次事务边界。
        """
        return SqlAlchemyUnitOfWork(db)

    @staticmethod
    def delete_messages(db: Any, cutoff: str, limit: int) -> int:
        """
        删除早于截止时间的消息。
        """
        return Message.delete_before(db=db, before_time=cutoff, limit=limit)

    @staticmethod
    def delete_download_history(db: Any, cutoff: str, limit: int) -> int:
        """
        删除早于截止时间的下载历史。
        """
        return DownloadHistory.delete_before(
            db=db,
            before_time=cutoff,
            limit=limit,
        )

    @staticmethod
    def delete_download_orphans(db: Any, limit: int) -> int:
        """
        删除已经失去父下载历史的文件记录。
        """
        return DownloadFiles.delete_orphans(db=db, limit=limit)

    @staticmethod
    def delete_site_userdata(db: Any, cutoff: str, limit: int) -> int:
        """
        删除早于截止日期的站点用户数据快照。
        """
        return SiteUserData.delete_before(db=db, before_day=cutoff, limit=limit)

    @staticmethod
    def delete_transfer_history(db: Any, cutoff: str, limit: int) -> int:
        """
        删除早于截止时间的整理历史。
        """
        return TransferHistory.delete_before(
            db=db,
            before_time=cutoff,
            limit=limit,
        )

    @staticmethod
    def delete_download_failures(db: Any, cutoff: str, limit: int) -> int:
        """
        删除已经过期的下载失败冷却记录。
        """
        return DownloadFailure.delete_expired(
            db=db,
            before_time=cutoff,
            limit=limit,
        )

    @staticmethod
    def delete_subscribe_history(db: Any, cutoff: str, limit: int) -> int:
        """
        分批删除过期订阅历史，并在同一事务回收已无归属的活动。
        """
        records = db.execute(
            select(SubscribeHistory.id, SubscribeHistory.activity_key)
            .where(SubscribeHistory.date < cutoff)
            .order_by(SubscribeHistory.date.asc(), SubscribeHistory.id.asc())
            .limit(limit)
        ).all()
        if not records:
            return 0
        history_ids = [record.id for record in records]
        affected = execute_dml(
            db,
            delete(SubscribeHistory).where(SubscribeHistory.id.in_(history_ids)),
            execution_options={"synchronize_session": False},
        )
        SubscribeActivityOper.reclaim_keys(db, [record.activity_key for record in records])
        return affected

    @staticmethod
    def delete_subscribe_activity_orphans(db: Any, limit: int) -> int:
        """
        有界回收已无订阅和完成历史归属的活动。
        """
        return SubscribeActivityOper.reclaim_orphans(db, limit)

    @staticmethod
    def delete_subscribe_activity(db: Any, cutoff: str, limit: int, *, empty: bool) -> int:
        """
        仅回收已结束的搜索与刷新轮次，保留生命周期事件和持久队列的恢复事实。

        :param db: 持有当前批次事务的维护会话
        :param cutoff: 以 UTC ISO 字符串表示的轮次结束时间上限
        :param limit: 当前事务最多删除的活动行数
        :param empty: 为真时只选空跑状态，否则选择其他已知终态
        :return: 当前批次暂存删除的行数
        """
        if limit <= 0:
            return 0
        statuses = ("empty",) if empty else ("completed", "cancelled", "not_submitted", "failed")
        resumable_task = exists(select(SubscriptionSearchTask.id).where(
            SubscriptionSearchTask.task_id == SubscribeActivity.event_id,
            SubscriptionSearchTask.state.not_in(_SEARCH_TASK_TERMINAL_STATES),
        ))
        eligible = (
            SubscribeActivity.status.in_(statuses),
            SubscribeActivity.kind.in_(("search", "refresh")),
            SubscribeActivity.finished_at < cutoff,
            ~resumable_task,
        )
        ids = db.scalars(
            select(SubscribeActivity.id)
            .where(*eligible)
            .order_by(SubscribeActivity.status, SubscribeActivity.finished_at, SubscribeActivity.id)
            .limit(limit)
        ).all()
        if not ids:
            return 0
        # PostgreSQL 可能在等待行锁时遇到轮次复写，删除时重新校验当前活动状态和结束时间。
        return execute_dml(
            db, delete(SubscribeActivity).where(SubscribeActivity.id.in_(ids), *eligible),
            execution_options={"synchronize_session": False},
        )

    @staticmethod
    def delete_agent_chats(db: Any, cutoff: str, limit: int) -> int:
        """
        回收无任务引用及未确认轮次的旧会话，回执留给独立孤立记录清理。

        同身份可能还有存活的遗留重复行，不能随单条会话删除共享的工具回执。

        :return: 最终仍满足保留策略并暂存删除的会话数
        """
        task_reference = exists(
            select(AgentTask.id).where(AgentTask.session_id == AgentChat.session_id)
        )
        uncertain = aliased(AgentInvocation)
        invocation_reference = exists(
            select(uncertain.id).where(
                uncertain.principal_id == AgentChat.user_id,
                uncertain.session_id == AgentChat.session_id,
                uncertain.status.in_(("running", "unknown")),
            ).correlate(AgentChat)
        )
        eligible = (
            AgentChat.updated_at < cutoff, AgentChat.history_pending_count == 0,
            ~task_reference, ~invocation_reference,
        )
        ids = list(db.execute(
            select(AgentChat.id).where(
                *eligible,
            ).order_by(AgentChat.updated_at.asc(), AgentChat.id.asc()).limit(limit)
        ).scalars())
        if not ids:
            return 0
        # 候选选出后仍可能有另一事务准入；最终 DELETE 必须重新比较资格。
        return execute_dml(db, delete(AgentChat).where(AgentChat.id.in_(ids), *eligible))

    @staticmethod
    def delete_agent_invocations(db: Any, cutoff: str, limit: int) -> int:
        """
        清理无聊天行的旧提交回执和终态历史，不回收投递结果不确定的恢复状态。

        与历史准备按回执主键顺序竞争行锁；获锁后另发 DELETE，在 PostgreSQL
        READ COMMITTED 下用新快照重查存活会话，不能沿用等待前的候选结果。

        :return: 获锁后仍无同身份会话并暂存删除的回执数
        """
        chat_reference = exists(select(AgentChat.id).where(
            AgentChat.user_id == AgentInvocation.principal_id,
            AgentChat.session_id == AgentInvocation.session_id,
        ))
        eligible = (
            AgentInvocation.status.in_(("succeeded", "failed", "pending")),
            AgentInvocation.updated_at < cutoff,
            ~chat_reference,
        )
        ids = list(db.execute(
            select(AgentInvocation.id).where(*eligible)
            .order_by(AgentInvocation.id).limit(limit).with_for_update()
        ).scalars())
        if not ids:
            return 0
        return execute_dml(
            db, delete(AgentInvocation).where(AgentInvocation.id.in_(ids), *eligible),
            execution_options={"synchronize_session": False},
        )

    @staticmethod
    def delete_agent_task_runs(db: Any, cutoff: str, limit: int) -> int:
        """
        清理旧终态运行，但保留运行中和父任务最后一次运行。
        """
        latest_run_reference = exists(
            select(AgentTask.id).where(AgentTask.last_run_id == AgentTaskRun.run_id)
        )
        return DatabaseCleanupRepository._delete_selected_ids(
            db=db,
            model=AgentTaskRun,
            condition=(
                (AgentTaskRun.started_at < cutoff)
                & (AgentTaskRun.status != "running")
                & ~latest_run_reference
            ),
            limit=limit,
        )

    @staticmethod
    def delete_subscription_search_tasks(db: Any, cutoff: str, limit: int) -> int:
        """
        清理已过期且处于终态的订阅搜索任务，保留排队、运行中及站点限流等待记录。
        """
        return DatabaseCleanupRepository._delete_selected_ids(
            db=db,
            model=SubscriptionSearchTask,
            condition=(
                SubscriptionSearchTask.state.in_(_SEARCH_TASK_TERMINAL_STATES)
                & (SubscriptionSearchTask.updated_at < cutoff)
            ),
            limit=limit,
        )

    @staticmethod
    def delete_subscription_search_batches(db: Any, cutoff: str, limit: int) -> int:
        """
        清理已过期、处于终态且无残留子任务的订阅搜索批次。
        """
        task_reference = exists(
            select(SubscriptionSearchTask.id).where(
                SubscriptionSearchTask.batch_id == SubscriptionSearchBatch.batch_id
            )
        )
        return DatabaseCleanupRepository._delete_selected_ids(
            db=db,
            model=SubscriptionSearchBatch,
            condition=(
                SubscriptionSearchBatch.state.in_(_SEARCH_TASK_TERMINAL_STATES)
                & (SubscriptionSearchBatch.updated_at < cutoff)
                & ~task_reference
            ),
            limit=limit,
        )

    @staticmethod
    def delete_outbox_completed(db: Any, cutoff: str, limit: int) -> int:
        """
        删除过期 completed 记录，事务提交由维护用例统一控制。
        """
        return DatabaseCleanupRepository._delete_outbox_status(
            db=db,
            status="completed",
            timestamp_column=OutboxMessage.completed_at,
            cutoff=cutoff,
            limit=limit,
        )

    @staticmethod
    def delete_outbox_dead(db: Any, cutoff: str, limit: int) -> int:
        """
        删除过期 dead-letter 记录，保留 pending/processing 恢复语义。
        """
        return DatabaseCleanupRepository._delete_outbox_status(
            db=db,
            status="dead",
            timestamp_column=OutboxMessage.next_retry_at,
            cutoff=cutoff,
            limit=limit,
        )

    @staticmethod
    def _delete_outbox_status(
        *,
        db: Any,
        status: str,
        timestamp_column: Any,
        cutoff: str,
        limit: int,
    ) -> int:
        """
        先锁定有限 ID 再删除，避免一次维护事务无界膨胀。
        """
        message_ids = db.execute(
            select(OutboxMessage.id)
            .where(
                OutboxMessage.status == status,
                timestamp_column.is_not(None),
                timestamp_column < cutoff,
            )
            .order_by(OutboxMessage.id)
            .limit(limit)
        ).scalars().all()
        if not message_ids:
            return 0
        return execute_dml(
            db,
            delete(OutboxMessage).where(OutboxMessage.id.in_(message_ids)),
            execution_options={"synchronize_session": False},
        )

    @staticmethod
    def _delete_selected_ids(
        *,
        db: Any,
        model: Any,
        condition: Any,
        limit: int,
    ) -> int:
        """
        按安全谓词锁定有限主键并暂存删除。
        """
        record_ids = db.execute(
            select(model.id)
            .where(condition)
            .order_by(model.id)
            .limit(limit)
        ).scalars().all()
        if not record_ids:
            return 0
        return execute_dml(
            db,
            delete(model).where(model.id.in_(record_ids)),
            execution_options={"synchronize_session": False},
        )
