"""
TMDB 模块同步与异步公开能力的业务决策一致性测试。
"""

import asyncio
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, Mock, call

import pytest

from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.domain.metainfo import MetaInfoPath
from app.modules.themoviedb import TheMovieDbModule
from app.modules.themoviedb.tmdbv3api.exceptions import TMDbConnectionError
from app.schemas.category import ClassificationEnrichmentRequest, ClassificationIdentityFacts
from app.schemas.types import MediaSource, MediaType


def _module_with_clients() -> TheMovieDbModule:
    """
    构造不触发模块生命周期、只注入测试客户端的 TMDB 模块。
    """
    module = object.__new__(TheMovieDbModule)
    module.tmdb = Mock()
    module.cache = Mock()
    module.category = Mock()
    return module


def _movie_info(tmdbid: int = 10) -> dict:
    """
    构造可投影为 MediaInfo 的最小电影详情。
    """
    return {
        "id": tmdbid,
        "media_type": MediaType.MOVIE,
        "title": "测试电影",
        "release_date": "2024-02-03",
        "genres": [{"id": 18, "name": "剧情"}],
    }


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, (True, "")),
        (503, (False, "无法连接 tmdb.example，错误码：503")),
        (None, (False, "tmdb.example 网络连接失败")),
    ],
)
def test_tmdb_connection_check_reports_http_and_network_failures(
    monkeypatch: pytest.MonkeyPatch,
    status_code: Optional[int],
    expected: tuple[bool, str],
) -> None:
    """
    连接检查应区分认证成功、服务端错误和没有 HTTP 响应。
    """
    response = Mock(status_code=status_code) if status_code is not None else None
    request = Mock()
    request.get_res.return_value = response
    request_factory = Mock(return_value=request)
    settings = {
        "NORMAL_USER_AGENT": "test-agent",
        "PROXY": None,
        "TMDB_API_DOMAIN": "tmdb.example",
        "TMDB_API_KEY": "test-key",
    }
    monkeypatch.setattr("app.modules.themoviedb.RequestUtils", request_factory)
    monkeypatch.setattr("app.modules.themoviedb.get_runtime_setting", settings.__getitem__)

    assert _module_with_clients().test() == expected
    request_factory.assert_called_once_with(ua="test-agent", proxies=None)
    request.get_res.assert_called_once_with(
        "https://tmdb.example/3/movie/550?api_key=test-key"
    )


@pytest.mark.parametrize(
    ("tmdb_id", "expected_calls"),
    [
        ("invalid-id", 0),
        ("129", 1),
    ],
)
def test_tmdb_enrichment_rejects_invalid_or_missing_details(
    tmdb_id: str,
    expected_calls: int,
) -> None:
    """
    非数字身份或未取得详情时不能向分类规则提供推测的事实。
    """
    module = _module_with_clients()
    module.tmdb_info = Mock(return_value=None)
    request = ClassificationEnrichmentRequest(
        identity=ClassificationIdentityFacts(
            media_source=MediaSource.Douban.value,
            media_id="1291561",
        ),
        media_type=MediaType.MOVIE.value,
        missing_fields=["media.countries"],
        external_ids={MediaSource.TMDB.value: tmdb_id},
        policy_revision=3,
        timeout_seconds=2.5,
    )

    assert module.get_media_classification_facts(request) is None
    assert module.tmdb_info.call_count == expected_calls
    if expected_calls:
        module.tmdb_info.assert_called_once_with(tmdbid=129, mtype=MediaType.MOVIE)


