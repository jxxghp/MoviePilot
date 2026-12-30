"""
磁盘快照在真实 Worker、增量、迁移及异常恢复中的契约。
"""

import json
from io import StringIO
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock

import pytest

from app.adapters.system import snapshotindex
from app.adapters.system.workers import runner
from app.application.storage import SnapshotOutput, StorageModuleCallPolicy
from app.foundation.jsonstream import JsonStream
from app.monitor.poller import RemotePoller
from app.monitor.snapshot import SnapshotStore
from app.runtime.workers.manager import WorkerManager


@pytest.fixture
def disk(tmp_path, monkeypatch):
    """
    只读写隔离缓存，独立调度器避免生命周期用例相互影响。
    """
    monkeypatch.setattr("app.monitor.snapshot.get_runtime_setting", lambda _: tmp_path)
    monkeypatch.setattr(runner, "manager", WorkerManager())
    return SnapshotStore(cancel=Event())


def test_index_incremental_rollback_and_rebuild(disk, monkeypatch):
    """
    真实重建后跳过未变化子树，部分失败撤销该根并固定游标，单根重建保留其余根。
    """
    roots = [Path("/a"), Path("/ab")]
    chain = MagicMock()
    monkeypatch.setattr("app.monitor.poller.StorageChain", lambda: chain)
    dispatcher = MagicMock()
    poller = RemotePoller(disk, dispatcher)
    one = {"size": 1, "modify_time": 10, "fileid": "1"}
    first = {"/a/old": one, "/a/b/keep": one, "/a/gone": one}
    second = {"/ab/other": one}
    chain.snapshot_storage.side_effect = [first, None, first, second]
    assert poller.poll("smb", roots) is None
    assert disk.summary("smb") is None
    assert poller.poll("smb", roots) == 4
    assert disk.summary("smb")["timestamp"] == 10
    assert "snapshot" not in disk.summary("smb")
    dispatcher.handle_file.assert_not_called()

    def partial(path, previous_snapshot, **_):
        """
        模拟已写入部分新项的严格存储中途失败。
        """
        assert isinstance(previous_snapshot, SnapshotOutput)
        assert previous_snapshot.previous() == first | second
        if path == roots[1]:
            previous_snapshot.write("/ab/bad", one)
            return None
        previous_snapshot.retain("/a/b/")
        previous_snapshot.write("/a/old", dict(one, fileid="2"))
        previous_snapshot.write("/a/added", dict(one, modify_time=20))
        return {}

    chain.snapshot_storage.side_effect = partial
    assert poller.poll("smb", roots) == 4
    assert disk.summary("smb")["timestamp"] == 10
    assert set(disk.load("smb")["snapshot"]) == {"/a/b/keep", "/a/added", "/a/old", "/ab/other"}
    assert [c.kwargs["event_path"] for c in dispatcher.handle_file.call_args_list] == [Path("/a/added"), Path("/a/old")]
    chain.snapshot_storage.side_effect = [None, None, {"/a/new": one}, {"/a/new": one}, second]
    before = disk.summary("smb")
    assert poller.poll("smb", roots) is None
    assert disk.summary("smb") == before
    assert poller.force_full_scan("smb", roots[0])
    assert disk.load("smb")["snapshot"] == {"/a/new": one, **second}
    assert poller.poll("smb", roots) == 2
    assert dispatcher.handle_file.call_count == 3
    disk.cancel.set()
    assert poller.poll("smb", roots) is None
    assert disk.reset("smb") and disk.load("smb") is None


