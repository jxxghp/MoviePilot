"""
SMB 保存重连、服务端整理与远程快照恢复的回归测试。
"""

import errno
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import smbclient
from smbclient import _pool as smb_pool
from smbprotocol.exceptions import SMBConnectionClosed, SMBException, SMBOSError
from smbprotocol.header import NtStatus

from app.application.storage import StorageHelper
from app.modules.filemanager.module import FileManagerModule
from app.modules.filemanager.storages import smb as smb_module
from app.modules.filemanager.transhandler import TransHandler
from app.monitor.poller import RemotePoller
from app.monitor.snapshot import SnapshotStore
from app.schemas.file import FileItem


@pytest.fixture
def smb_storage(monkeypatch):
    """
    隔离配置持久化与 SMB 网络边界，保留真实保存和初始化流程。
    """
    state = {"conf": {}}
    client = Mock()
    client.listdir.return_value = []
    for name in ("ClientConfig", "register_session", "listdir", "reset_connection_cache", "delete_session"):
        monkeypatch.setattr(smbclient, name, getattr(client, name))

    def get_conf(_self):
        """
        读取最近一次保存的配置。
        """
        return state["conf"].copy()

    def set_storage(_self, storage, conf):
        """
        记录配置，确保重连发生在新配置保存之后。
        """
        assert storage == "smb"
        state["conf"] = conf.copy()

    # 存储发现会重载实现模块，按当前模块取类，避免保留收集阶段的旧类型身份。
    monkeypatch.setattr(smb_module.SMB, "get_conf", get_conf)
    monkeypatch.setattr(StorageHelper, "set_storage", set_storage)
    storage = object.__new__(smb_module.SMB)
    smb_module.SMB.__init__(storage)
    module = object.__new__(FileManagerModule)
    module._support_storages = ["smb"]
    monkeypatch.setattr(module, "_FileManagerModule__get_storage_oper", Mock(return_value=storage))
    yield SimpleNamespace(storage=storage, module=module, client=client, state=state)
    storage._connected = False


@pytest.mark.parametrize("failure_stage", ["register_session", "listdir"])
def test_save_retries_unchanged_config_until_connection_recovers(smb_storage, failure_stage):
    """
    连接或共享访问失败后，每次保存相同配置都重连，网络恢复即可使用。
    """
    conf = {"host": "smb.example", "share": "video", "username": "user", "password": "secret"}
    getattr(smb_storage.client, failure_stage).side_effect = [OSError("unreachable"), OSError("unreachable"), []]

    for connected in (False, False, True):
        smb_storage.client.reset_mock()
        result = smb_storage.module.storage_manage(storage="smb", action="save_config", conf=conf)

        assert result["success"] is True
        assert smb_storage.state["conf"] == conf
        assert smb_storage.storage._connected is connected
        calls = [call[0] for call in smb_storage.client.mock_calls]
        assert calls[:2] == ["ClientConfig", "register_session"]
        smb_storage.client.ClientConfig.assert_called_once_with(require_secure_negotiate=False)
        smb_storage.client.reset_connection_cache.assert_not_called()
        smb_storage.client.register_session.assert_called_once_with(
            "smb.example", **smb_storage.storage._connection_options(),
        )
        if connected:
            smb_storage.storage._check_connection()
            smb_storage.client.listdir.assert_called_once_with(r"\\smb.example\video", **smb_storage.storage._connection_options())
        else:
            with pytest.raises(smb_module.SMBConnectionError, match="连接未建立"):
                smb_storage.storage._check_connection()


@pytest.mark.parametrize("conf", [{}, {"host": "smb.example"}, {"share": "video"}])
def test_save_incomplete_config_clears_previous_connection(smb_storage, conf):
    """
    清空或保存不完整配置后，不得继续把旧共享标记为已连接。
    """
    smb_storage.module.storage_manage(
        storage="smb", action="save_config", conf={"host": "smb.example", "share": "video"},
    )
    assert smb_storage.storage._connected is True
    smb_storage.client.reset_mock()

    smb_storage.module.storage_manage(storage="smb", action="save_config", conf=conf)

    assert smb_storage.storage._connected is False
    assert smb_storage.storage._server_path is None
    smb_storage.client.reset_connection_cache.assert_not_called()
    smb_storage.client.register_session.assert_not_called()
    with pytest.raises(smb_module.SMBConnectionError, match="连接未建立"):
        smb_storage.storage._check_connection()


@pytest.fixture
def connected_smb(smb_storage, monkeypatch):
    """
    建立可用共享并提供确定性的退避时钟，所有 SMB 请求均被拦截。
    """
    smb_storage.state["conf"] = {"host": "smb.example", "share": "video", "port": 1445}
    smb_storage.storage.init_storage()
    smb_storage.client.reset_mock()
    monkeypatch.setattr(smbclient.path, "isdir", Mock(return_value=False))
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(smb_module.time, "monotonic", clock)
    smb_storage.clock = clock
    return smb_storage


@pytest.mark.parametrize("failure", [
    SMBException("Request requires 1 credits but only 0 credits are available"),
    SMBConnectionClosed("socket closed"),
    ConnectionResetError(errno.ECONNRESET, "reset"),
    TimeoutError("timed out"),
    SMBException("Connection timeout of 60 seconds exceeded while waiting for a message id 1 response from the server"),
    OSError(errno.EHOSTUNREACH, "unreachable"),
    SMBOSError(NtStatus.STATUS_USER_SESSION_DELETED, "file"),
    SMBOSError(NtStatus.STATUS_NETWORK_NAME_DELETED, "file"),
    SMBOSError(NtStatus.STATUS_IO_TIMEOUT, "file"),
])
def test_strict_query_replaces_stale_session_and_retries_once(connected_smb, monkeypatch, failure):
    """
    真实查询入口遇到断线、会话丢失或 credits 耗尽后自动恢复，无需保存配置。
    """
    state = connected_smb
    stat = Mock(side_effect=[failure, SimpleNamespace(st_size=1024, st_mtime=1)])
    monkeypatch.setattr(smbclient, "stat", stat)

    item = state.storage.get_item_strict(Path("/movie.mkv"))

    assert item.path == "/movie.mkv"
    assert item.size == 1024
    assert stat.call_count == 2
    state.client.delete_session.assert_called_once_with(
        "smb.example", port=1445, timeout=5, connection_cache=state.storage._connection_cache,
    )
    state.client.register_session.assert_called_once()
    state.client.reset_connection_cache.assert_not_called()
    assert state.storage._connected is True


