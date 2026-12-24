"""
Jellyfin 条目级元数据刷新回归测试。

覆盖整剧/电影按标题定位、单集文件精确匹配、季/剧集目录范围匹配、
多版本媒体源路径匹配、季集号兜底、Episode 定位失败回退、NFO 保存器降级与失败去重，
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

SERIES_DIR = "/tv/妄想学生会 (2026)"
SEASON1_DIR = f"{SERIES_DIR}/Season 1"
SEASON2_DIR = f"{SERIES_DIR}/Season 2"
EP101 = f"{SEASON1_DIR}/妄想学生会 S01E01 - 1080p.mkv"
EP201 = f"{SEASON2_DIR}/妄想学生会 S02E01 - 1080p.mkv"
EP202 = f"{SEASON2_DIR}/妄想学生会 S02E02 - 1080p.mkv"
EP202_ENCORE = f"{SEASON2_DIR}/妄想学生会 S02E02 - Encore.Ver.mkv"


def _series_items() -> list[dict]:
    """
    模拟真实 Jellyfin 层级：Season.Path 是目录，Episode.Path 是文件全路径。
    """
    return [
        {"Id": "season-1", "Path": SEASON1_DIR},
        {"Id": "season-2", "Path": SEASON2_DIR},
        {"Id": "ep-101", "Path": EP101},
        {"Id": "ep-201", "Path": EP201},
        {"Id": "ep-202", "Path": EP202},
    ]


def _typed_series_items() -> list[dict]:
    """
    模拟带类型、季集号与多版本 MediaSources 的 Jellyfin 条目。
    """
    return [
        {"Id": "season-1", "Type": "Season", "IndexNumber": 1, "Path": SEASON1_DIR},
        {"Id": "season-2", "Type": "Season", "IndexNumber": 2, "Path": SEASON2_DIR},
        {
            "Id": "ep-101", "Type": "Episode", "IndexNumber": 1, "ParentIndexNumber": 1,
            "Path": EP101, "MediaSources": [{"Path": EP101}],
        },
        {
            "Id": "ep-201", "Type": "Episode", "IndexNumber": 1, "ParentIndexNumber": 2,
            "Path": EP201, "MediaSources": [{"Path": EP201}],
        },
        {
            "Id": "ep-202", "Type": "Episode", "IndexNumber": 2, "ParentIndexNumber": 2,
            "Path": EP202,
            "MediaSources": [{"Path": EP202}, {"Path": EP202_ENCORE}],
        },
    ]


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


def _patch_request(
    monkeypatch: pytest.MonkeyPatch,
    *,
    post: Mock = None,
    virtual_folders: list = None,
) -> Mock:
    """
    替换请求工具，返回可断言 POST/GET 调用与响应的请求对象。

    GET 默认返回无 NFO 保存器的空媒体库列表。
    """
    request = Mock()
    request.post_res = post or Mock(return_value=_Response(204))
    request.get_res = Mock(return_value=_Response(200, virtual_folders or []))
    monkeypatch.setattr(jellyfin_module, "RequestUtils", Mock(return_value=request))
    return request


def _patch_series_id(client: Jellyfin, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """
    固定剧集查找结果，隔离真实标题查询。
    """
    monkeypatch.setattr(client, "_Jellyfin__get_jellyfin_series_id_by_name", Mock(return_value=value))


def _patch_items(monkeypatch: pytest.MonkeyPatch, items: list) -> None:
    """
    固定季/集路径查询结果。
    """
    monkeypatch.setattr(jellyfin_module, "read_emby_query_items", Mock(return_value=items))


def _patch_series_unique(client: Jellyfin, monkeypatch: pytest.MonkeyPatch, value: bool) -> None:
    """
    固定剧集身份唯一性检查结果。
    """
    monkeypatch.setattr(client, "_Jellyfin__is_jellyfin_series_unique", Mock(return_value=value))


def test_refresh_tv_series_uses_full_refresh_without_replacing_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    按标题定位到剧集后，以 FullRefresh + ReplaceAllMetadata 刷新，且不替换图片。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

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


def test_nfo_saver_enabled_downgrades_replace_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    本地 NFO 元数据保存器启用时，条目刷新不替换元数据，避免反写 NFO。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=_Response(204))
    _patch_request(
        monkeypatch,
        post=post,
        virtual_folders=[{"LibraryOptions": {"TypeOptions": [
            {"Type": "Episode", "MetadataSavers": ["Nfo"]},
        ]}}],
    )

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV),
    ])

    assert result is True
    assert post.call_args.kwargs["params"] == {
        "MetadataRefreshMode": "FullRefresh",
        "ReplaceAllMetadata": "false",
        "ReplaceAllImages": "false",
    }


def test_nfo_saver_state_unknown_downgrades_replace_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    NFO 保存器配置查询失败（未知）时，保守处理不替换元数据，避免误覆盖 NFO。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=_Response(204))
    request = _patch_request(monkeypatch, post=post)
    request.get_res.return_value = None

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV),
    ])

    assert result is True
    assert post.call_args.kwargs["params"]["ReplaceAllMetadata"] == "false"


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
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="某电影", year="2026", type=MediaType.MOVIE),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Items/movie-1/Refresh"


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (EP201, {"ep-201"}),
        (EP202, {"ep-202"}),
        (EP101, {"ep-101"}),
    ],
)
def test_file_path_matches_exact_episode_only(
    monkeypatch: pytest.MonkeyPatch, target: str, expected: set,
) -> None:
    """
    单集文件路径只刷新对应 Episode，不扩大到同目录其它集。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_items(monkeypatch, _series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV, target_path=Path(target)),
    ])

    assert result is True
    assert post.call_count == 1
    assert {c.args[0].rstrip("/").split("/")[-2] for c in post.call_args_list} == expected


