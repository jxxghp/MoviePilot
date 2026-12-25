"""
验证历史重试入口只把 durable 任务交给持久恢复调度器。
"""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.application.history.contracts import TransferHistorySnapshot
from app.application.transfer.execution import (
    TransferExecutionState,
    TransferFailureDiscardResult,
    TransferRetryRequestResult,
)
from app.chain.transfer.facade import TransferChain
from app.db.adapters.transfer.execution import TransactionalTransferExecutionRepository
from app.db.base import Base
from app.db.models.transferexecutionstep import TransferExecutionStep
from app.db.models.transferhistory import TransferHistory
from app.db.models.transferpending import TransferPending
from app.schemas.file import FileItem
from app.schemas.types import MediaSource, MediaType, NotificationChannel


class _RetryCommand:
    """
    记录历史入口提交的类型化重试请求。
    """

    calls: list[tuple[object, dict]] = []
    result = TransferRetryRequestResult(
        accepted=True,
        state=TransferExecutionState.RETRY_WAIT,
        retry_generation=2,
        message="已提交重新整理，后台将自动处理",
    )

    def __init__(self, repository: object) -> None:
        """
        保存测试仓储实例。
        """
        self._repository = repository

    def request_retry(self, **kwargs) -> TransferRetryRequestResult:
        """
        记录请求并返回用例指定结果。
        """
        self.calls.append((self._repository, kwargs))
        return self.result


class _DiscardCommand:
    """
    记录显式重新整理提交的旧任务放弃请求。
    """

    calls: list[tuple[object, dict]] = []
    result = TransferFailureDiscardResult(
        discarded=True,
        state=TransferExecutionState.FAILED,
        message="已放弃这条失败的整理任务",
    )

    def __init__(self, repository: object) -> None:
        """
        保存测试仓储实例。
        """
        self._repository = repository

    def discard_corrupt_by_history(self, **kwargs) -> TransferFailureDiscardResult:
        """
        记录放弃请求并返回用例指定结果。
        """
        self.calls.append((self._repository, kwargs))
        return self.result


def _install_retry_port(monkeypatch) -> object:
    """
    构造不会接触数据库的 execution 端口并安装命令替身。
    """
    repository = object()
    _RetryCommand.calls = []
    _RetryCommand.result = TransferRetryRequestResult(
        accepted=True,
        state=TransferExecutionState.RETRY_WAIT,
        retry_generation=2,
        message="已提交重新整理，后台将自动处理",
    )
    monkeypatch.setattr(
        "app.chain.transfer.retry.TransferExecutionCommand",
        _RetryCommand,
    )
    return repository


def _install_discard_port(monkeypatch) -> object:
    """
    构造不会接触数据库的 execution 端口并安装放弃命令替身。
    """
    repository = object()
    _DiscardCommand.calls = []
    _DiscardCommand.result = TransferFailureDiscardResult(
        discarded=True,
        state=TransferExecutionState.FAILED,
        message="已放弃这条失败的整理任务",
    )
    monkeypatch.setattr(
        "app.chain.transfer.records.TransferRecoveryCommand",
        _DiscardCommand,
    )
    return repository


def test_durable_history_redo_only_requests_persistent_retry(monkeypatch):
    """
    durable 重做不得检查源文件、重新识别或重新准入执行。
    """
    repository = _install_retry_port(monkeypatch)
    history = SimpleNamespace(
        id=81,
        transfer_task_id="transfer-task-81",
        src="/missing/source.mkv",
    )
    monkeypatch.setattr(
        "app.chain.transfer.retry.Path.exists",
        lambda _path: (_ for _ in ()).throw(
            AssertionError("durable 重试不应检查源路径")
        ),
    )
    chain = object.__new__(TransferChain)
    chain.transfer_execution_repository = repository
    chain.transfer_history_repository = SimpleNamespace(
        get=lambda history_id: history
    )
    monkeypatch.setattr(
        chain,
        "do_transfer",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("durable 重试不应重新准入")
        ),
    )

    state, message = chain._re_transfer(logid=81)

    assert state is True
    assert message == "已提交重新整理，后台将自动处理"
    assert _RetryCommand.calls == [
        (
            repository,
            {
                "task_id": "transfer-task-81",
                "reason": "用户请求重试整理历史 #81",
                "requested_by": "history_redo",
            },
        )
    ]


