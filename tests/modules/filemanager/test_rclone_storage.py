"""
验证 Rclone 目录创建的并发串行化及延迟可见回退。
"""

import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Union
from unittest.mock import patch

import pytest

from app import schemas
from app.modules.filemanager.storages import rclone as rclone_module
from app.modules.filemanager.storages.rclone import Rclone


@pytest.fixture
def _isolate_folder_locks():
    """
    在空目录锁表下运行用例，并在结束时恢复原有锁记录。
    """
    with rclone_module._folder_locks_guard:
        original_locks = dict(rclone_module._folder_locks)
        rclone_module._folder_locks.clear()
    try:
        yield
    finally:
        with rclone_module._folder_locks_guard:
            rclone_module._folder_locks.clear()
            rclone_module._folder_locks.update(original_locks)


def _normalize(path: Union[Path, str]) -> str:
    """
    调用 Rclone 的远端路径规范化逻辑。
    """
    return Rclone._Rclone__normalize_remote_path(path)


def _make_dir_item(path: Union[Path, str]) -> schemas.FileItem:
    """
    按规范化路径生成 Rclone 目录项。
    """
    normalized = _normalize(path)
    name = Path(normalized).name or "/"
    return schemas.FileItem(
        storage="rclone",
        type="dir",
        path="/" if normalized == "/" else f"{normalized}/",
        name=name,
        basename=name,
    )


@pytest.mark.usefixtures("_isolate_folder_locks")
def test_get_folder_serializes_same_target_directory_creation() -> None:
    """
    多个线程创建相同目录时仅执行一次实际创建。
    """
    storage = Rclone()
    thread_count = 4
    start_event = threading.Event()
    missing_barrier = threading.Barrier(thread_count)
    state_lock = threading.Lock()
    existing_paths = {"/"}
    mkdir_calls = []
    results = []
    errors = []

    def fake_get_item(_self, path: Path):
        """
        按测试共享状态返回目录项，模拟目录创建前后及延迟可见场景。
        """
        normalized = _normalize(path)
        with state_lock:
            exists = normalized in existing_paths
        if not exists and normalized == "/Show":
            try:
                missing_barrier.wait(timeout=0.1)
            except threading.BrokenBarrierError:
                pass
            with state_lock:
                exists = normalized in existing_paths
        if exists:
            return _make_dir_item(normalized)
        return None

    def fake_run(cmd, *args, **kwargs):
        """
        记录目录创建命令并更新共享目录集合，不启动真实 Rclone 进程。
        """
        target = _normalize(cmd[-1].removeprefix("MP:"))
        with state_lock:
            mkdir_calls.append(target)
            existing_paths.add(target)
        return SimpleNamespace(returncode=0)

    def worker():
        """
        在线程中申请目标目录，并记录返回结果或异常供主线程断言。
        """
        try:
            start_event.wait()
            results.append(storage.get_folder(Path("/Show/Season 1")))
        # 收集线程中的意外异常，由主线程统一断言，避免工作线程失败被忽略。
        except Exception as err:  # pragma: no cover
            errors.append(err)

    threads = [threading.Thread(target=worker) for _ in range(thread_count)]

    with patch.object(Rclone, "get_item", autospec=True, side_effect=fake_get_item):
        with patch(
            "app.modules.filemanager.storages.rclone.subprocess.run",
            side_effect=fake_run,
        ):
            for thread in threads:
                thread.start()
            start_event.set()
            for thread in threads:
                thread.join(timeout=1)

    assert not errors
    assert all((not thread.is_alive() for thread in threads))
    assert thread_count == len(results)
    assert all((result and result.path == "/Show/Season 1/" for result in results))
    assert 1 == mkdir_calls.count("/Show")
    assert 1 == mkdir_calls.count("/Show/Season 1")


