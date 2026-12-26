"""
版本历史传输模型的严格输入、同行回执与旧版兼容边界。

包含严格 DTO 及真实 ASGI、响应模型、共享 worker 和独占数据库的基础 HTTP 接线。
"""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException, Request
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.dependencies.agent import (
    get_agent_chat_persistence,
    get_agent_chat_service,
    get_agent_history_capabilities,
)
from app.api.dependencies.auth import get_current_active_user, require_agent_access
from app.api.endpoints import agent as agent_endpoint
from app.application.messaging.chat import AgentChatPersistenceService, AgentChatService
from app.db.adapters.chat import TransactionalAgentHistoryRepository
from app.db.models.agentchat import AgentChat
from app.db.models.agentinvocation import AgentInvocation
from app.db.oper.agentchat import AgentChatOper
from app.db.worker import DatabaseWorker
from app.schemas.agent import (
    AgentChatSessionDetail,
    AgentHistoryAcceptedReceipt,
    AgentHistoryCapabilities,
    AgentHistoryCommittedReceipt,
    AgentHistoryDisplaySaveRequest,
    AgentHistoryMessage,
    AgentHistoryMetadata,
    AgentHistoryPrepareRequest,
    AgentHistoryReadQuery,
    AgentHistoryUnknownReceipt,
)


def _uuid(number: int) -> str:
    """
    为合成输入生成独立的规范 UUID，不读取实际账号或数据库。
    """
    return str(UUID(int=number))


def _snapshot() -> dict:
    """
    返回包含未知、已准入及已提交三种事实的同一历史版本。
    """
    return {
        "version": 2,
        "display_epoch": _uuid(99),
        "display_revision": "9007199254740993",
        "turn_receipts": [
            {"client_turn_id": _uuid(1), "display_state": "unknown"},
            {"client_turn_id": _uuid(2), "display_state": "accepted",
             "server_turn_id": _uuid(20), "message_ids": [], "commit_revision": None},
            {"client_turn_id": _uuid(3), "display_state": "committed",
             "server_turn_id": _uuid(30), "message_ids": ["u", "a"],
             "commit_revision": "9007199254740992"},
        ],
    }


def test_history_metadata_roundtrip_preserves_each_receipt_and_large_revision():
    """
    超过 JavaScript 安全整数的版本及三个不同事实不能转换、折叠或丢字段。
    """
    wire = _snapshot()
    result = AgentHistoryMetadata.model_validate_json(AgentHistoryMetadata.model_validate(wire).model_dump_json())
    assert result.model_dump() == wire
    assert isinstance(result.turn_receipts[0], AgentHistoryUnknownReceipt)
    assert isinstance(result.turn_receipts[1], AgentHistoryAcceptedReceipt)
    assert isinstance(result.turn_receipts[2], AgentHistoryCommittedReceipt)


@pytest.mark.parametrize("value", [0, 1, True, 1.0, None, "", "00", "01", "-1", "+1", "1.0", "1e3", " 1", "1 ", "1\n", "１"])
def test_revision_rejects_noncanonical_text(value):
    """
    实际传输 DTO 拒绝数值、空白及非规范十进制。
    """
    wire = _snapshot()
    wire["display_revision"] = value
    with pytest.raises(ValidationError):
        AgentHistoryMetadata.model_validate(wire)


@pytest.mark.parametrize("value", [2, None, "", _uuid(99) + "\n", _uuid(99)[:-1], "A" * 36,
                                   "00000000-0000-0000-0000-0000000000AF", "0" * 32])
def test_epoch_rejects_uuid_coercion_or_noncanonical_identity(value):
    """
    实例身份必须保持原始规范文本，不能通过 UUID 自动转换认领另一个输入。
    """
    wire = _snapshot()
    wire["display_epoch"] = value
    with pytest.raises(ValidationError):
        AgentHistoryMetadata.model_validate(wire)


@pytest.mark.parametrize("value", [True, False, 2.0, "2", 1, 3])
def test_history_version_is_exact_integer_two(value):
    """
    版本协商不能由布尔、浮点、字符串或其他版本隐式升级。
    """
    wire = _snapshot()
    wire["version"] = value
    with pytest.raises(ValidationError):
        AgentHistoryMetadata.model_validate(wire)


@pytest.mark.parametrize("state,patch", [
    ("unknown", {"server_turn_id": _uuid(10)}),
    ("unknown", {"commit_revision": None}),
    ("unknown", {"message_ids": []}),
    ("accepted", {"message_ids": ["u"]}),
    ("accepted", {"commit_revision": "1"}),
    ("committed", {"message_ids": []}),
    ("committed", {"message_ids": ["u", "u"]}),
    ("committed", {"message_ids": [""]}),
    ("committed", {"message_ids": [1]}),
    ("committed", {"commit_revision": None}),
    ("committed", {"commit_revision": 1}),
    ("committed", {"commit_revision": "01"}),
    ("committed", {"commit_revision": "1\n"}),
    ("committed", {"request_digest": "not-a-public-field"}),
])
def test_receipt_states_reject_fabricated_or_ambiguous_commit_facts(state, patch):
    """
    三种回执形状严格互斥，准入和未知不得携带假提交事实或内部摘要。
    """
    wire = _snapshot()
    receipt = next(item for item in wire["turn_receipts"] if item["display_state"] == state)
    receipt.update(patch)
    with pytest.raises(ValidationError):
        AgentHistoryMetadata.model_validate(wire)


@pytest.mark.parametrize("field", ["client_turn_id", "server_turn_id"])
def test_snapshot_rejects_receipt_identity_reuse(field):
    """
    不同输入共享回执身份时整批拒绝，不能把一个提交用于退役多个本地输入。
    """
    wire = _snapshot()
    wire["turn_receipts"][2][field] = wire["turn_receipts"][1][field]
    with pytest.raises(ValidationError):
        AgentHistoryMetadata.model_validate(wire)


@pytest.mark.parametrize("revision", ["9007199254740994", "10000000000000000"])
def test_snapshot_rejects_commit_later_than_snapshot(revision):
    """
    无论十进制文本长度相同还是不同，未来提交都不能确认当前旧快照。
    """
    wire = _snapshot()
    wire["turn_receipts"][2]["commit_revision"] = revision
    with pytest.raises(ValidationError, match="晚于历史快照"):
        AgentHistoryMetadata.model_validate(wire)


def test_history_revision_comparison_does_not_convert_unbounded_text_to_integer():
    """
    规范文本比较不触发 Python 的整数转换位数上限，也不损失数字精度。
    """
    wire = _snapshot()
    wire["display_revision"] = "1" + "0" * 5000
    wire["turn_receipts"][2]["commit_revision"] = "9" * 5000
    assert AgentHistoryMetadata.model_validate(wire).model_dump() == wire


def test_requested_turns_are_bounded_without_truncation_and_keep_request_order():
    """
    一百项完整保留，超限或重复明确失败，不偷偷改变服务端需要查询的集合。
    """
    requested = [_uuid(index) for index in range(100)]
    assert AgentHistoryReadQuery(client_turn_id=requested).client_turn_id == requested
    for invalid in (requested + [_uuid(100)], requested + [requested[0]], [_uuid(1), _uuid(1)]):
        with pytest.raises(ValidationError):
            AgentHistoryReadQuery(client_turn_id=invalid)


def test_metadata_rejects_more_than_one_hundred_receipts():
    """
    响应不能悄悄携带超出查询合同上限的另一批回执。
    """
    wire = _snapshot()
    wire["turn_receipts"] = [{"client_turn_id": _uuid(index), "display_state": "unknown"}
                             for index in range(101)]
    with pytest.raises(ValidationError):
        AgentHistoryMetadata.model_validate(wire)


def test_capabilities_default_to_disabled_and_never_accept_other_versions():
    """
    空能力对象不隐式开启协商，显式能力只能包含一个原生整数 2。
    """
    assert AgentHistoryCapabilities().model_dump() == {"history_versions": []}
    assert AgentHistoryCapabilities(history_versions=[2]).model_dump() == {"history_versions": [2]}
    for value in ([2.0], [True], ["2"], [1], [2, 2], (2,)):
        with pytest.raises(ValidationError):
            AgentHistoryCapabilities(history_versions=value)


@pytest.mark.parametrize("model,payload", [
    (AgentHistoryPrepareRequest, {"session_id": "review", "user_id": "another-user"}),
    (AgentHistoryPrepareRequest, {"session_id": 1}),
    (AgentHistoryPrepareRequest, {"session_id": ""}),
    (AgentHistoryReadQuery, {"client_turn_id": [_uuid(1)], "chat_id": 1}),
    (AgentHistoryMetadata, {**_snapshot(), "request_digest": "internal"}),
])
def test_history_boundary_rejects_untrusted_identity_and_unknown_fields(model, payload):
    """
    客户端不能把行主键或账号注入准备请求，回执也不能泄露内部执行摘要。
    """
    with pytest.raises(ValidationError):
        model.model_validate(payload)


def test_v1_session_output_remains_free_of_v2_metadata():
    """
    新增独立模型不能让旧版历史响应自动获得未经协商的字段。
    """
    payload = AgentChatSessionDetail(session_id="review").model_dump()
    assert "history_meta" not in payload
    assert "display_epoch" not in payload
    assert "turn_receipts" not in payload


def test_metadata_json_roundtrip_does_not_mutate_original_payload():
    """
    模型校验和序列化不改写输入消息关联，调用方仍持有原始响应证据。
    """
    wire = _snapshot()
    original = deepcopy(wire)
    assert TypeAdapter(AgentHistoryMetadata).validate_json(
        AgentHistoryMetadata.model_validate(wire).model_dump_json()).model_dump() == original
    assert wire == original


HISTORY_HEADER = "X-MoviePilot-Agent-History"
API_PREFIX = "/api/v1/message/agent"


