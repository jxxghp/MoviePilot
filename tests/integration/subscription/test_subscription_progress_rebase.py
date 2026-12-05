"""
验证订阅进度写入在事务内锁定重读最新行后合并，不会用旧快照覆盖其他执行线程已提交的进度。
"""

from app.application.subscription.mutation import SubscriptionActor, SyncSubscriptionMutationService
from app.db.adapters.outbox import SqlAlchemyOutboxDispatchStore, SqlAlchemyOutboxStager
from app.db.adapters.subscription import SessionSubscriptionRepository
from app.db.models.outbox import OutboxMessage
from app.db.models.subscribe import Subscribe
from app.db.session import SessionFactory
from app.db.uow import SqlAlchemyUnitOfWork
from app.schemas.types import MediaSource, MediaType

ACTOR = SubscriptionActor(name="chain", is_superuser=True)


def _service(session) -> SyncSubscriptionMutationService:
    """
    用真实 Session、UoW 与 outbox 构造与生产一致的同步修改服务。
    """
    return SyncSubscriptionMutationService(
        repository=SessionSubscriptionRepository(session),
        unit_of_work=SqlAlchemyUnitOfWork(session),
        outbox=SqlAlchemyOutboxStager(session),
        dispatch_store=SqlAlchemyOutboxDispatchStore(SessionFactory),
        publish_modified=lambda _payload: None,
    )


def _subscription(db, media_id: str):
    """
    创建已记录第 1、2 集的剧集订阅，并返回其事务外旧快照。
    """
    db.watermark(Subscribe, OutboxMessage)
    row = db.add(Subscribe(
        name="并发进度", type=MediaType.TV.value, media_source=MediaSource.TMDB.value,
        media_id=media_id, username="alice", note=[1, 2], episode_priority={"1": 90, "2": 90},
    ))
    with SessionFactory() as session:
        stale = SessionSubscriptionRepository(session).get(row.id)
    return row, stale


def _concurrent_writer_commits_episode_3(subscribe_id: int) -> None:
    """
    模拟另一执行线程（例如整理完成后的待确认下载结算）在旧快照读取之后提交第 3 集进度。
    """
    with SessionFactory() as session:
        _service(session).update(subscribe_id, {"note": [1, 2, 3], "episode_priority": {"1": 90, "2": 90, "3": 95}}, ACTOR)


def _note_and_priority(subscribe_id: int):
    with SessionFactory() as session:
        current = SessionSubscriptionRepository(session).get(subscribe_id)
    return current.note, current.episode_priority


def test_rebase_merges_on_latest_row_instead_of_stale_snapshot(db) -> None:
    """
    基于旧快照计算第 4 集进度时，事务内重读最新行，第 3 集与其优先级不会被覆盖丢失。
    """
    row, stale = _subscription(db, "progress-rebase-merge")
    _concurrent_writer_commits_episode_3(row.id)

    def rebase(current):
        priority = dict(current.episode_priority or {})
        priority["4"] = max(priority.get("4", 0), 100)
        return {"note": sorted(set(current.note or []) | {4}), "episode_priority": priority}

    with SessionFactory() as session:
        change = _service(session).update(
            row.id, {"note": [1, 2, 4], "episode_priority": {"1": 90, "2": 90, "4": 100}}, ACTOR,
            existing=stale, scene="progress", rebase=rebase,
        )

    assert change is not None and change.business_committed
    note, priority = _note_and_priority(row.id)
    assert note == [1, 2, 3, 4]
    assert priority == {"1": 90, "2": 90, "3": 95, "4": 100}
    assert change.old["note"] == [1, 2, 3]  # 修改事件的旧值来自锁定重读的最新行


def test_without_rebase_stale_snapshot_overwrites_concurrent_progress(db) -> None:
    """
    对照：不提供 rebase 时仍按调用方快照整体写回，记录原有覆盖行为。
    """
    row, stale = _subscription(db, "progress-rebase-legacy")
    _concurrent_writer_commits_episode_3(row.id)

    with SessionFactory() as session:
        _service(session).update(row.id, {"note": [1, 2, 4]}, ACTOR, existing=stale, scene="progress")

    note, _priority = _note_and_priority(row.id)
    assert note == [1, 2, 4]


def test_rebase_returning_empty_payload_writes_nothing(db) -> None:
    """
    合并后没有任何需要写入的字段时回滚事务、不产生修改事件。
    """
    row, stale = _subscription(db, "progress-rebase-noop")

    with SessionFactory() as session:
        change = _service(session).update(row.id, {"note": [1, 2]}, ACTOR, existing=stale, rebase=lambda _current: {})

    assert change is None
    assert _note_and_priority(row.id)[0] == [1, 2]


def test_download_facts_rebase_only_adds_episodes_and_raises_priorities() -> None:
    """
    下载事实合并：集数取并集，单集与整体优先级只升不降，最新行中更高的值保持不变。
    """
    from types import SimpleNamespace

    from app.chain.subscribe.completion import SubscribeCompletionOwner

    owner = object.__new__(SubscribeCompletionOwner)
    owner._SubscribeChain__get_episode_priority = lambda subscribe: dict(subscribe.episode_priority or {})
    rebase = owner._SubscribeChain__download_facts_rebase(
        {4, 5}, {"4": 100, "5": 80}, {"last_update": "2026-12-05 10:00:00", "current_priority": 90},
    )
    current = SimpleNamespace(
        type=MediaType.TV.value, note=[1, 2, 3, 5], current_priority=95,
        episode_priority={"1": 90, "3": 95, "5": 99},
    )

    payload = rebase(current)

    assert payload["note"] == [1, 2, 3, 4, 5]
    assert payload["episode_priority"] == {"1": 90, "3": 95, "4": 100, "5": 99}
    assert payload["last_update"] == "2026-12-05 10:00:00"
    assert "current_priority" not in payload  # 最新行已有更高的整体优先级
