"""
覆盖整理必须先完整落地新版本，失败及恢复时保留旧版本。
"""

import errno
import os
import shutil
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional
from unittest.mock import Mock

import pytest

from app.application.storage import StorageSnapshot
from app.application.transfer.execution import (
    TransferExecutionCommand,
    TransferExecutionLeaseLostError,
    TransferExecutionState,
    TransferStepResult,
    TransferStepState,
    build_transfer_overwrite_paths,
)
from app.application.transfer.workflow import (
    TRANSFER_PLAN_CHECKPOINT_CLASSIFICATION_VERSION,
    TRANSFER_PLAN_CHECKPOINT_VERSION,
    TransferPlanCheckpoint,
    TransferPlanItem,
    TransferPlanningInput,
)
from app.chain.transfer import execution as execution_module
from app.db.adapters.transfer.admission import TransactionalTransferAdmissionRepository
from app.db.adapters.transfer.execution import TransactionalTransferExecutionRepository
from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.modules.filemanager.module import FileManagerModule
from app.modules.filemanager.storages import alist as alist_module
from app.modules.filemanager.storages.alist import Alist
from app.modules.filemanager.storages.local import LocalStorage
from app.modules.filemanager.storages.u115 import U115Pan
from app.modules.filemanager.transhandler import TransHandler
from app.schemas.exception import StorageOperationUncertainError, StorageQueryError
from app.schemas.file import FileItem
from app.schemas.system import StorageConf
from app.schemas.types import MediaType
from tests.support.transfer.overwrite import _checkpoint, _durable_runner, _execute
from tests.support.transfer.overwrite import repository_factory as repository_factory


@pytest.fixture
def u115_filesystem(tmp_path, monkeypatch):
    """
    以临时文件系统回放 115 的原名复制、按 ID 改名、移动和删除接口。
    """
    local = object.__new__(LocalStorage)
    remote = object.__new__(U115Pan)
    identifiers = {}
    state = SimpleNamespace(copies=0, fail=None, renames=[], deletes=[])

    def query(path):
        """
        严格读取远端文件，使用 inode 模拟跨重命名保持不变的文件 ID。
        """
        path = Path(path)
        item = local.get_item_strict(path)
        if item is None:
            return None
        identifier = str(path.stat().st_ino)
        identifiers[int(identifier)] = path
        return item.model_copy(update={"storage": "u115", "fileid": identifier})

    def request(method, endpoint, **kwargs):
        """
        回放 API 副作用；失败可发生在复制之后、移动之前或删除阶段。
        """
        assert method == "POST"
        data = kwargs["data"]
        if endpoint == "/open/folder/add":
            directory = identifiers[int(data["pid"])] / data["file_name"]
            directory.mkdir()
            return {"state": True, "data": {"file_id": query(directory).fileid}}
        if endpoint == "/open/ufile/copy":
            assert kwargs["retry_limit"] == 0
            source = identifiers[data["file_id"]]
            destination = identifiers[data["pid"]] / source.name
            index = 0
            while destination.exists():
                index += 1
                destination = destination.with_name(f"{source.stem}({index}){source.suffix}")
            if source.is_dir():
                shutil.copytree(source, destination)
            else:
                shutil.copyfile(source, destination)
            state.copies += 1
            query(destination)
            return None if state.fail == "copy_response" else {"state": True}
        if endpoint == "/open/ufile/move":
            assert kwargs["retry_limit"] == 0
            if state.fail == "move":
                return {"state": False}
            source = identifiers[data["file_ids"]]
            destination = identifiers[data["to_cid"]] / source.name
            index = 0
            while destination.exists():
                index += 1
                destination = destination.with_name(f"{source.stem}({index}){source.suffix}")
            source.rename(destination)
            query(destination)
            return {"state": True}
        if endpoint == "/open/ufile/update":
            source = identifiers[data["file_id"]]
            state.renames.append(source)
            if state.fail == "rename":
                return {"state": False}
            destination = source.with_name(data["file_name"])
            assert not destination.exists()
            source.rename(destination)
            query(destination)
            return {"state": True}
        assert endpoint == "/open/ufile/delete"
        source = identifiers[data["file_ids"]]
        state.deletes.append(source)
        if state.fail == "delete":
            return {"state": False}
        if source.is_dir():
            source.rmdir()
        else:
            source.unlink()
        return {"state": True}

    monkeypatch.setattr(remote, "get_item_strict", query)
    monkeypatch.setattr(remote, "get_item", query)
    monkeypatch.setattr(remote, "get_folder", query)
    monkeypatch.setattr(remote, "list", lambda item: [query(path) for path in Path(item.path).iterdir()])
    monkeypatch.setattr(remote, "_request_api", request)
    return remote, state


@pytest.mark.parametrize("directory", [False, True])
def test_u115_native_copy_supports_files_and_directories(tmp_path, u115_filesystem, directory):
    """
    文件管理的文件和目录复制都应保留源，并准确返回新对象的 ID。
    """
    source = tmp_path / ("source" if directory else "source.mkv")
    if directory:
        source.mkdir()
        (source / "movie.mkv").write_bytes(b"movie")
    else:
        source.write_bytes(b"movie")
    destination = tmp_path / "library"
    destination.mkdir()
    remote, state = u115_filesystem
    original = remote.get_item_strict(source)
    result = remote.copy_item(original, destination, source.name)
    assert result.fileid != original.fileid
    assert result.type == original.type
    assert result.path.rstrip("/") == (destination / source.name).as_posix()
    assert state.copies == 1
    assert source.exists()
    assert not list(destination.glob("mp-*"))


def test_u115_native_move_renames_by_id_when_raw_name_already_exists(tmp_path, u115_filesystem):
    """
    移动接口生成编号临时名时，后续改名仍操作源 ID，不误改原名旧文件。
    """
    source = tmp_path / "source.mkv"
    source.write_bytes(b"new-version")
    destination = tmp_path / "library"
    destination.mkdir()
    existing = destination / source.name
    existing.write_bytes(b"old-version")
    remote, state = u115_filesystem
    original = remote.get_item_strict(source)
    result = remote.move_item(original, destination, "Movie.mkv")
    assert result.fileid == original.fileid
    assert existing.read_bytes() == b"old-version"
    assert (destination / "Movie.mkv").read_bytes() == b"new-version"
    assert not source.exists()
    assert state.copies == 0
    assert existing not in state.renames


@pytest.mark.parametrize("transfer_type", ["copy", "move"])
@pytest.mark.parametrize("mode", ["always", "latest", "never"])
@pytest.mark.parametrize("same_name", [False, True])
def test_u115_native_overwrite_preserves_existing_raw_name_and_copies_once(
        tmp_path, monkeypatch, repository_factory, u115_filesystem, transfer_type, mode, same_name,
):
    """
    盘内覆盖使用隔离副本，原名旧文件不被误改，重启重放不会生成编号副本。
    """
    target = tmp_path / "library" / "Movie.2026.mkv"
    source = tmp_path / "downloads" / (target.name if same_name else "source.mkv")
    source.parent.mkdir()
    target.parent.mkdir()
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    raw_existing = target.parent / source.name
    if not same_name:
        raw_existing.write_bytes(b"unrelated-file")
    remote, state = u115_filesystem
    item = remote.get_item_strict(source).model_dump(mode="json")
    checkpoint = replace(
        _checkpoint(source, target, transfer_type=transfer_type, mode=mode),
        planning_input=TransferPlanningInput(source_fileitem=item), target_storage="u115",
        items=(TransferPlanItem(sequence=0, source_fileitem=item, target_storage="u115", target_path=target.as_posix()),),
    )
    repository = repository_factory(checkpoint)
    handler = TransHandler()
    monkeypatch.setattr(handler, "_TransHandler__intercept_transfer", lambda **_kwargs: (True, ""))
    for _ in range(2):
        result = handler.execute_transfer_plan(
            checkpoint, meta=MetaBase("Movie.2026.mkv"),
            mediainfo=MediaInfo(type=MediaType.MOVIE, title="Movie", year="2026"),
            source_oper=remote, target_oper=remote, step_runner=_durable_runner(repository, checkpoint),
        )
        assert result.success is (mode != "never")
    if not same_name:
        assert raw_existing.read_bytes() == b"unrelated-file"
        assert raw_existing not in state.renames
    assert state.copies == (0 if mode == "never" else 1)
    assert target.read_bytes() == (b"old-version" if mode == "never" else b"new-version")
    assert source.exists() is (mode == "never" or transfer_type == "copy")
    assert not list(target.parent.glob("mp-*"))
    assert not list(target.parent.glob("*(*)*"))


