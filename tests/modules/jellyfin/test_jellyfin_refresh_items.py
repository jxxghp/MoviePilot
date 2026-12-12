"""
Jellyfin 条目级元数据刷新回归测试。

覆盖整剧/电影按标题定位、按目标路径精确到季集、整库回退、失败与重复请求抑制，
不发起真实网络请求。
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.modules.jellyfin import jellyfin as jellyfin_module
from app.modules.jellyfin.jellyfin import Jellyfin
from app.schemas.mediaserver import RefreshMediaItem
from app.schemas.types import MediaType


class _Response:
    """
    保存预设状态与正文的模拟 HTTP 响应，并提供 requests.Response 的真值语义。
    """

    def __init__(self, status_code: int = 204, payload: object = None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        """
        返回预设响应正文。
        """
        return self._payload

    def close(self):
        """
        匹配 ``read_emby_query_items`` 的关闭约定。
        """

    def __bool__(self):
        """
        与 requests.Response 一致，状态码小于 400 视为成功。
        """
        return self.status_code < 400


def _client() -> Jellyfin:
    """
    构造绕过网络初始化的 Jellyfin 客户端。
    """
    client = Jellyfin.__new__(Jellyfin)
    client._host = "http://jellyfin.local:8096/"
    client._apikey = "api-key"
    client._playhost = None
    client._sync_libraries = []
    client.user = "user-1"
    return client


def _request_mock(monkeypatch: pytest.MonkeyPatch, *, post: Mock = None, get: Mock = None) -> Mock:
    """
    替换请求工具，返回可断言 POST/GET 调用与响应的请求对象。
    """
    request = Mock()
    request.post_res = post or Mock(return_value=_Response(204))
    request.get_res = get or Mock(return_value=_Response(200, {"Items": []}))
    monkeypatch.setattr(jellyfin_module, "RequestUtils", Mock(return_value=request))
    return request


def _series_id(client: Jellyfin, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """
    固定剧集查找结果，隔离真实标题查询。
    """
    monkeypatch.setattr(client, "_Jellyfin__get_jellyfin_series_id_by_name", Mock(return_value=value))


def test_refresh_tv_series_uses_full_refresh_without_replacing_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    按标题定位到剧集后，以 FullRefresh + ReplaceAllMetadata 刷新，且不替换图片。
    """
    client = _client()
    _series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=_Response(204))
    request = _request_mock(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Items/series-1/Refresh"
    assert post.call_args.kwargs["params"] == {
        "MetadataRefreshMode": "FullRefresh",
        "ReplaceAllMetadata": "true",
        "ReplaceAllImages": "false",
    }
    request.get_res.assert_not_called()


def test_refresh_movie_uses_matched_item_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    电影按标题与年份定位后刷新对应条目标识。
    """
    client = _client()
    monkeypatch.setattr(
        client, "get_movies",
        Mock(return_value=[SimpleNamespace(item_id="movie-1")]),
    )
    post = Mock(return_value=_Response(204))
    _request_mock(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="某电影", year="2026", type=MediaType.MOVIE),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Items/movie-1/Refresh"


def test_refresh_tv_by_path_refreshes_matched_season_and_episodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    电视剧给出目标路径时，只刷新该路径下的季与集，而不是整剧。
    """
    client = _client()
    _series_id(client, monkeypatch, "series-1")
    monkeypatch.setattr(
        jellyfin_module, "read_emby_query_items",
        Mock(return_value=[
            {"Id": "season-2", "Path": "/tv/妄想学生会 (2026)/Season 2"},
            {"Id": "ep-1", "Path": "/tv/妄想学生会 (2026)/Season 2"},
            {"Id": "ep-2", "Path": "/tv/妄想学生会 (2026)/Season 2"},
            {"Id": "season-1", "Path": "/tv/妄想学生会 (2026)/Season 1"},
        ]),
    )
    post = Mock(return_value=_Response(204))
    _request_mock(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV,
            target_path=Path("/tv/妄想学生会 (2026)/Season 2"),
        ),
    ])

    assert result is True
    assert post.call_count == 3
    refreshed = {call.args[0].rstrip("/").split("/")[-2] for call in post.call_args_list}
    assert refreshed == {"season-2", "ep-1", "ep-2"}


def test_unresolvable_item_falls_back_to_root_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    无法定位到具体条目时退回整库扫描，不对整库执行替换元数据。
    """
    client = _client()
    _series_id(client, monkeypatch, "")
    post = Mock(return_value=_Response(204))
    _request_mock(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="不存在的剧", year=2026, type=MediaType.TV),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Library/Refresh"


def test_empty_items_returns_false_without_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    空刷新列表不发起任何请求并返回 False。
    """
    client = _client()
    post = Mock(return_value=_Response(204))
    request = _request_mock(monkeypatch, post=post)

    assert client.refresh_library_by_items([]) is False
    post.assert_not_called()
    request.get_res.assert_not_called()


def test_refresh_404_returns_false_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    条目不存在（404）时返回 False，不影响调用方。
    """
    client = _client()
    _series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=_Response(404))
    _request_mock(monkeypatch, post=post)

    assert client.refresh_library_by_items([
        RefreshMediaItem(title="某剧", year=2026, type=MediaType.TV),
    ]) is False


def test_refresh_unreachable_returns_false_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    请求无响应时返回 False，不影响调用方。
    """
    client = _client()
    _series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=None)
    _request_mock(monkeypatch, post=post)

    assert client.refresh_library_by_items([
        RefreshMediaItem(title="某剧", year=2026, type=MediaType.TV),
    ]) is False


def test_same_item_is_refreshed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    多个请求命中同一条目时只刷新一次，避免重复请求。
    """
    client = _client()
    _series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=_Response(204))
    _request_mock(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="某剧", year=2026, type=MediaType.TV),
        RefreshMediaItem(title="某剧", year=2026, type=MediaType.TV),
    ])

    assert result is True
    post.assert_called_once()
