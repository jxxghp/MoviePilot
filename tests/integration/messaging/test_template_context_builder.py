#!/usr/bin/env python
# -*- coding:utf-8 -*-
"""
TemplateContextBuilder 的并发安全单元测试。

历史上 builder 持有 ``self._context`` 实例字段，``build()`` 内 ``clear()`` →
``_add_*`` → 推导式返回这一序列在 ``TRANSFER_THREADS > 1`` 下会被多线程相互
覆盖，导致同一 builder 实例并发调用产生互相串味的 rename_dict。本测试在多
线程下连续调用 ``build()``，校验每个线程拿到的字典只反映自己的入参。
"""
import threading
from types import SimpleNamespace

import pytest
from jinja2 import Template
from jinja2.exceptions import SecurityError

from app.application.messaging.message import TemplateContextBuilder, TemplateHelper
from app.domain.context import MediaInfo, MusicInfo, TorrentInfo
from app.domain.meta.metamusic import MetaMusic
from app.domain.metainfo import MetaInfo
from app.modules.filemanager.transhandler import TransHandler
from app.schemas.tmdb import TmdbEpisode
from app.schemas.transfer import TransferInfo
from app.schemas.types import MediaSource, MediaType

THREAD_COUNT = 8
ITERATIONS_PER_THREAD = 200


def _build_fake_meta():
    """
    构造模板上下文测试所需的最小元数据对象。
    """
    meta = type("FakeMeta", (), {})()
    meta.begin_episode = None
    meta.title = "Movie.2024.1080p.x265.10bit.mkv"
    meta.name = "Movie"
    meta.en_name = "Movie"
    meta.year = "2024"
    meta.season_seq = ""
    meta.season = ""
    meta.episode_seqs = ""
    meta.episode = ""
    meta.part = None
    meta.customization = None
    meta.fps = None
    meta.resource_type = None
    meta.resource_effect = None
    meta.edition = ""
    meta.resource_pix = "1080p"
    meta.resource_term = "1080p"
    meta.resource_team = None
    meta.video_encode = "x265 10bit"
    meta.video_bit = "10bit"
    meta.audio_encode = "AAC"
    meta.web_source = None
    return meta


def test_concurrent_build_no_cross_contamination() -> None:
    """
    使用 8 个线程并发调用同一 TemplateContextBuilder 实例的 build()，
    确保各自的 file_extension / 自定义 kwargs 不会被其它线程覆盖。
    """
    builder = TemplateContextBuilder()
    errors = []

    def worker(tag: int) -> None:
        try:
            for _ in range(ITERATIONS_PER_THREAD):
                ctx = builder.build(
                    file_extension=f".{tag}",
                    marker=tag,
                )
                assert ctx.get("fileExt") == f".{tag}"
                assert ctx.get("marker") == tag
        except AssertionError as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(i,), name=f"builder-{i}")
        for i in range(THREAD_COUNT)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, f"检测到并发串味，共 {len(errors)} 条；首个错误：{errors[0] if errors else ''}"


def test_build_returns_independent_dicts() -> None:
    """
    连续两次 build() 应返回相互独立的 dict 实例，避免调用方误用共享结果。
    """
    builder = TemplateContextBuilder()
    first = builder.build(file_extension=".a", marker=1)
    second = builder.build(file_extension=".b", marker=2)

    assert first is not second
    assert first.get("fileExt") == ".a"
    assert second.get("fileExt") == ".b"
    assert first.get("marker") == 1


def test_notification_template_exposes_container_hostname(monkeypatch) -> None:
    """
    通知模板的实例名应取运行中的主机名，且不能被业务字段覆盖。
    """
    monkeypatch.setattr(
        "app.application.messaging.message.socket.gethostname",
        lambda: "nas-moviepilot",
    )

    context = TemplateContextBuilder().build(instance_name="other", title="测试")
    rendered = TemplateHelper().render(
        template_content="{'title': '[{{ instance_name }}] {{ title }}'}",
        title="测试",
    )

    assert context["instance_name"] == "nas-moviepilot"
    assert rendered == {"title": "[nas-moviepilot] 测试"}


def test_build_exposes_video_bit_from_meta() -> None:
    """
    模板上下文应提供独立 videoBit 字段，避免用户只能从 videoCodec 中手工拆位深。
    """
    context = TemplateContextBuilder().build(meta=_build_fake_meta())

    assert context.get("videoCodec") == "x265 10bit"
    assert context.get("videoBit") == "10bit"