def test_legacy_migration_and_candidate_failure(disk, tmp_path, monkeypatch):
    """
    迁移大于输入分块的旧文件，截断及回执异常不能吞掉基线或污染原账号。
    """
    base = tmp_path / "snapshots" / "snapshots"
    base.mkdir(parents=True)
    legacy = base / "smb_snapshot"
    disk.configure_storage_aliases({"nas": "smb"})
    legacy.write_text('{"snapshot":{', encoding="utf-8")
    assert disk.load_checked("nas") == (None, False)
    assert legacy.is_file()
    data = {f"/剧集/{i}": {"size": i, "fileid": str(i)} for i in range(2000)}
    legacy.write_text(json.dumps(dict(snapshot=data, timestamp=12, version=2)), encoding="utf-8")
    assert disk.load("nas")["snapshot"] == data
    assert legacy.is_file()
    assert disk.summary("nas")["timestamp"] == 12

    def invalid(_spec, request, **_):
        """
        真实构建后篡改回执模拟管道错误。
        """
        return dict(snapshotindex.build(request, False), file_count=8)

    monkeypatch.setattr(runner, "run", invalid)
    assert not disk.save("nas", {"/a": 1})
    assert disk.load("nas")["snapshot"] == data
    assert set(base.parent.iterdir()) == {base, base.parent / "nas.sqlite"}
    assert disk.load_checked("../nas") == (None, False)


def test_inprocess_migrate(tmp_path):
    """
    进程内复核迁移结果和各种不完整输入，旧标量大小继续可读。
    """
    source = tmp_path / "old.json"
    request = dict(root=str(tmp_path), source=str(source), generation=0, cursor=0, version=2)
    for text in ('{}', '{"snapshot":{},"snapshot":{}}', '{"snapshot":{"x":null}}',
                 '{"snapshot":{42:2}}', '{"snapshot":{}}x', '{"snapshot":{"x":1'):
        source.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            snapshotindex.build(request, True)
        (tmp_path / "next.db").unlink()
    source.write_text('{"snapshot":{"/x":2},"timestamp":3}', encoding="utf-8")
    assert snapshotindex.build(request, True)["file_count"] == 1
    assert list(JsonStream(StringIO('[1,2,{"x":3}]')).items()) == [1, 2, {"x": 3}]
    with pytest.raises(ValueError):
        JsonStream(StringIO('"abc"'), 3).value()


def test_storage_plugin_receives_legacy_mapping():
    """
    插件仍能直接使用完整的上轮字典，不能观察内部文件写入回调。
    """
    policy = StorageModuleCallPolicy("smb")
    output = SnapshotOutput(MagicMock(), MagicMock(), lambda: {"/old": {"size": 1}})
    invocation = policy.prepare_call("snapshot_storage", MagicMock(), (), {"previous_snapshot": output})
    assert invocation.kwargs["previous_snapshot"] == {"/old": {"size": 1}}


def test_unvisited_directory_range_and_failure_are_preserved():
    """
    内置快照输出跳过未变化子树、深度截断或非严格读取异常的目录，忽略无路径对象。
    """
    from types import SimpleNamespace

    from app.modules.filemanager.storages import StorageBase

    kept = []
    storage = MagicMock()
    storage.snapshot_check_folder_modtime = True
    output = SnapshotOutput(MagicMock(), kept.append, lambda: {})
    for path, depth, modified in [("", 0, 0), ("/old", 1, 10), ("/deep", 5, 30), ("/bad", 1, 30)]:
        storage._snapshot_list.side_effect = OSError("临时中断")
        item = SimpleNamespace(path=path, type="dir", modify_time=modified)
        StorageBase._stream_snapshot(storage, item, output, 20, depth, 5)
    assert kept == ["/old", "/deep", "/bad"]
    storage._snapshot_read_error.assert_called_once()
    output.write.assert_not_called()


def test_corrupt_snapshot_requires_explicit_reset_and_cancel_keeps_baseline(disk, tmp_path, monkeypatch):
    """
    损坏基线不能被自动清空，重置后可重建；取消及中断写入都保留上次成功数据。
    """
    target = disk.index("smb").target
    target.write_bytes(b"bad database")
    assert disk.load_checked("smb") == (None, False)
    assert disk.summary("smb") is None
    assert target.read_bytes() == b"bad database"
    assert disk.reset("smb")
    assert disk.save("smb", {"/old": 1}, snapshot_time=100)
    previous = target.read_bytes()
    disk.cancel.set()
    assert not disk.save("smb", {"/new": 1})
    disk.cancel.clear()
    assert previous == target.read_bytes()
    monkeypatch.setattr(runner, "run", MagicMock(side_effect=TimeoutError("timeout")))
    assert not disk.save("smb", {"/new": 1})
    assert previous == target.read_bytes()
    assert list((tmp_path / "snapshots").iterdir()) == [target]