@pytest.mark.parametrize("failure", ["copy_response", "move", "rename"])
def test_u115_partial_native_copy_is_isolated_instead_of_repeated(
        tmp_path, monkeypatch, repository_factory, u115_filesystem, failure,
):
    """
    复制已发生但改名或响应失败时，真实持久 runner 保留现场且禁止第二次复制。
    """
    source = tmp_path / "downloads" / "source.mkv"
    target = tmp_path / "library" / "Movie.2026.mkv"
    source.parent.mkdir()
    target.parent.mkdir()
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    remote, state = u115_filesystem
    state.fail = failure
    item = remote.get_item_strict(source).model_dump(mode="json")
    checkpoint = replace(
        _checkpoint(source, target), planning_input=TransferPlanningInput(source_fileitem=item),
        target_storage="u115",
        items=(TransferPlanItem(sequence=0, source_fileitem=item, target_storage="u115", target_path=target.as_posix()),),
    )
    repository = repository_factory(checkpoint)
    handler = TransHandler()
    monkeypatch.setattr(handler, "_TransHandler__intercept_transfer", lambda **_kwargs: (True, ""))
    for attempt in range(2):
        error = execution_module._TransferManualReviewRequired if attempt == 0 else TransferExecutionLeaseLostError
        with pytest.raises(error):
            handler.execute_transfer_plan(
                checkpoint, meta=MetaBase("Movie.2026.mkv"),
                mediainfo=MediaInfo(type=MediaType.MOVIE, title="Movie", year="2026"),
                source_oper=remote, target_oper=remote, step_runner=_durable_runner(repository, checkpoint),
            )
    assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.MANUAL_REVIEW
    assert state.copies == 1
    assert target.read_bytes() == b"old-version"
    assert source.read_bytes() == b"new-version"
    assert not state.deletes


@pytest.fixture
def openlist_filesystem(monkeypatch):
    """
    用临时文件和原名复制协议模拟 OpenList 接口，包括排队后的元数据延迟。
    """
    remote = object.__new__(Alist)
    state = SimpleNamespace(writes=[], partial_copy=None, failure=None)
    monkeypatch.setattr(remote, "get_conf", lambda: {"url": "http://openlist.test", "token": "token"})
    monkeypatch.setattr(alist_module, "time", Mock(wraps=time))

    def finish_copy(_seconds):
        """
        在等待期间模拟服务器完成之前排队的复制。
        """
        if state.partial_copy:
            source, target = state.partial_copy
            shutil.copyfile(source, target)
            state.partial_copy = None

    alist_module.time.sleep = finish_copy

    def request(url, *, json):
        """
        在真实临时文件上执行接口副作用，并按 OpenList 格式返回元数据。
        """
        endpoint = url.rsplit("/", 1)[1]
        if endpoint == "get":
            path = Path(json["path"])
            if not path.exists():
                return Mock(status_code=200, **{"json.return_value": {"code": 500, "message": "object not found"}})
            data = {
                "name": path.name, "is_dir": path.is_dir(), "size": path.stat().st_size, "thumb": "",
                "modified": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
            }
            return Mock(status_code=200, **{"json.return_value": {"code": 200, "data": data}})
        state.writes.append((endpoint, json))
        assert not json.get("overwrite")
        if endpoint == "mkdir":
            Path(json["path"]).mkdir()
        elif endpoint in ("copy", "move"):
            name, = json["names"]
            source = Path(json["src_dir"]) / name
            target = Path(json["dst_dir"]) / name
            if target.exists() or (endpoint == "move" and state.failure == "move_rejected"):
                return Mock(status_code=200, **{"json.return_value": {"code": 403, "message": "file exists"}})
            if endpoint == "move":
                source.rename(target)
            else:
                if state.failure == "copy_unconfirmed":
                    return None
                target.write_bytes(b"part")
                state.partial_copy = source, target
        elif endpoint == "rename":
            source = Path(json["path"])
            target = source.with_name(json["name"])
            assert not target.exists()
            if source.parent.name.startswith("mp-copy-"):
                assert source.read_bytes() == b"new-version"
            source.rename(target)
        else:
            assert endpoint == "remove"
            name, = json["names"]
            path = Path(json["dir"]) / name
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        return Mock(status_code=200, **{"json.return_value": {"code": 200, "data": None}})

    monkeypatch.setattr(alist_module, "RequestUtils", Mock(return_value=SimpleNamespace(post_res=request)))
    return remote, state


@pytest.mark.parametrize(
    ("mode", "transfer_type", "failure"),
    [
        ("always", "move", None),
        ("latest", "copy", None),
        ("latest", "move", None),
        ("always", "move", "move_rejected"),
        ("always", "move", "copy_unconfirmed"),
        ("always", "move", "copy_timeout"),
    ],
)
def test_openlist_overwrite_stages_same_name_before_touching_old_target(
        tmp_path, monkeypatch, repository_factory, openlist_filesystem, mode, transfer_type, failure,
):
    """
    同名覆盖先复制到独立目录，核验新副本后才改动旧目标，远端回执不明时不重新复制。
    """
    target = tmp_path / "library" / "Movie.2026.mkv"
    source = tmp_path / "downloads" / target.name
    source.parent.mkdir()
    target.parent.mkdir()
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    os.utime(target, (1, 1))
    remote, state = openlist_filesystem
    state.failure = failure
    if failure == "copy_timeout":
        monkeypatch.setattr(alist_module, "OPENLIST_PRIVATE_TRANSFER_TIMEOUT_SECONDS", 0)
    item = remote.get_item_strict(source).model_dump(mode="json")
    checkpoint = replace(
        _checkpoint(source, target, mode=mode, transfer_type=transfer_type),
        planning_input=TransferPlanningInput(source_fileitem=item), target_storage="alist",
        items=(TransferPlanItem(sequence=0, source_fileitem=item, target_storage="alist", target_path=target.as_posix()),),
    )
    repository = repository_factory(checkpoint)
    handler = TransHandler()
    monkeypatch.setattr(handler, "_TransHandler__intercept_transfer", lambda **_kwargs: (True, ""))

    def execute():
        """
        从冻结计划及真实步骤账本执行整理，每次调用新建执行器。
        """
        return handler.execute_transfer_plan(
            checkpoint, meta=MetaBase("Movie.2026.mkv"),
            mediainfo=MediaInfo(type=MediaType.MOVIE, title="Movie", year="2026"),
            source_oper=remote, target_oper=remote, step_runner=_durable_runner(repository, checkpoint),
        )

    if failure:
        with pytest.raises(execution_module._TransferManualReviewRequired) as error:
            execute()
        if failure in ("copy_unconfirmed", "copy_timeout"):
            assert isinstance(error.value.__cause__, StorageOperationUncertainError)
        assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.MANUAL_REVIEW
        with pytest.raises(TransferExecutionLeaseLostError):
            execute()
        assert target.read_bytes() == b"old-version"
        assert source.read_bytes() == b"new-version"
    else:
        assert execute().success
        assert execute().success
        assert target.read_bytes() == b"new-version"
        assert source.exists() is (transfer_type == "copy")

    mkdir, copy = state.writes[:2]
    workspace = Path(mkdir[1]["path"])
    assert mkdir[0] == "mkdir" and workspace.parent == target.parent
    assert copy == ("copy", {
        "src_dir": source.parent.as_posix(), "dst_dir": workspace.as_posix(),
        "names": [source.name], "overwrite": False,
    })
    operations = [operation for operation, _ in state.writes]
    assert operations.count("copy") == 1
    if not failure:
        assert operations[:7] == ["mkdir", "copy", "rename", "move", "remove", "rename", "rename"]
        assert state.writes[5][1]["path"] == target.as_posix()
    assert not list(target.parent.glob("mp-stage-*"))
    assert not list(target.parent.glob("mp-backup-*"))
    assert workspace.exists() is (failure in ("copy_unconfirmed", "copy_timeout"))


def test_openlist_copy_to_unused_name_keeps_direct_copy(tmp_path, openlist_filesystem):
    """
    目标目录内原名未占用时，仍用服务端复制及改名，不创建中转目录。
    """
    source = tmp_path / "source.mkv"
    source.write_bytes(b"new-version")
    dest_dir = tmp_path / "library"
    dest_dir.mkdir()
    remote, state = openlist_filesystem
    item = remote.copy_item(remote.get_item_strict(source), dest_dir, "Movie.mkv")

    assert item.path == (dest_dir / "Movie.mkv").as_posix()
    assert Path(item.path).read_bytes() == source.read_bytes()
    assert [operation for operation, _ in state.writes] == ["copy", "rename"]