@pytest.mark.usefixtures("_isolate_folder_locks")
def test_get_folder_serializes_shared_parent_creation() -> None:
    """
    不同目标共享父目录时串行创建公共父目录。
    """
    storage = Rclone()
    thread_count = 4
    start_event = threading.Event()
    missing_barrier = threading.Barrier(thread_count)
    state_lock = threading.Lock()
    existing_paths = {"/"}
    mkdir_calls = []
    results = []
    errors = []
    targets = [
        Path("/Show/Season 1"),
        Path("/Show/Season 2"),
        Path("/Show/Season 1"),
        Path("/Show/Season 2"),
    ]

    def fake_get_item(_self, path: Path):
        """
        按测试共享状态返回目录项，模拟目录创建前后及延迟可见场景。
        """
        normalized = _normalize(path)
        with state_lock:
            exists = normalized in existing_paths
        if not exists and normalized == "/Show":
            try:
                missing_barrier.wait(timeout=0.1)
            except threading.BrokenBarrierError:
                pass
            with state_lock:
                exists = normalized in existing_paths
        if exists:
            return _make_dir_item(normalized)
        return None

    def fake_run(cmd, *args, **kwargs):
        """
        记录目录创建命令并更新共享目录集合，不启动真实 Rclone 进程。
        """
        target = _normalize(cmd[-1].removeprefix("MP:"))
        with state_lock:
            mkdir_calls.append(target)
            existing_paths.add(target)
        return SimpleNamespace(returncode=0)

    def worker(target: Path):
        """
        在线程中申请目标目录，并记录返回结果或异常供主线程断言。
        """
        try:
            start_event.wait()
            results.append(storage.get_folder(target))
        # 收集线程中的意外异常，由主线程统一断言，避免工作线程失败被忽略。
        except Exception as err:  # pragma: no cover
            errors.append(err)

    threads = [threading.Thread(target=worker, args=(target,)) for target in targets]

    with patch.object(Rclone, "get_item", autospec=True, side_effect=fake_get_item):
        with patch(
            "app.modules.filemanager.storages.rclone.subprocess.run",
            side_effect=fake_run,
        ):
            for thread in threads:
                thread.start()
            start_event.set()
            for thread in threads:
                thread.join(timeout=1)

    assert not errors
    assert all((not thread.is_alive() for thread in threads))
    assert 4 == len(results)
    assert 1 == mkdir_calls.count("/Show")
    assert 1 == mkdir_calls.count("/Show/Season 1")
    assert 1 == mkdir_calls.count("/Show/Season 2")


@pytest.mark.usefixtures("_isolate_folder_locks")
def test_create_folder_retries_visibility_after_successful_mkdir() -> None:
    """
    目录创建成功但暂不可见时重试读取元数据。
    """
    storage = Rclone()
    expected = _make_dir_item("/Show")
    responses = [None, expected]

    def fake_get_item(_self, path: Path):
        """
        按测试共享状态返回目录项，模拟目录创建前后及延迟可见场景。
        """
        return responses.pop(0)

    with patch.object(Rclone, "get_item", autospec=True, side_effect=fake_get_item):
        with patch(
            "app.modules.filemanager.storages.rclone.subprocess.run",
            return_value=SimpleNamespace(returncode=0),
        ) as run_mock:
            with patch("app.modules.filemanager.storages.rclone.time.sleep", return_value=None):
                folder = storage.create_folder(
                    schemas.FileItem(storage="rclone", type="dir", path="/"),
                    "Show",
                )

    assert "/Show/" == folder.path
    run_mock.assert_called_once()


@pytest.mark.usefixtures("_isolate_folder_locks")
def test_create_folder_accepts_existing_directory_after_failed_mkdir() -> None:
    """
    创建命令失败后若目录已存在，仍返回有效目录项。
    """
    storage = Rclone()
    expected = _make_dir_item("/Show")
    responses = [None, expected]

    def fake_get_item(_self, path: Path):
        """
        按测试共享状态返回目录项，模拟目录创建前后及延迟可见场景。
        """
        return responses.pop(0)

    with patch.object(Rclone, "get_item", autospec=True, side_effect=fake_get_item):
        with patch(
            "app.modules.filemanager.storages.rclone.subprocess.run",
            return_value=SimpleNamespace(returncode=1),
        ) as run_mock:
            with patch("app.modules.filemanager.storages.rclone.time.sleep", return_value=None):
                folder = storage.create_folder(
                    schemas.FileItem(storage="rclone", type="dir", path="/"),
                    "Show",
                )

    assert "/Show/" == folder.path
    run_mock.assert_called_once()


@pytest.mark.usefixtures("_isolate_folder_locks")
def test_folder_lock_table_evicts_old_unlocked_paths() -> None:
    """
    路径锁表超过上限时应优先淘汰未占用的旧锁。
    """
    with patch.object(rclone_module, "_MAX_FOLDER_LOCKS", 2):
        first_lock = Rclone._Rclone__get_path_lock(Path("/A"))
        second_lock = Rclone._Rclone__get_path_lock(Path("/B"))
        third_lock = Rclone._Rclone__get_path_lock(Path("/C"))

    assert "/A" not in rclone_module._folder_locks
    assert "/B" in rclone_module._folder_locks
    assert "/C" in rclone_module._folder_locks
    assert first_lock is not third_lock
    assert second_lock is rclone_module._folder_locks["/B"]


