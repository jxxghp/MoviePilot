"""
入站 HTTP 请求客户端上下文的 ASGI 适配器。
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.runtime.clientctx import (
    build_client_identity,
    client_identity_scope,
    client_ip_scope,
    normalize_client_ip,
)


class ClientContextMiddleware:
    """
    把直连对端地址与 MP 客户端声明的设备身份写入请求上下文，
    供媒体服务器上游请求透传真实来源 IP 与设备标识。

    来源 IP 只取 ASGI 连接对端地址，不信任可被伪造的转发头；
    设备身份来自客户端请求头 x-mp-client-id / x-mp-device-name 等，缺失时上下文为空。
    非 HTTP 连接直接透传。
    """

    def __init__(self, app: ASGIApp) -> None:
        """
        保存下游 ASGI 应用。
        """
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """
        为 HTTP 请求绑定客户端 IP 与设备身份，绑定范围覆盖完整请求及其响应生命周期。
        """
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        client = scope.get("client")
        raw_host = client[0] if client else None
        client_ip = normalize_client_ip(raw_host if isinstance(raw_host, str) else None)
        headers = Headers(scope=scope)
        identity = build_client_identity(
            client_id=headers.get("x-mp-client-id"),
            device_name=headers.get("x-mp-device-name"),
            platform=headers.get("x-mp-platform"),
            app_version=headers.get("x-mp-app-version"),
        )
        with client_ip_scope(client_ip), client_identity_scope(identity):
            await self._app(scope, receive, send)
