"""
验证历史记录修改命令的参数传递和持久化边界。
"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.history import (
    DownloadHistoryMutationCommand,
    TransferHistoryMutationCommand,
)
from app.application.history.contracts import TransferHistorySnapshot
from app.application.storage import StorageHelper
from app.application.transfer.execution import (
    TransferExecutionState,
    TransferFailureDiscardResult,
)
from app.schemas.system import StorageConf


def _transfer_command(*, history=None, delete_result=True, commit_error=None):
    """
    构造可观察整理历史事务和外部副作用的命令。
    """
    repository = Mock()
    repository.get.return_value = history
    download_repository = Mock()
    transfer_execution_repository = Mock()
    unit_of_work = Mock()
    unit_of_work.commit.side_effect = commit_error
    dependencies = {
        "repository": repository,
        "download_repository": download_repository,
        "transfer_execution_repository": transfer_execution_repository,
        "unit_of_work": unit_of_work,
        "file_item_factory": lambda payload: SimpleNamespace(**payload),
        "delete_media_file": Mock(return_value=delete_result),
        "publish_download_file_deleted": Mock(),
        "clear_failures": Mock(),
    }
    return TransferHistoryMutationCommand(**dependencies), dependencies


def _history():
    """
    构造包含源和目标文件信息的整理历史快照。
    """
    return SimpleNamespace(
        id=7,
        src="/downloads/demo.mkv",
        src_storage="local",
        download_hash="abc",
        src_fileitem={"path": "/downloads/demo.mkv"},
        dest="/media/demo.mkv",
        dest_fileitem={"path": "/media/demo.mkv"},
        status=True,
        cleanup_status=None,
        transfer_task_id=None,
        transfer_settlement_revision=None,
    )


def test_download_history_delete_rolls_back_commit_failure():
    """
    下载历史提交失败时必须回滚请求级事务。
    """
    repository = Mock()
    unit_of_work = Mock()
    unit_of_work.commit.side_effect = RuntimeError("commit failed")
    command = DownloadHistoryMutationCommand(
        repository=repository,
        unit_of_work=unit_of_work,
    )

    with pytest.raises(RuntimeError, match="commit failed"):
        command.delete(8)

    repository.stage_delete_history.assert_called_once_with(8)
    unit_of_work.rollback.assert_called_once_with()


def test_transfer_source_delete_failure_keeps_database_unchanged():
    """
    源文件删除失败时不得删除历史或更新下载文件状态。
    """
    command, dependencies = _transfer_command(
        history=_history(),
        delete_result=False,
    )

    result = command.delete(7, delete_source=True)

    assert result.success is False
    assert result.message == "/downloads/demo.mkv 删除失败"
    assert result.source.status == "failed"
    assert result.destination.status == "not_requested"
    dependencies["repository"].stage_delete.assert_not_called()
    dependencies["download_repository"].stage_delete_file_by_fullpath.assert_not_called()
    dependencies["unit_of_work"].commit.assert_not_called()


def test_transfer_delete_commits_before_event_and_retry_cleanup():
    """
    整理记录提交成功后才发送文件删除事件并清理失败计数。
    """
    calls = []
    command, dependencies = _transfer_command(history=_history())
    dependencies["unit_of_work"].commit.side_effect = lambda: calls.append("commit")
    dependencies["publish_download_file_deleted"].side_effect = lambda _payload: calls.append("event")
    dependencies["clear_failures"].side_effect = lambda *_args: calls.append("clear")

    result = command.delete(
        7,
        delete_source=True,
        delete_destination=True,
    )

    assert result.success is True
    assert result.source.status == "deleted"
    assert result.destination.status == "deleted"
    dependencies["download_repository"].stage_delete_file_by_fullpath.assert_called_once_with("/downloads/demo.mkv")
    dependencies["repository"].stage_delete.assert_called_once_with(7)
    assert calls == ["commit", "event", "clear"]


@pytest.mark.parametrize("storage", ["local", "smb", "nas-home", "nas-backup"])
@pytest.mark.parametrize("already_missing", [False, True])
@pytest.mark.parametrize("frozen_json", [False, True])
def test_transfer_delete_freezes_both_accounts_and_partitions_download_file_keys(monkeypatch, storage, already_missing, frozen_json):
    """
    查历史期间改序不改变两端及下载 URI 归属，远端绝不标记同路径本地或兄弟账号。
    """
    accounts = [StorageConf(id="nas-home", type="smb"), StorageConf(id="nas-backup", type="smb")]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: list(accounts)))
    history = _history()
    history.src_storage = storage
    history.src_fileitem["storage"] = storage
    history.src_fileitem["plugin"] = {"keep": [None, False, {"value": 1}]}
    history.dest_fileitem["storage"] = storage
    before = deepcopy((history.src_fileitem, history.dest_fileitem))
    if frozen_json:
        history = TransferHistorySnapshot(**vars(history))
    expected = "nas-home" if storage == "smb" else storage
    command, ports = _transfer_command(history=history)

    def read(_history_id):
        """
        在入口快照和文件副作用之间重排配置。
        """
        accounts.reverse()
        return history

    def exists(item):
        """
        检查查询和旧插件配置索引均指向入口账号。
        """
        assert item.storage == expected
        assert StorageHelper().get_storage("smb").id == "nas-home"
        return not already_missing

    ports["repository"].get.side_effect = read
    command._file_exists = exists
    result = command.delete(7, delete_source=True, delete_destination=True)
    assert result.success
    assert result.source.status == result.destination.status == ("already_missing" if already_missing else "deleted")
    assert [call.args[0].storage for call in ports["delete_media_file"].call_args_list] == ([] if already_missing else [expected, expected])
    keys = [call.args[0] for call in ports["download_repository"].stage_delete_file_by_fullpath.call_args_list]
    expected_keys = [history.src] if storage == "local" else [f"{expected}:{history.src}"]
    if expected == "nas-home":
        expected_keys.append(f"smb:{history.src}")
    assert keys == expected_keys
    assert (history.src_fileitem, history.dest_fileitem) == before
    ports["publish_download_file_deleted"].assert_called_once_with({"src": history.src, "hash": history.download_hash})
    assert StorageHelper().get_storage("smb").id == "nas-backup"


def test_transfer_commit_failure_suppresses_event_and_retry_cleanup():
    """
    数据库提交失败时不得发布已删除事件或清除重试状态。
    """
    command, dependencies = _transfer_command(
        history=_history(),
        commit_error=RuntimeError("commit failed"),
    )

    with pytest.raises(RuntimeError, match="commit failed"):
        command.delete(7, delete_source=True)

    dependencies["unit_of_work"].rollback.assert_called_once_with()
    dependencies["publish_download_file_deleted"].assert_not_called()
    dependencies["clear_failures"].assert_not_called()


def test_transfer_truncate_uses_single_transaction():
    """
    清空整理历史只暂存一次并统一提交。
    """
    command, dependencies = _transfer_command()

    result = command.truncate()

    assert result.success is True
    assert result.message == "已清空旧整理记录，失败任务记录已保留"
    dependencies["repository"].stage_truncate.assert_called_once_with()
    dependencies["unit_of_work"].commit.assert_called_once_with()


def test_transfer_truncate_rolls_back_commit_failure():
    """
    清空旧整理历史提交失败时必须回滚请求级事务。
    """
    command, dependencies = _transfer_command(
        commit_error=RuntimeError("commit failed"),
    )

    with pytest.raises(RuntimeError, match="commit failed"):
        command.truncate()

    dependencies["repository"].stage_truncate.assert_called_once_with()
    dependencies["unit_of_work"].rollback.assert_called_once_with()


def test_transfer_cleanup_resolution_commits_and_clears_failure_state():
    """
    人工完成下载器清理后应在单一事务中关闭清理失败状态。
    """
    history = _history()
    history.cleanup_status = "failed"
    command, dependencies = _transfer_command(history=history)

    result = command.resolve_cleanup(7)

    assert result.success is True
    assert result.message == "已标记下载器任务为人工清理完成"
    dependencies["repository"].stage_update_cleanup_status.assert_called_once_with(
        7,
        "resolved",
        None,
    )
    dependencies["unit_of_work"].commit.assert_called_once_with()


def test_transfer_cleanup_resolution_is_idempotent():
    """
    重复确认已完成的下载器清理不得再次写库。
    """
    history = _history()
    history.cleanup_status = "resolved"
    command, dependencies = _transfer_command(history=history)

    result = command.resolve_cleanup(7)

    assert result.success is True
    assert result.message == "下载器清理状态已确认"
    dependencies["repository"].stage_update_cleanup_status.assert_not_called()
    dependencies["unit_of_work"].commit.assert_not_called()


@pytest.mark.parametrize("history, message", [
    (None, "整理记录不存在"),
    (_history(), "这条记录没有待确认的下载器清理失败"),
])
def test_transfer_cleanup_resolution_rejects_unclosable_history(history, message):
    """
    缺失记录或没有清理失败的记录应返回明确原因且不写库。
    """
    command, dependencies = _transfer_command(history=history)

    result = command.resolve_cleanup(7)

    assert result.success is False
    assert result.message == message
    dependencies["repository"].stage_update_cleanup_status.assert_not_called()
    dependencies["unit_of_work"].commit.assert_not_called()


def test_transfer_delete_rejects_nonfailed_durable_receipt_before_file_side_effects():
    """
    非 FAILED durable 回执不能被历史 API 连同文件一起删除。
    """
    history = _history()
    history.transfer_task_id = "task-durable"
    history.transfer_settlement_revision = 2
    command, dependencies = _transfer_command(history=history)
    dependencies["transfer_execution_repository"].discard_failed.return_value = TransferFailureDiscardResult(
        discarded=False,
        state=TransferExecutionState.MANUAL_REVIEW,
        message="这条整理任务需要先完成人工确认，再重试",
    )

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is False
    assert result.message == "这条整理任务需要先完成人工确认，再重试"
    assert result.history == "retained"
    dependencies["delete_media_file"].assert_not_called()
    dependencies["repository"].stage_delete.assert_not_called()
    dependencies["unit_of_work"].commit.assert_not_called()


def test_transfer_delete_discards_failed_durable_receipt_before_cleanup():
    """
    FAILED durable 回执应先放弃任务，再按普通历史执行文件和记录删除。
    """
    history = _history()
    history.transfer_task_id = "task-durable"
    history.transfer_settlement_revision = 3
    command, dependencies = _transfer_command(history=history)
    dependencies["transfer_execution_repository"].discard_failed.return_value = TransferFailureDiscardResult(
        discarded=True,
        state=TransferExecutionState.FAILED,
        message="已放弃这条失败的整理任务",
    )

    result = command.delete(7, delete_destination=True)

    assert result.success is True
    dependencies["transfer_execution_repository"].discard_failed.assert_called_once_with(
        task_id="task-durable",
        history_id=7,
        settlement_revision=3,
    )
    dependencies["delete_media_file"].assert_called_once()
    dependencies["repository"].stage_delete.assert_called_once_with(7)
    dependencies["unit_of_work"].commit.assert_called_once_with()


def test_transfer_destination_delete_failure_keeps_history_and_reports_step():
    """
    目标文件删除失败时必须保留历史，并向调用方报告失败步骤。
    """
    command, dependencies = _transfer_command(
        history=_history(),
        delete_result=False,
    )

    result = command.delete(7, delete_destination=True)

    assert result.success is False
    assert result.destination.status == "failed"
    assert result.history == "retained"
    assert result.source.status == "not_requested"
    dependencies["repository"].stage_delete.assert_not_called()
    dependencies["unit_of_work"].commit.assert_not_called()


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("delete_source", [False, True])
def test_failed_history_without_destination_can_be_deleted(durable, delete_source):
    """
    识别失败未生成目标时，勾选目标清理仍可删除历史，并保留源文件删除的显式选择。
    """
    history = _history()
    history.status = False
    history.dest = history.dest_fileitem = None
    if durable:
        history.transfer_task_id = "failed-task"
        history.transfer_settlement_revision = 1
    command, dependencies = _transfer_command(history=history)
    dependencies["transfer_execution_repository"].discard_failed.return_value = TransferFailureDiscardResult(
        discarded=True, state=TransferExecutionState.FAILED, message="已放弃这条失败的整理任务",
    )

    result = command.delete(7, delete_source=delete_source, delete_destination=True)

    assert result.success is True
    assert result.history == "deleted"
    assert result.destination.status == "already_missing"
    assert result.source.status == ("deleted" if delete_source else "not_requested")
    assert dependencies["delete_media_file"].call_count == int(delete_source)
    dependencies["repository"].stage_delete.assert_called_once_with(7)
    dependencies["unit_of_work"].commit.assert_called_once_with()
    dependencies["clear_failures"].assert_called_once_with(history.src, history.src_storage)
    assert dependencies["transfer_execution_repository"].discard_failed.call_count == int(durable)
    assert dependencies["publish_download_file_deleted"].call_count == int(delete_source)


@pytest.mark.parametrize("status,dest,payload", [
    (True, None, None),
    (False, "/media/demo.mkv", None),
    (False, None, "invalid"),
])
def test_destination_cleanup_keeps_history_when_target_evidence_is_incomplete(status, dest, payload):
    """
    成功记录或残缺目标证据不能被当成未生成目标，校验失败时继续保留历史。
    """
    history = _history()
    history.status, history.dest, history.dest_fileitem = status, dest, payload
    command, dependencies = _transfer_command(history=history)

    result = command.delete(7, delete_destination=True)

    assert result.success is False
    assert result.destination.status == "failed"
    assert result.history == "retained"
    dependencies["delete_media_file"].assert_not_called()
    dependencies["repository"].stage_delete.assert_not_called()
    dependencies["unit_of_work"].commit.assert_not_called()


def test_transfer_delete_commits_completed_source_when_destination_fails():
    """
    一项文件已完成而另一项失败时，已完成源文件状态仍应提交并保留历史。
    """
    repository = Mock()
    repository.get.return_value = _history()
    dependencies = {
        "repository": repository,
        "download_repository": Mock(),
        "transfer_execution_repository": Mock(),
        "unit_of_work": Mock(),
        "file_item_factory": lambda payload: SimpleNamespace(**payload),
        "file_exists": Mock(return_value=True),
        "delete_media_file": Mock(side_effect=[False, True]),
        "publish_download_file_deleted": Mock(),
        "clear_failures": Mock(),
    }
    command = TransferHistoryMutationCommand(**dependencies)

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is False
    assert result.destination.status == "failed"
    assert result.source.status == "deleted"
    assert result.history == "retained"
    repository.stage_delete.assert_not_called()
    dependencies["download_repository"].stage_delete_file_by_fullpath.assert_called_once_with("/downloads/demo.mkv")
    dependencies["unit_of_work"].commit.assert_called_once_with()
    dependencies["publish_download_file_deleted"].assert_called_once()
    dependencies["clear_failures"].assert_not_called()


def test_transfer_delete_treats_missing_requested_file_as_completed():
    """
    重试时已被前一次尝试删除的文件应跳过外部删除并允许清理历史。
    """
    command, dependencies = _transfer_command(history=_history())
    dependencies["delete_media_file"].reset_mock()
    dependencies["file_exists"] = Mock(return_value=False)
    command = TransferHistoryMutationCommand(
        repository=dependencies["repository"],
        download_repository=dependencies["download_repository"],
        transfer_execution_repository=dependencies["transfer_execution_repository"],
        unit_of_work=dependencies["unit_of_work"],
        file_item_factory=dependencies["file_item_factory"],
        file_exists=dependencies["file_exists"],
        delete_media_file=dependencies["delete_media_file"],
        publish_download_file_deleted=dependencies["publish_download_file_deleted"],
        clear_failures=dependencies["clear_failures"],
    )

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is True
    assert result.source.status == "already_missing"
    assert result.destination.status == "already_missing"
    dependencies["delete_media_file"].assert_not_called()
