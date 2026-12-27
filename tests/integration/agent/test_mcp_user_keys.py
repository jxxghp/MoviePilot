"""
用户个人 MCP API 密钥的持久层、HTTP 管理边界、MCP 认证优先级与实时权限隔离回归。
"""

import hashlib
import importlib
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.adapters.web.security import access
from app.agent.tools.base import MoviePilotTool
from app.agent.tools.impl.api import MoviePilotApiTool
from app.agent.tools.manager import MoviePilotToolsManager
from app.agent.tools.projection import PROJECTION_MARKER, filter_api_schema_for_user
from app.api.dependencies.auth import get_current_user
from app.api.dependencies.mcpkey import get_mcp_key_service
from app.api.endpoints import mcp, mcpkey
from app.application.security.mcpkey import (
    DEFAULT_MCP_KEY_RATE_LIMITER,
    MCP_API_KEY_LAST_USED_TOUCH_INTERVAL,
    MCP_API_KEY_LIMIT,
    McpKeyAccessError,
    McpKeyAuthService,
    McpKeyRateLimiter,
    effective_mcp_permissions,
)
from app.db.adapters.mcpkey import mcp_key_scope
from app.db.adapters.user import SqlAlchemyUserRepository
from app.db.base import Base
from app.db.models import load_all_models
from app.db.models.mcpkey import McpApiKey
from app.db.models.user import User
from app.startup.composition.context import HostRuntime


class _FakeAdminOnlyTool(MoviePilotTool):
    """
    测试用管理员专属 MCP 工具。
    """

    name: str = "database_operation"
    description: str = "管理员数据库工具"
    require_admin: bool = True

    async def run(self, **kwargs) -> str:
        """
        返回管理员执行结果。
        """
        return json.dumps({"ok": True, "tool": "database_operation"})


class _FakeHostBrowserTool(MoviePilotTool):
    """
    测试用未标记 require_admin 的宿主辅助工具，用于验证普通用户 MCP 仍将其隐藏。
    """

    name: str = "browse_webpage"
    description: str = "宿主浏览器工具"
    require_admin: bool = False

    async def run(self, **kwargs) -> str:
        """
        返回宿主浏览器工具结果。
        """
        return json.dumps({"ok": True, "tool": "browse_webpage"})


class _AsyncUserLookupAdapter:
    """
    把同步测试 Session 工厂适配为 MoviePilotApiTool 所需的异步用户查询端口。
    """

    def __init__(self, factory: sessionmaker) -> None:
        """
        保存隔离 SQLite 的 Session 工厂。

        :param factory: 指向临时测试数据库的 SQLAlchemy sessionmaker
        """
        self._factory = factory

    async def async_get_by_id(self, user_id: int):
        """
        实时从隔离测试库读取用户快照。

        :param user_id: 本地用户主键
        :return: 最新用户快照；不存在时返回 None
        """
        with self._factory() as session:
            return SqlAlchemyUserRepository(session).get_by_id(user_id)


@pytest.fixture
def mcpkey_case(tmp_path):
    """
    构造独立 SQLite 数据库与受限用户、超级管理员账号及个人密钥服务。
    """
    database = tmp_path / "mcpkey.sqlite"
    engine = sa.create_engine(
        f"sqlite:///{database}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )

    @sa.event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        """
        在 SQLite 测试连接上启用外键级联删除。
        """
        connection.execute("PRAGMA foreign_keys=ON")

    load_all_models()
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)

    owners = {
        "alice": uuid4().hex,
        "bob": uuid4().hex,
        "admin": uuid4().hex,
    }
    with factory() as session:
        session.add_all(
            [
                User(
                    id=101,
                    name="alice",
                    notification_identity=owners["alice"],
                    is_active=True,
                    is_superuser=False,
                    permissions={
                        "discovery": True,
                        "search": True,
                        "subscribe": True,
                        "manage": False,
                        "features": {
                            "subscribe.movie": True,
                            "subscribe.tv": False,
                            "manage.site": False,
                        },
                    },
                ),
                User(
                    id=102,
                    name="bob",
                    notification_identity=owners["bob"],
                    is_active=True,
                    is_superuser=False,
                    permissions={"discovery": False, "search": False, "subscribe": False, "manage": False},
                ),
                User(
                    id=1,
                    name="admin",
                    notification_identity=owners["admin"],
                    is_active=True,
                    is_superuser=True,
                    permissions={"discovery": True, "search": True, "subscribe": True, "manage": True},
                ),
            ]
        )
        session.commit()

    clock = [1796200000.0]
    scope = partial(mcp_key_scope, factory)
    service = McpKeyAuthService(scope, clock=lambda: clock[0])
    yield SimpleNamespace(
        factory=factory,
        scope=scope,
        service=service,
        clock=clock,
        owners=owners,
        engine=engine,
    )
    engine.dispose()