@pytest.mark.parametrize("filename", ["美人余.S01E23.mkv", "Movie.MP4", "archive.tar.gz", "Movie"])
@pytest.mark.parametrize(
    "storage", ["u115", "115网盘Plus", "plugin-storage", "local", "alist", "alipan", "smb", "rclone"],
)
def test_overwrite_paths_preserve_storage_filename_contract(filename: str, storage: str) -> None:
    """
    本地临时名称保持隐藏且无扩展名，其他存储统一保留非空主文件名和目标扩展名。
    """
    arguments = {
        "source": {"storage": "local", "path": "/downloads/source.mkv"},
        "target_storage": storage, "target_path": f"/library/{filename}",
        "transfer_type": "copy",
    }
    paths = build_transfer_overwrite_paths(**arguments)
    assert paths == build_transfer_overwrite_paths(**arguments)
    assert len(set(paths)) == 2
    for path, kind in zip(paths, ("stage", "backup")):
        item = Path(path)
        assert item.parent == Path("/library")
        if storage == "local":
            assert item.name.startswith(f".mp-{kind}-")
            assert len(item.name) == len(f".mp-{kind}-") + 24
        else:
            assert item.name.startswith(f"mp-{kind}-")
            assert item.suffix == Path(filename).suffix


@pytest.mark.parametrize("storage", ["u115", "115网盘Plus", "plugin-storage"])
@pytest.mark.parametrize("transfer_type", ["copy", "move"])
@pytest.mark.parametrize("failed_rename", [None, "backup", "promote"])
def test_remote_overwrite_obeys_rename_protocol(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        storage: str, transfer_type: str, failed_rename: Optional[str],
) -> None:
    """
    在真实文件上回放按主文件名和扩展名解析的远端重命名协议，验证覆盖成功及失败时保留完整副本。
    """
    source = tmp_path / "download.mkv"
    target = tmp_path / "美人余.S01E23.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    local = object.__new__(LocalStorage)
    remote = object.__new__(U115Pan)
    identifiers: dict[int, Path] = {}
    operations: list[str] = []

    def query(path: Path) -> Optional[FileItem]:
        """
        用临时文件系统提供云盘路径、大小和稳定文件标识。
        """
        item = local.get_item_strict(path)
        if item is None:
            return None
        identifier = str(path.stat().st_ino)
        identifiers[int(identifier)] = path
        return item.model_copy(update={"storage": storage, "fileid": identifier})

    def upload(folder: FileItem, path: Path, name: str) -> Optional[FileItem]:
        """
        上传先写入完整暂存副本，期间旧目标必须仍然存在。
        """
        assert target.read_bytes() == b"old-version"
        destination = Path(folder.path) / name
        destination.write_bytes(path.read_bytes())
        operations.append("upload")
        return query(destination)

    def request(method: str, endpoint: str, *, data: dict) -> dict:
        """
        回放更新接口按最后一个点分割主名并保留原扩展名的行为。
        """
        assert method == "POST" and endpoint == "/open/ufile/update"
        current = identifiers[data["file_id"]]
        name = data["file_name"]
        basename = name.rsplit(".", 1)[0] if "." in name else name
        kind = "backup" if current == target else "promote"
        if not basename or kind == failed_rename:
            return {"state": False}
        assert source.exists()
        current.rename(current.with_name(basename + current.suffix))
        operations.append(kind)
        return {"state": True}

    monkeypatch.setattr(remote, "get_item_strict", query)
    monkeypatch.setattr(remote, "get_folder", query)
    monkeypatch.setattr(remote, "upload", upload)
    monkeypatch.setattr(remote, "_request_api", request)
    monkeypatch.setattr(remote, "delete", local.delete)
    source_item = local.get_item_strict(source).model_dump(mode="json")
    arguments = {
        "step_runner": _ImmediateStepRunner(), "source_fileitem": source_item,
        "target_storage": storage, "source_oper": local, "target_oper": remote,
        "target_file": target, "transfer_type": transfer_type,
    }
    execute = TransHandler._TransHandler__replace_target_with_steps
    if failed_rename:
        with pytest.raises(RuntimeError, match="重命名失败"):
            execute(**arguments)
        assert source.read_bytes() == b"new-version"
        old_copy = target if failed_rename == "backup" else next(tmp_path.glob("mp-backup-*"))
        assert old_copy.read_bytes() == b"old-version"
        assert next(tmp_path.glob("mp-stage-*")).read_bytes() == b"new-version"
    else:
        result, error = execute(**arguments)
        assert result.path == target.as_posix()
        assert not error
        assert target.read_bytes() == b"new-version"
        assert source.exists() is (transfer_type == "copy")
        assert operations == ["upload", "backup", "promote"]
        assert not list(tmp_path.glob("mp-*"))


class _ImmediateStepRunner:
    """
    直接执行步骤，保留测试可观察的持久操作顺序。
    """

    def __init__(self) -> None:
        """
        初始化操作记录。
        """
        self.kinds = []

    def run(self, *, phase, kind, payload, execute, observe):
        """
        记录意图并执行外部操作。
        """
        del phase, payload, observe
        self.kinds.append(kind)
        return execute()


@pytest.mark.parametrize("durable", [False, True])
def test_failed_overwrite_keeps_complete_old_target(tmp_path, monkeypatch, durable):
    """
    磁盘不足时不能提前删除已存在的完整媒体文件。
    """
    source = tmp_path / "download.mkv"
    target = tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")

    def disk_full(*_args, **_kwargs):
        """
        在真实本地复制边界模拟空间耗尽。
        """
        raise OSError(errno.ENOSPC, "No space left on device")

    # 同盘可能先克隆成功，模拟磁盘写满时两种写入方式都应失败。
    monkeypatch.setattr("app.modules.filemanager.storages.local.SystemUtils.reflink", disk_full)
    monkeypatch.setattr("app.modules.filemanager.storages.local.fsproxy.copy", disk_full)
    runner = _ImmediateStepRunner() if durable else None
    checkpoint = _checkpoint(source, target)
    if durable:
        with pytest.raises(RuntimeError):
            _execute(checkpoint, monkeypatch, runner)
    else:
        assert not _execute(checkpoint, monkeypatch, runner).success

    assert target.read_bytes() == b"old-version"
    assert source.read_bytes() == b"new-version"


@pytest.mark.parametrize("durable", [False, True])
def test_latest_keeps_other_versions_when_materialization_fails(tmp_path, monkeypatch, durable):
    """
    latest 模式只能在新目标完整落地以后清理其它版本。
    """
    source = tmp_path / "downloads" / "download.mkv"
    source.parent.mkdir()
    target = tmp_path / "Movie.2026.2160p.mkv"
    previous = tmp_path / "Movie.2026.1080p.mkv"
    source.write_bytes(b"new-version")
    previous.write_bytes(b"old-version")
    monkeypatch.setattr(LocalStorage, "copy", lambda *_args: False)
    runner = _ImmediateStepRunner() if durable else None
    checkpoint = _checkpoint(source, target, mode="latest")
    if durable:
        with pytest.raises(RuntimeError):
            _execute(checkpoint, monkeypatch, runner)
    else:
        assert not _execute(checkpoint, monkeypatch, runner).success

    assert previous.read_bytes() == b"old-version"


@pytest.mark.parametrize("transfer_type", ["copy", "move", "link", "softlink"])
@pytest.mark.parametrize("durable", [False, True])
def test_safe_overwrite_preserves_transfer_modes(tmp_path, monkeypatch, transfer_type, durable):
    """
    覆盖时保留复制、移动、硬链接和软链接各自的文件语义。
    """
    source = tmp_path / "download.mkv"
    target = tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    result = _execute(
        _checkpoint(source, target, transfer_type=transfer_type), monkeypatch,
        _ImmediateStepRunner() if durable else None,
    )

    assert result.success
    assert result.target_item.path == target.as_posix()
    assert target.read_bytes() == b"new-version"
    assert source.exists() is (transfer_type != "move")
    if transfer_type == "link":
        assert source.samefile(target)
    assert target.is_symlink() is (transfer_type == "softlink")