def test_regenerate_history_skips_persistent_retry_shortcut(monkeypatch):
    """
    regenerate=True 必须跳过持久计划复用捷径，重新识别并重新规划。
    """
    repository = _install_retry_port(monkeypatch)
    history = SimpleNamespace(
        id=81,
        transfer_task_id="transfer-task-81",
        src="/missing/source.mkv",
    )
    monkeypatch.setattr(
        "app.chain.transfer.retry.Path.exists",
        lambda _path: False,
    )
    chain = object.__new__(TransferChain)
    chain.transfer_execution_repository = repository
    chain.transfer_history_repository = SimpleNamespace(
        get=lambda history_id: history
    )

    state, message = chain._re_transfer(logid=81, regenerate=True)

    assert state is False
    assert message == "源目录不存在：/missing/source.mkv"
    assert _RetryCommand.calls == []


def test_explicit_history_redo_discards_failed_task_before_replanning(monkeypatch):
    """
    显式 /redo 身份应先解除旧失败任务，再执行新的识别和整理。
    """
    repository = _install_discard_port(monkeypatch)
    history = SimpleNamespace(
        id=86,
        status=False,
        errmsg=None,
        failure_stage=None,
        transfer_task_id="transfer-task-86",
        transfer_settlement_revision=5,
        src="/downloads/source.mkv",
        src_storage="local",
        src_fileitem={
            "storage": "local",
            "path": "/downloads/source.mkv",
            "type": "file",
            "name": "source.mkv",
        },
        dest_fileitem=None,
        download_hash=None,
        media_source=None,
        media_id=None,
        episode_group=None,
    )
    deleted = []
    planned = []
    history_port = SimpleNamespace(
        get=lambda history_id: history,
        delete=lambda history_id: deleted.append(("history", history_id)),
    )
    chain = object.__new__(TransferChain)
    chain.transfer_execution_repository = repository
    chain.transfer_history_repository = history_port
    chain.obtain_images = lambda **_kwargs: None
    monkeypatch.setattr(
        "app.chain.transfer.retry.Path.exists",
        lambda _path: True,
    )
    monkeypatch.setattr(
        "app.chain.transfer.retry.MediaChain",
        lambda: SimpleNamespace(
            recognize_media=lambda **_kwargs: SimpleNamespace(title_year="Test Show")
        ),
    )
    monkeypatch.setattr(
        "app.chain.transfer.records.clear_transfer_failures",
        lambda *_args: None,
    )

    def fake_do_transfer(**kwargs):
        """
        记录显式身份重整是否重新进入整理准入。
        """
        planned.append(kwargs)
        return True, ""

    monkeypatch.setattr(chain, "do_transfer", fake_do_transfer)

    state, message = chain._re_transfer(
        logid=86,
        mtype=MediaType.TV,
        media_source=MediaSource.TMDB,
        media_id="286322",
    )

    assert state is True
    assert message == ""
    assert _DiscardCommand.calls == [
        (
            repository,
            {
                "task_id": "transfer-task-86",
                "history_id": 86,
            },
        )
    ]
    assert deleted == [("history", 86)]
    assert planned[0]["media_source"] == MediaSource.TMDB
    assert planned[0]["media_id"] == "286322"


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("regenerate", [False, True])
@pytest.mark.parametrize("errmsg,cleaned", [("媒体库存在同名文件，且质量更好", False), ("写入中断", True)])
def test_history_redo_keeps_refused_library_file(monkeypatch, durable, regenerate, errmsg, cleaned):
    """
    /redo 指定身份与通知中的重新生成计划都不得删除拒绝覆盖时已存在的媒体文件。
    """
    repository = _install_discard_port(monkeypatch)
    existing = {"storage": "local", "path": "/library/Test Show - S01E01.mkv", "type": "file"}
    history = TransferHistorySnapshot(
        id=87, status=False, errmsg=errmsg, transfer_task_id="transfer-task-87" if durable else None,
        src="/downloads/source.mkv", src_storage="local", dest_fileitem=existing,
        src_fileitem={"storage": "local", "path": "/downloads/source.mkv", "type": "file", "name": "source.mkv"},
        type=MediaType.TV.value, media_source=MediaSource.TMDB, media_id="286322",
    )
    deleted: list[str] = []
    planned: list[dict] = []
    chain = object.__new__(TransferChain)
    chain.transfer_execution_repository = repository
    chain.transfer_history_repository = SimpleNamespace(get=lambda _id: history, delete=lambda _id: None)
    chain.obtain_images = lambda **_kwargs: None
    storage = SimpleNamespace(
        get_file_item_strict=lambda **_kwargs: existing,
        delete_media_file=lambda item: deleted.append(item.path) or True,
        delete_file=lambda item: deleted.append(item.path) or True,
    )
    monkeypatch.setattr("app.chain.transfer.records.StorageChain", lambda: storage)
    monkeypatch.setattr("app.chain.transfer.retry.StorageChain", lambda: storage)
    monkeypatch.setattr("app.chain.transfer.records.clear_transfer_failures", lambda *_args: None)
    monkeypatch.setattr("app.chain.transfer.retry.Path.exists", lambda _path: True)
    monkeypatch.setattr("app.chain.transfer.retry.MediaChain", lambda: SimpleNamespace(
        recognize_media=lambda **_kwargs: SimpleNamespace(title_year="Test Show"),
    ))
    monkeypatch.setattr(chain, "do_transfer", lambda **kwargs: planned.append(kwargs) or (True, ""))
    identity = {} if regenerate else {"mtype": MediaType.TV, "media_source": MediaSource.TMDB, "media_id": "286322"}

    assert chain._re_transfer(logid=87, regenerate=regenerate, **identity) == (True, "")

    assert len(planned) == 1
    assert deleted == ([existing["path"]] if cleaned else [])


