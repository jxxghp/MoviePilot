"""
存储实例身份、旧配置兼容和原子配置更新。

实例 ID 精确匹配，旧类型索引按配置顺序匹配首项；读取旧配置只补充视图，不写入数据库。
"""

import inspect
import re
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from functools import partial, wraps
from typing import Any, Callable, Iterator, Mapping, Optional, ParamSpec, Sequence, TypeVar, cast
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.application.configuration import (
    SystemConfigService,
    SystemConfigWriteResult,
    get_configured_system_config,
)
from app.runtime.invocation import ModuleProviderInvocation, module_provider_call_policy
from app.schemas.exception import StorageQueryError
from app.schemas.file import FileItem, FileItemQueryResult
from app.schemas.system import StorageConf, TransferDirectoryConf
from app.schemas.types import StorageSchema, SystemConfigKey

# ID 也用于 URI、监控和持久化任务，禁止路径或协议分隔符，并限制公开身份长度。
_INSTANCE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}\Z")
_GENERATED_ID_PREFIX = "storage-"
# 完整版遗留的内置类型仅用于识别旧数据，避免旧路径交给其他账号或本地文件系统。
_RETIRED_STORAGE_TYPES = frozenset({"rclone"})


def is_retired_storage(storage_type: Optional[str]) -> bool:
    """
    判断是否为完整版本的内置存储标识，不限制其他插件自定义类型。
    """
    return (storage_type or "").casefold() in _RETIRED_STORAGE_TYPES


_T = TypeVar("_T")
_P = ParamSpec("_P")
# 请求上下文只持有身份及类型；凭据始终从最新配置精确读取。
_storage_reference_overrides: ContextVar[Mapping[str, str]] = ContextVar("storage_reference_overrides", default={})
_storage_snapshot_overrides: ContextVar[Optional["StorageSnapshot"]] = ContextVar("storage_snapshot_overrides", default=None)


def _storage_record(value: Any) -> dict[str, Any]:
    """
    校验一条配置并保留省略字段、空值和插件扩展，不借模型转储重写旧数据。
    """
    if isinstance(value, StorageConf):
        return value.model_dump(exclude_unset=True)
    if not isinstance(value, dict):
        raise ValueError("存储配置项必须是对象")
    StorageConf.model_validate(value)
    return dict(value)


def _legacy_storage_id(storage_type: Optional[str], ordinal: int) -> str:
    """
    为无 ID 的旧配置生成确定性身份，不使用凭据、路径或可变名称参与计算。
    """
    if storage_type == "local":
        return "local"
    identity = uuid5(NAMESPACE_URL, f"moviepilot/storage/{storage_type}/{ordinal}")
    return f"{_GENERATED_ID_PREFIX}{identity.hex}"


def _matching_previous_storage(
    record: dict[str, Any], previous: list[dict[str, Any]], used: set[str],
) -> Optional[dict[str, Any]]:
    """
    为旧客户端未回传 ID 的记录找回原身份，先匹配唯一同名项，再按同类型顺序匹配。
    """
    candidates = [
        item for item in previous
        if item.get("type") == record.get("type") and item["id"] not in used
    ]
    named = [item for item in candidates if item.get("name") == record.get("name")]
    if len(named) == 1:
        return named[0]
    return candidates[0] if candidates else None


def _validate_storage_id(record: dict[str, Any], storage_types: set[str]) -> None:
    """
    拒绝重复命名空间、路径型 ID 和伪装成本地存储的远端身份。
    """
    instance_id = record["id"]
    if not isinstance(instance_id, str) or not _INSTANCE_ID_PATTERN.fullmatch(instance_id):
        raise ValueError("存储实例 ID 必须是 1 至 48 位字母、数字、点、下划线或连字符")
    if len(instance_id) == 1 and instance_id.isascii() and instance_id.isalpha():
        raise ValueError("存储实例 ID 不能是单个英文字母，避免与 Windows 盘符冲突")
    if record.get("type") == "local":
        if instance_id != "local":
            raise ValueError("本地存储实例 ID 必须是 local")
    elif instance_id == "local" or instance_id in storage_types:
        raise ValueError("远程存储实例 ID 不能与存储类型相同")