def test_recognize_sync_async_share_identity_cache_and_result_decisions() -> None:
    """
    显式 TMDB 身份在双入口应产生相同查询、缓存写入和媒体结果。
    """
    module = _module_with_clients()
    info = _movie_info()
    module.tmdb.get_info.return_value = info
    module.tmdb.async_get_info = AsyncMock(return_value=info)
    module.category.get_movie_category.return_value = "剧情片"
    sync_meta = MetaBase("测试电影 2024")
    async_meta = MetaBase("测试电影 2024")

    sync_result = module.recognize_media(
        meta=sync_meta,
        mtype=MediaType.MOVIE,
        media_source=MediaSource.TMDB,
        media_id="10",
        cache=False,
    )
    async_result = asyncio.run(
        module.async_recognize_media(
            meta=async_meta,
            mtype=MediaType.MOVIE,
            media_source=MediaSource.TMDB,
            media_id="10",
            cache=False,
        )
    )

    assert sync_result is not None
    assert async_result is not None
    assert (
        sync_result.media_source,
        sync_result.media_id,
        sync_result.title,
        sync_result.year,
        sync_result.category,
        sync_result.recognize_cache_hit,
    ) == (
        async_result.media_source,
        async_result.media_id,
        async_result.title,
        async_result.year,
        async_result.category,
        async_result.recognize_cache_hit,
    )
    module.tmdb.get_info.assert_called_once_with(
        mtype=MediaType.MOVIE, tmdbid=10, raise_on_connection_error=True
    )
    module.tmdb.async_get_info.assert_awaited_once_with(
        mtype=MediaType.MOVIE, tmdbid=10, raise_on_connection_error=True
    )
    assert sync_meta.media_source == async_meta.media_source == MediaSource.TMDB
    assert sync_meta.media_id == async_meta.media_id == "10"
    assert module.cache.update.call_args_list == [
        call(sync_meta, info),
        call(async_meta, info),
    ]


def test_recognize_sync_async_pass_episode_group_as_group_id() -> None:
    """
    剧集组 ID 应按 TmdbApi 的 group_id 参数在双入口转发。
    """
    module = _module_with_clients()
    info = _movie_info()
    group_id = "5ad0ec240e0a26303f00d84d"
    module.tmdb.get_info.return_value = info
    module.tmdb.async_get_info = AsyncMock(return_value=info)
    module.tmdb.get_tv_group_seasons.return_value = []
    module.tmdb.async_get_tv_group_seasons = AsyncMock(return_value=[])
    module.category.get_movie_category.return_value = "剧情片"

    module.recognize_media(
        mtype=MediaType.MOVIE,
        media_source=MediaSource.TMDB,
        media_id="10",
        episode_group=group_id,
        cache=False,
    )
    asyncio.run(
        module.async_recognize_media(
            mtype=MediaType.MOVIE,
            media_source=MediaSource.TMDB,
            media_id="10",
            episode_group=group_id,
            cache=False,
        )
    )

    module.tmdb.get_tv_group_seasons.assert_called_once_with(group_id=group_id)
    module.tmdb.async_get_tv_group_seasons.assert_awaited_once_with(
        group_id=group_id
    )


def test_recognize_sync_async_share_negative_cache_short_circuit() -> None:
    """
    负缓存命中时双入口都不得继续访问 TMDB 客户端。
    """
    module = _module_with_clients()
    module.tmdb.async_get_info = AsyncMock()
    module.tmdb.async_match = AsyncMock()
    module.cache.get.side_effect = [
        {"title": None},
        {"title": None},
    ]
    sync_meta = MetaBase("负缓存电影 2026")
    async_meta = MetaBase("负缓存电影 2026")
    sync_meta.name = "负缓存电影"
    async_meta.name = "负缓存电影"

    sync_result = module.recognize_media(
        meta=sync_meta, media_source=MediaSource.TMDB, cache=True
    )
    async_result = asyncio.run(
        module.async_recognize_media(
            meta=async_meta, media_source=MediaSource.TMDB, cache=True
        )
    )

    assert sync_result is None
    assert async_result is None
    assert module.cache.get.call_args_list == [call(sync_meta), call(async_meta)]
    module.tmdb.get_info.assert_not_called()
    module.tmdb.async_get_info.assert_not_awaited()
    module.tmdb.match.assert_not_called()
    module.tmdb.async_match.assert_not_awaited()
    module.cache.update.assert_not_called()