@pytest_asyncio.fixture
async def history_http(tmp_path, monkeypatch):
    """
    在独占文件数据库装配真实 facade、worker、查询服务与主应用 HTTP 边界。

    隔离认证主体和外围运行时，能力协商、数据库提交及响应模型使用生产实现。

    :param tmp_path: pytest 外置 basetemp 下的独占目录
    :param monkeypatch: 自动恢复运行时与纯业务入口探针
    :yields: 真实 ASGI 客户端及可核对的持久化端口
    """
    from app import factory as app_factory

    path = tmp_path / "history-http.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": 5})
    AgentChat.__table__.create(engine)
    AgentInvocation.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async_sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    worker = DatabaseWorker(max_workers=2, capacity=8)
    await worker.start()

    def transaction(operation):
        """
        遗留写者仍在独占 Session 提交，失败完整回滚。
        """
        with sessions() as session:
            try:
                result = operation(session)
                session.commit()
                return result
            except Exception:
                session.rollback()
                raise

    persistence = AgentChatPersistenceService(
        repository=AgentChatOper, async_executor=worker, sync_transaction=transaction,
        history_repository=TransactionalAgentHistoryRepository(sessions),
    )

    async def query_service():
        """
        每个 HTTP 请求使用独立异步 Session，退出时关闭。
        """
        async with async_sessions() as session:
            yield AgentChatService(AgentChatOper(session))

    async def principal(request: Request):
        """
        以合成身份替换外部登录，仍受真实端点归属规则约束。
        """
        if request.headers.get("X-Test-Principal") == "anonymous":
            raise HTTPException(status_code=401, detail="未认证")
        user_id = int(request.headers.get("X-Test-Principal", "1"))
        return SimpleNamespace(id=user_id, name=f"user-{user_id}", is_superuser=user_id == 9)

    async def fresh_accessible(session_id, current_user):
        """
        遗留 PUT 提交后使用全新查询 Session，避免复用请求 identity map。
        """
        async with async_sessions() as session:
            return await AgentChatService(AgentChatOper(session)).get_accessible(session_id, current_user)

    async def fresh_get(session_id):
        """
        使用独立查询 Session 读取真实会话行。
        """
        async with async_sessions() as session:
            return await AgentChatService(AgentChatOper(session)).get(session_id)

    async def fresh_by_client(client_session_id, user_id):
        """
        使用独立查询 Session 按客户端别名解析规范会话。
        """
        async with async_sessions() as session:
            return await AgentChatService(AgentChatOper(session)).get_by_client_session_id(
                client_session_id, user_id,
            )

    # 不改变主应用插件路由登记；CORS 与所有异常响应仍来自真实 create_app。
    monkeypatch.setattr(app_factory, "configure_plugin_routes", lambda _registry: None)
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: None)
    monkeypatch.setattr(agent_endpoint, "get_configured_agent_chat_service", lambda: SimpleNamespace(
        get_accessible=fresh_accessible,
        get=fresh_get,
        get_by_client_session_id=fresh_by_client,
        to_summary=AgentChatService.to_summary,
    ))
    app = app_factory.create_app()
    app.include_router(agent_endpoint.router, prefix=API_PREFIX)
    app.dependency_overrides[get_current_active_user] = principal
    app.dependency_overrides[require_agent_access] = principal
    app.dependency_overrides[get_agent_chat_service] = query_service
    app.dependency_overrides[get_agent_chat_persistence] = lambda: persistence
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test.invalid") as client:
        try:
            yield SimpleNamespace(client=client, app=app, persistence=persistence, sessions=sessions)
        finally:
            await persistence.shutdown()
            await worker.shutdown()
            await async_engine.dispose()
            engine.dispose()


async def _prepare_http(environment, seed="wire-seed"):
    """
    通过真实准备路由获取规范身份与实际数据库实例。
    """
    response = await environment.client.post(
        f"{API_PREFIX}/sessions/prepare", json={"session_id": seed}, headers={HISTORY_HEADER: "2"},
    )
    assert response.status_code == 200, response.text
    _assert_history_headers(response)
    return response.json()["data"]


def _assert_history_headers(response):
    """
    校验确认头和缓存边界，适用于成功与失败响应。
    """
    assert response.headers[HISTORY_HEADER] == "2"
    assert HISTORY_HEADER.lower() in response.headers["Vary"].lower()
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.asyncio
async def test_http_capabilities_advertise_v2_without_side_effects(history_http) -> None:
    """
    真实部署依赖宣告版本 2，未协商请求继续使用旧合同，查询本身不创建会话。

    :param history_http: 使用独占数据库与正式路由的异步 HTTP 夹具
    """
    response = await history_http.client.get(f"{API_PREFIX}/history-capabilities")
    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "", "data": {"history_versions": [2]}}
    assert response.headers["Cache-Control"] == "no-store"
    assert HISTORY_HEADER not in response.headers
    rejected = await history_http.client.get(
        f"{API_PREFIX}/history-capabilities", headers={"X-Test-Principal": "anonymous"},
    )
    assert rejected.status_code == 401
    with history_http.sessions() as session:
        assert list(session.scalars(select(AgentChat))) == []
    history_http.app.dependency_overrides[get_agent_history_capabilities] = lambda: AgentHistoryCapabilities()
    unavailable = await history_http.client.get(f"{API_PREFIX}/history-capabilities")
    assert unavailable.json()["data"] == {"history_versions": []}
    disabled = await history_http.client.post(
        f"{API_PREFIX}/sessions/prepare", json={"session_id": "disabled"}, headers={HISTORY_HEADER: "2"},
    )
    assert disabled.status_code == 501
    _assert_history_headers(disabled)
    with history_http.sessions() as session:
        assert list(session.scalars(select(AgentChat))) == []


@pytest.mark.asyncio
async def test_http_prepare_get_and_receipts_preserve_real_commits_and_v1_shape(history_http):
    """
    准备 metadata、消息、版本和真实 accepted/committed 回执穿过响应模型不丢失。
    """
    detail = await _prepare_http(history_http)
    session_id = detail["session_id"]
    assert detail["client_session_id"] == "wire-seed"
    assert detail["username"] == "user-1"
    assert detail["channel"] == "WebAgent"
    assert detail["source"] == "web-agent"
    assert detail["history_meta"]["turn_receipts"] == []
    first = await history_http.persistence.async_read_history_session(session_id=session_id, user_id="1")
    accepted = await history_http.persistence.async_admit_history(
        version=first.version, client_turn_id=_uuid(1), request_digest="a" * 64,
    )
    await history_http.persistence.async_admit_history(
        version=first.version, client_turn_id=_uuid(2), request_digest="b" * 64,
    )
    await history_http.persistence.async_commit_history_turn(
        version=accepted.snapshot.version, client_turn_id=_uuid(1), request_digest="a" * 64,
        messages=[{"id": "assistant-1", "role": "assistant", "content": "真实提交", "createdAt": 1}],
    )
    response = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}", headers={HISTORY_HEADER: "2"},
        params=[("client_turn_id", _uuid(2)), ("client_turn_id", _uuid(1)), ("client_turn_id", _uuid(3))],
    )
    assert response.status_code == 200, response.text
    _assert_history_headers(response)
    data = response.json()["data"]
    assert data["messages"][0]["content"] == "真实提交"
    assert data["message_count"] == 1
    receipts = data["history_meta"]["turn_receipts"]
    assert [item["client_turn_id"] for item in receipts] == [_uuid(2), _uuid(1), _uuid(3)]
    assert [item["display_state"] for item in receipts] == ["accepted", "committed", "unknown"]
    assert receipts[1]["message_ids"] == ["assistant-1"]
    assert "request_digest" not in response.text
    legacy = await history_http.client.get(f"{API_PREFIX}/sessions/{session_id}")
    assert legacy.status_code == 200
    assert "history_meta" not in legacy.json()["data"]
    assert HISTORY_HEADER not in legacy.headers


@pytest.mark.parametrize("header", ["", "1", "3", "02", "2, 2", "2 "])
@pytest.mark.asyncio
async def test_http_unknown_versions_refuse_before_business_or_creation(history_http, header):
    """
    未知或歧义版本绝不降级，也不触发创建、模型或其他业务。
    """
    response = await history_http.client.post(
        f"{API_PREFIX}/sessions/prepare", json={"session_id": "unknown"}, headers={HISTORY_HEADER: header},
    )
    assert response.status_code == 400
    assert HISTORY_HEADER not in response.headers
    with history_http.sessions() as session:
        assert list(session.scalars(select(AgentChat))) == []


@pytest.mark.parametrize("route,body", [
    ("/stream", {"text": "输入", "client_turn_id": _uuid(1)}),
    ("/callback", {"callback_data": "callback", "expected_display_epoch": _uuid(99)}),
    ("/sessions/missing/display", {"messages": [], "expected_display_revision": "0"}),
])
@pytest.mark.asyncio
async def test_http_v2_fields_without_header_refuse_before_business(history_http, monkeypatch, route, body):
    """
    无协商的新正文不能被旧模型静默吞掉后执行业务。
    """
    business = AsyncMock(side_effect=AssertionError("业务不应执行"))
    monkeypatch.setattr(agent_endpoint.web_agent_application, "build_web_agent_stream", business)
    monkeypatch.setattr(agent_endpoint.web_agent_application, "resolve_and_save_web_agent_choice", business)
    response = await history_http.client.request(
        "PUT" if route.endswith("/display") else "POST", f"{API_PREFIX}{route}", json=body,
    )
    assert response.status_code == 400
    business.assert_not_awaited()


@pytest.mark.parametrize("route,body", [
    ("/stream", {"text": "输入", "session_id": "existing"}),
    ("/callback", {"callback_data": "callback", "session_id": "existing"}),
])
@pytest.mark.asyncio
async def test_http_v2_senders_reject_missing_identity_before_business(history_http, monkeypatch, route, body):
    """
    启用版本 2 时，缺少轮次或实例身份的 stream/callback 在副作用前以 422 拒绝。
    """
    business = AsyncMock(side_effect=AssertionError("业务不应执行"))
    monkeypatch.setattr(agent_endpoint.web_agent_application, "build_web_agent_stream", business)
    monkeypatch.setattr(agent_endpoint.web_agent_application, "resolve_and_save_web_agent_choice", business)
    response = await history_http.client.post(
        f"{API_PREFIX}{route}", json=body, headers={HISTORY_HEADER: "2"},
    )
    assert response.status_code == 422
    _assert_history_headers(response)
    business.assert_not_awaited()


@pytest.mark.parametrize("values", [[_uuid(1), _uuid(1)], ["not-uuid"], [_uuid(i) for i in range(101)]])
@pytest.mark.asyncio
async def test_http_requested_ids_reject_duplicates_invalid_and_excess(history_http, values):
    """
    重复查询参数保持原样交给严格边界，不静默去重或截断。
    """
    response = await history_http.client.get(
        f"{API_PREFIX}/sessions/missing", headers={HISTORY_HEADER: "2"},
        params=[("client_turn_id", value) for value in values],
    )
    assert response.status_code == 422
    _assert_history_headers(response)


@pytest.mark.asyncio
async def test_http_admin_opens_feishu_history_without_changing_channel_writes(history_http):
    """
    超级管理员可打开列表中的飞书历史，飞书仍能按原归属写入并显示后续回复。
    """
    session_id = "feishu-session"
    url = f"{API_PREFIX}/sessions/{session_id}"
    admin = {"X-Test-Principal": "9"}
    v2 = {HISTORY_HEADER: "2"}
    await history_http.persistence.async_append_display_messages(
        session_id=session_id, user_id="ou_example", username="user-2",
        channel="飞书", source="智能助手",
        messages=[{"id": "feishu-user", "role": "user", "content": "飞书输入", "createdAt": 1}],
    )
    with history_http.sessions() as session:
        original = session.scalars(select(AgentChat)).one()

    listed = await history_http.client.get(f"{API_PREFIX}/sessions", headers=admin)
    assert [(item["session_id"], item["channel"]) for item in listed.json()["data"]] == [(session_id, "飞书")]
    response = await history_http.client.get(url, headers={**v2, **admin})
    assert response.status_code == 200, response.text
    _assert_history_headers(response)
    data = response.json()["data"]
    assert response.headers["X-MoviePilot-Agent-Continue"] == "1"
    assert data["user_id"] == "ou_example"
    assert data["source"] == "智能助手"
    assert [message["content"] for message in data["messages"]] == ["飞书输入"]
    assert data["history_meta"]["display_epoch"] == original.display_epoch
    assert data["history_meta"]["display_revision"] == str(original.display_revision)

    restricted = await history_http.client.get(url, headers={**v2, "X-Test-Principal": "2"})
    assert restricted.status_code == 404
    _assert_history_headers(restricted)
    with history_http.sessions() as session:
        row = session.scalars(select(AgentChat)).one()
        assert row.history_protected is False
        assert row.user_id == original.user_id
        assert row.history_key == original.history_key
        assert row.display_revision == original.display_revision
        assert row.updated_at == original.updated_at

    await history_http.persistence.async_append_display_messages(
        session_id=session_id, user_id="ou_example", channel="飞书", source="智能助手",
        messages=[{"id": "feishu-reply", "role": "assistant", "content": "飞书回复", "createdAt": 2}],
    )
    reloaded = await history_http.client.get(url, headers={**v2, **admin})
    assert reloaded.status_code == 200, reloaded.text
    assert [message["content"] for message in reloaded.json()["data"]["messages"]] == ["飞书输入", "飞书回复"]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["Telegram", "platform:example"])