@pytest.mark.parametrize("error_number", [errno.EACCES, errno.ENOENT, errno.ENOTDIR, errno.ENOSPC])
def test_query_business_errors_do_not_reset_session(connected_smb, monkeypatch, error_number):
    """
    路径缺失、权限与空间错误保留原有语义，不通过重连掩盖。
    """
    stat = Mock(side_effect=OSError(error_number, "query failed"))
    monkeypatch.setattr(smbclient, "stat", stat)
    if error_number in (errno.ENOENT, errno.ENOTDIR):
        assert connected_smb.storage.get_item_strict(Path("/movie.mkv")) is None
    else:
        with pytest.raises(smb_module.StorageQueryError):
            connected_smb.storage.get_item_strict(Path("/movie.mkv"))
    stat.assert_called_once()
    connected_smb.client.delete_session.assert_not_called()
    connected_smb.client.register_session.assert_not_called()
    assert connected_smb.storage._connected is True


def test_health_check_recovers_after_session_expires(connected_smb):
    """
    连通性巡检也能丢弃失效会话并恢复，不会永久锁在未连接状态。
    """
    state = connected_smb
    state.client.listdir.side_effect = [SMBConnectionClosed("closed"), [], []]

    assert state.storage.check() is True
    state.client.delete_session.assert_called_once()
    state.client.register_session.assert_called_once()


def test_failed_reconnect_is_bounded_and_recovers_after_cooldown(connected_smb, monkeypatch):
    """
    服务未恢复时每个退避窗口只重连一次，后续查询仍严格失败且下一窗口可恢复。
    """
    state = connected_smb
    stat = Mock(side_effect=SMBConnectionClosed("closed"))
    monkeypatch.setattr(smbclient, "stat", stat)
    state.client.register_session.side_effect = OSError(errno.ECONNREFUSED, "offline")

    for _ in range(5):
        with pytest.raises(smb_module.StorageQueryError):
            state.storage.get_item_strict(Path("/movie.mkv"))
    state.client.register_session.assert_called_once()
    stat.assert_called_once()
    assert state.storage.list(FileItem(storage="smb", type="dir", path="/")) == []

    state.clock.return_value += state.storage.reconnect_interval
    state.client.register_session.side_effect = None
    stat.side_effect = None
    stat.return_value = SimpleNamespace(st_size=1024, st_mtime=1)
    assert state.storage.get_item_strict(Path("/movie.mkv")).size == 1024
    assert state.client.register_session.call_count == 2


def test_repeated_query_fault_stops_after_one_retry(connected_smb, monkeypatch):
    """
    新会话查询仍失败时最多请求两次，并对后续文件启用退避。
    """
    state = connected_smb
    stat = Mock(side_effect=SMBException("Request requires 1 credits but only 0 credits are available"))
    monkeypatch.setattr(smbclient, "stat", stat)
    for _ in range(3):
        with pytest.raises(smb_module.StorageQueryError):
            state.storage.get_item_strict(Path("/movie.mkv"))
    assert stat.call_count == 2
    state.client.register_session.assert_called_once()
    assert state.storage._connected is False


@pytest.mark.parametrize("mode, command", [("move", "rename"), ("copy", "copyfile"), ("delete", "remove")])
def test_write_failure_is_not_replayed_and_later_operation_recovers(connected_smb, monkeypatch, mode, command):
    """
    写请求中途失效只报告失败，退避后后续操作恢复，不重放结果不明的副作用。
    """
    state = connected_smb
    operation = Mock(side_effect=SMBConnectionClosed("response lost"))
    monkeypatch.setattr(smbclient, command, operation)
    monkeypatch.setattr(smbclient.path, "exists", Mock(return_value=True))
    monkeypatch.setattr(smbclient.path, "samefile", Mock(return_value=False))
    source = FileItem(storage="smb", type="file", path="/source.mkv")
    arguments = (source,) if mode == "delete" else (source, Path("/media"), "target.mkv")

    assert getattr(state.storage, mode)(*arguments) is False
    operation.assert_called_once()
    state.client.register_session.assert_not_called()

    state.clock.return_value += state.storage.reconnect_interval
    operation.side_effect = None
    assert getattr(state.storage, mode)(*arguments) is True
    assert operation.call_count == 2
    state.client.register_session.assert_called_once()


def test_parallel_queries_share_one_reconnect(connected_smb, monkeypatch):
    """
    多个真实查询同时看到未连接状态时只建立一个新会话。
    """
    state = connected_smb
    state.storage._connected = False
    start = threading.Barrier(5)
    monkeypatch.setattr(smbclient, "stat", Mock(return_value=SimpleNamespace(st_size=1, st_mtime=1)))
    results = []

    def query():
        """
        在屏障释放后进入真实存储查询，收集成功或失败结果。
        """
        start.wait(timeout=10)
        results.append(state.storage.get_item_strict(Path("/movie.mkv")))

    threads = [threading.Thread(target=query) for _ in range(4)]
    for thread in threads:
        thread.start()
    try:
        start.wait(timeout=10)
    finally:
        for thread in threads:
            thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert len(results) == 4
    assert all(item.size == 1 for item in results)
    state.client.delete_session.assert_called_once()
    state.client.register_session.assert_called_once()


def test_old_request_error_cannot_invalidate_replacement_session(connected_smb, monkeypatch):
    """
    旧代查询迟到报错时复用已恢复的新会话，不额外断开它。
    """
    state = connected_smb

    def query(_path, **_connection):
        """
        在旧请求返回前模拟另一个调用已经替换会话。
        """
        if stat.call_count == 1:
            state.storage._connected = False
            state.storage._check_connection()
            raise SMBConnectionClosed("old connection closed")
        return SimpleNamespace(st_size=1, st_mtime=1)

    stat = Mock(side_effect=query)
    monkeypatch.setattr(smbclient, "stat", stat)
    assert state.storage.get_item_strict(Path("/movie.mkv")).size == 1
    assert state.storage._connected is True
    state.client.register_session.assert_called_once()


