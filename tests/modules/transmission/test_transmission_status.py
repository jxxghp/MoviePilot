"""
Transmission 任务状态过滤与 transmission-rpc 7 原始状态值的对齐回归。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from transmission_rpc.torrent import Status

from app.modules.transmission import TransmissionModule
from app.modules.transmission.transmission import Transmission
from app.schemas.types import DownloadTaskState


def _client(*torrents: SimpleNamespace) -> Transmission:
    """
    构造只返回给定任务的离线 Transmission 客户端。
    """
    client = Transmission.__new__(Transmission)
    client.trc = MagicMock()
    client.trc.get_torrents.return_value = list(torrents)
    return client


def test_completed_torrents_include_queued_seeding():
    """
    排队做种（seed pending）的任务已下载完成，必须进入待整理列表。
    """
    seeding = SimpleNamespace(status=Status.SEEDING, labels=[])
    queued = SimpleNamespace(status=Status.SEED_PENDING, labels=[])
    downloading = SimpleNamespace(status=Status.DOWNLOADING, labels=[])

    assert _client(seeding, queued, downloading).get_completed_torrents() == [seeding, queued]


def test_downloading_torrents_include_queued_download():
    """
    排队下载（download pending）的任务仍属于下载中列表。
    """
    downloading = SimpleNamespace(status=Status.DOWNLOADING, labels=[])
    queued = SimpleNamespace(status=Status.DOWNLOAD_PENDING, labels=[])
    seeding = SimpleNamespace(status=Status.SEEDING, labels=[])

    assert _client(downloading, queued, seeding).get_downloading_torrents() == [downloading, queued]


@pytest.mark.parametrize("status, expected", [
    (Status.DOWNLOAD_PENDING, DownloadTaskState.DOWNLOADING),
    (Status.DOWNLOADING, DownloadTaskState.DOWNLOADING),
    (Status.STOPPED, DownloadTaskState.PAUSED),
    (Status.SEED_PENDING, DownloadTaskState.COMPLETED),
])
def test_normalize_state_uses_transmission_rpc_status_values(status: Status, expected: DownloadTaskState):
    """
    排队下载的任务不得被归一为已完成。
    """
    normalize = getattr(TransmissionModule, "_TransmissionModule__normalize_torrent_state")

    assert normalize(status) == expected.value


def test_summary_selects_batches_and_rechecks_changed_labels():
    """
    只为候选种子拉取详情，二次过滤期间已完成整理的任务，RPC 故障丢弃整个结果。
    """
    tasks = [SimpleNamespace(status=Status.SEEDING, hash_string=str(i), labels=["mp"]) for i in range(505)]
    client = _client()
    client.trc.get_torrents.side_effect = [tasks, tasks[:500], [SimpleNamespace(status=Status.SEEDING, labels=["已整理"]),
                                                                *tasks[501:]]]
    assert client.get_completed_torrents(tags="mp", transfer=True) == tasks[:500] + tasks[501:]
    requests = client.trc.get_torrents.call_args_list
    assert requests[0].kwargs["arguments"] == ["id", "hashString", "status", "labels"]
    assert [len(c.kwargs["ids"]) for c in requests[1:]] == [500, 5]
    client.trc.get_torrents.side_effect = [tasks, tasks[:500], OSError(), OSError()]
    client.reconnect = MagicMock()
    assert client.get_completed_torrents(tags="mp", transfer=True) is None
    client.reconnect.assert_called_once()
    client.trc.get_torrents.side_effect = [tasks]
    assert client.get_completed_torrents(tags="missing", transfer=True) == []


def test_transfer_projects_compact_details_per_batch():
    """
    第一条任务交付时不能读取第二批，整理不要求 Tracker 列表，公开列表字段保持不变。
    """
    tasks = [SimpleNamespace(hash_string=str(i), labels=["mp"], status=Status.SEEDING) for i in range(501)]
    client = Transmission.__new__(Transmission)
    client.trc = MagicMock()
    client.trc.get_torrents.side_effect = [tasks, tasks[:500], tasks[500:]]
    rows = client.iter_transfer("mp")
    assert next(rows) is tasks[0]
    assert client.trc.get_torrents.call_count == 2
    assert "trackerStats" not in client.trc.get_torrents.call_args.kwargs["arguments"]
    assert "trackerStats" in client._trarg
    assert list(rows) == tasks[1:]
