"""
AgentChat 同步短事务经有界 worker 委托的应用端口测试。
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import FrozenInstanceError, fields, is_dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.endpoints.agent import save_agent_chat_display
from app.application.messaging.chat import (
    AgentChatPersistenceService,
    AgentChatService,
    AgentHistoryAdmission,
    AgentHistorySnapshot,
    AgentHistoryTurnCommit,
    agent_history_request_digest,
)
from app.db.adapters.chat import TransactionalAgentHistoryRepository
from app.db.models.agentchat import AgentChat
from app.db.models.agentinvocation import AgentInvocation
from app.db.oper.agentchat import AgentChatOper
from app.db.session import SessionFactory, async_session_scope
from app.db.uow import run_sync_transaction
from app.db.worker import DatabaseWorker
from app.schemas.agent import AgentChatDisplaySaveRequest
from app.schemas.exception import (
    AgentChatPersistenceUnavailableError,
    DatabaseWorkerOverloadedError,
)


class _Executor:
    """
    用独立线程模拟 G2B worker，验证调用方不会直接执行同步仓储。
    """

    def __init__(self) -> None:
        """
        初始化线程调用计数和返回值记录。
        """
        self.calls = 0
        self.worker_thread_id: int | None = None
        self.results: list[object] = []

    async def run(self, operation):
        """
        在线程中执行一个完整的同步操作。
        """
        self.calls += 1

        def invoke():
            """
            在独立线程记录操作的执行位置和原始返回值。
            """
            self.worker_thread_id = threading.get_ident()
            result = operation()
            self.results.append(result)
            return result

        return await asyncio.to_thread(invoke)


class _Repository:
    """
    记录 AgentChat 端口调用的同步仓储替身。
    """

    def __init__(self) -> None:
        """
        初始化遗留仓储的调用记录。
        """
        self.calls: list[tuple[str, dict]] = []

    def append_display_messages(self, **kwargs):
        """
        记录展示消息的追加参数，不执行真实写入。
        """
        self.calls.append(("append_display_messages", kwargs))
        return None

    def save_display_messages(self, **kwargs):
        """
        记录展示消息快照的保存参数，不执行真实写入。
        """
        self.calls.append(("save_display_messages", kwargs))
        return None

    def save_agent_messages(self, **kwargs):
        """
        记录 Agent 历史消息的保存参数，不执行真实写入。
        """
        self.calls.append(("save_agent_messages", kwargs))

    def update_title_if_empty(self, **kwargs):
        """
        记录空标题更新参数，供调用顺序断言使用。
        """
        self.calls.append(("update_title_if_empty", kwargs))


@pytest.mark.asyncio
async def test_agent_chat_persistence_runs_sync_repository_inside_worker() -> None:
    """
    同步 AgentChat 写入必须经过一次 worker admission。
    """
    executor = _Executor()
    repository = _Repository()
    service = AgentChatPersistenceService(
        repository=lambda _session: repository,
        async_executor=executor,
        sync_transaction=lambda operation: operation(object()),
    )
    caller_thread_id = threading.get_ident()

    await service.async_append_display_messages(
        session_id="session-1",
        user_id="1",
        messages=[{"role": "user", "content": "hello"}],
    )
    await service.async_save_display_messages(
        session_id="session-1",
        user_id="1",
        messages=[],
    )
    await service.async_save_agent_messages(
        session_id="session-1",
        user_id="1",
        messages=[],
    )
    await service.async_update_title_if_empty(
        session_id="session-1",
        user_id="1",
        title="标题",
    )

    assert executor.calls == 4
    assert executor.results == [None, None, None, None]
    assert executor.worker_thread_id != caller_thread_id
    assert [name for name, _kwargs in repository.calls] == [
        "append_display_messages",
        "save_display_messages",
        "save_agent_messages",
        "update_title_if_empty",
    ]


@pytest.mark.asyncio
async def test_agent_chat_persistence_propagates_worker_failure() -> None:
    """
    worker admission 或事务异常必须原样返回给 async 应用调用方。
    """

    class FailingExecutor:
        """
        模拟无法接收同步操作的后台执行器。
        """
        async def run(self, _operation):
            """
            模拟后台执行器失败，原样抛出错误。
            """
            raise RuntimeError("worker failed")

    service = AgentChatPersistenceService(
        repository=lambda _session: _Repository(),
        async_executor=FailingExecutor(),
        sync_transaction=lambda operation: operation(object()),
    )

    with pytest.raises(RuntimeError, match="worker failed"):
        await service.async_save_agent_messages(
            session_id="session-1",
            user_id="1",
            messages=[],
        )


@pytest.mark.asyncio
async def test_agent_chat_persistence_pending_metric_uses_deltas() -> None:
    """
    pending 是 UpDownCounter，准入和释放必须分别记录增减量。
    """
    service = AgentChatPersistenceService(
        repository=lambda _session: _Repository(),
        async_executor=_Executor(),
        sync_transaction=lambda operation: operation(object()),
    )
    with patch("app.application.messaging.chat.record_metric") as record_metric:
        await service.async_save_agent_messages(
            session_id="metric-session",
            user_id="1",
            messages=[],
        )
    record_metric.assert_has_calls(
        [
            call("agent.chat.persistence.pending", 1),
            call("agent.chat.persistence.pending", -1),
        ]
    )


@pytest.mark.asyncio
async def test_authoritative_display_save_propagates_worker_overload() -> None:
    """
    权威 PUT 保存不能把 worker 背压吞成成功或普通业务失败。
    """
    repository = AsyncMock()
    repository.async_get.return_value = None
    service = AgentChatService(repository=repository)

    class OverloadedPersistence:
        """
        模拟写入容量耗尽的聊天持久化端口。
        """
        async def async_save_display_messages(self, **_kwargs):
            """
            模拟展示消息写入过载，向调用方传播数据库背压错误。
            """
            raise DatabaseWorkerOverloadedError("busy")

    with pytest.raises(DatabaseWorkerOverloadedError, match="busy"):
        await save_agent_chat_display(
            session_id="overloaded-session",
            payload=AgentChatDisplaySaveRequest(messages=[]),
            current_user=SimpleNamespace(id=1, name="admin", is_superuser=True),
            service=service,
            persistence=OverloadedPersistence(),
        )


@pytest.mark.asyncio
async def test_authoritative_display_save_reads_fresh_projection_after_worker_write(
    monkeypatch,
) -> None:
    """
    权威展示保存的响应必须读取 worker 提交后的最新投影。
    """
    existing_chat = SimpleNamespace(
        user_id="1",
        username="admin",
        channel="WebAgent",
        source="web-agent",
        original_chat_id=None,
        client_session_id="client-1",
    )
    updated_chat = SimpleNamespace(
        session_id="fresh-session",
        message_count=2,
    )
    request_service = SimpleNamespace(
        get_accessible=AsyncMock(return_value=existing_chat),
        get=AsyncMock(return_value=existing_chat),
    )
    canonical_service = SimpleNamespace(
        get_accessible=AsyncMock(return_value=updated_chat),
        to_summary=MagicMock(return_value="fresh-summary"),
    )
    persistence = SimpleNamespace(async_save_display_messages=AsyncMock())
    current_user = SimpleNamespace(id=1, name="admin", is_superuser=True)
    monkeypatch.setattr(
        "app.api.endpoints.agent.get_configured_agent_chat_service",
        MagicMock(return_value=canonical_service),
    )

    response = await save_agent_chat_display(
        session_id="fresh-session",
        payload=AgentChatDisplaySaveRequest(messages=[]),
        current_user=current_user,
        service=request_service,
        persistence=persistence,
    )

    assert response.success is True
    assert response.data == "fresh-summary"
    canonical_service.get_accessible.assert_awaited_once_with("fresh-session", current_user)


@pytest.mark.asyncio
async def test_agent_chat_persistence_rolls_back_compound_write(monkeypatch) -> None:
    """
    复合写入中途失败时，创建或更新不能留下半成品。
    """
    worker = DatabaseWorker(max_workers=1, capacity=4)
    await worker.start()
    session_id = f"worker-rollback-{uuid4().hex}"
    persistence = AgentChatPersistenceService(
        repository=lambda session: AgentChatOper(session),
        async_executor=worker,
        sync_transaction=run_sync_transaction,
    )
    original = AgentChatOper._stage_display

    def fail_after_stage(self, *args, **kwargs):
        """
        在共同 CAS 暂存后注入失败，继续验证整个真实事务回滚。
        """
        original(self, *args, **kwargs)
        raise RuntimeError("display snapshot failed")

    monkeypatch.setattr(AgentChatOper, "_stage_display", fail_after_stage)
    try:
        with pytest.raises(RuntimeError, match="display snapshot failed"):
            await persistence.async_append_display_messages(
                session_id=session_id,
                user_id="rollback-user",
                messages=[{"role": "user", "content": "not committed"}],
            )
        async with async_session_scope() as session:
            result = await session.execute(select(AgentChat).where(AgentChat.session_id == session_id))
            assert result.scalars().first() is None
    finally:
        await worker.shutdown()


@pytest.mark.asyncio
async def test_agent_chat_persistence_bounds_session_waiters_and_releases_cancelled() -> None:
    """
    同会话锁等待受总量限制，取消等待不会遗留 admission。
    """

    class BlockingExecutor:
        """
        通过事件控制执行时机，放大会话准入和关闭竞态。
        """
        def __init__(self) -> None:
            """
            创建控制后台操作开始与释放的事件。
            """
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def run(self, operation):
            """
            通知测试任务已开始，等待释放事件后执行同步操作。
            """
            self.started.set()
            await self.release.wait()
            return operation()

    executor = BlockingExecutor()
    service = AgentChatPersistenceService(
        repository=lambda _session: _Repository(),
        async_executor=executor,
        sync_transaction=lambda operation: operation(object()),
        capacity=2,
        session_capacity=2,
    )
    first = asyncio.create_task(
        service.async_save_agent_messages(
            session_id="session-admission",
            user_id="1",
            messages=[],
        )
    )
    await executor.started.wait()
    second = asyncio.create_task(
        service.async_save_agent_messages(
            session_id="session-admission",
            user_id="1",
            messages=[],
        )
    )
    await asyncio.sleep(0)
    third = asyncio.create_task(
        service.async_save_agent_messages(
            session_id="session-admission",
            user_id="1",
            messages=[],
        )
    )
    with pytest.raises(AgentChatPersistenceUnavailableError):
        await third
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert service._pending_writes == 1
    executor.release.set()
    await first
    assert service._pending_writes == 0


@pytest.mark.asyncio
async def test_agent_chat_persistence_session_admission_is_fair() -> None:
    """
    热点会话的锁等待不能占满全局容量并拒绝其他会话。
    """

    class BlockingExecutor:
        """
        通过事件控制执行时机，放大会话准入和关闭竞态。
        """
        def __init__(self) -> None:
            """
            创建控制热点会话与其他会话共享执行器的事件。
            """
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def run(self, operation):
            """
            通知测试任务已开始，等待释放事件后执行同步操作。
            """
            self.started.set()
            await self.release.wait()
            return operation()

    executor = BlockingExecutor()
    service = AgentChatPersistenceService(
        repository=lambda _session: _Repository(),
        async_executor=executor,
        sync_transaction=lambda operation: operation(object()),
        capacity=4,
        session_capacity=2,
    )
    first = asyncio.create_task(service.async_save_agent_messages(session_id="hot-session", user_id="1", messages=[]))
    await executor.started.wait()
    second = asyncio.create_task(service.async_save_agent_messages(session_id="hot-session", user_id="1", messages=[]))
    await asyncio.sleep(0)
    with pytest.raises(AgentChatPersistenceUnavailableError):
        await service.async_save_agent_messages(session_id="hot-session", user_id="1", messages=[])
    other = asyncio.create_task(service.async_save_agent_messages(session_id="other-session", user_id="1", messages=[]))
    await asyncio.sleep(0)
    assert not other.done()
    executor.release.set()
    await first
    await second
    await other


@pytest.mark.asyncio
async def test_agent_chat_persistence_shutdown_drains_active_writes() -> None:
    """
    关闭持久化端口时拒绝新写入并等待现有会话写入收口。
    """

    class BlockingExecutor:
        """
        通过事件控制执行时机，放大会话准入和关闭竞态。
        """
        def __init__(self) -> None:
            """
            创建停机等待验证所需的开始与释放事件。
            """
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def run(self, operation):
            """
            通知测试任务已开始，等待释放事件后执行同步操作。
            """
            self.started.set()
            await self.release.wait()
            return operation()

    executor = BlockingExecutor()
    service = AgentChatPersistenceService(
        repository=lambda _session: _Repository(),
        async_executor=executor,
        sync_transaction=lambda operation: operation(object()),
    )
    write = asyncio.create_task(
        service.async_save_agent_messages(session_id="shutdown-session", user_id="1", messages=[])
    )
    await executor.started.wait()
    shutdown = asyncio.create_task(service.shutdown())
    await asyncio.sleep(0)
    assert not shutdown.done()
    with pytest.raises(AgentChatPersistenceUnavailableError):
        await service.async_save_agent_messages(session_id="new-session", user_id="1", messages=[])
    executor.release.set()
    await write
    await shutdown


@pytest.mark.asyncio
async def test_agent_chat_shutdown_timeout_keeps_worker_owner_until_write_finishes() -> None:
    """
    持久化关闭超时时保留运行中的写入和数据库 worker owner。
    """
    started = threading.Event()
    release = threading.Event()

    class BlockingRepository(_Repository):
        """
        通过线程事件延迟写入，验证关闭超时后的资源所有权。
        """
        def save_agent_messages(self, **kwargs):
            """
            通知写入已开始，等待释放事件或一秒超时后记录保存参数。
            """
            started.set()
            release.wait(1)
            super().save_agent_messages(**kwargs)

    worker = DatabaseWorker(max_workers=1, capacity=1)
    await worker.start()
    service = AgentChatPersistenceService(
        repository=lambda _session: BlockingRepository(),
        async_executor=worker,
        sync_transaction=lambda operation: operation(object()),
    )
    write = asyncio.create_task(
        service.async_save_agent_messages(
            session_id="shutdown-timeout-session",
            user_id="1",
            messages=[],
        )
    )
    assert await asyncio.to_thread(started.wait, 1)
    shutdown = asyncio.create_task(service.shutdown())
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(shutdown, timeout=0.01)
        assert service._closing is True
        assert write.done() is False
        assert worker._executor is not None
    finally:
        release.set()
        await write
        await worker.shutdown()

    assert worker._executor is None


@pytest.mark.asyncio
async def test_agent_chat_persistence_uses_real_worker_and_sqlite_transaction() -> None:
    """
    真实 AgentChat Oper 经 worker 写入后可被 native async 查询恢复。
    """
    worker = DatabaseWorker(max_workers=1, capacity=4)
    await worker.start()
    session_id = f"worker-{uuid4().hex}"
    persistence = AgentChatPersistenceService(
        repository=lambda session: AgentChatOper(session),
        async_executor=worker,
        sync_transaction=run_sync_transaction,
    )
    query = AgentChatService(repository=AgentChatOper())

    try:
        await persistence.async_save_display_messages(
            session_id=session_id,
            user_id="worker-user",
            username="worker-user",
            channel="WebAgent",
            source="worker-test",
            messages=[{"role": "user", "content": "worker"}],
        )
        chat = await query.get(
            session_id,
            user_id="worker-user",
        )
        assert chat is not None
        assert chat.message_count == 1
        assert chat.messages[0]["content"] == "worker"
    finally:
        await AgentChatOper().async_delete(
            session_id=session_id,
            user_id="worker-user",
        )
        await worker.shutdown()


@pytest.mark.asyncio
async def test_agent_chat_persistence_serializes_same_session_writes() -> None:
    """
    同一会话的首次创建和既有快照追加都必须串行。
    """
    worker = DatabaseWorker(max_workers=4, capacity=16)
    await worker.start()
    session_id = f"worker-race-{uuid4().hex}"
    existing_session_id = f"worker-race-existing-{uuid4().hex}"
    persistence = AgentChatPersistenceService(
        repository=lambda session: AgentChatOper(session),
        async_executor=worker,
        sync_transaction=run_sync_transaction,
    )

    async def append(content: str) -> None:
        """
        经真实 worker 向首次创建的同一会话追加一行展示。
        """
        await persistence.async_append_display_messages(
            session_id=session_id,
            user_id="worker-race-user",
            messages=[{"role": "user", "content": content}],
        )

    async def append_existing(content: str) -> None:
        """
        经真实 worker 向已有会话追加一行展示。
        """
        await persistence.async_append_display_messages(
            session_id=existing_session_id,
            user_id="worker-race-user",
            messages=[{"role": "user", "content": content}],
        )

    try:
        await asyncio.gather(*(append(f"message-{index}") for index in range(4)))
        await persistence.async_save_display_messages(
            session_id=existing_session_id,
            user_id="worker-race-user",
            messages=[{"role": "user", "content": "seed"}],
        )
        await asyncio.gather(*(append_existing(f"existing-{index}") for index in range(4)))
        async with async_session_scope() as session:
            result = await session.execute(
                select(AgentChat).where(AgentChat.session_id.in_((session_id, existing_session_id)))
            )
            rows = list(result.scalars().all())
        assert len(rows) == 2
        row_by_session = {row.session_id: row for row in rows}
        assert {message["content"] for message in row_by_session[session_id].display_messages} == {
            f"message-{index}" for index in range(4)
        }
        assert {message["content"] for message in row_by_session[existing_session_id].display_messages} == {"seed"} | {
            f"existing-{index}" for index in range(4)
        }
    finally:
        with SessionFactory() as session:
            session.execute(delete(AgentChat).where(AgentChat.session_id.in_((session_id, existing_session_id))))
            session.commit()
        await worker.shutdown()


class _HistoryCommitBarrier:
    """
    在真实 Session 提交前阻塞一次事务，并观察提交与回滚终态。

    :ivar started: 已到达实际数据库提交前的线程事件
    :ivar release: 允许在途事务继续提交或抛错的线程事件
    :ivar armed: 下一个提交是否需要停在屏障
    :ivar fail: 屏障释放后是否注入提交失败
    :ivar committed: 成功提交的次数
    :ivar rolled_back: 回滚的次数
    :ivar thread_ids: 进入提交的线程身份，用于核对 worker 边界
    """

    def __init__(self) -> None:
        """
        初始化一次性事务屏障与数据库终态计数。
        """
        self.started = threading.Event()
        self.release = threading.Event()
        self.armed = False
        self.fail = False
        self.committed = 0
        self.rolled_back = 0
        self.thread_ids: list[int] = []

    def arm(self, *, fail: bool = False) -> None:
        """
        让下一次实际提交等待测试释放，并可选择提交前失败。

        :param fail: True 时在释放屏障后抛错，验证适配器回滚
        """
        self.started.clear()
        self.release.clear()
        self.armed = True
        self.fail = fail

    def before_commit(self, _session: Session) -> None:
        """
        记录真实提交线程，仅对已装配的下一次提交启用屏障。
        """
        self.thread_ids.append(threading.get_ident())
        if self.armed:
            self.armed = False
            self.started.set()
            if not self.release.wait(5):
                raise TimeoutError("历史提交屏障没有被释放")
            if self.fail:
                raise RuntimeError("history commit failed")

    def after_commit(self, _session: Session) -> None:
        """
        仅在数据库实际提交成功后增加成功计数。
        """
        self.committed += 1

    def after_rollback(self, _session: Session) -> None:
        """
        记录失败事务已经完成回滚。
        """
        self.rolled_back += 1


HistoryDatabase = tuple[sessionmaker[Session], _HistoryCommitBarrier]


@pytest.fixture
def history_database(tmp_path: Path) -> Iterator[HistoryDatabase]:
    """
    创建独占文件 SQLite，所有 worker 操作使用各自的短 Session。
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'facade-history.db'}", connect_args={"timeout": 5})
    AgentChat.__table__.create(engine)
    AgentInvocation.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    barrier = _HistoryCommitBarrier()
    event.listen(factory, "before_commit", barrier.before_commit)
    event.listen(factory, "after_commit", barrier.after_commit)
    event.listen(factory, "after_rollback", barrier.after_rollback)
    try:
        yield factory, barrier
    finally:
        barrier.release.set()
        engine.dispose()


