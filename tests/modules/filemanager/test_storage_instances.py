"""
验证内置远端提供方在同类型、多账号和相同连接参数下的实例资源隔离。
"""

import gc
import importlib
import io
import weakref
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import smbclient

from app.application.storage import StorageHelper, StorageModuleCallPolicy, normalize_storage_configurations
from app.foundation.singleton import Singleton
from app.modules.filemanager.module import FileManagerModule
from app.modules.filemanager.storages import alist as alist_module
from app.modules.filemanager.storages import rclone as rclone_module
from app.modules.filemanager.storages import smb as smb_module
from app.modules.filemanager.storages.session import get_storage_session
from app.runtime.events import Event
from app.schemas.event import ConfigChangeEventData
from app.schemas.file import FileItem
from app.schemas.system import StorageConf
from app.schemas.types import EventType


@pytest.fixture
def configurations(monkeypatch):
    """
    注入可变的纯内存配置和精确身份解析，不读取真实账号。
    """
    values = []

    def get_storage(_self, reference):
        """
        复现精确 ID 优先、类型别名选择第一项的配置合同。
        """
        return next((item for item in values if item.id == reference), next(
            (item for item in values if item.type == reference), None,
        ))

    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: values))
    monkeypatch.setattr(StorageHelper, "get_storage", get_storage)

    def set_storage(helper, reference, conf):
        """
        只更新明确选择的账号配置，禁止测试意外创建未知账号。
        """
        target = get_storage(helper, reference)
        assert target is not None
        target.config = deepcopy(conf)

    monkeypatch.setattr(StorageHelper, "set_storage", set_storage)
    monkeypatch.setattr(StorageHelper, "reset_storage", lambda helper, reference: set_storage(helper, reference, {}))
    return values


@pytest.mark.parametrize("module_name,class_name,storage_type", [
    ("alipan", "AliPan", "alipan"), ("u115", "U115Pan", "u115"),
])
def test_cloud_instances_keep_sessions_authorization_and_refresh_locks_separate(
    configurations, monkeypatch, module_name, class_name, storage_type,
):
    """
    扫码状态、HTTP 会话和刷新锁不随同类型构造复用到另一账号。
    """
    implementation = importlib.import_module(f"app.modules.filemanager.storages.{module_name}")
    storage_class = getattr(implementation, class_name)
    monkeypatch.setattr(storage_class, "_instances", {})
    configurations.extend([
        StorageConf(id=f"storage-{module_name}-a", type=storage_type, config={"fixture": "a"}),
        StorageConf(id=f"storage-{module_name}-b", type=storage_type, config={"fixture": "b"}),
    ])
    first, second = (storage_class(item.id) for item in configurations)
    try:
        assert storage_class(configurations[0].id) is first
        assert second is not first
        assert first._request_utils is not second._request_utils
        assert first._token_lock is not second._token_lock
        assert first.get_conf() == {"fixture": "a"}
        assert second.get_conf() == {"fixture": "b"}
        first._auth_state["sid"] = "first-qr"
        second._auth_state["sid"] = "second-qr"
        first.init_storage()
        assert first._auth_state == {}
        assert second._auth_state["sid"] == "second-qr"
        if storage_type == "u115":
            assert first._api_limiter is not second._api_limiter
            assert first._download_limiter is not second._download_limiter
    finally:
        first.close()
        second.close()


def test_identical_openlist_credentials_have_distinct_login_cache(configurations, monkeypatch):
    """
    即使地址和账号完全相同，重置一个实例也只清除自己的临时登录令牌。
    """
    configurations.extend([
        StorageConf(id=f"storage-openlist-{suffix}", type="alist", config={
            "url": "https://fixture.invalid", "username": "same-user", "password": "same-fixture",
        }) for suffix in ("a", "b")
    ])
    monkeypatch.setattr(alist_module.Alist, "_instances", {})
    responses = [SimpleNamespace(status_code=200, json=lambda token=token: {
        "code": 200, "data": {"token": token},
    }) for token in ("first-token", "second-token", "refreshed-first", "restored-first")]
    request = Mock(side_effect=responses)
    monkeypatch.setattr(alist_module.RequestUtils, "post_res", request)
    first, second = (alist_module.Alist(item.id) for item in configurations)
    first.init_storage()
    second.init_storage()
    try:
        assert first._Alist__generate_token() == "first-token"
        assert second._Alist__generate_token() == "second-token"
        first.init_storage()
        assert first._Alist__generate_token() == "refreshed-first"
        assert second._Alist__generate_token() == "second-token"
        assert request.call_count == 3
        original = deepcopy(first.get_conf())
        first.reset_config()
        first.set_config(original)
        assert first._Alist__generate_token() == "restored-first"
        assert second._Alist__generate_token() == "second-token"
        assert request.call_count == 4
    finally:
        first.init_storage()
        second.init_storage()


