"""
验证绿联媒体服务器的目录查询、登录和会话管理。
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from app import schemas
from app.application.history import TransferHistoryMonthlyStatistics
from app.modules.ugreen.ugreen import Ugreen
from app.schemas.types import MediaSource

try:
    from app.api.endpoints import dashboard as dashboard_endpoint
except Exception:
    dashboard_endpoint = None


class _FakeUgreenApi:
    host = "http://127.0.0.1:9999"
    token = "test-token"

    @staticmethod
    def video_all(classification: int, page: int = 1, page_size: int = 1):
        """
        按电影和电视剧分类返回预设总数，模拟不提供集数统计的绿联接口。
        """
        if classification == -102:
            return {"total_num": 12}
        if classification == -103:
            return {"total_num": 34}
        return {"total_num": 0}


class _FakeReconnectApi:
    token = "test-token"

    @staticmethod
    def login(_username, _password):
        """
        返回固定登录令牌，隔离重连流程的真实认证请求。
        """
        return "test-token"

    @staticmethod
    def current_user():
        """
        返回预设当前用户，模拟登录后的身份查询成功。
        """
        return {"name": "tester"}

    @staticmethod
    def close():
        """
        保留客户端关闭入口，不释放任何真实网络资源。
        """
        return None

    @staticmethod
    def export_session_state():
        """
        返回可持久化的测试令牌与公钥，供会话恢复流程使用。
        """
        return {"token": "test-token", "public_key": "public-key"}


class _PagedFolderApi:
    def __init__(self, stop_after: int | None = None):
        self.calls = 0
        self.pages = []
        self.stop_after = stop_after

    def poster_wall_get_folder(self, page: int, page_size: int = 100):
        """
        记录目录分页请求，并按预设页数模拟末页标记。
        """
        self.calls += 1
        self.pages.append(page)
        if self.stop_after is not None and page >= self.stop_after:
            return {
                "folder_arr": [
                    {"media_lib_set_id": page, "path": f"/library/{page}"},
                ],
                "is_last_page": True,
            }
        return {
            "folder_arr": [
                {"media_lib_set_id": page, "path": f"/library/{page}"},
            ],
            "is_last_page": False,
        }


class _FakeMediaApi:
    """
    媒体库服务接口的最小伪实现。
    """

    host = "https://nas.example:9443"
    token = "media-token"
    user_id = "user-id"
    server_id = "server-id"

    def __init__(self) -> None:
        """
        初始化可记录请求参数的伪媒体接口。
        """
        self.calls: list[tuple[str, dict]] = []

    @staticmethod
    def _movie() -> dict:
        """
        返回电影条目样本。
        """
        return {
            "Id": "movie-id",
            "Type": "Movie",
            "Name": "示例电影",
            "OriginalTitle": "Example Movie",
            "ProductionYear": 2024,
            "ProviderIds": {"Tmdb": "100"},
            "ParentId": "movie-library",
            "Path": "/media/movies/example",
            "BackdropImageTags": ["movie-backdrop"],
        }

    @staticmethod
    def _series() -> dict:
        """
        返回电视剧条目样本。
        """
        return {
            "Id": "series-id",
            "Type": "Series",
            "Name": "示例剧集",
            "OriginalTitle": "Example Series",
            "ProductionYear": 2023,
            "ProviderIds": {"Tmdb": "200"},
            "ParentId": "tv-library",
            "Path": "/media/tv/example",
        }

    @staticmethod
    def _episode() -> dict:
        """
        返回剧集条目样本。
        """
        return {
            "Id": "episode-id",
            "Type": "Episode",
            "Name": "第二集",
            "SeriesName": "示例剧集",
            "SeriesId": "series-id",
            "ParentId": "season-id",
            "ParentIndexNumber": 1,
            "IndexNumber": 2,
            "ProviderIds": {"Tmdb": "200"},
            "UserData": {"PlayedPercentage": 25.0},
        }

    def current_user(self) -> dict:
        """
        返回有效媒体库用户。
        """
        return {"Id": self.user_id, "Name": "tester"}

    def views(self) -> list[dict]:
        """
        返回电影和电视剧媒体库视图。
        """
        return [
            {
                "Id": "movie-library",
                "Name": "电影",
                "CollectionType": "movies",
                "Path": "/media/movies",
            },
            {
                "Id": "tv-library",
                "Name": "剧集",
                "CollectionType": "tvshows",
                "Path": "/media/tv",
            },
        ]

    def items(self, **kwargs: object) -> dict:
        """
        按查询条件返回预置的用户条目。
        """
        self.calls.append(("items", dict(kwargs)))
        parent_id = kwargs.get("parent_id")
        ids = kwargs.get("ids")
        include_item_types = kwargs.get("include_item_types")
        if ids == "movie-id":
            return {"Items": [self._movie()], "TotalRecordCount": 1}
        if ids == "series-id":
            return {"Items": [self._series()], "TotalRecordCount": 1}
        if parent_id == "movie-library":
            return {"Items": [self._movie()], "TotalRecordCount": 1}
        if parent_id == "tv-library":
            return {"Items": [self._series()], "TotalRecordCount": 1}
        if include_item_types == "Movie":
            return {"Items": [self._movie()], "TotalRecordCount": 1}
        if include_item_types == "Series":
            return {"Items": [self._series()], "TotalRecordCount": 1}
        if include_item_types == "Movie,Series":
            return {
                "Items": [self._movie(), self._series()],
                "TotalRecordCount": 2,
            }
        if include_item_types == "Movie,Series,MusicAlbum":
            return {
                "Items": [self._movie(), self._series()],
                "TotalRecordCount": 2,
            }
        return {"Items": [], "TotalRecordCount": 0}

    def item(self, item_id: str) -> dict | None:
        """
        返回指定媒体条目详情。
        """
        return {
            "movie-id": self._movie(),
            "series-id": self._series(),
        }.get(item_id)

    def counts(self) -> dict:
        """
        返回媒体库数量统计。
        """
        return {
            "MovieCount": 11,
            "SeriesCount": 3,
            "EpisodeCount": 27,
            "MusicAlbumCount": 5,
        }

    def resume(self, limit: int = 20) -> list[dict]:
        """
        返回继续观看条目。
        """
        _ = limit
        return [self._movie() | {"UserData": {"PlayedPercentage": 50.0}}, self._episode()]

    def episodes(self, series_id: str, season: int | None = None) -> list[dict]:
        """
        返回指定剧集的已入库集数。
        """
        assert series_id == "series-id"
        assert season in (None, 1)
        return [self._episode()]

    def image_url(self, item_id: str, image_type: str = "Primary") -> str:
        """
        返回伪造的媒体图片地址。
        """
        return f"{self.host}/emby/Items/{item_id}/Images/{image_type}?api_key={self.token}"

    def close(self) -> None:
        """
        关闭伪媒体接口。
        """
        return None


def _build_media_service() -> tuple[Ugreen, _FakeMediaApi]:
    """
    构造已认证的媒体库服务模式绿联实例。
    """
    media_api = _FakeMediaApi()
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._host = media_api.host
    ugreen._username = "tester"
    ugreen._password = "secret"
    ugreen._userinfo = {"Id": media_api.user_id, "Name": "tester"}
    ugreen._verify_ssl = True
    ugreen._connection_mode = Ugreen.MEDIA_SERVICE_CONNECTION_MODE
    ugreen._media_api = media_api
    ugreen._api = None
    ugreen._playhost = "https://play.example"
    ugreen._libraries = {}
    ugreen._library_paths = {}
    ugreen._sync_libraries = []
    return ugreen, media_api


def test_resolve_scan_type():
    """
    扫描模式支持具名策略与数字形式，并归一化为接口扫描类型。
    """
    resolve = Ugreen._Ugreen__resolve_scan_type

    assert resolve(scan_mode="new_and_modified") == 1
    assert resolve(scan_mode="supplement_missing") == 2
    assert resolve(scan_mode="full_override") == 3
    assert resolve(scan_mode="1") == 1
    assert resolve(scan_mode="2") == 2
    assert resolve(scan_mode="3") == 3
    assert resolve(scan_type=1) == 1
    assert resolve(scan_type=2) == 2
    assert resolve(scan_type=3) == 3
    assert resolve(scan_mode="unknown") == 1
    assert resolve() == 1


def test_resolve_verify_ssl():
    """
    证书校验设置兼容布尔值与常见字符串，未配置时默认开启。
    """
    resolve = Ugreen._Ugreen__resolve_verify_ssl
    assert resolve(True) is True
    assert resolve(False) is False
    assert resolve("true") is True
    assert resolve("1") is True
    assert resolve("false") is False
    assert resolve("0") is False
    assert resolve(None) is True


def test_resolve_connection_mode_uses_media_service_port():
    """
    9443 默认使用媒体库服务，显式 internal 可保留旧接口行为。
    """
    resolve = Ugreen._Ugreen__resolve_connection_mode
    has_explicit = Ugreen._Ugreen__has_explicit_connection_mode

    assert resolve("https://nas.example:9443") == Ugreen.MEDIA_SERVICE_CONNECTION_MODE
    assert resolve("https://nas.example:9443", "auto") == Ugreen.MEDIA_SERVICE_CONNECTION_MODE
    assert resolve("nas.example:9443") == Ugreen.MEDIA_SERVICE_CONNECTION_MODE
    assert resolve("https://nas.example:9443", "internal") == Ugreen.INTERNAL_CONNECTION_MODE
    assert resolve("https://nas.example:9999", "media_service") == Ugreen.MEDIA_SERVICE_CONNECTION_MODE
    assert has_explicit(None) is False
    assert has_explicit("auto") is False
    assert has_explicit("internal") is True
    assert has_explicit("media_service") is True


def test_reconnect_9443_auto_mode_falls_back_to_internal_on_401():
    """
    9443 端口未显式锁定模式时，媒体库服务返回 401 应自动回退绿联内部接口。
    """
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._host = "https://nas.example:9443"
    ugreen._username = "tester"
    ugreen._password = "secret"
    ugreen._verify_ssl = False
    ugreen._connection_mode = Ugreen.MEDIA_SERVICE_CONNECTION_MODE
    ugreen._explicit_mode = False
    ugreen._api = None
    ugreen._media_api = None
    ugreen._userinfo = None

    class _UnauthorizedMediaApi:
        """
        模拟媒体库服务认证返回 401 的伪客户端。
        """

        last_status_code = 401

        @staticmethod
        def authenticate(_username: str, _password: str, log_failure: bool = True) -> None:
            """
            模拟媒体库服务拒绝系统账号登录。
            """
            assert log_failure is False
            return None

        @staticmethod
        def close() -> None:
            """
            关闭伪客户端连接。
            """
            return None

    with patch("app.modules.ugreen.ugreen.UgreenMediaApi", return_value=_UnauthorizedMediaApi()), patch.object(
        Ugreen, "_Ugreen__restore_persisted_session", return_value=False
    ), patch("app.modules.ugreen.ugreen.Api", return_value=_FakeReconnectApi()), patch.object(
        Ugreen, "_Ugreen__save_persisted_session", return_value=None
    ):
        assert ugreen.reconnect() is True

    assert ugreen._connection_mode == Ugreen.INTERNAL_CONNECTION_MODE
    assert ugreen.is_authenticated() is True


def test_reconnect_9443_explicit_media_service_or_ssl_error_does_not_fallback():
    """
    显式指定 media_service 或发生网络/证书无响应时，不回退内部接口。
    """
    for explicit_mode, status_code in ((True, 401), (False, None)):
        ugreen = Ugreen.__new__(Ugreen)
        ugreen._host = "https://nas.example:9443"
        ugreen._username = "tester"
        ugreen._password = "secret"
        ugreen._verify_ssl = True
        ugreen._connection_mode = Ugreen.MEDIA_SERVICE_CONNECTION_MODE
        ugreen._explicit_mode = explicit_mode
        ugreen._api = None
        ugreen._media_api = None
        ugreen._userinfo = None

        class _FailedMediaApi:
            """
            模拟媒体库服务返回预设失败状态的伪客户端。
            """

            last_status_code = status_code

            @staticmethod
            def authenticate(_username: str, _password: str, log_failure: bool = True) -> None:
                """
                验证日志开关并模拟认证失败。
                """
                assert log_failure is explicit_mode
                return None

            @staticmethod
            def close() -> None:
                """
                关闭伪客户端连接。
                """
                return None

        with patch("app.modules.ugreen.ugreen.UgreenMediaApi", return_value=_FailedMediaApi()), patch(
            "app.modules.ugreen.ugreen.Api"
        ) as mocked_internal_api:
            assert ugreen.reconnect() is False

        mocked_internal_api.assert_not_called()
        assert ugreen._connection_mode == Ugreen.MEDIA_SERVICE_CONNECTION_MODE


def test_media_service_supports_library_query_and_core_media_operations():
    """
    媒体库服务模式应覆盖媒体库、搜索、详情、播放和同步查询能力。
    """
    ugreen, media_api = _build_media_service()

    libraries = ugreen.get_librarys()
    assert libraries is not None
    assert [library.id for library in libraries] == ["movie-library", "tv-library"]
    assert libraries[0].type == "电影"
    assert libraries[0].item_count == 1

    stat = ugreen.get_medias_count()
    assert stat.movie_count == 11
    assert stat.tv_count == 3
    assert stat.episode_count == 27
    assert stat.music_count == 5
    assert ugreen.get_user_count() == 1

    movies = ugreen.get_movies(
        "示例电影",
        year="2024",
        media_source=MediaSource.TMDB,
        media_id="100",
    )
    assert movies is not None
    assert [movie.item_id for movie in movies] == ["movie-id"]
    assert ugreen.get_iteminfo("movie-id").title == "示例电影"

    series_id, season_episodes = ugreen.get_tv_episodes(
        item_id="series-id",
        title="示例剧集",
        year="2023",
        media_source=MediaSource.TMDB,
        media_id="200",
        season=1,
    )
    assert series_id == "series-id"
    assert season_episodes == {1: [2]}

    items = list(ugreen.get_items("movie-library", limit=1))
    assert [item.item_id for item in items] == ["movie-id"]
    assert ugreen.get_items_count("movie-library") == 1

    play_url = ugreen.get_play_url("movie-id")
    assert play_url == "https://play.example/"
    resume = ugreen.get_resume(num=2)
    assert resume is not None
    assert [item.item_id for item in resume] == ["movie-id", "episode-id"]
    assert resume[0].percent == 50.0
    # 继续观看卡片使用背景图
    assert resume[0].image is not None and "Backdrop" in resume[0].image
    latest = ugreen.get_latest(num=2)
    assert latest is not None
    assert [item.item_id for item in latest] == ["movie-id", "series-id"]
    # 最新入库卡片使用竖版海报，即使条目存在背景图也优先 Primary
    assert latest[0].image is not None and "Primary" in latest[0].image
    assert ugreen.get_latest_backdrops(num=1, remote=True) == [
        "https://play.example/emby/Items/movie-id/Images/Backdrop?api_key=media-token"
    ]
    assert ugreen.refresh_root_library() is False
    assert any(name == "items" for name, _ in media_api.calls)


def test_media_service_tv_episodes_distinguishes_not_found_from_query_failure():
    """
    媒体库服务模式未命中剧集时返回空映射，仅请求失败时返回两项 None，并支持分季合并。
    """
    ugreen, media_api = _build_media_service()

    assert ugreen.get_tv_episodes(title="不存在的剧集", year="2026") == (None, {})

    def _search_failed(**_kwargs: object) -> None:
        return None

    with patch.object(media_api, "items", side_effect=_search_failed):
        assert ugreen.get_tv_episodes(title="不存在的剧集", year="2026") == (None, None)

    split_series = [
        {
            "Id": "s1-id",
            "Type": "Series",
            "Name": "示例剧集 第 1 季",
            "ProductionYear": 2023,
            "ProviderIds": {"Tmdb": "233076"},
            "ParentId": "tv-library",
        },
        {
            "Id": "s2-id",
            "Type": "Series",
            "Name": "示例剧集 ",
            "ProductionYear": 2026,
            "ProviderIds": {"Tmdb": "233076"},
            "ParentId": "tv-library",
        },
    ]

    def _split_episodes(series_id: str, season: int | None = None) -> list[dict]:
        _ = season
        if series_id == "s1-id":
            return [{"ParentIndexNumber": 1, "IndexNumber": 1}]
        return [{"ParentIndexNumber": 2, "IndexNumber": 3}]

    with patch.object(
        media_api,
        "items",
        return_value={"Items": split_series, "TotalRecordCount": 2},
    ), patch.object(media_api, "episodes", side_effect=_split_episodes):
        found_id, seasons = ugreen.get_tv_episodes(
            title="示例剧集",
            year="2023",
            media_source=MediaSource.TMDB,
            media_id="233076",
        )
    assert found_id == "s1-id"
    assert seasons == {1: [1], 2: [3]}


def test_media_service_tv_episodes_stale_item_id_fallback_and_error_handling():
    """
    媒体库服务缓存 ID 失效时（404 或回退查询 200 空结果）应回退搜索，服务异常则返回查询失败。
    """
    ugreen, media_api = _build_media_service()

    media_api.last_status_code = 404
    assert ugreen.get_tv_episodes(
        item_id="stale-id",
        title="示例剧集",
        year="2026",
        media_source=MediaSource.TMDB,
        media_id="200",
    ) == ("series-id", {1: [2]})

    media_api.last_status_code = 200
    assert ugreen.get_tv_episodes(
        item_id="stale-id",
        title="示例剧集",
        year="2026",
        media_source=MediaSource.TMDB,
        media_id="200",
    ) == ("series-id", {1: [2]})

    media_api.last_status_code = 500
    assert ugreen.get_tv_episodes(
        item_id="stale-id",
        title="示例剧集",
        year="2026",
        media_source=MediaSource.TMDB,
        media_id="200",
    ) == (None, None)


def test_internal_tv_episodes_and_empty_library_handling():
    """
    内部模式未命中剧集应返回空映射而非失败，空媒体库遍历不应抛出路径异常。
    """
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._host = "https://nas.example:9443"
    ugreen._username = "tester"
    ugreen._password = "secret"
    ugreen._userinfo = {"name": "tester"}
    ugreen._connection_mode = Ugreen.INTERNAL_CONNECTION_MODE
    ugreen._libraries = {"12": {"id": "12", "name": "电影（本地）", "video_count": 0}}
    ugreen._library_paths = {"11": "/media/tv"}

    class _InternalSearchApi:
        """
        模拟内部搜索接口返回空结果与失败结果。
        """

        token = "test-token"

        def __init__(self, payload: dict | None) -> None:
            self._payload = payload

        def search(self, _keyword: str) -> dict | None:
            """
            返回预设搜索结果。
            """
            return self._payload

    ugreen._api = _InternalSearchApi({"tv_list": {"total_num": 0, "video_arr": None}})
    assert ugreen.get_tv_episodes(title="不存在的剧集", year="2026") == (None, {})
    assert list(ugreen.get_items("12")) == []

    ugreen._api = _InternalSearchApi(None)
    assert ugreen.get_tv_episodes(title="不存在的剧集", year="2026") == (None, None)


def test_get_medias_count_episode_is_none():
    """
    绿联只提供电影和电视剧数量时，集数保持未知而非误填为零。
    """
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._host = "http://127.0.0.1:9999"
    ugreen._username = "tester"
    ugreen._password = "secret"
    ugreen._userinfo = {"name": "tester"}
    ugreen._api = _FakeUgreenApi()

    stat = ugreen.get_medias_count()
    assert stat.movie_count == 12
    assert stat.tv_count == 34
    assert stat.episode_count is None


def test_reconnect_does_not_eagerly_load_libraries():
    """
    客户端重连不立即加载媒体库，避免认证路径触发额外扫描。
    """
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._host = "http://127.0.0.1:9999"
    ugreen._username = "tester"
    ugreen._password = "secret"
    ugreen._verify_ssl = True
    ugreen._libraries = {"old": {"id": "old"}}
    ugreen._library_paths = {"old": "/old"}
    ugreen._api = None
    ugreen._userinfo = None

    with patch.object(Ugreen, "_Ugreen__restore_persisted_session", return_value=False), patch(
        "app.modules.ugreen.ugreen.Api", return_value=_FakeReconnectApi()
    ), patch.object(Ugreen, "_Ugreen__save_persisted_session", return_value=None), patch.object(
        Ugreen, "disconnect", wraps=ugreen.disconnect
    ), patch.object(Ugreen, "get_librarys") as mocked_get_librarys:
        assert ugreen.reconnect() is True

    mocked_get_librarys.assert_not_called()
    assert ugreen._libraries == {}
    assert ugreen._library_paths == {}


def test_load_library_paths_stops_at_last_page():
    """
    读取媒体库路径时遇到末页标记立即停止请求。
    """
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._username = "tester"
    ugreen._api = _PagedFolderApi(stop_after=3)

    paths = ugreen._Ugreen__load_library_paths()

    assert ugreen._api.pages == [1, 2, 3]
    assert paths["3"] == ["/library/3"]


def test_load_library_paths_respects_page_limit():
    """
    接口始终不报告末页时，媒体库路径读取仍受页数上限约束。
    """
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._username = "tester"
    ugreen._api = _PagedFolderApi()

    paths = ugreen._Ugreen__load_library_paths()

    assert ugreen._api.calls == Ugreen.LIBRARY_PATH_PAGE_LIMIT
    assert len(paths) == Ugreen.LIBRARY_PATH_PAGE_LIMIT
    assert str(Ugreen.LIBRARY_PATH_PAGE_LIMIT) in paths


class _MultiPathFolderApi:
    """
    模拟同一媒体库集合 ID 下挂载多个目录（本地盘、CIFS、115 网盘）的绿联接口。
    """

    @staticmethod
    def poster_wall_get_folder(page: int, page_size: int = 100):
        """
        返回单页多目录数据，同一集合 ID 出现多条路径。
        """
        return {
            "folder_arr": [
                {"media_lib_set_id": 1, "path": "/volume2/xxx/电视剧"},
                {"media_lib_set_id": 1, "path": "/volume4/3t/影视/mp/电视剧"},
                {"media_lib_set_id": 1, "path": "/mnt/@remote/cifs/百度同步/电视剧"},
                {"media_lib_set_id": 4, "path": "/mnt/@remote/open115/User2/电视剧"},
                {"media_lib_set_id": 2, "path": "/volume2/xxx/电影"},
                {"media_lib_set_id": 2, "path": "/volume4/3t/影视/mp/电影"},
                {"media_lib_set_id": 2, "path": "/mnt/@remote/cifs/百度同步/电影"},
            ],
            "is_last_page": True,
        }


def test_load_library_paths_aggregates_multiple_paths_per_library():
    """
    同一媒体库集合的多目录按 ID 聚合为路径列表，不再互相覆盖。
    """
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._username = "tester"
    ugreen._api = _MultiPathFolderApi()

    paths = ugreen._Ugreen__load_library_paths()

    assert paths["1"] == [
        "/volume2/xxx/电视剧",
        "/volume4/3t/影视/mp/电视剧",
        "/mnt/@remote/cifs/百度同步/电视剧",
    ]
    assert paths["2"] == [
        "/volume2/xxx/电影",
        "/volume4/3t/影视/mp/电影",
        "/mnt/@remote/cifs/百度同步/电影",
    ]
    assert paths["4"] == ["/mnt/@remote/open115/User2/电视剧"]


def test_match_library_id_by_path_hits_local_path_of_multi_mount_library():
    """
    本地整理路径应命中多挂载库的本地目录，远程目录也能命中，未知路径不命中。
    """
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._username = "tester"
    ugreen._api = _MultiPathFolderApi()
    ugreen._library_paths = ugreen._Ugreen__load_library_paths()

    assert ugreen._Ugreen__match_library_id_by_path(Path("/volume4/3t/影视/mp/电视剧")) == "1"
    assert ugreen._Ugreen__match_library_id_by_path(Path("/mnt/@remote/open115/User2/电视剧")) == "4"
    assert ugreen._Ugreen__match_library_id_by_path(Path("/other/unknown")) is None


def test_refresh_library_by_items_defaults_to_new_and_modified_scan():
    """
    入库自动刷新默认采用「新添加和修改」扫描模式，避免遍历整个媒体库刷新无关条目时间戳。
    """
    from app.schemas.mediaserver import RefreshMediaItem

    class _ScanApi(_MultiPathFolderApi):
        token = "test-token"
        scans: list[tuple[str, int]] = []

        @staticmethod
        def scan(media_lib_set_id, scan_type=1, op_type=2):
            """
            记录每次扫描的媒体库与模式。
            """
            _ScanApi.scans.append((str(media_lib_set_id), scan_type))
            return True

    _ScanApi.scans = []
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._username = "tester"
    ugreen._api = _ScanApi()
    ugreen._connection_mode = Ugreen.INTERNAL_CONNECTION_MODE
    ugreen._host = "http://127.0.0.1:9999"
    ugreen._password = "test-password"
    ugreen._userinfo = {"name": "tester"}
    ugreen._libraries = {"1": {"name": "电视剧"}}
    ugreen._library_paths = ugreen._Ugreen__load_library_paths()
    ugreen._scan_type = Ugreen._Ugreen__resolve_scan_type()

    target = Path("/volume4/3t/影视/mp/电视剧/国产剧/明日乐园 (2026)/Season 1/明日乐园.2026.S01E01.mkv")
    result = ugreen.refresh_library_by_items([RefreshMediaItem(title="明日乐园", target_path=target)])

    assert result is True
    assert _ScanApi.scans == [("1", 1)]


@pytest.mark.parametrize("scan_succeeds", [True, False])
def test_refresh_library_by_items_never_escalates_to_root_scan(monkeypatch, scan_succeeds):
    """
    路径不匹配或局部扫描失败时只记录告警并返回 False，不扩大为全部媒体库扫描。
    """
    from app.schemas.mediaserver import RefreshMediaItem

    class _ScanApi(_MultiPathFolderApi):
        token = "test-token"
        scans: list[str] = []
        succeed = True

        @staticmethod
        def scan(media_lib_set_id, scan_type=1, op_type=2):
            """
            记录扫描目标并按用例控制成败。
            """
            _ScanApi.scans.append(str(media_lib_set_id))
            return _ScanApi.succeed

    _ScanApi.scans = []
    _ScanApi.succeed = scan_succeeds
    ugreen = Ugreen.__new__(Ugreen)
    ugreen._username = "tester"
    ugreen._api = _ScanApi()
    ugreen._connection_mode = Ugreen.INTERNAL_CONNECTION_MODE
    ugreen._host = "http://127.0.0.1:9999"
    ugreen._password = "test-password"
    ugreen._userinfo = {"name": "tester"}
    ugreen._libraries = {"1": {"name": "电视剧"}, "2": {"name": "电影"}}
    ugreen._library_paths = ugreen._Ugreen__load_library_paths()
    ugreen._scan_type = Ugreen._Ugreen__resolve_scan_type()
    root_calls = []
    monkeypatch.setattr(ugreen, "refresh_root_library", lambda **_kwargs: root_calls.append(True))

    # 路径无法匹配到任何媒体库
    unmatched = Path("/other/unknown/episode.mkv")
    assert ugreen.refresh_library_by_items([RefreshMediaItem(title="未知", target_path=unmatched)]) is False
    assert root_calls == []
    assert _ScanApi.scans == []

    # 匹配到单个媒体库，但扫描失败
    matched = Path("/volume4/3t/影视/mp/电视剧/国产剧/明日乐园 (2026)/Season 1/明日乐园.2026.S01E01.mkv")
    result = ugreen.refresh_library_by_items([RefreshMediaItem(title="明日乐园", target_path=matched)])
    assert result is scan_succeeds
    assert root_calls == []
    assert _ScanApi.scans == ["1"]


def test_media_service_stream_url_uses_post_playback_info_direct_stream():
    """
    绿联媒体库服务应走 POST PlaybackInfo 返回的 DirectStreamUrl 并附加 api_key。
    """
    ugreen, media_api = _build_media_service()
    calls = []

    def _playback_info(path, method="GET", params=None, data=None, authenticated=True, log_http_failure=True):
        """模拟绿联仅支持 POST PlaybackInfo 并返回多版本直链。"""
        calls.append((path, method, data))
        return {
            "PlaySessionId": "82-play-session",
            "MediaSources": [
                {
                    "Id": "file-2687",
                    "DirectStreamUrl": "https://ugreen.example/emby/videos/82/stream.mp4?MediaSourceId=file-2687",
                },
                {
                    "Id": "file-2817",
                    "DirectStreamUrl": "https://ugreen.example/emby/videos/82/stream.mp4?MediaSourceId=file-2817",
                },
            ],
        }

    with patch.object(media_api, "_request", side_effect=_playback_info, create=True):
        url = ugreen.get_stream_url("82", "Movie")
        session = ugreen.prepare_playback_session("82")

    assert calls[0][0] == "emby/Items/82/PlaybackInfo"
    assert calls[0][1] == "POST"
    assert calls[0][2]["IsPlayback"] is True
    assert url == f"https://ugreen.example/emby/videos/82/stream.mp4?MediaSourceId=file-2687&api_key={media_api.token}"
    assert session["play_session_id"] == "82-play-session"
    assert session["media_source_id"] == "file-2687"


def test_media_service_stream_url_respects_selected_media_source():
    """
    指定 media_source_id 时应返回对应版本的直链。
    """
    ugreen, media_api = _build_media_service()

    def _playback_info(path, method="GET", params=None, data=None, authenticated=True, log_http_failure=True):
        """返回两个可直连媒体源。"""
        return {
            "PlaySessionId": "82-play-session",
            "MediaSources": [
                {"Id": "file-2687", "DirectStreamUrl": "https://ugreen.example/emby/videos/82/stream.mp4?MediaSourceId=file-2687"},
                {"Id": "file-2817", "DirectStreamUrl": "https://ugreen.example/emby/videos/82/stream.mp4?MediaSourceId=file-2817"},
            ],
        }

    with patch.object(media_api, "_request", side_effect=_playback_info, create=True):
        url = ugreen.get_stream_url("82", "Movie", media_source_id="file-2817")

    assert url == f"https://ugreen.example/emby/videos/82/stream.mp4?MediaSourceId=file-2817&api_key={media_api.token}"


def test_media_service_stream_url_returns_none_without_direct_source():
    """
    没有可用 DirectStreamUrl 或 PlaybackInfo 失败时返回 None。
    """
    ugreen, media_api = _build_media_service()

    with patch.object(media_api, "_request", return_value=None, create=True):
        assert ugreen.get_stream_url("82", "Movie") is None

    with patch.object(media_api, "_request", return_value={"MediaSources": [{"Id": "file-2687"}]}, create=True):
        assert ugreen.get_stream_url("82", "Movie") is None


def test_media_service_browse_config_prepends_emby_prefix():
    """
    媒体库服务浏览配置的 host 应包含 /emby/ 前缀，供共享 embybrowse 正确拼 URL。
    """
    ugreen, _ = _build_media_service()

    cfg = ugreen._media_service_browse_config()

    assert cfg is not None
    assert cfg.host == "https://nas.example:9443/emby/"
    assert cfg.api_prefix == ""


def test_media_service_browse_config_enables_local_sort():
    """
    绿联浏览配置应开启本地排序兜底，避免服务端忽略排序参数。
    """
    ugreen, _ = _build_media_service()

    cfg = ugreen._media_service_browse_config()

    assert cfg is not None
    assert cfg.local_sort is True


def test_media_service_season_episode_ids_and_season_browse():
    """
    媒体库服务按季读取分集：绿联不支持季 ParentId 查询，改为 Shows/Episodes 读取并本地分页。
    """
    ugreen, _ = _build_media_service()
    episodes = [
        schemas.MediaServerBrowseItem(
            item_id="series-id-episode-1",
            server_type="ugreen",
            item_type="Episode",
            media_type="电视剧",
            title="第一集",
            season_number=1,
            episode_number=1,
        ),
        schemas.MediaServerBrowseItem(
            item_id="series-id-episode-2",
            server_type="ugreen",
            item_type="Episode",
            media_type="电视剧",
            title="第二集",
            season_number=1,
            episode_number=2,
        ),
    ]

    with patch("app.modules.ugreen.ugreen.emby_season_episodes", return_value=episodes) as season_episodes:
        assert ugreen.get_season_episode_ids("series-id", 1) == {
            1: "series-id-episode-1",
            2: "series-id-episode-2",
        }
        page = ugreen.browse_items(parent_id="series-id-season-1", start_index=0, limit=1)

    assert season_episodes.call_args.kwargs["season_id"] == "series-id-season-1"
    assert page is not None
    assert page.total_count == 2
    assert page.has_more is True
    assert page.next_start_index == 1
    assert [item.item_id for item in page.items] == ["series-id-episode-1"]


def test_media_service_series_seasons_browse():
    """
    媒体库服务按剧集读取分季：绿联不支持剧集 ParentId 查询，改为 Shows/Seasons 读取并本地分页。
    """
    ugreen, _ = _build_media_service()
    seasons = [
        schemas.MediaServerBrowseItem(
            item_id="series-id-season-1",
            server_type="ugreen",
            item_type="Season",
            media_type="电视剧",
            title="第 1 季",
            season_number=1,
        ),
    ]

    with patch("app.modules.ugreen.ugreen.emby_seasons", return_value=seasons) as series_seasons:
        page = ugreen.browse_items(parent_id="series-id", start_index=0, limit=1)

    assert series_seasons.call_args.args[1] == "series-id"
    assert page is not None
    assert page.total_count == 1
    assert page.has_more is False
    assert [item.item_id for item in page.items] == ["series-id-season-1"]


def test_media_service_latest_sorts_by_date_created_locally():
    """
    绿联忽略 SortBy/SortOrder，最新入库需多取候选集后按 DateCreated 本地倒序。
    """
    ugreen, media_api = _build_media_service()
    calls: list[dict] = []

    def _items(**kwargs: object) -> dict:
        """返回绿联固定乱序的条目，DateCreated 与顺序无关。"""
        calls.append(dict(kwargs))
        return {
            "Items": [
                {"Id": "old", "Name": "老片", "Type": "Movie", "DateCreated": "2026-01-01T00:00:00Z"},
                {"Id": "undated", "Name": "无日期", "Type": "Movie"},
                {"Id": "newest", "Name": "最新", "Type": "Series", "DateCreated": "2026-12-21T15:24:29Z"},
                {"Id": "middle", "Name": "中间", "Type": "Movie", "DateCreated": "2026-06-01T00:00:00Z"},
            ],
            "TotalRecordCount": 4,
        }

    with patch.object(media_api, "items", side_effect=_items):
        latest = ugreen.get_latest(num=2)

    assert calls[0]["limit"] >= 200
    assert "DateCreated" in str(calls[0]["fields"])
    assert latest is not None
    assert [item.item_id for item in latest] == ["newest", "middle"]


class _DashboardRepository:
    """
    Dashboard 汇总测试使用的零增量历史仓储。
    """

    @staticmethod
    def monthly_media_statistics() -> TransferHistoryMonthlyStatistics:
        """
        返回全零月度统计，隔离媒体服务汇总断言。
        """
        return TransferHistoryMonthlyStatistics(
            movies=0,
            tv_shows=0,
            episodes=0,
            music=0,
        )


@pytest.mark.skipif(
    dashboard_endpoint is None,
    reason="dashboard endpoint dependencies are missing",
)
def test_statistic_all_episode_missing():
    """
    所有媒体服务均缺少集数统计时，聚合结果保留未知状态。
    """
    mocked_stats = [
        schemas.Statistic(movie_count=10, tv_count=20, episode_count=None, user_count=2),
        schemas.Statistic(movie_count=1, tv_count=2, episode_count=None, user_count=1),
    ]
    from app.application.dashboard import DashboardQueryService

    service = DashboardQueryService(
        repository=_DashboardRepository(),
        media_statistics=lambda _name: mocked_stats,
    )
    ret = dashboard_endpoint.statistic(name="ugreen", service=service, _=None)

    assert ret.movie_count == 11
    assert ret.tv_count == 22
    assert ret.user_count == 3
    assert ret.episode_count is None


@pytest.mark.skipif(
    dashboard_endpoint is None,
    reason="dashboard endpoint dependencies are missing",
)
def test_statistic_mixed_episode_count():
    """
    部分媒体服务提供集数时，只累加已知数量并兼容缺失值。
    """
    mocked_stats = [
        schemas.Statistic(movie_count=10, tv_count=20, episode_count=None, user_count=2),
        schemas.Statistic(movie_count=1, tv_count=2, episode_count=6, user_count=1),
    ]
    from app.application.dashboard import DashboardQueryService

    service = DashboardQueryService(
        repository=_DashboardRepository(),
        media_statistics=lambda _name: mocked_stats,
    )
    ret = dashboard_endpoint.statistic(name="all", service=service, _=None)

    assert ret.movie_count == 11
    assert ret.tv_count == 22
    assert ret.user_count == 3
    assert ret.episode_count == 6
