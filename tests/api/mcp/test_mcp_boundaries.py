"""MCP 认证、参数合同、HTTP 调度和个人密钥持久化边界覆盖。"""

from __future__ import annotations

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api.dependencies import mcpkey as mcpkey_dependencies
from app.api.dependencies.mcpkey import McpAccessPrincipal, validate_mcp_origin
from app.api.endpoints import mcp, mcpkey, workflow
from app.api.response import COLLECTION_TOTAL_HEADER
from app.application.mcp import load_api_schema
from app.application.mcparguments import ApiArgumentError, canonical_api_arguments
from app.application.mcpexecutor import McpApiExecutionError, McpApiExecutor
from app.application.security.mcpaudit import (
    get_api_token_label,
    is_mcp_api_token_write_enabled,
    sanitize_client_ip,
    sanitize_mcp_client_id,
    sanitize_mcp_label,
    sanitize_mcp_session_id,
    sanitize_user_agent,
)
from app.application.security.mcpkey import (
    MCP_API_KEY_LAST_USED_TOUCH_INTERVAL,
    MCP_API_KEY_LIMIT,
    McpKeyAccessError,
    McpKeyAuthService,
)
from app.db.adapters.mcpkey import mcp_key_scope
from app.db.base import Base
from app.db.models import load_all_models
from app.db.models.user import User
from app.factory import localized_http_exception_handler
from app.startup.composition.context import HostRuntime


@pytest.fixture
def key_case(tmp_path):
    """构造独立 SQLite 用户和个人 MCP 密钥事务。"""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mcp.sqlite'}")
    load_all_models()
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    owner = uuid4().hex
    with factory() as session:
        session.add(
            User(
                id=7,
                name="alice",
                notification_identity=owner,
                is_active=True,
                is_superuser=False,
                permissions={"discovery": True, "search": True, "subscribe": True, "manage": False},
            )
        )
        session.commit()
    clock = [1000.0]
    scope = partial(mcp_key_scope, factory)
    service = McpKeyAuthService(scope, clock=lambda: clock[0])
    yield SimpleNamespace(engine=engine, factory=factory, owner=owner, clock=clock, scope=scope, service=service)
    engine.dispose()


def test_personal_key_database_lifecycle_and_rate_limit(key_case) -> None:
    """个人密钥摘要、最近使用节流、过期清理和吊销均走真实适配器。"""
    case = key_case
    created = case.service.create_key(7, case.owner, name="Codex", expires_in_days=1)
    assert created.secret.startswith(f"mpm_{created.key_id}.")
    with case.factory() as session:
        row = session.execute(sa.text("SELECT secret_digest FROM mcpapikey")).scalar_one()
        assert row is not None
        assert created.secret not in str(row)
    first = case.service.authenticate(created.secret)
    case.clock[0] += MCP_API_KEY_LAST_USED_TOUCH_INTERVAL / 2
    assert case.service.authenticate(created.secret).record.last_used_at == first.record.last_used_at
    case.clock[0] += MCP_API_KEY_LAST_USED_TOUCH_INTERVAL
    assert case.service.authenticate(created.secret).record.last_used_at == case.clock[0]
    assert len(case.service.list_user_keys(7, case.owner)) == 1
    case.service.revoke_key(7, case.owner, created.key_id)
    with pytest.raises(McpKeyAccessError):
        case.service.authenticate(created.secret)


def test_personal_key_expiry_and_limit_cleanup(key_case) -> None:
    """过期密钥在创建新密钥时清理，数量上限仍然生效。"""
    case = key_case
    issued = [
        case.service.create_key(7, case.owner, name=f"key-{index}", expires_in_days=1)
        for index in range(MCP_API_KEY_LIMIT)
    ]
    with pytest.raises(McpKeyAccessError):
        case.service.create_key(7, case.owner, name="overflow")
    case.clock[0] += 86401
    with pytest.raises(McpKeyAccessError):
        case.service.authenticate(issued[0].secret)
    fresh = case.service.create_key(7, case.owner, name="fresh")
    assert case.service.authenticate(fresh.secret).user.id == 7
    assert len(case.service.list_user_keys(7, case.owner)) == 1


