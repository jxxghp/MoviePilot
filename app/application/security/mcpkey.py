"""
用户个人 MCP API 密钥的签发、列举、吊销与实时身份认证用例。

个人密钥仅用于 MCP 入口，采用 ``mpm_<uuid>.<256bit>`` 格式并在数据库仅保存
SHA-256 摘要；每次认证均实时核验密钥有效性、不可变账号身份、账号启用状态及最新权限。
"""

import hashlib
import hmac
import re
import secrets
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Protocol, TypeAlias
from uuid import UUID, uuid4

from app.application.security.user import UserSnapshot
from app.schemas.mcpkey import McpApiKeyCreated, McpApiKeyInfo

# 个人 MCP API 密钥固定前缀，与主 JWT、全局 API_TOKEN 及小组件凭据严格区分。
MCP_API_KEY_PREFIX = "mpm_"
# 每个用户允许同时持有的未过期个人 MCP 密钥上限。
MCP_API_KEY_LIMIT = 20
# 允许设置的最长有效天数（约十年）。
MCP_API_KEY_MAX_LIFETIME_DAYS = 3650
# 更新最近使用时间的最小节流间隔（秒），避免高频只读 MCP 调用产生写锁竞争。
MCP_API_KEY_LAST_USED_TOUCH_INTERVAL = 60.0

_OWNER = re.compile(r"[0-9a-f]{32}\Z")
_TOKEN = re.compile(r"mpm_([0-9a-f-]{36})\.([A-Za-z0-9_-]{43})\Z")


def is_personal_mcp_key(credential: str | None) -> bool:
    """
    判断给定凭据是否声明使用个人 MCP API 密钥前缀。

    :param credential: 请求头或查询参数中的原始凭据文本
    :return: 以 ``mpm_`` 开头时返回 True
    """
    return bool(credential and credential.startswith(MCP_API_KEY_PREFIX))


@dataclass(frozen=True, slots=True)
class McpApiKeyRecord:
    """
    脱离数据库会话的个人 MCP API 密钥只读记录。

    :param key_id: 随机生成的规范密钥 UUID
    :param user_id: 所属本地用户的数据库主键
    :param owner: 不可变用户身份，用于阻止删号重建后复用旧密钥
    :param name: 用户设置的备注名称
    :param key_prefix: 仅用于界面展示的脱敏前缀
    :param secret_digest: 完整个人密钥的 SHA-256 十六进制摘要，不进入 repr
    :param created_at: 创建时间的 UTC Unix 秒
    :param expires_at: 可选到期时间的 UTC Unix 秒；为空表示不过期
    :param last_used_at: 最近使用时间的 UTC Unix 秒；尚未使用时为空
    """

    key_id: str
    user_id: int
    owner: str
    name: str
    key_prefix: str
    secret_digest: str = field(repr=False)
    created_at: float
    expires_at: float | None = None
    last_used_at: float | None = None


@dataclass(frozen=True, slots=True)
class McpKeyGrant:
    """
    单次 MCP 请求通过个人密钥认证后获得的实时授权快照。

    :param record: 通过摘要与有效期校验的密钥元数据记录
    :param user: 本次从数据库重新读取的最新激活用户与权限快照
    """

    record: McpApiKeyRecord
    user: UserSnapshot


class McpKeyUnitOfWork(Protocol):
    """
    短事务的用户与个人 MCP 密钥读写端口；退出未提交作用域必须回滚。
    """

    def get_user(self, user_id: int, *, lock: bool = False) -> UserSnapshot | None:
        """
        读取最新用户快照；写操作传入 ``lock=True`` 以串行化限额检查与吊销。

        :param user_id: 本地用户主键
        :param lock: 是否持有跨数据库的排他事务锁直到作用域退出
        :return: 会话外用户快照；账号不存在时返回 None
        """
        ...

    def get_key(self, key_id: str) -> McpApiKeyRecord | None:
        """
        按随机密钥标识读取记录，不返回明文。

        :param key_id: 规范密钥 UUID
        :return: 匹配的密钥记录；不存在时返回 None
        """
        ...

    def list_keys(self, user_id: int, owner: str) -> list[McpApiKeyRecord]:
        """
        列出指定用户且匹配不可变身份的全部个人 MCP 密钥记录。

        :param user_id: 本地用户主键
        :param owner: 已验证的不可变用户身份
        :return: 按创建时间倒序排列的密钥记录列表
        """
        ...

    def stage_create(self, record: McpApiKeyRecord, *, now: float, limit: int) -> bool:
        """
        清理该用户已过期或旧身份残留记录，核验名额后暂存新密钥。

        :param record: 服务端生成的个人密钥摘要记录
        :param now: 当前 UTC Unix 秒，用于清理过期记录
        :param limit: 每用户允许的未过期密钥上限
        :return: 成功暂存返回 True；超过上限返回 False 且不提交事务
        """
        ...

    def stage_delete(self, key_id: str, owner: str) -> bool:
        """
        仅按密钥标识和不可变身份暂存单项删除，禁止跨账号探测或删除。

        :param key_id: 待吊销的规范密钥 UUID
        :param owner: 目标账号的不可变用户身份
        :return: 恰好删除一行时返回 True
        """
        ...

    def stage_touch_last_used(self, key_id: str, owner: str, used_at: float) -> None:
        """
        暂存最近使用时间更新，不改变密钥摘要、归属或过期时间。

        :param key_id: 通过认证的密钥 UUID
        :param owner: 密钥归属的不可变用户身份
        :param used_at: 本次认证时间的 UTC Unix 秒
        """
        ...

    def commit(self) -> None:
        """
        提交本次短事务；失败时异常向上传播，绝不提前返回未落库凭据。
        """
        ...