def test_build_exposes_total_episodes_from_current_season() -> None:
    """
    模板上下文应提供当前季总集数，供入库通知模板直接引用。
    """
    context = TemplateContextBuilder().build(
        meta=_build_fake_meta(),
        episodes_info=[
            TmdbEpisode(episode_number=1, name="第一集"),
            TmdbEpisode(episode_number=2, name="第二集"),
            TmdbEpisode(episode_number=3, name="第三集"),
        ],
    )

    assert context.get("total_episodes") == 3


def test_build_exposes_matching_episode_metadata_when_name_is_empty() -> None:
    """
    季集元数据命中当前集时，即使 TMDB 没有集名也应保留空字符串和日期字段。
    """
    meta = MetaInfo("Demo S01E01")
    context = TemplateContextBuilder().build(
        meta=meta,
        episodes_info=[TmdbEpisode(episode_number=1, name=None, air_date="2025-01-02")],
    )

    assert context["episode_title"] == ""
    assert context["episode_date"] == "2025-01-02"


def test_build_projects_torrent_size_and_strips_html_description() -> None:
    """
    种子上下文应格式化数字大小，并清理描述中的 HTML 标签。
    """
    torrent = TorrentInfo(
        title="Demo",
        size=1024 * 1024 * 2,
        description="<p>简介 <b>内容</b></p>",
        labels=["免费"],
        hit_and_run=True,
    )
    context = {}

    TemplateContextBuilder._add_torrent_info(context, torrent)

    assert context["size"] == "2.0M"
    assert context["description"] == "简介 内容"
    assert context["hit_and_run"] == "是"
    assert context["labels"] == "免费"


def test_live_torrent_and_transfer_keep_zero_and_false_values() -> None:
    """
    真实的零做种、零字节、空标签和无保种要求仍可用于条件判断，实时整理保留旧大小回退。
    """
    context = TemplateContextBuilder().build(
        torrentinfo=TorrentInfo(size=0, seeders=0, hit_and_run=False, labels=[]),
        transferinfo=TransferInfo(total_size=None, file_count=0),
    )
    assert context["size"] == context["seeders"] == context["file_count"] == 0
    assert context["hit_and_run"] == "否" and context["labels"] == ""
    assert context["total_size"] == "0.0B"


def test_build_preserves_special_season_context() -> None:
    """
    显式 S00 必须优先于媒体回退季，并使用特别季年份。
    """
    meta = MetaInfo("Test Show S00E01")
    mediainfo = MediaInfo(
        title="Test Show",
        type=MediaType.TV,
        season=1,
        season_years={0: "2024", 1: "2025"},
    )

    context = TemplateContextBuilder().build(meta=meta, mediainfo=mediainfo)

    assert context["season"] == "0"
    assert context["season_fmt"] == "S00"
    assert context["season_year"] == "2024"


def test_file_rename_context_keeps_source_specific_id_variables() -> None:
    """
    文件重命名沿用原专用ID变量，不暴露统一身份字段。
    """
    mediainfo = MediaInfo(
        media_source=MediaSource.AniList,
        media_id="170942",
        type=MediaType.TV,
        title="测试动画",
        tmdb_id=24680,
        imdb_id="tt1234567",
        douban_id="35000000",
        bangumi_id=499390,
        anilist_id=170942,
    )

    context = TransHandler.get_naming_dict(
        meta=MetaInfo("Test.Show.S01E01"),
        mediainfo=mediainfo,
    )

    assert context["tmdbid"] == 24680
    assert context["imdbid"] == "tt1234567"
    assert context["doubanid"] == "35000000"
    assert context["bangumiid"] == 499390
    assert context["anilistid"] == 170942
    assert "media_source" not in context
    assert "media_id" not in context


def test_build_exposes_music_audio_specs_for_notifications() -> None:
    """
    下载和整理通知上下文应包含格式化音质及可独立引用的技术参数。
    """
    meta = MetaMusic(
        title="晴天",
        artists=["周杰伦"],
        album="叶惠美",
        track_number=3,
        audio_format="FLAC",
        bit_depth=24,
        sample_rate=96000,
        bitrate=2304000,
    )

    context = TemplateContextBuilder().build(meta=meta)

    assert context["audio_quality"] == "hires"
    assert context["audio_specs"] == "FLAC · 24-bit · 96 kHz · 2,304 kbps"
    assert context["bitrate_kbps"] == 2304
    assert context["sample_rate_khz"] == "96"


