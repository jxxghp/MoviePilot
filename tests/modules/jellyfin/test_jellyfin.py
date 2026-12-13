"""
验证 Jellyfin 用户选择、媒体库查询及测试模块隔离。
"""

import sys
from typing import Optional
from unittest.mock import patch

import pytest

from app.modules.jellyfin import jellyfin as jellyfin_module
from app.modules.jellyfin.jellyfin import Jellyfin
from app.schemas.mediaserver import MediaServerField, MediaServerQueryOptions
from app.schemas.types import MediaType


class _FakeResponse:
    """
    保存预设接口响应并提供 JSON 读取能力。
    """

    def __init__(self, payload: dict, status_code: int = 200):
        """
        保存模拟接口的响应内容与状态，避免实际网络请求。
        """
        self._payload = payload
        self.status_code = status_code

    def json(self):
        """
        返回预设响应正文，不发起实际请求。
        """
        return self._payload


def test_loader_does_not_leave_stub_modules_in_sys_modules() -> None:
    """
    加载 Jellyfin 测试模块后不残留替换依赖模块。
    """
    assert "_test_jellyfin_module" not in sys.modules
    assert not getattr(sys.modules.get("app.runtime.log"), "_jellyfin_test_stub", False)
    assert not getattr(sys.modules.get("app.runtime.config"), "_jellyfin_test_stub", False)
    assert not getattr(sys.modules.get("app.adapters.network.http"), "_jellyfin_test_stub", False)


def _build_client() -> Jellyfin:
    """
    构造绕过网络初始化的 Jellyfin 客户端，允许直接注入接口响应。
    """
    client = Jellyfin.__new__(Jellyfin)
    client._host = "http://jellyfin.local:8096"
    client._apikey = "api-key"
    client._playhost = None
    client._sync_libraries = []
    client.user = "fallback-user"
    return client


def test_get_user_prefers_exact_username_without_warning() -> None:
    """
    用户名精确匹配时直接选择该用户且不发出警告。
    """
    client = _build_client()
    payload = [
        {"Id": "admin-id", "Name": "admin", "Policy": {"IsAdministrator": True}},
        {"Id": "alice-id", "Name": "alice", "Policy": {"IsAdministrator": False}},
    ]

    with (
        patch.object(jellyfin_module, "RequestUtils") as request_utils_cls,
        patch.object(jellyfin_module.logger, "warning") as warning_mock,
    ):
        request_utils_cls.return_value.get_res.return_value = _FakeResponse(payload)

        user_id = client.get_user("alice")

    assert user_id == "alice-id"
    warning_mock.assert_not_called()


def test_get_user_prefers_enable_all_folders_admin() -> None:
    """
    没有精确匹配时优先选择可访问全部媒体库的管理员。
    """
    client = _build_client()
    payload = [
        {
            "Id": "visible-admin-id",
            "Name": "visible",
            "Policy": {
                "IsAdministrator": True,
                "EnabledFolders": ["lib-1", "lib-2", "lib-3"],
            },
        },
        {
            "Id": "full-admin-id",
            "Name": "full",
            "Policy": {"IsAdministrator": True, "EnableAllFolders": True},
        },
    ]

    with patch.object(jellyfin_module, "RequestUtils") as request_utils_cls:
        request_utils_cls.return_value.get_res.return_value = _FakeResponse(payload)

        user_id = client.get_user()

    assert user_id == "full-admin-id"
    request_utils_cls.return_value.get_res.assert_called_once()


def test_get_user_warns_and_prefers_larger_visible_scope_admin() -> None:
    """
    多个管理员候选时优先可见范围较大者并提示歧义。
    """
    client = _build_client()
    payload = [
        {
            "Id": "small-admin-id",
            "Name": "small",
            "Policy": {"IsAdministrator": True, "EnabledFolders": ["lib-1"]},
        },
        {
            "Id": "large-admin-id",
            "Name": "large",
            "Policy": {
                "IsAdministrator": True,
                "EnabledFolders": ["lib-1", "lib-2", "lib-3"],
            },
        },
        {"Id": "user-id", "Name": "normal", "Policy": {"IsAdministrator": False}},
    ]

    with (
        patch.object(jellyfin_module, "RequestUtils") as request_utils_cls,
        patch.object(jellyfin_module.logger, "warning") as warning_mock,
    ):
        request_utils_cls.return_value.get_res.return_value = _FakeResponse(payload)

        user_id = client.get_user("admin")

    assert user_id == "large-admin-id"
    assert warning_mock.call_count >= 2

    warning_messages = [
        call.args[0] for call in warning_mock.call_args_list if call.args and isinstance(call.args[0], str)
    ]
    assert any(("超级管理员" in message for message in warning_messages))
    assert any(
        (
            "部分" in message or "可见" in message or "访问范围" in message or ("EnabledFolders" in message)
            for message in warning_messages
        )
    )
    assert any(("回退" in message or "fallback" in message.lower() for message in warning_messages))


