"""
历史删除用例的请求级依赖组装测试。
"""

import concurrent.futures
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

from app.api.dependencies import history as history_dependencies
from app.application.history.contracts import TransferHistorySnapshot
from app.runtime import events as events_module
from app.runtime.events import Event, EventManager
from app.schemas.types import EventType, MediaSource


@contextmanager
def _isolated_event_bus(monkeypatch, *, running: bool):
    """
    构造独立事件总线与专属线程池，退出时停止并回收全部线程且不改动进程级单例。

    :param monkeypatch: 临时替换历史依赖模块使用的事件总线与执行器工厂
    :param running: 为 True 时启动广播消费线程，为 False 时保持停止态
    :yields: 隔离后的事件总线实例
    """
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    monkeypatch.setattr(events_module, "ThreadHelper", lambda: executor)
    isolated_bus = object.__new__(EventManager)
    EventManager.__init__(isolated_bus)
    if running:
        isolated_bus.start()
    else:
        isolated_bus.stop()
    monkeypatch.setattr(history_dependencies, "eventmanager", isolated_bus)
    try:
        yield isolated_bus
    finally:
        isolated_bus.stop()
        executor.shutdown(wait=True)


def _sample_history() -> TransferHistorySnapshot:
    """
    构造包含完整源、目标文件快照的整理历史记录。
    """
    return TransferHistorySnapshot(
        id=7,
        title="Demo Show",
        year="2024",
        type="电视剧",
        media_source=MediaSource.TMDB,
        media_id="1399",
        seasons="S01",
        episodes="E01-E02",
        image="https://example.com/poster.jpg",
        src="/downloads/demo.mkv",
        src_storage="local",
        src_fileitem={"storage": "local", "path": "/downloads/demo.mkv", "type": "file"},
        dest="/media/demo.mkv",
        dest_storage="local",
        dest_fileitem={"storage": "local", "path": "/media/demo.mkv", "type": "file"},
        downloader="qBittorrent",
        download_hash="abc",
        status=True,
    )


def _make_runtime(repository, download_repository, unit_of_work):
    """
    构造最小宿主运行时替身供依赖组装函数消费。
    """
    return SimpleNamespace(
        history=SimpleNamespace(
            transfer_mutation_repository=Mock(return_value=repository),
            download_repository=Mock(return_value=download_repository),
            transfer_execution_repository=Mock(),
        ),
        persistence=SimpleNamespace(sync_transaction=Mock(return_value=unit_of_work)),
    )


def test_transfer_history_mutation_dependency_delivers_events_to_subscribers(monkeypatch) -> None:
    """
    通过依赖组装得到命令并执行真实删除，验证订阅者实际收到文件与历史删除事件。

    :param monkeypatch: 隔离存储链和进程级事件总线
    """
    storage = SimpleNamespace(exists=Mock(return_value=True), delete_media_file=Mock(return_value=True))
    storage_factory = Mock(return_value=storage)
    monkeypatch.setattr(history_dependencies, "StorageChain", storage_factory)

    repository = Mock()
    repository.get.return_value = _sample_history()
    download_repository = Mock()
    unit_of_work = Mock()
    db = object()
    runtime = _make_runtime(repository, download_repository, unit_of_work)

    received_history: list[Event] = []
    received_download: list[Event] = []
    history_done = threading.Event()
    download_done = threading.Event()

    def on_history_deleted(event: Event) -> None:
        """
        记录订阅者实际收到的整理历史删除事件。
        """
        received_history.append(event)
        history_done.set()

    def on_download_file_deleted(event: Event) -> None:
        """
        记录订阅者实际收到的下载源文件删除事件。
        """
        received_download.append(event)
        download_done.set()

    with _isolated_event_bus(monkeypatch, running=True) as bus:
        bus.add_event_listener(EventType.HistoryDeleted, on_history_deleted)
        bus.add_event_listener(EventType.DownloadFileDeleted, on_download_file_deleted)

        command = history_dependencies.get_transfer_history_mutation_command(db=db, runtime=runtime)
        result = command.delete(7, delete_source=True, delete_destination=True)

        assert history_done.wait(timeout=5.0)
        assert download_done.wait(timeout=5.0)

    assert result.success is True
    assert result.history == "deleted"
    assert result.source.status == "deleted"
    assert result.destination.status == "deleted"
    storage_factory.assert_called_once_with()
    runtime.history.transfer_mutation_repository.assert_called_once_with(db)
    runtime.history.download_repository.assert_called_once_with(db)
    runtime.persistence.sync_transaction.assert_called_once_with(db)
    repository.stage_delete.assert_called_once_with(7)
    download_repository.stage_delete_file_by_fullpath.assert_called_once_with("/downloads/demo.mkv")
    unit_of_work.commit.assert_called_once_with()
    assert storage.exists.call_count == 2
    assert storage.delete_media_file.call_count == 2

    assert len(received_download) == 1
    assert received_download[0].event_type == EventType.DownloadFileDeleted
    assert received_download[0].event_data == {"src": "/downloads/demo.mkv", "hash": "abc"}

    assert len(received_history) == 1
    assert received_history[0].event_type == EventType.HistoryDeleted
    assert received_history[0].event_data == {
        "history_id": 7,
        "title": "Demo Show",
        "year": "2024",
        "type": "电视剧",
        "media_source": "themoviedb",
        "media_id": "1399",
        "seasons": "S01",
        "episodes": "E01-E02",
        "image": "https://example.com/poster.jpg",
        "src": "/downloads/demo.mkv",
        "src_storage": "local",
        "src_fileitem": {"storage": "local", "path": "/downloads/demo.mkv", "type": "file"},
        "dest": "/media/demo.mkv",
        "dest_storage": "local",
        "dest_fileitem": {"storage": "local", "path": "/media/demo.mkv", "type": "file"},
        "downloader": "qBittorrent",
        "download_hash": "abc",
        "delete_source": True,
        "delete_destination": True,
        "source_status": "deleted",
        "destination_status": "deleted",
        "history_deleted": True,
    }
    assert type(received_history[0].event_data["media_source"]) is str


def test_transfer_history_delete_succeeds_when_broadcast_bus_is_stopped(monkeypatch) -> None:
    """
    事件总线已停止而拒绝广播时，整理历史删除结果与返回结构不受影响。

    :param monkeypatch: 隔离存储链和进程级事件总线
    """
    storage = SimpleNamespace(exists=Mock(return_value=True), delete_media_file=Mock(return_value=True))
    monkeypatch.setattr(history_dependencies, "StorageChain", Mock(return_value=storage))

    repository = Mock()
    repository.get.return_value = _sample_history()
    runtime = _make_runtime(repository, Mock(), Mock())

    with _isolated_event_bus(monkeypatch, running=False):
        command = history_dependencies.get_transfer_history_mutation_command(db=object(), runtime=runtime)
        result = command.delete(7, delete_source=True, delete_destination=True)

    assert result.success is True
    assert result.history == "deleted"
    assert result.source.status == "deleted"
    assert result.destination.status == "deleted"