async def test_channel_matching_account_id_remains_read_only(history_http, channel):
    """
    渠道用户号和登录账号同号时不绑定、不保护原渠道，仍可在新会话继续。

    :param history_http: 真实历史路由、数据库和事务服务
    :param channel: 内置渠道或扩展消息平台
    """
    headers = {HISTORY_HEADER: "2", "X-Test-Principal": "9"}
    url = f"{API_PREFIX}/sessions"
    await history_http.persistence.async_append_display_messages(
        session_id="same-id", user_id="9", channel=channel, source="智能助手",
        messages=[{"id": "m1", "role": "user", "content": "第一轮", "createdAt": 1}],
    )
    origin = await history_http.persistence.async_view_history_session(session_id="same-id")
    response = await history_http.client.get(f"{url}/same-id", headers=headers)
    assert response.status_code == 200 and response.headers["X-MoviePilot-Agent-Continue"] == "1"
    denied = await history_http.client.post(f"{url}/prepare", headers=headers, json={"session_id": "same-id"})
    assert denied.status_code == 404
    source = {"session_id": "same-id", "display_epoch": origin.version.epoch,
              "display_revision": str(origin.version.revision)}
    copied = await history_http.client.post(f"{url}/prepare", headers=headers, json={
        "session_id": "another-session", "continue_from": source,
    })
    assert copied.status_code == 200 and copied.json()["data"]["channel"] == "WebAgent"
    assert await history_http.persistence.async_view_history_session(session_id="same-id") == origin


@pytest.mark.asyncio
async def test_channel_continuation_seeds_only_visible_dialogue(history_http, monkeypatch):
    """
    飞书历史接续后按登录账号恢复模型正文，后续输入只进入独立 Web 会话。

    :param history_http: 真实历史路由、数据库和事务服务
    :param monkeypatch: 隔离模型调用和渠道状态
    """
    from langchain_core.messages import messages_from_dict

    from app.application.messaging import agent as web_agent_app

    headers = {HISTORY_HEADER: "2", "X-Test-Principal": "9"}
    url = f"{API_PREFIX}/sessions/prepare"
    await history_http.persistence.async_append_display_messages(
        session_id="chat-1", user_id="ou_member", username="渠道成员", channel="飞书", source="通知",
        original_chat_id="group-id", messages=[
            {"id": "s", "role": "system", "content": "渠道控制消息", "createdAt": 1},
            {"id": "u", "role": "user", "content": "推荐电影", "createdAt": 2},
            {"id": "a", "role": "assistant", "content": "第一部是星际穿越", "createdAt": 3,
             "tools": [{"id": "tool-id", "text": "内部工具", "status": "done"}]},
        ],
    )
    channel = await history_http.persistence.async_view_history_session(session_id="chat-1")
    source = {"session_id": "chat-1", "display_epoch": channel.version.epoch,
              "display_revision": str(channel.version.revision)}
    request = {"session_id": "fresh-seed", "continue_from": source}
    for actor, expected, override in [
        ("2", 404, {}), ("9", 409, {"display_epoch": _uuid(888)}),
        ("9", 409, {"display_revision": "0"}), ("9", 422, {"user_id": "9"}),
    ]:
        result = await history_http.client.post(
            url, headers={**headers, "X-Test-Principal": actor},
            json={**request, "continue_from": {**source, **override}},
        )
        assert result.status_code == expected, result.text
    manager = SimpleNamespace(is_session_busy=lambda _sid: True)
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: manager)
    assert (await history_http.client.post(url, headers=headers, json=request)).status_code == 409
    manager.is_session_busy = lambda _sid: False
    opened = await history_http.client.post(url, headers=headers, json=request)
    assert opened.status_code == 200, opened.text
    _assert_history_headers(opened)
    detail = opened.json()["data"]
    target = detail["session_id"]
    assert target.startswith("web-agent:9:") and detail["user_id"] == "9"
    own = await history_http.client.get(f"{API_PREFIX}/sessions/{target}", headers=headers)
    assert own.status_code == 200 and "X-MoviePilot-Agent-Continue" not in own.headers
    assert detail["channel"] == "WebAgent" and not detail.get("original_chat_id")
    assert detail["history_meta"]["display_epoch"] != channel.version.epoch
    assert detail["history_meta"]["turn_receipts"] == []
    assert [item["content"] for item in detail["messages"]] == ["推荐电影", "第一部是星际穿越"]
    assert "tool-id" not in opened.text
    with history_http.sessions() as session:
        rows = list(session.scalars(select(AgentChat)))
        assert len(rows) == 2
        saved = next(row for row in rows if row.session_id == target)
        assert [(msg.type, msg.content) for msg in messages_from_dict(saved.agent_messages)] == [
            ("human", "推荐电影"), ("ai", "第一部是星际穿越"),
        ]
    assert (await history_http.client.post(url, headers=headers, json=request)).status_code == 409
    other = {**source, "session_id": target, "display_epoch": detail["history_meta"]["display_epoch"]}
    assert (await history_http.client.post(
        url, headers=headers, json={"session_id": "another", "continue_from": other},
    )).status_code == 404
    calls = []

    async def answer(**kwargs):
        """
        记录实际执行身份并向 Web 流输出后续回答。
        """
        calls.append((kwargs["user_id"], kwargs["session_id"], kwargs["channel"]))
        kwargs["output_callback"]("它由诺兰执导")

    manager.matches_secret_confirmation = lambda *_args, **_kwargs: False
    manager.submit_steering_message = AsyncMock(return_value=None)
    manager.process_message = answer
    monkeypatch.setattr(web_agent_app.agent_application, "get_web_agent_type", lambda: object)
    monkeypatch.setattr(web_agent_app, "get_api_runtime_config_snapshot", lambda: SimpleNamespace(ai_agent_enable=True))
    monkeypatch.setattr(web_agent_app, "bind_web_agent_user_session", lambda _uid, _sid: None)
    stream = await history_http.client.post(f"{API_PREFIX}/stream", headers=headers, json={
        "session_id": target, "client_turn_id": _uuid(31), "text": "第一部谁导演的？",
        "expected_display_epoch": detail["history_meta"]["display_epoch"],
    })
    assert stream.status_code == 200, stream.text
    await web_agent_app.wait_web_agent_background_tasks()
    assert calls == [("9", target, "WebAgent")]
    updated = await history_http.client.get(f"{API_PREFIX}/sessions/{target}", headers=headers)
    assert [item["content"] for item in updated.json()["data"]["messages"]] == [
        "推荐电影", "第一部是星际穿越", "第一部谁导演的？", "它由诺兰执导",
    ]
    assert await history_http.persistence.async_view_history_session(session_id="chat-1") == channel


@pytest.mark.asyncio
async def test_http_owner_restrictions_never_claim_other_or_unowned_sessions(history_http):
    """
    管理员可查看其他账号和无归属旧行，准备、回执和条件写入均需精确归属。
    """
    detail = await _prepare_http(history_http)
    owned = await history_http.persistence.async_read_history_session(session_id=detail["session_id"], user_id="1")
    await history_http.persistence.async_admit_history(
        version=owned.version, client_turn_id=_uuid(1), request_digest="a" * 64,
    )
    with history_http.sessions() as session:
        AgentChatOper(session).ensure_session(session_id="ownerless", username="user-9")
        session.commit()
    headers = {HISTORY_HEADER: "2", "X-Test-Principal": "9"}
    for session_id in (detail["session_id"], "ownerless"):
        url = f"{API_PREFIX}/sessions/{session_id}"
        response = await history_http.client.post(
            f"{API_PREFIX}/sessions/prepare", json={"session_id": session_id}, headers=headers,
        )
        assert response.status_code == 404
        response = await history_http.client.get(
            url, headers=headers, params={"client_turn_id": _uuid(1)},
        )
        assert response.status_code == 200, response.text
        _assert_history_headers(response)
        meta = response.json()["data"]["history_meta"]
        assert meta["turn_receipts"] == [{"client_turn_id": _uuid(1), "display_state": "unknown"}]
        replacement = await history_http.client.put(
            f"{url}/display", headers=headers, json={
                "messages": [], "expected_display_epoch": meta["display_epoch"],
                "expected_display_revision": meta["display_revision"],
            },
        )
        assert replacement.status_code == 404
    missing = await history_http.client.get(f"{API_PREFIX}/sessions/missing", headers=headers)
    assert missing.status_code == 404
    _assert_history_headers(missing)
    with history_http.sessions() as session:
        rows = {row.session_id: row for row in session.scalars(select(AgentChat))}
        assert rows.keys() == {detail["session_id"], "ownerless"}
        assert rows[detail["session_id"]].user_id == "1"
        assert rows["ownerless"].user_id is None
        assert rows["ownerless"].history_protected is False


@pytest.mark.asyncio
async def test_http_cas_has_single_winner_empty_clear_title_and_protected_legacy(history_http):
    """
    同版本并发 CAS 只有一次提交，空列表显式清空，旧写者收到明确前置条件错误。
    """
    detail = await _prepare_http(history_http)
    session_id = detail["session_id"]
    meta = detail["history_meta"]
    url = f"{API_PREFIX}/sessions/{session_id}/display"
    body = {
        "expected_display_epoch": meta["display_epoch"], "expected_display_revision": meta["display_revision"],
        "messages": [{"id": "u", "role": "user", "content": "编辑", "createdAt": 1}], "title": "明确标题",
    }
    responses = await asyncio.gather(*(
        history_http.client.put(url, json=body, headers={HISTORY_HEADER: "2"}) for _ in range(2)
    ))
    assert sorted(response.status_code for response in responses) == [200, 409]
    for response in responses:
        _assert_history_headers(response)
    saved = next(response.json()["data"] for response in responses if response.status_code == 200)
    assert saved["title"] == "明确标题"
    assert saved["history_meta"]["display_revision"] != meta["display_revision"]
    body.update(messages=[], expected_display_revision=saved["history_meta"]["display_revision"])
    cleared = await history_http.client.put(url, json=body, headers={HISTORY_HEADER: "2"})
    assert cleared.status_code == 200
    assert cleared.json()["data"]["messages"] == []
    legacy = await history_http.client.put(url, json={"messages": []})
    assert legacy.status_code == 428
    assert "前置条件" in legacy.json()["message"]


@pytest.mark.parametrize("body", [
    {"messages": []},
    {"messages": [], "expected_display_epoch": _uuid(99), "expected_display_revision": 0},
    {"messages": [], "expected_display_epoch": _uuid(99), "expected_display_revision": "01"},
    {"messages": [], "expected_display_epoch": _uuid(99), "expected_display_revision": "0", "user_id": "9"},
    {"messages": [{"id": "same", "role": "user", "createdAt": 1}] * 2,
     "expected_display_epoch": _uuid(99), "expected_display_revision": "0"},
])
@pytest.mark.asyncio
async def test_http_invalid_v2_save_never_falls_back_to_legacy(history_http, body):
    """
    header 2 缺字段、非规范版本及未知字段必须失败，不能走宽松旧模型。
    """
    response = await history_http.client.put(
        f"{API_PREFIX}/sessions/missing/display", json=body, headers={HISTORY_HEADER: "2"},
    )
    assert response.status_code == 422
    _assert_history_headers(response)