def test_openlist_recreated_owner_cannot_reuse_retired_login_cache(configurations, monkeypatch):
    """
    协调器回收后再次创建相同账号，也不能让旧代次的全局登录缓存复活。
    """
    configurations.append(StorageConf(id="storage-lifetime-a", type="alist", config={
        "url": "https://lifetime.invalid", "username": "fixture", "password": "fixture",
    }))
    responses = [SimpleNamespace(json=lambda token=token: {"code": 200, "data": {"token": token}}, status_code=200)
                 for token in ("retired", "fresh")]
    request = Mock(side_effect=responses)
    monkeypatch.setattr(alist_module.RequestUtils, "post_res", request)
    first = object.__new__(alist_module.Alist)
    alist_module.Alist.__init__(first, "storage-lifetime-a")
    assert first._Alist__generate_token() == "retired"
    old_session = weakref.ref(first._configuration_session)
    first.close()
    del first
    gc.collect()
    assert old_session() is None
    recreated = object.__new__(alist_module.Alist)
    alist_module.Alist.__init__(recreated, "storage-lifetime-a")
    try:
        assert recreated._Alist__generate_token() == "fresh"
        assert request.call_count == 2
    finally:
        recreated.close()


def test_smb_same_server_accounts_use_private_sdk_pools_and_close_independently(configurations, monkeypatch):
    """
    同 host/port 的连接仍按实例隔离，关闭失败保留原连接供重试且不影响兄弟账号。
    """
    configurations.extend([
        StorageConf(id=f"storage-smb-{suffix}", type="smb", config={
            "host": "same-server", "share": "films", "username": f"user-{suffix}", "password": "fixture",
        }) for suffix in ("a", "b")
    ])
    connections = []

    def register(host, **kwargs):
        """
        模拟 SDK 将连接登记到调用方传入的缓存，而不是进程全局池。
        """
        assert host == "same-server"
        connection = Mock()
        kwargs["connection_cache"][f"{host}:445"] = connection
        connections.append(connection)

    monkeypatch.setattr(smb_module.SMB, "_instances", {})
    monkeypatch.setattr(smbclient, "ClientConfig", Mock())
    monkeypatch.setattr(smbclient, "register_session", register)
    listdir = Mock(return_value=[])
    global_reset = Mock()
    monkeypatch.setattr(smbclient, "listdir", listdir)
    monkeypatch.setattr(smbclient, "reset_connection_cache", global_reset)
    first, second = (smb_module.SMB(item.id) for item in configurations)
    assert first._connected and second._connected
    assert first._connection_cache is not second._connection_cache
    calls = listdir.call_args_list
    assert [call.kwargs["username"] for call in calls] == ["user-a", "user-b"]
    assert calls[0].kwargs["connection_cache"] is first._connection_cache
    assert calls[1].kwargs["connection_cache"] is second._connection_cache
    connections[0].disconnect.side_effect = [OSError("temporarily busy"), None]
    assert first.close() is False
    assert connections[0] in first._retired_connections.values()
    assert first.close() is True
    connections[1].disconnect.assert_not_called()
    assert second._connected is True
    assert second.close() is True
    global_reset.assert_not_called()


