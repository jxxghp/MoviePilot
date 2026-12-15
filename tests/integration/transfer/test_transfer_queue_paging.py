"""
验证整理队列的分页、排序与结果数量。
"""

import asyncio
import inspect
import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.api.endpoints import transfer as transfer_endpoint
from app.application.transfer.jobs import JobManager
from app.application.transfer.workflow import (
    TransferPlanningInput,
    TransferQueue,
    TransferQueueService,
)
from app.db.adapters.transfer.admission import TransactionalTransferAdmissionRepository
from app.db.models.transferexecutionstep import TransferExecutionStep
from app.db.models.transferhistory import TransferHistory
from app.db.models.transferpending import TransferPending
from app.runtime.stop import runtime_stop_state
from app.schemas.file import FileItem
from app.schemas.transfer import TransferJob, TransferJobTask
from tests.support.transfer.jobs import make_task, make_transfer_chain


def _job(*paths: str) -> TransferJob:
    """
    构造只包含队列分页测试所需字段的整理作业。
    """
    return TransferJob(
        season=1,
        tasks=[
            TransferJobTask(
                fileitem=FileItem(
                    name=path.rsplit("/", 1)[-1],
                    path=path,
                    size=1,
                    storage="local",
                    type="file",
                    children=[
                        FileItem(
                            name="cloud-child.mkv",
                            path=f"{path}.child",
                            size=1,
                            storage="local",
                            type="file",
                        )
                    ],
                ),
                state="waiting",
            )
            for path in paths
        ],
    )


def test_job_manager_page_keeps_flat_order_and_only_projects_the_requested_window():
    """
    大队列分页必须保持任务顺序，并按窗口复制作业投影。
    """
    manager = JobManager()
    manager._job_view = {
        ("first", 1): _job("/downloads/first-1.mkv", "/downloads/first-2.mkv"),
        ("second", 1): _job(
            "/downloads/second-1.mkv",
            "/downloads/second-2.mkv",
            "/downloads/second-3.mkv",
        ),
    }

    first_page, total = manager.list_jobs_page(page=1, count=3)
    second_page, second_total = manager.list_jobs_page(page=2, count=3)

    assert total == second_total == 5
    assert [len(job.tasks or []) for job in first_page] == [2, 1]
    assert not hasattr(first_page[0].tasks[0].fileitem, "children")
    assert [task.fileitem.path for job in first_page for task in job.tasks or []] == [
        "/downloads/first-1.mkv",
        "/downloads/first-2.mkv",
        "/downloads/second-1.mkv",
    ]
    assert [task.fileitem.path for job in second_page for task in job.tasks or []] == [
        "/downloads/second-2.mkv",
        "/downloads/second-3.mkv",
    ]


@pytest.mark.parametrize("page,count", [(0, 1), (1, 0), (-1, 10)])
def test_job_manager_page_rejects_invalid_windows(page: int, count: int):
    """
    分页窗口不接受零或负数，避免异常切片产生隐性全量查询。
    """
    with pytest.raises(ValueError, match="队列分页参数必须为正数"):
        JobManager().list_jobs_page(page, count)


def test_transfer_queue_service_uses_bounded_projection_after_expiring_tasks():
    """
    应用服务先清理失活任务，再调用可选的受限投影依赖。
    """
    expire_tasks = Mock()
    list_tasks_page = Mock(return_value=([_job("/downloads/page.mkv")], 101))
    service = TransferQueueService(
        register_task=lambda _task: True,
        admit_task=lambda _task: None,
        enqueue=lambda _queue: None,
        before_enqueue=lambda _task: None,
        enqueue_failed=lambda _task, _error: None,
        remove_task=lambda _fileitem: None,
        list_tasks=lambda: [],
        expire_tasks=expire_tasks,
        list_tasks_page=list_tasks_page,
    )

    items, total = service.list_page(page=3, count=50)

    assert len(items) == 1
    assert total == 101
    expire_tasks.assert_called_once_with()
    list_tasks_page.assert_called_once_with(3, 50)


def test_queue_page_endpoint_exposes_bounded_projection_with_existing_transfer_auth(monkeypatch):
    """
    轻量队列端点必须复用整理模块的鉴权并转发分页窗口。
    """
    calls = []

    class StubTransferChain:
        """
        提供端点测试所需的受限队列查询替身。
        """

        def get_queue_tasks_page(self, page: int, count: int):
            """
            记录分页参数并返回最小合法快照。
            """
            calls.append((page, count))
            return ([], 7)

    monkeypatch.setattr(transfer_endpoint, "TransferChain", StubTransferChain)

    result = asyncio.run(
        transfer_endpoint.query_queue_page(
            _=object(),
            page=2,
            count=3,
        )
    )

    dependency = inspect.signature(transfer_endpoint.query_queue_page).parameters["_"].default.dependency
    user = SimpleNamespace(is_superuser=False, permissions={"manage": True, "features": {"manage.history": False}})
    with pytest.raises(HTTPException) as denied:
        asyncio.run(dependency(current_user=user))
    assert denied.value.status_code == 403
    assert calls == [(2, 3)]
    assert result.model_dump() == {
        "items": [],
        "total": 7,
        "pending_total": 0,
        "page": 2,
        "count": 3,
    }