def _build_music_context(album, year):
    """
    构造音乐重命名上下文：标签专辑名带年份、文件/目录年份可独立渲染的场景。
    """
    meta = MetaMusic(
        title="欲望反光",
        album=album,
        artists=["萧敬腾"],
        album_artist="萧敬腾",
        year=year,
        track_number=1,
        audio_format="FLAC",
    )
    return TemplateContextBuilder().build(meta=meta)


def test_music_rename_strips_duplicate_album_year() -> None:
    """
    专辑名尾部的年份标记不应与模板追加的年份重复（issue #6355）。
    """
    context = _build_music_context(album="欲望反光 (2018)", year=2018)

    assert context["album"] == "欲望反光"
    assert context["year"] == 2018


def test_music_rename_strips_album_year_different_from_media_year() -> None:
    """
    标签专辑名年份与识别年份不一致时，仅保留模板追加的识别年份。
    """
    context = _build_music_context(
        album="洛克先生Mr.Rock演唱会Live纪实 (2010)", year=2009
    )

    assert context["album"] == "洛克先生Mr.Rock演唱会Live纪实"
    assert context["year"] == 2009


def test_music_rename_strips_repeated_album_year_suffixes() -> None:
    """
    历史整理已生成的重复年份目录再次重命名时，所有尾部年份都应被剥离。
    """
    context = _build_music_context(album="爱的时刻自选辑 (2009) (2009)", year=2015)

    assert context["album"] == "爱的时刻自选辑"
    assert context["year"] == 2015


def test_music_rename_keeps_album_year_when_no_standalone_year() -> None:
    """
    没有独立年份可渲染时保留专辑名自带的年份，避免信息丢失。
    """
    context = _build_music_context(album="欲望反光 (2018)", year=None)

    assert context["album"] == "欲望反光 (2018)"


def test_music_rename_keeps_plain_album_title() -> None:
    """
    不含年份的普通专辑名不受影响。
    """
    context = _build_music_context(album="叶惠美", year=2003)

    assert context["album"] == "叶惠美"


def test_build_exposes_tv_season_poster_with_fallback(monkeypatch) -> None:
    """
    电视剧上下文应按当前季号解析 w500 季度海报，支持第 0 季特别篇、自定义域名与整体海报回退。
    """
    from types import SimpleNamespace

    from app.application.configuration import ChainRuntimeConfig

    monkeypatch.setattr(
        "app.application.messaging.message.get_chain_runtime_config_snapshot",
        lambda: ChainRuntimeConfig(
            media_extensions=(),
            tmdb_image_domain="tmdb.custom.example",
        ),
    )
    mediainfo = MediaInfo(
        title="测试剧集",
        type=MediaType.TV,
        season=2,
        poster_path="https://tmdb.custom.example/t/p/original/series.jpg",
        season_info=[
            "invalid-entry",
            {"season_number": False, "poster_path": "/wrong-bool.jpg"},
            {"season_number": 0, "poster_path": "/specials.jpg"},
            {"season_number": 1, "poster_path": "https://image.tmdb.org/t/p/original/s1.jpg"},
            {"season_number": 2, "poster_path": "/s2.jpg"},
            {"season_number": 3, "poster_path": ""},
        ],
    )

    # 1) meta 季号优先（包含前导零与第 0 季特别篇）
    ctx_s2 = TemplateContextBuilder().build(
        meta=MetaInfo("Test.Show.S02E01.mkv"),
        mediainfo=mediainfo,
    )
    assert ctx_s2["season_poster"] == "https://tmdb.custom.example/t/p/w500/s2.jpg"
    assert ctx_s2["poster"] == "https://tmdb.custom.example/t/p/w500/series.jpg"

    ctx_s0 = TemplateContextBuilder().build(
        meta=MetaInfo("Test.Show.S00E01.mkv"),
        mediainfo=mediainfo,
    )
    assert ctx_s0["season_poster"] == "https://tmdb.custom.example/t/p/w500/specials.jpg"

    # 2) 完整 TMDB URL 也会缩放为 w500 并应用实例配置的图片域名
    ctx_s1 = TemplateContextBuilder().build(
        meta=MetaInfo("Test.Show.S01E01.mkv"),
        mediainfo=mediainfo,
    )
    assert ctx_s1["season_poster"] == "https://tmdb.custom.example/t/p/w500/s1.jpg"

    # 3) 无 meta 时读取 mediainfo.season（如订阅新增/完成通知）
    ctx_media_season = TemplateContextBuilder().build(mediainfo=mediainfo)
    assert ctx_media_season["season_poster"] == "https://tmdb.custom.example/t/p/w500/s2.jpg"

    # 4) 目标季缺少 poster_path 或未收录该季时回退到整剧海报
    ctx_s3 = TemplateContextBuilder().build(
        meta=MetaInfo("Test.Show.S03E01.mkv"),
        mediainfo=mediainfo,
    )
    assert ctx_s3["season_poster"] == "https://tmdb.custom.example/t/p/w500/series.jpg"

    ctx_s9 = TemplateContextBuilder().build(
        meta=MetaInfo("Test.Show.S09E01.mkv"),
        mediainfo=mediainfo,
    )
    assert ctx_s9["season_poster"] == "https://tmdb.custom.example/t/p/w500/series.jpg"

    # 5) 多季范围或无季号时不报错，回退到 mediainfo.season 或整体海报；整型季号也可直接解析
    multi_meta = SimpleNamespace(
        **{
            **vars(_build_fake_meta()),
            "season_seq": "1-2",
            "season": "S01-S02",
        }
    )
    ctx_multi = TemplateContextBuilder().build(meta=multi_meta, mediainfo=mediainfo)
    assert ctx_multi["season_poster"] == "https://tmdb.custom.example/t/p/w500/s2.jpg"
    int_season_meta = SimpleNamespace(
        **{
            **vars(_build_fake_meta()),
            "season_seq": 0,
            "season": "S00",
        }
    )
    assert TemplateContextBuilder().build(meta=int_season_meta, mediainfo=mediainfo)["season_poster"] == (
        "https://tmdb.custom.example/t/p/w500/specials.jpg"
    )

    # 6) 电影不受影响，season_poster 回退到自身海报
    movie = MediaInfo(
        title="测试电影",
        type=MediaType.MOVIE,
        poster_path="https://tmdb.custom.example/t/p/original/movie.jpg",
    )
    ctx_movie = TemplateContextBuilder().build(mediainfo=movie)
    assert ctx_movie["poster"] == "https://tmdb.custom.example/t/p/w500/movie.jpg"
    assert ctx_movie["season_poster"] == "https://tmdb.custom.example/t/p/w500/movie.jpg"


