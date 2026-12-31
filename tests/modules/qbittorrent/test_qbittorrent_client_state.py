"""
qBittorrent 未配置状态和强制作种开关兼容性。
"""

from unittest.mock import Mock

import pytest

import app.modules.qbittorrent.qbittorrent as client_module
from app.modules.qbittorrent.qbittorrent import Qbittorrent


@pytest.mark.parametrize("host", [None, ""])
@pytest.mark.parametrize("force_resume", [None, False, True])
def test_missing_host_keeps_state_and_reconnect_safe(monkeypatch, host, force_resume):
    """
    缺少地址时状态查询及重连不应崩溃或尝试网络连接。
    """
    factory = Mock()
    monkeypatch.setattr(client_module.qbittorrentapi, "Client", factory)
    client = Qbittorrent(host=host, force_resume=force_resume)
    assert client.qbc is None
    assert client.is_inactive() is False
    assert client.is_force_resume() is force_resume
    assert client.reconnect() is None
    assert client.qbc is None
    assert client.get_torrents() == ([], True)
    assert client.get_completed_torrents() is None
    assert client.get_downloading_torrents() is None
    factory.assert_not_called()


@pytest.mark.parametrize("force_resume", [None, False, True])
def test_configured_force_resume_preserves_raw_flag(monkeypatch, force_resume):
    """
    保留显式 None、False 和 True，不在类型收紧时隐式改变开关值。
    """
    sdk = Mock()
    monkeypatch.setattr(Qbittorrent, "_Qbittorrent__login_qbittorrent", lambda _self: sdk)
    client = Qbittorrent(host="https://qb.invalid", port=443, force_resume=force_resume)
    assert client.qbc is sdk
    assert client.is_inactive() is False
    assert client.is_force_resume() is force_resume


def test_tag_filter_ignores_spaces_after_commas():
    """
    TORRENT_TAG 配成 "MOVIEPILOT, TV" 时，整理轮询按去掉空白后的标签匹配，与已有任务受理确认标签的解析一致；
    否则受理时确认两个标签都在，轮询却在找带前导空格的 " TV"，追加的剧集下完也不会整理。
    """
    client = Qbittorrent.__new__(Qbittorrent)
    client.qbc = Mock()
    client.qbc.torrents_info.return_value = [
        {"hash": "both", "tags": "MOVIEPILOT, TV"}, {"hash": "one", "tags": "MOVIEPILOT"},
    ]

    torrents, error = client.get_torrents(tags="MOVIEPILOT, TV")

    assert error is False
    assert [torrent["hash"] for torrent in torrents] == ["both"]


def test_select_download_files_waits_for_unwanted_priority_before_wanted(monkeypatch):
    """
    qBittorrent 异步生效 filePrio 时，先确认 unwanted=0 已回读生效，再仅设置仍为 0 的目标文件并最终校验。
    """
    import app.modules.qbittorrent as qb_module
    from app.modules.qbittorrent import QbittorrentModule

    monkeypatch.setattr(qb_module, "get_runtime_setting", lambda key, default=None: [".mkv"])
    monkeypatch.setattr(qb_module.time, "sleep", lambda _s: None)
    server = Mock()
    server.is_force_resume.return_value = False
    server.set_files.return_value = True
    server.start_torrents.return_value = True
    server.get_files.side_effect = [
        [
            {"id": 0, "name": "Show.S01E01.mkv", "priority": 1},
            {"id": 1, "name": "Show.S01E02.mkv", "priority": 1},
            {"id": 2, "name": "Show.S01E03.mkv", "priority": 1},
        ],
        [
            {"id": 0, "name": "Show.S01E01.mkv", "priority": 1},
            {"id": 1, "name": "Show.S01E02.mkv", "priority": 1},
            {"id": 2, "name": "Show.S01E03.mkv", "priority": 1},
        ],
        [
            {"id": 0, "name": "Show.S01E01.mkv", "priority": 0},
            {"id": 1, "name": "Show.S01E02.mkv", "priority": 0},
            {"id": 2, "name": "Show.S01E03.mkv", "priority": 1},
        ],
    ]

    ok, _msg = QbittorrentModule._select_download_files(server, "abc", {3}, None)

    assert ok is True
    assert server.set_files.call_count == 1
    assert server.set_files.call_args.kwargs == {
        "torrent_hash": "abc", "file_ids": [0, 1], "priority": 0,
    }
    server.start_torrents.assert_called_once_with("abc")


