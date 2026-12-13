"""
验证TMDB 辅助查询的参数和响应处理。
"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.chain.media import MediaChain
from app.domain.classification.facts import build_classification_facts
from app.domain.context import MediaInfo
from app.domain.metainfo import MetaInfo
from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
from app.schemas.category import ClassificationSelection
from app.schemas.types import MediaSource, MediaType


class _FakeTmdbModule:
    """
    返回固定 TMDB 结果，避免测试访问外部元数据服务。
    """

    def __init__(self, result: MediaInfo):
        """
        保存测试需要返回的 TMDB 媒体信息。
        """
        self.result = result

    def get_name(self) -> str:
        """
        返回模块展示名。
        """
        return "FakeTmdbModule"

    def get_priority(self) -> int:
        """
        返回模块调度优先级。
        """
        return 0

    def get_media_auxiliary_info(self, **kwargs):
        """
        与宿主附加信息模块一致：只应答 TMDB 来源的请求。
        """
        if kwargs.get("media_source") != MediaSource.TMDB:
            return []
        return [self.result]


class _RecordingClassificationService:
    """
    记录附加信息收口参数，并返回隔离的分类结果副本。
    """

    def __init__(self) -> None:
        """
        初始化收口调用记录。
        """
        self.calls: list[tuple[MediaInfo, bool]] = []

    def finalize(
        self,
        media: MediaInfo,
        *,
        effective_override: ClassificationSelection | None = None,
        refresh: bool = False,
    ) -> MediaInfo:
        """
        记录强制刷新语义并模拟执行器写入新分类。
        """
        del effective_override
        self.calls.append((media, refresh))
        finalized = deepcopy(media)
        finalized.set_library_category("补充后分类")
        return finalized


def _make_chain(tmdb_media: MediaInfo) -> MediaChain:
    """
    构造经真实 dispatch 算法路由、但不加载真实模块的媒体处理链。
    """
    module = _FakeTmdbModule(tmdb_media)
    module_manager = Mock()
    module_manager.get_running_modules.return_value = [module]
    plugin_manager = Mock()
    plugin_manager.get_plugin_modules.return_value = {}
    chain = object.__new__(MediaChain)
    chain._module_dispatcher = ModuleInvocationDispatcher(
        module_catalog=module_manager,
        plugin_catalog=plugin_manager,
        plugin_error_handler=lambda *args, **kwargs: None,
        system_error_handler=lambda *args, **kwargs: None,
        rate_limit_handler=lambda *args, **kwargs: None,
    )
    return chain


def test_supplement_tmdb_keeps_primary_source_identity() -> None:
    """
    非 TMDB 主来源补充 TMDB 后，主身份和展示字段必须保持不变。
    """
    primary = MediaInfo(
        media_source=MediaSource.AniList,
        media_id="subject-42",
        type=MediaType.TV,
        title="原识别标题",
        year="2024",
        category="",
    )
    tmdb_media = MediaInfo(
        tmdb_info={
            "id": 12345,
            "media_type": MediaType.TV,
            "name": "TMDB 标题",
            "genre_ids": [16, 18],
            "external_ids": {"imdb_id": "tt12345", "tvdb_id": 6789},
        }
    )
    tmdb_media.category = "日本动画"

    result = _make_chain(tmdb_media).supplement_tmdb_info(
        primary, MetaInfo("原识别标题 2024")
    )

    assert result is primary
    assert result.media_source == MediaSource.AniList
    assert result.media_id == "subject-42"
    assert result.title == "原识别标题"
    assert result.tmdb_id == 12345
    assert result.genre_ids == [16, 18]
    assert result.category == ""
    assert result.library_category == ""


def test_supplement_tmdb_does_not_override_custom_category() -> None:
    """
    下载历史或目录指定的自定义分类优先于 TMDB 自动分类。
    """
    primary = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="35593344",
        douban_id="35593344",
        type=MediaType.MOVIE,
        title="测试电影",
        category="纪录片",
    )
    tmdb_media = MediaInfo(
        tmdb_info={
            "id": 9876,
            "media_type": MediaType.MOVIE,
            "title": "Test Movie",
            "genre_ids": [28],
        }
    )
    tmdb_media.category = "动作片"

    result = _make_chain(tmdb_media).supplement_tmdb_info(primary)

    assert result.media_source == MediaSource.Douban
    assert result.media_id == "35593344"
    assert result.category == "纪录片"
    assert result.tmdb_id == 9876


def test_supplement_tmdb_merges_classification_metadata_for_bangumi_primary() -> None:
    """
    Bangumi 主识别缺少语言与国家时，必须从关联 TMDB 详情补齐分类标准字段。
    """
    primary = MediaInfo(
        bangumi_info={
            "id": 378862,
            "name": "お兄ちゃんはおしまい！",
            "name_cn": "别当欧尼酱了！",
            "platform": "TV",
            "date": "2023-01-05",
        }
    )
    tmdb_media = MediaInfo(
        tmdb_info={
            "id": 198152,
            "media_type": MediaType.TV,
            "name": "别当欧尼酱了！",
            "first_air_date": "2023-01-05",
            "genre_ids": [16],
            "original_language": "ja",
            "origin_country": ["JP"],
        }
    )

    result = _make_chain(tmdb_media).supplement_tmdb_info(primary)

    assert result is primary
    assert result.media_source == MediaSource.Bangumi
    assert result.media_id == "378862"
    assert result.tmdb_id == 198152
    assert result.genre_ids == [16]
    assert result.original_language == "ja"
    assert result.origin_country == ["JP"]
    # 分类事实必须能读到补充后的语言与国家，规则才能命中而不是落入未分类。
    facts = build_classification_facts(result)
    assert facts.media.language == "ja"
    assert facts.media.countries == ["JP"]
    assert facts.media.genre_keys == ["animation"]


def test_supplement_tmdb_keeps_primary_language_and_country_fields() -> None:
    """
    主来源已有的语言与国家标准字段不被 TMDB 辅助结果覆盖。
    """
    primary = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="35593344",
        type=MediaType.MOVIE,
        title="测试电影",
        original_language="zh",
        origin_country=["CN"],
        production_countries=[{"iso_3166_1": "CN", "name": "中国大陆"}],
    )
    tmdb_media = MediaInfo(
        tmdb_info={
            "id": 9876,
            "media_type": MediaType.MOVIE,
            "title": "Test Movie",
            "genre_ids": [28],
            "original_language": "en",
            "origin_country": ["US"],
            "production_countries": [{"iso_3166_1": "US", "name": "United States"}],
        }
    )

    result = _make_chain(tmdb_media).supplement_tmdb_info(primary)

    assert result is primary
    assert result.original_language == "zh"
    assert result.origin_country == ["CN"]
    assert result.production_countries == [{"iso_3166_1": "CN", "name": "中国大陆"}]
    # 主来源缺失的流派仍按原语义补齐。
    assert result.genre_ids == [28]


def test_tmdb_supplement_uses_current_season_year_and_keeps_season_zero() -> None:
    """
    电视剧优先使用当前季年份，并且特别季季号不能退化为空。
    """
    media = MediaInfo(
        media_source=MediaSource.Bangumi,
        media_id="42",
        type=MediaType.TV,
        title="测试动画",
        year="2020",
        season=0,
        season_years={0: "2024"},
    )

    tmdb_meta = MediaChain._build_tmdb_supplement_meta(
        media, MetaInfo("测试动画 S00 2020")
    )

    assert tmdb_meta.begin_season == 0
    assert tmdb_meta.year == "2024"


def test_multi_source_auxiliary_merges_aliases_without_source_category_side_effects() -> None:
    """
    多来源只合并标题候选和 TMDB 兼容字段，目录分类留给统一收口。
    """
    primary = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="1",
        type=MediaType.TV,
        title="葬送的芙莉莲",
        names=["Frieren"],
    )
    anilist = MediaInfo(
        media_source=MediaSource.AniList,
        media_id="154587",
        type=MediaType.TV,
        title="Sousou no Frieren",
        names=["FRIEREN", "Frieren: Beyond Journey's End"],
        category="动画冲突分类",
        genre_ids=[99],
        imdb_id="tt-conflict",
    )
    tmdb = MediaInfo(
        tmdb_info={
            "id": 209867,
            "media_type": MediaType.TV,
            "name": "Frieren: Beyond Journey's End",
            "genre_ids": [16, 18],
            "external_ids": {"imdb_id": "tt22248376", "tvdb_id": 424536},
        }
    )
    tmdb.category = "日本动画"

    result = MediaChain._merge_media_auxiliary(
        primary,
        [anilist, tmdb],
        (MediaSource.AniList, MediaSource.TMDB),
    )

    assert result.names == [
        "葬送的芙莉莲",
        "Frieren",
        "Sousou no Frieren",
        "Frieren: Beyond Journey's End",
    ]
    assert result.category == ""
    assert result.library_category == ""
    assert result.genre_ids == [16, 18]
    assert result.imdb_id == "tt22248376"
    assert result.tvdb_id == 424536


def test_supplement_media_info_uses_configured_source_union() -> None:
    """
    未显式传来源时，Chain 应把用户的 SEARCH_SOURCE 多选完整传给 provider。
    """
    primary = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="1",
        type=MediaType.TV,
        title="测试剧",
    )
    chain = object.__new__(MediaChain)
    chain.run_module = Mock(return_value=[])

    with patch(
        "app.chain.media.auxiliary.get_chain_runtime_config_snapshot",
        return_value=SimpleNamespace(search_source="douban,themoviedb,anilist"),
    ):
        result = chain.supplement_media_info(primary)

    assert result is primary
    chain.run_module.assert_called_once_with(
        "get_media_auxiliary_info",
        mediainfo=primary,
        media_source=(MediaSource.Douban, MediaSource.TMDB, MediaSource.AniList),
        metainfo=None,
    )


def test_supplement_media_info_forces_classification_refresh() -> None:
    """
    附加来源改变标准事实后必须强制刷新同 revision 分类结果。
    """
    primary = MediaInfo(
        media_source=MediaSource.AniList,
        media_id="42",
        type=MediaType.MOVIE,
        title="测试动画",
    )
    tmdb = MediaInfo(
        tmdb_info={
            "id": 42,
            "media_type": "movie",
            "genre_ids": [16],
            "production_countries": [{"iso_3166_1": "JP"}],
        }
    )
    chain = _make_chain(tmdb)
    classifier = _RecordingClassificationService()
    chain.classification_service = classifier

    result = chain.supplement_media_info(
        primary,
        media_source=MediaSource.TMDB,
    )

    assert result is not primary
    assert result.library_category == "补充后分类"
    assert len(classifier.calls) == 1
    supplemented, refresh = classifier.calls[0]
    assert refresh is True
    assert supplemented.tmdb_id == 42
    assert supplemented.genre_ids == [16]


def test_auxiliary_merge_skips_year_or_type_conflicted_and_same_source_mismatch() -> None:
    """
    辅助来源返回异年旧作、跨类型或同来源不同编号时，不得向主媒体并入别名与外部标识。
    """
    sequel = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="34607563",
        douban_id="34607563",
        type=MediaType.TV,
        title="第二个信号",
        year="2026",
        season_years={1: "2026"},
    )
    prequel_tmdb = MediaInfo(
        tmdb_info={
            "id": 64840,
            "media_type": MediaType.TV,
            "name": "信号",
            "first_air_date": "2016-01-22",
            "seasons": [{"season_number": 1, "air_date": "2016-01-22"}],
            "external_ids": {"imdb_id": "tt5332206"},
        }
    )
    prequel_tmdb.names = ["信号", "Signal"]
    wrong_type = MediaInfo(
        tmdb_info={
            "id": 99999,
            "media_type": MediaType.MOVIE,
            "title": "第二个信号电影版",
            "release_date": "2026-01-01",
        }
    )
    other_douban = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="26310143",
        douban_id="26310143",
        type=MediaType.TV,
        title="信号",
        year="2026",
    )

    result = MediaChain._merge_media_auxiliary(
        sequel,
        [prequel_tmdb, wrong_type, other_douban],
        (MediaSource.Douban, MediaSource.TMDB),
    )

    assert result.tmdb_id is None
    assert result.imdb_id is None
    assert result.names == ["第二个信号"]


def test_auxiliary_merge_accepts_matching_season_year_and_shared_external_id() -> None:
    """
    TMDB 续季首播年份与主媒体目标季年份吻合，或双方共享外部编号时，应正常合并辅助信息。
    """
    sequel = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="34607563",
        douban_id="34607563",
        type=MediaType.TV,
        title="第二个信号",
        year="2026",
        season=2,
        season_years={2: "2026"},
    )
    multi_season_tmdb = MediaInfo(
        tmdb_info={
            "id": 64840,
            "media_type": MediaType.TV,
            "name": "信号",
            "first_air_date": "2016-01-22",
            "seasons": [
                {"season_number": 1, "air_date": "2016-01-22"},
                {"season_number": 2, "air_date": "2026-06-01"},
            ],
            "external_ids": {"imdb_id": "tt5332206"},
        }
    )
    multi_season_tmdb.names = ["信号", "Signal"]

    result = MediaChain._merge_media_auxiliary(
        sequel,
        [multi_season_tmdb],
        (MediaSource.TMDB,),
    )

    assert result.tmdb_id == 64840
    assert result.imdb_id == "tt5332206"
    assert "Signal" in result.names

    # 已共享同一外部编号时即使年份存在偏差也视为同一作品
    linked_primary = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="1001",
        imdb_id="tt1111111",
        type=MediaType.MOVIE,
        title="重映电影",
        year="2026",
    )
    linked_tmdb = MediaInfo(
        tmdb_info={
            "id": 777,
            "media_type": MediaType.MOVIE,
            "title": "Reissue Movie",
            "release_date": "2020-01-01",
            "external_ids": {"imdb_id": "tt1111111"},
        }
    )
    merged = MediaChain._merge_media_auxiliary(linked_primary, [linked_tmdb], (MediaSource.TMDB,))
    assert merged.tmdb_id == 777
    assert "Reissue Movie" in merged.names

    # 目标季缺失有效年份、非字典 season_years 或非法年份字符串时回退主年份而不报错
    fallback_primary = MediaInfo(
        media_source=MediaSource.Douban,
        media_id="2002",
        type=MediaType.TV,
        title="回退剧",
        year="2026",
        season=2,
        season_years={1: "invalid"},
    )
    fallback_aux = SimpleNamespace(
        media_source=MediaSource.TMDB,
        media_id="888",
        type=MediaType.TV,
        title="Fallback Show",
        year="2026",
        season_years=None,
    )
    merged_fallback = MediaChain._merge_media_auxiliary(fallback_primary, [fallback_aux], (MediaSource.TMDB,))
    assert "Fallback Show" in merged_fallback.names