def test_recognize_sync_async_share_identity_connection_failure() -> None:
    """
    显式身份查询连接失败时双入口都应失败且不得写入负缓存。
    """
    module = _module_with_clients()
    sync_lookup = Mock(side_effect=TMDbConnectionError("offline"))
    async_lookup = AsyncMock(side_effect=TMDbConnectionError("offline"))
    module._get_info_by_tmdbid = sync_lookup
    module._async_get_info_by_tmdbid = async_lookup
    sync_meta = MetaBase("连接失败电影 2026")
    async_meta = MetaBase("连接失败电影 2026")

    sync_result = module.recognize_media(
        meta=sync_meta,
        mtype=MediaType.MOVIE,
        media_source=MediaSource.TMDB,
        media_id="10",
        cache=False,
    )
    async_result = asyncio.run(
        module.async_recognize_media(
            meta=async_meta,
            mtype=MediaType.MOVIE,
            media_source=MediaSource.TMDB,
            media_id="10",
            cache=False,
        )
    )

    assert sync_result is None
    assert async_result is None
    sync_lookup.assert_called_once_with(
        tmdbid=10, mtype=MediaType.MOVIE, meta=sync_meta
    )
    async_lookup.assert_awaited_once_with(
        tmdbid=10, mtype=MediaType.MOVIE, meta=async_meta
    )
    module.cache.update.assert_not_called()


def test_name_match_sync_async_share_ordered_fallback_plan() -> None:
    """
    电视剧名称识别的带季查询与无年份回退在双入口应完全同序。
    """
    module = _module_with_clients()
    meta = MetaBase("测试剧 S02 2024")
    meta.name = "测试剧"
    meta.type = MediaType.TV
    meta.year = "2024"
    meta.begin_season = 2
    result = {"id": 20}
    module.tmdb.match.side_effect = [None, result]
    module.tmdb.async_match = AsyncMock(side_effect=[None, result])
    group_seasons = [{"order": 2, "episodes": []}]

    sync_result = module._search_by_name(meta.name, meta, group_seasons)
    async_result = asyncio.run(
        module._async_search_by_name(meta.name, meta, group_seasons)
    )

    assert sync_result == async_result == result
    expected_calls = [
        call(
            name="测试剧",
            year="2024",
            mtype=MediaType.TV,
            season_year="2024",
            season_number=2,
            group_seasons=group_seasons,
        ),
        call(name="测试剧", soft_year="2024", mtype=MediaType.TV),
    ]
    assert module.tmdb.match.call_args_list == expected_calls
    assert module.tmdb.async_match.call_args_list == expected_calls


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize(
    ("title", "matched_name", "expected_names"),
    [
        (
            "虚构远征The.Great.Unknown",
            "The Great Unknown",
            ["虚构远征The", "Great Unknown", "The Great Unknown"],
        ),
        (
            "虛構遠征The.Great.Unknown",
            "虚构远征",
            ["虛構遠征The", "虚构远征The", "Great Unknown", "The Great Unknown", "虛構遠征", "虚构远征"],
        ),
        ("虚构远征An.Ocean.Away", "An Ocean Away", ["虚构远征An", "Ocean Away", "An Ocean Away"]),
        ("虚构远征A.New.World", "A New World", ["虚构远征A", "New World", "A New World"]),
        ("虚构远征The.Great.Unknown", "虚构远征The", ["虚构远征The"]),
        ("虚构远征The.Great.Unknown", "Great Unknown", ["虚构远征The", "Great Unknown"]),
        ("虚构远征.The.Great.Unknown", None, ["虚构远征", "The Great Unknown"]),
        ("虚构远征Plus.Great.Unknown", None, ["虚构远征Plus", "Great Unknown"]),
        ("虚构远征The", None, ["虚构远征The"]),
        ("虚构远征The.Great", None, ["虚构远征The", "Great"]),
    ],
)
def test_recognize_joined_bilingual_title_fallback(
    use_async: bool, title: str, matched_name: Optional[str], expected_names: list[str],
) -> None:
    """
    中英文紧贴时补试完整英文名和去掉冠词的中文名，原候选命中则不回退。

    :param use_async: 是否调用异步公开识别入口
    :param title: 模拟整理源文件的片名部分
    :param matched_name: 离线 TMDB 客户端接受的唯一名称，为空时均不命中
    :param expected_names: 按首次查询排序的名称列表
    """
    module = _module_with_clients()
    meta = MetaInfoPath(Path(f"{title}.2026.S01E21.2160p.WEB-DL.H265.mkv"))
    info = {
        "id": 20,
        "media_type": MediaType.TV,
        "name": "虚构远征",
        "first_air_date": "2026-01-01",
        "genres": [{"id": 18, "name": "剧情"}],
    }

    def match(name: str, **kwargs: object) -> Optional[dict[str, object]]:
        """
        模拟客户端只接受指定名称，并检查查询保留媒体类型、年份和季号。

        :param name: 当前查询的名称
        :param kwargs: TMDB 匹配参数
        :return: 匹配时返回剧集详情，否则为空
        """
        assert kwargs["mtype"] == MediaType.TV
        if "year" in kwargs:
            assert (kwargs["year"], kwargs["season_number"]) == ("2026", 1)
        else:
            assert kwargs["soft_year"] == "2026"
        return info if name == matched_name else None

    if use_async:
        client = module.tmdb.async_match = AsyncMock(side_effect=match)
        result = asyncio.run(module.async_recognize_media(meta=meta, media_source=MediaSource.TMDB, cache=False))
    else:
        client = module.tmdb.match
        client.side_effect = match
        result = module.recognize_media(meta=meta, media_source=MediaSource.TMDB, cache=False)

    assert list(dict.fromkeys(query.kwargs["name"] for query in client.call_args_list)) == expected_names
    assert (meta.year, meta.begin_season, meta.begin_episode) == ("2026", 1, 21)
    if matched_name:
        assert result is not None
        assert result.tmdb_id == 20
    else:
        assert result is None