@asynccontextmanager
async def _history_service(
    history_database: HistoryDatabase, *, capacity: int = 4, session_capacity: int = 4,
) -> AsyncIterator[tuple[AgentChatPersistenceService, DatabaseWorker, MagicMock]]:
    """
    用同一真实 worker 装配版本历史与遗留事务，退出前始终收口任务。

    :param history_database: 本用例的独占 SQLite Session 工厂与提交屏障
    :param capacity: 共享服务最多接收的非交互在途操作数
    :param session_capacity: 单会话最多接收的在途操作数
    :yields: 共享持久化服务、真实 worker 及可核对调用次数的遗留事务端口
    """
    factory, barrier = history_database

    def legacy_transaction(operation: Callable[[Session], object]) -> object:
        """
        在独占 Session 提交遗留操作，失败则回滚并关闭连接。
        """
        with factory() as session:
            try:
                result = operation(session)
                session.commit()
                return result
            except Exception:
                session.rollback()
                raise

    transaction = MagicMock(side_effect=legacy_transaction)
    worker = DatabaseWorker(max_workers=2, capacity=8)
    await worker.start()
    service = AgentChatPersistenceService(
        repository=AgentChatOper,
        async_executor=worker,
        sync_transaction=transaction,
        capacity=capacity,
        session_capacity=session_capacity,
        history_repository=TransactionalAgentHistoryRepository(factory),
    )
    try:
        yield service, worker, transaction
    finally:
        barrier.release.set()
        await service.shutdown()
        await worker.shutdown()


