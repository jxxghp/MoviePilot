"""
验证 115 上传摘要缓存与 OSS 分片断点续传。
"""

import hashlib
import os
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

import oss2
import pytest

from app.adapters.cache.backends import FileBackend
from app.modules.filemanager.storages import u115 as u115_module
from app.modules.filemanager.storages.u115 import (
    U115MultipartResumeState,
    U115Pan,
    U115UploadFileIdentity,
    U115UploadStateStore,
    _mask_u115_log_fields,
)
from app.schemas.file import FileItem

# 测试分片大小，配合 14 字节文件得到 4、4、4、2 四个分片。
PART_SIZE = 4
CONTENT = b"0123456789abcd"
SCOPE = ("100", "Movie.mkv")


def _target_dir() -> FileItem:
    """
    构造 115 上传目标目录。
    """
    return FileItem(storage="u115", path="/library/Movie", type="dir", name="Movie", fileid="100")


def _no_such_upload() -> oss2.exceptions.NoSuchUpload:
    """
    构造 OSS 分片任务不存在错误。
    """
    return oss2.exceptions.NoSuchUpload(404, {}, b"", {"Code": "NoSuchUpload"})


class FakeOss:
    """
    在内存中模拟 OSS 分片上传服务，跨 Bucket 实例共享状态。

    :ivar uploads: 分片上传标识到 {分片号: (ETag, 内容)} 的映射
    :ivar calls: 按顺序记录的请求
    :ivar fail_on_part: 上传该分片号时抛出网络错误
    :ivar list_size_delta: 列举分片时对大小的篡改量
    :ivar completed: 完成请求提交的分片号与 ETag
    """

    def __init__(self) -> None:
        """
        初始化分片内容、请求轨迹与可控故障状态。
        """
        self.uploads: dict[str, dict[int, tuple[str, bytes]]] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.fail_on_part: Optional[int] = None
        self.list_size_delta = 0
        self.completed: list[tuple[int, str]] = []
        self.counter = 0

    def bucket_class(self) -> type:
        """
        返回绑定当前服务状态的伪造 Bucket 类。
        """
        server = self

        class Bucket:
            """
            伪造的 OSS 存储桶客户端。
            """

            def __init__(self, *_args: Any, **_kwargs: Any) -> None:
                """
                接受真实 Bucket 的构造参数，状态由外层伪造服务持有。
                """
                pass

            def init_multipart_upload(self, object_name: str, **_kwargs: Any) -> Any:
                """
                创建空分片任务并记录对象与任务标识。
                """
                server.counter += 1
                upload_id = f"upload-{server.counter}"
                server.uploads[upload_id] = {}
                server.calls.append(("init", object_name, upload_id))
                return SimpleNamespace(upload_id=upload_id)

            def upload_part(self, _object_name: str, upload_id: str, part_number: int, data: Any) -> Any:
                """
                保存分片字节和摘要，或在指定分片模拟一次网络中断。
                """
                if server.fail_on_part == part_number:
                    server.fail_on_part = None
                    raise ConnectionError("network down")
                content = data.read()
                etag = hashlib.md5(content).hexdigest().upper()
                server.uploads[upload_id][part_number] = (etag, content)
                server.calls.append(("part", upload_id, part_number))
                return SimpleNamespace(etag=etag)

            def list_parts(self, _object_name: str, upload_id: str, marker: str = "", **_kwargs: Any) -> Any:
                """
                列出远端已保存的分片，可注入大小不符或任务不存在的响应。
                """
                server.calls.append(("list", upload_id, marker))
                if upload_id not in server.uploads:
                    raise _no_such_upload()
                parts = [
                    oss2.models.PartInfo(number, f'"{etag}"', size=len(content) + server.list_size_delta)
                    for number, (etag, content) in sorted(server.uploads[upload_id].items())
                ]
                return SimpleNamespace(parts=parts, is_truncated=False, next_marker="")

            def abort_multipart_upload(self, _object_name: str, upload_id: str) -> None:
                """
                丢弃旧分片任务并记录中止调用。
                """
                server.calls.append(("abort", upload_id))
                server.uploads.pop(upload_id, None)

            def complete_multipart_upload(self, _object_name: str, upload_id: str, parts: list, **_kwargs: Any) -> Any:
                """
                按提交顺序拼接分片，保留完整内容供断言并返回成功回调。
                """
                server.calls.append(("complete", upload_id))
                server.completed = [(part.part_number, part.etag) for part in parts]
                stored = server.uploads.pop(upload_id)
                server.assembled = b"".join(stored[number][1] for number, _etag in server.completed)
                response = SimpleNamespace(json=lambda: {"state": True})
                return SimpleNamespace(status=200, resp=SimpleNamespace(response=response))

        return Bucket