@pytest.mark.asyncio
async def test_http_v2_auth_failure_and_cors_preserve_ack_and_control_exposure(history_http):
    """
    认证失败仍回确认头，真实主应用 CORS 同时暴露历史及受保护 control 头。
    """
    response = await history_http.client.get(
        f"{API_PREFIX}/sessions/missing",
        headers={HISTORY_HEADER: "2", "X-Test-Principal": "anonymous", "Origin": "https://example.invalid"},
    )
    assert response.status_code == 401
    _assert_history_headers(response)
    exposed = response.headers["Access-Control-Expose-Headers"].lower()
    assert HISTORY_HEADER.lower() in exposed
    assert "x-moviepilot-agent-control" in exposed


def test_v2_message_tree_keeps_complete_wire_fields_and_rejects_unknown_nested_fields():
    """
    v2 严格嵌套模型保留思考和附件状态，任何内部未知字段都不能被剥除后接受。
    """
    message = {
        "id": "a", "role": "assistant", "createdAt": 1, "thinking": True,
        "thinking_started_at": 1, "thinking_elapsed_ms": 2,
        "attachments": [{"kind": "file", "url": "file/ref", "ref": "file/ref", "status": "ready"}],
    }
    parsed = AgentHistoryMessage.model_validate(message)
    assert parsed.model_dump(exclude_unset=True) == message
    message["attachments"][0]["internal"] = "secret"
    with pytest.raises(ValidationError):
        AgentHistoryMessage.model_validate(message)
    with pytest.raises(ValidationError):
        AgentHistoryDisplaySaveRequest.model_validate({
            "messages": [{"id": "a", "role": "unknown", "createdAt": 1}],
            "expected_display_epoch": _uuid(99), "expected_display_revision": "0",
        })


@pytest.mark.asyncio
async def test_http_legacy_unprotected_save_and_prepare_strict_failures(history_http):
    """
    未保护行继续接受旧版保存；prepare 的缺失头、缺字段及未知字段均不得创建行。
    """
    response = await history_http.client.put(
        f"{API_PREFIX}/sessions/legacy/display",
        json={"messages": [{"id": "old", "role": "user", "content": "旧版", "createdAt": 1}]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["message_count"] == 1
    assert "history_meta" not in response.json()["data"]
    for body, headers, expected in (
        ({"session_id": "unnegotiated"}, {}, 400),
        ({}, {HISTORY_HEADER: "2"}, 422),
        ({"session_id": "unknown-field", "username": "other"}, {HISTORY_HEADER: "2"}, 422),
    ):
        rejected = await history_http.client.post(f"{API_PREFIX}/sessions/prepare", json=body, headers=headers)
        assert rejected.status_code == expected
        if headers:
            _assert_history_headers(rejected)
    with history_http.sessions() as session:
        rows = list(session.scalars(select(AgentChat)))
        assert len(rows) == 1
        assert rows[0].session_id == "legacy"


@pytest.mark.asyncio
async def test_http_full_query_batch_keeps_order_missing_get_and_epoch_conflict(history_http):
    """
    满批回执完整返回；未知 GET 不新建，旧 epoch 的编辑不能覆盖现存实例。
    """
    detail = await _prepare_http(history_http)
    session_id = detail["session_id"]
    requested = [_uuid(index) for index in range(100)]
    response = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}", headers={HISTORY_HEADER: "2"},
        params=[("client_turn_id", value) for value in requested],
    )
    assert response.status_code == 200
    receipts = response.json()["data"]["history_meta"]["turn_receipts"]
    assert [item["client_turn_id"] for item in receipts] == requested
    assert all(item["display_state"] == "unknown" for item in receipts)
    missing = await history_http.client.get(f"{API_PREFIX}/sessions/missing", headers={HISTORY_HEADER: "2"})
    assert missing.status_code == 404
    stale = await history_http.client.put(
        f"{API_PREFIX}/sessions/{session_id}/display", headers={HISTORY_HEADER: "2"},
        json={"messages": [], "expected_display_epoch": _uuid(999),
              "expected_display_revision": detail["history_meta"]["display_revision"]},
    )
    assert stale.status_code == 409
    _assert_history_headers(stale)
    with history_http.sessions() as session:
        assert len(list(session.scalars(select(AgentChat)))) == 1


@pytest.mark.asyncio
async def test_http_duplicate_version_headers_and_unnegotiated_query_are_rejected(history_http):
    """
    重复版本头有歧义必须拒绝，无头查询回执也不能被当作普通 GET 忽略。
    """
    duplicate = await history_http.client.post(
        f"{API_PREFIX}/sessions/prepare", json={"session_id": "duplicate"},
        headers=[(HISTORY_HEADER, "2"), (HISTORY_HEADER, "2")],
    )
    assert duplicate.status_code == 400
    assert HISTORY_HEADER not in duplicate.headers
    unnegotiated = await history_http.client.get(
        f"{API_PREFIX}/sessions/missing", params={"client_turn_id": _uuid(1)},
    )
    assert unnegotiated.status_code == 400