def test_build_season_poster_falls_back_to_default_tmdb_domain_when_unconfigured(
    monkeypatch,
) -> None:
    """
    运行时配置尚未装配的独立调用场景下，相对季度海报路径应回退默认 TMDB 域名且不抛错。
    """

    def _raise_unconfigured():
        """
        模拟运行时配置尚未装配。
        """
        raise RuntimeError("运行时配置尚未装配")

    monkeypatch.setattr(
        "app.application.messaging.message.get_chain_runtime_config_snapshot",
        _raise_unconfigured,
    )
    mediainfo = MediaInfo(
        title="独立剧集",
        type=MediaType.TV,
        season=1,
        poster_path="https://image.tmdb.org/t/p/original/show.jpg",
        season_info=[
            {"season_number": 1, "poster_path": "/s1.jpg"},
            {"season_number": 2, "poster_path": "https://image.tmdb.org/t/p/original/s2.jpg"},
        ],
    )
    assert TemplateContextBuilder().build(mediainfo=mediainfo)["season_poster"] == (
        "https://image.tmdb.org/t/p/w500/s1.jpg"
    )
    mediainfo.season = 2
    assert TemplateContextBuilder().build(mediainfo=mediainfo)["season_poster"] == (
        "https://image.tmdb.org/t/p/w500/s2.jpg"
    )


