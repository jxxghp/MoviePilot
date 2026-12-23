"""
存储实例身份、无损旧配置视图及首实例插件调用的隔离回归。
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import RLock

import pytest

from app.application import storage as storage_module
from app.application.storage import (
    StorageHelper,
    StorageModuleCallPolicy,
    StorageSnapshot,
    normalize_storage_configurations,
)
from app.schemas.file import FileItem
from app.schemas.system import StorageConf, TransferDirectoryConf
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
        assert key in (SystemConfigKey.Storages, SystemConfigKey.Storages.value)
        with self.lock:
            return deepcopy(self.value)

    def update_atomically(self, key, mutation):
        """
        在同一锁内读取最新配置和提交成功变更，异常时保持旧值不变。
        """
        assert key in (SystemConfigKey.Storages, SystemConfigKey.Storages.value)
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


def test_identity_snapshot_keeps_first_alias_and_provider_without_credentials(configuration):
    """
    请求内固定的首项不随配置改序改变，身份表不持有账号连接配置。
    """
    first, second, local = StorageHelper.get_storagies()
    snapshot = StorageSnapshot([first, second, local])
    first.config["password"] = "changed-after-snapshot"
    configuration.value.reverse()
    assert snapshot.get_aliases("smb") == (first.id, "smb")
    assert snapshot.get_aliases(second.id) == (second.id,)
    assert snapshot.get_aliases("local") == ("local",)
    assert snapshot.get_aliases("missing") == ("missing",)
    assert snapshot.get_type(second.id) == "smb"
    assert snapshot.get_id("smb") == first.id
    snapshot.references["smb"] = second.id
    assert snapshot.get_id("smb") == first.id
    assert "password" not in repr(vars(snapshot))
    assert "fixture" not in repr(vars(snapshot))


def test_identity_binding_copies_changed_file_tree_and_preserves_raw_payload(configuration):
    """
    新请求身份绑定保留未知 JSON 字段、缺省字段、空孩子及缓存原对象。
    """
    snapshot = StorageSnapshot(StorageHelper.get_storagies())
    child = FileItem(storage="smb", path="/same.mkv", children=[])
    original = FileItem(storage="smb", path="/", children=[child])
    bound = snapshot.bind_fileitem(original)
    assert bound is not original
    assert original.storage == child.storage == "smb"
    assert bound.storage == bound.children[0].storage == snapshot.get_id("smb")
    assert bound.children[0].children == []
    assert snapshot.bind_fileitem(bound) is bound
    payload = {"storage": "smb", "path": "/", "extra": {"keep": None},
               "children": [{"storage": "smb", "path": "/same.mkv", "children": []}, None]}
    saved = deepcopy(payload)
    result = snapshot.bind_fileitem_payload(payload)
    assert payload == saved
    assert set(result) == set(payload)
    assert result["extra"] == {"keep": None}
    assert result["children"][1] is None
    assert set(result["children"][0]) == {"storage", "path", "children"}
    assert result["children"][0]["storage"] == snapshot.get_id("smb")
    directory = TransferDirectoryConf(storage="smb", library_storage="smb", download_path="/in", library_path="/out")
    bound_directory = snapshot.bind_directory(directory)
    assert directory.storage == directory.library_storage == "smb"
    assert bound_directory.storage == bound_directory.library_storage == snapshot.get_id("smb")
    assert snapshot.bind_directory_payload({"storage": "smb", "extra": None}) == {
        "storage": snapshot.get_id("smb"), "extra": None,
    }
    assert snapshot.bind_directory_payload(None) is None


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


def test_request_type_lookup_and_writes_stay_bound_after_reorder(configuration):
    """
    插件拿到旧类型后即使配置改序，读取、刷新及重置仍只命中请求入口账号。
    """
    configuration.value = normalize_storage_configurations(configuration.value)
    helper = StorageHelper()
    first, second, _ = helper.get_storagies()
    policy = StorageModuleCallPolicy("smb")
    configuration.value.reverse()
    with policy.reference_scope():
        assert helper.get_storage("smb").id == first.id
        assert helper.get_storage_id("smb") == first.id
        assert helper.get_storage_references()["smb"] == first.id
        assert not helper.is_same_storage("smb", second.id)
        helper.set_storage("smb", {"host": "refreshed-a"})
        assert helper.get_storage(first.id).config == {"host": "refreshed-a"}
        assert helper.get_storage(second.id).config == second.config
        helper.reset_storage("smb")
        assert helper.get_storage(first.id).config == {}
        assert helper.get_storage(second.id).config == second.config
        nested = StorageModuleCallPolicy("smb")
        assert nested.storage_id == first.id
        assert nested.is_primary is True
    assert helper.get_storage("smb").id == second.id
    assert helper.get_storage_references()["smb"] == second.id


@pytest.mark.parametrize("reference", ["smb", "nas-home"])
def test_deleted_bound_account_does_not_fall_back_or_create_pseudo_type(configuration, reference):
    """
    原首实例被删除后，类型及自定义 ID 均不能写到新首项或创建伪存储配置。
    """
    configuration.value = [dict(item, id=identifier) for item, identifier in zip(
        configuration.value, ("nas-home", "nas-backup", "local"),
    )]
    helper = StorageHelper()
    policy = StorageModuleCallPolicy("smb")
    configuration.value = configuration.value[1:]
    original = deepcopy(configuration.value)
    writes = configuration.writes
    with policy.reference_scope():
        assert helper.get_storage(reference) is None
        assert helper.get_storage_id(reference) == "nas-home"
        assert StorageModuleCallPolicy(reference).is_valid is False
        with pytest.raises(ValueError, match="存储实例不存在"):
            helper.set_storage(reference, {"host": "must-not-write"})
        with pytest.raises(ValueError, match="存储实例不存在"):
            helper.reset_storage(reference)
    assert configuration.value == original
    assert configuration.writes == writes
    assert helper.get_storage("smb").id == "nas-backup"


def test_request_scopes_restore_nested_exceptions_and_parallel_writes(configuration):
    """
    两个请求分别固定其入口首项，嵌套异常及并行凭据更新不会交换账号。
    """
    configuration.value = normalize_storage_configurations(configuration.value)
    helper = StorageHelper()
    first, second, _ = helper.get_storagies()
    first_policy = StorageModuleCallPolicy("smb")
    configuration.value.reverse()
    second_policy = StorageModuleCallPolicy("smb")
    with first_policy.reference_scope():
        assert helper.get_storage("smb").id == first.id
        with pytest.raises(RuntimeError, match="scope-failure"):
            with second_policy.reference_scope():
                assert helper.get_storage("smb").id == second.id
                raise RuntimeError("scope-failure")
        assert helper.get_storage("smb").id == first.id
    assert helper.get_storage("smb").id == second.id

    def update(policy):
        """
        在各线程独立请求域中按旧类型写入本账号，并读回确认。
        """
        with policy.reference_scope():
            helper.set_storage("smb", {"host": policy.storage_id})
            return helper.get_storage("smb").id

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(update, (first_policy, second_policy))) == [first.id, second.id]
    assert helper.get_storage(first.id).config == {"host": first.id}
    assert helper.get_storage(second.id).config == {"host": second.id}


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
    [{"type": "smb", "id": "C"}],
    [{"type": "smb", "id": "z"}],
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


@pytest.fixture
def storage_service(configuration):
    """
    把内存写锁适配成真实应用服务端口，异步执行器仅在当前测试线程执行事务。
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    repository = SimpleNamespace(
        get=lambda key=None: (
            {SystemConfigKey.Storages.value: configuration.get(SystemConfigKey.Storages), "Other": "kept"}
            if key is None else configuration.get(key)
        ),
        update_atomically=lambda key, mutation: configuration.update_atomically(
            key, lambda current: mutation(None, current),
        ),
    )
    return storage_module.StorageAwareSystemConfigService(
        repository=repository,
        async_executor=SimpleNamespace(run=AsyncMock(side_effect=lambda callback: callback())),
    )