def test_season_dir_refreshes_season_and_episodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Season 目录只刷新该季及其子集，不误刷其它季。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_items(monkeypatch, _series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV, target_path=Path(SEASON2_DIR)),
    ])

    assert result is True
    assert post.call_count == 3
    assert {c.args[0].rstrip("/").split("/")[-2] for c in post.call_args_list} == {"season-2", "ep-201", "ep-202"}


def test_multiversion_secondary_path_matches_episode(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    多版本分集的第二版文件路径通过 MediaSources 匹配到同一 Episode，不退回整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_items(monkeypatch, _typed_series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, target_path=Path(EP202_ENCORE),
        ),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Items/ep-202/Refresh"


def test_path_mismatch_falls_back_to_season_episode(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    重新整理改名后路径尚未同步时，按季号与集号定位目标 Episode。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_series_unique(client, monkeypatch, True)
    _patch_items(monkeypatch, _typed_series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    with patch.object(jellyfin_module.logger, "info") as info_mock:
        result = client.refresh_library_by_items([
            RefreshMediaItem(
                title="妄想学生会", year=2026, type=MediaType.TV, season=2, episode=1,
                target_path=Path(f"{SEASON2_DIR}/妄想学生会 S02E01 - 重命名.mkv"),
            ),
        ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Items/ep-201/Refresh"
    assert any("按季集号兜底刷新 1 个条目" in str(call.args[0]) for call in info_mock.call_args_list)


def test_season_fallback_refreshes_season_and_its_episodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    季级 NFO 路径未同步且无集号时，按季号匹配该季及其全部分集。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_series_unique(client, monkeypatch, True)
    _patch_items(monkeypatch, _typed_series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2,
            target_path=Path(f"{SERIES_DIR}/Season 02 旧目录"),
        ),
    ])

    assert result is True
    assert post.call_count == 3
    assert {c.args[0].rstrip("/").split("/")[-2] for c in post.call_args_list} == {
        "season-2", "ep-201", "ep-202",
    }


def test_season_episode_fallback_miss_falls_back_to_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    路径与季集号都定位不到时不强制刷新剧集，退回整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_series_unique(client, monkeypatch, True)
    _patch_items(monkeypatch, _typed_series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2, episode=99,
            target_path=Path(f"{SEASON2_DIR}/妄想学生会 S02E99 - 1080p.mkv"),
        ),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Library/Refresh"


@pytest.mark.parametrize("state", ["Running", "Cancelling"])
def test_busy_library_scan_skips_root_refresh(
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """
    扫描媒体库任务正在运行或取消中时，不重复触发整库扫描请求。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_series_unique(client, monkeypatch, True)
    _patch_items(monkeypatch, _typed_series_items())
    post = Mock(return_value=_Response(204))
    request = _patch_request(monkeypatch, post=post)
    request.get_res.return_value = _Response(
        200,
        [{"Key": "RefreshLibrary", "State": state}],
    )

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2, episode=99,
            target_path=Path(f"{SEASON2_DIR}/妄想学生会 S02E99 - 1080p.mkv"),
        ),
    ])

    assert result is True
    post.assert_not_called()


def test_library_scan_state_unavailable_still_falls_back_to_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    无法读取计划任务状态时仍走原有整库扫描兜底。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_series_unique(client, monkeypatch, True)
    _patch_items(monkeypatch, _typed_series_items())
    post = Mock(return_value=_Response(204))
    request = _patch_request(monkeypatch, post=post)
    request.get_res.return_value = None

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2, episode=99,
            target_path=Path(f"{SEASON2_DIR}/妄想学生会 S02E99 - 1080p.mkv"),
        ),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Library/Refresh"


def test_ambiguous_series_skips_season_episode_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    同名同年剧集条目不唯一时跳过季集号兜底，退回整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_series_unique(client, monkeypatch, False)
    _patch_items(monkeypatch, _typed_series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2, episode=1,
            target_path=Path(f"{SEASON2_DIR}/妄想学生会 S02E01 - 重命名.mkv"),
        ),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Library/Refresh"


def test_ambiguous_season_episode_match_falls_back_to_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    季集号兜底命中多个条目时不盲目刷新，退回整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_series_unique(client, monkeypatch, True)
    items = _typed_series_items() + [
        {
            "Id": "ep-201-copy", "Type": "Episode", "IndexNumber": 1, "ParentIndexNumber": 2,
            "Path": f"{SEASON2_DIR}/妄想学生会 S02E01 - 1080p copy.mkv",
        },
    ]
    _patch_items(monkeypatch, items)
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2, episode=1,
            target_path=Path(f"{SEASON2_DIR}/妄想学生会 S02E01 - 重命名.mkv"),
        ),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Library/Refresh"


def test_duplicate_season_items_fall_back_to_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    同一季号存在多个季条目时不盲目刷新，退回整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_series_unique(client, monkeypatch, True)
    items = _typed_series_items() + [
        {"Id": "season-2-copy", "Type": "Season", "IndexNumber": 2, "Path": f"{SERIES_DIR}/Season 02"},
    ]
    _patch_items(monkeypatch, items)
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2,
            target_path=Path(f"{SERIES_DIR}/Season 02 旧目录"),
        ),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Library/Refresh"


def test_duplicate_episode_numbers_in_season_fall_back_to_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    季级兜底发现同一集号对应多个分集时不盲目刷新，退回整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_series_unique(client, monkeypatch, True)
    items = _typed_series_items() + [
        {
            "Id": "ep-201-copy", "Type": "Episode", "IndexNumber": 1, "ParentIndexNumber": 2,
            "Path": f"{SEASON2_DIR}/妄想学生会 S02E01 - 1080p copy.mkv",
        },
    ]
    _patch_items(monkeypatch, items)
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2,
            target_path=Path(f"{SERIES_DIR}/Season 02 旧目录"),
        ),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Library/Refresh"


def test_series_unique_check_is_cached_within_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    同一批次内同剧多条兜底刷新复用剧集身份唯一性结果。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_items(monkeypatch, _typed_series_items())
    unique_mock = Mock(return_value=True)
    monkeypatch.setattr(client, "_Jellyfin__is_jellyfin_series_unique", unique_mock)
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2, episode=1,
            target_path=Path(f"{SEASON2_DIR}/妄想学生会 S02E01 - 重命名.mkv"),
        ),
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV, season=2, episode=2,
            target_path=Path(f"{SEASON2_DIR}/妄想学生会 S02E02 - 重命名.mkv"),
        ),
    ])

    assert result is True
    assert post.call_count == 2
    unique_mock.assert_called_once()


def test_is_series_unique_requires_exact_single_match(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    剧集身份唯一性检查只认可单个标题与年份完全匹配的条目。
    """
    client = _client()
    _patch_request(monkeypatch)
    items = [
        {"Id": "series-1", "Name": "妄想学生会", "ProductionYear": 2026},
        {"Id": "series-2", "Name": "妄想学生会", "ProductionYear": 2025},
    ]
    _patch_items(monkeypatch, items)
    assert client._Jellyfin__is_jellyfin_series_unique("妄想学生会", "2026") is True
    _patch_items(monkeypatch, items[:1])
    assert client._Jellyfin__is_jellyfin_series_unique("妄想学生会", None) is True

    _patch_items(monkeypatch, [
        {"Id": "series-1", "Name": "妄想学生会", "ProductionYear": 2026},
        {"Id": "series-2", "Name": "妄想学生会", "ProductionYear": 2026},
    ])
    assert client._Jellyfin__is_jellyfin_series_unique("妄想学生会", "2026") is False
    _patch_items(monkeypatch, [])
    assert client._Jellyfin__is_jellyfin_series_unique("妄想学生会", "2026") is False
    client.user = None
    assert client._Jellyfin__is_jellyfin_series_unique("妄想学生会", "2026") is False


def test_is_series_unique_returns_false_on_query_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    剧集身份唯一性查询失败时不启用季集号兜底。
    """
    client = _client()
    _patch_request(monkeypatch)
    monkeypatch.setattr(
        jellyfin_module, "read_emby_query_items",
        Mock(side_effect=RuntimeError("boom")),
    )
    assert client._Jellyfin__is_jellyfin_series_unique("妄想学生会", "2026") is False


def test_series_dir_refreshes_all_seasons_and_episodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Series 目录刷新整剧的季与集，不误匹配其它电视剧。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_items(monkeypatch, _series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV, target_path=Path(SERIES_DIR)),
    ])

    assert result is True
    assert post.call_count == 5
    assert {c.args[0].rstrip("/").split("/")[-2] for c in post.call_args_list} == {
        "season-1", "season-2", "ep-101", "ep-201", "ep-202",
    }


def test_series_found_episode_not_found_falls_back_to_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    找到剧集但按路径找不到目标 Episode 时，不强制刷新 Series，退回整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_items(monkeypatch, _series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(
            title="妄想学生会", year=2026, type=MediaType.TV,
            target_path=Path(f"{SEASON2_DIR}/妄想学生会 S02E03 - 1080p.mkv"),
        ),
    ])

    assert result is True
    post.assert_called_once()
    assert post.call_args.args[0] == "http://jellyfin.local:8096/Library/Refresh"


def test_unresolvable_item_falls_back_to_root_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    找不到剧集时退回整库扫描，不对整库执行替换元数据。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "")
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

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
    request = _patch_request(monkeypatch, post=post)

    assert client.refresh_library_by_items([]) is False
    post.assert_not_called()
    request.get_res.assert_not_called()


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_refresh_http_error_returns_false_without_raising(
    monkeypatch: pytest.MonkeyPatch, status: int,
) -> None:
    """
    Jellyfin 返回鉴权/权限/不存在/服务端错误时返回 False，不影响调用方。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=_Response(status))
    _patch_request(monkeypatch, post=post)

    assert client.refresh_library_by_items([
        RefreshMediaItem(title="某剧", year=2026, type=MediaType.TV),
    ]) is False


def test_refresh_unreachable_returns_false_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    请求无响应（超时/连接失败）时返回 False，不影响调用方。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=None)
    _patch_request(monkeypatch, post=post)

    assert client.refresh_library_by_items([
        RefreshMediaItem(title="某剧", year=2026, type=MediaType.TV),
    ]) is False


def test_same_item_is_refreshed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    多个请求命中同一条目时只刷新一次，避免重复请求。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="某剧", year=2026, type=MediaType.TV),
        RefreshMediaItem(title="某剧", year=2026, type=MediaType.TV),
    ])

    assert result is True
    post.assert_called_once()


