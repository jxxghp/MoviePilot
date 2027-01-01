"""
验证媒体识别模块的缓存策略、来源及异常回退。
"""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.modules.douban import DoubanModule
from app.modules.themoviedb import TheMovieDbModule
from app.modules.themoviedb.scraper import TmdbScraper
from app.modules.themoviedb.tmdbapi import TmdbApi
from app.schemas.types import MediaSource, MediaType


def test_tmdb_cache_false_skips_cache_lookup() -> None:
    """
    cache=False 时应跳过缓存读取，但仍按正常流程查询 TMDB。
    """
    module = TheMovieDbModule()
    meta = MetaBase("测试电影")
    meta.name = "测试电影"
    meta.type = MediaType.MOVIE
    module.cache = Mock()
    module.tmdb = Mock()
    module.tmdb.get_info.return_value = {
        "id": 100,
        "media_type": MediaType.MOVIE,
        "title": "测试电影",
        "genres": [],
    }
    module.category = Mock()
    module.category.get_movie_category.return_value = None

    result = module.recognize_media(
        meta=meta,
        media_source=MediaSource.TMDB,
        media_id="100",
        cache=False,
    )

    assert isinstance(result, MediaInfo)
    assert result.tmdb_id == 100
    module.cache.get.assert_not_called()
    module.cache.update.assert_called_once()


def test_async_tmdb_cache_false_skips_cache_lookup() -> None:
    """
    异步 cache=False 时也应跳过缓存读取。
    """
    module = TheMovieDbModule()
    meta = MetaBase("测试电影")
    meta.name = "测试电影"
    meta.type = MediaType.MOVIE
    module.cache = Mock()
    module.tmdb = Mock()

    async def _async_get_info(**kwargs):
        return {
            "id": 101,
            "media_type": MediaType.MOVIE,
            "title": "测试电影",
            "genres": [],
        }

    module.tmdb.async_get_info = _async_get_info
    module.category = Mock()
    module.category.get_movie_category.return_value = None

    result = asyncio.run(
        module.async_recognize_media(
            meta=meta,
            media_source=MediaSource.TMDB,
            media_id="101",
            cache=False,
        )
    )

    assert isinstance(result, MediaInfo)
    assert result.tmdb_id == 101
    module.cache.get.assert_not_called()
    module.cache.update.assert_called_once()


def test_tmdb_recognize_does_not_fallback_to_match_web() -> None:
    """
    TMDB API 搜索无结果时，不应再回退抓取 TMDB 网站搜索页。
    """
    module = TheMovieDbModule()
    meta = MetaBase("No Match Movie")
    meta.name = "No Match Movie"
    meta.type = MediaType.MOVIE
    module.cache = Mock()
    module.tmdb = Mock()
    module.tmdb.match_web.side_effect = AssertionError("不应调用 TMDB 网站搜索")
    module._search_by_name = Mock(return_value=None)

    result = module.recognize_media(meta=meta, cache=False)

    assert result is None
    module._search_by_name.assert_called()
    module.tmdb.match_web.assert_not_called()


def test_async_tmdb_recognize_does_not_fallback_to_match_web() -> None:
    """
    异步 TMDB API 搜索无结果时，不应再回退抓取 TMDB 网站搜索页。
    """
    module = TheMovieDbModule()
    meta = MetaBase("No Match Movie")
    meta.name = "No Match Movie"
    meta.type = MediaType.MOVIE
    module.cache = Mock()
    module.tmdb = Mock()
    module.tmdb.async_match_web = AsyncMock(side_effect=AssertionError("不应调用 TMDB 网站搜索"))
    module._async_search_by_name = AsyncMock(return_value=None)

    result = asyncio.run(module.async_recognize_media(meta=meta, cache=False))

    assert result is None
    module._async_search_by_name.assert_called()
    module.tmdb.async_match_web.assert_not_called()


def test_tmdb_image_language_fallback_includes_current_en_null_and_original() -> None:
    """
    TMDB 图片查询应带上语言回退，避免当前语言没有图片时直接返回空。
    """
    with patch("app.modules.themoviedb.tmdbapi.settings") as mock_settings:
        mock_settings.TMDB_LOCALE = "zh"

        result = TmdbApi._build_include_image_language("ja")

    assert result == "zh,en,null,ja"


