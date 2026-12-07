"""
整理插件双端账号、适配器视图及冻结首项兼容边界。
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.storage import StorageHelper, StorageModuleCallPolicy, StorageSnapshot
from app.application.transfer.models import TransferPlanCheckpoint, TransferPlanItem, TransferPlanningInput
from app.application.transfer.storage import TransferStorageCallPolicy, transfer_storage_invocation
from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.modules.filemanager import module as filemanager_module
from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
from app.runtime.invocation import module_provider_call_policy
from app.schemas.exception import StorageQueryError
from app.schemas.file import FileItem, FileItemQueryResult
from app.schemas.system import StorageConf, TransferDirectoryConf
from app.schemas.transfer import TransferInfo
from app.schemas.types import MediaType


@pytest.fixture
def accounts(monkeypatch):
    """
    以两个同类型账号和一个本地单例验证真实双端策略，不访问配置数据库。
    """
    values = [StorageConf(id="nas-home", type="smb"), StorageConf(id="nas-backup", type="smb"),
              StorageConf(id="local", type="local")]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: list(values)))
    return values


@pytest.mark.parametrize("source,target", [("nas-home", "local"), ("local", "nas-backup"),
    ("nas-backup", "nas-home"), ("nas-home", "nas-backup"), ("nas-backup", "nas-backup")])
@pytest.mark.parametrize("aware", [False, True, 1])
def test_transfer_requires_both_accounts_to_be_supported(accounts, source, target, aware):
    """
    任一端为第二实例时跳过旧插件；只有明确布尔能力声明允许两个账号。
    """
    policy = TransferStorageCallPolicy(source, target, snapshot=StorageSnapshot(accounts))
    plugin = Mock()
    plugin.supports_storage_instances = aware
    invocation = policy.prepare_call("transfer", plugin, (), {
        "fileitem": FileItem(storage=source, path="/same.mkv"), "target_storage": target,
    })
    allowed = aware is True or "nas-backup" not in (source, target)
    assert (invocation is not None) is allowed
    if allowed:
        assert invocation.kwargs["fileitem"].storage == (source if aware is True else "smb" if source != "local" else "local")
        assert invocation.kwargs["target_storage"] == (target if aware is True else "smb" if target != "local" else "local")


def test_legacy_transfer_views_keep_frozen_first_and_do_not_mutate_objects(accounts):
    """
    改序后旧插件仍得到入口首项类型，目录、结果和适配器文件对象均经副本投影。
    """
    snapshot = StorageSnapshot(accounts)
    accounts.reverse()
    policy = TransferStorageCallPolicy("nas-home", "local", snapshot=snapshot)
    source = FileItem(storage="nas-home", path="/source.mkv", children=[])
    directory = TransferDirectoryConf(storage="nas-home", library_storage="local", library_path="/library")
    query = Mock(return_value=FileItemQueryResult(item=source))
    operator = SimpleNamespace(storage="nas-home", get_item_strict=query)
    plugin = Mock()
    result = TransferInfo(fileitem=FileItem(storage="smb", path="/source.mkv"),
                          target_item=FileItem(storage="local", path="/library/movie.mkv"))
    before = deepcopy(result.model_dump())
    with policy.reference_scope():
        invocation = policy.prepare_call("transfer", plugin, (), {
            "fileitem": source, "target_storage": "local", "target_directory": directory, "source_oper": operator,
        })
        assert StorageHelper().get_storage("smb").id == "nas-home"
        assert invocation.kwargs["target_directory"].storage == "smb"
        assert invocation.kwargs["source_oper"].storage == "smb"
        query_view = invocation.kwargs["source_oper"].get_item_strict(invocation.kwargs["fileitem"])
        assert query.call_args.args[0].storage == "nas-home"
        assert query_view.item.storage == "smb"
        projected = invocation.map_result(result)
    assert projected.fileitem.storage == "nas-home"
    assert source.storage == directory.storage == query.return_value.item.storage == "nas-home"
    assert result.model_dump() == before
    assert projected is not result


def test_aware_transfer_rejects_ambiguous_or_wrong_account_receipts(accounts):
    """
    感知实例的插件必须回传精确目标账号，不能用类型或兄弟账号冒充第二实例。
    """
    plugin = Mock()
    plugin.supports_storage_instances = True
    policy = TransferStorageCallPolicy("nas-home", "nas-backup", snapshot=StorageSnapshot(accounts))
    invocation = policy.prepare_call("transfer", plugin, (), {})
    for reference in ("smb", "nas-home", "missing"):
        with pytest.raises(StorageQueryError, match="不属于请求实例"):
            invocation.map_result(TransferInfo(target_item=FileItem(storage=reference, path="/same.mkv")))
    result = invocation.map_result(TransferInfo(target_item=FileItem(storage="nas-backup", path="/same.mkv")))
    assert result.target_item.storage == "nas-backup"


def test_directory_third_account_and_single_bound_owner_do_not_bypass_transfer_capability(accounts):
    """
    目录中其它账号也需兼容检查，插件只绑定一个账号不能冒充支持双端实例。
    """
    plugin = Mock()
    plugin.storage = "nas-backup"
    policy = TransferStorageCallPolicy("nas-home", "local", snapshot=StorageSnapshot(accounts))
    assert policy.prepare_call("transfer", plugin, (), {
        "target_directory": TransferDirectoryConf(storage="nas-backup", library_storage="local"),
    }) is None
    policy = TransferStorageCallPolicy("nas-backup", "local", snapshot=StorageSnapshot(accounts))
    assert policy.prepare_call("transfer", plugin, (), {}) is None


@pytest.mark.parametrize("mutation", ["delete", "retype"])
def test_transfer_rejects_removed_or_retyped_frozen_account_before_provider(accounts, mutation):
    """
    跨重启快照中的账号已删除或换型时，兼容与感知实例插件都不得执行。
    """
    snapshot = StorageSnapshot(accounts)
    if mutation == "delete":
        accounts.pop(0)
    else:
        accounts[0] = StorageConf(id="nas-home", type="u115")
    plugin = Mock()
    plugin.supports_storage_instances = True
    policy = TransferStorageCallPolicy("nas-home", "local", snapshot=snapshot)
    assert policy.prepare_call("transfer", plugin, (), {}) is None


def test_real_frozen_dispatch_skips_cleanup_and_legacy_provider_for_second_account(accounts):
    """
    真实冻结调度器先应用双端能力检查，全部跳过时不清理且不执行旧插件。
    """
    plugin, cleanup = Mock(), Mock()
    catalog = SimpleNamespace(get_plugin_modules=lambda: {("legacy", "旧插件"): {"transfer": plugin}})
    dispatcher = ModuleInvocationDispatcher(plugin_catalog=catalog, module_catalog=Mock(),
        plugin_error_handler=Mock(), system_error_handler=Mock(), rate_limit_handler=Mock())
    policy = TransferStorageCallPolicy("nas-home", "nas-backup", snapshot=StorageSnapshot(accounts))
    with policy.reference_scope(), module_provider_call_policy(policy):
        assert dispatcher.execute_frozen_plugin_providers("transfer", dispatcher.freeze_plugin_providers("transfer"),
            before_invoke=cleanup, fileitem=FileItem(storage="nas-home", path="/same.mkv"),
            target_storage="nas-backup") is None
    cleanup.assert_not_called()
    plugin.assert_not_called()


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("with_identity", [False, True])
@pytest.mark.parametrize("source,target", [("smb", "smb"), ("nas-backup", "nas-home")])
def test_host_plan_execution_keeps_checkpoint_and_both_owners_fixed(
    accounts, monkeypatch, version, with_identity, source, target,
):
    """
    旧检查点固定入口首项，新检查点优先持久身份；构造源后改序也不改变目标账号。
    """
    options = {"_storage_identity": StorageSnapshot(accounts).to_payload()} if with_identity else {}
    planning_input = TransferPlanningInput(source_fileitem={"storage": source, "path": "/same.mkv"}, options=options)
    checkpoint = TransferPlanCheckpoint(planning_input=planning_input, target_storage=target,
        root_target_path="/library", final_target_path="/library/same.mkv", resolved_transfer_type="copy",
        items=(), skip_reason="fixture", schema_version=version)
    before, fingerprint = checkpoint.to_payload(), planning_input.fingerprint
    accounts.reverse()
    owners = []

    class Provider:
        """
        记录真实工厂选中的 ID，并在首个客户端构造期间改变配置顺序。
        """

        schema = SimpleNamespace(value="smb")

        def __init__(self, storage_id=None):
            """
            模拟两端之间可能发生的配置更新。
            """
            self.storage_id = storage_id
            owners.append(self)
            if len(owners) == 1:
                accounts.reverse()

    module = object.__new__(filemanager_module.FileManagerModule)
    module._storage_schemas = [Provider]
    expected = "nas-home" if with_identity else "nas-backup"
    handler = Mock()

    def execute(actual, **kwargs):
        """
        两端客户端必须固定同一预期账号，且交给执行器的仍是原冻结对象。
        """
        assert actual is checkpoint
        assert kwargs["source_oper"].storage_id == (expected if source == "smb" else source)
        assert kwargs["target_oper"].storage_id == (expected if target == "smb" else target)
        assert StorageHelper().get_storage("smb").id == expected
        return TransferInfo(success=True)

    handler.execute_transfer_plan.side_effect = execute
    monkeypatch.setattr(filemanager_module, "TransHandler", lambda: handler)
    with StorageModuleCallPolicy("smb").reference_scope():
        result = module.execute_transfer_plan(checkpoint, meta=MetaBase("Movie"), mediainfo=MediaInfo())
    assert result.success is True
    assert len(owners) == 2
    assert checkpoint.to_payload() == before
    assert planning_input.fingerprint == fingerprint
    assert StorageSnapshot.capture().get_id("smb") == "nas-home"


@pytest.mark.parametrize("mutation", ["delete", "retype"])
def test_host_plan_cannot_execute_invalidated_persistent_identity(accounts, monkeypatch, mutation):
    """
    恢复计划保留原类型证明，失效后在客户端构造及执行器副作用之前返回失败。
    """
    planning_input = TransferPlanningInput(source_fileitem={"storage": "nas-home", "path": "/same.mkv"},
        options={"_storage_identity": StorageSnapshot(accounts).to_payload()})
    checkpoint = TransferPlanCheckpoint(planning_input=planning_input, target_storage="nas-backup",
        root_target_path="/library", final_target_path="/library/same.mkv", resolved_transfer_type="move",
        items=(), skip_reason="fixture")
    if mutation == "delete":
        accounts.pop(0)
    else:
        accounts[0] = StorageConf(id="nas-home", type="u115")
    provider, handler = Mock(schema=SimpleNamespace(value="smb")), Mock()
    monkeypatch.setattr(filemanager_module, "TransHandler", lambda: handler)
    module = object.__new__(filemanager_module.FileManagerModule)
    module._storage_schemas = [provider]
    result = module.execute_transfer_plan(checkpoint, meta=MetaBase("Movie"), mediainfo=MediaInfo())
    assert result.success is False
    assert result.fileitem.storage == "nas-home"
    provider.assert_not_called()
    handler.execute_transfer_plan.assert_not_called()


@pytest.mark.parametrize("with_identity", [False, True])
def test_host_planning_scope_keeps_legacy_input_and_handler_arguments(accounts, monkeypatch, with_identity):
    """
    规划使用持久身份或入口首项，原始输入及传给规划器的旧类型字段保持不变。
    """
    options = {"_storage_identity": StorageSnapshot(accounts).to_payload()} if with_identity else {}
    monkeypatch.setattr(Path, "is_file", Mock(side_effect=AssertionError("远端目标不得探测本机路径")))
    planning_input = TransferPlanningInput(source_fileitem={"storage": "smb", "path": "/same.mkv"}, options=options)
    before = planning_input.to_payload()
    accounts.reverse()
    expected = "nas-home" if with_identity else "nas-backup"
    owner = SimpleNamespace(storage_id=expected)

    def provider(storage_id):
        """
        真实工厂先固定源 ID，随后重排仍不得改变规划器中的旧类型解析。
        """
        assert storage_id == expected
        accounts.reverse()
        return owner

    provider.schema = SimpleNamespace(value="smb")
    handler = Mock()
    handler.get_dest_path.return_value = Path("/library/same.mkv")
    planned_target = "/library/same.mkv/Movie/same.mkv"
    planned = TransferPlanCheckpoint(
        planning_input=planning_input, target_storage="smb", root_target_path="/library/same.mkv",
        final_target_path=planned_target, resolved_transfer_type="copy",
        items=(TransferPlanItem(sequence=0, source_fileitem=planning_input.source_fileitem,
                                target_storage="smb", target_path=planned_target),),
    )

    def plan(actual, **kwargs):
        """
        检查规划 DTO、目标引用和源适配器未被兼容层重建或投影。
        """
        assert actual is planning_input
        assert kwargs["source_oper"] is owner
        assert kwargs["target_storage"] == "smb"
        assert StorageHelper().get_storage("smb").id == expected
        return planned

    handler.plan_transfer.side_effect = plan
    monkeypatch.setattr(filemanager_module, "TransHandler", lambda: handler)
    module = object.__new__(filemanager_module.FileManagerModule)
    module._storage_schemas = [provider]
    result = module.plan_transfer(FileItem(storage="smb", path="/same.mkv"), MetaBase("Movie"),
        MediaInfo(type=MediaType.MOVIE), target_storage="smb", target_path=Path("/library"),
        transfer_type="copy", planning_input=planning_input)
    assert result is planned
    assert planning_input.to_payload() == before


def test_host_planning_still_rejects_existing_local_target_file(accounts, monkeypatch, tmp_path):
    """
    远端探测隔离不削弱本地校验，本机文件不能被当作整理目标目录。
    """
    path = tmp_path / "local-target"
    path.write_text("must remain unchanged")
    handler = Mock()
    monkeypatch.setattr(filemanager_module, "TransHandler", lambda: handler)
    module = object.__new__(filemanager_module.FileManagerModule)
    module._storage_schemas = []
    with pytest.raises(ValueError, match="不是有效目录"):
        module.plan_transfer(FileItem(storage="nas-home", path="/same.mkv"), MetaBase("Movie"), MediaInfo(),
            target_storage="local", target_path=path, transfer_type="copy")
    handler.get_dest_path.assert_not_called()
    assert path.read_text() == "must remain unchanged"


def test_plan_identity_context_is_thread_local_nested_and_restored_after_error(accounts):
    """
    不同持久任务并发及异常退出时不污染外层请求或其他线程的类型别名。
    """
    first = StorageSnapshot(accounts)
    accounts.reverse()
    second = StorageSnapshot(accounts)
    barrier = Barrier(2)

    @transfer_storage_invocation
    def invoke(planning_input, expected):
        """
        两个线程同时保留各自快照，再通过嵌套调用触发异常恢复。
        """
        barrier.wait(timeout=5)
        assert StorageHelper().get_storage("smb").id == expected
        with pytest.raises(RuntimeError, match="nested"):
            fail(TransferPlanningInput(source_fileitem={"storage": "smb", "path": "/nested"},
                options={"_storage_identity": first.to_payload()}))
        assert StorageHelper().get_storage("smb").id == expected
        return expected

    @transfer_storage_invocation
    def fail(planning_input):
        """
        嵌套持久身份覆盖外层但异常后恢复，原对象不作任何修改。
        """
        assert StorageHelper().get_storage("smb").id == "nas-home"
        raise RuntimeError("nested")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(invoke, TransferPlanningInput(
            source_fileitem={"storage": "smb", "path": "/same"}, options={"_storage_identity": snapshot.to_payload()}), expected)
            for snapshot, expected in ((first, "nas-home"), (second, "nas-backup"))]
        assert [future.result(timeout=10) for future in futures] == ["nas-home", "nas-backup"]
    assert StorageHelper().get_storage("smb").id == "nas-backup"
