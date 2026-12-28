"""
验证历史记录修改命令的参数传递和持久化边界。
"""

from copy import deepcopy
from pathlib import Path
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
from app.modules.filemanager.storages.local import LocalStorage
from app.runtime.event.contracts import validate_event_payload
from app.runtime.event.snapshot import snapshot_event_data
from app.schemas.file import FileItem
from app.schemas.system import StorageConf
from app.schemas.types import EventType, MediaSource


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
        "publish_history_deleted": Mock(),
        "clear_failures": Mock(),
    }
    return TransferHistoryMutationCommand(**dependencies), dependencies


def _history():
    """
    构造包含源和目标文件信息的整理历史快照。
    """
    return SimpleNamespace(
        id=7,
        title="Demo Movie",
        year="2024",
        type="电影",
        media_source=MediaSource.TMDB,
        media_id="157336",
        seasons=None,
        episodes=None,
        image="https://example.com/demo.jpg",
        src="/downloads/demo.mkv",
        src_storage="local",
        downloader="qBittorrent",
        download_hash="abc",
        src_fileitem={"path": "/downloads/demo.mkv"},
        dest="/media/demo.mkv",
        dest_storage="local",
        dest_fileitem={"path": "/media/demo.mkv"},
        mode="link",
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
    源文件删除失败时不修改数据库，但已进入删除步骤仍应发送历史删除事件。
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
    dependencies["publish_download_file_deleted"].assert_not_called()
    dependencies["publish_history_deleted"].assert_called_once_with({
        "history_id": 7,
        "title": "Demo Movie",
        "year": "2024",
        "type": "电影",
        "media_source": "themoviedb",
        "media_id": "157336",
        "seasons": None,
        "episodes": None,
        "image": "https://example.com/demo.jpg",
        "src": "/downloads/demo.mkv",
        "src_storage": "local",
        "src_fileitem": {"path": "/downloads/demo.mkv"},
        "dest": "/media/demo.mkv",
        "dest_storage": "local",
        "dest_fileitem": {"path": "/media/demo.mkv"},
        "downloader": "qBittorrent",
        "download_hash": "abc",
        "delete_source": True,
        "delete_destination": False,
        "source_status": "failed",
        "destination_status": "not_requested",
        "history_deleted": False,
    })


def test_transfer_delete_commits_before_event_and_retry_cleanup():
    """
    整理记录提交成功后才发送文件与历史删除事件并清理失败计数。
    """
    calls = []
    history = _history()
    history.dest_storage = "nas-media"
    command, dependencies = _transfer_command(history=history)
    dependencies["unit_of_work"].commit.side_effect = lambda: calls.append("commit")
    dependencies["publish_download_file_deleted"].side_effect = lambda _payload: calls.append("event")
    dependencies["clear_failures"].side_effect = lambda *_args: calls.append("clear")
    dependencies["publish_history_deleted"].side_effect = lambda _payload: calls.append("history_event")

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
    assert calls == ["commit", "event", "clear", "history_event"]
    payload = dependencies["publish_history_deleted"].call_args.args[0]
    assert payload == {
        "history_id": 7,
        "title": "Demo Movie",
        "year": "2024",
        "type": "电影",
        "media_source": "themoviedb",
        "media_id": "157336",
        "seasons": None,
        "episodes": None,
        "image": "https://example.com/demo.jpg",
        "src": "/downloads/demo.mkv",
        "src_storage": "local",
        "src_fileitem": {"path": "/downloads/demo.mkv"},
        "dest": "/media/demo.mkv",
        "dest_storage": "nas-media",
        "dest_fileitem": {"path": "/media/demo.mkv"},
        "downloader": "qBittorrent",
        "download_hash": "abc",
        "delete_source": True,
        "delete_destination": True,
        "source_status": "deleted",
        "destination_status": "deleted",
        "history_deleted": True,
    }
    assert type(payload["media_source"]) is str
    assert validate_event_payload(EventType.HistoryDeleted, payload) == ()


def test_transfer_delete_record_only_publishes_history_deleted_without_download_event():
    """
    只删记录时提交后发送历史删除事件，但不发送下载源文件删除事件。
    """
    calls = []
    history = _history()
    history.dest_storage = "nas-media"
    command, dependencies = _transfer_command(history=history)
    dependencies["unit_of_work"].commit.side_effect = lambda: calls.append("commit")
    dependencies["clear_failures"].side_effect = lambda *_args: calls.append("clear")
    dependencies["publish_history_deleted"].side_effect = lambda _payload: calls.append("history_event")

    result = command.delete(7, delete_source=False, delete_destination=False)

    assert result.success is True
    assert result.history == "deleted"
    assert result.source.status == "not_requested"
    assert result.destination.status == "not_requested"
    assert calls == ["commit", "clear", "history_event"]
    dependencies["delete_media_file"].assert_not_called()
    dependencies["download_repository"].stage_delete_file_by_fullpath.assert_not_called()
    dependencies["publish_download_file_deleted"].assert_not_called()
    payload = dependencies["publish_history_deleted"].call_args.args[0]
    assert payload == {
        "history_id": 7,
        "title": "Demo Movie",
        "year": "2024",
        "type": "电影",
        "media_source": "themoviedb",
        "media_id": "157336",
        "seasons": None,
        "episodes": None,
        "image": "https://example.com/demo.jpg",
        "src": "/downloads/demo.mkv",
        "src_storage": "local",
        "src_fileitem": {"path": "/downloads/demo.mkv"},
        "dest": "/media/demo.mkv",
        "dest_storage": "nas-media",
        "dest_fileitem": {"path": "/media/demo.mkv"},
        "downloader": "qBittorrent",
        "download_hash": "abc",
        "delete_source": False,
        "delete_destination": False,
        "source_status": "not_requested",
        "destination_status": "not_requested",
        "history_deleted": True,
    }
    assert validate_event_payload(EventType.HistoryDeleted, payload) == ()


def test_transfer_delete_missing_record_skips_history_deleted_event():
    """
    整理记录不存在时提前返回，不得提交事务或发送历史删除事件。
    """
    command, dependencies = _transfer_command(history=None)

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is False
    assert result.history == "not_found"
    assert result.source.status == "not_requested"
    assert result.destination.status == "not_requested"
    dependencies["unit_of_work"].commit.assert_not_called()
    dependencies["publish_download_file_deleted"].assert_not_called()
    dependencies["publish_history_deleted"].assert_not_called()
    dependencies["clear_failures"].assert_not_called()


def test_transfer_delete_durable_missing_revision_skips_history_deleted_event():
    """
    持久整理记录缺少结算版本而提前返回时，不得执行删除或发送历史删除事件。
    """
    history = _history()
    history.transfer_task_id = "task-durable"
    history.transfer_settlement_revision = None
    command, dependencies = _transfer_command(history=history)

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is False
    assert result.history == "retained"
    dependencies["delete_media_file"].assert_not_called()
    dependencies["repository"].stage_delete.assert_not_called()
    dependencies["unit_of_work"].commit.assert_not_called()
    dependencies["publish_download_file_deleted"].assert_not_called()
    dependencies["publish_history_deleted"].assert_not_called()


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
    history.dest_storage = storage
    history.src_fileitem["storage"] = storage
    history.src_fileitem["plugin"] = {"keep": [None, False, {"value": 1}]}
    history.dest_fileitem["storage"] = storage
    history.dest_fileitem["children"] = [{"storage": storage, "path": "/media/demo/sub.srt"}]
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
    history_payload = ports["publish_history_deleted"].call_args.args[0]
    expected_src_fileitem = deepcopy(before[0])
    expected_src_fileitem["storage"] = expected
    expected_dest_fileitem = deepcopy(before[1])
    expected_dest_fileitem["storage"] = expected
    expected_dest_fileitem["children"][0]["storage"] = expected
    assert history_payload["src_storage"] == expected
    assert history_payload["dest_storage"] == expected
    assert history_payload["src_fileitem"] == expected_src_fileitem
    assert history_payload["dest_fileitem"] == expected_dest_fileitem
    assert history_payload["source_status"] == ("already_missing" if already_missing else "deleted")
    assert history_payload["destination_status"] == ("already_missing" if already_missing else "deleted")
    assert history_payload["history_deleted"] is True
    assert validate_event_payload(EventType.HistoryDeleted, history_payload) == ()
    assert snapshot_event_data(EventType.HistoryDeleted, history_payload).valid is True
    # 嵌套字典与嵌套列表必须可写且与原历史冻结快照隔离。
    history_payload["src_fileitem"]["plugin"]["extra"] = "mutated"
    history_payload["src_fileitem"]["plugin"]["keep"].append("extra")
    history_payload["src_fileitem"]["plugin"]["keep"][2]["value"] = 2
    history_payload["dest_fileitem"]["children"].append({"path": "/media/demo/extra.srt"})
    history_payload["dest_fileitem"]["children"][0]["mutated"] = True
    assert (history.src_fileitem, history.dest_fileitem) == before
    assert StorageHelper().get_storage("smb").id == "nas-backup"


@pytest.mark.parametrize("delete_files", [False, True])
def test_transfer_delete_resolves_legacy_aliases_in_event_payload(monkeypatch, delete_files):
    """
    多存储实例下旧类型别名在事件载荷中替换为入口实例 ID，不随后续改序漂移且嵌套容器可写。
    """
    accounts = [
        StorageConf(id="nas-home", type="smb"),
        StorageConf(id="nas-backup", type="smb"),
        StorageConf(id="cloud-primary", type="u115"),
        StorageConf(id="cloud-secondary", type="u115"),
    ]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: list(accounts)))
    raw_src_fileitem = {
        "storage": "smb",
        "path": "/downloads/demo.mkv",
        "meta": {"tags": ["original"]},
    }
    raw_dest_fileitem = {
        "storage": "u115",
        "path": "/media/demo.mkv",
        "children": [{"storage": "u115", "path": "/media/demo.nfo"}],
    }
    before = deepcopy((raw_src_fileitem, raw_dest_fileitem))
    history = TransferHistorySnapshot(
        id=7,
        src="/downloads/demo.mkv",
        src_storage="smb",
        src_fileitem=raw_src_fileitem,
        dest="/media/demo.mkv",
        dest_storage="u115",
        dest_fileitem=raw_dest_fileitem,
        download_hash="abc",
        status=True,
    )
    command, ports = _transfer_command(history=history)

    def read(_history_id):
        """
        在入口固定快照后重排同类型存储实例顺序。
        """
        accounts[:] = [accounts[1], accounts[0], accounts[3], accounts[2]]
        return history

    ports["repository"].get.side_effect = read

    result = command.delete(7, delete_source=delete_files, delete_destination=delete_files)

    assert result.success is True
    payload = ports["publish_history_deleted"].call_args.args[0]
    assert payload["src_storage"] == "nas-home"
    assert payload["dest_storage"] == "cloud-primary"
    assert payload["src_fileitem"]["storage"] == "nas-home"
    assert payload["dest_fileitem"]["storage"] == "cloud-primary"
    assert payload["dest_fileitem"]["children"][0]["storage"] == "cloud-primary"
    payload["src_fileitem"]["meta"]["tags"].append("mutated")
    payload["src_fileitem"]["meta"]["flag"] = True
    payload["dest_fileitem"]["children"].append({"storage": "local", "path": "/tmp/a"})
    assert (history.src_fileitem, history.dest_fileitem) == before
    assert StorageHelper().get_storage("smb").id == "nas-backup"
    assert StorageHelper().get_storage("u115").id == "cloud-secondary"


