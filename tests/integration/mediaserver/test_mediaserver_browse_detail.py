"""
覆盖媒体服务器统一浏览、筛选、三层详情、播前音轨字幕与进度回传链路。
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.endpoints import mediaserver
from app.application.mediaserver import (
    MediaServerBrowseIndexUnavailable,
    MediaServerBrowseName,
    build_media_server_browse_index,
)
from app.chain.mediaserver import MediaServerChain
from app.modules._base.embybrowse import (
    EmbyBrowseConfig,
    emby_browse_items,
    emby_browse_names,
    emby_filter_options,
    emby_item_detail,
    emby_report_progress,
    emby_search_library,
    emby_season_episodes,
    emby_seasons,
    emby_set_played,
    emby_stream_url,
    emby_subtitle_url,
)
from app.modules._base.plexbrowse import (
    plex_browse_items,
    plex_filter_options,
    plex_item_detail,
    plex_report_progress,
    plex_season_episodes,
    plex_seasons,
    plex_set_played,
    plex_subtitle_url,
)
from app.schemas.mediaserver import (
    MediaServerBrowseIndex,
    MediaServerBrowseIndexQuery,
    MediaServerBrowseItem,
    MediaServerBrowsePage,
    MediaServerChapter,
    MediaServerFilterOptions,
    MediaServerItem,
    MediaServerItemDetail,
    MediaServerMediaSource,
    MediaServerMediaStream,
    MediaServerPerson,
)
from app.schemas.system import MediaServerConf
from app.schemas.token import TokenPayload
from app.schemas.types import MediaSource, MediaType


def _mock_response(payload: object, status_code: int = 200) -> Mock:
    """
    构造可控制响应体和状态码的 HTTP 响应替身。
    """
    resp = Mock(status_code=status_code)
    resp.json.return_value = payload
    return resp


def _emby_config(http_mock: Mock) -> EmbyBrowseConfig:
    """
    构造使用受控 HTTP 替身的 Emby 协议配置。
    """
    return EmbyBrowseConfig(
        host="http://emby.test/",
        api_key="test-key",
        user_id="user-1",
        server_type="emby",
        api_prefix="emby/",
        play_host="http://emby.test/",
        server_id="srv-1",
        request_factory=lambda: http_mock,
        play_url_builder=lambda item_id: f"http://emby.test/web/index.html#!/item?id={item_id}",
    )


@pytest.mark.parametrize("server_type,api_prefix", [("emby", "emby/"), ("jellyfin", "")])
def test_browse_names_covers_all_pages_with_matching_filters(server_type: str, api_prefix: str) -> None:
    """
    使用当前浏览账号读取全库名称，简繁和中英混排名按拼音定位。

    :param server_type: Emby 系协议实现
    :param api_prefix: 对应媒体服务器的请求路径前缀
    """
    http = Mock()
    cfg = EmbyBrowseConfig(
        host="http://media.test/", api_key="viewer", user_id="bound-1", server_type=server_type,
        api_prefix=api_prefix, request_factory=lambda: http,
    )
    rows = [
        {"Id": "007", "Name": "００７", "Type": "BoxSet"},
        {"Id": "ba", "Name": "《霸王别姬》", "Type": "BoxSet"},
        *({"Id": f"movie-{n}", "Name": f"Movie {n}", "Type": "BoxSet"} for n in range(198)),
        {"Id": "cq", "Name": "重慶森林", "Type": "BoxSet"},
        {"Id": "ca", "Name": "長安十二時辰", "Type": "BoxSet"},
        {"Id": "star", "Name": "星際迷航 Star Trek", "Type": "BoxSet"},
        {"Id": "translated", "Name": "Été", "Type": "BoxSet"},
    ]
    http.get_res.side_effect = [
        _mock_response({"Items": rows[:200], "TotalRecordCount": len(rows)}),
        _mock_response({"Items": rows[200:], "TotalRecordCount": len(rows)}),
    ]
    query = MediaServerBrowseIndexQuery(
        server="Home", library_id="collections", item_type="BoxSet",
        genre="科幻", played_filter="played", year=1999, keyword="片名",
    )
    read_cache = Mock(return_value={"cq": ("旧片名", "J"), "star": ("星際迷航 Star Trek", "X")})
    result = build_media_server_browse_index(emby_browse_names(cfg, query), read_cache)
    assert {row.letter: (row.offset, row.item_id) for row in result.entries} == {
        "#": (0, "007"), "B": (1, "ba"), "C": (200, "cq"),
        "E": (203, "translated"), "M": (2, "movie-0"), "X": (202, "star"),
    }
    assert read_cache.call_count == 2
    assert [call.args[1]["StartIndex"] for call in http.get_res.call_args_list] == [0, 200]
    for call in http.get_res.call_args_list:
        assert call.args[0] == f"http://media.test/{api_prefix}Users/bound-1/Items"
        params = call.args[1]
        assert params["EnableImages"] == params["EnableUserData"] == "false"
        assert params["IncludeItemTypes"] == "BoxSet"
        assert params["Genres"] == "科幻"
        assert params["Years"] == "1999"
        assert params["SearchTerm"] == "片名"
        assert params["Filters"] == "IsPlayed"
        assert params["SortBy"] == "SortName"
        assert "Fields" not in params


def test_browse_index_route_uses_current_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    全库索引复用海报 API 的当前用户绑定规则，刷新选项与筛选作为查询参数传入。

    :param monkeypatch: 替换业务链和账号凭据读取
    """
    chain = Mock()
    chain.browse_index.return_value = MediaServerBrowseIndex(entries=[
        {"letter": "C", "offset": 200, "item_id": "collection-1"},
    ])
    mock_cred = Mock(return_value=SimpleNamespace(
        invalid=False, token="synthetic", remote_username="viewer", remote_user_id="remote-user",
    ))
    monkeypatch.setattr(mediaserver, "MediaServerChain", lambda: chain)
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", mock_cred)
    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/api/v1/mediaserver")
    app.dependency_overrides[mediaserver.require_library] = lambda: TokenPayload(sub=3, username="local-viewer")
    with TestClient(app) as client:
        resp = client.get("/api/v1/mediaserver/browse/index", params={
            "server": "Home", "library_id": "collections", "item_type": "BoxSet", "refresh": "true",
        })
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "private, no-store"
        assert resp.json()["data"]["entries"] == [{"letter": "C", "offset": 200, "item_id": "collection-1"}]
        mock_cred.assert_called_once_with("local-viewer", "Home", include_invalid=True)
        chain.browse_index.assert_called_once_with(
            MediaServerBrowseIndexQuery(server="Home", library_id="collections", item_type="BoxSet", refresh=True),
            account=3, username="viewer", user_token="synthetic", remote_user_id="remote-user",
        )
        mock_cred.return_value.invalid = True
        assert client.get("/api/v1/mediaserver/browse/index", params={"server": "Home"}).status_code == 403
        assert chain.browse_index.call_count == 1


@pytest.fixture
def browse_index_chain(monkeypatch: pytest.MonkeyPatch) -> MediaServerChain:
    """
    配置媒体库索引的模块调用边界和可控同步缓存。
    """
    monkeypatch.setattr("app.chain.mediaserver.get_mediaserver_configs", lambda: [
        MediaServerConf(name="Index test", type="jellyfin", enabled=True),
    ])
    chain = object.__new__(MediaServerChain)
    monkeypatch.setattr(chain, "run_module", Mock())
    monkeypatch.setattr(chain, "media_server_repository", Mock(), raising=False)
    return chain


def test_large_browse_index_limits_query_parameters() -> None:
    """
    同一批输入跨多个 SQL 查询仍保留首次命中位置，不为缺少标题的条目查库。
    """
    names = [MediaServerBrowseName(i, str(i), "Alpha", "Movie") for i in range(1200)]
    names[499] = MediaServerBrowseName(499, "skip", "", "Movie")
    names[-1] = MediaServerBrowseName(1199, "last", "Beta", "Movie")
    read = Mock(return_value={})
    result = build_media_server_browse_index([names], read)
    assert [(entry.letter, entry.offset) for entry in result.entries] == [("A", 0), ("B", 1199)]
    assert [len(call.args[0]) for call in read.call_args_list] == [500, 500, 199]


def test_chain_browse_index_caches_only_the_current_binding_and_filters(
    browse_index_chain: MediaServerChain,
) -> None:
    """
    同一筛选和绑定复用索引，登录身份、绑定或筛选变化后重新读取授权名称。
    """
    chain = browse_index_chain
    module = chain.run_module
    module.return_value = [
        [MediaServerBrowseName(0, "one", "００７", "BoxSet")],
        [MediaServerBrowseName(207, "two", "重慶森林", "BoxSet")],
    ]
    read_initials = chain.media_server_repository.get_browse_initials
    read_initials.return_value = {"two": ("过期片名", "G")}
    query = MediaServerBrowseIndexQuery(server="Index test", library_id="boxes", genre="科幻", sort_order="desc")
    binding = {"username": "viewer", "user_token": "bound", "remote_user_id": "remote-user"}
    result = chain.browse_index(query, account=301, **binding)
    assert result is not None
    assert [(row.letter, row.offset, row.item_id) for row in result.entries] == [
        ("#", 0, "one"), ("C", 207, "two"),
    ]
    assert [call.args for call in read_initials.call_args_list] == [
        ("Index test", ["one"]), ("Index test", ["two"]),
    ]
    assert chain.browse_index(query, account=301, **binding) == result
    module.assert_called_once_with("mediaserver_browse_names", server="Index test", query=query, **binding)

    chain.browse_index(query, account=302, **binding)
    chain.browse_index(query, account=301, **(binding | {"user_token": "renewed-bound"}))
    chain.browse_index(query.model_copy(update={"genre": "剧情"}), account=301, **binding)
    refreshed = query.model_copy(update={"refresh": True})
    chain.browse_index(refreshed, account=301, **binding)
    assert module.call_count == 5
    assert chain.browse_index(query, account=301, **binding) == result
    assert chain.browse_index(query.model_copy(update={"server": "Unknown"}), account=301, **binding) is None
    assert module.call_count == 5


def test_chain_browse_index_passes_raw_offsets_to_legacy_adapter(browse_index_chain: MediaServerChain) -> None:
    """
    无名称投影的适配器沿用可见卡片的分页，优先用服务端原始起点。
    """
    chain = browse_index_chain
    module = chain.run_module
    module.side_effect = [
        None,
        MediaServerBrowsePage(items=[MediaServerBrowseItem(item_id="one", title="長安")],
                              has_more=True, next_start_index=24),
        MediaServerBrowsePage(items=[MediaServerBrowseItem(item_id="two", title="霸王别姬")], has_more=True),
        MediaServerBrowsePage(items=[MediaServerBrowseItem(item_id="three", title="星際迷航")]),
    ]
    chain.media_server_repository.get_browse_initials.return_value = {}
    query = MediaServerBrowseIndexQuery(server="Index test", library_id="fallback", year=1999)
    result = chain.browse_index(query, account=310, username="viewer", user_token="legacy", remote_user_id="remote")
    assert result is not None
    assert [(row.letter, row.offset) for row in result.entries] == [("B", 24), ("C", 0), ("X", 25)]
    page_calls = module.call_args_list[1:]
    assert [call.kwargs["start_index"] for call in page_calls] == [0, 24, 25]
    for call in page_calls:
        assert call.args == ("mediaserver_browse_items",)
        assert call.kwargs["sort_by"] == "name"
        assert call.kwargs["year"] == 1999
        assert call.kwargs["user_token"] == "legacy"
        assert call.kwargs["remote_user_id"] == "remote"


