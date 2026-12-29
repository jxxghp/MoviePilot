"""
验证 115 存储客户端的文件操作映射与递归监控快照。
"""

import hashlib
import mmap
import os
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import Mock, patch

import pytest
from cryptography.hazmat.primitives import hashes

from app.application.transfer.execution import TransferExecutionConflictError
from app.modules.filemanager.module import FileManagerModule
from app.modules.filemanager.storages import u115 as u115_module
from app.modules.filemanager.storages.local import LocalStorage
from app.modules.filemanager.storages.u115 import U115Pan
from app.modules.filemanager.transhandler import TransHandler
from app.monitor.poller import RemotePoller
from app.monitor.snapshot import SnapshotStore
from app.schemas.exception import StorageOperationUncertainError
from app.schemas.file import FileItem


def _target_dir() -> FileItem:
    """
    构造 115 上传目标目录。
    """
    return FileItem(
        storage="u115",
        path="/library/Test Show (2026)/Season 1",
        type="dir",
        name="Season 1",
        fileid="100",
    )


def _fake_sha1(*_args, **_kwargs) -> tuple[str, str]:
    """
    返回固定的完整与前缀 SHA1，避免单测重复计算文件哈希。
    """
    return "sha1", "sha1"


def _fake_request_api(_method, endpoint, *_args, **_kwargs):
    """
    模拟 115 初始化、凭证和断点续传接口。
    """
    if endpoint == "/open/upload/init":
        return {
            "state": True,
            "data": {
                "bucket": "bucket",
                "object": "object",
                "callback": {"callback": "callback", "callback_var": "var"},
                "pick_code": "pickcode",
                "status": 1,
            },
        }
    if endpoint == "/open/upload/get_token":
        return {
            "endpoint": "endpoint",
            "AccessKeyId": "access_key_id",
            "AccessKeySecret": "access_key_secret",
            "SecurityToken": "security_token",
        }
    if endpoint == "/open/upload/resume":
        return None
    return None


class _FakeBucket:
    """
    模拟 OSS 分片上传客户端。
    """

    complete_payload = {"state": True}
    complete_status = 200

    def __init__(self, *_args, **_kwargs):
        """
        初始化伪造 Bucket。
        """
        pass

    def init_multipart_upload(self, *_args, **_kwargs):
        """
        返回固定 upload_id。
        """
        return SimpleNamespace(upload_id="upload_id")

    def upload_part(self, *_args, **_kwargs):
        """
        返回固定分片 etag。
        """
        return SimpleNamespace(etag="etag")

    def complete_multipart_upload(self, *_args, **_kwargs):
        """
        返回可配置的 115 回调结果。
        """
        response = SimpleNamespace(json=lambda: self.complete_payload)
        return SimpleNamespace(status=self.complete_status, resp=SimpleNamespace(response=response))


def _build_storage() -> U115Pan:
    """
    构造跳过初始化流程的 115 存储实例。
    """
    storage = object.__new__(U115Pan)
    storage._calc_upload_sha1 = _fake_sha1
    storage.get_item = lambda _path: None
    storage._request_api = _fake_request_api
    storage._limit_lock = Lock()
    storage._limit_until = 0.0
    return storage


def _upload_with_fakes(storage: U115Pan, target_dir: FileItem, local_file):
    """
    使用伪造 OSS 和进度回调执行上传。
    """

    with patch(
        "oss2.StsAuth",
        return_value=object(),
    ), patch(
        "oss2.Bucket",
        _FakeBucket,
    ), patch(
        "app.modules.filemanager.storages.u115.transfer_process",
        return_value=lambda _progress: None,
    ):
        return storage.upload(target_dir, local_file)


def test_upload_returns_target_fileitem_when_uploaded_metadata_is_delayed(tmp_path):
    """
    115 上传完成后目录索引暂不可见时，应返回可落库的目标文件项。
    """
    local_file = tmp_path / "Test.Show.S01E01.mkv"
    local_file.write_bytes(b"movie")

    storage = _build_storage()
    uploaded_item = _upload_with_fakes(storage, _target_dir(), local_file)

    assert uploaded_item is not None
    assert uploaded_item.storage == "u115"
    assert uploaded_item.path == "/library/Test Show (2026)/Season 1/Test.Show.S01E01.mkv"
    assert uploaded_item.type == "file"
    assert uploaded_item.size == local_file.stat().st_size


@pytest.mark.parametrize("changed_target", [False, True])
def test_instant_upload_move_uses_exact_bytes_before_deleting_source(
    tmp_path, monkeypatch, changed_target,
):
    """
    秒传回执与严格查询使用相同字节数；真实大小变化仍必须保留源文件。
    """
    local_file = tmp_path / "Test.Show.S01E01.mkv"
    local_file.write_bytes(b"movie" * 251)
    file_size = local_file.stat().st_size
    target_dir = _target_dir()
    target_path = Path(target_dir.path) / local_file.name
    info = {
        "file_id": "200",
        "file_category": "1",
        "file_name": local_file.name,
        "pick_code": "pickcode",
        "size": "0.98 KB",
        "size_byte": file_size,
        "utime": 1,
    }

    def request_api(method, endpoint, *_args, **_kwargs):
        """
        按文件 ID 返回秒传详情，按路径返回删除前的最新详情。
        """
        if endpoint == "/open/upload/init":
            return {"state": True, "data": {"status": 2, "file_id": "200"}}
        assert endpoint == "/open/folder/get_info"
        if method == "GET":
            return info
        return {"state": True, "data": {**info, "size_byte": file_size + int(changed_target)}}

    storage = _build_storage()
    storage._request_api = request_api
    storage.get_folder = lambda _path: target_dir
    monkeypatch.setattr("app.modules.filemanager.storages.u115.time.sleep", lambda _seconds: None)
    local = object.__new__(LocalStorage)
    source = local.get_item_strict(local_file)

    def move():
        """
        执行真实跨存储移动编排，在 API 边界离线模拟 115。
        """
        return TransHandler._TransHandler__execute_transfer_with_steps(
            step_runner=None,
            source_fileitem=source.model_dump(mode="json"),
            target_storage="u115",
            source_oper=local,
            target_oper=storage,
            target_file=target_path,
            transfer_type="move",
        )

    if changed_target:
        with pytest.raises(TransferExecutionConflictError, match="size 已变化"):
            move()
        assert local_file.read_bytes() == b"movie" * 251
    else:
        item, error = move()
        assert error == ""
        assert item.size == file_size
        assert item.fileid == "200"
        assert not local_file.exists()