def test_refresh_never_sets_replace_all_images(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    任何条目刷新都不开启图片替换，保护 MoviePilot 已生成的海报与背景。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "series-1")
    _patch_items(monkeypatch, _series_items())
    post = Mock(return_value=_Response(204))
    _patch_request(monkeypatch, post=post)

    client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV, target_path=Path(EP201)),
    ])

    for call in post.call_args_list:
        assert call.kwargs["params"]["ReplaceAllImages"] == "false"


def test_skipped_root_scan_is_retried_after_scan_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    扫描期间跳过的整库扫描，在任务空闲后的下一次刷新补刷一次并清除标记。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "")
    post = Mock(return_value=_Response(204))
    request = _patch_request(monkeypatch, post=post)
    request.get_res.return_value = _Response(200, [{"Key": "RefreshLibrary", "State": "Running"}])

    client.refresh_library_by_items([
        RefreshMediaItem(title="不存在的剧", year=2026, type=MediaType.TV),
    ])

    assert client._pending_library_refresh is True
    post.assert_not_called()

    _patch_series_id(client, monkeypatch, "series-1")
    request.get_res.return_value = _Response(200, [])

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV),
    ])

    assert result is True
    assert client._pending_library_refresh is False
    urls = [call.args[0] for call in post.call_args_list]
    assert urls.count("http://jellyfin.local:8096/Library/Refresh") == 1


