"""真实事件调度器与插件绑定的首账号广播兼容和 ID 隔离回归。"""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.plugin.storage import storage_event_scope
from app.application.storage import StorageHelper
from app.runtime.event.binding import EventBindingResolver
from app.runtime.event.dispatch import EventDispatcher
from app.runtime.event.registry import EventRegistry
from app.runtime.events import Event
from app.runtime.extensions.plugin.manager import PluginManager
from app.schemas.event import TransferResultEventData
from app.schemas.file import FileItem
from app.schemas.system import StorageConf
from app.schemas.transfer import TransferInfo
from app.schemas.types import ChainEventType, EventType


class _FileSubscriber:
    """记录旧插件收到的文件视图及回调内可能发生的后续宿主调用。"""

    def __init__(self) -> None:
        """初始化每个插件实例独立的事件和动作记录。"""
        self.events = []
        self.action = lambda _event: None

    def handle(self, event: Event) -> None:
        """保留实际收到的事件，执行用例设置的同步副作用。"""
        self.events.append(event)
        self.action(event)

    async def async_handle(self, event: Event) -> None:
        """跨一次协程调度后复用同步处理，验证调用上下文仍然固定。"""
        await asyncio.sleep(0)
        self.handle(event)


@pytest.fixture(autouse=True)
def configurations(monkeypatch):
    """提供可改序和删除的隔离内存账号，不接触生产数据库或网盘。"""
    items = [StorageConf(id="storage-a", type="u115", name="甲"), StorageConf(id="storage-b", type="u115", name="乙")]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: items))
    return items


def _event(storage="storage-a", *, serialized=False, event_type=EventType.TransferComplete):
    """构造带原始 fileid、子节点和整理目标的公开文件广播形状。"""
    fileitem = FileItem(storage=storage, path="/same/video.mkv", fileid="same-id", children=[
        FileItem(storage=storage, path="/same/child.srt", fileid="child-id", children=None),
    ])
    transfer = TransferInfo(fileitem=fileitem, target_item=fileitem, target_diritem=fileitem)
    payload = {"fileitem": fileitem, "transferinfo": transfer, "extra": "unchanged"}
    if serialized:
        payload = {"fileitem": fileitem.model_dump(), "transferinfo": transfer.model_dump(), "extra": "unchanged"}
    return Event(event_type, payload)


def _dispatcher(plugin, scope=storage_event_scope):
    """由真实插件管理器生成绑定，再交给真实事件实例解析器和调度器。"""
    manager = object.__new__(PluginManager)
    manager._plugins = {_FileSubscriber.__name__: _FileSubscriber}
    manager._running_plugins = {_FileSubscriber.__name__: plugin}
    manager._plugin_runtime = SimpleNamespace(event_scope=scope)
    resolvers = {"plugins": manager.resolve_event_handler_instance}
    binding = EventBindingResolver(lock=threading.Lock(), resolvers=lambda: resolvers)
    errors = Mock()
    registry = EventRegistry(lock=threading.Lock(), broadcast_subscribers=lambda: {}, chain_subscribers=lambda: {},
        disabled_handlers=lambda: set(), disabled_classes=lambda: set())
    dispatcher = EventDispatcher(registry=registry, binding_resolver=binding, event_factory=Event, error_handler=errors,
        async_handle_sink=lambda _handle: True, sync_handle_sink=lambda _callback, _args: True)
    return dispatcher, errors