def test_sdk_cache_replaces_broken_transport_even_when_close_fails(connected_smb, monkeypatch):
    """
    使用真实 SDK 缓存注册与删除逻辑，确认仍标记连接的旧会话确实被替换。
    """
    state = connected_smb
    old_session = SimpleNamespace(username=None, encrypt_data=False)
    new_session = SimpleNamespace(username=None, encrypt_data=False)
    old_connection = Mock(session_table={1: old_session})
    new_connection = Mock(session_table={2: new_session})
    old_connection.transport.connected = new_connection.transport.connected = True
    old_connection.disconnect.side_effect = SMBException(
        "Request requires 1 credits but only 0 credits are available"
    )
    cache = state.storage._connection_cache
    cache["smb.example:1445"] = old_connection
    global_cache = {}
    monkeypatch.setattr(smb_pool, "_SMB_CONNECTIONS", global_cache)
    monkeypatch.setattr(smb_pool, "Connection", Mock(return_value=new_connection))
    monkeypatch.setattr(smbclient, "register_session", smb_pool.register_session)
    monkeypatch.setattr(smbclient, "delete_session", smb_pool.delete_session)
    monkeypatch.setattr(smbclient, "stat_volume", Mock(side_effect=[
        SMBConnectionClosed("expired"),
        SimpleNamespace(total_size=4096, caller_available_size=1024),
    ]))

    assert smb_pool.register_session("smb.example", port=1445, connection_cache=cache) is old_session
    assert state.storage.usage().available == 1024
    assert cache["smb.example:1445"] is new_connection
    assert global_cache == {}
    assert state.storage._retired_connections[id(old_connection)] is old_connection
    old_connection.disconnect.assert_called_once_with(close=True, timeout=5)
    new_connection.connect.assert_called_once_with(timeout=60)
    state.client.reset_connection_cache.assert_not_called()


@pytest.fixture
def server_transfer(smb_storage, monkeypatch):
    """
    拦截 SMB 命令并禁止本地中转，保留真实存储传输分派。
    """
    storage = smb_storage.storage
    smb_storage.state["conf"] = {"host": "10.10.10.11", "share": "data"}
    storage.init_storage()
    client = Mock()
    for name in ("copyfile", "rename", "link", "makedirs"):
        monkeypatch.setattr(smbclient, name, getattr(client, name))
    monkeypatch.setattr(smbclient.path, "samefile", Mock(return_value=False))
    monkeypatch.setattr(smbclient.path, "exists", Mock(return_value=True))
    source = FileItem(
        storage="smb", path="/downloads/Movie/movie.mkv", name="movie.mkv",
        type="file", size=1024, extension="mkv",
    )
    target = source.model_copy(update={"path": "/media/Movie/renamed.mkv", "name": "renamed.mkv"})
    monkeypatch.setattr(storage, "get_folder", Mock(return_value=FileItem(
        storage="smb", path="/media/Movie/", type="dir",
    )))
    monkeypatch.setattr(storage, "get_item", Mock(return_value=target))
    for name in ("download", "upload", "delete"):
        monkeypatch.setattr(storage, name, Mock(side_effect=AssertionError("禁止中转或删除源文件")))
    return SimpleNamespace(storage=storage, client=client, source=source, target=target)


@pytest.mark.parametrize("mode, command", [("copy", "copyfile"), ("move", "rename"), ("link", "link")])
def test_same_smb_storage_transfers_on_server(server_transfer, mode, command):
    """
    真实整理执行器分派到 SMB 服务端命令，保留源、目标存储身份。
    """
    state = server_transfer

    result, error = TransHandler._TransHandler__transfer_command(
        fileitem=state.source, target_storage="smb", source_oper=state.storage,
        target_oper=state.storage, target_file=Path(state.target.path), transfer_type=mode,
    )

    assert result == state.target
    assert error == ""
    getattr(state.client, command).assert_called_once_with(
        r"\\10.10.10.11\data\downloads\Movie\movie.mkv",
        r"\\10.10.10.11\data\media\Movie\renamed.mkv",
        **state.storage._connection_options(),
    )
    state.storage.download.assert_not_called()
    state.storage.upload.assert_not_called()
    state.storage.delete.assert_not_called()


@pytest.mark.parametrize("mode", ["copy", "move", "link"])
@pytest.mark.parametrize("fails", [False, True])
def test_safe_overwrite_preserves_old_smb_file_until_new_version_is_complete(
        server_transfer, monkeypatch, mode, fails,
):
    """
    真实 SMB 复制和 rename 分派必须兼容目标已存在且拒绝覆盖的服务端。
    """
    storage = server_transfer.storage
    source = server_transfer.source
    target = Path(server_transfer.target.path)
    normalize = storage._normalize_path
    files = {normalize(source.path): b"new", normalize(target): b"old"}
    modified_times = {normalize(source.path): 200, normalize(target): 100}

    def stat_file(path, **_connection):
        """
        按 SMB SDK 契约提供真实长度和修改时间，缺失路径抛 ENOENT。
        """
        if path not in files:
            raise FileNotFoundError(errno.ENOENT, "missing")
        return SimpleNamespace(st_size=len(files[path]), st_mtime=modified_times[path])

    def materialize(src, dst, **_connection):
        """
        在写入新版本时旧版本必须仍完整存在，失败也只留下暂存片段。
        """
        assert files[normalize(target)] == b"old"
        assert dst not in files
        files[dst] = b"partial" if fails else files[src]
        modified_times[dst] = modified_times[src] if mode == "link" else 300
        if fails:
            raise OSError(errno.ENOSPC, "server full")

    def rename(src, dst, **_connection):
        """
        模拟 SMB rename 拒绝任何已存在的目的路径。
        """
        assert dst not in files
        files[dst] = files.pop(src)
        modified_times[dst] = modified_times.pop(src)

    def remove(path, **_connection):
        """
        只在最终新版本可见后允许清理旧备份或移动源文件。
        """
        assert files[normalize(target)] == b"new"
        files.pop(path)
        modified_times.pop(path)

    # 保留 SMB 文件投影和删除实现，避免 source 快照与 SDK 状态大小/时间互相矛盾。
    monkeypatch.setattr(storage, "get_item", smb_module.SMB.get_item.__get__(storage))
    monkeypatch.setattr(storage, "delete", smb_module.SMB.delete.__get__(storage))
    monkeypatch.setattr(smbclient, "stat", stat_file)
    monkeypatch.setattr(smbclient.path, "isdir", Mock(return_value=False))
    monkeypatch.setattr(smbclient.path, "exists", Mock(side_effect=lambda path, **_connection: path in files))
    monkeypatch.setattr(smbclient, "remove", remove)
    monkeypatch.setattr(smbclient, "copyfile", materialize)
    monkeypatch.setattr(smbclient, "link", materialize)
    monkeypatch.setattr(smbclient, "rename", rename)
    source = storage.get_item_strict(Path(source.path))
    assert source.size == len(b"new")
    assert source.modify_time == 200
    # 真实 SMB FileItem 当前不提供远端文件 ID。
    assert source.fileid is None
    kwargs = dict(
        step_runner=None, source_fileitem=source.model_dump(mode="json"),
        target_storage="smb", source_oper=storage, target_oper=storage,
        target_file=target, transfer_type=mode,
    )
    if fails:
        with pytest.raises(RuntimeError):
            TransHandler._TransHandler__replace_target_with_steps(**kwargs)
        assert files[normalize(target)] == b"old"
        assert files[normalize(source.path)] == b"new"
    else:
        result, error = TransHandler._TransHandler__replace_target_with_steps(**kwargs)
        assert result.path == target.as_posix()
        assert not error
        assert files[normalize(target)] == b"new"
        assert (normalize(source.path) in files) is (mode != "move")
        assert all(".mp-" not in path for path in files)