def test_build_exposes_music_album_type_and_secondary_types(monkeypatch) -> None:
    """
    音乐重命名与通知上下文应暴露 album_type 与 secondary_types，支持优先级合并与字符清理。
    """
    from app.application.configuration import ChainRuntimeConfig

    monkeypatch.setattr(
        "app.application.messaging.message.get_chain_runtime_config_snapshot",
        lambda: ChainRuntimeConfig(
            media_extensions=(),
            music_metadata_to_simplified=True,
        ),
    )

    # 1) 仅提供 MetaMusic 时直接读取标签解析出的发行主副类型，清理非法路径字符并去重
    tag_meta = MetaMusic(
        title="破茧",
        artists=["张韶涵"],
        album="破茧",
        album_artist="张韶涵",
        year=2020,
        album_type=" Single ",
        secondary_types=["Mixtape/Street", "Live", "Live", "  "],
    )
    meta_ctx = TemplateContextBuilder().build(meta=tag_meta)
    assert meta_ctx["album_type"] == "Single"
    assert meta_ctx["secondary_types"] == ["Mixtape／Street", "Live"]

    # 2) MusicInfo 已识别发行类型时优先于标签，缺失时回退标签，且不受简繁转换改写
    recognized = MusicInfo(
        media_source="musicbrainz",
        media_id="rg-ep-1",
        music_type="album",
        title="精选EP",
        artists=["張韶涵"],
        album="精選EP",
        album_artist="張韶涵",
        year=2010,
        album_type="EP",
        secondary_types=["Compilation", "Soundtrack"],
    )
    merged_ctx = TemplateContextBuilder().build(meta=tag_meta, mediainfo=recognized)
    assert merged_ctx["album_type"] == "EP"
    assert merged_ctx["secondary_types"] == ["Compilation", "Soundtrack"]
    assert merged_ctx["album_artist"] == "张韶涵"

    # 3) MusicInfo 未携带发行类型时回退保留 MetaMusic 中的主副类型
    partial_info = MusicInfo(
        title="破茧",
        artists=["张韶涵"],
        album="破茧",
        year=2020,
    )
    fallback_ctx = TemplateContextBuilder().build(meta=tag_meta, mediainfo=partial_info)
    assert fallback_ctx["album_type"] == "Single"
    assert fallback_ctx["secondary_types"] == ["Mixtape／Street", "Live"]

    # 4) 仅提供 MusicInfo 且未配置发行类型时过滤掉空的 album_type，secondary_types 保留空列表
    empty_info = MusicInfo(title="无类型曲目", artists=["歌手"], album="专辑", album_type=" ")
    empty_ctx = TemplateContextBuilder().build(mediainfo=empty_info)
    assert "album_type" not in empty_ctx
    assert empty_ctx["secondary_types"] == []