def _rapid_info(file_id: str = "200", size_byte: Any = 5, **overrides: Any) -> dict[str, Any]:
    """
    构造秒传后按文件标识查询到的文件详情。
    """
    return {
        "file_id": file_id,
        "file_category": "1",
        "file_name": "Test.Show.S01E01.mkv",
        "pick_code": "pickcode",
        "size": "5 B",
        "size_byte": size_byte,
        "utime": 1,
        **overrides,
    }


@pytest.fixture
def rapid_duplicate_upload(tmp_path):
    """
    模拟秒传产生新 ID、路径命中旧 ID 的同目录文件，记录列表和删除顺序。
    """
    local_file = tmp_path / "Test.Show.S01E01.mkv"
    local_file.write_bytes(b"movie")
    target_dir = _target_dir()
    target_path = Path(target_dir.path) / local_file.name
    row = {"fc": "1", "fn": local_file.name, "fs": "5", "sha1": "SHA1"}
    state = SimpleNamespace(
        local_file=local_file, target_dir=target_dir, target_path=target_path,
        rows=[{**row, "fid": "300"}, {**row, "fid": "200"}],
        calls=[], deleted=[], delete_ok=True, path_id="300", list_failed=False,
        change_after_list=False, change_after_delete=False, fail_after_first_page=False,
    )

    def request_api(method, endpoint, *_args, **kwargs):
        """
        在接口边界模拟目录分页、路径反查及按 ID 删除，不接触真实网盘。
        """
        state.calls.append((method, endpoint, kwargs))
        if endpoint == "/open/upload/init":
            return {"state": True, "data": {"status": 2, "file_id": "200"}}
        if endpoint == "/open/folder/get_info":
            if method == "GET":
                return _rapid_info()
            return {"state": True, "data": _rapid_info(file_id=state.path_id)}
        if endpoint == "/open/ufile/files":
            params = kwargs["params"]
            assert params["cid"] == 100
            if state.list_failed or (state.fail_after_first_page and params["offset"]):
                return None
            if state.change_after_list:
                state.path_id = "400"
            return state.rows[params["offset"]:params["offset"] + params["limit"]]
        assert (method, endpoint) == ("POST", "/open/ufile/delete")
        assert local_file.exists()
        state.deleted.append(str(kwargs["data"]["file_ids"]))
        if state.change_after_delete:
            state.path_id = "400"
        return {"state": state.delete_ok}

    storage = _build_storage()
    storage._request_api = request_api
    storage.get_folder = lambda _path: target_dir
    del storage.get_item
    state.storage = storage
    return state


@pytest.mark.parametrize("different_content", [False, True])
def test_rapid_upload_duplicate_move_keeps_content_replacement_guard(
    rapid_duplicate_upload, different_content,
):
    """
    相同内容仅清理本次秒传副本后完成移动；同大小的不同内容仍拦停并保留源文件。
    """
    state = rapid_duplicate_upload
    if different_content:
        state.rows[0]["sha1"] = "different"
    local = object.__new__(LocalStorage)
    source = local.get_item_strict(state.local_file)

    def move():
        """
        通过真实整理步骤执行上传和删源，以验证修复没有绕过身份保护。
        """
        return TransHandler._TransHandler__execute_transfer_with_steps(
            step_runner=None, source_fileitem=source.model_dump(mode="json"),
            target_storage="u115", source_oper=local, target_oper=state.storage,
            target_file=state.target_path, transfer_type="move",
        )

    if different_content:
        with pytest.raises(TransferExecutionConflictError, match="已被替换"):
            move()
        assert state.local_file.read_bytes() == b"movie"
        assert state.deleted == []
    else:
        item, error = move()
        assert error == "" and item.fileid == "300"
        assert not state.local_file.exists()
        assert state.deleted == ["200"]


def test_rapid_upload_duplicate_proof_spans_pages_and_only_removes_uploaded_id(rapid_duplicate_upload):
    """
    跨页核对两个 ID，保留其他同内容文件及同名异内容文件，避免扩大清理范围。
    """
    state = rapid_duplicate_upload
    state.rows[1:1] = [
        {**state.rows[0], "fid": str(1000 + index)} for index in range(999)
    ]
    state.rows.append({**state.rows[0], "fid": "9999", "sha1": "different"})

    item = state.storage.upload(state.target_dir, state.local_file)

    assert item.fileid == "300"
    assert state.deleted == ["200"]
    assert [kwargs["params"]["offset"] for _, endpoint, kwargs in state.calls
            if endpoint == "/open/ufile/files"] == [0, 1000]


def test_rapid_upload_duplicate_discards_partial_directory_proof(rapid_duplicate_upload):
    """
    首页面已包含两个 ID，后续分页失败时仍不允许凭部分结果清理。
    """
    state = rapid_duplicate_upload
    state.rows.extend({**state.rows[0], "fid": str(1000 + index)} for index in range(998))
    state.fail_after_first_page = True

    item = state.storage.upload(state.target_dir, state.local_file)

    assert item.fileid == "200"
    assert state.deleted == []
    assert state.local_file.exists()


