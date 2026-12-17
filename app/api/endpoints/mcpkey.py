"""
用户个人 MCP API 密钥的自助与管理员吊销端点，以及管理员 MCP 审计日志检索端点。

仅允许真实本地网页登录会话管理密钥和查询审计日志；个人 MCP 密钥、全局 ``API_TOKEN``
与渠道授权令牌均不可调用管理员审计查询接口。
"""

from typing import Any, Literal, Optional, cast
from uuid import UUID

from fastapi import Depends, HTTPException, Query, Request, Response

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
from app.application.security import mcpaudit
from app.application.security.mcpaudit import (
    MCP_AUDIT_DEFAULT_QUERY_LIMIT,
    MCP_AUDIT_MAX_QUERY_LIMIT,
)
from app.application.security.mcpkey import McpKeyAccessError, McpKeyAuthService
from app.schemas.mcp import McpAuditListData as _SchemaMcpAuditListData
from app.schemas.mcp import McpAuditRecord as _SchemaMcpAuditRecord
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
audit_router = ResponseAPIRouter()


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


def _require_local_web_superuser_for_audit(
    request: Request,
    current_user: Any = Depends(get_current_active_superuser),
) -> ApiPrincipal:
    """
    仅允许本地网页登录超级管理员检索 MCP 审计日志，显式拒绝 ``API_TOKEN`` 凭据与渠道令牌。

    :param request: 当前 HTTP 请求对象，用于拦截通过 ``X-API-KEY``、``apikey`` 或 ``token`` 传入的全局令牌
    :param current_user: 主认证依赖解析的当前激活超级管理员
    :return: 通过校验的本地超级管理员主体
    :raises HTTPException: 非本地网页登录管理员或使用 ``API_TOKEN`` 凭据时返回 403
    """
    if (
        request.headers.get("x-api-key")
        or request.query_params.get("apikey")
        or request.query_params.get("token")
    ):
        raise HTTPException(
            status_code=403,
            detail="请使用 MoviePilot 系统管理员网页登录会话查看 MCP 审计日志，不支持 API_TOKEN 访问",
        )
    if getattr(current_user, "authorization_id", None) or getattr(current_user, "account_type", "local") != "local":
        raise HTTPException(status_code=403, detail="请使用 MoviePilot 系统管理员网页账号查看 MCP 审计日志")
    return cast(ApiPrincipal, current_user)


@audit_router.get(
    "/audit",
    summary="检索 MCP 调用审计日志",
    response_model=_SchemaResponse[_SchemaMcpAuditListData],
)
def list_mcp_audit_logs(
    response: Response,
    _current_user: ApiPrincipal = Depends(_require_local_web_superuser_for_audit),
    only_writes: bool = Query(default=False, description="是否仅返回写操作或非只读调用记录"),
    auth_mode: Optional[Literal["admin_integration", "user_key"]] = Query(
        default=None,
        description="按认证模式筛选：admin_integration 或 user_key",
    ),
    tool_name: Optional[str] = Query(default=None, max_length=128, description="按工具名称精确筛选"),
    operation_id: Optional[str] = Query(
        default=None,
        max_length=128,
        description="按 moviepilot_api 的 operation_id 精确筛选",
    ),
    client_id: Optional[str] = Query(
        default=None,
        max_length=64,
        description="按 X-MCP-Client-Id 精确筛选",
    ),
    session_id: Optional[str] = Query(
        default=None,
        max_length=128,
        description="按服务端稳定会话标识精确筛选",
    ),
    outcome: Optional[str] = Query(
        default=None,
        max_length=64,
        description="按执行结果状态筛选，如 executed、denied_read_only、denied_permission、failed",
    ),
    since: Optional[str] = Query(
        default=None,
        max_length=64,
        description="起始时间下界（ISO-8601，含边界）",
    ),
    limit: int = Query(
        default=MCP_AUDIT_DEFAULT_QUERY_LIMIT,
        ge=1,
        le=MCP_AUDIT_MAX_QUERY_LIMIT,
        description="最多返回的审计记录条数（1-200）",
    ),
) -> _SchemaResponse[_SchemaMcpAuditListData]:
    """
    按时间倒序检索 MCP 脱敏审计日志（仅本地登录系统管理员可访问）。

    :param response: 附加禁止缓存响应头
    :param _current_user: 通过校验的本地超级管理员
    :param only_writes: True 时仅返回写操作或非只读工具记录
    :param auth_mode: 可选认证模式筛选
    :param tool_name: 可选工具名称筛选
    :param operation_id: 可选业务操作标识筛选
    :param client_id: 可选客户端标识筛选
    :param session_id: 可选服务端会话标识筛选
    :param outcome: 可选结果状态筛选
    :param since: 可选 ISO-8601 起始时间下界
    :param limit: 返回条数上限
    :return: 按时间倒序排列的审计记录列表及是否存在更早记录
    :raises HTTPException: ``since`` 时间格式无效时返回 422
    """
    response.headers.update(MCP_KEY_CACHE_HEADERS)
    try:
        entries, has_more = mcpaudit.DEFAULT_MCP_AUDIT_STORE.query(
            only_writes=only_writes,
            auth_mode=auth_mode,
            tool_name=tool_name,
            operation_id=operation_id,
            client_id=client_id,
            session_id=session_id,
            outcome=outcome,
            since=since,
            limit=limit,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail="since 必须是有效的 ISO-8601 时间戳") from error
    return _SchemaResponse(
        success=True,
        data=_SchemaMcpAuditListData(
            items=[_SchemaMcpAuditRecord(**entry.to_dict()) for entry in entries],
            has_more=has_more,
        ),
    )