@pytest.mark.parametrize(
    "schema_version,can_rename_move,durable,fail_first_move,expected_operations",
    [
        (TRANSFER_PLAN_CHECKPOINT_VERSION, True, True, False, ["rename", "move", "delete"]),
        (TRANSFER_PLAN_CHECKPOINT_VERSION, True, False, False, ["rename", "move", "delete"]),
        (
            TRANSFER_PLAN_CHECKPOINT_VERSION,
            True,
            False,
            True,
            ["rename", "move_failed"],
        ),
        (
            TRANSFER_PLAN_CHECKPOINT_VERSION,
            False,
            True,
            False,
            ["copy", "rename", "rename", "delete", "delete"],
        ),
        (
            TRANSFER_PLAN_CHECKPOINT_CLASSIFICATION_VERSION,
            True,
            True,
            False,
            ["copy", "rename", "rename", "delete", "delete"],
        ),
    ],
)
@pytest.mark.parametrize("storage_reference", ["smb", "nas-primary"])
def test_smb_overwrite_uses_same_share_rename_and_preserves_legacy_steps(
        tmp_path, monkeypatch, repository_factory, schema_version,
        can_rename_move, durable, fail_first_move, expected_operations, storage_reference,
):
    """
    新版同共享 move 先备份再原生改名，失败保留源与备份，旧检查点仍沿用原步骤身份。
    """
    source = tmp_path / "downloads" / "source.mkv"
    target = tmp_path / "library" / "Movie.2026.mkv"
    source.parent.mkdir()
    target.parent.mkdir()
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    file_ids = {source.as_posix(): "source-id", target.as_posix(): "old-target-id"}
    operations: list[str] = []
    move_failures = int(fail_first_move)

    def query(path):
        """
        返回带稳定文件标识的 SMB 模拟文件项。
        """
        path = Path(path)
        fileid = file_ids.get(path.as_posix())
        if fileid is None:
            return None
        return FileItem(
            storage=storage_reference, path=path.as_posix(), name=path.name, basename=path.stem,
            type="file", size=path.stat().st_size, extension=path.suffix.lstrip("."),
            modify_time=100, fileid=fileid,
        )

    def move(fileitem, directory, name):
        """
        模拟同共享服务端改名，并保留原文件标识。
        """
        nonlocal move_failures
        if move_failures:
            move_failures -= 1
            operations.append("move_failed")
            return False
        origin = Path(fileitem.path)
        destination = directory / name
        origin.rename(destination)
        file_ids[destination.as_posix()] = file_ids.pop(origin.as_posix())
        operations.append("move")
        return True

    def copy(fileitem, directory, name):
        """
        模拟存储内复制，保留源并为新副本分配独立标识。
        """
        origin = Path(fileitem.path)
        destination = directory / name
        destination.write_bytes(origin.read_bytes())
        file_ids[destination.as_posix()] = "staged-copy-id"
        operations.append("copy")
        return True

    def rename(fileitem, name):
        """
        模拟存储内重命名并跟随路径更新文件标识。
        """
        origin = Path(fileitem.path)
        destination = origin.with_name(name)
        origin.rename(destination)
        file_ids[destination.as_posix()] = file_ids.pop(origin.as_posix())
        operations.append("rename")
        return True

    def delete(fileitem):
        """
        删除已严格核对的 SMB 模拟文件。
        """
        path = Path(fileitem.path)
        path.unlink()
        del file_ids[path.as_posix()]
        operations.append("delete")
        return True

    storage = SimpleNamespace(
        get_item_strict=query,
        get_item=query,
        get_folder=lambda path: FileItem(storage=storage_reference, type="dir", path=Path(path).as_posix()),
        is_support_transtype=lambda _transfer_type: True,
        move=move,
        copy=copy,
        rename=rename,
        delete=delete,
        supports_rename_move=lambda _source, _target: can_rename_move,
    )
    source_item = query(source).model_dump(mode="json")
    checkpoint = replace(
        _checkpoint(source, target, transfer_type="move"),
        planning_input=TransferPlanningInput(source_fileitem=source_item, options=(
            {"_storage_identity": StorageSnapshot([StorageConf(id=storage_reference, type="smb")]).to_payload()}
            if storage_reference != "smb" else {}
        )),
        target_storage=storage_reference,
        items=(TransferPlanItem(
            sequence=0, source_fileitem=source_item,
            target_storage=storage_reference, target_path=target.as_posix(),
        ),),
        schema_version=schema_version,
    )
    repository = repository_factory(checkpoint) if durable else None
    handler = TransHandler()
    monkeypatch.setattr(handler, "_TransHandler__intercept_transfer", lambda **_kwargs: (True, ""))

    if fail_first_move:
        result = handler.execute_transfer_plan(
            checkpoint,
            meta=MetaBase("Movie.2026.mkv"),
            mediainfo=MediaInfo(type=MediaType.MOVIE, title="Movie", year="2026"),
            source_oper=storage,
            target_oper=storage,
        )
        assert not result.success
        assert source.read_bytes() == b"new-version"
        assert not target.exists()
        assert next(target.parent.glob("mp-backup-*")).read_bytes() == b"old-version"
        attempts = 0
    else:
        attempts = 2 if durable else 1
    for _ in range(attempts):
        result = handler.execute_transfer_plan(
            checkpoint,
            meta=MetaBase("Movie.2026.mkv"),
            mediainfo=MediaInfo(type=MediaType.MOVIE, title="Movie", year="2026"),
            source_oper=storage,
            target_oper=storage,
            step_runner=_durable_runner(repository, checkpoint) if durable else None,
        )
        assert result.success

    if fail_first_move:
        assert not result.success
        assert source.read_bytes() == b"new-version"
        assert not target.exists()
        assert next(target.parent.glob("mp-backup-*")).read_bytes() == b"old-version"
    else:
        assert target.read_bytes() == b"new-version"
        assert not source.exists()
        assert not list(target.parent.glob("mp-*"))
    assert operations == expected_operations


@pytest.mark.parametrize("mode", ["never", "size", "always", "latest"])
@pytest.mark.parametrize("relative", [False, True])
@pytest.mark.parametrize("durable", [False, True])
def test_softlink_transfer_repairs_dangling_target_after_source_move(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        repository_factory: Callable[[TransferPlanCheckpoint], TransactionalTransferExecutionRepository],
        mode: str,
        relative: bool,
        durable: bool,
) -> None:
    """
    下载文件移入存档目录后，重新整理应将悬空链接原子替换为指向新位置的链接。
    """
    original = tmp_path / "downloads" / "download.mkv"
    source = tmp_path / "archive" / original.name
    target = tmp_path / "library" / "Movie.2026.mkv"
    for directory in (original.parent, source.parent, target.parent):
        directory.mkdir()
    original.write_bytes(b"archived-movie")
    link_path = Path(os.path.relpath(original, target.parent)) if relative else original
    target.symlink_to(link_path)
    original.rename(source)
    assert target.is_symlink() and not target.exists()
    checkpoint = _checkpoint(source, target, transfer_type="softlink", mode=mode)
    runner = _durable_runner(repository_factory(checkpoint), checkpoint) if durable else None

    result = _execute(checkpoint, monkeypatch, runner)

    assert result.success
    assert result.target_item.path == target.as_posix()
    assert target.is_symlink()
    assert target.resolve() == source.resolve()
    assert target.read_bytes() == source.read_bytes() == b"archived-movie"
    assert not list(target.parent.glob(".mp-*"))


@pytest.mark.parametrize("mode", ["never", "size"])
@pytest.mark.parametrize("relative", [False, True])
def test_valid_softlink_obeys_overwrite_policy(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, relative: bool,
) -> None:
    """
    有效的绝对或相对链接仍按覆盖策略处理，不能因相对路径被误判而替换。
    """
    original, source = tmp_path / "original.mkv", tmp_path / "new.mkv"
    target = tmp_path / "library" / "Movie.2026.mkv"
    target.parent.mkdir()
    original.write_bytes(b"complete-old-version")
    source.write_bytes(b"new")
    link_path = Path(os.path.relpath(original, target.parent)) if relative else original
    target.symlink_to(link_path)

    result = _execute(
        _checkpoint(source, target, transfer_type="softlink", mode=mode), monkeypatch, None,
    )

    assert not result.success
    assert result.overwrite_skipped
    assert target.readlink() == link_path
    assert target.read_bytes() == original.read_bytes() == b"complete-old-version"
    assert source.read_bytes() == b"new"
    assert not list(target.parent.glob(".mp-*"))


@pytest.mark.parametrize("durable", [False, True])
def test_dangling_softlink_repair_accepts_source_without_size_or_identity(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        repository_factory: Callable[[TransferPlanCheckpoint], TransactionalTransferExecutionRepository],
        durable: bool,
) -> None:
    """
    旧源快照缺少大小和文件身份时，仍可按既有软链接语义修复悬空目标。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"movie")
    target.symlink_to(tmp_path / "missing.mkv")
    checkpoint = _checkpoint(source, target, transfer_type="softlink", mode="never")
    source_payload = {"storage": "local", "path": source.as_posix(), "type": "file"}
    checkpoint = replace(
        checkpoint,
        planning_input=replace(checkpoint.planning_input, source_fileitem=source_payload),
        items=(replace(checkpoint.items[0], source_fileitem=source_payload),),
    )
    runner = _durable_runner(repository_factory(checkpoint), checkpoint) if durable else None

    result = _execute(checkpoint, monkeypatch, runner)

    assert result.success
    assert target.is_symlink()
    assert target.resolve() == source.resolve()
    assert source.read_bytes() == target.read_bytes() == b"movie"
    assert not list(tmp_path.glob(".*.mp"))


@pytest.mark.parametrize("durable", [False, True])
def test_failed_softlink_repair_preserves_dangling_target(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        repository_factory: Callable[[TransferPlanCheckpoint], TransactionalTransferExecutionRepository],
        durable: bool,
) -> None:
    """
    新链接暂存失败时保留源文件和原悬空链接，便于再次重试。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"movie")
    original_link = tmp_path / "missing.mkv"
    target.symlink_to(original_link)
    checkpoint = _checkpoint(source, target, transfer_type="softlink", mode="never")
    runner = _durable_runner(repository_factory(checkpoint), checkpoint) if durable else None
    monkeypatch.setattr(LocalStorage, "softlink", lambda *_args: False)

    if durable:
        with pytest.raises(RuntimeError):
            _execute(checkpoint, monkeypatch, runner)
    else:
        assert not _execute(checkpoint, monkeypatch, runner).success

    assert source.read_bytes() == b"movie"
    assert target.is_symlink() and not target.exists()
    assert target.readlink() == original_link
    assert not list(tmp_path.glob(".mp-*"))