def test_skipped_root_scan_stays_pending_while_scan_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    扫描任务持续运行时保持待补刷标记，不触发整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "")
    post = Mock(return_value=_Response(204))
    request = _patch_request(monkeypatch, post=post)
    request.get_res.return_value = _Response(200, [{"Key": "RefreshLibrary", "State": "Running"}])
    items = [RefreshMediaItem(title="不存在的剧", year=2026, type=MediaType.TV)]

    client.refresh_library_by_items(items)
    client.refresh_library_by_items(items)

    assert client._pending_library_refresh is True
    post.assert_not_called()


def test_failed_pending_root_scan_retry_keeps_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    补刷整库扫描失败时保留待补刷标记，供后续刷新再次尝试。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "")
    post = Mock(return_value=_Response(204))
    request = _patch_request(monkeypatch, post=post)
    request.get_res.return_value = _Response(200, [{"Key": "RefreshLibrary", "State": "Running"}])
    client.refresh_library_by_items([
        RefreshMediaItem(title="不存在的剧", year=2026, type=MediaType.TV),
    ])

    _patch_series_id(client, monkeypatch, "series-1")
    request.get_res.return_value = _Response(200, [])
    post.return_value = None

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV),
    ])

    assert result is False
    assert client._pending_library_refresh is True