def test_tmdb_trending_filters_non_media_and_normalizes_media_type() -> None:
    """
    TMDB流行趋势应过滤人物项，并把字符串媒体类型转为内部枚举。
    """
    infos = [
        {"id": 100, "media_type": "movie", "title": "测试电影"},
        {"id": 101, "media_type": "tv", "name": "测试剧集"},
        {"id": 102, "media_type": "person", "name": "测试人物"},
        {"id": 103, "media_type": MediaType.MOVIE, "title": "枚举电影"},
    ]

    result = TmdbApi._normalize_trending_infos(infos)

    assert [info["id"] for info in result] == [100, 101, 103]
    assert result[0]["media_type"] == MediaType.MOVIE
    assert result[1]["media_type"] == MediaType.TV
    assert result[2]["media_type"] == MediaType.MOVIE


def test_tmdb_obtain_images_uses_language_fallback_and_picks_best() -> None:
    """
    obtain_images 应从图片接口回填缺失的海报和背景图。
    """
    module = TheMovieDbModule()
    module.tmdb = Mock()
    module.tmdb.get_movie_images.return_value = {
        "posters": [
            {"file_path": "/low-poster.jpg", "vote_average": 2, "vote_count": 10},
            {"file_path": "/best-poster.jpg", "vote_average": 8, "vote_count": 1},
        ],
        "backdrops": [
            {"file_path": "/best-backdrop.jpg", "vote_average": 7, "vote_count": 2},
        ],
    }
    mediainfo = MediaInfo(
        tmdb_id=100,
        type=MediaType.MOVIE,
        original_language="ja",
    )

    result = module.obtain_images(mediainfo)

    assert result is mediainfo
    module.tmdb.get_movie_images.assert_called_once_with(100, original_language="ja")
    assert mediainfo.poster_path.endswith("/best-poster.jpg")
    assert mediainfo.backdrop_path.endswith("/best-backdrop.jpg")


def test_tmdb_scraper_metadata_img_fetches_missing_main_images() -> None:
    """
    主媒体图片缺失时，刮削图片列表应先从 TMDB images 接口补齐。
    """
    scraper = TmdbScraper()
    scraper._meta_tmdb = Mock()
    scraper._meta_tmdb.get_movie_images.return_value = {
        "posters": [
            {"file_path": "/fallback-poster.jpg", "vote_average": 5},
        ],
        "backdrops": [
            {"file_path": "/fallback-backdrop.jpg", "vote_average": 4},
        ],
    }
    mediainfo = MediaInfo(
        tmdb_id=200,
        type=MediaType.MOVIE,
        original_language="en",
    )

    images = scraper.get_metadata_img(mediainfo)

    scraper._meta_tmdb.get_movie_images.assert_called_once_with(
        200,
        original_language="en",
    )
    assert "poster.jpg" in images
    assert "backdrop.jpg" in images


def test_preferred_tmdb_images_reject_unrelated_detail_and_display_logo(monkeypatch) -> None:
    """
    同号电影详情不能作为剧集候选，优先项缺图时不复用其它来源的展示图。
    """
    from app.runtime.config import settings

    monkeypatch.setattr(settings, "TMDB_SCRAP_ORIGINAL_IMAGE", False)
    module = object.__new__(TheMovieDbModule)
    module.scraper = TmdbScraper()
    client = Mock()
    module.scraper._meta_tmdb = client
    client.get_info.return_value = {"poster_path": "/tv.jpg"}
    client.get_tv_images.return_value = {"logos": []}
    media = MediaInfo(type=MediaType.TV, tmdb_id=42, scrape_source="themoviedb")
    media.tmdb_info = {"id": 42, "media_type": "movie", "poster_path": "/other.jpg"}
    media.logo_path = "https://artwork.invalid/display.png"
    media.backdrop_path = "https://artwork.invalid/wide.jpg"
    images = module.metadata_img(media, preferred_artwork=("poster", "logo"))
    assert images["poster.jpg"].endswith("/tv.jpg")
    assert images["backdrop.jpg"] == media.backdrop_path
    assert "logo.png" not in images
    client.get_info.assert_called_once_with(MediaType.TV, 42)
    client.get_tv_images.assert_called_once_with(42, original_language=media.original_language)