def test_rclone_instances_pin_config_in_commands_and_range_process(configurations, monkeypatch, tmp_path):
    """
    普通 CLI 和渐进读取都使用实例配置文件，新账号缺配置时不能回落到默认 MP。
    """
    configurations.extend([
        StorageConf(id=f"storage-rclone-{suffix}", type="rclone", config={"filepath": str(tmp_path / f"{suffix}.conf")})
        for suffix in ("a", "b")
    ])
    first, second = (rclone_module.Rclone(item.id) for item in configurations)
    assert first._command_prefix() != second._command_prefix()
    process = Mock(stdout=io.BytesIO(b"data"))
    process.poll.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(rclone_module.subprocess, "Popen", popen)
    stream = rclone_module._RcloneRangeStream("/movie", 4, command_prefix=second._command_prefix())
    assert stream.read(4) == b"data"
    assert popen.call_args.args[0][:3] == ["rclone", "--config", configurations[1].config["filepath"]]
    with pytest.raises(ValueError, match="不能共用配置文件"):
        second.set_config({"filepath": configurations[0].config["filepath"], "content": "must not write"})
    assert not Path(configurations[0].config["filepath"]).exists()
    configurations[1].config = {}
    with pytest.raises(ValueError, match="未配置独立"):
        second._command_prefix()


@pytest.mark.parametrize("original_config", [None, {}, {"retained": "plugin metadata"}])
def test_rclone_original_default_file_belongs_to_old_identity_after_reorder(configurations, original_config):
    """
    无 filepath 的原账号通过新宿主路由后仍使用默认文件，改序不把默认文件交给新实例。
    """
    original = [{"type": "rclone", "name": "existing", "config": original_config, "extra": {"keep": True}}]
    before = deepcopy(original)
    legacy = StorageConf(**normalize_storage_configurations(original)[0])
    configurations.extend([legacy, StorageConf(id="storage-rclone-new", type="rclone")])
    module = object.__new__(FileManagerModule)
    module._storage_schemas = [rclone_module.Rclone]
    select = module._FileManagerModule__get_storage_oper
    assert select("rclone").storage == legacy.id
    assert select("rclone")._command_prefix() == ["rclone"]
    configurations.reverse()
    assert select(legacy.id)._command_prefix() == ["rclone"]
    with pytest.raises(ValueError, match="未配置独立"):
        select("rclone")._command_prefix()
    configurations.remove(legacy)
    with pytest.raises(ValueError, match="未配置独立"):
        rclone_module.Rclone(legacy.id)._command_prefix()
    assert original == before


def test_module_routes_exact_identity_and_retries_all_unconverged_owners(configurations, monkeypatch):
    """
    模块按 ID 构造实现，停止时枚举所有已物化账号且保留未关闭连接供重试。
    """
    configurations.extend([
        StorageConf(id=f"storage-route-{suffix}", type="smb") for suffix in ("a", "b")
    ])

    class Provider(metaclass=Singleton):
        """
        不创建实际连接的参数化存储 owner。
        """

        schema = SimpleNamespace(value="smb")

        def __init__(self, storage_id=None):
            """
            记录宿主选择的身份，并由测试控制关闭是否收敛。
            """
            self.storage_id = storage_id
            self.close = Mock(return_value=True)

    monkeypatch.setattr(Provider, "_instances", {}, raising=False)
    module = object.__new__(FileManagerModule)
    module._storage_schemas = [Provider]
    select = module._FileManagerModule__get_storage_oper
    first, second = select("storage-route-a"), select("storage-route-b")
    assert first.storage_id == "storage-route-a"
    assert second.storage_id == "storage-route-b"
    assert select("storage-not-configured") is None
    assert len(Provider.get_existing_instances()) == 2
    assert select("smb") is first
    second.close.return_value = False
    assert module.stop() is False
    assert Provider.get_existing_instances() == (second,)
    first.close.assert_called_once_with()
    second.close.return_value = True
    assert module.stop() is True
    assert Provider.get_existing_instances() == ()


@pytest.mark.parametrize("mutation", ["delete", "retype"])
def test_host_factory_rejects_invalid_frozen_identity(configurations, mutation):
    """
    宿主工厂也遵守冻结类型，删除或换型后不得构造原账号或兄弟账号客户端。
    """
    configurations.extend([StorageConf(id="nas-home", type="smb"), StorageConf(id="nas-backup", type="smb")])
    provider = Mock(schema=SimpleNamespace(value="smb"))
    module = object.__new__(FileManagerModule)
    module._storage_schemas = [provider]
    module._support_storages = ["smb"]
    with StorageModuleCallPolicy("smb").reference_scope():
        if mutation == "delete":
            configurations.pop(0)
        else:
            configurations[0] = StorageConf(id="nas-home", type="u115")
        assert module._supports_storage("smb") is False
        assert module._FileManagerModule__get_storage_oper("smb") is None
        assert module._FileManagerModule__get_storage_oper("nas-home") is None
        provider.assert_not_called()
        assert module._FileManagerModule__get_storage_oper("nas-backup") is provider.return_value
        provider.assert_called_once_with("nas-backup")


