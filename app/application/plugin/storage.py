"""为公开文件广播事件提供插件局部的存储身份兼容视图。"""

from collections.abc import Iterator
from contextlib import contextmanager
from copy import copy
from typing import Any

from app.application.storage import StorageModuleCallPolicy, StorageSnapshot
from app.schemas.event import BaseEventData
from app.schemas.file import FileItem
from app.schemas.transfer import TransferInfo
from app.schemas.types import EventType

_FILE_EVENTS = frozenset({
    EventType.TransferComplete, EventType.TransferFailed,
    EventType.SubtitleTransferComplete, EventType.SubtitleTransferFailed,
    EventType.AudioTransferComplete, EventType.AudioTransferFailed,
    EventType.MetadataScrape,
})


class _UnsupportedStorageEvent(ValueError):
    """标记旧处理器不能安全解释的第二账号或失效账号，不作为投递失败重试。"""


class _StorageEventProjection:
    """在同一纯身份快照内复制文件 DTO，普通媒体对象和原始持久载荷保持原样。"""

    def __init__(self, plugin: Any, snapshot: StorageSnapshot) -> None:
        """记录显式多实例能力和当前调用快照，不缓存任何连接配置。"""
        self._plugin = plugin
        self._snapshot = snapshot
        self._aware = getattr(plugin, "supports_storage_instances", False) is True
        self._references: dict[str, str] = {}

    def reference(self, storage: Any) -> Any:
        """首实例投影为类型；后续实例只交给显式支持 ID 的插件处理。"""
        if not isinstance(storage, str) or not storage:
            return storage
        if storage not in self._references:
            if self._aware:
                self._references[storage] = self._snapshot.get_id(storage)
            else:
                policy = StorageModuleCallPolicy(storage, snapshot=self._snapshot)
                reference = policy.get_provider_reference(self._plugin, allow_bound_instance=False)
                if reference is None:
                    raise _UnsupportedStorageEvent
                self._references[storage] = reference
        return self._references[storage]

    def payload(self, value: Any) -> Any:
        """复制已知文件和整理 DTO，也兼容旧字典序列化形状，不改写磁盘记录。"""
        if isinstance(value, FileItem):
            return value.model_copy(deep=True, update={
                "storage": self.reference(value.storage),
                "children": self.payload(value.children),
            })
        if isinstance(value, TransferInfo):
            return value.model_copy(deep=True, update={
                key: self.payload(getattr(value, key))
                for key in ("fileitem", "target_item", "target_diritem")
            })
        if isinstance(value, BaseEventData):
            return value.model_copy(update={key: self.payload(item) for key, item in value.__dict__.items()})
        if isinstance(value, dict):
            result = {key: self.payload(item) for key, item in value.items()}
            if "storage" in value and ("path" in value or "fileid" in value):
                result["storage"] = self.reference(value["storage"])
            return result
        if isinstance(value, list):
            return [self.payload(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.payload(item) for item in value)
        return value


@contextmanager
def storage_event_scope(plugin: Any, event: Any) -> Iterator[Any | None]:
    """冻结单个插件广播回调的账号；总线、宿主与其它插件始终保留自己的载荷。"""
    if event.event_type not in _FILE_EVENTS:
        yield event
        return
    policy = StorageModuleCallPolicy("local")
    with policy.reference_scope():
        projection = _StorageEventProjection(plugin, StorageSnapshot.capture())
        try:
            payload = projection.payload(event.event_data)
        except _UnsupportedStorageEvent:
            yield None
            return
        isolated = copy(event)
        isolated.event_data = payload
        yield isolated