@pytest.mark.parametrize(("library_id", "failed_page"), [
    ("unavailable", None),
    ("stalled", MediaServerBrowsePage(has_more=True, next_start_index=0)),
])
def test_chain_browse_index_does_not_cache_failed_pagination(
    browse_index_chain: MediaServerChain, library_id: str, failed_page: MediaServerBrowsePage | None,
) -> None:
    """
    识别上游响应丢失或分页停滞，重试能重新生成索引。
    """
    chain = browse_index_chain
    module = chain.run_module
    module.side_effect = [None, failed_page, [[MediaServerBrowseName(0, "retry", "长安", "Movie")]]]
    chain.media_server_repository.get_browse_initials.return_value = {}
    query = MediaServerBrowseIndexQuery(server="Index test", library_id=library_id)
    with pytest.raises(MediaServerBrowseIndexUnavailable):
        chain.browse_index(query, account=320)
    result = chain.browse_index(query, account=320)
    assert result is not None
    assert [row.item_id for row in result.entries] == ["retry"]


@pytest.mark.parametrize("server_type,api_prefix", [("emby", "emby/"), ("jellyfin", ""), ("zspace", "emby/"), ("ugreen", "")])
@pytest.mark.parametrize(
    "item_type,user_data,expected",
    [
        ("Series", {"Played": False, "UnplayedItemCount": 8}, (False, 8)),
        ("Season", {"Played": True, "UnplayedItemCount": 3}, (True, 3)),
        ("Season", {"Played": True, "UnplayedItemCount": 0}, (True, 0)),
        ("Series", {}, (None, None)),
        ("Series", None, (None, None)),
        ("Series", {"Played": "false", "UnplayedItemCount": -1}, (None, None)),
        ("Series", {"UnplayedItemCount": True}, (None, None)),
        ("Series", {"UnplayedItemCount": "8"}, (None, None)),
        ("Series", {"UnplayedItemCount": 1.5}, (None, None)),
        ("Movie", {"Played": True, "UnplayedItemCount": 8}, (True, None)),
        ("Episode", {"Played": False, "UnplayedItemCount": 8}, (False, None)),
    ],
)
def test_emby_browse_watch_state(server_type, api_prefix, item_type, user_data, expected) -> None:
    """
    浏览响应保留当前条目的真实观看状态，非法值未知且不能用子条目总数补齐。

    :param server_type: 共用浏览映射的媒体服务器类型
    :param api_prefix: 对应服务的接口前缀
    :param item_type: 海报对应的条目范围
    :param user_data: 服务端原样提供的用户状态
    :param expected: 预期的看完标记与未看集数
    """
    http = Mock()
    cfg = EmbyBrowseConfig(
        host="http://media.test/", api_key="test-key", user_id="viewer-1",
        server_type=server_type, api_prefix=api_prefix, request_factory=lambda: http,
    )
    http.get_res.return_value = _mock_response({"Items": [{
        "Id": "item-1", "Name": "测试条目", "Type": item_type, "ChildCount": 99, "UserData": user_data,
    }]})

    page = emby_browse_items(cfg, library_id="tv")

    assert page is not None
    item = page.items[0]
    assert (item.played, item.unplayed_count) == expected
    assert item.model_dump()["unplayed_count"] == expected[1]
    assert http.get_res.call_count == 1
    url, params = http.get_res.call_args.args
    assert url == f"http://media.test/{api_prefix}Users/viewer-1/Items"
    assert params["EnableUserData"] == "true"


def test_emby_browse_refresh_keeps_user_and_season_scopes() -> None:
    """
    刷新重新读取同一用户的数字，季列表不借用整剧或其他用户的计数，查询失败不重放旧结果。
    """
    http = Mock()
    cfg = _emby_config(http)
    series = {"Id": "series-1", "Name": "测试剧集", "Type": "Series", "UserData": {"UnplayedItemCount": 8}}
    http.get_res.return_value = _mock_response({"Items": [series]})
    assert emby_browse_items(cfg).items[0].unplayed_count == 8
    http.get_res.return_value = _mock_response({"Items": [{**series, "UserData": {"UnplayedItemCount": 7}}]})
    assert emby_browse_items(cfg).items[0].unplayed_count == 7
    http.get_res.return_value = _mock_response({"Items": [{
        "Id": "season-1", "Name": "第 1 季", "Type": "Season", "UserData": {"UnplayedItemCount": 3},
    }]})
    assert emby_seasons(cfg, "series-1")[0].unplayed_count == 3
    assert http.get_res.call_args.args[1]["UserId"] == "user-1"
    assert http.get_res.call_args.args[1]["EnableUserData"] == "true"
    other_cfg = EmbyBrowseConfig(
        host=cfg.host, api_key=cfg.api_key, user_id="viewer-2", server_type="emby", request_factory=lambda: http,
    )
    http.get_res.return_value = _mock_response({"Items": [{**series, "UserData": {"UnplayedItemCount": 2}}]})
    assert emby_browse_items(other_cfg).items[0].unplayed_count == 2
    assert "/Users/viewer-2/Items" in http.get_res.call_args.args[0]
    http.get_res.return_value = _mock_response({}, status_code=403)
    assert emby_browse_items(cfg) is None


def test_emby_seasons_fallback_title_when_name_empty() -> None:
    """
    季条目 Name 为空（如绿联）时按 IndexNumber 兜底生成标题，避免季列表被过滤为空。
    """
    http = Mock()
    cfg = _emby_config(http)
    http.get_res.return_value = _mock_response({
        "Items": [
            {"Id": "season-1", "Name": "", "Type": "Season", "IndexNumber": 1, "SeriesName": "九门"},
            {"Id": "season-2", "Name": "第 2 季", "Type": "Season", "IndexNumber": 2},
        ]
    })

    seasons = emby_seasons(cfg, "series-1")

    assert seasons is not None
    assert len(seasons) == 2
    assert seasons[0].title == "第 1 季"
    assert seasons[0].season_number == 1
    assert seasons[1].title == "第 2 季"


def test_emby_browse_default_item_types_override_avoids_boxset() -> None:
    """
    未指定 item_type 时，使用配置的 default_item_types（不含 BoxSet），
    供绿联等不支持 BoxSet 的服务器避免浏览请求返回空。
    """
    http = Mock()
    cfg = _emby_config(http)
    cfg = EmbyBrowseConfig(
        host="http://emby.test/", api_key="test-key", user_id="user-1", server_type="ugreen",
        api_prefix="emby/", request_factory=lambda: http, default_item_types="Movie,Series,MusicAlbum",
    )
    http.get_res.return_value = _mock_response({"Items": [], "TotalRecordCount": 0})

    emby_browse_items(cfg, library_id="media-lib-2", limit=5)

    params = http.get_res.call_args.args[1]
    assert params["IncludeItemTypes"] == "Movie,Series,MusicAlbum"
    assert "BoxSet" not in params["IncludeItemTypes"]


def test_emby_browse_local_sort_fetches_all_and_pages() -> None:
    """
    local_sort 开启时拉取全部候选并在本地排序，再按分页偏移切片返回。
    """
    http = Mock()
    cfg = EmbyBrowseConfig(
        host="http://emby.test/", api_key="test-key", user_id="user-1", server_type="ugreen",
        api_prefix="emby/", request_factory=lambda: http, default_item_types="Movie,Series,MusicAlbum",
        local_sort=True,
    )
    http.get_res.return_value = _mock_response({
        "TotalRecordCount": 4,
        "Items": [
            {"Id": "b", "Name": "B", "Type": "Movie", "DateCreated": "2026-02-01T00:00:00Z"},
            {"Id": "a", "Name": "A", "Type": "Movie", "DateCreated": "2026-03-01T00:00:00Z"},
            {"Id": "d", "Name": "D", "Type": "Movie", "DateCreated": "2026-01-01T00:00:00Z"},
            {"Id": "c", "Name": "C", "Type": "Movie", "DateCreated": "2026-04-01T00:00:00Z"},
        ],
    })

    page = emby_browse_items(
        cfg, library_id="lib-1", sort_by="date_created", sort_order="desc", start_index=1, limit=2,
    )

    assert page is not None
    assert [item.item_id for item in page.items] == ["a", "b"]
    assert page.total_count == 4
    assert page.start_index == 1
    assert page.has_more is True
    assert page.next_start_index == 3
    params = http.get_res.call_args.args[1]
    assert "DateCreated" in params["Fields"]
    assert "SortName" in params["Fields"]


@pytest.mark.parametrize(
    "sort_by,sort_order,expected_ids",
    [
        ("date_created", "desc", ["c", "a", "b", "d"]),
        ("date_created", "asc", ["d", "b", "a", "c"]),
        ("name", "asc", ["a", "b", "c", "d"]),
        ("name", "desc", ["d", "c", "b", "a"]),
        ("rating", "desc", ["d", "a", "b", "c"]),
        ("rating", "asc", ["b", "a", "d", "c"]),
        ("premiere_date", "desc", ["c", "a", "b", "d"]),
        ("premiere_date", "asc", ["d", "b", "a", "c"]),
    ],
)
def test_emby_browse_local_sort_orders_by_field_and_direction(
    sort_by: str, sort_order: str, expected_ids: list[str],
) -> None:
    """
    本地排序按规范化排序键与方向返回顺序，缺失排序值的条目排在最后。
    """
    http = Mock()
    cfg = EmbyBrowseConfig(
        host="http://emby.test/", api_key="test-key", user_id="user-1", server_type="ugreen",
        api_prefix="emby/", request_factory=lambda: http, local_sort=True,
    )
    http.get_res.return_value = _mock_response({
        "TotalRecordCount": 4,
        "Items": [
            {"Id": "b", "Name": "B", "SortName": "b", "Type": "Movie", "DateCreated": "2026-02-01T00:00:00Z",
             "PremiereDate": "2026-02-01T00:00:00Z", "CommunityRating": 7.0},
            {"Id": "a", "Name": "A", "SortName": "a", "Type": "Movie", "DateCreated": "2026-03-01T00:00:00Z",
             "PremiereDate": "2026-03-01T00:00:00Z", "CommunityRating": 8.0},
            {"Id": "d", "Name": "D", "SortName": "d", "Type": "Movie", "DateCreated": "2026-01-01T00:00:00Z",
             "PremiereDate": "2026-01-01T00:00:00Z", "CommunityRating": 9.0},
            {"Id": "c", "Name": "C", "SortName": "c", "Type": "Movie",
             "DateCreated": "2026-04-01T00:00:00Z", "PremiereDate": "2026-04-01T00:00:00Z"},
        ],
    })

    page = emby_browse_items(cfg, library_id="lib-1", sort_by=sort_by, sort_order=sort_order, limit=10)

    assert page is not None
    assert [item.item_id for item in page.items] == expected_ids