def test_configuration_service_reads_ids_without_persisting(storage_service, configuration):
    """
    单项和整表读取返回同一稳定身份，不改变旧数据库内容或无关键。
    """
    original = deepcopy(configuration.value)
    one = storage_service.get(SystemConfigKey.Storages)
    assert one == storage_service.get("Storages")
    assert storage_service.get() == {"Storages": one, "Other": "kept"}
    assert all(item["id"] for item in one)
    assert configuration.value == original
    assert configuration.writes == 0


@pytest.mark.parametrize("asynchronous", [False, True])
def test_metadata_save_preserves_latest_credentials_and_publishes_ids(
    storage_service, configuration, asynchronous,
):
    """
    卡片只传身份、名称和顺序时，事务内取最新凭据，并只发布一次实际保存的值。
    """
    import asyncio
    from unittest.mock import AsyncMock

    before = storage_service.get(SystemConfigKey.Storages)
    metadata = [{key: item[key] for key in ("id", "type", "name")} for item in reversed(before)]
    metadata[2]["name"] = "新名称"
    configuration.value[0]["config"]["token"] = "fresh-token"
    publisher = AsyncMock()
    storage_service.configure_change_publisher(publisher)
    if asynchronous:
        assert asyncio.run(storage_service.async_set(SystemConfigKey.Storages, metadata)) is True
        publisher.assert_awaited_once_with(SystemConfigKey.Storages, configuration.value)
    else:
        assert storage_service.set(SystemConfigKey.Storages, metadata) is True
        publisher.assert_not_awaited()
    assert [item["id"] for item in configuration.value] == [item["id"] for item in reversed(before)]
    assert configuration.value[2]["config"]["token"] == "fresh-token"
    assert configuration.value[2]["plugin"] == {"keep": None}
    assert configuration.value[2]["name"] == "新名称"
    assert storage_service.set(SystemConfigKey.Storages, metadata) is None