@pytest.mark.parametrize("mode", ["sync", "sync_strict", "async", "async_strict", "threadpool"])
def test_first_instance_event_has_legacy_type_in_every_invocation_path(mode):
    """同步、异步、严格和线程池入口都只转换当前插件副本，保留原事件身份。"""
    plugin = _FileSubscriber()
    dispatcher, errors = _dispatcher(plugin)
    event = _event()
    if mode == "sync":
        dispatcher.invoke_sync(_FileSubscriber.handle, event)
    elif mode == "sync_strict":
        dispatcher.invoke_sync_strict(_FileSubscriber.handle, event)
    elif mode == "async":
        asyncio.run(dispatcher.invoke_async(_FileSubscriber.async_handle, event))
    elif mode == "async_strict":
        asyncio.run(dispatcher.invoke_async_strict(_FileSubscriber.async_handle, event))
    else:
        asyncio.run(dispatcher.invoke_async_strict(_FileSubscriber.handle, event, run_sync_in_threadpool=True))
    received = plugin.events[0]
    assert received is not event
    assert received.event_id == event.event_id
    assert received.correlation_id == event.correlation_id
    assert received.event_data["fileitem"].storage == "u115"
    assert received.event_data["fileitem"].children[0].storage == "u115"
    assert received.event_data["fileitem"].children[0].children is None
    assert received.event_data["transferinfo"].target_item.storage == "u115"
    assert received.event_data["transferinfo"].target_item.fileid == "same-id"
    assert event.event_data["fileitem"].storage == "storage-a"
    assert event.event_data["transferinfo"].target_item.storage == "storage-a"
    errors.assert_not_called()


@pytest.mark.parametrize("storage", ["storage-b", "storage-deleted"])
@pytest.mark.parametrize("capability,expected", [(None, False), (1, False), ("true", False), (True, True)])
def test_only_explicitly_aware_plugin_receives_secondary_or_deleted_event(storage, capability, expected):
    """第二或已删账号不能假装首项发送给旧插件；新插件仍可消费真实历史身份。"""
    plugin = _FileSubscriber()
    plugin.supports_storage_instances = capability
    dispatcher, errors = _dispatcher(plugin)
    dispatcher.invoke_sync_strict(_FileSubscriber.handle, _event(storage))
    assert bool(plugin.events) is expected
    if expected:
        assert plugin.events[0].event_data["fileitem"].storage == storage
    errors.assert_not_called()


@pytest.mark.parametrize("serialized", [False, True])
def test_aware_and_legacy_handlers_have_separate_payloads(serialized):
    """无论模型还是旧字典形状，旧插件修改文件都不会污染新插件或原始载荷。"""
    event = _event(serialized=serialized)
    legacy, aware = _FileSubscriber(), _FileSubscriber()
    aware.supports_storage_instances = True
    for plugin in (legacy, aware):
        dispatcher, _ = _dispatcher(plugin)
        dispatcher.invoke_sync_strict(_FileSubscriber.handle, event)
    old_item, new_item = (plugin.events[0].event_data["fileitem"] for plugin in (legacy, aware))
    if serialized:
        old_item["storage"] = "mutated"
        assert new_item["storage"] == event.event_data["fileitem"]["storage"] == "storage-a"
    else:
        old_item.storage = "mutated"
        assert new_item.storage == event.event_data["fileitem"].storage == "storage-a"


def test_reorder_during_callback_keeps_helper_and_derived_thread_on_original_account(configurations):
    """回调期间重排不改变旧类型读写的账号；新回调才使用新的首项。"""
    plugin = _FileSubscriber()
    dispatcher, _ = _dispatcher(plugin)
    seen = []

    def reorder(_event):
        """在视图创建后改序，检查当前回调及其线程继承同一身份。"""
        configurations.reverse()
        seen.append(StorageHelper().get_storage_id("u115"))

    plugin.action = reorder
    asyncio.run(dispatcher.invoke_async_strict(_FileSubscriber.handle, _event(), run_sync_in_threadpool=True))
    assert seen == ["storage-a"]
    assert StorageHelper().get_storage_id("u115") == "storage-b"
    dispatcher.invoke_sync_strict(_FileSubscriber.handle, _event("storage-a"))
    assert len(plugin.events) == 1


def test_deletion_during_callback_never_falls_back_to_sibling(configurations):
    """旧回调拿到类型后账号被删，后续 helper 不允许转到兄弟账号。"""
    plugin = _FileSubscriber()
    dispatcher, _ = _dispatcher(plugin)
    seen = []

    def delete(_event):
        """移除已绑定账号后验证类型引用不再解析到新首项。"""
        configurations.pop(0)
        seen.append(StorageHelper().get_storage("u115"))

    plugin.action = delete
    dispatcher.invoke_sync_strict(_FileSubscriber.handle, _event())
    assert seen == [None]


