"""
用真实 SQLite 短事务验证输入准入、展示回执及遗留写者的版本隔离。
"""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.application.messaging.chat import (
    AgentHistoryConflictError,
    AgentHistoryMessageReplacement,
    AgentHistoryPreconditionRequiredError,
    AgentHistorySessionMetadata,
    AgentHistoryTurnCommit,
    AgentHistoryWriteConflictError,
    agent_history_request_digest,
)
from app.db.adapters.chat import TransactionalAgentHistoryRepository
from app.db.models.agentchat import AgentChat
from app.db.models.agentinvocation import AgentInvocation
from app.db.models.agenttask import AgentTask
from app.db.oper import agentchat as chat_oper_module
from app.db.oper.agentchat import AgentChatOper


@pytest.fixture
def history(tmp_path):
    """
    为本用例创建独占文件数据库，每个操作使用新 Session，结束后关闭所有连接。
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'history.db'}", connect_args={"timeout": 30})
    AgentChat.__table__.create(engine)
    AgentInvocation.__table__.create(engine)
    AgentTask.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    yield TransactionalAgentHistoryRepository(factory), factory
    engine.dispose()


def _request(text="相同正文"):
    """
    构造包含模式和附件参数的完整规范执行摘要。
    """
    return agent_history_request_digest({"session_id": "s", "text": text, "attachments": [], "mode": "ordinary"})


def _admit(repository, session_id, user_id, client_turn_id, digest):
    """
    模拟显式准备后携带服务器实例接纳输入，不用缺少 epoch 的安全旁路。
    """
    prepared = repository.prepare(session_id, user_id)
    return repository.admit(prepared.version, client_turn_id, digest)


def _message(identity, content="内容", role="assistant"):
    """
    构造包含稳定 wire 身份的最终展示行。
    """
    return {"id": identity, "role": role, "content": content, "createdAt": "2026-12-13T00:00:00Z"}


def test_prepare_commits_source_metadata_with_the_same_snapshot_and_keeps_original_alias(history):
    """
    首次准备提交完整来源，规范 ID 再打开保留原种子、渠道及展示内容。
    """
    repository, factory = history
    metadata = AgentHistorySessionMetadata(client_session_id="client-seed", username="alice-name",
        channel="Web", source="web-agent", original_chat_id="original")
    prepared = repository.prepare("canonical", "alice", metadata)
    assert prepared.version.user_id == "alice"
    assert prepared.summary.client_session_id == "client-seed"
    assert prepared.summary.username == "alice-name"
    assert prepared.summary.channel == "Web"
    assert prepared.summary.source == "web-agent"
    assert prepared.summary.original_chat_id == "original"
    assert prepared.summary.message_count == 0
    assert prepared.summary.created_at and prepared.summary.updated_at
    with factory() as session:
        row = session.get(AgentChat, prepared.version.chat_id)
        assert row.client_session_id == prepared.summary.client_session_id
        assert row.created_at == prepared.summary.created_at
        assert row.history_protected
    reopened = repository.prepare("canonical", "alice", AgentHistorySessionMetadata(
        client_session_id="canonical", channel="Telegram", source="another", username="other-name"))
    assert reopened.version == prepared.version
    assert reopened.summary.client_session_id == "client-seed"
    assert reopened.summary.channel == "Web"
    assert reopened.summary.source == "web-agent"
    assert reopened.summary.username == "alice-name"
    assert reopened.messages_json == "[]"
    assert reopened.receipts == ()


def test_prepare_metadata_failure_rolls_back_chat_and_protection(history, monkeypatch):
    """
    元数据写入及保护处于同一短事务，提交失败不留下半条已准备会话。
    """
    repository, factory = history

    def fail_commit(_unit_of_work):
        """
        在适配器实际提交边界抛错，后续仍由生产回滚路径收尾。
        """
        raise RuntimeError("prepare commit failed")

    with monkeypatch.context() as patcher:
        patcher.setattr("app.db.adapters.chat.SqlAlchemyUnitOfWork.commit", fail_commit)
        with pytest.raises(RuntimeError, match="prepare commit failed"):
            repository.prepare("failed-prepare", "alice", AgentHistorySessionMetadata(client_session_id="seed"))
    with factory() as session:
        assert session.execute(select(AgentChat).where(AgentChat.session_id == "failed-prepare")).scalar_one_or_none() is None


def test_history_summary_uses_same_row_and_cas_title_preserves_or_explicitly_resets(history):
    """
    标题与展示在同一 CAS 提交，冻结摘要不会被后续行修改污染。
    """
    repository, _ = history
    prepared = repository.prepare("summary", "alice")
    messages = [_message("input", "首条输入", role="user")]
    renamed = repository.replace(prepared.version, messages, title="显式标题")
    assert renamed.summary.title == "显式标题"
    assert renamed.summary.message_count == len(json.loads(renamed.messages_json)) == 1
    preserved = repository.replace(renamed.version, messages)
    assert preserved.summary.title == "显式标题"
    reset = repository.replace(preserved.version, messages, title="  ")
    assert reset.summary.title == "首条输入"
    assert renamed.summary.title == "显式标题"
    with pytest.raises(AgentHistoryConflictError, match="展示版本"):
        repository.replace(renamed.version, [], title="迟到标题")
    assert repository.read(reset.version, ()).summary.title == "首条输入"


def test_concurrent_prepare_fills_missing_metadata_without_overwriting_first_alias(history, monkeypatch):
    """
    两个事务先读到空字段后先后提交，后提交者不能覆盖已落库的首次别名及来源。
    """
    repository, _ = history
    monkeypatch.setattr(AgentChatOper, "_now", staticmethod(lambda: "2026-12-13 01:02:03"))
    prepared = repository.prepare("metadata-race", "alice")
    second_ready = threading.Event()
    first_committed = threading.Event()
    local = threading.local()
    original_ensure = AgentChatOper.ensure_session

    def ordered_ensure(self, *args, **kwargs):
        """
        两个实际 Session 均读取缺失字段后，固定第一事务先提交再释放第二事务。
        """
        chat = original_ensure(self, *args, **kwargs)
        assert chat.client_session_id is None
        if local.position == "first":
            assert second_ready.wait(5), "第二准备事务未读到缺失别名"
        else:
            second_ready.set()
            assert first_committed.wait(5), "第一准备事务尚未提交"
        return chat

    def prepare(position):
        """
        使用独立生产短事务补齐不同候选元数据，仅为已确认先提交者保留来源。
        """
        local.position = position
        metadata = AgentHistorySessionMetadata(
            client_session_id="client-seed" if position == "first" else "metadata-race",
            username="alice-name" if position == "first" else "later-name",
            channel="Web" if position == "first" else "Telegram",
            source="web-agent" if position == "first" else "another",
            original_chat_id="original" if position == "first" else "later",
        )
        result = repository.prepare("metadata-race", "alice", metadata)
        if position == "first":
            first_committed.set()
        return result

    monkeypatch.setattr(AgentChatOper, "ensure_session", ordered_ensure)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(prepare, "first")
        second = executor.submit(prepare, "second")
        left, right = first.result(timeout=10), second.result(timeout=10)
    current = repository.read(prepared.version, ())
    assert current.summary.client_session_id == "client-seed"
    assert current.summary.username == "alice-name"
    assert current.summary.channel == "Web"
    assert current.summary.source == "web-agent"
    assert current.summary.original_chat_id == "original"
    assert left.summary == right.summary == current.summary
    assert left.version == right.version == current.version


def test_prepare_after_concurrent_display_commit_returns_one_current_row_snapshot(history, monkeypatch):
    """
    准备读取旧行后另一事务提交展示，元数据提交响应必须使用同一当前行重新投影。
    """
    repository, _ = history
    monkeypatch.setattr(AgentChatOper, "_now", staticmethod(lambda: "2026-12-13 01:02:03"))
    prepared = repository.prepare("summary-race", "alice")
    original_ensure = AgentChatOper.ensure_session
    ready = threading.Event()
    writer_committed = threading.Event()
    messages = [_message("concurrent", "已提交的新展示", role="user")]

    def pause_after_old_read(self, *args, **kwargs):
        """
        保留实际准备事务读出的旧对象，等另一个真实展示事务提交后才继续写元数据。
        """
        chat = original_ensure(self, *args, **kwargs)
        assert chat.display_revision == prepared.version.revision
        assert chat.display_messages == []
        ready.set()
        assert writer_committed.wait(5), "独立展示事务尚未提交"
        return chat

    def write_display():
        """
        在独立 Session 通过真实 CAS 提交新标题和展示，不替换数据库执行结果。
        """
        assert ready.wait(5), "准备事务尚未读到旧行"
        result = repository.replace(prepared.version, messages, title="新标题")
        writer_committed.set()
        return result

    monkeypatch.setattr(AgentChatOper, "ensure_session", pause_after_old_read)
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(repository.prepare, "summary-race", "alice",
                                  AgentHistorySessionMetadata(client_session_id="client-seed"))
        writer = executor.submit(write_display)
        response, committed = pending.result(timeout=10), writer.result(timeout=10)
    actual = repository.read(prepared.version, ())
    assert response == actual
    assert response.version == committed.version
    assert response.version.revision == prepared.version.revision + 1
    assert json.loads(response.messages_json) == messages
    assert response.summary.title == "新标题"
    assert response.summary.message_count == 1
    assert response.summary.client_session_id == "client-seed"


@pytest.mark.parametrize("old_title", (None, "", "  ", "未命名会话", "原自定义标题"))
def test_v2_replace_omitted_title_preserves_every_stored_title_and_v1_still_generates(
    history, old_title,
):
    """
    v2 标题省略原样保留 null、空白及占位值；显式空白重置，v1 自动生成保持。
    """
    repository, factory = history
    prepared = repository.prepare("nullable-title", "alice")
    with factory.begin() as session:
        session.get(AgentChat, prepared.version.chat_id).title = old_title
    before = repository.read(prepared.version, ())
    messages = [_message("user-input", "新输入标题", role="user")]
    preserved = repository.replace(before.version, messages)
    assert preserved.summary.title == old_title
    assert repository.read(preserved.version, ()).summary.title == old_title
    reset = repository.replace(preserved.version, messages, title="  ")
    assert reset.summary.title == "新输入标题"
    with factory.begin() as session:
        legacy = AgentChatOper(session).save_display_messages("legacy-title", "alice", messages)
        assert legacy.title == "新输入标题"


def test_protected_legacy_replace_requires_version_preconditions(history):
    """
    已保护会话的旧完整替换抛专用前置条件错误，不能误报普通写竞争或修改展示。
    """
    repository, factory = history
    prepared = repository.prepare("protected-legacy", "alice")
    with factory.begin() as session:
        with pytest.raises(AgentHistoryPreconditionRequiredError):
            AgentChatOper(session).save_display_messages("protected-legacy", "alice", [_message("late")])
    actual = repository.read(prepared.version, ())
    assert actual.version == prepared.version
    assert actual.messages_json == prepared.messages_json


@pytest.mark.parametrize("change", ("protect", "revision", "delete", "recreate"))
def test_legacy_cas_refreshes_protection_but_keeps_other_conflicts_distinct(history, monkeypatch, change):
    """
    旧读后保护翻转须用专类；实际 SQL 的纯版本竞争、删除及新 epoch 仍保持写冲突。
    """
    repository, factory = history
    monkeypatch.setattr(AgentChatOper, "_now", staticmethod(lambda: "2026-12-13 01:02:03"))
    with factory.begin() as session:
        original = AgentChatOper(session).save_display_messages("legacy-cas", "alice", [_message("original")])
        chat_id, original_epoch = original.id, original.display_epoch
    original_execute = chat_oper_module.execute_dml
    rowcounts = []

    with factory() as stale_session:
        def competing_execute(db, statement, execution_options=None):
            """
            在旧 CAS 的真实 SQL 发送前提交独立竞争事务，再执行原 UPDATE 取得实际零行结果。
            """
            if db is stale_session:
                if change == "protect":
                    repository.read_session("legacy-cas", "alice", ())
                elif change == "revision":
                    with factory.begin() as writer:
                        AgentChatOper(writer).append_display_messages("legacy-cas", "alice", [_message("winner")])
                else:
                    with factory.begin() as writer:
                        writer.delete(writer.get(AgentChat, chat_id))
                    if change == "recreate":
                        recreated = repository.prepare("legacy-cas", "alice")
                        assert recreated.version.epoch != original_epoch
                affected = original_execute(db, statement, execution_options)
                rowcounts.append(affected)
                return affected
            return original_execute(db, statement, execution_options)

        monkeypatch.setattr(chat_oper_module, "execute_dml", competing_execute)
        expected = AgentHistoryPreconditionRequiredError if change == "protect" else AgentHistoryWriteConflictError
        with pytest.raises(expected) as caught:
            AgentChatOper(stale_session).save_display_messages("legacy-cas", "alice", [_message("stale")])
        assert isinstance(caught.value, AgentHistoryPreconditionRequiredError) is (change == "protect")
        assert rowcounts == [0]
        stale_session.rollback()
    with factory() as session:
        row = session.get(AgentChat, chat_id)
        if change == "delete":
            assert row is None
        else:
            assert all(message.get("id") != "stale" for message in row.display_messages)
            assert bool(row.history_protected) is (change in ("protect", "recreate"))


def test_admission_repeat_is_query_only_and_different_input_conflicts(history):
    """
    同输入仅一次取得资格，accepted 无论经过多久都不自动重新发放执行资格。
    """
    repository, _ = history
    client_id = str(uuid4())
    first = _admit(repository, "s", "alice", client_id, _request())
    repeated = _admit(repository, "s", "alice", client_id, _request())
    assert first.admitted is True
    assert repeated.admitted is False
    assert first.receipt == repeated.receipt
    assert repeated.receipt.state == "accepted"
    assert repeated.receipt.commit_revision is None
    with pytest.raises(AgentHistoryConflictError, match="执行参数"):
        _admit(repository, "s", "alice", client_id, _request("另一输入"))


def test_commit_receipt_and_messages_share_atomic_version_and_are_immutable(history):
    """
    只有展示实际提交后才能读取 committed 回执，输入容器后续修改不影响冻结结果。
    """
    repository, _ = history
    client_id = str(uuid4())
    first = _admit(repository, "s", "alice", client_id, _request())
    messages = [_message("u", role="user"), _message("a")]
    committed = repository.commit_turn(first.snapshot.version, client_id, _request(), messages)
    messages[0]["content"] = "外部修改"
    assert json.loads(committed.messages_json)[0]["content"] == "内容"
    assert committed.receipts[0].state == "committed"
    assert committed.receipts[0].message_ids == ("u", "a")
    assert committed.receipts[0].commit_revision == committed.version.revision
    assert repository.read(first.snapshot.version, (client_id,)) == committed
    assert repository.commit_turn(first.snapshot.version, client_id, _request(), [_message("u", role="user"), _message("a")]) == committed
    with pytest.raises(AgentHistoryConflictError, match="不同展示"):
        repository.commit_turn(first.snapshot.version, client_id, _request(), [_message("changed")])


def test_old_replace_cannot_overwrite_protected_history_and_cas_rejects_stale_edit(history):
    """
    原无条件 PUT 写者被拒绝，明确版本替换保留回执，过期编辑不能覆盖新展示。
    """
    repository, factory = history
    client_id = str(uuid4())
    first = _admit(repository, "s", "alice", client_id, _request())
    committed = repository.commit_turn(first.snapshot.version, client_id, _request(), [_message("a")])
    with factory.begin() as session:
        with pytest.raises(AgentHistoryConflictError):
            AgentChatOper(session).save_display_messages("s", "alice", [])
    with pytest.raises(AgentHistoryConflictError, match="版本"):
        repository.replace(first.snapshot.version, [])
    cleared = repository.replace(committed.version, [])
    assert json.loads(cleared.messages_json) == []
    current = repository.read(committed.version, (client_id,))
    assert current.receipts == committed.receipts
    assert current.version.revision == committed.version.revision + 1


def test_rollback_does_not_publish_admission_or_committed_receipt(history):
    """
    暂存后回滚既不产生执行资格，也不产生展示成功回执。
    """
    repository, factory = history
    client_id = str(uuid4())
    prepared = repository.prepare("s", "alice")
    with factory() as session:
        staged = AgentChatOper(session).stage_history_admission(prepared.version, client_id, _request())
        session.rollback()
    first = _admit(repository, "s", "alice", client_id, _request())
    assert first.admitted is True
    assert first.snapshot.version.epoch == staged.snapshot.version.epoch
    assert first.receipt.turn_id != staged.receipt.turn_id
    with factory() as session:
        AgentChatOper(session).stage_history_commit(first.snapshot.version, client_id, _request(), [_message("a")])
        session.rollback()
    current = repository.read(first.snapshot.version, (client_id,))
    assert current.receipts[0].state == "accepted"
    assert json.loads(current.messages_json) == []


def test_delete_recreate_fences_old_worker_even_if_primary_key_reused(history):
    """
    删除后同会话字符串乃至主键复用也生成新 epoch，旧 worker 不得复活或污染新实例。
    """
    repository, factory = history
    client_id = str(uuid4())
    first = _admit(repository, "s", "alice", client_id, _request())
    with factory.begin() as session:
        AgentChatOper(session).delete_by_id(first.snapshot.version.chat_id)
    recreated = _admit(repository, "s", "alice", str(uuid4()), _request())
    assert recreated.snapshot.version.epoch != first.snapshot.version.epoch
    with pytest.raises(AgentHistoryConflictError, match="实例"):
        repository.commit_turn(first.snapshot.version, client_id, _request(), [_message("old")])
    assert json.loads(repository.read(recreated.snapshot.version, ()).messages_json) == []


def test_identity_principals_do_not_alias_and_legacy_duplicates_are_preserved(history):
    """
    null、空串及不同实际主体不串行；同名和重复遗留记录不被删除或错误绑定。
    """
    repository, factory = history
    with factory.begin() as session:
        session.add_all([AgentChat(session_id="s", user_id=value, username="同名", display_messages=[])
                         for value in (None, "", "alice", "alice", "bob")])
    first = _admit(repository, "s", "alice", str(uuid4()), _request())
    other = _admit(repository, "s", "bob", str(uuid4()), _request())
    assert first.snapshot.version.chat_id != other.snapshot.version.chat_id
    with factory() as session:
        rows = session.scalars(select(AgentChat).order_by(AgentChat.id)).all()
        assert len(rows) == 5
        assert [row.user_id for row in rows] == [None, "", "alice", "alice", "bob"]
        assert first.snapshot.version.chat_id == rows[3].id
    with pytest.raises(AgentHistoryConflictError, match="主体"):
        repository.read(replace(first.snapshot.version, user_id="bob"), ())


def test_conflicting_duplicate_message_rejects_whole_turn(history):
    """
    冲突 wire 身份不会留下部分展示或 committed 回执。
    """
    repository, _ = history
    client_id = str(uuid4())
    first = _admit(repository, "s", "alice", client_id, _request())
    with pytest.raises(AgentHistoryConflictError, match="wire ID"):
        repository.commit_turn(first.snapshot.version, client_id, _request(), [_message("same", "a"), _message("same", "b")])
    current = repository.read(first.snapshot.version, (client_id,))
    assert current.receipts[0].state == "accepted"
    assert json.loads(current.messages_json) == []


def test_two_sessions_concurrently_admit_same_input_only_once(history):
    """
    独立数据库连接同时首次接纳一个输入，只提交一个规范行和一次执行资格。
    """
    repository, factory = history
    client_id = str(uuid4())
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(_admit, repository, "s", "alice", client_id, _request()) for _ in range(2)]
        results = [future.result(timeout=30) for future in futures]
    assert sorted(result.admitted for result in results) == [False, True]
    assert results[0].receipt == results[1].receipt
    with factory() as session:
        assert len(session.scalars(select(AgentChat)).all()) == 1


def test_concurrent_turns_append_without_lost_updates(history):
    """
    两个独立事务提交不同输入，竞争重读只重放追加操作，不覆盖另一个展示或回执。
    """
    repository, _ = history
    identities = [str(uuid4()), str(uuid4())]
    admissions = [_admit(repository, "s", "alice", identity, _request()) for identity in identities]
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(repository.commit_turn, admission.snapshot.version, identity, _request(), [_message(identity)])
                   for identity, admission in zip(identities, admissions)]
        [future.result(timeout=30) for future in futures]
    current = repository.read(admissions[0].snapshot.version, tuple(identities))
    assert {message["id"] for message in json.loads(current.messages_json)} == set(identities)
    assert all(receipt.state == "committed" for receipt in current.receipts)
    assert len({receipt.commit_revision for receipt in current.receipts}) == 2


def test_legacy_append_advances_revision_and_keeps_history_receipt(history):
    """
    仍在使用的旧保存入口推进同一展示版本，不丢回执且不能追加冲突身份。
    """
    repository, factory = history
    client_id = str(uuid4())
    first = _admit(repository, "s", "alice", client_id, _request())
    with factory.begin() as session:
        AgentChatOper(session).append_display_messages("s", "alice", [_message("legacy")])
    current = repository.read(first.snapshot.version, (client_id,))
    assert current.version.revision == first.snapshot.version.revision + 1
    assert current.receipts == first.snapshot.receipts
    assert json.loads(current.messages_json) == [_message("legacy")]


def test_request_digest_covers_complete_execution_parameters():
    """
    对象键顺序无关，但附件、模式、null 和空列表均参与执行摘要。
    """
    assert agent_history_request_digest({"a": 1, "b": []}) == agent_history_request_digest({"b": [], "a": 1})
    assert agent_history_request_digest({"a": None}) != agent_history_request_digest({"a": []})
    assert _request() != agent_history_request_digest({"session_id": "s", "text": "相同正文", "attachments": [], "mode": "steering"})
    with pytest.raises(ValueError):
        agent_history_request_digest({"value": float("nan")})


def test_batch_commits_distinct_turn_maps_once_and_reentry_never_resurrects_cleared_rows(history):
    """
    ordinary 与 steering 一次提交各自映射；用户清空后旧结果重入不重新追加。
    """
    repository, _ = history
    ordinary, steering = str(uuid4()), str(uuid4())
    first = _admit(repository, "s", "alice", ordinary, _request())
    _admit(repository, "s", "alice", steering, _request("追问"))
    messages = [_message("u1", role="user"), _message("a1"), _message("u2", role="user"), _message("a2")]
    commits = (AgentHistoryTurnCommit(ordinary, _request(), ("u1", "a1")),
               AgentHistoryTurnCommit(steering, _request("追问"), ("u2", "a2")))
    result = repository.commit_turns(first.snapshot.version, commits, messages)
    assert [receipt.message_ids for receipt in result.receipts] == [("u1", "a1"), ("u2", "a2")]
    assert {receipt.commit_revision for receipt in result.receipts} == {result.version.revision}
    cleared = repository.replace(result.version, [])
    repeated = repository.commit_turns(first.snapshot.version, commits, messages)
    assert repeated.version == cleared.version
    assert json.loads(repeated.messages_json) == []
    assert repeated.receipts == result.receipts
    changed = [*messages[:-1], _message("a2", "改变结果")]
    with pytest.raises(AgentHistoryConflictError, match="不同展示"):
        repository.commit_turns(first.snapshot.version, commits, changed)


def test_batch_failure_is_atomic_and_committed_subset_is_not_appended_again(history):
    """
    坏映射整批回滚；新输入与已提交旧输入混合时不复活用户已删除的旧展示。
    """
    repository, _ = history
    old, new = str(uuid4()), str(uuid4())
    first = _admit(repository, "s", "alice", old, _request())
    result = repository.commit_turn(first.snapshot.version, old, _request(), [_message("old")])
    repository.replace(result.version, [])
    second = _admit(repository, "s", "alice", new, _request("新输入"))
    bad = (AgentHistoryTurnCommit(new, _request("新输入"), ("new",)),
           AgentHistoryTurnCommit(str(uuid4()), _request(), ("missing",)))
    with pytest.raises(AgentHistoryConflictError):
        repository.commit_turns(second.snapshot.version, bad, [_message("new"), _message("missing")])
    assert repository.read(second.snapshot.version, (new,)).receipts[0].state == "accepted"
    mixed = (AgentHistoryTurnCommit(old, _request(), ("old",)),
             AgentHistoryTurnCommit(new, _request("新输入"), ("new",)))
    committed = repository.commit_turns(second.snapshot.version, mixed, [_message("old"), _message("new")])
    assert json.loads(committed.messages_json) == [_message("new")]


def test_failed_database_commit_never_returns_false_committed_receipt(history, monkeypatch):
    """
    提交边界抛错时 API 只收到异常，回读仍为原 accepted 与原展示。
    """
    from app.db.uow import SqlAlchemyUnitOfWork

    repository, _ = history
    client_id = str(uuid4())
    admission = _admit(repository, "s", "alice", client_id, _request())

    def fail_commit(_self):
        """
        在真实 SQL 暂存完成后、数据库 commit 前注入失败。
        """
        raise RuntimeError("commit rejected")

    monkeypatch.setattr(SqlAlchemyUnitOfWork, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="commit rejected"):
        repository.commit_turn(admission.snapshot.version, client_id, _request(), [_message("a")])
    current = repository.read(admission.snapshot.version, (client_id,))
    assert current.receipts[0].state == "accepted"
    assert current.version == admission.snapshot.version
    assert json.loads(current.messages_json) == []


def test_separate_process_admissions_share_database_uniqueness(history, tmp_path):
    """
    两个独立进程各建 Session，同时首建同一输入，仅一个取得提交后的执行资格。
    """
    repository, factory = history
    client_id = str(uuid4())
    script = """
