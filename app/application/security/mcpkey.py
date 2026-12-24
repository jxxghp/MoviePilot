"""
用户个人 MCP API 密钥的签发、列举、吊销、最小权限交集计算、限流与实时身份认证用例。

个人密钥仅用于 MCP 入口，采用 ``mpm_<uuid>.<256bit>`` 格式并在数据库仅保存
SHA-256 摘要；每次认证均实时核验密钥有效性、不可变账号身份、账号启用状态及最新权限，
并与单把密钥声明的只读开关及权限分类子集取交集（只收敛、不提权）。
"""

import hashlib
import hmac
import math
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeAlias, cast
from uuid import UUID, uuid4

from app.application.security.user import UserSnapshot
from app.domain.authorization import WEB_PERMISSION_CATEGORIES, normalize_web_permissions
from app.schemas.mcpkey import McpApiKeyCreated, McpApiKeyInfo, McpKeyScope

# 个人 MCP API 密钥固定前缀，与主 JWT、全局 API_TOKEN 及小组件凭据严格区分。
MCP_API_KEY_PREFIX = "mpm_"
# 每个用户允许同时持有的未过期个人 MCP 密钥上限。
MCP_API_KEY_LIMIT = 20
# 允许设置的最长有效天数（约十年）。
MCP_API_KEY_MAX_LIFETIME_DAYS = 3650
# 更新最近使用时间的最小节流间隔（秒），避免高频只读 MCP 调用产生写锁竞争。
MCP_API_KEY_LAST_USED_TOUCH_INTERVAL = 60.0
# 单把个人 MCP 密钥每分钟允许的默认最大请求数，防止异常循环或泄漏密钥刷爆后端。
MCP_API_KEY_RATE_LIMIT_REQUESTS = 120
# 个人 MCP 密钥限流滑动窗口长度（秒）。
MCP_API_KEY_RATE_LIMIT_WINDOW_SECONDS = 60.0
# 内存限流器跟踪的最大不同密钥数，防止内存无限增长。
MCP_API_KEY_RATE_LIMIT_MAX_KEYS = 4096

_OWNER = re.compile(r"[0-9a-f]{32}\Z")
_TOKEN = re.compile(r"mpm_([0-9a-f-]{36})\.([A-Za-z0-9_-]{43})\Z")


def is_personal_mcp_key(credential: str | None) -> bool:
    """
    判断给定凭据是否声明使用个人 MCP API 密钥前缀。

    :param credential: 请求头或查询参数中的原始凭据文本
    :return: 以 ``mpm_`` 开头时返回 True
    """
    return bool(credential and credential.startswith(MCP_API_KEY_PREFIX))


def normalize_mcp_key_scopes(raw_scopes: Sequence[str] | str | None) -> tuple[McpKeyScope, ...] | None:
    """
    规范化个人 MCP 密钥的权限分类子集，忽略未知项并按固定顺序去重。

    :param raw_scopes: 字符串（逗号分隔）或分类名称序列；为空时返回 None
    :return: 规范化后的分类元组；未限定时返回 None
    """
    if raw_scopes is None:
        return None
    items = [part.strip() for part in raw_scopes.split(",")] if isinstance(raw_scopes, str) else list(raw_scopes)
    selected = {item for item in items if item in WEB_PERMISSION_CATEGORIES}
    if not selected:
        return None
    return tuple(cast(McpKeyScope, category) for category in WEB_PERMISSION_CATEGORIES if category in selected)


def serialize_mcp_key_scopes(scopes: Sequence[str] | None) -> str | None:
    """
    将规范化的权限分类子集序列化为数据库存储文本。

    :param scopes: 规范化后的权限分类序列
    :return: 逗号分隔字符串；未限定时返回 None
    """
    normalized = normalize_mcp_key_scopes(scopes)
    return ",".join(normalized) if normalized else None