@pytest.mark.parametrize("mode, command", [("copy", "copyfile"), ("move", "rename"), ("link", "link")])
@pytest.mark.parametrize("error_number", [errno.ENOTSUP, errno.EACCES, errno.ECONNRESET, errno.EXDEV, errno.EEXIST])
def test_server_transfer_failure_never_falls_back_or_deletes_source(server_transfer, mode, command, error_number):
    """
    不支持、拒绝访问及连接失败均保留源文件，不伪装成中转成功。
    """
    state = server_transfer
    getattr(state.client, command).side_effect = OSError(error_number, "SMB operation failed")

    result, error = TransHandler._TransHandler__transfer_command(
        fileitem=state.source, target_storage="smb", source_oper=state.storage,
        target_oper=state.storage, target_file=Path(state.target.path), transfer_type=mode,
    )

    assert result is None
    assert error
    state.storage.download.assert_not_called()
    state.storage.upload.assert_not_called()
    state.storage.delete.assert_not_called()


def test_server_copy_rejects_same_file_without_truncation(server_transfer, monkeypatch):
    """
    源目标实际为同一文件或硬链接时，不能让 CopyChunk 的写入打开截断源。
    """
    monkeypatch.setattr(smbclient.path, "samefile", Mock(return_value=True))
    state = server_transfer

    assert state.storage.copy(state.source, Path("/media/Movie"), "renamed.mkv") is False
    state.client.copyfile.assert_not_called()


def test_server_copy_accepts_new_target(server_transfer, monkeypatch):
    """
    目标尚不存在是正常复制场景，不把它当成查询故障。
    """
    monkeypatch.setattr(smbclient.path, "samefile", Mock(side_effect=OSError(errno.ENOENT, "not found")))
    state = server_transfer

    assert state.storage.copy(state.source, Path("/media/Movie"), "renamed.mkv") is True
    state.client.copyfile.assert_called_once()


def test_server_copy_query_failure_does_not_overwrite_target(server_transfer, monkeypatch):
    """
    无法确认目标身份时不启动可能覆盖文件的复制。
    """
    monkeypatch.setattr(smbclient.path, "samefile", Mock(side_effect=PermissionError("denied")))
    state = server_transfer

    assert state.storage.copy(state.source, Path("/media/Movie"), "renamed.mkv") is False
    state.client.copyfile.assert_not_called()


@pytest.fixture
def multi_share(server_transfer):
    """
    在同一个 SMB 服务中挂载两个共享，拦截所有文件副作用。
    """
    state = server_transfer
    state.storage._configure_shares({"shares": ["video", "downloads"]})
    state.source.path = "/downloads/Movie/movie.mkv"
    state.target.path = "/video/Movie/renamed.mkv"
    return state


def test_multiple_shares_share_one_session_and_virtual_root(smb_storage):
    """
    保存多共享仅建立一次会话，根目录返回所有已配置共享。
    """
    smb_storage.module.storage_manage(storage="smb", action="save_config", conf={
        "host": "10.10.10.11", "shares": ["video", "downloads"],
    })
    storage = smb_storage.storage
    smb_storage.client.register_session.assert_called_once()
    assert [call.args[0] for call in smb_storage.client.listdir.call_args_list] == [
        r"\\10.10.10.11\video", r"\\10.10.10.11\downloads",
    ]
    smb_storage.client.listdir.reset_mock()
    items = storage.list(FileItem(path="/", type="dir", storage="smb"))
    assert [(item.name, item.path, item.storage) for item in items] == [
        ("video", "/video/", "smb"), ("downloads", "/downloads/", "smb"),
    ]
    smb_storage.client.listdir.assert_not_called()
    assert storage.get_item_strict(Path("/")).type == "dir"


@pytest.mark.parametrize("shares", [[], "video,downloads", ["../video"], ["video", "VIDEO"], [None], [""]])
def test_invalid_share_config_clears_old_mounts(smb_storage, shares):
    """
    非法多共享配置不能继续访问之前的共享，也不能退回旧 share 字段。
    """
    smb_storage.module.storage_manage(storage="smb", action="save_config", conf={"host": "host", "share": "old"})
    smb_storage.module.storage_manage(storage="smb", action="save_config", conf={"host": "host", "share": "old", "shares": shares})
    assert smb_storage.storage._connected is False
    assert smb_storage.storage._server_path is None
    assert smb_storage.storage._shares == {}


