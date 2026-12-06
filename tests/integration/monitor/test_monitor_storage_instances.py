"""
多实例监控的稳定快照归属、轮询作用域及同路径事件隔离。
"""

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.application.storage import StorageHelper, StorageSnapshot, normalize_storage_configurations
from app.monitor.dispatcher import TransferDispatcher
from app.monitor.monitor import Monitor
from app.monitor.poller import RemotePoller
from app.monitor.snapshot import SnapshotStore
from app.schemas.system import StorageConf, TransferDirectoryConf
from app.schemas.types import MediaType


@pytest.fixture
def accounts(monkeypatch):
    """
    原账号使用无 ID 旧配置的确定性身份，新账号使用独立自定义 ID。
    """
    legacy = StorageConf(**normalize_storage_configurations([{"type": "smb", "name": "原账号"}])[0])
    values = [legacy, StorageConf(id="nas-backup", type="smb", name="新账号")]
    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: list(values)))
    return values


def _cache():
    """
    用字节字典模拟快照缓存接口，记录读写和删除，不访问用户文件。
    """
    values = {}
    cache = MagicMock()
    cache.get.side_effect = lambda key, **_kwargs: values.get(key)
    cache.set.side_effect = lambda key, value, **_kwargs: values.__setitem__(key, value)
    cache.exists.side_effect = lambda key, **_kwargs: key in values
    cache.delete.side_effect = lambda key, **_kwargs: values.pop(key, None)
    return cache, values


def _baseline():
    """
    保留增量游标、文件 ID 及未知扩展，旧快照不能被恢复过程补写或丢弃。
    """
    return {"version": SnapshotStore.VERSION, "timestamp": 123, "file_count": 1,
            "snapshot": {"/downloads/old.mkv": {"size": 10, "modify_time": 100, "fileid": "old-id"}},
            "extension": {"keep": None}}


@pytest.mark.parametrize("redis_legacy", [False, True])
def test_legacy_snapshot_belongs_to_original_account_even_after_reorder(accounts, redis_legacy):
    """
    原类型快照仅供原旧账号读取，新首项不会继承它；读恢复不改写任何原始字节。
    """
    original_id = accounts[0].id
    accounts.reverse()
    snapshot = StorageSnapshot(accounts)
    assert snapshot.get_id("smb") == "nas-backup"
    assert snapshot.legacy_snapshot_aliases == {original_id: "smb"}
    cache, values = _cache()
    legacy_cache, legacy_values = _cache()
    payload = json.dumps(_baseline()).encode()
    (legacy_values if redis_legacy else values)["smb_snapshot"] = payload
    store = SnapshotStore(cache=cache)
    store._legacy_cache = legacy_cache if redis_legacy else None
    store.configure_storage_aliases(snapshot.legacy_snapshot_aliases)
    before, redis_before = deepcopy(values), deepcopy(legacy_values)
    assert store.load_checked(original_id) == (_baseline(), True)
    assert store.load_checked("nas-backup") == (None, True)
    assert values == before and legacy_values == redis_before
    assert store.save(original_id, {"/downloads/new.mkv": {"size": 20, "modify_time": 200}}, file_count=1)
    assert store.load(original_id)["snapshot"] == {"/downloads/new.mkv": {"size": 20, "modify_time": 200}}
    assert (legacy_values if redis_legacy else values)["smb_snapshot"] == payload


@pytest.mark.parametrize("failed_key", ["canonical", "legacy", "corrupt"])
def test_snapshot_read_failure_never_turns_legacy_baseline_into_first_scan(accounts, failed_key):
    """
    精确键或历史后备读取失败、数据损坏时封口，不当作无快照重新建立基准。
    """
    original_id = accounts[0].id
    cache, values = _cache()
    values["smb_snapshot"] = b"not-json" if failed_key == "corrupt" else json.dumps(_baseline()).encode()
    store = SnapshotStore(cache=cache)
    store.configure_storage_aliases(StorageSnapshot(accounts).legacy_snapshot_aliases)

    def read(key, **_kwargs):
        """
        精确注入某个读边界的故障，保留其余真实键匹配。
        """
        if key == (f"{original_id}_snapshot" if failed_key == "canonical" else "smb_snapshot") and failed_key != "corrupt":
            raise OSError("fixture read failure")
        return values.get(key)

    cache.get.side_effect = read
    assert store.load_checked(original_id) == (None, False)
    cache.set.assert_not_called()
    cache.delete.assert_not_called()


