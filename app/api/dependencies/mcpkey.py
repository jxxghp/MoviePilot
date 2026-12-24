"""
MCP 入口的统一凭据解析、Streamable HTTP 来源校验与个人 MCP API 密钥服务依赖。

个人 MCP API 密钥（``mpm_`` 前缀）仅允许通过请求头传入，并与全局 ``API_TOKEN``
严格区分：前者绑定实时数据库用户、密钥只读/分类收敛范围与按密钥滑动窗口限流，
后者维持既有管理员级集成契约；同时遵循 MCP Streamable HTTP 规范校验浏览器 ``Origin``。
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal, NoReturn
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.adapters.web.security.access import api_key_header, api_key_query, verify_apikey
from app.api.context import get_host_runtime
from app.application.security.mcpaudit import (
    MCP_CLIENT_ID_HEADER,
    MCP_SESSION_ID_HEADER,
    get_api_token_label,
    is_mcp_api_token_write_enabled,
    sanitize_client_ip,
    sanitize_mcp_client_id,
    sanitize_mcp_session_id,
    sanitize_user_agent,
)
from app.application.security.mcpkey import (
    DEFAULT_MCP_KEY_RATE_LIMITER,
    McpKeyAccessError,
    McpKeyAuthService,
    effective_mcp_permissions,
    is_personal_mcp_key,
)
from app.application.security.user import UserSnapshot
from app.runtime.settings import get_runtime_setting
from app.schemas.mcpkey import McpKeyScope
from app.startup.composition.context import HostRuntime

# 防止代理或浏览器缓存个人 MCP 密钥管理与受限工具响应。
MCP_KEY_CACHE_HEADERS = {
    "Cache-Control": "no-store, private",
    "Pragma": "no-cache",
    "Vary": "Authorization, X-API-KEY",
}

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_mcp_bearer = HTTPBearer(
    scheme_name="McpPersonalBearer",
    description="个人 MCP API 密钥 Bearer 凭据（mpm_ 前缀），不接受网页登录 JWT 或小组件凭据",
    auto_error=False,
)


def _normalize_origin_tuple(raw: str) -> tuple[str, str, int] | None:
    """
    将 HTTP(S) 来源地址归一化为 ``(scheme, host, port)`` 三元组；无效来源返回 None。
    """
    try:
        parsed = urlsplit(raw.strip())
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return None
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    return scheme, parsed.hostname.lower(), effective_port


def _request_origin_tuple(request: Request) -> tuple[str, str, int] | None:
    """
    从当前请求（优先反向代理转发头）解析服务端自身规范来源。
    """
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    scheme = forwarded_proto if forwarded_proto in {"http", "https"} else (request.url.scheme or "http").lower()
    raw_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",", 1)[0].strip()
    if not raw_host:
        raw_host = request.url.netloc
    if not raw_host:
        return None
    return _normalize_origin_tuple(f"{scheme}://{raw_host}")


def validate_mcp_origin(request: Request) -> None:
    """
    按 MCP Streamable HTTP 规范校验浏览器 ``Origin`` 请求头，防范 DNS Rebinding 与跨站调用。

    未携带 ``Origin`` 的非浏览器客户端（如 Claude Code、Codex、curl 与 SDK）直接放行；
    携带 ``Origin`` 时仅允许同源、本机回环到回环以及已配置的 ``APP_DOMAIN`` 来源，
    其余一律返回 HTTP ``403 Forbidden``。

    :param request: 当前进入 MCP 端点的 HTTP 请求
    :raises HTTPException: 浏览器 ``Origin`` 不受信任时返回 403
    """
    raw_origin = (request.headers.get("origin") or "").strip()
    if not raw_origin:
        return
    origin = _normalize_origin_tuple(raw_origin)
    if origin is None:
        raise HTTPException(403, "MCP 请求来源不受信任", headers=MCP_KEY_CACHE_HEADERS)

    allowed: set[tuple[str, str, int]] = set()
    request_origin = _request_origin_tuple(request)
    if request_origin is not None:
        allowed.add(request_origin)
        if request_origin[1] in _LOOPBACK_HOSTS and origin[1] in _LOOPBACK_HOSTS:
            return

    app_domain = str(get_runtime_setting("APP_DOMAIN") or "").strip()
    if app_domain:
        app_origin = _normalize_origin_tuple(app_domain)
        if app_origin is not None:
            allowed.add(app_origin)

    if origin not in allowed:
        raise HTTPException(403, "MCP 请求来源不受信任", headers=MCP_KEY_CACHE_HEADERS)


def _extract_caller_context(
    request: Request,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    从当前 HTTP 请求提取并清洗 MCP 调用方元数据，仅使用直连对端 IP，不信任可伪造的代理转发头。

    :param request: 当前进入 MCP 端点的 HTTP 请求
    :return: ``(client_ip, user_agent, client_id, mcp_session_id)`` 四元组
    """
    client_host = request.client.host if request.client else None
    client_ip = sanitize_client_ip(client_host)
    user_agent = sanitize_user_agent(request.headers.get("user-agent"))
    client_id = sanitize_mcp_client_id(request.headers.get(MCP_CLIENT_ID_HEADER))
    mcp_session_id = sanitize_mcp_session_id(request.headers.get(MCP_SESSION_ID_HEADER))
    return client_ip, user_agent, client_id, mcp_session_id


