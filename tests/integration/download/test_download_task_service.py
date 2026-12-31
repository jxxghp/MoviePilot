"""
下载任务应用服务与 ChainBase 任务操作锁测试。
"""

from unittest.mock import Mock

import pytest

from app.application.download.tasks import DownloadTaskService
from app.application.history import DownloadHistorySnapshot
from app.chain.base import ChainBase
from app.runtime.locks import downloader_task_locks
from app.schemas.transfer import DownloaderTorrent
from app.schemas.types import MediaSource


def test_download_task_service_enriches_history_and_controls_task():
    """
    下载任务查询应附加历史媒体信息，控制方法只转发规范参数。
    """
    torrent = DownloaderTorrent(hash="hash")
    history = DownloadHistorySnapshot(
        id=1,
        path="/downloads/test",
        media_source=MediaSource.TMDB,
        media_id="123",
        type="电影",
        title="测试电影",
        seasons="1",
        episodes="2",
        poster="poster",
        image="backdrop",
        torrent_site="站点",
        userid="1",
        username="alice",
    )
    calls = []
    service = DownloadTaskService(
        list_torrents=lambda **kwargs: [torrent],
        get_history_by_hashes=lambda hashes: {hashes[0]: history},
        start_torrents=lambda **kwargs: calls.append(("start", kwargs)) or True,
        stop_torrents=lambda **kwargs: calls.append(("stop", kwargs)) or True,
        remove_torrents=lambda **kwargs: calls.append(("remove", kwargs)) or True,
    )

    assert service.downloading("qb") == [torrent]
    assert torrent.media is not None
    assert torrent.media.media_id == "123"
    assert torrent.username == "alice"
    assert service.set_downloading("hash", "start", "qb") is True
    assert service.set_downloading("hash", "stop", "qb") is True
    assert service.remove_downloading("hash", "qb") is True
    assert [call[0] for call in calls] == ["start", "stop", "remove"]


def test_download_task_service_rejects_unknown_operation():
    """
    未知操作保持旧的 False 返回语义。
    """
    service = DownloadTaskService(
        list_torrents=lambda **_kwargs: [],
        get_history_by_hashes=lambda _hashes: {},
        start_torrents=lambda **_kwargs: True,
        stop_torrents=lambda **_kwargs: True,
        remove_torrents=lambda **_kwargs: True,
    )

    assert service.set_downloading("hash", "pause") is False


@pytest.mark.parametrize("method,args", [
    ("stop_torrents", (["HASH"], "qb")),
    ("start_torrents", (["HASH"], "qb")),
    ("set_torrents_tag", ("HASH", ["标签"], "qb")),
    ("update_torrent", ("HASH", "qb")),
    ("remove_torrents", ("HASH", False, "qb")),
    ("transfer_completed", ("HASH", "qb")),
])
def test_chain_task_mutations_hold_task_lock(method, args):
    """
    ChainBase 上改动下载任务的入口都按 hash 持有任务锁，与订阅追加文件互斥。

    否则用户刚点了暂停，订阅会凭暂停前读到的"运行中"往任务里追加文件并记成已下载；
    Transmission 只能整体覆盖标签，交错写标签时后写的会覆盖先写的。
    """
    stripe = downloader_task_locks._locks[downloader_task_locks._stripe("HASH")]
    held = []
    chain = ChainBase.__new__(ChainBase)
    chain.run_module = Mock(side_effect=lambda *_args, **_kwargs: held.append(stripe._is_owned()) or True)

    getattr(chain, method)(*args)

    assert held == [True]
    assert not stripe._is_owned()


def test_downloading_preserves_downloader_tags():
    """
    下载任务展示保持下载器原始标签，不特殊处理内部前缀或空标签。
    """
    reference = "mp-task-" + "c" * 32
    torrents = [
        DownloaderTorrent(hash="with-tags", tags=f"MOVIEPILOT,{reference},PT,保种"),
        DownloaderTorrent(hash="only-reference", tags=reference),
        DownloaderTorrent(hash="plain-tags", tags="MOVIEPILOT,PT"),
        DownloaderTorrent(hash="no-tags"),
    ]
    service = DownloadTaskService(
        list_torrents=lambda **_kwargs: torrents,
        get_history_by_hashes=lambda _hashes: {},
        start_torrents=lambda **_kwargs: True,
        stop_torrents=lambda **_kwargs: True,
        remove_torrents=lambda **_kwargs: True,
    )

    result = service.downloading()

    assert result[0].tags == f"MOVIEPILOT,{reference},PT,保种"
    assert result[1].tags == reference
    assert result[2].tags == "MOVIEPILOT,PT"
    assert result[3].tags is None