def test_personal_key_validation_permissions_and_limiter(key_case) -> None:
    """个人密钥输入校验、权限交集、限流和管理员操作保持稳定。"""
    case = key_case
    with pytest.raises(McpKeyAccessError):
        case.service.create_key(7, case.owner, name=" ")
    with pytest.raises(McpKeyAccessError):
        case.service.create_key(7, case.owner, name="x", expires_in_days=0)
    with pytest.raises(McpKeyAccessError):
        case.service.authenticate("mpm_invalid")
    from app.application.security.mcpkey import McpKeyRateLimiter, effective_mcp_permissions

    effective_super, permissions = effective_mcp_permissions(
        True, {"manage": True}, read_only=True, scopes=["search"]
    )
    assert effective_super is False
    assert permissions["search"] is True
    assert permissions["manage"] is False
    limiter = McpKeyRateLimiter(max_requests=1, window_seconds=10, clock=lambda: 1.0)
    assert limiter.check("key") is None
    assert limiter.check("key") == 10
    limiter.reset()
    assert limiter.check("key") is None
    created = case.service.create_key(7, case.owner, name="admin-test")
    assert case.service.list_keys_for_admin(7)[0].key_id == created.key_id
    case.service.revoke_key_for_admin(7, created.key_id)


def test_mcp_key_management_http_boundary(key_case) -> None:
    """管理端点仅接受覆盖后的本地用户或管理员主体，并返回一次性明文。"""
    app = FastAPI()
    app.include_router(mcpkey.router, prefix="/api/v1/mcp/keys")
    app.dependency_overrides[mcpkey.get_mcp_key_service] = lambda: key_case.service
    current = SimpleNamespace(
        id=7,
        name="alice",
        is_active=True,
        is_superuser=False,
        notification_identity=key_case.owner,
        account_type="local",
    )
    app.dependency_overrides[mcpkey.get_current_active_user] = lambda: current
    app.dependency_overrides[mcpkey.get_current_active_superuser] = lambda: current
    with TestClient(app) as client:
        created = client.post("/api/v1/mcp/keys", json={"name": "Codex"})
        assert created.status_code == 200
        secret = created.json()["data"]["secret"]
        assert secret.startswith("mpm_")
        listed = client.get("/api/v1/mcp/keys?page=1&count=1")
        assert listed.status_code == 200
        assert "secret" not in listed.json()["data"][0]
        key_id = listed.json()["data"][0]["key_id"]
        assert client.get("/api/v1/mcp/keys/users/7").status_code == 200
        assert client.delete(f"/api/v1/mcp/keys/users/7/{key_id}").status_code == 200
        assert client.get("/api/v1/mcp/keys/users/999").status_code == 404
        assert client.post("/api/v1/mcp/keys", json={"name": "   "}).status_code == 422
    assert secret.startswith("mpm_")


def test_mcp_key_management_rejects_channel_and_service_errors(key_case) -> None:
    """个人密钥端点拒绝渠道账号，并把服务错误映射成 HTTP 状态。"""
    channel = SimpleNamespace(authorization_id="channel", account_type="channel")
    request = SimpleNamespace(headers={}, query_params={})
    with pytest.raises(HTTPException):
        mcpkey._require_local_web_user(request, channel)
    with pytest.raises(HTTPException):
        mcpkey._require_local_web_superuser(request, channel)

    class FailingService:
        """抛出固定业务错误的密钥服务替身。"""

        def list_user_keys(self, *_args):
            """模拟用户清单读取失败。"""
            raise McpKeyAccessError(401, "failed")

        def create_key(self, *_args, **_kwargs):
            """模拟密钥创建失败。"""
            raise McpKeyAccessError(409, "failed")

        def revoke_key(self, *_args):
            """模拟密钥吊销失败。"""
            raise McpKeyAccessError(404, "failed")

    user = SimpleNamespace(id=7, notification_identity=key_case.owner)
    with pytest.raises(HTTPException):
        mcpkey.list_my_mcp_keys(Response(), user, FailingService())
    with pytest.raises(HTTPException):
        mcpkey.create_my_mcp_key(SimpleNamespace(name="x", expires_in_days=None, read_only=False, scopes=None), Response(), user, FailingService())
    with pytest.raises(HTTPException):
        mcpkey.revoke_my_mcp_key(uuid4(), Response(), user, FailingService())


