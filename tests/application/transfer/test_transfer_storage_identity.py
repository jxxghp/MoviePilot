"""
整理新准入固定账号、旧恢复快照保持原样的应用层回归。
"""

import json
from copy import deepcopy

import pytest

from app.application.storage import StorageHelper, StorageModuleCallPolicy, StorageSnapshot
from app.application.transfer.models import TransferPlanCheckpoint, TransferPlanningInput, TransferTask
from app.application.transfer.workflow import bind_transfer_storage_identity
from app.schemas.file import FileItem
from app.schemas.system import StorageConf, TransferDirectoryConf


def _snapshot(*, reversed_order=False):
    """
    创建无外部配置依赖的两份 SMB 账号身份表。
    """
    storages = [StorageConf(id="nas-home", type="smb"), StorageConf(id="nas-backup", type="smb")]
    return StorageSnapshot(list(reversed(storages)) if reversed_order else storages)


def _task(storage="smb"):
    """
    构造尚未准入、带插件扩展及缺省字段的旧 ABI 工作项。
    """
    task = TransferTask(
        fileitem=FileItem(storage=storage, path="/same.mkv"), target_storage="smb",
        target_directory=TransferDirectoryConf(storage="smb", library_storage="smb"),
    )
    task.bind_planning_input(TransferPlanningInput(
        source_fileitem={"storage": storage, "path": "/same.mkv", "extra": {"keep": None}},
        target_storage="smb", target_directory={"library_storage": "smb", "plugin": [None]},
        options={"cleanup_dest_fileitem": {"storage": "smb", "path": "/old.mkv", "extra": False}},
    ))
    return task


def test_new_task_freezes_all_storage_references_once_without_expanding_payload():
    """
    文件、目标及清理快照统一绑定入口账号，之后配置改序不再覆盖。
    """
    task = _task()
    original = task.planning_input.to_payload()
    task.bind_storage_identity(_snapshot())
    assert task.fileitem.storage == task.target_storage == "nas-home"
    assert task.target_directory.storage == task.target_directory.library_storage == "nas-home"
    assert task.storage_aliases == ("nas-home", "smb")
    assert task.planning_input.source_fileitem == {
        "storage": "nas-home", "path": "/same.mkv", "extra": {"keep": None},
    }
    assert task.planning_input.target_directory == {"library_storage": "nas-home", "plugin": [None]}
    assert task.planning_input.options["cleanup_dest_fileitem"] == {
        "storage": "nas-home", "path": "/old.mkv", "extra": False,
    }
    bound = deepcopy(task.planning_input.to_payload())
    task.bind_storage_identity(_snapshot(reversed_order=True))
    assert task.planning_input.to_payload() == bound
    assert task.storage_aliases == ("nas-home", "smb")
    assert original["source_fileitem"]["storage"] == "smb"
    assert "_storage_snapshot" not in task.model_dump()
    assert "_storage_snapshot" not in task.to_dict()


@pytest.mark.parametrize("state", ["admitted", "leased", "planned", "executed"])
def test_recovery_binding_does_not_touch_old_input_or_read_current_configuration(monkeypatch, state):
    """
    已接纳及恢复中任务保持原字节指纹，不用当前首项冒充历史账号。
    """
    task = _task()
    if state == "admitted":
        task.bind_admission_task_id("existing-task")
    elif state == "leased":
        task.bind_execution_lease(owner_id="existing-worker", lease_token="existing-token")
    elif state == "planned":
        task._plan_checkpoint = object()
    else:
        task._execution_checkpoint = object()
    before = task.planning_input.to_payload()
    fingerprint = task.planning_input.fingerprint
    config = []
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: config.append(True)))
    bind_transfer_storage_identity(task)
    task.bind_storage_identity(_snapshot())
    assert task.planning_input.to_payload() == before
    assert task.planning_input.fingerprint == fingerprint
    assert task.fileitem.storage == task.target_storage == "smb"
    assert config == []