def test_rapid_upload_duplicate_replaced_after_cleanup_preserves_move_source(rapid_duplicate_upload):
    """
    收敛回执后路径再次被替换时，原有删源前身份校验仍必须拦停。
    """
    state = rapid_duplicate_upload
    state.change_after_delete = True
    local = object.__new__(LocalStorage)
    source = local.get_item_strict(state.local_file)

    with pytest.raises(TransferExecutionConflictError, match="已被替换"):
        TransHandler._TransHandler__execute_transfer_with_steps(
            step_runner=None, source_fileitem=source.model_dump(mode="json"),
            target_storage="u115", source_oper=local, target_oper=state.storage,
            target_file=state.target_path, transfer_type="move",
        )

    assert state.local_file.read_bytes() == b"movie"
    assert state.deleted == ["200"]


@pytest.mark.parametrize("row_index, overrides", [
    (0, {"sha1": None}), (1, {"sha1": "different"}),
    (0, {"fc": "0"}), (1, {"fn": "other.mkv"}),
    (0, {"fs": "6"}), (1, {"fid": "999"}),
])
def test_rapid_upload_duplicate_requires_both_ids_to_match_content(
    rapid_duplicate_upload, row_index, overrides,
):
    """
    缺少摘要、文件身份或精确大小证据时不删除网盘文件，也不改写上传回执。
    """
    state = rapid_duplicate_upload
    state.rows[row_index].update(overrides)

    item = state.storage.upload(state.target_dir, state.local_file)

    assert item.fileid == "200"
    assert state.deleted == []
    assert state.local_file.exists()


@pytest.mark.parametrize("failure", ["list", "replacement", "delete"])
def test_rapid_upload_duplicate_cleanup_failure_preserves_source(rapid_duplicate_upload, failure):
    """
    列表失败和路径变化不触发清理；删除结果不确定时禁止将上传当作失败重传。
    """
    state = rapid_duplicate_upload
    state.list_failed = failure == "list"
    state.change_after_list = failure == "replacement"
    state.delete_ok = failure != "delete"

    if failure == "delete":
        with pytest.raises(StorageOperationUncertainError, match="冗余副本"):
            state.storage.upload(state.target_dir, state.local_file)
        assert state.deleted == ["200"]
    else:
        item = state.storage.upload(state.target_dir, state.local_file)
        assert item.fileid == "200"
        assert state.deleted == []
    assert state.local_file.read_bytes() == b"movie"
    assert sum(endpoint == "/open/upload/init" for _, endpoint, _ in state.calls) == 1


def _rapid_upload(
    tmp_path, monkeypatch, info_responses: list[Any], *,
    path_item: Optional[FileItem] = None, file_id: Optional[str] = "200",
) -> tuple[Optional[FileItem], list[float], list[str]]:
    """
    执行一次秒传上传，按顺序返回文件详情并记录等待秒数与接口调用。
    """
    local_file = tmp_path / "Test.Show.S01E01.mkv"
    local_file.write_bytes(b"movie")
    responses = iter(info_responses)
    sleeps: list[float] = []
    calls: list[str] = []

    def request_api(method, endpoint, *_args, **_kwargs):
        """
        秒传初始化后按调用顺序返回预设详情。
        """
        calls.append(f"{method} {endpoint}")
        if endpoint == "/open/upload/init":
            return {"state": True, "data": {"status": 2, "file_id": file_id}}
        assert (method, endpoint) == ("GET", "/open/folder/get_info")
        return next(responses)

    storage = _build_storage()
    storage._request_api = request_api
    storage.get_item = lambda _path: calls.append("get_item") or path_item
    monkeypatch.setattr("app.modules.filemanager.storages.u115.time.sleep", sleeps.append)
    return storage.upload(_target_dir(), local_file), sleeps, calls


@pytest.mark.parametrize("path_visible", [False, True])
def test_rapid_upload_confirmed_on_first_attempt_does_not_sleep(tmp_path, monkeypatch, path_visible):
    """
    秒传详情首次即可见时立即返回，不再固定等待。
    """
    path_item = FileItem(type="file", fileid="200", size=5) if path_visible else None
    item, sleeps, calls = _rapid_upload(tmp_path, monkeypatch, [_rapid_info()], path_item=path_item)

    assert sleeps == []
    assert calls == ["POST /open/upload/init", "GET /open/folder/get_info", "get_item"]
    assert item == FileItem(
        storage="u115", fileid="200",
        path="/library/Test Show (2026)/Season 1/Test.Show.S01E01.mkv",
        type="file", name="Test.Show.S01E01.mkv", basename="Test.Show.S01E01",
        extension="mkv", pickcode="pickcode", size=5, modify_time=1,
    )


@pytest.mark.parametrize(("misses", "expected_sleeps"), [(1, [0.25]), (2, [0.25, 0.5])])
def test_rapid_upload_retries_with_short_backoff(tmp_path, monkeypatch, misses, expected_sleeps):
    """
    秒传详情暂不可见时只按短退避重试，确认后立即返回。
    """
    item, sleeps, _calls = _rapid_upload(
        tmp_path, monkeypatch, [None] * misses + [_rapid_info()],
    )

    assert sleeps == expected_sleeps
    assert item is not None and item.fileid == "200" and item.size == 5


@pytest.mark.parametrize("unconfirmed", [
    None, {}, _rapid_info(file_id="999"), _rapid_info(file_category="0"), _rapid_info(size_byte=6),
])
def test_rapid_upload_falls_back_to_built_item_after_all_attempts(tmp_path, monkeypatch, unconfirmed):
    """
    重试用尽仍无法确认时，按目标路径查询失败后构造与旧版相同的临时文件项。
    """
    item, sleeps, calls = _rapid_upload(tmp_path, monkeypatch, [unconfirmed] * 4)
    local_file = tmp_path / "Test.Show.S01E01.mkv"

    assert sleeps == [0.25, 0.5, 1.0]
    assert sum(sleeps) <= 2
    assert calls.count("GET /open/folder/get_info") == 4
    assert calls[-1] == "get_item"
    assert item == FileItem(
        storage="u115", path="/library/Test Show (2026)/Season 1/Test.Show.S01E01.mkv",
        type="file", name="Test.Show.S01E01.mkv", basename="Test.Show.S01E01",
        extension="mkv", size=5, modify_time=local_file.stat().st_mtime,
    )