def test_mcp_parameter_contract_covers_defaults_and_rejections() -> None:
    """参数合同覆盖联合类型、默认值、额外字段和 GET body 归一化。"""
    schema = load_api_schema()
    normalized = canonical_api_arguments(
        {"operation_id": "site.list", "query": {"page": "", "count": "2"}}, schema
    )
    assert normalized["query"]["page"] is None
    assert normalized["query"]["count"] == 2
    body = canonical_api_arguments(
        {"operation_id": "subscription.add", "body": json.dumps({"name": "demo"})}, schema
    )
    assert body["body"]["name"] == "demo"
    with pytest.raises((ApiArgumentError, ValueError)):
        canonical_api_arguments({"operation_id": "media.search", "title": "flat"}, schema)
    with pytest.raises((ApiArgumentError, ValueError)):
        canonical_api_arguments({"operation_id": "missing.operation"}, schema)


@pytest.mark.asyncio
async def test_mcp_workflow_list_preserves_v3_filters_and_projects_metadata() -> None:
    """工作流工具保留 v3 筛选和分页，并仅投影状态与元数据。"""
    entry = SimpleNamespace(
        id=12,
        name="Movie import",
        description="Scheduled import",
        trigger_type=None,
        state="W",
        run_count=3,
        timer="0 * * * *",
        event_type=None,
        add_time=None,
        last_time=None,
        current_action=None,
        context={"download_credentials": "private"},
    )
    query = SimpleNamespace(count=AsyncMock(return_value=7), list=AsyncMock(return_value=[entry]))
    response = Response()
    result = await workflow.query_workflows(
        response=response, state="W", name="Movie", trigger_type="timer",
        query=query, _=None, page=2, count=3,
    )
    filters = {"state": "W", "name": "Movie", "trigger_type": "timer"}
    query.count.assert_awaited_once_with(**filters)
    query.list.assert_awaited_once_with(**filters, page=2, count=3)
    assert response.headers[COLLECTION_TOTAL_HEADER] == "7"
    assert result[0]["id"] == 12
    assert result[0]["trigger_type"] == "timer"
    assert "context" not in result[0]


def test_mcp_executor_headers_routes_collection_and_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    """API 执行器覆盖监听地址、路径白名单、集合响应头和错误输出。"""
    response = SimpleNamespace(
        status_code=200,
        headers={"X-Result-Count": "2", "X-Total-Count": "5"},
        json=lambda: {"success": True, "data": []},
        aclose=AsyncMock(),
    )
    request = AsyncMock(return_value=response)
    factory = MagicMock(return_value=SimpleNamespace(request=request))
    monkeypatch.setattr(
        "app.application.mcpexecutor.get_runtime_setting",
        lambda key, default=None: {"HOST": "0.0.0.0", "PORT": 3001, "API_TOKEN": "token"}.get(key, default),
    )
    executor = McpApiExecutor(request_factory=factory)
    result = asyncio.run(executor.execute("subscription.list", query={"page": 1}))
    assert json.loads(result)["collection"]["total_count"] == 5
    request.assert_awaited_once_with(
        method="GET",
        url="http://127.0.0.1:3001/api/v1/subscribe/",
        params={"page": 1},
        json=None,
        raise_exception=True,
    )
    response.aclose.assert_awaited_once()
    with pytest.raises(McpApiExecutionError):
        asyncio.run(executor.execute("missing.operation"))