def test_media_search_sync_async_share_combination_and_sorting() -> None:
    """
    未知类型且有年份时，双入口应合并电影和电视剧并按日期倒序。
    """
    module = _module_with_clients()
    meta = MetaBase("同名作品 2024")
    meta.name = "同名作品"
    meta.type = MediaType.UNKNOWN
    meta.year = "2024"
    movie = _movie_info(30)
    tv = {
        "id": 31,
        "media_type": MediaType.TV,
        "name": "同名作品",
        "first_air_date": "2024-08-01",
    }
    module.tmdb.search_movies.return_value = [movie]
    module.tmdb.search_tvs.return_value = [tv]
    module.tmdb.async_search_movies = AsyncMock(return_value=[movie])
    module.tmdb.async_search_tvs = AsyncMock(return_value=[tv])

    sync_result = module.search_medias(meta, media_source=MediaSource.TMDB)
    async_result = asyncio.run(
        module.async_search_medias(meta, media_source=MediaSource.TMDB)
    )

    assert sync_result is not None
    assert async_result is not None
    assert [item.tmdb_id for item in sync_result] == [31, 30]
    assert [item.tmdb_id for item in async_result] == [31, 30]
    module.tmdb.search_movies.assert_called_once_with("同名作品", "2024")
    module.tmdb.search_tvs.assert_called_once_with("同名作品", "2024")
    module.tmdb.async_search_movies.assert_awaited_once_with("同名作品", "2024")
    module.tmdb.async_search_tvs.assert_awaited_once_with("同名作品", "2024")