def test_emby_browse_filters_detail_seasons_episodes_and_subtitles() -> None:
    """验证 Emby 系浏览、筛选、三层详情、音轨字幕提取、流地址和进度回传。"""
    http = Mock()
    cfg = _emby_config(http)

    # 1. Browse
    http.get_res.return_value = _mock_response(
        {
            "TotalRecordCount": 2,
            "Items": [
                {
                    "Id": "m-1",
                    "Name": "星际穿越",
                    "OriginalTitle": "Interstellar",
                    "Type": "Movie",
                    "ProductionYear": 2014,
                    "PremiereDate": "2014-11-07T00:00:00Z",
                    "CommunityRating": 8.7,
                    "RunTimeTicks": 101_400_000_000,
                    "ImageTags": {"Primary": "p1"},
                    "BackdropImageTags": ["b1"],
                    "UserData": {"Played": False, "PlaybackPositionTicks": 50_700_000_000},
                }
            ],
        }
    )
    page = emby_browse_items(
        cfg,
        library_id="lib-1",
        genre="科幻",
        year=2014,
        played_filter="unplayed",
        sort_by="rating",
        sort_order="desc",
        keyword="星际",
        start_index=0,
        limit=20,
    )
    assert page is not None
    assert page.total_count == 2
    assert page.has_more is True
    assert len(page.items) == 1
    assert page.items[0].item_id == "m-1"
    assert page.items[0].played_percentage == 50.0
    assert page.items[0].resume_position_ms == 5_070_000

    # 2. Filter options
    http.get_res.return_value = _mock_response({"Genres": ["科幻", "动作"], "Years": [2024, 2014]})
    filters = emby_filter_options(cfg, library_id="lib-1")
    assert filters.genres == ["科幻", "动作"]
    assert filters.years == [2024, 2014]
    assert "date_created" in filters.sort_options

    # 3. Item detail with multi-source & audio/subtitle streams
    http.get_res.return_value = _mock_response(
        {
            "Id": "ep-1",
            "Name": "第一集",
            "Type": "Episode",
            "SeriesId": "series-1",
            "SeriesName": "测试剧集",
            "SeasonId": "season-1",
            "SeasonName": "第 1 季",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
            "Overview": "分集简介",
            "Taglines": ["精彩开篇"],
            "Chapters": [{"StartPositionTicks": 0, "Name": "Opening"}, {"StartPositionTicks": 900000000, "Name": "正片"}],
            "Genres": ["剧情"],
            "Studios": [{"Name": "HBO"}],
            "People": [{"Id": "actor-1", "Name": "张三", "Role": "主角", "Type": "Actor", "PrimaryImageTag": "a1"}],
            "ProviderIds": {"Tmdb": "1399", "Imdb": "tt0944947"},
            "RunTimeTicks": 36_000_000_000,
            "ImageTags": {"Primary": "still-1"},
            "ParentBackdropItemId": "series-1",
            "ParentBackdropImageTags": ["sb-1"],
            "MediaSources": [
                {
                    "Id": "src-4k",
                    "Name": "4K HDR",
                    "Container": "mkv",
                    "Size": 4_000_000_000,
                    "Bitrate": 15_000_000,
                    "RunTimeTicks": 36_000_000_000,
                    "MediaStreams": [
                        {"Index": 0, "Type": "Video", "Codec": "hevc", "Width": 3840, "Height": 2160, "VideoRange": "HDR"},
                        {"Index": 1, "Type": "Audio", "Codec": "eac3", "Language": "eng", "DisplayTitle": "英语 EAC3 5.1", "Channels": 6, "ChannelLayout": "5.1", "IsDefault": True},
                        {"Index": 2, "Type": "Subtitle", "Codec": "ass", "Language": "chi", "DisplayTitle": "简体中文 (内嵌)", "IsExternal": False},
                        {"Index": 3, "Type": "Subtitle", "Codec": "subrip", "Language": "chi", "DisplayTitle": "简体中文 (外挂)", "IsExternal": True},
                    ],
                }
            ],
            "CommunityRating": 8.4,
            "CriticRating": 92,
        }
    )
    detail = emby_item_detail(cfg, "ep-1")
    assert detail is not None
    assert [(c.start_ms, c.title) for c in detail.chapters] == [(0, "Opening"), (90000, "正片")]
    assert detail.item_type == "Episode"
    assert detail.series_id == "series-1"
    assert detail.season_id == "season-1"
    assert detail.tmdb_id == "1399"
    assert detail.media_source == MediaSource.TMDB
    assert detail.critic_rating == 92.0
    assert [(r.source, r.value, r.scale) for r in detail.ratings] == [
        ("imdb", 8.4, "ten"),
        ("rottentomatoes", 92.0, "percent"),
    ]
    assert detail.can_play is True
    assert len(detail.media_sources) == 1
    streams = detail.media_sources[0].streams
    assert [s.type for s in streams] == ["video", "audio", "subtitle", "subtitle"]
    assert streams[2].subtitle_id is None
    assert streams[3].subtitle_id == "ms:src-4k:3.srt"

    # 4. Subtitle URL & Stream URL with explicit media_source_id
    sub_url = emby_subtitle_url(cfg, "ep-1", "ms:src-4k:3.srt")
    assert sub_url == "http://emby.test/emby/Videos/ep-1/src-4k/Subtitles/3/Stream.srt?api_key=test-key"
    assert emby_subtitle_url(cfg, "ep-1", "invalid.srt") is None

    stream_url = emby_stream_url(cfg, "ep-1", "Episode", media_source_id="src-4k")
    assert stream_url is not None
    assert "MediaSourceId=src-4k" in stream_url

    # 5. Seasons & Season Episodes
    http.get_res.return_value = _mock_response(
        {"Items": [{"Id": "season-2", "Name": "第 2 季", "Type": "Season", "IndexNumber": 2}, {"Id": "season-1", "Name": "第 1 季", "Type": "Season", "IndexNumber": 1}]}
    )
    seasons = emby_seasons(cfg, "series-1")
    assert seasons is not None
    assert [s.season_number for s in seasons] == [1, 2]

    http.get_res.return_value = _mock_response(
        {"Items": [{"Id": "ep-2", "Name": "第二集", "Type": "Episode", "ParentIndexNumber": 1, "IndexNumber": 2}]}
    )
    episodes = emby_season_episodes(cfg, "series-1", season_id="season-1")
    assert episodes is not None
    assert episodes[0].subtitle == "S01E02"

    # 6. Search including Movie
    http.get_res.return_value = _mock_response(
        {"Items": [{"Id": "m-1", "Name": "星际穿越", "Type": "Movie", "ProductionYear": 2014}]}
    )
    search_res = emby_search_library(cfg, "星际", [MediaType.MOVIE.value, MediaType.TV.value], 10)
    assert len(search_res) == 1
    assert search_res[0].type == MediaType.MOVIE.value

    # 7. Progress report (API Key 兜底 UserData 与用户令牌实时 Sessions 双模式)
    http.post_res.return_value = Mock(status_code=200)
    assert emby_report_progress(cfg, "ep-1", 120_000, media_source_id="src-4k", state="paused") is True
    assert http.post_res.call_args.kwargs["json"]["PlaybackPositionTicks"] == 1_200_000_000

    session_cfg = EmbyBrowseConfig(
        host=cfg.host,
        api_key="user-access-token",
        user_id=cfg.user_id,
        server_type=cfg.server_type,
        api_prefix=cfg.api_prefix,
        play_host=cfg.play_host,
        server_id=cfg.server_id,
        request_factory=lambda: http,
        is_user_token=True,
    )
    http.post_res.reset_mock()
    http.post_res.return_value = Mock(status_code=204)
    assert emby_report_progress(session_cfg, "ep-1", 120_000, media_source_id="src-4k", state="paused") is True
    assert http.post_res.call_args.kwargs["json"]["PositionTicks"] == 1_200_000_000

    # 8. Emby API Key 兜底：当 POST .../UserData 返回 404/405 时自动回退到 PlaystateService PlayingItems
    http.post_res.reset_mock()
    http.delete_res.reset_mock()
    http.post_res.side_effect = [Mock(status_code=405), Mock(status_code=204)]
    assert emby_report_progress(cfg, "ep-1", 180_000, media_source_id="src-4k", state="paused", is_paused=True) is True
    assert http.post_res.call_count == 2
    assert "/PlayingItems/ep-1/Progress" in http.post_res.call_args.kwargs["url"]
    assert http.post_res.call_args.kwargs["params"]["PositionTicks"] == 1_800_000_000
    assert http.post_res.call_args.kwargs["params"]["IsPaused"] == "true"

    http.post_res.side_effect = None
    http.post_res.return_value = Mock(status_code=404)
    http.delete_res.return_value = Mock(status_code=204)
    assert emby_report_progress(cfg, "ep-1", 240_000, media_source_id="src-4k", state="stopped") is True
    assert "/PlayingItems/ep-1" in http.delete_res.call_args.kwargs["url"]
    assert http.delete_res.call_args.kwargs["params"]["PositionTicks"] == 2_400_000_000