@pytest.mark.parametrize("reset_original", [False, True])
def test_snapshot_reset_only_clears_selected_instance_and_its_own_migration_alias(accounts, reset_original):
    """
    新账号重置不触碰旧基线；原账号重置连同自身后备一起清除，防止基线复活。
    """
    original_id = accounts[0].id
    cache, values = _cache()
    payload = json.dumps(_baseline()).encode()
    values.update({f"{original_id}_snapshot": payload, "nas-backup_snapshot": payload, "smb_snapshot": payload})
    store = SnapshotStore(cache=cache)
    store.configure_storage_aliases(StorageSnapshot(accounts).legacy_snapshot_aliases)
    assert store.reset(original_id if reset_original else "nas-backup")
    assert set(values) == ({"nas-backup_snapshot"} if reset_original else {f"{original_id}_snapshot", "smb_snapshot"})


def test_legacy_monitor_snapshot_api_resolves_current_first_instead_of_old_cache_owner(accounts):
    """
    插件继续传类型时，监控公开接口始终取当前首实例，迁移归属不改变调用语义。
    """
    original_id = accounts[0].id
    cache, values = _cache()
    store = SnapshotStore(cache=cache)
    store.configure_storage_aliases(StorageSnapshot(accounts).legacy_snapshot_aliases)
    values["smb_snapshot"] = json.dumps(_baseline()).encode()
    assert store.save("nas-backup", {}, file_count=0, snapshot_time=456)
    monitor = object.__new__(Monitor)
    monitor._store = store
    assert monitor.load_snapshot("smb")["timestamp"] == 123
    accounts.reverse()
    assert monitor.load_snapshot("smb")["timestamp"] == 456
    assert monitor.reset_snapshot("smb")
    assert set(values) == {"smb_snapshot"}
    assert store.load(original_id) == _baseline()


def test_poll_keeps_entry_identity_through_reorder_and_new_poll_uses_new_first(accounts, monkeypatch):
    """
    扫描中改序不改变本轮分发、锁或保存键，下一轮旧类型请求再匹配新首项。
    """
    original_id = accounts[0].id
    store, dispatcher = MagicMock(), MagicMock()
    store.load_checked.return_value = ({"timestamp": 100, "snapshot": {}}, True)
    store.save.return_value = True
    dispatcher.is_transfer_candidate_path.return_value = True
    seen = []

    def snapshot_storage(**kwargs):
        """
        第一轮快照进行中改变配置顺序，并检查嵌套旧类型读仍绑定原账号。
        """
        seen.append(kwargs["storage"])
        if len(seen) == 1:
            accounts.reverse()
            assert StorageHelper().get_storage("smb").id == original_id
        return {"/downloads/movie.mkv": {"size": 10, "modify_time": 200}}

    monkeypatch.setattr("app.monitor.poller.StorageChain", lambda: SimpleNamespace(snapshot_storage=snapshot_storage))
    poller = RemotePoller(store=store, dispatcher=dispatcher)
    assert poller.poll("smb", [Path("/downloads")]) == 1
    assert poller.poll("smb", [Path("/downloads")]) == 1
    assert seen == [original_id, "nas-backup"]
    assert [call.args[0] for call in store.save.call_args_list] == seen
    assert [call.kwargs["storage"] for call in dispatcher.handle_file.call_args_list] == seen
    assert set(poller._locks) == set(seen)