def _update_user(case, user_id: int, **changes) -> None:
    """
    直接修改隔离测试库中的用户状态或权限，模拟管理员实时改权或停用。
    """
    with case.factory() as session:
        user = session.get(User, user_id)
        assert user is not None
        for key, value in changes.items():
            setattr(user, key, value)
        session.commit()


def test_alembic_migration_is_idempotent_and_reversible(tmp_path) -> None:
    """
    3.2.19 迁移在空白库与已建表库上均保持幂等，并可完整回滚后再升级。
    """
    migration = importlib.import_module("database.versions.c3e8b5a1d942_3_2_19")
    database = tmp_path / "migration.sqlite"
    engine = sa.create_engine(f"sqlite:///{database}")
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE user (id INTEGER PRIMARY KEY)"))
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                migration.upgrade()
                migration.upgrade()
                inspector = sa.inspect(connection)
                assert inspector.has_table("mcpapikey")
                indexes = {item["name"] for item in inspector.get_indexes("mcpapikey")}
                assert {"ix_mcpapikey_user_id", "ix_mcpapikey_owner"}.issubset(indexes)

                migration.downgrade()
                assert not sa.inspect(connection).has_table("mcpapikey")

                migration.upgrade()
                assert sa.inspect(connection).has_table("mcpapikey")
    finally:
        engine.dispose()


def test_personal_key_lifecycle_digest_throttling_and_isolation(mcpkey_case) -> None:
    """
    验证签发仅落摘要、节流更新最近使用、限额清理过期、防越权吊销与不可变身份防护。
    """
    case = mcpkey_case
    created = case.service.create_key(101, case.owners["alice"], name="  Claude Desktop  ", expires_in_days=30)
    assert created.name == "Claude Desktop"
    assert created.secret.startswith(f"mpm_{created.key_id}.")
    assert created.secret not in repr(created)
    assert created.expires_at == case.clock[0] + 30 * 86400

    # 数据库绝不保存明文，只保存 SHA-256 摘要。
    with case.factory() as session:
        row = session.scalar(sa.select(McpApiKey).where(McpApiKey.key_id == str(created.key_id)))
        assert row is not None
        assert row.secret_digest == hashlib.sha256(created.secret.encode()).hexdigest()
        assert row.secret_digest != created.secret
        assert row.key_prefix.startswith("mpm_")
        assert created.secret not in row.key_prefix

    # 认证成功并写入 last_used_at；节流窗口内不重复刷新。
    grant1 = case.service.authenticate(created.secret)
    assert grant1.user.id == 101
    assert grant1.record.last_used_at == case.clock[0]

    case.clock[0] += MCP_API_KEY_LAST_USED_TOUCH_INTERVAL / 2
    grant2 = case.service.authenticate(created.secret)
    assert grant2.record.last_used_at == grant1.record.last_used_at

    case.clock[0] += MCP_API_KEY_LAST_USED_TOUCH_INTERVAL
    grant3 = case.service.authenticate(created.secret)
    assert grant3.record.last_used_at == case.clock[0]

    # 篡改密钥与跨账号吊销均被拒绝。
    with pytest.raises(McpKeyAccessError) as tampered:
        case.service.authenticate(created.secret[:-1] + ("A" if created.secret[-1] != "A" else "B"))
    assert tampered.value.status == 401

    with pytest.raises(McpKeyAccessError) as cross_revoke:
        case.service.revoke_key(102, case.owners["bob"], created.key_id)
    assert cross_revoke.value.status == 404

    # 列表返回脱敏元数据，不包含明文。
    listed = case.service.list_user_keys(101, case.owners["alice"])
    assert len(listed) == 1
    assert listed[0].key_id == created.key_id
    assert not hasattr(listed[0], "secret")

    # 停用账号后密钥立刻失效，重新启用后恢复。
    _update_user(case, 101, is_active=False)
    with pytest.raises(McpKeyAccessError) as disabled:
        case.service.authenticate(created.secret)
    assert disabled.value.status == 401
    _update_user(case, 101, is_active=True)
    assert case.service.authenticate(created.secret).user.id == 101

    # 不可变身份变化（模拟删号重建复用 ID）拒绝继承旧密钥。
    _update_user(case, 101, notification_identity=uuid4().hex)
    with pytest.raises(McpKeyAccessError) as owner_mismatch:
        case.service.authenticate(created.secret)
    assert owner_mismatch.value.status == 401
    _update_user(case, 101, notification_identity=case.owners["alice"])

    # 管理员可审计并吊销他人密钥，吊销后立即失效。
    assert len(case.service.list_keys_for_admin(101)) == 1
    case.service.revoke_key_for_admin(101, created.key_id)
    with pytest.raises(McpKeyAccessError) as revoked:
        case.service.authenticate(created.secret)
    assert revoked.value.status == 401