@pytest.mark.parametrize("media_source,recognize_source", [
    ("themoviedb", "themoviedb"),
    ("themoviedb", "douban"),
    ("douban", "themoviedb"),
])
@pytest.mark.parametrize("media_type", [MediaType.MOVIE, MediaType.TV])
def test_obtain_images_sync_async_share_query_and_mapping(
    monkeypatch: pytest.MonkeyPatch, media_source: str, recognize_source: str, media_type: MediaType,
) -> None:
    """
    图片补全双入口应选择同一接口、语言参数和最佳图片映射。
    """
    module = _module_with_clients()
    monkeypatch.setattr("app.modules.themoviedb.get_runtime_setting", lambda key: (
        recognize_source if key == "RECOGNIZE_SOURCE" else lambda path: f"https://images.test{path}"
    ))
    images = {
        "posters": [{"file_path": "/poster.jpg", "vote_average": 8}],
        "backdrops": [{"file_path": "/backdrop.jpg", "vote_average": 7}],
        "logos": [{"file_path": "/logo.png", "vote_average": 6}],
    }
    module.tmdb.get_movie_images.return_value = images
    module.tmdb.async_get_movie_images = AsyncMock(return_value=images)
    module.tmdb.get_tv_images.return_value = images
    module.tmdb.async_get_tv_images = AsyncMock(return_value=images)
    sync_media = MediaInfo(tmdb_info=_movie_info(40))
    async_media = MediaInfo(tmdb_info=_movie_info(40))
    sync_media.original_language = "ja"
    async_media.original_language = "ja"
    for media in (sync_media, async_media):
        media.media_source = media_source
        media.type = media_type

    sync_result = module.obtain_images(sync_media)
    async_result = asyncio.run(module.async_obtain_images(async_media))

    assert sync_result is sync_media
    assert async_result is async_media
    assert sync_media.poster_path == async_media.poster_path
    assert sync_media.backdrop_path == async_media.backdrop_path
    assert sync_media.logo_path == async_media.logo_path
    assert sync_media.poster_path == "https://images.test/poster.jpg"
    assert sync_media.backdrop_path == "https://images.test/backdrop.jpg"
    assert sync_media.logo_path == "https://images.test/logo.png"
    method = "get_movie_images" if media_type == MediaType.MOVIE else "get_tv_images"
    getattr(module.tmdb, method).assert_called_once_with(40, original_language="ja")
    getattr(module.tmdb, f"async_{method}").assert_awaited_once_with(40, original_language="ja")


@pytest.mark.parametrize("media_type", [MediaType.MOVIE, MediaType.TV])
@pytest.mark.parametrize(
    "appended", ["complete", "partial", "absent", "mismatched_id", "mismatched_type", "fanart"],
)
def test_obtain_images_reuses_matching_detail_before_requesting_more(
    monkeypatch: pytest.MonkeyPatch, media_type: MediaType, appended: str,
) -> None:
    """
    复用同一作品的详情图片，仅在仍缺图时查询专用接口，并保留 Fanart 已选出的图片。
    """
    module = _module_with_clients()
    runtime = {
        "RECOGNIZE_SOURCE": "themoviedb",
        "TMDB_LOCALE": "zh-CN",
        "TMDB_IMAGE_URL": "https://images.test{}".format,
    }
    monkeypatch.setattr("app.modules.themoviedb.get_runtime_setting", runtime.__getitem__)
    info = _movie_info(40) if media_type == MediaType.MOVIE else {
        "id": 40, "media_type": MediaType.TV, "name": "测试剧",
    }
    info["original_language"] = "ja"
    attached = {
        "posters": [{"file_path": "/detail-poster.jpg"}],
        "logos": [
            {"file_path": "/en-logo.png", "iso_639_1": "en", "vote_average": 9},
            {"file_path": "/detail-logo.png", "iso_639_1": "zh", "iso_3166_1": "CN"},
        ],
    }
    if appended != "partial":
        attached["backdrops"] = [{"file_path": "/detail-backdrop.jpg"}]
    if appended != "absent":
        info["images"] = attached
    fallback = {
        "posters": [{"file_path": "/fallback-poster.jpg"}],
        "backdrops": [{"file_path": "/fallback-backdrop.jpg"}],
        "logos": [{"file_path": "/fallback-logo.png", "iso_639_1": "en"}],
    }
    movie_images = (media_type == MediaType.MOVIE) != (appended == "mismatched_type")
    method = "get_movie_images" if movie_images else "get_tv_images"
    sync_images = getattr(module.tmdb, method)
    sync_images.return_value = fallback
    async_images = AsyncMock(return_value=fallback)
    setattr(module.tmdb, f"async_{method}", async_images)
    module.tmdb.get_info.return_value = info
    module.tmdb.async_get_info = AsyncMock(return_value=info)
    module.category.get_movie_category.return_value = "测试分类"
    module.category.get_tv_category.return_value = "测试分类"
    sync_media = module.recognize_media(mtype=media_type, media_source=MediaSource.TMDB, media_id="40", cache=False)
    async_media = asyncio.run(module.async_recognize_media(
        mtype=media_type, media_source=MediaSource.TMDB, media_id="40", cache=False,
    ))
    assert sync_media is not None
    assert async_media is not None
    for media in (sync_media, async_media):
        if appended == "mismatched_id":
            media.tmdb_id = 41
        if appended == "mismatched_type":
            media.type = MediaType.TV if media_type == MediaType.MOVIE else MediaType.MOVIE
        if appended == "fanart":
            media.logo_path = "https://fanart.test/logo.png"
            media.logo_language = "ja"

    assert module.obtain_images(sync_media) is sync_media
    assert asyncio.run(module.async_obtain_images(async_media)) is async_media

    reuse = appended in {"complete", "partial", "fanart"}
    for media in (sync_media, async_media):
        poster = "detail" if reuse else "fallback"
        backdrop = "detail" if appended in {"complete", "fanart"} else "fallback"
        assert media.poster_path == f"https://images.test/{poster}-poster.jpg"
        assert media.backdrop_path == f"https://images.test/{backdrop}-backdrop.jpg"
        if appended == "fanart":
            assert media.logo_path == "https://fanart.test/logo.png"
            assert media.logo_language == "ja"
        else:
            logo = "detail" if reuse else "fallback"
            assert media.logo_path == f"https://images.test/{logo}-logo.png"
            assert media.logo_language == ("zh-CN" if reuse else "en")
    if appended in {"complete", "fanart"}:
        sync_images.assert_not_called()
        async_images.assert_not_awaited()
    else:
        tmdbid = 41 if appended == "mismatched_id" else 40
        sync_images.assert_called_once_with(tmdbid, original_language="ja")
        async_images.assert_awaited_once_with(tmdbid, original_language="ja")