def normalize_storage_configurations(
    value: Any, previous: Any = None,
) -> Optional[list[dict[str, Any]]]:
    """
    补齐稳定 ID，并在旧客户端保存缺少 ID 的列表时延续原记录身份和扩展字段。

    :param value: 新配置列表；None 和空列表保持各自语义
    :param previous: 当前已保存的列表，仅用于兼容旧客户端省略的身份及扩展字段
    :return: 独立的配置字典列表，不修改传入值
    :raises ValueError: 列表结构、实例 ID、重复本地存储或同一 ID 的提供方变更无效
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("存储配置必须是数组或 null")
    records = [_storage_record(item) for item in value]
    old = (normalize_storage_configurations(previous) or []) if previous is not None else []
    old_by_id = {item["id"]: item for item in old}
    storage_types = set(_RETIRED_STORAGE_TYPES) | {item.value for item in StorageSchema} | {
        str(item["type"]) for item in records if item.get("type")
    }
    ordinals: dict[Optional[str], int] = defaultdict(int)
    used: set[str] = set()
    result = []
    for record in records:
        storage_type = record.get("type")
        ordinal = ordinals[storage_type]
        ordinals[storage_type] += 1
        original = (
            old_by_id.get(record["id"]) if record.get("id")
            else _matching_previous_storage(record, old, used)
        )
        if original is not None:
            if original.get("type") != storage_type:
                raise ValueError("存储实例的类型不能修改，请新增存储实例")
            record = {**original, **record, "id": original["id"]}
        record["id"] = record.get("id") or _legacy_storage_id(storage_type, ordinal)
        _validate_storage_id(record, storage_types)
        if record["id"] in used:
            raise ValueError("存储实例 ID 不能重复")
        used.add(record["id"])
        result.append(record)
    if ordinals.get("local", 0) > 1:
        raise ValueError("本地存储只能添加一个实例")
    return result


def _find_storage_record(
    records: list[dict[str, Any]], storage: str,
) -> Optional[dict[str, Any]]:
    """
    优先匹配请求已固定的实例；无请求绑定时，旧类型仍返回当前列表首项。
    """
    overrides = _storage_reference_overrides.get()
    reference = overrides.get(storage, storage)
    return next(
        (item for item in records if item["id"] == reference),
        next((item for item in records if item.get("type") == storage), None) if storage not in overrides else None,
    )


def _active_storages(value: Any) -> Optional[list[dict[str, Any]]]:
    """
    对读接口和配置事件仅提供可用实例，保持未配置与显式空列表的差异。
    """
    records = normalize_storage_configurations(value)
    return None if records is None else [item for item in records if not is_retired_storage(item.get("type"))]


def _restore_inactive_storages(value: Any, current: Any) -> Any:
    """
    在写锁内保留旧实例及凭据，禁止新配置覆盖其身份或重新启用退役类型。
    """
    if any(is_retired_storage(item.get("type")) for item in value or []):
        raise ValueError("Lite 不支持该内置存储类型，请改用其他存储或本地挂载")
    inactive = [item for item in current or [] if is_retired_storage(item.get("type"))]
    if not inactive:
        return value
    return normalize_storage_configurations([*(value or []), *inactive])


class StorageAwareSystemConfigService(SystemConfigService):
    """
    为通用配置端口补充存储身份读视图和事务内的旧客户端写入兼容。
    """

    def get(self, key: Any = None) -> Any:
        """
        只规范化返回的存储快照，不在读取单项或全部配置时迁移数据库。
        """
        value = super().get(key)
        if key == SystemConfigKey.Storages or key == SystemConfigKey.Storages.value:
            return _active_storages(value)
        if key is None and isinstance(value, dict) and SystemConfigKey.Storages.value in value:
            return {**value, SystemConfigKey.Storages.value: _active_storages(value[SystemConfigKey.Storages.value])}
        return value

    def storage_identities(self) -> list[StorageConf]:
        """
        仅为旧任务解析保留退役实例的 ID 和类型，永不向调用方提供其连接配置。
        """
        records = normalize_storage_configurations(super().get(SystemConfigKey.Storages))
        return [StorageConf(id=item["id"], type=item.get("type")) if is_retired_storage(item.get("type"))
                else StorageConf(**item) for item in records or []]

    def normalize_value(self, key: Any, value: Any) -> Any:
        """
        对原子配置操作同样校验存储列表，保留其他配置原有的规范化策略。
        """
        value = super().normalize_value(key, value)
        if key == SystemConfigKey.Storages or key == SystemConfigKey.Storages.value:
            return normalize_storage_configurations(value)
        return value

    def update_atomically_with_normalized_value(
        self, key: Any, mutation: Callable[[Any], tuple[_T, Any]],
    ) -> tuple[_T, Any]:
        """
        存储条件更新使用与 get 一致的身份视图，保持 revision 校验与按 ID 修改有效。

        :param key: 系统配置键
        :param mutation: 根据事务内旧值返回业务结果和候选配置
        :return: 业务结果及交给持久化端口的规范化值
        """
        if key != SystemConfigKey.Storages and key != SystemConfigKey.Storages.value:
            return super().update_atomically_with_normalized_value(key, mutation)

        def reconcile(current: Any) -> tuple[_T, Any]:
            """
            在锁内投影旧身份，并在提交前保留调用方省略的配置和扩展字段。
            """
            result, value = mutation(_active_storages(current))
            normalized = normalize_storage_configurations(value, previous=current)
            return result, _restore_inactive_storages(normalized, current)

        result, stored = super().update_atomically_with_normalized_value(key, reconcile)
        return result, _active_storages(stored)

    def _storage_mutation(
        self, key: Any, value: Any,
    ) -> Callable[[Any, Any], tuple[SystemConfigWriteResult, Any]]:
        """
        创建在写锁内与最新值协调身份和省略字段的纯变更回调。
        """
        def mutate(_session: Any, current: Any) -> tuple[SystemConfigWriteResult, Any]:
            """
            返回实际保存的配置和变更状态，避免异步通知使用旧客户端的原始值。
            """
            normalized = self.normalize_value(key, normalize_storage_configurations(value, previous=current))
            stored = _restore_inactive_storages(normalized, current)
            result = SystemConfigWriteResult(
                changed=True if stored != current else None,
                normalized_value=normalized,
            )
            return result, stored

        return mutate

    def set_with_normalized_value(self, key: Any, value: Any) -> SystemConfigWriteResult:
        """
        存储列表在原子事务内协调旧身份；元数据写入省略 config 时保留最新凭据。
        """
        if key == SystemConfigKey.Storages or key == SystemConfigKey.Storages.value:
            return self._writer.update_atomically(key, self._storage_mutation(key, value))
        return super().set_with_normalized_value(key, value)

    async def async_set_with_normalized_value(self, key: Any, value: Any) -> SystemConfigWriteResult:
        """
        在线程化事务内保存存储，并把同一份规范化结果交给配置事件发布器。
        """
        if key == SystemConfigKey.Storages or key == SystemConfigKey.Storages.value:
            if self._async_executor is None:
                raise RuntimeError("系统配置异步数据库执行端口尚未配置")
            return await self._async_executor.run(partial(self.set_with_normalized_value, key, value))
        return await super().async_set_with_normalized_value(key, value)


class StorageSnapshot:
    """
    冻结一次业务请求的实例、提供方和首项别名，不持有连接配置或账号凭据。

    :ivar _ids: 精确实例及首项类型别名到 ID 的独立映射
    :ivar _types: 精确实例及类型别名到提供方类型的独立映射
    """

    def __init__(self, storages: Sequence[StorageConf]) -> None:
        """
        从同一有序配置视图提取身份，随后配置改序不会改变本次解析。

        :param storages: 当前存储配置快照；只复制 ID 和类型
        """
        ordinals: dict[Optional[str], int] = defaultdict(int)
        resolved: list[tuple[str, Optional[str]]] = []
        for item in storages:
            ordinal = ordinals[item.type]
            ordinals[item.type] += 1
            instance_id = item.id or (_legacy_storage_id(item.type, ordinal) if item.type else None)
            if instance_id:
                resolved.append((instance_id, item.type))
        self._ids = {instance_id: instance_id for instance_id, _ in resolved}
        self._types = {instance_id: storage_type or instance_id for instance_id, storage_type in resolved}
        for instance_id, storage_type in resolved:
            if storage_type:
                self._ids.setdefault(storage_type, instance_id)
                self._types.setdefault(storage_type, storage_type)

    @classmethod
    def capture(
        cls, storages: Optional[Sequence[StorageConf]] = None, *, snapshot: Optional["StorageSnapshot"] = None,
    ) -> "StorageSnapshot":
        """
        捕获当前请求身份，派生任务继承外层关系，显式持久快照具有最高优先级。

        纯构造器仍只解释传入列表，供配置生命周期按最新顺序重建；本方法才读取请求上下文。
        只合并独立字符串表，删除账号的身份和原类型保留，后续能力校验会拒绝已失效账号。

        :param storages: 已读取的当前配置，避免同一入口重复取样；省略时只读取一次
        :param snapshot: 已冻结任务的身份表；不修改该对象或重新推导其首项
        :return: 无连接配置、名称或凭据的独立请求快照
        """
        captured = cls(storages if storages is not None else StorageHelper.get_storagies())
        for inherited in (_storage_snapshot_overrides.get(), snapshot):
            if inherited is not None:
                captured._ids.update(inherited._ids)
                captured._types.update(inherited._types)
        for reference, instance_id in tuple(captured._ids.items()):
            if reference != instance_id and captured._types[reference] != captured._types.get(instance_id):
                del captured._ids[reference]
                del captured._types[reference]
        for reference, instance_id in tuple(captured._ids.items()):
            if reference == instance_id:
                kind = captured._types[reference]
                captured._ids.setdefault(kind, reference)
                captured._types.setdefault(kind, kind)
        return captured

    @property
    def references(self) -> dict[str, str]:
        """
        返回独立解析表，调用方修改副本不会污染本次快照。
        """
        return dict(self._ids)

    @property
    def has_remote_instances(self) -> bool:
        """
        判断是否需要持久保存远端身份，本地单例不增加旧规划输入的字段。
        """
        return any(reference != "local" for reference in self._ids.values())

    @property
    def legacy_snapshot_aliases(self) -> dict[str, str]:
        """
        为旧无 ID 单实例配置的原账号提供缓存兼容键，改序不转移历史基线。

        首账号的确定性旧 ID 独立于当前排序；新建账号和后来成为首项的账号不能继承旧快照。

        :return: 仅包含原单实例身份到旧提供方类型的独立映射
        """
        return {reference: self._types[reference] for reference, instance_id in self._ids.items()
                if reference == instance_id and reference != "local"
                and reference == _legacy_storage_id(self._types[reference], 0)}

    def to_payload(self) -> dict[str, Any]:
        """
        导出无凭据的版本化身份表，显式保存首项映射而不依赖 JSON 键顺序。

        :return: 可独立修改的身份及提供方映射
        """
        return {"version": 1, "references": dict(self._ids), "types": dict(self._types)}

    @classmethod
    def from_payload(cls, payload: Any) -> "StorageSnapshot":
        """
        严格恢复已冻结的身份关系，不读取当前账号配置或重新推导首项。

        :param payload: 新整理输入携带的版本化身份表
        :return: 只持有独立字符串映射的请求快照
        :raises ValueError: 版本、映射形状或首项与提供方关系无效
        """
        if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
            raise ValueError("整理存储身份快照版本无效")
        references, types = payload.get("references"), payload.get("types")
        if not isinstance(references, dict) or not isinstance(types, dict):
            raise ValueError("整理存储身份快照必须包含字符串映射")
        if not all(all(
            isinstance(key, str) and key and isinstance(value, str) and value
            for key, value in mapping.items()
        ) for mapping in (references, types)):
            raise ValueError("整理存储身份快照必须包含字符串映射")
        if set(references) != set(types):
            raise ValueError("整理存储身份快照的身份与类型不完整")
        for reference, instance_id in references.items():
            kind = types[reference]
            if ((reference == instance_id and not _INSTANCE_ID_PATTERN.fullmatch(reference))
                    or references.get(instance_id) != instance_id
                    or types.get(instance_id) != kind
                    or (reference != instance_id and reference != kind)
                    or types.get(kind) != kind
                    or types.get(references.get(kind)) != kind
                    or ((instance_id == "local") != (kind == "local"))):
                raise ValueError("整理存储身份快照的首项或提供方关系无效")
        snapshot = cls(())
        snapshot._ids = dict(references)
        snapshot._types = dict(types)
        return snapshot

    def get_id(self, storage: str) -> str:
        """
        解析已知别名，未登记的旧插件引用原样保留，不回落其他账号。

        :param storage: 精确实例 ID 或旧类型引用
        :return: 本次请求绑定的存储身份
        """
        return self._ids.get(storage, storage)

    def get_type(self, storage: str) -> str:
        """
        查询快照中的提供方类型，未知引用保持原样。

        :param storage: 精确实例 ID 或旧类型引用
        :return: 已登记的提供方类型或原引用
        """
        return self._types.get(storage, storage)

    def get_aliases(self, storage: str) -> tuple[str, ...]:
        """
        提供旧数据兼容查找键，只有首实例可附带其提供方类型。

        :param storage: 本次请求的存储引用
        :return: 精确 ID 优先的查找键；第二实例绝不包含首项类型别名
        """
        storage_id = self.get_id(storage)
        storage_type = self.get_type(storage)
        if storage_type != storage_id and self.get_id(storage_type) == storage_id:
            return storage_id, storage_type
        return (storage_id,)

    def bind_fileitem(self, fileitem: FileItem) -> FileItem:
        """
        固定新请求文件树的身份，保留原对象、字段和空子节点语义。

        :param fileitem: 尚未持久准入的文件项；不能用来重写旧冻结计划
        :return: 身份有变化时返回独立副本，否则返回原对象
        """
        updates: dict[str, Any] = {}
        if fileitem.storage and self.get_id(fileitem.storage) != fileitem.storage:
            updates["storage"] = self.get_id(fileitem.storage)
        if fileitem.children:
            children = [self.bind_fileitem(child) for child in fileitem.children]
            if any(bound is not original for bound, original in zip(children, fileitem.children)):
                updates["children"] = children
        return fileitem.model_copy(update=updates) if updates else fileitem

    def bind_directory(self, directory: TransferDirectoryConf) -> TransferDirectoryConf:
        """
        固定新请求的下载和媒体库账号，不改变目录或分类规则。

        :param directory: 本次选中的目录配置
        :return: 仅在存储引用改变时生成独立配置副本
        """
        updates = {
            key: self.get_id(value) for key in ("storage", "library_storage")
            if (value := getattr(directory, key)) and self.get_id(value) != value
        }
        return directory.model_copy(update=updates) if updates else directory

    @staticmethod
    def _copy_payload(value: Any) -> Any:
        """
        复制普通或只读 JSON 容器，不调用历史冻结容器拒绝的写入和重建方法。

        :param value: 原始快照值；非 JSON 扩展值沿用深复制行为
        :return: 独立的可投影副本，不修改历史快照
        """
        if isinstance(value, dict):
            return {key: StorageSnapshot._copy_payload(item) for key, item in value.items()}
        if isinstance(value, list):
            return [StorageSnapshot._copy_payload(item) for item in value]
        return deepcopy(value)

    def bind_fileitem_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """
        固定尚未准入的原始文件快照，不补默认字段或丢失插件扩展。

        :param payload: 新任务已有的文件 JSON 快照
        :return: 只替换存储引用、保留其余字段的深副本
        """
        bound: dict[str, Any] = self._copy_payload(payload)
        if isinstance(storage := bound.get("storage"), str):
            bound["storage"] = self.get_id(storage)
        if isinstance(children := bound.get("children"), list):
            bound["children"] = [self.bind_fileitem_payload(child) if isinstance(child, dict) else child
                                 for child in children]
        return bound

    def bind_directory_payload(self, payload: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """
        固定尚未准入的目录快照，保留省略、空值及未知字段。

        :param payload: 新任务已有的目录 JSON 快照；未选择时为 None
        :return: 仅替换已提供存储引用的深副本，None 保持原样
        """
        if payload is None:
            return None
        bound: dict[str, Any] = self._copy_payload(payload)
        for key in ("storage", "library_storage"):
            if isinstance(storage := bound.get(key), str):
                bound[key] = self.get_id(storage)
        return bound


class StorageHelper:
    """
    按实例 ID 或旧类型别名管理存储，所有写入只修改事务内的最新配置。
    """

    @staticmethod
    def get_storagies() -> list[StorageConf]:
        """
        按配置顺序读取存储，保留旧插件使用的历史方法拼写。

        旧数据的确定性 ID 仅存在于返回视图，读取不会迁移或重写数据库。
        """
        service = get_configured_system_config()
        if isinstance(service, StorageAwareSystemConfigService):
            return service.storage_identities()
        value = service.get(SystemConfigKey.Storages)
        return [StorageConf(**item) for item in normalize_storage_configurations(value) or []]

    def get_storage(self, storage: str) -> Optional[StorageConf]:
        """
        精确读取实例；类型在本次请求内固定首项，其他调用按当前配置顺序取首项。
        """
        storages = self.get_storagies()
        overrides = _storage_reference_overrides.get()
        reference = overrides.get(storage, storage)
        return next(
            (item for item in storages if item.id == reference),
            next((item for item in storages if item.type == storage), None) if storage not in overrides else None,
        )

    def get_storage_id(self, storage: str) -> str:
        """
        返回已配置实例的稳定 ID；未登记的旧插件类型原样保留，交由提供方决定是否支持。
        """
        conf = self.get_storage(storage)
        return (conf.id or storage) if conf is not None else _storage_reference_overrides.get().get(storage, storage)

    def get_storage_type(self, storage: str) -> str:
        """
        返回实例的提供方类型；未知标识原样返回，不猜测或回落其他账号。
        """
        conf = self.get_storage(storage)
        return (conf.type or storage) if conf is not None else storage

    @staticmethod
    def get_storage_references() -> dict[str, str]:
        """
        从一份配置快照生成精确 ID 和类型首项的解析表，供同一次权限或目录匹配使用。

        :return: 所有已配置 ID 及类型别名到稳定 ID 的映射；未知引用由调用方原样保留
        """
        return StorageSnapshot.capture().references

    def is_same_storage(self, left: Optional[str], right: Optional[str]) -> bool:
        """
        比较实例身份，使旧类型别名和对应首实例 ID 可匹配，两个不同账号始终区分。
        """
        if left == right:
            return True
        if not left or not right:
            return False
        references = self.get_storage_references()
        return references.get(left, left) == references.get(right, right)

    def set_storage(self, storage: str, conf: dict[str, object]) -> None:
        """
        原子替换指定实例的连接配置，旧类型调用只更新首项并保留所有兄弟实例。

        未登记的类型延续旧版首次写入即创建行为；未知实例 ID 禁止创建伪类型。
        """
        def mutate(current: Any) -> tuple[None, list[dict[str, Any]]]:
            """
            在配置写锁内只替换目标记录的 config，避免并发令牌刷新覆盖其他实例。
            """
            records = normalize_storage_configurations(current) or []
            record = _find_storage_record(records, storage)
            if record is None:
                if storage in _storage_reference_overrides.get() or storage.startswith(_GENERATED_ID_PREFIX):
                    raise ValueError("存储实例不存在")
                record = {"type": storage, "config": conf}
                records.append(record)
            else:
                record["config"] = conf
            return None, normalize_storage_configurations(records) or []

        get_configured_system_config().update_atomically(SystemConfigKey.Storages, mutate)

    def add_storage(self, storage: str, name: str, conf: dict[str, object]) -> None:
        """
        原子新增独立存储并生成不可变 ID，保留旧插件的三参数调用及空返回契约。
        """
        def mutate(current: Any) -> tuple[None, list[dict[str, Any]]]:
            """
            把新实例追加到最新列表，既不覆盖同类型配置也不改变首项顺序。
            """
            records = normalize_storage_configurations(current) or []
            instance_id = "local" if storage == "local" else f"{_GENERATED_ID_PREFIX}{uuid4().hex}"
            records.append({"id": instance_id, "type": storage, "name": name, "config": conf})
            return None, normalize_storage_configurations(records) or []

        get_configured_system_config().update_atomically(SystemConfigKey.Storages, mutate)

    def reset_storage(self, storage: str) -> None:
        """
        原子清空指定实例的连接配置，旧类型调用只清空首项，保留名称、ID 和扩展字段。
        """
        def mutate(current: Any) -> tuple[None, list[dict[str, Any]]]:
            """
            只清除匹配项，未知实例不回落其他账号，也不创建新记录。
            """
            records = normalize_storage_configurations(current) or []
            record = _find_storage_record(records, storage)
            if record is not None:
                record["config"] = {}
            elif storage in _storage_reference_overrides.get():
                raise ValueError("存储实例不存在")
            return None, records

        get_configured_system_config().update_atomically(SystemConfigKey.Storages, mutate)


def _storage_reference_view(value: Any, aliases: set[str], reference: str, *, strict: bool = False) -> Any:
    """
    只复制文件项和严格查询回执中的存储引用，不修改插件缓存、路径或普通业务字典。
    """
    if isinstance(value, FileItem):
        if value.storage not in aliases:
            if strict:
                raise StorageQueryError("存储插件返回了不属于请求实例的文件项")
            return value
        return value.model_copy(update={
            "storage": reference,
            "children": _storage_reference_view(value.children, aliases, reference, strict=strict),
        }, deep=True)
    if isinstance(value, FileItemQueryResult):
        return value.model_copy(update={
            "item": _storage_reference_view(value.item, aliases, reference, strict=strict),
        })
    if isinstance(value, list):
        return [_storage_reference_view(item, aliases, reference, strict=strict) for item in value]
    if isinstance(value, tuple):
        return tuple(_storage_reference_view(item, aliases, reference, strict=strict) for item in value)
    return value


@dataclass(slots=True)
class SnapshotOutput:
    """
    仅用于监控与内置存储之间的逐条写入。第三方仍收到上次快照字典。
    """

    write: Callable[[str, Any], None]
    retain: Callable[[str], None]
    previous: Callable[[], dict[str, Any] | None]


class StorageModuleCallPolicy:
    """
    给旧插件提供首实例的类型视图，后续实例只交给明确支持实例的插件或绑定适配器。

    不增加插件方法参数，不修改宿主模块收到的稳定 ID，也不把第二账号静默回落到首项。

    :ivar _references: 本次调用及外层请求继承的精确 ID 和首项别名；不持有配置或凭据
    :ivar _configured: 入口是否存在宿主配置；已删除或换型的账号必须在插件副作用前拒绝
    """

    def __init__(
        self, storage: str, *, methods: Optional[Sequence[str]] = None,
        snapshot: Optional[StorageSnapshot] = None,
    ) -> None:
        """
        从一次配置快照冻结本次插件调用的账号与首项判断。

        :param storage: 调用方原始引用，允许稳定 ID 或旧类型别名
        :param methods: 本次模块方法集合；设置后不影响内部触发的其他模块能力
        :param snapshot: 持久任务已冻结的身份表；提供时覆盖当前首项关系
        """
        storages = StorageHelper.get_storagies()
        inherited = _storage_reference_overrides.get()
        self._snapshot = StorageSnapshot.capture(storages, snapshot=snapshot)
        self._references = self._snapshot.references
        reference = self._references.get(storage, storage)
        conf = next((item for item in storages if item.id == reference), None)
        self.storage = storage
        self.storage_id = (conf.id or reference) if conf else reference
        self.storage_type = (conf.type or storage) if conf else storage
        if storage in self._references:
            self.storage_type = self._snapshot.get_type(storage)
        self._configured = conf is not None or storage in self._references
        self.is_primary = conf is None or self._references.get(self.storage_type) == self.storage_id
        self._valid = conf is not None or (
            storage not in inherited and storage not in inherited.values() and not storage.startswith(_GENERATED_ID_PREFIX)
        )
        self._methods = frozenset(methods) if methods is not None else None

    @property
    def is_valid(self) -> bool:
        """
        返回请求身份是否仍可选择提供方，已删除的绑定账号不得触发旧插件选择事件。
        """
        if is_retired_storage(self.storage_type):
            return False
        return self._valid and (not self._configured or any(
            item.id == self.storage_id and (item.type or item.id) == self.storage_type
            for item in StorageHelper.get_storagies()
        ))

    @contextmanager
    def reference_scope(self) -> Iterator[None]:
        """
        让旧插件的类型读写沿用请求入口账号，嵌套、异常及并发退出时恢复原上下文。

        :yields: 只固定身份、仍读取最新凭据的请求局部作用域
        """
        token = _storage_reference_overrides.set(self._references)
        snapshot_token = _storage_snapshot_overrides.set(self._snapshot)
        try:
            yield
        finally:
            _storage_snapshot_overrides.reset(snapshot_token)
            _storage_reference_overrides.reset(token)

    def _supports_instances(self, provider: Any, *, allow_bound_instance: bool = True) -> bool:
        """
        只接受显式能力声明或已经绑定相同 ID 的适配器，不能把任意真值当成支持。
        """
        owner = getattr(provider, "__self__", None) or provider
        return (
            getattr(provider, "supports_storage_instances", False) is True
            or getattr(owner, "supports_storage_instances", False) is True
            or (allow_bound_instance and self.storage_id != self.storage_type
                and getattr(owner, "storage", None) == self.storage_id)
        )

    def get_provider_reference(self, provider: Any, *, allow_bound_instance: bool = True) -> Optional[str]:
        """
        在副作用前决定提供方可接收的引用，不支持后续实例时返回空值。

        :param provider: 模块方法或已绑定的存储适配器
        :param allow_bound_instance: 单端适配器可凭明确绑定 ID 声明能力，双端整理必须显式声明
        :return: 实例感知提供方接收 ID，兼容提供方接收首项类型
        """
        aware = self._supports_instances(provider, allow_bound_instance=allow_bound_instance)
        if not self.is_valid or (not self.is_primary and not aware):
            return None
        return self.storage_id if aware else self.storage_type

    def prepare_call(
        self, method: str, provider: Callable[..., Any],
        args: tuple[Any, ...], kwargs: Mapping[str, Any],
    ) -> Optional[ModuleProviderInvocation]:
        """
        对旧插件仅开放首实例，参数与返回文件项都使用独立副本映射引用。

        :param method: 即将调用的模块方法
        :param provider: 实际插件方法；其所属对象可声明 supports_storage_instances=True
        :param args: 原始位置参数
        :param kwargs: 原始关键字参数
        :return: 安全调用视图；未知实例或不支持后续账号的旧插件返回 None
        """
        if self._methods is not None and method not in self._methods:
            return ModuleProviderInvocation(args, kwargs)
        reference = self.get_provider_reference(provider)
        if reference is None:
            return None
        aliases = {self.storage, self.storage_id}
        call_kwargs = {
            key: reference if key == "storage" else _storage_reference_view(value, aliases, reference)
            for key, value in kwargs.items()
        }

        if method == "snapshot_storage" and isinstance(output := kwargs.get("previous_snapshot"), SnapshotOutput):
            call_kwargs["previous_snapshot"] = output.previous()

        def project_result(value: Any) -> Any:
            """
            回传调用方原引用，并拒绝插件返回其他账号的文件项。
            """
            return _storage_reference_view(value, {reference, self.storage_id}, self.storage, strict=True)

        return ModuleProviderInvocation(
            tuple(_storage_reference_view(value, aliases, reference) for value in args),
            call_kwargs,
            project_result,
        )

    def bind_operator(self, operator: Any) -> Any:
        """
        包装插件事件选中的文件适配器；旧适配器不能接管第二实例。
        """
        if operator is None or not self.is_valid or (not self.is_primary and not self._supports_instances(operator)):
            return None
        return _StorageReferenceOperator(operator, self)


class _StorageReferenceOperator:
    """
    保留插件适配器的属性与调用能力，在文件项边界提供请求实例的兼容视图。
    """

    def __init__(self, operator: Any, policy: StorageModuleCallPolicy) -> None:
        """
        保留插件拥有的适配器，不接管其生命周期或修改其缓存。
        """
        self._operator = operator
        self._policy = policy

    def __getattr__(self, name: str) -> Any:
        """
        代理实际能力，普通属性保持原样，方法只对本次文件项副本转换存储引用。
        """
        value = getattr(self._operator, name)
        if not callable(value):
            return value

        def invoke(*args: Any, **kwargs: Any) -> Any:
            """
            在副作用前校验提供方能力，并验证返回项属于同一存储实例。
            """
            with self._policy.reference_scope():
                invocation = self._policy.prepare_call(name, value, args, kwargs)
                if invocation is None:
                    raise StorageQueryError("存储插件不支持指定实例")
                return invocation.map_result(value(*invocation.args, **invocation.kwargs))

        return invoke


def storage_module_invocation(*methods: str) -> Callable[[Callable[_P, _T]], Callable[_P, _T]]:
    """
    保留链方法签名与显式模块调用，在局部上下文内安装存储插件兼容策略。

    :param methods: 被包装方法实际调度的模块能力；为空时也为无单个存储参数的组合请求固定身份
    :return: 保持原参数与返回类型的装饰器
    """
    def decorate(function: Callable[_P, _T]) -> Callable[_P, _T]:
        """
        仅在声明时解析方法签名，避免每个文件操作重复反射。
        """
        signature = inspect.signature(function)

        @wraps(function)
        def invoke(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            """
            从公开参数提取引用，未知或空引用继续由原方法处理。
            """
            bound = signature.bind(*args, **kwargs)
            parameters = bound.arguments
            storage = parameters.get("storage") or getattr(parameters.get("fileitem"), "storage", None)
            if not isinstance(storage, str) or not storage:
                if methods:
                    return function(*args, **kwargs)
                storage = "local"
            policy = StorageModuleCallPolicy(storage, methods=methods)
            with policy.reference_scope(), module_provider_call_policy(policy):
                if policy.storage_id == storage:
                    return function(*args, **kwargs)
                # 宿主整个调用使用入口快照的 ID；旧插件仍由 policy 得到类型兼容视图。
                for key, value in tuple(parameters.items()):
                    parameters[key] = policy.storage_id if key == "storage" else _storage_reference_view(
                        value, {storage}, policy.storage_id,
                    )
                result = function(*bound.args, **bound.kwargs)
                return cast(_T, _storage_reference_view(result, {storage, policy.storage_id}, storage, strict=True))

        return invoke

    return decorate