@pytest.mark.parametrize("history_retained", [True, False])
def test_owned_tasks_use_internal_binding_and_exact_downloader(history_retained):
    """
    本人任务通过内部记录匹配下载器与 Hash，改名及删除旧标签不影响归属。
    """
    reference = "mp-task-" + "a" * 32
    torrents = [
        DownloaderTorrent(downloader="first", hash="shared", tags="moviepilot,PT"),
        DownloaderTorrent(downloader="second", hash="shared", tags=reference),
        DownloaderTorrent(downloader="first", hash="other", tags=reference),
        DownloaderTorrent(hash="shared", tags=reference),
        DownloaderTorrent(downloader="first", tags=reference),
    ]
    history = DownloadHistorySnapshot(
        id=1, path="/downloads/test", type="电影", title="自己的电影",
        downloader="first", download_hash="shared", username="旧账号名",
    )
    seen = []

    def lookup(owner, tasks):
        """
        记录按当前账号提交的查询范围。
        """
        seen.append((owner, tasks))
        return {("first", "shared"): history if history_retained else None} if owner == "account-before-rename" else {}

    service = DownloadTaskService(
        list_torrents=lambda **_kwargs: torrents,
        get_history_by_hashes=lambda _hashes: {},
        start_torrents=lambda **_kwargs: True,
        stop_torrents=lambda **_kwargs: True,
        remove_torrents=lambda **_kwargs: True,
        get_owned_tasks=lookup,
    )
    (result,) = service.downloading(owner_identity="account-before-rename")
    if history_retained:
        assert result.media and result.media.title == "自己的电影"
    else:
        assert result.media is None
    assert result.tags == "moviepilot,PT"
    assert torrents[0].tags == "moviepilot,PT"
    assert service.downloading(owner_identity="different-account") == []
    tasks = [("first", "other"), ("first", "shared"), ("second", "shared")]
    assert seen == [("account-before-rename", tasks), ("different-account", tasks)]


def test_owned_candidates_are_hints_only_and_never_leak_to_next_call():
    """
    账号绑定只用于预筛，多个实例同哈希及查询中归属变化仍需最终授权，失败后清理上下文。
    """
    from app.modules._base.downloader import _DownloaderModuleBase

    server = Mock()
    server.get_downloading_torrents.return_value = [DownloaderTorrent(downloader="qb", hash="one")]
    keys = Mock(return_value=[("qb", "one")])
    lookup = Mock(return_value={})

    def fetch(**_kwargs):
        """
        保留模块调用入口，模拟另一个没有候选的实例。
        """
        return [_row for name in ("qb", "tr") for _row in _DownloaderModuleBase._downloading_tasks(server, name, "mp")]

    service = DownloadTaskService(fetch, Mock(), Mock(), Mock(), Mock(), owned_task_keys=keys, get_owned_tasks=lookup)
    assert not service.downloading(owner_identity="alice")
    lookup.assert_called_once_with("alice", [("qb", "one")])
    server.get_downloading_torrents.assert_called_once_with(ids=["one"], tags="mp")
    keys.return_value = []
    assert not service.downloading(owner_identity="bob")
    assert server.get_downloading_torrents.call_count == 1
    keys.return_value = [("qb", "one")]
    server.get_downloading_torrents.side_effect = OSError()
    with pytest.raises(OSError):
        service.downloading(owner_identity="alice")
    server.get_downloading_torrents.side_effect = None
    assert _DownloaderModuleBase._downloading_tasks(server, "tr", "mp")
    server.get_downloading_torrents.assert_called_with(tags="mp")


def test_transfer_discards_partial_projection_on_interrupted_read():
    """
    首批读取完成后断线，原有列表接口完整重试之前不得将局部候选交给整理链。
    """
    from app.modules._base.downloader import _DownloaderModuleBase

    class Interrupted:
        """
        先提供一个即将失效的候选，再模拟跨页断开。
        """

        @staticmethod
        def iter_transfer(tags):
            """
            第一条转换完成后发生断线。
            """
            yield "old"
            raise OSError(tags)

        @staticmethod
        def get_completed_torrents(tags, transfer):
            """
            实时复查仅保留新结果。
            """
            assert tags == "MP" and transfer
            return ["new"]

    result = _DownloaderModuleBase._transfer_tasks(Interrupted(), "MP", lambda key: [DownloaderTorrent(hash=key)])
    assert [item.hash for item in result] == ["new"]