def test_build_exposes_season_actors_with_top5_and_fallback() -> None:
    """
    通知与模板上下文应暴露 season_actors，按当前季取前 5 位演员并与 actors 保持一致格式，
    豆瓣按季条目复用自身演员，电影或缺失季演员时回退到 actors。
    """
    from app.application.messaging.template.context import (
        NotificationContextBuilder,
        NotificationFacts,
    )
    from app.schemas.types import ContentType

    tv_media = MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="66600",
        tmdb_id=66600,
        title="奔跑吧",
        type=MediaType.TV,
        season=5,
        actors=[
            {"name": "邓超"},
            {"name": "杨颖"},
            {"name": "李晨"},
            {"name": "陈赫"},
            {"name": "郑恺"},
            {"name": "王祖蓝"},
        ],
        season_info=[
            "invalid-entry",
            {"season_number": False, "actors": [{"name": "错误布尔匹配"}]},
            {"season_number": 0, "actors": [{"name": "特别篇嘉宾A"}, {"name": "特别篇嘉宾B"}]},
            {
                "season_number": 5,
                "credits": {
                    "cast": [
                        {"name": "李晨"},
                        {"name": "郑恺"},
                        {"name": "沙溢"},
                        {"name": "白鹿"},
                        {"name": "周深"},
                        {"name": "范丞丞"},
                    ],
                },
            },
            {"season_number": 6, "credits": {"cast": []}},
        ],
    )

    # 1) TMDB 电视剧命中当季 credits.cast，取前 5 位且不影响整剧 actors
    ctx_s5 = TemplateContextBuilder().build(meta=MetaInfo("Running.Man.S05E01.mkv"), mediainfo=tv_media)
    assert ctx_s5["actors"] == "邓超、 杨颖、 李晨、 陈赫、 郑恺"
    assert ctx_s5["season_actors"] == "李晨、 郑恺、 沙溢、 白鹿、 周深"

    # 2) 第 0 季特别篇支持 season_info.actors，且布尔 False 不会误命中第 0 季
    ctx_s0 = TemplateContextBuilder().build(meta=MetaInfo("Running.Man.S00E01.mkv"), mediainfo=tv_media)
    assert ctx_s0["season_actors"] == "特别篇嘉宾A、 特别篇嘉宾B"

    # 3) 目标季缺少演员名单或未收录时回退到整体 actors
    ctx_s6 = TemplateContextBuilder().build(meta=MetaInfo("Running.Man.S06E01.mkv"), mediainfo=tv_media)
    assert ctx_s6["season_actors"] == "邓超、 杨颖、 李晨、 陈赫、 郑恺"
    ctx_s9 = TemplateContextBuilder().build(meta=MetaInfo("Running.Man.S09E01.mkv"), mediainfo=tv_media)
    assert ctx_s9["season_actors"] == "邓超、 杨颖、 李晨、 陈赫、 郑恺"

    # 4) 豆瓣按季条目自带当季演员，无需再查 TMDB
    douban_tv = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="35400001",
        tmdb_id=66600,
        title="向往的生活 第五季",
        type=MediaType.TV,
        season=5,
        actors=[{"name": "何炅"}, {"name": "黄磊"}, {"name": "彭昱畅"}, {"name": "张子枫"}, {"name": "张艺兴"}],
    )
    ctx_douban = TemplateContextBuilder().build(mediainfo=douban_tv)
    assert ctx_douban["season_actors"] == "何炅、 黄磊、 彭昱畅、 张子枫、 张艺兴"
    assert TemplateContextBuilder.resolve_tv_season_target(None, douban_tv) is None

    # 5) 电影与多季范围回退到整体 actors，resolve_tv_season_target 准确筛选待补查目标
    movie = MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="1001",
        tmdb_id=1001,
        title="流浪地球",
        type=MediaType.MOVIE,
        actors=[{"name": "吴京"}, {"name": "屈楚萧"}],
    )
    assert TemplateContextBuilder().build(mediainfo=movie)["season_actors"] == "吴京、 屈楚萧"
    assert TemplateContextBuilder.resolve_tv_season_target(None, movie) is None
    assert TemplateContextBuilder.resolve_tv_season_target(MetaInfo("Running.Man.S05E01.mkv"), tv_media) is None
    assert TemplateContextBuilder.resolve_tv_season_target(MetaInfo("Running.Man.S06E01.mkv"), tv_media) == (66600, 6)
    multi_meta = MetaInfo("Running.Man.S05E01.mkv")
    multi_meta.end_season = 6
    assert TemplateContextBuilder.resolve_tv_season_target(multi_meta, tv_media, default_season=1) is None
    assert TemplateContextBuilder().build(meta=multi_meta, mediainfo=tv_media)["season_actors"] == ctx_s5["actors"]

    # 6) NotificationContextBuilder 通过 NotificationFacts 注入当季演员且允许显式覆盖
    notif_builder = NotificationContextBuilder(TemplateContextBuilder())
    s8_cast = [{"name": "黄景瑜"}, {"name": "龚俊"}, {"name": "杨超越"}]
    tv_no_season_cast = MediaInfo(
        media_source=MediaSource.TMDB,
        tmdb_id=77700,
        title="极限挑战",
        type=MediaType.TV,
        season=8,
        actors=[{"name": "黄渤"}, {"name": "孙红雷"}],
    )
    notif_ctx = notif_builder.build(
        ContentType.OrganizeSuccess,
        NotificationFacts(season_actors=s8_cast),
        mediainfo=tv_no_season_cast,
    )
    assert notif_ctx["season_actors"] == "黄景瑜、 龚俊、 杨超越"
    assert notif_ctx["actors"] == "黄渤、 孙红雷"

    override_ctx = notif_builder.build(
        ContentType.OrganizeSuccess,
        NotificationFacts(season_actors=s8_cast),
        mediainfo=tv_no_season_cast,
        season_actors="手动指定演员",
    )
    assert override_ctx["season_actors"] == "手动指定演员"

    movie_notif_ctx = notif_builder.build(
        ContentType.OrganizeSuccess,
        NotificationFacts(season_actors=s8_cast),
        mediainfo=movie,
    )
    assert movie_notif_ctx["season_actors"] == "吴京、 屈楚萧"


