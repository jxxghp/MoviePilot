"""
验证内置远端提供方在同类型、多账号和相同连接参数下的实例资源隔离。
"""

import importlib
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import smbclient

from app.application.storage import StorageHelper
from app.foundation.singleton import Singleton
from app.modules.filemanager.module import FileManagerModule
from app.modules.filemanager.storages import alist as alist_module
from app.modules.filemanager.storages import rclone as rclone_module
from app.modules.filemanager.storages import smb as smb_module
from app.schemas.file import FileItem
from app.schemas.system import StorageConf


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
    }) for token in ("first-token", "second-token", "refreshed-first")]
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
    finally:
        first.init_storage()
        second.init_storage()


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
    assert select("smb").storage_id is None
    second.close.return_value = False
    assert module.stop() is False
    assert Provider.get_existing_instances() == (second,)
    first.close.assert_called_once_with()
    second.close.return_value = True
    assert module.stop() is True
    assert Provider.get_existing_instances() == ()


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