@pytest.mark.parametrize("after_promotion", [False, True])
def test_dangling_softlink_repair_recovers_promotion_with_real_step_ledger(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        repository_factory: Callable[[TransferPlanCheckpoint], TransactionalTransferExecutionRepository],
        after_promotion: bool,
) -> None:
    """
    替换悬空链接时在原子替换前后中断，持久步骤应按目标状态恢复并避免重复已完成操作。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"movie")
    target.symlink_to(tmp_path / "missing.mkv")
    checkpoint = _checkpoint(source, target, transfer_type="softlink", mode="never")
    repository = repository_factory(checkpoint)
    real_replace = os.replace
    softlink = Mock(wraps=LocalStorage.softlink)
    monkeypatch.setattr(LocalStorage, "softlink", lambda self, *args: softlink(self, *args))
    stopped = False

    class ProcessStopped(BaseException):
        """
        在提升步骤记成功之前模拟进程退出。
        """

    def replace_link(staged: Path, destination: Path) -> None:
        """
        仅在首次替换之前或之后中断，恢复时允许真实替换。
        """
        nonlocal stopped
        if stopped:
            return real_replace(staged, destination)
        stopped = True
        if after_promotion:
            real_replace(staged, destination)
        raise ProcessStopped()

    monkeypatch.setattr("app.modules.filemanager.storages.local.os.replace", replace_link)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    assert target.is_symlink()
    assert target.exists() is after_promotion

    result = _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))

    assert result.success
    assert target.is_symlink()
    assert target.resolve() == source.resolve()
    assert source.read_bytes() == target.read_bytes() == b"movie"
    assert softlink.call_count == (1 if after_promotion else 2)
    assert not list(tmp_path.glob(".mp-*"))
    assert not list(tmp_path.glob(".*.mp"))


@pytest.mark.parametrize("legacy_state", ["started", "failed"])
def test_dangling_softlink_repair_replays_legacy_missing_target_decision(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        repository_factory: Callable[[TransferPlanCheckpoint], TransactionalTransferExecutionRepository],
        legacy_state: str,
) -> None:
    """
    升级前已持久化目标不存在判定的旧任务，恢复原落地步骤时也应修复悬空链接。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"movie")
    target.symlink_to(tmp_path / "missing.mkv")
    checkpoint = _checkpoint(source, target, transfer_type="softlink", mode="never")
    repository = repository_factory(checkpoint)

    class ProcessStopped(BaseException):
        """
        保留旧覆盖裁决与尚未完成的原目标落地步骤。
        """

    def stop_materialization(*_args: object) -> bool:
        """
        在副作用前中断，恢复时沿用旧 materialize_target 步骤。
        """
        raise ProcessStopped()

    with monkeypatch.context() as old_version:
        old_version.setattr(
            TransHandler, "_TransHandler__resolve_overwrite", lambda *_args, **_kwargs: (False, False, None),
        )
        old_version.setattr(LocalStorage, "softlink", stop_materialization)
        with pytest.raises(ProcessStopped):
            _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))

    runner = _durable_runner(repository, checkpoint)
    if legacy_state == "failed":
        step = repository.get_snapshot(task_id="safe-overwrite").steps[-1]
        assert step.kind == "materialize_target"
        command = TransferExecutionCommand(repository)
        command.defer(
            task_id="safe-overwrite", lease_token="lease", step=step,
            error="File exists", evidence=TransferStepResult(payload={"target_exists": False}),
            retry_due_at="2026-08-27 01:29:00.000000",
        )
        admissions = TransactionalTransferAdmissionRepository(repository._session_factory)
        monkeypatch.setattr(admissions, "_lease_now", lambda: datetime(2026, 8, 27, 1, 30, tzinfo=timezone.utc))
        admission = admissions.claim_task(task_id="safe-overwrite", owner_id="retry-worker", lease_seconds=120)
        assert admission is not None
        runner = execution_module._DurableTransferStepRunner(
            task_id="safe-overwrite", lease_token=admission.lease_token,
            checkpoint_fingerprint=checkpoint.fingerprint, repository=repository,
        )

    result = _execute(checkpoint, monkeypatch, runner)

    assert result.success
    assert target.is_symlink()
    assert target.resolve() == source.resolve()
    assert source.read_bytes() == target.read_bytes() == b"movie"
    steps = repository.get_snapshot(task_id="safe-overwrite").steps
    decision = next(step for step in steps if step.kind == "resolve_overwrite")
    assert decision.result.payload["over_flag"] is False
    materialization = next(step for step in steps if step.kind == "materialize_target")
    assert materialization.state is TransferStepState.SUCCEEDED
    assert not list(tmp_path.glob(".*.mp"))


@pytest.mark.parametrize("transfer_type", ["copy", "move", "link", "softlink"])
@pytest.mark.parametrize("durable", [False, True])
def test_overwrite_existing_hardlink_finishes_without_temporary_files(
        tmp_path, monkeypatch, repository_factory, transfer_type, durable,
):
    """
    已有目标与下载源为硬链接时，正常重整也须完成并清理暂存和备份。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.hardlink_to(source)
    checkpoint = _checkpoint(source, target, transfer_type=transfer_type)
    runner = _durable_runner(repository_factory(checkpoint), checkpoint) if durable else None

    result = _execute(checkpoint, monkeypatch, runner)

    assert result.success
    assert target.read_bytes() == b"new-version"
    assert source.exists() is (transfer_type != "move")
    assert target.is_symlink() is (transfer_type == "softlink")
    if transfer_type == "link":
        assert source.samefile(target)
    assert not list(tmp_path.glob(".mp-*"))


@pytest.mark.parametrize("transfer_type", ["copy", "move", "link", "softlink"])
@pytest.mark.parametrize("stop_before", ["backup_overwrite_target", "promote_overwrite_target", "delete_overwrite_backup"])
def test_existing_hardlink_overwrite_resumes_committed_steps(
        tmp_path, monkeypatch, repository_factory, transfer_type, stop_before,
):
    """
    共享 inode 的前一步已落账时，恢复须继承该回执并最终清理全部临时文件。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.hardlink_to(source)
    checkpoint = _checkpoint(source, target, transfer_type=transfer_type)
    repository = repository_factory(checkpoint)
    runner = _durable_runner(repository, checkpoint)
    real_run = runner.run

    class ProcessStopped(BaseException):
        """
        保留前驱步骤的真实成功回执，模拟下一步开始前停止。
        """

    def stop(**kwargs):
        """
        只在指定的持久步骤边界停止，不改写文件和已有账本。
        """
        if kwargs["kind"] == stop_before:
            raise ProcessStopped()
        return real_run(**kwargs)

    monkeypatch.setattr(runner, "run", stop)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, runner)

    result = _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))

    assert result.success
    assert target.read_bytes() == b"new-version"
    assert source.exists() is (transfer_type != "move")
    assert target.is_symlink() is (transfer_type == "softlink")
    if transfer_type == "link":
        assert target.samefile(source)
    assert not list(tmp_path.glob(".mp-*"))