def test_second_account_does_not_receive_legacy_alias_after_direct_queue_binding():
    """
    新插件直接提交第二实例时仅以该 ID 去重，不接管首项旧任务。
    """
    task = TransferTask(fileitem=FileItem(storage="nas-backup", path="/same.mkv"))
    bind_transfer_storage_identity(task, _snapshot())
    assert task.fileitem.storage == "nas-backup"
    assert task.storage_aliases == ("nas-backup",)


@pytest.mark.parametrize("storage", ["smb", "nas-backup"])
def test_derived_task_keeps_outer_plugin_identity_after_configuration_reorder(monkeypatch, storage):
    """
    旧插件派生新任务时，源、目标、目录、清理及持久类型表都沿用外层请求身份。
    """
    configurations = [StorageConf(id="nas-home", type="smb"), StorageConf(id="nas-backup", type="smb")]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: configurations))
    task = _task(storage)
    with StorageModuleCallPolicy("smb").reference_scope():
        configurations.reverse()
        bind_transfer_storage_identity(task)
        assert task.fileitem.storage == ("nas-home" if storage == "smb" else storage)
        assert task.target_storage == task.target_directory.library_storage == "nas-home"
        assert task.planning_input.options["cleanup_dest_fileitem"]["storage"] == "nas-home"
        assert task.storage_aliases == (("nas-home", "smb") if storage == "smb" else ("nas-backup",))
        assert task.storage_snapshot.get_id("smb") == "nas-home"
        assert task.planning_input.get_storage_type("nas-backup") == "smb"
        assert task.planning_input.options["_storage_identity"] == task.storage_snapshot.to_payload()
    assert StorageSnapshot.capture().get_id("smb") == "nas-backup"


def test_new_durable_input_restores_identity_without_rebinding_or_changing_fingerprint():
    """
    新持久输入跨重启恢复私有身份；规范 JSON 排序和随后配置变化不改变原首项。
    """
    task = _task()
    task.bind_storage_identity(_snapshot())
    original = task.planning_input
    restored = TransferPlanningInput.from_payload(json.loads(json.dumps(original.to_payload(), sort_keys=True)))
    recovered = TransferTask(fileitem=FileItem.model_validate(restored.source_fileitem))
    recovered.bind_admission_task_id("accepted-before-restart")
    recovered.bind_planning_input(restored)
    recovered.bind_storage_identity(_snapshot(reversed_order=True))
    assert recovered.storage_snapshot.get_id("smb") == "nas-home"
    assert recovered.storage_aliases == ("nas-home", "smb")
    assert restored.fingerprint == original.fingerprint
    assert restored.to_payload() == original.to_payload()
    assert restored.get_storage_type("nas-backup") == "smb"
    assert restored.get_storage_type("unknown") == "unknown"


@pytest.mark.parametrize("storage_type", ["115网盘Plus", "Alist V3", "_custom", "-custom", "x" * 49])
def test_durable_input_restores_storage_types_that_are_not_instance_ids(storage_type):
    """
    冻结快照允许非实例 ID 格式的类型别名，并保留实例与类型映射。
    """
    storages = [StorageConf(id="local", type="local"),
                StorageConf(id="storage-remote", type=storage_type)]
    snapshot = StorageSnapshot(storages)
    original = TransferPlanningInput(
        source_fileitem={"storage": "local", "path": "/movie.mkv"},
        options={"_storage_identity": snapshot.to_payload()},
    )

    restored = TransferPlanningInput.from_payload(json.loads(json.dumps(original.to_payload(), sort_keys=True)))

    restored_snapshot = StorageSnapshot.from_payload(restored.options["_storage_identity"])
    assert restored_snapshot.get_id(storage_type) == "storage-remote"
    assert restored_snapshot.get_type("storage-remote") == storage_type
    assert restored.to_payload() == original.to_payload()