def test_chain_notification_resolves_season_actors_on_demand(monkeypatch) -> None:
    """
    同步与异步通知渲染仅在模板引用 season_actors 时按季补查 TMDB 演职人员，
    查不到或查询异常时静默回退整体演员，不阻断入库、下载与订阅通知。
    """
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from app.chain._messaging import NotificationMixin
    from app.chain.download.processing import DownloadProcessingOwner
    from app.chain.subscribe.notify import SubscribeNotificationOwner
    from app.schemas.message import Message
    from app.schemas.types import ContentType, MessageType

    template_state = {"templates": {"organizeSuccess": {"title": "{{ title }}", "text": "本季：{{ season_actors }}"}}}
    monkeypatch.setattr(
        "app.application.messaging.message.get_configured_system_config",
        lambda: SimpleNamespace(get=lambda _key: template_state["templates"]),
    )

    class _DummyChain(NotificationMixin):
        """
        隔离测试通知渲染与按季演员补查的最小链桩。
        """

        def __init__(self, season_detail):
            """
            绑定同步/异步模块桩与最小消息持久化桩。
            """
            self.run_module = MagicMock(return_value=season_detail)
            self.async_run_module = AsyncMock(return_value=season_detail)
            self.messageoper = SimpleNamespace(add=MagicMock(), async_add=AsyncMock(), exists_by_source=MagicMock(return_value=False))
            self.delivered: list[Message] = []

        def _normalize_notification_for_dispatch(self, message: Message) -> Message:
            """
            记录已渲染完成的通知消息。
            """
            self.delivered.append(message)
            return message

        def _dispatch_notification_steps(self, message: Message, **_kwargs) -> None:
            """
            跳过真实渠道发送。
            """
            return None

        async def _async_dispatch_notification_steps(self, message: Message, **_kwargs) -> None:
            """
            跳过真实异步渠道发送。
            """
            return None

    tv_media = MediaInfo(
        media_source=MediaSource.TMDB,
        tmdb_id=88801,
        title="极限挑战",
        type=MediaType.TV,
        season=5,
        actors=[{"name": "黄渤"}, {"name": "孙红雷"}, {"name": "黄磊"}],
    )
    season_detail = {
        "credits": {
            "cast": [
                {"name": "岳云鹏"},
                {"name": "雷佳音"},
                {"name": "迪丽热巴"},
                {"name": "罗志祥"},
                {"name": "张艺兴"},
                {"name": "王迅"},
            ]
        }
    }

    # 1) 同步 post_message：模板使用 season_actors 时按季补查 TMDB 并渲染前 5 位
    chain = _DummyChain(season_detail)
    chain.post_message(
        Message(mtype=MessageType.Organize, ctype=ContentType.OrganizeSuccess),
        meta=MetaInfo("Go.Fighting.S05E01.mkv"),
        mediainfo=tv_media,
    )
    chain.run_module.assert_called_once_with("tmdb_info", tmdbid=88801, mtype=MediaType.TV, season=5)
    assert chain.delivered[-1].text == "本季：岳云鹏、 雷佳音、 迪丽热巴、 罗志祥、 张艺兴"

    # 2) 异步 async_post_message：走 async_tmdb_info，不阻塞事件循环
    async_chain = _DummyChain(season_detail)
    asyncio.run(
        async_chain.async_post_message(
            Message(mtype=MessageType.Organize, ctype=ContentType.OrganizeSuccess),
            meta=MetaInfo("Go.Fighting.S05E01.mkv"),
            mediainfo=tv_media,
        )
    )
    async_chain.async_run_module.assert_awaited_once_with(
        "async_tmdb_info", tmdbid=88801, mtype=MediaType.TV, season=5,
    )
    assert async_chain.delivered[-1].text == "本季：岳云鹏、 雷佳音、 迪丽热巴、 罗志祥、 张艺兴"

    # 3) 模板未引用 season_actors 时零 TMDB 额外查询
    template_state["templates"] = {"organizeSuccess": {"title": "{{ title }}", "text": "整剧：{{ actors }}"}}
    unused_chain = _DummyChain(season_detail)
    unused_chain.post_message(
        Message(mtype=MessageType.Organize, ctype=ContentType.OrganizeSuccess),
        meta=MetaInfo("Go.Fighting.S05E01.mkv"),
        mediainfo=tv_media,
    )
    unused_chain.run_module.assert_not_called()
    assert unused_chain.delivered[-1].text == "整剧：黄渤、 孙红雷、 黄磊"

    # 4) TMDB 查询异常时静默回退整体演员，不中断通知
    template_state["templates"] = {"organizeSuccess": {"title": "{{ title }}", "text": "本季：{{ season_actors }}"}}
    failing_chain = _DummyChain(season_detail)
    failing_chain.run_module.side_effect = RuntimeError("tmdb timeout")
    failing_chain.post_message(
        Message(mtype=MessageType.Organize, ctype=ContentType.OrganizeSuccess),
        meta=MetaInfo("Go.Fighting.S05E01.mkv"),
        mediainfo=tv_media,
    )
    assert failing_chain.delivered[-1].text == "本季：黄渤、 孙红雷、 黄磊"

    # 5) 下载新增与订阅新增/完成通知同样支持按季补查 season_actors
    template_state["templates"] = {
        "downloadAdded": {"title": "{{ title }}", "text": "下载演员：{{ season_actors }}"},
        "subscribeAdded": {"title": "{{ title }}", "text": "订阅演员：{{ season_actors }}"},
        "subscribeComplete": {"title": "{{ title }}", "text": "完成演员：{{ season_actors }}"},
    }

    class _DummyDownloadOwner(DownloadProcessingOwner):
        """
        隔离验证下载通知渲染的最小组合桩。
        """

        def __init__(self):
            """
            提供运行时链接配置和 TMDB 季详情桩。
            """
            self.runtime_config = SimpleNamespace(downloading_url="/downloading")
            self.run_module = MagicMock(return_value=season_detail)

    dl_msg = _DummyDownloadOwner()._build_download_notification(
        media=tv_media,
        meta=MetaInfo("Go.Fighting.S05E01.mkv"),
        torrent=TorrentInfo(title="Go.Fighting.S05E01"),
        channel=None,
        source=None,
        userid=None,
        username="admin",
        download_episodes=None,
    )
    assert dl_msg is not None
    assert dl_msg.text == "下载演员：岳云鹏、 雷佳音、 迪丽热巴、 罗志祥、 张艺兴"

    class _DummySubscribeOwner(SubscribeNotificationOwner):
        """
        隔离验证订阅新增与完成通知渲染的最小组合桩。
        """

        def __init__(self):
            """
            提供运行时订阅链接配置和 TMDB 季详情桩。
            """
            self.runtime_config = SimpleNamespace(
                television_subscribe_url="/subscribe/tv",
                movie_subscribe_url="/subscribe/movie",
                music_subscribe_url="/subscribe/music",
            )
            self.run_module = MagicMock(return_value=season_detail)

    sub_owner = _DummySubscribeOwner()
    sub_added = sub_owner._SubscribeChain__build_subscribe_notification(
        SimpleNamespace(
            message=True,
            channel=None,
            source=None,
            userid=None,
            username="admin",
            options={},
            metainfo=MetaInfo("Go.Fighting.S05"),
            mediainfo=tv_media,
        )
    )
    assert sub_added is not None
    assert sub_added["text"] == "订阅演员：岳云鹏、 雷佳音、 迪丽热巴、 罗志祥、 张艺兴"

    sub_done = sub_owner._SubscribeChain__build_completion_notification(
        SimpleNamespace(username="admin", best_version=0),
        tv_media,
        MetaInfo("Go.Fighting.S05"),
    )
    assert sub_done.text == "完成演员：岳云鹏、 雷佳音、 迪丽热巴、 罗志祥、 张艺兴"