@pytest.mark.parametrize("stop_before", ["backup_overwrite_target", "promote_overwrite_target", "delete_overwrite_backup"])
def test_existing_hardlink_overwrite_rejects_restored_mtime_mutation(
        tmp_path, monkeypatch, repository_factory, stop_before,
):
    """
    合法链接操作的回执不能掩盖落账之后等长改写并还原修改时间的外部变更。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.hardlink_to(source)
    checkpoint = _checkpoint(source, target, transfer_type="link")
    repository = repository_factory(checkpoint)
    runner = _durable_runner(repository, checkpoint)
    real_run = runner.run

    class ProcessStopped(BaseException):
        """
        让外部改写发生在两个已明确分开的步骤之间。
        """

    def stop(**kwargs):
        """
        在已知状态时间的下一次操作之前停止。
        """
        if kwargs["kind"] == stop_before:
            raise ProcessStopped()
        return real_run(**kwargs)

    monkeypatch.setattr(runner, "run", stop)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, runner)
    before = source.stat()
    # 粗粒度文件系统时钟可能将连续写入落在同一 ctime 刻度内，循环重试直到 ctime 推进。
    deadline = time.monotonic() + 2.0
    while True:
        source.write_bytes(b"CORRUPTION!")
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        if source.stat().st_ctime_ns != before.st_ctime_ns:
            break
        if time.monotonic() >= deadline:
            pytest.fail("等待 ctime 推进超时")
        time.sleep(0.01)
    artifacts = {path: path.read_bytes() for path in tmp_path.iterdir()}

    with pytest.raises(execution_module._TransferManualReviewRequired):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))

    assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.MANUAL_REVIEW
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == artifacts


@pytest.mark.parametrize("boundary", ["backup", "source_delete"])
def test_uncommitted_shared_inode_change_keeps_copies_for_manual_review(
        tmp_path, monkeypatch, repository_factory, boundary,
):
    """
    改名或删源已经生效但回执未落账时，不能猜测共享 inode 的新状态时间。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.hardlink_to(source)
    checkpoint = _checkpoint(source, target, transfer_type="link" if boundary == "backup" else "move")
    repository = repository_factory(checkpoint)
    real_rename, real_delete = LocalStorage.rename, LocalStorage.delete

    class ProcessStopped(BaseException):
        """
        在文件系统副作用与持久回执之间模拟退出。
        """

    def rename(self, item, name):
        """
        保留实际改名，只在备份操作后停止。
        """
        result = real_rename(self, item, name)
        if boundary == "backup" and name.startswith(".mp-backup-"):
            raise ProcessStopped()
        return result

    def delete(self, item):
        """
        保留实际源删除，随后在备份身份落账前停止。
        """
        result = real_delete(self, item)
        if boundary == "source_delete" and Path(item.path) == source:
            raise ProcessStopped()
        return result

    monkeypatch.setattr(LocalStorage, "rename", rename)
    monkeypatch.setattr(LocalStorage, "delete", delete)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    artifacts = {path: path.read_bytes() for path in tmp_path.iterdir()}

    with pytest.raises(execution_module._TransferManualReviewRequired):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))

    assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.MANUAL_REVIEW
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == artifacts


def test_shared_inode_receipt_without_change_time_cannot_weaken_identity(tmp_path):
    """
    旧操作回执缺少状态时间时，不能清空冻结身份中的有效校验凭据。
    """
    source, target = tmp_path / "source.mkv", tmp_path / "target.mkv"
    source.write_bytes(b"movie")
    target.hardlink_to(source)
    storage = object.__new__(LocalStorage)
    expected = storage.get_item_strict(source)
    receipt = storage.get_item_strict(target).model_copy(update={"change_time_ns": None})

    with pytest.raises(StorageQueryError, match="缺少状态时间身份凭据"):
        TransHandler._TransHandler__inherit_shared_local_identity(expected, receipt)

    assert source.read_bytes() == target.read_bytes() == b"movie"


def test_overwrite_promotes_new_target_when_old_target_disappears_before_backup(
        tmp_path, monkeypatch, repository_factory,
):
    """
    持久覆盖裁决后旧目标被洗版清理时，跳过无效备份并继续提升新文件。
    """
    source = tmp_path / "download.mkv"
    target = tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target, transfer_type="move")
    repository = repository_factory(checkpoint)
    real_get_item_strict = LocalStorage.get_item_strict
    deleted = False

    def remove_target_after_decision(self, path):
        """
        模拟覆盖裁决完成后洗版流程删除媒体库旧目标。
        """
        nonlocal deleted
        item = real_get_item_strict(self, path)
        if path == target and item is not None and not deleted:
            target.unlink()
            deleted = True
        return item

    monkeypatch.setattr(LocalStorage, "get_item_strict", remove_target_after_decision)
    result = _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))

    assert result.success
    assert target.read_bytes() == b"new-version"
    assert not source.exists()
    assert not list(tmp_path.glob(".mp-*"))
    backup_step = next(
        step for step in repository.get_snapshot(task_id="safe-overwrite").steps
        if step.kind == "backup_overwrite_target"
    )
    assert backup_step.state is TransferStepState.SUCCEEDED
    assert backup_step.result is not None
    assert backup_step.result.payload["skipped"] is True


@pytest.mark.parametrize("crash_after", ["backup", "promote"])
def test_overwrite_recovers_after_rename_with_real_step_ledger(
        tmp_path, monkeypatch, repository_factory, crash_after,
):
    """
    备份或提升已生效但未记成功时，重启只恢复事实而不重做文件操作。
    """
    source = tmp_path / "download.mkv"
    target = tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target, transfer_type="move")
    repository = repository_factory(checkpoint)
    real_rename = LocalStorage.rename
    copied = Mock(wraps=LocalStorage.copy)
    monkeypatch.setattr(LocalStorage, "copy", lambda self, *args: copied(self, *args))
    renamed = []
    crashed = False

    class ProcessStopped(BaseException):
        """
        模拟进程在外部操作完成后退出，绕过普通异常恢复。
        """

    def rename(self, fileitem, name):
        """
        执行真实 rename 后注入一次进程中断。
        """
        nonlocal crashed
        result = real_rename(self, fileitem, name)
        renamed.append(name)
        should_crash = name.startswith(".mp-backup-") if crash_after == "backup" else name == target.name
        if should_crash and not crashed:
            crashed = True
            raise ProcessStopped()
        return result

    monkeypatch.setattr(LocalStorage, "rename", rename)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    assert next(tmp_path.glob(".mp-backup-*")).read_bytes() == b"old-version"
    assert source.read_bytes() == b"new-version"
    assert not target.exists() if crash_after == "backup" else target.read_bytes() == b"new-version"

    result = _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    assert result.success
    assert target.read_bytes() == b"new-version"
    assert not source.exists()
    assert len(renamed) == 2
    assert copied.call_count == 1
    assert not list(tmp_path.glob(".mp-*"))


@pytest.mark.parametrize("crash_after", ["backup", "promote"])
def test_unknown_rename_result_preserves_files_and_requires_manual_review(
        tmp_path, monkeypatch, repository_factory, crash_after,
):
    """
    中断后无法查询备份结果时不能重复覆盖或删除任何保留的文件。
    """
    source = tmp_path / "download.mkv"
    target = tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target)
    repository = repository_factory(checkpoint)
    real_rename = LocalStorage.rename

    class ProcessStopped(BaseException):
        """
        保留 STARTED 账本状态以模拟真实重启。
        """

    def crash_after_backup(self, fileitem, name):
        """
        真实备份或提升完成后立即中断。
        """
        result = real_rename(self, fileitem, name)
        should_crash = name.startswith(".mp-backup-") if crash_after == "backup" else name == target.name
        if should_crash:
            raise ProcessStopped()
        return result

    monkeypatch.setattr(LocalStorage, "rename", crash_after_backup)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    real_query = LocalStorage.get_item_strict

    def unavailable(self, path):
        """
        仅在备份观察边界模拟远端查询失败。
        """
        unavailable_path = path.name.startswith(".mp-backup-") if crash_after == "backup" else path == target
        if unavailable_path:
            raise OSError("storage unavailable")
        return real_query(self, path)

    monkeypatch.setattr(LocalStorage, "get_item_strict", unavailable)
    monkeypatch.setattr(LocalStorage, "rename", lambda *_args: pytest.fail("未知步骤不得重放"))
    with pytest.raises(execution_module._TransferManualReviewRequired):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.MANUAL_REVIEW
    assert next(tmp_path.glob(".mp-backup-*")).read_bytes() == b"old-version"
    new_path = next(tmp_path.glob(".mp-stage-*")) if crash_after == "backup" else target
    assert new_path.read_bytes() == b"new-version"
    assert source.read_bytes() == b"new-version"


@pytest.mark.parametrize("durable", [False, True])
def test_latest_cleans_other_versions_only_after_target_is_complete(tmp_path, monkeypatch, durable):
    """
    成功路径延后清理其它版本，复制过程中旧版本仍完整可读。
    """
    source = tmp_path / "downloads" / "download.mkv"
    source.parent.mkdir()
    source.write_bytes(b"new-version")
    target = tmp_path / "Movie.2026.2160p.mkv"
    previous = tmp_path / "Movie.2026.1080p.mkv"
    previous.write_bytes(b"old-version")
    real_copy = LocalStorage.copy

    def copy(self, *args):
        """
        在真实文件复制开始时验证旧版本仍然可用。
        """
        assert previous.read_bytes() == b"old-version"
        return real_copy(self, *args)

    monkeypatch.setattr(LocalStorage, "copy", copy)
    runner = _ImmediateStepRunner() if durable else None
    result = _execute(_checkpoint(source, target, mode="latest"), monkeypatch, runner)
    assert result.success
    assert target.read_bytes() == b"new-version"
    assert not previous.exists()
    assert source.read_bytes() == b"new-version"
    if runner:
        assert runner.kinds.index("materialize_target") < runner.kinds.index("delete_version_target")