def test_pending_root_scan_retry_replaces_fallback_scan_in_same_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    待补刷与本次 fallback 同处一次调用时只发起一次整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "")
    post = Mock(return_value=_Response(204))
    request = _patch_request(monkeypatch, post=post)
    request.get_res.return_value = _Response(200, [{"Key": "RefreshLibrary", "State": "Running"}])
    items = [RefreshMediaItem(title="不存在的剧", year=2026, type=MediaType.TV)]

    client.refresh_library_by_items(items)
    assert client._pending_library_refresh is True

    request.get_res.return_value = _Response(200, [])

    result = client.refresh_library_by_items(items)

    assert result is True
    assert client._pending_library_refresh is False
    urls = [call.args[0] for call in post.call_args_list]
    assert urls.count("http://jellyfin.local:8096/Library/Refresh") == 1


def test_pending_root_scan_retry_gives_up_after_max_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    补刷整库扫描连续失败达到上限后放弃待补刷标记，不再发起整库扫描。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "")
    post = Mock(return_value=_Response(204))
    request = _patch_request(monkeypatch, post=post)
    request.get_res.return_value = _Response(200, [{"Key": "RefreshLibrary", "State": "Running"}])
    client.refresh_library_by_items([
        RefreshMediaItem(title="不存在的剧", year=2026, type=MediaType.TV),
    ])
    assert client._pending_library_refresh is True

    _patch_series_id(client, monkeypatch, "series-1")
    request.get_res.return_value = _Response(200, [])
    post.return_value = None
    max_attempts = client._PENDING_LIBRARY_REFRESH_MAX_ATTEMPTS
    for attempt in range(max_attempts):
        result = client.refresh_library_by_items([
            RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV),
        ])
        assert result is False
        assert client._pending_library_refresh is (attempt < max_attempts - 1)

    url = "http://jellyfin.local:8096/Library/Refresh"
    assert [call.args[0] for call in post.call_args_list].count(url) == max_attempts

    client.refresh_library_by_items([
        RefreshMediaItem(title="妄想学生会", year=2026, type=MediaType.TV),
    ])
    assert [call.args[0] for call in post.call_args_list].count(url) == max_attempts


def test_fallback_scan_failure_marks_pending_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    整库扫描兜底失败时记录待补刷标记并累计失败次数。
    """
    client = _client()
    _patch_series_id(client, monkeypatch, "")
    post = Mock(return_value=None)
    _patch_request(monkeypatch, post=post)

    result = client.refresh_library_by_items([
        RefreshMediaItem(title="不存在的剧", year=2026, type=MediaType.TV),
    ])

    assert result is False
    assert client._pending_library_refresh is True
    assert client._pending_library_refresh_attempts == 1
