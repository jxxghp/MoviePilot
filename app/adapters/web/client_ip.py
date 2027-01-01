"""
入站 HTTP 请求客户端 IP 的 ASGI 适配器。
"""

from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

from app.runtime.client_ip import client_ip_scope, normalize_client_ip


class ClientIpMiddleware:
    """
    把直连对端地址写入请求上下文，供媒体服务器上游请求透传真实客户端来源。

    只读取 ASGI 连接对端地址，不信任可被伪造的转发头；非 HTTP 连接直接透传。
    """

    def __init__(self, app: ASGIApp) -> None:
        """
        保存下游 ASGI 应用。
        """
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """
        为 HTTP 请求绑定客户端 IP，绑定范围覆盖完整请求及其响应生命周期。
        """
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        client = scope.get("client")
        raw_host = client[0] if client else None
        client_ip = normalize_client_ip(raw_host if isinstance(raw_host, str) else None)
        with client_ip_scope(client_ip):
            await self._app(scope, receive, send)
