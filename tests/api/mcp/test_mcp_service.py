"""纯 MCP 服务、完整 API Schema 和个人密钥边界回归。"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.mcp import McpService, load_api_schema
from app.application.mcpapi import resolve_api_route
from app.application.security.mcpkey import McpApiKeyRecord, McpKeyAuthService
from app.application.security.user import UserSnapshot


class _FakeKeyTransaction:
    """个人 MCP 密钥用例使用的最小内存事务替身。"""

    def __init__(self, user: UserSnapshot) -> None:
        """保存用户快照并初始化空密钥记录。"""
        self.user = user
        self.records: dict[str, McpApiKeyRecord] = {}

    def get_user(self, user_id: int, *, lock: bool = False) -> UserSnapshot | None:
        """返回匹配的用户快照。"""
        return self.user if self.user.id == user_id else None

    def get_key(self, key_id: str) -> McpApiKeyRecord | None:
        """按密钥 ID 读取内存记录。"""
        return self.records.get(key_id)

    def list_keys(self, user_id: int, owner: str) -> list[McpApiKeyRecord]:
        """返回当前用户的内存密钥记录。"""
        return [item for item in self.records.values() if item.user_id == user_id and item.owner == owner]

    def stage_create(self, record: McpApiKeyRecord, *, now: float, limit: int) -> bool:
        """写入内存密钥记录并模拟数量上限。"""
        if len(self.records) >= limit:
            return False
        self.records[record.key_id] = record
        return True

    def stage_delete(self, key_id: str, owner: str) -> bool:
        """按密钥和账号身份删除内存记录。"""
        record = self.records.get(key_id)
        if record is None or record.owner != owner:
            return False
        del self.records[key_id]
        return True

    def stage_touch_last_used(self, key_id: str, owner: str, used_at: float) -> None:
        """更新内存记录的最近使用时间。"""
        record = self.records[key_id]
        self.records[key_id] = replace(record, last_used_at=used_at)

    def commit(self) -> None:
        """内存事务无需额外提交。"""


@pytest.mark.asyncio
async def test_tools_list_contains_all_registered_api_operations() -> None:
    """MCP tools/list 必须继续暴露完整的 MoviePilot API operation 合同。"""
    response = await McpService(AsyncMock()).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    tool = response.payload["result"]["tools"][0]
    assert tool["name"] == "moviepilot_api"
    assert len(tool["inputSchema"]["oneOf"]) == 229
    assert tool["annotations"]["destructiveHint"] is True
    operation_ids = {
        branch["properties"]["operation_id"]["const"]
        for branch in tool["inputSchema"]["oneOf"]
    }
    assert "slash.run" not in operation_ids
    assert "site.cookie.update" not in operation_ids
    assert "recommendation.list" in operation_ids
    assert {"filter.draft", "filter.draft.check", "filter.draft.save"} <= operation_ids
    assert resolve_api_route("site.list").path == "/api/v1/site/query"
    assert resolve_api_route("storage.list").path == "/api/v1/storage/list"


@pytest.mark.asyncio
async def test_tools_call_uses_canonical_api_arguments() -> None:
    """MCP 调用应按生成的 Schema 补齐 API 默认参数后再交给执行器。"""

    class FakeExecutor:
        """记录 API 调度参数的异步替身。"""

        def __init__(self) -> None:
            """初始化最后一次调用记录。"""
            self.call: tuple[object, dict[str, object]] | None = None

        async def execute(self, operation_id: str, **kwargs: object) -> str:
            """保存规范化后的 operation 调用并返回 JSON 文本。"""
            self.call = operation_id, kwargs
            return '{"success":true}'

    executor = FakeExecutor()
    service = McpService(executor)  # type: ignore[arg-type]
    response = await service.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "moviepilot_api",
                "arguments": {"operation_id": "media.search", "query": {"title": "测试"}},
            },
        }
    )

    assert response.payload["result"]["isError"] is False
    assert executor.call is not None
    assert executor.call[0] == "media.search"
    assert executor.call[1]["query"]["title"] == "测试"  # type: ignore[index]


@pytest.mark.asyncio
async def test_personal_read_only_key_cannot_call_write_operation() -> None:
    """个人只读密钥必须在 MCP 边界拒绝写操作。"""
    class Principal:
        """只读个人 MCP 主体替身。"""

        mode = "user_key"
        effective_read_only = True
        is_admin = False
        effective_permissions: dict[str, object] = {}
        user = None

    class Executor:
        """不应被只读拒绝路径调用的执行器。"""

        async def execute(self, *args: object, **kwargs: object) -> str:
            """如果调用到这里则测试失败。"""
            raise AssertionError("read-only personal MCP key reached executor")

    service = McpService(Executor())  # type: ignore[arg-type]
    response = await service.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "moviepilot_api",
                "arguments": {"operation_id": "subscription.add", "body": {}},
            },
        },
        principal=Principal(),
    )

    assert response.payload["error"]["code"] == -32003


@pytest.mark.asyncio
async def test_global_read_only_switch_blocks_private_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """全局 API_TOKEN 只读开关也必须拒绝私有结果读取。"""

    class Executor:
        """不应被全局只读拒绝路径调用的执行器。"""

        async def execute(self, *args: object, **kwargs: object) -> str:
            """如果调用到这里则测试失败。"""
            raise AssertionError("global read-only MCP key reached executor")

    monkeypatch.setattr(
        "app.application.mcp.is_mcp_api_token_write_enabled",
        lambda: False,
    )
    service = McpService(Executor())  # type: ignore[arg-type]
    response = await service.handle(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "moviepilot_api",
                "arguments": {"operation_id": "config.system.get"},
            },
        }
    )

    assert response.payload["error"]["code"] == -32003


@pytest.mark.asyncio
async def test_scoped_admin_key_filters_discovery_and_redacts_sites(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    降权的个人密钥只发现获准操作，调度签发降权令牌并剔除站点凭据。
    """
    token_factory = Mock(return_value="internal-jwt")
    monkeypatch.setattr("app.application.mcp.create_access_token", token_factory)
    executor = AsyncMock()
    executor.execute.return_value = '{"success":true,"data":[{"name":"site","cookie":"private","rss":"private"}]}'
    principal = SimpleNamespace(
        user=SimpleNamespace(id=7, name="alice", is_superuser=True),
        is_admin=False,
        effective_read_only=True,
        effective_permissions={"search": True},
    )
    service = McpService(executor)
    listed = await service.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, principal=principal)
    tool = listed.payload["result"]["tools"][0]
    operations = [item["properties"]["operation_id"]["const"] for item in tool["inputSchema"]["oneOf"]]
    assert not {"filter.draft", "filter.draft.check", "filter.draft.save"}.intersection(operations)
    assert operations == tool["inputSchema"]["properties"]["operation_id"]["enum"]
    assert "site.list" in operations
    assert "subscription.add" not in operations
    assert tool["annotations"]["readOnlyHint"]

    called = await service.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "moviepilot_api", "arguments": {"operation_id": "site.list"}},
        },
        principal=principal,
    )
    assert json.loads(called.payload["result"]["content"][0]["text"])["data"] == [{"name": "site"}]
    assert executor.execute.await_args.kwargs["bearer_token"] == "internal-jwt"
    assert token_factory.call_args.kwargs["super_user"] is False
    assert token_factory.call_args.kwargs["mcp_key_scoped"] is True