def test_personal_key_expiry_and_limit_enforcement(mcpkey_case) -> None:
    """
    超过有效数量上限返回 409；过期密钥不可认证，并在再次创建时自动清理腾出名额。
    """
    case = mcpkey_case
    issued = [
        case.service.create_key(101, case.owners["alice"], name=f"key-{idx}", expires_in_days=1)
        for idx in range(MCP_API_KEY_LIMIT)
    ]
    assert len(issued) == MCP_API_KEY_LIMIT

    with pytest.raises(McpKeyAccessError) as overflow:
        case.service.create_key(101, case.owners["alice"], name="overflow")
    assert overflow.value.status == 409

    # 推进时间令既有密钥全部过期。
    case.clock[0] += 86400 + 1
    with pytest.raises(McpKeyAccessError) as expired:
        case.service.authenticate(issued[0].secret)
    assert expired.value.status == 401

    # 过期记录在创建新密钥时自动清理，新密钥创建成功。
    fresh = case.service.create_key(101, case.owners["alice"], name="after-expiry")
    assert case.service.authenticate(fresh.secret).user.id == 101
    assert len(case.service.list_user_keys(101, case.owners["alice"])) == 1


def test_http_management_boundary_and_credential_isolation(mcpkey_case) -> None:
    """
    验证管理接口仅允许真实本地网页账号调用，个人 MCP 密钥不能访问管理接口或普通 REST。
    """
    case = mcpkey_case
    app = FastAPI()
    app.include_router(mcpkey.router, prefix="/api/v1/mcp/keys")
    app.dependency_overrides[get_mcp_key_service] = lambda: case.service

    @app.get("/api/v1/ordinary")
    def ordinary(_payload=Depends(access.verify_token)):
        """
        保留真实普通令牌验证，确认个人 MCP 密钥无法越界调用普通 REST。
        """
        return {"success": True}

    current_principal = [
        SimpleNamespace(
            id=101,
            name="alice",
            is_active=True,
            is_superuser=False,
            notification_identity=case.owners["alice"],
            account_type="local",
        )
    ]
    app.dependency_overrides[get_current_user] = lambda: current_principal[0]

    with TestClient(app) as client:
        create_resp = client.post("/api/v1/mcp/keys", json={"name": "Codex", "expires_in_days": 7})
        assert create_resp.status_code == 200
        assert "no-store" in create_resp.headers["cache-control"]
        created_data = create_resp.json()["data"]
        secret = created_data["secret"]
        key_id = created_data["key_id"]
        assert secret.startswith(f"mpm_{key_id}.")

        list_resp = client.get("/api/v1/mcp/keys")
        assert list_resp.status_code == 200
        assert len(list_resp.json()["data"]) == 1
        assert "secret" not in list_resp.json()["data"][0]

        # 空白名称被校验拒绝。
        assert client.post("/api/v1/mcp/keys", json={"name": "   "}).status_code == 422

        # 用户可自助吊销自己的密钥，不存在的密钥返回 404。
        self_extra = client.post("/api/v1/mcp/keys", json={"name": "Temp"}).json()["data"]["key_id"]
        assert client.delete(f"/api/v1/mcp/keys/{self_extra}").status_code == 200
        assert client.delete(f"/api/v1/mcp/keys/{uuid4()}").status_code == 404

        # 非管理员不能查看或吊销他人密钥。
        assert client.get("/api/v1/mcp/keys/users/102").status_code == 403
        assert client.delete(f"/api/v1/mcp/keys/users/102/{key_id}").status_code == 403

        # 个人 MCP 密钥不能通过普通 REST 的 verify_token 认证。
        assert client.get("/api/v1/ordinary", headers={"X-API-KEY": secret}).status_code == 401
        assert client.get("/api/v1/ordinary", headers={"Authorization": f"Bearer {secret}"}).status_code == 401

        # 渠道授权令牌不可管理个人 MCP 密钥（含渠道管理员）。
        current_principal[0] = SimpleNamespace(
            id=101,
            name="alice",
            is_active=True,
            is_superuser=True,
            notification_identity=case.owners["alice"],
            authorization_id="auth-1",
            account_type="channel",
        )
        assert client.get("/api/v1/mcp/keys").status_code == 403
        assert client.post("/api/v1/mcp/keys", json={"name": "blocked"}).status_code == 403
        assert client.get("/api/v1/mcp/keys/users/101").status_code == 403

        # 超级管理员可查看并吊销普通用户的密钥；未知用户或密钥返回 404。
        current_principal[0] = SimpleNamespace(
            id=1,
            name="admin",
            is_active=True,
            is_superuser=True,
            notification_identity=case.owners["admin"],
            account_type="local",
        )
        assert client.get("/api/v1/mcp/keys/users/99999").status_code == 404
        assert client.delete(f"/api/v1/mcp/keys/users/99999/{key_id}").status_code == 404
        assert client.delete(f"/api/v1/mcp/keys/users/101/{uuid4()}").status_code == 404

        admin_list = client.get("/api/v1/mcp/keys/users/101")
        assert admin_list.status_code == 200
        assert [item["key_id"] for item in admin_list.json()["data"]] == [key_id]

        admin_del = client.delete(f"/api/v1/mcp/keys/users/101/{key_id}")
        assert admin_del.status_code == 200
        assert client.get("/api/v1/mcp/keys/users/101").json()["data"] == []

        # 依赖工厂在未装配 mcp_key_scope 时返回 503。
        from fastapi import HTTPException

        from app.api.dependencies.mcpkey import get_mcp_key_service as _get_svc

        svc = _get_svc(SimpleNamespace(authentication=SimpleNamespace(mcp_key_scope=case.scope)))
        assert isinstance(svc, McpKeyAuthService)
        with pytest.raises(HTTPException) as exc_info:
            _get_svc(SimpleNamespace(authentication=SimpleNamespace(mcp_key_scope=None)))
        assert exc_info.value.status_code == 503