def test_select_download_files_refuses_start_when_unwanted_priority_never_settles(monkeypatch):
    """
    若回读一直未能确认 unwanted=0，不得启动整包下载。
    """
    import app.modules.qbittorrent as qb_module
    from app.modules.qbittorrent import QbittorrentModule

    monkeypatch.setattr(qb_module, "get_runtime_setting", lambda key, default=None: [".mkv"])
    monkeypatch.setattr(qb_module.time, "sleep", lambda _s: None)
    server = Mock()
    server.set_files.return_value = True
    server.get_files.return_value = [
        {"id": 0, "name": "Show.S01E01.mkv", "priority": 1},
        {"id": 1, "name": "Show.S01E02.mkv", "priority": 1},
    ]

    ok, msg = QbittorrentModule._select_download_files(server, "abc", {2}, None)

    assert ok is False
    assert "未确认" in msg
    server.start_torrents.assert_not_called()


def test_paged_query_retries_drift_and_discards_incomplete_page():
    """
    页间删除造成锚点变化时重新查询，后续页失败不能返回部分成功。
    """
    client = Qbittorrent.__new__(Qbittorrent)
    first = [{"hash": str(i), "tags": "mp", "progress": 1} for i in range(500)]
    other = {"hash": "new", "tags": "mp,已整理", "progress": 1}
    client.qbc = Mock()
    client.qbc.torrents_info.side_effect = [first, [other], first, [first[-1], other]]
    assert client.get_completed_torrents(tags="mp", transfer=True) == first
    assert [c.kwargs["offset"] for c in client.qbc.torrents_info.call_args_list] == [0, 499, 0, 499]
    client.qbc.torrents_info.side_effect = [first, ConnectionError()]
    assert client.get_torrents() == ([], True)
    client.qbc.torrents_info.side_effect = [first, [], first, []]
    assert client.get_torrents() == ([], True)
    client.qbc.torrents_info.side_effect = [[other], [], []]
    assert client.get_torrents(ids=[str(i) for i in range(401)])[0] == [other]


def test_native_tag_shortcuts_and_legacy_local_filter():
    """
    原生筛选选择一个必要标签，保留多标签复核。临时标签命中后不应再读取下一页。
    """
    client = Qbittorrent.__new__(Qbittorrent)
    client.qbc = Mock()
    client.qbc.app_web_api_version.return_value = "2.8.3"
    client.qbc.torrents_info.return_value = [{"hash": str(i), "tags": "tmp"} for i in range(500)]
    assert client._Qbittorrent__get_last_add_torrentid_by_tag("tmp") == "0"
    client.qbc.torrents_info.assert_called_once_with(torrent_hashes=None, status_filter=None, limit=500, offset=0,
                                                  tag="tmp")
    row = {"hash": "one", "tags": "MP,TV", "progress": 1}
    client.qbc.torrents_info.return_value = [row, {"hash": "two", "tags": "MP"}]
    assert list(client.iter_transfer("MP, TV")) == [row]
    assert client.qbc.torrents_info.call_args.kwargs["tag"] == "MP"
    client.qbc.app_web_api_version.assert_called_once()
    client.qbc = Mock()
    client.qbc.app_web_api_version.return_value = "2.8.2"
    client.qbc.torrents_info.return_value = [row, {"hash": "other", "tags": "other"}]
    assert client.get_torrents(tags="MP") == ([row], False)
    assert "tag" not in client.qbc.torrents_info.call_args.kwargs


def test_rejected_add_targets_hash_then_streams_only_v2_aliases():
    """
    只有 v2 别名主键未命中时逐页查找，丢弃没有实际哈希证据的同名任务。
    """
    from app.modules.qbittorrent import QbittorrentModule

    module = object.__new__(QbittorrentModule)
    server = Mock()
    v1, v2 = "a" * 40, "b" * 64
    server.get_torrents.return_value = ([{"hash": v1}], False)
    assert module._find_rejected_task(server, frozenset([v1]), "temp") == (v1, False)
    server.get_torrents.assert_called_once_with(ids=[v1])
    server.iter_torrents.assert_not_called()
    server.get_torrents.return_value = ([], False)
    server.iter_torrents.return_value = iter([{"hash": v1, "infohash_v2": v2}])
    assert module._find_rejected_task(server, frozenset([v2]), "temp") == (v1, False)
    server.iter_torrents.side_effect = ConnectionError()
    assert module._find_rejected_task(server, frozenset([v2]), "temp") == (None, True)