def _request_api_factory(pick_codes: list[str], resume_reply: Optional[dict] = None, log: Optional[list] = None):
    """
    构造模拟 115 初始化、凭证和断点续传接口的请求函数。

    :param pick_codes: 每次初始化依次返回的提取码，最后一个重复使用
    :param resume_reply: 续传接口按提取码返回的数据
    :param log: 记录 (接口, 参数) 的列表
    """
    codes = list(pick_codes)

    def request_api(_method: str, endpoint: str, *_args: Any, **kwargs: Any) -> Any:
        """
        记录上传请求并按提取码返回初始化或旧会话响应。
        """
        if log is not None:
            log.append((endpoint, kwargs.get("data")))
        if endpoint == "/open/upload/init":
            code = codes.pop(0) if len(codes) > 1 else codes[0]
            return {
                "state": True,
                "data": {
                    "bucket": "bucket", "object": "object", "pick_code": code, "status": 1,
                    "callback": {"callback": f"cb-{code}", "callback_var": "var"},
                },
            }
        if endpoint == "/open/upload/get_token":
            return {"endpoint": "endpoint", "AccessKeyId": "id", "AccessKeySecret": "secret", "SecurityToken": "token"}
        if endpoint == "/open/upload/resume":
            return (resume_reply or {}).get(kwargs["data"]["pick_code"])
        return None

    return request_api


def _storage(tmp_path: Path, request_api: Any = None) -> U115Pan:
    """
    构造使用隔离文件缓存的 115 存储实例。
    """
    storage = object.__new__(U115Pan)
    storage._limit_lock = Lock()
    storage._limit_until = 0.0
    storage._upload_state_store = U115UploadStateStore(FileBackend(tmp_path / "cache"))
    storage.get_item = lambda _path: None
    storage._request_api = request_api or _request_api_factory(["pick"])
    return storage


def _upload(storage: U115Pan, oss: FakeOss, local_file: Path, progress: Optional[list] = None) -> Any:
    """
    使用伪造 OSS 和固定分片大小执行上传。
    """
    record = progress.append if progress is not None else (lambda _value: None)
    with patch("oss2.determine_part_size", return_value=PART_SIZE), patch(
        "oss2.StsAuth", return_value=object()
    ), patch("oss2.Bucket", oss.bucket_class()), patch.object(
        u115_module, "transfer_process", return_value=record,
    ):
        return storage.upload(_target_dir(), local_file, "Movie.mkv")


@pytest.fixture
def local_file(tmp_path: Path) -> Path:
    """
    创建 14 字节的本地源文件。
    """
    path = tmp_path / "source.mkv"
    path.write_bytes(CONTENT)
    return path


def _interrupt(storage: U115Pan, oss: FakeOss, local_file: Path) -> None:
    """
    在第 3 个分片处模拟网络中断。
    """
    oss.fail_on_part = 3
    with pytest.raises(ConnectionError):
        _upload(storage, oss, local_file)


# ---------------------------------------------------------------- 摘要缓存


