"""
提供 MCP 工具发现、调用、流式会话以及管理员审计查询的 HTTP 接入。

支持实例级全局 ``API_TOKEN``（管理员级集成）以及用户个人 ``mpm_`` MCP API 密钥：
个人密钥每次请求实时校验用户启用状态、最新网页权限与密钥级只读/分类子集约束；
全局 ``API_TOKEN`` 支持通过 ``API_TOKEN_LABEL``、``X-MCP-Client-Id`` 与
Streamable HTTP ``Mcp-Session-Id`` 稳定归因调用方，支持通过
``MCP_API_TOKEN_WRITE_ENABLE`` 限制为只读模式，并对全部 MCP 工具调用输出脱敏审计日志、
写入可检索的 ``mcp_audit.jsonl`` 以及为写操作记录 ``agentinvocation`` 持久回执。
"""

import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Literal, Optional, Union, cast

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from app.agent.policy.api import resolve_api_operation
from app.agent.policy.contracts import ActionEffect
from app.agent.policy.registry import DEFAULT_TOOL_POLICY_REGISTRY, requests_system_setting_secrets
from app.agent.policy.sanitizer import summarize_input
from app.agent.tools.base import run_agent_blocking
from app.agent.tools.manager import ToolDefinition, moviepilot_tool_manager
from app.agent.tools.projection import filter_api_schema_for_user, project_tool_schema
from app.api.dependencies.auth import get_current_active_superuser
from app.api.dependencies.mcpkey import (
    MCP_KEY_CACHE_HEADERS,
    McpAccessPrincipal,
    verify_mcp_access,
)
from app.api.principal import ApiPrincipal
from app.api.response import (
    RAW_RESPONSE_OPENAPI_KEY,
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.application.security.mcpaudit import (
    DEFAULT_MCP_AUDIT_STORE,
    DEFAULT_MCP_SESSION_STORE,
    MCP_AUDIT_DEFAULT_QUERY_LIMIT,
    MCP_AUDIT_MAX_QUERY_LIMIT,
    MCP_SESSION_ID_HEADER,
    McpAuditEntry,
    McpSessionRecord,
    McpTransport,
    get_api_token_label,
    is_mcp_api_token_write_enabled,
    resolve_mcp_session_id,
    sanitize_mcp_label,
    stable_session_slug,
)
from app.domain.authorization import authorize_web_operation
from app.runtime.log import logger
from app.runtime.version import get_app_version
from app.schemas.mcp import MCP_JSONRPC_REQUEST_SCHEMA as _SchemaMCP_JSONRPC_REQUEST_SCHEMA
from app.schemas.mcp import McpAuditListData as _SchemaMcpAuditListData
from app.schemas.mcp import McpAuditRecord as _SchemaMcpAuditRecord
from app.schemas.mcp import McpJsonRpcError as _SchemaMcpJsonRpcError
from app.schemas.mcp import McpJsonRpcResponse as _SchemaMcpJsonRpcResponse
from app.schemas.mcp import McpJsonSchema as _SchemaMcpJsonSchema
from app.schemas.mcp import McpToolInfo as _SchemaMcpToolInfo
from app.schemas.mcp import ToolCallData as _SchemaToolCallData
from app.schemas.mcp import ToolCallRequest as _SchemaToolCallRequest
from app.schemas.response import Response as _SchemaResponse

router = ResponseAPIRouter()

# MCP 协议版本
MCP_PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2024-11-05"]
# 默认使用最新版本
MCP_PROTOCOL_VERSION = MCP_PROTOCOL_VERSIONS[0]
# 全局 API_TOKEN 认证后为管理员级集成入口；隐藏工具用于收敛暴露面。
MCP_HIDDEN_TOOLS = {
    "execute_command",
    "search_web",
    "edit_file",
    "apply_patch",
    "write_file",
    "read_file",
    "read_skill",
    "view_image",
}
# 非管理员或已降权（只读/分类子集）个人 MCP 密钥仅开放受网页实时权限严格约束的业务 API 网关。
MCP_NON_ADMIN_ALLOWED_TOOLS = frozenset({"moviepilot_api"})
# 确认为纯只读且不修改外部状态的宿主诊断与知识检索工具。
_READ_ONLY_MCP_TOOLS = frozenset({"read_log", "query_doctor_report", "knowledge_search", "knowledge_read"})
# 可能执行破坏性写入或外部副作用的原生服务工具。
_DESTRUCTIVE_MCP_TOOLS = frozenset({"database_operation", "downloader_operation", "mediaserver_operation"})

# 客户端 schema 模式：默认 full 保持完整 oneOf 合同；compact 为显式 opt-in，
# 把序列化后超出客户端压缩阈值的工具 schema 投影为顶层对象合同（见 projection 模块）。
MCP_SCHEMA_MODE_FULL = "full"
MCP_SCHEMA_MODE_COMPACT = "compact"
MCP_SCHEMA_MODES = (MCP_SCHEMA_MODE_FULL, MCP_SCHEMA_MODE_COMPACT)
MCP_SCHEMA_MODE_HEADER = "X-MCP-Schema-Mode"

MCP_JSONRPC_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    400: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 请求错误"},
    401: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 认证失败"},
    403: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 访问被拒绝"},
    404: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 方法不存在"},
    409: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 请求冲突"},
    422: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 参数校验失败"},
    429: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 请求过于频繁"},
    500: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 内部错误"},
}