def test_pick_best_tmdb_logo_prefers_current_locale_then_falls_back() -> None:
    """
    Logo 选取应优先命中当前语言（精确地区 > 同语言码），缺失时回退英文或默认高分候选。
    """
    logos = [
        {"file_path": "/en-logo.png", "iso_639_1": "en", "vote_average": 9.5, "vote_count": 120},
        {"file_path": "/zh-tw-logo.png", "iso_639_1": "zh", "iso_3166_1": "TW", "vote_average": 6.0, "vote_count": 5},
        {"file_path": "/zh-cn-logo.png", "iso_639_1": "zh", "iso_3166_1": "CN", "vote_average": 5.0, "vote_count": 3},
        {"file_path": "/ja-logo.png", "iso_639_1": "ja", "vote_average": 8.0, "vote_count": 40},
    ]

    assert TheMovieDbModule._pick_best_tmdb_image(logos, preferred_locale="zh-CN") == "/zh-cn-logo.png"
    assert TheMovieDbModule._pick_best_tmdb_image(logos, preferred_locale="zh-TW") == "/zh-tw-logo.png"
    assert TheMovieDbModule._pick_best_tmdb_image(logos, preferred_locale="en-US") == "/en-logo.png"
    assert TheMovieDbModule._pick_best_tmdb_image(
        [
            {"file_path": "/en-logo.png", "iso_639_1": "en", "vote_average": 6.0, "vote_count": 10},
            {"file_path": "/ja-logo.png", "iso_639_1": "ja", "vote_average": 8.0, "vote_count": 50},
        ],
        preferred_locale="zh-CN",
    ) == "/en-logo.png"