def test_hash_cache_skips_rereading_unchanged_file(tmp_path, local_file):
    """
    文件身份不变时第二次上传直接复用摘要，不再读取文件。
    """
    storage = _storage(tmp_path)
    calls = []
    real = U115Pan._calc_upload_sha1

    def spy(path: Path) -> tuple[str, str]:
        """
        记录真实摘要计算次数，确认后续上传复用缓存。
        """
        calls.append(path)
        return real(path)

    storage._calc_upload_sha1 = spy
    oss = FakeOss()
    assert _upload(storage, oss, local_file) is not None
    assert _upload(storage, oss, local_file) is not None
    assert len(calls) == 1
    identity = U115UploadFileIdentity.of(local_file)
    expected = hashlib.sha1(CONTENT).hexdigest()
    assert storage._upload_state_store.load_hashes(identity) == (expected, expected)


@pytest.mark.parametrize("change", ["size", "mtime", "inode"])
def test_hash_cache_misses_when_identity_changes(tmp_path, local_file, change):
    """
    大小、修改时间或 inode 任一变化都不能命中旧摘要。
    """
    store = U115UploadStateStore(FileBackend(tmp_path / "cache"))
    before = U115UploadFileIdentity.of(local_file)
    store.save_hashes(before, "full", "prefix")
    stat = local_file.stat()
    if change == "size":
        local_file.write_bytes(CONTENT + b"x")
        os.utime(local_file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif change == "mtime":
        os.utime(local_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000))
    else:
        replacement = local_file.with_name("replacement")
        replacement.write_bytes(CONTENT)
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        replacement.replace(local_file)
    after = U115UploadFileIdentity.of(local_file)
    assert after != before
    assert store.load_hashes(after) is None
    assert store.load_hashes(before) == ("full", "prefix")


def test_hash_cache_rejects_foreign_identity_under_same_key(tmp_path, local_file):
    """
    即使缓存键相同，记录内的身份与当前文件不一致也不能命中。
    """
    backend = FileBackend(tmp_path / "cache")
    store = U115UploadStateStore(backend)
    identity = U115UploadFileIdentity.of(local_file)
    other = U115UploadFileIdentity(identity.path, identity.device, identity.inode + 1, identity.size, identity.mtime_ns)
    store.save_hashes(other, "full", "prefix")
    raw = backend.get(other.cache_key("hash"), region=u115_module.U115_UPLOAD_STATE_REGION)
    backend.set(identity.cache_key("hash"), raw, region=u115_module.U115_UPLOAD_STATE_REGION)
    assert store.load_hashes(identity) is None


def test_hash_cache_expires_after_ttl(tmp_path, local_file, monkeypatch):
    """
    超过有效期的摘要按未命中处理。
    """
    store = U115UploadStateStore(FileBackend(tmp_path / "cache"), ttl=60)
    identity = U115UploadFileIdentity.of(local_file)
    now = 1_000_000.0
    monkeypatch.setattr(u115_module.time, "time", lambda: now)
    store.save_hashes(identity, "full", "prefix")
    now += 59
    assert store.load_hashes(identity) == ("full", "prefix")
    now += 2
    assert store.load_hashes(identity) is None


def test_state_store_is_bounded(tmp_path, monkeypatch):
    """
    新建记录超过容量时淘汰最早保存的记录。
    """
    backend = FileBackend(tmp_path / "cache")
    store = U115UploadStateStore(backend, max_entries=2)
    clock = iter(range(1_000_000, 1_000_100))
    monkeypatch.setattr(u115_module.time, "time", lambda: float(next(clock)))
    identities = [U115UploadFileIdentity(f"/f{i}", 1, i, 10, 1) for i in range(3)]
    for identity in identities:
        store.save_hashes(identity, f"full{identity.inode}", "prefix")
    keys = {key for key, _ in backend.items(region=u115_module.U115_UPLOAD_STATE_REGION)}
    assert keys == {identities[1].cache_key("hash"), identities[2].cache_key("hash")}


def test_hash_not_cached_when_file_changes_during_hashing(tmp_path, local_file):
    """
    计算摘要期间文件被改写时不缓存结果。
    """
    storage = _storage(tmp_path)

    def mutate(path: Path) -> tuple[str, str]:
        """
        在摘要计算期间修改文件身份，验证本次结果不会写入缓存。
        """
        os.utime(path, ns=(0, path.stat().st_mtime_ns + 5_000))
        return "full", "prefix"

    storage._calc_upload_sha1 = mutate
    identity = U115UploadFileIdentity.of(local_file)
    assert storage._U115Pan__upload_hashes(local_file, identity) == ("full", "prefix")
    assert storage._upload_state_store.load_hashes(identity) is None