def test_queue_page_endpoint_reports_unclaimed_durable_pending_total(monkeypatch):
    """
    轻量队列端点应透传数据库中尚未载入内存队列的待恢复任务总数。
    """

    class StubTransferChain:
        """
        返回带持久待恢复数量的队列快照替身。
        """

        def get_queue_tasks_page(self, page: int, count: int):
            """
            返回空内存页以模拟重启回放间隔期。
            """
            return ([], 2)

        def count_unclaimed_pending_tasks(self) -> int:
            """
            返回数据库中尚未认领的待整理任务数量。
            """
            return 9998

    monkeypatch.setattr(transfer_endpoint, "TransferChain", StubTransferChain)

    result = asyncio.run(
        transfer_endpoint.query_queue_page(
            _=object(),
            page=1,
            count=100,
        )
    )

    assert result.model_dump() == {
        "items": [],
        "total": 2,
        "pending_total": 9998,
        "page": 1,
        "count": 100,
    }


def test_clear_queue_endpoint_requires_manage_user_and_returns_summary(monkeypatch):
    """
    批量停止队列端点必须校验管理权限并返回已取消和停止中数量摘要。
    """

    class StubTransferChain:
        """
        记录批量清空调用的整理链替身。
        """

        def clear_queue(self) -> dict[str, int]:
            """
            返回模拟的批量取消摘要。
            """
            return {"cancelled": 42, "stopping": 1}

    monkeypatch.setattr(transfer_endpoint, "TransferChain", StubTransferChain)

    result = transfer_endpoint.clear_queue(_=object())

    dependency = inspect.signature(transfer_endpoint.clear_queue).parameters["_"].default.dependency
    user = SimpleNamespace(is_superuser=False, permissions={"manage": True, "features": {"manage.history": False}})
    with pytest.raises(HTTPException) as denied:
        dependency(current_user=user)
    assert denied.value.status_code == 403
    assert result.success is True
    assert "42" in (result.message or "")
    assert "1" in (result.message or "")
    assert result.data is not None
    assert result.data.model_dump() == {"cancelled": 42, "stopping": 1}