def _history_message(identity: str, content: str = "内容") -> dict[str, object]:
    """
    构造包含唯一 wire 身份的最终展示行。
    """
    return {"id": identity, "role": "assistant", "content": content, "createdAt": "2026-12-13T00:00:00Z"}


def _assert_frozen_history(value: object) -> None:
    """
    递归核对返回合同只有冻结 DTO、元组及标量，不夹带 ORM 或可变容器。
    """
    if is_dataclass(value):
        field_names = fields(value)
        with pytest.raises(FrozenInstanceError):
            setattr(value, field_names[0].name, None)
        for field in field_names:
            _assert_frozen_history(getattr(value, field.name))
    elif isinstance(value, tuple):
        for item in value:
            _assert_frozen_history(item)
    else:
        assert value is None or isinstance(value, (str, bool, int))


@pytest.mark.asyncio
async def test_history_facade_returns_complete_frozen_contract(history_database: HistoryDatabase) -> None:
    """
    全部版本 API 返回提交后的完整冻结合同，且不再包裹遗留事务。
    """
    _, barrier = history_database
    async with _history_service(history_database) as (service, _, transaction):
        assert await service.async_read_history_session(session_id="missing", user_id="alice") is None
        prepared = await service.async_prepare_history(session_id="facade", user_id="alice")
        assert isinstance(prepared, AgentHistorySnapshot)
        assert prepared.version.session_id == "facade"
        assert prepared.version.user_id == "alice"
        assert prepared.version.chat_id > 0
        assert prepared.version.epoch
        assert prepared.version.revision > 0
        assert prepared.messages_json == "[]"
        client_id = str(uuid4())
        digest = agent_history_request_digest({"session_id": "facade", "input": "first"})
        admission = await service.async_admit_history(
            version=prepared.version, client_turn_id=client_id, request_digest=digest,
        )
        assert isinstance(admission, AgentHistoryAdmission)
        assert admission.admitted is True
        assert admission.receipt.client_turn_id == client_id
        assert admission.receipt.request_digest == digest
        assert admission.receipt.turn_id
        assert admission.receipt.state == "accepted"
        assert admission.receipt.message_ids == ()
        assert admission.receipt.commit_revision is None
        assert admission.snapshot.version.revision == prepared.version.revision + 1
        repeated = await service.async_admit_history(
            version=prepared.version, client_turn_id=client_id, request_digest=digest,
        )
        assert repeated.admitted is False
        assert repeated.receipt == admission.receipt
        messages = [_history_message("first")]
        committed = await service.async_commit_history_turn(
            version=prepared.version, client_turn_id=client_id, request_digest=digest, messages=messages,
        )
        messages[0]["content"] = "调用方修改"
        assert json.loads(committed.messages_json) == [_history_message("first")]
        assert committed.receipts[0].message_ids == ("first",)
        assert committed.receipts[0].state == "committed"
        assert committed.receipts[0].commit_revision == committed.version.revision
        assert committed.version.revision == admission.snapshot.version.revision + 1
        assert await service.async_read_history(version=prepared.version, client_turn_ids=(client_id,)) == committed
        assert await service.async_read_history_session(
            session_id="facade", user_id="alice", client_turn_ids=(client_id,),
        ) == committed
        second_ids = (str(uuid4()), str(uuid4()))
        for identity in second_ids:
            await service.async_admit_history(version=prepared.version, client_turn_id=identity, request_digest=digest)
        batch = await service.async_commit_history_turns(
            version=prepared.version,
            commits=tuple(AgentHistoryTurnCommit(identity, digest, (identity,)) for identity in second_ids),
            messages=[_history_message(identity) for identity in second_ids],
        )
        assert batch.version.revision == committed.version.revision + 3
        assert {receipt.client_turn_id for receipt in batch.receipts} == set(second_ids)
        assert all(receipt.state == "committed" for receipt in batch.receipts)
        replaced = await service.async_replace_history(version=batch.version, messages=[])
        assert replaced.messages_json == "[]"
        assert replaced.version.revision == batch.version.revision + 1
        reread = await service.async_read_history(version=replaced.version, client_turn_ids=(client_id, *second_ids))
        assert len(reread.receipts) == 3
        for value in (prepared, admission, repeated, committed, batch, replaced, reread):
            _assert_frozen_history(value)
        assert transaction.call_count == 0
        assert barrier.committed == 10
        assert all(identity != threading.get_ident() for identity in barrier.thread_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ("admit", "commit"))