@pytest.mark.parametrize("server_type,api_prefix", [("emby", "emby/"), ("jellyfin", "")])
@pytest.mark.parametrize("item_type", ["Movie", "Episode"])
def test_emby_detail_expands_parts_without_mixing_media_versions(
    server_type: str, api_prefix: str, item_type: str,
) -> None:
    """
    分卷包含首段并遵循服务端顺序，后续 Video 条目不会混入多版本列表。

    :param server_type: Emby 或 Jellyfin
    :param api_prefix: 对应服务器的路由前缀
    :param item_type: 主条目为电影或单集
    """
    http = Mock()
    cfg = EmbyBrowseConfig(
        host="http://media.test/", api_key="bound-token", user_id="viewer-1",
        server_type=server_type, api_prefix=api_prefix, request_factory=lambda: http,
        include_api_key_param=False,
    )
    http.get_res.side_effect = [
        _mock_response({
            "Id": "part-1", "Name": "第一段", "Type": item_type, "PartCount": 3,
            "RunTimeTicks": 40_230_000, "Path": "/movies/cd1.mkv",
            "MediaSources": [{"Id": "part-1"}, {"Id": "alternate-version"}],
        }),
        _mock_response({"Items": [
            {"Id": "part-3", "Name": "服务端排序第一", "Type": "Video", "RunTimeTicks": 50_000_000,
             "Path": "/movies/cd3.mkv", "MediaSources": [{"Id": "source-3"}]},
            {"Id": "part-2", "Name": "服务端排序第二", "Type": "Video"},
        ]}),
    ]

    detail = emby_item_detail(cfg, "part-1")

    assert detail.part_count == 3
    assert [part.model_dump() for part in detail.parts] == [
        {"item_id": "part-1", "index": 1, "name": "第一段", "duration_ms": 4023,
         "path": "/movies/cd1.mkv", "media_source_id": "part-1"},
        {"item_id": "part-3", "index": 2, "name": "服务端排序第一", "duration_ms": 5000,
         "path": "/movies/cd3.mkv", "media_source_id": "source-3"},
        {"item_id": "part-2", "index": 3, "name": "服务端排序第二", "duration_ms": None,
         "path": None, "media_source_id": None},
    ]
    assert [source.id for source in detail.media_sources] == ["part-1", "alternate-version"]
    assert http.get_res.call_count == 2
    assert http.get_res.call_args.args == (
        f"http://media.test/{api_prefix}Videos/part-1/AdditionalParts", {"UserId": "viewer-1"},
    )


@pytest.mark.parametrize("part_count,expected", [(None, None), (1, 1), (0, None), (-1, None),
                                                   (True, None), ("2", None), (2.5, None)])
def test_emby_detail_only_fetches_parts_for_explicit_multipart_count(part_count: Any, expected: Any) -> None:
    """
    单文件、旧服务器及无效分卷数不增加远端查询，也不影响原有详情。

    :param part_count: 上游报告的分卷数
    :param expected: 归一后的分卷数
    """
    http = Mock()
    http.get_res.return_value = _mock_response({
        "Id": "movie", "Name": "电影", "Type": "Movie", "PartCount": part_count,
    })

    detail = emby_item_detail(_emby_config(http), "movie")

    assert detail.title == "电影"
    assert detail.part_count == expected
    assert detail.parts == []
    http.get_res.assert_called_once()


@pytest.mark.parametrize("result", [
    None, _mock_response({}, 404), _mock_response({}, 403), _mock_response({}, 500),
    _mock_response({"Items": []}), _mock_response([]), _mock_response({"Items": {}}),
    _mock_response({"Items": [None]}), _mock_response({"Items": [{"Name": "缺少标识"}]}),
    _mock_response({"Items": [{"Id": "movie"}]}), RuntimeError("synthetic timeout"),
])
def test_emby_detail_keeps_primary_item_when_additional_parts_are_unavailable(result: Any) -> None:
    """
    分卷接口不可用或无法构造有效队列时保留主条目详情及多版本信息。

    :param result: 分卷接口的失败或无效响应
    """
    http = Mock()
    http.get_res.side_effect = [
        _mock_response({"Id": "movie", "Name": "电影", "Type": "Movie", "PartCount": 2,
                        "MediaSources": [{"Id": "movie"}]}),
        result,
    ]

    detail = emby_item_detail(_emby_config(http), "movie")

    assert detail.title == "电影"
    assert detail.can_play is True
    assert detail.part_count == 2
    assert detail.parts == []
    assert [source.id for source in detail.media_sources] == ["movie"]


def test_emby_detail_uses_selected_version_item_for_its_own_parts() -> None:
    """
    用另一版本的媒体源标识重新查询详情时，首段和后续分卷均来自该版本。
    """
    http = Mock()
    http.get_res.side_effect = [
        _mock_response({"Id": "main", "Name": "默认版本", "Type": "Movie", "PartCount": 2,
                        "MediaSources": [{"Id": "main"}, {"Id": "alternate"}]}),
        _mock_response({"Items": [{"Id": "main-cd2", "Name": "默认版本第二段"}]}),
        _mock_response({"Id": "alternate", "Name": "另一版本", "Type": "Movie", "PartCount": 2,
                        "MediaSources": [{"Id": "alternate"}]}),
        _mock_response({"Items": [{"Id": "alternate-cd2", "Name": "另一版本第二段"}]}),
    ]
    cfg = _emby_config(http)
    main = emby_item_detail(cfg, "main")
    selected = emby_item_detail(cfg, main.media_sources[1].id)

    assert [part.item_id for part in main.parts] == ["main", "main-cd2"]
    assert [part.item_id for part in selected.parts] == ["alternate", "alternate-cd2"]
    assert http.get_res.call_args.args == (
        "http://emby.test/emby/Videos/alternate/AdditionalParts", {"UserId": "user-1", "api_key": "test-key"},
    )


@pytest.mark.parametrize("path,expected", [
    ("/movies/cd2.mkv", "/movies/cd2.mkv"),
    ("https://cdn.test/cd2.mkv", "https://cdn.test/cd2.mkv"),
    ("https://user:password@cdn.test/cd2.mkv", None),
    ("https://cdn.test/cd2.mkv?api_key=test-key", None),
    ("smb://user:password@media.test/cd2.mkv", None),
])
def test_emby_detail_parts_sanitize_remote_paths(path: str, expected: Any) -> None:
    """
    分卷保留可用路径，但不把媒体服务器密钥或远端账号密码返回客户端。

    :param path: 分段条目报告的路径
    :param expected: 允许返回客户端的路径
    """
    http = Mock()
    http.get_res.side_effect = [
        _mock_response({"Id": "movie", "Name": "电影", "Type": "Movie", "PartCount": 2}),
        _mock_response({"Items": [{"Id": "cd2", "Path": path}]}),
    ]

    detail = emby_item_detail(_emby_config(http), "movie")

    assert detail.parts[1].path == expected


def test_plex_browse_detail_seasons_episodes_and_progress() -> None:
    """
    验证 Plex 浏览、筛选、详情轨道解析、三层剧集、字幕流及进度回传。
    """
    audio_stream = SimpleNamespace(streamType=2, index=1, codec="ac3", languageCode="eng", displayTitle="English 5.1", channels=6, default=True)
    ext_sub_stream = SimpleNamespace(streamType=3, id=901, index=2, codec="srt", languageCode="zho", displayTitle="中文", key="/library/streams/901")
    part = SimpleNamespace(id=55, container="mkv", size=123456, duration=3600000, streams=[audio_stream, ext_sub_stream])
    media = SimpleNamespace(videoResolution="4k", container="mkv", bitrate=10000, duration=3600000, parts=[part])
    movie = SimpleNamespace(
        ratingKey=101,
        key="/library/metadata/101",
        type="movie",
        title="黑客帝国",
        originalTitle="The Matrix",
        year=1999,
        summary="经典科幻",
        rating=8.7,
        duration=3600000,
        viewOffset=600000,
        isPlayed=False,
        thumb="/library/metadata/101/thumb",
        art="/library/metadata/101/art",
        genres=[SimpleNamespace(tag="科幻")],
        roles=[SimpleNamespace(id=1, tag="基努·里维斯", role="Neo", thumb="/thumb/1")],
        directors=[SimpleNamespace(tag="沃卓斯基")],
        guids=[SimpleNamespace(id="tmdb://603"), SimpleNamespace(id="imdb://tt0133093")],
        ratings=[
            SimpleNamespace(image="imdb://image.rating", value=8.7),
            SimpleNamespace(image="rottentomatoes://image.rating.ripe", value=8.3),
            SimpleNamespace(image="themoviedb://image.rating", value=8.2),
        ],
        media=[media],
        chapters=[SimpleNamespace(start=0, title="片头"), SimpleNamespace(start=60000, title="正片")],
        reload=Mock(),
        updateTimeline=Mock(),
    )
    season_obj = SimpleNamespace(
        ratingKey=201, key="/library/metadata/201", type="season", title="第 1 季", index=1, parentRatingKey=200, parentTitle="测试剧", childCount=8
    )
    ep_obj = SimpleNamespace(
        ratingKey=202, key="/library/metadata/202", type="episode", title="试播集", index=1, parentIndex=1, parentRatingKey=201, grandparentRatingKey=200, grandparentTitle="测试剧"
    )
    season_obj.episodes = Mock(return_value=[ep_obj])
    show_obj = SimpleNamespace(seasons=Mock(return_value=[season_obj]), season=Mock(return_value=season_obj))

    section = SimpleNamespace(
        TYPE="movie",
        totalSize=1,
        search=Mock(return_value=[movie]),
        listFilterChoices=Mock(side_effect=lambda kind: [SimpleNamespace(title="科幻")] if kind == "genre" else [SimpleNamespace(title="1999")]),
    )
    plex = SimpleNamespace(
        library=SimpleNamespace(sectionByID=Mock(return_value=section), sections=Mock(return_value=[section])),
        fetchItem=Mock(side_effect=lambda key: movie if str(key) == "101" else (season_obj if str(key) == "201" else show_obj)),
    )

    page = plex_browse_items(plex, "http://plex.test", "tok", library_id="1", genre="科幻", year=1999)
    assert page is not None and len(page.items) == 1
    assert page.items[0].item_id == "101"

    filters = plex_filter_options(plex, library_id="1")
    assert filters.genres == ["科幻"] and filters.years == [1999]

    detail = plex_item_detail(plex, "http://plex.test", "tok", "101")
    assert [(c.start_ms, c.title, c.image_url) for c in detail.chapters] == [(0, "片头", None), (60000, "正片", None)]
    movie.reload.assert_called_once_with(includeChapters=1)
    assert detail is not None
    assert detail.part_count is None
    assert detail.parts == []
    assert detail.tmdb_id == "603"
    assert detail.critic_rating == 83.0
    assert [(r.source, r.value, r.scale) for r in detail.ratings] == [
        ("imdb", 8.7, "ten"),
        ("rottentomatoes", 83.0, "percent"),
        ("tmdb", 8.2, "ten"),
    ]
    assert detail.media_sources[0].streams[1].subtitle_id == "ms:plex:901.srt"
    assert plex_subtitle_url("http://plex.test", "tok", "ms:plex:901.srt") == "http://plex.test/library/streams/901?X-Plex-Token=tok"

    assert plex_seasons(plex, "http://plex.test", "tok", "200")[0].season_number == 1
    assert plex_season_episodes(plex, "http://plex.test", "tok", "200", season_id="201")[0].subtitle == "S01E01"
    assert plex_report_progress(plex, "101", 600000, state="paused") is True
    movie.updateTimeline.assert_called_once()


