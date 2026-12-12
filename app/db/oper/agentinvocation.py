"""
调用方事务内的 Agent 写工具回执数据操作。
"""

from typing import cast

from sqlalchemy import Select, delete, exists, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Delete

from app.db.base import DbOper, execute_dml
from app.db.models.agentchat import AgentChat
from app.db.models.agentinvocation import AgentInvocation


def session_receipt_lock(principal_id: str, session_id: str) -> Select[tuple[int]]:
    """
    构造同身份回执按主键加锁的查询，供同步和异步删除及历史准备共用锁顺序。

    :param principal_id: 会话所属的可信主体
    :param session_id: 精确会话标识
    :return: 调用方必须完整消费且锁持有至事务结束的查询
    """
    return select(AgentInvocation.id).where(
        AgentInvocation.principal_id == principal_id,
        AgentInvocation.session_id == session_id,
    ).order_by(AgentInvocation.id).with_for_update()


def terminal_session_delete(
    principal_id: str, session_id: str, *, excluded_chat_id: int | None = None,
) -> Delete:
    """
    构造最终仍无其他同身份聊天行时才生效的终态回执删除语句。

    不创建会话或访问数据库。调用方必须先完整获取同身份回执行锁，再删回执和目标聊天行。

    :param principal_id: 会话所属的可信主体
    :param session_id: 精确会话标识
    :param excluded_chat_id: 同事务即将删除的单一聊天行；为空时要求没有任何所属聊天行
    :return: 保留运行中及未知回执，且在实际执行时重查聊天归属的删除语句
    """
    chat_reference = select(AgentChat.id).where(
        AgentChat.user_id == principal_id, AgentChat.session_id == session_id,
    )
    if excluded_chat_id is not None:
        chat_reference = chat_reference.where(AgentChat.id != excluded_chat_id)
    return delete(AgentInvocation).where(
        AgentInvocation.principal_id == principal_id,
        AgentInvocation.session_id == session_id,
        AgentInvocation.status.in_(("succeeded", "failed", "pending")),
        ~exists(chat_reference),
    )


class AgentInvocationOper(DbOper):
    """
    必须显式传入 Session；唯一键认领和 token 条件更新均由数据库保证。
    """

    def __init__(self, db: Session) -> None:
        """
        保存调用方事务的独占 Session，不自行提交。
        """
        super().__init__(db)
        self._session = db

    def get(
        self, principal_id: str, session_id: str, invocation_id: str,
    ) -> AgentInvocation | None:
        """
        按完整身份读取单条回执，避免不同用户和会话交叉复用。
        """
        return cast(AgentInvocation | None, self._session.execute(
            select(AgentInvocation).where(
                AgentInvocation.principal_id == principal_id,
                AgentInvocation.session_id == session_id,
                AgentInvocation.invocation_id == invocation_id,
            )
        ).scalar_one_or_none())

    def lock_session_receipts(self, principal_id: str, session_id: str) -> None:
        """
        在创建会话前锁住同身份现有回执，与孤立回执清理串行，锁持有至调用方事务结束。

        统一先按主键锁回执再写聊天行，避免与会话删除形成相反的锁顺序。
        不创建缺失回执，不提交或回滚事务。

        :param principal_id: 准备会话的可信主体
        :param session_id: 将要创建或打开的规范会话标识
        """
        self._session.execute(
            session_receipt_lock(principal_id, session_id),
        ).scalars().all()

    def find_unresolved(
        self,
        principal_id: str,
        session_id: str,
        *,
        tool_name: str,
        arguments_digest: str,
    ) -> AgentInvocation | None:
        """
        查询最近的相同参数恢复状态，不跨用户、会话或工具复用。
        """
        return cast(AgentInvocation | None, self._session.execute(
            select(AgentInvocation).where(
                AgentInvocation.principal_id == principal_id,
                AgentInvocation.session_id == session_id,
                AgentInvocation.tool_name == tool_name,
                AgentInvocation.arguments_digest == arguments_digest,
                AgentInvocation.status.in_(("running", "unknown")),
            ).order_by(AgentInvocation.id.desc()).limit(1)
        ).scalar_one_or_none())

    def stage_claim(self, record: AgentInvocation) -> bool:
        """
        唯一身份首次插入才获得执行权，并发竞争不会先查后写。
        """
        dialect = self._session.get_bind().dialect.name
        if dialect == "postgresql":
            statement = postgres_insert(AgentInvocation)
        elif dialect == "sqlite":
            statement = sqlite_insert(AgentInvocation)
        else:
            raise RuntimeError(f"不支持的 Agent 调用数据库：{dialect}")
        values = {
            column.name: getattr(record, column.name)
            for column in AgentInvocation.__table__.columns
            if column.name != "id"
        }
        inserted = self._session.execute(
            statement.values(**values).on_conflict_do_nothing(
                index_elements=["principal_id", "session_id", "invocation_id"],
            ).returning(AgentInvocation.id)
        ).scalar_one_or_none()
        return inserted is not None

    def stage_finish(
        self,
        record: AgentInvocation,
        *,
        claim_token: str,
        status: str,
        summary: str,
        updated_at: str,
    ) -> bool:
        """
        只有当前未收口 owner 可以记录执行或核验结果。
        """
        return bool(execute_dml(
            self._session,
            update(AgentInvocation).where(
                AgentInvocation.id == record.id,
                AgentInvocation.claim_token == claim_token,
                AgentInvocation.status.in_(("running", "unknown")),
            ).values(status=status, summary=summary, updated_at=updated_at),
            execution_options={"synchronize_session": False},
        ))

    def stage_recover(self, *, claim_token: str, summary: str, updated_at: str) -> int:
        """
        冷启动撤销旧执行权，未知状态不会依据时间再次进入运行态。
        """
        return execute_dml(
            self._session,
            update(AgentInvocation).where(AgentInvocation.status == "running").values(
                status="unknown", claim_token=claim_token,
                summary=summary, updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    def stage_delete_session(
        self, principal_id: str, session_id: str, *, excluded_chat_id: int | None = None,
    ) -> int:
        """
        按主键锁定回执后，仅暂存最终无其他聊天归属的已确认提交和终态回执删除。

        :param principal_id: 会话所属的可信主体
        :param session_id: 精确会话标识
        :param excluded_chat_id: 同事务即将删除的单一聊天行，不排除其他遗留重复行
        :return: 实际暂存删除的终态回执数；存在其他所属聊天行时为零
        """
        self.lock_session_receipts(principal_id, session_id)
        return execute_dml(
            self._session,
            terminal_session_delete(principal_id, session_id, excluded_chat_id=excluded_chat_id),
            execution_options={"synchronize_session": False},
        )