def test_rapid_upload_prefers_path_lookup_when_id_is_not_confirmed(tmp_path, monkeypatch):
    """
    按标识确认失败后仍沿用按目标路径查询的结果。
    """
    path_item = FileItem(storage="u115", path="/x/Test.Show.S01E01.mkv", type="file", fileid="300")

    item, _sleeps, _calls = _rapid_upload(tmp_path, monkeypatch, [None] * 4, path_item=path_item)

    assert item is path_item


def test_rapid_upload_without_file_id_skips_confirmation(tmp_path, monkeypatch):
    """
    秒传未返回文件标识时不等待，直接按目标路径查询。
    """
    _item, sleeps, calls = _rapid_upload(tmp_path, monkeypatch, [], file_id=None)

    assert sleeps == []
    assert calls == ["POST /open/upload/init", "get_item"]


def test_rapid_upload_pending_size_uses_local_exact_bytes(tmp_path, monkeypatch):
    """
    同一文件的大小始终未填充时，保留远端标识并以本地精确字节数补全。
    """
    item, sleeps, calls = _rapid_upload(tmp_path, monkeypatch, [_rapid_info(size_byte=0)] * 4)

    assert sleeps == [0.25, 0.5, 1.0]
    assert calls.count("get_item") == 1
    assert item is not None and item.fileid == "200" and item.pickcode == "pickcode" and item.size == 5


def test_rapid_upload_stops_confirming_during_risk_cooldown(tmp_path, monkeypatch):
    """
    风控冷却期间不再追加确认查询或等待，直接返回临时文件项。
    """
    local_file = tmp_path / "Test.Show.S01E01.mkv"
    local_file.write_bytes(b"movie")
    sleeps: list[float] = []
    calls: list[str] = []
    storage = _build_storage()

    def request_api(method, endpoint, *_args, **_kwargs):
        """
        首次确认查询触发风控冷却。
        """
        calls.append(f"{method} {endpoint}")
        if endpoint == "/open/upload/init":
            return {"state": True, "data": {"status": 2, "file_id": "200"}}
        storage._limit_until = 2**40
        return None

    storage._request_api = request_api
    storage.get_item = lambda _path: calls.append("get_item")
    monkeypatch.setattr("app.modules.filemanager.storages.u115.time.sleep", sleeps.append)

    item = storage.upload(_target_dir(), local_file)

    assert sleeps == []
    assert calls == ["POST /open/upload/init", "GET /open/folder/get_info"]
    assert item is not None and item.fileid is None and item.size == 5


def test_upload_requires_review_when_complete_callback_reports_failure(tmp_path):
    """
    115 完成回调失败且目标未确认时，应保留源文件并禁止自动重传。
    """
    local_file = tmp_path / "Test.Show.S01E02.mkv"
    local_file.write_bytes(b"movie")

    storage = _build_storage()
    with patch.object(
        _FakeBucket,
        "complete_payload",
        {"state": False, "message": "callback failed"},
    ):
        with pytest.raises(StorageOperationUncertainError, match="禁止自动重传"):
            _upload_with_fakes(storage, _target_dir(), local_file)
    assert local_file.read_bytes() == b"movie"


@pytest.mark.parametrize("callback_payload", [
    {"state": False}, {"state": True, "data": {"file_id": "200"}}, None, [],
])
@pytest.mark.parametrize("remote_hash", [None, "SHA1"])
def test_callback_203_requires_matching_remote_identity(
    tmp_path, monkeypatch, callback_payload, remote_hash,
):
    """
    203 只能在目标路径、名称、类型、精确字节数及可用的标识和哈希一致时成功。
    """
    local_file = tmp_path / "episode.mkv"
    local_file.write_bytes(b"movie")
    target_dir = _target_dir()
    target_path = Path(target_dir.path) / local_file.name
    info = {
        "file_id": "200", "file_category": "1", "file_name": local_file.name,
        "size_byte": "5", "size": "0.00 KB", "sha1": remote_hash,
    }
    calls = []

    def request_api(method, endpoint, *args, **kwargs):
        """
        在开放接口边界返回可核验的目标，保留真实上传及元数据解析。
        """
        calls.append(endpoint)
        if endpoint == "/open/folder/get_info":
            assert method == "POST" and kwargs["data"] == {"path": target_path.as_posix()}
            return {"state": True, "data": info}
        return _fake_request_api(method, endpoint, *args, **kwargs)

    storage = _build_storage()
    storage._request_api = request_api
    monkeypatch.setattr(_FakeBucket, "complete_status", 203)
    monkeypatch.setattr(_FakeBucket, "complete_payload", callback_payload)
    item = _upload_with_fakes(storage, target_dir, local_file)

    assert item.fileid == "200" and item.path == target_path.as_posix()
    assert item.size == 5 and local_file.read_bytes() == b"movie"
    assert calls.count("/open/upload/init") == 1
    assert calls.count("/open/folder/get_info") == 1