def test_process_tmdb_images_records_selected_logo_language(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    TMDB 选出 Logo 时应同步记录 logo_language，方便客户端区分中文 Logo 与外语回退 Logo。
    """
    monkeypatch.setattr(
        "app.modules.themoviedb.get_runtime_setting",
        lambda key: (lambda path: f"https://images.test{path}") if key == "TMDB_IMAGE_URL" else "zh-CN",
    )
    zh_media = MediaInfo(tmdb_info=_movie_info(41))
    TheMovieDbModule._process_tmdb_images(
        zh_media,
        {
            "logos": [
                {"file_path": "/en-logo.png", "iso_639_1": "en", "vote_average": 9.0, "vote_count": 50},
                {"file_path": "/zh-logo.png", "iso_639_1": "zh", "iso_3166_1": "CN", "vote_average": 5.0, "vote_count": 2},
            ]
        },
    )
    assert zh_media.logo_path == "https://images.test/zh-logo.png"
    assert zh_media.logo_language == "zh-CN"

    en_media = MediaInfo(tmdb_info=_movie_info(42))
    TheMovieDbModule._process_tmdb_images(
        en_media,
        {
            "logos": [
                {"file_path": "/en-logo.png", "iso_639_1": "en", "vote_average": 9.0, "vote_count": 50},
            ]
        },
    )
    assert en_media.logo_path == "https://images.test/en-logo.png"
    assert en_media.logo_language == "en"


@pytest.mark.parametrize("media_source,recognize_source,tmdb_id,complete_images", [
    ("douban", "douban", None, False),
    ("douban", "douban", 40, False),
    ("douban", "douban", None, True),
    ("douban", "themoviedb", None, False),
    ("themoviedb", "douban", None, False),
    ("themoviedb", "themoviedb", None, False),
    ("themoviedb", "themoviedb", 40, True),
])
def test_obtain_images_sync_async_skip_ineligible_media(
    monkeypatch: pytest.MonkeyPatch, media_source: str, recognize_source: str,
    tmdb_id: Optional[int], complete_images: bool,
) -> None:
    """
    不适用来源、缺少 TMDB ID 或图片齐全时，双入口原样返回且不查询图片。
    """
    monkeypatch.setattr("app.modules.themoviedb.get_runtime_setting", lambda _key: recognize_source)
    module = _module_with_clients()
    media = MediaInfo()
    media.media_source = media_source
    media.tmdb_id = tmdb_id
    media.type = MediaType.TV
    media.poster_path = "/existing-poster.jpg"
    if complete_images:
        media.logo_path = "/existing-logo.png"
        media.backdrop_path = "/existing-backdrop.jpg"
    original = media.to_dict()

    assert module.obtain_images(media) is media
    assert asyncio.run(module.async_obtain_images(media)) is media
    assert media.to_dict() == original
    assert module.tmdb.mock_calls == []


def test_match_tmdbinfo_sync_async_prefer_imdb_and_fallback_only_with_name() -> None:
    """
    提供 IMDb 标识时优先精确查找；未命中仅在有名称时回退名称匹配。
    """
    module = _module_with_clients()
    imdb_hit = _movie_info(1101383)
    module.tmdb.match_by_imdb_id.return_value = imdb_hit
    module.tmdb.async_match_by_imdb_id = AsyncMock(return_value=imdb_hit)

    assert module.match_tmdbinfo(imdbid="tt27165187") == imdb_hit
    assert asyncio.run(module.async_match_tmdbinfo(imdbid="tt27165187")) == imdb_hit
    module.tmdb.match.assert_not_called()
    module.tmdb.async_match.assert_not_called()

    module.tmdb.match_by_imdb_id.return_value = None
    module.tmdb.async_match_by_imdb_id = AsyncMock(return_value=None)
    assert module.match_tmdbinfo(imdbid="tt27165187") is None
    assert asyncio.run(module.async_match_tmdbinfo(imdbid="tt27165187")) is None
    module.tmdb.match.assert_not_called()
    module.tmdb.async_match.assert_not_called()

    name_hit = _movie_info(42)
    module.tmdb.match.return_value = name_hit
    module.tmdb.async_match = AsyncMock(return_value=name_hit)
    assert module.match_tmdbinfo(name="逃出绝命街", imdbid="tt27165187") == name_hit
    assert asyncio.run(module.async_match_tmdbinfo(name="逃出绝命街", imdbid="tt27165187")) == name_hit
    module.tmdb.match.assert_called_once()
    module.tmdb.async_match.assert_awaited_once()