def test_durable_manual_cleanup_discards_task_and_removes_old_state(monkeypatch):
    """
    显式重整命中 FAILED durable 历史时应放弃任务并清理旧状态。
    """
    repository = _install_discard_port(monkeypatch)
    history = SimpleNamespace(
        id=82,
        transfer_task_id="transfer-task-82",
        transfer_settlement_revision=4,
        status=False,
        mode="copy",
        src="/downloads/source.mkv",
        src_storage="local",
        dest_fileitem={
            "storage": "local",
            "path": "/library/source.mkv",
            "type": "file",
        },
    )
    deleted = []
    cleared = []
    history_port = SimpleNamespace(delete=lambda history_id: deleted.append(
        ("history", history_id)
    ))
    monkeypatch.setattr(
        "app.chain.transfer.records.StorageChain",
        lambda: SimpleNamespace(
            get_file_item_strict=lambda **kwargs: FileItem(storage=kwargs["storage"], path=str(kwargs["path"])),
            delete_media_file=lambda fileitem: deleted.append(
                ("target", fileitem.path)
            ) or True,
        ),
    )
    monkeypatch.setattr(
        "app.chain.transfer.records.clear_transfer_failures",
        lambda *args: cleared.append(args),
    )
    chain = object.__new__(TransferChain)
    chain.transfer_execution_repository = repository

    state, message = chain._delete_manual_transfer_history(
        history=history,
        transfer_history_oper=history_port,
    )

    assert state is True
    assert message == ""
    assert _DiscardCommand.calls == [
        (
            repository,
            {
                "task_id": "transfer-task-82",
                "history_id": 82,
            },
        )
    ]
    assert deleted == [
        ("target", "/library/source.mkv"),
        ("history", 82),
    ]
    assert cleared == [("/downloads/source.mkv", "local")]


