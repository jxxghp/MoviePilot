"""
验证订阅及完成历史删除、活动归属检查和有界无归属活动回收的事务一致性。
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

import app.db.base as db_base
from app.application.maintenance import CleanupPolicy, DataCleanupService
from app.application.subscription.activity import SubscriptionActivity
from app.application.subscription.complete import CompleteSubscriptionCommand
from app.application.subscription.contract import (
    SubscriptionCompletionConflictError,
    SubscriptionIdentity,
    SubscriptionPatch,
    SubscriptionSnapshot,
)
from app.application.subscription.mutation import SubscriptionActor, SubscriptionMutationService
from app.chain.subscribe.refresh import SubscribeRefreshOwner
from app.db.adapters.outbox import SqlAlchemyOutboxStager
from app.db.adapters.subscription import (
    SessionSubscriptionHistoryRepository,
    SessionSubscriptionRepository,
    TransactionalSubscriptionRepository,
)
from app.db.adapters.subscriptionactivity import TransactionalSubscriptionActivityRepository
from app.db.base import Base
from app.db.maintenance import DatabaseCleanupRepository
from app.db.models.outbox import OutboxMessage
from app.db.models.subscribe import Subscribe
from app.db.models.subscribeactivity import SubscribeActivity as ActivityRow
from app.db.models.subscribehistory import SubscribeHistory
from app.db.models.subscriptionsearch import SubscriptionSearchTask
from app.db.oper.subscribe import SubscribeOper
from app.db.oper.subscribeactivity import SubscribeActivityOper
from app.db.oper.subscribehistory import SubscribeHistoryOper
from app.db.uow import SqlAlchemyAsyncUnitOfWork, SqlAlchemyUnitOfWork
from app.schemas.types import MediaSource


@pytest.fixture
def store(tmp_path):
    """
    为全表无归属活动扫描提供独立 SQLite，避免修改其他用例留下的活动。

    :param tmp_path: pytest 提供的临时目录
    :yields: 同步会话工厂和仅访问同一临时库的异步会话作用域
    """
    path = tmp_path / "activities.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)

    @asynccontextmanager
    async def async_scope():
        """
        使异步引擎与会话只存活于当前测试事件循环。

        :yields: 使用同一临时 SQLite 的 AsyncSession
        """
        async_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        try:
            async with AsyncSession(async_engine, autoflush=False, expire_on_commit=False) as session:
                yield session
        finally:
            await async_engine.dispose()

    try:
        yield factory, async_scope
    finally:
        engine.dispose()


def _subscription(key: str) -> Subscribe:
    """
    创建使用指定活动键的独立订阅记录。

    :param key: 要关联的订阅活动键
    :return: 尚未写入数据库的订阅行
    """
    return Subscribe(name="活动清理测试", type="电视剧", username="owner", activity_key=key)


def _activity(key: str, *, event_id: str = "") -> ActivityRow:
    """
    创建最小活动记录，包括用于独立维护测试的历史无归属活动。

    :param key: 活动所属订阅身份
    :param event_id: 唯一事件标识，空值时自动生成
    :return: 尚未写入数据库的活动行
    """
    return ActivityRow(activity_key=key, event_id=event_id or uuid4().hex, kind="search", source="manual",
                       status="waiting", started_at="2026-10-01T00:00:00+00:00", counts={}, details={}, tracking={})


def _snapshot(key: str, *, event_id: str = "") -> SubscriptionActivity:
    """
    构造经正式活动仓储保存的轮次快照。

    :param key: 活动所属订阅身份
    :param event_id: 唯一事件标识，空值时自动生成
    :return: 可脱离数据库会话的活动快照
    """
    return SubscriptionActivity(activity_key=key, event_id=event_id or uuid4().hex, kind="search", source="manual",
                                status="waiting", started_at="2026-10-01T00:00:00+00:00")


def _policy(*, enabled: bool = True, history_days: int = 0) -> CleanupPolicy:
    """
    仅按用例需要开启订阅历史保留期，其他表关闭时间清理。

    :param enabled: 数据清理总开关
    :param history_days: 订阅历史保留天数
    :return: 当前用例的维护策略快照
    """
    return CleanupPolicy(enabled, 0, 0, 0, 0, 0, history_days, 0, 0, 0, 0)


@pytest.mark.parametrize("method", ["stage_delete_sync", "delete"])
def test_sync_subscription_delete_and_compatibility_share_transaction(store, method) -> None:
    """
    同步暂存及兼容入口均共同回收订阅和活动，回滚时一起恢复。

    :param store: 用例独立的会话工厂
    :param method: 要验证的同步删除入口
    """
    factory, _ = store
    key = uuid4().hex
    with factory.begin() as session:
        subscribe = _subscription(key)
        session.add_all([subscribe, _activity(key)])
    subscribe_id = subscribe.id
    with factory() as session:
        getattr(SubscribeOper(session), method)(subscribe_id)
        assert session.scalar(select(Subscribe.id)) is None
        assert session.scalar(select(ActivityRow.id)) is None
        session.rollback()
        assert session.get(Subscribe, subscribe_id) is not None
        assert session.scalar(select(ActivityRow.id)) is not None
        getattr(SubscribeOper(session), method)(subscribe_id)
        session.commit()
    with factory() as session:
        assert session.scalar(select(Subscribe.id)) is None
        assert session.scalar(select(ActivityRow.id)) is None
        getattr(SubscribeOper(session), method)(subscribe_id)


@pytest.mark.parametrize("method", ["stage_delete", "async_delete"])
def test_async_subscription_delete_and_compatibility_share_transaction(store, method) -> None:
    """
    异步暂存及兼容入口均在同一 AsyncSession 中删除订阅和活动。

    :param store: 用例独立的同步工厂和异步作用域
    :param method: 要验证的异步删除入口
    """
    factory, async_scope = store
    with factory.begin() as session:
        subscribe = _subscription(uuid4().hex)
        session.add_all([subscribe, _activity(subscribe.activity_key)])
    subscribe_id = subscribe.id

    async def execute() -> None:
        """
        先回滚验证共同恢复，再提交相同删除并验证幂等。
        """
        async with async_scope() as session:
            await getattr(SubscribeOper(session), method)(subscribe_id)
            assert await session.scalar(select(ActivityRow.id)) is None
            await session.rollback()
            assert await session.scalar(select(ActivityRow.id)) is not None
            await getattr(SubscribeOper(session), method)(subscribe_id)
            await session.commit()
            assert await session.scalar(select(Subscribe.id)) is None
            await getattr(SubscribeOper(session), method)(subscribe_id)

    asyncio.run(execute())


@pytest.mark.parametrize("method", ["stage_delete_sync", "delete"])
def test_sync_history_delete_keeps_other_subscriptions_and_histories(store, method) -> None:
    """
    相同键仍有任一订阅或其他历史时保留活动，最后归属删除才回收。

    :param store: 用例独立的会话工厂
    :param method: 同步历史删除入口
    """
    factory, _ = store
    key = uuid4().hex
    with factory.begin() as session:
        first = SubscribeHistory(name="历史一", activity_key=key)
        second = SubscribeHistory(name="历史二", activity_key=key)
        subscribe = _subscription(key)
        session.add_all([subscribe, first, second, _activity(key), _activity("unrelated")])
    with factory() as session:
        getattr(SubscribeHistoryOper(session), method)(first.id)
        assert session.scalar(select(ActivityRow.id).where(ActivityRow.activity_key == key)) is not None
        SubscribeOper(session).delete(subscribe.id)
        assert session.scalar(select(ActivityRow.id).where(ActivityRow.activity_key == key)) is not None
        getattr(SubscribeHistoryOper(session), method)(second.id)
        assert session.scalar(select(ActivityRow.id).where(ActivityRow.activity_key == key)) is None
        assert session.scalar(select(ActivityRow.id).where(ActivityRow.activity_key == "unrelated")) is not None
        session.rollback()
        assert session.get(SubscribeHistory, second.id) is not None
        assert session.scalar(select(ActivityRow.id).where(ActivityRow.activity_key == key)) is not None


@pytest.mark.parametrize("method", ["stage_delete", "async_delete"])
def test_async_history_delete_reclaims_and_rolls_back_together(store, method) -> None:
    """
    异步历史删除的显式与兼容路径共享活动回收和回滚边界。

    :param store: 用例独立的同步工厂和异步作用域
    :param method: 要验证的异步历史删除入口
    """
    factory, async_scope = store
    key = uuid4().hex
    with factory.begin() as session:
        history = SubscribeHistory(name="待删历史", activity_key=key)
        session.add_all([history, _activity(key)])

    async def execute() -> None:
        """
        在当前异步事务中验证删除与回滚。
        """
        async with async_scope() as session:
            await getattr(SubscribeHistoryOper(session), method)(history.id)
            assert await session.scalar(select(ActivityRow.id)) is None
            await session.rollback()
            assert await session.scalar(select(ActivityRow.id)) is not None
            assert await session.get(SubscribeHistory, history.id) is not None

    asyncio.run(execute())


@pytest.mark.parametrize("username, expected", [("other", "forbidden"), ("owner", "deleted")])
def test_manual_history_mutation_preserves_access_and_reclaims_activity(store, username, expected) -> None:
    """
    手动历史删除保留权限及不存在状态，授权删除后活动共同提交。

    :param store: 用例独立的同步工厂和异步作用域
    :param username: 当前操作用户
    :param expected: 预期的历史删除状态
    """
    factory, async_scope = store
    key = uuid4().hex
    with factory.begin() as session:
        history = SubscribeHistory(name="完成历史", username="owner", activity_key=key)
        session.add_all([history, _activity(key)])

    async def execute() -> None:
        """
        通过正式 mutation 服务验证权限与事务提交。
        """
        async with async_scope() as session:
            service = SubscriptionMutationService(
                repository=SessionSubscriptionRepository(session), unit_of_work=SqlAlchemyAsyncUnitOfWork(session),
                outbox=AsyncMock(), dispatch_store=AsyncMock(), publish_modified=AsyncMock(),
                history_repository=SessionSubscriptionHistoryRepository(session),
            )
            assert await service.delete_history_with_status(history.id, SubscriptionActor(username, False)) == expected
            assert await service.delete_history_with_status(-1, SubscriptionActor(username, False)) == "not_found"

    asyncio.run(execute())
    with factory() as session:
        assert bool(session.scalar(select(ActivityRow.id))) == (expected != "deleted")


def test_completion_flushes_history_before_subscription_reclamation(store) -> None:
    """
    autoflush 关闭时正式完成命令先刷新历史，活动可从历史继续访问。

    :param store: 用例独立的同步工厂和异步作用域
    """
    factory, async_scope = store
    key = uuid4().hex
    with factory.begin() as session:
        subscribe = _subscription(key)
        session.add_all([subscribe, _activity(key)])
    with factory() as session:
        repository = SessionSubscriptionRepository(session)
        snapshot = repository.get(subscribe.id)
        command = CompleteSubscriptionCommand(repository=repository, unit_of_work=SqlAlchemyUnitOfWork(session),
                                              outbox=None, dispatch_store=None, publish=lambda _payload: None)
        command.execute(subscribe.id, snapshot.to_dict(), {"title": snapshot.name},
                        notify=lambda: None, report=lambda _payload: True)
    with factory() as session:
        history = session.scalar(select(SubscribeHistory))
        assert history.activity_key == key
        assert session.scalar(select(ActivityRow.id).where(ActivityRow.activity_key == key)) is not None
        replacement = _subscription(uuid4().hex)
        session.add(replacement)
        session.flush()
        assert replacement.activity_key != key
        history_id = history.id
    activity_repository = TransactionalSubscriptionActivityRepository(factory, async_scope)

    async def verify() -> None:
        """
        从完成历史按原归属读取活动。
        """
        page = await activity_repository.list_accessible(history_id, "owner", False, history=True,
                                                         kind=None, since=None, before=None, limit=30)
        assert page is not None and len(page[0]) == 2

    asyncio.run(verify())


def test_completion_lock_blocks_sqlite_subscription_reclamation(store) -> None:
    """
    完成开始阶段取得 SQLite 写锁后，删除不能先行回收活动。

    :param store: 用例独立的同步会话工厂
    """
    factory, _ = store
    key = uuid4().hex
    with factory.begin() as session:
        subscribe = _subscription(key)
        session.add_all([subscribe, _activity(key)])
    subscribe_id = subscribe.id

    with factory() as completion_session:
        assert SubscribeOper(completion_session).lock_for_completion(subscribe_id, key)
        with factory() as deletion_session:
            deletion_session.connection().exec_driver_sql("PRAGMA busy_timeout=50")
            with pytest.raises(OperationalError, match="locked"):
                SubscribeOper(deletion_session).delete(subscribe_id)
            deletion_session.rollback()
        completion_session.commit()

    with factory.begin() as session:
        SubscribeOper(session).delete(subscribe_id)
    with factory() as session:
        assert session.get(Subscribe, subscribe_id) is None
        assert session.scalar(select(ActivityRow.id)) is None


def test_completion_rejects_snapshot_after_subscription_deletion(store) -> None:
    """
    完成使用的快照在订阅删除后失效，不能再写出迟到的完成历史。

    :param store: 用例独立的会话工厂和异步会话作用域
    """
    factory, _ = store
    key = uuid4().hex
    with factory.begin() as session:
        subscribe = _subscription(key)
        session.add_all([subscribe, _activity(key)])
    with factory() as session:
        snapshot = SessionSubscriptionRepository(session).get(subscribe.id)
    assert snapshot is not None

    with factory.begin() as session:
        SubscribeOper(session).delete(subscribe.id)

    with factory() as session:
        command = CompleteSubscriptionCommand(
            repository=SessionSubscriptionRepository(session),
            unit_of_work=SqlAlchemyUnitOfWork(session),
            outbox=None,
            dispatch_store=None,
            publish=lambda _payload: None,
        )
        with pytest.raises(SubscriptionCompletionConflictError, match=f"id={subscribe.id}"):
            command.execute(
                subscribe.id,
                snapshot.to_dict(),
                {"title": snapshot.name},
                notify=lambda: None,
                report=lambda _payload: True,
            )
        assert session.scalar(select(SubscribeHistory.id)) is None
        assert session.scalar(select(ActivityRow.id)) is None


@pytest.mark.parametrize("change", ["unchanged", "deleted", "recreated", "identity_changed"])
def test_metadata_batch_continues_after_stale_completion(store, monkeypatch, change) -> None:
    """
    完成事务拒绝旧快照时，元数据批次仍处理后续订阅且不产生迟到副作用。

    :param store: 独立 SQLite 会话工厂及异步作用域
    :param monkeypatch: 替换批次的单条处理入口和日志收集边界
    :param change: 快照读取后由独立事务施加的删除、重建或活动身份变更
    """
    factory, async_scope = store
    with factory.begin() as session:
        subscriptions = [_subscription(uuid4().hex) for _ in range(3)]
        session.add_all(subscriptions)
    ids = [subscribe.id for subscribe in subscriptions]
    stale_id = ids[1]
    replacement_key = uuid4().hex
    processed = []
    units_of_work = {}
    publish = Mock()
    notify = Mock()
    report = Mock(return_value=True)
    progress = Mock()
    warning = Mock()

    def check_subscription(subscribe, _fresh_fact_lease, **kwargs):
        """
        在列表快照之后变更第二条订阅，再执行真实完成命令和行锁校验。

        :param subscribe: 刷新循环持有的订阅快照
        :param _fresh_fact_lease: 本轮媒体事实缓存，当前用例不查询外部媒体
        :param kwargs: 单条检查选项，必须启用完成对账
        :return: 已尝试完成的订阅快照
        """
        processed.append(subscribe.id)
        assert kwargs["reconcile_completion"] is True
        if subscribe.id == stale_id and change != "unchanged":
            with factory.begin() as mutation_session:
                if change == "identity_changed":
                    mutation_session.execute(
                        update(Subscribe).where(Subscribe.id == stale_id).values(activity_key=replacement_key)
                    )
                else:
                    SubscribeOper(mutation_session).delete(stale_id)
                    if change == "recreated":
                        mutation_session.add(_subscription(replacement_key))
        with factory() as completion_session:
            unit_of_work = Mock(wraps=SqlAlchemyUnitOfWork(completion_session))
            units_of_work[subscribe.id] = unit_of_work
            command = CompleteSubscriptionCommand(
                repository=SessionSubscriptionRepository(completion_session),
                unit_of_work=unit_of_work,
                outbox=SqlAlchemyOutboxStager(completion_session),
                dispatch_store=None,
                publish=publish,
            )
            command.execute(
                subscribe.id,
                subscribe.to_dict(),
                {"title": subscribe.name},
                notify=notify,
                report=report,
                notification={"title": subscribe.name},
            )
        return subscribe

    owner = object.__new__(SubscribeRefreshOwner)
    owner.subscription_repository = TransactionalSubscriptionRepository(
        sync_session=factory, async_session=async_scope,
    )
    monkeypatch.setattr(owner, "_check_subscription", check_subscription)
    monkeypatch.setattr("app.chain.subscribe.refresh.logger.warning", warning)

    owner.check_and_reconcile(progress_callback=progress)

    assert processed == ids
    assert progress.call_args.kwargs["value"] == 100
    completed = subscriptions if change == "unchanged" else [subscriptions[0], subscriptions[2]]
    expected_ids = {subscribe.id for subscribe in completed}
    assert {call.args[0]["subscribe_id"] for call in publish.call_args_list} == expected_ids
    assert notify.call_count == report.call_count == len(completed)
    for subscribe_id, unit_of_work in units_of_work.items():
        assert unit_of_work.commit.call_count == int(subscribe_id in expected_ids)
        assert unit_of_work.rollback.call_count == int(subscribe_id not in expected_ids)
    if change == "unchanged":
        warning.assert_not_called()
    else:
        warning.assert_called_once()
        assert f"id={stale_id}" in warning.call_args.args[0]
    with factory() as session:
        assert set(session.scalars(select(SubscribeHistory.activity_key))) == {
            subscribe.activity_key for subscribe in completed
        }
        assert len(list(session.scalars(select(OutboxMessage.id)))) == 3 * len(completed)
        expected_active_keys = {replacement_key} if change in {"recreated", "identity_changed"} else set()
        assert set(session.scalars(select(Subscribe.activity_key))) == expected_active_keys


@pytest.mark.parametrize("error", [RuntimeError("完成提交失败"), ValueError("完成数据无效")])
def test_metadata_batch_preserves_unexpected_failure(error, monkeypatch) -> None:
    """
    普通运行或数据异常仍终止批次，不能被误判为可跳过的快照冲突。

    :param error: 单条完成流程抛出的非冲突异常
    :param monkeypatch: 隔离单条处理入口与日志收集
    """
    snapshots = [SubscriptionSnapshot(id=index, name=f"订阅 {index}") for index in range(1, 4)]
    owner = object.__new__(SubscribeRefreshOwner)
    owner.subscription_repository = Mock()
    owner.subscription_repository.list.return_value = snapshots
    check_subscription = Mock(side_effect=[snapshots[0], error, snapshots[2]])
    warning = Mock()
    progress = Mock()
    monkeypatch.setattr(owner, "_check_subscription", check_subscription)
    monkeypatch.setattr("app.chain.subscribe.refresh.logger.warning", warning)

    with pytest.raises(type(error)) as caught:
        owner.check_and_reconcile(progress_callback=progress)

    assert caught.value is error
    assert [call.args[0].id for call in check_subscription.call_args_list] == [1, 2]
    assert all(call.kwargs["value"] < 100 for call in progress.call_args_list)
    warning.assert_not_called()


def test_staging_and_save_see_unflushed_owners_in_sync_and_async_views(store) -> None:
    """
    归属检查覆盖同步暂存、异步暂存以及 run_sync 视图，并看到同事务新主记录。

    :param store: 用例独立的同步工厂和异步作用域
    """
    factory, async_scope = store
    with factory() as session:
        key = uuid4().hex
        session.add(_subscription(key))
        SubscribeActivityOper(session).stage(asdict(_snapshot(key)))
        session.flush()
        assert session.scalar(select(ActivityRow.id)) is not None
        session.rollback()
        key = uuid4().hex
        session.add(SubscribeHistory(name="新完成历史", activity_key=key))
        SubscribeActivityOper(session).save(asdict(_snapshot(key)))
        session.flush()
        assert session.scalar(select(ActivityRow.id)) is not None

    async def execute() -> None:
        """
        验证异步暂存和搜索队列同步视图都使用调用方事务。
        """
        async with async_scope() as session:
            key = uuid4().hex
            session.add(_subscription(key))
            await SubscribeActivityOper(session).async_stage(asdict(_snapshot(key)))
            await session.flush()
            assert await session.scalar(select(ActivityRow.id)) is not None
            await session.rollback()
            key = uuid4().hex
            session.add(SubscribeHistory(name="新完成历史", activity_key=key))
            await session.run_sync(lambda view: SubscribeActivityOper(view).save(asdict(_snapshot(key))))
            await session.flush()
            assert await session.scalar(select(ActivityRow.id)) is not None

    asyncio.run(execute())


def test_repository_new_subscription_activity_is_atomic_in_both_paths(store) -> None:
    """
    正式同步与异步新增路径均保留同事务创建活动，回滚不泄漏主记录或活动。

    :param store: 用例独立的同步工厂和异步作用域
    """
    factory, async_scope = store
    identity = SubscriptionIdentity(media_source=MediaSource.TMDB, media_id="new-owner", type="电视剧")
    payload = SubscriptionPatch({"name": "新订阅", "type": "电视剧", "media_source": "tmdb",
                                 "media_id": "new-owner", "username": "owner"})
    with factory() as session:
        assert SessionSubscriptionRepository(session).stage_add(identity, payload, "owner").created
        session.flush()
        assert session.scalar(select(ActivityRow.kind)) == "created"
        session.rollback()
        assert session.scalar(select(Subscribe.id)) is None
        assert session.scalar(select(ActivityRow.id)) is None

    async def execute() -> None:
        """
        通过正式异步新增及修改入口验证生命周期活动。
        """
        async with async_scope() as session:
            repository = SessionSubscriptionRepository(session)
            result = await repository.async_stage_add(identity, payload, "owner")
            assert result.created
            await repository.async_stage_update(result.subscribe_id, SubscriptionPatch({"resolution": "2160p"}))
            await session.flush()
            assert list((await session.scalars(select(ActivityRow.kind).order_by(ActivityRow.id))).all()) == ["created", "updated"]
            await session.rollback()
            assert await session.scalar(select(Subscribe.id)) is None
            assert await session.scalar(select(ActivityRow.id)) is None

    asyncio.run(execute())


def test_orphan_save_is_skipped_while_retries_and_history_owned_save_work(store) -> None:
    """
    所有活动写入口拒绝无归属键，合法轮次仍按同事件 ID 更新并支持完成后保存。

    :param store: 用例独立的同步工厂和异步作用域
    """
    factory, async_scope = store
    orphan = _snapshot(uuid4().hex)
    repository = TransactionalSubscriptionActivityRepository(factory, async_scope)
    repository.save(orphan)
    with factory() as session:
        SubscribeActivityOper(session).stage(asdict(orphan))
        session.commit()
        assert session.scalar(select(ActivityRow.id)) is None
    key = uuid4().hex
    with factory.begin() as session:
        session.add(SubscribeHistory(name="合法历史", activity_key=key))
    event_snapshot = _snapshot(key)
    repository.save(event_snapshot)
    repository.save(replace(event_snapshot, status="completed", counts={"submitted": 2}))
    with factory() as session:
        rows = list(session.scalars(select(ActivityRow)))
        assert len(rows) == 1
        assert rows[0].status == "completed" and rows[0].counts == {"submitted": 2}

    async def execute() -> None:
        """
        异步无归属暂存也必须跳过写入。
        """
        async with async_scope() as session:
            await SubscribeActivityOper(session).async_stage(asdict(orphan))
            await session.commit()
            assert await session.scalar(select(ActivityRow.id).where(ActivityRow.event_id == orphan.event_id)) is None

    asyncio.run(execute())


def test_late_write_after_owner_check_converges_through_orphan_scan(store, monkeypatch) -> None:
    """
    可控地在归属检查之后删除主记录，证明短事务检查仍需后续无归属活动回收。

    :param store: 用例独立的同步工厂和异步作用域
    :param monkeypatch: 恢复暂时替换的归属检查边界
    """
    factory, _ = store
    key = uuid4().hex
    with factory.begin() as session:
        session.add(_subscription(key))
    original = SubscribeActivityOper._has_owner

    def delete_after_check(session, activity_key) -> bool:
        """
        将归属消失安排在检查成功之后、快照暂存之前。

        :param session: 当前测试事务会话
        :param activity_key: 当前活动归属键
        :return: 检查时刻的归属结果
        """
        result = original(session, activity_key)
        SubscribeOper(session).stage_delete_sync(session.scalar(select(Subscribe.id)))
        return result

    monkeypatch.setattr(SubscribeActivityOper, "_has_owner", staticmethod(delete_after_check))
    with factory.begin() as session:
        SubscribeActivityOper(session).save(asdict(_snapshot(key)))
    with factory.begin() as session:
        assert session.scalar(select(ActivityRow.id)) is not None
        assert SubscribeActivityOper.reclaim_orphans(session, 1) == 1
        assert session.scalar(select(ActivityRow.id)) is None


def test_history_cleanup_is_bounded_counts_history_and_rolls_back_activity(store, monkeypatch) -> None:
    """
    保留期清理按历史条数统计、限制批次，并在活动清理失败时共同回滚。

    :param store: 用例独立的同步工厂和异步作用域
    :param monkeypatch: 用于注入活动删除失败的测试夹具
    """
    factory, _ = store
    expired_key, shared_key, keep_key = (uuid4().hex for _ in range(3))
    with factory.begin() as session:
        session.add_all([
            SubscribeHistory(name="过期一", date="2000-01-01", activity_key=expired_key),
            SubscribeHistory(name="过期二", date="2000-01-01", activity_key=shared_key),
            SubscribeHistory(name="未过期", date="2030-01-01", activity_key=keep_key),
            SubscribeHistory(name="旧无活动", date="2000-01-01"),
            _subscription(shared_key), _activity(expired_key), _activity(expired_key),
            _activity(shared_key), _activity(keep_key),
        ])
    with factory() as session:
        assert DatabaseCleanupRepository.delete_subscribe_history(session, "2020-01-01", 1) == 1
        assert session.scalar(select(ActivityRow.id).where(ActivityRow.activity_key == expired_key)) is None
        session.rollback()
    with monkeypatch.context() as patch:
        def fail_reclaim(_session, _keys) -> int:
            """
            模拟活动删除失败，验证调用方事务可完整回滚。
            """
            raise RuntimeError("活动删除失败")
        patch.setattr(SubscribeActivityOper, "reclaim_keys", fail_reclaim)
        with pytest.raises(RuntimeError, match="活动删除失败"), factory.begin() as session:
            DatabaseCleanupRepository.delete_subscribe_history(session, "2020-01-01", 1)
    with factory.begin() as session:
        assert len(list(session.scalars(select(SubscribeHistory.id)))) == 4
        assert len(list(session.scalars(select(ActivityRow.id)))) == 4
        assert DatabaseCleanupRepository.delete_subscribe_history(session, "2020-01-01", 2) == 2
        assert session.scalar(select(ActivityRow.id).where(ActivityRow.activity_key == shared_key)) is not None
        assert session.scalar(select(ActivityRow.id).where(ActivityRow.activity_key == keep_key)) is not None


@pytest.mark.parametrize("enabled", [False, True])
def test_orphan_maintenance_uses_total_switch_without_history_retention(store, enabled) -> None:
    """
    无归属活动维护只受总开关控制，历史保留期为零时仍分批清理并独立计数。

    :param store: 用例独立的同步工厂和异步作用域
    :param enabled: 数据清理总开关状态
    """
    factory, _ = store
    key = uuid4().hex
    with factory.begin() as session:
        session.add_all([_activity("orphan-one"), _activity("orphan-two"), _activity(key),
                         SubscribeHistory(name="有效历史", activity_key=key)])
    report = DataCleanupService(
        repository=DatabaseCleanupRepository(session_factory=factory), policy_reader=lambda: _policy(enabled=enabled),
        clock=lambda: datetime(2026, 11, 29),
    ).execute(batch_size=1)
    if enabled:
        assert report["tables"]["subscribehistory"]["skipped"] is True
        assert report["tables"]["subscribeactivity_orphans"]["deleted"] == 2
        assert report["tables"]["subscribeactivity_orphans"]["batches"] == 2
        assert report["total_deleted"] == 2
    else:
        assert report["skipped_reason"] == "disabled" and report["total_deleted"] == 0
    with factory() as session:
        assert len(list(session.scalars(select(ActivityRow.id)))) == (1 if enabled else 3)
        assert session.scalar(select(SubscribeHistory.id)) is not None


@pytest.mark.parametrize("empty_days,terminal_days", [(14, 90), (0, 90), (14, 0)])
def test_activity_retention_cleans_owned_terminal_runs_by_finished_time(
    store, empty_days: int, terminal_days: int,
) -> None:
    """
    验证当前订阅和历史中的轮次分批过期，保留边界、生命周期事件和可恢复轮次。
    """
    factory, _ = store
    old = "2026-07-01T12:00:00.000+00:00"
    empty_cutoff = "2026-11-15T12:00:00.000+00:00"
    terminal_cutoff = "2026-08-31T12:00:00+00:00"
    expired_empty = {
        "empty-search": ("active", "search", "empty", old),
        "empty-refresh": ("history", "refresh", "empty", "2026-11-15T11:59:59.999+00:00"),
    }
    expired_terminal = {
        state: ("history", "search", state, old)
        for state in ("completed", "cancelled", "not_submitted", "failed")
    }
    kept = {
        "empty-cutoff": ("active", "search", "empty", empty_cutoff),
        "completed-cutoff": ("active", "search", "completed", terminal_cutoff),
        "recent-failure": ("active", "refresh", "failed", "2026-11-01T12:00:00.000+00:00"),
        "no-finish": ("active", "search", "empty", None),
        "in-progress": ("active", "search", "running", None),
        "site-retry": ("active", "search", "waiting", old),
        "later-state": ("active", "search", "unknown", old),
        "creation": ("active", "created", "completed", old),
        "resumable": ("active", "search", "failed", old),
    }
    with factory.begin() as session:
        subscription = _subscription("active")
        session.add_all([subscription, SubscribeHistory(name="有效历史", activity_key="history")])
        session.flush()
        session.add(SubscriptionSearchTask(
            task_id="resumable", batch_id="batch", subscription_id=subscription.id,
            active_key="active", source="manual", position=0, state="queued",
            created_at=old, updated_at=old,
        ))
        for event_id, (key, kind, status, finished_at) in (expired_empty | expired_terminal | kept).items():
            row = _activity(key, event_id=event_id)
            row.kind, row.status, row.started_at, row.finished_at = kind, status, old, finished_at
            session.add(row)

    with factory.begin() as session:
        assert DatabaseCleanupRepository.delete_subscribe_activity(
            session, empty_cutoff, limit=-1, empty=True,
        ) == 0

    policy = replace(_policy(), subscribe_activity_empty_days=empty_days, subscribe_activity_days=terminal_days)
    report = DataCleanupService(
        repository=DatabaseCleanupRepository(session_factory=factory), policy_reader=lambda: policy,
        clock=lambda: datetime(2026, 11, 29, 12, 0, 0, 500000, tzinfo=timezone.utc),
    ).execute(batch_size=1)

    with factory() as session:
        remaining = set(session.scalars(select(ActivityRow.event_id)))
    assert remaining == set(kept) | (set() if empty_days else set(expired_empty)) | (
        set() if terminal_days else set(expired_terminal)
    )
    assert report["tables"]["subscribeactivity_empty"]["deleted"] == (2 if empty_days else 0)
    assert report["tables"]["subscribeactivity_empty"]["batches"] == (2 if empty_days else 0)
    assert report["tables"]["subscribeactivity_terminal"]["deleted"] == (4 if terminal_days else 0)
    assert report["tables"]["subscribeactivity_terminal"]["batches"] == (4 if terminal_days else 0)
    assert report["tables"]["subscribeactivity_orphans"]["deleted"] == 0


def test_orphan_delete_rechecks_owners_and_contains_two_not_exists(store) -> None:
    """
    在候选选择与 DELETE 之间出现新归属时不误删，SQLite 和 PostgreSQL 均编译双表谓词。

    :param store: 用例独立的同步工厂和异步作用域
    """
    factory, _ = store
    key = uuid4().hex
    with factory.begin() as session:
        session.add(_activity(key))
    statements = []
    with factory.begin() as session:
        def new_owner_before_delete(state) -> None:
            """
            在实际 DELETE 之前插入归属，模拟候选选择后出现的新引用。

            :param state: SQLAlchemy 当前语句执行上下文
            """
            if state.is_delete and state.statement.table.name == "subscribeactivity":
                statements.append(state.statement)
                session.add(_subscription(key))
                session.flush()
        event.listen(session, "do_orm_execute", new_owner_before_delete)
        assert SubscribeActivityOper.reclaim_orphans(session, 1) == 0
        assert session.scalar(select(ActivityRow.id)) is not None
        event.remove(session, "do_orm_execute", new_owner_before_delete)
    assert len(statements) == 1
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        sql = str(statements[0].compile(dialect=dialect)).upper()
        assert sql.count("NOT (EXISTS") == 2
        assert "SUBSCRIBEHISTORY.ACTIVITY_KEY" in sql and "SUBSCRIBE.ACTIVITY_KEY" in sql


def test_reclamation_handles_empty_keys_and_missing_records(store) -> None:
    """
    空键、无活动旧记录、重复删除和非正扫描上限都不会误删其他活动。

    :param store: 用例独立的同步工厂和异步作用域
    """
    factory, _ = store
    with factory.begin() as session:
        legacy = _subscription("legacy")
        session.add_all([legacy, _activity("unrelated")])
        session.flush()
        session.execute(update(Subscribe).where(Subscribe.id == legacy.id).values(activity_key=None))
        SubscribeOper(session).delete(legacy.id)
        SubscribeOper(session).delete(legacy.id)
        SubscribeHistoryOper(session).delete(-1)
        assert SubscribeActivityOper.reclaim_key(session, None) == 0
        assert SubscribeActivityOper.reclaim_keys(session, [None, ""]) == 0
        assert SubscribeActivityOper.reclaim_orphans(session, 0) == 0
        assert SubscribeActivityOper.reclaim_orphans(session, -1) == 0
        assert session.scalar(select(ActivityRow.id)) is not None


@pytest.mark.parametrize("history", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_sessionless_compatibility_dispatch_uses_one_cleanup_transaction(store, monkeypatch, history, asynchronous) -> None:
    """
    无 Session 的旧入口由事务执行器统一提交主记录和活动删除。

    :param store: 用例独立的同步工厂和异步作用域
    :param monkeypatch: 将组合根事务执行器替换为隔离测试库
    :param history: 是否验证完成历史的兼容入口
    :param asynchronous: 是否验证异步兼容入口
    """
    factory, async_scope = store
    key = uuid4().hex
    model = SubscribeHistory if history else Subscribe
    oper = SubscribeHistoryOper if history else SubscribeOper
    with factory.begin() as session:
        record = model(name="兼容主记录", activity_key=key)
        session.add_all([record, _activity(key)])

    def run_sync(operation):
        """
        以测试库的单个同步事务替代宿主组合根。

        :param operation: 兼容入口提交给组合根的操作
        :return: 当前事务的操作结果
        """
        with factory.begin() as session:
            return operation(session)

    async def run_async(operation):
        """
        以测试库的单个异步事务替代宿主组合根。

        :param operation: 兼容入口提交给组合根的协程操作
        :return: 当前事务的操作结果
        """
        async with async_scope() as session:
            result = await operation(session)
            await session.commit()
            return result

    monkeypatch.setattr(db_base, "run_sync_transaction", run_sync)
    monkeypatch.setattr(db_base, "run_async_transaction", run_async)
    if asynchronous:
        asyncio.run(oper().async_delete(record.id))
    else:
        oper().delete(record.id)
    with factory() as session:
        assert session.scalar(select(model.id)) is None
        assert session.scalar(select(ActivityRow.id)) is None


def test_completion_commit_failure_restores_subscription_and_activity(store) -> None:
    """
    正常完成提交失败时，历史与完成活动撤销，原订阅和原活动共同恢复。

    :param store: 用例独立的同步工厂和异步作用域
    """
    factory, _ = store
    key = uuid4().hex
    with factory.begin() as session:
        subscribe = _subscription(key)
        session.add_all([subscribe, _activity(key)])
    with factory() as session:
        repository = SessionSubscriptionRepository(session)
        snapshot = repository.get(subscribe.id)
        unit_of_work = Mock(wraps=SqlAlchemyUnitOfWork(session))
        unit_of_work.commit.side_effect = RuntimeError("提交失败")
        command = CompleteSubscriptionCommand(repository, unit_of_work, None, None, Mock())
        with pytest.raises(RuntimeError, match="提交失败"):
            command.execute(subscribe.id, snapshot.to_dict(), {"title": snapshot.name}, Mock(), Mock())
        assert session.scalar(select(Subscribe.id)) == subscribe.id
        assert session.scalar(select(SubscribeHistory.id)) is None
        assert list(session.scalars(select(ActivityRow.kind))) == ["search"]
