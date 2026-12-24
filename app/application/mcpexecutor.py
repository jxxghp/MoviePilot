"""
通过固定宿主 API 路由执行 MCP 业务操作。

MCP 入口通过全局 API_TOKEN 或短时用户令牌调用本机 REST API。
固定 operation 注册表负责限制 HTTP 方法、路径和参数形状。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from urllib.parse import quote

from app.application.mcpapi import resolve_api_operation, resolve_api_route
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting

_DEFAULT_API_REQUEST_TIMEOUT_SECONDS = 30
_SEARCH_TORRENTS_REQUEST_TIMEOUT_SECONDS = 290
_ALLOWED_SOURCES = frozenset({"tmdb", "douban", "bangumi", "anilist"})
_ALLOWED_DOWNLOAD_ACTIONS = frozenset({"start", "stop"})
_COLLECTION_HEADERS = {
    "x-result-count": "result_count",
    "x-total-count": "total_count",
    "x-page": "page",
    "x-page-size": "count",
}


class McpApiExecutionError(RuntimeError):
    """固定 API 路由无法构造或请求失败。"""


class McpHttpResponse(Protocol):
    """调度器读取的 HTTP 响应接口。"""

    @property
    def status_code(self) -> int:
        """返回宿主 API 的 HTTP 状态码。"""
        ...

    @property
    def headers(self) -> Mapping[str, str]:
        """返回宿主 API 的分页等响应头。"""
        ...

    def json(self) -> Any:
        """解析宿主 API 的 JSON 响应。"""
        ...

    async def aclose(self) -> None:
        """释放本次 HTTP 请求的响应资源。"""
        ...


class McpHttpClient(Protocol):
    """由入口注入的宿主 HTTP 请求接口。"""

    async def request(self, method: str, url: str, **kwargs: Any) -> McpHttpResponse | None:
        """发起一次固定路由请求。"""
        ...


class McpApiExecutor:
    """把 MCP operation ID 转换为受控的 MoviePilot REST API 请求。"""

    def __init__(
        self,
        *,
        request_factory: Callable[..., McpHttpClient],
    ) -> None:
        """
        保存 HTTP 请求工厂，便于宿主复用网络适配器并在测试中注入替身。

        :param request_factory: 提供 ``request`` 方法的异步 HTTP 工具类型
        """
        self._request_factory = request_factory

    @staticmethod
    def _resolve_base_url() -> str:
        """
        按后端监听地址直连本机 API，不依赖对外域名和反向代理。
        """
        host = str(get_runtime_setting("HOST", "127.0.0.1") or "127.0.0.1").strip("[]")
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        if ":" in host:
            host = f"[{host}]"
        port = int(get_runtime_setting("PORT", 3001))
        return f"http://{host}:{port}"

    @staticmethod
    def _render_path(route_path: str, path_params: Mapping[str, Any]) -> str:
        """
        替换固定路由占位符并校验具有枚举约束的路径参数。

        :param route_path: 注册表中的路径模板
        :param path_params: 调用方提交的路径参数
        :return: 已编码的实际路径
        :raises McpApiExecutionError: 缺少参数或参数不在宿主白名单内
        """
        rendered = route_path
        required: list[str] = []
        cursor = 0
        while True:
            start = rendered.find("{", cursor)
            if start < 0:
                break
            end = rendered.find("}", start)
            if end < 0:
                raise McpApiExecutionError("API 路由占位符格式无效")
            required.append(rendered[start + 1 : end])
            cursor = end + 1
        for name in required:
            value = path_params.get(name)
            if value in (None, ""):
                raise McpApiExecutionError(f"缺少 API 路径参数: {name}")
            if any(segment in {".", ".."} for segment in str(value).split("/")):
                raise McpApiExecutionError(f"API 路径参数无效: {name}")
            if name == "source" and str(value).lower() not in _ALLOWED_SOURCES:
                raise McpApiExecutionError("媒体来源不在 API 白名单内")
            if name == "action" and str(value).lower() not in _ALLOWED_DOWNLOAD_ACTIONS:
                raise McpApiExecutionError("下载动作不在 API 白名单内")
            rendered = rendered.replace("{" + name + "}", quote(str(value), safe=""))
        return rendered

    @staticmethod
    def _build_headers(*, bearer_token: str | None = None) -> dict[str, str]:
        """
        构造本机 REST 请求头，个人密钥调用使用内部分派令牌。

        :return: 包含 API Key 和 JSON 响应协商头的请求头
        :raises McpApiExecutionError: API_TOKEN 未配置
        """
        if bearer_token:
            return {
                "Authorization": f"Bearer {bearer_token}",
                "Accept": "application/json",
            }
        token = str(get_runtime_setting("API_TOKEN", "") or "").strip()
        if not token:
            raise McpApiExecutionError("MoviePilot API_TOKEN 尚未配置")
        return {
            "X-API-KEY": token,
            "Accept": "application/json",
        }

    @classmethod
    def _attach_collection_metadata(
        cls,
        payload: Any,
        headers: Mapping[str, Any],
    ) -> Any:
        """
        把 REST 数量响应头投影到返回数据，避免 MCP 客户端丢失分页总数。

        :param payload: REST 响应 JSON
        :param headers: REST 响应头
        :return: 可能带 ``collection`` 元数据的响应对象
        """
        if not isinstance(payload, Mapping):
            return payload
        normalized_headers = {str(name).lower(): value for name, value in headers.items()}
        collection: dict[str, int] = {}
        for header_name, field_name in _COLLECTION_HEADERS.items():
            raw_value = normalized_headers.get(header_name)
            if raw_value is None:
                continue
            try:
                collection[field_name] = int(raw_value)
            except (TypeError, ValueError):
                continue
        if not collection:
            return payload
        result = {"collection": collection}
        result.update({key: value for key, value in payload.items() if key != "collection"})
        return result

    async def execute(
        self,
        operation_id: str,
        *,
        path_params: Mapping[str, Any] | None = None,
        query: Mapping[str, Any] | None = None,
        body: Any = None,
        bearer_token: str | None = None,
    ) -> str:
        """
        执行白名单 operation，并把 REST 响应转换为稳定 JSON 文本。

        :param operation_id: 固定 API operation 标识
        :param path_params: 路径占位符参数
        :param query: 查询参数
        :param body: JSON 请求体
        :param bearer_token: 个人 MCP 密钥调用时使用的短时用户令牌
        :return: MCP 工具结果文本
        :raises McpApiExecutionError: operation 未注册或传输失败
        """
        route = resolve_api_route(operation_id)
        if route is None or resolve_api_operation(operation_id) is None:
            raise McpApiExecutionError(f"未注册 API 路由: {operation_id}")
        path = self._render_path(route.path, path_params or {})
        query_data = dict(query or {})
        body_data = dict(body) if isinstance(body, Mapping) else body
        if route.method == "GET" and body_data is not None:
            if not isinstance(body_data, Mapping):
                raise McpApiExecutionError("GET operation 的 body 必须是 JSON 对象")
            query_data.update(body_data)
            body_data = None
        request_timeout = (
            _SEARCH_TORRENTS_REQUEST_TIMEOUT_SECONDS
            if operation_id == "search.torrents"
            else _DEFAULT_API_REQUEST_TIMEOUT_SECONDS
        )
        request = self._request_factory(
            headers=self._build_headers(bearer_token=bearer_token),
            timeout=request_timeout,
            follow_redirects=False,
            verify=False,
            trust_env=False,
        )
        status_code: int | None = None
        try:
            response = await request.request(
                method=route.method,
                url=f"{self._resolve_base_url()}{path}",
                params={key: value for key, value in query_data.items() if value is not None} or None,
                json=body_data,
                raise_exception=True,
            )
            if response is None:
                raise McpApiExecutionError("MoviePilot API 没有返回响应")
            try:
                status_code = response.status_code
                payload = response.json()
                response_headers = dict(response.headers)
            finally:
                await response.aclose()
        except McpApiExecutionError:
            raise
        except Exception as error:
            logger.warning(
                f"MCP API 请求失败: operation={operation_id} error_type={type(error).__name__}"
            )
            raise McpApiExecutionError(f"MoviePilot API 请求失败: {operation_id}") from error
        if status_code is not None and status_code >= 400:
            return json.dumps(
                {"success": False, "error": "api_error", "status_code": status_code, "data": payload},
                ensure_ascii=False,
            )
        payload = self._attach_collection_metadata(payload, response_headers)
        return json.dumps(payload, ensure_ascii=False, default=str)


__all__ = ["McpApiExecutionError", "McpApiExecutor"]
