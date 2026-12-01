"""
存储实例身份、旧配置兼容和原子配置更新。

实例 ID 精确匹配，旧类型索引按配置顺序匹配首项；读取旧配置只补充视图，不写入数据库。
"""

import re
from collections import defaultdict
from typing import Any, Optional
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.application.configuration import get_configured_system_config
from app.schemas.system import StorageConf
from app.schemas.types import StorageSchema, SystemConfigKey

# ID 也用于 URI、监控和持久化任务，禁止路径或协议分隔符，并限制公开身份长度。
_INSTANCE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}\Z")
_GENERATED_ID_PREFIX = "storage-"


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
    storage_types = {item.value for item in StorageSchema} | {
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
    优先精确匹配实例 ID；旧插件传入类型时始终返回列表中首个同类型配置。
    """
    return next(
        (item for item in records if item["id"] == storage),
        next((item for item in records if item.get("type") == storage), None),
    )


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
        value = get_configured_system_config().get(SystemConfigKey.Storages)
        return [StorageConf(**item) for item in normalize_storage_configurations(value) or []]

    def get_storage(self, storage: str) -> Optional[StorageConf]:
        """
        精确读取实例；调用方仍传类型时返回该类型在配置顺序中的首项。
        """
        storages = self.get_storagies()
        return next(
            (item for item in storages if item.id == storage),
            next((item for item in storages if item.type == storage), None),
        )

    def get_storage_id(self, storage: str) -> str:
        """
        返回已配置实例的稳定 ID；未登记的旧插件类型原样保留，交由提供方决定是否支持。
        """
        conf = self.get_storage(storage)
        return (conf.id or storage) if conf is not None else storage

    def get_storage_type(self, storage: str) -> str:
        """
        返回实例的提供方类型；未知标识原样返回，不猜测或回落其他账号。
        """
        conf = self.get_storage(storage)
        return (conf.type or storage) if conf is not None else storage

    def is_same_storage(self, left: Optional[str], right: Optional[str]) -> bool:
        """
        比较实例身份，使旧类型别名和对应首实例 ID 可匹配，两个不同账号始终区分。
        """
        if left == right:
            return True
        if not left or not right:
            return False
        return self.get_storage_id(left) == self.get_storage_id(right)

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
                if storage.startswith(_GENERATED_ID_PREFIX):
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
            return None, records

        get_configured_system_config().update_atomically(SystemConfigKey.Storages, mutate)