def test_mcp_executor_path_header_and_transport_error_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """执行器覆盖路径枚举、Bearer 头、GET body 和传输错误分支。"""
    assert McpApiExecutor._render_path(
        "/api/v1/{source}/person/{person_id}", {"source": "tmdb", "person_id": "1"}
    ) == "/api/v1/tmdb/person/1"
    for params in ({}, {"source": "bad", "person_id": "1"}, {"source": "tmdb"}):
        with pytest.raises(McpApiExecutionError):
            McpApiExecutor._render_path("/api/v1/{source}/person/{person_id}", params)
    with pytest.raises(McpApiExecutionError):
        McpApiExecutor._render_path("/api/v1/{bad", {})
    monkeypatch.setattr("app.application.mcpexecutor.get_runtime_setting", lambda key, default=None: "" if key == "API_TOKEN" else default)
    with pytest.raises(McpApiExecutionError):
        McpApiExecutor._build_headers()
    assert McpApiExecutor._build_headers(bearer_token="jwt")["Authorization"] == "Bearer jwt"
    assert McpApiExecutor._attach_collection_metadata([], {}) == []

    response = SimpleNamespace(status_code=404, headers={}, json=lambda: {"error": "missing"}, aclose=AsyncMock())
    factory = MagicMock(return_value=SimpleNamespace(request=AsyncMock(return_value=response)))
    monkeypatch.setattr("app.application.mcpexecutor.get_runtime_setting", lambda key, default=None: {"API_TOKEN": "token", "HOST": "127.0.0.1", "PORT": 3001}.get(key, default))
    executor = McpApiExecutor(request_factory=factory)
    result = asyncio.run(executor.execute("subscription.list", body={"page": 1}))
    assert json.loads(result)["status_code"] == 404
    response.aclose.assert_awaited_once()
    no_response = MagicMock(return_value=SimpleNamespace(request=AsyncMock(return_value=None)))
    with pytest.raises(McpApiExecutionError):
        asyncio.run(McpApiExecutor(request_factory=no_response).execute("subscription.list"))


def test_mcp_security_helpers_and_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """请求头清洗和同源校验保持 MCP Streamable HTTP 边界。"""
    assert sanitize_mcp_client_id("client_1") == "client_1"
    assert sanitize_mcp_client_id("bad value") is None
    assert sanitize_mcp_session_id("mcp_abc") == "mcp_abc"
    assert sanitize_mcp_session_id("bad value") is None
    assert sanitize_mcp_label(" a\n b ") == "a b"
    assert sanitize_user_agent("agent") == "agent"
    assert sanitize_client_ip("127.0.0.1") == "127.0.0.1"
    assert get_api_token_label() is None
    assert is_mcp_api_token_write_enabled() is True
    request = SimpleNamespace(
        headers={"origin": "http://localhost", "host": "localhost"},
        url=SimpleNamespace(scheme="http", netloc="localhost"),
    )
    validate_mcp_origin(request)
    monkeypatch.setattr(mcpkey_dependencies, "get_runtime_setting", lambda _key: "https://configured.example")
    for invalid in ("http://[localhost", "https://user@localhost", "https://other.example"):
        request.headers["origin"] = invalid
        with pytest.raises(HTTPException) as rejected:
            validate_mcp_origin(request)
        assert rejected.value.status_code == 403
    request.headers["origin"] = "https://configured.example"
    validate_mcp_origin(request)


def test_mcp_access_principal_runtime_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """认证主体属性实时反映全局写开关和密钥降权。"""
    monkeypatch.setattr(mcpkey_dependencies, "is_mcp_api_token_write_enabled", lambda: False)
    admin = McpAccessPrincipal(mode="admin_integration")
    assert admin.effective_read_only is True
    assert admin.is_admin is True
    user = SimpleNamespace(
        id=1,
        name="alice",
        is_superuser=False,
        permissions={"discovery": True},
    )
    personal = McpAccessPrincipal(mode="user_key", user=user, key_id="key", read_only=True)
    assert personal.effective_read_only is True
    assert personal.principal_binding == "user_key:key"
    assert personal.is_admin is False
    assert personal.effective_permissions["discovery"] is True