def test_durable_manual_cleanup_rejection_preserves_history_and_files(monkeypatch):
    """
    活动租约或状态并发变化被拒绝后不得删除目标、历史或失败计数。
    """
    repository = _install_discard_port(monkeypatch)
    _DiscardCommand.result = TransferFailureDiscardResult(
        discarded=False,
        state=TransferExecutionState.MANUAL_REVIEW,
        message="整理任务正在处理中或状态已变化，暂时无法放弃",
    )
    history = SimpleNamespace(
        id=85,
        transfer_task_id="transfer-task-85",
        transfer_settlement_revision=2,
        status=False,
        mode="copy",
        src="/downloads/source.mkv",
        src_storage="local",
        dest_fileitem={
            "storage": "local",
            "path": "/library/source.mkv",
            "type": "file",
        },
    )
    monkeypatch.setattr(
        "app.chain.transfer.records.StorageChain",
        lambda: (_ for _ in ()).throw(AssertionError("拒绝后不得删除目标")),
    )
    monkeypatch.setattr(
        "app.chain.transfer.records.clear_transfer_failures",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("拒绝后不得清理失败计数")
        ),
    )
    chain = object.__new__(TransferChain)
    chain.transfer_execution_repository = repository
    history_port = SimpleNamespace(
        delete=lambda _history_id: (_ for _ in ()).throw(
            AssertionError("拒绝后不得删除历史")
        )
    )

    state, message = chain._delete_manual_transfer_history(
        history=history,
        transfer_history_oper=history_port,
    )

    assert state is False
    assert message == "整理任务正在处理中或状态已变化，暂时无法放弃"


@pytest.fixture
def history_recovery_store():
    """
    构造可验证显式重整跨事务清理顺序的独立内存数据库。
    """
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[
        TransferPending.__table__, TransferHistory.__table__, TransferExecutionStep.__table__,
    ])
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.mark.parametrize("execution_state", ("failed", "retry_wait", "manual_review"))
@pytest.mark.parametrize("active_lease", (False, True))
def test_manual_replan_without_settlement_revision_obeys_current_lease(
        history_recovery_store, monkeypatch, execution_state, active_lease,
):
    """
    缺结算版本的旧任务可明确重整，活动租约必须保留全部历史和文件。
    """
    factory = history_recovery_store
    with factory() as session:
        history = TransferHistory(
            transfer_task_id="history-replan", src="/downloads/source.mkv",
            src_storage="local", status=False, mode="copy",
            dest_fileitem={"storage": "local", "path": "/library/source.mkv", "type": "file"},
        )
        session.add(history)
        session.flush()
        pending = TransferPending(
            task_id=history.transfer_task_id, storage="local", src_path=history.src,
            state="planned", planning_input={}, input_fingerprint="damaged",
            execution_state=execution_state, terminal_history_id=history.id,
            lease_owner="old-worker", lease_token="old-token",
            lease_expires_at=(
                "2099-01-01 00:00:00.000000" if active_lease else "2000-01-01 00:00:00.000000"
            ),
        )
        session.add(pending)
        session.flush()
        session.add(TransferExecutionStep(
            task_id=pending.task_id, operation_id="history-replan-step",
            checkpoint_fingerprint="damaged", ordinal=0, phase="transfer", kind="copy",
            state="manual_review", intent_version=1, intent_payload={},
            prepared_at="2000-01-01 00:00:00", updated_at="2000-01-01 00:00:00",
        ))
        session.commit()

    effects = []

    def remove_target(fileitem):
        """
        文件清理之前必须已提交放弃，且旧历史仍保留到目标清理完成。
        """
        with factory() as session:
            assert session.scalar(select(TransferPending)) is None
            assert session.scalar(select(TransferExecutionStep)) is None
            assert session.get(TransferHistory, history.id).transfer_task_id is None
        effects.append(("target", fileitem.path))
        return True

    def remove_history(history_id):
        """
        提交历史删除，使断言覆盖完整重整清理链。
        """
        with factory() as session:
            session.delete(session.get(TransferHistory, history_id))
            session.commit()
        effects.append(("history", history_id))

    monkeypatch.setattr("app.chain.transfer.records.StorageChain", lambda: SimpleNamespace(
        get_file_item_strict=lambda **kwargs: FileItem(storage=kwargs["storage"], path=str(kwargs["path"])), delete_media_file=remove_target,
    ))
    monkeypatch.setattr("app.chain.transfer.records.clear_transfer_failures", lambda *args: effects.append(args))
    chain = object.__new__(TransferChain)
    chain.transfer_execution_repository = TransactionalTransferExecutionRepository(factory)

    state, message = chain._delete_manual_transfer_history(
        history=history, transfer_history_oper=SimpleNamespace(delete=remove_history),
    )

    assert state is not active_lease
    with factory() as session:
        if active_lease:
            assert "正在处理中" in message
            assert effects == []
            assert session.scalar(select(TransferPending)).lease_token == "old-token"
            assert session.scalar(select(TransferExecutionStep)) is not None
            assert session.get(TransferHistory, history.id).transfer_task_id == "history-replan"
        else:
            assert message == ""
            assert effects == [
                ("target", "/library/source.mkv"), ("history", history.id),
                ("/downloads/source.mkv", "local"),
            ]
            assert session.scalar(select(TransferPending)) is None
            assert session.scalar(select(TransferExecutionStep)) is None
            assert session.get(TransferHistory, history.id) is None