def test_single_legacy_share_keeps_paths_and_multi_mode_survives_one_share(smb_storage):
    """
    旧配置路径不变，多共享减至一项也不会重新解释已保存路径。
    """
    storage = smb_storage.storage
    smb_storage.module.storage_manage(storage="smb", action="save_config", conf={"host": "host", "share": "video"})
    assert storage._normalize_path("/Movies/a.mkv") == r"\\host\video\Movies\a.mkv"
    smb_storage.module.storage_manage(storage="smb", action="save_config", conf={"host": "host", "shares": ["video"]})
    assert storage._normalize_path("/video/Movies/a.mkv") == r"\\host\video\Movies\a.mkv"
    assert storage._relative_path(r"\\host\video\Movies\a.mkv") == "/video/Movies/a.mkv"


def test_smb_rename_move_capability_is_limited_to_one_share(multi_share):
    """
    只有映射到同一 SMB 共享的路径才可声明使用原生改名移动。
    """
    storage = multi_share.storage
    assert storage.supports_rename_move(Path("/downloads/a.mkv"), Path("/downloads/b.mkv"))
    assert not storage.supports_rename_move(Path("/downloads/a.mkv"), Path("/video/a.mkv"))


@pytest.mark.parametrize("path", ["/unknown/a.mkv", "/downloads/../video/a.mkv", r"\downloads\..\video\a.mkv", "smb:/video/a"])
def test_multi_share_rejects_unknown_or_escaping_paths(multi_share, path):
    """
    共享选择受配置约束，不能通过路径跳转到未配置的共享。
    """
    with pytest.raises(ValueError):
        multi_share.storage._normalize_path(path)


@pytest.mark.parametrize("path", ["/", "/video/", "/downloads/"])
def test_multi_share_roots_cannot_be_deleted_or_renamed(multi_share, path, monkeypatch):
    """
    共享根是挂载入口，禁止把删除目录变成清空整个共享。
    """
    storage = multi_share.storage
    remove = Mock()
    monkeypatch.setattr(smbclient, "rmdir", remove)
    item = FileItem(storage="smb", path=path, type="dir")
    assert smb_module.SMB.delete(storage, item) is False
    assert storage.rename(item, "renamed") is False
    remove.assert_not_called()
    multi_share.client.rename.assert_not_called()


def test_multi_share_listing_and_strict_query_preserve_share_name(multi_share, monkeypatch):
    """
    浏览和整理查询都返回包含共享名称的路径，不混淆同名文件。
    """
    monkeypatch.setattr(smbclient, "listdir", Mock(return_value=["movie.mkv"]))
    stamp = SimpleNamespace(st_size=1024, st_mtime=1, st_mtime_ns=1000000111, st_chgtime_ns=1000000222)
    monkeypatch.setattr(smbclient, "stat", Mock(return_value=stamp))
    monkeypatch.setattr(smbclient.path, "isdir", Mock(return_value=False))
    items = multi_share.storage.list(FileItem(storage="smb", path="/downloads/", type="dir"))
    assert items[0].path == "/downloads/movie.mkv"
    file = multi_share.storage.get_item_strict(Path("/video/movie.mkv"))
    assert file.path == "/video/movie.mkv" and file.modify_time_ns == stamp.st_mtime_ns
    stamp.st_mode = 0o040755
    monkeypatch.setattr(smbclient.path, "isdir", Mock(side_effect=AssertionError("不应重复查询目录类型")))
    directory = multi_share.storage.get_item_strict(Path("/video/folder"))
    assert directory.modify_time_ns == stamp.st_mtime_ns and directory.change_time_ns == stamp.st_chgtime_ns


def _directory_row(name: str, *, flags: int = 0, following: bool = False) -> bytes:
    """生成 SMB 目录响应中的固定字段、UTF-16 名称与对齐填充。"""
    encoded = name.encode("utf-16-le")
    padding = b"\0" * (-(80 + len(encoded)) % 8)
    epoch = 116444736000000000
    return struct.pack("<IIQQQQQQIIIIQ", 80 + len(encoded) + len(padding) if following else 0,
                       0, epoch, epoch, epoch + 10_000_001, epoch + 10_000_002, 1024, 4096,
                       flags, len(encoded), 0, 0, 3) + encoded + padding


def test_strict_smb_listing_batches_exact_attributes_and_checks_reparse_points(connected_smb, monkeypatch):
    """大目录只需要一次批量读取。重解析点仍单查，时间精度与严格 stat 一致。"""
    from smbprotocol.file_info import FileAttributes

    names = [f"影片{num}.mkv" for num in range(200)]
    buffer = b"".join(_directory_row(name, following=True) for name in [".", *names])
    buffer += _directory_row("link", flags=FileAttributes.FILE_ATTRIBUTE_REPARSE_POINT)

    def delayed(*_args, **_kwargs):
        """模拟一次批量远端请求的往返延迟。"""
        time.sleep(0.02)
        return list(smb_module._directory_attributes(buffer))

    query = Mock(side_effect=delayed)
    monkeypatch.setattr(smb_module, "_query_directory_attributes", query)
    stat = Mock(return_value=SimpleNamespace(st_mode=0o040755, st_mtime=1,
                                            st_mtime_ns=1_000_000_300, st_chgtime_ns=1_000_000_400))
    monkeypatch.setattr(smbclient, "stat", stat)
    items = connected_smb.storage.list_strict(FileItem(storage="smb", path="/library/", type="dir"))
    assert [item.name for item in items] == [*names, "link"]
    assert items[0].modify_time_ns == 1_000_000_100 and items[0].change_time_ns == 1_000_000_200
    assert items[-1].path == "/library/link/" and items[-1].modify_time_ns == 1_000_000_300
    query.assert_called_once()
    stat.assert_called_once()
    connected_smb.client.listdir.assert_not_called()


@pytest.mark.parametrize("name", ["escape/child", r"escape\child", "file:stream"])
def test_strict_smb_listing_rejects_invalid_names(name):
    """服务端回执不能构造子目录、越界路径或 NTFS 替代数据流。"""
    with pytest.raises(ValueError, match="无效文件名"):
        list(smb_module._directory_attributes(_directory_row(name)))


def test_strict_smb_listing_discards_partial_batches(connected_smb, monkeypatch):
    """后一条响应残缺时整次列举失败，禁止返回第一条有效记录。"""
    from app.schemas.exception import StorageQueryError

    malformed = _directory_row("valid.mkv", following=True) + b"\0" * 80
    monkeypatch.setattr(smb_module, "_query_directory_attributes",
                        lambda *_args, **_kwargs: list(smb_module._directory_attributes(malformed)))
    with pytest.raises(StorageQueryError):
        connected_smb.storage.list_strict(FileItem(storage="smb", path="/library/", type="dir"))
    connected_smb.client.listdir.assert_not_called()


