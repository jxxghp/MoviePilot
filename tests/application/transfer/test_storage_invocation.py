"""
整理插件双端账号、适配器视图及冻结首项兼容边界。
"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.storage import StorageHelper, StorageSnapshot
from app.application.transfer.storage import TransferStorageCallPolicy
from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
from app.runtime.invocation import module_provider_call_policy
from app.schemas.exception import StorageQueryError
from app.schemas.file import FileItem, FileItemQueryResult
from app.schemas.system import StorageConf, TransferDirectoryConf
from app.schemas.transfer import TransferInfo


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
