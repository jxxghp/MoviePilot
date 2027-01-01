"""
媒体服务器上游请求透传客户端上下文（来源 IP 与设备身份）的中间件与请求头测试。
"""

import asyncio

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.adapters.web.clientctx import ClientContextMiddleware
from app.modules._base.embybrowse import emby_build_auth_headers
from app.runtime.clientctx import (
    ClientIdentity,
    build_client_identity,
    client_identity_scope,
    client_ip_scope,
    get_client_identity,
    get_client_ip,
    normalize_client_ip,
)


def _client_context_app() -> Starlette:
    """
    构造返回当前请求上下文客户端 IP 与设备身份的最小应用。
    """

    async def current_context(_request):
        """
        在协程切换后读取上下文，验证绑定覆盖完整请求生命周期。
        """
        await asyncio.sleep(0)
        identity = get_client_identity()
        return JSONResponse(
            {
                "client_ip": get_client_ip(),
                "client_id": identity.client_id if identity else None,
                "device_name": identity.device_name if identity else None,
                "app_version": identity.app_version if identity else None,
            }
        )

    app = Starlette(routes=[Route("/ctx", current_context)])
    app.add_middleware(ClientContextMiddleware)
    return app


@pytest.mark.asyncio
async def test_client_context_middleware_binds_ip_and_identity() -> None:
    """
    入站请求的对端地址与 x-mp-* 设备声明应绑定到请求上下文，并在请求结束后恢复。
    """
    transport = httpx.ASGITransport(app=_client_context_app(), client=("192.168.31.201", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/ctx",
            headers={
                "x-mp-client-id": "client-9c0415a8",
                "x-mp-device-name": "ZIDOO Z9X 8K",
                "x-mp-app-version": "2.2.3",
            },
        )
    payload = response.json()
    assert payload["client_ip"] == "192.168.31.201"
    assert payload["client_id"] == "client-9c0415a8"
    assert payload["device_name"] == "ZIDOO Z9X 8K"
    assert payload["app_version"] == "2.2.3"
    assert get_client_ip() is None
    assert get_client_identity() is None


@pytest.mark.asyncio
async def test_client_context_middleware_without_device_headers() -> None:
    """
    未声明的设备身份不应凭空生成。
    """
    transport = httpx.ASGITransport(app=_client_context_app(), client=("192.168.31.201", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/ctx")
    payload = response.json()
    assert payload["client_ip"] == "192.168.31.201"
    assert payload["client_id"] is None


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


def test_emby_auth_headers_use_identity_from_request_context() -> None:
    """
    未显式传入设备身份时，认证头使用请求上下文里的客户端设备身份。
    """
    identity = ClientIdentity(
        client_id="9c0415a8-cdb8-4bf3-9367-a14ab6d0b973",
        device_name="ZIDOO Z9X 8K",
        app_version="2.2.3",
    )
    with client_identity_scope(identity):
        headers = emby_build_auth_headers("token")
    auth = headers["X-Emby-Authorization"]
    assert 'DeviceId="9c0415a8-cdb8-4bf3-9367-a14ab6d0b973"' in auth
    assert 'Device="ZIDOO Z9X 8K"' in auth
    assert 'Version="2.2.3"' in auth


def test_emby_auth_headers_explicit_identity_overrides_context() -> None:
    """
    调用方显式传入的设备身份优先于请求上下文。
    """
    identity = ClientIdentity(client_id="ctx-client", device_name="CTX TV", app_version="1.0.0")
    with client_identity_scope(identity):
        headers = emby_build_auth_headers(
            "token", client_id="arg-client", device_name="ARG TV", app_version="9.9.9"
        )
    auth = headers["X-Emby-Authorization"]
    assert 'DeviceId="arg-client"' in auth
    assert 'Device="ARG TV"' in auth
    assert 'Version="9.9.9"' in auth


def test_emby_auth_headers_without_context_use_defaults() -> None:
    """
    没有请求上下文（例如后台任务）时不附加 X-Forwarded-For，并使用既有默认设备身份。
    """
    headers = emby_build_auth_headers("token")
    assert "X-Forwarded-For" not in headers
    auth = headers["X-Emby-Authorization"]
    assert 'Device="MoviePilot"' in auth
    assert 'DeviceId="moviepilot-client"' in auth


def test_build_client_identity_normalizes_fields() -> None:
    """
    设备身份字段应去除控制字符与多余空白；全空时返回 None。
    """
    identity = build_client_identity(client_id="  9c0415a8  ", device_name="ZIDOO\r\nZ9X 8K")
    assert identity is not None
    assert identity.client_id == "9c0415a8"
    assert identity.device_name == "ZIDOO Z9X 8K"
    assert build_client_identity(client_id="  ", device_name="") is None
    assert build_client_identity() is None


def test_normalize_client_ip_cleans_control_characters() -> None:
    """
    对端地址文本应去除控制字符与多余空白，非法空值返回 None。
    """
    assert normalize_client_ip("  192.168.31.201  ") == "192.168.31.201"
    assert normalize_client_ip("10.0.0.1\r\n") == "10.0.0.1"
    assert normalize_client_ip("   ") is None
    assert normalize_client_ip(None) is None


def test_factory_registers_client_context_middleware() -> None:
    """
    应用工厂必须注册客户端上下文中间件，否则真实请求不会绑定来源 IP 与设备身份。
    """
    from app.factory import create_app

    assert any(m.cls is ClientContextMiddleware for m in create_app().user_middleware)