def test_strict_smb_listing_retries_failed_page_after_reconnect(connected_smb, monkeypatch):
    """重连后全量重试一次，旧服务端不支持属性批次时走原严格查询。"""
    from smbprotocol.exceptions import InvalidInfoClass

    query = Mock(side_effect=[SMBConnectionClosed("socket closed"), InvalidInfoClass()])
    monkeypatch.setattr(smb_module, "_query_directory_attributes", query)
    connected_smb.client.listdir.return_value = ["film.mkv"]
    monkeypatch.setattr(smbclient, "stat", Mock(return_value=SimpleNamespace(
        st_mode=0o100644, st_mtime=1, st_mtime_ns=1_000_000_100, st_chgtime_ns=1_000_000_200, st_size=1024)))
    items = connected_smb.storage.list_strict(FileItem(storage="smb", path="/library/", type="dir"))
    assert [item.name for item in items] == ["film.mkv"]
    assert items[0].modify_time_ns == 1_000_000_100
    assert query.call_count == 2


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_cross_share_transfer_uses_copychunk_then_optional_delete(multi_share, monkeypatch, mode):
    """
    跨共享只调用服务端 CopyChunk，移动严格在复制完成之后删除源。
    """
    state = multi_share
    monkeypatch.setattr(smbclient, "stat", Mock(side_effect=FileNotFoundError(errno.ENOENT, "missing")))
    monkeypatch.setattr(smbclient, "remove", state.client.remove)
    state.client.reset_mock()
    assert getattr(state.storage, mode)(state.source, Path("/video/Movie"), "renamed.mkv") is True
    state.client.copyfile.assert_called_once_with(
        r"\\10.10.10.11\downloads\Movie\movie.mkv", r"\\10.10.10.11\video\Movie\renamed.mkv",
        **state.storage._connection_options(),
    )
    assert [call[0] for call in state.client.mock_calls] == (["copyfile", "remove"] if mode == "move" else ["copyfile"])
    state.storage.download.assert_not_called()
    state.storage.upload.assert_not_called()


@pytest.mark.parametrize("failure", ["target_exists", "target_denied", "copy", "remove"])
def test_cross_share_move_failure_is_conservative(multi_share, monkeypatch, failure):
    """
    目标冲突、查询失败和复制失败不删源；删源失败报错并保留已复制结果。
    """
    state = multi_share
    stat = Mock(side_effect=FileNotFoundError(errno.ENOENT, "missing"))
    if failure == "target_exists":
        stat.side_effect = None
    elif failure == "target_denied":
        stat.side_effect = PermissionError(errno.EACCES, "denied")
    monkeypatch.setattr(smbclient, "stat", stat)
    monkeypatch.setattr(smbclient, "remove", state.client.remove)
    if failure in ("copy", "remove"):
        getattr(state.client, "copyfile" if failure == "copy" else "remove").side_effect = OSError("failed")
    assert state.storage.move(state.source, Path("/video/Movie"), "renamed.mkv") is False
    assert state.client.remove.call_count == (1 if failure == "remove" else 0)
    assert state.client.copyfile.call_count == (1 if failure in ("copy", "remove") else 0)
    state.storage.download.assert_not_called()
    state.storage.upload.assert_not_called()


def test_cross_share_hardlink_fails_without_side_effects(multi_share):
    """
    标准 SMB 不支持跨共享硬链接，不能偷偷改为复制或中转。
    """
    assert multi_share.storage.link(multi_share.source, Path(multi_share.target.path)) is False
    multi_share.client.link.assert_not_called()
    multi_share.client.copyfile.assert_not_called()
    multi_share.client.makedirs.assert_not_called()


@pytest.mark.parametrize("conf, share", [
    ({"share": "video"}, "video"),
    ({"shares": ["video"]}, "video"),
    ({"shares": ["video", "downloads"]}, "video"),
    ({"shares": ["downloads", "video"]}, "downloads"),
])
def test_storage_usage_reports_first_share_without_double_counting(multi_share, monkeypatch, conf, share):
    """
    单共享兼容旧容量合同，多共享按首项返回可用容量，不能重复累计卷空间。
    """
    multi_share.storage._configure_shares(conf)
    stat_volume = Mock(return_value=SimpleNamespace(
        total_size=4096, caller_available_size=1024, actual_available_size=2048,
    ))
    monkeypatch.setattr(smbclient, "stat_volume", stat_volume)

    result = multi_share.storage.usage()

    assert result.total == 4096
    assert result.available == 1024
    stat_volume.assert_called_once_with(f"\\\\10.10.10.11\\{share}", **multi_share.storage._connection_options())


def test_multi_share_usage_query_failure_remains_unavailable(multi_share, monkeypatch):
    """
    首项不可查询时保留失败语义，不能悄悄改用另一共享的容量。
    """
    stat_volume = Mock(side_effect=PermissionError("denied"))
    monkeypatch.setattr(smbclient, "stat_volume", stat_volume)
    assert multi_share.storage.usage() is None
    stat_volume.assert_called_once_with(r"\\10.10.10.11\video", **multi_share.storage._connection_options())