# ---------------------------------------------------------------- 分片续传


def _resume_state(storage: U115Pan, local_file: Path) -> Optional[U115MultipartResumeState]:
    """
    读取源文件当前身份下的续传记录。
    """
    return storage._upload_state_store.load_resume(U115UploadFileIdentity.of(local_file), SCOPE)


def test_interrupted_upload_resumes_only_missing_parts(tmp_path, local_file):
    """
    中断后保存续传记录；再次上传时列举已传分片，只补传缺失分片并按序完成。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    state = _resume_state(storage, local_file)
    assert state is not None and state.upload_id == "upload-1"
    assert sorted(state.parts) == [1, 2] and state.part_size == PART_SIZE
    assert state.pick_code == "pick"

    oss.calls.clear()
    progress: list[float] = []
    item = _upload(storage, oss, local_file, progress)

    assert item is not None
    assert [call for call in oss.calls if call[0] == "init"] == []
    assert ("list", "upload-1", "") in oss.calls
    assert [call[2] for call in oss.calls if call[0] == "part"] == [3, 4]
    assert [number for number, _etag in oss.completed] == [1, 2, 3, 4]
    assert oss.assembled == CONTENT
    assert progress[0] == pytest.approx(8 * 100 / len(CONTENT))
    assert progress[-1] == 100
    assert _resume_state(storage, local_file) is None


def test_retry_becoming_rapid_upload_clears_resume_without_waiting(tmp_path, local_file, monkeypatch):
    """
    中断后重试转为秒传时复用摘要，立即确认远端文件并删除旧续传记录。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    assert _resume_state(storage, local_file) is not None
    sleeps: list[float] = []
    calls: list[str] = []

    def request_api(_method: str, endpoint: str, *_args: Any, **_kwargs: Any) -> Any:
        """
        重试初始化返回秒传，首次详情查询即返回同一文件的精确大小。
        """
        calls.append(endpoint)
        if endpoint == "/open/upload/init":
            return {"state": True, "data": {"status": 2, "file_id": "200"}}
        assert endpoint == "/open/folder/get_info"
        return {
            "file_id": "200", "file_category": "1", "file_name": "Movie.mkv",
            "pick_code": "pick", "size_byte": len(CONTENT), "utime": 1,
        }

    storage._request_api = request_api
    monkeypatch.setattr(u115_module.time, "sleep", sleeps.append)
    with patch.object(storage, "_calc_upload_sha1", side_effect=AssertionError("不应重读源文件")):
        item = _upload(storage, oss, local_file)

    assert item is not None and item.fileid == "200" and item.size == len(CONTENT)
    assert item.path == "/library/Movie/Movie.mkv"
    assert calls == ["/open/upload/init", "/open/folder/get_info"]
    assert sleeps == []
    assert _resume_state(storage, local_file) is None


def test_successful_upload_leaves_no_resume_record(tmp_path, local_file):
    """
    未中断的上传完成后不残留续传记录。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    assert _upload(storage, oss, local_file) is not None
    assert [call[2] for call in oss.calls if call[0] == "part"] == [1, 2, 3, 4]
    assert _resume_state(storage, local_file) is None


def test_missing_oss_upload_falls_back_to_fresh_upload(tmp_path, local_file):
    """
    OSS 分片任务已不存在时重新创建任务并上传全部分片。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    oss.uploads.clear()
    oss.calls.clear()

    assert _upload(storage, oss, local_file) is not None
    assert ("init", "object", "upload-2") in oss.calls
    assert [call[2] for call in oss.calls if call[0] == "part"] == [1, 2, 3, 4]
    assert oss.assembled == CONTENT
    assert _resume_state(storage, local_file) is None