@pytest.mark.parametrize("method,argument_kind", [
    ("list_files", "item"), ("any_files", "item"), ("create_folder", "name"),
    ("get_folder", "storage"), ("download_file", "item"), ("supports_file_stream", "reference"),
    ("get_file_stream_url", "item"), ("open_file_stream", "item"), ("upload_file", "path"),
    ("link_file", "path"), ("delete_file", "item"), ("rename_file", "name"),
    ("get_file_item", "storage"), ("get_file_item_strict", "storage"),
    ("get_parent_item", "item"), ("snapshot_storage", "storage"),
])
def test_all_module_capability_guards_accept_instance_ids(configurations, monkeypatch, method, argument_kind):
    """
    覆盖所有文件能力入口，防止精确路由之前仍按类型白名单拒绝实例 ID。
    """
    configurations.append(StorageConf(id="storage-guard-b", type="smb"))
    module = object.__new__(FileManagerModule)
    module._support_storages = ["smb"]
    item = FileItem(storage="storage-guard-b", path="/films/", type="dir")
    operator = Mock()
    operator.list.return_value = []
    operator.get_item_strict.return_value = item
    if method == "supports_file_stream":
        # 能力探测比较真实实现类的方法身份，不会调用客户端或创建任何连接。
        operator = object.__new__(smb_module.SMB)
    select = Mock(return_value=operator)
    monkeypatch.setattr(module, "_FileManagerModule__get_storage_oper", select)
    args = {
        "item": (item,), "name": (item, "new-name"), "path": (item, Path("/target")),
        "storage": (item.storage, Path("/films")), "reference": (item.storage,),
    }[argument_kind]
    getattr(module, method)(*args)
    assert select.call_count == 1
    assert select.call_args.args[0] == "storage-guard-b"


@pytest.mark.parametrize("module_name,class_name,storage_type", [
    ("alipan", "AliPan", "alipan"), ("u115", "U115Pan", "u115"),
])
def test_alias_and_first_id_refresh_share_account_lock_and_freeze_writes(
    configurations, monkeypatch, module_name, class_name, storage_type,
):
    """
    旧类型与精确 ID 并发刷新同一账号只兑换一次，刷新期间改序也不会覆盖新首项。
    """
    implementation = importlib.import_module(f"app.modules.filemanager.storages.{module_name}")
    storage_class = getattr(implementation, class_name)
    monkeypatch.setattr(storage_class, "_instances", {})
    configurations.extend([
        StorageConf(id=f"storage-refresh-{suffix}", type=storage_type, config={
            "access_token": f"old-{suffix}", "refresh_token": f"refresh-{suffix}",
            "refresh_time": 1, "expires_in": 1, "extension": {"keep": None},
        }) for suffix in ("a", "b")
    ])
    alias, exact = storage_class(), storage_class("storage-refresh-a")
    with alias._configuration_scope() as first_scope, exact._configuration_scope() as second_scope:
        assert first_scope is second_scope
    refreshed = Mock(return_value={"access_token": "new-a", "refresh_token": "new-refresh", "expires_in": 86400})
    monkeypatch.setattr(storage_class, f"_{class_name}__refresh_access_token", refreshed)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(lambda client: client.access_token, [alias, exact])) == ["new-a", "new-a"]
        refreshed.assert_called_once_with("refresh-a")
        first, second = configurations
        assert first.config["extension"] == {"keep": None}
        assert first.config["refresh_time"] > 1
        first.config.update(refresh_time=1, expires_in=1)

        def reorder_and_refresh(_self, _token):
            """
            在令牌网络请求完成前让另一个账号成为首项。
            """
            configurations.reverse()
            return {"access_token": "still-a", "refresh_token": "refresh-again", "expires_in": 86400}

        monkeypatch.setattr(storage_class, f"_{class_name}__refresh_access_token", reorder_and_refresh)
        assert alias.access_token == "still-a"
        assert first.config["access_token"] == "still-a"
        assert second.config["access_token"] == "old-b"
        assert alias.storage == storage_type
    finally:
        alias.close()
        exact.close()