def test_chain_signs_browse_and_detail_images(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 MediaServerChain 对浏览、详情、演职员、季与分集图片统一签名。"""
    chain = object.__new__(MediaServerChain)
    monkeypatch.setattr(chain, "_sign_image_url", lambda url: f"signed:{url}" if url else url)
    detail = MediaServerItemDetail(
        item_id="1",
        title="演示",
        poster="http://img/p",
        backdrop="http://img/b",
        thumb="http://img/t",
        people=[MediaServerPerson(name="演员", image="http://img/a")],
    )
    page = MediaServerBrowsePage(
        items=[MediaServerBrowseItem(item_id="1", title="演示", poster="http://img/p")],
        total_count=1,
    )
    monkeypatch.setattr(chain, "run_module", Mock(side_effect=[page, detail]))

    signed_page = chain.browse_items(server="Emby")
    assert signed_page is not None
    assert signed_page.items[0].server == "Emby"
    assert signed_page.items[0].poster == "signed:http://img/p"

    signed_detail = chain.item_detail(server="Emby", item_id="1")
    assert signed_detail is not None
    assert signed_detail.backdrop == "signed:http://img/b"
    assert signed_detail.people[0].image == "signed:http://img/a"


def test_mediaserver_browse_detail_and_server_subtitle_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证浏览计数的 REST 序列化及 stream-info / stream-subtitle 对服务端外挂字幕的代理支持。

    :param monkeypatch: 隔离媒体业务链与远程流代理
    """
    chain = Mock()
    detail = MediaServerItemDetail(
        item_id="ep-1",
        server="Emby",
        item_type="Episode",
        title="第一集",
        resume_position_ms=30000,
        duration_ms=2400000,
        part_count=2,
        parts=[
            {"item_id": "ep-1", "index": 1, "name": "第一段", "media_source_id": "src-1"},
            {"item_id": "ep-1-cd2", "index": 2, "name": "第二段"},
        ],
        media_sources=[
            MediaServerMediaSource(
                id="src-1",
                name="1080P",
                streams=[
                    MediaServerMediaStream(
                        index=3,
                        type="subtitle",
                        language="chi",
                        display_title="简体中文",
                        is_external=True,
                        subtitle_id="ms:src-1:3.srt",
                    )
                ],
            )
        ],
    )
    chain.browse_items.return_value = MediaServerBrowsePage(
        items=[MediaServerBrowseItem(item_id="series-1", server="Emby", item_type="Series", title="测试剧集", unplayed_count=8)],
        total_count=1,
    )
    chain.filter_options.return_value = MediaServerFilterOptions(genres=["科幻"], years=[2025], sort_options=["date_created"])
    chain.item_detail.return_value = detail
    chain.seasons.return_value = [MediaServerBrowseItem(item_id="season-1", server="Emby", item_type="Season", title="第 1 季", season_number=1)]
    chain.season_episodes.return_value = [MediaServerBrowseItem(item_id="ep-1", server="Emby", item_type="Episode", title="第一集", season_number=1, episode_number=1)]
    chain.report_progress.return_value = True
    chain.find_item.return_value = ("Emby", MediaServerItem(item_id="ep-1", title="第一集", item_type="Episode"))
    chain.get_stream_url.return_value = "http://emby.local/emby/Videos/ep-1/stream?static=true"
    chain.get_subtitle_url.return_value = "http://emby.local/emby/Videos/ep-1/src-1/Subtitles/3/Stream.srt?api_key=k"

    monkeypatch.setattr(mediaserver, "MediaServerChain", lambda: chain)
    monkeypatch.setattr(mediaserver, "_configured_stream_hosts", lambda *_args, **_kwargs: {"emby.local"})
    monkeypatch.setattr(mediaserver, "_remote_stream_response", lambda url, _r, _h: SimpleNamespace(status_code=200, headers={}, body=url))

    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/api/v1/mediaserver")
    app.dependency_overrides[mediaserver.require_library] = lambda: TokenPayload(sub=1, username="admin")

    with TestClient(app) as client:
        browse = client.get("/api/v1/mediaserver/browse", params={"server": "Emby"}).json()["data"]
        assert browse["total_count"] == 1
        assert browse["items"][0]["unplayed_count"] == 8
        assert client.get("/api/v1/mediaserver/filters", params={"server": "Emby"}).json()["data"]["genres"] == ["科幻"]
        detail_data = client.get(
            "/api/v1/mediaserver/detail", params={"server": "Emby", "itemid": "ep-1"},
        ).json()["data"]
        assert detail_data["item_id"] == "ep-1"
        assert detail_data["part_count"] == 2
        assert [part["item_id"] for part in detail_data["parts"]] == ["ep-1", "ep-1-cd2"]
        assert [part["index"] for part in detail_data["parts"]] == [1, 2]
        assert [source["id"] for source in detail_data["media_sources"]] == ["src-1"]
        assert len(client.get("/api/v1/mediaserver/seasons", params={"server": "Emby", "itemid": "series-1"}).json()["data"]) == 1
        assert len(client.get("/api/v1/mediaserver/season-episodes", params={"server": "Emby", "itemid": "series-1", "season": 1}).json()["data"]) == 1
        assert client.post(
            "/api/v1/mediaserver/progress",
            json={"item_id": "ep-1", "server": "Emby", "position_ms": 45000, "state": "paused"},
        ).json()["success"] is True

        manifest = client.get(
            "/api/v1/mediaserver/stream-info",
            params={"itemid": "ep-1", "server": "Emby", "media_source_id": "src-1"},
        ).json()["data"]
        assert manifest["media_source_id"] == "src-1"
        assert manifest["resume_position_ms"] == 30000
        assert len(manifest["subtitles"]) == 1
        assert manifest["subtitles"][0]["subtitle_id"] == "ms:src-1:3.srt"


def test_emby_and_plex_boxset_collections() -> None:
    """验证 Emby 与 Plex 合集（BoxSet / Collection）列表浏览及按 parent_id 下钻合集子作品。"""
    captured_params: list[dict[str, Any]] = []

    def fake_get_res(_url: str, params: dict[str, Any]) -> Any:
        captured_params.append(dict(params))
        if params.get("ParentId") == "box-1":
            return _mock_response(
                {
                    "Items": [
                        {"Id": "m-1", "Name": "哈利·波特与魔法石", "Type": "Movie", "ProductionYear": 2001}
                    ],
                    "TotalRecordCount": 1,
                }
            )
        return _mock_response(
            {
                "Items": [
                    {"Id": "box-1", "Name": "哈利·波特合集", "Type": "BoxSet", "ChildCount": 8}
                ],
                "TotalRecordCount": 1,
            }
        )

    http = Mock()
    http.get_res.side_effect = fake_get_res
    cfg = _emby_config(http)

    boxset_page = emby_browse_items(
        cfg,
        library_id="lib-box",
        item_type="BoxSet",
    )
    assert boxset_page is not None and len(boxset_page.items) == 1
    assert boxset_page.items[0].item_type == "BoxSet"
    assert boxset_page.items[0].media_type == "合集"
    assert boxset_page.items[0].subtitle == "共 8 部"
    assert captured_params[0]["IncludeItemTypes"] == "BoxSet"

    children_page = emby_browse_items(
        cfg,
        parent_id="box-1",
    )
    assert children_page is not None and len(children_page.items) == 1
    assert children_page.items[0].item_id == "m-1"
    assert captured_params[1]["Recursive"] == "false"

    plex_movie = SimpleNamespace(
        ratingKey="501",
        type="movie",
        title="指环王：护戒使者",
        year=2001,
        thumb="/t/501",
    )
    plex_collection = SimpleNamespace(
        ratingKey="900",
        type="collection",
        title="指环王合集",
        childCount=3,
        thumb="/t/900",
        items=Mock(return_value=[plex_movie]),
    )
    plex = SimpleNamespace(
        fetchItem=Mock(return_value=plex_collection),
        library=SimpleNamespace(sections=Mock(return_value=[])),
    )
    plex_children = plex_browse_items(plex, "http://plex.test", "tok", parent_id="900")
    assert plex_children is not None and len(plex_children.items) == 1
    assert plex_children.items[0].item_id == "501"


def test_vyo_browse_detail_seasons_episodes_and_search() -> None:
    """
    验证 Vyo 媒体服务器浏览、筛选、详情、季集展开与库内搜索转换行为。
    """
    from app.modules.vyo.vyo import Vyo
    from app.schemas.types import MediaType

    vyo = Vyo.__new__(Vyo)
    vyo._host = "http://vyo.test"
    vyo._apikey = "secret"
    fake_api = SimpleNamespace(
        is_configured=Mock(return_value=True),
        image_url=lambda item_id, kind: f"http://vyo.test/img/{item_id}/{kind}",
        play_url=lambda item_id: f"http://vyo.test/play/{item_id}",
        request=Mock(),
    )
    vyo._api = fake_api

    movie_row = {
        "id": "v-1",
        "title": "沙丘",
        "kind": "Movie",
        "year": 2021,
        "has_backdrop": True,
        "duration_ticks": 9_300_000_000,
        "user_data": {"played": False, "position_ticks": 3_000_000_000},
        "tmdb_id": 438631,
        "parent_id": "lib-1",
        "metadata_info": {
            "original_title": "Dune",
            "overview": "沙漠星球史诗",
            "rating": 8.0,
            "genres": ["科幻"],
            "external_ids": {"imdb_id": "tt1160419", "tvdb_id": "999"},
        },
        "sources": [{"id": "src-1", "path": "/media/dune.mkv", "size": 1024}],
    }
    season_row = {"id": "vs-1", "title": "第 1 季", "kind": "Season", "season": 1}
    episode_row = {
        "id": "ve-1",
        "title": "第 1 集",
        "kind": "Episode",
        "season": 1,
        "episode": 1,
        "series_id": "v-show",
        "series_name": "测试剧",
        "season_id": "vs-1",
    }

    def fake_request(path: str, **_kwargs: Any) -> Any:
        """
        按接口路径返回模拟的 Vyo 响应。
        """
        if path == "/items/v-1":
            return SimpleNamespace(success=True, data=movie_row)
        return SimpleNamespace(success=False, data=None)

    fake_api.request.side_effect = fake_request

    vyo._Vyo__query_items = Mock(
        side_effect=[
            {"items": [movie_row], "total": 2},
            {"items": [season_row]},
            {"items": [episode_row]},
        ]
    )
    vyo._Vyo__find_season_id = Mock(return_value="vs-1")
    vyo._Vyo__search_rows = Mock(return_value=[movie_row])
    vyo._Vyo__format_item_info = Mock(
        return_value=SimpleNamespace(item_id="v-1", title="沙丘", year=2021, item_type="Movie")
    )
    vyo.get_play_url = Mock(return_value="http://vyo.test/play/v-1")

    page = vyo.browse_items(library_id="lib-1", item_type="movie", sort_by="rating", limit=10)
    assert page is not None and page.has_more is True and page.items[0].title == "沙丘"

    opts = vyo.get_filter_options(library_id="lib-1")
    assert "Movie" in opts.item_types

    detail = vyo.get_item_detail("v-1")
    assert detail is not None and detail.can_play is True and detail.tmdb_id == "438631"
    assert len(detail.media_sources) == 1 and detail.media_sources[0].name == "dune.mkv"

    seasons = vyo.get_seasons("v-show")
    assert seasons is not None and seasons[0].season_number == 1

    episodes = vyo.get_season_episodes("v-show", season=1)
    assert episodes is not None and episodes[0].subtitle == "S01E01"

    search_results = vyo.search_library("沙丘", [MediaType.MOVIE.value, MediaType.TV.value], 5)
    assert len(search_results) == 1 and search_results[0].item_id == "v-1"


def test_module_wrappers_chain_and_webhook_schema_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证 Navidrome、Plex、TrimeMedia 模块封装、MediaServerChain 调度及 WebhookEventInfo 身份迁移。
    """
    from app.modules.navidrome import NavidromeModule
    from app.modules.plex import PlexModule
    from app.modules.plex.plex import Plex
    from app.modules.trimemedia.module import TrimeMediaModule
    from app.schemas.mediaserver import MediaServerPlayItem, WebhookEventInfo
    from app.schemas.types import MediaSource, MediaType

    # NavidromeModule 浏览、筛选项、详情、曲目与定向搜索
    nav_item = MediaServerBrowseItem(item_id="al-1", title="专辑A", item_type="MusicAlbum")
    nav_page = MediaServerBrowsePage(items=[nav_item], total_count=1, start_index=0, limit=10, has_more=False)
    nav_detail = MediaServerItemDetail(item_id="al-1", title="专辑A", item_type="MusicAlbum")
    nav_play = MediaServerPlayItem(id="tr-1", item_id="tr-1", title="歌曲A", type=MediaType.MUSIC.value)
    nav_service = SimpleNamespace(
        browse_items=Mock(return_value=nav_page),
        get_filter_options=Mock(return_value=MediaServerFilterOptions(genres=["Pop"])),
        get_item_detail=Mock(return_value=nav_detail),
        get_season_episodes=Mock(return_value=[nav_item]),
        search_library=Mock(return_value=[nav_play]),
    )
    nav_mod = NavidromeModule()
    monkeypatch.setattr(nav_mod, "get_instance", lambda name=None: nav_service if name == "nav" else None)
    monkeypatch.setattr(nav_mod, "get_instances", lambda: {"nav": nav_service})

    assert nav_mod.mediaserver_browse_items("missing") is None
    assert nav_mod.mediaserver_browse_items("nav").items[0].server == "nav"
    assert nav_mod.mediaserver_filter_options("nav").genres == ["Pop"]
    assert nav_mod.mediaserver_item_detail("missing", "al-1") is None
    assert nav_mod.mediaserver_item_detail("nav", "al-1").server == "nav"
    assert nav_mod.mediaserver_season_episodes("missing", "al-1") is None
    assert nav_mod.mediaserver_season_episodes("nav", "al-1")[0].server == "nav"
    assert nav_mod.mediaserver_search("歌", [MediaType.MOVIE.value], 5) == []
    assert nav_mod.mediaserver_search("歌", [MediaType.MUSIC.value], 5, server="nav", library_id="1")[0].server == "nav"

    # PlexModule / Plex 按库搜索、流媒体源透传与音乐轨道搜索
    plex_play = MediaServerPlayItem(id="10", item_id="10", title="电影A", type=MediaType.MOVIE.value)
    plex_service = SimpleNamespace(
        search_library_items=Mock(return_value=[plex_play]),
        get_stream_url=Mock(return_value="http://plex.test/part/1"),
    )
    plex_mod = PlexModule()
    monkeypatch.setattr(plex_mod, "get_instance", lambda name=None: plex_service if name == "plex" else None)
    monkeypatch.setattr(plex_mod, "get_instances", lambda: {"plex": plex_service})
    assert plex_mod.mediaserver_search("电", [MediaType.MOVIE.value], 5, server="plex", library_id="2")[0].server == "plex"
    assert plex_mod.mediaserver_stream_url("plex", "10", "series") is None
    assert plex_mod.mediaserver_stream_url("plex", "10", "movie", media_source_id="p1") == "http://plex.test/part/1"

    plex_client = Plex.__new__(Plex)
    plex_client._host = "http://plex.test"
    plex_client._token = "tok"
    track_obj = SimpleNamespace(
        type="track",
        ratingKey="t-1",
        title="曲目一",
        grandparentTitle="歌手",
        parentTitle="专辑",
        thumbUrl="/thumb/1",
        year=2022,
    )
    music_lib = SimpleNamespace(type="artist")
    plex_client._plex = SimpleNamespace(
        library=SimpleNamespace(
            sectionByID=Mock(return_value=SimpleNamespace(search=Mock(return_value=[]))),
            sections=Mock(return_value=[music_lib]),
        )
    )
    plex_client._disable_auto_reload = Mock()
    plex_client._search_music_library = Mock(return_value=[track_obj])
    music_found = plex_client.search_library_items("曲", [MediaType.MOVIE.value, MediaType.MUSIC.value], 5, library_id="2")
    assert len(music_found) == 1 and "X-Plex-Token=tok" in (music_found[0].image or "")

    # TrimeMediaModule 定向实例搜索
    trime_service = SimpleNamespace(search_library=Mock(return_value=[plex_play]))
    trime_mod = TrimeMediaModule()
    monkeypatch.setattr(trime_mod, "get_instance", lambda name=None: trime_service if name == "fn" else None)
    monkeypatch.setattr(trime_mod, "get_instances", lambda: {"fn": trime_service})
    assert trime_mod.mediaserver_search("电", [MediaType.MOVIE.value], 5, server="fn", library_id="3")[0].server == "fn"

    # MediaServerChain 新增调度与 WebhookEventInfo 兼容身份验证
    chain = MediaServerChain()
    called: list[str] = []

    def fake_run_module(method: str, **_kwargs: Any) -> Any:
        """
        记录被调度的模块方法名并返回对应最小结果。
        """
        called.append(method)
        if method == "mediaserver_report_progress":
            return True
        if method == "mediaserver_subtitle_url":
            return "http://emby.test/sub.vtt"
        return []

    monkeypatch.setattr(chain, "run_module", fake_run_module)
    assert chain.browse_items(server="emby") == []
    assert chain.filter_options(server="emby") == []
    assert chain.item_detail(server="emby", item_id="1") == []
    assert chain.seasons(server="emby", item_id="1") == []
    assert chain.season_episodes(server="emby", item_id="1") == []
    assert chain.report_progress(server="emby", item_id="1", position_ms=1000) is True
    assert chain.get_subtitle_url(server="emby", item_id="1", subtitle_id="ms:1") == "http://emby.test/sub.vtt"
    assert "mediaserver_browse_items" in called and "mediaserver_subtitle_url" in called

    legacy_evt = WebhookEventInfo.model_validate({"tmdb_id": 12345})
    assert legacy_evt.media_source == MediaSource.TMDB and legacy_evt.tmdb_id == "12345"
    legacy_evt.tmdb_id = 67890
    assert legacy_evt.media_id == "67890"
    legacy_evt.tmdb_id = None
    assert legacy_evt.media_source is None and legacy_evt.tmdb_id is None
    with pytest.raises(ValueError):
        WebhookEventInfo.model_validate({"media_source": MediaSource.TMDB})
    with pytest.raises(ValueError):
        WebhookEventInfo.model_validate({"media_source": MediaSource.TMDB, "media_id": "0"})


def test_mediaserver_browse_endpoints_error_and_subtitle_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证媒体服务器浏览、详情、季集与服务端字幕代理接口的异常状态码处理。
    """
    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/mediaserver")
    app.dependency_overrides[mediaserver.require_library] = lambda: SimpleNamespace(sub="1", username="alice")
    client = TestClient(app)

    monkeypatch.setattr(MediaServerChain, "browse_items", lambda self, **kwargs: None)
    monkeypatch.setattr(MediaServerChain, "item_detail", lambda self, **kwargs: None)
    monkeypatch.setattr(MediaServerChain, "seasons", lambda self, **kwargs: None)
    monkeypatch.setattr(MediaServerChain, "season_episodes", lambda self, **kwargs: None)
    monkeypatch.setattr(MediaServerChain, "get_subtitle_url", lambda self, **kwargs: None)
    monkeypatch.setattr(
        mediaserver,
        "_resolve_stream_item",
        lambda itemid, user_id, server=None: ("emby", SimpleNamespace(item_id=itemid), None),
    )

    assert client.get("/mediaserver/browse", params={"server": "emby"}).status_code == 502
    assert client.get("/mediaserver/detail", params={"itemid": "missing", "server": "emby"}).status_code == 404
    assert client.get("/mediaserver/seasons", params={"itemid": "s1", "server": "emby"}).status_code == 502
    assert client.get("/mediaserver/season-episodes", params={"itemid": "s1", "server": "emby"}).status_code == 502
    assert client.get(
        "/mediaserver/stream-subtitle",
        params={"itemid": "m1", "subtitle_id": "ms:1", "server": "emby"},
    ).status_code == 404
    assert client.get(
        "/mediaserver/stream-subtitle",
        params={"itemid": "m1", "subtitle_id": "local.srt", "server": "emby"},
    ).status_code == 404

    # 覆盖服务端托管字幕代理成功路径、省略 server 的详情遍历与无配置播放返回
    from fastapi.responses import StreamingResponse

    monkeypatch.setattr(
        MediaServerChain,
        "get_subtitle_url",
        lambda self, **kwargs: "http://emby.test/sub.vtt",
    )
    monkeypatch.setattr(mediaserver, "_configured_stream_hosts", lambda *_a, **_kw: {"emby.test"})
    monkeypatch.setattr(mediaserver, "_validate_stream_url", lambda url, **_kw: url)
    monkeypatch.setattr(
        mediaserver,
        "_remote_stream_response",
        lambda *_a, **_kw: StreamingResponse(iter([b"WEBVTT"]), media_type="text/vtt"),
    )
    sub_resp = client.get(
        "/mediaserver/stream-subtitle",
        params={"itemid": "m1", "subtitle_id": "ms:1", "server": "emby"},
    )
    assert sub_resp.status_code == 200 and sub_resp.text == "WEBVTT"

    monkeypatch.setattr(mediaserver, "get_mediaserver_configs", lambda: [])
    play_empty = client.get("/mediaserver/play/m1")
    assert play_empty.status_code == 200 and play_empty.json()["success"] is False

    monkeypatch.setattr(
        mediaserver,
        "get_mediaserver_configs",
        lambda: [SimpleNamespace(name=""), SimpleNamespace(name="emby")],
    )
    monkeypatch.setattr(
        MediaServerChain,
        "iteminfo",
        lambda self, **kwargs: SimpleNamespace(item_id="m1", server_id="s1", server="emby"),
    )
    monkeypatch.setattr(MediaServerChain, "get_play_url", lambda self, **kwargs: "http://emby.test/web/m1")
    play_ok = client.get("/mediaserver/play/m1")
    assert play_ok.status_code == 200 and play_ok.json()["data"]["url"] == "http://emby.test/web/m1"

    monkeypatch.setattr(MediaServerChain, "get_play_url", lambda self, **kwargs: None)
    play_miss = client.get("/mediaserver/play/m1")
    assert play_miss.status_code == 200 and play_miss.json()["success"] is False

    monkeypatch.setattr(
        MediaServerChain,
        "item_detail",
        lambda self, **kwargs: MediaServerItemDetail(item_id="m1", title="详情", item_type="Movie"),
    )
    detail_auto = client.get("/mediaserver/detail", params={"itemid": "m1"})
    assert detail_auto.status_code == 200 and detail_auto.json()["data"]["item_id"] == "m1"


def test_chapters_normalize_untrusted_times_without_fabricating_sections() -> None:
    """
    章节时间按毫秒去重排序，拒绝布尔值、非有限数、负数与超出当前版本的时间。
    """
    entries = [(900000000, "正片"), (0, ""), (0, "Opening"), (True, "错误"),
               (-10000, "错误"), (float("inf"), "错误"), (float("nan"), "错误"),
               (36000000000, "片尾外"), ("50000", "错误")]
    chapters = MediaServerChapter.from_entries(entries, units_per_ms=10000, duration_ms=3600000)
    assert [(c.start_ms, c.title) for c in chapters] == [(0, "Opening"), (90000, "正片")]
    assert MediaServerChapter.from_entries([]) == []


@pytest.mark.parametrize("server_type,prefix", [("emby", "emby/"), ("jellyfin", "")])
@pytest.mark.parametrize("played", [True, False])
def test_explicit_played_uses_bound_identity_and_correct_http_verb(monkeypatch, server_type, prefix, played):
    """
    标记和取消必须使用同一绑定身份及对应 HTTP 动词，不能伪造会话进度。

    :param monkeypatch: 受控替身管理器
    :param server_type: 媒体服务器协议
    :param prefix: 对应协议的 API 前缀
    :param played: 目标已播放状态
    """
    from app.modules._base import embybrowse

    http = Mock()
    identity = _mock_response({"Id": "bound-user"})
    receipt = _mock_response(None, 204)
    http.get_res.return_value = identity
    http.post_res.return_value = receipt
    http.delete_res.return_value = receipt
    factory = Mock(return_value=http)
    monkeypatch.setattr(embybrowse, "RequestUtils", factory)

    assert emby_set_played(
        "http://media.test/", "episode-1", played=played,
        user_token="bound-token", username="remote-user", server_type=server_type,
    ) is True
    assert "bound-token" in factory.call_args.kwargs["headers"]["Authorization"]
    http.get_res.assert_called_once_with("http://media.test/Users/Me", params={"api_key": "bound-token"})
    writer = http.post_res if played else http.delete_res
    other = http.delete_res if played else http.post_res
    writer.assert_called_once_with(
        f"http://media.test/{prefix}Users/bound-user/PlayedItems/episode-1",
        params={"api_key": "bound-token"}, allow_redirects=False,
    )
    other.assert_not_called()
    identity.close.assert_called_once()
    receipt.close.assert_called_once()


@pytest.mark.parametrize("status", [401, 403, 500])
def test_explicit_played_identity_failure_never_writes(monkeypatch, status):
    """
    无法确认绑定用户时停止写入，不能使用配置账号补全身份。

    :param monkeypatch: 受控替身管理器
    :param status: 身份接口失败码
    """
    from app.modules._base import embybrowse

    http = Mock()
    http.get_res.return_value = _mock_response({}, status)
    monkeypatch.setattr(embybrowse, "RequestUtils", Mock(return_value=http))
    assert emby_set_played("http://media.test/", "ep", played=True, user_token="bound") is False
    http.post_res.assert_not_called()
    http.delete_res.assert_not_called()


@pytest.mark.parametrize("played", [True, False])
@pytest.mark.parametrize("status", [200, 204, 401, 403, 500])
def test_explicit_plex_played_receipt_and_personal_token(monkeypatch, played, status):
    """
    Plex 标记与取消使用个人令牌，并保留服务器拒绝写入的结果。

    :param monkeypatch: 受控替身管理器
    :param played: 目标已播放状态
    :param status: Plex 写入回执状态码
    """
    from app.modules._base import plexbrowse

    http = Mock()
    receipt = _mock_response(None, status)
    http.get_res.return_value = receipt
    factory = Mock(return_value=http)
    monkeypatch.setattr(plexbrowse, "RequestUtils", factory)
    assert plex_set_played("http://plex.test/", "personal-token", "42", played=played) is (status in {200, 204})
    factory.assert_called_once_with(headers={"X-Plex-Token": "personal-token"}, timeout=15)
    action = "scrobble" if played else "unscrobble"
    http.get_res.assert_called_once_with(
        f"http://plex.test/:/{action}",
        params={"identifier": "com.plexapp.plugins.library", "key": "42"}, allow_redirects=False,
    )
    receipt.close.assert_called_once()


@pytest.mark.parametrize("played", [True, False])
@pytest.mark.parametrize("bound,confirmed,expected_status", [(True, True, 200), (True, False, 502), (False, True, 403)])
def test_played_endpoint_requires_current_binding_and_confirmed_write(monkeypatch, played, bound, confirmed, expected_status):
    """
    端点只接受当前用户绑定凭据，取消已播放的 False 数据仍是成功回执。

    :param monkeypatch: 受控替身管理器
    :param played: 目标已播放状态
    :param bound: 当前用户是否有有效绑定
    :param confirmed: 媒体服务器是否确认写入
    :param expected_status: HTTP 预期状态码
    """
    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/mediaserver")
    app.dependency_overrides[mediaserver.require_library] = lambda: SimpleNamespace(username="local-user")
    binding = SimpleNamespace(token="bound-token", remote_username="remote-user") if bound else None
    lookup = Mock(return_value=binding)
    setter = Mock(return_value=confirmed)
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", lookup)
    monkeypatch.setattr(MediaServerChain, "set_played", setter)

    response = TestClient(app).post("/mediaserver/played", json={"server": "home", "item_id": "ep", "played": played})

    assert response.status_code == expected_status
    lookup.assert_called_once_with("local-user", "home")
    if bound:
        setter.assert_called_once_with("home", "ep", played=played, user_token="bound-token", username="remote-user")
    else:
        setter.assert_not_called()
    if expected_status == 200:
        assert response.json()["success"] is True
        assert response.json()["data"] is played


@pytest.mark.parametrize("patch", [{"played": "false"}, {"played": 1}, {"server": " "}, {"item_id": ""}, {"item_id": ".."}, {"item_id": "../../Users"}, {"user_token": "injected"}])
def test_played_request_rejects_ambiguous_or_injected_identity(patch):
    """
    写请求拒绝含糊布尔值、空标识及客户端注入的凭据。

    :param patch: 非法请求字段
    """
    from pydantic import ValidationError

    from app.schemas.mediaserver import MediaServerPlayedRequest

    with pytest.raises(ValidationError):
        MediaServerPlayedRequest.model_validate({"server": "home", "item_id": "ep", "played": False, **patch})


@pytest.mark.parametrize("client_type", ["emby", "jellyfin"])
@pytest.mark.parametrize("identity_status", [200, 401])
def test_bound_browse_configuration_never_uses_admin_identity(monkeypatch, client_type, identity_status):
    """
    浏览使用绑定令牌确认用户，认证失败不能改用配置账号或管理员。

    :param monkeypatch: 受控替身管理器
    :param client_type: Emby 或 Jellyfin 客户端
    :param identity_status: 绑定身份查询结果
    """
    from importlib import import_module

    module = import_module(f"app.modules.{client_type}.{client_type}")
    client = getattr(module, "Emby" if client_type == "emby" else "Jellyfin").__new__(
        getattr(module, "Emby" if client_type == "emby" else "Jellyfin")
    )
    client._host = "http://media.test/"
    client._apikey = "admin-token"
    client._playhost = None
    client.user = "admin"
    client.get_user = Mock(side_effect=AssertionError("不能借用管理员"))
    http = Mock()
    http.get_res.return_value = _mock_response({"Id": "bound-user"}, identity_status)
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=http))

    cfg = client._browse_config("remote-user", user_token="bound-token")

    if identity_status == 200:
        assert cfg.user_id == "bound-user"
        assert cfg.api_key == "bound-token"
        assert cfg.request_factory() is http
    else:
        assert cfg is None
    client.get_user.assert_not_called()