@pytest.mark.parametrize("field", ["createdAt", "thinking_started_at", "thinking_elapsed_ms"])
@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.asyncio
async def test_http_nonfinite_message_numbers_are_422_and_never_written(history_http, field, number):
    """
    使用原始 JSON 验证非有限数在严格输入边界失败，不能写库后才由响应序列化崩溃。
    """
    detail = await _prepare_http(history_http)
    meta = detail["history_meta"]
    raw_message = '{"id":"bad","role":"assistant","createdAt":1,'
    if field == "createdAt":
        raw_message = '{"id":"bad","role":"assistant",'
    raw_message += f'"{field}":{number}' + "}"
    raw = '{"messages":[' + raw_message + '],"expected_display_epoch":"' + meta["display_epoch"]
    raw += '","expected_display_revision":"' + meta["display_revision"] + '"}'
    response = await history_http.client.put(
        f"{API_PREFIX}/sessions/{detail['session_id']}/display", content=raw,
        headers={HISTORY_HEADER: "2", "Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    _assert_history_headers(response)
    snapshot = await history_http.persistence.async_read_history_session(session_id=detail["session_id"], user_id="1")
    assert snapshot.messages_json == "[]"
    assert str(snapshot.version.revision) == meta["display_revision"]


@pytest.mark.parametrize("seed", [" ", "\t\r\n", "\u00a0", "\u2003", "\u3000", "\x1c"])
@pytest.mark.asyncio
async def test_http_prepare_rejects_blank_seeds_without_creating_random_sessions(history_http, seed):
    """
    多种纯空白身份重复准备都必须 422，不能各自生成随机规范身份及数据库行。
    """
    for _ in range(2):
        response = await history_http.client.post(
            f"{API_PREFIX}/sessions/prepare", json={"session_id": seed}, headers={HISTORY_HEADER: "2"},
        )
        assert response.status_code == 422, response.text
        _assert_history_headers(response)
    with history_http.sessions() as session:
        assert list(session.scalars(select(AgentChat))) == []


@pytest.mark.asyncio
async def test_http_prepare_repeated_nonblank_seed_keeps_canonical_identity(history_http):
    """
    合法非空白种子的重复打开始终绑定同一规范会话和实际实例，不新增行。
    """
    first = await _prepare_http(history_http, seed="  stable seed  ")
    second = await _prepare_http(history_http, seed="  stable seed  ")
    assert first["session_id"] == second["session_id"]
    assert first["history_meta"]["display_epoch"] == second["history_meta"]["display_epoch"]
    assert second["client_session_id"] == "  stable seed  "
    with history_http.sessions() as session:
        assert len(list(session.scalars(select(AgentChat)))) == 1


@pytest.mark.parametrize("content_type", [
    "application/vnd.moviepilot+json",
    "Application/Vnd.MoviePilot+Json; charset=utf-8",
    "application/problem+json",
])
@pytest.mark.parametrize("route,body", [
    ("/sessions/vendor/display", {"messages": [{"id": "u", "role": "user", "createdAt": 1}],
                                  "expected_display_revision": "0"}),
    ("/stream", {"text": "输入", "client_turn_id": _uuid(1)}),
    ("/callback", {"callback_data": "callback", "expected_display_epoch": _uuid(99)}),
])
@pytest.mark.asyncio
async def test_http_extension_json_without_negotiation_is_400_before_any_side_effect(
    history_http, monkeypatch, content_type, route, body,
):
    """
    FastAPI 能解码的扩展 JSON 类型同样必须协商，不能绕过保护后写库或执行业务。
    """
    business = AsyncMock(side_effect=AssertionError("业务不应执行"))
    monkeypatch.setattr(agent_endpoint.web_agent_application, "build_web_agent_stream", business)
    monkeypatch.setattr(agent_endpoint.web_agent_application, "resolve_and_save_web_agent_choice", business)
    response = await history_http.client.request(
        "PUT" if route.endswith("/display") else "POST", f"{API_PREFIX}{route}",
        content=json.dumps(body), headers={"Content-Type": content_type},
    )
    assert response.status_code == 400, response.text
    business.assert_not_awaited()
    with history_http.sessions() as session:
        assert list(session.scalars(select(AgentChat))) == []


@pytest.mark.parametrize("content_type", ["text/plain", "text/json", "text/vnd.moviepilot+json", "application/octet-stream"])
@pytest.mark.asyncio
async def test_http_non_json_media_types_keep_framework_validation_without_writes(history_http, content_type):
    """
    其它媒体类型继续由 FastAPI 参数校验拒绝，保护层不擅自将文本或二进制解释为 JSON。
    """
    response = await history_http.client.put(
        f"{API_PREFIX}/sessions/non-json/display",
        content=json.dumps({"messages": [], "expected_display_revision": "0"}),
        headers={"Content-Type": content_type},
    )
    assert response.status_code == 422, response.text
    with history_http.sessions() as session:
        assert list(session.scalars(select(AgentChat))) == []


@pytest.mark.asyncio
async def test_http_negotiated_extension_json_uses_strict_cas_and_disabled_gate(history_http):
    """
    显式版本 2 的扩展 JSON 使用严格模型和原子 CAS，关闭能力时仍准确返回 501。
    """
    detail = await _prepare_http(history_http)
    url = f"{API_PREFIX}/sessions/{detail['session_id']}/display"
    headers = {HISTORY_HEADER: "2", "Content-Type": "application/vnd.moviepilot+json; charset=utf-8"}
    invalid = await history_http.client.put(url, content=json.dumps({"messages": []}), headers=headers)
    assert invalid.status_code == 422
    _assert_history_headers(invalid)
    body = {
        "messages": [{"id": "vendor", "role": "user", "content": "保存", "createdAt": 1}],
        "expected_display_epoch": detail["history_meta"]["display_epoch"],
        "expected_display_revision": detail["history_meta"]["display_revision"],
    }
    saved = await history_http.client.put(url, content=json.dumps(body), headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["messages"][0]["id"] == "vendor"
    _assert_history_headers(saved)
    history_http.app.dependency_overrides[get_agent_history_capabilities] = lambda: AgentHistoryCapabilities()
    disabled = await history_http.client.put(url, content=json.dumps(body), headers=headers)
    assert disabled.status_code == 501
    _assert_history_headers(disabled)


@pytest.mark.parametrize("enabled,expected_status", [(True, 422), (False, 501)])
@pytest.mark.parametrize("route,body", [
    ("/stream", {"text": "输入", "session_id": "existing", "client_turn_id": _uuid(1)}),
    ("/callback", {"callback_data": "callback", "session_id": "existing", "expected_display_epoch": _uuid(99)}),
])
@pytest.mark.asyncio
async def test_http_negotiated_extension_json_incomplete_senders_never_execute(
    history_http, monkeypatch, enabled, expected_status, route, body,
):
    """
    扩展 JSON 的显式版本 2 在能力关闭时报 501，在能力开启且缺少必填身份时报 422，均不执行业务。
    """
    if not enabled:
        history_http.app.dependency_overrides[get_agent_history_capabilities] = lambda: AgentHistoryCapabilities()
    business = AsyncMock(side_effect=AssertionError("业务不应执行"))
    monkeypatch.setattr(agent_endpoint.web_agent_application, "build_web_agent_stream", business)
    monkeypatch.setattr(agent_endpoint.web_agent_application, "resolve_and_save_web_agent_choice", business)
    response = await history_http.client.post(
        f"{API_PREFIX}{route}", content=json.dumps(body),
        headers={HISTORY_HEADER: "2", "Content-Type": "application/vnd.moviepilot+json"},
    )
    assert response.status_code == expected_status, response.text
    _assert_history_headers(response)
    business.assert_not_awaited()
    with history_http.sessions() as session:
        assert list(session.scalars(select(AgentChat))) == []


@pytest.mark.parametrize("route,business_method,body", [
    ("/stream", "build_web_agent_stream", {
        "text": "输入",
        "session_id": " \t ",
        "client_turn_id": _uuid(1),
        "expected_display_epoch": _uuid(99),
    }),
    ("/callback", "resolve_and_save_web_agent_choice_v2", {
        "callback_data": "callback",
        "session_id": " \t ",
        "client_turn_id": _uuid(1),
        "expected_display_epoch": _uuid(99),
    }),
])
@pytest.mark.asyncio
async def test_http_v2_rejects_whitespace_session_before_business_execution(
    history_http, monkeypatch, route, business_method, body,
):
    """
    版本 2 的流式输入和按钮回调拒绝纯空白会话标识，且在进入业务逻辑前返回 422。
    """
    business = AsyncMock(side_effect=AssertionError("业务不应执行"))
    monkeypatch.setattr(agent_endpoint.web_agent_application, business_method, business)
    response = await history_http.client.post(
        f"{API_PREFIX}{route}", content=json.dumps(body),
        headers={HISTORY_HEADER: "2", "Content-Type": "application/vnd.moviepilot+json"},
    )
    assert response.status_code == 422, response.text
    _assert_history_headers(response)
    business.assert_not_awaited()
    with history_http.sessions() as session:
        assert list(session.scalars(select(AgentChat))) == []


def _parse_sse_events(body: str) -> list[dict]:
    """
    解析标准 SSE 响应文本中的所有 JSON 数据帧。

    :param body: SSE 完整响应正文
    :return: 按接收顺序排列的事件字典列表
    """
    events: list[dict] = []
    for block in body.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                raw = line[6:].strip()
                if raw and raw != "[DONE]":
                    events.append(json.loads(raw))
    return events


@pytest.mark.asyncio
async def test_history_ignores_other_owners_retired_epochs_and_cancelled_tasks(history_http):
    """
    旧实例和其他主体的后台任务不阻止当前会话结束轮询，同一实例最后一个任务退出才清除忙碌状态。

    :param history_http: 使用独立数据库和真实路由的测试环境
    """
    from app.application.messaging import agent as web_agent_app

    session = await _prepare_http(history_http, seed="recreated")
    session_id = session["session_id"]
    epoch = session["history_meta"]["display_epoch"]
    tasks = []

    async def processing():
        """从当前账号的版本 2 详情读取处理中标志。"""
        response = await history_http.client.get(f"{API_PREFIX}/sessions/{session_id}", headers={HISTORY_HEADER: "2"})
        return response.json()["data"]["is_processing"]

    def start(user_id, instance):
        """登记指定主体和实例的后台任务，交由测试统一收尾。"""
        task = web_agent_app.create_web_agent_background_task(
            asyncio.Event().wait(), session_id=session_id, user_id=user_id, epoch=instance,
        )
        tasks.append(task)
        return task

    try:
        start("2", epoch)
        start("1", _uuid(501))
        assert await processing() is False
        first = start("1", epoch)
        second = start("1", epoch)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert await processing() is True
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        assert await processing() is False
        start("1", None)
        assert await processing() is True
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert await processing() is False


@pytest.mark.parametrize("traditional", [False, True], ids=["model", "command"])
@pytest.mark.asyncio
async def test_history_stays_busy_until_background_display_is_saved(history_http, monkeypatch, traditional: bool) -> None:
    """
    第二台设备没有轮次编号。流已结束但展示尚未提交时，它必须继续轮询直到读到最终回复。

    :param history_http: 使用独立数据库和真实路由的测试环境
    :param monkeypatch: 在真实写入前暂停，并在旧快照读取后放行
    :param traditional: 同时覆盖普通对话和传统命令收集器
    """
    from app.application.messaging import agent as web_agent_app

    session = await _prepare_http(history_http, seed="saving")
    other = await _prepare_http(history_http, seed="unrelated")
    session_id = session["session_id"]
    url = f"{API_PREFIX}/sessions/{session_id}"
    headers = {HISTORY_HEADER: "2"}
    saving = asyncio.Event()
    release = asyncio.Event()
    persistence = history_http.persistence
    commit = persistence.async_commit_history_turns
    read = persistence.async_read_history_session

    async def delayed_commit(**kwargs):
        """等另一客户端读取历史时再提交展示和回执。"""
        saving.set()
        await asyncio.wait_for(release.wait(), timeout=10)
        return await commit(**kwargs)

    async def read_before_commit(**kwargs):
        """固定先读取旧快照、后完成后台写入、最后构造响应的并发顺序。"""
        snapshot = await read(**kwargs)
        release.set()
        await web_agent_app.wait_web_agent_background_tasks()
        return snapshot

    async def answer(**kwargs):
        """模拟已结束的模型调用，使用真实消息事件和持久化流程。"""
        kwargs["output_callback"]("最终结果")

    manager = SimpleNamespace(
        is_session_busy=lambda _sid: False, process_message=answer,
        submit_steering_message=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(web_agent_app.agent_application, "get_running_agent_manager", lambda: manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_web_agent_type", lambda: object)
    monkeypatch.setattr(web_agent_app, "get_api_runtime_config_snapshot", lambda: SimpleNamespace(ai_agent_enable=True))
    monkeypatch.setattr(web_agent_app, "bind_web_agent_user_session", lambda _uid, _sid: None)
    monkeypatch.setattr(web_agent_app, "ensure_web_agent_command_allowed", lambda _user: None)
    monkeypatch.setattr(web_agent_app, "get_web_agent_unknown_command_message", lambda _text: None)
    monkeypatch.setattr(web_agent_app, "collect_web_agent_traditional_events", AsyncMock(
        return_value=[{"type": "delta", "content": "最终结果"}],
    ))
    monkeypatch.setattr(persistence, "async_commit_history_turns", delayed_commit)
    try:
        response = await history_http.client.post(f"{API_PREFIX}/stream", headers=headers, json={
            "session_id": session_id, "client_turn_id": _uuid(500),
            "expected_display_epoch": session["history_meta"]["display_epoch"],
            "text": "/refresh" if traditional else "问题",
        })
        assert response.status_code == 200 and _parse_sse_events(response.text)[-1]["type"] == "done"
        await asyncio.wait_for(saving.wait(), timeout=3)
        unrelated = await history_http.client.get(f"{API_PREFIX}/sessions/{other['session_id']}", headers=headers)
        assert unrelated.json()["data"]["is_processing"] is False
        pending = (await history_http.client.get(url, headers=headers)).json()["data"]
        assert pending["messages"] == [] and pending["history_meta"]["turn_receipts"] == []
        assert pending["is_processing"] is True
        legacy = (await history_http.client.get(url)).json()["data"]
        assert legacy["is_processing"] is True and "history_meta" not in legacy
        with monkeypatch.context() as patcher:
            patcher.setattr(persistence, "async_read_history_session", read_before_commit)
            racing = (await history_http.client.get(url, headers=headers)).json()["data"]
        assert racing["messages"] == [] and racing["is_processing"] is True
    finally:
        release.set()
        await web_agent_app.wait_web_agent_background_tasks()
    final = (await history_http.client.get(url, headers=headers)).json()["data"]
    assert final["is_processing"] is False
    assert final["messages"][-1]["content"] == "最终结果"
    assert (await history_http.client.get(url)).json()["data"]["is_processing"] is False


@pytest.mark.parametrize("existing", [False, True], ids=["new", "legacy"])
@pytest.mark.asyncio
async def test_http_v2_stream_admits_commits_replays_and_rejects_conflicts(history_http, monkeypatch, existing: bool) -> None:
    """
    新旧会话都在执行前完成轮次准入，结束后原子提交回执。重复请求仅回放，参数或实例冲突返回 409。

    :param history_http: 使用正式历史协商依赖和独立数据库的 HTTP 夹具
    :param monkeypatch: 隔离外部模型和会话注册
    :param existing: 旧版有内容的会话直接读取，新会话显式准备
    """
    from app.application.messaging import agent as web_agent_app

    if existing:
        saved = await history_http.client.put(
            f"{API_PREFIX}/sessions/legacy/display",
            json={"messages": [{"id": "old", "role": "user", "content": "你好", "createdAt": 1}]},
        )
        assert saved.status_code == 200 and saved.json()["success"]
        opened = await history_http.client.get(f"{API_PREFIX}/sessions/legacy", headers={HISTORY_HEADER: "2"})
        _assert_history_headers(opened)
        detail = opened.json()["data"]
        assert [message["id"] for message in detail["messages"]] == ["old"]
        stale = await history_http.client.put(f"{API_PREFIX}/sessions/legacy/display", json={"messages": []})
        assert stale.status_code == 428
    else:
        detail = await _prepare_http(history_http, seed="v2-stream-main")
    session_id = detail["session_id"]
    epoch = detail["history_meta"]["display_epoch"]
    run_calls: list[str] = []

    async def fake_process_message(**kwargs):
        """
        模拟一次正常 Agent 运行并输出文本增量。
        """
        run_calls.append(kwargs["message"])
        kwargs["output_callback"]("收到回复")

    fake_manager = SimpleNamespace(
        is_session_busy=lambda _sid: False,
        matches_secret_confirmation=lambda *_args, **_kwargs: False,
        submit_steering_message=AsyncMock(return_value=None),
        process_message=fake_process_message,
    )
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_web_agent_type", lambda: object)
    monkeypatch.setattr(
        web_agent_app, "get_api_runtime_config_snapshot", lambda: SimpleNamespace(ai_agent_enable=True),
    )
    monkeypatch.setattr(web_agent_app, "bind_web_agent_user_session", lambda _uid, _sid: None)

    turn_id = _uuid(501)
    body = {
        "session_id": session_id,
        "client_turn_id": turn_id,
        "expected_display_epoch": epoch,
        "text": "你好",
        "display_text": "你好",
        "echo_user": True,
    }
    first = await history_http.client.post(f"{API_PREFIX}/stream", json=body, headers={HISTORY_HEADER: "2"})
    assert first.status_code == 200, first.text
    _assert_history_headers(first)
    await web_agent_app.wait_web_agent_background_tasks()
    events = _parse_sse_events(first.text)
    start = next(item for item in events if item["type"] == "start")
    assert start["turn"]["client_turn_id"] == turn_id
    assert start["turn"]["display_state"] == "accepted"
    assert start["turn"]["replayed"] is False
    assert start["turn"]["display_epoch"] == epoch
    assert start["turn"]["message_ids"] == []
    assert start["turn"]["commit_revision"] is None
    assert start["turn"]["input_message_id"]
    assert run_calls == ["你好"]

    # GET 快照确认展示与回执原子提交。
    fetched = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params={"client_turn_id": turn_id},
        headers={HISTORY_HEADER: "2"},
    )
    assert fetched.status_code == 200, fetched.text
    data = fetched.json()["data"]
    receipt = data["history_meta"]["turn_receipts"][0]
    assert receipt["display_state"] == "committed"
    assert receipt["commit_revision"] == data["history_meta"]["display_revision"]
    assert int(receipt["commit_revision"]) > int(detail["history_meta"]["display_revision"])
    assert receipt["message_ids"] == [start["turn"]["input_message_id"], start["assistant_message_id"]]
    expected_prefix = ["你好"] if existing else []
    assert [msg["content"] for msg in data["messages"]] == [*expected_prefix, "你好", "收到回复"]
    assert [msg["id"] for msg in data["messages"]] == (["old"] if existing else []) + receipt["message_ids"]

    # 重复提交同一轮次只回放已提交回执，绝不二次执行 Agent。
    replay = await history_http.client.post(f"{API_PREFIX}/stream", json=body, headers={HISTORY_HEADER: "2"})
    assert replay.status_code == 200, replay.text
    _assert_history_headers(replay)
    replay_events = _parse_sse_events(replay.text)
    assert [item["type"] for item in replay_events] == ["start", "done"]
    assert replay_events[0]["turn"]["replayed"] is True
    assert replay_events[0]["turn"]["display_state"] == "committed"
    assert replay_events[0]["turn"]["message_ids"] == receipt["message_ids"]
    assert run_calls == ["你好"]

    # 同一轮次复用不同参数返回 409；过期 epoch 返回 409；缺失会话返回 404。
    conflict = await history_http.client.post(
        f"{API_PREFIX}/stream", json={**body, "text": "篡改"}, headers={HISTORY_HEADER: "2"},
    )
    assert conflict.status_code == 409
    stale_epoch = await history_http.client.post(
        f"{API_PREFIX}/stream",
        json={**body, "client_turn_id": _uuid(502), "expected_display_epoch": _uuid(999)},
        headers={HISTORY_HEADER: "2"},
    )
    assert stale_epoch.status_code == 409
    missing = await history_http.client.post(
        f"{API_PREFIX}/stream",
        json={**body, "session_id": "no-such-session", "client_turn_id": _uuid(503)},
        headers={HISTORY_HEADER: "2"},
    )
    assert missing.status_code == 404
    assert run_calls == ["你好"]


@pytest.mark.asyncio
async def test_http_v2_steering_commits_main_and_followup_turns_atomically(history_http, monkeypatch):
    """
    版本 2 运行中补充消息独立准入、返回带 turn 的 steering ACK，并在主运行结束时与主轮次同事务提交。
    """
    from app.agent.steering import SteeringInbox
    from app.application.messaging import agent as web_agent_app

    detail = await _prepare_http(history_http, seed="v2-steering")
    session_id = detail["session_id"]
    epoch = detail["history_meta"]["display_epoch"]
    inbox = SteeringInbox(session_id=session_id, user_id="1")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_process_message(**kwargs):
        """
        模拟主运行等待补充消息入队后消费并续答。
        """
        await inbox.begin_run(kwargs["steering_status_callback"])
        try:
            kwargs["output_callback"]("主回复前段")
            entered.set()
            await release.wait()
            applied = await inbox.consume()
            assert len(applied) == 1
            kwargs["output_callback"]("续答后段")
        finally:
            await inbox.finish_run()

    async def fake_submit_steering(**kwargs):
        """
        直接投递到测试会话的真实 SteeringInbox。
        """
        return await inbox.enqueue(
            user_id=kwargs["user_id"],
            text=kwargs["message"],
            images=kwargs.get("images"),
            files=kwargs.get("files"),
            history_turn=kwargs.get("history_turn"),
        )

    fake_manager = SimpleNamespace(
        is_session_busy=lambda _sid: inbox.running,
        matches_secret_confirmation=lambda *_args, **_kwargs: False,
        submit_steering_message=fake_submit_steering,
        process_message=fake_process_message,
    )
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_web_agent_type", lambda: object)
    monkeypatch.setattr(
        web_agent_app, "get_api_runtime_config_snapshot", lambda: SimpleNamespace(ai_agent_enable=True),
    )
    monkeypatch.setattr(web_agent_app, "bind_web_agent_user_session", lambda _uid, _sid: None)

    main_turn = _uuid(601)
    steer_turn = _uuid(602)
    main_task = asyncio.create_task(
        history_http.client.post(
            f"{API_PREFIX}/stream",
            json={"session_id": session_id, "client_turn_id": main_turn,
                  "expected_display_epoch": epoch, "text": "主问题", "echo_user": True},
            headers={HISTORY_HEADER: "2"},
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    ack = await history_http.client.post(
        f"{API_PREFIX}/stream",
        json={"session_id": session_id, "client_turn_id": steer_turn,
              "expected_display_epoch": epoch, "text": "补充指令", "echo_user": True},
        headers={HISTORY_HEADER: "2"},
    )
    assert ack.status_code == 200, ack.text
    _assert_history_headers(ack)
    assert ack.headers.get("X-MoviePilot-Agent-Control") == "steering"
    ack_events = _parse_sse_events(ack.text)
    queued = next(item for item in ack_events if item["type"] == "steering" and item["status"] == "queued")
    assert queued["turn"]["client_turn_id"] == steer_turn
    assert queued["turn"]["display_state"] == "accepted"
    assert queued["turn"]["replayed"] is False

    release.set()
    main_resp = await main_task
    assert main_resp.status_code == 200, main_resp.text
    await web_agent_app.wait_web_agent_background_tasks()
    main_events = _parse_sse_events(main_resp.text)
    applied_event = next(item for item in main_events if item["type"] == "steering" and item["status"] == "applied")
    assert applied_event["turn"]["client_turn_id"] == steer_turn
    assert applied_event["turn"]["input_message_id"] == applied_event["display_message"]["id"]

    fetched = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params=[("client_turn_id", main_turn), ("client_turn_id", steer_turn)],
        headers={HISTORY_HEADER: "2"},
    )
    assert fetched.status_code == 200, fetched.text
    receipts = fetched.json()["data"]["history_meta"]["turn_receipts"]
    assert [item["display_state"] for item in receipts] == ["committed", "committed"]
    assert receipts[0]["commit_revision"] == receipts[1]["commit_revision"] == fetched.json()["data"]["history_meta"]["display_revision"]
    assert set(receipts[0]["message_ids"]).isdisjoint(set(receipts[1]["message_ids"]))
    assert [msg["content"] for msg in fetched.json()["data"]["messages"]] == [
        "主问题", "主回复前段", "补充指令", "续答后段",
    ]


@pytest.mark.asyncio
async def test_http_v2_traditional_stream_commits_and_replaces_existing_message(history_http, monkeypatch):
    """
    版本 2 传统命令流支持原子提交与既有消息的 message_update 原子替换。
    """
    from app.application.messaging import agent as web_agent_app

    detail = await _prepare_http(history_http, seed="v2-traditional")
    session_id = detail["session_id"]
    epoch = detail["history_meta"]["display_epoch"]

    # 先通过版本 2 PUT 写入一条可被 message_update 替换的既有消息。
    seed_put = await history_http.client.put(
        f"{API_PREFIX}/sessions/{session_id}/display",
        headers={HISTORY_HEADER: "2"},
        json={
            "messages": [{"id": "card-1", "role": "assistant", "content": "旧内容", "createdAt": 1}],
            "expected_display_epoch": epoch,
            "expected_display_revision": detail["history_meta"]["display_revision"],
        },
    )
    assert seed_put.status_code == 200, seed_put.text

    monkeypatch.setattr(web_agent_app, "ensure_web_agent_command_allowed", lambda _user: None)
    monkeypatch.setattr(web_agent_app, "get_web_agent_unknown_command_message", lambda _text: None)
    monkeypatch.setattr(
        web_agent_app,
        "collect_web_agent_traditional_events",
        AsyncMock(return_value=[{
            "type": "message_update",
            "target_message": {
                "id": "card-1", "role": "assistant", "content": "已替换内容",
                "status": "done", "tools": [], "attachments": [], "choices": [],
                "segments": [{"type": "text", "content": "已替换内容"}],
            },
        }]),
    )

    turn_id = _uuid(701)
    response = await history_http.client.post(
        f"{API_PREFIX}/stream",
        json={"session_id": session_id, "client_turn_id": turn_id,
              "expected_display_epoch": epoch, "text": "/refresh", "echo_user": False},
        headers={HISTORY_HEADER: "2"},
    )
    assert response.status_code == 200, response.text
    _assert_history_headers(response)
    await web_agent_app.wait_web_agent_background_tasks()
    events = _parse_sse_events(response.text)
    assert events[0]["type"] == "start"
    assert events[0]["turn"]["client_turn_id"] == turn_id

    fetched = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params={"client_turn_id": turn_id},
        headers={HISTORY_HEADER: "2"},
    )
    assert fetched.status_code == 200, fetched.text
    data = fetched.json()["data"]
    assert data["history_meta"]["turn_receipts"][0]["display_state"] == "committed"
    assert [(msg["id"], msg["content"]) for msg in data["messages"]] == [("card-1", "已替换内容")]


@pytest.mark.asyncio
async def test_http_v2_callback_modern_and_traditional_and_secret_control(history_http, monkeypatch):
    """
    版本 2 回调区分现代原子提交与传统纯转换，敏感确认控制帧不产生持久化轮次回执。
    """
    from app.application.messaging import agent as web_agent_app
    from app.application.messaging.interaction.agent import (
        AgentInteractionOption,
        agent_interaction_manager,
        build_agent_choice_callback,
    )

    detail = await _prepare_http(history_http, seed="v2-callback")
    session_id = detail["session_id"]
    epoch = detail["history_meta"]["display_epoch"]

    pending = agent_interaction_manager.create_request(
        session_id=session_id,
        user_id="1",
        channel="WebAgent",
        source="web-agent",
        username="user-1",
        title="确认方案",
        prompt="请选择",
        options=[
            AgentInteractionOption(label="保留", value="keep", description="保留旧值"),
            AgentInteractionOption(label="覆盖", value="overwrite"),
        ],
    )
    callback_data = build_agent_choice_callback(pending.request_id, 1)
    turn_id = _uuid(801)
    first = await history_http.client.post(
        f"{API_PREFIX}/callback",
        headers={HISTORY_HEADER: "2"},
        json={"session_id": session_id, "callback_data": callback_data,
              "client_turn_id": turn_id, "expected_display_epoch": epoch},
    )
    assert first.status_code == 200, first.text
    _assert_history_headers(first)
    payload = first.json()["data"]
    assert payload["traditional"] is False
    assert payload["already_selected"] is False
    assert payload["selection_message_id"] == f"choice-selection-{pending.request_id}"
    assert payload["history_meta"]["turn_receipts"][0]["display_state"] == "committed"

    # 重复提交同一回调轮次只恢复反馈且 already_selected=True。
    replayed = await history_http.client.post(
        f"{API_PREFIX}/callback",
        headers={HISTORY_HEADER: "2"},
        json={"session_id": session_id, "callback_data": callback_data,
              "client_turn_id": turn_id, "expected_display_epoch": epoch},
    )
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["data"]["already_selected"] is True

    # 同一轮次改用不同 callback_data 返回 409。
    mismatch = await history_http.client.post(
        f"{API_PREFIX}/callback",
        headers={HISTORY_HEADER: "2"},
        json={"session_id": session_id, "callback_data": build_agent_choice_callback(pending.request_id, 2),
              "client_turn_id": turn_id, "expected_display_epoch": epoch},
    )
    assert mismatch.status_code == 409

    # 显式复查使用新轮次。固定后续时钟以稳定复现重新构造回显导致的时间戳冲突。
    history_url = f"{API_PREFIX}/sessions/{session_id}"
    before = await history_http.client.get(history_url, headers={HISTORY_HEADER: "2"})
    (original,) = before.json()["data"]["messages"]
    build_message = web_agent_app.build_web_agent_display_message

    def later_message(*args, **kwargs):
        """
        让后续构造的每条展示消息比首次回执晚一秒，不依赖实际调度时间。
        """
        return {**build_message(*args, **kwargs), "createdAt": original["createdAt"] + 1000}

    with monkeypatch.context() as patch:
        patch.setattr(web_agent_app, "build_web_agent_display_message", later_message)
        for turn, claimed in ((806, False), (807, True)):
            if claimed:
                assert agent_interaction_manager.claim_web_choice(pending.request_id, "1", session_id)
            recheck = await history_http.client.post(
                f"{API_PREFIX}/callback", headers={HISTORY_HEADER: "2"},
                json={"session_id": session_id, "callback_data": callback_data,
                      "client_turn_id": _uuid(turn), "expected_display_epoch": epoch},
            )
            assert recheck.status_code == 200, recheck.text
            checked = recheck.json()["data"]
            assert checked["already_selected"] is claimed
            assert checked["selection_message_id"] == original["id"]
            (receipt,) = checked["history_meta"]["turn_receipts"]
            assert receipt["client_turn_id"] == _uuid(turn)
            assert receipt["display_state"] == "committed"
            assert receipt["message_ids"] == [original["id"]]

            if not claimed:
                saved = await history_http.client.put(
                    f"{history_url}/display", headers={HISTORY_HEADER: "2"},
                    json={"expected_display_epoch": epoch, "messages": [original],
                          "expected_display_revision": checked["history_meta"]["display_revision"]},
                )
                assert saved.status_code == 200, saved.text

        # 同一 ID 对应不同选择内容时仍须拒绝，不能借复查覆盖已有回显。
        patch.setattr(pending, "title", "不同的方案")
        conflict = await history_http.client.post(
            f"{API_PREFIX}/callback", headers={HISTORY_HEADER: "2"},
            json={"session_id": session_id, "callback_data": callback_data,
                  "client_turn_id": _uuid(805), "expected_display_epoch": epoch},
        )
        assert conflict.status_code == 409, conflict.text
    after = await history_http.client.get(history_url, headers={HISTORY_HEADER: "2"})
    assert after.json()["data"]["messages"] == [original]

    # 传统回调只转换 payload，不伪造 turn_receipts。
    monkeypatch.setattr(web_agent_app, "ensure_web_agent_command_allowed", lambda _user: None)
    trad = await history_http.client.post(
        f"{API_PREFIX}/callback",
        headers={HISTORY_HEADER: "2"},
        json={"session_id": session_id, "callback_data": "plugin:ok",
              "client_turn_id": _uuid(802), "expected_display_epoch": epoch},
    )
    assert trad.status_code == 200, trad.text
    assert trad.json()["data"]["traditional"] is True
    assert trad.json()["data"]["message"] == "CALLBACK:plugin:ok"
    assert "already_selected" not in trad.json()["data"]
    assert "history_meta" not in trad.json()["data"]

    # 敏感确认控制帧不写轮次回执，并保留 secret-confirmation 控制头。
    fake_manager = SimpleNamespace(
        is_session_busy=lambda _sid: False,
        matches_secret_confirmation=lambda *_args, **_kwargs: True,
        submit_steering_message=AsyncMock(return_value=None),
        process_message=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_web_agent_type", lambda: object)
    monkeypatch.setattr(
        web_agent_app, "get_api_runtime_config_snapshot", lambda: SimpleNamespace(ai_agent_enable=True),
    )
    monkeypatch.setattr(web_agent_app, "bind_web_agent_user_session", lambda _uid, _sid: None)

    secret_turn = _uuid(803)
    secret_resp = await history_http.client.post(
        f"{API_PREFIX}/stream",
        headers={HISTORY_HEADER: "2", "X-MoviePilot-Agent-Interaction": "1"},
        json={"session_id": session_id, "client_turn_id": secret_turn,
              "expected_display_epoch": epoch, "text": "确认", "echo_user": True},
    )
    assert secret_resp.status_code == 200, secret_resp.text
    assert secret_resp.headers.get("X-MoviePilot-Agent-Control") == "secret-confirmation"
    await web_agent_app.wait_web_agent_background_tasks()
    check_secret = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params={"client_turn_id": secret_turn},
        headers={HISTORY_HEADER: "2"},
    )
    assert check_secret.json()["data"]["history_meta"]["turn_receipts"][0]["display_state"] == "unknown"


@pytest.mark.asyncio
async def test_http_v2_stream_defers_admission_across_readiness_and_transcription_retries(
    history_http, monkeypatch,
):
    """
    服务未就绪、语音转写失败或空输入前置校验失败时不得落库准入，
    使用同一 client_turn_id 重试在恢复后必须正常执行并提交。
    """
    from app.application.messaging import agent as web_agent_app

    detail = await _prepare_http(history_http, seed="v2-defer-admission")
    session_id = detail["session_id"]
    epoch = detail["history_meta"]["display_epoch"]

    monkeypatch.setattr(
        web_agent_app, "get_api_runtime_config_snapshot", lambda: SimpleNamespace(ai_agent_enable=True),
    )
    monkeypatch.setattr(web_agent_app, "bind_web_agent_user_session", lambda _uid, _sid: None)
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: None)
    monkeypatch.setattr(web_agent_app.agent_application, "get_running_agent_manager", lambda: None)

    readiness_turn = _uuid(821)
    first_not_ready = await history_http.client.post(
        f"{API_PREFIX}/stream",
        headers={HISTORY_HEADER: "2"},
        json={
            "session_id": session_id,
            "client_turn_id": readiness_turn,
            "expected_display_epoch": epoch,
            "text": "查询订阅",
        },
    )
    assert first_not_ready.status_code == 200, first_not_ready.text
    assert any(item.get("type") == "error" for item in _parse_sse_events(first_not_ready.text))
    check_unadmitted = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params={"client_turn_id": readiness_turn},
        headers={HISTORY_HEADER: "2"},
    )
    assert check_unadmitted.json()["data"]["history_meta"]["turn_receipts"][0]["display_state"] == "unknown"

    run_calls: list[str] = []

    async def _run_agent(**kwargs):
        """
        记录真实执行的提示词并输出答复。
        """
        run_calls.append(kwargs["message"])
        kwargs["output_callback"](f"已处理:{kwargs['message']}")

    fake_manager = SimpleNamespace(
        is_session_busy=lambda _sid: False,
        matches_secret_confirmation=lambda *_args, **_kwargs: False,
        submit_steering_message=AsyncMock(return_value=None),
        process_message=AsyncMock(side_effect=_run_agent),
    )
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_web_agent_type", lambda: object)

    # 服务恢复后以同一 client_turn_id 重试，应真正执行并提交。
    retry_ready = await history_http.client.post(
        f"{API_PREFIX}/stream",
        headers={HISTORY_HEADER: "2"},
        json={
            "session_id": session_id,
            "client_turn_id": readiness_turn,
            "expected_display_epoch": epoch,
            "text": "查询订阅",
        },
    )
    assert retry_ready.status_code == 200, retry_ready.text
    await web_agent_app.wait_web_agent_background_tasks()
    assert run_calls == ["查询订阅"]
    check_committed = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params={"client_turn_id": readiness_turn},
        headers={HISTORY_HEADER: "2"},
    )
    assert check_committed.json()["data"]["history_meta"]["turn_receipts"][0]["display_state"] == "committed"

    # 语音识别瞬时失败不得消耗 client_turn_id，恢复后同 ID 重试必须成功。
    audio_turn = _uuid(822)
    monkeypatch.setattr(web_agent_app, "transcribe_web_agent_audio_input", AsyncMock(return_value=""))
    audio_fail = await history_http.client.post(
        f"{API_PREFIX}/stream",
        headers={HISTORY_HEADER: "2"},
        json={
            "session_id": session_id,
            "client_turn_id": audio_turn,
            "expected_display_epoch": epoch,
            "text": "",
            "audio_refs": ["audio-1"],
        },
    )
    assert audio_fail.status_code == 200, audio_fail.text
    assert any("语音识别失败" in str(item.get("message", "")) for item in _parse_sse_events(audio_fail.text))
    check_audio_unadmitted = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params={"client_turn_id": audio_turn},
        headers={HISTORY_HEADER: "2"},
    )
    assert check_audio_unadmitted.json()["data"]["history_meta"]["turn_receipts"][0]["display_state"] == "unknown"

    monkeypatch.setattr(web_agent_app, "transcribe_web_agent_audio_input", AsyncMock(return_value="搜索沙丘"))
    audio_retry = await history_http.client.post(
        f"{API_PREFIX}/stream",
        headers={HISTORY_HEADER: "2"},
        json={
            "session_id": session_id,
            "client_turn_id": audio_turn,
            "expected_display_epoch": epoch,
            "text": "",
            "audio_refs": ["audio-1"],
        },
    )
    assert audio_retry.status_code == 200, audio_retry.text
    await web_agent_app.wait_web_agent_background_tasks()
    assert run_calls == ["查询订阅", "搜索沙丘"]
    check_audio_committed = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params={"client_turn_id": audio_turn},
        headers={HISTORY_HEADER: "2"},
    )
    assert check_audio_committed.json()["data"]["history_meta"]["turn_receipts"][0]["display_state"] == "committed"

    # 未知传统命令和空提示均不得落库准入。
    monkeypatch.setattr(web_agent_app, "transcribe_web_agent_audio_input", AsyncMock(return_value=""))
    for bad_turn, bad_text in ((_uuid(823), ""), (_uuid(824), "/unknown_cmd")):
        monkeypatch.setattr(web_agent_app, "ensure_web_agent_command_allowed", lambda _user: None)
        monkeypatch.setattr(
            web_agent_app,
            "get_web_agent_unknown_command_message",
            lambda txt: "未知命令" if txt == "/unknown_cmd" else None,
        )
        bad_resp = await history_http.client.post(
            f"{API_PREFIX}/stream",
            headers={HISTORY_HEADER: "2"},
            json={
                "session_id": session_id,
                "client_turn_id": bad_turn,
                "expected_display_epoch": epoch,
                "text": bad_text,
            },
        )
        assert bad_resp.status_code == 200, bad_resp.text
        check_bad = await history_http.client.get(
            f"{API_PREFIX}/sessions/{session_id}",
            params={"client_turn_id": bad_turn},
            headers={HISTORY_HEADER: "2"},
        )
        assert check_bad.json()["data"]["history_meta"]["turn_receipts"][0]["display_state"] == "unknown"