@pytest.mark.parametrize("exists", [False, True])
def test_extra_file_overwrite_only_backs_up_an_existing_target(tmp_path, monkeypatch, exists):
    """
    字幕等附加文件首次整理无需备份，已有目标则沿用安全覆盖。
    """
    source = tmp_path / "download.srt"
    target = tmp_path / "Movie.2026.srt"
    source.write_bytes(b"new-subtitle")
    if exists:
        target.write_bytes(b"old-subtitle")
    result = _execute(_checkpoint(source, target), monkeypatch, _ImmediateStepRunner())
    assert result.success
    assert target.read_bytes() == b"new-subtitle"


@pytest.mark.parametrize("fails", [False, True])
def test_remote_download_with_same_source_name_never_writes_over_old_target(
        tmp_path, monkeypatch, fails,
):
    """
    网盘适配器按源文件名下载时，必须隔离目录后再安全替换已有目标。
    """
    target = tmp_path / "Movie.2026.mkv"
    target.write_bytes(b"old-version")
    source = FileItem(storage="alist", path="/downloads/Movie.2026.mkv", name=target.name,
                      type="file", size=11, modify_time=1.0, extension="mkv")
    source_oper = Mock()
    target_oper = object.__new__(LocalStorage)

    def download(*, fileitem, path):
        """
        保留旧版本验证成功及只写入部分内容后失败两种真实下载语义。
        """
        assert target.read_bytes() == b"old-version"
        assert path.parent == target.parent
        assert path != target.parent
        downloaded = path / fileitem.name
        downloaded.write_bytes(b"partial" if fails else b"new-version")
        return None if fails else downloaded

    def delete(_item):
        """
        移动源删除必须发生在最终新版本已完整可读以后。
        """
        assert target.read_bytes() == b"new-version"
        return True

    source_oper.download.side_effect = download
    source_oper.delete.side_effect = delete
    source_oper.get_item_strict.return_value = source
    monkeypatch.setattr(LocalStorage, "_LocalStorage__should_show_progress", lambda *_args: False)
    kwargs = dict(
        step_runner=None, source_fileitem=source.model_dump(mode="json"),
        target_storage="local", source_oper=source_oper, target_oper=target_oper,
        target_file=target, transfer_type="move",
    )
    if fails:
        with pytest.raises(RuntimeError):
            TransHandler._TransHandler__replace_target_with_steps(**kwargs)
        assert target.read_bytes() == b"old-version"
        source_oper.delete.assert_not_called()
    else:
        result, _ = TransHandler._TransHandler__replace_target_with_steps(**kwargs)
        assert result.path == target.as_posix()
        assert target.read_bytes() == b"new-version"
        source_oper.delete.assert_called_once()
    assert not list(tmp_path.glob(".mp-download-*"))


@pytest.mark.parametrize("transfer_type", ["copy", "move", "link", "softlink"])
def test_directory_leaf_overwrite_replays_from_real_ledger(
        tmp_path, monkeypatch, repository_factory, transfer_type,
):
    """
    目录叶目标也必须安全覆盖，重启不能根据替换后的存在性改变步骤身份。
    """
    source = tmp_path / "downloads" / "Movie.2026.mkv"
    source.parent.mkdir()
    source.write_bytes(b"new-version")
    target = tmp_path / "library" / "Movie.2026.mkv"
    target.parent.mkdir()
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target, transfer_type=transfer_type)
    planning_input = TransferPlanningInput(source_fileitem=FileItem(
        storage="local", path=source.parent.as_posix(), type="dir", name=source.parent.name,
    ).model_dump(mode="json"))
    checkpoint = replace(checkpoint, planning_input=planning_input, final_target_path=target.parent.as_posix())
    repository = repository_factory(checkpoint)
    for _ in range(2):
        result = _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
        assert result.success
    assert target.read_bytes() == b"new-version"
    assert source.exists() is (transfer_type != "move")
    assert target.is_symlink() is (transfer_type == "softlink")
    assert not list(target.parent.glob(".mp-*"))


@pytest.mark.parametrize("storage", ["local", "u115"])
def test_safe_overwrite_steps_reject_free_paths_and_unfinished_predecessors(tmp_path, storage):
    """
    账本仅接收冻结计划推导路径，且每个新增覆盖步骤都必须有已完成前驱。
    """
    source = tmp_path / "download.mkv"
    source.write_bytes(b"new")
    checkpoint = _checkpoint(source, tmp_path / "Movie.mkv", transfer_type="move")
    checkpoint = replace(
        checkpoint, target_storage=storage,
        items=tuple(replace(item, target_storage=storage) for item in checkpoint.items),
    )
    repository = TransactionalTransferExecutionRepository
    item = checkpoint.items[0]
    previous = [SimpleNamespace(
        phase="decision", kind="resolve_overwrite", state=TransferStepState.SUCCEEDED.value,
        intent_payload={"source": item.source_fileitem, "target_storage": item.target_storage,
                        "target_path": item.target_path}, result_payload={"over_flag": True},
    )]
    for phase, kind, payload in repository._safe_overwrite_intents(checkpoint, item):
        def validate(history, candidate):
            """
            核对某个候选意图的冻结计划归属与已完成前驱。
            """
            return repository._intent_belongs_to_checkpoint(
                checkpoint, phase=phase, kind=kind, payload=candidate, previous_steps=history,
            )
        assert not validate([], payload)
        assert validate(previous, payload)
        invalid = {**payload, ("target_path" if "target_path" in payload else "path"): "/unrelated.mkv"}
        assert not validate(previous, invalid)
        unfinished = [*previous[:-1], SimpleNamespace(**{
            **vars(previous[-1]), "state": TransferStepState.STARTED.value,
        })]
        assert not validate(unfinished, payload)
        previous.append(SimpleNamespace(
            phase=phase, kind=kind, intent_payload=payload,
            state=TransferStepState.SUCCEEDED.value, result_payload={"item": {}},
        ))


@pytest.mark.parametrize("transfer_type", ["copy", "move", "link", "softlink"])
def test_overwrite_never_deletes_a_source_that_is_also_the_target(tmp_path, monkeypatch, transfer_type):
    """
    原地整理不可把提升后的新目标当成移动源删除，也不能建立指向自身的软链接。
    """
    source = tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"original")
    result = _execute(_checkpoint(source, source, transfer_type=transfer_type), monkeypatch, None)
    assert not result.success
    assert source.read_bytes() == b"original"
    assert not list(tmp_path.glob(".mp-*"))


def test_completed_promotion_does_not_allow_cleanup_when_new_target_becomes_unqueryable(
        tmp_path, monkeypatch, repository_factory,
):
    """
    提升已记成功但结算前重启，目标查询失败时仍保留源文件和旧备份。
    """
    source = tmp_path / "download.mkv"
    target = tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target, transfer_type="move")
    repository = repository_factory(checkpoint)
    runner = _durable_runner(repository, checkpoint)
    real_run = runner.run

    class ProcessStopped(BaseException):
        """
        模拟提升成功已落账、源删除尚未开始时进程退出。
        """

    def stop_before_cleanup(**kwargs):
        """
        仅在清理源文件之前注入中断。
        """
        if kwargs["kind"] == "delete_overwrite_source":
            raise ProcessStopped()
        return real_run(**kwargs)

    monkeypatch.setattr(runner, "run", stop_before_cleanup)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, runner)
    real_query = LocalStorage.get_item_strict

    def unavailable(self, path):
        """
        模拟重启后新目标所在挂载不可查询。
        """
        if path == target:
            raise OSError("target unavailable")
        return real_query(self, path)

    monkeypatch.setattr(LocalStorage, "get_item_strict", unavailable)
    with pytest.raises(execution_module._TransferManualReviewRequired):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.MANUAL_REVIEW
    assert target.read_bytes() == b"new-version"
    assert source.read_bytes() == b"new-version"
    assert next(tmp_path.glob(".mp-backup-*")).read_bytes() == b"old-version"