def test_get_jellyfin_librarys_reports_failure_when_user_missing() -> None:
    """
    缺少有效用户时媒体库查询返回失败。
    """
    client = _build_client()
    client.user = None

    with patch.object(jellyfin_module, "RequestUtils") as request_utils_cls:
        libraries = client._Jellyfin__get_jellyfin_librarys()

    assert libraries is None
    request_utils_cls.assert_not_called()


def test_get_jellyfin_librarys_uses_normalized_views_url() -> None:
    """
    媒体库查询使用规范化的用户视图 URL。
    """
    client = _build_client()
    client._host = "http://jellyfin.local:8096"
    client.user = "user-id"

    with patch.object(jellyfin_module, "RequestUtils") as request_utils_cls:
        request_utils_cls.return_value.get_res.return_value = _FakeResponse({"Items": []})

        libraries = client._Jellyfin__get_jellyfin_librarys()

    assert libraries == []
    request_utils_cls.return_value.get_res.assert_called_once_with(
        "http://jellyfin.local:8096/Users/user-id/Views",
        {"api_key": "api-key"},
    )


def _get_librarys_with_mocked_views(client: Jellyfin, views: list) -> list:
    """
    用预设视图数据调用媒体库查询，仅取跳转链接，不触发数量与图片查询。

    :param client: 待测试的 Jellyfin 客户端
    :param views: 模拟 Users/Views 接口返回的媒体库字典列表
    :return: 转换后的统一媒体库模型列表
    """
    client._host = "http://jellyfin.local:8096/"
    with patch.object(client, "_Jellyfin__get_jellyfin_librarys", return_value=views):
        libraries = client.get_librarys(
            query=MediaServerQueryOptions(fields=frozenset({MediaServerField.LINK}))
        )
    assert libraries is not None
    return libraries


def test_get_librarys_mixed_library_uses_mixed_route() -> None:
    """
    混合内容库（CollectionType 为空）使用 Jellyfin 自身的 mixed 路由。

    Jellyfin 12 前端路由表没有 library 路由，旧链接会落到通配路由显示未找到页面；
    Jellyfin 自身对 CollectionType 为空且类型为 CollectionFolder 的库生成 mixed 链接。
    """
    client = _build_client()
    libraries = _get_librarys_with_mocked_views(
        client,
        [{"Id": "abc", "Name": "混合", "CollectionType": None, "Type": "CollectionFolder"}],
    )

    assert len(libraries) == 1
    assert libraries[0].type == MediaType.UNKNOWN.value
    assert (
        libraries[0].link
        == "http://jellyfin.local:8096/web/index.html#!/mixed?topParentId=abc&collectionType=mixed"
    )


def test_get_librarys_keeps_typed_library_routes() -> None:
    """
    电影、电视剧、音乐及音乐视频库的跳转链接保持不变。
    """
    client = _build_client()
    libraries = _get_librarys_with_mocked_views(
        client,
        [
            {"Id": "m1", "Name": "电影", "CollectionType": "movies", "Type": "CollectionFolder"},
            {"Id": "t1", "Name": "电视剧", "CollectionType": "tvshows", "Type": "CollectionFolder"},
            {"Id": "mu1", "Name": "音乐", "CollectionType": "music", "Type": "CollectionFolder"},
            {"Id": "mv1", "Name": "MV", "CollectionType": "musicvideos", "Type": "CollectionFolder"},
        ],
    )

    assert [library.link for library in libraries] == [
        "http://jellyfin.local:8096/web/index.html#!/movies.html?topParentId=m1",
        "http://jellyfin.local:8096/web/index.html#!/tv.html?topParentId=t1",
        "http://jellyfin.local:8096/web/index.html#!/music.html?topParentId=mu1",
        "http://jellyfin.local:8096/web/index.html#!/music.html?topParentId=mv1",
    ]


def test_get_librarys_other_unknown_types_keep_library_route() -> None:
    """
    非混合的其他未知类型库不改走 mixed 路由，保持原有链接。

    Jellyfin 只对 CollectionType 为空且类型为 CollectionFolder 的库使用 mixed 路由；
    未识别的类型仍保留原有兜底行为。
    """
    client = _build_client()
    libraries = _get_librarys_with_mocked_views(
        client,
        [
            {"Id": "b1", "Name": "未知", "CollectionType": "unsupported", "Type": "CollectionFolder"},
            {"Id": "u1", "Name": "视图", "CollectionType": None, "Type": "UserView"},
        ],
    )

    assert [library.link for library in libraries] == [
        "http://jellyfin.local:8096/web/index.html#!/library.html?topParentId=b1",
        "http://jellyfin.local:8096/web/index.html#!/library.html?topParentId=u1",
    ]


