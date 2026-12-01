"""
存储实例身份、无损旧配置视图及首实例插件调用的隔离回归。
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import RLock

import pytest

from app.application import storage as storage_module
from app.application.storage import StorageHelper, normalize_storage_configurations
from app.schemas.system import StorageConf
from app.schemas.types import SystemConfigKey


class _Configuration:
    """
    在内存中复现配置端口的快照复制与原子写锁，不访问数据库或外部账号。
    """

    def __init__(self, value):
        """
        保存独立旧配置快照，并记录写入次数以证明读取没有副作用。
        """
        self.value = deepcopy(value)
        self.writes = 0
        self.lock = RLock()

    def get(self, key):
        """
        返回配置独立副本，禁止业务代码通过修改读结果隐式写入。
        """
        assert key == SystemConfigKey.Storages
        with self.lock:
            return deepcopy(self.value)

    def update_atomically(self, key, mutation):
        """
        在同一锁内读取最新配置和提交成功变更，异常时保持旧值不变。
        """
        assert key == SystemConfigKey.Storages
        with self.lock:
            result, value = mutation(deepcopy(self.value))
            self.value = deepcopy(value)
            self.writes += 1
            return result


@pytest.fixture
def configuration(monkeypatch):
    """
    注入两份同类型旧配置，包含空值和插件自定义的顶层及嵌套字段。
    """
    conf = _Configuration([
        {"type": "smb", "name": "家庭", "config": {"host": "nas-a", "password": "fixture-a"}, "plugin": {"keep": None}},
        {"type": "smb", "name": "备份", "config": {"host": "nas-b", "password": "fixture-b"}, "enabled": False},
        {"type": "local", "name": "本地", "config": None},
    ])
    monkeypatch.setattr(storage_module, "get_configured_system_config", lambda: conf)
    return conf


def test_legacy_read_is_deterministic_and_does_not_rewrite_configuration(configuration):
    """
    给旧配置补充稳定读视图，但保持原配置逐字段不变且不触发写入。
    """
    original = deepcopy(configuration.value)
    first = StorageHelper.get_storagies()
    second = StorageHelper.get_storagies()
    assert first == second
    assert first[0].id != first[1].id
    assert first[2].id == "local"
    assert first[0].model_extra == {"plugin": {"keep": None}}
    assert configuration.value == original
    assert configuration.writes == 0


def test_instance_id_is_independent_of_name_and_persisted_order(configuration):
    """
    已持久化的身份不随改名、排序或新增同类型实例改变。
    """
    normalized = normalize_storage_configurations(configuration.value)
    renamed = deepcopy(normalized[0])
    renamed["name"] = "新名称"
    saved = normalize_storage_configurations([normalized[1], renamed, normalized[2]], previous=normalized)
    assert [item["id"] for item in saved] == [normalized[1]["id"], normalized[0]["id"], "local"]
    assert configuration.writes == 0


def test_missing_ids_from_old_client_reuse_identity_and_extension_fields(configuration):
    """
    旧客户端删除未知字段后保存，仍保留已持久化身份和插件扩展字段。
    """
    previous = normalize_storage_configurations(configuration.value)
    incoming = [{key: item[key] for key in ("type", "name", "config")} for item in previous]
    incoming[0]["name"] = "旧客户端改名"
    normalized = normalize_storage_configurations(incoming, previous)
    assert [item["id"] for item in normalized] == [item["id"] for item in previous]
    assert normalized[0]["plugin"] == {"keep": None}
    assert normalized[1]["enabled"] is False
    assert normalized[2]["config"] is None


def test_type_lookup_uses_first_instance_and_explicit_id_is_exact(configuration):
    """
    按类型的旧插件只看到首项，精确 ID 可以选择后续账号，未知 ID 不回落。
    """
    helper = StorageHelper()
    first, second, _ = helper.get_storagies()
    assert helper.get_storage("smb") == first
    assert helper.get_storage(second.id) == second
    assert helper.get_storage("storage-00000000000000000000000000000000") is None
    assert helper.is_same_storage("smb", first.id)
    assert not helper.is_same_storage(first.id, second.id)
    assert helper.get_storage_type(second.id) == "smb"
    configuration.value = [second.model_dump(), first.model_dump()]
    assert helper.get_storage("smb").id == second.id


def test_type_write_and_reset_only_change_first_instance(configuration):
    """
    保留旧插件 set/reset 按类型的首项行为，不覆盖同类型第二份凭据及扩展数据。
    """
    helper = StorageHelper()
    helper.set_storage("smb", {"host": "replacement"})
    assert helper.get_storage("smb").config == {"host": "replacement"}
    second = deepcopy(configuration.value[1])
    helper.reset_storage("smb")
    assert configuration.value[0]["config"] == {}
    assert configuration.value[0]["plugin"] == {"keep": None}
    assert configuration.value[1] == second


def test_instance_write_preserves_sibling_credentials(configuration):
    """
    第二实例刷新连接配置时，不修改首实例名称、凭据或插件扩展。
    """
    helper = StorageHelper()
    first, second, _ = helper.get_storagies()
    helper.set_storage(second.id, {"host": "changed-b"})
    assert helper.get_storage(first.id) == first
    assert helper.get_storage(second.id).config == {"host": "changed-b"}
    helper.reset_storage(second.id)
    assert helper.get_storage(first.id) == first
    assert helper.get_storage(second.id).config == {}


def test_concurrent_instance_updates_and_additions_do_not_lose_records(configuration):
    """
    多账号刷新和新增都在最新列表上原子操作，保留全部兄弟记录。
    """
    helper = StorageHelper()
    first, second, _ = helper.get_storagies()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(helper.set_storage, first.id, {"token": "refreshed-a"}),
            pool.submit(helper.set_storage, second.id, {"token": "refreshed-b"}),
            pool.submit(helper.add_storage, "u115", "115 甲", {}),
            pool.submit(helper.add_storage, "u115", "115 乙", {}),
        ]
        for future in futures:
            future.result()
    assert len(helper.get_storagies()) == 5
    assert helper.get_storage(first.id).config == {"token": "refreshed-a"}
    assert helper.get_storage(second.id).config == {"token": "refreshed-b"}
    assert len({item.id for item in helper.get_storagies()}) == 5


@pytest.mark.parametrize("records", [
    [{"type": "local"}, {"type": "local"}],
    [{"type": "smb", "id": "local"}],
    [{"type": "smb", "id": "smb"}],
    [{"type": "u115", "id": "smb"}],
    [{"type": "smb", "id": "../../escape"}],
    [{"type": "smb", "id": "abc"}, {"type": "smb", "id": "abc"}],
])
def test_invalid_identity_or_second_local_is_rejected_without_rewriting(records):
    """
    无效身份和第二个本地存储必须明确拒绝，不能悄悄合并、改写或丢弃记录。
    """
    original = deepcopy(records)
    with pytest.raises(ValueError):
        normalize_storage_configurations(records)
    assert records == original


def test_same_id_cannot_switch_provider(configuration):
    """
    更换实例类型会改变历史任务指向的提供方，因此必须新建实例。
    """
    previous = normalize_storage_configurations(configuration.value)
    changed = [{**previous[0], "type": "u115"}]
    with pytest.raises(ValueError, match="类型不能修改"):
        normalize_storage_configurations(changed, previous)


def test_unknown_instance_write_cannot_create_another_provider(configuration):
    """
    已删除或伪造 ID 的令牌回写不能创建同名假类型，也不能修改其他账号。
    """
    original = deepcopy(configuration.value)
    with pytest.raises(ValueError, match="不存在"):
        StorageHelper().set_storage("storage-00000000000000000000000000000000", {"token": "fixture"})
    assert configuration.value == original
    assert configuration.writes == 0


def test_schema_preserves_plugin_extension_fields():
    """
    模型解析和再次序列化仍保留存量插件拥有的字段与空配置。
    """
    value = {"type": "plugin-drive", "name": "插件", "config": None, "options": [0, False, None]}
    assert StorageConf.model_validate(value).model_dump(exclude_unset=True) == value