def test_mismatched_part_sizes_abort_and_restart(tmp_path, local_file):
    """
    OSS 列出的分片大小与本次分片划分不符时中止旧任务并重新上传。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    oss.list_size_delta = 1
    oss.calls.clear()

    assert _upload(storage, oss, local_file) is not None
    assert ("abort", "upload-1") in oss.calls
    assert [call[2] for call in oss.calls if call[0] == "part"] == [1, 2, 3, 4]
    assert oss.assembled == CONTENT


def test_mismatched_recorded_etag_aborts_resume(tmp_path, local_file):
    """
    OSS 列出的分片 ETag 与本地记录不符时放弃续传。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    etag, content = oss.uploads["upload-1"][1]
    oss.uploads["upload-1"][1] = ("0" * 32, content)
    oss.calls.clear()

    assert _upload(storage, oss, local_file) is not None
    assert ("abort", "upload-1") in oss.calls
    assert [call[2] for call in oss.calls if call[0] == "part"] == [1, 2, 3, 4]


def test_changed_file_identity_ignores_resume_record(tmp_path, local_file):
    """
    源文件身份变化后不读取旧续传记录，也不列举旧分片。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    stat = local_file.stat()
    os.utime(local_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000))
    oss.calls.clear()

    assert _upload(storage, oss, local_file) is not None
    assert not [call for call in oss.calls if call[0] == "list"]
    assert ("init", "object", "upload-2") in oss.calls
    assert [call[2] for call in oss.calls if call[0] == "part"] == [1, 2, 3, 4]


def test_changed_part_size_ignores_resume_record(tmp_path, local_file):
    """
    分片大小与续传记录不同时不复用旧任务。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    oss.calls.clear()
    with patch("oss2.determine_part_size", return_value=PART_SIZE * 2), patch(
        "oss2.StsAuth", return_value=object()
    ), patch("oss2.Bucket", oss.bucket_class()), patch.object(
        u115_module, "transfer_process", return_value=lambda _value: None,
    ):
        assert storage.upload(_target_dir(), local_file, "Movie.mkv") is not None
    assert not [call for call in oss.calls if call[0] == "list"]
    assert [call[2] for call in oss.calls if call[0] == "part"] == [1, 2]