@dataclass(frozen=True, slots=True)
class McpAccessPrincipal:
    """
    通过 MCP 认证后建立的请求级调用主体。

    :param mode: 认证模式，``admin_integration`` 表示全局 API_TOKEN，``user_key`` 表示个人 MCP 密钥
    :param user: 个人密钥对应的实时激活用户快照；全局管理员集成模式下为 None
    :param key_id: 本次认证使用的个人密钥 UUID；全局管理员集成模式下为 None
    :param read_only: 主体是否被显式标记为只读模式
    :param scopes: 个人密钥声明的可选权限分类子集；为空表示按账号实时权限生效
    :param key_name: 个人密钥显示名称；全局管理员集成模式下为 None
    :param token_label: 全局 ``API_TOKEN_LABEL`` 标签；个人密钥模式下为 None
    :param client_ip: 直连客户端来源 IP；单元测试未构造请求连接时可为 None
    :param user_agent: 清洗后的客户端 ``User-Agent``
    :param client_id: 客户端通过 ``X-MCP-Client-Id`` 声明的稳定标识
    :param mcp_session_id: 客户端通过 ``Mcp-Session-Id`` 携带的会话标识
    """

    mode: Literal["admin_integration", "user_key"]
    user: UserSnapshot | None = None
    key_id: str | None = None
    read_only: bool = False
    scopes: tuple[McpKeyScope, ...] | None = None
    key_name: str | None = None
    token_label: str | None = None
    client_ip: str | None = None
    user_agent: str | None = None
    client_id: str | None = None
    mcp_session_id: str | None = None

    @property
    def effective_read_only(self) -> bool:
        """
        返回结合密钥声明与全局 ``MCP_API_TOKEN_WRITE_ENABLE`` 开关后的实时只读状态。

        :return: 个人只读密钥，或关闭写权限开关后的全局 ``API_TOKEN`` 主体返回 True
        """
        if self.mode == "user_key":
            return self.read_only
        return self.read_only or not is_mcp_api_token_write_enabled()

    @property
    def principal_binding(self) -> str:
        """
        返回用于隔离 Streamable HTTP ``Mcp-Session-Id`` 的主体绑定键。

        :return: 全局集成返回 ``admin_integration``，个人密钥返回 ``user_key:<key_id>``
        """
        if self.mode == "user_key":
            return f"user_key:{self.key_id or ''}"
        return "admin_integration"

    @property
    def is_admin(self) -> bool:
        """
        判断当前 MCP 调用主体在结合密钥收敛约束后是否仍具备系统管理员能力。

        :return: 全局 API_TOKEN 集成，或未降权的实时超级管理员个人密钥返回 True
        """
        if self.mode == "admin_integration":
            return True
        if self.user is None:
            return False
        effective_super, _perms = effective_mcp_permissions(
            self.user.is_superuser,
            self.user.permissions,
            read_only=self.read_only,
            scopes=self.scopes,
        )
        return effective_super

    @property
    def effective_permissions(self) -> Mapping[str, Any]:
        """
        返回当前主体结合账号实时权限与密钥分类子集后的有效网页权限映射。

        :return: 归一化后的有效网页权限字典
        """
        if self.user is None:
            return {}
        _effective_super, permissions = effective_mcp_permissions(
            self.user.is_superuser,
            self.user.permissions,
            read_only=self.read_only,
            scopes=self.scopes,
        )
        return permissions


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
    通过当前 lifespan 的独占短事务校验个人 MCP 密钥、执行按密钥限流并返回实时用户主体。
    """
    runtime = getattr(request.app.state, "host_runtime", None)
    if not isinstance(runtime, HostRuntime) or runtime.authentication.mcp_key_scope is None:
        raise HTTPException(503, "个人 MCP API 密钥服务尚未就绪", headers=MCP_KEY_CACHE_HEADERS)
    service = McpKeyAuthService(runtime.authentication.mcp_key_scope)
    try:
        grant = service.authenticate(token)
    except McpKeyAccessError as error:
        mcp_key_http_error(error)
    retry_after = DEFAULT_MCP_KEY_RATE_LIMITER.check(grant.record.key_id)
    if retry_after is not None:
        raise HTTPException(
            429,
            "个人 MCP API 密钥请求过于频繁，请稍后重试",
            headers={**MCP_KEY_CACHE_HEADERS, "Retry-After": str(retry_after)},
        )
    client_ip, user_agent, client_id, mcp_session_id = _extract_caller_context(request)
    return McpAccessPrincipal(
        mode="user_key",
        user=grant.user,
        key_id=grant.record.key_id,
        read_only=grant.record.read_only,
        scopes=grant.record.scopes,
        key_name=grant.record.name,
        client_ip=client_ip,
        user_agent=user_agent,
        client_id=client_id,
        mcp_session_id=mcp_session_id,
    )


def _build_admin_principal(request: Request) -> McpAccessPrincipal:
    """
    为通过全局 ``API_TOKEN`` 认证的请求构建携带调用方归因与实时写开关状态的主体。

    :param request: 当前 HTTP 请求对象
    :return: 全局管理员集成调用主体
    """
    client_ip, user_agent, client_id, mcp_session_id = _extract_caller_context(request)
    return McpAccessPrincipal(
        mode="admin_integration",
        read_only=not is_mcp_api_token_write_enabled(),
        token_label=get_api_token_label(),
        client_ip=client_ip,
        user_agent=user_agent,
        client_id=client_id,
        mcp_session_id=mcp_session_id,
    )


def verify_mcp_access(
    request: Request,
    response: Response,
    header_key: Annotated[str | None, Security(api_key_header)] = None,
    bearer_credential: Annotated[HTTPAuthorizationCredentials | None, Security(_mcp_bearer)] = None,
    query_key: Annotated[str | None, Security(api_key_query)] = None,
) -> McpAccessPrincipal:
    """
    校验 MCP 来源并验证请求凭据，区分全局管理员集成与用户个人 MCP 密钥。

    先执行 Streamable HTTP ``Origin`` 校验，再按 ``X-API-KEY`` 请求头、
    ``Authorization: Bearer`` 请求头、``?apikey=`` 查询参数的优先级认证；
    高优先级凭据存在但无效时直接拒绝，不回退低优先级凭据。
    个人 MCP 密钥禁止放入 URL 查询参数，网页登录 JWT 亦不可直接访问 MCP。

    :param request: 当前 HTTP 请求对象
    :param response: 当前 HTTP 响应对象，用于附加禁止缓存头
    :param header_key: ``X-API-KEY`` 请求头中的凭据
    :param bearer_credential: ``Authorization: Bearer`` 请求头中的凭据
    :param query_key: 仅面向全局 API_TOKEN 兼容的 ``apikey`` 查询参数
    :return: 已通过认证的 MCP 调用主体
    :raises HTTPException: 来源非法返回 403，凭据无效返回 401，超限返回 429，服务未就绪返回 503
    """
    response.headers.update(MCP_KEY_CACHE_HEADERS)
    validate_mcp_origin(request)
    if header_key:
        if is_personal_mcp_key(header_key):
            return _authenticate_personal_key(request, header_key)
        verify_apikey(apikey=header_key)
        return _build_admin_principal(request)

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
        return _build_admin_principal(request)

    raise HTTPException(
        401,
        "apikey 校验不通过",
        headers={**MCP_KEY_CACHE_HEADERS, "WWW-Authenticate": "Bearer"},
    )
