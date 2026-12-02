"""
跨远端实例复制、中转目录边界及持久移动删除顺序。
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.transfer.execution import TransferExecutionState, TransferOperationObservationState
from app.application.transfer.workflow import TransferPlanCheckpoint, TransferPlanItem, TransferPlanningInput
from app.modules.filemanager.storages.local import LocalStorage
from app.modules.filemanager.transhandler import TransHandler
from app.schemas.exception import StorageQueryError
from app.schemas.file import FileItem
from tests.support.transfer.overwrite import _durable_runner
from tests.support.transfer.overwrite import repository_factory as repository_factory


@pytest.fixture
def remote_pair(tmp_path, monkeypatch):
    """
    用内存远端对象和真实本地中转文件模拟两个路径及文件 ID 相同的账号。
    """
    source = FileItem(storage="nas-home", path="/same.mkv", name="same.mkv", type="file",
                      size=12, fileid="identical-id")
    target_path = Path("/library/renamed.mkv")
    data = b"remote-video"
    state = SimpleNamespace(source=source, target=None, mode=None, operations=[], temporary=[], data=data)
    staging = tmp_path / "runtime-temp"
    staging.mkdir()
    protected = staging / "another-task.keep"
    protected.write_bytes(b"keep")
    original_setting = __import__("app.modules.filemanager.transhandler", fromlist=["get_runtime_setting"]).get_runtime_setting
    monkeypatch.setattr("app.modules.filemanager.transhandler.get_runtime_setting",
                        lambda key: staging if key == "TEMP_PATH" else original_setting(key))

    def source_query(path):
        """
        精确返回源账号文件，不因目标使用同一个 fileid 而混淆身份。
        """
        assert Path(path) == Path(source.path)
        return state.source

    def download(*, fileitem, path):
        """
        在宿主指定目录落地数据，并注入路径逃逸及内容变化故障。
        """
        assert fileitem.storage == "nas-home"
        state.operations.append("download")
        state.temporary.append(path)
        downloaded = path / "same.mkv"
        if state.mode == "outside":
            downloaded = tmp_path / "outside.keep"
        if state.mode == "symlink":
            external = tmp_path / "outside.keep"
            external.write_bytes(data)
            downloaded.symlink_to(external)
        else:
            downloaded.write_bytes(b"short" if state.mode == "short" else data)
        if state.mode == "source_changed":
            state.source = source.model_copy(update={"fileid": "replaced"})
        return downloaded

    def upload(folder, path, name):
        """
        记录实际上传字节，并可模拟成功响应丢失或远端索引未收敛。
        """
        assert folder.storage == "nas-backup"
        assert Path(path).read_bytes() == data
        assert name == target_path.name
        state.operations.append("upload")
        state.target = FileItem(storage="nas-backup", path=target_path.as_posix(), type="file",
                                name=name, size=len(data), fileid="identical-id")
        if state.mode == "lost_upload_response":
            return None
        if state.mode == "target_invisible":
            receipt = state.target
            state.target = None
            return receipt
        if state.mode == "wrong_target_account":
            state.target = state.target.model_copy(update={"storage": "nas-home"})
        if state.mode == "wrong_target_size":
            state.target = state.target.model_copy(update={"size": 1})
        return state.target

    def delete(fileitem):
        """
        删除前断言目标严格存在且大小完整，失败场景禁止走到该边界。
        """
        assert fileitem.storage == "nas-home"
        assert state.target is not None and state.target.storage == "nas-backup" and state.target.size == len(data)
        state.operations.append("delete-source")
        state.source = None
        return True

    source_oper = SimpleNamespace(schema="smb", get_item_strict=source_query, download=Mock(side_effect=download),
                                  delete=Mock(side_effect=delete))
    target_oper = SimpleNamespace(schema="smb", get_item_strict=Mock(side_effect=lambda _path: state.target),
        get_folder=Mock(side_effect=lambda path: FileItem(storage="nas-backup", path=Path(path).as_posix(), type="dir")),
        upload=Mock(side_effect=upload))
    return source, target_path, source_oper, target_oper, state, staging, protected


def _checkpoint(source, target, transfer_type):
    """
    生成可由真实 SQLite 步骤账本校验的跨账号叶操作检查点。
    """
    payload = source.model_dump(mode="json")
    return TransferPlanCheckpoint(planning_input=TransferPlanningInput(source_fileitem=payload),
        target_storage="nas-backup", root_target_path=target.parent.as_posix(), final_target_path=target.as_posix(),
        resolved_transfer_type=transfer_type,
        items=(TransferPlanItem(sequence=0, source_fileitem=payload, target_storage="nas-backup",
                                target_path=target.as_posix(), action="transfer"),))


@pytest.mark.parametrize("transfer_type", ["copy", "move"])
@pytest.mark.parametrize("durable", [False, True])
def test_cross_account_transfer_stages_privately_and_deletes_only_after_verified_target(
    remote_pair, repository_factory, transfer_type, durable,
):
    """
    同类型不同账号复用持久复制与删除步骤，重启后不重复上传或删除。
    """
    source, target, source_oper, target_oper, state, staging, protected = remote_pair
    checkpoint = _checkpoint(source, target, transfer_type)
    repository = repository_factory(checkpoint) if durable else None
    for _ in range(2 if durable else 1):
        item, error = TransHandler._TransHandler__execute_transfer_with_steps(
            step_runner=_durable_runner(repository, checkpoint) if durable else None,
            source_fileitem=source.model_dump(mode="json"), target_storage="nas-backup",
            source_oper=source_oper, target_oper=target_oper, target_file=target, transfer_type=transfer_type)
        assert error == ""
        assert item.storage == "nas-backup" and item.fileid == source.fileid
    assert state.operations == ["download", "upload"] + (["delete-source"] if transfer_type == "move" else [])
    assert state.source is None if transfer_type == "move" else state.source == source
    assert list(staging.iterdir()) == [protected]
    assert all(not path.exists() for path in state.temporary)


@pytest.mark.parametrize("mode", ["outside", "symlink", "short", "source_changed"])
def test_invalid_staging_result_never_uploads_or_removes_another_tasks_file(remote_pair, mode):
    """
    路径逃逸、符号链接、短文件及下载中换源均在上传前失败，仅清理自己的中转目录。
    """
    source, target, source_oper, target_oper, state, staging, protected = remote_pair
    state.mode = mode
    with pytest.raises((StorageQueryError, RuntimeError)):
        TransHandler._TransHandler__transfer_command(fileitem=source, target_storage="nas-backup",
            source_oper=source_oper, target_oper=target_oper, target_file=target, transfer_type="copy")
    target_oper.upload.assert_not_called()
    source_oper.delete.assert_not_called()
    assert list(staging.iterdir()) == [protected]
    if mode in {"outside", "symlink"}:
        assert (protected.parent.parent / "outside.keep").read_bytes() == state.data


@pytest.mark.parametrize("mode", ["lost_upload_response", "target_invisible", "wrong_target_account", "wrong_target_size"])
def test_uncertain_cross_account_upload_is_not_replayed_and_keeps_source(remote_pair, repository_factory, mode):
    """
    上传可能已落地时进入人工复核，不盲目重试，也不删除源账号文件。
    """
    source, target, source_oper, target_oper, state, staging, protected = remote_pair
    state.mode = mode
    checkpoint = _checkpoint(source, target, "move")
    repository = repository_factory(checkpoint)
    with pytest.raises(RuntimeError):
        TransHandler._TransHandler__execute_transfer_with_steps(
            step_runner=_durable_runner(repository, checkpoint), source_fileitem=source.model_dump(mode="json"),
            target_storage="nas-backup", source_oper=source_oper, target_oper=target_oper,
            target_file=target, transfer_type="move")
    assert repository.get_snapshot(task_id="safe-overwrite").state == TransferExecutionState.MANUAL_REVIEW
    assert state.source == source
    source_oper.delete.assert_not_called()
    assert target_oper.upload.call_count == 1
    assert list(staging.iterdir()) == [protected]


@pytest.mark.parametrize("transfer_type", ["link", "softlink", "reflink"])
def test_cross_account_links_are_rejected_without_storage_side_effects(remote_pair, transfer_type):
    """
    跨账号不能伪装为同盘链接，拒绝时不下载、不创建目标目录。
    """
    source, target, source_oper, target_oper, *_ = remote_pair
    item, error = TransHandler._TransHandler__transfer_command(fileitem=source, target_storage="nas-backup",
        source_oper=source_oper, target_oper=target_oper, target_file=target, transfer_type=transfer_type)
    assert item is None and "不支持" in error
    source_oper.download.assert_not_called()
    target_oper.get_folder.assert_not_called()


def test_u115_instance_copy_observation_keeps_intermediate_result_unknown():
    """
    115 新 ID 的盘内复制仍可能留下原名副本，最终路径不存在不能判定未执行。
    """
    item = FileItem(storage="drive-secondary", path="/incoming/source.mkv", type="file", size=12)
    source = SimpleNamespace(schema="u115", get_item_strict=lambda _path: item)
    target = SimpleNamespace(schema="u115", get_item_strict=lambda _path: None)
    observation = TransHandler._TransHandler__observe_transfer_operation(fileitem=item,
        target_storage="drive-secondary", source_oper=source, target_oper=target,
        target_file=Path("/library/renamed.mkv"), transfer_type="copy")
    assert observation.state == TransferOperationObservationState.UNKNOWN


def test_local_move_to_u115_instance_restores_old_rounded_receipt_before_strict_delete(tmp_path):
    """
    新 115 实例继续恢复旧秒传回执的舍入大小，严格核验真实目标后才删除本地源。
    """
    path = tmp_path / "source.mkv"
    path.write_bytes(b"x" * 1025)
    local = object.__new__(LocalStorage)
    source = local.get_item_strict(path)
    destination = Path("/library/renamed.mkv")
    target = FileItem(storage="cloud-secondary", path=destination.as_posix(), type="file",
                      size=1025, fileid="uploaded-file")
    receipt = target.model_copy(update={"size": 1024})
    state = []
    remote = SimpleNamespace(schema="u115",
        get_folder=lambda folder: FileItem(storage="cloud-secondary", path=folder.as_posix(), type="dir"),
        upload=lambda *_args: state.append("uploaded") or receipt,
        get_item_strict=lambda _path: target if state else None)

    def delete(fileitem):
        """
        确认适配器已经上传后才真正移除本地冻结文件。
        """
        assert state == ["uploaded"] and fileitem.path == path.as_posix()
        path.unlink()
        state.append("deleted")
        return True

    source_oper = SimpleNamespace(get_item_strict=local.get_item_strict, delete=delete)
    item, error = TransHandler._TransHandler__execute_transfer_with_steps(step_runner=None,
        source_fileitem=source.model_dump(mode="json"), target_storage="cloud-secondary", source_oper=source_oper,
        target_oper=remote, target_file=destination, transfer_type="move")
    assert item.storage == "cloud-secondary" and item.size == 1025 and error == ""
    assert receipt.size == 1024
    assert not path.exists() and state == ["uploaded", "deleted"]