@pytest.fixture
def authorization_clients(configurations, monkeypatch):
    """
    使用真实阿里客户端及内存账号，只替换设备授权的 HTTP 边界。
    """
    implementation = importlib.import_module("app.modules.filemanager.storages.alipan")
    monkeypatch.setattr(implementation.AliPan, "_instances", {})
    configurations.extend([
        StorageConf(id=f"storage-auth-{suffix}", type="alipan", config={"access_token": f"keep-{suffix}"})
        for suffix in ("a", "b")
    ])
    clients = [implementation.AliPan(), implementation.AliPan("storage-auth-a"), implementation.AliPan("storage-auth-b")]
    for client in clients:
        monkeypatch.setattr(client._request_utils, "post_res", Mock(return_value=SimpleNamespace(
            json=lambda: {"sid": "fixture-sid", "qrCodeUrl": "fixture-qr"},
        )))
    yield clients
    for client in clients:
        client.close()


@pytest.mark.parametrize("change", ["reorder", "delete", "reset"])
def test_old_alias_authorization_is_invalidated_before_polling_another_account(
    authorization_clients, configurations, monkeypatch, change,
):
    """
    待扫码状态不能越过账号切换或重置，另一个实例的凭据始终保留。
    """
    alias, exact, _ = authorization_clients
    assert alias.generate_qrcode()[0] == {"codeUrl": "fixture-qr"}
    sibling = configurations[1].model_dump()
    if change == "reorder":
        configurations.reverse()
    elif change == "delete":
        configurations.pop(0)
    else:
        exact.reset_config()
    query = Mock(side_effect=AssertionError("已失效授权不得发起网络轮询"))
    monkeypatch.setattr(alias._request_utils, "get_res", query)
    result, error = alias.check_login()
    assert not result and "失效" in error
    query.assert_not_called()
    assert next(item for item in configurations if item.id == "storage-auth-b").model_dump() == sibling


def test_authorization_persist_remains_bound_when_order_changes_during_http(
    authorization_clients, configurations, monkeypatch,
):
    """
    已发出的登录轮询即使遇到并发改序，也只把令牌及空间信息写回原账号。
    """
    alias, _, _ = authorization_clients
    alias.generate_qrcode()
    first, second = configurations
    sibling = second.model_dump()

    def reorder_response(*_args, **_kwargs):
        """
        复现网络响应晚于配置顺序变化的场景。
        """
        configurations.reverse()
        return SimpleNamespace(json=lambda: {"status": "LoginSuccess", "authCode": "fixture-code"})

    monkeypatch.setattr(alias._request_utils, "get_res", reorder_response)
    monkeypatch.setattr(alias, "_AliPan__get_access_token", lambda: {"access_token": "authorized-a"})
    monkeypatch.setattr(alias._request_utils, "post_res", lambda *_args, **_kwargs: SimpleNamespace(
        json=lambda: {"default_drive_id": "drive-a"},
    ))
    assert alias.check_login()[0]["status"] == "LoginSuccess"
    assert first.config["access_token"] == "authorized-a"
    assert first.config["default_drive_id"] == "drive-a"
    assert second.model_dump() == sibling


@pytest.mark.parametrize("method", ["generate_auth_url", "generate_qrcode"])
@pytest.mark.parametrize("change", ["reorder", "delete", "reset", "new_authorization"])
def test_u115_authorization_modes_reject_stale_account_state(configurations, monkeypatch, method, change):
    """
    115 的二维码与 OAuth 两条入口都拒绝改序、删除、重置或新授权前的旧状态。
    """
    implementation = importlib.import_module("app.modules.filemanager.storages.u115")
    monkeypatch.setattr(implementation.U115Pan, "_instances", {})
    configurations.extend([
        StorageConf(id=f"storage-u115-{suffix}", type="u115", config={"access_token": f"keep-{suffix}"})
        for suffix in ("a", "b")
    ])
    alias, exact = implementation.U115Pan(), implementation.U115Pan("storage-u115-a")
    response = SimpleNamespace(json=lambda: {
        "success": True, "code": 0,
        "data": {"auth_url": "fixture-auth", "state": "fixture-state", "uid": "fixture-uid",
                 "time": 1, "sign": "fixture-sign", "qrcode": "fixture-qr"},
    })
    for client in (alias, exact):
        monkeypatch.setattr(client._request_utils, "get_res", Mock(return_value=response))
        monkeypatch.setattr(client._request_utils, "post_res", Mock(return_value=response))
    try:
        assert getattr(alias, method)()[0]
        if change == "reorder":
            configurations.reverse()
        elif change == "delete":
            configurations.pop(0)
        elif change == "reset":
            exact.reset_config()
        else:
            assert getattr(exact, method)()[0]
        query = Mock(side_effect=AssertionError("失效的 115 授权不得访问网络"))
        monkeypatch.setattr(alias._request_utils, "get_res", query)
        result, error = alias.check_login()
        assert not result and "失效" in error
        query.assert_not_called()
        assert next(item for item in configurations if item.id == "storage-u115-b").config == {"access_token": "keep-b"}
    finally:
        alias.close()
        exact.close()


