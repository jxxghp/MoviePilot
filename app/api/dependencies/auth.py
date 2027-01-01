"""
用户身份、授权与认证服务依赖。
"""

from collections.abc import Callable
from typing import Any, cast

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.adapters.web.security.access import verify_media_stream_token, verify_resource_token, verify_token
from app.api.context import get_async_session, get_host_runtime, get_sync_session
from app.application.security.auth import (
    AuthConfigRepository,
    AuthPasskeyRepository,
    AuthService,
    AuthUserRepository,
)
from app.application.security.passkey import PasskeyRepository, PasskeyService
from app.application.security.user import (
    UserRepository,
    UserService,
)
from app.application.security.userconfig import get_configured_user_configuration
from app.domain.authorization import CHANNEL_OPERATION_SCOPES, authorize_web_operation, has_web_permission
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.startup.composition.context import HostRuntime


def get_user_service(
    db: AsyncSession = Depends(get_async_session),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> UserService:
    """
    组装用户管理应用服务。
    """
    return UserService(
        repository=cast(
            UserRepository, runtime.authentication.user_repository(db)
        ),
        unit_of_work=runtime.persistence.async_transaction(db),
        configuration=get_configured_user_configuration(),
    )


def get_auth_service(
    runtime: HostRuntime = Depends(get_host_runtime),
) -> AuthService:
    """
    组装同步认证应用服务。
    """
    return AuthService(
        users=cast(AuthUserRepository, runtime.authentication.standalone_user()),
        config=cast(AuthConfigRepository, runtime.authentication.system_config()),
        passkeys=cast(AuthPasskeyRepository, runtime.authentication.passkey()),
    )


def get_passkey_service(
    runtime: HostRuntime = Depends(get_host_runtime),
) -> PasskeyService:
    """
    组装 PassKey 应用服务。
    """
    return PasskeyService(repository=cast(
        PasskeyRepository, runtime.authentication.passkey()
    ))


def get_current_user(
    db: Session = Depends(get_sync_session),
    token_data: _SchemaTokenPayload = Depends(verify_token),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> Any:
    """
    读取令牌对应用户；主体 ID 缺失或账号不存在时按认证失败处理。
    """
    user_repository = cast(
        AuthUserRepository, runtime.authentication.user_repository(db)
    )
    user = user_repository.get_by_id(token_data.sub) if token_data.sub is not None else None
    if not user:
        raise HTTPException(
            status_code=401,
            detail="用户不存在",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_current_user_async(
    db: AsyncSession = Depends(get_async_session),
    token_data: _SchemaTokenPayload = Depends(verify_token),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> Any:
    """
    异步读取令牌对应用户；主体 ID 缺失或账号不存在时按认证失败处理。
    """
    user_repository = cast(
        UserRepository, runtime.authentication.user_repository(db)
    )
    user = await user_repository.async_get_by_id(token_data.sub) if token_data.sub is not None else None
    if not user:
        raise HTTPException(
            status_code=401,
            detail="用户不存在",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def get_current_active_user(
    current_user: Any = Depends(get_current_user),
) -> Any:
    """
    校验并返回当前激活用户。
    """
    if not current_user.is_active:
        raise HTTPException(
            status_code=401,
            detail="用户未激活",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return current_user


async def get_current_active_user_async(
    current_user: Any = Depends(get_current_user_async),
) -> Any:
    """
    异步校验并返回当前激活用户。
    """
    if not current_user.is_active:
        raise HTTPException(
            status_code=401,
            detail="用户未激活",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return current_user


def is_web_operation_allowed(current_user: Any, operation_id: str) -> bool:
    """
    按实时网页权限判断操作，渠道成员沿用独立的能力范围。

    :param current_user: 经过激活校验的用户或经渠道授权复核的主体
    :param operation_id: 由服务端指定的业务操作
    :return: 当前主体是否具备操作权限
    """
    if current_user.is_superuser:
        return True
    permissions = getattr(current_user, "permissions", None)
    if getattr(current_user, "authorization_id", None):
        scope = CHANNEL_OPERATION_SCOPES.get(operation_id)
        return scope is not None and permissions is not None and permissions.get(scope) is True
    return authorize_web_operation(False, permissions, operation_id)[0]


def ensure_web_operation(current_user: Any, operation_id: str) -> Any:
    """
    校验本次请求的操作权限，返回原主体供后续归属检查使用。

    :param current_user: 当前激活用户或已复核的渠道主体
    :param operation_id: 服务端指定的业务操作
    :return: 通过授权的主体
    :raises HTTPException: 当前用户缺少该操作权限时返回 403
    """
    if not is_web_operation_allowed(current_user, operation_id):
        raise HTTPException(status_code=403, detail="用户权限不足")
    return current_user


def require_web_operation(operation_id: str) -> Callable[..., Any]:
    """
    为同步路由绑定固定的操作权限，调用方不能通过请求参数改写操作名。
    """
    def check(current_user: Any = Depends(get_current_active_user)) -> Any:
        """
        使用本次请求读取的激活用户校验权限。
        """
        return ensure_web_operation(current_user, operation_id)

    return check


def require_web_operation_async(operation_id: str) -> Callable[..., Any]:
    """
    为异步路由绑定操作权限，复用请求的异步账号查询。
    """
    async def check(current_user: Any = Depends(get_current_active_user_async)) -> Any:
        """
        使用异步读取的激活用户校验权限。
        """
        return ensure_web_operation(current_user, operation_id)

    return check


def require_operation_token(*operation_ids: str, resource: bool = False, stream: bool = False) -> Callable[..., _SchemaTokenPayload]:
    """
    校验操作权限并保留令牌中的身份归属，媒体流沿用专用的双凭据校验。

    :param operation_ids: 当前固定路由允许的受控操作；同一路由承载多个操作时任一满足即可
    :param resource: 是否使用资源令牌而非普通访问令牌
    :param stream: 是否按媒体流规则验证 Bearer 或资源 Cookie
    :return: 使用独立短会话读取实时权限的依赖，避免搜索流长期占用数据库连接
    """
    if not operation_ids:
        raise ValueError("至少需要一个受控操作")
    verify = verify_media_stream_token if stream else verify_resource_token if resource else verify_token

    def check(
        token: _SchemaTokenPayload = Depends(verify),
        auth: AuthService = Depends(get_auth_service),
    ) -> _SchemaTokenPayload:
        """
        按账号的最新权限复核当前请求。
        """
        user = auth.get_user_by_id(token.sub) if token.sub is not None else None
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="用户不存在或已禁用", headers={"WWW-Authenticate": "Bearer"})
        if not any(is_web_operation_allowed(user, operation_id) for operation_id in operation_ids):
            raise HTTPException(status_code=403, detail="用户权限不足")
        return token

    return check


def require_web_permission(category: str, feature: str | None = None) -> Callable[..., Any]:
    """
    为没有受控操作登记的读取接口补充分类/功能权限校验。

    渠道主体已在令牌签发时按渠道能力复核；
    网页用户按实时权限复核，避免前端隐藏入口后接口仍可直连。

    :param category: 顶层权限分类名
    :param feature: 可选功能级权限键
    :return: 校验分类/功能权限并返回当前激活用户的异步依赖
    """
    async def check(current_user: Any = Depends(get_current_active_user_async)) -> Any:
        """
        按实时权限复核当前网页登录用户。
        """
        if getattr(current_user, "authorization_id", None):
            return current_user
        if not has_web_permission(
            bool(getattr(current_user, "is_superuser", False)),
            getattr(current_user, "permissions", None),
            category,
            feature,
        ):
            raise HTTPException(status_code=403, detail="用户权限不足")
        return current_user

    return check


async def _read_request_media_type(request: Request) -> str | None:
    """
    读取请求体中的媒体类型，供订阅写入操作细分功能权限。

    :param request: 当前请求
    :return: 请求体中的媒体类型；请求体无法解析时返回 None
    """
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError):
        return None
    value = payload.get("type") if isinstance(payload, dict) else None
    return value if isinstance(value, str) else None


def require_subscribe_operation(operation_id: str) -> Callable[..., Any]:
    """
    校验订阅写入操作，并按请求体的媒体类型复核电影/电视/音乐功能开关。

    :param operation_id: 订阅新增或更新操作标识
    :return: 返回当前激活用户的异步依赖
    """
    async def check(
        request: Request,
        current_user: Any = Depends(get_current_active_user_async),
    ) -> Any:
        """
        渠道主体沿用固定能力范围，网页用户按媒体类型复核功能权限。
        """
        if getattr(current_user, "authorization_id", None):
            return ensure_web_operation(current_user, operation_id)
        allowed, reason = authorize_web_operation(
            bool(getattr(current_user, "is_superuser", False)),
            getattr(current_user, "permissions", None),
            operation_id,
            media_type=await _read_request_media_type(request),
        )
        if not allowed:
            raise HTTPException(status_code=403, detail=reason)
        return current_user

    return check


def _ensure_manage_user(current_user: Any) -> Any:
    """
    校验用户具备全局管理权限。
    """
    if not current_user.is_superuser and not has_web_permission(False, current_user.permissions, "manage"):
        raise HTTPException(status_code=403, detail="用户权限不足")
    return current_user


def get_current_download_viewer(current_user: Any = Depends(get_current_active_user)) -> Any:
    """
    允许管理员、下载管理用户查看全局下载；渠道成员及具备搜索/订阅权限的普通网页用户仅可查看本人下载。

    :param current_user: 当前已认证激活用户
    :return: 通过校验的当前用户
    """
    if getattr(current_user, "authorization_id", None) and current_user.permissions.get("download") is True:
        return current_user
    permissions = getattr(current_user, "permissions", None)
    if current_user.is_superuser or has_web_permission(False, permissions, "manage", "manage.downloading"):
        return current_user
    if has_web_permission(False, permissions, "search", "search.resource") or has_web_permission(
        False, permissions, "subscribe"
    ):
        return current_user
    raise HTTPException(status_code=403, detail="用户权限不足")


def get_current_active_manage_user(
    current_user: Any = Depends(get_current_active_user),
) -> Any:
    """
    返回当前拥有管理权限的激活用户。
    """
    return _ensure_manage_user(current_user)


async def get_current_active_manage_user_async(
    current_user: Any = Depends(get_current_active_user_async),
) -> Any:
    """
    异步返回当前拥有管理权限的激活用户。
    """
    return _ensure_manage_user(current_user)


def get_current_active_superuser(
    current_user: Any = Depends(get_current_active_user),
) -> Any:
    """
    校验并返回当前激活超级管理员。
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="用户权限不足")
    return current_user


async def get_current_active_superuser_async(
    current_user: Any = Depends(get_current_active_user_async),
) -> Any:
    """
    异步校验并返回当前激活超级管理员。
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="用户权限不足")
    return current_user