@pytest.mark.parametrize("remote_data", [
    None, {}, {"file_id": None}, {"file_id": "201"}, {"file_category": "0"},
    {"file_name": "other.mkv"}, {"size_byte": 6}, {"size_byte": None},
    {"size_byte": 5.9}, {"sha1": "different"},
])
def test_callback_203_rejects_incomplete_or_conflicting_metadata(tmp_path, monkeypatch, remote_data):
    """
    203 后目标暂不可见、身份缺失或冲突时不得伪造成功回执，也不能删除本地源。
    """
    local_file = tmp_path / "episode.mkv"
    local_file.write_bytes(b"movie")
    info = {
        "file_id": "200", "file_category": "1", "file_name": local_file.name,
        "size_byte": 5, "sha1": "sha1",
    }

    def request_api(method, endpoint, *args, **kwargs):
        """
        模拟 203 后目标元数据仍不可用或已与上传身份冲突。
        """
        if endpoint == "/open/folder/get_info":
            data = {**info, **remote_data} if remote_data else remote_data
            return {"state": True, "data": data}
        return _fake_request_api(method, endpoint, *args, **kwargs)

    storage = _build_storage()
    storage._request_api = request_api
    monkeypatch.setattr(_FakeBucket, "complete_status", 203)
    monkeypatch.setattr(_FakeBucket, "complete_payload", {"state": False, "data": {"file_id": "200"}})
    with pytest.raises(StorageOperationUncertainError, match="禁止自动重传"):
        _upload_with_fakes(storage, _target_dir(), local_file)
    assert local_file.read_bytes() == b"movie"


@pytest.mark.parametrize("callback_payload", [{"state": False}, None])
def test_callback_200_failure_also_verifies_remote_file(tmp_path, monkeypatch, callback_payload):
    """
    HTTP 200 的业务失败或缺失回调也先核验远端，避免误触发第二次上传。
    """
    local_file = tmp_path / "episode.mkv"
    local_file.write_bytes(b"movie")

    def request_api(method, endpoint, *args, **kwargs):
        """
        回调未确认时提供完整的目标身份。
        """
        if endpoint == "/open/folder/get_info":
            return {"state": True, "data": {
                "file_id": "200", "file_category": "1", "file_name": local_file.name,
                "size_byte": 5, "sha1": "sha1",
            }}
        return _fake_request_api(method, endpoint, *args, **kwargs)

    storage = _build_storage()
    storage._request_api = request_api
    monkeypatch.setattr(_FakeBucket, "complete_payload", callback_payload)
    assert _upload_with_fakes(storage, _target_dir(), local_file).fileid == "200"


@pytest.mark.parametrize("response_kind", ["xml", "exception", "query_error"])
def test_callback_203_handles_xml_sdk_errors_and_failed_verification(tmp_path, monkeypatch, response_kind):
    """
    兼容 OSS 的 XML 错误体和异常形式；核验接口失败时仍保留不确定性。
    """
    from oss2.exceptions import ServerError

    local_file = tmp_path / "episode.mkv"
    local_file.write_bytes(b"movie")

    def request_api(method, endpoint, *args, **kwargs):
        """
        仅在目标详情接口模拟不可用，其余请求复用正常上传响应。
        """
        if endpoint == "/open/folder/get_info":
            if response_kind == "query_error":
                raise ConnectionError("verification unavailable")
            return {"state": True, "data": {
                "file_id": "200", "file_category": "1", "file_name": local_file.name,
                "size_byte": 5, "sha1": "sha1",
            }}
        return _fake_request_api(method, endpoint, *args, **kwargs)

    storage = _build_storage()
    storage._request_api = request_api
    complete = Mock()
    if response_kind == "exception":
        complete.side_effect = ServerError(203, {}, b"", details={"Code": "CallbackFailed"})
    else:
        response = SimpleNamespace(json=Mock(side_effect=ValueError("XML CallbackFailed")))
        complete.return_value = SimpleNamespace(status=203, resp=SimpleNamespace(response=response))
    monkeypatch.setattr(_FakeBucket, "complete_multipart_upload", complete)

    if response_kind == "query_error":
        with pytest.raises(StorageOperationUncertainError, match="verification unavailable"):
            _upload_with_fakes(storage, _target_dir(), local_file)
    else:
        assert _upload_with_fakes(storage, _target_dir(), local_file).fileid == "200"
    complete.assert_called_once()
    assert local_file.read_bytes() == b"movie"


@pytest.mark.parametrize("complete_status", [201, 202, 204, 500])
def test_upload_does_not_accept_arbitrary_completion_status(tmp_path, monkeypatch, complete_status):
    """
    未约定的 OSS 完成状态不能按通用 2xx 规则视为上传成功。
    """
    local_file = tmp_path / "episode.mkv"
    local_file.write_bytes(b"movie")
    monkeypatch.setattr(_FakeBucket, "complete_status", complete_status)
    assert _upload_with_fakes(_build_storage(), _target_dir(), local_file) is None
    assert local_file.exists()


@pytest.mark.parametrize("confirmed", [False, True])
def test_callback_203_move_deletes_source_only_after_identity_verification(tmp_path, monkeypatch, confirmed):
    """
    真实跨存储移动编排必须等 203 的远端身份核验成功后才删除源文件。
    """
    local_file = tmp_path / "episode.mkv"
    local_file.write_bytes(b"movie")
    target_dir = _target_dir()
    target_path = Path(target_dir.path) / local_file.name
    info = {
        "file_id": "200", "file_category": "1", "file_name": local_file.name,
        "size_byte": 5, "sha1": "sha1", "pick_code": "pickcode", "utime": 1,
    }
    calls = []

    def request_api(method, endpoint, *args, **kwargs):
        """
        在真实 115 API 边界分别模拟目标可核验与仍不可见。
        """
        calls.append(endpoint)
        if endpoint == "/open/folder/get_info":
            return {"state": True, "data": info if confirmed else None}
        return _fake_request_api(method, endpoint, *args, **kwargs)

    storage = _build_storage()
    storage._request_api = request_api
    storage.get_folder = lambda _path: target_dir
    local = object.__new__(LocalStorage)
    source = local.get_item_strict(local_file)
    monkeypatch.setattr(_FakeBucket, "complete_status", 203)
    with patch("oss2.StsAuth", return_value=object()), patch("oss2.Bucket", _FakeBucket), patch(
        "app.modules.filemanager.storages.u115.transfer_process", return_value=lambda _progress: None,
    ):
        if not confirmed:
            with pytest.raises(StorageOperationUncertainError, match="禁止自动重传"):
                TransHandler._TransHandler__execute_transfer_with_steps(
                    step_runner=None, source_fileitem=source.model_dump(mode="json"),
                    target_storage="u115", source_oper=local, target_oper=storage,
                    target_file=target_path, transfer_type="move",
                )
            assert local_file.read_bytes() == b"movie"
        else:
            item, error = TransHandler._TransHandler__execute_transfer_with_steps(
                step_runner=None, source_fileitem=source.model_dump(mode="json"),
                target_storage="u115", source_oper=local, target_oper=storage,
                target_file=target_path, transfer_type="move",
            )
            assert error == "" and item.fileid == "200"
            assert not local_file.exists()
    assert calls.count("/open/upload/init") == 1


