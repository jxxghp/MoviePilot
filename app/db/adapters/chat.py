"""
Agent 版本历史的短事务适配器，只在数据库提交成功后返回准入及展示提交事实。
"""

from collections.abc import Callable
from typing import Optional, TypeVar

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.application.messaging.chat import (
    AgentHistoryAdmission,
    AgentHistoryMessageReplacement,
    AgentHistorySessionMetadata,
    AgentHistorySnapshot,
    AgentHistoryTurnCommit,
    AgentHistoryVersion,
    AgentHistoryWriteConflictError,
)
from app.db.oper.agentchat import AgentChatOper
from app.db.uow import SqlAlchemyUnitOfWork

ResultT = TypeVar("ResultT")
# 只重读并重放无外部副作用的准入或追加操作，不重试完整替换或重新执行业务。
_HISTORY_WRITE_ATTEMPTS = 4


class TransactionalAgentHistoryRepository:
    """
    在调用方提供的独占短 Session 中读取或提交版本历史。

    accepted 回执不会按时间自动重新发放执行资格；所有重试都从新事务重新读取。
    """

    def __init__(self, session: Callable[[], Session]) -> None:
        """
        保存组合根提供的同步 Session 工厂，不保留活动 Session。
        """
        self._session = session

    def _write(self, operation: Callable[[AgentChatOper], ResultT], *, retry: bool) -> ResultT:
        """
        提交成功才返回冻结值；冲突后先回滚和关会话，再决定是否重读纯操作。
        """
        attempts = _HISTORY_WRITE_ATTEMPTS if retry else 1
        for attempt in range(attempts):
            session = self._session()
            unit_of_work = SqlAlchemyUnitOfWork(session)
            try:
                result = operation(AgentChatOper(session))
                unit_of_work.commit()
                return result
            except (IntegrityError, AgentHistoryWriteConflictError):
                unit_of_work.rollback()
                if attempt + 1 == attempts:
                    raise
            except Exception:
                unit_of_work.rollback()
                raise
            finally:
                session.close()
        raise RuntimeError("历史事务未取得终态")

    def prepare(self, session_id: str, user_id: str,
                metadata: Optional[AgentHistorySessionMetadata] = None,
                *, continue_from: Optional[AgentHistoryVersion] = None) -> AgentHistorySnapshot:
        """
        同事务补齐已验证来源并准备会话，提交后返回摘要与 epoch，不给业务执行资格。
        """
        return self._write(lambda repository: repository.stage_history_prepare(
            session_id, user_id, metadata, continue_from=continue_from,
        ), retry=True)

    def admit(self, version: AgentHistoryVersion, client_turn_id: str,
              request_digest: str) -> AgentHistoryAdmission:
        """
        原实例准入提交后才返回执行资格；不存在或重建的会话绝不通过字符串复活。
        """
        return self._write(lambda repository: repository.stage_history_admission(
            version, client_turn_id, request_digest,
        ), retry=True)

    def read(self, version: AgentHistoryVersion,
             client_turn_ids: tuple[str, ...]) -> AgentHistorySnapshot:
        """
        用一个数据库行版本读取消息和回执，离开事务前完成不可变投影。
        """
        session = self._session()
        try:
            return AgentChatOper(session).read_history(version, client_turn_ids)
        finally:
            session.close()

    def read_session(self, session_id: str, user_id: str,
                     client_turn_ids: tuple[str, ...]) -> Optional[AgentHistorySnapshot]:
        """
        在短事务惰性开启已存在行的保护并读取，不创建缺失会话或发放执行资格。
        """
        return self._write(lambda repository: repository.stage_history_session(
            session_id, user_id, client_turn_ids,
        ), retry=True)

    def view_session(self, session_id: str) -> Optional[AgentHistorySnapshot]:
        """
        在独占只读会话中投影展示，保留会话原有保护状态及版本。

        :param session_id: 调用方已通过管理员授权的规范会话标识
        :return: 与数据库会话脱离的展示快照，缺失时为 None
        """
        with self._session() as session:
            return AgentChatOper(session).view_history_session(session_id)

    def commit_turn(self, version: AgentHistoryVersion, client_turn_id: str,
                    request_digest: str, messages: list[dict[str, object]]) -> AgentHistorySnapshot:
        """
        原子提交展示与回执，竞争时重读追加操作，不把旧整列 JSON 写回。
        """
        return self._write(lambda repository: repository.stage_history_commit(
            version, client_turn_id, request_digest, messages,
        ), retry=True)

    def commit_turns(self, version: AgentHistoryVersion,
                     commits: tuple[AgentHistoryTurnCommit, ...],
                     messages: list[dict[str, object]], *,
                     replacements: tuple[AgentHistoryMessageReplacement, ...] = ()) -> AgentHistorySnapshot:
        """
        一次提交多个输入映射；完整目标替换发生冲突时不重放旧对象。

        :param version: 原准入绑定的实例，含目标替换时还要求精确匹配展示版本
        :param commits: 已准入输入各自的有序消息映射
        :param messages: 追加和完整替换涉及的最终消息
        :param replacements: 同事务替换的目标及其执行前完整快照
        :return: 消息与回执提交后的同行快照
        """
        return self._write(lambda repository: repository.stage_history_commits(
            version, commits, messages, replacements=replacements,
        ), retry=not replacements)

    def replace(self, version: AgentHistoryVersion,
                messages: list[dict[str, object]], *, title: Optional[str] = None) -> AgentHistorySnapshot:
        """
        仅按用户读取版本完整替换，冲突立即反馈，不自动重放旧快照。
        """
        return self._write(lambda repository: repository.stage_history_replace(
            version, messages, title=title,
        ), retry=False)