@dataclass(frozen=True, slots=True)
class _ResolvedMcpCaller:
    """
    结合请求认证主体与已验证 Streamable HTTP 会话推导出的完整调用方归因。

    :param auth_mode: 认证模式
    :param token_label: 全局 ``API_TOKEN_LABEL``
    :param key_id: 个人 MCP 密钥 UUID
    :param key_name: 个人 MCP 密钥名称
    :param user_id: 个人密钥关联的本地用户主键
    :param username: 个人密钥关联的本地用户名
    :param session_id: 服务端推导的稳定调用会话标识
    :param mcp_session_id: 已验证归属的 ``Mcp-Session-Id``
    :param client_id: 客户端通过 ``X-MCP-Client-Id`` 提供的标识
    :param client_name: ``initialize`` 阶段声明的客户端名称
    :param client_version: ``initialize`` 阶段声明的客户端版本
    :param client_ip: 直连客户端来源 IP
    :param user_agent: 清洗后的客户端 ``User-Agent``
    :param read_only: 本次主体是否处于只读模式
    """

    auth_mode: Literal["admin_integration", "user_key"]
    token_label: Optional[str]
    key_id: Optional[str]
    key_name: Optional[str]
    user_id: Optional[int]
    username: Optional[str]
    session_id: str
    mcp_session_id: Optional[str]
    client_id: Optional[str]
    client_name: Optional[str]
    client_version: Optional[str]
    client_ip: Optional[str]
    user_agent: Optional[str]
    read_only: bool