def test_upload_uses_dynamic_part_size(tmp_path):
    """
    115 上传应根据文件大小动态控制 OSS 分片大小。
    """
    local_file = tmp_path / "Test.Show.S01E03.mkv"
    local_file.write_bytes(b"movie")

    storage = _build_storage()
    with patch(
        "oss2.determine_part_size",
        return_value=local_file.stat().st_size,
    ) as determine_part_size_mock:
        uploaded_item = _upload_with_fakes(storage, _target_dir(), local_file)

    assert uploaded_item is not None
    determine_part_size_mock.assert_called_once_with(
        local_file.stat().st_size, preferred_size=10 * 1024 * 1024
    )


def test_upload_part_size_grows_for_large_files():
    """
    大文件上传应自动放大分片大小，避免产生过多分片。
    """
    file_size = int(5.6 * 1024 * 1024 * 1024)

    part_size = U115Pan._U115Pan__get_upload_part_size(file_size)

    assert part_size == 64 * 1024 * 1024


def test_expired_access_token_uses_refreshed_credentials():
    """
    令牌刷新成功后，请求头和返回值应使用新令牌。
    """
    storage = object.__new__(U115Pan)
    storage._token_lock = Lock()
    storage.get_conf = lambda: {
        "refresh_token": "old-refresh",
        "access_token": "old-access",
        "refresh_time": 1,
        "expires_in": 1,
    }
    storage._U115Pan__refresh_access_token = lambda _token: {
        "refresh_token": "new-refresh",
        "access_token": "new-access",
        "expires_in": 3600,
    }
    saved = []
    headers = []
    storage.set_config = saved.append
    storage._request_utils = SimpleNamespace(update_headers=headers.append)

    assert storage.access_token == "new-access"
    assert saved[0]["refresh_token"] == "new-refresh"
    assert saved[0]["access_token"] == "new-access"
    assert headers == [{"Authorization": "Bearer new-access"}]


@pytest.mark.parametrize("response,expected", [
    (None, False), ({"state": False}, False), ({"state": True}, True),
])
def test_delete_requires_explicit_api_success(response, expected):
    """
    115 删除被拒绝或请求失败时，不能向整理结算谎报源文件已经删除。
    """
    storage = _build_storage()
    storage._request_api = lambda *_args, **_kwargs: response
    assert storage.delete(FileItem(storage="u115", path="/source.mkv", fileid="200")) is expected


def _snapshot_node(
    path: Path, fileid: str, *, directory: bool = False,
    modify_time: int = 50, size: int = 0,
) -> dict[str, Any]:
    """
    构造 115 路径详情接口使用的离线文件元数据。
    """
    return {
        "file_id": fileid,
        "file_category": "0" if directory else "1",
        "file_name": path.name,
        "pick_code": "pickcode",
        "size_byte": size,
        "utime": modify_time,
    }


