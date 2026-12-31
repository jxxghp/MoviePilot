# -*- coding: utf-8 -*-
"""
软年份回退结果不得上报共享识别池的回归测试。

名称识别走软年份回退命中年份不符的候选时（同名异年作品），本地识别缓存有
"年份不符不写入"的保护，但共享上报没有：错误结果会被写成共享池的正式答案，
订阅按错误身份持续 related=0（#8184，Blue Planet 2026 S03 被写成 2001 版）。
"""
from unittest.mock import Mock, patch

from app.chain.base import ChainBase
from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.schemas.types import MediaSource, MediaType


def _meta() -> MetaBase:
    meta = MetaBase("Blue Planet S03 2026")
    meta.name = "Blue Planet"
    meta.year = "2026"
    meta.begin_season = 3
    meta.type = MediaType.TV
    return meta


def _wrong_year_media() -> MediaInfo:
    """
    构造年份不符的 TMDB 识别结果：同名前作（2001），无季年份豁免。
    """
    return MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="13579",
        tmdb_id=13579,
        title="蓝色星球",
        year="2001",
        type=MediaType.TV,
    )


def _right_year_media() -> MediaInfo:
    return MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="208929",
        tmdb_id=208929,
        title="Blue Planet III",
        year="2026",
        type=MediaType.TV,
    )


def _chain_with_share_helper():
    chain = ChainBase()
    helper = Mock()
    helper.report_recognize_share = Mock()
    return chain, helper


def test_year_conflict_result_not_reported_to_share():
    """
    名称识别软年份回退到年份不符的候选时，不得上报共享识别池。
    """
    chain, helper = _chain_with_share_helper()

    with patch.object(chain, "_run_native_media_recognize",
                      side_effect=lambda module_kwargs, cache: _wrong_year_media()), \
            patch.object(chain, "_supplement_media_recognize",
                         side_effect=lambda **kw: kw["mediainfo"]), \
            patch("app.startup.composition.chain.MoviePilotServerHelper", helper):
        result = chain.recognize_media(meta=_meta(), cache=False)

    # 识别结果照常返回（回退语义保留），只是不上报
    assert result is not None
    assert result.tmdb_id == 13579
    helper.report_recognize_share.assert_not_called()


def test_year_match_result_still_reported_to_share():
    """
    年份相符的正常识别结果仍照旧上报共享识别池。
    """
    chain, helper = _chain_with_share_helper()

    with patch.object(chain, "_run_native_media_recognize",
                      side_effect=lambda module_kwargs, cache: _right_year_media()), \
            patch.object(chain, "_supplement_media_recognize",
                         side_effect=lambda **kw: kw["mediainfo"]), \
            patch("app.startup.composition.chain.MoviePilotServerHelper", helper):
        chain.recognize_media(meta=_meta(), cache=False)

    helper.report_recognize_share.assert_called_once()


def test_season_year_match_still_reported_to_share():
    """
    电视剧主年份不符但目标季首播年份相符时（真正的新一季续作），照旧上报。
    """
    chain, helper = _chain_with_share_helper()
    media = _wrong_year_media()
    media.year = "2001"
    media.season_years = {3: "2026"}

    with patch.object(chain, "_run_native_media_recognize",
                      side_effect=lambda module_kwargs, cache: media), \
            patch.object(chain, "_supplement_media_recognize",
                         side_effect=lambda **kw: kw["mediainfo"]), \
            patch("app.startup.composition.chain.MoviePilotServerHelper", helper):
        chain.recognize_media(meta=_meta(), cache=False)

    helper.report_recognize_share.assert_called_once()