@pytest.mark.parametrize("storage_type", ["115网盘Plus", "CloudDrive储存", "Alist V3"])
def test_snapshot_without_explicit_id_assigns_valid_legacy_id_for_non_ascii_types(storage_type):
    """
    未显式携带 id 的插件存储即使类型包含非 ASCII 字符，也能生成并通过快照校验（#7721）。
    """
    storages = [StorageConf(id="local", type="local"), StorageConf(type=storage_type, name=storage_type)]
    snapshot = StorageSnapshot(storages)
    assert snapshot.has_remote_instances is True
    resolved_id = snapshot.get_id(storage_type)
    assert resolved_id != storage_type
    assert resolved_id.startswith("storage-")

    planning_input = TransferPlanningInput(
        source_fileitem={"storage": "local", "path": "/movie.mkv"},
        options={"_storage_identity": snapshot.to_payload()},
    )
    restored = TransferPlanningInput.from_payload(json.loads(json.dumps(planning_input.to_payload(), sort_keys=True)))
    restored_snapshot = StorageSnapshot.from_payload(restored.options["_storage_identity"])
    assert restored_snapshot.get_id(storage_type) == resolved_id
    assert restored_snapshot.get_type(resolved_id) == storage_type


def test_frozen_identity_rejects_path_like_instance_id():
    """
    类型别名可使用自由名称，但真实实例 ID 仍须符合稳定标识格式。
    """
    payload = {
        "version": 1,
        "references": {"local": "local", "../remote": "../remote",
                        "custom drive": "../remote"},
        "types": {"local": "local", "../remote": "custom drive",
                    "custom drive": "custom drive"},
    }

    with pytest.raises(ValueError, match="存储身份快照"):
        TransferPlanningInput(source_fileitem={"storage": "local", "path": "/movie.mkv"},
                              options={"_storage_identity": payload})


@pytest.mark.parametrize("payload", [None, {}, {"version": True}, {"version": 2},
    {"version": 1, "references": [], "types": {}},
    {"version": 1, "references": {"smb": "nas-home"}, "types": {"smb": "smb"}},
    {"version": 1, "references": {"nas-home": "nas-home", "smb": "nas-home"},
     "types": {"nas-home": "u115", "smb": "smb"}},
    {"version": 1, "references": {"local": "local"}, "types": {"local": "smb"}},
])
def test_invalid_frozen_identity_is_rejected_before_planning(payload):
    """
    不完整、换型或版本无效的身份表不能进入可恢复的冻结输入。
    """
    with pytest.raises(ValueError, match="存储身份快照"):
        TransferPlanningInput(source_fileitem={"storage": "nas-home", "path": "/movie.mkv"},
                              options={"_storage_identity": payload})


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("with_identity", [False, True])
def test_native_move_uses_frozen_kind_without_changing_legacy_serialization(version, with_identity):
    """
    原生搬运同时要求新版检查点和冻结 SMB 类型，旧类型字面值继续有效。
    """
    options = {"_storage_identity": _snapshot().to_payload()} if with_identity else {}
    planning_input = TransferPlanningInput(source_fileitem={"storage": "nas-home", "path": "/movie.mkv"}, options=options)
    checkpoint = TransferPlanCheckpoint(planning_input=planning_input, target_storage="nas-home",
        root_target_path="/library", final_target_path="/library/movie.mkv", resolved_transfer_type="move",
        items=(), skip_reason="fixture", schema_version=version)
    before = checkpoint.to_payload()
    assert checkpoint.allows_native_move("nas-home") is (version == 3 and with_identity)
    assert checkpoint.allows_native_move("smb") is (version == 3)
    assert checkpoint.allows_native_move("u115") is False
    assert TransferPlanCheckpoint.from_payload(before).to_payload() == before
    if not with_identity:
        assert "_storage_identity" not in before["planning_input"]["options"]