@pytest.mark.asyncio
async def test_http_v2_stream_deferred_admission_handles_concurrent_replay_and_conflict(
    history_http, monkeypatch,
):
    """
    通过初次读取后的并发延迟准入在重复提交时仅回放回执不二次执行，摘要冲突返回 409。
    """
    from app.application.messaging import agent as web_agent_app

    detail = await _prepare_http(history_http, seed="v2-defer-race")
    session_id = detail["session_id"]
    epoch = detail["history_meta"]["display_epoch"]

    run_calls: list[str] = []

    async def _run_agent(**kwargs):
        """
        记录主 Agent 是否被调用。
        """
        run_calls.append(kwargs["message"])
        kwargs["output_callback"]("完成")

    fake_manager = SimpleNamespace(
        is_session_busy=lambda _sid: False,
        matches_secret_confirmation=lambda *_args, **_kwargs: False,
        submit_steering_message=AsyncMock(return_value=None),
        process_message=AsyncMock(side_effect=_run_agent),
    )
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_web_agent_type", lambda: object)
    monkeypatch.setattr(
        web_agent_app, "get_api_runtime_config_snapshot", lambda: SimpleNamespace(ai_agent_enable=True),
    )
    monkeypatch.setattr(web_agent_app, "bind_web_agent_user_session", lambda _uid, _sid: None)

    race_turn = _uuid(825)
    body = {
        "session_id": session_id,
        "client_turn_id": race_turn,
        "expected_display_epoch": epoch,
        "text": "并发测试",
    }
    first_read = await history_http.persistence.async_read_history_session(
        session_id=session_id, user_id="1", client_turn_ids=(race_turn,),
    )
    assert first_read is not None
    # 先在延迟准入前模拟另一个并发请求已完成同摘要准入。
    digest = agent_endpoint._stream_history_digest(
        session_id,
        agent_endpoint.AgentHistoryStreamRequest(**body),
    )
    await history_http.persistence.async_admit_history(
        version=first_read.version,
        client_turn_id=race_turn,
        request_digest=digest,
    )

    # 强制本次请求绕过初次快照快路径，验证延迟准入回调的并发重放路径。
    monkeypatch.setattr(
        history_http.persistence,
        "async_read_history_session",
        AsyncMock(return_value=first_read),
    )
    replay_resp = await history_http.client.post(
        f"{API_PREFIX}/stream", headers={HISTORY_HEADER: "2"}, json=body,
    )
    assert replay_resp.status_code == 200, replay_resp.text
    events = _parse_sse_events(replay_resp.text)
    assert [item["type"] for item in events] == ["start", "done"]
    assert events[0]["turn"]["replayed"] is True
    assert run_calls == []

    # 并发请求若参数摘要冲突，延迟准入抛出的 AgentHistoryConflictError 必须映射为 409。
    conflict_resp = await history_http.client.post(
        f"{API_PREFIX}/stream",
        headers={HISTORY_HEADER: "2"},
        json={**body, "text": "不同内容"},
    )
    assert conflict_resp.status_code == 409
    assert run_calls == []