def test_force_scan_and_monitor_job_adjustment_share_entry_account(accounts, monkeypatch):
    """
    强制扫描与公开轮询入口的调度更新都使用同一个精确账号，不使用旧类型作任务键。
    """
    original_id = accounts[0].id
    store, dispatcher = MagicMock(), MagicMock()
    store.load_checked.return_value = ({"timestamp": 100, "snapshot": {}}, True)
    store.save.return_value = True
    dispatcher.is_transfer_candidate_path.return_value = True
    snapshot = MagicMock(return_value={"/downloads/movie.mkv": {"size": 10, "modify_time": 200}})
    monkeypatch.setattr("app.monitor.poller.StorageChain", lambda: SimpleNamespace(snapshot_storage=snapshot))
    poller = RemotePoller(store=store, dispatcher=dispatcher)
    assert poller.force_full_scan("smb", Path("/downloads"))
    assert snapshot.call_args.kwargs["storage"] == original_id
    assert store.save.call_args.args[0] == original_id
    assert dispatcher.handle_file.call_args.kwargs["storage"] == original_id
    monitor = object.__new__(Monitor)
    monkeypatch.setattr(monitor, "_Monitor__accepting_work", lambda: True)
    monitor._poller = MagicMock()
    monitor._poller.poll.return_value = 1
    monitor._scheduler = MagicMock()
    monitor.polling_observer("smb", [Path("/downloads")])
    monitor._poller.poll.assert_called_once_with(storage=original_id, mon_paths=[Path("/downloads")])
    monitor._scheduler.get_job.assert_called_once_with(f"monitor_{original_id}")


def test_dispatcher_keeps_same_path_accounts_and_legacy_directory_media_types_separate(accounts, monkeypatch):
    """
    同路径事件分别查重并取得各自目录媒体类型，旧类型目录只授权首账号。
    """
    original_id = accounts[0].id
    directories = [TransferDirectoryConf(storage="smb", download_path="/downloads", monitor_type="monitor", media_type="电影"),
                   TransferDirectoryConf(storage="nas-backup", download_path="/downloads", monitor_type="monitor", media_type="电视剧")]
    monkeypatch.setattr("app.monitor.dispatcher.DirectoryHelper.get_download_dirs", lambda _self: directories)
    dispatcher = TransferDispatcher(all_exts=[".mkv"], cache={})
    monkeypatch.setattr(dispatcher, "_should_skip_by_history", lambda **_kwargs: False)
    chain = MagicMock()
    monkeypatch.setattr("app.monitor.dispatcher.TransferChain", lambda: chain)
    path = Path("/downloads/movie.mkv")
    assert dispatcher.handle_file("smb", path, file_size=10)
    assert dispatcher.handle_file("nas-backup", path, file_size=10)
    assert not dispatcher.handle_file(original_id, path, file_size=10)
    calls = chain.do_transfer.call_args_list
    assert [call.kwargs["fileitem"].storage for call in calls] == [original_id, "nas-backup"]
    assert [call.kwargs["mtype"] for call in calls] == [MediaType.MOVIE, MediaType.TV]


def test_monitor_history_alias_is_only_available_to_current_first_instance(accounts, monkeypatch):
    """
    监控查重兼容首账号的旧类型历史，第二账号不因同路径的旧成功记录被吞掉。
    """
    original_id = accounts[0].id
    record = SimpleNamespace(id=1, status=True, src_fileitem={"size": 10}, src="/downloads/movie.mkv", src_storage="smb")
    repository = MagicMock()
    repository.get_by_src.side_effect = lambda _path, *, storage: record if storage == "smb" else None
    monkeypatch.setattr("app.monitor.dispatcher.get_transfer_history_repository", lambda: repository)
    assert TransferDispatcher._should_skip_by_history(original_id, record.src, file_size=10) is True
    assert [call.kwargs["storage"] for call in repository.get_by_src.call_args_list] == [original_id, "smb"]
    repository.get_by_src.reset_mock()
    assert TransferDispatcher._should_skip_by_history("nas-backup", record.src, file_size=10) is False
    repository.get_by_src.assert_called_once_with(record.src, storage="nas-backup")