def test_other_target_does_not_reuse_resume_record(tmp_path, local_file):
    """
    同一文件上传到不同目标名时不复用续传记录。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    oss.calls.clear()
    with patch("oss2.determine_part_size", return_value=PART_SIZE), patch(
        "oss2.StsAuth", return_value=object()
    ), patch("oss2.Bucket", oss.bucket_class()), patch.object(
        u115_module, "transfer_process", return_value=lambda _value: None,
    ):
        assert storage.upload(_target_dir(), local_file, "Other.mkv") is not None
    assert not [call for call in oss.calls if call[0] == "list"]
    assert _resume_state(storage, local_file) is not None


def test_new_pick_code_resumes_through_previous_session(tmp_path, local_file):
    """
    再次初始化返回新提取码时，按记录的提取码取回旧会话的 OSS 目标与回调后续传。
    """
    log: list = []
    previous = {"bucket": "bucket", "object": "object", "callback": {"callback": "cb-old", "callback_var": "var"}}
    storage = _storage(tmp_path, _request_api_factory(["old", "new"], {"old": previous}, log))
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    oss.calls.clear()

    assert _upload(storage, oss, local_file) is not None
    resume_codes = [data["pick_code"] for endpoint, data in log if endpoint == "/open/upload/resume"]
    assert resume_codes[-1] == "old"
    assert [call[2] for call in oss.calls if call[0] == "part"] == [3, 4]
    assert oss.assembled == CONTENT


def test_new_pick_code_without_previous_session_restarts(tmp_path, local_file):
    """
    旧会话无法取回时放弃续传，按本次初始化结果重新上传。
    """
    storage = _storage(tmp_path, _request_api_factory(["old", "new"]))
    oss = FakeOss()
    _interrupt(storage, oss, local_file)
    oss.calls.clear()

    assert _upload(storage, oss, local_file) is not None
    assert not [call for call in oss.calls if call[0] == "list"]
    assert [call[2] for call in oss.calls if call[0] == "part"] == [1, 2, 3, 4]


def test_cancelled_upload_keeps_resume_record(tmp_path, local_file, monkeypatch):
    """
    取消上传后保留续传记录，供下次继续。
    """
    storage = _storage(tmp_path)
    oss = FakeOss()
    stops = iter([False, False, True])
    monkeypatch.setattr(u115_module.runtime_stop_state, "consume_transfer_stop", lambda _path: next(stops))

    assert _upload(storage, oss, local_file) is None
    state = _resume_state(storage, local_file)
    assert state is not None and sorted(state.parts) == [1, 2]


def test_resume_payload_rejects_malformed_records():
    """
    结构不完整或字段类型不符的续传记录一律放弃。
    """
    good = U115MultipartResumeState("sha", 4, "b", "o", "u", "p", {1: ("e", 4)}).to_payload()
    assert U115MultipartResumeState.from_payload(good) is not None
    assert U115MultipartResumeState.from_payload({**good, "part_size": "4"}) is None
    assert U115MultipartResumeState.from_payload({**good, "upload_id": ""}) is None
    assert U115MultipartResumeState.from_payload({**good, "parts": [[1, "e", 4], [1, "e", 4]]}) is None
    assert U115MultipartResumeState.from_payload({"file_sha1": "sha"}) is None


# ---------------------------------------------------------------- 日志脱敏


def test_mask_u115_log_fields_redacts_sensitive_keys():
    """
    脱敏函数递归替换 STS 凭证与上传会话签名，其余字段原样保留。
    """
    payload = {
        "endpoint": "endpoint",
        "AccessKeyId": "id",
        "AccessKeySecret": "secret",
        "SecurityToken": "token",
        "bucket": "bucket",
        "object": "object",
        "pick_code": "pick",
        "sign_key": "key",
        "callback": {"callback": "cb", "callback_var": "var"},
        "nested": [{"Sign_Key": "x", "keep": "keep"}],
    }

    masked = _mask_u115_log_fields(payload)

    assert masked["endpoint"] == "endpoint"
    assert masked["bucket"] == "bucket"
    assert masked["object"] == "object"
    assert masked["AccessKeyId"] == "<REDACTED>"
    assert masked["AccessKeySecret"] == "<REDACTED>"
    assert masked["SecurityToken"] == "<REDACTED>"
    assert masked["pick_code"] == "<REDACTED>"
    assert masked["sign_key"] == "<REDACTED>"
    assert masked["callback"] == "<REDACTED>"
    assert masked["nested"][0]["Sign_Key"] == "<REDACTED>"
    assert masked["nested"][0]["keep"] == "keep"


def test_upload_debug_logs_do_not_leak_credentials(tmp_path, local_file):
    """
    上传过程的 debug 日志不得包含 STS 临时凭证与上传会话签名的明文值。
    """
    storage = _storage(tmp_path, _request_api_factory(["pick"]))
    oss = FakeOss()
    captured: list[str] = []

    def spy_debug(message: str, *args: Any, **kwargs: Any) -> None:
        """
        记录本次上传输出的 debug 日志文本。
        """
        captured.append(message % args if args else message)

    with patch.object(u115_module.logger, "debug", spy_debug), patch(
        "oss2.determine_part_size", return_value=PART_SIZE
    ), patch("oss2.StsAuth", return_value=object()), patch(
        "oss2.Bucket", oss.bucket_class()
    ), patch.object(u115_module, "transfer_process", return_value=lambda _value: None):
        assert storage.upload(_target_dir(), local_file, "Movie.mkv") is not None

    joined = "\n".join(captured)
    assert "'secret'" not in joined
    assert "'token'" not in joined
    assert "'pick'" not in joined
    assert "'cb-pick'" not in joined
    assert "AccessKeySecret': '<REDACTED>'" in joined
    assert "SecurityToken': '<REDACTED>'" in joined
