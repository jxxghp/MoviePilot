"""
不同媒体来源之间的身份匹配与转换。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Final, Literal, Optional, cast

from pydantic import ValidationError

from app.application.server.mapping import get_media_mapping_port
from app.chain.media.contract import _MediaOwnerBase
from app.domain.context import MediaInfo
from app.domain.metainfo import MetaInfo
from app.schemas.event import (
    MediaRecognizeConvertEventData as _SchemaMediaRecognizeConvertEventData,
)
from app.schemas.mapping import MediaMapping, MediaMappingQuery
from app.schemas.media import normalize_media_source, resolve_media_identity
from app.schemas.types import ChainEventType, MediaSource, MediaType

_ProjectionPayload = dict[str, Any]
_ProjectionSource = Mapping[str, Any]


class _ProjectionRule(Enum):
    """
    标识内置身份投影规则或插件事件兜底。
    """

    # 根据豆瓣详情匹配 TMDB 身份。
    DOUBAN_TO_TMDB = auto()
    # 根据 Bangumi 详情匹配 TMDB 身份。
    BANGUMI_TO_TMDB = auto()
    # 根据 AniList 的多语言标题、年份和季信息匹配 TMDB 身份。
    ANILIST_TO_TMDB = auto()
    # 根据 IMDb 标识直接通过 TMDB 外部标识接口精确匹配 TMDB 身份。
    IMDB_TO_TMDB = auto()
    # 根据 TMDB 详情匹配豆瓣身份。
    TMDB_TO_DOUBAN = auto()
    # 根据 Bangumi 详情匹配豆瓣身份。
    BANGUMI_TO_DOUBAN = auto()
    # 交给插件事件完成未内置的来源转换。
    EVENT = auto()


_PROJECTION_RULES: Final = {
    (MediaSource.Douban, MediaSource.TMDB): _ProjectionRule.DOUBAN_TO_TMDB,
    (MediaSource.Bangumi, MediaSource.TMDB): _ProjectionRule.BANGUMI_TO_TMDB,
    (MediaSource.AniList, MediaSource.TMDB): _ProjectionRule.ANILIST_TO_TMDB,
    (MediaSource.IMDb, MediaSource.TMDB): _ProjectionRule.IMDB_TO_TMDB,
    (MediaSource.TMDB, MediaSource.Douban): _ProjectionRule.TMDB_TO_DOUBAN,
    (MediaSource.Bangumi, MediaSource.Douban): _ProjectionRule.BANGUMI_TO_DOUBAN,
}
_NUMERIC_SOURCE_RULES: Final = {
    _ProjectionRule.BANGUMI_TO_TMDB,
    _ProjectionRule.ANILIST_TO_TMDB,
    _ProjectionRule.TMDB_TO_DOUBAN,
    _ProjectionRule.BANGUMI_TO_DOUBAN,
}
# IMDb 原生条目标识必须为 tt 加数字，统一转小写后再用于查询与共享缓存键。
_IMDB_ID_PATTERN: Final = re.compile(r"^tt\d+$", re.IGNORECASE)


@dataclass(frozen=True)
class _ProjectionPlan:
    """
    保存一次身份投影的标准化输入和确定规则。

    :param rule: 来源与目标组合对应的内置匹配规则或事件回退规则
    :param source: 现有媒体身份所属的数据来源
    :param target: 需要转换到的数据来源
    :param media_id: 现有来源的规范化原生媒体标识
    :param media_type: 调用方限定的影视类型，None 表示未限定
    :param season: 投影时需要保留的电视剧季号，None 表示未指定
    """

    rule: _ProjectionRule
    source: MediaSource
    target: MediaSource
    media_id: str
    media_type: Optional[MediaType]
    season: Optional[int]


@dataclass(frozen=True)
class _TmdbMatch:
    """
    描述由来源详情生成的 TMDB 名称匹配请求。

    :param names: 按优先级排列、已去重的可匹配标题
    :param year: 来源确认的发行年份，None 表示未提供年份
    :param media_type: 匹配的电影或电视剧类型
    :param season: 用于 TMDB 匹配的季号，None 表示未指定
    :param include_season: 是否把已确定的季号写回匹配结果，默认不写入
    """

    names: tuple[str, ...]
    year: Optional[str]
    media_type: MediaType
    season: Optional[int]
    include_season: bool = False


@dataclass(frozen=True)
class _DoubanMatch:
    """
    描述由来源详情生成的豆瓣匹配请求。

    :param name: 用于豆瓣匹配的标题
    :param year: 来源确认的发行年份，None 表示未提供年份
    :param media_type: 限定的影视类型，None 表示未限定
    :param season: 用于标题解析的季号，None 表示未指定
    :param imdb_id: 可用于跨来源精确匹配的 IMDb 标识，None 时不使用该证据
    """

    name: str
    year: Optional[str]
    media_type: Optional[MediaType]
    season: Optional[int] = None
    imdb_id: Optional[str] = None


_ProjectionMatch = _TmdbMatch | _DoubanMatch


def _optional_text(value: object) -> Optional[str]:
    """
    把来源字段标准化为非空文本，避免把空值传给标题解析器。
    """
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _unique_names(values: Sequence[object]) -> tuple[str, ...]:
    """
    按来源优先级稳定去重可用于匹配的非空标题。
    """
    names: list[str] = []
    seen: set[str] = set()
    for value in values:
        name = _optional_text(value)
        if not name or name in seen:
            continue
        names.append(name)
        seen.add(name)
    return tuple(names)


def _build_projection_plan(
    target_source: MediaSource,
    media_source: MediaSource,
    media_id: str,
    media_type: Optional[MediaType],
    season: Optional[int],
) -> Optional[_ProjectionPlan]:
    """
    标准化身份并确定内置规则；不支持的组合保留给插件事件。
    """
    target = normalize_media_source(target_source)
    source, normalized_id = resolve_media_identity(
        media_source=media_source,
        media_id=media_id,
    )
    if not target or not source or not normalized_id:
        return None
    rule = _PROJECTION_RULES.get((source, target), _ProjectionRule.EVENT)
    if rule in _NUMERIC_SOURCE_RULES and not normalized_id.isdigit():
        return None
    if rule == _ProjectionRule.IMDB_TO_TMDB:
        if not _IMDB_ID_PATTERN.fullmatch(normalized_id):
            return None
        normalized_id = normalized_id.lower()
    return _ProjectionPlan(
        rule=rule,
        source=source,
        target=target,
        media_id=normalized_id,
        media_type=media_type,
        season=season,
    )


def _build_douban_tmdb_match(
    plan: _ProjectionPlan,
    source_info: _ProjectionSource,
) -> Optional[_TmdbMatch]:
    """
    把豆瓣详情投影为 TMDB 名称、年份、类型和季请求。
    """
    title = _optional_text(source_info.get("title"))
    if not title:
        return None
    meta = MetaInfo(title=title)
    original_title = _optional_text(source_info.get("original_title"))
    original_meta = MetaInfo(title=original_title) if original_title else meta
    source_type = source_info.get("media_type")
    inferred_type = (
        source_type
        if isinstance(source_type, MediaType)
        else MediaType.MOVIE
        if source_info.get("type") == "movie"
        else MediaType.TV
    )
    selected_season = plan.season if plan.season is not None else meta.begin_season
    return _TmdbMatch(
        names=_unique_names((original_meta.name, meta.cn_name, meta.en_name)),
        year=_optional_text(source_info.get("year")),
        media_type=plan.media_type or inferred_type,
        season=selected_season,
        include_season=True,
    )


def _build_bangumi_tmdb_match(
    plan: _ProjectionPlan,
    source_info: _ProjectionSource,
) -> Optional[_TmdbMatch]:
    """
    把 Bangumi 详情投影为 TMDB 名称匹配请求。
    """
    from app.domain.projection.bangumi import resolve_media_type

    title = _optional_text(source_info.get("name"))
    if not title:
        return None
    meta = MetaInfo(title=title)
    localized_title = _optional_text(source_info.get("name_cn"))
    localized_meta = MetaInfo(title=localized_title) if localized_title else meta
    selected_season = plan.season if plan.season is not None else meta.begin_season
    return _TmdbMatch(
        names=_unique_names((localized_meta.name, meta.name)),
        year=MediaProjectionOwner._extract_year_from_bangumi(source_info),
        media_type=plan.media_type or resolve_media_type(source_info),
        season=selected_season,
        include_season=(plan.media_type or resolve_media_type(source_info)) == MediaType.TV,
    )


def _build_anilist_tmdb_match(
    plan: _ProjectionPlan,
    source_info: _ProjectionSource,
) -> Optional[_TmdbMatch]:
    """
    复用 AniList 详情投影的多语言别名及续季解析，避免用季标题建立独立剧集身份。
    """
    media = MediaInfo(anilist_info=dict(source_info))
    raw_names = _unique_names(tuple(media.names or []) + (media.title, media.original_title))
    names = _unique_names(tuple(MetaInfo(name).name for name in raw_names) + raw_names)
    if not names:
        return None
    return _TmdbMatch(
        names=names,
        year=_optional_text(media.year),
        media_type=plan.media_type or media.type or MediaType.TV,
        season=plan.season if plan.season is not None else media.season,
        include_season=True,
    )


def _build_tmdb_douban_match(
    plan: _ProjectionPlan,
    source_info: _ProjectionSource,
) -> Optional[_DoubanMatch]:
    """
    把 TMDB 详情投影为豆瓣标题、年份和外部身份请求。
    """
    name = _optional_text(source_info.get("title") or source_info.get("name"))
    if not name:
        return None
    external_ids = source_info.get("external_ids")
    imdb_id = (
        _optional_text(external_ids.get("imdb_id"))
        if isinstance(external_ids, Mapping)
        else None
    )
    return _DoubanMatch(
        name=name,
        year=MediaProjectionOwner._extract_year_from_tmdb(source_info, plan.season),
        media_type=plan.media_type,
        imdb_id=imdb_id,
    )


def _build_bangumi_douban_match(
    plan: _ProjectionPlan,
    source_info: _ProjectionSource,
) -> Optional[_DoubanMatch]:
    """
    把 Bangumi 详情投影为豆瓣名称、年份、类型和季请求。
    """
    from app.domain.projection.bangumi import resolve_media_type

    title = _optional_text(source_info.get("name_cn") or source_info.get("name"))
    if not title:
        return None
    meta = MetaInfo(title=title)
    selected_season = plan.season if plan.season is not None else meta.begin_season
    return _DoubanMatch(
        name=meta.name,
        year=MediaProjectionOwner._extract_year_from_bangumi(source_info),
        media_type=plan.media_type or resolve_media_type(source_info),
        season=selected_season,
    )


def _build_projection_match(
    plan: _ProjectionPlan,
    source_info: _ProjectionSource,
) -> Optional[_ProjectionMatch]:
    """
    依据已确定规则纯计算目标来源所需的匹配参数。
    """
    builders = {
        _ProjectionRule.DOUBAN_TO_TMDB: _build_douban_tmdb_match,
        _ProjectionRule.BANGUMI_TO_TMDB: _build_bangumi_tmdb_match,
        _ProjectionRule.ANILIST_TO_TMDB: _build_anilist_tmdb_match,
        _ProjectionRule.TMDB_TO_DOUBAN: _build_tmdb_douban_match,
        _ProjectionRule.BANGUMI_TO_DOUBAN: _build_bangumi_douban_match,
    }
    builder = builders.get(plan.rule)
    return builder(plan, source_info) if builder else None


def _load_projection_source(
    owner: MediaProjectionOwner,
    plan: _ProjectionPlan,
) -> Optional[_ProjectionPayload]:
    """
    同步读取规则指定的来源详情。
    """
    if plan.rule == _ProjectionRule.DOUBAN_TO_TMDB:
        return owner.douban_info(doubanid=plan.media_id, mtype=plan.media_type)
    if plan.rule == _ProjectionRule.ANILIST_TO_TMDB:
        return cast(Optional[_ProjectionPayload], owner.run_module("anilist_info", anilist_id=int(plan.media_id)))
    if plan.rule in {
        _ProjectionRule.BANGUMI_TO_TMDB,
        _ProjectionRule.BANGUMI_TO_DOUBAN,
    }:
        return owner.bangumi_info(bangumiid=int(plan.media_id))
    # 旧模块入口运行时允许 mtype=None；cast 仅适配 ChainBase 过窄的静态签名。
    return owner.tmdb_info(
        tmdbid=int(plan.media_id),
        mtype=cast(MediaType, plan.media_type),
    )


async def _async_load_projection_source(
    owner: MediaProjectionOwner,
    plan: _ProjectionPlan,
) -> Optional[_ProjectionPayload]:
    """
    异步读取规则指定的来源详情。
    """
    if plan.rule == _ProjectionRule.DOUBAN_TO_TMDB:
        source_info = await owner.async_douban_info(
            doubanid=plan.media_id,
            mtype=plan.media_type,
        )
    elif plan.rule == _ProjectionRule.ANILIST_TO_TMDB:
        source_info = await owner.async_run_module("async_anilist_info", anilist_id=int(plan.media_id))
    elif plan.rule in {
        _ProjectionRule.BANGUMI_TO_TMDB,
        _ProjectionRule.BANGUMI_TO_DOUBAN,
    }:
        source_info = await owner.async_bangumi_info(bangumiid=int(plan.media_id))
    else:
        source_info = await owner.async_tmdb_info(
            tmdbid=int(plan.media_id),
            mtype=cast(MediaType, plan.media_type),
        )
    return source_info


def _apply_projection_match(
    owner: MediaProjectionOwner,
    match: _ProjectionMatch,
) -> Optional[_ProjectionPayload]:
    """
    同步执行纯匹配参数，并隔离对来源模块返回对象的修改。
    """
    if isinstance(match, _TmdbMatch):
        result = owner._match_tmdb_with_names(
            meta_names=match.names,
            year=match.year,
            mtype=match.media_type,
            season=match.season,
        )
        if result and match.include_season:
            return {**result, "season": match.season}
        return result
    return owner.match_doubaninfo(
        name=match.name,
        year=match.year,
        mtype=match.media_type,
        imdbid=match.imdb_id,
        season=match.season,
    )


async def _async_apply_projection_match(
    owner: MediaProjectionOwner,
    match: _ProjectionMatch,
) -> Optional[_ProjectionPayload]:
    """
    异步执行纯匹配参数，并隔离对来源模块返回对象的修改。
    """
    if isinstance(match, _TmdbMatch):
        result = await owner._async_match_tmdb_with_names(
            meta_names=match.names,
            year=match.year,
            mtype=match.media_type,
            season=match.season,
        )
        if result and match.include_season:
            return {**result, "season": match.season}
        return result
    return await owner.async_match_doubaninfo(
        name=match.name,
        year=match.year,
        mtype=match.media_type,
        imdbid=match.imdb_id,
        season=match.season,
    )


def _convert_builtin_projection(
    owner: MediaProjectionOwner,
    plan: _ProjectionPlan,
) -> Optional[_ProjectionPayload]:
    """
    同步执行来源读取、纯投影和目标匹配流程；IMDb 直连 TMDB 外部标识匹配。
    """
    if plan.rule == _ProjectionRule.IMDB_TO_TMDB:
        return owner.match_tmdbinfo(
            name="",
            mtype=plan.media_type,
            season=plan.season,
            imdbid=plan.media_id,
        )
    source_info = _load_projection_source(owner, plan)
    match = _build_projection_match(plan, source_info) if source_info else None
    return _apply_projection_match(owner, match) if match else None


async def _async_convert_builtin_projection(
    owner: MediaProjectionOwner,
    plan: _ProjectionPlan,
) -> Optional[_ProjectionPayload]:
    """
    异步执行来源读取、纯投影和目标匹配流程；IMDb 直连 TMDB 外部标识匹配。
    """
    if plan.rule == _ProjectionRule.IMDB_TO_TMDB:
        return await owner.async_match_tmdbinfo(
            name="",
            mtype=plan.media_type,
            season=plan.season,
            imdbid=plan.media_id,
        )
    source_info = await _async_load_projection_source(owner, plan)
    match = _build_projection_match(plan, source_info) if source_info else None
    return await _async_apply_projection_match(owner, match) if match else None


def _mapping_query(plan: _ProjectionPlan) -> MediaMappingQuery | None:
    """
    仅为非 TMDB 到 TMDB 的影视转换构造共享查询。

    :param plan: 已标准化的转换输入
    :return: 单向关系查询，其他转换返回 None
    """
    if plan.target != MediaSource.TMDB or plan.source == MediaSource.TMDB or plan.media_type == MediaType.MUSIC:
        return None
    try:
        return MediaMappingQuery(
            media_source=plan.source, media_id=plan.media_id,
            type="movie" if plan.media_type == MediaType.MOVIE else "tv" if plan.media_type == MediaType.TV else None,
            season=plan.season if plan.media_type != MediaType.MOVIE else None,
        )
    except ValidationError:
        return None


def _season_unlisted(result: _ProjectionPayload, season: object) -> bool:
    """
    判断 TMDB 详情是否给出了季列表却没有转换附带的季号。

    TMDB 季匹配未命中时会按整剧名称回退，转换仍附带请求的季号；只有详情带季列表时才能核实，
    缺少季列表的插件结果保持原有处理。

    :param result: 转换得到的完整 TMDB 详情
    :param season: 转换附带的 TMDB 季号，None 表示未指定
    :return: 详情给出季列表但其中没有该季时为 True
    """
    seasons = result.get("seasons")
    if season is None or not isinstance(seasons, Sequence) or isinstance(seasons, (str, bytes)):
        return False
    return not any(isinstance(item, Mapping) and item.get("season_number") == season for item in seasons)


def _extract_mapping(
    plan: _ProjectionPlan,
    query: MediaMappingQuery,
    result: _ProjectionPayload | None,
) -> MediaMapping | None:
    """
    从转换得到的 TMDB 原始详情提取单向关系，共享上报和详情页查找共用同一规则。

    :param plan: 原来源身份及转换上下文，结果未声明类型时回退到调用方类型
    :param query: 由同一转换计划生成的共享查询
    :param result: 转换得到的完整 TMDB 详情，失败为 None
    :return: 可共享的关系；结果缺少有效 TMDB 类型或 ID，或 TMDB 详情未列出附带的季时为 None
    """
    if not result:
        return None
    try:
        raw_type = result.get("media_type")
        media_type = raw_type if isinstance(raw_type, MediaType) else MediaType.from_agent(str(raw_type or ""))
        media_type = media_type or plan.media_type
        if media_type not in (MediaType.MOVIE, MediaType.TV):
            return None
        target_type: Literal["movie", "tv"] = "movie" if media_type == MediaType.MOVIE else "tv"
        tmdb_season = result.get("season") if target_type == "tv" else None
        if _season_unlisted(result, tmdb_season):
            # 整剧回退命中的季号未经核实，不能写成不存在的季链接；订阅转换结果本身不受影响。
            return None
        return MediaMapping.model_validate({
            **query.model_dump(), "type": query.type or target_type,
            "tmdb_id": result.get("id"), "tmdb_type": target_type, "tmdb_season": tmdb_season,
        })
    except (ValidationError, TypeError, ValueError):
        # 未提供有效 TMDB 身份的旧插件结果继续返回业务调用方，但不能污染公共关系表。
        return None


def _share_mapping(plan: _ProjectionPlan, result: _ProjectionPayload | None) -> None:
    """
    从成功的 TMDB 原始详情提取关系并后台共享；不影响原转换结果与插件兼容合同。

    :param plan: 原来源身份及转换上下文
    :param result: 成功转换的完整 TMDB 详情，失败为 None
    """
    port = get_media_mapping_port()
    query = _mapping_query(plan)
    if port is None or query is None:
        return
    mapping = _extract_mapping(plan, query, result)
    if mapping is not None:
        port.share(mapping)


class MediaProjectionOwner(_MediaOwnerBase):
    """
    不同媒体来源之间的身份匹配与转换。
    """

    def _dispatch_projection_event(
        self,
        plan: _ProjectionPlan,
    ) -> Optional[_ProjectionPayload]:
        """
        同步把非内置来源组合交给官方插件转换事件。
        """
        event_data = _SchemaMediaRecognizeConvertEventData(
            media_source=plan.source,
            media_id=plan.media_id,
            target_media_source=plan.target,
        )
        event = self.eventmanager.send_event(
            ChainEventType.MediaRecognizeConvert,
            event_data,
        )
        return (
            event_data.media_dict
            if event and event_data.media_dict
            else None
        )

    async def _async_dispatch_projection_event(
        self,
        plan: _ProjectionPlan,
    ) -> Optional[_ProjectionPayload]:
        """
        异步把非内置来源组合交给官方插件转换事件。
        """
        event_data = _SchemaMediaRecognizeConvertEventData(
            media_source=plan.source,
            media_id=plan.media_id,
            target_media_source=plan.target,
        )
        event = await self.eventmanager.async_send_event(
            ChainEventType.MediaRecognizeConvert,
            event_data,
        )
        return (
            event_data.media_dict
            if event and event_data.media_dict
            else None
        )

    def convert_media_identity(
        self,
        target_source: MediaSource,
        media_source: MediaSource,
        media_id: str,
        mtype: Optional[MediaType] = None,
        season: Optional[int] = None,
    ) -> Optional[_ProjectionPayload]:
        """
        使用统一媒体身份在影视来源之间同步转换原始详情。
        """
        plan = _build_projection_plan(
            target_source, media_source, media_id, mtype, season
        )
        if not plan:
            return None
        query = _mapping_query(plan)
        port = get_media_mapping_port()
        shared = port.query(query) if port is not None and query is not None else None
        if shared:
            result = self.tmdb_info(tmdbid=shared.tmdb_id, mtype=MediaType.MOVIE if shared.tmdb_type == "movie" else MediaType.TV)
            if result:
                return {**result, "season": shared.tmdb_season} if shared.tmdb_season is not None else result
        if plan.rule == _ProjectionRule.EVENT:
            result = MediaProjectionOwner._dispatch_projection_event(self, plan)
        else:
            result = _convert_builtin_projection(self, plan)
        _share_mapping(plan, result)
        return result

    @staticmethod
    def _extract_year_from_bangumi(
        bangumiinfo: Mapping[str, Any],
    ) -> Optional[str]:
        """
        从 Bangumi 上映日期中提取四位年份。
        """
        release_date = _optional_text(
            bangumiinfo.get("date") or bangumiinfo.get("air_date")
        )
        return release_date[:4] if release_date else None

    @staticmethod
    def _extract_year_from_tmdb(
        tmdbinfo: Mapping[str, Any],
        season: Optional[int] = None,
    ) -> Optional[str]:
        """
        优先从电影上映日期、再从指定季首播日期、最后从剧集首播日期中提取年份。

        :param tmdbinfo: TMDB 电影或电视剧详情字典
        :param season: 指定电视剧季号，为 None 或未命中季日期时回退 ``first_air_date``
        :return: 四位年份文本；缺少有效日期字段时返回 None
        """
        release_date = _optional_text(tmdbinfo.get("release_date"))
        if release_date:
            return release_date[:4]
        seasons = tmdbinfo.get("seasons")
        if (
            isinstance(seasons, Sequence)
            and not isinstance(seasons, (str, bytes))
            and season is not None
        ):
            for season_info in seasons:
                if not isinstance(season_info, Mapping):
                    continue
                season_number = season_info.get("season_number")
                if isinstance(season_number, bool) or season_number != season:
                    continue
                air_date = _optional_text(season_info.get("air_date"))
                if air_date:
                    return air_date[:4]
        first_air_date = _optional_text(tmdbinfo.get("first_air_date"))
        return first_air_date[:4] if first_air_date else None

    def _match_tmdb_with_names(
        self,
        meta_names: Sequence[str],
        year: Optional[str],
        mtype: MediaType,
        season: Optional[int] = None,
    ) -> Optional[_ProjectionPayload]:
        """
        按稳定名称顺序同步匹配第一条 TMDB 结果。
        """
        for name in meta_names:
            tmdbinfo = self.match_tmdbinfo(
                name=name,
                year=year,
                mtype=mtype,
                season=season,
            )
            if tmdbinfo:
                return tmdbinfo
        return None

    async def _async_match_tmdb_with_names(
        self,
        meta_names: Sequence[str],
        year: Optional[str],
        mtype: MediaType,
        season: Optional[int] = None,
    ) -> Optional[_ProjectionPayload]:
        """
        按稳定名称顺序异步匹配第一条 TMDB 结果。
        """
        for name in meta_names:
            tmdbinfo = await self.async_match_tmdbinfo(
                name=name,
                year=year,
                mtype=mtype,
                season=season,
            )
            if tmdbinfo:
                return tmdbinfo
        return None

    async def async_convert_media_identity(
        self,
        target_source: MediaSource,
        media_source: MediaSource,
        media_id: str,
        mtype: Optional[MediaType] = None,
        season: Optional[int] = None,
    ) -> Optional[_ProjectionPayload]:
        """
        使用统一媒体身份在影视来源之间异步转换原始详情。
        """
        plan = _build_projection_plan(
            target_source, media_source, media_id, mtype, season
        )
        if not plan:
            return None
        query = _mapping_query(plan)
        port = get_media_mapping_port()
        shared = await port.async_query(query) if port is not None and query is not None else None
        if shared:
            result = await self.async_tmdb_info(tmdbid=shared.tmdb_id, mtype=MediaType.MOVIE if shared.tmdb_type == "movie" else MediaType.TV)
            if result:
                return {**result, "season": shared.tmdb_season} if shared.tmdb_season is not None else result
        if plan.rule == _ProjectionRule.EVENT:
            result = await MediaProjectionOwner._async_dispatch_projection_event(
                self, plan
            )
        else:
            result = await _async_convert_builtin_projection(self, plan)
        _share_mapping(plan, result)
        return result

    async def async_match_media_mapping(
        self,
        query: MediaMappingQuery,
    ) -> MediaMapping | None:
        """
        用订阅同款转换为非 TMDB 影视来源查找 TMDB 关系，成功结果由转换流程尽力写回共享表。

        只复用 `async_convert_media_identity`，不另写匹配流程；返回值与本次上报的关系
        使用同一提取规则，因此逐字段一致。共享关系已由调用方先行查询。

        :param query: 已校验的原来源身份、影视类型和季号
        :return: 本次转换得到的关系；来源不受支持、未匹配或结果无效时为 None
        """
        mtype = MediaType.MOVIE if query.type == "movie" else MediaType.TV if query.type == "tv" else None
        plan = _build_projection_plan(MediaSource.TMDB, query.media_source, query.media_id, mtype, query.season)
        mapping_query = _mapping_query(plan) if plan else None
        if plan is None or mapping_query is None:
            return None
        result = await MediaProjectionOwner.async_convert_media_identity(
            self,
            target_source=MediaSource.TMDB,
            media_source=query.media_source,
            media_id=query.media_id,
            mtype=mtype,
            season=query.season,
        )
        return _extract_mapping(plan, mapping_query, result)
