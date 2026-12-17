"""
全局 API_TOKEN 的 MCP 调用方归因、Streamable HTTP 会话追踪、可检索审计日志、
agentinvocation 写回执与 MCP_API_TOKEN_WRITE_ENABLE 只读开关集成回归。
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.adapters.web.security import access
from app.agent.tools.base import MoviePilotTool, ToolExecutionTimeoutError
from app.agent.tools.impl.api import MoviePilotApiTool
from app.agent.tools.manager import MoviePilotToolsManager
from app.api.context import get_host_runtime, get_sync_session
from app.api.dependencies.auth import (
    get_current_active_superuser,
    get_current_user,
)
from app.api.endpoints import mcp, mcpkey
from app.application.security import auth as security_auth
from app.application.security import mcpaudit
from app.application.security.mcpaudit import (
    MCP_CLIENT_ID_HEADER,
    MCP_SESSION_ID_HEADER,
    McpAuditEntry,
    McpAuditStore,
    McpSessionStore,
    is_mcp_api_token_write_enabled,
    resolve_mcp_session_id,
    sanitize_client_ip,
    sanitize_mcp_client_id,
    sanitize_mcp_label,
    sanitize_mcp_session_id,
    sanitize_user_agent,
    stable_session_slug,
)
from app.db.adapters.invocation import TransactionalInvocationRepository
from app.db.adapters.user import SqlAlchemyUserRepository
from app.db.base import Base
from app.db.models import load_all_models
from app.db.models.agentinvocation import AgentInvocation
from app.db.models.user import User
from app.schemas.token import TokenPayload


class _FakeReadLogTool(MoviePilotTool):
    """
    测试用只读日志诊断工具。
    """

    name: str = "read_log"
    description: str = "读取系统日志"
    require_admin: bool = True

    async def run(self, **kwargs) -> str:
        """
        返回模拟日志文本。
        """
        return json.dumps({"success": True, "lines": ["ok"]})


class _FakeDatabaseTool(MoviePilotTool):
    """
    测试用管理员数据库操作工具。
    """

    name: str = "database_operation"
    description: str = "执行数据库工具操作"
    require_admin: bool = True

    async def run(self, **kwargs) -> str:
        """
        返回模拟数据库操作结果，支持按参数触发异常或超时以覆盖失败分支。
        """
        mode = kwargs.get("action")
        if mode == "boom":
            raise RuntimeError("db failure")
        if mode == "timeout":
            raise ToolExecutionTimeoutError("database_operation 执行超时")
        return json.dumps({"success": True, "tool": "database_operation", "action": mode})


class _FakeBrowserTool(MoviePilotTool):
    """
    测试用非只读宿主辅助工具。
    """

    name: str = "browse_webpage"
    description: str = "宿主网页浏览工具"
    require_admin: bool = False

    async def run(self, **kwargs) -> str:
        """
        返回模拟网页抓取结果。
        """
        return json.dumps({"success": True, "tool": "browse_webpage"})


class _AsyncUserLookup:
    """
    把隔离测试 SQLite 的同步 Session 工厂适配为异步用户查询端口。
    """

    def __init__(self, factory: sessionmaker) -> None:
        """
        保存隔离数据库的 Session 工厂。

        :param factory: 指向临时测试数据库的 SQLAlchemy sessionmaker
        """
        self._factory = factory

    async def async_get_by_id(self, user_id: int):
        """
        按主键查询测试用户快照。

        :param user_id: 本地用户主键
        :return: 用户快照或 None
        """
        with self._factory() as session:
            return SqlAlchemyUserRepository(session).get_by_id(user_id)

    async def async_list_all(self):
        """
        返回隔离库中全部用户快照，供管理员集成解析有效超级管理员。

        :return: 用户快照列表
        """
        with self._factory() as session:
            return SqlAlchemyUserRepository(session).list_all()


@pytest.fixture()
def audit_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """
    构造隔离的 SQLite 写回执仓库、临时审计 JSONL 存储与独立 MCP 会话缓存。
    """
    load_all_models()
    db_file = tmp_path / "mcp_audit.sqlite"
    engine = sa.create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(
        engine,
        tables=[User.__table__, AgentInvocation.__table__],
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with factory() as session:
        session.add(
            User(
                id=1,
                name="admin",
                email="admin@example.com",
                hashed_password="x",
                is_active=True,
                is_superuser=True,
                permissions={},
            )
        )
        session.commit()

    invocations = TransactionalInvocationRepository(factory)
    session_store = McpSessionStore()
    audit_store = McpAuditStore(log_path=tmp_path / "mcp_audit.jsonl")
    monkeypatch.setattr(mcp, "DEFAULT_MCP_SESSION_STORE", session_store)
    monkeypatch.setattr(mcp, "DEFAULT_MCP_AUDIT_STORE", audit_store)
    monkeypatch.setattr(mcpaudit, "DEFAULT_MCP_AUDIT_STORE", audit_store)
    token = "global-test-token-1234567890"
    monkeypatch.setattr(
        access,
        "get_runtime_setting",
        lambda key, default=None: token if key == "API_TOKEN" else default,
    )
    monkeypatch.setattr(
        access,
        "validate_api_credential_identity",
        lambda: TokenPayload(sub=1, username="admin", super_user=True),
    )
    monkeypatch.setattr(
        security_auth,
        "build_superuser_token_payload",
        lambda: TokenPayload(sub=1, username="admin", super_user=True),
    )
    runtime_settings: dict[str, object] = {
        "API_TOKEN_LABEL": "",
        "MCP_API_TOKEN_WRITE_ENABLE": True,
        "APP_DOMAIN": "",
        "LOG_PATH": tmp_path,
    }

    def _fake_get_setting(key: str, default=None):
        return runtime_settings.get(key, default)

    monkeypatch.setattr(mcpaudit, "get_runtime_setting", _fake_get_setting)

    api_tool = MoviePilotApiTool(session_id="init-unused", user_id="api_user")
    manager = MoviePilotToolsManager(
        session_id="init-unused",
        user_id="api_user",
        data=SimpleNamespace(users=_AsyncUserLookup(factory), invocations=invocations),
    )
    manager.tools = [
        api_tool,
        _FakeReadLogTool(session_id="init-unused", user_id="api_user"),
        _FakeDatabaseTool(session_id="init-unused", user_id="api_user"),
        _FakeBrowserTool(session_id="init-unused", user_id="api_user"),
    ]
    monkeypatch.setattr(mcp, "moviepilot_tool_manager", manager)

    try:
        yield SimpleNamespace(
            engine=engine,
            factory=factory,
            invocations=invocations,
            session_store=session_store,
            audit_store=audit_store,
            runtime_settings=runtime_settings,
            manager=manager,
            token="global-test-token-1234567890",
            audit_file=tmp_path / "mcp_audit.jsonl",
        )
    finally:
        engine.dispose()


def test_sanitizers_and_stable_session_id_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    清洗函数应剔除控制字符并防止日志注入，会话 ID 解析应按优先级稳定归因且永不退化为裸随机串。
    """
    assert sanitize_mcp_client_id(" openclaw-prod:1 ") == "openclaw-prod:1"
    assert sanitize_mcp_client_id("bad\nclient") is None
    assert sanitize_mcp_client_id("-starts-with-dash") is None
    assert sanitize_mcp_client_id("a" * 65) is None
    assert sanitize_mcp_client_id(None) is None

    assert sanitize_mcp_session_id(" mcp_abc-123:def ") == "mcp_abc-123:def"
    assert sanitize_mcp_session_id("bad session id") is None
    assert sanitize_mcp_session_id("") is None

    assert sanitize_mcp_label("  生产\r\n助手\tA  ") == "生产 助手 A"
    assert sanitize_mcp_label("   \n\t ") is None
    assert sanitize_user_agent("Agent/1.0\r\nX-Inject: 1") == "Agent/1.0 X-Inject: 1"
    assert sanitize_client_ip(" 192.168.1.20\n") == "192.168.1.20"

    assert stable_session_slug("openclaw-prod") == "openclaw-prod"
    zh_slug_a = stable_session_slug("生产监控A")
    zh_slug_b = stable_session_slug("生产监控B")
    assert zh_slug_a is not None and zh_slug_b is not None
    assert zh_slug_a != zh_slug_b
    assert zh_slug_a.isascii() and zh_slug_b.isascii()
    mixed_a = stable_session_slug("prod 监控A")
    mixed_b = stable_session_slug("prod 监控B")
    assert mixed_a is not None and mixed_b is not None
    assert mixed_a != mixed_b and mixed_a.startswith("prod-")

    store = McpSessionStore()
    named_session = store.create(
        principal_binding="admin_integration",
        client_name="Claude Code",
        client_version="1.2.3",
    )
    unnamed_session = store.create(principal_binding="admin_integration")

    assert resolve_mcp_session_id(mode="user_key", key_id="k-1", client_id="ignored") == "mcp-key:k-1"
    assert (
        resolve_mcp_session_id(
            mode="admin_integration",
            client_id="worker-01",
            session_record=named_session,
            token_label="prod-label",
        )
        == "mcp-api:worker-01"
    )
    session_with_name = resolve_mcp_session_id(
        mode="admin_integration",
        session_record=named_session,
        token_label="prod-label",
    )
    assert session_with_name.startswith("mcp-api:Claude-Code:")
    session_without_name = resolve_mcp_session_id(
        mode="admin_integration",
        session_record=unnamed_session,
        token_label="prod-label",
    )
    assert session_without_name.startswith("mcp-api:session:")
    assert resolve_mcp_session_id(mode="admin_integration", token_label="prod-bot") == "mcp-api:prod-bot"
    assert resolve_mcp_session_id(mode="admin_integration") == "mcp-api:global"

    for raw_value, expected in (
        (None, True),
        (True, True),
        (False, False),
        ("true", True),
        ("1", True),
        ("false", False),
        ("0", False),
        ("no", False),
        ("off", False),
    ):
        monkeypatch.setattr(mcpaudit, "get_runtime_setting", lambda _k, _d=None, v=raw_value: v)
        assert is_mcp_api_token_write_enabled() is expected


