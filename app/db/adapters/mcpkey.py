"""
将用户个人 MCP API 密钥持久化端口适配为独占短生命周期 SQLAlchemy 事务。
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.application.security.mcpkey import (
    McpApiKeyRecord,
    McpKeyUnitOfWork,
    normalize_mcp_key_scopes,
)
from app.application.security.user import UserSnapshot
from app.db.adapters.user import SqlAlchemyUserRepository
from app.db.models.mcpkey import McpApiKey
from app.db.models.user import User
from app.db.oper.mcpkey import McpApiKeyOper


def _to_record(row: McpApiKey) -> McpApiKeyRecord:
    """
    将 ORM 行复制为脱离会话的不可变密钥记录。
    """
    return McpApiKeyRecord(
        key_id=row.key_id,
        user_id=row.user_id,
        owner=row.owner,
        name=row.name,
        key_prefix=row.key_prefix,
        secret_digest=row.secret_digest,
        read_only=bool(row.read_only),
        scopes=normalize_mcp_key_scopes(row.scopes),
        created_at=row.created_at,
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
    )


class SqlAlchemyMcpKeyUnitOfWork:
    """
    保存单次个人 MCP 密钥读写操作的事务会话，显式提交后才落库。
    """

    def __init__(self, session: Session) -> None:
        """
        保存本作用域独占的同步会话，不额外开启第二个事务。

        :param session: 组合根提供的独占同步会话
        """
        self._session = session
        self._keys = McpApiKeyOper(session)

    def get_user(self, user_id: int, *, lock: bool = False) -> UserSnapshot | None:
        """
        重新读取用户快照；写操作前通过行更新统一取得 SQLite 写锁或 PostgreSQL 行锁。

        :param user_id: 本地用户主键
        :param lock: 是否为限额核验、签发和吊销持有排他锁
        :return: 已复制的当前用户快照；账号不存在时返回 None
        """
        if lock:
            self._session.execute(update(User).where(User.id == user_id).values(id=User.id))
        return SqlAlchemyUserRepository(self._session).get_by_id(user_id)

    def get_key(self, key_id: str) -> McpApiKeyRecord | None:
        """
        按随机标识读取密钥摘要记录，调用方不持有 ORM 对象。

        :param key_id: 规范随机密钥 UUID
        :return: 不可变密钥记录；不存在时返回 None
        """
        row = self._keys.get(key_id)
        return _to_record(row) if row is not None else None

    def list_keys(self, user_id: int, owner: str) -> list[McpApiKeyRecord]:
        """
        列出指定用户的全部个人 MCP 密钥记录。

        :param user_id: 本地用户主键
        :param owner: 已验证的不可变用户身份
        :return: 按创建时间倒序排列的不可变密钥记录列表
        """
        return [_to_record(row) for row in self._keys.list_by_owner(user_id, owner)]

    def stage_create(self, record: McpApiKeyRecord, *, now: float, limit: int) -> bool:
        """
        委托表级 Oper 清理过期记录并暂存新密钥，调用前须先锁定目标用户。

        :param record: 服务端生成的个人密钥摘要记录
        :param now: 当前 UTC Unix 秒
        :param limit: 每用户允许同时持有的有效密钥上限
        :return: 成功暂存返回 True，达到上限返回 False
        """
        return self._keys.create(record, now=now, limit=limit)

    def stage_delete(self, key_id: str, owner: str) -> bool:
        """
        仅暂存指定账号名下单条密钥的删除，不影响其它账号。

        :param key_id: 待吊销的密钥 UUID
        :param owner: 已验证的不可变用户身份
        :return: 确实删除一行时返回 True
        """
        return self._keys.delete(key_id, owner)

    def stage_touch_last_used(self, key_id: str, owner: str, used_at: float) -> None:
        """
        暂存指定密钥的最近使用时间更新。

        :param key_id: 通过认证的密钥 UUID
        :param owner: 密钥归属的不可变用户身份
        :param used_at: 本次认证时间的 UTC Unix 秒
        """
        self._keys.touch_last_used(key_id, owner, used_at)

    def commit(self) -> None:
        """
        提交本次短事务；失败时异常直接传播，避免返回未落库的密钥。
        """
        self._session.commit()


@contextmanager
def mcp_key_scope(session_factory: Callable[[], Session]) -> Iterator[McpKeyUnitOfWork]:
    """
    进入时创建私有同步会话，退出时回滚所有未提交修改并释放锁。

    :param session_factory: 启动组合根提供的同步 Session 工厂
    :yields: 生命周期仅限当前同步调用的个人 MCP 密钥事务端口
    """
    with session_factory() as session:
        try:
            yield SqlAlchemyMcpKeyUnitOfWork(session)
        finally:
            session.rollback()
