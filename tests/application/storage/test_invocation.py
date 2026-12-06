"""
验证插件调用的首实例兼容视图、账号边界及同步异步上下文隔离。
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.storage import StorageHelper, StorageModuleCallPolicy, StorageSnapshot, storage_module_invocation
from app.chain.transfer.facade import TransferChain
from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
from app.runtime.invocation import module_provider_call_policy, prepare_module_provider_call
from app.schemas.exception import StorageQueryError
from app.schemas.file import FileItem, FileItemQueryResult
from app.schemas.system import StorageConf


@pytest.fixture(autouse=True)
def storage_snapshot(monkeypatch):
    """
    仅注入内存身份快照，测试不访问账号、配置数据库或插件网络。
    """
    configurations = [
        StorageConf(id="storage-a", type="smb", name="家庭"),
        StorageConf(id="storage-b", type="smb", name="备份"),
        StorageConf(id="local", type="local", name="本地"),
    ]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: configurations))
    return configurations


def _dispatcher(method, plugin, host):
    """
    使用真实调度器连接独立插件和宿主替身，验证策略实际作用于调用顺序。
    """
    errors = Mock()
    module = SimpleNamespace(get_priority=lambda: 10, get_name=lambda: "宿主", **{method: host})

    async def run(function, *args, **kwargs):
        """
        在当前事件循环内执行同步替身，保留调度器的异步分支。
        """
        return function(*args, **kwargs)

    dispatcher = ModuleInvocationDispatcher(
        plugin_catalog=SimpleNamespace(get_plugin_modules=lambda: {("legacy", "旧插件"): {method: plugin}}),
        module_catalog=SimpleNamespace(get_running_modules=lambda _method: [module]),
        plugin_error_handler=errors, system_error_handler=errors, rate_limit_handler=errors,
        async_function_runner=run,
    )
    return dispatcher, errors


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_first_instance_legacy_plugin_gets_type_and_caller_keeps_exact_identity(asynchronous):
    """
    首实例允许未修改的插件按类型处理，输入和缓存输出均不被原地改写。
    """
    source = FileItem(storage="storage-a", path="/films/", type="dir")
    cached = FileItem(storage="smb", path="/films/", type="dir", children=[
        FileItem(storage="smb", path="/films/a.mkv", type="file"),
    ])
    plugin = Mock(return_value=[cached])
    host = Mock()
    dispatcher, errors = _dispatcher("list_files", plugin, host)
    with module_provider_call_policy(StorageModuleCallPolicy(source.storage, methods=["list_files"])):
        result = (
            await dispatcher.async_dispatch("list_files", fileitem=source, recursion=False)
            if asynchronous else dispatcher.dispatch("list_files", fileitem=source, recursion=False)
        )
    assert plugin.call_args.kwargs["fileitem"].storage == "smb"
    assert source.storage == "storage-a"
    assert cached.storage == "smb"
    assert result[0].storage == "storage-a"
    assert result[0].children[0].storage == "storage-a"
    assert cached.children[0].storage == "smb"
    assert result[0] is not cached
    errors.assert_not_called()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_secondary_instance_skips_legacy_plugin_before_destructive_call(asynchronous):
    """
    第二实例删除请求必须绕过不支持实例的插件，只有宿主收到精确 ID。
    """
    source = FileItem(storage="storage-b", path="/films/a.mkv", type="file")
    plugin, host = Mock(return_value=True), Mock(return_value=True)
    dispatcher, errors = _dispatcher("delete_file", plugin, host)
    with module_provider_call_policy(StorageModuleCallPolicy(source.storage)):
        result = (
            await dispatcher.async_dispatch("delete_file", fileitem=source)
            if asynchronous else dispatcher.dispatch("delete_file", fileitem=source)
        )
    assert result is True
    plugin.assert_not_called()
    assert host.call_args.kwargs["fileitem"].storage == "storage-b"
    errors.assert_not_called()


def test_aware_plugin_gets_exact_id_without_additional_parameters():
    """
    明确声明支持的插件接收稳定 ID，方法签名无须增加任何新参数。
    """
    plugin = Mock(return_value=FileItem(storage="storage-b", path="/films/", type="dir"))
    plugin.supports_storage_instances = True
    policy = StorageModuleCallPolicy("storage-b")
    invocation = policy.prepare_call("get_folder", plugin, (), {"storage": "storage-b", "path": Path("/films")})
    assert invocation is not None
    assert invocation.kwargs == {"storage": "storage-b", "path": Path("/films")}
    assert invocation.map_result(plugin(**invocation.kwargs)).storage == "storage-b"


def test_secondary_instance_rejects_aware_plugin_returning_first_account():
    """
    能力声明不免除结果校验，后续账号收到类型别名或其他账号文件项时拒绝回传。
    """
    plugin = Mock()
    plugin.supports_storage_instances = True
    invocation = StorageModuleCallPolicy("storage-b").prepare_call("list_files", plugin, (), {})
    assert invocation is not None
    for wrong_reference in ("smb", "storage-a", "another-provider"):
        with pytest.raises(StorageQueryError, match="不属于请求实例"):
            invocation.map_result(FileItemQueryResult(item=FileItem(storage=wrong_reference, path="/a")))
        with pytest.raises(StorageQueryError, match="不属于请求实例"):
            invocation.map_result(FileItem(storage="storage-b", path="/", type="dir", children=[
                FileItem(storage=wrong_reference, path="/a"),
            ]))


def test_event_operator_preserves_first_legacy_view_and_rejects_secondary():
    """
    事件选出的旧适配器仅代理首账号，保持属性和插件拥有的结果对象不变。
    """
    cached = FileItem(storage="smb", path="/films/", type="dir")
    operator = SimpleNamespace(get_folder=Mock(return_value=cached), transtype={"copy": "复制"})
    first = StorageModuleCallPolicy("storage-a").bind_operator(operator)
    assert first.transtype == {"copy": "复制"}
    assert first.get_folder(path=Path("/films")).storage == "storage-a"
    assert cached.storage == "smb"
    assert StorageModuleCallPolicy("storage-b").bind_operator(operator) is None
    operator.storage = "storage-b"
    assert StorageModuleCallPolicy("storage-b").bind_operator(operator) is not None


def test_decorator_scopes_only_declared_methods_and_restores_context_after_exception():
    """
    保留链公开签名，只适配声明方法；嵌套调用和异常结束后恢复外层上下文。
    """
    plugin = Mock()

    @storage_module_invocation("get_folder")
    def call(storage: str, path: Path):
        """
        复现链在同一方法中触发存储和其他模块能力的场景。
        """
        selected = prepare_module_provider_call("get_folder", plugin, (), {"storage": storage, "path": path})
        assert selected is None
        unrelated = prepare_module_provider_call("download", plugin, (), {"storage": storage})
        assert unrelated.kwargs["storage"] == storage
        raise RuntimeError("fixture failure")

    with module_provider_call_policy(StorageModuleCallPolicy("storage-a")):
        with pytest.raises(RuntimeError, match="fixture failure"):
            call("storage-b", Path("/films"))
        outer = prepare_module_provider_call("get_folder", plugin, (), {"storage": "storage-a"})
        assert outer.kwargs["storage"] == "smb"
    assert prepare_module_provider_call("get_folder", plugin, (), {"storage": "storage-a"}).kwargs["storage"] == "storage-a"


@pytest.mark.asyncio
async def test_concurrent_contexts_do_not_exchange_account_identity():
    """
    并发协程分别保留自己的实例策略，退出后不污染调用方上下文。
    """
    plugin = Mock()

    async def prepare(reference):
        """
        主动让出事件循环后再次读取当前协程的策略。
        """
        with module_provider_call_policy(StorageModuleCallPolicy(reference)):
            await asyncio.sleep(0)
            return prepare_module_provider_call("delete_file", plugin, (), {"storage": reference})

    first, second = await asyncio.gather(prepare("storage-a"), prepare("storage-b"))
    assert first.kwargs["storage"] == "smb"
    assert second is None
    assert prepare_module_provider_call("delete_file", plugin, (), {"storage": "storage-b"}) is not None


def test_type_alias_call_freezes_host_account_but_preserves_legacy_result(storage_snapshot):
    """
    宿主调用中途改序不改变账号，旧插件和旧调用方仍使用类型视图，结果对象保持独立。
    """
    cached = FileItem(storage="storage-a", path="/films/", children=[
        FileItem(storage="storage-a", path="/films/a.mkv"),
    ])
    source = FileItem(storage="smb", path="/films/")
    legacy = Mock(return_value=None)
    seen = []

    def host(*, fileitem, recursion):
        """
        模拟网络请求期间配置改序，并返回宿主持有的缓存对象。
        """
        seen.append((fileitem.storage, recursion))
        storage_snapshot.reverse()
        assert fileitem.storage == "storage-a"
        return [cached]

    dispatcher, errors = _dispatcher("list_files", legacy, host)

    @storage_module_invocation("list_files")
    def call(fileitem):
        """
        保持链签名并通过真实调度器执行插件与宿主。
        """
        return dispatcher.dispatch("list_files", fileitem=fileitem, recursion=False)

    result = call(source)
    assert seen == [("storage-a", False)]
    assert legacy.call_args.kwargs["fileitem"].storage == "smb"
    assert result[0].storage == result[0].children[0].storage == "smb"
    assert source.storage == "smb"
    assert cached.storage == cached.children[0].storage == "storage-a"
    errors.assert_not_called()


def test_type_alias_keyword_storage_is_bound_before_host_side_effect(storage_snapshot):
    """
    只有 storage 参数的管理动作同样在入口冻结 ID，之后改序也只操作原账号。
    """
    observed = []

    @storage_module_invocation("storage_manage")
    def manage(storage, action):
        """
        模拟执行有副作用的存储动作。
        """
        storage_snapshot.reverse()
        observed.append((storage, action))
        return {"success": True}

    assert manage(storage="smb", action="reset") == {"success": True}
    assert observed == [("storage-a", "reset")]


def test_legacy_plugin_helper_and_nested_dispatch_keep_entry_primary(storage_snapshot):
    """
    实际调度中的旧插件即使等待期间改序，辅助读配置和嵌套类型调用仍绑定原账号。
    """
    seen = []

    def legacy(*, fileitem, recursion):
        """
        模拟旧插件以类型读取凭据，并在同一请求内再选择存储提供方。
        """
        del recursion
        assert fileitem.storage == "smb"
        storage_snapshot.reverse()
        seen.append(StorageHelper().get_storage("smb").id)
        seen.append(StorageModuleCallPolicy("smb").storage_id)
        return [FileItem(storage="smb", path="/films/a.mkv")]

    dispatcher, errors = _dispatcher("list_files", legacy, Mock())

    @storage_module_invocation("list_files")
    def call(fileitem):
        """
        通过链同款装饰器执行真实模块调度。
        """
        return dispatcher.dispatch("list_files", fileitem=fileitem, recursion=False)

    result = call(FileItem(storage="storage-a", path="/films"))
    assert seen == ["storage-a", "storage-a"]
    assert result[0].storage == "storage-a"
    assert StorageHelper().get_storage("smb").id == "storage-b"
    errors.assert_not_called()


def test_event_selection_and_returned_operator_keep_same_account_after_reorder(storage_snapshot):
    """
    事件监听器及其返回的旧适配器共享入口身份表，延迟执行也不读取新首项。
    """
    selected = []

    def folder(*, path):
        """
        模拟旧适配器延迟以类型读取账号并返回缓存风格文件项。
        """
        selected.append(StorageHelper().get_storage("smb").id)
        return FileItem(storage="smb", path=str(path))

    def event(_kind, data):
        """
        在插件选择过程中改序，随后以旧类型读取配置。
        """
        assert data.storage == "smb"
        storage_snapshot.reverse()
        selected.append(StorageHelper().get_storage("smb").id)
        data.storage_oper = SimpleNamespace(get_folder=folder)
        return SimpleNamespace(event_data=data)

    chain = SimpleNamespace(eventmanager=SimpleNamespace(send_event=event))
    operator = TransferChain._TransferChain__select_storage_oper(chain, "storage-a")
    assert operator.get_folder(path=Path("/films")).storage == "storage-a"
    assert selected == ["storage-a", "storage-a"]
    assert StorageHelper().get_storage("smb").id == "storage-b"


def test_deleted_bound_account_does_not_broadcast_legacy_selection(storage_snapshot):
    """
    绑定账号被删除后，在监听器可能产生副作用之前拒绝重新选择旧类型适配器。
    """
    policy = StorageModuleCallPolicy("smb")
    storage_snapshot.pop(0)
    event = Mock(side_effect=AssertionError("deleted account must not reach plugin selection"))
    with policy.reference_scope():
        chain = SimpleNamespace(eventmanager=SimpleNamespace(send_event=event))
        assert TransferChain._TransferChain__select_storage_oper(chain, "smb") is None
    event.assert_not_called()


@pytest.mark.parametrize("replacement_type", [None, "alipan"])
def test_previously_returned_operator_rejects_deleted_or_retyped_account_before_call(storage_snapshot, replacement_type):
    """
    旧插件已返回的适配器也不能在账号删除或 ID 换型后继续产生副作用。
    """
    action = Mock(return_value=True)
    policy = StorageModuleCallPolicy("storage-a")
    operator = policy.bind_operator(SimpleNamespace(delete=action))
    if replacement_type is None:
        storage_snapshot.pop(0)
    else:
        storage_snapshot[0] = StorageConf(id="storage-a", type=replacement_type)
    with pytest.raises(StorageQueryError, match="不支持指定实例"):
        operator.delete(FileItem(storage="storage-a", path="/same.mkv"))
    action.assert_not_called()


@pytest.mark.asyncio
async def test_async_reference_scopes_and_thread_handoff_keep_separate_primaries(storage_snapshot):
    """
    两个协程及其线程化同步调用各自继承请求身份，返回后无上下文泄漏。
    """
    first = StorageModuleCallPolicy("smb")
    storage_snapshot.reverse()
    second = StorageModuleCallPolicy("smb")

    async def read(policy):
        """
        主动交错并进入标准线程桥，核实上下文未被另一个请求覆盖。
        """
        with policy.reference_scope():
            await asyncio.sleep(0)
            return await asyncio.to_thread(lambda: (
                StorageHelper().get_storage("smb").id, StorageSnapshot.capture().get_id("smb"),
                StorageSnapshot.capture().get_type("storage-b"),
            ))

    assert await asyncio.gather(read(first), read(second)) == [("storage-a", "storage-a", "smb"),
                                                             ("storage-b", "storage-b", "smb")]
    assert StorageHelper().get_storage("smb").id == "storage-b"


def test_capture_inherits_frozen_identity_but_pure_constructor_uses_given_order(storage_snapshot):
    """
    派生请求继承外层首项和类型，配置生命周期仍能按显式新列表构造独立快照。
    """
    storage_snapshot[0].config = {"password": "fixture-not-a-real-secret"}
    outer = StorageModuleCallPolicy("smb")
    with outer.reference_scope():
        storage_snapshot.reverse()
        storage_snapshot.append(StorageConf(id="cloud-new", type="alipan", config={"token": "fixture-token"}))
        captured = StorageSnapshot.capture()
        assert captured.get_id("smb") == "storage-a"
        assert captured.get_aliases("storage-a") == ("storage-a", "smb")
        assert captured.get_aliases("storage-b") == ("storage-b",)
        assert captured.get_type("storage-b") == "smb"
        assert captured.get_id("alipan") == "cloud-new"
        assert StorageSnapshot(storage_snapshot).get_id("smb") == "storage-b"
        assert StorageSnapshot.from_payload(captured.to_payload()).to_payload() == captured.to_payload()
        assert "fixture" not in repr(captured.to_payload())
        payload = captured.to_payload()
        payload["references"]["smb"] = "storage-b"
        payload["types"]["storage-a"] = "changed"
        assert StorageSnapshot.capture().get_id("smb") == "storage-a"
        assert StorageSnapshot.capture().get_type("storage-a") == "smb"
    assert StorageSnapshot.capture().get_id("smb") == "storage-b"


@pytest.mark.parametrize("storage", ["storage-a", "storage-b"])
@pytest.mark.parametrize("replacement_type", [None, "alipan"])
def test_capture_keeps_deleted_or_retyped_account_kind_and_never_retargets(storage_snapshot, storage, replacement_type):
    """
    原首项及第二账号删除或被非法换型后，派生快照仍保留原类型并在副作用前封口。
    """
    outer = StorageModuleCallPolicy("smb")
    with outer.reference_scope():
        index = next(index for index, conf in enumerate(storage_snapshot) if conf.id == storage)
        if replacement_type is None:
            storage_snapshot.pop(index)
        else:
            storage_snapshot[index] = StorageConf(id=storage, type=replacement_type)
        storage_snapshot.append(StorageConf(id="cloud-new", type="alipan"))
        captured = StorageSnapshot.capture()
        assert captured.get_id(storage) == storage
        assert captured.get_id("smb") == "storage-a"
        assert captured.get_type(storage) == "smb"
        assert captured.get_id("alipan") == "cloud-new"
        assert StorageSnapshot.from_payload(captured.to_payload()).to_payload() == captured.to_payload()
        nested = StorageModuleCallPolicy(storage)
        assert nested.storage_id == storage and nested.storage_type == "smb"
        assert not nested.is_valid
        provider = Mock()
        provider.supports_storage_instances = True
        assert nested.prepare_call("delete_file", provider, (), {"fileitem": FileItem(storage=storage, path="/same.mkv")}) is None
        provider.assert_not_called()


def test_explicit_durable_identity_overrides_inherited_scope_and_restores_after_exit(storage_snapshot):
    """
    持久任务自身的冻结身份优先于外层请求，退出嵌套调用后恢复原关系。
    """
    durable = StorageSnapshot(list(reversed(storage_snapshot)))
    with StorageModuleCallPolicy("smb").reference_scope():
        assert StorageSnapshot.capture().get_id("smb") == "storage-a"
        nested = StorageModuleCallPolicy("smb", snapshot=durable)
        with nested.reference_scope():
            assert nested.storage_id == "storage-b"
            assert StorageSnapshot.capture().get_id("smb") == "storage-b"
            assert StorageSnapshot.capture().get_aliases("storage-a") == ("storage-a",)
        assert StorageSnapshot.capture().get_id("smb") == "storage-a"
    assert durable.get_id("smb") == "storage-b"