def effective_mcp_permissions(
    user_is_superuser: bool,
    user_permissions: Mapping[str, Any] | None,
    *,
    read_only: bool = False,
    scopes: Sequence[str] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """
    计算个人 MCP 密钥在当前时刻的有效超级管理员身份与有效网页权限（取交集，只收敛不提权）。

    当密钥开启 ``read_only`` 或显式限定 ``scopes`` 时，即使归属超级管理员也会收敛为
    受限网页权限视图，从而禁止原生管理员工具与超管专属操作；未设任何收敛约束时保留账号实时身份。

    :param user_is_superuser: 数据库实时超级管理员标记
    :param user_permissions: 数据库实时网页权限字典
    :param read_only: 该密钥是否开启只读模式
    :param scopes: 该密钥声明的权限分类子集；为空表示不按分类裁剪
    :return: ``(有效超级管理员标记, 有效归一化网页权限字典)`` 二元组
    """
    normalized_user = normalize_web_permissions(user_permissions)
    normalized_scopes = normalize_mcp_key_scopes(scopes)
    if not read_only and normalized_scopes is None:
        return bool(user_is_superuser), normalized_user

    scoped_permissions: dict[str, Any] = {}
    for category in WEB_PERMISSION_CATEGORIES:
        user_has_category = True if user_is_superuser else bool(normalized_user.get(category))
        key_allows_category = True if normalized_scopes is None else (category in normalized_scopes)
        scoped_permissions[category] = user_has_category and key_allows_category
    scoped_permissions["features"] = {} if user_is_superuser else dict(normalized_user["features"])
    return False, scoped_permissions


class McpKeyRateLimiter:
    """
    按个人 MCP 密钥标识隔离的有界滑动窗口限流器（仅存进程内存）。
    """

    def __init__(
        self,
        *,
        max_requests: int = MCP_API_KEY_RATE_LIMIT_REQUESTS,
        window_seconds: float = MCP_API_KEY_RATE_LIMIT_WINDOW_SECONDS,
        max_keys: int = MCP_API_KEY_RATE_LIMIT_MAX_KEYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        初始化个人 MCP 密钥限流参数。

        :param max_requests: 单个窗口内允许的最大请求次数
        :param window_seconds: 滑动窗口时长（秒）
        :param max_keys: 内存中最多追踪的不同密钥数，超出时淘汰最旧空窗或最早访问的密钥
        :param clock: 单调时钟来源，便于离线单测精确推进时间
        """
        self._max_requests = max(1, int(max_requests))
        self._window_seconds = max(1.0, float(window_seconds))
        self._max_keys = max(16, int(max_keys))
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check(self, key_id: str) -> int | None:
        """
        校验指定个人密钥本次请求是否超限；未超限时记录本次时间戳。

        :param key_id: 个人 MCP 密钥 UUID
        :return: 放行返回 None；超限时返回建议重试等待秒数（至少 1 秒）
        """
        now = self._clock()
        cutoff = now - self._window_seconds
        with self._lock:
            bucket = self._buckets.get(key_id)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    oldest_key = next(iter(self._buckets))
                    del self._buckets[oldest_key]
                bucket = deque()
                self._buckets[key_id] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max_requests:
                retry_after = math.ceil(self._window_seconds - (now - bucket[0]))
                return max(1, retry_after)
            bucket.append(now)
            return None

    def reset(self) -> None:
        """
        清空全部内存限流计数，仅供隔离测试清理状态使用。
        """
        with self._lock:
            self._buckets.clear()


DEFAULT_MCP_KEY_RATE_LIMITER = McpKeyRateLimiter()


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
    :param read_only: 是否开启只读模式
    :param scopes: 可选权限分类子集元组；为空表示继承账号实时权限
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
    read_only: bool = False
    scopes: tuple[McpKeyScope, ...] | None = None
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
            read_only=record.read_only,
            scopes=list(record.scopes) if record.scopes else None,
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
        read_only: bool = False,
        scopes: Sequence[str] | None = None,
    ) -> McpApiKeyCreated:
        """
        为当前激活用户签发一把新的个人 MCP API 密钥，仅在事务提交后返回一次明文。

        :param user_id: 当前登录用户主键
        :param owner: 当前登录用户的不可变身份
        :param name: 规范化后的密钥备注名称
        :param expires_in_days: 可选有效天数；为空表示不设到期时间
        :param read_only: 是否限制为只读模式
        :param scopes: 可选权限分类子集；为空表示按账号实时权限生效
        :return: 包含一次性完整密钥及元数据的创建结果
        :raises McpKeyAccessError: 名称非法、账号失效或达到数量上限时抛出对应状态码
        """
        normalized_name = name.strip()
        if not normalized_name or len(normalized_name) > 64:
            raise McpKeyAccessError(400, "密钥名称长度须在 1 至 64 个字符之间")
        if expires_in_days is not None and not 1 <= expires_in_days <= MCP_API_KEY_MAX_LIFETIME_DAYS:
            raise McpKeyAccessError(400, f"有效天数须在 1 至 {MCP_API_KEY_MAX_LIFETIME_DAYS} 天之间")

        normalized_scopes = normalize_mcp_key_scopes(scopes)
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
            read_only=bool(read_only),
            scopes=normalized_scopes,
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
            read_only=record.read_only,
            scopes=list(record.scopes) if record.scopes else None,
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
                    read_only=record.read_only,
                    scopes=record.scopes,
                    expires_at=record.expires_at,
                    last_used_at=now,
                )
            return McpKeyGrant(record=record, user=user)