def test_explicit_authorization_survives_reorder_and_other_account_login(
    authorization_clients, configurations, monkeypatch,
):
    """
    稳定 ID 的授权不受排序或另一账号开始授权影响。
    """
    _, first, second = authorization_clients
    first.generate_qrcode()
    configurations.reverse()
    second.generate_qrcode()
    query = Mock(return_value=SimpleNamespace(json=lambda: {"status": "WaitLogin"}))
    monkeypatch.setattr(first._request_utils, "get_res", query)
    result, error = first.check_login()
    assert result["status"] == "WaitLogin"
    assert not error
    query.assert_called_once()


def test_retiring_old_alias_does_not_cancel_new_primary_authorization(
    authorization_clients, configurations, monkeypatch,
):
    """
    旧别名因改序拒绝轮询后，关闭其原账号资源不能失效新首项的独立授权。
    """
    alias, _, second = authorization_clients
    alias.generate_qrcode()
    configurations.reverse()
    second.generate_qrcode()
    assert "失效" in alias.check_login()[1]
    alias.close()
    monkeypatch.setattr(second._request_utils, "get_res", Mock(return_value=SimpleNamespace(
        json=lambda: {"status": "WaitLogin"},
    )))
    result, error = second.check_login()
    assert result["status"] == "WaitLogin" and not error


def test_configuration_event_only_retires_deleted_materialized_clients(configurations, monkeypatch):
    """
    删除账号只收敛其精确客户端和旧别名资源；关闭失败保留重试，兄弟账号不重启。
    """
    configurations.extend([StorageConf(id=f"storage-retire-{suffix}", type="smb") for suffix in ("a", "b")])

    class Provider(metaclass=Singleton):
        """
        记录账号资源关闭行为，不创建外部连接。
        """

        schema = SimpleNamespace(value="smb")

        def __init__(self, storage_id=None):
            """
            捕获资源实际绑定的账号身份。
            """
            self.bound_storage_id = storage_id or "storage-retire-a"
            self.close = Mock(return_value=True)

    monkeypatch.setattr(Provider, "_instances", {}, raising=False)
    first, second, alias = Provider("storage-retire-a"), Provider("storage-retire-b"), Provider()
    module = object.__new__(FileManagerModule)
    module._storage_schemas = [Provider]
    first.close.return_value = False
    configurations.pop(0)
    event = Event(EventType.ConfigChanged, ConfigChangeEventData(key="Storages", value=[]))
    module._retire_deleted_storages(event)
    assert Provider.get_existing_instances() == (first, second)
    alias.close.assert_called_once_with()
    second.close.assert_not_called()
    first.close.return_value = True
    module._retire_deleted_storages(event)
    assert Provider.get_existing_instances() == (second,)
    second.close.assert_not_called()
    module._retire_deleted_storages(Event(EventType.ConfigChanged, ConfigChangeEventData(key="Downloaders", value=[])))
    assert Provider.get_existing_instances() == (second,)


def test_session_registry_does_not_retain_unused_account_state():
    """
    账号锁只在客户端或待授权仍引用它时存在，不随删除账号无限增长。
    """
    session = get_storage_session("storage-session-gc-fixture")
    assert get_storage_session(session.storage_id) is session
    session.invalidate_authorization()
    assert session.authorization_revision == 1
    reference = weakref.ref(session)
    del session
    gc.collect()
    assert reference() is None
    assert get_storage_session("storage-session-gc-fixture").authorization_revision == 0