import json, sys, time
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.db.adapters.chat import TransactionalAgentHistoryRepository
engine = create_engine(sys.argv[1], connect_args={"timeout": 30})
repository = TransactionalAgentHistoryRepository(sessionmaker(engine, expire_on_commit=False))
ready, release = Path(sys.argv[4]), Path(sys.argv[5])
ready.write_text('ready')
start = time.monotonic()
while not release.exists():
    if time.monotonic() - start > 30:
        raise RuntimeError('barrier timeout')
    time.sleep(0.01)
prepared = repository.prepare('process-session', 'alice')
result = repository.admit(prepared.version, sys.argv[2], sys.argv[3])
print(json.dumps({'admitted': result.admitted, 'turn': result.receipt.turn_id, 'epoch': result.snapshot.version.epoch}))
engine.dispose()
"""
    release = tmp_path / "release"
    workers = []
    try:
        for number in range(2):
            ready = tmp_path / f"ready-{number}"
            worker = subprocess.Popen([sys.executable, "-c", script, str(factory.kw["bind"].url),
                client_id, _request(), str(ready), str(release)], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, env=os.environ.copy())
            workers.append(worker)
        deadline = time.monotonic() + 30
        while not all((tmp_path / f"ready-{number}").exists() for number in range(2)):
            assert time.monotonic() < deadline, "子进程未到真实数据库准入屏障"
            time.sleep(0.01)
        release.write_text("go")
        results = []
        for worker in workers:
            stdout, stderr = worker.communicate(timeout=40)
            assert worker.returncode == 0, stderr
            results.append(json.loads(stdout.splitlines()[-1]))
        assert sorted(result["admitted"] for result in results) == [False, True]
        assert results[0]["turn"] == results[1]["turn"]
        assert results[0]["epoch"] == results[1]["epoch"]
        assert _admit(repository, "process-session", "alice", client_id, _request()).admitted is False
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=10)


def test_lazy_v2_read_protects_exact_existing_owner_without_creating_or_claiming(history):
    """
    v2 GET 惰性保护现有精确主体，不创建空会话，也不按同名认领匿名历史。
    """
    repository, factory = history
    assert repository.read_session("missing", "alice", ()) is None
    with factory.begin() as session:
        session.add(AgentChat(session_id="s", user_id=None, username="alice", display_messages=[]))
    assert repository.read_session("s", "alice", ()) is None
    with factory.begin() as session:
        AgentChatOper(session).append_display_messages("s", "alice", [_message("a")])
    current = repository.read_session("s", "alice", ())
    assert json.loads(current.messages_json) == [_message("a")]
    assert current.receipts == ()
    assert repository.read_session("s", "alice", ()) == current
    with factory.begin() as session:
        with pytest.raises(AgentHistoryConflictError):
            AgentChatOper(session).save_display_messages("s", "alice", [])
    with factory() as session:
        rows = session.scalars(select(AgentChat)).all()
        assert len(rows) == 2
        assert sorted(row.history_protected for row in rows) == [False, True]


def test_first_versioned_read_preserves_legacy_activity_and_summary(history) -> None:
    """
    首次打开旧历史只升级保护并归一相同消息，不能触发改名、重排或刷新清理期限。

    :param history: 独占数据库的事务仓库与会话工厂
    """
    repository, factory = history
    message = _message("old", "不应生成新标题", role="user")
    timestamp = "2001-01-01 00:00:00"
    with factory.begin() as session:
        session.add(AgentChat(
            session_id="archive", user_id="alice", display_messages=[message, message],
            title=None, preview="保留原预览", message_count=2, created_at=timestamp, updated_at=timestamp,
        ))
    first = repository.read_session("archive", "alice", ())
    assert first is not None
    assert (first.summary.updated_at, first.summary.title) == (timestamp, None)
    assert first.summary.message_count == 1
    assert json.loads(first.messages_json) == [message]
    assert repository.read_session("archive", "alice", ()) == first
    with factory() as session:
        chat = session.get(AgentChat, first.version.chat_id)
        assert chat.history_protected and chat.history_key
        assert chat.display_messages == [message] and chat.message_count == 1
        assert (chat.updated_at, chat.title, chat.preview) == (timestamp, None, "保留原预览")


def test_first_versioned_read_retries_with_concurrent_append(history, monkeypatch) -> None:
    """
    首次保护前另一事务追加消息时重新读取，避免用旧展示覆盖最新消息。

    :param history: 真实短事务仓库和独立会话工厂
    :param monkeypatch: 在保护更新发出前提交另一个写者
    """
    repository, factory = history
    with factory.begin() as session:
        AgentChatOper(session).append_display_messages("race", "alice", [_message("first")])
    original = chat_oper_module.execute_dml
    attempts = []

    def append_before_update(db, statement, execution_options=None):
        """
        第一次更新前用独立会话追加，记录原更新和重试实际影响的行数。
        """
        if not attempts:
            with monkeypatch.context() as patcher, factory.begin() as writer:
                patcher.setattr(chat_oper_module, "execute_dml", original)
                AgentChatOper(writer).append_display_messages("race", "alice", [_message("second")])
        affected = original(db, statement, execution_options)
        attempts.append(affected)
        return affected

    monkeypatch.setattr(chat_oper_module, "execute_dml", append_before_update)
    current = repository.read_session("race", "alice", ())
    assert attempts == [0, 1]
    assert json.loads(current.messages_json) == [_message("first"), _message("second")]
    assert repository.read_session("race", "alice", ()) == current


def test_legacy_ensure_keeps_bound_row_and_distinguishes_null_empty_and_other_users(history):
    """
    后插入遗留重复行也不替代规范绑定；匿名写入不能复用另一主体的记录。
    """
    repository, factory = history
    admission = _admit(repository, "s", "alice", str(uuid4()), _request())
    with factory.begin() as session:
        session.add(AgentChat(session_id="s", user_id="alice", display_messages=[]))
    with factory.begin() as session:
        record = AgentChatOper(session).ensure_session("s", "alice", username="新显示名")
        assert record.id == admission.snapshot.version.chat_id
        anonymous = AgentChatOper(session).ensure_session("s", None)
        empty = AgentChatOper(session).ensure_session("s", "")
        other = AgentChatOper(session).ensure_session("s", "bob")
        assert len({record.id, anonymous.id, empty.id, other.id}) == 4
        assert [anonymous.user_id, empty.user_id, other.user_id] == [None, "", "bob"]


@pytest.mark.asyncio
async def test_legacy_worker_retries_pure_append_in_new_transaction_after_cas_conflict(history, monkeypatch):
    """
    旧异步 worker 的纯追加遇竞争后先回滚再开新事务，不仅记录异常而丢失保存。
    """
    import asyncio

    from app.application.messaging.chat import AgentChatPersistenceService, AgentHistoryWriteConflictError

    _, factory = history
    sessions = []
    staged = []
    original = AgentChatOper._stage_display

    class Executor:
        """
        把真实独占数据库事务交给线程，不在事件循环运行同步 SQL。
        """

        async def run(self, operation):
            """
            等待真实线程事务终态，异常向应用端口返回。
            """
            return await asyncio.to_thread(operation)

    def transaction(operation):
        """
        每次调用新建真实 Session，上次竞争必须先回滚并关闭。
        """
        with factory.begin() as session:
            sessions.append(session)
            return operation(session)

    def conflict_after_stage(self, *args, **kwargs):
        """
        首次真实 SQL 暂存后注入 CAS 竞争，下一次保留同一追加输入。
        """
        result = original(self, *args, **kwargs)
        staged.append(result.id)
        if len(staged) == 1:
            raise AgentHistoryWriteConflictError("competing version")
        return result

    monkeypatch.setattr(AgentChatOper, "_stage_display", conflict_after_stage)
    service = AgentChatPersistenceService(repository=AgentChatOper, async_executor=Executor(),
                                          sync_transaction=transaction)
    await service.async_append_display_messages(session_id="legacy-worker", user_id="alice",
                                                messages=[_message("saved-once")])
    assert len(sessions) == 2 and sessions[0] is not sessions[1]
    with factory() as session:
        rows = session.scalars(select(AgentChat)).all()
        assert len(rows) == 1
        assert rows[0].display_messages == [_message("saved-once")]
        assert rows[0].display_revision == 1


def test_reader_cannot_observe_new_receipt_before_display_transaction_commits(history):
    """
    写事务暂存期间，另一连接只能看到旧消息及 accepted，提交后同时看到新消息及回执。
    """
    from threading import Event

    repository, factory = history
    client_id = str(uuid4())
    first = _admit(repository, "s", "alice", client_id, _request())
    staged, release = Event(), Event()

    def writer():
        """
        真实 SQL 更新后停在提交前屏障，供独立读连接检查不可见状态。
        """
        with factory.begin() as session:
            AgentChatOper(session).stage_history_commit(first.snapshot.version, client_id, _request(), [_message("new")])
            staged.set()
            assert release.wait(timeout=10), "读验证未释放真实提交屏障"

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(writer)
        try:
            assert staged.wait(timeout=10)
            before = repository.read(first.snapshot.version, (client_id,))
            assert before == first.snapshot
        finally:
            release.set()
        pending.result(timeout=15)
    after = repository.read(first.snapshot.version, (client_id,))
    assert json.loads(after.messages_json) == [_message("new")]
    assert after.receipts[0].state == "committed"
    assert after.receipts[0].commit_revision == after.version.revision


def test_version_replace_preserves_first_choice_feedback_and_timestamp(history):
    """
    新版本写仍保留既有首次选项和时间，不让旧 pending 快照反转已选结果。
    """
    repository, factory = history
    selected = {"id": "choice-selection-q", "role": "user", "content": "", "createdAt": 123,
                "choice_selection": {"choice_id": "q", "selected_value": "first", "selected_label": "第一次"}}
    assistant = {**_message("assistant"), "createdAt": 100,
                 "choices": [{"id": "q", "status": "selected", "selected_value": "first"}]}
    with factory.begin() as session:
        AgentChatOper(session).append_display_messages("s", "alice", [assistant, selected])
    current = repository.read_session("s", "alice", ())
    replacement = {**assistant, "choices": [{"id": "q", "status": "pending"}]}
    stale_feedback = {**selected, "createdAt": 999,
                      "choice_selection": {"choice_id": "q", "selected_value": "changed"}}
    result = repository.replace(current.version, [replacement, stale_feedback])
    rows = json.loads(result.messages_json)
    assert rows[0]["choices"][0]["status"] == "selected"
    assert rows[0]["choices"][0]["selected_value"] == "first"
    assert rows[1]["choice_selection"]["selected_value"] == "first"
    assert rows[1]["createdAt"] == 123


def test_explicit_v2_clear_and_feedback_delete_do_not_resurrect_choice_rows(history):
    """
    有前置版本的显式删除不会被旧 choice 防降级合并补回，完整清空真实生效。
    """
    repository, factory = history
    selected = {"id": "choice-selection-q", "role": "user", "content": "", "createdAt": 123,
                "choice_selection": {"choice_id": "q", "selected_value": "first"}}
    assistant = {**_message("a"), "createdAt": 100,
                 "choices": [{"id": "q", "status": "selected", "selected_value": "first"}]}
    with factory.begin() as session:
        AgentChatOper(session).append_display_messages("s", "alice", [assistant, selected])
    current = repository.read_session("s", "alice", ())
    deleted = repository.replace(current.version, [assistant])
    assert [row["id"] for row in json.loads(deleted.messages_json)] == ["a"]
    assert json.loads(deleted.messages_json)[0]["choices"][0]["selected_value"] == "first"
    cleared = repository.replace(deleted.version, [])
    assert json.loads(cleared.messages_json) == []


def test_maintenance_preserves_unknown_turns_but_still_expires_committed_sessions(history):
    """
    accepted 不因 TTL 消失，committed 后仍遵守原会话保留策略，不永久豁免全部 v2。
    """
    from app.db.maintenance import DatabaseCleanupRepository

    repository, factory = history
    pending_id, committed_id = str(uuid4()), str(uuid4())
    pending = _admit(repository, "pending", "alice", pending_id, _request())
    admission = _admit(repository, "committed", "alice", committed_id, _request())
    committed = repository.commit_turn(admission.snapshot.version, committed_id, _request(), [_message("a")])
    with factory.begin() as session:
        for row in session.scalars(select(AgentChat)):
            row.updated_at = "2000-01-01 00:00:00"
        assert session.get(AgentChat, pending.snapshot.version.chat_id).history_pending_count == 1
        assert session.get(AgentChat, committed.version.chat_id).history_pending_count == 0
    with factory.begin() as session:
        assert DatabaseCleanupRepository.delete_agent_chats(session, "2020-01-01 00:00:00", 100) == 1
    assert repository.read(pending.snapshot.version, (pending_id,)).receipts[0].state == "accepted"
    with pytest.raises(AgentHistoryConflictError):
        repository.read(committed.version, ())


def test_maintenance_actual_delete_rechecks_admission_after_candidate_selection(history):
    """
    两个真实连接在候选选出后竞争准入，最后 DELETE 重新检查条件，保留新 accepted。
    """
    from sqlalchemy import event

    from app.db.maintenance import DatabaseCleanupRepository

    repository, factory = history
    with factory.begin() as session:
        AgentChatOper(session).append_display_messages("race", "alice", [_message("old")])
        row = session.scalars(select(AgentChat)).one()
        row.updated_at = "2000-01-01 00:00:00"
    raced = []
    engine = factory.kw["bind"]
    identity = str(uuid4())

    def before_delete(_connection, _cursor, statement, _parameters, _context, _executemany):
        """
        原 SQL 真正执行前用另一独占事务提交输入，模拟候选与删除之间的竞争。
        """
        if statement.startswith("DELETE FROM agentchat") and not raced:
            raced.append(_admit(repository, "race", "alice", identity, _request()))

    event.listen(engine, "before_cursor_execute", before_delete)
    try:
        with factory.begin() as session:
            assert DatabaseCleanupRepository.delete_agent_chats(session, "2020-01-01 00:00:00", 100) == 0
    finally:
        event.remove(engine, "before_cursor_execute", before_delete)
    assert len(raced) == 1
    assert repository.read(raced[0].snapshot.version, (identity,)).receipts[0].state == "accepted"


def test_delayed_admission_cannot_recreate_or_join_replacement_epoch(history):
    """
    显式 prepare 不给执行资格，旧 POST 捕获的 epoch 在删除和同名重建后都拒绝。
    """
    repository, factory = history
    prepared = repository.prepare("s", "alice")
    assert prepared.receipts == ()
    assert json.loads(prepared.messages_json) == []
    identity = str(uuid4())
    with factory.begin() as session:
        AgentChatOper(session).delete_by_id(prepared.version.chat_id)
    with pytest.raises(AgentHistoryConflictError, match="实例"):
        repository.admit(prepared.version, identity, _request())
    assert repository.read_session("s", "alice", ()) is None
    replacement = repository.prepare("s", "alice")
    assert replacement.version.epoch != prepared.version.epoch
    with pytest.raises(AgentHistoryConflictError, match="实例"):
        repository.admit(prepared.version, identity, _request())
    assert repository.read(replacement.version, (identity,)).receipts == ()
    fresh = repository.admit(replacement.version, str(uuid4()), _request())
    assert fresh.admitted is True


def _terminal_invocation(session_id):
    """
    构造真实终态工具回执，稳定身份用于后续写工具去重。
    """
    return AgentInvocation(principal_id="alice", session_id=session_id,
        invocation_id="already-executed", tool_name="test-write", arguments_digest="a" * 64,
        claim_token="b" * 32, status="succeeded", summary="已执行一次",
        created_at="2000-01-01 00:00:00", updated_at="2000-01-01 00:00:00")


def test_duplicate_cleanup_keeps_terminal_receipt_for_surviving_pending_canonical(history):
    """
    删除旧重复行不能顺带清掉存活规范会话的终态写回执，避免失去去重依据。
    """
    from app.db.maintenance import DatabaseCleanupRepository

    repository, factory = history
    identity = str(uuid4())
    admission = _admit(repository, "duplicate", "alice", identity, _request())
    with factory.begin() as session:
        session.add(AgentChat(session_id="duplicate", user_id="alice", display_messages=[],
            created_at="2000-01-01 00:00:00", updated_at="2000-01-01 00:00:00"))
        session.add(_terminal_invocation("duplicate"))
    with factory.begin() as session:
        deleted = DatabaseCleanupRepository.delete_agent_chats(session, "2020-01-01 00:00:00", 100)
    assert deleted == 1
    assert repository.read(admission.snapshot.version, (identity,)).receipts[0].state == "accepted"
    with factory() as session:
        assert len(session.scalars(select(AgentInvocation)).all()) == 1, "存活待确认会话不能丢失已执行回执"
    with factory.begin() as session:
        assert DatabaseCleanupRepository.delete_agent_invocations(session, "2020-01-01 00:00:00", 100) == 0


@pytest.mark.parametrize("creator", ["prepare", "legacy"])
def test_orphan_receipt_delete_rechecks_session_creation_after_candidate_selection(history, creator):
    """
    孤立回执选出后另一真实连接通过新旧入口创建会话，最终删除仍须保留去重依据。
    """
    from sqlalchemy import event

    from app.db.maintenance import DatabaseCleanupRepository

    repository, factory = history
    with factory.begin() as session:
        session.add(_terminal_invocation("orphan-race"))
    engine = factory.kw["bind"]
    prepared = []

    def before_delete(_connection, _cursor, statement, _parameters, _context, _executemany):
        """
        在实际 DELETE 语句前从另一独占连接提交版本准备或旧接口创建的会话。
        """
        if statement.startswith("DELETE FROM agentinvocation") and not prepared:
            if creator == "prepare":
                prepared.append(repository.prepare("orphan-race", "alice"))
            else:
                with factory.begin() as session:
                    prepared.append(AgentChatOper(session).ensure_session("orphan-race", "alice"))

    event.listen(engine, "before_cursor_execute", before_delete)
    try:
        with factory.begin() as session:
            deleted = DatabaseCleanupRepository.delete_agent_invocations(session, "2020-01-01 00:00:00", 100)
    finally:
        event.remove(engine, "before_cursor_execute", before_delete)
    assert len(prepared) == 1
    assert deleted == 0, "准备已提交的存活会话不能丢失候选终态回执"
    with factory() as session:
        assert len(session.scalars(select(AgentInvocation)).all()) == 1


@pytest.mark.parametrize("changed", [
    {"status": "running"},
    {"status": "unknown"},
    {"updated_at": "2030-01-01 00:00:00"},
])
def test_orphan_receipt_delete_rechecks_status_and_cutoff(history, changed):
    """
    孤立候选被另一连接改成恢复状态或刷新时间后，实际删除重新比较全部清理资格。
    """
    from sqlalchemy import event, update

    from app.db.maintenance import DatabaseCleanupRepository

    _, factory = history
    with factory.begin() as session:
        session.add(_terminal_invocation("changed-orphan"))
    engine = factory.kw["bind"]
    changed_before_delete = []

    def before_delete(_connection, _cursor, statement, _parameters, _context, _executemany):
        """
        在真实 DELETE 发送前，从独立连接提交候选的保留条件变化。
        """
        if statement.startswith("DELETE FROM agentinvocation") and not changed_before_delete:
            changed_before_delete.append(True)
            with factory.begin() as session:
                session.execute(update(AgentInvocation).values(**changed))

    event.listen(engine, "before_cursor_execute", before_delete)
    try:
        with factory.begin() as session:
            deleted = DatabaseCleanupRepository.delete_agent_invocations(session, "2020-01-01 00:00:00", 100)
    finally:
        event.remove(engine, "before_cursor_execute", before_delete)
    assert changed_before_delete == [True]
    assert deleted == 0
    with factory() as session:
        record = session.scalars(select(AgentInvocation)).one()
        assert all(getattr(record, key) == value for key, value in changed.items())


def _delete_history_chat(factory, chat_id, asynchronous):
    """
    用真实同步或异步事务删除一个会话行，异步入口遵循原有最新行选择语义。

    :param factory: 只连接当前测试临时数据库的同步会话工厂
    :param chat_id: 同步删除的精确行，异步删除从该行获取会话及主体
    :param asynchronous: 是否通过独立异步引擎执行暂存删除
    """
    if not asynchronous:
        with factory.begin() as session:
            AgentChatOper(session).delete_by_id(chat_id)
        return
    with factory() as session:
        row = session.get(AgentChat, chat_id)
        session_id, user_id = row.session_id, row.user_id

    async def delete():
        """
        异步会话和连接池只存活于当前事件循环，提交后释放全部连接。
        """
        engine = create_async_engine(factory.kw["bind"].url.set(drivername="sqlite+aiosqlite"))
        try:
            async with AsyncSession(engine) as session:
                assert await AgentChatOper(session).async_stage_delete(session_id, user_id)
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(delete())


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_explicit_duplicate_delete_preserves_surviving_canonical_receipts(history, asynchronous):
    """
    显式删除一条遗留重复行保留规范行及全部工具回执，删除最后一行才回收终态。
    """
    repository, factory = history
    identity = str(uuid4())
    admitted = _admit(repository, "explicit-duplicate", "alice", identity, _request())
    with factory.begin() as session:
        duplicate = AgentChat(session_id="explicit-duplicate", user_id="alice", display_messages=[],
            created_at="2000-01-01 00:00:00", updated_at="2000-01-01 00:00:00")
        session.add(duplicate)
        for status in ("succeeded", "failed", "pending", "running", "unknown"):
            receipt = _terminal_invocation("explicit-duplicate")
            receipt.invocation_id, receipt.status = status, status
            session.add(receipt)
        session.flush()
        duplicate_id = duplicate.id
    _delete_history_chat(factory, duplicate_id, asynchronous)
    assert repository.read(admitted.snapshot.version, (identity,)).receipts[0].state == "accepted"
    with factory() as session:
        assert session.scalars(select(AgentChat.id)).all() == [admitted.snapshot.version.chat_id]
        assert len(session.scalars(select(AgentInvocation)).all()) == 5, "存活规范行的工具回执必须完整保留"
    _delete_history_chat(factory, admitted.snapshot.version.chat_id, asynchronous)
    with factory() as session:
        assert session.scalars(select(AgentChat.id)).all() == []
        assert set(session.scalars(select(AgentInvocation.status))) == {"running", "unknown"}


def test_explicit_receipt_delete_rechecks_new_duplicate_at_delete(history):
    """
    显式删除选出单行后另一连接提交新重复行，回执实际 DELETE 仍重新检查剩余归属。
    """
    from sqlalchemy import event

    repository, factory = history
    prepared = repository.prepare("new-duplicate", "alice")
    with factory.begin() as session:
        session.add(_terminal_invocation("new-duplicate"))
    engine = factory.kw["bind"]
    raced = []

    def before_delete(_connection, _cursor, statement, _parameters, _context, _executemany):
        """
        在真实回执 DELETE 执行前由独立连接提交遗留重复行。
        """
        if statement.startswith("DELETE FROM agentinvocation") and not raced:
            raced.append(True)
            with factory.begin() as session:
                session.add(AgentChat(session_id="new-duplicate", user_id="alice", display_messages=[]))

    event.listen(engine, "before_cursor_execute", before_delete)
    try:
        _delete_history_chat(factory, prepared.version.chat_id, False)
    finally:
        event.remove(engine, "before_cursor_execute", before_delete)
    assert raced == [True]
    with factory() as session:
        assert session.get(AgentChat, prepared.version.chat_id) is None
        assert len(session.scalars(select(AgentChat)).all()) == 1
        assert len(session.scalars(select(AgentInvocation)).all()) == 1


@pytest.mark.parametrize("target_count", [1, 2])
def test_target_replacement_and_append_receipt_share_one_sql_cas(history, target_count):
    """
    多个传统目标完整清空并追加新消息，全部替换与回执只使用一次 SQL CAS。

    :param history: 当前用例独占的真实 SQLite 仓储和会话工厂
    :param target_count: 同一事务替换的既有目标数
    """
    from sqlalchemy import event

    repository, factory = history
    prepared = repository.prepare("atomic-target", "alice")
    old = [_message(f"target-{index}", "旧正文") for index in range(target_count)]
    seeded = repository.replace(prepared.version, old)
    identity = str(uuid4())
    admitted = repository.admit(seeded.version, identity, _request())
    replacement_messages = [{**message, "content": "", "choices": [], "attachments": [], "tools": []}
                            for message in old]
    appended = _message("new-input", "用户输入", role="user")
    messages = [*replacement_messages, appended]
    replacements = tuple(AgentHistoryMessageReplacement(message["id"], json.dumps(message), json.dumps(updated))
                         for message, updated in zip(old, replacement_messages))
    updates = []

    def record_sql(_connection, _cursor, statement, _parameters, _context, _many):
        """
        观察实际生产 SQL，不替换锁、数据库或提交行为。
        """
        if statement.startswith("UPDATE agentchat SET"):
            updates.append(statement)

    event.listen(factory.kw["bind"], "before_cursor_execute", record_sql)
    try:
        result = repository.commit_turns(admitted.snapshot.version,
            (AgentHistoryTurnCommit(identity, _request(), tuple(message["id"] for message in messages)),),
            messages, replacements=replacements)
    finally:
        event.remove(factory.kw["bind"], "before_cursor_execute", record_sql)
    assert len(updates) == 1
    assert json.loads(result.messages_json) == messages
    assert result.version.revision == admitted.snapshot.version.revision + 1
    assert result.receipts[0].state == "committed"
    assert result.receipts[0].message_ids == tuple(message["id"] for message in messages)
    assert result.receipts[0].commit_revision == result.version.revision


@pytest.mark.parametrize("change", ["revision", "target", "deleted", "duplicate", "result"])
def test_target_replacement_conflict_keeps_all_messages_and_receipt_unknown(history, change):
    """
    旧目标、旧版本或非法替换描述冲突时整批回滚，不能提交部分消息或展示回执。

    :param history: 当前用例独占的真实 SQLite 仓储和会话工厂
    :param change: 本次在实际提交前改变的目标前置条件
    """
    repository, _ = history
    prepared = repository.prepare("target-conflict", "alice")
    old = _message("target", "旧正文")
    seeded = repository.replace(prepared.version, [old])
    identity = str(uuid4())
    admitted = repository.admit(seeded.version, identity, _request())
    updated = {**old, "content": ""}
    replacement = AgentHistoryMessageReplacement("target", json.dumps(old), json.dumps(updated))
    replacements = (replacement,)
    if change in {"revision", "deleted"}:
        repository.replace(admitted.snapshot.version, [] if change == "deleted" else [old])
    elif change == "target":
        replacements = (replace(replacement, expected_message_json=json.dumps({**old, "content": "错误旧对象"})),)
    elif change == "duplicate":
        replacements = (replacement, replacement)
    else:
        replacements = (replace(replacement, replacement_message_json=json.dumps({**old, "content": "另一对象"})),)
    before = repository.read(admitted.snapshot.version, (identity,))
    with pytest.raises(AgentHistoryConflictError):
        repository.commit_turns(admitted.snapshot.version,
            (AgentHistoryTurnCommit(identity, _request(), ("target", "new-input")),),
            [updated, _message("new-input", "不得落库", role="user")], replacements=replacements)
    after = repository.read(admitted.snapshot.version, (identity,))
    assert after == before
    assert after.receipts[0].state == "accepted"


def test_committed_target_replacement_retry_never_resurrects_removed_messages(history):
    """
    重复提交只核对原输入输出，用户后续清空目标及新增行也不会被重入复活。

    :param history: 当前用例独占的真实 SQLite 仓储和会话工厂
    """
    repository, _ = history
    prepared = repository.prepare("target-replay", "alice")
    old = _message("target", "旧正文")
    seeded = repository.replace(prepared.version, [old])
    identity = str(uuid4())
    admitted = repository.admit(seeded.version, identity, _request())
    updated = {**old, "content": ""}
    replacements = (AgentHistoryMessageReplacement("target", json.dumps(old), json.dumps(updated)),)
    commits = (AgentHistoryTurnCommit(identity, _request(), ("target", "new-input")),)
    messages = [updated, _message("new-input", role="user")]
    committed = repository.commit_turns(admitted.snapshot.version, commits, messages, replacements=replacements)
    cleared = repository.replace(committed.version, [])
    retried = repository.commit_turns(admitted.snapshot.version, commits, messages, replacements=replacements)
    assert retried.version == cleared.version
    assert retried.messages_json == "[]"
    assert retried.receipts[0].state == "committed"
    assert retried.receipts[0].commit_revision == committed.version.revision
    with pytest.raises(AgentHistoryConflictError, match="不同展示结果"):
        repository.commit_turns(admitted.snapshot.version, commits, messages,
            replacements=(replace(replacements[0], expected_message_json=json.dumps({**old, "content": "改写证据"})),))
    assert repository.read(cleared.version, ()).messages_json == "[]"


def test_target_replacement_commit_failure_rolls_back_all_operations(history, monkeypatch):
    """
    生产提交失败时多目标修改、新增行及 committed 回执全部回滚。

    :param history: 当前用例独占的真实 SQLite 仓储和会话工厂
    :param monkeypatch: 自动恢复生产提交边界
    """
    repository, _ = history
    prepared = repository.prepare("target-rollback", "alice")
    old = _message("target", "旧正文")
    seeded = repository.replace(prepared.version, [old])
    identity = str(uuid4())
    admitted = repository.admit(seeded.version, identity, _request())
    updated = {**old, "content": ""}
    replacements = (AgentHistoryMessageReplacement("target", json.dumps(old), json.dumps(updated)),)

    def fail_commit(_unit_of_work):
        """
        在真实 CAS 已执行但尚未提交的边界抛错。
        """
        raise RuntimeError("拒绝最后提交")

    with monkeypatch.context() as patcher:
        patcher.setattr("app.db.adapters.chat.SqlAlchemyUnitOfWork.commit", fail_commit)
        with pytest.raises(RuntimeError, match="拒绝最后提交"):
            repository.commit_turns(admitted.snapshot.version,
                (AgentHistoryTurnCommit(identity, _request(), ("target", "new-input")),),
                [updated, _message("new-input", role="user")], replacements=replacements)
    assert repository.read(admitted.snapshot.version, (identity,)) == admitted.snapshot



def test_main_commit_keeps_concurrent_first_choice_and_retry_digest(history):
    """
    反馈先提交后主流追加 pending 卡片时，同一事务保留首次选择；旧提交重入不改摘要。

    :param history: 当前用例独占的真实 SQLite 仓储和会话工厂
    """
    repository, _ = history
    prepared = repository.prepare("choice-race", "alice")
    main_id = str(uuid4())
    main = repository.admit(prepared.version, main_id, _request("main"))
    feedback_id = str(uuid4())
    feedback = repository.admit(prepared.version, feedback_id, _request("feedback"))
    selection = {**_message("choice-selection-choice", role="user"), "choice_selection": {
        "choice_id": "choice", "selected_label": "首次", "selected_value": "first",
        "selected_description": "首次选项", "buttons": [], "button_rows": [],
    }}
    feedback_committed = repository.commit_turn(feedback.snapshot.version, feedback_id, _request("feedback"), [selection])
    assistant = {**_message("assistant"), "choices": [{"id": "choice", "status": "pending"}]}
    committed = repository.commit_turn(main.snapshot.version, main_id, _request("main"), [assistant])
    messages = json.loads(committed.messages_json)
    assert len(messages) == 2
    assert messages[0] == selection
    assert messages[1]["choices"][0]["status"] == "selected"
    assert messages[1]["choices"][0]["selected_value"] == "first"
    assert committed.version.revision == feedback_committed.version.revision + 1
    repeated = repository.commit_turn(main.snapshot.version, main_id, _request("main"), [assistant])
    assert repeated == committed



@pytest.mark.parametrize("include_committed_input", [False, True])
def test_new_input_cannot_append_retired_committed_wire_id(history, include_committed_input):
    """
    新输入不能借纯追加复活已提交但被显式删除的消息，旧轮次是否同批均不影响。

    :param history: 当前用例独占的真实 SQLite 仓库和短会话工厂
    :param include_committed_input: 是否在本批中同时重入已提交输入
    """
    repository, _ = history
    prepared = repository.prepare("retired-message", "alice")
    old_id, new_id = str(uuid4()), str(uuid4())
    old = repository.admit(prepared.version, old_id, _request("old"))
    retired = _message("retired", "已删除内容")
    old_commit = AgentHistoryTurnCommit(old_id, _request("old"), ("retired",))
    committed = repository.commit_turns(old.snapshot.version, (old_commit,), [retired])
    cleared = repository.replace(committed.version, [])
    fresh = repository.admit(cleared.version, new_id, _request("new"))
    new_commit = AgentHistoryTurnCommit(new_id, _request("new"), ("retired", "fresh"))
    commits = (old_commit, new_commit) if include_committed_input else (new_commit,)
    before = repository.read(fresh.snapshot.version, (old_id, new_id))
    with pytest.raises(AgentHistoryConflictError, match="已删除"):
        repository.commit_turns(fresh.snapshot.version, commits, [retired, _message("fresh")])
    after = repository.read(fresh.snapshot.version, (old_id, new_id))
    assert after == before
    assert json.loads(after.messages_json) == []
    assert [receipt.state for receipt in after.receipts] == ["committed", "accepted"]


def test_existing_first_choice_reference_can_belong_to_distinct_feedback_and_execution(history):
    """
    两个独立输入可引用仍存在的首次选择回显，不能以全局禁止复用消息身份误拒续流。

    :param history: 当前用例独占的真实 SQLite 仓库和短会话工厂
    """
    repository, _ = history
    prepared = repository.prepare("existing-choice", "alice")
    feedback_id, execution_id = str(uuid4()), str(uuid4())
    feedback = repository.admit(prepared.version, feedback_id, _request("feedback"))
    selected = {**_message("choice-selection-q", role="user"), "choice_selection": {
        "choice_id": "q", "selected_value": "first", "selected_label": "第一次",
    }}
    feedback_saved = repository.commit_turn(feedback.snapshot.version, feedback_id, _request("feedback"), [selected])
    execution = repository.admit(feedback_saved.version, execution_id, _request("execution"))
    commits = (AgentHistoryTurnCommit(execution_id, _request("execution"), (selected["id"], "answer")),)
    messages = [selected, _message("answer")]
    completed = repository.commit_turns(execution.snapshot.version, commits, messages)
    assert json.loads(completed.messages_json) == messages
    assert json.loads(completed.messages_json)[0]["createdAt"] == selected["createdAt"]
    receipts = repository.read(completed.version, (feedback_id, execution_id)).receipts
    assert [receipt.message_ids for receipt in receipts] == [(selected["id"],), (selected["id"], "answer")]
    assert receipts[0].commit_revision < receipts[1].commit_revision
    cleared = repository.replace(completed.version, [])
    replay = repository.commit_turns(execution.snapshot.version, commits, messages)
    assert replay.version == cleared.version
    assert replay.messages_json == "[]"
    assert replay.receipts[0] == receipts[1]


def test_new_input_can_replace_existing_committed_target_with_precise_preconditions(history):
    """
    新输入可按原版本完整替换先前轮次仍存在的目标，后续删除不能通过旧替换重入复活。

    :param history: 当前用例独占的真实 SQLite 仓库和短会话工厂
    """
    repository, _ = history
    prepared = repository.prepare("existing-target", "alice")
    first_id, replacing_id = str(uuid4()), str(uuid4())
    first = repository.admit(prepared.version, first_id, _request("first"))
    old = _message("target", "原正文")
    saved = repository.commit_turn(first.snapshot.version, first_id, _request("first"), [old])
    replacing = repository.admit(saved.version, replacing_id, _request("replace"))
    updated = {**old, "content": "", "attachments": [], "choices": [], "tools": [], "segments": []}
    replacement = AgentHistoryMessageReplacement(old["id"], json.dumps(old), json.dumps(updated))
    commits = (AgentHistoryTurnCommit(replacing_id, _request("replace"), (old["id"], "fresh")),)
    messages = [updated, _message("fresh")]
    completed = repository.commit_turns(replacing.snapshot.version, commits, messages, replacements=(replacement,))
    assert json.loads(completed.messages_json) == messages
    assert completed.receipts[0].state == "committed"
    cleared = repository.replace(completed.version, [])
    replay = repository.commit_turns(replacing.snapshot.version, commits, messages, replacements=(replacement,))
    assert replay.version == cleared.version
    assert replay.messages_json == "[]"


def test_absent_committed_target_cannot_be_resurrected_by_declared_replacement(history):
    """
    明确声明替换仍要求目标存在，不能把已删除旧目标包装成替换绕过防复活检查。

    :param history: 当前用例独占的真实 SQLite 仓库和短会话工厂
    """
    repository, _ = history
    prepared = repository.prepare("missing-target", "alice")
    first_id, replacing_id = str(uuid4()), str(uuid4())
    first = repository.admit(prepared.version, first_id, _request("first"))
    old = _message("target", "已删除")
    saved = repository.commit_turn(first.snapshot.version, first_id, _request("first"), [old])
    cleared = repository.replace(saved.version, [])
    replacing = repository.admit(cleared.version, replacing_id, _request("replace"))
    updated = {**old, "content": "不得复活"}
    replacement = AgentHistoryMessageReplacement(old["id"], json.dumps(old), json.dumps(updated))
    before = repository.read(replacing.snapshot.version, (first_id, replacing_id))
    with pytest.raises(AgentHistoryConflictError, match="删除"):
        repository.commit_turns(replacing.snapshot.version,
            (AgentHistoryTurnCommit(replacing_id, _request("replace"), (old["id"],)),),
            [updated], replacements=(replacement,))
    assert repository.read(replacing.snapshot.version, (first_id, replacing_id)) == before


def test_distinct_inputs_may_share_one_existing_target_replacement_in_same_commit(history):
    """
    同批独立回执可以共同引用一个真实替换目标，仍只产生一条目标展示和一个提交版本。

    :param history: 当前用例独占的真实 SQLite 仓库和短会话工厂
    """
    repository, _ = history
    prepared = repository.prepare("shared-existing-target", "alice")
    old = _message("target", "旧正文")
    saved = repository.replace(prepared.version, [old])
    first_id, second_id = str(uuid4()), str(uuid4())
    repository.admit(saved.version, first_id, _request("one"))
    admitted = repository.admit(saved.version, second_id, _request("two"))
    updated = {**old, "content": "新正文"}
    replacement = AgentHistoryMessageReplacement(old["id"], json.dumps(old), json.dumps(updated))
    completed = repository.commit_turns(admitted.snapshot.version,
        (AgentHistoryTurnCommit(first_id, _request("one"), (old["id"], "one")),
         AgentHistoryTurnCommit(second_id, _request("two"), (old["id"], "two"))),
        [updated, _message("one"), _message("two")], replacements=(replacement,))
    assert [message["id"] for message in json.loads(completed.messages_json)] == ["target", "one", "two"]
    assert {receipt.commit_revision for receipt in completed.receipts} == {completed.version.revision}



def test_identical_body_after_clear_uses_fresh_wire_id_and_real_commit_rollback(history, monkeypatch):
    """
    删除后同文新输入使用新身份可以提交，真实提交失败则新消息和回执全部回滚。

    :param history: 当前用例独占的真实 SQLite 仓库和短会话工厂
    :param monkeypatch: 用例结束后自动恢复真实提交方法
    """
    repository, _ = history
    prepared = repository.prepare("new-identity", "alice")
    first_id, new_id = str(uuid4()), str(uuid4())
    first = repository.admit(prepared.version, first_id, _request("same-text"))
    saved = repository.commit_turn(first.snapshot.version, first_id, _request("same-text"), [_message("retired", "同文")])
    cleared = repository.replace(saved.version, [])
    new = repository.admit(cleared.version, new_id, _request("same-text"))
    commits = (AgentHistoryTurnCommit(new_id, _request("same-text"), ("fresh",)),)
    messages = [_message("fresh", "同文")]
    before = repository.read(new.snapshot.version, (first_id, new_id))

    def fail_commit(_unit_of_work):
        """
        在真实 SQL 条件更新之后拒绝事务最终提交。
        """
        raise RuntimeError("最终提交失败")

    with monkeypatch.context() as patcher:
        patcher.setattr("app.db.adapters.chat.SqlAlchemyUnitOfWork.commit", fail_commit)
        with pytest.raises(RuntimeError, match="最终提交失败"):
            repository.commit_turns(new.snapshot.version, commits, messages)
    assert repository.read(new.snapshot.version, (first_id, new_id)) == before
    completed = repository.commit_turns(new.snapshot.version, commits, messages)
    assert json.loads(completed.messages_json) == messages
    assert completed.receipts[0].state == "committed"
    assert "retired" not in completed.messages_json