def test_composite_cross_account_event_is_not_partially_rewritten_for_legacy():
    """同类型跨账号整理结果不能只投影源而让旧插件误处理另一个目标。"""
    event = _event()
    event.event_data["transferinfo"].target_item = FileItem(storage="storage-b", path="/same/video.mkv")
    with storage_event_scope(_FileSubscriber(), event) as projected:
        assert projected is None
    assert event.event_data["fileitem"].storage == "storage-a"


def test_typed_payload_and_other_events_preserve_original_contract():
    """真实 BaseEventData 继续保持模型类型；链式回写和普通广播不做投影。"""
    event = _event()
    event.event_data = TransferResultEventData(**event.event_data)
    with storage_event_scope(_FileSubscriber(), event) as projected:
        assert isinstance(projected.event_data, TransferResultEventData)
        assert projected.event_data.fileitem.storage == "u115"
    for kind in (ChainEventType.TransferRename, EventType.ConfigChanged):
        other = _event(event_type=kind)
        with storage_event_scope(_FileSubscriber(), other) as projected:
            assert projected is other


def test_owner_scope_is_optional_and_host_binding_is_unchanged():
    """未注入业务视图的宿主或旧装配，仍使用事件总线原合同。"""
    event = _event()
    plugin = _FileSubscriber()
    dispatcher, errors = _dispatcher(plugin, scope=None)
    dispatcher.invoke_sync_strict(_FileSubscriber.handle, event)
    assert plugin.events == [event]
    assert plugin.events[0] is event
    assert plugin.events[0].event_data["fileitem"].storage == "storage-a"
    errors.assert_not_called()


@pytest.mark.parametrize("kind", [EventType.TransferComplete, EventType.TransferFailed,
    EventType.SubtitleTransferComplete, EventType.SubtitleTransferFailed,
    EventType.AudioTransferComplete, EventType.AudioTransferFailed, EventType.MetadataScrape])
def test_all_public_file_broadcasts_share_the_same_first_instance_boundary(kind):
    """影视、字幕、音乐整理与刮削广播共用同一首项规则，第二账号不部分投影。"""
    with storage_event_scope(_FileSubscriber(), _event(event_type=kind)) as projected:
        assert projected.event_data["fileitem"].storage == "u115"
    with storage_event_scope(_FileSubscriber(), _event("storage-b", event_type=kind)) as projected:
        assert projected is None


def test_aware_plugin_resolves_old_payload_alias_to_exact_id():
    """旧发件箱保存的类型仅在消费副本上固定 ID，原始可重放载荷保持不变。"""
    plugin = _FileSubscriber()
    plugin.supports_storage_instances = True
    event = _event("u115")
    with storage_event_scope(plugin, event) as projected:
        assert projected.event_data["fileitem"].storage == "storage-a"
    assert event.event_data["fileitem"].storage == "u115"


def test_bound_storage_attribute_does_not_opt_legacy_plugin_into_composite_events():
    """普通插件恰有 storage 属性不等于声明支持所有源目标账号。"""
    plugin = _FileSubscriber()
    plugin.storage = "storage-b"
    with storage_event_scope(plugin, _event("storage-b")) as projected:
        assert projected is None


def test_exception_restores_storage_context(configurations):
    """严格回调异常保留原传播语义，账号别名上下文必须在错误后退出。"""
    plugin = _FileSubscriber()
    dispatcher, errors = _dispatcher(plugin)

    def fail(_event):
        """改序后抛出错误，验证作用域的 finally 清理。"""
        configurations.reverse()
        raise RuntimeError("callback failed")

    plugin.action = fail
    with pytest.raises(RuntimeError, match="callback failed"):
        dispatcher.invoke_sync_strict(_FileSubscriber.handle, _event())
    assert StorageHelper().get_storage_id("u115") == "storage-b"
    errors.assert_called_once()