@pytest.mark.parametrize("fail", (False, True))
async def test_history_facade_waits_for_commit_and_rolls_back_failure(
    history_database: HistoryDatabase, phase: str, fail: bool,
) -> None:
    """
    准入及展示提交都不能提前返回，真实提交失败后必须回滚未发布的事实。
    """
    factory, barrier = history_database
    async with _history_service(history_database) as (service, _, transaction):
        prepared = await service.async_prepare_history(session_id="barrier", user_id="alice")
        client_id = str(uuid4())
        digest = agent_history_request_digest({"session_id": "barrier", "input": "request"})
        if phase == "commit":
            await service.async_admit_history(version=prepared.version, client_turn_id=client_id, request_digest=digest)
        previous = await service.async_read_history(version=prepared.version, client_turn_ids=(client_id,))
        committed_before = barrier.committed
        barrier.arm(fail=fail)
        if phase == "admit":
            operation = service.async_admit_history(
                version=prepared.version, client_turn_id=client_id, request_digest=digest,
            )
        else:
            operation = service.async_commit_history_turn(
                version=prepared.version, client_turn_id=client_id,
                request_digest=digest, messages=[_history_message("answer")],
            )
        task = asyncio.create_task(operation)
        try:
            assert await asyncio.to_thread(barrier.started.wait, 2)
            assert not task.done()
            assert barrier.committed == committed_before
            with factory() as session:
                row = session.get(AgentChat, prepared.version.chat_id)
                assert row.display_messages in (None, [])
                assert row.display_revision == previous.version.revision
                assert bool(row.history_turns) is (phase == "commit")
        finally:
            barrier.release.set()
        if fail:
            with pytest.raises(RuntimeError, match="history commit failed"):
                await task
            assert barrier.committed == committed_before
            assert barrier.rolled_back == 1
        else:
            result = await task
            _assert_frozen_history(result)
            assert barrier.committed == committed_before + 1
        current = await service.async_read_history(version=prepared.version, client_turn_ids=(client_id,))
        if phase == "admit":
            assert len(current.receipts) == (0 if fail else 1)
        else:
            assert current.receipts[0].state == ("accepted" if fail else "committed")
            assert json.loads(current.messages_json) == ([] if fail else [_history_message("answer")])
        assert transaction.call_count == 0