@pytest.fixture
def snapshot_server(smb_storage, monkeypatch):
    """
    仅替换 SMB SDK 的文件系统边界，保留真实目录映射、文件项构造和快照遍历。
    """
    storage = smb_storage.storage
    smb_storage.state["conf"] = {"host": "smb.example", "share": "media"}
    storage.init_storage()
    tree = {
        "/downloads": {"directory": True, "mtime": 50},
        "/downloads/Series": {"directory": True, "mtime": 50},
        "/downloads/Series/Season01": {"directory": True, "mtime": 50},
        "/downloads/Series/Season01/old.mkv": {"directory": False, "mtime": 100, "size": 10},
    }
    fault = {"operation": None, "path": None}

    def relative(path):
        """
        将 SDK 的 UNC 路径转换为测试树的存储内键。
        """
        return storage._relative_path(path).rstrip("/")

    def read_node(operation, path):
        """
        按操作和路径注入查询故障，其余节点保持真实缺失语义。
        """
        key = relative(path)
        if fault == {"operation": operation, "path": key}:
            raise OSError(errno.EIO, "temporary SMB read failure")
        if key not in tree:
            raise FileNotFoundError(errno.ENOENT, "missing")
        return key, tree[key]

    def list_directory(path, **_connection):
        """
        列出测试树中的直接子项，不递归展开后代。
        """
        key, _node = read_node("list", path)
        return [Path(item).name for item in tree if Path(item).parent.as_posix() == key]

    def stat_item(path, **_connection):
        """
        将节点大小和修改时间投影为 SDK 元数据。
        """
        _key, node = read_node("stat", path)
        return SimpleNamespace(st_mtime=node["mtime"], st_size=node.get("size", 0))

    def is_directory(path, **_connection):
        """
        返回节点类型，保留独立类型查询的故障注入。
        """
        _key, node = read_node("type", path)
        return node["directory"]

    from smbprotocol.exceptions import InvalidInfoClass

    # 保留旧服务端逐项查询及具体断线位置的覆盖。批量回执由独立用例验证。
    monkeypatch.setattr(smb_module, "_query_directory_attributes", Mock(side_effect=InvalidInfoClass()))
    smb_storage.client.listdir.side_effect = list_directory
    monkeypatch.setattr(smbclient, "stat", Mock(side_effect=stat_item))
    monkeypatch.setattr(smbclient.path, "isdir", Mock(side_effect=is_directory))
    monkeypatch.setattr(smbclient.path, "exists", Mock(side_effect=lambda path, **_connection: relative(path) in tree))
    return SimpleNamespace(
        storage=storage, module=smb_storage.module, client=smb_storage.client,
        tree=tree, fault=fault, root=Path("/downloads"),
    )


@pytest.mark.parametrize("multiple_shares", [False, True])
@pytest.mark.parametrize("change", ["added", "modified", "moved_old", "deleted"])
def test_snapshot_detects_descendant_changes_without_parent_mtime(snapshot_server, multiple_shares, change):
    """
    SMB 祖先目录时间不变时，单共享与多共享仍能发现后代新增、修改、旧文件移入和删除。
    """
    state = snapshot_server
    if multiple_shares:
        state.storage._configure_shares({"shares": ["downloads", "library"]})
    old_path = "/downloads/Series/Season01/old.mkv"
    new_path = "/downloads/Series/Season01/new.mkv"
    baseline = state.storage.snapshot(state.root)
    assert set(baseline) == {old_path}

    if change in {"added", "moved_old"}:
        state.tree[new_path] = {
            "directory": False, "mtime": 200 if change == "added" else 1, "size": 20,
        }
    elif change == "modified":
        state.tree[old_path].update(size=20, mtime=200)
    else:
        del state.tree[old_path]

    snapshot = state.module.snapshot_storage(
        "smb", state.root, last_snapshot_time=100, previous_snapshot=baseline,
    )
    assert snapshot is not None
    changes = SnapshotStore.compare(baseline, snapshot)
    expected = {"added": [], "modified": []}
    if change == "deleted":
        assert old_path not in snapshot
    else:
        expected["added" if change == "moved_old" else change] = [
            new_path if change in {"added", "moved_old"} else old_path
        ]
    assert changes == expected
    assert baseline[old_path]["size"] == 10


@pytest.mark.parametrize(
    ("operation", "path"),
    [
        ("stat", "/downloads"),
        ("list", "/downloads"),
        ("list", "/downloads/Series/Season01"),
        ("stat", "/downloads/Series/Season01/old.mkv"),
        ("type", "/downloads/Series"),
    ],
)
def test_snapshot_query_failure_is_not_an_empty_or_partial_tree(snapshot_server, operation, path):
    """
    根目录、子目录或文件元数据读取失败时，整个监控路径都不能提交为有效快照。
    """
    state = snapshot_server
    baseline = state.storage.snapshot(state.root)
    state.fault.update(operation=operation, path=path)

    assert state.module.snapshot_storage(
        "smb", state.root, last_snapshot_time=0, previous_snapshot=baseline,
    ) is None
    assert len(baseline) == 1


def test_disconnected_snapshot_preserves_failure_semantics(snapshot_server):
    """
    连接失效不能冒充目录已删除；普通文件浏览仍沿用空列表回退。
    """
    state = snapshot_server
    state.storage._connected = False
    state.client.listdir.side_effect = SMBConnectionClosed("server remains offline")

    assert state.module.snapshot_storage("smb", state.root) is None
    assert state.storage.list(FileItem(storage="smb", type="dir", path="/downloads")) == []


@pytest.mark.parametrize("root_missing", [False, True])
def test_confirmed_empty_snapshot_is_success(snapshot_server, root_missing):
    """
    确认目录已清空或根目录已删除时应返回空快照，而不是失败。
    """
    state = snapshot_server
    baseline = state.storage.snapshot(state.root)
    if root_missing:
        state.tree.clear()
    else:
        del state.tree["/downloads/Series/Season01/old.mkv"]

    assert state.module.snapshot_storage(
        "smb", state.root, last_snapshot_time=100, previous_snapshot=baseline,
    ) == {}


def test_snapshot_keeps_depth_limit(snapshot_server):
    """
    遍历不因 mtime 剪枝，但仍遵守调用方的递归深度预算。
    """
    state = snapshot_server
    state.client.listdir.reset_mock()

    assert state.storage.snapshot(state.root, max_depth=2) == {}
    assert state.client.listdir.call_count == 2


