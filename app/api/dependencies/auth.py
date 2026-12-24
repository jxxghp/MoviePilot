"""
用户身份、授权与认证服务依赖。
"""

from collections.abc import Callable
from typing import Any, cast

from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.adapters.web.security.access import verify_resource_token, verify_token
from app.api.context import get_async_session, get_host_runtime, get_sync_session
from app.application.security.auth import (
    AuthConfigRepository,
    AuthPasskeyRepository,
    AuthService,
    AuthUserRepository,
)
from app.application.security.authorization import get_channel_authorization
from app.application.security.passkey import PasskeyRepository, PasskeyService
from app.application.security.user import (
    UserRepository,
    UserService,
)
from app.application.security.userconfig import get_configured_user_configuration
from app.domain.authorization import (
    CHANNEL_OPERATION_SCOPES,
    authorize_web_operation,
    has_web_agent_permission,
    has_web_permission,
)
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
    if token_data.agent_authorization_id:
        return _channel_principal(token_data)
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
    if token_data.agent_authorization_id:
        from app.runtime.execution import run_in_threadpool

        return await run_in_threadpool(_channel_principal, token_data)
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


def _channel_principal(token_data: _SchemaTokenPayload) -> Any:
    """
    为当前请求读取实时渠道权限，不把底层内部账号当作普通网页登录账号。
    """
    service = get_channel_authorization()
    if service is None or not token_data.agent_authorization_id or not token_data.agent_operation:
        raise HTTPException(status_code=401, detail="渠道授权不可用")
    try:
        return service.authorize_operation(token_data.agent_authorization_id, token_data.agent_operation)
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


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


def agent_access_allowed(current_user: Any) -> bool:
    """
    判断当前主体是否允许使用 AI 助手。

    超级管理员始终可用；渠道成员按实时 agent_chat 能力放行；
    普通网页账号需具备独立的智能助手权限。

    :param current_user: 当前认证主体
    :return: 是否允许使用助手
    """
    if current_user.is_superuser:
        return True
    if getattr(current_user, "authorization_id", None):
        permissions = getattr(current_user, "permissions", None)
        return bool(permissions and permissions.get("agent_chat") is True)
    return has_web_agent_permission(getattr(current_user, "permissions", None))


def ensure_agent_access(current_user: Any) -> Any:
    """
    校验 AI 助手访问权限，返回原主体供后续归属检查使用。

    :param current_user: 当前认证主体
    :return: 具有助手权限的原主体
    :raises HTTPException: 未授予助手权限
    """
    if agent_access_allowed(current_user):
        return current_user
    if getattr(current_user, "authorization_id", None):
        raise HTTPException(status_code=403, detail="当前渠道成员未获授权使用 AI 助手")
    raise HTTPException(status_code=403, detail="当前账号未获授权使用 AI 助手")


def require_agent_access(current_user: Any = Depends(get_current_active_user)) -> Any:
    """
    为 AI 助手路由绑定同步访问校验。

    :param current_user: 已认证并启用的主体
    :return: 具有助手权限的原主体
    """
    return ensure_agent_access(current_user)


async def require_agent_access_async(current_user: Any = Depends(get_current_active_user_async)) -> Any:
    """
    为 AI 助手路由绑定异步访问校验。

    :param current_user: 已认证并启用的主体
    :return: 具有助手权限的原主体
    """
    return ensure_agent_access(current_user)


def require_agent_resource_access(
    token: _SchemaTokenPayload = Depends(verify_resource_token),
    auth: AuthService = Depends(get_auth_service),
) -> _SchemaTokenPayload:
    """
    校验 AI 助手资源令牌对应的主体仍可使用助手。

    :param token: 已通过资源令牌校验的载荷
    :param auth: 当前认证服务
    :return: 仍具备助手权限的原载荷
    :raises HTTPException: 账号或授权已失效
    """
    if token.agent_authorization_id:
        service = get_channel_authorization()
        if service is None:
            raise HTTPException(status_code=401, detail="渠道授权不可用")
        try:
            service.principal(token.agent_authorization_id, capability="agent_chat")
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        return token
    user = auth.get_user_by_id(token.sub) if token.sub is not None else None
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="用户不存在或已禁用", headers={"WWW-Authenticate": "Bearer"})
    ensure_agent_access(user)
    return token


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


def require_operation_token(operation_id: str, *, resource: bool = False) -> Callable[..., _SchemaTokenPayload]:
    """
    校验搜索权限并保留令牌中的搜索归属，流式请求只接受资源 Cookie。

    :param operation_id: 搜索或结果读取操作
    :param resource: 是否使用资源令牌而非普通访问令牌
    :return: 使用独立短会话读取实时权限的依赖，避免搜索流长期占用数据库连接
    """
    verify = verify_resource_token if resource else verify_token

    def check(
        token: _SchemaTokenPayload = Depends(verify),
        auth: AuthService = Depends(get_auth_service),
    ) -> _SchemaTokenPayload:
        """
        渠道令牌已按请求路径和操作复核，普通账号按最新权限复核。
        """
        if token.agent_authorization_id:
            if token.agent_operation != operation_id:
                raise HTTPException(status_code=403, detail="用户权限不足")
            return token
        user = auth.get_user_by_id(token.sub) if token.sub is not None else None
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="用户不存在或已禁用", headers={"WWW-Authenticate": "Bearer"})
        ensure_web_operation(user, operation_id)
        return token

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
