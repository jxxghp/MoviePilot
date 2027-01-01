"""
媒体服务器上游请求透传客户端 IP 的上下文与请求头测试。
"""

import asyncio

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.adapters.web.client_ip import ClientIpMiddleware
from app.modules._base.embybrowse import emby_build_auth_headers
from app.runtime.client_ip import client_ip_scope, get_client_ip, normalize_client_ip


def _client_ip_app() -> Starlette:
    """
    构造返回当前请求上下文客户端 IP 的最小应用。
    """

    async def current_ip(_request):
        """
        在协程切换后读取客户端 IP，验证上下文覆盖完整请求生命周期。
        """
        await asyncio.sleep(0)
        return JSONResponse({"client_ip": get_client_ip()})

    app = Starlette(routes=[Route("/ip", current_ip)])
    app.add_middleware(ClientIpMiddleware)
    return app


@pytest.mark.asyncio
async def test_client_ip_middleware_binds_request_scope() -> None:
    """
    入站请求的对端地址应绑定到请求上下文，并在请求结束后恢复。
    """
    transport = httpx.ASGITransport(app=_client_ip_app(), client=("192.168.31.201", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/ip")
    assert response.json()["client_ip"] == "192.168.31.201"
    assert get_client_ip() is None


def test_emby_auth_headers_forward_client_ip() -> None:
    """
    请求上下文存在客户端 IP 时，Emby 系认证头应附带 X-Forwarded-For。
    """
    with client_ip_scope("192.168.31.201"):
        headers = emby_build_auth_headers(
            "token", client_id="client-id", device_name="TV", app_version="2.2.3"
        )
    assert headers["X-Forwarded-For"] == "192.168.31.201"
    assert headers["Authorization"].startswith("MediaBrowser ")


def test_emby_auth_headers_without_client_ip_has_no_forwarded_header() -> None:
    """
    没有请求上下文（例如后台任务）时不附加 X-Forwarded-For。
    """
    headers = emby_build_auth_headers("token")
    assert "X-Forwarded-For" not in headers
    assert "Authorization" in headers


def test_normalize_client_ip_cleans_control_characters() -> None:
    """
    对端地址文本应去除控制字符与多余空白，非法空值返回 None。
    """
    assert normalize_client_ip("  192.168.31.201  ") == "192.168.31.201"
    assert normalize_client_ip("10.0.0.1\r\n") == "10.0.0.1"
    assert normalize_client_ip("   ") is None
    assert normalize_client_ip(None) is None


def test_factory_registers_client_ip_middleware() -> None:
    """
    应用工厂必须注册客户端 IP 中间件，否则真实请求不会绑定来源地址。
    """
    from app.factory import create_app

    assert any(
        m.cls is ClientIpMiddleware for m in create_app().user_middleware
    )