def _require_local_web_superuser(
    request: Request,
    current_user: Any = Depends(get_current_active_superuser),
) -> ApiPrincipal:
    """
    仅允许本地登录超级管理员检索 MCP 审计日志，拒绝全局 ``API_TOKEN``、个人 MCP 密钥与渠道令牌。

    :param request: 当前 HTTP 请求对象，用于拒绝通过 ``API_TOKEN`` 凭据访问审计查询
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


def _is_restricted_user_principal(principal: Optional[McpAccessPrincipal]) -> bool:
    """
    判断本次 MCP 调用是否属于非管理员或经过密钥降权（只读/分类子集）的个人密钥主体。
    """
    return principal is not None and principal.mode == "user_key" and not principal.is_admin


def _is_admin_read_only_principal(principal: Optional[McpAccessPrincipal]) -> bool:
    """
    判断本次全局 ``API_TOKEN`` 调用是否因配置开关或主体声明处于只读约束模式。

    :param principal: 当前 MCP 认证主体
    :return: 全局 ``API_TOKEN`` 处于只读模式时返回 True
    """
    if principal is None:
        return not is_mcp_api_token_write_enabled()
    return principal.mode == "admin_integration" and principal.effective_read_only


def _is_safe_read_api_operation(operation_id: str) -> bool:
    """
    判断单个 ``moviepilot_api`` 操作是否归类为安全只读（不含敏感读取或写操作）。

    :param operation_id: 业务 API 操作标识
    :return: 操作已登记且副作用为 ``ActionEffect.SAFE_READ`` 时返回 True
    """
    spec = resolve_api_operation(operation_id)
    return spec is not None and spec.effect is ActionEffect.SAFE_READ


def _build_tool_annotations(tool_name: str, principal: Optional[McpAccessPrincipal] = None) -> Dict[str, bool]:
    """
    为对外暴露的 MCP 工具生成符合规范的行为提示注解。

    :param tool_name: 对外暴露的工具名称
    :param principal: 当前 MCP 认证主体；只读主体下 ``moviepilot_api`` 声明为只读
    :return: 包含 ``readOnlyHint``、``destructiveHint``、``idempotentHint`` 与 ``openWorldHint`` 的字典
    """
    if tool_name == "moviepilot_api":
        if (principal is not None and principal.effective_read_only) or (
            principal is None and not is_mcp_api_token_write_enabled()
        ):
            return {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            }
        return {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        }
    if tool_name in _READ_ONLY_MCP_TOOLS:
        return {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    if tool_name in _DESTRUCTIVE_MCP_TOOLS:
        return {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        }
    return {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    }


def _is_operation_visible_for_principal(operation_id: str, principal: McpAccessPrincipal) -> bool:
    """
    判断单个 ``moviepilot_api`` 操作对受限个人 MCP 密钥是否可见。
    """
    if principal.read_only and not _is_safe_read_api_operation(operation_id):
        return False
    allowed, _reason = authorize_web_operation(False, principal.effective_permissions, operation_id)
    return allowed


def list_exposed_tools(principal: Optional[McpAccessPrincipal] = None) -> List[ToolDefinition]:
    """
    获取当前 MCP 主体可见的工具列表；受限个人密钥按实时网页权限与密钥只读/分类子集裁剪，
    关闭写权限开关的全局 ``API_TOKEN`` 仅保留只读诊断工具与 ``SAFE_READ`` 业务操作。

    :param principal: 当前 MCP 认证主体；为空时默认按管理员集成视图返回
    :return: 当前主体允许发现的工具定义列表
    """
    tools: List[ToolDefinition] = [
        tool
        for tool in moviepilot_tool_manager.list_tools()
        if tool.name not in MCP_HIDDEN_TOOLS
    ]
    if _is_restricted_user_principal(principal) and principal is not None and principal.user is not None:
        active_principal = principal

        def _is_allowed(op_id: str) -> bool:
            """
            判定单个业务 API 操作对当前受限主体是否可见。
            """
            return _is_operation_visible_for_principal(op_id, active_principal)

        scoped_tools: List[ToolDefinition] = []
        for tool in tools:
            if tool.name not in MCP_NON_ADMIN_ALLOWED_TOOLS:
                continue
            input_schema = (
                filter_api_schema_for_user(
                    tool.input_schema,
                    is_allowed=_is_allowed,
                )
                if tool.name == "moviepilot_api"
                else tool.input_schema
            )
            scoped_tools.append(
                ToolDefinition(
                    name=tool.name,
                    description=tool.description,
                    input_schema=input_schema,
                )
            )
        return scoped_tools

    if _is_admin_read_only_principal(principal):
        read_only_tools: List[ToolDefinition] = []
        for tool in tools:
            if tool.name == "moviepilot_api":
                read_only_tools.append(
                    ToolDefinition(
                        name=tool.name,
                        description=tool.description,
                        input_schema=filter_api_schema_for_user(
                            tool.input_schema,
                            is_allowed=_is_safe_read_api_operation,
                        ),
                    )
                )
            elif tool.name in _READ_ONLY_MCP_TOOLS:
                read_only_tools.append(tool)
        return read_only_tools

    return tools


def resolve_schema_mode(request: Request) -> str:
    """
    读取客户端的 schema 模式；未声明或取值不支持时保持默认 full。
    """
    raw = request.headers.get(MCP_SCHEMA_MODE_HEADER) or ""
    mode = raw.strip().lower()
    return mode if mode in MCP_SCHEMA_MODES else MCP_SCHEMA_MODE_FULL


def list_client_tools(
    schema_mode: str = MCP_SCHEMA_MODE_FULL,
    principal: Optional[McpAccessPrincipal] = None,
) -> List[ToolDefinition]:
    """
    按客户端 schema 模式与认证主体返回工具；compact 模式下投影超出客户端阈值的 schema。

    :param schema_mode: 客户端声明的 schema 模式，支持 ``full`` 与 ``compact``
    :param principal: 当前 MCP 认证主体；为空时默认按管理员集成视图返回
    :return: 适配当前客户端与身份的工具定义列表
    """
    tools = list_exposed_tools(principal)
    if schema_mode != MCP_SCHEMA_MODE_COMPACT:
        return tools

    client_tools: List[ToolDefinition] = []
    projected_names: List[str] = []
    for tool in tools:
        schema, projected = project_tool_schema(tool.input_schema)
        if not projected:
            client_tools.append(tool)
            continue
        projected_names.append(tool.name)
        client_tools.append(
            ToolDefinition(name=tool.name, description=tool.description, input_schema=schema)
        )
    if projected_names:
        logger.debug(f"MCP schema compact 投影：{', '.join(projected_names)}")
    return client_tools


def _resolve_mcp_caller(principal: Optional[McpAccessPrincipal]) -> _ResolvedMcpCaller:
    """
    汇总当前 MCP 认证主体与 Streamable HTTP 会话元数据，生成稳定的会话与调用方归因。

    :param principal: 当前请求通过认证建立的主体；为空时回退全局集成视图
    :return: 归一化后的调用方归因快照
    """
    if principal is None:
        token_label = get_api_token_label()
        return _ResolvedMcpCaller(
            auth_mode="admin_integration",
            token_label=token_label,
            key_id=None,
            key_name=None,
            user_id=None,
            username=None,
            session_id=resolve_mcp_session_id(
                mode="admin_integration",
                token_label=token_label,
            ),
            mcp_session_id=None,
            client_id=None,
            client_name=None,
            client_version=None,
            client_ip=None,
            user_agent=None,
            read_only=not is_mcp_api_token_write_enabled(),
        )

    session_record = (
        DEFAULT_MCP_SESSION_STORE.get(
            principal.mcp_session_id,
            principal_binding=principal.principal_binding,
        )
        if principal.mcp_session_id
        else None
    )
    token_label = (
        principal.token_label
        if principal.token_label is not None
        else (get_api_token_label() if principal.mode == "admin_integration" else None)
    )
    effective_client_id = principal.client_id or (session_record.client_id if session_record else None)
    session_id = resolve_mcp_session_id(
        mode=principal.mode,
        key_id=principal.key_id,
        client_id=principal.client_id,
        session_record=session_record,
        token_label=token_label,
    )
    return _ResolvedMcpCaller(
        auth_mode=principal.mode,
        token_label=token_label,
        key_id=principal.key_id,
        key_name=principal.key_name,
        user_id=principal.user.id if principal.user is not None else None,
        username=principal.user.name if principal.user is not None else None,
        session_id=session_id,
        mcp_session_id=session_record.mcp_session_id if session_record else None,
        client_id=effective_client_id,
        client_name=session_record.client_name if session_record else None,
        client_version=session_record.client_version if session_record else None,
        client_ip=principal.client_ip or (session_record.client_ip if session_record else None),
        user_agent=principal.user_agent or (session_record.user_agent if session_record else None),
        read_only=principal.effective_read_only,
    )


def _classify_mcp_call(
    tool_name: str,
    arguments: Mapping[str, Any],
) -> tuple[Optional[str], ActionEffect, bool]:
    """
    解析本次 MCP 工具调用对应的业务操作标识、策略副作用分类与写操作标记。

    :param tool_name: 请求调用的工具名称
    :param arguments: 工具调用参数字典
    :return: ``(operation_id, effect, is_write)`` 三元组
    """
    raw_operation = arguments.get("operation_id") if tool_name == "moviepilot_api" else None
    operation_id = str(raw_operation).strip() if isinstance(raw_operation, str) and raw_operation.strip() else None
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name=tool_name,
        arguments=arguments,
        requires_admin=False,
    )
    effect = ActionEffect.SAFE_READ if tool_name in _READ_ONLY_MCP_TOOLS else policy.effect
    is_write = tool_name not in _READ_ONLY_MCP_TOOLS and effect not in {
        ActionEffect.SAFE_READ,
        ActionEffect.SENSITIVE_READ,
    }
    return operation_id, effect, is_write


def _infer_tool_outcome(result_text: str) -> str:
    """
    从工具返回文本中识别标准执行结果状态，便于审计检索筛选。

    :param result_text: 格式化后的工具返回文本
    :return: 归一化后的结果状态（如 ``executed``、``denied_permission``、``failed``、``unknown``）
    """
    try:
        parsed = json.loads(result_text)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, Mapping):
        if parsed.get("error") == "permission_denied":
            return "denied_permission"
        raw_outcome = parsed.get("execution_outcome")
        if isinstance(raw_outcome, str) and raw_outcome in {
            "failed",
            "unknown",
            "pending",
            "rejected",
            "blocked",
        }:
            return raw_outcome
        if parsed.get("success") is False:
            return "failed"
    if '"permission_denied"' in result_text:
        return "denied_permission"
    return "executed"


async def _record_mcp_audit(
    principal: Optional[McpAccessPrincipal],
    caller: _ResolvedMcpCaller,
    *,
    invocation_id: str,
    transport: McpTransport,
    tool_name: str,
    arguments: Mapping[str, Any],
    operation_id: Optional[str],
    effect: ActionEffect,
    is_write: bool,
    outcome: str,
    duration_ms: int,
) -> None:
    """
    为全局 ``API_TOKEN`` 与个人 ``mpm_`` 密钥输出统一脱敏审计日志并持久化到 ``mcp_audit.jsonl``。

    绝不记录原始令牌明文或未脱敏参数；所有参数摘要均通过宿主脱敏器生成。

    :param principal: 当前 MCP 认证主体
    :param caller: 解析后的调用方归因信息
    :param invocation_id: 本次工具调用唯一标识
    :param transport: 入口传输形态（``jsonrpc`` 或 ``rest``）
    :param tool_name: 被调用工具名称
    :param arguments: 原始工具参数映射（仅以脱敏摘要形式输出）
    :param operation_id: ``moviepilot_api`` 的业务操作标识
    :param effect: 策略解析出的副作用类别
    :param is_write: 是否属于写操作或非只读副作用调用
    :param outcome: 归一化后的执行结果状态
    :param duration_ms: 工具执行耗时（毫秒）
    """
    input_summary = summarize_input(dict(arguments))
    entry = McpAuditEntry(
        timestamp=datetime.now(timezone.utc).isoformat(),
        invocation_id=invocation_id,
        auth_mode=caller.auth_mode,
        token_label=caller.token_label,
        key_id=caller.key_id,
        key_name=caller.key_name,
        user_id=caller.user_id,
        username=caller.username,
        session_id=caller.session_id,
        mcp_session_id=caller.mcp_session_id,
        client_id=caller.client_id,
        client_name=caller.client_name,
        client_version=caller.client_version,
        client_ip=caller.client_ip,
        user_agent=caller.user_agent,
        transport=transport,
        tool_name=tool_name,
        operation_id=operation_id,
        effect=effect.value,
        is_write=is_write,
        read_only=caller.read_only,
        outcome=outcome,
        duration_ms=max(0, int(duration_ms)),
        input_summary=input_summary,
    )
    if caller.auth_mode == "user_key":
        scopes_label = ",".join(principal.scopes) if principal and principal.scopes else "inherit"
        logger.info(
            f"MCP 个人密钥审计：key_id={caller.key_id or '-'}, key_name={caller.key_name or '-'}, "
            f"user_id={caller.user_id}, username={caller.username or '-'}, "
            f"session_id={caller.session_id}, client_id={caller.client_id or '-'}, "
            f"client_name={caller.client_name or '-'}, client_ip={caller.client_ip or '-'}, "
            f"ua={caller.user_agent or '-'}, transport={transport}, tool={tool_name}, "
            f"operation_id={operation_id or '-'}, is_write={is_write}, "
            f"read_only={caller.read_only}, scopes={scopes_label}, "
            f"outcome={outcome}, duration_ms={entry.duration_ms}, invocation_id={invocation_id}"
        )
    else:
        logger.info(
            f"MCP 全局令牌审计：token_label={caller.token_label or '-'}, "
            f"session_id={caller.session_id}, mcp_session_id={caller.mcp_session_id or '-'}, "
            f"client_id={caller.client_id or '-'}, client_name={caller.client_name or '-'}, "
            f"client_ip={caller.client_ip or '-'}, ua={caller.user_agent or '-'}, "
            f"transport={transport}, tool={tool_name}, operation_id={operation_id or '-'}, "
            f"effect={effect.value}, is_write={is_write}, read_only={caller.read_only}, "
            f"outcome={outcome}, duration_ms={entry.duration_ms}, "
            f"invocation_id={invocation_id}, input={input_summary}"
        )
    try:
        await run_agent_blocking("default", DEFAULT_MCP_AUDIT_STORE.append, entry)
    except Exception as error:
        logger.warning(f"异步保存 MCP 审计记录失败: error={type(error).__name__}")


def _build_caller_metadata(caller: _ResolvedMcpCaller, transport: McpTransport) -> Dict[str, Any]:
    """
    构造注入请求级 ``agent_context`` 的脱敏调用方元数据字典。

    :param caller: 解析后的调用方归因信息
    :param transport: 入口传输形态
    :return: 不含凭据的调用方元数据字典
    """
    return {
        "mcp_auth_mode": caller.auth_mode,
        "mcp_transport": transport,
        "mcp_token_label": caller.token_label,
        "mcp_client_id": caller.client_id,
        "mcp_client_name": caller.client_name,
        "mcp_client_ip": caller.client_ip,
        "mcp_session_id": caller.mcp_session_id,
    }


def _check_admin_read_only_denial(
    principal: Optional[McpAccessPrincipal],
    tool_name: str,
    arguments: Mapping[str, Any],
    operation_id: Optional[str],
) -> Optional[str]:
    """
    当全局 ``API_TOKEN`` 处于 MCP 只读模式时，校验目标工具与操作是否被禁止。

    :param principal: 当前 MCP 认证主体
    :param tool_name: 请求调用的工具名称
    :param arguments: 工具调用参数字典
    :param operation_id: ``moviepilot_api`` 的业务操作标识
    :return: 禁止执行时返回明确错误说明；允许执行返回 None
    """
    if not _is_admin_read_only_principal(principal):
        return None
    if tool_name in _READ_ONLY_MCP_TOOLS:
        return None
    if tool_name != "moviepilot_api":
        return f"全局 API_TOKEN 当前在 MCP 入口已禁用写操作，禁止调用工具 '{tool_name}'"
    if not operation_id or not _is_safe_read_api_operation(operation_id):
        return (
            f"全局 API_TOKEN 当前在 MCP 入口已禁用写操作和敏感读取，"
            f"禁止执行操作 '{operation_id or 'unknown'}'"
        )
    if requests_system_setting_secrets(arguments):
        return (
            f"全局 API_TOKEN 当前在 MCP 入口已禁用敏感读取，"
            f"禁止在操作 '{operation_id}' 中启用 show_secrets"
        )
    return None


async def _execute_mcp_tool(
    tool_name: str,
    arguments: Dict[str, Any],
    principal: Optional[McpAccessPrincipal] = None,
    *,
    transport: McpTransport = "jsonrpc",
) -> str:
    """
    按当前 MCP 主体身份、只读开关与权限边界分派一次工具执行，并记录完整脱敏审计与写回执。

    :param tool_name: 请求调用的工具名称
    :param arguments: 工具参数字典
    :param principal: 当前 MCP 认证主体；为空时沿用全局管理员集成路径
    :param transport: 入口传输形态（``jsonrpc`` 或 ``rest``）
    :return: 格式化后的工具结果文本
    :raises ValueError: 工具对当前主体不可见或被只读开关拒绝
    """
    safe_arguments: Dict[str, Any] = arguments if isinstance(arguments, dict) else {}
    caller = _resolve_mcp_caller(principal)
    invocation_id = uuid.uuid4().hex
    operation_id, effect, is_write = _classify_mcp_call(tool_name, safe_arguments)
    started_at = time.monotonic()

    if tool_name in MCP_HIDDEN_TOOLS:
        await _record_mcp_audit(
            principal,
            caller,
            invocation_id=invocation_id,
            transport=transport,
            tool_name=tool_name,
            arguments=safe_arguments,
            operation_id=operation_id,
            effect=effect,
            is_write=is_write,
            outcome="denied_hidden",
            duration_ms=int((time.monotonic() - started_at) * 1000),
        )
        raise ValueError(f"工具 '{tool_name}' 未找到")

    if _is_restricted_user_principal(principal) and tool_name not in MCP_NON_ADMIN_ALLOWED_TOOLS:
        await _record_mcp_audit(
            principal,
            caller,
            invocation_id=invocation_id,
            transport=transport,
            tool_name=tool_name,
            arguments=safe_arguments,
            operation_id=operation_id,
            effect=effect,
            is_write=is_write,
            outcome="denied_scope",
            duration_ms=int((time.monotonic() - started_at) * 1000),
        )
        raise ValueError(f"工具 '{tool_name}' 未找到")

    read_only_error = _check_admin_read_only_denial(principal, tool_name, safe_arguments, operation_id)
    if read_only_error is not None:
        await _record_mcp_audit(
            principal,
            caller,
            invocation_id=invocation_id,
            transport=transport,
            tool_name=tool_name,
            arguments=safe_arguments,
            operation_id=operation_id,
            effect=effect,
            is_write=is_write,
            outcome="denied_read_only",
            duration_ms=int((time.monotonic() - started_at) * 1000),
        )
        raise ValueError(read_only_error)

    caller_metadata = _build_caller_metadata(caller, transport)
    try:
        if (
            principal is not None
            and principal.mode == "user_key"
            and principal.user is not None
            and principal.key_id is not None
            and tool_name == "moviepilot_api"
        ):
            result_text = await moviepilot_tool_manager.call_user_api_tool(
                user_id=principal.user.id,
                username=principal.user.name,
                owner=principal.user.notification_identity,
                is_admin=principal.is_admin,
                permissions=principal.effective_permissions,
                key_id=principal.key_id,
                arguments=safe_arguments,
                read_only=principal.read_only,
                scopes=principal.scopes,
                invocation_id=invocation_id,
                caller_metadata=caller_metadata,
                record_invocation=True,
            )
        else:
            if caller.auth_mode == "user_key" and caller.user_id is not None:
                call_user_id = str(caller.user_id)
                call_source = "mcp_user"
            else:
                label_slug = stable_session_slug(caller.token_label, max_length=32)
                call_user_id = f"api_token:{label_slug}" if label_slug else "api_token"
                call_source = "api"
            result_text = await moviepilot_tool_manager.call_tool(
                tool_name,
                safe_arguments,
                session_id=caller.session_id,
                user_id=call_user_id,
                source=call_source,
                invocation_id=invocation_id,
                caller_metadata=caller_metadata,
                record_invocation=True,
            )
    except Exception:
        await _record_mcp_audit(
            principal,
            caller,
            invocation_id=invocation_id,
            transport=transport,
            tool_name=tool_name,
            arguments=safe_arguments,
            operation_id=operation_id,
            effect=effect,
            is_write=is_write,
            outcome="failed",
            duration_ms=int((time.monotonic() - started_at) * 1000),
        )
        raise

    outcome = _infer_tool_outcome(result_text)
    await _record_mcp_audit(
        principal,
        caller,
        invocation_id=invocation_id,
        transport=transport,
        tool_name=tool_name,
        arguments=safe_arguments,
        operation_id=operation_id,
        effect=effect,
        is_write=is_write,
        outcome=outcome,
        duration_ms=int((time.monotonic() - started_at) * 1000),
    )
    return result_text


def create_jsonrpc_response(request_id: Union[str, int, None], result: Any) -> Dict[str, Any]:
    """
    创建 JSON-RPC 成功响应
    """
    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    return response


def create_jsonrpc_error(
    request_id: Union[str, int, None], code: int, message: str, data: Any = None
) -> Dict[str, Any]:
    """
    创建 JSON-RPC 错误响应
    """
    error_detail: Dict[str, object] = {"code": code, "message": message}
    error = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": error_detail,
    }
    if data is not None:
        error_detail["data"] = data
    return error


def _create_mcp_session_for_initialize(
    params: Mapping[str, Any],
    principal: Optional[McpAccessPrincipal],
) -> Optional[McpSessionRecord]:
    """
    在 ``initialize`` 握手时为已认证主体签发并登记 ``Mcp-Session-Id``。

    :param params: ``initialize`` 请求参数
    :param principal: 当前 MCP 认证主体
    :return: 新建会话记录；缺少认证主体时返回 None
    """
    if principal is None:
        return None
    raw_client_info = params.get("clientInfo")
    client_info = raw_client_info if isinstance(raw_client_info, Mapping) else {}
    return DEFAULT_MCP_SESSION_STORE.create(
        principal_binding=principal.principal_binding,
        client_name=client_info.get("name") if isinstance(client_info.get("name"), str) else None,
        client_version=client_info.get("version") if isinstance(client_info.get("version"), str) else None,
        client_id=principal.client_id,
        token_label=principal.token_label,
        client_ip=principal.client_ip,
        user_agent=principal.user_agent,
    )


async def _dispatch_jsonrpc_method(
    method: Any,
    params: Dict[str, Any],
    request_id: Union[str, int, None],
    schema_mode: str = MCP_SCHEMA_MODE_FULL,
    principal: Optional[McpAccessPrincipal] = None,
) -> Union[JSONResponse, Response]:
    """
    分派一个已经通过基础格式校验的 MCP JSON-RPC 方法。
    """
    if method == "initialize":
        session_record = _create_mcp_session_for_initialize(params, principal)
        result = await handle_initialize(params, principal=principal, session_record=session_record)
        headers = {MCP_SESSION_ID_HEADER: session_record.mcp_session_id} if session_record else None
        return JSONResponse(content=create_jsonrpc_response(request_id, result), headers=headers)
    if method == "notifications/initialized":
        if request_id is None:
            return Response(status_code=204)
        return JSONResponse(
            status_code=400,
            content=create_jsonrpc_error(request_id, -32600, "initialized must be a notification"),
        )
    if method == "tools/list":
        result = await handle_tools_list(schema_mode, principal=principal)
        return JSONResponse(content=create_jsonrpc_response(request_id, result))
    if method == "tools/call":
        result = await handle_tools_call(params, principal=principal)
        return JSONResponse(content=create_jsonrpc_response(request_id, result))
    if method == "ping":
        return JSONResponse(content=create_jsonrpc_response(request_id, {}))
    return JSONResponse(content=create_jsonrpc_error(request_id, -32601, f"Method not found: {method}"))


@router.post(
    "",
    summary="MCP JSON-RPC 端点",
    response_model=_SchemaMcpJsonRpcResponse,
    openapi_extra={
        RAW_RESPONSE_OPENAPI_KEY: True,
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _SchemaMCP_JSONRPC_REQUEST_SCHEMA}},
        },
    },
    responses={
        **MCP_JSONRPC_ERROR_RESPONSES,
        204: {"description": "JSON-RPC 通知已接收"},
    },
)
async def mcp_jsonrpc(
    request: Request,
    principal: Annotated[Optional[McpAccessPrincipal], Depends(verify_mcp_access)] = None,
) -> Union[JSONResponse, Response]:
    """
    MCP 标准 JSON-RPC 2.0 端点

    处理所有 MCP 协议消息（初始化、工具列表、工具调用等）
    """
    try:
        body = await request.json()
    except Exception as e:
        logger.error(f"解析请求体失败: {e}")
        return JSONResponse(
            status_code=400,
            content=create_jsonrpc_error(None, -32700, "Parse error", str(e)),
        )

    # 验证 JSON-RPC 格式
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return JSONResponse(
            status_code=400,
            content=create_jsonrpc_error(
                body.get("id") if isinstance(body, dict) else None, -32600, "Invalid Request"
            ),
        )

    method = body.get("method")
    params = body.get("params", {})
    request_id = body.get("id")

    try:
        return await _dispatch_jsonrpc_method(
            method,
            params,
            request_id,
            schema_mode=resolve_schema_mode(request),
            principal=principal,
        )

    except ValueError as e:
        logger.warning(f"MCP 请求参数错误: {e}")
        return JSONResponse(
            status_code=400,
            content=create_jsonrpc_error(request_id, -32602, "Invalid params", str(e)),
        )
    except Exception as e:
        logger.error(f"处理 MCP 请求失败: {e}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content=create_jsonrpc_error(request_id, -32603, "Internal error", str(e)),
        )


async def handle_initialize(
    params: Dict[str, Any],
    principal: Optional[McpAccessPrincipal] = None,
    session_record: Optional[McpSessionRecord] = None,
) -> Dict[str, Any]:
    """
    处理初始化请求并记录清洗后的客户端身份与会话信息。

    :param params: JSON-RPC ``initialize`` 参数
    :param principal: 当前 MCP 认证主体
    :param session_record: 服务端新签发的 Streamable HTTP 会话记录
    :return: MCP 协议初始化响应载荷
    """
    protocol_version = params.get("protocolVersion")
    raw_client_info = params.get("clientInfo")
    client_info = raw_client_info if isinstance(raw_client_info, Mapping) else {}
    client_name = sanitize_mcp_label(
        client_info.get("name") if isinstance(client_info.get("name"), str) else None
    )
    client_version = sanitize_mcp_label(
        client_info.get("version") if isinstance(client_info.get("version"), str) else None,
        max_length=32,
    )

    logger.info(
        f"MCP 初始化请求: 客户端={client_name or '-'}, 版本={client_version or '-'}, "
        f"协议版本={protocol_version}, auth_mode={principal.mode if principal else '-'}, "
        f"token_label={(principal.token_label if principal else None) or '-'}, "
        f"client_id={(principal.client_id if principal else None) or '-'}, "
        f"client_ip={(principal.client_ip if principal else None) or '-'}, "
        f"ua={(principal.user_agent if principal else None) or '-'}, "
        f"mcp_session_id={(session_record.mcp_session_id if session_record else None) or '-'}"
    )

    # 版本协商：选择客户端和服务器都支持的版本
    negotiated_version = MCP_PROTOCOL_VERSION
    if protocol_version in MCP_PROTOCOL_VERSIONS:
        # 客户端版本在支持列表中，使用客户端版本
        negotiated_version = protocol_version
        logger.info(f"使用客户端协议版本: {negotiated_version}")
    else:
        # 客户端版本不支持，使用服务器默认版本
        logger.warning(f"协议版本不匹配: 客户端={protocol_version}, 使用服务器版本={negotiated_version}")

    return {
        "protocolVersion": negotiated_version,
        "capabilities": {
            "tools": {
                # 暂不支持工具列表变更通知
                "listChanged": False
            },
            "logging": {},
        },
        "serverInfo": {
            "name": "MoviePilot",
            "version": get_app_version(),
            "description": "MoviePilot MCP Server - 电影自动化管理工具",
        },
        "instructions": "MoviePilot MCP 服务器，提供媒体管理、订阅、下载等工具。",
    }


async def handle_tools_list(
    schema_mode: str = MCP_SCHEMA_MODE_FULL,
    principal: Optional[McpAccessPrincipal] = None,
) -> Dict[str, Any]:
    """
    处理工具列表请求（默认完整合同；compact 模式按客户端预算投影；个人密钥按实时权限裁剪）
    """
    tools = list_client_tools(schema_mode, principal=principal)

    # 转换为 MCP 工具格式并附带行为提示注解
    mcp_tools = []
    for tool in tools:
        mcp_tool = {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.input_schema,
            "annotations": _build_tool_annotations(tool.name, principal),
        }
        mcp_tools.append(mcp_tool)

    return {"tools": mcp_tools}


async def handle_tools_call(
    params: Dict[str, Any],
    principal: Optional[McpAccessPrincipal] = None,
) -> Dict[str, Any]:
    """
    处理工具调用请求
    """
    tool_name = params.get("name")
    arguments = params.get("arguments", {})

    if not tool_name:
        raise ValueError("Missing tool name")

    try:
        result_text = await _execute_mcp_tool(tool_name, arguments, principal=principal)
        return {"content": [{"type": "text", "text": result_text}]}
    except Exception as e:
        logger.error(f"工具调用失败: {tool_name}, 错误: {e}", exc_info=True)
        return {
            "content": [{"type": "text", "text": f"错误: {str(e)}"}],
            "isError": True,
        }


@router.delete(
    "",
    summary="终止 MCP 会话",
    status_code=204,
    response_class=Response,
    response_model=None,
    responses={
        **MCP_JSONRPC_ERROR_RESPONSES,
        204: {"description": "MCP 会话已终止"},
    },
)
async def delete_mcp_session(
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> Union[JSONResponse, Response]:
    """
    终止 MCP 会话，清理当前主体绑定的 ``Mcp-Session-Id`` 缓存（无状态模式下同样返回 204）。
    """
    if principal.mcp_session_id:
        DEFAULT_MCP_SESSION_STORE.delete(
            principal.mcp_session_id,
            principal_binding=principal.principal_binding,
        )
    return Response(status_code=204)


@router.get(
    "/audit",
    summary="检索 MCP 调用审计日志",
    response_model=_SchemaResponse[_SchemaMcpAuditListData],
)
def list_mcp_audit_logs(
    response: Response,
    _current_user: ApiPrincipal = Depends(_require_local_web_superuser),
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
        entries, has_more = DEFAULT_MCP_AUDIT_STORE.query(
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


# HTTP 工具管理端点
@router.get(
    "/tools",
    summary="列出所有可用工具",
    response_model=List[_SchemaMcpToolInfo],
)
async def list_tools(
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    获取当前主体可用的工具列表

    返回每个工具的名称、描述、行为注解和参数定义
    """
    try:
        # 获取当前主体可见的工具定义
        tools = list_exposed_tools(principal)

        # 转换为字典格式
        tools_list = []
        for tool in tools:
            tool_dict = {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
                "annotations": _build_tool_annotations(tool.name, principal),
            }
            tools_list.append(tool_dict)

        return tools_list
    except Exception as e:
        logger.error(f"获取工具列表失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"获取工具列表失败: {str(e)}")


@router.post(
    "/tools/call",
    summary="调用工具",
    response_model=_SchemaResponse[_SchemaToolCallData],
)
async def call_tool(
    request: _SchemaToolCallRequest,
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> Any:
    """
    调用对当前主体开放的指定工具。

    :param request: 工具名称和对应参数
    :param principal: 已通过 MCP 认证的调用主体
    :return: 工具执行结果；工具不可见、不存在或执行异常时返回失败响应
    """
    try:
        result_text = await _execute_mcp_tool(
            request.tool_name,
            request.arguments,
            principal=principal,
            transport="rest",
        )

        return _SchemaResponse(
            success=True,
            data=_SchemaToolCallData(result=result_text),
        )
    except ValueError as e:
        logger.warning(f"REST MCP 工具调用被拒绝: tool={request.tool_name}, error={e}")
        return _SchemaResponse(success=False, message=str(e))
    except Exception as e:
        logger.error(f"调用工具 {request.tool_name} 失败: {e}", exc_info=True)
        return _SchemaResponse(success=False, message="调用工具失败")


@router.get(
    "/tools/{tool_name}",
    summary="获取工具详情",
    response_model=_SchemaMcpToolInfo,
)
async def get_tool_info(
    tool_name: str,
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> Any:
    """
    获取对当前主体开放工具的详细信息。

    :param tool_name: 工具登记名称
    :param principal: 已验证的 MCP 调用主体
    :return: 工具名称、中文描述、行为注解和输入 Schema
    :raises HTTPException: 工具不存在或无权查看时为 404，读取失败时为 500
    """
    try:
        # 获取当前主体可见工具
        tools = list_exposed_tools(principal)

        # 查找指定工具
        for tool in tools:
            if tool.name == tool_name:
                return {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.input_schema,
                    "annotations": _build_tool_annotations(tool.name, principal),
                }

        raise HTTPException(status_code=404, detail=f"工具 '{tool_name}' 未找到")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取工具信息失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"获取工具信息失败: {str(e)}")


@router.get(
    "/tools/{tool_name}/schema",
    summary="获取工具参数Schema",
    response_model=_SchemaMcpJsonSchema,
)
async def get_tool_schema(
    tool_name: str,
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> Any:
    """
    读取对当前主体开放工具的输入 JSON Schema。

    :param tool_name: 工具登记名称
    :param principal: 已验证的 MCP 调用主体
    :return: 工具输入 Schema
    :raises HTTPException: 工具不存在或无权查看时为 404，读取失败时为 500
    """
    try:
        # 获取当前主体可见工具
        tools = list_exposed_tools(principal)

        # 查找指定工具
        for tool in tools:
            if tool.name == tool_name:
                return tool.input_schema

        raise HTTPException(status_code=404, detail=f"工具 '{tool_name}' 未找到")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取工具Schema失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"获取工具Schema失败: {str(e)}")