@pytest.mark.parametrize("play_host", [None, "https://play.example/jellyfin/"])
@pytest.mark.parametrize(
    "collection_type,query_suffix,library_type",
    [
        ("boxsets", "&collectionType=boxsets", "合集"),
        ("books", "&collectionType=books", MediaType.UNKNOWN.value),
        ("homevideos", "", MediaType.UNKNOWN.value),
        ("playlists", "&collectionType=playlists", MediaType.UNKNOWN.value),
        ("livetv", "", MediaType.UNKNOWN.value),
    ],
)
def test_get_librarys_uses_dedicated_routes(
    play_host: Optional[str], collection_type: str, query_suffix: str, library_type: str,
) -> None:
    """
    特殊类型库保留各自分类和专属前端路由，并优先使用外网播放地址。
    """
    client = _build_client()
    client._playhost = play_host
    libraries = _get_librarys_with_mocked_views(
        client,
        [{"Id": "library-id", "Name": "媒体库", "CollectionType": collection_type}],
    )

    host = play_host or "http://jellyfin.local:8096/"
    assert libraries[0].link == (
        f"{host}web/index.html#!/{collection_type}?topParentId=library-id{query_suffix}"
    )
    assert libraries[0].type == library_type


@pytest.mark.parametrize("item_count", [29, 0, None])
def test_get_librarys_counts_boxsets_without_expanding_members(item_count: Optional[int]) -> None:
    """
    合集库按 BoxSet 查询总数，保留空库和无法取得数量的区别。

    :param item_count: 服务端返回的合集数量；None 表示没有可用统计
    """
    client = _build_client()
    client._host = "http://jellyfin.local:8096/"
    with patch.object(jellyfin_module, "RequestUtils") as request_utils_cls:
        request_utils_cls.return_value.get_res.side_effect = [
            _FakeResponse({"Items": [{"Id": "boxsets-id", "Name": "合集", "CollectionType": "boxsets"}]}),
            _FakeResponse({"TotalRecordCount": item_count}),
        ]

        libraries = client.get_librarys(
            hidden=True,
            query=MediaServerQueryOptions(fields=frozenset({MediaServerField.COUNTS, MediaServerField.LINK})),
        )

    assert libraries is not None
    assert len(libraries) == 1
    assert libraries[0].type == "合集"
    assert libraries[0].item_count == item_count
    assert libraries[0].link == (
        "http://jellyfin.local:8096/web/index.html#!/boxsets?topParentId=boxsets-id&collectionType=boxsets"
    )
    views_request, count_request = request_utils_cls.return_value.get_res.call_args_list
    assert views_request.args[0] == "http://jellyfin.local:8096/Users/fallback-user/Views"
    assert count_request.args == (
        "http://jellyfin.local:8096/Users/fallback-user/Items",
        {
            "ParentId": "boxsets-id",
            "Recursive": "true",
            "CollapseBoxSetItems": "false",
            "IncludeItemTypes": "BoxSet",
            "Limit": 0,
            "api_key": "api-key",
        },
    )


def test_get_latest_queries_movies_and_series_by_date_created() -> None:
    """
    最新入库按入库时间查询电影与剧集顶层条目，混排返回并过滤同步库外的条目。
    """
    client = _build_client()
    payload = {
        "Items": [
            {"Id": "series-1", "Name": "Show", "Type": "Series", "Path": "/media/tv/Show"},
            {"Id": "other-1", "Name": "Other", "Type": "Movie", "Path": "/other/Other"},
            {"Id": "movie-1", "Name": "Film", "Type": "Movie", "Path": "/media/movies/Film", "ProductionYear": 2026},
            {"Id": "movie-2", "Name": "Film 2", "Type": "Movie", "Path": "/media/movies/Film2"},
        ]
    }

    with (
        patch.object(jellyfin_module, "RequestUtils") as request_utils_cls,
        patch.object(client, "get_user_library_folders", return_value=["/media/tv", "/media/movies"]),
        patch.object(client, "get_play_url", return_value="http://jellyfin.local/play"),
        patch.object(client, "_Jellyfin__get_local_image_by_id", return_value="http://jellyfin.local/image"),
    ):
        request_utils_cls.return_value.get_res.return_value = _FakeResponse(payload)

        items = client.get_latest(num=2)

    url, params = request_utils_cls.return_value.get_res.call_args.args
    assert url == "http://jellyfin.local:8096Users/fallback-user/Items"
    assert params["Recursive"] == "true"
    assert params["IncludeItemTypes"] == "Movie,Series"
    assert params["SortBy"] == "DateCreated"
    assert params["SortOrder"] == "Descending"
    assert params["Limit"] == 200
    assert [item.id for item in items] == ["series-1", "movie-1"]
    assert [item.type for item in items] == [MediaType.TV.value, MediaType.MOVIE.value]
    assert items[1].subtitle == "2026"
    assert all(item.server_type == "jellyfin" for item in items)