McpKeyScopeFactory: TypeAlias = Callable[[], AbstractContextManager[McpKeyUnitOfWork]]


class McpKeyAccessError(ValueError):
    """
    供 HTTP 边界直接映射的固定业务错误，不携带密钥原文或底层异常。
    """

    def __init__(self, status: int, message: str) -> None:
        """
        保存公开 HTTP 状态码与中文错误说明。

        :param status: HTTP 边界使用的 400、401、403、404 或 409
        :param message: 不含敏感数据的固定中文原因
        """
        super().__init__(message)
        self.status = status


class McpKeyAuthService:
    """
    通过注入的独占短事务管理用户个人 MCP API 密钥，与全局 API_TOKEN 严格隔离。
    """

    def __init__(self, scope: McpKeyScopeFactory, *, clock: Callable[[], float] = time.time) -> None:
        """
        注入存储作用域与时钟，便于离线测试过期、吊销和并发限额。

        :param scope: 每次调用创建独立短会话的工厂
        :param clock: 可信 UTC Unix 秒时间源
        """
        self._scope = scope
        self._clock = clock

    @staticmethod
    def _require_active_user(user: UserSnapshot | None, owner: str) -> UserSnapshot:
        """
        核验账号存在、处于激活状态且不可变身份匹配。
        """
        if user is None or not user.is_active or not _OWNER.fullmatch(owner) or user.notification_identity != owner:
            raise McpKeyAccessError(401, "个人 MCP API 密钥已失效，请检查账号状态或重新生成")
        return user

    @staticmethod
    def _to_info(record: McpApiKeyRecord, *, now: float) -> McpApiKeyInfo:
        """
        把存储记录投影为不含摘要与明文的公开元数据模型。
        """
        return McpApiKeyInfo(
            key_id=UUID(record.key_id),
            name=record.name,
            key_prefix=record.key_prefix,
            created_at=record.created_at,
            expires_at=record.expires_at,
            last_used_at=record.last_used_at,
            is_expired=record.expires_at is not None and record.expires_at <= now,
        )

    def list_user_keys(self, user_id: int, owner: str) -> list[McpApiKeyInfo]:
        """
        列出当前激活用户的全部个人 MCP API 密钥元数据。

        :param user_id: 当前登录用户主键
        :param owner: 当前登录用户的不可变身份
        :return: 按创建时间倒序排列的脱敏密钥清单
        """
        now = self._clock()
        with self._scope() as transaction:
            user = self._require_active_user(transaction.get_user(user_id), owner)
            records = transaction.list_keys(user.id, owner)
        return [self._to_info(record, now=now) for record in records]

    def list_keys_for_admin(self, target_user_id: int) -> list[McpApiKeyInfo]:
        """
        供系统管理员查看指定用户的个人 MCP API 密钥清单。

        :param target_user_id: 目标用户主键
        :return: 目标用户的脱敏密钥清单
        :raises McpKeyAccessError: 目标用户不存在或缺少不可变身份时抛出 404
        """
        now = self._clock()
        with self._scope() as transaction:
            user = transaction.get_user(target_user_id)
            if user is None or not _OWNER.fullmatch(user.notification_identity):
                raise McpKeyAccessError(404, "目标用户不存在")
            records = transaction.list_keys(user.id, user.notification_identity)
        return [self._to_info(record, now=now) for record in records]

    def create_key(
        self,
        user_id: int,
        owner: str,
        *,
        name: str,
        expires_in_days: int | None = None,
    ) -> McpApiKeyCreated:
        """
        为当前激活用户签发一把新的个人 MCP API 密钥，仅在事务提交后返回一次明文。

        :param user_id: 当前登录用户主键
        :param owner: 当前登录用户的不可变身份
        :param name: 规范化后的密钥备注名称
        :param expires_in_days: 可选有效天数；为空表示不设到期时间
        :return: 包含一次性完整密钥及元数据的创建结果
        :raises McpKeyAccessError: 名称非法、账号失效或达到数量上限时抛出对应状态码
        """
        normalized_name = name.strip()
        if not normalized_name or len(normalized_name) > 64:
            raise McpKeyAccessError(400, "密钥名称长度须在 1 至 64 个字符之间")
        if expires_in_days is not None and not 1 <= expires_in_days <= MCP_API_KEY_MAX_LIFETIME_DAYS:
            raise McpKeyAccessError(400, f"有效天数须在 1 至 {MCP_API_KEY_MAX_LIFETIME_DAYS} 天之间")

        now = self._clock()
        expires_at = now + expires_in_days * 86400 if expires_in_days is not None else None
        key_id = uuid4()
        secret = f"{MCP_API_KEY_PREFIX}{key_id}.{secrets.token_urlsafe(32)}"
        key_prefix = f"{MCP_API_KEY_PREFIX}{str(key_id)[:8]}..."
        record = McpApiKeyRecord(
            key_id=str(key_id),
            user_id=user_id,
            owner=owner,
            name=normalized_name,
            key_prefix=key_prefix,
            secret_digest=hashlib.sha256(secret.encode()).hexdigest(),
            created_at=now,
            expires_at=expires_at,
            last_used_at=None,
        )
        with self._scope() as transaction:
            self._require_active_user(transaction.get_user(user_id, lock=True), owner)
            if not transaction.stage_create(record, now=now, limit=MCP_API_KEY_LIMIT):
                raise McpKeyAccessError(
                    409,
                    f"个人 MCP API 密钥数量已达上限（最多 {MCP_API_KEY_LIMIT} 把），请先吊销不再使用的密钥",
                )
            transaction.commit()

        return McpApiKeyCreated(
            key_id=key_id,
            name=record.name,
            key_prefix=record.key_prefix,
            created_at=record.created_at,
            expires_at=record.expires_at,
            last_used_at=None,
            is_expired=False,
            secret=secret,
        )

    def revoke_key(self, user_id: int, owner: str, key_id: UUID) -> None:
        """
        吊销当前激活用户本人持有的指定个人 MCP API 密钥。

        :param user_id: 当前登录用户主键
        :param owner: 当前登录用户的不可变身份
        :param key_id: 待吊销的密钥 UUID
        :raises McpKeyAccessError: 账号失效返回 401，密钥不存在或不属于本人返回 404
        """
        with self._scope() as transaction:
            self._require_active_user(transaction.get_user(user_id, lock=True), owner)
            if not transaction.stage_delete(str(key_id), owner):
                raise McpKeyAccessError(404, "个人 MCP API 密钥不存在")
            transaction.commit()

    def revoke_key_for_admin(self, target_user_id: int, key_id: UUID) -> None:
        """
        供系统管理员吊销指定用户的个人 MCP API 密钥。

        :param target_user_id: 目标用户主键
        :param key_id: 待吊销的密钥 UUID
        :raises McpKeyAccessError: 目标用户或密钥不存在时返回 404
        """
        with self._scope() as transaction:
            user = transaction.get_user(target_user_id, lock=True)
            if user is None or not _OWNER.fullmatch(user.notification_identity):
                raise McpKeyAccessError(404, "目标用户不存在")
            if not transaction.stage_delete(str(key_id), user.notification_identity):
                raise McpKeyAccessError(404, "个人 MCP API 密钥不存在")
            transaction.commit()

    def authenticate(self, token: str) -> McpKeyGrant:
        """
        校验个人 MCP API 密钥并实时读取对应用户的激活状态与权限。

        :param token: 从 HTTP 请求头取得的完整个人密钥文本
        :return: 不携带密钥明文的实时授权快照
        :raises McpKeyAccessError: 格式非法、摘要不匹配、已过期或账号停用/身份变化时抛出 401
        """
        match = _TOKEN.fullmatch(token)
        if match is None:
            raise McpKeyAccessError(401, "个人 MCP API 密钥格式无效")
        try:
            key_id = str(UUID(match[1]))
        except ValueError as error:
            raise McpKeyAccessError(401, "个人 MCP API 密钥格式无效") from error

        now = self._clock()
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._scope() as transaction:
            record = transaction.get_key(key_id)
            if record is None or not hmac.compare_digest(digest, record.secret_digest):
                raise McpKeyAccessError(401, "个人 MCP API 密钥无效或已吊销")
            if record.expires_at is not None and record.expires_at <= now:
                raise McpKeyAccessError(401, "个人 MCP API 密钥已过期")
            user = self._require_active_user(transaction.get_user(record.user_id), record.owner)
            if (
                record.last_used_at is None
                or now - record.last_used_at >= MCP_API_KEY_LAST_USED_TOUCH_INTERVAL
            ):
                transaction.stage_touch_last_used(record.key_id, record.owner, now)
                transaction.commit()
                record = McpApiKeyRecord(
                    key_id=record.key_id,
                    user_id=record.user_id,
                    owner=record.owner,
                    name=record.name,
                    key_prefix=record.key_prefix,
                    secret_digest=record.secret_digest,
                    created_at=record.created_at,
                    expires_at=record.expires_at,
                    last_used_at=now,
                )
            return McpKeyGrant(record=record, user=user)