def test_mcp_auth_priority_and_query_rejection(mcpkey_case, monkeypatch) -> None:
    """
    个人 MCP 密钥支持 X-API-KEY 与 Bearer 请求头，拒绝 URL query；普通 JWT 不可访问 MCP；全局 API_TOKEN 兼容。
    """
    case = mcpkey_case
    alice_key = case.service.create_key(101, case.owners["alice"], name="Alice MCP").secret

    app = FastAPI()
    app.include_router(mcp.router, prefix="/api/v1/mcp")
    runtime = HostRuntime.__new__(HostRuntime)
    object.__setattr__(runtime, "authentication", SimpleNamespace(mcp_key_scope=case.scope))
    app.state.host_runtime = runtime

    monkeypatch.setattr(
        access,
        "get_runtime_setting",
        lambda key: "global-admin-token" if key == "API_TOKEN" else None,
    )
    monkeypatch.setattr(
        access,
        "validate_api_credential_identity",
        lambda: SimpleNamespace(sub=1, username="admin", super_user=True),
    )

    ping_body = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}

    with TestClient(app) as client:
        # 1. X-API-KEY 个人密钥认证成功。
        resp = client.post("/api/v1/mcp", headers={"X-API-KEY": alice_key}, json=ping_body)
        assert resp.status_code == 200
        assert resp.json()["result"] == {}

        # 2. Authorization: Bearer 个人密钥认证成功。
        resp = client.post("/api/v1/mcp", headers={"Authorization": f"Bearer {alice_key}"}, json=ping_body)
        assert resp.status_code == 200
        assert resp.json()["result"] == {}

        # 3. 个人密钥放入 URL query 必须拒绝。
        resp = client.post(f"/api/v1/mcp?apikey={alice_key}", json=ping_body)
        assert resp.status_code == 401

        # 4. 普通网页 JWT（非 mpm_ 前缀的 Bearer）必须拒绝。
        resp = client.post("/api/v1/mcp", headers={"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.fake.sig"}, json=ping_body)
        assert resp.status_code == 401

        # 5. 无效高优先级个人密钥头不得回退到 URL 中的全局 API_TOKEN。
        resp = client.post(
            "/api/v1/mcp?apikey=global-admin-token",
            headers={"X-API-KEY": "mpm_00000000-0000-0000-0000-000000000000.invalid"},
            json=ping_body,
        )
        assert resp.status_code == 401

        # 6. 原全局 API_TOKEN 经请求头和 query 均保持 100% 兼容。
        resp = client.post("/api/v1/mcp", headers={"X-API-KEY": "global-admin-token"}, json=ping_body)
        assert resp.status_code == 200
        resp = client.post("/api/v1/mcp?apikey=global-admin-token", json=ping_body)
        assert resp.status_code == 200

        # 7. 未装配 mcp_key_scope 时安全返回 503。
        object.__setattr__(runtime, "authentication", SimpleNamespace(mcp_key_scope=None))
        resp = client.post("/api/v1/mcp", headers={"X-API-KEY": alice_key}, json=ping_body)
        assert resp.status_code == 503


