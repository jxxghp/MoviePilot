"""
纯 MCP 服务的协议处理与 MoviePilot API 调度入口。

该服务只提供标准 MCP 工具发现和调用，不创建 Agent 会话，也不加载 LLM、LangChain
或工具工厂。所有业务能力通过固定 operation 注册表转发到宿主 REST API。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.application.mcpapi import ApiOperationSpec, list_api_operation_ids, resolve_api_operation
from app.application.mcparguments import canonical_api_arguments
from app.application.mcpexecutor import McpApiExecutionError, McpApiExecutor
from app.application.mcppolicy import ActionEffect, ResultSensitivity
from app.application.security.mcpaudit import is_mcp_api_token_write_enabled
from app.application.security.token import create_access_token
from app.domain.authorization import authorize_web_operation
from app.runtime.version import get_app_version

MCP_SESSION_ID_HEADER = "Mcp-Session-Id"
MCP_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2024-11-05")
MCP_PROTOCOL_VERSION = MCP_PROTOCOL_VERSIONS[0]
MCP_TOOL_NAME = "moviepilot_api"


class McpProtocolError(ValueError):
    """带有 JSON-RPC 错误码的协议或参数错误。"""

    def __init__(self, code: int, message: str) -> None:
        """
        保存客户端可识别的稳定错误码和消息。

        :param code: JSON-RPC 标准或 MCP 约定错误码
        :param message: 不包含凭据和内部堆栈的公开错误消息
        """
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class McpResponse:
    """一次 MCP 请求的 JSON-RPC 响应及可选会话头。"""

    payload: dict[str, Any] | None
    session_id: str | None = None


@lru_cache(maxsize=1)
def load_api_schema() -> dict[str, Any]:
    """
    读取与 operation 注册表同步生成的 MCP 输入 Schema。

    :return: ``moviepilot_api`` 工具的完整 JSON Schema 副本
    :raises ValueError: 资源文件不是 JSON 对象
    """
    path = Path(__file__).with_name("resources") / "mcp_api_schema.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("MCP API Schema 必须是 JSON 对象")
    return _filter_api_schema(payload, set(list_api_operation_ids()).__contains__)


def _filter_api_schema(
    schema: dict[str, Any],
    is_allowed: Callable[[str], bool],
) -> dict[str, Any]:
    """按 v3 的发现合同同步裁剪分支和 operation 枚举，保留共享定义。"""
    branches = [
        branch for branch in schema["oneOf"]
        if is_allowed(branch["properties"]["operation_id"]["const"])
    ]
    operations = [branch["properties"]["operation_id"]["const"] for branch in branches]
    properties = dict(schema["properties"])
    properties["operation_id"] = {**properties["operation_id"], "enum": operations}
    if not branches:
        # JSON Schema 不接受空 oneOf 或空枚举；无权限时用恒假约束拒绝任何输入。
        properties["operation_id"] = {"type": "string", "not": {"type": "string"}}
        projected = {key: value for key, value in schema.items() if key != "oneOf"}
        return {**projected, "properties": properties}
    return {**schema, "properties": properties, "oneOf": branches}


class McpService:
    """处理单个 MCP JSON-RPC 请求并调用 MoviePilot REST API。"""

    def __init__(self, executor: McpApiExecutor) -> None:
        """
        初始化无状态 MCP 服务。

        :param executor: 入口装配的宿主 API 执行器
        """
        self._executor = executor

    async def handle(
        self,
        payload: Any,
        *,
        session_id: str | None = None,
        principal: Any = None,
    ) -> McpResponse:
        """
        处理一个 JSON-RPC 请求或通知。

        :param payload: 客户端提交的 JSON 值
        :param session_id: 请求头携带的 MCP 会话标识
        :param principal: 已完成认证的全局或个人 MCP 调用主体
        :return: JSON-RPC 响应和可能新建的会话标识
        """
        request_id = payload.get("id") if isinstance(payload, dict) else None
        if type(request_id) not in (type(None), int, str):
            return McpResponse(self._error(None, -32600, "Invalid Request"))
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return McpResponse(self._error(request_id, -32600, "Invalid Request"))
        method = payload.get("method")
        if not isinstance(method, str) or not method:
            return McpResponse(self._error(request_id, -32600, "Invalid Request"))
        if method == "notifications/initialized":
            if request_id is not None:
                return McpResponse(self._error(request_id, -32600, "initialized must be a notification"))
            return McpResponse(None)
        if "id" not in payload:
            # 仅处理无副作用的通知，工具调用必须有可关联的请求标识。
            return McpResponse(None)
        try:
            response = await self._dispatch(
                method, payload.get("params", {}), session_id=session_id, principal=principal
            )
            return McpResponse(
                self._success(request_id, response.payload),
                response.session_id,
            )
        except McpProtocolError as error:
            return McpResponse(self._error(request_id, error.code, error.message), session_id)
        except Exception:
            return McpResponse(self._error(request_id, -32603, "Internal MCP error"), session_id)

    async def _dispatch(
        self,
        method: str,
        params: Any,
        *,
        session_id: str | None,
        principal: Any,
    ) -> McpResponse:
        """
        分派 MCP 初始化、发现、调用和心跳方法。

        :param method: JSON-RPC 方法名
        :param params: 方法参数
        :param session_id: 已有会话标识
        :return: 方法结果和可选新会话标识
        :raises McpProtocolError: 方法或参数不符合 MCP 合同
        """
        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            protocol_version = requested if requested in MCP_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSION
            new_session_id = f"mcp_{uuid.uuid4().hex}"
            return McpResponse(
                {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {"listChanged": False}, "logging": {}},
                    "serverInfo": {"name": "MoviePilot", "version": get_app_version()},
                    "instructions": "MoviePilot MCP 服务器，提供媒体管理、订阅、下载等工具。",
                },
                new_session_id,
            )
        if method == "ping":
            return McpResponse({}, session_id)
        if method == "tools/list":
            return McpResponse({"tools": [self._tool_definition(principal)]}, session_id)
        if method == "tools/call":
            return McpResponse(await self._call_tool(params, principal=principal), session_id)
        raise McpProtocolError(-32601, f"Method not found: {method}")

    @staticmethod
    def _tool_definition(principal: Any) -> dict[str, Any]:
        """
        构造 MCP 工具发现结果。

        :return: 唯一的 MoviePilot API 工具定义
        """
        read_only = _is_read_only(principal)
        schema = load_api_schema()
        if read_only or (principal is not None and not principal.is_admin):
            schema = _filter_api_schema(
                schema, lambda operation_id: _authorize_operation(principal, operation_id)[0]
            )
        return {
            "name": MCP_TOOL_NAME,
            "description": "通过固定 operation 调用 MoviePilot 自身 REST API。",
            "inputSchema": schema,
            "annotations": {
                "readOnlyHint": read_only,
                "destructiveHint": not read_only,
                "idempotentHint": read_only,
                "openWorldHint": True,
            },
        }

    async def _call_tool(self, params: Any, *, principal: Any) -> dict[str, Any]:
        """
        校验并执行 ``moviepilot_api`` 工具调用。

        :param params: MCP tools/call 参数
        :param principal: 已认证的 MCP 主体及个人密钥权限交集
        :return: MCP 工具结果内容
        :raises McpProtocolError: 工具名或参数合同无效
        """
        if not isinstance(params, dict) or params.get("name") != MCP_TOOL_NAME:
            raise McpProtocolError(-32602, "Only moviepilot_api is available")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise McpProtocolError(-32602, "Tool arguments must be an object")
        try:
            normalized = canonical_api_arguments(arguments, load_api_schema())
        except (TypeError, ValueError) as error:
            raise McpProtocolError(-32602, str(error) or "Invalid API arguments") from error
        operation_id = str(normalized["operation_id"])
        allowed, reason = _authorize_operation(principal, operation_id, normalized)
        if not allowed:
            raise McpProtocolError(-32003, reason)
        bearer_token = None
        user = getattr(principal, "user", None)
        if user is not None:
            # 标记个人密钥的显式降权，让 REST 身份复核接受收窄后的管理员位。
            bearer_token = create_access_token(
                userid=user.id,
                username=user.name,
                super_user=principal.is_admin,
                expires_delta=timedelta(minutes=1),
                mcp_key_scoped=True,
            )
        try:
            result_text = await self._executor.execute(
                operation_id,
                path_params=normalized.get("path_params"),
                query=normalized.get("query"),
                body=normalized.get("body"),
                bearer_token=bearer_token,
            )
        except McpApiExecutionError as error:
            return {
                "content": [{"type": "text", "text": json.dumps({"success": False, "error": str(error)}, ensure_ascii=False)}],
                "isError": True,
            }
        result = json.loads(result_text)
        if operation_id in {"site.list", "site.searchable"} and (
            _is_read_only(principal) or (principal is not None and not principal.is_admin)
        ):
            result_text = _redact_site_result(result)
        failed = isinstance(result, dict) and result.get("success") is False
        return {"content": [{"type": "text", "text": result_text}], "isError": failed}

    @staticmethod
    def _success(request_id: str | int | None, result: dict[str, Any] | None) -> dict[str, Any]:
        """
        构造 JSON-RPC 成功响应。
        """
        return {"jsonrpc": "2.0", "id": request_id, "result": result or {}}

    @staticmethod
    def _error(request_id: str | int | None, code: int, message: str) -> dict[str, Any]:
        """
        构造 JSON-RPC 错误响应。
        """
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _is_read_only(principal: Any) -> bool:
    """以认证主体的实时状态判断写操作是否可用。"""
    return (
        principal.effective_read_only if principal is not None
        else not is_mcp_api_token_write_enabled()
    )


def _is_safe_read(spec: ApiOperationSpec) -> bool:
    """
    判断操作是否属于全局只读开关允许的普通安全读取。

    私有或密钥级结果即使没有业务副作用，也需要写开关打开后才能通过全局集成凭据访问。

    :param spec: 已解析的 API operation 描述
    :return: 仅普通安全读取返回 True
    """
    return (
        spec.effect is ActionEffect.SAFE_READ
        and spec.result_sensitivity is ResultSensitivity.NORMAL
    )


def _authorize_operation(
    principal: Any,
    operation_id: str,
    arguments: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """
    发现和执行复用同一权限判定，执行时同时检查订阅媒体类型。

    :param principal: 已认证的 MCP 主体及密钥有效权限
    :param operation_id: 固定业务操作标识
    :param arguments: 执行阶段的规范参数，发现阶段为空
    :return: 是否允许执行及拒绝原因
    """
    spec = resolve_api_operation(operation_id)
    if spec is None:
        return False, "Unknown API operation"
    if _is_read_only(principal) and not _is_safe_read(spec):
        return False, f"MCP key is read-only: {operation_id}"
    if principal is None or principal.is_admin:
        return True, ""
    media_type = None
    if arguments and operation_id in {"subscription.add", "subscription.update"}:
        body = arguments.get("body") or {}
        media_type = body.get("type") or body.get("mtype")
    return authorize_web_operation(
        False, principal.effective_permissions, operation_id, media_type=media_type
    )


def _redact_site_result(result: Any) -> str:
    """受限密钥沿用普通用户的站点凭据可见范围。"""
    sites = result.get("data") if isinstance(result, dict) else result
    if isinstance(sites, list):
        for site in sites:
            if isinstance(site, dict):
                for field in ("rss", "cookie", "apikey", "token"):
                    site.pop(field, None)
    return json.dumps(result, ensure_ascii=False)


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "MCP_SESSION_ID_HEADER",
    "MCP_TOOL_NAME",
    "McpProtocolError",
    "McpResponse",
    "McpService",
    "load_api_schema",
]