@pytest.mark.parametrize("disk", [False, True])
def test_poll_retries_failed_smb_scan_without_losing_baseline(snapshot_server, monkeypatch, tmp_path, disk):
    """
    SMB 断线时保留旧基线，恢复后发现保留旧 mtime 的移入文件且只派发一次。
    """
    state = snapshot_server
    records = {}
    cache = Mock()
    cache.get.side_effect = lambda key, **_kwargs: records.get(key)
    cache.set.side_effect = lambda key, value, **_kwargs: records.__setitem__(key, value)
    from app.adapters.system.workers import runner
    from app.runtime.workers.manager import WorkerManager

    monkeypatch.setattr(runner, "manager", WorkerManager())
    monkeypatch.setattr("app.monitor.snapshot.get_runtime_setting", lambda _: tmp_path)
    store = SnapshotStore(cache=None if disk else cache)
    baseline = state.storage.snapshot(state.root)
    assert store.save("smb", baseline, file_count=1, last_snapshot_time=100)
    saved_baseline = store.load("smb")
    dispatcher = Mock()
    dispatcher.is_transfer_candidate_path.return_value = True
    dispatcher.handle_file.return_value = True
    chain = SimpleNamespace(snapshot_storage=state.module.snapshot_storage)
    monkeypatch.setattr("app.monitor.poller.StorageChain", lambda: chain)
    poller = RemotePoller(store=store, dispatcher=dispatcher)
    new_path = "/downloads/Series/Season01/new.mkv"
    state.tree[new_path] = {"directory": False, "mtime": 1, "size": 20}
    state.fault.update(operation="list", path="/downloads/Series/Season01")

    assert poller.poll("smb", [state.root]) is None
    assert store.load("smb") == saved_baseline
    dispatcher.handle_file.assert_not_called()

    state.fault.update(operation=None, path=None)
    assert poller.poll("smb", [state.root]) == 2
    dispatcher.handle_file.assert_called_once()
    assert dispatcher.handle_file.call_args.kwargs["event_path"] == Path(new_path)
    assert poller.poll("smb", [state.root]) == 2
    dispatcher.handle_file.assert_called_once()


def test_open_file_stream_uses_shared_read_access_for_concurrent_range_requests(
    connected_smb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    验证 SMB 流式读取以 share_access='rwd' 打开句柄，避免播放器并发 HTTP Range 请求触发独占锁冲突。
    """
    stat = Mock(return_value=SimpleNamespace(st_size=4096, st_mtime=1))
    open_calls: list[dict[str, object]] = []

    def fake_open_file(path: str, **kwargs: object) -> SimpleNamespace:
        """
        记录两次流请求的 SMB 共享访问参数，并返回独立可关闭句柄。
        """
        open_calls.append({"path": path, **kwargs})
        return SimpleNamespace(close=Mock())

    monkeypatch.setattr(smbclient, "stat", stat)
    monkeypatch.setattr(smbclient, "open_file", fake_open_file)

    item = FileItem(storage="smb", type="file", path="/Music/08 - 回到過去.flac", name="08 - 回到過去.flac")
    first = connected_smb.storage.open_file_stream(item)
    second = connected_smb.storage.open_file_stream(item)

    assert first is not None and first[1] == 4096
    assert second is not None and second[1] == 4096
    assert len(open_calls) == 2
    assert all(call.get("mode") == "rb" for call in open_calls)
    assert all(call.get("buffering") == 0 for call in open_calls)
    assert all(call.get("share_access") == "rwd" for call in open_calls)


def test_open_file_stream_serializes_concurrent_reads_and_invalidates_on_transport_error(
    connected_smb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    验证 SMB 流式包装串行化共享连接上的并发读块与关闭，并在读取断线时失效会话以触发重连。
    """
    stat = Mock(return_value=SimpleNamespace(st_size=16, st_mtime=1))
    overlap = {"active": 0, "max_active": 0}
    in_read = threading.Event()
    release_read = threading.Event()
    events: list[str] = []

    class _FakeRawHandle:
        """
        记录并发读写重叠度与关闭顺序的受控 SMB 句柄。
        """

        def __init__(self, payload: bytes, *, block_once: bool = False, fail_error: Exception | None = None) -> None:
            """
            初始化受控句柄的负载、阻塞开关或故障注入。
            """
            self._payload = payload
            self._offset = 0
            self._block_once = block_once
            self._fail_error = fail_error
            self.closed = False

        def seek(self, offset: int, _whence: int = 0) -> int:
            """
            更新读取偏移。
            """
            self._offset = offset
            return self._offset

        def read(self, size: int = -1) -> bytes:
            """
            统计进入读块的并发数并在需要时触发阻塞或断线错误。
            """
            overlap["active"] += 1
            overlap["max_active"] = max(overlap["max_active"], overlap["active"])
            try:
                if self._block_once:
                    self._block_once = False
                    in_read.set()
                    release_read.wait(timeout=2)
                if self._fail_error is not None:
                    raise self._fail_error
                events.append("read")
                end = len(self._payload) if size < 0 else self._offset + size
                data = self._payload[self._offset:end]
                self._offset += len(data)
                return data
            finally:
                overlap["active"] -= 1

        def close(self) -> None:
            """
            记录关闭时序并标记句柄关闭。
            """
            events.append("close")
            self.closed = True

    handles = [
        _FakeRawHandle(b"0123456789abcdef", block_once=True),
        _FakeRawHandle(b"fedcba9876543210"),
        _FakeRawHandle(b"broken", fail_error=SMBConnectionClosed("socket closed")),
    ]
    monkeypatch.setattr(smbclient, "stat", stat)
    monkeypatch.setattr(smbclient, "open_file", lambda _path, **_kwargs: handles.pop(0))

    item = FileItem(storage="smb", type="file", path="/Movies/demo.mkv", name="demo.mkv")
    first = connected_smb.storage.open_file_stream(item)
    second = connected_smb.storage.open_file_stream(item)
    assert first is not None and second is not None
    stream_a, _ = first
    stream_b, _ = second

    results: dict[str, bytes] = {}
    t_read_a = threading.Thread(target=lambda: results.__setitem__("a", stream_a.read(4)))
    t_read_a.start()
    assert in_read.wait(timeout=2)
    t_read_b = threading.Thread(target=lambda: results.__setitem__("b", stream_b.read(4)))
    t_close_a = threading.Thread(target=stream_a.close)
    t_read_b.start()
    t_close_a.start()
    release_read.set()
    t_read_a.join(timeout=2)
    t_read_b.join(timeout=2)
    t_close_a.join(timeout=2)
    stream_b.close()

    assert overlap["max_active"] == 1
    assert results == {"a": b"0123", "b": b"fedc"}
    assert stream_a.read(4) == b""
    assert events.index("read") < events.index("close")

    third = connected_smb.storage.open_file_stream(item)
    assert third is not None
    stream_c, _ = third
    with pytest.raises(SMBConnectionClosed):
        stream_c.read(4)
    stream_c.close()
    assert connected_smb.storage._connected is False