def test_service_old_client_save_keeps_existing_ids_and_extensions(storage_service, configuration):
    """
    泛配置接口仍接收旧版无 ID 的完整列表，保存时协调身份并保留未知扩展。
    """
    original = storage_service.get(SystemConfigKey.Storages)
    incoming = [{key: item[key] for key in ("name", "type", "config")} for item in original]
    incoming[1]["config"] = {"host": "new-host"}
    result = storage_service.set_with_normalized_value(SystemConfigKey.Storages, incoming)
    assert result.changed is True
    assert result.normalized_value == configuration.value
    assert [item["id"] for item in configuration.value] == [item["id"] for item in original]
    assert configuration.value[0]["plugin"] == {"keep": None}
    assert configuration.value[1]["enabled"] is False
    assert configuration.value[1]["config"] == {"host": "new-host"}


def test_service_rejects_invalid_save_atomically(storage_service, configuration):
    """
    校验失败时不写入部分配置，也不能借相同 ID 切换提供方。
    """
    before = deepcopy(configuration.value)
    incoming = storage_service.get(SystemConfigKey.Storages)
    incoming[0]["type"] = "u115"
    with pytest.raises(ValueError, match="类型不能修改"):
        storage_service.set(SystemConfigKey.Storages, incoming)
    assert configuration.value == before
    assert configuration.writes == 0


def test_storage_settings_revision_matches_legacy_read_view(storage_service, configuration, monkeypatch):
    """
    旧配置补齐读视图后仍可凭 revision 保存，发布结果包含稳定身份和保留字段。
    """
    import asyncio
    from contextlib import nullcontext
    from unittest.mock import AsyncMock, Mock

    import app.application.settings as settings_module

    publish = AsyncMock()
    settings = settings_module.SystemSettingsService(Mock(), storage_service, publish)
    monkeypatch.setattr(settings_module, "plugin_system_config_mutation", lambda key: nullcontext())
    before = storage_service.get(SystemConfigKey.Storages)
    revision = settings_module.build_setting_revision(before)
    incoming = [{key: item[key] for key in ("name", "type", "config")} for item in before]
    incoming[0]["name"] = "经条件接口改名"
    result = asyncio.run(settings.update(setting_key="Storages", value=incoming, expected_revision=revision))
    assert result["changed"] is True
    assert [item["id"] for item in configuration.value] == [item["id"] for item in before]
    assert configuration.value[0]["plugin"] == {"keep": None}
    publish.assert_awaited_once_with("Storages", configuration.value)
    with pytest.raises(settings_module.SystemSettingConflictError):
        asyncio.run(settings.update(setting_key="Storages", value=before, expected_revision=revision))
    assert configuration.value[0]["name"] == "经条件接口改名"