@pytest.mark.parametrize("ancestor", [False, True])
def test_history_cleanup_preserves_new_target_through_local_symlink_alias(
        tmp_path, monkeypatch, repository_factory, ancestor,
):
    """
    历史目的经符号链接父目录指向新文件或其祖先时，不能再整体删除。
    """
    source, library = tmp_path / "download.mkv", tmp_path / "library"
    library.mkdir()
    target = library / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    alias = tmp_path / "old-library-view"
    alias.symlink_to(library, target_is_directory=True)
    cleanup_path = alias if ancestor else alias / target.name
    cleanup_item = FileItem(storage="local", path=cleanup_path.as_posix(),
                            type="dir" if ancestor else "file")
    checkpoint = _checkpoint(source, target, transfer_type="move")
    checkpoint = replace(checkpoint, planning_input=replace(checkpoint.planning_input, options={
        "cleanup_dest_fileitem": cleanup_item.model_dump(mode="json"),
    }))
    repository = repository_factory(checkpoint)
    storage = object.__new__(LocalStorage)
    cleanup = Mock(wraps=storage.delete)
    monkeypatch.setattr(TransHandler, "_TransHandler__intercept_transfer", lambda *_args, **_kwargs: (True, ""))
    monkeypatch.setattr(LocalStorage, "_LocalStorage__should_show_progress", lambda *_args: False)
    result = object.__new__(FileManagerModule).execute_transfer_plan(
        checkpoint, meta=MetaBase(target.name),
        mediainfo=MediaInfo(type=MediaType.MOVIE, title="Movie", year="2026"),
        source_oper=storage, target_oper=storage, cleanup_media_file=cleanup,
        step_runner=_durable_runner(repository, checkpoint),
    )
    assert result.success
    assert target.read_bytes() == b"new-version"
    assert not source.exists()
    cleanup.assert_not_called()
    assert not list(library.glob(".mp-*"))


@pytest.mark.parametrize("mutation", ["source", "target", "source_identity", "target_identity", "backup_identity"])
def test_completed_promotion_rechecks_live_files_before_destructive_cleanup(
        tmp_path, monkeypatch, repository_factory, mutation,
):
    """
    恢复已成功提升的账本时，源、目标或备份变更必须保留文件并等待复核。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target, transfer_type="move")
    repository = repository_factory(checkpoint)
    runner = _durable_runner(repository, checkpoint)
    real_run = runner.run

    class ProcessStopped(BaseException):
        """
        模拟提升结果已落账、源文件清理尚未开始时进程退出。
        """

    def stop_before_cleanup(**kwargs):
        """
        仅中断第一次源清理，保留真实 SQLite 步骤结果。
        """
        if kwargs["kind"] == "delete_overwrite_source":
            raise ProcessStopped()
        return real_run(**kwargs)

    monkeypatch.setattr(runner, "run", stop_before_cleanup)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, runner)
    backup = next(tmp_path.glob(".mp-backup-*"))
    changed = source if mutation.startswith("source") else backup if mutation == "backup_identity" else target
    if mutation.endswith("identity"):
        before = changed.stat()
        replacement = tmp_path / "replacement.mkv"
        replacement.write_bytes(b"replacement")
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        replacement.replace(changed)
    else:
        changed.write_bytes(b"different-newer-payload" if mutation == "source" else b"partial")
    expected_source, expected_target, expected_backup = source.read_bytes(), target.read_bytes(), backup.read_bytes()
    with pytest.raises(execution_module._TransferManualReviewRequired):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.MANUAL_REVIEW
    # 备份单独被替换时源可能已经安全删除，但该新备份仍不得被旧任务删除。
    if mutation != "backup_identity":
        assert source.read_bytes() == expected_source
    assert target.read_bytes() == expected_target
    assert backup.read_bytes() == expected_backup


def test_completed_local_promotion_retains_copies_after_timestamp_changes(
        tmp_path, monkeypatch, repository_factory,
):
    """
    本地提升落账后时间戳改变意味着内容版本不确定，恢复须保留所有副本。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target, transfer_type="move")
    repository = repository_factory(checkpoint)
    runner = _durable_runner(repository, checkpoint)
    real_run = runner.run

    class ProcessStopped(BaseException):
        """
        模拟提升结果落账后、清理源文件前进程退出。
        """

    def stop_before_cleanup(**kwargs):
        """
        保留真实成功证据，只中断源文件清理步骤。
        """
        if kwargs["kind"] == "delete_overwrite_source":
            raise ProcessStopped()
        return real_run(**kwargs)

    monkeypatch.setattr(runner, "run", stop_before_cleanup)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, runner)
    backup = next(tmp_path.glob(".mp-backup-*"))
    for path in (source, target, backup):
        before = path.stat()
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 4_000_000_000))

    with pytest.raises(execution_module._TransferManualReviewRequired):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    assert target.read_bytes() == b"new-version"
    assert source.read_bytes() == b"new-version"
    assert backup.read_bytes() == b"old-version"


@pytest.mark.parametrize("missing_evidence", ["source", "target"])
def test_overwrite_preserves_all_copies_when_cleanup_identity_evidence_is_missing(
        tmp_path, monkeypatch, repository_factory, missing_evidence,
):
    """
    旧快照缺少源大小时在暂存前拒绝，目标缺少大小时隔离并保留所有副本。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target, transfer_type="move")
    if missing_evidence == "source":
        frozen_source = {**checkpoint.items[0].source_fileitem, "size": None}
        checkpoint = replace(checkpoint,
                             planning_input=replace(checkpoint.planning_input, source_fileitem=frozen_source),
                             items=(replace(checkpoint.items[0], source_fileitem=frozen_source),))
    else:
        real_query = LocalStorage.get_item_strict

        def query_without_size(self, path):
            """
            模拟目标适配器未提供可持久验证的大小。
            """
            item = real_query(self, path)
            return item.model_copy(update={"size": None}) if item and path == target else item

        monkeypatch.setattr(LocalStorage, "get_item_strict", query_without_size)
    repository = repository_factory(checkpoint)
    expected_error = (execution_module._TransferRetryDeferred if missing_evidence == "source"
                      else execution_module._TransferManualReviewRequired)
    with pytest.raises(expected_error):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    if missing_evidence == "source":
        assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.RETRY_WAIT
        assert source.read_bytes() == b"new-version"
        assert target.read_bytes() == b"old-version"
        assert not list(tmp_path.glob(".mp-*"))
        return
    assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.MANUAL_REVIEW
    assert source.read_bytes() == target.read_bytes() == b"new-version"
    assert next(tmp_path.glob(".mp-backup-*")).read_bytes() == b"old-version"


def test_reported_success_with_partial_stage_does_not_move_old_target(
        tmp_path, monkeypatch, repository_factory,
):
    """
    适配器返回成功但暂存文件不完整时，真实大小校验须阻止旧目标备份或删除。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target, transfer_type="move")
    repository = repository_factory(checkpoint)

    def partial_copy(_storage, _item, directory, name):
        """
        模拟远端 SDK 错把部分写入报告为成功。
        """
        (directory / name).write_bytes(b"partial")
        return True

    monkeypatch.setattr(LocalStorage, "copy", partial_copy)
    with pytest.raises(execution_module._TransferManualReviewRequired):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    assert source.read_bytes() == b"new-version"
    assert target.read_bytes() == b"old-version"
    assert not list(tmp_path.glob(".mp-backup-*"))


def test_uncommitted_promotion_does_not_adopt_replaced_target_as_success_evidence(
        tmp_path, monkeypatch, repository_factory,
):
    """
    提升已生效但未记成功时，恢复须沿用暂存凭据，不能采纳后来被替换的文件。
    """
    source, target = tmp_path / "download.mkv", tmp_path / "Movie.2026.mkv"
    source.write_bytes(b"new-version")
    target.write_bytes(b"old-version")
    checkpoint = _checkpoint(source, target, transfer_type="move")
    repository = repository_factory(checkpoint)
    real_rename = LocalStorage.rename

    class ProcessStopped(BaseException):
        """
        模拟文件提升完成后、账本写入成功前退出。
        """

    def promote_then_stop(self, fileitem, name):
        """
        保留真实 rename 副作用，在最终提升操作后停止。
        """
        result = real_rename(self, fileitem, name)
        if name == target.name:
            raise ProcessStopped()
        return result

    monkeypatch.setattr(LocalStorage, "rename", promote_then_stop)
    with pytest.raises(ProcessStopped):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    target.write_bytes(b"partial")
    with pytest.raises(execution_module._TransferManualReviewRequired):
        _execute(checkpoint, monkeypatch, _durable_runner(repository, checkpoint))
    assert repository.get_snapshot(task_id="safe-overwrite").state is TransferExecutionState.MANUAL_REVIEW
    assert source.read_bytes() == b"new-version"
    assert target.read_bytes() == b"partial"
    assert next(tmp_path.glob(".mp-backup-*")).read_bytes() == b"old-version"