@pytest.mark.parametrize(
    "unsafe_template",
    [
        "{{ ''.__class__ }}",
        "{{ ''.__class__.__mro__[1].__subclasses__() }}",
        "{{ lipsum.__globals__ }}",
        "{{ __meta__.__class__ }}",
    ],
)
def test_template_helper_render_with_context_rejects_unsafe_access(unsafe_template: str) -> None:
    """
    验证公开方法 TemplateHelper.render_with_context 在沙箱中拒绝内部对象访问，
    且通过 TemplateHelper.render 调用时仍按既有契约包装为 ValueError。

    :param unsafe_template: 包含不安全属性访问的 Jinja2 模板文本
    """
    triggered = []

    def probe() -> str:
        """
        记录是否发生意外执行的探针函数。

        :return: 探针返回值
        """
        triggered.append(True)
        return "executed"

    context = {
        "title": "示例",
        "__meta__": SimpleNamespace(title="示例"),
        "probe": probe,
    }
    with pytest.raises(SecurityError):
        TemplateHelper.render_with_context(unsafe_template, context)

    with pytest.raises(ValueError, match="模板处理失败") as exc_info:
        TemplateHelper().render(
            template_content=unsafe_template,
            template_type="string",
            title="示例",
        )
    assert isinstance(exc_info.value.__cause__, SecurityError)
    assert not triggered


def test_template_helper_render_with_context_preserves_normal_templates() -> None:
    """
    验证 TemplateHelper.render_with_context 保持正常过滤器、循环、条件及原始对象公开属性兼容。
    """
    meta = MetaInfo("Dune.Part.Two.2024.2160p.WEB-DL.mkv")
    media = MediaInfo(title="沙丘 2", year="2024", type=MediaType.MOVIE)
    context = TemplateHelper().builder.build(meta=meta, mediainfo=media, file_extension=".mkv")
    template_content = (
        "{{ title|replace(' ', '.') }}.{{ year }}"
        "{% if __meta__.resource_pix %}-{{ __meta__.resource_pix }}{% endif %}"
        "{% for tag in ['HDR', 'DV'] %}[{{ tag }}]{% endfor %}"
        "-{{ __mediainfo__.title }}"
    )

    assert TemplateHelper.render_with_context(template_content, context) == Template(
        template_content
    ).render(context)