def test_storage_normalizer_and_event_share_exact_saved_value(storage_service, configuration):
    """
    注入的规范化回调只执行一次，返回值与事务保存值保持一致。
    """
    from unittest.mock import Mock

    normalizer = Mock(side_effect=lambda key, value: [{**item, "normalized": True} for item in value])
    storage_service._value_normalizer = normalizer
    result = storage_service.set_with_normalized_value(SystemConfigKey.Storages, configuration.value)
    normalizer.assert_called_once()
    assert result.normalized_value == configuration.value
    assert all(item["normalized"] for item in configuration.value)


def test_lite_retains_inactive_records_without_exposing_or_rebinding_them(
    configuration, storage_service, monkeypatch,
):
    """
    旧账号不进入设置、插件调用和事件；普通保存或事务修改后仍能用原身份恢复。
    """
    monkeypatch.setattr(storage_module, "get_configured_system_config", lambda: storage_service)
    legacy = "rclone"
    old = {"type": legacy, "id": "old-account", "config": {"token": "fixture"}, "extra": True}
    configuration.value.insert(0, deepcopy(old))
    key = SystemConfigKey.Storages
    active = storage_service.get(key)
    assert active == storage_service.get()[key.value]
    assert [item["type"] for item in active] == ["smb", "smb", "local"]
    assert not configuration.writes
    assert not StorageModuleCallPolicy(legacy).is_valid
    assert not StorageModuleCallPolicy("old-account").is_valid
    assert not StorageHelper().get_storage(legacy).config
    assert StorageModuleCallPolicy("plugin-drive").is_valid
    result = storage_service.set_with_normalized_value(key, active)
    assert result.normalized_value == active
    assert old in configuration.value
    previous, saved = storage_service.update_atomically_with_normalized_value(key, lambda items: (items, items[1:]))
    assert previous == active and saved == active[1:]
    assert old in configuration.value
    with pytest.raises(ValueError, match="Lite"):
        storage_service.set(key, [{"type": legacy}])
    with pytest.raises(ValueError):
        storage_service.set(key, [{"type": "smb", "id": "old-account"}])
    assert old in configuration.value
    storage_service.set(key, None)
    assert configuration.value == [old]


def test_lite_excludes_inactive_directory_sources_targets_and_modes(monkeypatch):
    """
    旧类型、稳定账号 ID、内嵌 URI 及已退役的整理方式不能成为下载、监控或整理目标。
    """
    from app.application.directory import DirectoryHelper, validate_download_save_path

    records = [TransferDirectoryConf(download_path="/video", library_path="/media", **fields) for fields in (
        {"storage": "rclone"}, {"storage": "old-account"}, {"library_storage": "old-account"},
        {"transfer_type": "rclone_move"}, {"storage": "smb"}, {"storage": "plugin-drive"},
        {"storage": "u115"}, {"storage": "alist"}, {"storage": "alistgo"}, {"storage": "alipan"},
    )]
    records.append(TransferDirectoryConf(download_path="rclone:/video", library_path="/media"))
    monkeypatch.setattr(DirectoryHelper, "get_dirs", staticmethod(lambda: records))
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: [
        StorageConf(id="old-account", type="rclone"),
    ]))
    helper = DirectoryHelper()
    assert helper.get_download_dirs() == helper.get_library_dirs() == records[4:-1]
    assert len(helper.get_dirs()) == 11
    with pytest.raises(ValueError, match="Lite"):
        validate_download_save_path("rclone:/video")
    with pytest.raises(ValueError):
        validate_download_save_path("old-account:/video")