@pytest.mark.parametrize("invalid", [True, False])
def test_browse_options_preserve_bound_identity_or_refuse_invalid_binding(monkeypatch, invalid):
    """
    浏览身份沿用服务端绑定记录，失效绑定不得退回本地同名用户。

    :param monkeypatch: 受控替身管理器
    :param invalid: 绑定是否已失效
    """
    from fastapi import HTTPException

    binding = SimpleNamespace(invalid=invalid, token="personal-token", remote_username="remote-user")
    lookup = Mock(return_value=binding)
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", lookup)
    if invalid:
        with pytest.raises(HTTPException) as caught:
            mediaserver._browse_user_options("local-user", "home")
        assert caught.value.status_code == 403
    else:
        assert mediaserver._browse_user_options("local-user", "home") == {
            "username": "remote-user", "user_token": "personal-token",
        }
    lookup.assert_called_once_with("local-user", "home", include_invalid=True)


def test_plex_bound_browse_failure_does_not_reuse_admin_client(monkeypatch):
    """
    Plex 绑定账号认证失败时不使用已有管理员 SDK 客户端。

    :param monkeypatch: 受控替身管理器
    """
    from app.modules.plex import plex

    client = plex.Plex.__new__(plex.Plex)
    client._host = "http://plex.test/"
    client._timeout = 10
    client._plex = Mock()
    factory = Mock(side_effect=RuntimeError("synthetic rejected"))
    monkeypatch.setattr(plex, "PlexServer", factory)
    assert client._browse_client("bound-token") is None
    factory.assert_called_once_with("http://plex.test/", "bound-token", timeout=10)
    assert client._browse_client(None) is client._plex