@pytest.mark.asyncio
async def test_http_v2_choice_followup_stream_reuses_persisted_receipt_without_wire_id_conflict(
    history_http, monkeypatch,
):
    """
    版本 2 选择回调后的 /stream 续流（含默认 echo_user=True）必须复用回调落库的
    choice-selection 回执，不触发 wire ID 冲突并完整提交助手回复。
    """
    from app.application.messaging import agent as web_agent_app
    from app.application.messaging.interaction.agent import (
        AgentInteractionOption,
        agent_interaction_manager,
        build_agent_choice_callback,
    )
    from app.application.messaging.webagent.stream import _find_persisted_history_message

    assert _find_persisted_history_message("{bad-json", "id") is None
    assert _find_persisted_history_message("{}", "id") is None

    detail = await _prepare_http(history_http, seed="v2-choice-followup")
    session_id = detail["session_id"]
    epoch = detail["history_meta"]["display_epoch"]

    pending = agent_interaction_manager.create_request(
        session_id=session_id,
        user_id="1",
        channel="WebAgent",
        source="web-agent",
        username="user-1",
        title="确认方案",
        prompt="请选择",
        options=[AgentInteractionOption(label="保留", value="keep", description="保留旧值")],
    )
    callback_turn = _uuid(811)
    cb_resp = await history_http.client.post(
        f"{API_PREFIX}/callback",
        headers={HISTORY_HEADER: "2"},
        json={
            "session_id": session_id,
            "callback_data": build_agent_choice_callback(pending.request_id, 1),
            "client_turn_id": callback_turn,
            "expected_display_epoch": epoch,
        },
    )
    assert cb_resp.status_code == 200, cb_resp.text
    cb_data = cb_resp.json()["data"]
    selection_id = cb_data["selection_message_id"]
    after_cb = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}", headers={HISTORY_HEADER: "2"},
    )
    persisted_receipt = after_cb.json()["data"]["messages"][0]
    assert persisted_receipt["id"] == selection_id

    async def _run_choice(**kwargs):
        """
        向事件流输出助手答复，验证续流持久化提交。
        """
        kwargs["output_callback"]("已按你的选择保留旧值")

    fake_manager = SimpleNamespace(
        is_session_busy=lambda _sid: False,
        matches_secret_confirmation=lambda *_args, **_kwargs: False,
        submit_steering_message=AsyncMock(return_value=None),
        process_message=AsyncMock(side_effect=_run_choice),
    )
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_web_agent_type", lambda: object)
    monkeypatch.setattr(
        web_agent_app, "get_api_runtime_config_snapshot", lambda: SimpleNamespace(ai_agent_enable=True),
    )
    monkeypatch.setattr(web_agent_app, "bind_web_agent_user_session", lambda _uid, _sid: None)

    exec_turn = _uuid(812)
    stream_resp = await history_http.client.post(
        f"{API_PREFIX}/stream",
        headers={HISTORY_HEADER: "2"},
        json={
            "session_id": session_id,
            "client_turn_id": exec_turn,
            "expected_display_epoch": epoch,
            "text": "keep",
            "echo_user": True,
            "choice_selection": cb_data["choice_selection"],
        },
    )
    assert stream_resp.status_code == 200, stream_resp.text
    events = _parse_sse_events(stream_resp.text)
    start_event = next(item for item in events if item.get("turn"))
    assert start_event["turn"]["input_message_id"] == selection_id
    await web_agent_app.wait_web_agent_background_tasks()

    final = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params=[("client_turn_id", callback_turn), ("client_turn_id", exec_turn)],
        headers={HISTORY_HEADER: "2"},
    )
    assert final.status_code == 200, final.text
    body = final.json()["data"]
    receipts = {item["client_turn_id"]: item for item in body["history_meta"]["turn_receipts"]}
    assert receipts[callback_turn]["display_state"] == "committed"
    assert receipts[exec_turn]["display_state"] == "committed"
    assert receipts[exec_turn]["commit_revision"] == body["history_meta"]["display_revision"]
    assert len(body["messages"]) == 2
    assert body["messages"][0]["id"] == selection_id
    assert body["messages"][0]["createdAt"] == persisted_receipt["createdAt"]
    assert body["messages"][1]["role"] == "assistant"
    assert "保留旧值" in body["messages"][1]["content"]


