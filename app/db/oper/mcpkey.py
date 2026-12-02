"""
用户个人 MCP API 密钥表的显式会话读写；事务提交、回滚与锁均由调用方控制。
"""

from typing import cast

from sqlalchemy import and_, delete, desc, func, or_, select, update
from sqlalchemy.orm import Session

from app.application.security.mcpkey import McpApiKeyRecord, serialize_mcp_key_scopes
from app.db.base import execute_dml
from app.db.models.mcpkey import McpApiKey


class McpApiKeyOper:
    """
    仅查询或暂存个人 MCP API 密钥表，不自行创建会话或持有跨请求状态。
    """

    def __init__(self, session: Session) -> None:
        """
        绑定调用方独占的短事务会话。

        :param session: 已由组合根或适配器构造的同步 Session
        """
        self._session = session

    def get(self, key_id: str) -> McpApiKey | None:
        """
        按外部随机密钥 UUID 读取记录，原始明文从未进入模型。

        :param key_id: 服务端生成的规范 UUID
        :return: 当前事务内的 ORM 记录；不存在时返回 None
        """
        return cast(
            McpApiKey | None,
            self._session.scalar(select(McpApiKey).where(McpApiKey.key_id == key_id)),
        )

    def list_by_owner(self, user_id: int, owner: str) -> list[McpApiKey]:
        """
        按用户主键和不可变身份列出个人 MCP 密钥，按创建时间倒序排列。

        :param user_id: 所属本地用户主键
        :param owner: 已验证的不可变用户身份
        :return: 当前用户持有的密钥记录列表
        """
        return list(
            self._session.scalars(
                select(McpApiKey)
                .where(McpApiKey.user_id == user_id, McpApiKey.owner == owner)
                .order_by(desc(McpApiKey.created_at), desc(McpApiKey.id))
            ).all()
        )

    def create(self, record: McpApiKeyRecord, *, now: float, limit: int) -> bool:
        """
        在持有用户写锁的事务内清理已过期或旧身份残留，核验限额后暂存新密钥。

        :param record: 待写入的个人密钥摘要记录
        :param now: 当前 UTC Unix 秒，用于清理已过期记录
        :param limit: 每用户允许同时持有的有效密钥上限
        :return: 成功暂存返回 True；超过数量上限返回 False，不提交事务
        """
        self._session.execute(
            delete(McpApiKey).where(
                McpApiKey.user_id == record.user_id,
                or_(
                    McpApiKey.owner != record.owner,
                    and_(McpApiKey.expires_at.is_not(None), McpApiKey.expires_at <= now),
                ),
            )
        )
        count = self._session.scalar(
            select(func.count())
            .select_from(McpApiKey)
            .where(McpApiKey.user_id == record.user_id)
        )
        if int(count or 0) >= limit:
            return False
        self._session.add(
            McpApiKey(
                key_id=record.key_id,
                user_id=record.user_id,
                owner=record.owner,
                name=record.name,
                key_prefix=record.key_prefix,
                secret_digest=record.secret_digest,
                read_only=record.read_only,
                scopes=serialize_mcp_key_scopes(record.scopes),
                created_at=record.created_at,
                expires_at=record.expires_at,
                last_used_at=record.last_used_at,
            )
        )
        self._session.flush()
        return True

    def delete(self, key_id: str, owner: str) -> bool:
        """
        按随机标识和不可变身份一起删除，避免跨账号操作或探测。

        :param key_id: 待吊销的外部 UUID
        :param owner: 已验证的本地账号不可变身份
        :return: 恰好删除一行时返回 True，不提交事务
        """
        return (
            execute_dml(
                self._session,
                delete(McpApiKey).where(
                    McpApiKey.key_id == key_id,
                    McpApiKey.owner == owner,
                ),
            )
            == 1
        )

    def touch_last_used(self, key_id: str, owner: str, used_at: float) -> None:
        """
        暂存指定密钥的最近使用时间更新，不提交事务。

        :param key_id: 通过认证的密钥 UUID
        :param owner: 所属账号的不可变身份
        :param used_at: 本次认证时间的 UTC Unix 秒
        """
        self._session.execute(
            update(McpApiKey)
            .where(McpApiKey.key_id == key_id, McpApiKey.owner == owner)
            .values(last_used_at=used_at)
        )