def test_personal_key_is_one_time_and_realtime() -> None:
    """个人密钥签发、认证和吊销应只保存摘要并读取最新用户身份。"""
    user = UserSnapshot(
        id=7,
        name="alice",
        email=None,
        is_active=True,
        is_superuser=False,
        avatar=None,
        is_otp=False,
        permissions={"discovery": True, "search": True, "subscribe": True, "manage": False},
        settings={},
        notification_identity="a" * 32,
    )
    transaction = _FakeKeyTransaction(user)

    @contextmanager
    def scope():
        """为每次服务调用提供同一内存事务替身。"""
        yield transaction

    service = McpKeyAuthService(scope, clock=lambda: 1000.0)
    created = service.create_key(user.id, user.notification_identity, name="Codex", read_only=True)
    assert created.secret.startswith("mpm_")
    record = transaction.records[str(created.key_id)]
    assert created.secret not in record.secret_digest
    grant = service.authenticate(created.secret)
    assert grant.record.read_only is True
    service.revoke_key(user.id, user.notification_identity, created.key_id)
    with pytest.raises(Exception):
        service.authenticate(created.secret)


def test_schema_resource_is_loaded_as_object() -> None:
    """MCP API Schema 资源应可在 Lite 运行时读取。"""
    schema = load_api_schema()
    assert schema["type"] == "object"
    assert schema["oneOf"]