def test_tmdb_preferences_reuse_missing_image_response_and_preserve_defaults(monkeypatch) -> None:
    """
    补图响应可用于筛选，错误媒体详情和缺少尺寸的候选不覆盖已有默认图。
    """
    from app.runtime.config import settings

    monkeypatch.setattr(settings, "TMDB_SCRAP_ORIGINAL_IMAGE", False)
    module = object.__new__(TheMovieDbModule)
    module.scraper = TmdbScraper()
    client = Mock()
    module.scraper._meta_tmdb = client
    client.get_tv_images.return_value = {
        "posters": [{"file_path": "/unknown.jpg"}],
        "backdrops": [
            {"file_path": "/rated.jpg", "width": 1920, "height": 1080, "vote_average": 10},
            {"file_path": "/clean.png", "width": 1920, "height": 1080, "iso_639_1": None},
            {"file_path": "/large.jpg", "width": 3840, "height": 2160, "iso_639_1": None, "vote_average": 9},
        ],
    }
    media = MediaInfo(type=MediaType.TV, tmdb_id=42, scrape_source="themoviedb")
    media.poster_path = "https://artwork.invalid/poster.jpg"
    media.tmdb_info = {"id": 42, "media_type": "movie", "images": {
        "posters": [{"file_path": "/wrong.jpg", "width": 2000, "height": 3000}],
    }}
    preferences = {"poster_resolution": "high", "backdrop_resolution": "1080p", "textless_backdrop": True}
    images = module.metadata_img(media, artwork_preferences=preferences)
    assert images["poster.jpg"] == media.poster_path
    assert images["backdrop.png"].endswith("/clean.png")
    assert media.backdrop_path.endswith("/rated.jpg")
    assert len(client.mock_calls) == 1
    client.get_tv_images.assert_called_once_with(42, original_language=media.original_language)


def test_tmdb_preferences_keep_original_language_and_reuse_original_detail(monkeypatch) -> None:
    """
    原语言请求已带候选时按原语言筛选，缺少首选分辨率的背景图使用原语言默认地址。
    """
    from app.runtime.config import settings

    monkeypatch.setattr(settings, "TMDB_SCRAP_ORIGINAL_IMAGE", True)
    module = object.__new__(TheMovieDbModule)
    module.scraper = TmdbScraper()
    module.scraper._meta_tmdb = Mock()
    client = Mock()
    monkeypatch.setattr(module.scraper, "original_tmdb", lambda _media: client)
    client.get_info.return_value = {
        "poster_path": "/default.jpg", "backdrop_path": "/wide.jpg", "images": {
            "posters": [
                {"file_path": "/ja.png", "width": 1000, "height": 1500, "iso_639_1": "ja"},
                {"file_path": "/zh.jpg", "width": 2000, "height": 3000, "iso_639_1": "zh"},
            ],
            "backdrops": [{"file_path": "/small.jpg", "width": 1920, "height": 1080}],
        },
    }
    media = MediaInfo(type=MediaType.MOVIE, tmdb_id=42, original_language="ja", scrape_source="themoviedb")
    media.poster_path = "https://artwork.invalid/display.jpg"
    media.backdrop_path = "https://artwork.invalid/wide.jpg"
    images = module.metadata_img(media, artwork_preferences={"poster_resolution": "high", "backdrop_resolution": "4k"})
    assert images["poster.png"].endswith("/ja.png")
    assert images["backdrop.jpg"].endswith("/wide.jpg")
    assert not module.scraper._meta_tmdb.mock_calls
    client.get_info.assert_called_once_with(MediaType.MOVIE, 42)


def test_douban_prepare_search_names_deduplicates_simplified_name() -> None:
    """
    豆瓣候选名称应保留顺序，并去掉繁简转换后的重复项。
    """
    meta = MetaBase("流浪地球")
    meta.cn_name = "流浪地球"
    meta.en_name = "The Wandering Earth"

    assert DoubanModule._prepare_search_names(meta) == ["流浪地球", "The Wandering Earth"]