@pytest.mark.parametrize("confirmed", [True, False, None])
def test_chain_played_requires_explicit_module_confirmation(monkeypatch, confirmed):
    """
    写入链只把模块的明确 True 视作确认，保持目标状态与成功回执相互独立。

    :param monkeypatch: 受控替身管理器
    :param confirmed: 模块回执
    """
    chain = object.__new__(MediaServerChain)
    dispatch = Mock(return_value=confirmed)
    monkeypatch.setattr(chain, "run_module", dispatch)
    assert chain.set_played("Home", "ep-1", played=False, user_token="bound", username="remote") is (confirmed is True)
    dispatch.assert_called_once_with(
        "mediaserver_set_played", server="Home", item_id="ep-1", played=False,
        user_token="bound", username="remote",
    )


@pytest.mark.parametrize("user_token", [None, "bound-token"])
@pytest.mark.parametrize("method,operation,item_args", [
    ("browse_items", "mediaserver_browse_items", {}),
    ("filter_options", "mediaserver_filter_options", {}),
    ("item_detail", "mediaserver_item_detail", {"item_id": "ep-1"}),
    ("seasons", "mediaserver_seasons", {"item_id": "series-1"}),
    ("season_episodes", "mediaserver_season_episodes", {"item_id": "series-1"}),
])
def test_chain_queries_forward_bound_identity_without_changing_legacy_calls(monkeypatch, user_token, method, operation, item_args):
    """
    五类查询把绑定身份完整交给模块；未绑定时保留旧调用协议且不添加空令牌。

    :param monkeypatch: 受控替身管理器
    :param user_token: 可选个人绑定令牌
    :param method: 查询链方法
    :param operation: 对应模块操作
    :param item_args: 查询条目标识
    """
    chain = object.__new__(MediaServerChain)
    dispatch = Mock(return_value=None)
    monkeypatch.setattr(chain, "run_module", dispatch)
    assert getattr(chain, method)(server="Home", username="remote", user_token=user_token, **item_args) is None
    assert dispatch.call_count == 1
    assert dispatch.call_args.args == (operation,)
    assert dispatch.call_args.kwargs["username"] == "remote"
    assert dispatch.call_args.kwargs["server"] == "Home"
    if user_token:
        assert dispatch.call_args.kwargs["user_token"] == user_token
    else:
        assert "user_token" not in dispatch.call_args.kwargs


