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
from app.api.dependencies.auth import get_current_active_user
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
    基础 DTO 不宣告尚未接完的发送能力，显式能力只能包含一个原生整数 2。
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

    只替换认证主体和静态能力，数据库提交及响应模型使用生产实现。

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

    # 不改变主应用插件路由登记；CORS 与所有异常响应仍来自真实 create_app。
    monkeypatch.setattr(app_factory, "configure_plugin_routes", lambda _registry: None)
    monkeypatch.setattr(agent_endpoint.agent_application, "get_running_agent_manager", lambda: None)
    monkeypatch.setattr(agent_endpoint, "get_configured_agent_chat_service", lambda: SimpleNamespace(
        get_accessible=fresh_accessible, to_summary=AgentChatService.to_summary,
    ))
    app = app_factory.create_app()
    app.include_router(agent_endpoint.router, prefix=API_PREFIX)
    app.dependency_overrides[get_current_active_user] = principal
    app.dependency_overrides[get_agent_chat_service] = query_service
    app.dependency_overrides[get_agent_chat_persistence] = lambda: persistence
    app.dependency_overrides[get_agent_history_capabilities] = lambda: AgentHistoryCapabilities(history_versions=[2])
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
async def test_http_capabilities_are_authenticated_read_only_and_default_disabled(history_http):
    """
    生产能力保持空列表；认证、只读及部署关闭均由真实 ASGI 验证。
    """
    history_http.app.dependency_overrides.pop(get_agent_history_capabilities)
    response = await history_http.client.get(f"{API_PREFIX}/history-capabilities")
    assert response.json() == {"success": True, "message": "", "data": {"history_versions": []}}
    rejected = await history_http.client.get(
        f"{API_PREFIX}/history-capabilities", headers={"X-Test-Principal": "anonymous"},
    )
    assert rejected.status_code == 401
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
async def test_http_pending_senders_refuse_explicit_v2_before_business(history_http, monkeypatch, route, body):
    """
    即使隔离测试允许基础合同，尚未接线的 stream/callback 仍在副作用前明确拒绝。
    """
    business = AsyncMock(side_effect=AssertionError("业务不应执行"))
    monkeypatch.setattr(agent_endpoint.web_agent_application, "build_web_agent_stream", business)
    monkeypatch.setattr(agent_endpoint.web_agent_application, "resolve_and_save_web_agent_choice", business)
    response = await history_http.client.post(
        f"{API_PREFIX}{route}", json=body, headers={HISTORY_HEADER: "2"},
    )
    assert response.status_code == 501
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
async def test_http_owner_restrictions_never_claim_other_or_unowned_sessions(history_http):
    """
    管理员读取权限也不能 prepare、版本读取或 CAS 认领其他账号及无 owner 旧行。
    """
    detail = await _prepare_http(history_http)
    with history_http.sessions() as session:
        AgentChatOper(session).ensure_session(session_id="ownerless", username="user-9")
        session.commit()
    for session_id in (detail["session_id"], "ownerless"):
        response = await history_http.client.post(
            f"{API_PREFIX}/sessions/prepare", json={"session_id": session_id},
            headers={HISTORY_HEADER: "2", "X-Test-Principal": "9"},
        )
        assert response.status_code == 404
        response = await history_http.client.get(
            f"{API_PREFIX}/sessions/{session_id}", headers={HISTORY_HEADER: "2", "X-Test-Principal": "9"},
        )
        assert response.status_code == 404
        _assert_history_headers(response)
    with history_http.sessions() as session:
        rows = list(session.scalars(select(AgentChat)))
        assert len(rows) == 2
        assert {row.user_id for row in rows} == {"1", None}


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
    显式版本 2 的扩展 JSON 使用严格模型和原子 CAS；生产关闭能力时仍准确 501。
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
    history_http.app.dependency_overrides.pop(get_agent_history_capabilities)
    disabled = await history_http.client.put(url, content=json.dumps(body), headers=headers)
    assert disabled.status_code == 501
    _assert_history_headers(disabled)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("route,body", [
    ("/stream", {"text": "输入", "session_id": "existing", "client_turn_id": _uuid(1)}),
    ("/callback", {"callback_data": "callback", "session_id": "existing", "expected_display_epoch": _uuid(99)}),
])
@pytest.mark.asyncio
async def test_http_negotiated_extension_json_pending_senders_never_execute(
    history_http, monkeypatch, enabled, route, body,
):
    """
    扩展 JSON 的显式版本 2 在完整能力关闭或测试基础能力开启时都不执行尚未接线发送。
    """
    if not enabled:
        history_http.app.dependency_overrides.pop(get_agent_history_capabilities)
    business = AsyncMock(side_effect=AssertionError("业务不应执行"))
    monkeypatch.setattr(agent_endpoint.web_agent_application, "build_web_agent_stream", business)
    monkeypatch.setattr(agent_endpoint.web_agent_application, "resolve_and_save_web_agent_choice", business)
    response = await history_http.client.post(
        f"{API_PREFIX}{route}", content=json.dumps(body),
        headers={HISTORY_HEADER: "2", "Content-Type": "application/vnd.moviepilot+json"},
    )
    assert response.status_code == 501, response.text
    _assert_history_headers(response)
    business.assert_not_awaited()
    with history_http.sessions() as session:
        assert list(session.scalars(select(AgentChat))) == []