@pytest.mark.asyncio
async def test_http_v2_choice_followup_stream_after_deleted_receipt_does_not_resurrect_retired_id(
    history_http, monkeypatch,
):
    """
    回调落库的 choice-selection 消息在续流前被用户清空时，续流不得以旧 ID 复活该消息，
    仍应正常持久化本次助手回复。
    """
    from app.application.messaging import agent as web_agent_app
    from app.application.messaging.interaction.agent import (
        AgentInteractionOption,
        agent_interaction_manager,
        build_agent_choice_callback,
    )

    detail = await _prepare_http(history_http, seed="v2-choice-deleted")
    session_id = detail["session_id"]
    epoch = detail["history_meta"]["display_epoch"]

    pending = agent_interaction_manager.create_request(
        session_id=session_id,
        user_id="1",
        channel="WebAgent",
        source="web-agent",
        username="user-1",
        title="确认方案",
        prompt="请选择",
        options=[AgentInteractionOption(label="覆盖", value="overwrite")],
    )
    cb_resp = await history_http.client.post(
        f"{API_PREFIX}/callback",
        headers={HISTORY_HEADER: "2"},
        json={
            "session_id": session_id,
            "callback_data": build_agent_choice_callback(pending.request_id, 1),
            "client_turn_id": _uuid(813),
            "expected_display_epoch": epoch,
        },
    )
    assert cb_resp.status_code == 200, cb_resp.text
    cb_data = cb_resp.json()["data"]
    cb_revision = cb_data["history_meta"]["display_revision"]

    cleared = await history_http.client.put(
        f"{API_PREFIX}/sessions/{session_id}/display",
        headers={HISTORY_HEADER: "2"},
        json={
            "expected_display_epoch": epoch,
            "expected_display_revision": cb_revision,
            "messages": [],
        },
    )
    assert cleared.status_code == 200, cleared.text

    async def _run_choice(**kwargs):
        """
        输出助手回复以验证无旧回执时的续流提交。
        """
        kwargs["output_callback"]("已完成覆盖")

    fake_manager = SimpleNamespace(
        is_session_busy=lambda _sid: False,
        matches_secret_confirmation=lambda *_args, **_kwargs: False,
        submit_steering_message=AsyncMock(return_value=None),
        process_message=AsyncMock(side_effect=_run_choice),
    )
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_running_agent_manager", lambda: fake_manager)
    monkeypatch.setattr(web_agent_app.agent_application, "get_web_agent_type", lambda: object)
    monkeypatch.setattr(
        web_agent_app, "get_api_runtime_config_snapshot", lambda: SimpleNamespace(ai_agent_enable=True),
    )
    monkeypatch.setattr(web_agent_app, "bind_web_agent_user_session", lambda _uid, _sid: None)

    exec_turn = _uuid(814)
    stream_resp = await history_http.client.post(
        f"{API_PREFIX}/stream",
        headers={HISTORY_HEADER: "2"},
        json={
            "session_id": session_id,
            "client_turn_id": exec_turn,
            "expected_display_epoch": epoch,
            "text": "overwrite",
            "echo_user": True,
            "choice_selection": cb_data["choice_selection"],
        },
    )
    assert stream_resp.status_code == 200, stream_resp.text
    await web_agent_app.wait_web_agent_background_tasks()

    final = await history_http.client.get(
        f"{API_PREFIX}/sessions/{session_id}",
        params={"client_turn_id": exec_turn},
        headers={HISTORY_HEADER: "2"},
    )
    assert final.status_code == 200, final.text
    body = final.json()["data"]
    assert body["history_meta"]["turn_receipts"][0]["display_state"] == "committed"
    assert body["history_meta"]["turn_receipts"][0]["commit_revision"] == body["history_meta"]["display_revision"]
    assert len(body["messages"]) == 1
    assert body["messages"][0]["role"] == "assistant"
    assert "已完成覆盖" in body["messages"][0]["content"]


@pytest.mark.asyncio
async def test_http_legacy_traditional_callback_keeps_legacy_envelope(history_http, monkeypatch):
    """
    未协商版本的传统按钮必须返回旧客户端依赖的明确领取标志，不能被精简的 v2 联合响应模型截走。
    """
    from app.application.messaging import agent as web_agent_app

    monkeypatch.setattr(web_agent_app, "ensure_web_agent_command_allowed", lambda _user: None)
    response = await history_http.client.post(
        f"{API_PREFIX}/callback",
        json={"session_id": "legacy", "callback_data": "plugin:ok", "original_message_id": 17, "original_chat_id": "chat"},
    )
    assert response.status_code == 200, response.text
    assert HISTORY_HEADER not in response.headers
    assert response.json() == {
        "success": True,
        "message": "",
        "data": {
            "message": "CALLBACK:plugin:ok",
            "already_selected": False,
            "display_message": "plugin:ok",
            "session_id": None,
            "traditional": True,
            "original_message_id": 17,
            "original_chat_id": "chat",
            "choice_selection": None,
            "feedback": None,
        },
    }
