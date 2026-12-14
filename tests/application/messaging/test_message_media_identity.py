"""
验证消息上下文的规范媒体身份与辅助展示标识。
"""

import pytest

from app.application.messaging.message import TemplateContextBuilder
from app.application.messaging.template.sandbox import render_field
from app.domain.context import MediaInfo, MusicInfo
from app.schemas.types import MediaSource, MediaType


def test_message_context_contains_primary_and_auxiliary_media_fields() -> None:
    """
    消息上下文应区分规范主身份与仅供展示的辅助来源 ID。
    """
    context = {}
    media = MediaInfo(
        media_source=MediaSource.AniList,
        media_id="170942",
        type=MediaType.TV,
        title="测试动画",
        tmdb_id=24680,
        douban_id="35000000",
        bangumi_id=499390,
        anilist_id=170942,
    )

    TemplateContextBuilder._add_media_info(context, media)

    assert context["tmdbid"] == 24680
    assert context["doubanid"] == "35000000"
    assert context["bangumiid"] == 499390
    assert context["anilistid"] == 170942
    assert context["media_source"] == "anilist"
    assert context["media_id"] == "170942"
    assert "detail_link" not in context
    notification = TemplateContextBuilder().build(mediainfo=media, aggregate_music_album=True)
    assert notification["detail_link"] == "https://anilist.co/anime/170942"
    assert "mediaid_prefix" not in media.to_dict()
    assert media.to_dict()["media_id"] == "170942"


@pytest.mark.parametrize(("source", "identifier", "expected"), [
    (MediaSource.Douban, "1292052", "https://movie.douban.com/subject/1292052"),
    (MediaSource.IMDb, "tt0111161", "https://www.imdb.com/title/tt0111161"),
    (MediaSource.TMDB, "278", "https://www.themoviedb.org/movie/278"),
    (MediaSource.Bangumi, "123", "https://bgm.tv/subject/123"),
    (MediaSource.TVDB, "123", "https://thetvdb.com/search?query=123"),
    (MediaSource("plugin_source"), "123", ""),
])
def test_primary_detail_link_in_notification(source: MediaSource, identifier: str, expected: str) -> None:
    """
    主来源决定扁平和对象详情页，辅助 ID 不会改变跳转目标，未知来源不生成链接。
    """
    media = MediaInfo(media_source=source, media_id=identifier, type=MediaType.MOVIE, anilist_id=456)
    context = TemplateContextBuilder().build(mediainfo=media, aggregate_music_album=True)
    assert render_field("{{ detail_link }}|{{ __mediainfo__.detail_link }}", context) == f"{expected}|{expected}"
    assert render_field("{{ imdb_url }}{{ douban_url }}", context) == ""


@pytest.mark.parametrize("link", ["https://music.douban.com/subject/123/", "https://music.example/work/xyz?lang=zh#track"])
def test_music_detail_link_projection(link: str) -> None:
    """
    音乐来源的详情页地址在顶层与对象属性中一致，支持自定义来源。
    """
    media = MusicInfo(title="歌曲", detail_link=link)
    context = TemplateContextBuilder().build(mediainfo=media, aggregate_music_album=True)
    assert render_field("{{ detail_link }}|{{ __mediainfo__.detail_link }}", context) == f"{link}|{link}"


def test_media_info_preserves_plugin_source_identity() -> None:
    """
    核心媒体对象应保留格式合法的插件自定义来源。
    """
    media = MediaInfo(
        media_source="plugin_source",
        media_id="custom-100",
        type=MediaType.MOVIE,
        title="插件电影",
    )

    assert media.media_source == MediaSource("plugin_source")
    assert media.media_id == "custom-100"
    assert media.to_dict()["media_source"] == "plugin_source"