def test_mcp_per_user_tool_filtering_schema_and_execution_isolation(mcpkey_case, monkeypatch) -> None:
    """
    非管理员个人密钥只可见并可调用权限内 moviepilot_api 操作，管理员与全局密钥保留全量工具。
    """
    case = mcpkey_case
    alice_key = case.service.create_key(101, case.owners["alice"], name="Alice Client").secret
    admin_key = case.service.create_key(1, case.owners["admin"], name="Admin Client").secret

    api_tool = MoviePilotApiTool(session_id="test", user_id="api_user")
    manager = MoviePilotToolsManager(
        session_id="mcp-user-isolation",
        user_id="api_user",
        data=SimpleNamespace(users=_AsyncUserLookupAdapter(case.factory)),
    )
    manager.tools = [
        api_tool,
        _FakeAdminOnlyTool(session_id="test", user_id="api_user"),
        _FakeHostBrowserTool(session_id="test", user_id="api_user"),
    ]
    monkeypatch.setattr(mcp, "moviepilot_tool_manager", manager)

    captured_calls: list[dict[str, object]] = []

    async def fake_execute(self, operation_id, *, path_params=None, query=None, body=None):
        """
        记录实际签发给内部 REST 的执行身份与操作参数。
        """
        captured_calls.append(
            {
                "operation_id": operation_id,
                "user_id": self._context.user_id,
                "username": self._context.username,
                "is_admin": self._context.is_admin,
                "public_read_only": self._context.public_read_only,
                "query": query,
                "body": body,
            }
        )
        return json.dumps({"success": True, "operation_id": operation_id, "user_id": self._context.user_id})

    app = FastAPI()
    app.include_router(mcp.router, prefix="/api/v1/mcp")
    runtime = HostRuntime.__new__(HostRuntime)
    object.__setattr__(runtime, "authentication", SimpleNamespace(mcp_key_scope=case.scope))
    app.state.host_runtime = runtime

    with patch("app.agent.tools.impl.api.MoviePilotApiExecutor.execute", new=fake_execute), TestClient(app) as client:
        # 1. 受限用户 tools/list 只可见 moviepilot_api，且 schema 已按网页权限裁剪。
        alice_list = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": alice_key},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert alice_list.status_code == 200
        alice_tools = alice_list.json()["result"]["tools"]
        assert [tool["name"] for tool in alice_tools] == ["moviepilot_api"]
        alice_ops = set(alice_tools[0]["inputSchema"]["properties"]["operation_id"]["enum"])
        assert {"media.search", "subscription.list", "subscription.add", "search.torrents"}.issubset(alice_ops)
        assert "config.system.list" not in alice_ops
        assert "plugin.installed" not in alice_ops
        assert "site.add" not in alice_ops
        assert "transfer.history" not in alice_ops

        # 2. compact 模式同样只包含裁剪后的 operation 枚举。
        alice_compact = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": alice_key, "X-MCP-Schema-Mode": "compact"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        compact_schema = alice_compact.json()["result"]["tools"][0]["inputSchema"]
        assert compact_schema[PROJECTION_MARKER]["mode"] == "compact"
        assert "config.system.list" not in compact_schema["properties"]["operation_id"]["enum"]

        # 3. 受限用户访问管理员工具的 REST 详情或 schema 返回 404。
        assert client.get("/api/v1/mcp/tools/database_operation", headers={"X-API-KEY": alice_key}).status_code == 404
        assert client.get("/api/v1/mcp/tools/browse_webpage/schema", headers={"X-API-KEY": alice_key}).status_code == 404
        assert client.get("/api/v1/mcp/tools/moviepilot_api/schema", headers={"X-API-KEY": alice_key}).status_code == 200

        # 4. 受限用户尝试硬调管理员工具或宿主浏览器工具全部被拒绝。
        for forbidden_tool in ("database_operation", "browse_webpage"):
            resp = client.post(
                "/api/v1/mcp",
                headers={"X-API-KEY": alice_key},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": forbidden_tool, "arguments": {}},
                },
            )
            assert resp.status_code == 200
            assert resp.json()["result"]["isError"] is True
            assert "未找到" in resp.json()["result"]["content"][0]["text"]

        # 5. 受限用户调用管理员专属 operation 被 moviepilot_api 实时权限门禁拦截。
        denied_op = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": alice_key},
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "config.system.list"}},
            },
        )
        denied_payload = json.loads(denied_op.json()["result"]["content"][0]["text"])
        assert denied_payload["error"] == "permission_denied"
        assert captured_calls == []

        # 6. 细粒度媒体类型权限：alice 关闭了 subscribe.tv，订阅电视剧被拒绝，订阅电影放行并以 alice 身份执行。
        tv_sub = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": alice_key},
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "moviepilot_api",
                    "arguments": {
                        "operation_id": "subscription.add",
                        "body": {"name": "Test TV", "type": "电视剧"},
                    },
                },
            },
        )
        assert json.loads(tv_sub.json()["result"]["content"][0]["text"])["error"] == "permission_denied"

        movie_sub = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": alice_key},
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "moviepilot_api",
                    "arguments": {
                        "operation_id": "subscription.add",
                        "body": {"name": "Inception", "type": "电影"},
                    },
                },
            },
        )
        movie_payload = json.loads(movie_sub.json()["result"]["content"][0]["text"])
        assert movie_payload["success"] is True
        assert captured_calls[-1]["user_id"] == "101"
        assert captured_calls[-1]["username"] == "alice"
        assert captured_calls[-1]["is_admin"] is False
        assert captured_calls[-1]["public_read_only"] is False

        # 7. 管理员实时收回 alice 的 subscribe 权限后，下一次请求立刻被拒绝。
        _update_user(case, 101, permissions={"discovery": True, "search": False, "subscribe": False, "manage": False})
        after_revoke_perm = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": alice_key},
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "moviepilot_api",
                    "arguments": {"operation_id": "subscription.list"},
                },
            },
        )
        assert json.loads(after_revoke_perm.json()["result"]["content"][0]["text"])["error"] == "permission_denied"

        # 8. 超级管理员个人密钥保留全部暴露工具，并以该超管真实账号身份执行 moviepilot_api。
        admin_list = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": admin_key},
            json={"jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": {}},
        )
        admin_tool_names = {tool["name"] for tool in admin_list.json()["result"]["tools"]}
        assert {"moviepilot_api", "database_operation", "browse_webpage"}.issubset(admin_tool_names)

        admin_api_call = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": admin_key},
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "config.system.list"}},
            },
        )
        assert json.loads(admin_api_call.json()["result"]["content"][0]["text"])["success"] is True
        assert captured_calls[-1]["user_id"] == "1"
        assert captured_calls[-1]["username"] == "admin"
        assert captured_calls[-1]["is_admin"] is True

        # 9. 超管个人密钥调用管理员专属原生工具成功。
        admin_db_call = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": admin_key},
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "database_operation", "arguments": {}},
            },
        )
        assert json.loads(admin_db_call.json()["result"]["content"][0]["text"])["tool"] == "database_operation"