def _create_admission_repo(tmp_path):
    """
    创建隔离的 SQLite 持久准入仓储及会话工厂。
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'queue-cancel.db'}")
    TransferHistory.__table__.create(engine)
    TransferPending.__table__.create(engine)
    TransferExecutionStep.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    return engine, factory, TransactionalTransferAdmissionRepository(factory)


def _planning_input_for(path: str) -> TransferPlanningInput:
    """
    构造用于持久准入测试的最小规划输入。
    """
    return TransferPlanningInput(
        source_fileitem={
            "storage": "local",
            "path": path,
            "type": "file",
            "name": path.rsplit("/", 1)[-1],
        },
        meta=None,
        mediainfo=None,
    )


def _make_queue_chain(repository):
    """
    构造带有真实队列、锁与持久仓储、且不启动后台心跳线程的整理链测试实例。
    """
    chain = make_transfer_chain()
    chain._queue = queue.Queue()
    chain._worker_lifecycle_lock = threading.RLock()
    chain._active_tasks = 0
    chain._processed_num = 0
    chain._fail_num = 0
    chain._total_num = 0
    chain._progress = Mock()
    chain._transfer_admissions = repository
    chain._TransferChain__ensure_lease_heartbeat_owner = lambda: None
    return chain


def test_remove_from_queue_cancels_waiting_task_and_deletes_unstarted_pending(tmp_path):
    """
    取消单条排队中任务时，应删除其未开始持久化记录并让工作线程直接跳过。
    """
    engine, factory, repository = _create_admission_repo(tmp_path)
    try:
        chain = _make_queue_chain(repository)
        task = make_task(1)
        task.bind_planning_input(_planning_input_for(task.fileitem.path))

        assert chain.put_to_queue(task) is True
        assert chain.jobview.total() == 1

        chain.remove_from_queue(task.fileitem)

        assert chain.jobview.total() == 0
        with factory() as session:
            remaining = session.execute(select(TransferPending)).scalars().all()
            assert remaining == []

        queued_item = chain._queue.get_nowait()
        assert isinstance(queued_item, TransferQueue)
        assert chain._prepare_queue_task_for_execution(queued_item.task) is False
        assert chain._resident_tasks == {}
    finally:
        engine.dispose()


def test_clear_queue_cancels_memory_and_unclaimed_pending_while_preserving_manual_review(tmp_path):
    """
    批量停止队列应清空内存排队和未开始持久任务、向运行中任务发停止信号，并保留人工复核任务。
    """
    engine, factory, repository = _create_admission_repo(tmp_path)
    running_task = make_task(1)
    try:
        chain = _make_queue_chain(repository)

        waiting_task = make_task(2)
        waiting_task.bind_planning_input(_planning_input_for(waiting_task.fileitem.path))
        assert chain.put_to_queue(waiting_task) is True

        # 模拟重启后仍在数据库等待回放的未认领待整理任务。
        unclaimed = repository.admit(
            storage="local",
            src_path="/downloads/unclaimed-post-restart.flac",
            planning_input=_planning_input_for("/downloads/unclaimed-post-restart.flac"),
        )
        # 模拟已进入人工复核且带有外部步骤的任务，必须保留。
        review_admission = repository.admit(
            storage="local",
            src_path="/downloads/needs-review.flac",
            planning_input=_planning_input_for("/downloads/needs-review.flac"),
        )
        with factory() as session:
            review_row = session.execute(
                select(TransferPending).where(TransferPending.task_id == review_admission.task_id)
            ).scalar_one()
            review_row.execution_state = "manual_review"
            session.add(
                TransferExecutionStep(
                    task_id=review_admission.task_id,
                    operation_id="op-review-1",
                    checkpoint_fingerprint="fp-review",
                    ordinal=0,
                    phase="transfer",
                    kind="materialize_target",
                    state="manual_review",
                    attempt_count=1,
                    intent_version=1,
                    intent_payload={"target_path": "/media/needs-review.flac"},
                    prepared_at="2026-12-07 10:00:00",
                    updated_at="2026-12-07 10:00:00",
                )
            )
            session.commit()

        # 模拟一个正在执行线程中的运行任务。
        chain.jobview.add_task(running_task, state="running")
        chain.jobview.start_execution(running_task)
        chain._resident_tasks[chain._resident_task_key(running_task)] = running_task

        assert chain.count_unclaimed_pending_tasks() == 1
        assert unclaimed.task_id

        summary = chain.clear_queue()

        assert summary == {"cancelled": 2, "stopping": 1}
        assert chain._queue.empty() is True
        assert chain.jobview.total() == 1
        assert chain.count_unclaimed_pending_tasks() == 0
        assert runtime_stop_state.consume_transfer_stop(running_task.fileitem.path) is True
        with factory() as session:
            remaining = session.execute(select(TransferPending)).scalars().all()
            assert [row.task_id for row in remaining] == [review_admission.task_id]
    finally:
        runtime_stop_state.consume_transfer_stop(running_task.fileitem.path)
        engine.dispose()


def test_clear_queue_interrupts_in_flight_directory_transfer_loop(monkeypatch):
    """
    批量停止队列时递增取消世代，应立即中断正在收集或入队中的大目录整理请求。
    """
    chain = make_transfer_chain()
    first = make_task(1).fileitem
    second = make_task(2).fileitem
    parent = FileItem(storage="local", path="/downloads/huge-music/", type="dir", name="huge-music")
    visited = []

    def fake_get_trans_fileitems(_fileitem, predicate):
        """
        在收集第二个文件前模拟管理员触发批量停止队列。
        """
        visited.append(first.path)
        predicate(first, False)
        chain.clear_queue()
        visited.append(second.path)
        predicate(second, False)
        return [(first, False), (second, False)]

    monkeypatch.setattr(chain, "_TransferChain__get_trans_fileitems", fake_get_trans_fileitems)
    monkeypatch.setattr(
        "app.chain.transfer.workflow.get_configured_system_config",
        lambda: Mock(get=lambda _key: None),
    )

    state, message = chain.do_transfer(fileitem=parent, background=True, manual=True)

    assert state is False
    assert "已取消" in message
    assert visited == [first.path, second.path]


def test_job_manager_duplicate_index_is_released_when_a_cloud_task_is_removed():
    """
    批量云盘任务的 O(1) 去重索引不能阻止同一源文件后续重新入队。
    """
    manager = JobManager()
    task = make_task(1)

    assert manager.add_task(task) is True
    assert manager.add_task(make_task(1)) is False

    manager.remove_task(task.fileitem)

    assert manager.add_task(make_task(1)) is True
