"""
MCP 入口的统一凭据解析与个人 MCP API 密钥服务依赖。

个人 MCP API 密钥（``mpm_`` 前缀）仅允许通过请求头传入，并与全局 ``API_TOKEN``
严格区分：前者绑定实时数据库用户及权限，后者维持既有管理员级集成契约。
"""

from dataclasses import dataclass
from typing import Annotated, Literal, NoReturn

from fastapi import Depends, HTTPException, Request, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.adapters.web.security.access import api_key_header, api_key_query, verify_apikey
from app.api.context import get_host_runtime
from app.application.security.mcpkey import (
    McpKeyAccessError,
    McpKeyAuthService,
    is_personal_mcp_key,
)
from app.application.security.user import UserSnapshot
from app.startup.composition.context import HostRuntime

# 防止代理或浏览器缓存个人 MCP 密钥管理与受限工具响应。
MCP_KEY_CACHE_HEADERS = {
    "Cache-Control": "no-store, private",
    "Pragma": "no-cache",
    "Vary": "Authorization, X-API-KEY",
}

_mcp_bearer = HTTPBearer(
    scheme_name="McpPersonalBearer",
    description="个人 MCP API 密钥 Bearer 凭据（mpm_ 前缀），不接受网页登录 JWT 或小组件凭据",
    auto_error=False,
)


@dataclass(frozen=True, slots=True)
class McpAccessPrincipal:
    """
    通过 MCP 认证后建立的请求级调用主体。

    :param mode: 认证模式，``admin_integration`` 表示全局 API_TOKEN，``user_key`` 表示个人 MCP 密钥
    :param user: 个人密钥对应的实时激活用户快照；全局管理员集成模式下为 None
    :param key_id: 本次认证使用的个人密钥 UUID；全局管理员集成模式下为 None
    """

    mode: Literal["admin_integration", "user_key"]
    user: UserSnapshot | None = None
    key_id: str | None = None

    @property
    def is_admin(self) -> bool:
        """
        判断当前 MCP 调用主体是否具备系统管理员能力。

        :return: 全局 API_TOKEN 集成或实时超级管理员用户的个人密钥返回 True
        """
        if self.mode == "admin_integration":
            return True
        return bool(self.user is not None and self.user.is_superuser)


def mcp_key_http_error(error: McpKeyAccessError) -> NoReturn:
    """
    把个人 MCP 密钥业务错误转换为禁止缓存的 HTTP 异常。

    :param error: 个人密钥认证或管理服务抛出的固定错误
    :raises HTTPException: 映射后的 HTTP 错误，不包含凭据原文或内部异常
    """
    headers = dict(MCP_KEY_CACHE_HEADERS)
    if error.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    raise HTTPException(error.status, str(error), headers=headers) from error


def get_mcp_key_service(runtime: HostRuntime = Depends(get_host_runtime)) -> McpKeyAuthService:
    """
    从当前 lifespan 宿主运行时获取个人 MCP 密钥短事务服务。

    :param runtime: 由启动组合根装配的宿主运行时
    :return: 不跨线程保留会话的个人 MCP 密钥管理与认证服务
    :raises HTTPException: 个人密钥存储端口尚未装配时返回 503
    """
    scope = runtime.authentication.mcp_key_scope
    if scope is None:
        raise HTTPException(503, "个人 MCP API 密钥服务尚未就绪", headers=MCP_KEY_CACHE_HEADERS)
    return McpKeyAuthService(scope)


def _authenticate_personal_key(request: Request, token: str) -> McpAccessPrincipal:
    """
    通过当前 lifespan 的独占短事务校验个人 MCP 密钥并返回实时用户主体。
    """
    runtime = getattr(request.app.state, "host_runtime", None)
    if not isinstance(runtime, HostRuntime) or runtime.authentication.mcp_key_scope is None:
        raise HTTPException(503, "个人 MCP API 密钥服务尚未就绪", headers=MCP_KEY_CACHE_HEADERS)
    service = McpKeyAuthService(runtime.authentication.mcp_key_scope)
    try:
        grant = service.authenticate(token)
    except McpKeyAccessError as error:
        mcp_key_http_error(error)
    return McpAccessPrincipal(
        mode="user_key",
        user=grant.user,
        key_id=grant.record.key_id,
    )


def verify_mcp_access(
    request: Request,
    response: Response,
    header_key: Annotated[str | None, Security(api_key_header)] = None,
    bearer_credential: Annotated[HTTPAuthorizationCredentials | None, Security(_mcp_bearer)] = None,
    query_key: Annotated[str | None, Security(api_key_query)] = None,
) -> McpAccessPrincipal:
    """
    验证 MCP 请求凭据并区分全局管理员集成与用户个人 MCP 密钥。

    认证优先级依次为 ``X-API-KEY`` 请求头、``Authorization: Bearer`` 请求头、
    ``?apikey=`` 查询参数；高优先级凭据存在但无效时直接拒绝，不回退低优先级凭据。
    个人 MCP 密钥禁止放入 URL 查询参数，网页登录 JWT 亦不可直接访问 MCP。

    :param request: 当前 HTTP 请求对象
    :param response: 当前 HTTP 响应对象，用于附加禁止缓存头
    :param header_key: ``X-API-KEY`` 请求头中的凭据
    :param bearer_credential: ``Authorization: Bearer`` 请求头中的凭据
    :param query_key: 仅面向全局 API_TOKEN 兼容的 ``apikey`` 查询参数
    :return: 已通过认证的 MCP 调用主体
    :raises HTTPException: 凭据缺失、格式非法、过期或失权时返回 401，服务未就绪返回 503
    """
    response.headers.update(MCP_KEY_CACHE_HEADERS)
    if header_key:
        if is_personal_mcp_key(header_key):
            return _authenticate_personal_key(request, header_key)
        verify_apikey(apikey=header_key)
        return McpAccessPrincipal(mode="admin_integration")

    bearer_token = bearer_credential.credentials if bearer_credential else None
    if bearer_token:
        if is_personal_mcp_key(bearer_token):
            return _authenticate_personal_key(request, bearer_token)
        raise HTTPException(
            401,
            "MCP 入口仅接受全局 API 密钥或个人 MCP API 密钥",
            headers={**MCP_KEY_CACHE_HEADERS, "WWW-Authenticate": "Bearer"},
        )

    if query_key:
        if is_personal_mcp_key(query_key):
            raise HTTPException(
                401,
                "个人 MCP API 密钥仅支持通过请求头传递，不能放入 URL 查询参数",
                headers={**MCP_KEY_CACHE_HEADERS, "WWW-Authenticate": "Bearer"},
            )
        verify_apikey(apikey=query_key)
        return McpAccessPrincipal(mode="admin_integration")

    verify_apikey(apikey=None)
    return McpAccessPrincipal(mode="admin_integration")
