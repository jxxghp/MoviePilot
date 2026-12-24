"""
当前网页登录用户的个人 MCP API 密钥自助管理端点。

个人密钥只允许调用 MCP 入口。管理接口使用普通网页登录身份，不接受全局 API_TOKEN
或个人 MCP 密钥，创建响应中的明文只返回一次。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import Depends, HTTPException, Request, Response

from app.api.dependencies.auth import get_current_active_superuser, get_current_active_user
from app.api.dependencies.mcpkey import (
    MCP_KEY_CACHE_HEADERS,
    get_mcp_key_service,
    mcp_key_http_error,
)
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


def _require_local_web_user(
    request: Request, current_user: Any = Depends(get_current_active_user)
) -> Any:
    """
    仅允许本地登录激活账号管理个人 MCP API 密钥。

    :param request: 当前请求，用于拒绝固定 API 凭据管理密钥
    :param current_user: 主认证依赖解析的当前激活用户
    :return: 通过校验的本地用户主体
    :raises HTTPException: 渠道授权或非本地账号访问时返回 403
    """
    if (
        any(
            (request.headers.get("x-api-key"), request.query_params.get("apikey"), request.query_params.get("token"))
        )
        or getattr(current_user, "authorization_id", None)
        or getattr(current_user, "account_type", "local") != "local"
    ):
        raise HTTPException(status_code=403, detail="请登录 MoviePilot 网页账号管理个人 MCP API 密钥")
    return current_user


def _require_local_web_superuser(
    request: Request, current_user: Any = Depends(get_current_active_superuser)
) -> Any:
    """
    仅允许本地登录超级管理员管理其他用户的个人 MCP API 密钥。

    :param request: 当前密钥管理请求
    :param current_user: 主认证依赖解析的当前超级管理员
    :return: 通过校验的本地超级管理员
    :raises HTTPException: 渠道授权或非本地账号访问时返回 403
    """
    return _require_local_web_user(request, current_user)


@router.get(
    "",
    summary="列出当前用户的个人 MCP API 密钥",
    response_model=_SchemaResponse[list[_SchemaMcpApiKeyInfo]],
)
def list_my_mcp_keys(
    response: Response,
    current_user: Any = Depends(_require_local_web_user),
    service: McpKeyAuthService = Depends(get_mcp_key_service),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[list[_SchemaMcpApiKeyInfo]]:
    """
    返回当前登录账号名下的全部个人 MCP API 密钥脱敏清单。

    :param response: 附加禁止缓存响应头
    :param current_user: 当前已认证本地用户
    :param service: 个人 MCP 密钥管理服务
    :param page: 可选页码，省略时返回全部密钥
    :param count: 可选每页条数，省略时使用宿主默认窗口
    :return: 不含明文与摘要的密钥列表
    """
    del page, count  # 统一响应路由负责兼容分页及总数。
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
    current_user: Any = Depends(_require_local_web_user),
    service: McpKeyAuthService = Depends(get_mcp_key_service),
) -> _SchemaResponse[_SchemaMcpApiKeyCreated]:
    """
    为当前登录用户生成个人 MCP API 密钥，明文只在本次响应返回一次。

    :param payload: 密钥名称、有效期、只读开关和权限分类
    :param response: 附加禁止缓存响应头
    :param current_user: 当前已认证本地用户
    :param service: 个人 MCP 密钥管理服务
    :return: 包含一次性完整密钥和脱敏元数据的响应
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
    current_user: Any = Depends(_require_local_web_user),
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
    _admin: Any = Depends(_require_local_web_superuser),
    service: McpKeyAuthService = Depends(get_mcp_key_service),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[list[_SchemaMcpApiKeyInfo]]:
    """
    返回指定用户持有的脱敏个人 MCP API 密钥清单。

    :param user_id: 目标用户主键
    :param response: 附加禁止缓存响应头
    :param _admin: 当前已认证本地超级管理员
    :param service: 个人 MCP 密钥管理服务
    :param page: 可选兼容分页页码
    :param count: 可选兼容分页条数
    :return: 不含明文与摘要的目标用户密钥列表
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
    _admin: Any = Depends(_require_local_web_superuser),
    service: McpKeyAuthService = Depends(get_mcp_key_service),
) -> _SchemaResponse[None]:
    """
    立即吊销指定用户的一把个人 MCP API 密钥。

    :param user_id: 目标用户主键
    :param key_id: 待吊销的密钥 UUID
    :param response: 附加禁止缓存响应头
    :param _admin: 当前已认证本地超级管理员
    :param service: 个人 MCP 密钥管理服务
    :return: 吊销成功的标准响应
    """
    response.headers.update(MCP_KEY_CACHE_HEADERS)
    try:
        service.revoke_key_for_admin(user_id, key_id)
    except McpKeyAccessError as error:
        mcp_key_http_error(error)
    return _SchemaResponse(success=True)


__all__ = ["router"]
