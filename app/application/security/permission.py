"""
统一的身份、角色与能力判定入口。

该模块只负责把可信入口已经解析出的身份事实投影为一次权限决定。它不从请求参数
推导角色，也不负责创建或持久化身份。渠道成员、网页登录用户和 open 公共主体都
通过同一套 ``PermissionCenter`` 判定，避免调用方各自组合网页权限和渠道能力。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.domain.authorization import (
    CHANNEL_LIBRARY_ROUTES,
    CHANNEL_OPERATION_GRANTS,
    CHANNEL_PUBLIC_OPERATIONS,
    WEB_LEGACY_OPERATION_IDS,
    authorize_web_operation,
    channel_operation_allowed,
    granted_channel_scopes,
    has_web_agent_permission,
)
from app.domain.operation import resolve_api_operation


class IdentityKind(StrEnum):
    """
    权限中心支持的可信身份来源。
    """

    # 已认证的网页登录账号
    WEB = "web"
    # 已审批的渠道成员或受约束的渠道任务
    CHANNEL = "channel"
    # 只能使用公共资料的临时主体
    OPEN_PUBLIC = "open_public"
    # 额外获准执行有限只读操作的临时规则主体
    CHANNEL_RULE = "channel_rule"
    # 由宿主明确建立的内部执行主体
    INTERNAL = "internal"


@dataclass(frozen=True, slots=True)
class PermissionIdentity:
    """
    一次权限判定所需的最小身份事实。

    ``PermissionIdentity`` 是不可变值对象，调用方必须在进入权限中心前完成实时
    状态读取。权限中心不会把网页账号权限和渠道成员能力做并集，关联账号的限制
    由 ``operation_limits`` 与 ``operation_media_limits`` 表达为交集。

    :param kind: 已验证的身份来源，决定可拥有的角色上限
    :param principal_id: 在本身份空间中稳定的主体标识
    :param active: 账号与入口是否仍有效
    :param system_admin: 激活的网页或内部主体拥有的系统管理权
    :param permissions: 当前账号的网页权限或渠道成员的有效能力映射
    :param channel_scopes: 本次渠道身份获授的能力
    :param operation_limits: 可执行操作上限，None 表示未额外收窄
    :param operation_media_limits: 可写入的操作和媒体类型组合，None 表示不额外限制类型
    :param authorization_id: 持久渠道成员或规则任务授权标识，临时主体为空
    :param channel_admin: 仅在所属渠道生效的管理角色
    :param rule_task_authorization_id: 规则对话中仅供本人任务管理使用的授权，不作为对话的业务主体
    """

    kind: IdentityKind
    principal_id: str
    active: bool = True
    system_admin: bool = False
    permissions: Mapping[str, Any] | None = None
    channel_scopes: frozenset[str] = frozenset()
    operation_limits: frozenset[str] | None = None
    operation_media_limits: frozenset[tuple[str, str]] | None = None
    authorization_id: str | None = None
    channel_admin: bool = False
    rule_task_authorization_id: str | None = None

    def __post_init__(self) -> None:
        """
        身份来源限制角色上限，旧快照的管理员位不能跨身份空间生效。
        """
        if self.system_admin and (
            not self.active or self.kind not in (IdentityKind.WEB, IdentityKind.INTERNAL)
            or self.channel_admin or self.authorization_id
        ):
            object.__setattr__(self, "system_admin", False)

    @property
    def is_channel(self) -> bool:
        """
        返回是否为渠道成员身份。
        """
        return self.kind in {IdentityKind.CHANNEL, IdentityKind.CHANNEL_RULE}

    @property
    def is_temporary(self) -> bool:
        """
        临时准入只允许当前对话的只读能力，不对应持久化成员或任务账号。
        """
        return self.kind in {IdentityKind.OPEN_PUBLIC, IdentityKind.CHANNEL_RULE}


@dataclass(frozen=True, slots=True)
class PermissionRequest:
    """
    一次固定业务操作的权限请求。

    :param operation_id: 宿主注册的稳定操作标识
    :param media_type: 订阅请求声明或最终识别的媒体类型
    :param final_media_type: 是否已到写入或委托边界，此时类型缺失不能再推迟校验
    """

    operation_id: str
    media_type: str | None = None
    final_media_type: bool = False


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    """
    权限中心返回的操作决定。

    :param allowed: 是否放行本次请求
    :param reason: 拒绝原因，成功时为空
    :param identity_kind: 所依据的主体来源
    :param operation_id: 被核对的业务操作标识
    """

    allowed: bool
    reason: str = ""
    identity_kind: IdentityKind | None = None
    operation_id: str = ""


class PermissionCenter:
    """
    所有宿主业务 operation 的统一权限判定中心。
    """

    @staticmethod
    def evaluate(
        identity: PermissionIdentity,
        request: PermissionRequest,
    ) -> PermissionDecision:
        """
        按身份类型、实时状态和 operation 注册表计算权限决定。

        open 公共主体只允许注册表明确标记为公共的操作。渠道主体继续经过渠道
        operation 白名单和关联网页账号的交集限制。网页主体沿用网页功能权限。
        """
        if not identity.active:
            return PermissionDecision(
                False,
                "身份已停用",
                identity.kind,
                request.operation_id,
            )

        if identity.is_temporary:
            allowed = request.operation_id in CHANNEL_PUBLIC_OPERATIONS
            if identity.kind is IdentityKind.CHANNEL_RULE and request.operation_id in CHANNEL_LIBRARY_ROUTES:
                allowed = (
                    "library" in identity.channel_scopes and identity.operation_limits is not None
                    and request.operation_id in identity.operation_limits
                )
            return PermissionDecision(
                allowed,
                "" if allowed else (
                    "当前规则未授予此只读操作" if identity.kind is IdentityKind.CHANNEL_RULE
                    else "公共主体只能访问已审计的公共只读操作"
                ),
                identity.kind,
                request.operation_id,
            )

        # 即使是系统管理员，未知 operation 也必须拒绝。这样可以避免内部调用方
        # 拼写错误或未注册操作绕过统一 operation 注册表。
        if (
            resolve_api_operation(request.operation_id) is None
            and request.operation_id not in WEB_LEGACY_OPERATION_IDS
        ):
            return PermissionDecision(
                False,
                "未知 operation",
                identity.kind,
                request.operation_id,
            )

        if identity.system_admin:
            return PermissionDecision(True, "", identity.kind, request.operation_id)

        if identity.is_channel:
            allowed = channel_operation_allowed(
                identity.permissions,
                request.operation_id,
                identity.operation_limits,
                media_type=request.media_type,
                operation_media_limits=identity.operation_media_limits,
                final_media_type=request.final_media_type,
            )
            return PermissionDecision(
                allowed,
                "" if allowed else "渠道主体没有此 operation 的授权",
                identity.kind,
                request.operation_id,
            )

        allowed, reason = authorize_web_operation(
            False,
            identity.permissions,
            request.operation_id,
            media_type=request.media_type,
            final_media_type=request.final_media_type,
        )
        return PermissionDecision(
            allowed,
            reason,
            identity.kind,
            request.operation_id,
        )

    @classmethod
    def allows(cls, identity: PermissionIdentity, operation_id: str, *, media_type: str | None = None) -> bool:
        """
        返回固定 operation 是否放行。
        """
        return cls.evaluate(identity, PermissionRequest(operation_id, media_type)).allowed

    @classmethod
    def require(cls, identity: PermissionIdentity, operation_id: str, *, media_type: str | None = None) -> None:
        """
        拒绝时抛出统一的权限异常。
        """
        decision = cls.evaluate(identity, PermissionRequest(operation_id, media_type))
        if not decision.allowed:
            raise PermissionError(decision.reason or "用户权限不足")

    @staticmethod
    def agent_chat_allowed(identity: PermissionIdentity) -> bool:
        """
        判断可信身份是否可进入 Agent 对话入口。
        """
        if not identity.active:
            return False
        if identity.system_admin:
            return True
        if identity.is_channel:
            return "agent_chat" in identity.channel_scopes
        return identity.kind is IdentityKind.WEB and has_web_agent_permission(identity.permissions)


def permission_identity_from_user(user: Any, *, kind: IdentityKind | None = None) -> PermissionIdentity:
    """
    从应用层用户快照建立不可变身份值对象。

    渠道主体通过 ``authorization_id`` 自动识别。open 公共主体由调用方显式传入
    ``kind=OPEN_PUBLIC``，避免把普通用户的缺失字段误判为公共身份。
    """
    authorization_id = getattr(user, "authorization_id", None)
    account_type = getattr(user, "account_type", None)
    channel_admin = getattr(user, "channel_admin", False) is True
    if getattr(user, "public_read_only", False) is True or account_type == "public":
        kind = IdentityKind.OPEN_PUBLIC
    elif authorization_id or channel_admin or account_type == "channel":
        kind = IdentityKind.CHANNEL
    resolved_kind = kind or IdentityKind.WEB
    raw_scopes = getattr(user, "permissions", None)
    return PermissionIdentity(
        kind=resolved_kind,
        principal_id=str(getattr(user, "id", "")),
        active=bool(getattr(user, "is_active", True)),
        system_admin=bool(getattr(user, "is_superuser", False)),
        permissions=raw_scopes if isinstance(raw_scopes, Mapping) else None,
        channel_scopes=frozenset(granted_channel_scopes(raw_scopes)) if resolved_kind is IdentityKind.CHANNEL else frozenset(),
        operation_limits=getattr(user, "channel_operation_limits", None),
        operation_media_limits=getattr(user, "channel_operation_media_limits", None),
        authorization_id=authorization_id,
        channel_admin=channel_admin,
    )


def is_system_admin_principal(principal: Any) -> bool:
    """
    只允许激活的系统管理员账号使用全局资源，隔离旧渠道管理员兼容标志。
    """
    return permission_identity_from_user(principal).system_admin


__all__ = [
    "is_system_admin_principal",
    "IdentityKind",
    "PermissionCenter",
    "PermissionDecision",
    "PermissionIdentity",
    "PermissionRequest",
    "permission_identity_from_user",
]