@pytest.mark.asyncio
async def test_history_cancellation_keeps_worker_and_drain_until_transaction_finishes(
    history_database: HistoryDatabase,
) -> None:
    """
    取消等待不会提前释放在途事务、共享容量或停机等待所有权。
    """
    _, barrier = history_database
    async with _history_service(history_database) as (service, worker, _):
        prepared = await service.async_prepare_history(session_id="cancel", user_id="alice")
        client_id = str(uuid4())
        digest = agent_history_request_digest({"session_id": "cancel", "input": "request"})
        barrier.arm()
        task = asyncio.create_task(service.async_admit_history(
            version=prepared.version, client_turn_id=client_id, request_digest=digest,
        ))
        try:
            assert await asyncio.to_thread(barrier.started.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            shutdown = asyncio.create_task(service.shutdown())
            await asyncio.sleep(0)
            assert not task.done()
            assert not shutdown.done()
            assert service._pending_writes == 1
            assert worker.snapshot().running == 1
            assert worker._executor is not None
        finally:
            barrier.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await shutdown
        assert service._pending_writes == 0
        repository = TransactionalAgentHistoryRepository(history_database[0])
        assert repository.read(prepared.version, (client_id,)).receipts[0].state == "accepted"


@pytest.mark.asyncio
async def test_history_and_legacy_share_capacity_session_lock_and_shutdown(history_database: HistoryDatabase) -> None:
    """
    历史与遗留写入共用总容量、会话锁和停机 drain，关闭后两者均拒绝。
    """
    factory, barrier = history_database
    async with _history_service(history_database, capacity=2) as (service, _, transaction):
        barrier.arm()
        history = asyncio.create_task(service.async_prepare_history(session_id="shared", user_id="alice"))
        try:
            assert await asyncio.to_thread(barrier.started.wait, 2)
            legacy = asyncio.create_task(service.async_save_agent_messages(
                session_id="shared", user_id="alice", messages=[{"type": "human", "content": "stored"}],
            ))
            await asyncio.sleep(0)
            assert service._pending_writes == 2
            assert transaction.call_count == 0
            with pytest.raises(AgentChatPersistenceUnavailableError, match="容量"):
                await service.async_read_history_session(session_id="other", user_id="alice")
            with pytest.raises(AgentChatPersistenceUnavailableError, match="容量"):
                await service.async_save_agent_messages(session_id="other", user_id="alice", messages=[])
            shutdown = asyncio.create_task(service.shutdown())
            await asyncio.sleep(0)
            assert not shutdown.done()
            with pytest.raises(AgentChatPersistenceUnavailableError, match="不可接收"):
                await service.async_prepare_history(session_id="closed", user_id="alice")
            with pytest.raises(AgentChatPersistenceUnavailableError, match="不可接收"):
                await service.async_save_agent_messages(session_id="closed", user_id="alice", messages=[])
        finally:
            barrier.release.set()
        prepared = await history
        assert await legacy is None
        await shutdown
        assert service._pending_writes == 0
        assert service._pending_by_session == {}
        assert transaction.call_count == 1
        with factory() as session:
            row = session.get(AgentChat, prepared.version.chat_id)
            assert row.agent_messages == [{"type": "human", "content": "stored"}]
        assert barrier.committed == 2


@pytest.mark.asyncio
async def test_history_and_legacy_share_session_limit_without_blocking_other_sessions(
    history_database: HistoryDatabase,
) -> None:
    """
    同会话历史与遗留操作共用会话容量，其他会话仍能通过同一 worker 读取。
    """
    _, barrier = history_database
    async with _history_service(history_database, session_capacity=1) as (service, _, transaction):
        barrier.arm()
        task = asyncio.create_task(service.async_prepare_history(session_id="hot", user_id="alice"))
        try:
            assert await asyncio.to_thread(barrier.started.wait, 2)
            with pytest.raises(AgentChatPersistenceUnavailableError, match="单会话"):
                await service.async_read_history_session(session_id="hot", user_id="alice")
            with pytest.raises(AgentChatPersistenceUnavailableError, match="单会话"):
                await service.async_save_agent_messages(session_id="hot", user_id="alice", messages=[])
            assert await service.async_read_history_session(session_id="other", user_id="alice") is None
            assert service._pending_writes == 1
            assert transaction.call_count == 0
        finally:
            barrier.release.set()
            await task


@pytest.mark.asyncio
async def test_history_facade_requires_explicit_repository_with_legacy_constructor() -> None:
    """
    旧构造继续可用，但未装配版本仓库时不得静默使用无版本写入。
    """
    executor = _Executor()
    service = AgentChatPersistenceService(
        repository=lambda _session: _Repository(), async_executor=executor,
        sync_transaction=lambda operation: operation(object()),
    )
    with pytest.raises(AgentChatPersistenceUnavailableError, match="版本仓库尚未配置"):
        await service.async_prepare_history(session_id="not-configured", user_id="alice")
    assert executor.calls == 0
    assert service._pending_writes == 0


@pytest.mark.asyncio
async def test_agent_composition_injects_history_into_shared_persistence_owner(
    history_database: HistoryDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    实际组合根把事务历史仓库注入同一持久化实例，继续共用宿主 worker 与停机入口。
    """
    from app.db.adapters.transaction import TransactionalWriteRunner
    from app.startup.composition import agent as agent_composition
    from app.startup.composition.database import DatabaseRuntime

    factory, barrier = history_database
    monkeypatch.setattr(agent_composition, "SessionFactory", factory)
    transaction = TransactionalWriteRunner(sync_session=factory, async_session=async_session_scope)
    legacy_sync = MagicMock(wraps=transaction.sync)
    monkeypatch.setattr(transaction, "sync", legacy_sync)
    worker = DatabaseWorker(max_workers=1, capacity=4)
    await worker.start()
    composition = agent_composition.compose_agent(
        runtime=DatabaseRuntime(worker=worker, transaction=transaction),
        system_config=MagicMock(), dependencies=MagicMock(), knowledge=MagicMock(),
    )
    persistence = composition.persistence
    try:
        assert composition.data.chat_persistence is persistence
        assert persistence._async_executor is worker
        prepared = await composition.data.chat_persistence.async_prepare_history(
            session_id="composed", user_id="alice",
        )
        _assert_frozen_history(prepared)
        assert barrier.committed == 1
        legacy_sync.assert_not_called()
        await persistence.async_save_agent_messages(
            session_id="composed", user_id="alice", messages=[{"type": "human", "content": "composed"}],
        )
        legacy_sync.assert_called_once()
        with factory() as session:
            row = session.get(AgentChat, prepared.version.chat_id)
            assert row.history_protected is True
            assert row.agent_messages == [{"type": "human", "content": "composed"}]
        await persistence.shutdown()
        with pytest.raises(AgentChatPersistenceUnavailableError, match="不可接收"):
            await composition.data.chat_persistence.async_prepare_history(session_id="closed", user_id="alice")
    finally:
        await persistence.shutdown()
        await worker.shutdown()