def test_filter_api_schema_for_user_preserves_original_schema() -> None:
    """
    裁剪 moviepilot_api schema 时返回独立副本，不污染缓存的原 schema。
    """
    from app.domain.authorization import authorize_web_operation

    raw = MoviePilotApiTool(session_id="s", user_id="u").get_mcp_input_schema()
    original_count = len(raw["oneOf"])
    empty_perms = {"discovery": False, "search": False, "subscribe": False, "manage": False}

    filtered = filter_api_schema_for_user(
        raw,
        is_allowed=lambda op_id: authorize_web_operation(False, empty_perms, op_id)[0],
    )
    assert len(raw["oneOf"]) == original_count
    assert set(filtered["properties"]["operation_id"]["enum"]) == {
        "config.user.get",
        "config.public.get",
        "plugin.statistics",
        "system.usage.statistics",
    }
    assert len(filtered["oneOf"]) == 4

    superuser_filtered = filter_api_schema_for_user(
        raw,
        is_allowed=lambda op_id: authorize_web_operation(True, {}, op_id)[0],
    )
    assert len(superuser_filtered["oneOf"]) == original_count

    # 非 oneOf 或包含异常分支的 schema 安全跳过，不抛异常。
    plain = {"type": "object", "properties": {"x": {"type": "string"}}}
    assert filter_api_schema_for_user(plain, is_allowed=lambda _op: True) == plain
    malformed = {
        "type": "object",
        "properties": {"operation_id": {"type": "string", "enum": ["a"]}},
        "oneOf": ["not-a-dict", {"properties": {"operation_id": {"const": 123}}}],
    }
    cleaned = filter_api_schema_for_user(malformed, is_allowed=lambda _op: True)
    assert cleaned["oneOf"] == []
    assert cleaned["properties"]["operation_id"]["enum"] == []