def test_rclone_open_file_stream_reads_ranges_without_temp_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证 Rclone.open_file_stream 通过 ``rclone cat --offset`` 按需读取字节区间并在关闭时终止子进程，不写入临时目录。
    """
    import io

    from app.modules.filemanager.module import FileManagerModule

    payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    spawned: list[tuple[list[str], SimpleNamespace]] = []

    def _fake_popen(cmd, **_kwargs):
        offset_idx = cmd.index("--offset")
        offset = int(cmd[offset_idx + 1])
        terminated = {"called": False}

        def _terminate() -> None:
            terminated["called"] = True

        proc = SimpleNamespace(
            stdout=io.BytesIO(payload[offset:]),
            poll=lambda: 0 if terminated["called"] else None,
            terminate=_terminate,
            kill=_terminate,
            wait=lambda timeout=None: 0,
        )
        spawned.append((list(cmd), proc))
        return proc

    monkeypatch.setattr("app.modules.filemanager.storages.rclone.subprocess.Popen", _fake_popen)
    storage = Rclone()

    # 1. 空路径返回 None
    assert storage.open_file_stream(schemas.FileItem(storage="rclone", type="file", path="", name="a.mkv")) is None

    # 2. 缺失 size 时回退 detail() 获取长度；HEAD 探测直接 close() 不启动子进程
    monkeypatch.setattr(
        storage,
        "detail",
        lambda _item: schemas.FileItem(storage="rclone", type="file", path="/Media/movie.mkv", size=len(payload)),
    )
    head_stream = storage.open_file_stream(
        schemas.FileItem(storage="rclone", type="file", path="/Media/movie.mkv", name="movie.mkv")
    )
    assert head_stream is not None
    head_handle, total_size = head_stream
    assert total_size == len(payload)
    head_handle.close()
    assert spawned == []

    # 3. Range 定位读取仅从目标偏移启动一次 rclone cat 并在关闭时回收子进程
    range_result = storage.open_file_stream(
        schemas.FileItem(storage="rclone", type="file", path="/Media/movie.mkv", name="movie.mkv", size=len(payload))
    )
    assert range_result is not None
    stream_handle, size = range_result
    assert size == len(payload)
    assert stream_handle.seek(10) == 10
    assert stream_handle.read(6) == b"ABCDEF"
    stream_handle.close()
    assert len(spawned) == 1
    assert spawned[0][0] == ["rclone", "cat", "--offset", "10", "MP:/Media/movie.mkv"]
    assert spawned[0][1].poll() == 0

    # 4. FileManagerModule 声明 rclone 支持渐进流式读取
    file_module = FileManagerModule()
    monkeypatch.setattr(file_module, "_support_storages", {"rclone"})
    monkeypatch.setattr(file_module, "_FileManagerModule__get_storage_oper", lambda _s: storage)
    assert file_module.supports_file_stream("rclone") is True


_RCLONE_OUTPUT = (
    "Transferred:   1 B / 2 B, 50%, 1 B/s, ETA 1s\n"
    " * 电影/流浪地球2（2023）.mkv: 50% /2 B, 1 B/s, 1s\n"
    "Transferred:   2 B / 2 B, 100%, 1 B/s, ETA 0s\n"
)


@pytest.mark.parametrize("operation", ["download", "upload", "move", "copy"])
def test_transfer_reads_rclone_output_as_utf8(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
) -> None:
    """
    系统默认编码不是 UTF-8 时，rclone 输出中的文件名不会使传输被判为失败。
    """
    real_popen = subprocess.Popen

    def _popen_with_ascii_default(_cmd: list[str], **kwargs: Any) -> subprocess.Popen:
        """
        启动输出 UTF-8 文件名的真实子进程；未指定编码时按 ASCII 严格解码。
        """
        kwargs.setdefault("encoding", "ascii")
        script = f"import sys; sys.stdout.buffer.write({_RCLONE_OUTPUT.encode('utf-8')!r})"
        return real_popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(rclone_module.subprocess, "Popen", _popen_with_ascii_default)
    progress: list[float] = []
    monkeypatch.setattr(rclone_module, "transfer_process", lambda _path: progress.append)
    storage = Rclone()
    monkeypatch.setattr(storage, "_command_prefix", lambda: ["rclone"])
    monkeypatch.setattr(storage, "get_item", lambda path: _make_dir_item(path))
    source = schemas.FileItem(storage="rclone", type="file", path="/电影/流浪地球2.mkv", name="流浪地球2.mkv")

    if operation == "download":
        result = storage.download(source, tmp_path)
    elif operation == "upload":
        result = storage.upload(_make_dir_item("/电影"), tmp_path / "流浪地球2.mkv")
    else:
        result = getattr(storage, operation)(source, Path("/归档"), "流浪地球2.mkv")

    assert result
    assert progress[-1] == 100
