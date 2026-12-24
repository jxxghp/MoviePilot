"""
MoviePilot Lite 的标准 MCP Streamable HTTP 入口。

Lite 只暴露结构化 ``moviepilot_api`` 工具。该工具的完整 oneOf Schema 包含当前
注册表中的全部 MoviePilot API operation，调用时由固定路由调度器转发到宿主 REST API。
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response

from app.adapters.network.http import AsyncRequestUtils
from app.api.dependencies.mcpkey import MCP_KEY_CACHE_HEADERS, McpAccessPrincipal, verify_mcp_access
from app.api.response import RAW_RESPONSE_OPENAPI_KEY, ResponseAPIRouter
from app.application.mcp import MCP_SESSION_ID_HEADER, McpService
from app.application.mcpexecutor import McpApiExecutor
from app.schemas.mcp import MCP_JSONRPC_REQUEST_SCHEMA as _SchemaRequest
from app.schemas.mcp import McpJsonRpcError as _SchemaMcpJsonRpcError
from app.schemas.mcp import McpJsonRpcResponse as _SchemaMcpJsonRpcResponse

router = ResponseAPIRouter()
_MCP_SERVICE = McpService(McpApiExecutor(request_factory=AsyncRequestUtils))
_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 请求错误"},
    401: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 认证失败"},
    403: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 访问被拒绝"},
    429: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 请求过于频繁"},
    500: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 内部错误"},
    503: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 服务暂不可用"},
}


def _jsonrpc_error(request_id: str | int | None, code: int, message: str) -> JSONResponse:
    """
    构造 MCP 入口使用的原始 JSON-RPC 错误响应。

    :param request_id: 客户端请求标识
    :param code: JSON-RPC 错误码
    :param message: 不泄露内部实现的公开错误消息
    :return: 原始 JSON 响应
    """
    return JSONResponse(
        content={
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        },
        status_code=400,
        headers={**MCP_KEY_CACHE_HEADERS, "Content-Type": "application/json"},
    )


@router.post(
    "",
    summary="MoviePilot MCP JSON-RPC 入口",
    response_class=JSONResponse,
    response_model=_SchemaMcpJsonRpcResponse,
    openapi_extra={
        RAW_RESPONSE_OPENAPI_KEY: True,
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _SchemaRequest}},
        },
    },
    responses={**_ERROR_RESPONSES, 204: {"description": "JSON-RPC 通知已接收"}},
)
async def mcp_jsonrpc(
    request: Request,
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> JSONResponse | Response:
    """
    处理 MCP 初始化、工具发现、工具调用和心跳请求。

    :param request: 当前 MCP HTTP 请求
    :param principal: 已通过认证的全局或个人 MCP 主体
    :return: 原始 JSON-RPC 响应或通知的空响应
    """
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _jsonrpc_error(None, -32700, "Invalid JSON")

    session_id = principal.mcp_session_id
    response = await _MCP_SERVICE.handle(payload, session_id=session_id, principal=principal)
    headers = dict(MCP_KEY_CACHE_HEADERS)
    if response.session_id:
        headers[MCP_SESSION_ID_HEADER] = response.session_id
    if response.payload is None:
        return Response(status_code=204, headers=headers)
    error_code = response.payload.get("error", {}).get("code")
    status_code = {-32600: 400, -32602: 400, -32603: 500}.get(error_code, 200)
    return JSONResponse(content=response.payload, status_code=status_code, headers=headers)


@router.delete(
    "",
    summary="终止 MCP 会话",
    status_code=204,
    response_class=Response,
    response_model=None,
    openapi_extra={RAW_RESPONSE_OPENAPI_KEY: True},
    responses={**_ERROR_RESPONSES, 204: {"description": "MCP 会话已终止"}},
)
async def delete_mcp_session(
    _: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> Response:
    """
    接受 MCP 客户端的会话终止请求。

    Lite MCP 调度器不持有 Agent 会话状态，因此终止操作只返回标准 204。

    :param _: 已通过认证的全局或个人 MCP 主体
    :return: 空的 204 响应
    """
    return Response(status_code=204, headers=MCP_KEY_CACHE_HEADERS)


__all__ = ["router"]