@pytest.fixture
def snapshot_storage(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """
    在 115 API 边界模拟五层目录，保留真实文件项转换、分页、快照与模块分发。

    所有目录时间固定为 50，不随深层文件变化推进，不读取配置或建立网络会话。
    """
    root = Path("/incoming")
    directories = [root, root / "TV", root / "TV/Chinese", root / "TV/Chinese/Show",
                   root / "TV/Chinese/Show/Season 1"]
    tree = {
        path.as_posix(): _snapshot_node(path, str(index + 1), directory=True)
        for index, path in enumerate(directories)
    }
    parent = directories[-1]
    old_path = (parent / "old.mkv").as_posix()
    tree[old_path] = _snapshot_node(Path(old_path), "100", modify_time=100, size=10)

    def request_api(
        method: str, endpoint: str, field: Optional[str] = None, **kwargs: Any,
    ) -> Any:
        """
        按真实接口的路径、目录标识和分页参数返回元数据，不替换快照遍历。
        """
        if endpoint == "/open/folder/get_info":
            assert method == "POST" and field is None
            return {"state": True, "data": tree.get(kwargs["data"]["path"])}
        assert endpoint == "/open/ufile/files" and method == "GET" and field == "data"
        params = kwargs["params"]
        directory = next(path for path, node in tree.items() if node["file_id"] == str(params["cid"]))
        items = [
            {"fid": node["file_id"], "fn": node["file_name"], "fc": node["file_category"],
             "fs": node["size_byte"], "upt": node["utime"], "pc": node["pick_code"],
             "ico": Path(path).suffix[1:]}
            for path, node in tree.items() if Path(path).parent.as_posix() == directory
        ]
        return items[params["offset"]:params["offset"] + params["limit"]]

    storage = object.__new__(U115Pan)
    api = Mock(side_effect=request_api)
    monkeypatch.setattr(storage, "_request_api", api)
    module = object.__new__(FileManagerModule)
    module._support_storages = ["u115"]
    monkeypatch.setattr(module, "_FileManagerModule__get_storage_oper", Mock(return_value=storage))
    return SimpleNamespace(storage=storage, module=module, api=api, tree=tree,
                           root=root, parent=parent, old_path=old_path)


@pytest.mark.parametrize(("change", "empty_baseline"), [
    ("added", False), ("added", True), ("moved_old", False), ("moved_old", True),
    ("modified", False), ("deleted", False),
])
def test_snapshot_detects_descendant_changes_without_parent_mtime(
    snapshot_storage: SimpleNamespace, change: str, empty_baseline: bool,
) -> None:
    """
    祖先目录时间不变时仍发现新增、保留旧时间的移入、修改和删除，兼容空基线。
    """
    state = snapshot_storage
    if empty_baseline:
        del state.tree[state.old_path]
    baseline = state.storage.snapshot(state.root)
    assert baseline is not None
    assert len(baseline) == (0 if empty_baseline else 1)
    new_path = state.parent / "new.mkv"
    if change in {"added", "moved_old"}:
        state.tree[new_path.as_posix()] = _snapshot_node(
            new_path, "101", modify_time=200 if change == "added" else 1, size=20,
        )
    elif change == "modified":
        state.tree[state.old_path].update(size_byte=20, utime=200)
    else:
        del state.tree[state.old_path]

    snapshot = state.module.snapshot_storage(
        "u115", state.root, last_snapshot_time=100, previous_snapshot=baseline,
    )
    assert snapshot is not None
    expected = {"added": [], "modified": []}
    if change in {"added", "moved_old"}:
        expected["added"] = [new_path.as_posix()]
        assert snapshot[new_path.as_posix()]["fileid"] == "101"
    elif change == "modified":
        expected["modified"] = [state.old_path]
        assert snapshot[state.old_path]["size"] == 20
    else:
        assert state.old_path not in snapshot
    assert SnapshotStore.compare(baseline, snapshot) == expected
    if not empty_baseline:
        assert baseline[state.old_path]["size"] == 10


@pytest.mark.parametrize(("max_depth", "file_count"), [(2, 0), (4, 0), (5, 1)])
def test_snapshot_keeps_depth_limit(
    snapshot_storage: SimpleNamespace, max_depth: int, file_count: int,
) -> None:
    """
    不按目录时间剪枝后仍遵守递归深度预算，不访问预算外的目录。
    """
    state = snapshot_storage
    snapshot = state.storage.snapshot(state.root, last_snapshot_time=100, max_depth=max_depth)
    assert snapshot is not None and len(snapshot) == file_count
    assert sum(call.args[1] == "/open/ufile/files" for call in state.api.call_args_list) == max_depth


def test_snapshot_keeps_u115_directory_pagination(snapshot_storage: SimpleNamespace) -> None:
    """
    深层目录超过单页上限时继续分页，不因祖先目录时间旧而漏掉后续页面。
    """
    state = snapshot_storage
    del state.tree[state.old_path]
    for index in range(1001):
        path = state.parent / f"episode-{index}.mkv"
        state.tree[path.as_posix()] = _snapshot_node(path, str(1000 + index), size=10)

    snapshot = state.storage.snapshot(state.root, last_snapshot_time=100, previous_snapshot={})
    assert snapshot is not None and len(snapshot) == 1001
    pages = [call.kwargs["params"] for call in state.api.call_args_list
             if call.args[1] == "/open/ufile/files" and call.kwargs["params"]["cid"] == 5]
    assert [(page["offset"], page["limit"]) for page in pages] == [(0, 1000), (1000, 1000)]


def test_poll_dispatches_old_mtime_file_from_empty_baseline_once(
    snapshot_storage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    空基线下发现保留旧时间的深层移入文件，并且后续轮询不重复派发整理。
    """
    state = snapshot_storage
    del state.tree[state.old_path]
    records: dict[str, bytes] = {}
    cache = Mock()
    cache.get.side_effect = lambda key, **_kwargs: records.get(key)
    cache.set.side_effect = lambda key, value, **_kwargs: records.__setitem__(key, value)
    store = SnapshotStore(cache=cache)
    assert store.save("u115", {}, file_count=0, last_snapshot_time=100)
    dispatcher = Mock()
    dispatcher.is_transfer_candidate_path.return_value = True
    dispatcher.handle_file.return_value = True
    chain = SimpleNamespace(snapshot_storage=state.module.snapshot_storage)
    monkeypatch.setattr("app.monitor.poller.StorageChain", lambda: chain)
    poller = RemotePoller(store=store, dispatcher=dispatcher)
    path = state.parent / "new.mkv"
    state.tree[path.as_posix()] = _snapshot_node(path, "101", modify_time=1, size=20)

    assert poller.poll("u115", [state.root]) == 1
    dispatcher.handle_file.assert_called_once()
    assert dispatcher.handle_file.call_args.kwargs["event_path"] == path
    assert dispatcher.handle_file.call_args.kwargs["fileid"] == "101"
    assert poller.poll("u115", [state.root]) == 1
    dispatcher.handle_file.assert_called_once()


def _legacy_sha1(filepath: Path, size: Optional[int] = None) -> str:
    """
    重现改造前基于 cryptography 的完整或前缀 SHA1 计算，作为兼容基准。
    """
    sha1 = hashes.Hash(hashes.SHA1())
    with open(filepath, "rb") as f:
        if size:
            sha1.update(f.read(size))
        else:
            while chunk := f.read(8192):
                sha1.update(chunk)
    return sha1.finalize().hex()


@pytest.mark.parametrize("preid_bytes", [100, 4096, 10_000_000])
def test_upload_sha1_pair_matches_legacy_full_and_prefix(tmp_path, monkeypatch, preid_bytes):
    """
    单遍计算的完整与前缀 SHA1 与改造前逐次计算的小写十六进制结果一致。
    """
    local_file = tmp_path / "sample.mkv"
    local_file.write_bytes(hashlib.sha256(b"u115").digest() * 40_000)
    monkeypatch.setattr(u115_module, "U115_UPLOAD_PREID_BYTES", preid_bytes)

    file_sha1, file_preid = U115Pan._calc_upload_sha1(local_file)

    assert file_sha1 == _legacy_sha1(local_file)
    assert file_preid == _legacy_sha1(local_file, preid_bytes)


def test_default_preid_covers_first_128_mib():
    """
    preid 仍取文件前 128 MiB。
    """
    assert u115_module.U115_UPLOAD_PREID_BYTES == 128 * 1024 * 1024


def test_upload_drops_page_cache_of_each_completed_part(tmp_path, monkeypatch):
    """
    每个分片确认上传后回收其已读页缓存，关闭文件时回收整个文件，分片内容保持不变。
    """
    page = mmap.PAGESIZE
    part_size = 3 * page + 100
    # 末片跨越页边界，使每个分片确认后都有新的整页可回收
    content = (hashlib.sha256(b"parts").digest() * (3 * part_size))[: 3 * part_size + 2 * page]
    local_file = tmp_path / "Test.Show.S01E04.mkv"
    local_file.write_bytes(content)
    events: list[tuple[Any, ...]] = []

    def record(_fd: int, offset: int, length: int, advice: int) -> None:
        """
        记录页缓存建议调用。
        """
        events.append(("fadvise", offset, length, advice))

    monkeypatch.setattr(os, "posix_fadvise", record, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_SEQUENTIAL", 2, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)

    class ReadingBucket(_FakeBucket):
        """
        像 OSS SDK 一样读完分片数据的伪造 Bucket。
        """

        def upload_part(self, _object_name, _upload_id, part_number, data):
            """
            读取分片数据并记录。
            """
            events.append(("part", part_number, data.read()))
            return SimpleNamespace(etag=f"etag-{part_number}")

    storage = _build_storage()
    with patch("oss2.determine_part_size", return_value=part_size), patch(
        "oss2.StsAuth", return_value=object()
    ), patch("oss2.Bucket", ReadingBucket), patch(
        "app.modules.filemanager.storages.u115.transfer_process",
        return_value=lambda _progress: None,
    ):
        assert storage.upload(_target_dir(), local_file) is not None

    parts = [event for event in events if event[0] == "part"]
    assert b"".join(event[2] for event in parts) == content
    assert [len(event[2]) for event in parts] == [part_size, part_size, part_size, len(content) - 3 * part_size]
    assert events[0] == ("fadvise", 0, 0, 2)
    assert events[-1] == ("fadvise", 0, 0, 4)
    dropped_after_parts = []
    consumed = 0
    for index, event in enumerate(events):
        if event[0] != "part":
            continue
        consumed += len(event[2])
        follow = events[index + 1]
        assert follow[0] == "fadvise" and follow[3] == 4
        assert follow[1] % page == 0 and follow[2] % page == 0
        dropped_after_parts.append((follow[1], follow[1] + follow[2]))
        assert follow[1] + follow[2] == consumed // page * page
    # 回收区间首尾相接，覆盖每个已完成分片
    assert dropped_after_parts[0][0] == 0
    for previous, current in zip(dropped_after_parts, dropped_after_parts[1:]):
        assert previous[1] == current[0]


def test_get_stream_url_returns_session_user_agent(monkeypatch):
    """
    115 直链应返回签发 /open/ufile/downurl 时会话实际使用的 W115Storage User-Agent，而非浏览器默认 UA。
    """
    monkeypatch.setattr(
        "app.modules.filemanager.storages.u115.get_runtime_setting",
        lambda key, default=None: "Mozilla/5.0 BrowserFallback" if key == "NORMAL_USER_AGENT" else default,
    )
    storage = U115Pan()
    storage._request_api = lambda method, endpoint, *_a, **_kw: (
        {"1": {"url": {"url": "https://cdnfhnfile.115cdn.net/test.nfo"}}}
        if (method, endpoint) == ("POST", "/open/ufile/downurl")
        else None
    )
    fileitem = FileItem(
        storage="u115",
        path="/media/library/movies/demo/movie.nfo",
        type="file",
        name="movie.nfo",
        pickcode="abc123",
    )

    result = storage.get_stream_url(fileitem)

    assert result == (
        "https://cdnfhnfile.115cdn.net/test.nfo",
        {"User-Agent": "W115Storage/2.0"},
    )


def test_get_stream_url_handles_case_insensitive_header_and_fallback(monkeypatch):
    """
    请求头中的 User-Agent 应大小写不敏感提取，缺失时回退到 NORMAL_USER_AGENT。
    """
    monkeypatch.setattr(
        "app.modules.filemanager.storages.u115.get_runtime_setting",
        lambda key, default=None: "Mozilla/5.0 BrowserFallback" if key == "NORMAL_USER_AGENT" else default,
    )
    storage = U115Pan()
    storage._request_api = lambda *_a, **_kw: {
        "1": {"url": {"url": "https://cdnfhnfile.115cdn.net/test.mkv"}}
    }
    fileitem = FileItem(
        storage="u115",
        path="/media/library/movies/demo/movie.mkv",
        type="file",
        name="movie.mkv",
        pickcode="abc123",
    )

    storage._request_utils._headers = {"user-agent": "Custom115/3.0"}
    assert storage.get_stream_url(fileitem) == (
        "https://cdnfhnfile.115cdn.net/test.mkv",
        {"User-Agent": "Custom115/3.0"},
    )

    storage._request_utils._headers = {"Accept": "application/json"}
    assert storage.get_stream_url(fileitem) == (
        "https://cdnfhnfile.115cdn.net/test.mkv",
        {"User-Agent": "Mozilla/5.0 BrowserFallback"},
    )
