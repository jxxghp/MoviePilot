"""
纯 MCP 服务的协议处理与 MoviePilot API 调度入口。

该服务只提供标准 MCP 工具发现和调用，不创建 Agent 会话，也不加载 LLM、LangChain
或工具工厂。所有业务能力通过固定 operation 注册表转发到宿主 REST API。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.application.mcpapi import list_api_operation_ids, resolve_api_operation
from app.application.mcparguments import canonical_api_arguments
from app.application.mcpexecutor import McpApiExecutionError, McpApiExecutor
from app.application.mcppolicy import ActionEffect, ResultSensitivity
from app.application.security.token import create_access_token
from app.domain.authorization import authorize_web_operation
from app.runtime.settings import get_runtime_setting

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
    supported_ids = set(list_api_operation_ids())
    branches = payload.get("oneOf")
    if isinstance(branches, list):
        payload["oneOf"] = [
            branch
            for branch in branches
            if isinstance(branch, dict)
            and branch.get("properties", {}).get("operation_id", {}).get("const") in supported_ids
        ]
    return payload


class McpService:
    """处理单个 MCP JSON-RPC 请求并调用 MoviePilot REST API。"""

    def __init__(self, executor: McpApiExecutor | None = None) -> None:
        """
        初始化无状态 MCP 服务。

        :param executor: 可选 API 执行器，测试可注入不访问网络的替身
        """
        self._executor = executor or McpApiExecutor()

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
        request_id: str | int | None = None
        is_notification = not isinstance(payload, dict) or "id" not in payload
        try:
            if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
                raise McpProtocolError(-32600, "Invalid JSON-RPC request")
            request_id = payload.get("id")
            method = payload.get("method")
            if not isinstance(method, str) or not method:
                raise McpProtocolError(-32600, "JSON-RPC method is required")
            params = payload.get("params")
            response = await self._dispatch(method, params, session_id=session_id, principal=principal)
            if is_notification:
                return McpResponse(None, response.session_id)
            return McpResponse(
                self._success(request_id, response.payload),
                response.session_id,
            )
        except McpProtocolError as error:
            if is_notification:
                return McpResponse(None, session_id)
            return McpResponse(self._error(request_id, error.code, error.message), session_id)
        except Exception:
            if is_notification:
                return McpResponse(None, session_id)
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
            new_session_id = session_id or f"mcp_{uuid.uuid4().hex}"
            return McpResponse(
                {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "MoviePilot Lite", "version": "1.0"},
                },
                new_session_id,
            )
        if method == "notifications/initialized":
            return McpResponse({}, session_id)
        if method == "ping":
            return McpResponse({}, session_id)
        if method == "tools/list":
            return McpResponse({"tools": [self._tool_definition()]}, session_id)
        if method == "tools/call":
            return McpResponse(await self._call_tool(params, principal=principal), session_id)
        raise McpProtocolError(-32601, f"Method not found: {method}")

    @staticmethod
    def _tool_definition() -> dict[str, Any]:
        """
        构造 MCP 工具发现结果。

        :return: 唯一的 MoviePilot API 工具定义
        """
        return {
            "name": MCP_TOOL_NAME,
            "description": "通过固定 operation 调用 MoviePilot 自身 REST API。",
            "inputSchema": load_api_schema(),
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": True,
            },
        }

    async def _call_tool(self, params: Any, *, principal: Any) -> dict[str, Any]:
        """
        校验并执行 ``moviepilot_api`` 工具调用。

        :param params: MCP tools/call 参数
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
        spec = resolve_api_operation(operation_id)
        if spec is None:
            raise McpProtocolError(-32602, f"Unknown API operation: {operation_id}")
        is_personal_key = principal is not None and getattr(principal, "mode", None) == "user_key"
        safe_read = _is_safe_read(spec)
        if not is_personal_key and not _is_write_enabled() and not safe_read:
            raise McpProtocolError(-32003, f"MCP write operations are disabled: {operation_id}")
        if is_personal_key:
            if getattr(principal, "effective_read_only", False) and not safe_read:
                raise McpProtocolError(-32003, f"Personal MCP key is read-only: {operation_id}")
            allowed, reason = authorize_web_operation(
                bool(getattr(principal, "is_admin", False)),
                getattr(principal, "effective_permissions", {}),
                operation_id,
            )
            if not allowed:
                raise McpProtocolError(-32003, reason or f"Permission denied: {operation_id}")
        bearer_token = None
        user = getattr(principal, "user", None)
        if user is not None:
            bearer_token = create_access_token(
                userid=user.id,
                username=user.name,
                super_user=bool(getattr(principal, "is_admin", False)),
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
        return {"content": [{"type": "text", "text": result_text}], "isError": False}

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


def _is_write_enabled() -> bool:
    """
    读取 MCP 全局 API_TOKEN 写操作开关，默认保持兼容地开启。

    :return: 允许写入和敏感读取时返回 True
    """
    raw = get_runtime_setting("MCP_API_TOKEN_WRITE_ENABLE", True)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(raw)


def _is_safe_read(spec: Any) -> bool:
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


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "MCP_SESSION_ID_HEADER",
    "MCP_TOOL_NAME",
    "McpProtocolError",
    "McpResponse",
    "McpService",
    "load_api_schema",
]