def test_transfer_delete_keeps_invalid_fileitem_empty_in_event_without_blocking_record_delete():
    """
    历史中文件项缺失或结构无效时，事件对应字段保持 None 且不影响只删记录成功。
    """
    history = _history()
    history.src_fileitem = "invalid"
    history.dest_fileitem = ["not-a-dict"]
    command, dependencies = _transfer_command(history=history)

    result = command.delete(7, delete_source=False, delete_destination=False)

    assert result.success is True
    assert result.history == "deleted"
    event_payload = dependencies["publish_history_deleted"].call_args.args[0]
    assert event_payload["src_fileitem"] is None
    assert event_payload["dest_fileitem"] is None
    assert event_payload["history_deleted"] is True
    assert validate_event_payload(EventType.HistoryDeleted, event_payload) == ()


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
    dependencies["publish_history_deleted"].assert_not_called()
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
    dependencies["publish_history_deleted"].assert_not_called()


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
    dependencies["publish_history_deleted"].assert_not_called()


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
    dependencies["publish_history_deleted"].assert_called_once()


def test_transfer_destination_delete_failure_keeps_history_and_reports_step():
    """
    目标文件删除失败时必须保留历史，并向调用方报告失败步骤和发送历史删除事件。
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
    dependencies["publish_history_deleted"].assert_called_once_with({
        "history_id": 7,
        "title": "Demo Movie",
        "year": "2024",
        "type": "电影",
        "media_source": "themoviedb",
        "media_id": "157336",
        "seasons": None,
        "episodes": None,
        "image": "https://example.com/demo.jpg",
        "src": "/downloads/demo.mkv",
        "src_storage": "local",
        "src_fileitem": {"path": "/downloads/demo.mkv"},
        "dest": "/media/demo.mkv",
        "dest_storage": "local",
        "dest_fileitem": {"path": "/media/demo.mkv"},
        "downloader": "qBittorrent",
        "download_hash": "abc",
        "delete_source": False,
        "delete_destination": True,
        "source_status": "not_requested",
        "destination_status": "failed",
        "history_deleted": False,
    })


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("delete_source", [False, True])
def test_failed_history_without_destination_can_be_deleted(durable, delete_source):
    """
    识别失败未生成目标时，勾选目标清理仍可删除历史，并保留源文件删除的显式选择。
    """
    history = _history()
    history.status = False
    history.dest = history.dest_fileitem = None
    history.dest_storage = None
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
    dependencies["publish_history_deleted"].assert_called_once_with({
        "history_id": 7,
        "title": "Demo Movie",
        "year": "2024",
        "type": "电影",
        "media_source": "themoviedb",
        "media_id": "157336",
        "seasons": None,
        "episodes": None,
        "image": "https://example.com/demo.jpg",
        "src": "/downloads/demo.mkv",
        "src_storage": "local",
        "src_fileitem": {"path": "/downloads/demo.mkv"},
        "dest": None,
        "dest_storage": None,
        "dest_fileitem": None,
        "downloader": "qBittorrent",
        "download_hash": "abc",
        "delete_source": delete_source,
        "delete_destination": True,
        "source_status": "deleted" if delete_source else "not_requested",
        "destination_status": "already_missing",
        "history_deleted": True,
    })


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
    event_payload = dependencies["publish_history_deleted"].call_args.args[0]
    assert event_payload["destination_status"] == "failed"
    assert event_payload["dest_fileitem"] is None
    assert event_payload["history_deleted"] is False
    assert validate_event_payload(EventType.HistoryDeleted, event_payload) == ()


def test_transfer_delete_commits_completed_source_when_destination_fails():
    """
    一项文件已完成而另一项失败时，已完成源文件状态仍应提交并保留历史。
    """
    calls = []
    deleted_paths = []
    repository = Mock()
    repository.get.return_value = _history()
    unit_of_work = Mock()
    unit_of_work.commit.side_effect = lambda: calls.append("commit")
    publish_download = Mock(side_effect=lambda _payload: calls.append("download_event"))
    publish_history = Mock(side_effect=lambda _payload: calls.append("history_event"))

    def delete_media(item):
        """
        模拟源文件删除成功而目标文件删除失败。
        """
        deleted_paths.append(item.path)
        return item.path == "/downloads/demo.mkv"

    dependencies = {
        "repository": repository,
        "download_repository": Mock(),
        "transfer_execution_repository": Mock(),
        "unit_of_work": unit_of_work,
        "file_item_factory": lambda payload: SimpleNamespace(**payload),
        "file_exists": Mock(return_value=True),
        "delete_media_file": Mock(side_effect=delete_media),
        "publish_download_file_deleted": publish_download,
        "publish_history_deleted": publish_history,
        "clear_failures": Mock(),
    }
    command = TransferHistoryMutationCommand(**dependencies)

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is False
    assert result.destination.status == "failed"
    assert result.source.status == "deleted"
    assert result.history == "retained"
    assert deleted_paths == ["/downloads/demo.mkv", "/media/demo.mkv"]
    repository.stage_delete.assert_not_called()
    dependencies["download_repository"].stage_delete_file_by_fullpath.assert_called_once_with("/downloads/demo.mkv")
    dependencies["unit_of_work"].commit.assert_called_once_with()
    dependencies["publish_download_file_deleted"].assert_called_once()
    dependencies["clear_failures"].assert_not_called()
    assert calls == ["commit", "download_event", "history_event"]
    publish_history.assert_called_once_with({
        "history_id": 7,
        "title": "Demo Movie",
        "year": "2024",
        "type": "电影",
        "media_source": "themoviedb",
        "media_id": "157336",
        "seasons": None,
        "episodes": None,
        "image": "https://example.com/demo.jpg",
        "src": "/downloads/demo.mkv",
        "src_storage": "local",
        "src_fileitem": {"path": "/downloads/demo.mkv"},
        "dest": "/media/demo.mkv",
        "dest_storage": "local",
        "dest_fileitem": {"path": "/media/demo.mkv"},
        "downloader": "qBittorrent",
        "download_hash": "abc",
        "delete_source": True,
        "delete_destination": True,
        "source_status": "deleted",
        "destination_status": "failed",
        "history_deleted": False,
    })


@pytest.mark.parametrize("mode", ["link", "copy", "reflink"])
def test_transfer_delete_removes_source_before_destination_when_both_files_exist(mode):
    """
    源与目标各占一份目录项时先删源文件，再删目标文件，事件与提交顺序保持不变。
    """
    history = _history()
    history.mode = mode
    sequence = []
    repository = Mock()
    repository.get.return_value = history
    unit_of_work = Mock()
    unit_of_work.commit.side_effect = lambda: sequence.append(("commit", ""))
    publish_download = Mock(side_effect=lambda _payload: sequence.append(("download_event", "")))
    publish_history = Mock(side_effect=lambda _payload: sequence.append(("history_event", "")))
    clear_failures = Mock(side_effect=lambda *_args: sequence.append(("clear", "")))

    def check_exists(item):
        """
        记录存在性检查的先后顺序。
        """
        sequence.append(("exists", item.path))
        return True

    def delete_media(item):
        """
        记录文件删除的先后顺序。
        """
        sequence.append(("delete", item.path))
        return True

    command = TransferHistoryMutationCommand(
        repository=repository,
        download_repository=Mock(),
        transfer_execution_repository=Mock(),
        unit_of_work=unit_of_work,
        file_item_factory=lambda payload: SimpleNamespace(**payload),
        file_exists=check_exists,
        delete_media_file=delete_media,
        publish_download_file_deleted=publish_download,
        publish_history_deleted=publish_history,
        clear_failures=clear_failures,
    )

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is True
    assert result.source.status == "deleted"
    assert result.destination.status == "deleted"
    assert result.history == "deleted"
    assert sequence == [
        ("exists", "/downloads/demo.mkv"),
        ("delete", "/downloads/demo.mkv"),
        ("exists", "/media/demo.mkv"),
        ("delete", "/media/demo.mkv"),
        ("commit", ""),
        ("download_event", ""),
        ("clear", ""),
        ("history_event", ""),
    ]


@pytest.mark.parametrize("mode", ["softlink", "move", "rclone_move", None, ""])
def test_transfer_delete_removes_destination_before_source_for_softlink_move_or_empty_mode(mode):
    """
    软链接、移动或整理方式为空时保持先删目标再删源，事件与提交顺序不变。
    """
    history = _history()
    history.mode = mode
    sequence = []
    repository = Mock()
    repository.get.return_value = history
    unit_of_work = Mock()
    unit_of_work.commit.side_effect = lambda: sequence.append(("commit", ""))
    publish_download = Mock(side_effect=lambda _payload: sequence.append(("download_event", "")))
    publish_history = Mock(side_effect=lambda _payload: sequence.append(("history_event", "")))
    clear_failures = Mock(side_effect=lambda *_args: sequence.append(("clear", "")))

    def check_exists(item):
        """
        记录存在性检查的先后顺序。
        """
        sequence.append(("exists", item.path))
        return True

    def delete_media(item):
        """
        记录文件删除的先后顺序。
        """
        sequence.append(("delete", item.path))
        return True

    command = TransferHistoryMutationCommand(
        repository=repository,
        download_repository=Mock(),
        transfer_execution_repository=Mock(),
        unit_of_work=unit_of_work,
        file_item_factory=lambda payload: SimpleNamespace(**payload),
        file_exists=check_exists,
        delete_media_file=delete_media,
        publish_download_file_deleted=publish_download,
        publish_history_deleted=publish_history,
        clear_failures=clear_failures,
    )

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is True
    assert result.source.status == "deleted"
    assert result.destination.status == "deleted"
    assert result.history == "deleted"
    assert sequence == [
        ("exists", "/media/demo.mkv"),
        ("delete", "/media/demo.mkv"),
        ("exists", "/downloads/demo.mkv"),
        ("delete", "/downloads/demo.mkv"),
        ("commit", ""),
        ("download_event", ""),
        ("clear", ""),
        ("history_event", ""),
    ]


@pytest.mark.parametrize("mode", ["link", "softlink", None, ""])
def test_transfer_delete_preserves_failure_message_priority_regardless_of_order(mode):
    """
    源和目标文件均删除失败时，无论先删哪一步，概要消息仍优先返回源文件失败原因。
    """
    history = _history()
    history.mode = mode
    command, dependencies = _transfer_command(history=history, delete_result=False)

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is False
    assert result.source.status == "failed"
    assert result.destination.status == "failed"
    assert result.history == "retained"
    assert result.message == "/downloads/demo.mkv 删除失败"
    dependencies["unit_of_work"].commit.assert_not_called()
    dependencies["publish_download_file_deleted"].assert_not_called()
    dependencies["publish_history_deleted"].assert_called_once()


@pytest.mark.parametrize("mode", ["softlink", None, ""])
def test_transfer_delete_softlink_removes_symlink_before_source_using_real_files(tmp_path, mode):
    """
    软链接及整理方式为空的记录同时删源与目标时均须先删目标软链接再删源文件，避免留下断链。
    """
    src_file = tmp_path / "downloads" / "Movie" / "demo.mkv"
    dest_file = tmp_path / "library" / "Movie" / "demo.mkv"
    src_file.parent.mkdir(parents=True)
    dest_file.parent.mkdir(parents=True)
    src_file.write_bytes(b"video")
    dest_file.symlink_to(src_file)

    local_storage = LocalStorage()
    deleted_paths = []

    def check_exists(item: FileItem) -> bool:
        """
        复用本地存储基于 stat 的存在性查询，与 StorageChain.exists 语义一致。
        """
        return local_storage.get_item(Path(item.path)) is not None

    def delete_media(item: FileItem) -> bool:
        """
        记录删除顺序并调用本地存储真实删除文件。
        """
        deleted_paths.append(item.path)
        return local_storage.delete(item)

    history = TransferHistorySnapshot(
        id=7,
        src=src_file.as_posix(),
        src_storage="local",
        src_fileitem={"storage": "local", "path": src_file.as_posix(), "type": "file"},
        dest=dest_file.as_posix(),
        dest_storage="local",
        dest_fileitem={"storage": "local", "path": dest_file.as_posix(), "type": "file"},
        mode=mode,
        download_hash="abc",
        status=True,
    )
    repository = Mock()
    repository.get.return_value = history
    publish_download = Mock()
    publish_history = Mock()
    command = TransferHistoryMutationCommand(
        repository=repository,
        download_repository=Mock(),
        transfer_execution_repository=Mock(),
        unit_of_work=Mock(),
        file_item_factory=lambda payload: FileItem.model_validate(payload),
        file_exists=check_exists,
        delete_media_file=delete_media,
        publish_download_file_deleted=publish_download,
        publish_history_deleted=publish_history,
        clear_failures=Mock(),
    )

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is True
    assert result.source.status == "deleted"
    assert result.destination.status == "deleted"
    assert result.history == "deleted"
    assert deleted_paths == [dest_file.as_posix(), src_file.as_posix()]
    assert not dest_file.exists()
    assert not dest_file.is_symlink()
    assert not src_file.exists()
    publish_download.assert_called_once_with({"src": src_file.as_posix(), "hash": "abc"})
    publish_history.assert_called_once()
    payload = publish_history.call_args.args[0]
    assert payload["source_status"] == "deleted"
    assert payload["destination_status"] == "deleted"
    assert payload["history_deleted"] is True


def test_transfer_delete_hardlink_removes_source_before_destination_using_real_files(tmp_path):
    """
    硬链接整理同时删源与目标时先解除源文件链接再删目标文件，两端真实文件均应删除干净。
    """
    src_file = tmp_path / "downloads" / "Movie" / "demo.mkv"
    dest_file = tmp_path / "library" / "Movie" / "demo.mkv"
    src_file.parent.mkdir(parents=True)
    dest_file.parent.mkdir(parents=True)
    src_file.write_bytes(b"video")
    dest_file.hardlink_to(src_file)

    local_storage = LocalStorage()
    deleted_paths = []

    def check_exists(item: FileItem) -> bool:
        """
        复用本地存储存在性查询。
        """
        return local_storage.get_item(Path(item.path)) is not None

    def delete_media(item: FileItem) -> bool:
        """
        记录删除顺序并调用本地存储真实删除文件。
        """
        deleted_paths.append(item.path)
        return local_storage.delete(item)

    history = TransferHistorySnapshot(
        id=7,
        src=src_file.as_posix(),
        src_storage="local",
        src_fileitem={"storage": "local", "path": src_file.as_posix(), "type": "file"},
        dest=dest_file.as_posix(),
        dest_storage="local",
        dest_fileitem={"storage": "local", "path": dest_file.as_posix(), "type": "file"},
        mode="link",
        download_hash="abc",
        status=True,
    )
    repository = Mock()
    repository.get.return_value = history
    publish_history = Mock()
    command = TransferHistoryMutationCommand(
        repository=repository,
        download_repository=Mock(),
        transfer_execution_repository=Mock(),
        unit_of_work=Mock(),
        file_item_factory=lambda payload: FileItem.model_validate(payload),
        file_exists=check_exists,
        delete_media_file=delete_media,
        publish_download_file_deleted=Mock(),
        publish_history_deleted=publish_history,
        clear_failures=Mock(),
    )

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is True
    assert result.source.status == "deleted"
    assert result.destination.status == "deleted"
    assert result.history == "deleted"
    assert deleted_paths == [src_file.as_posix(), dest_file.as_posix()]
    assert not src_file.exists()
    assert not dest_file.exists()
    publish_history.assert_called_once()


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
        publish_history_deleted=dependencies["publish_history_deleted"],
        clear_failures=dependencies["clear_failures"],
    )

    result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is True
    assert result.source.status == "already_missing"
    assert result.destination.status == "already_missing"
    dependencies["delete_media_file"].assert_not_called()
    dependencies["publish_history_deleted"].assert_called_once_with({
        "history_id": 7,
        "title": "Demo Movie",
        "year": "2024",
        "type": "电影",
        "media_source": "themoviedb",
        "media_id": "157336",
        "seasons": None,
        "episodes": None,
        "image": "https://example.com/demo.jpg",
        "src": "/downloads/demo.mkv",
        "src_storage": "local",
        "src_fileitem": {"path": "/downloads/demo.mkv"},
        "dest": "/media/demo.mkv",
        "dest_storage": "local",
        "dest_fileitem": {"path": "/media/demo.mkv"},
        "downloader": "qBittorrent",
        "download_hash": "abc",
        "delete_source": True,
        "delete_destination": True,
        "source_status": "already_missing",
        "destination_status": "already_missing",
        "history_deleted": True,
    })


def test_transfer_delete_forwards_episode_identity_and_empty_optional_fields():
    """
    剧集身份、集数与下载器字段原样透传为纯字符串，未记录的旧行保持 None。
    """
    episode_history = TransferHistorySnapshot(
        id=8,
        title="Demo Show",
        year="2024",
        type="电视剧",
        media_source=MediaSource.TMDB,
        media_id="1399",
        seasons="S01",
        episodes="E01-E02",
        image="https://example.com/show.jpg",
        src="/downloads/show.s01e01-e02.mkv",
        src_storage="local",
        dest="/media/show.s01e01-e02.mkv",
        dest_storage="local",
        downloader="Transmission",
        download_hash="def",
        status=True,
    )
    command, dependencies = _transfer_command(history=episode_history)

    result = command.delete(8, delete_source=False, delete_destination=False)

    assert result.success is True
    payload = dependencies["publish_history_deleted"].call_args.args[0]
    assert payload["media_source"] == "themoviedb"
    assert type(payload["media_source"]) is str
    assert payload["media_id"] == "1399"
    assert payload["seasons"] == "S01"
    assert payload["episodes"] == "E01-E02"
    assert payload["downloader"] == "Transmission"
    assert validate_event_payload(EventType.HistoryDeleted, payload) == ()

    minimal_history = TransferHistorySnapshot(
        id=9,
        src="/downloads/legacy.mkv",
        src_storage="local",
        status=True,
    )
    minimal_command, minimal_dependencies = _transfer_command(history=minimal_history)

    minimal_result = minimal_command.delete(9, delete_source=False, delete_destination=False)

    assert minimal_result.success is True
    minimal_payload = minimal_dependencies["publish_history_deleted"].call_args.args[0]
    assert minimal_payload["media_source"] is None
    assert minimal_payload["media_id"] is None
    assert minimal_payload["episodes"] is None
    assert minimal_payload["downloader"] is None
    assert validate_event_payload(EventType.HistoryDeleted, minimal_payload) == ()