def test_per_key_read_only_scopes_annotations_origin_and_rate_limit(mcpkey_case, monkeypatch) -> None:
    """
    验证单把密钥只读/分类子集收敛（含超管降权）、工具 annotations、Origin 防护与按密钥 429 限流。
    """
    case = mcpkey_case
    DEFAULT_MCP_KEY_RATE_LIMITER.reset()

    # 1. 超管签发只读密钥与分类受限密钥，均只收敛不提权；普通用户声明未拥有的 manage 也会被交集剔除。
    admin_ro = case.service.create_key(1, case.owners["admin"], name="Admin RO", read_only=True)
    admin_search = case.service.create_key(
        1,
        case.owners["admin"],
        name="Admin Search Only",
        scopes=["discovery", "search"],
    )
    alice_narrow = case.service.create_key(
        101,
        case.owners["alice"],
        name="Alice Narrow",
        scopes=["subscribe", "manage"],
    )
    assert admin_ro.read_only is True
    assert admin_search.scopes == ["discovery", "search"]
    assert alice_narrow.scopes == ["subscribe", "manage"]

    eff_super, eff_perms = effective_mcp_permissions(
        False,
        {"discovery": True, "search": True, "subscribe": True, "manage": False},
        read_only=False,
        scopes=alice_narrow.scopes,
    )
    assert eff_super is False
    assert eff_perms["subscribe"] is True
    assert eff_perms["manage"] is False
    assert eff_perms["search"] is False

    class _FakeReadLogTool(MoviePilotTool):
        """
        测试用只读诊断工具，用于核验 readOnlyHint 注解。
        """

        name: str = "read_log"
        description: str = "只读日志工具"
        require_admin: bool = True

        async def run(self, **kwargs) -> str:
            """
            返回模拟日志内容。
            """
            return "log-ok"

    api_tool = MoviePilotApiTool(session_id="test", user_id="api_user")
    manager = MoviePilotToolsManager(
        session_id="mcp-best-practices",
        user_id="api_user",
        data=SimpleNamespace(users=_AsyncUserLookupAdapter(case.factory)),
    )
    manager.tools = [
        api_tool,
        _FakeAdminOnlyTool(session_id="test", user_id="api_user"),
        _FakeReadLogTool(session_id="test", user_id="api_user"),
    ]
    monkeypatch.setattr(mcp, "moviepilot_tool_manager", manager)

    captured: list[dict[str, object]] = []

    async def fake_execute(self, operation_id, *, path_params=None, query=None, body=None):
        """
        记录放行后的真实执行身份。
        """
        captured.append({"operation_id": operation_id, "user_id": self._context.user_id, "is_admin": self._context.is_admin})
        return json.dumps({"success": True, "operation_id": operation_id})

    app = FastAPI()
    app.include_router(mcp.router, prefix="/api/v1/mcp")
    runtime = HostRuntime.__new__(HostRuntime)
    object.__setattr__(runtime, "authentication", SimpleNamespace(mcp_key_scope=case.scope))
    app.state.host_runtime = runtime

    monkeypatch.setattr(
        "app.api.dependencies.mcpkey.get_runtime_setting",
        lambda key: "https://mp.example.com" if key == "APP_DOMAIN" else None,
    )

    with patch("app.agent.tools.impl.api.MoviePilotApiExecutor.execute", new=fake_execute), TestClient(app) as client:
        # 2. 超管只读密钥：只见 moviepilot_api 且注解 readOnlyHint=True；写操作不可见且硬调被拒。
        ro_list = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": admin_ro.secret},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert ro_list.status_code == 200
        ro_tools = ro_list.json()["result"]["tools"]
        assert [t["name"] for t in ro_tools] == ["moviepilot_api"]
        assert ro_tools[0]["annotations"]["readOnlyHint"] is True
        assert ro_tools[0]["annotations"]["destructiveHint"] is False
        ro_ops = set(ro_tools[0]["inputSchema"]["properties"]["operation_id"]["enum"])
        assert "media.search" in ro_ops and "subscription.list" in ro_ops
        assert "subscription.add" not in ro_ops and "download.add" not in ro_ops

        ro_write = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": admin_ro.secret},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "subscription.add", "body": {"name": "X", "type": "电影"}}},
            },
        )
        assert json.loads(ro_write.json()["result"]["content"][0]["text"])["error"] == "permission_denied"
        assert captured == []

        ro_read = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": admin_ro.secret},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "subscription.list"}},
            },
        )
        assert json.loads(ro_read.json()["result"]["content"][0]["text"])["success"] is True
        assert captured[-1] == {"operation_id": "subscription.list", "user_id": "1", "is_admin": False}

        # 3. 超管分类子集密钥（仅 discovery/search）：禁止订阅写与系统管理。
        scoped_sub = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": admin_search.secret},
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "subscription.list"}},
            },
        )
        assert json.loads(scoped_sub.json()["result"]["content"][0]["text"])["error"] == "permission_denied"

        # 4. 未降权超管个人密钥可见完整工具与准确的 read_log / database_operation annotations。
        admin_full = case.service.create_key(1, case.owners["admin"], name="Admin Full")
        full_list = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": admin_full.secret},
            json={"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}},
        )
        by_name = {t["name"]: t for t in full_list.json()["result"]["tools"]}
        assert by_name["read_log"]["annotations"]["readOnlyHint"] is True
        assert by_name["database_operation"]["annotations"]["destructiveHint"] is True
        assert by_name["moviepilot_api"]["annotations"]["readOnlyHint"] is False

        # 5. Streamable HTTP Origin 校验：非法/跨站 Origin 返回 403，同源与 APP_DOMAIN 放行。
        ping = {"jsonrpc": "2.0", "id": 6, "method": "ping", "params": {}}
        assert client.post("/api/v1/mcp", headers={"X-API-KEY": admin_ro.secret, "Origin": "https://evil.example"}, json=ping).status_code == 403
        assert client.post("/api/v1/mcp", headers={"X-API-KEY": admin_ro.secret, "Origin": "javascript:alert(1)"}, json=ping).status_code == 403
        assert client.post("/api/v1/mcp", headers={"X-API-KEY": admin_ro.secret, "Origin": "http://testserver"}, json=ping).status_code == 200
        assert client.post("/api/v1/mcp", headers={"X-API-KEY": admin_ro.secret, "Origin": "https://mp.example.com"}, json=ping).status_code == 200

        # 6. 按密钥滑动窗口限流返回 429 与 Retry-After 头。
        tiny_clock = [100.0]
        limiter = McpKeyRateLimiter(max_requests=2, window_seconds=30.0, max_keys=16, clock=lambda: tiny_clock[0])
        monkeypatch.setattr("app.api.dependencies.mcpkey.DEFAULT_MCP_KEY_RATE_LIMITER", limiter)
        assert client.post("/api/v1/mcp", headers={"X-API-KEY": admin_ro.secret}, json=ping).status_code == 200
        assert client.post("/api/v1/mcp", headers={"X-API-KEY": admin_ro.secret}, json=ping).status_code == 200
        limited = client.post("/api/v1/mcp", headers={"X-API-KEY": admin_ro.secret}, json=ping)
        assert limited.status_code == 429
        assert int(limited.headers["retry-after"]) >= 1
        # 其它密钥互不影响。
        assert client.post("/api/v1/mcp", headers={"X-API-KEY": admin_search.secret}, json=ping).status_code == 200
        # 窗口滑过后恢复。
        tiny_clock[0] += 31.0
        assert client.post("/api/v1/mcp", headers={"X-API-KEY": admin_ro.secret}, json=ping).status_code == 200
