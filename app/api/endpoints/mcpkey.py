"""
用户个人 MCP API 密钥的自助与管理员吊销端点。

仅允许真实本地网页登录会话管理密钥；个人 MCP 密钥和渠道授权令牌均不可调用本组端点。
"""

from typing import Any, cast
from uuid import UUID

from fastapi import Depends, HTTPException, Response

from app.api.dependencies.auth import get_current_active_superuser, get_current_active_user
from app.api.dependencies.mcpkey import (
    MCP_KEY_CACHE_HEADERS,
    get_mcp_key_service,
    mcp_key_http_error,
)
from app.api.principal import ApiPrincipal
from app.api.response import (
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.application.security.mcpkey import McpKeyAccessError, McpKeyAuthService
from app.schemas.mcpkey import (
    McpApiKeyCreated as _SchemaMcpApiKeyCreated,
)
from app.schemas.mcpkey import (
    McpApiKeyCreateRequest as _SchemaMcpApiKeyCreateRequest,
)
from app.schemas.mcpkey import (
    McpApiKeyInfo as _SchemaMcpApiKeyInfo,
)
from app.schemas.response import Response as _SchemaResponse

router = ResponseAPIRouter()


def _require_local_web_user(current_user: Any = Depends(get_current_active_user)) -> ApiPrincipal:
    """
    仅允许本地登录激活账号管理个人 MCP 密钥，拒绝渠道授权内部令牌。

    :param current_user: 主认证依赖解析的当前激活用户
    :return: 通过校验的本地用户主体
    :raises HTTPException: 非本地网页登录账号时返回 403
    """
    if getattr(current_user, "authorization_id", None) or getattr(current_user, "account_type", "local") != "local":
        raise HTTPException(status_code=403, detail="请登录 MoviePilot 网页账号管理个人 MCP API 密钥")
    return cast(ApiPrincipal, current_user)


def _require_local_web_superuser(current_user: Any = Depends(get_current_active_superuser)) -> ApiPrincipal:
    """
    仅允许本地登录超级管理员查看或吊销他人个人 MCP 密钥。

    :param current_user: 主认证依赖解析的当前超级管理员
    :return: 通过校验的超级管理员主体
    :raises HTTPException: 非本地网页登录管理员时返回 403
    """
    if getattr(current_user, "authorization_id", None) or getattr(current_user, "account_type", "local") != "local":
        raise HTTPException(status_code=403, detail="请使用 MoviePilot 系统管理员账号管理用户 MCP API 密钥")
    return cast(ApiPrincipal, current_user)


@router.get(
    "",
    summary="列出当前用户的个人 MCP API 密钥",
    response_model=_SchemaResponse[list[_SchemaMcpApiKeyInfo]],
)
def list_my_mcp_keys(
    response: Response,
    current_user: ApiPrincipal = Depends(_require_local_web_user),
    service: McpKeyAuthService = Depends(get_mcp_key_service),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[list[_SchemaMcpApiKeyInfo]]:
    """
    返回当前登录账号名下的全部个人 MCP API 密钥脱敏清单。

    :param response: 附加禁止缓存响应头
    :param current_user: 当前已认证本地用户
    :param service: 个人 MCP 密钥管理服务
    :param page: 可选兼容分页页码；与 ``count`` 同时省略时返回全量
    :param count: 可选兼容分页每页条数
    :return: 不含明文与摘要的密钥列表
    """
    del page, count
    response.headers.update(MCP_KEY_CACHE_HEADERS)
    try:
        items = service.list_user_keys(current_user.id, current_user.notification_identity)
    except McpKeyAccessError as error:
        mcp_key_http_error(error)
    return _SchemaResponse(success=True, data=items)


@router.post(
    "",
    summary="创建当前用户的个人 MCP API 密钥",
    response_model=_SchemaResponse[_SchemaMcpApiKeyCreated],
)
def create_my_mcp_key(
    payload: _SchemaMcpApiKeyCreateRequest,
    response: Response,
    current_user: ApiPrincipal = Depends(_require_local_web_user),
    service: McpKeyAuthService = Depends(get_mcp_key_service),
) -> _SchemaResponse[_SchemaMcpApiKeyCreated]:
    """
    为当前登录用户生成一把新的个人 MCP API 密钥，明文仅在本次响应返回一次。

    :param payload: 密钥备注名称与可选有效天数
    :param response: 附加禁止缓存响应头，防止一次性明文被代理或浏览器缓存
    :param current_user: 当前已认证本地用户
    :param service: 个人 MCP 密钥管理服务
    :return: 包含一次性完整密钥和元数据的响应
    """
    response.headers.update(MCP_KEY_CACHE_HEADERS)
    try:
        created = service.create_key(
            current_user.id,
            current_user.notification_identity,
            name=payload.name,
            expires_in_days=payload.expires_in_days,
            read_only=payload.read_only,
            scopes=payload.scopes,
        )
    except McpKeyAccessError as error:
        mcp_key_http_error(error)
    return _SchemaResponse(success=True, data=created)


@router.delete(
    "/{key_id}",
    summary="吊销当前用户的个人 MCP API 密钥",
    response_model=_SchemaResponse[None],
)
def revoke_my_mcp_key(
    key_id: UUID,
    response: Response,
    current_user: ApiPrincipal = Depends(_require_local_web_user),
    service: McpKeyAuthService = Depends(get_mcp_key_service),
) -> _SchemaResponse[None]:
    """
    立即吊销当前登录用户本人持有的指定个人 MCP API 密钥。

    :param key_id: 待吊销的随机密钥 UUID
    :param response: 附加禁止缓存响应头
    :param current_user: 当前已认证本地用户
    :param service: 个人 MCP 密钥管理服务
    :return: 吊销成功的标准响应
    """
    response.headers.update(MCP_KEY_CACHE_HEADERS)
    try:
        service.revoke_key(current_user.id, current_user.notification_identity, key_id)
    except McpKeyAccessError as error:
        mcp_key_http_error(error)
    return _SchemaResponse(success=True)


@router.get(
    "/users/{user_id}",
    summary="管理员查看指定用户的个人 MCP API 密钥",
    response_model=_SchemaResponse[list[_SchemaMcpApiKeyInfo]],
)
def list_user_mcp_keys(
    user_id: int,
    response: Response,
    _admin: ApiPrincipal = Depends(_require_local_web_superuser),
    service: McpKeyAuthService = Depends(get_mcp_key_service),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[list[_SchemaMcpApiKeyInfo]]:
    """
    供系统管理员审计指定用户持有的个人 MCP API 密钥元数据。

    :param user_id: 目标用户主键
    :param response: 附加禁止缓存响应头
    :param _admin: 当前已认证超级管理员
    :param service: 个人 MCP 密钥管理服务
    :param page: 可选兼容分页页码；与 ``count`` 同时省略时返回全量
    :param count: 可选兼容分页每页条数
    :return: 目标用户的脱敏密钥清单
    """
    del page, count
    response.headers.update(MCP_KEY_CACHE_HEADERS)
    try:
        items = service.list_keys_for_admin(user_id)
    except McpKeyAccessError as error:
        mcp_key_http_error(error)
    return _SchemaResponse(success=True, data=items)


@router.delete(
    "/users/{user_id}/{key_id}",
    summary="管理员吊销指定用户的个人 MCP API 密钥",
    response_model=_SchemaResponse[None],
)
def revoke_user_mcp_key(
    user_id: int,
    key_id: UUID,
    response: Response,
    _admin: ApiPrincipal = Depends(_require_local_web_superuser),
    service: McpKeyAuthService = Depends(get_mcp_key_service),
) -> _SchemaResponse[None]:
    """
    供系统管理员立即吊销指定用户的一把个人 MCP API 密钥。

    :param user_id: 目标用户主键
    :param key_id: 待吊销的密钥 UUID
    :param response: 附加禁止缓存响应头
    :param _admin: 当前已认证超级管理员
    :param service: 个人 MCP 密钥管理服务
    :return: 吊销成功的标准响应
    """
    response.headers.update(MCP_KEY_CACHE_HEADERS)
    try:
        service.revoke_key_for_admin(user_id, key_id)
    except McpKeyAccessError as error:
        mcp_key_http_error(error)
    return _SchemaResponse(success=True)