@pytest.mark.parametrize(
    ("body", "request_id", "status_code"),
    [
        (None, None, 400),
        ([], None, 400),
        ("invalid", None, 400),
        ({}, None, 400),
        ({"jsonrpc": "1.0", "id": 7}, 7, 400),
    ],
)
def test_mcp_endpoint_invalid_requests_keep_jsonrpc_shape(
    body: object, request_id: object, status_code: int
) -> None:
    """原始 MCP HTTP 端点对协议格式错误保持稳定 JSON-RPC 响应。"""
    app = FastAPI()
    app.include_router(mcp.router, prefix="/mcp")
    app.dependency_overrides[mcp.verify_mcp_access] = lambda: McpAccessPrincipal(mode="admin_integration")
    with TestClient(app) as client:
        response = client.post(
            "/mcp",
            content=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == status_code
    assert response.json()["id"] == request_id
    assert response.json()["error"]["code"] == -32600


def test_mcp_endpoint_initialize_tools_and_notifications() -> None:
    """MCP 初始化、工具发现、心跳和通知走同一纯协议入口。"""
    app = FastAPI()
    app.include_router(mcp.router, prefix="/mcp")
    app.dependency_overrides[mcp.verify_mcp_access] = lambda: McpAccessPrincipal(mode="admin_integration")
    with TestClient(app) as client:
        initialized = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert initialized.status_code == 200
        session_id = initialized.headers["Mcp-Session-Id"]
        listed = client.post(
            "/mcp",
            headers={"Mcp-Session-Id": session_id},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert listed.json()["result"]["tools"][0]["name"] == "moviepilot_api"
        ping = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "ping"})
        assert ping.json()["result"] == {}
        notification = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert notification.status_code == 204
        assert client.delete("/mcp", headers={"Mcp-Session-Id": session_id}).status_code == 204
        malformed = client.post("/mcp", content="{", headers={"Content-Type": "application/json"})
        assert malformed.json()["error"]["code"] == -32700


def test_personal_mcp_key_auth_priority_and_query_rejection(key_case, monkeypatch: pytest.MonkeyPatch) -> None:
    """个人 MCP 密钥支持请求头认证，禁止 query 传递并绑定当前密钥服务。"""
    case = key_case
    secret = case.service.create_key(7, case.owner, name="Client").secret
    app = FastAPI()
    app.add_exception_handler(HTTPException, localized_http_exception_handler)
    app.include_router(mcp.router, prefix="/api/v1/mcp")
    runtime = HostRuntime.__new__(HostRuntime)
    object.__setattr__(runtime, "authentication", SimpleNamespace(mcp_key_scope=case.scope))
    app.state.host_runtime = runtime
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    endpoint = "/api/v1/mcp"
    monkeypatch.setattr(mcpkey_dependencies, "verify_apikey", MagicMock())
    with TestClient(app) as client:
        assert client.post(endpoint, headers={"X-API-KEY": secret}, json=body).status_code == 200
        assert client.post(endpoint, headers={"Authorization": f"Bearer {secret}"}, json=body).status_code == 200
        assert client.post(f"{endpoint}?apikey={secret}", json=body).status_code == 401
        assert client.post(endpoint, headers={"Authorization": "Bearer ordinary-jwt"}, json=body).status_code == 401
        assert client.post(endpoint, headers={"X-API-KEY": f"{secret}!"}, json=body).status_code == 401
        assert client.post(endpoint, headers={"X-API-KEY": "integration"}, json=body).status_code == 200
        assert client.post(f"{endpoint}?apikey=integration", json=body).status_code == 200
        missing = client.post(endpoint, json=body)
        assert missing.status_code == 401 and missing.json()["error"]["code"] == -32001
        monkeypatch.setattr(mcpkey_dependencies, "DEFAULT_MCP_KEY_RATE_LIMITER", SimpleNamespace(check=lambda _: 3))
        limited = client.post(endpoint, headers={"X-API-KEY": secret}, json=body)
        assert limited.status_code == 429 and limited.headers["Retry-After"] == "3"