def test_disabled_ai_button_does_not_request_scheduler(monkeypatch):
    """
    AI 未启用时，持久化历史的按钮不会静默执行普通重试。
    """
    repository = _install_retry_port(monkeypatch)
    history = SimpleNamespace(id=83, transfer_task_id="transfer-task-83")
    monkeypatch.setattr(
        "app.chain.transfer.retry.build_manual_redo_prompt",
        lambda _history: (_ for _ in ()).throw(
            AssertionError("durable 重试不得生成 Agent 破坏性提示词")
        ),
    )
    monkeypatch.setattr(
        "app.chain.transfer.retry.get_task_registry",
        lambda: (_ for _ in ()).throw(
            AssertionError("durable 重试不得提交 Agent 任务")
        ),
    )
    messages = []
    chain = object.__new__(TransferChain)
    chain.transfer_execution_repository = repository
    chain.transfer_history_repository = SimpleNamespace(
        get=lambda history_id: history
    )
    chain.runtime_config = SimpleNamespace(
        ai_agent_enable=False,
        history_url="/history",
    )
    chain.post_message = messages.append

    chain._take_over_transfer_history_by_ai(
        history_id=83,
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        userid="10001",
        username="tester",
    )

    assert len(messages) == 1
    assert "智能助手未启用" in messages[0].title
    assert _RetryCommand.calls == []


def test_durable_manual_review_rejection_does_not_fall_back_to_legacy(monkeypatch):
    """
    人工复核任务被拒绝后不得回退到旧识别和重整流程。
    """
    repository = _install_retry_port(monkeypatch)
    _RetryCommand.result = TransferRetryRequestResult(
        accepted=False,
        state=TransferExecutionState.MANUAL_REVIEW,
        retry_generation=1,
        message="这条整理任务需要先完成人工确认，再重试",
    )
    history = SimpleNamespace(
        id=84,
        transfer_task_id="transfer-task-84",
        src="/downloads/source.mkv",
    )
    monkeypatch.setattr(
        "app.chain.transfer.retry.Path.exists",
        lambda _path: (_ for _ in ()).throw(
            AssertionError("拒绝后不得回退旧流程")
        ),
    )
    chain = object.__new__(TransferChain)
    chain.transfer_execution_repository = repository
    chain.transfer_history_repository = SimpleNamespace(
        get=lambda history_id: history
    )

    state, message = chain._re_transfer(logid=84)

    assert state is False
    assert message == "这条整理任务需要先完成人工确认，再重试"
