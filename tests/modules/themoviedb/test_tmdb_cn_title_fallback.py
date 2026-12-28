"""
验证 TMDB 中文标题回退优先级：官方译名与简体原名优先于中国区别名。
"""

from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.themoviedb.tmdbapi import TmdbApi
from app.schemas.types import MediaType


def _make_api(language: str = "zh") -> tuple[TmdbApi, MagicMock, MagicMock]:
    """
    构造不触发真实网络请求的 TmdbApi 测试实例及其 movie/tv 桩对象。
    """
    api = TmdbApi.__new__(TmdbApi)
    api.tmdb = MagicMock()
    api.tmdb.language = language
    movie_mock = MagicMock()
    tv_mock = MagicMock()
    api.movie = movie_mock
    api.tv = tv_mock
    return api, movie_mock, tv_mock


def _tv_257161_payload(
    *,
    name: str = "Amazing Night",
    original_name: str = "Amazing Night",
    translations: Optional[list[dict[str, Any]]] = None,
    alternative_titles: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """
    构造 TMDB 257161（喜人奇妙夜）场景的电视剧详情载荷。
    """
    return {
        "id": 257161,
        "media_type": MediaType.TV,
        "name": name,
        "original_name": original_name,
        "original_language": "zh",
        "first_air_date": "2024-06-28",
        "genres": [],
        "translations": {
            "translations": (
                [
                    {
                        "iso_3166_1": "US",
                        "iso_639_1": "en",
                        "data": {"name": "Amazing Night"},
                    },
                    {
                        "iso_3166_1": "CN",
                        "iso_639_1": "zh",
                        "data": {"name": "喜人奇妙夜"},
                    },
                ]
                if translations is None
                else translations
            )
        },
        "alternative_titles": {
            "results": (
                [
                    {"iso_3166_1": "CN", "title": "喜奇"},
                    {"iso_3166_1": "CN", "title": "喜夜"},
                ]
                if alternative_titles is None
                else alternative_titles
            )
        },
    }


def test_tv_zh_cn_translation_takes_precedence_over_cn_alias() -> None:
    """
    当 TMDB 返回英文展示名时，应优先使用 zh-CN 官方译名，而非中国区别名第一项。
    """
    api, _, tv_mock = _make_api("zh")
    tv_mock.details.return_value = _tv_257161_payload()

    result = api.get_info(MediaType.TV, 257161)

    assert result is not None
    assert result["name"] == "喜人奇妙夜"
    assert "喜奇" in result["names"]


@pytest.mark.asyncio
async def test_async_tv_zh_cn_translation_takes_precedence_over_cn_alias() -> None:
    """
    异步详情路径应与同步路径保持一致，优先选用 zh-CN 译名。
    """
    api, _, tv_mock = _make_api("zh")
    tv_mock.async_details = AsyncMock(return_value=_tv_257161_payload())

    result = await api.async_get_info(MediaType.TV, 257161)

    assert result is not None
    assert result["name"] == "喜人奇妙夜"


def test_movie_zh_cn_translation_takes_precedence_over_cn_alias() -> None:
    """
    电影详情在返回非中文标题时也应优先选用 zh-CN 官方译名而非别名。
    """
    api, movie_mock, _ = _make_api("zh-CN")
    movie_mock.details.return_value = {
        "id": 90001,
        "media_type": MediaType.MOVIE,
        "title": "Wandering Earth",
        "original_title": "Wandering Earth",
        "original_language": "zh",
        "release_date": "2024-01-01",
        "genres": [],
        "translations": {
            "translations": [
                {
                    "iso_3166_1": "CN",
                    "iso_639_1": "cn",
                    "data": {"title": ""},
                },
                {
                    "iso_3166_1": "CN",
                    "iso_639_1": "zh",
                    "data": {"title": "流浪地球"},
                },
            ]
        },
        "alternative_titles": {
            "titles": [
                {"iso_3166_1": "CN", "title": "小破球"},
            ]
        },
    }

    result = api.get_info(MediaType.MOVIE, 90001)

    assert result is not None
    assert result["title"] == "流浪地球"


@pytest.mark.parametrize(
    ("language", "title"),
    [("zh", "  "), ("zh", "Amazing Night"), ("cn", "粵語譯名")],
)
def test_zh_sg_translation_takes_precedence_when_zh_cn_missing(language: str, title: str) -> None:
    """
    中国区空白、外文或其他语种的译名不能盖过有效的 zh-SG 译名。
    """
    api, _, tv_mock = _make_api("zh")
    tv_mock.details.return_value = _tv_257161_payload(
        translations=[
            {"iso_3166_1": "CN", "iso_639_1": language, "data": {"name": title}},
            {"iso_3166_1": "SG", "iso_639_1": "zh", "data": {"name": " 喜人奇妙夜 "}},
        ]
    )

    result = api.get_info(MediaType.TV, 257161)

    assert result is not None
    assert result["name"] == "喜人奇妙夜"


def test_simplified_original_name_takes_precedence_over_cn_alias() -> None:
    """
    无中文官方译名时，简体中文原名应优先于中国区简称别名。
    """
    api, _, tv_mock = _make_api("zh")
    tv_mock.details.return_value = _tv_257161_payload(
        original_name="喜人奇妙夜",
        translations=[
            {"iso_3166_1": "US", "iso_639_1": "en", "data": {"name": "Amazing Night"}},
        ],
    )

    result = api.get_info(MediaType.TV, 257161)

    assert result is not None
    assert result["name"] == "喜人奇妙夜"


def test_foreign_or_traditional_original_still_falls_back_to_cn_alias_then_sg_title() -> None:
    """
    外语片与繁体原名作品在缺少 zh-CN/zh-SG 译名时，保留中国区简体别名与 sg_title 回退。
    """
    api, _, tv_mock = _make_api("zh")
    tv_mock.details.return_value = _tv_257161_payload(
        name="Someday or One Day",
        original_name="想見你",
        translations=[],
        alternative_titles=[{"iso_3166_1": "CN", "title": "想见你"}],
    )
    with_alias = api.get_info(MediaType.TV, 257161)
    assert with_alias is not None
    assert with_alias["name"] == "想见你"

    tv_mock.details.return_value = _tv_257161_payload(
        name="Someday or One Day",
        original_name="想見你",
        translations=[],
        alternative_titles=[],
    )
    without_alias = api.get_info(MediaType.TV, 257161)
    assert without_alias is not None
    assert without_alias["name"] == "想見你"


def test_non_chinese_locale_does_not_override_title() -> None:
    """
    非中文语言配置下不应覆盖 TMDB 返回的英文展示名。
    """
    api, _, tv_mock = _make_api("en-US")
    tv_mock.details.return_value = _tv_257161_payload()

    result = api.get_info(MediaType.TV, 257161)

    assert result is not None
    assert result["name"] == "Amazing Night"


def test_existing_chinese_display_name_is_preserved() -> None:
    """
    已有中文展示名时保留上游选择，译名与别名仍参与搜索匹配。
    """
    api, _, tv_mock = _make_api("zh-CN")
    tv_mock.details.return_value = _tv_257161_payload(name="喜人奇妙夜 第三季")

    result = api.get_info(MediaType.TV, 257161)

    assert result is not None
    assert result["name"] == "喜人奇妙夜 第三季"
    assert {"喜人奇妙夜", "喜奇", "喜夜"}.issubset(result["names"])