def test_douban_search_result_helper_preserves_season_title_rule() -> None:
    """
    豆瓣搜索结果 helper 应保留电视剧标题追加季号的旧逻辑。
    """
    meta = MetaBase("测试剧")
    meta.name = "测试剧"
    meta.type = MediaType.TV
    meta.begin_season = 2
    items = [
        {
            "type_name": MediaType.TV.value,
            "target": {
                "id": "200",
                "title": "测试剧",
                "type": "tv",
                "year": "2024",
            },
        },
        {
            "type_name": MediaType.MOVIE.value,
            "target": {
                "id": "201",
                "title": "测试剧 电影版",
                "type": "movie",
                "year": "2024",
            },
        },
    ]

    result = DoubanModule._build_search_medias_result(meta, items)

    assert len(result) == 1
    assert result[0].title == "测试剧 第二季"
    assert result[0].season == 2


def test_douban_process_search_results_preserves_special_season_zero() -> None:
    """
    豆瓣搜索匹配应把 season=0 当作明确季号，而不是默认回第 1 季。
    """
    result = {
        "items": [
            {
                "type_name": MediaType.TV.value,
                "target": {
                    "id": "200",
                    "title": "测试剧 S01",
                    "type": "tv",
                    "year": "2024",
                },
            },
            {
                "type_name": MediaType.TV.value,
                "target": {
                    "id": "201",
                    "title": "测试剧 S00",
                    "type": "tv",
                    "year": "2024",
                },
            },
        ]
    }

    matched = DoubanModule._process_search_results(
        result,
        "测试剧",
        mtype=MediaType.TV,
        year="2024",
        season=0,
    )

    assert matched["id"] == "201"


def test_search_result_builders_preserve_special_season_zero() -> None:
    """
    TMDB 与豆瓣搜索结果都必须携带显式特别季。
    """
    meta = MetaBase("测试剧")
    meta.name = "测试剧"
    meta.begin_season = 0
    meta.type = MediaType.TV

    tmdb_results = TheMovieDbModule._build_search_medias_result(
        meta,
        [{"id": 100, "name": "测试剧", "media_type": "tv", "first_air_date": "2024-01-01"}],
    )
    douban_results = DoubanModule._build_search_medias_result(
        meta,
        [
            {
                "type_name": MediaType.TV.value,
                "target": {"id": "200", "title": "测试剧", "type": "tv", "year": "2024"},
            }
        ],
    )

    assert tmdb_results[0].season == 0
    assert douban_results[0].season == 0


def test_tmdb_info_treats_special_season_zero_as_season_detail() -> None:
    """
    TV 的显式季 0 读取特别季，None 及电影的 0 读取媒体详情。
    """
    module = TheMovieDbModule()
    module.tmdb = Mock()
    module.tmdb.get_info.return_value = {"scope": "series"}
    module.tmdb.get_tv_season_detail.return_value = {"scope": "season", "season_number": 0}

    special = module.tmdb_info(tmdbid=100, mtype=MediaType.TV, season=0)
    series = module.tmdb_info(tmdbid=100, mtype=MediaType.TV, season=None)
    movie = module.tmdb_info(tmdbid=200, mtype=MediaType.MOVIE, season=0)

    assert special["scope"] == "season"
    assert series["scope"] == "series"
    assert movie["scope"] == "series"
    module.tmdb.get_tv_season_detail.assert_called_once_with(tmdbid=100, season=0)


def test_async_tmdb_info_treats_special_season_zero_as_season_detail() -> None:
    """
    异步 TMDB 接口必须与同步接口保持相同的季 0 契约。
    """
    module = TheMovieDbModule()
    module.tmdb = Mock()
    module.tmdb.async_get_info = AsyncMock(return_value={"scope": "series"})
    module.tmdb.async_get_tv_season_detail = AsyncMock(return_value={"scope": "season", "season_number": 0})

    special = asyncio.run(module.async_tmdb_info(tmdbid=100, mtype=MediaType.TV, season=0))
    series = asyncio.run(module.async_tmdb_info(tmdbid=100, mtype=MediaType.TV, season=None))
    movie = asyncio.run(module.async_tmdb_info(tmdbid=200, mtype=MediaType.MOVIE, season=0))

    assert special["scope"] == "season"
    assert series["scope"] == "series"
    assert movie["scope"] == "series"
    module.tmdb.async_get_tv_season_detail.assert_awaited_once_with(tmdbid=100, season=0)