@pytest.mark.parametrize("host,token,item_id", [("", "bound", "42"), ("http://plex.test", "", "42"), ("http://plex.test", "bound", "")])
def test_plex_played_rejects_missing_identity_before_transport(monkeypatch, host, token, item_id):
    """
    Plex 写入缺少服务、个人令牌或条目标识时不发起网络请求。

    :param monkeypatch: 受控替身管理器
    :param host: 配置服务器地址
    :param token: 个人令牌
    :param item_id: 条目标识
    """
    from app.modules._base import plexbrowse

    factory = Mock()
    monkeypatch.setattr(plexbrowse, "RequestUtils", factory)
    assert plex_set_played(host, token, item_id, played=True) is False
    factory.assert_not_called()


@pytest.mark.parametrize("raises", [False, True])
def test_plex_played_transport_failure_has_no_success_receipt(monkeypatch, raises):
    """
    网络异常及空响应均保留失败，不能把无回执操作当作已播放成功。

    :param monkeypatch: 受控替身管理器
    :param raises: 传输是否抛出异常
    """
    from app.modules._base import plexbrowse

    http = Mock()
    http.get_res = Mock(side_effect=RuntimeError("synthetic failure")) if raises else Mock(return_value=None)
    monkeypatch.setattr(plexbrowse, "RequestUtils", Mock(return_value=http))
    assert plex_set_played("http://plex.test", "bound", "42", played=False) is False


def test_chapters_keep_image_index_internal_only():
    """
    上游带章节图的章节保留图片索引，但索引不进入对外序列化结果。
    """
    from app.modules._base.embybrowse import _parse_chapters

    chapters = _parse_chapters(
        [
            {"StartPositionTicks": 0, "Name": "片头", "ImageTag": "synthetic-tag"},
            {"StartPositionTicks": 60_000_000, "Name": "正片"},
        ],
        duration_ms=3_600_000,
    )

    assert [chapter.image_index for chapter in chapters] == [0, None]
    assert chapters[0].model_dump() == {"start_ms": 0, "title": "片头", "image_url": None}


def test_chapter_image_url_requires_host_and_item(monkeypatch):
    """
    章节缩略图地址按条目与索引拼装，缺少配置或标识时返回 None。
    """
    from app.modules._base.embybrowse import EmbyBrowseConfig, emby_chapter_image_url

    def cfg(host: str, api_key: str = "k") -> EmbyBrowseConfig:
        return EmbyBrowseConfig(host=host, api_key=api_key, user_id="synthetic-user", server_type="emby")

    assert emby_chapter_image_url(cfg(""), "42", 1) is None
    assert emby_chapter_image_url(cfg("http://emby.test/"), "", 1) is None
    url = emby_chapter_image_url(cfg("http://emby.test/"), "42", 1)
    assert url is not None
    assert "/Items/42/Images/Chapter/1" in url
    assert "maxWidth=320" in url
    assert "api_key=k" in url


@pytest.mark.parametrize("server_type,prefix", [("emby", "emby/"), ("jellyfin", "")])
@pytest.mark.parametrize("status_code", [200, 204, 401, 403, 404, 500])
def test_emby_family_delete_item_receipt_and_headers(monkeypatch, server_type, prefix, status_code):
    """
    Emby 与 Jellyfin 删除条目使用指定令牌调用原生 DELETE 接口，并准确返回删除回执与状态码。

    :param monkeypatch: 受控替身管理器
    :param server_type: 媒体服务器类型（emby 或 jellyfin）
    :param prefix: Emby 或 Jellyfin 路径前缀
    :param status_code: 模拟媒体服务器 HTTP 响应码
    """
    from app.modules._base import embybrowse

    http = Mock()
    receipt = _mock_response(None, status_code)
    http.delete_res.return_value = receipt
    factory = Mock(return_value=http)
    monkeypatch.setattr(embybrowse, "RequestUtils", factory)

    result = embybrowse.emby_delete_item(
        "http://media.test/",
        "movie-42",
        token="bound-delete-token",
        server_type=server_type,
    )

    assert result == {"deleted": status_code in {200, 204}, "status_code": status_code}
    assert "bound-delete-token" in factory.call_args.kwargs["headers"]["Authorization"]
    http.delete_res.assert_called_once_with(
        f"http://media.test/{prefix}Items/movie-42",
        params={"api_key": "bound-delete-token"},
        allow_redirects=False,
    )
    receipt.close.assert_called_once()


@pytest.mark.parametrize("status_code", [200, 204, 401, 403, 404, 500])
def test_plex_delete_item_receipt_and_token(monkeypatch, status_code):
    """
    Plex 删除条目携带 X-Plex-Token 调用 `/library/metadata/{item_id}` 并返回真实状态码。

    :param monkeypatch: 受控替身管理器
    :param status_code: 模拟 Plex HTTP 响应码
    """
    from app.modules._base import plexbrowse

    http = Mock()
    receipt = _mock_response(None, status_code)
    http.delete_res.return_value = receipt
    factory = Mock(return_value=http)
    monkeypatch.setattr(plexbrowse, "RequestUtils", factory)

    result = plexbrowse.plex_delete_item("http://plex.test/", "plex-tok", "99")

    assert result == {"deleted": status_code in {200, 204}, "status_code": status_code}
    factory.assert_called_once_with(headers={"X-Plex-Token": "plex-tok"}, timeout=15)
    http.delete_res.assert_called_once_with(
        "http://plex.test/library/metadata/99",
        allow_redirects=False,
    )
    receipt.close.assert_called_once()


@pytest.mark.parametrize(
    "super_user,binding,chain_result,expected_status",
    [
        (False, SimpleNamespace(invalid=False, token="u-tok", remote_username="u1"), {"deleted": True, "status_code": 204}, 200),
        (True, None, {"deleted": True, "status_code": 204}, 200),
        (False, None, {"deleted": True, "status_code": 204}, 403),
        (True, SimpleNamespace(invalid=True, token="", remote_username="u1"), {"deleted": True, "status_code": 204}, 403),
        (True, None, None, 400),
        (True, None, {"deleted": False, "status_code": 403}, 403),
        (True, None, {"deleted": False, "status_code": 404}, 404),
        (True, None, {"deleted": False, "status_code": 500}, 502),
    ],
)
def test_delete_endpoint_auth_status_and_favorite_cleanup(
    monkeypatch, super_user, binding, chain_result, expected_status
):
    """
    删除端点校验绑定凭据与超级用户权限，区分不同上游失败码，并在确认删除后清理失效收藏。

    :param monkeypatch: 受控替身管理器
    :param super_user: 当前用户是否为超级管理员
    :param binding: 当前用户的媒体服务器绑定凭据
    :param chain_result: 媒体服务器删除链模拟返回结果
    :param expected_status: 预期 HTTP 状态码
    """
    app = FastAPI()
    app.include_router(mediaserver.router, prefix="/mediaserver")
    app.dependency_overrides[mediaserver.require_library] = lambda: SimpleNamespace(
        sub=1, username="alice", super_user=super_user
    )
    fav_service = Mock()
    app.dependency_overrides[mediaserver.get_optional_mediaserver_favorite_service] = lambda: fav_service
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", Mock(return_value=binding))
    deleter = Mock(return_value=chain_result)
    monkeypatch.setattr(MediaServerChain, "delete_item", deleter)

    response = TestClient(app).post("/mediaserver/delete", json={"server": "HomeEmby", "item_id": "item-7"})

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json()["success"] is True
        assert response.json()["data"] is True
        fav_service.remove_item_favorites.assert_called_once_with("HomeEmby", "item-7")
    else:
        fav_service.remove_item_favorites.assert_not_called()
    if binding is not None and not binding.invalid:
        deleter.assert_called_once_with("HomeEmby", "item-7", user_token="u-tok", username="u1")
    elif binding is None and super_user:
        deleter.assert_called_once_with("HomeEmby", "item-7", user_token=None, username="alice")
    else:
        deleter.assert_not_called()


@pytest.mark.parametrize("patch", [{"server": " "}, {"item_id": ""}, {"item_id": ".."}, {"item_id": "../1"}, {"user_token": "x"}])
def test_delete_request_rejects_invalid_or_injected_fields(patch):
    """
    删除请求模型拒绝非法路径字符、空字段与客户端注入的额外键。

    :param patch: 覆盖到请求体中的非法字段
    """
    from pydantic import ValidationError

    from app.schemas.mediaserver import MediaServerDeleteRequest

    with pytest.raises(ValidationError):
        MediaServerDeleteRequest.model_validate({"server": "home", "item_id": "item-1", **patch})


def test_chain_delete_item_cleans_local_repository_only_when_confirmed():
    """
    仅当媒体服务器确认删除时，媒体服务器链才清理本地缓存记录。
    """
    chain = MediaServerChain.__new__(MediaServerChain)
    repo = Mock()
    chain.media_server_repository = repo
    chain.run_module = Mock(return_value={"deleted": False, "status_code": 403})
    assert chain.delete_item("Home", "item-1") == {"deleted": False, "status_code": 403}
    repo.delete_item.assert_not_called()

    chain.run_module = Mock(return_value={"deleted": True, "status_code": 204})
    assert chain.delete_item("Home", "item-1", user_token="tok", username="u") == {"deleted": True, "status_code": 204}
    repo.delete_item.assert_called_once_with(server="Home", item_id="item-1")