def test_mcp_session_store_isolation_ttl_and_lru_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Streamable HTTP 会话必须按认证主体隔离、支持删除与空闲 TTL 过期，并在超限时按 LRU 淘汰。
    """
    clock = [1000.0]
    monkeypatch.setattr(mcpaudit.time, "monotonic", lambda: clock[0])

    store = McpSessionStore(max_entries=2, ttl_seconds=60.0)
    s1 = store.create(principal_binding="admin_integration", client_name="ClientA")
    s2 = store.create(principal_binding="user_key:u-1", client_name="ClientB")

    # 跨主体访问或删除必须被隔离。
    assert store.get(s1.mcp_session_id, principal_binding="user_key:u-1") is None
    assert store.delete(s1.mcp_session_id, principal_binding="user_key:u-1") is False
    assert store.get(s1.mcp_session_id, principal_binding="admin_integration") is not None

    # 触达 s1 后 s2 成为最旧项，创建 s3 时应淘汰 s2 而保留 s1。
    clock[0] += 10.0
    assert store.get(s1.mcp_session_id, principal_binding="admin_integration") is not None
    s3 = store.create(principal_binding="admin_integration", client_name="ClientC")
    assert store.get(s2.mcp_session_id, principal_binding="user_key:u-1") is None
    assert store.get(s1.mcp_session_id, principal_binding="admin_integration") is not None
    assert store.get(s3.mcp_session_id, principal_binding="admin_integration") is not None

    # 显式删除后失效。
    assert store.delete(s3.mcp_session_id, principal_binding="admin_integration") is True
    assert store.get(s3.mcp_session_id, principal_binding="admin_integration") is None

    # 超过 TTL 自动失效。
    clock[0] += 61.0
    assert store.get(s1.mcp_session_id, principal_binding="admin_integration") is None

    store.clear()


def test_mcp_audit_store_rotation_filtering_and_resilience(tmp_path: Path) -> None:
    """
    审计日志存储应按字节上限自动轮转、跨备份倒序检索、正确处理损坏行并在路径不可写时 fail-open。
    """
    log_file = tmp_path / "mcp_audit.jsonl"
    store = McpAuditStore(log_path=log_file, max_bytes=1500, backup_count=5)
    base_ts = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)

    for index in range(12):
        entry = McpAuditEntry(
            timestamp=(base_ts + timedelta(minutes=index)).isoformat(),
            invocation_id=f"inv-{index:02d}",
            auth_mode="admin_integration" if index % 2 == 0 else "user_key",
            token_label="prod-token" if index % 2 == 0 else None,
            key_id=None if index % 2 == 0 else f"key-{index}",
            key_name=None if index % 2 == 0 else f"Key {index}",
            user_id=None if index % 2 == 0 else 1,
            username=None if index % 2 == 0 else "admin",
            session_id=f"mcp-api:client-{index % 3}",
            mcp_session_id=None,
            client_id=f"client-{index % 3}",
            client_name="OpenClaw",
            client_version="1.0",
            client_ip="127.0.0.1",
            user_agent="OpenClaw/1.0",
            transport="jsonrpc",
            tool_name="moviepilot_api",
            operation_id="subscription.add" if index % 3 == 0 else "media.search",
            effect="reversible_write" if index % 3 == 0 else "safe_read",
            is_write=(index % 3 == 0),
            read_only=False,
            outcome="executed" if index < 10 else "denied_read_only",
            duration_ms=10 + index,
            input_summary='{"operation_id":"demo"}',
        )
        assert store.append(entry) is True

    # 已发生轮转且保留备份文件。
    assert log_file.is_file()
    assert log_file.with_name("mcp_audit.jsonl.1").is_file()

    # 混入一条损坏 JSONL 行不应破坏检索。
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write("{corrupted-json\n")
        handle.write('{"auth_mode":"invalid"}\n')

    all_items, has_more = store.query(limit=5)
    assert len(all_items) == 5
    assert has_more is True
    assert [item.invocation_id for item in all_items] == ["inv-11", "inv-10", "inv-09", "inv-08", "inv-07"]

    writes, _ = store.query(only_writes=True, limit=20)
    assert all(item.is_write for item in writes)
    assert [item.invocation_id for item in writes] == ["inv-09", "inv-06", "inv-03", "inv-00"]

    filtered, _ = store.query(
        auth_mode="admin_integration",
        operation_id="subscription.add",
        client_id="client-0",
        since="2026-12-17T10:05:00Z",
    )
    assert [item.invocation_id for item in filtered] == ["inv-06"]

    with pytest.raises(ValueError):
        store.query(since="not-a-timestamp")

    # 目录路径冲突时 fail-open 返回 False，不抛出异常。
    blocked_path = tmp_path / "blocked_dir"
    blocked_path.mkdir()
    failing_store = McpAuditStore(log_path=blocked_path)
    assert failing_store.append(all_items[0]) is False


def test_global_api_token_initialize_session_client_id_and_agent_headers(audit_env) -> None:
    """
    全局 API_TOKEN 经 initialize 握手签发 Mcp-Session-Id 后，后续 tools/call 应稳定传播
    mcp-api:... 会话标识到内部执行器，仅记录直连 IP（忽略 X-Forwarded-For），并在 DELETE 后清理会话。
    """
    audit_env.runtime_settings["API_TOKEN_LABEL"] = "生产监控助手"
    captured_sessions: list[dict[str, object]] = []

    async def fake_execute(self, operation_id, *, path_params=None, query=None, body=None):
        """
        记录内部 API 执行器收到的会话与来源上下文。
        """
        captured_sessions.append(
            {
                "operation_id": operation_id,
                "session_id": self._context.session_id,
                "source": self._context.source,
                "user_id": self._context.user_id,
            }
        )
        return json.dumps({"success": True, "operation_id": operation_id})

    app = FastAPI()
    app.include_router(mcp.router, prefix="/api/v1/mcp")

    with patch("app.agent.tools.impl.api.MoviePilotApiExecutor.execute", new=fake_execute), TestClient(app) as client:
        # 1. initialize 握手下发 Mcp-Session-Id，并清洗控制字符与忽略伪造转发 IP。
        init_resp = client.post(
            "/api/v1/mcp",
            headers={
                "X-API-KEY": audit_env.token,
                "X-Forwarded-For": "203.0.113.99",
                "User-Agent": "OpenClaw/2.1\r\nFakeHeader: x",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "clientInfo": {"name": "OpenClaw", "version": "2.1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        mcp_session_id = init_resp.headers.get(MCP_SESSION_ID_HEADER)
        assert mcp_session_id is not None and mcp_session_id.startswith("mcp_")

        # 2. 携带 Mcp-Session-Id 调用 tools/call，会话标识应包含客户端名称且不再是裸 32 位 hex。
        call_1 = client.post(
            "/api/v1/mcp",
            headers={
                "X-API-KEY": audit_env.token,
                MCP_SESSION_ID_HEADER: mcp_session_id,
                "X-Forwarded-For": "198.51.100.77",
                "User-Agent": "OpenClaw/2.1\nInjected",
            },
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "media.search", "query": {"title": "三体"}}},
            },
        )
        assert call_1.status_code == 200
        assert call_1.json()["result"].get("isError") is not True
        assert captured_sessions[-1]["session_id"] == f"mcp-api:OpenClaw:{mcp_session_id.removeprefix('mcp_')[:12]}"
        assert captured_sessions[-1]["source"] == "api"

        # 3. 显式传入 X-MCP-Client-Id 时优先生成稳定 mcp-api:<client_id>；非法 X-MCP-Client-Id 被安全忽略。
        call_2 = client.post(
            "/api/v1/mcp",
            headers={
                "X-API-KEY": audit_env.token,
                MCP_SESSION_ID_HEADER: mcp_session_id,
                MCP_CLIENT_ID_HEADER: "automation-bot:prod",
            },
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "subscription.list"}},
            },
        )
        assert call_2.status_code == 200
        assert captured_sessions[-1]["session_id"] == "mcp-api:automation-bot:prod"

        call_invalid_cid = client.post(
            "/api/v1/mcp",
            headers={
                "X-API-KEY": audit_env.token,
                MCP_CLIENT_ID_HEADER: "bad\nclient-id",
            },
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "subscription.list"}},
            },
        )
        assert call_invalid_cid.status_code == 200
        # 无效 client_id 被丢弃，回退到配置好的 API_TOKEN_LABEL 稳定 ASCII 片段。
        fallback_session = str(captured_sessions[-1]["session_id"])
        assert fallback_session.startswith("mcp-api:lbl-") and fallback_session.isascii()

        # 4. DELETE /api/v1/mcp 释放会话后，再次携带旧 Mcp-Session-Id 不再命中旧 clientInfo。
        delete_resp = client.delete(
            "/api/v1/mcp",
            headers={"X-API-KEY": audit_env.token, MCP_SESSION_ID_HEADER: mcp_session_id},
        )
        assert delete_resp.status_code == 204
        audit_env.runtime_settings["API_TOKEN_LABEL"] = ""
        call_after_delete = client.post(
            "/api/v1/mcp",
            headers={"X-API-KEY": audit_env.token, MCP_SESSION_ID_HEADER: mcp_session_id},
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "subscription.list"}},
            },
        )
        assert call_after_delete.status_code == 200
        assert captured_sessions[-1]["session_id"] == "mcp-api:global"

    entries, _ = audit_env.audit_store.query(limit=10)
    assert len(entries) == 4
    by_session = {entry.session_id: entry for entry in entries}
    first_entry = by_session[f"mcp-api:OpenClaw:{mcp_session_id.removeprefix('mcp_')[:12]}"]
    assert first_entry.token_label == "生产监控助手"
    assert first_entry.client_name == "OpenClaw"
    assert first_entry.client_version == "2.1.0"
    assert first_entry.client_ip == "testclient"
    assert "198.51.100.77" not in (first_entry.client_ip or "")
    assert "\n" not in (first_entry.user_agent or "") and "\r" not in (first_entry.user_agent or "")

    second_entry = by_session["mcp-api:automation-bot:prod"]
    assert second_entry.client_id == "automation-bot:prod"
    assert second_entry.client_name == "OpenClaw"

    last_entry = by_session["mcp-api:global"]
    assert last_entry.mcp_session_id is None
    assert last_entry.client_name is None


def test_mcp_write_operations_persist_agentinvocation_and_redacted_audit(audit_env) -> None:
    """
    通过全局 API_TOKEN 执行的写操作应同时落盘 agentinvocation 持久回执与脱敏 mcp_audit.jsonl，
    只读查询不写入 agentinvocation，任何敏感参数与 API_TOKEN 均不得以明文落盘。
    """
    audit_env.runtime_settings["API_TOKEN_LABEL"] = "prod-bot"

    async def fake_execute(self, operation_id, *, path_params=None, query=None, body=None):
        """
        返回模拟业务执行结果。
        """
        return json.dumps({"success": True, "operation_id": operation_id})

    app = FastAPI()
    app.include_router(mcp.router, prefix="/api/v1/mcp")

    with patch("app.agent.tools.impl.api.MoviePilotApiExecutor.execute", new=fake_execute), TestClient(app) as client:
        headers = {
            "X-API-KEY": audit_env.token,
            MCP_CLIENT_ID_HEADER: "openclaw-prod",
        }
        # 1. 安全只读调用：写审计日志（is_write=False），不写 agentinvocation。
        r_read = client.post(
            "/api/v1/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "media.search", "query": {"title": "沙丘"}}},
            },
        )
        assert r_read.status_code == 200

        # 2. 订阅新增（写操作，包含敏感字段用于检验脱敏）。
        r_add = client.post(
            "/api/v1/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "moviepilot_api",
                    "arguments": {
                        "operation_id": "subscription.add",
                        "body": {
                            "name": "三体",
                            "type": "电视剧",
                            "api_key": "super-secret-api-key-xyz",
                            "password": "my-secret-password-999",
                        },
                    },
                },
            },
        )
        assert r_add.status_code == 200

        # 3. 订阅删除（破坏性写操作）。
        r_del = client.post(
            "/api/v1/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "moviepilot_api",
                    "arguments": {"operation_id": "subscription.delete", "path_params": {"subscribe_id": 42}},
                },
            },
        )
        assert r_del.status_code == 200

        # 4. 原生管理员工具写入成功、失败与超时分支均记录终态回执。
        for req_id, action in ((4, "run_ok"), (5, "boom"), (6, "timeout")):
            resp = client.post(
                "/api/v1/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": "database_operation", "arguments": {"action": action}},
                },
            )
            assert resp.status_code == 200

    with audit_env.factory() as session:
        rows = session.query(AgentInvocation).order_by(AgentInvocation.id.asc()).all()

    assert [row.tool_name for row in rows] == [
        "moviepilot_api:subscription.add",
        "moviepilot_api:subscription.delete",
        "database_operation",
        "database_operation",
        "database_operation",
    ]
    assert all(row.principal_id == "api_token:prod-bot" for row in rows)
    assert all(row.session_id == "mcp-api:openclaw-prod" for row in rows)
    assert [row.status for row in rows] == ["succeeded", "succeeded", "succeeded", "failed", "unknown"]

    raw_audit_text = audit_env.audit_file.read_text(encoding="utf-8")
    assert audit_env.token not in raw_audit_text
    assert "super-secret-api-key-xyz" not in raw_audit_text
    assert "my-secret-password-999" not in raw_audit_text
    assert "***" in raw_audit_text

    write_entries, _ = audit_env.audit_store.query(only_writes=True, limit=20)
    assert len(write_entries) == 5
    invocation_ids_from_audit = {entry.invocation_id for entry in write_entries}
    invocation_ids_from_db = {row.invocation_id for row in rows}
    assert invocation_ids_from_audit == invocation_ids_from_db


def test_mcp_api_token_write_disable_enforces_read_only_across_jsonrpc_and_rest(audit_env) -> None:
    """
    关闭 MCP_API_TOKEN_WRITE_ENABLE 后，全局 API_TOKEN 在 JSON-RPC 与 REST 入口均只能发现并调用
    只读诊断工具与 SAFE_READ 业务操作，写操作和 show_secrets 敏感读取必须被拒绝并记入审计；
    重新打开开关后立即恢复。
    """
    audit_env.runtime_settings["MCP_API_TOKEN_WRITE_ENABLE"] = False
    executed_ops: list[str] = []

    async def fake_execute(self, operation_id, *, path_params=None, query=None, body=None):
        """
        记录实际到达执行器的业务操作标识。
        """
        executed_ops.append(operation_id)
        return json.dumps({"success": True, "operation_id": operation_id})

    app = FastAPI()
    app.include_router(mcp.router, prefix="/api/v1/mcp")

    with patch("app.agent.tools.impl.api.MoviePilotApiExecutor.execute", new=fake_execute), TestClient(app) as client:
        headers = {"X-API-KEY": audit_env.token, MCP_CLIENT_ID_HEADER: "ro-observer"}

        # 1. tools/list 裁剪非只读工具与非 SAFE_READ operation，moviepilot_api 声明 readOnlyHint=True。
        list_resp = client.post(
            "/api/v1/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tools = {tool["name"]: tool for tool in list_resp.json()["result"]["tools"]}
        assert set(tools) == {"moviepilot_api", "read_log"}
        assert tools["moviepilot_api"]["annotations"]["readOnlyHint"] is True
        assert tools["moviepilot_api"]["annotations"]["destructiveHint"] is False
        allowed_ops = set(tools["moviepilot_api"]["inputSchema"]["properties"]["operation_id"]["enum"])
        assert {"media.search", "subscription.list", "config.system.get"}.issubset(allowed_ops)
        assert "subscription.add" not in allowed_ops
        assert "subscription.delete" not in allowed_ops
        assert "config.system.update" not in allowed_ops

        # REST 工具列表与详情同步隐藏非只读工具。
        assert client.get("/api/v1/mcp/tools/database_operation", headers=headers).status_code == 404
        rest_tools = client.get("/api/v1/mcp/tools", headers=headers)
        assert rest_tools.status_code == 200
        rest_payload = rest_tools.json()
        rest_items = rest_payload["data"] if isinstance(rest_payload, dict) else rest_payload
        assert {item["name"] for item in rest_items} == {"moviepilot_api", "read_log"}

        # 2. 安全只读操作（media.search、read_log）正常放行。
        ok_read = client.post(
            "/api/v1/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "moviepilot_api", "arguments": {"operation_id": "media.search", "query": {"title": "沙丘"}}},
            },
        )
        assert ok_read.status_code == 200
        assert ok_read.json()["result"].get("isError") is not True
        ok_diag = client.post(
            "/api/v1/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_log", "arguments": {}}},
        )
        assert ok_diag.status_code == 200
        assert ok_diag.json()["result"].get("isError") is not True

        # 3. JSON-RPC 硬调写操作、原生管理写工具和 show_secrets 敏感读取全部被拒。
        for req_id, tool_name, arguments in (
            (4, "moviepilot_api", {"operation_id": "subscription.add", "body": {"name": "三体"}}),
            (5, "database_operation", {"action": "query"}),
            (6, "moviepilot_api", {"operation_id": "config.system.get", "query": {"show_secrets": "true"}}),
        ):
            denied = client.post(
                "/api/v1/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}},
            )
            assert denied.status_code == 200
            assert denied.json()["result"]["isError"] is True
            assert "禁用" in denied.json()["result"]["content"][0]["text"]

        # 4. REST /tools/call 同样拒绝写操作并返回明确拒绝说明。
        rest_denied = client.post(
            "/api/v1/mcp/tools/call",
            headers=headers,
            json={"tool_name": "moviepilot_api", "arguments": {"operation_id": "subscription.delete", "path_params": {"subscribe_id": 1}}},
        )
        assert rest_denied.status_code == 200
        assert rest_denied.json()["success"] is False
        assert "禁用" in rest_denied.json()["message"]
        assert executed_ops == ["media.search"]

        # 5. 打开开关后立即生效，无需重启。
        audit_env.runtime_settings["MCP_API_TOKEN_WRITE_ENABLE"] = True
        restored = client.post(
            "/api/v1/mcp/tools/call",
            headers=headers,
            json={"tool_name": "moviepilot_api", "arguments": {"operation_id": "subscription.add", "body": {"name": "沙丘"}}},
        )
        assert restored.status_code == 200
        assert restored.json()["success"] is True
        assert executed_ops == ["media.search", "subscription.add"]

    denied_entries, _ = audit_env.audit_store.query(outcome="denied_read_only", limit=10)
    assert len(denied_entries) == 4
    assert {entry.transport for entry in denied_entries} == {"jsonrpc", "rest"}
    assert all(entry.read_only is True for entry in denied_entries)


def test_mcp_audit_http_endpoint_filters_and_superuser_only_authorization(audit_env) -> None:
    """
    GET /api/v1/mcp/audit 仅允许本地网页登录超级管理员检索，拒绝匿名、API_TOKEN、个人密钥和渠道授权令牌，
    并支持按写操作、工具、操作标识、客户端与时间边界准确筛选。
    """
    base_ts = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
    for idx, (op_id, is_write, outcome, client_id) in enumerate(
        (
            ("media.search", False, "executed", "alpha"),
            ("subscription.add", True, "executed", "alpha"),
            ("subscription.delete", True, "denied_read_only", "beta"),
        )
    ):
        audit_env.audit_store.append(
            McpAuditEntry(
                timestamp=(base_ts + timedelta(seconds=idx)).isoformat(),
                invocation_id=f"inv-http-{idx}",
                auth_mode="admin_integration",
                token_label="prod-label",
                key_id=None,
                key_name=None,
                user_id=None,
                username=None,
                session_id=f"mcp-api:{client_id}",
                mcp_session_id=None,
                client_id=client_id,
                client_name="OpenClaw",
                client_version="2.0",
                client_ip="127.0.0.1",
                user_agent="OpenClaw/2.0",
                transport="jsonrpc",
                tool_name="moviepilot_api",
                operation_id=op_id,
                effect="reversible_write" if is_write else "safe_read",
                is_write=is_write,
                read_only=(outcome == "denied_read_only"),
                outcome=outcome,
                duration_ms=5 + idx,
                input_summary=f'{{"operation_id":"{op_id}"}}',
            )
        )

    app = FastAPI()
    app.include_router(mcpkey.audit_router, prefix="/api/v1/mcp")
    app.include_router(mcp.router, prefix="/api/v1/mcp")
    app.dependency_overrides[get_sync_session] = lambda: None
    app.dependency_overrides[get_host_runtime] = lambda: SimpleNamespace(
        authentication=SimpleNamespace(
            user_repository=lambda _db: SimpleNamespace(
                get_by_id=lambda uid: SimpleNamespace(
                    id=uid,
                    name="admin",
                    is_active=True,
                    is_superuser=True,
                    account_type="local",
                    authorization_id=None,
                )
            )
        )
    )

    # 1. 无认证、个人密钥返回 401；全局 API_TOKEN（请求头或查询参数）必须被 403 拒绝。
    with TestClient(app) as client:
        assert client.get("/api/v1/mcp/audit").status_code == 401
        assert client.get("/api/v1/mcp/audit", headers={"Authorization": "Bearer mpm_fake.secret"}).status_code == 401
        assert client.get("/api/v1/mcp/audit", headers={"X-API-KEY": audit_env.token}).status_code == 403
        assert client.get(f"/api/v1/mcp/audit?apikey={audit_env.token}").status_code == 403
        assert client.get(f"/api/v1/mcp/audit?token={audit_env.token}").status_code == 403

    # 2. 本地普通非超管用户返回 403。
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=2,
        name="alice",
        is_active=True,
        is_superuser=False,
        account_type="local",
        authorization_id=None,
    )
    with TestClient(app) as client:
        assert client.get("/api/v1/mcp/audit").status_code == 403

    # 3. 渠道授权的超级管理员令牌必须返回 403。
    app.dependency_overrides[get_current_active_superuser] = lambda: SimpleNamespace(
        id=1,
        name="admin",
        is_superuser=True,
        account_type="local",
        authorization_id="channel-auth-1",
    )
    with TestClient(app) as client:
        assert client.get("/api/v1/mcp/audit").status_code == 403

    # 4. 本地网页超级管理员可按条件检索并附带禁止缓存头。
    app.dependency_overrides[get_current_active_superuser] = lambda: SimpleNamespace(
        id=1,
        name="admin",
        is_superuser=True,
        account_type="local",
        authorization_id=None,
    )
    with TestClient(app) as client:
        resp = client.get("/api/v1/mcp/audit", params={"only_writes": "true", "limit": 1})
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "no-store, private"
        payload = resp.json()
        assert payload["success"] is True
        assert payload["data"]["has_more"] is True
        assert len(payload["data"]["items"]) == 1
        assert payload["data"]["items"][0]["operation_id"] == "subscription.delete"
        assert payload["data"]["items"][0]["outcome"] == "denied_read_only"

        filtered = client.get(
            "/api/v1/mcp/audit",
            params={"client_id": "alpha", "operation_id": "subscription.add"},
        )
        assert filtered.status_code == 200
        assert [item["invocation_id"] for item in filtered.json()["data"]["items"]] == ["inv-http-1"]

        bad_since = client.get("/api/v1/mcp/audit", params={"since": "invalid-date"})
        assert bad_since.status_code == 422


def test_concurrent_api_token_requests_do_not_bleed_session_context(audit_env) -> None:
    """
    并发调用 MoviePilotToolsManager.call_tool 时，不同请求的 session_id 与 user_id
    必须保持严格隔离，且不得改写管理器共享的基础策略上下文。
    """
    observed: list[tuple[str, str]] = []

    async def slow_execute(self, operation_id, *, path_params=None, query=None, body=None):
        """
        引入异步切换以放大并发交叉窗口，校验会话隔离。
        """
        title = str((query or {}).get("title") or "")
        await asyncio.sleep(0.02 if title == "first" else 0.005)
        observed.append((title, self._context.session_id))
        return json.dumps({"success": True, "title": title, "session_id": self._context.session_id})

    async def _run_concurrent():
        with patch("app.agent.tools.impl.api.MoviePilotApiExecutor.execute", new=slow_execute):
            await asyncio.gather(
                audit_env.manager.call_tool(
                    "moviepilot_api",
                    {"operation_id": "media.search", "query": {"title": "first"}},
                    session_id="mcp-api:client-first",
                    user_id="api_token:first",
                    source="api",
                ),
                audit_env.manager.call_tool(
                    "moviepilot_api",
                    {"operation_id": "media.search", "query": {"title": "second"}},
                    session_id="mcp-api:client-second",
                    user_id="api_token:second",
                    source="api",
                ),
            )

    asyncio.run(_run_concurrent())
    assert dict(observed) == {
        "first": "mcp-api:client-first",
        "second": "mcp-api:client-second",
    }
    assert audit_env.manager._policy_context is not None
    assert audit_env.manager._policy_context.session_id == "init-unused"
