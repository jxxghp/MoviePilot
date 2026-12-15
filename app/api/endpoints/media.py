"""
提供媒体识别、详情、图片和季集信息查询接口。
"""

from pathlib import Path
from typing import Annotated, Any, List, Optional, Union, cast
from uuid import UUID

from fastapi import Body, Depends, HTTPException, Query
from pydantic import BeforeValidator, ValidationError

from app.adapters.web.security.access import verify_apitoken, verify_token
from app.api.context import get_classification_runtime
from app.api.dependencies.auth import (
    get_current_active_user,
    get_current_active_user_async,
    require_web_operation,
)
from app.api.dependencies.history import get_mediaserver_query_service
from app.api.dependencies.subscription import get_subscription_query_service
from app.api.principal import ApiPrincipal
from app.api.response import (
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.application.classification.runtime import ClassificationRuntime
from app.application.configuration import get_api_runtime_config_snapshot
from app.application.mediaserver import MediaServerItemRef, MediaServerQueryService
from app.application.module import get_module_manager
from app.application.server.lookup import (
    MediaMappingLookupBusy,
    MediaMappingLookupFailed,
    MediaMappingLookupUnavailable,
    get_media_mapping_lookup,
)
from app.application.server.mapping import get_media_mapping_port
from app.application.subscription.contract import SubscriptionIdentity
from app.application.subscription.query import SubscriptionQueryService
from app.chain.media import MediaChain
from app.chain.scraping import ScrapingChain
from app.chain.tmdb import TmdbChain
from app.domain.context import Context, MediaInfo, MusicInfo
from app.domain.media import is_music_media_source, normalize_music_type, parse_media_source_selection
from app.domain.meta.metabase import MetaBase
from app.domain.meta.metamusic import MetaMusic
from app.domain.metainfo import MetaInfo, MetaInfoPath
from app.runtime.features import media_enabled, music_enabled
from app.schemas.category import CategoryConfig as _SchemaCategoryConfig
from app.schemas.category import MediaCategoryMap as _SchemaMediaCategoryMap
from app.schemas.context import Context as _SchemaContext
from app.schemas.context import MediaDetailResult as _SchemaMediaDetailResult
from app.schemas.context import MediaEpisodeGroup as _SchemaMediaEpisodeGroup
from app.schemas.context import MediaInfo as _SchemaMediaInfo
from app.schemas.context import MediaPerson as _SchemaMediaPerson
from app.schemas.context import MediaSearchResults as _SchemaMediaSearchResults
from app.schemas.context import MediaSeason as _SchemaMediaSeason
from app.schemas.event import MediaSourceInfo as _SchemaMediaSourceInfo
from app.schemas.file import FileItem as _SchemaFileItem
from app.schemas.mapping import MediaMapping, MediaMappingMatchQuery, MediaMappingQuery
from app.schemas.media import MediaStatusQuery, MediaStatusResult, normalize_media_source, resolve_media_identity
from app.schemas.response import Response as _SchemaResponse
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.schemas.types import MUSIC_ENTITY_ALBUM, MUSIC_ENTITY_RECORDING, MediaSource, MediaType, MusicEntityType

router = ResponseAPIRouter()


@router.get("/mapping", summary="查询已有的 TMDB 共享关系", response_model=MediaMapping | None)
async def media_mapping(
    query: Annotated[MediaMappingQuery, Query()],
    _: ApiPrincipal = Depends(get_current_active_user_async),
) -> MediaMapping | None:
    """
    只查询缓存或中心已有关系，不进行名称匹配，不阻塞媒体详情请求。

    :param query: 非 TMDB 原来源身份和可选影视类型、季号
    :param _: 已认证的当前用户
    :return: 已知的 TMDB 关系；未命中、未启用或服务故障时为 None
    """
    port = get_media_mapping_port()
    return await port.async_query(query) if port is not None else None


@router.post(
    "/mapping/match",
    summary="按需查找 TMDB 共享关系",
    response_model=MediaMapping | None,
    responses={
        429: {"model": _SchemaResponse[None], "description": "同时查找的条目已达上限，请稍后重试"},
        502: {"model": _SchemaResponse[None], "description": "查找超时或失败，本次没有结论"},
        503: {"model": _SchemaResponse[None], "description": "查找服务暂不可用，例如正在关停"},
    },
)
async def match_media_mapping(
    query: Annotated[MediaMappingMatchQuery, Body()],
    _: ApiPrincipal = Depends(get_current_active_user_async),
) -> MediaMapping | None:
    """
    用户主动点击时查找 TMDB 关系，未命中共享关系时执行与订阅相同的转换并尽力写回共享表。

    共享关系始终优先；同一条目同一时间只查找一次，请求断开不会取消查找，
    10 分钟内的结论直接复用。

    :param query: 非 TMDB 原来源身份、必填影视类型和可选季号
    :param _: 已认证的当前用户
    :return: TMDB 关系；查找已完成但没有找到时为 None
    :raises HTTPException: 同时查找已满返回 429，查找失败返回 502，服务不可用返回 503
    """
    lookup = get_media_mapping_lookup()
    if lookup is None:
        raise HTTPException(status_code=503, detail="TMDB 链接查找服务尚未就绪")
    try:
        return await lookup.lookup(query)
    except MediaMappingLookupBusy as err:
        raise HTTPException(status_code=429, detail="同时查找的条目过多，请稍后重试") from err
    except MediaMappingLookupFailed as err:
        raise HTTPException(status_code=502, detail="查找 TMDB 链接失败，请稍后重试") from err
    except MediaMappingLookupUnavailable as err:
        raise HTTPException(status_code=503, detail="TMDB 链接查找服务暂不可用") from err


@router.post("/status", summary="批量查询本地入库与订阅状态", response_model=list[MediaStatusResult])
async def media_status(
    items: Annotated[list[MediaStatusQuery], Body(min_length=1, max_length=50, description="按展示顺序提交的媒体，最多 50 项")],
    library: MediaServerQueryService = Depends(get_mediaserver_query_service),
    subscriptions: SubscriptionQueryService = Depends(get_subscription_query_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> list[MediaStatusResult]:
    """
    在单次请求内查询卡片状态，顺序复用请求级数据库会话，不访问外部媒体服务器。

    :param items: 当前可见卡片的身份与匹配元数据，最多 50 项
    :param library: 本地媒体库查询服务
    :param subscriptions: 订阅查询服务
    :param current_user: 当前用户，普通用户只能看到自己的订阅
    :return: 与输入同序的入库标识、所属服务器、订阅状态及各季模式，不返回完整订阅
    """
    return [await _query_media_status(item, library, subscriptions, current_user) for item in items]


async def _find_mapped_library_item(
    item: MediaStatusQuery,
    library: MediaServerQueryService,
    season: Optional[int],
) -> Optional[MediaServerItemRef]:
    """
    原来源未入库时，用已有 TMDB 关系再次查询本地媒体库，不执行名称匹配或读取媒体详情。

    目标类型与季号以映射为准；目标季未知时保留请求季约束，第零季也是有效季号。
    来源标题和年份不属于 TMDB 身份，不能带入回退查询。

    :param item: 未命中的卡片身份及影视类型
    :param library: 只访问本地缓存的媒体库查询服务
    :param season: 请求显式指定或从标题解析的来源季号
    :return: 映射目标在本地缓存中的条目；无有效关系或目标未入库时为 None
    """
    if (item.media_source is None or item.media_source == MediaSource.TMDB or not item.media_id
            or item.mtype not in (MediaType.MOVIE, MediaType.TV)):
        return None
    port = get_media_mapping_port()
    if port is None:
        return None
    try:
        query = MediaMappingQuery(
            media_source=item.media_source, media_id=item.media_id,
            type="movie" if item.mtype == MediaType.MOVIE else "tv",
            season=season if item.mtype == MediaType.TV else None,
        )
    except ValidationError:
        # 卡片身份协议更宽，不能因共享关系不支持其 ID 或季号而使整个批次失败。
        return None
    mapping = await port.async_query(query)
    if mapping is None:
        return None
    target_type = MediaType.MOVIE if mapping.tmdb_type == "movie" else MediaType.TV
    target_season = mapping.tmdb_season if mapping.tmdb_season is not None else season
    return await library.find_item(
        media_source=MediaSource.TMDB, media_id=str(mapping.tmdb_id), mtype=target_type.value,
        season=target_season if target_type == MediaType.TV else None,
    )


async def _query_media_status(
    item: MediaStatusQuery,
    library: MediaServerQueryService,
    subscriptions: SubscriptionQueryService,
    current_user: ApiPrincipal,
) -> MediaStatusResult:
    """
    入库未命中时复用已有 TMDB 关系，保留标题、年份回退与订阅 owner 限制。

    :param item: 单个媒体的稳定身份与回退元数据
    :param library: 只访问本地数据库的媒体库查询服务
    :param subscriptions: 订阅查询服务
    :param current_user: 决定订阅 owner 范围的当前主体
    :return: 单个媒体的轻量状态；条目标识和服务器名来自同一缓存记录
    """
    metadata = MetaInfo(item.title) if item.title else None
    title = metadata.name if metadata else None
    season = item.season if item.season is not None else metadata.begin_season if metadata else None
    media_item = None
    if item.mtype != MediaType.MUSIC:
        media_item = await library.find_item(
            title=title, year=item.year, mtype=item.mtype.value if item.mtype else None,
            media_source=item.media_source, media_id=item.media_id, season=season,
        )
        if media_item is None:
            media_item = await _find_mapped_library_item(item, library, season)
    candidates = []
    if item.media_source and item.media_id:
        candidates = await subscriptions.list_by_media_identity(item.media_source, item.media_id, item.music_type)
    accessible = [
        record for record in candidates
        if current_user.is_superuser or (bool(record.username) and record.username == current_user.name)
    ]
    if item.mtype is not None:
        accessible = [record for record in accessible if record.type == item.mtype.value]
    matched = [record for record in accessible if season is None or record.season == season]
    if (not matched and item.media_source and item.media_id
            and item.mtype is not None and item.mtype in (MediaType.MOVIE, MediaType.TV)):
        projected = await subscriptions.list_by_projected_identity(
            SubscriptionIdentity(
                media_source=item.media_source, media_id=item.media_id, type=item.mtype.value,
                season=season,
            ),
            username=None if current_user.is_superuser else current_user.name,
        )
        accessible.extend(projected)
        matched = [record for record in accessible if season is None or record.season == season]
    if not matched and title and item.mtype in (MediaType.MOVIE, MediaType.TV):
        fallback = await subscriptions.list_by_video_metadata(
            title=title, year=item.year, media_type=item.mtype, season=season,
        )
        matched = [
            record for record in fallback
            if current_user.is_superuser or (bool(record.username) and record.username == current_user.name)
        ]
    return MediaStatusResult(
        item_id=media_item.item_id if media_item else None,
        server=media_item.server if media_item else None,
        subscribed=bool(matched),
        seasons={
            record.season: "normal" if not record.best_version else "best_version_full" if record.best_version_full else "best_version"
            for record in accessible
            if record.type == MediaType.TV.value and record.season is not None
        },
    )


_BUILTIN_MEDIA_SOURCES = (
    _SchemaMediaSourceInfo(name="TheMovieDb", media_source=MediaSource.TMDB),
    _SchemaMediaSourceInfo(name="豆瓣", media_source=MediaSource.Douban),
    _SchemaMediaSourceInfo(name="Bangumi", media_source=MediaSource.Bangumi),
    _SchemaMediaSourceInfo(name="AniList", media_source=MediaSource.AniList),
    _SchemaMediaSourceInfo(name="IMDb", media_source=MediaSource.IMDb),
    _SchemaMediaSourceInfo(name="TVDB", media_source=MediaSource.TVDB),
    _SchemaMediaSourceInfo(
        name="MusicBrainz",
        media_source=MediaSource.MusicBrainz,
        media_types=[MediaType.MUSIC],
    ),
    _SchemaMediaSourceInfo(
        name="TheAudioDB",
        media_source=MediaSource.TheAudioDB,
        media_types=[MediaType.MUSIC],
    ),
    _SchemaMediaSourceInfo(
        name="豆瓣音乐",
        media_source=MediaSource.DoubanMusic,
        media_types=[MediaType.MUSIC],
    ),
)

_BUILTIN_MEDIA_SOURCE_MODULES = {
    MediaSource.TMDB: "TheMovieDbModule",
    MediaSource.Douban: "DoubanModule",
    MediaSource.Bangumi: "BangumiModule",
    MediaSource.AniList: "AniListModule",
    MediaSource.IMDb: "ImdbModule",
    MediaSource.TVDB: "TheTvDbModule",
    MediaSource.MusicBrainz: "MusicBrainzModule",
    MediaSource.TheAudioDB: "TheAudioDbModule",
    MediaSource.DoubanMusic: "DoubanModule",
}


def _enabled_builtin_media_sources() -> set[MediaSource]:
    """
    按宿主模块启用状态返回可供前端选择的内置媒体来源。
    """
    try:
        enabled_module_ids = {
            spec.id for spec in get_module_manager().list_enabled_specs()
        }
    except RuntimeError:
        # 兼容应用组合根尚未装配时的直接调用，正式请求始终走已装配的运行目录。
        return set(_BUILTIN_MEDIA_SOURCE_MODULES)
    return {
        media_source
        for media_source, module_id in _BUILTIN_MEDIA_SOURCE_MODULES.items()
        if module_id in enabled_module_ids
    }


def _registered_media_sources() -> list[_SchemaMediaSourceInfo]:
    """
    合并内置与启用插件声明的媒体来源，并按来源标识去重。
    """
    from app.application.plugin.runtime import get_plugin_manager

    enabled_builtin_sources = _enabled_builtin_media_sources()
    result = [
        source
        for source in _BUILTIN_MEDIA_SOURCES
        if source.media_source in enabled_builtin_sources
    ]
    seen = {source.media_source for source in result}
    for raw_source in get_plugin_manager().get_media_sources():
        try:
            source = _SchemaMediaSourceInfo.model_validate(raw_source)
        except Exception:
            continue
        if source.media_source in seen:
            continue
        result.append(source)
        seen.add(source.media_source)
    if not music_enabled():
        result = [source.model_copy(update={"media_types": kinds}) for source in result
                  if (kinds := [kind for kind in source.media_types if media_enabled(kind)])]
    return result


def _split_media_source_query(value: object) -> tuple[str, ...]:
    """
    展开重复或逗号分隔的来源参数，并在枚举校验前规范历史别名。
    """
    if value in (None, ""):
        return ()
    values = value if isinstance(value, (list, tuple)) else (value,)
    sources = tuple(source.strip() for item in values for source in str(item).split(",") if source.strip())
    return tuple(normalized.value if (normalized := normalize_media_source(source)) else source for source in sources)


MediaSourceQuery = Annotated[
    tuple[MediaSource, ...],
    BeforeValidator(_split_media_source_query),
    Query(),
]


def _get_search_result_source(
    obj: Union[_SchemaMediaInfo, _SchemaMediaPerson, dict[str, Any]],
) -> Any:
    """
    读取影视、人物或音乐搜索结果中的媒体来源标识。
    """
    if isinstance(obj, dict):
        return obj.get("media_source") or obj.get("source")
    return getattr(obj, "media_source", None) or getattr(obj, "source", None)


def _serialize_search_result(obj: Any) -> dict[str, Any]:
    """
    将域对象或 Pydantic 人物对象转换为统一搜索响应字典。
    """
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "to_dict"):
        return cast(dict[str, Any], obj.to_dict())
    if hasattr(obj, "model_dump"):
        return cast(dict[str, Any], obj.model_dump())
    return {}


def _is_valid_source_media_id(
    media_source: Optional[MediaSource],
    media_id: str,
) -> bool:
    """
    按媒体数据源校验原生 ID，并兼容豆瓣音乐的曲目复合 ID。
    """
    normalized_source, normalized_media_id = resolve_media_identity(
        media_source=media_source,
        media_id=media_id,
    )
    if not normalized_source or not normalized_media_id:
        return False
    if normalized_source == MediaSource.MusicBrainz:
        try:
            UUID(normalized_media_id)
            return True
        except (TypeError, ValueError):
            return False
    if normalized_source == MediaSource.DoubanMusic and ":" in normalized_media_id:
        album_id, track_number = normalized_media_id.split(":", 1)
        return album_id.isdigit() and track_number.isdigit()
    if normalized_source == MediaSource.IMDb:
        return normalized_media_id.startswith("tt") and normalized_media_id[2:].isdigit()
    return True


def _build_recognize_metainfo(
    title: str,
    subtitle: Optional[str] = None,
    custom_words: Optional[str] = None,
) -> MetaBase:
    """
    构造标题识别元数据，并兼容第三方客户端传入媒体文件路径。
    """
    custom_word_list = custom_words.split("\n") if custom_words else None
    normalized_title = title.replace("\\", "/")
    title_path = Path(normalized_title)
    if (
        ("/" in title or "\\" in title)
        and "://" not in title
        and title_path.suffix.lower() in get_api_runtime_config_snapshot().media_extensions
    ):
        metainfo = MetaInfoPath(
            title_path,
            custom_words=custom_word_list,
        )
        metainfo.title = title
        return metainfo
    return MetaInfo(title, subtitle, custom_words=custom_word_list)


def _build_media_seasons(
    mediainfo: Any,
    season: Optional[int] = None,
) -> List[_SchemaMediaSeason]:
    """
    将任意数据源的统一媒体信息转换为季信息响应。
    """
    seasons_info = []
    for item in mediainfo.season_info or []:
        season_number = item.get("season_number")
        if season is not None and season_number != season:
            continue
        seasons_info.append(
            _SchemaMediaSeason(
                air_date=item.get("air_date"),
                episode_count=item.get("episode_count"),
                name=item.get("name"),
                overview=item.get("overview"),
                poster_path=item.get("poster_path") or mediainfo.poster_path,
                season_number=season_number,
                vote_average=item.get("vote_average"),
            )
        )
    if seasons_info:
        return seasons_info

    season_numbers = sorted((mediainfo.seasons or {}).keys())
    if season is not None:
        season_numbers = [season]
    elif not season_numbers:
        season_numbers = [mediainfo.season or 1]
    return [
        _SchemaMediaSeason(
            season_number=season_number,
            poster_path=mediainfo.poster_path,
            name=f"第 {season_number} 季",
            air_date=mediainfo.release_date,
            overview=mediainfo.overview,
            vote_average=mediainfo.vote_average,
            episode_count=(len((mediainfo.seasons or {}).get(season_number) or []) or mediainfo.number_of_episodes),
        )
        for season_number in season_numbers
    ]


@router.get("/recognize", summary="识别媒体信息（种子）", response_model=_SchemaContext)
async def recognize(
    title: str,
    subtitle: Optional[str] = None,
    custom_words: Optional[str] = None,
    media_source: Optional[MediaSource] = None,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    根据标题、副标题识别媒体信息

    :param title: 标题
    :param subtitle: 副标题
    :param custom_words: 临时识别词（每行一条规则），传入时仅在本次识别中生效，不会保存到系统配置
    :param media_source: 请求级识别数据源
    :param _: 已校验的访问令牌载荷
    """
    # 识别媒体信息，传入临时识别词时优先于系统配置的识别词生效
    metainfo = _build_recognize_metainfo(title, subtitle, custom_words)
    # 显式音乐来源需要按音乐元数据解析，避免名称测试误入影视识别。
    if is_music_media_source(media_source) and not isinstance(metainfo, MetaMusic):
        metainfo = MetaMusic.parse_query(title)
    mediainfo = await MediaChain().async_recognize_by_meta(
        metainfo,
        media_source=media_source,
    )
    # 未匹配到媒体时也返回解析元数据，便于识别测试查看识别词应用情况和解析结果
    return Context(meta_info=metainfo, media_info=mediainfo).to_dict()


@router.get(
    "/recognize2",
    summary="识别种子媒体信息（API_TOKEN）",
    response_model=_SchemaContext,
)
async def recognize2(
    _: Annotated[str, Depends(verify_apitoken)],
    title: str,
    subtitle: Optional[str] = None,
    custom_words: Optional[str] = None,
    media_source: Optional[MediaSource] = None,
) -> Any:
    """
    根据标题、副标题识别媒体信息 API_TOKEN认证（?token=xxx）
    """
    # 识别媒体信息
    return await recognize(title, subtitle, custom_words, media_source)


@router.get("/recognize_file", summary="识别媒体信息（文件）", response_model=_SchemaContext)
async def recognize_file(
    path: str,
    media_source: Optional[MediaSource] = None,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    根据文件路径识别媒体信息，影视与音乐统一走媒体链路径识别入口
    """
    # 识别媒体信息
    context = await MediaChain().async_recognize_by_path(path, media_source=media_source)
    if context:
        return context.to_dict()
    return _SchemaContext()


@router.get(
    "/recognize_file2",
    summary="识别文件媒体信息（API_TOKEN）",
    response_model=_SchemaContext,
)
async def recognize_file2(
    path: str,
    _: Annotated[str, Depends(verify_apitoken)],
    media_source: Optional[MediaSource] = None,
) -> Any:
    """
    根据文件路径识别媒体信息 API_TOKEN认证（?token=xxx）
    """
    # 识别媒体信息
    return await recognize_file(path, media_source)


@router.get(
    "/search",
    summary="搜索媒体/人物/艺术家信息",
    response_model=_SchemaMediaSearchResults,
)
async def search(
    title: str,
    type: Optional[str] = "media",
    page: int = 1,
    count: int = 8,
    media_source: MediaSourceQuery = (),
    music_type: Optional[MusicEntityType] = None,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    模糊搜索媒体、合集、影视人物、音乐艺术家或音乐信息列表。

    :param title: 搜索关键词
    :param type: 搜索类型，支持 media、music、collection、person
    :param page: 页码
    :param count: 每页数量
    :param media_source: 请求级搜索数据源枚举；可重复传入，逗号格式仅用于兼容旧客户端
    :param music_type: 可选音乐实体类型；未指定时音乐搜索仅返回单曲和专辑，显式指定时用于实体选择
    :param _: Token校验
    :return: 搜索结果列表
    """

    # 直接函数调用也可能绕过 FastAPI/Pydantic，仅在该测试与内部兼容边界补一次规范化。
    selected_sources = (
        media_source
        if isinstance(media_source, tuple) and all(isinstance(source, MediaSource) for source in media_source)
        else parse_media_source_selection(",".join(_split_media_source_query(media_source)))
    )
    selected_sources = tuple(dict.fromkeys(selected_sources))
    source_selection = selected_sources or None

    media_chain = MediaChain()
    is_music = type == "music" or any(is_music_media_source(source) for source in selected_sources)
    if type == "person":
        persons = await media_chain.async_search_persons(name=title, media_source=source_selection)
        result = [_serialize_search_result(person) for person in persons or []]
    elif is_music:
        music_types = (music_type,) if music_type else (MUSIC_ENTITY_RECORDING, MUSIC_ENTITY_ALBUM)
        filtered_music_results = await media_chain.async_search_music(
            query=title,
            limit=page * count,
            media_source=source_selection,
            music_types=music_types,
        )
        result = [media.to_dict() for media in filtered_music_results] if filtered_music_results else []
    elif type == "media":
        _media_meta, medias = await media_chain.async_search(title=title, media_source=source_selection)
        result = [media.to_dict() for media in medias] if medias else []
    elif type == "collection":
        collections = await media_chain.async_search_collections(name=title, media_source=source_selection)
        result = [collection.to_dict() for collection in collections] if collections else []
    # 人物信息分支
    else:
        persons = await media_chain.async_search_persons(name=title, media_source=source_selection)
        result = [_serialize_search_result(person) for person in persons or []]

    if not result:
        return []

    # 排序和分页
    search_source = get_api_runtime_config_snapshot().search_source
    setting_order = search_source.split(",") if search_source else []
    sort_order = {source: index for index, source in enumerate(setting_order)}

    sorted_result = sorted(result, key=lambda x: sort_order.get(_get_search_result_source(x), 4))
    return sorted_result[(page - 1) * count : page * count]


@router.get(
    "/source",
    summary="获取媒体数据源",
    response_model=list[_SchemaMediaSourceInfo],
)
def source(
    _: _SchemaTokenPayload = Depends(verify_token), page: CompatiblePageParam = None, count: CompatibleCountParam = None
) -> list[_SchemaMediaSourceInfo]:
    """
    返回内置及启用插件注册的媒体数据源，供前端统一构造来源选项。
    """
    return _registered_media_sources()


def _scrape_impl(
    fileitem: _SchemaFileItem,
    storage: Optional[str] = "local",
    media_source: Optional[MediaSource] = None,
    media_id: Optional[str] = None,
    type_name: Optional[MediaType] = None,
    music_type: Optional[str] = None,
    episode_group: Optional[str] = None,
) -> Any:
    """
    刮削媒体信息，可按请求指定媒体数据源及其原生ID

    :param fileitem: 待刮削文件项
    :param storage: 文件所在存储
    :param media_source: 请求级媒体数据源
    :param media_id: 数据源原生ID
    :param type_name: 媒体类型
    :param music_type: 音乐实体类型，支持 recording 和 album
    :param episode_group: TMDB 电视剧剧集组
    """
    if not fileitem or not fileitem.path:
        return _SchemaResponse(success=False, message="刮削路径无效")
    has_explicit_media_id = media_id is not None
    normalized_media_id = str(media_id).strip() if has_explicit_media_id else None
    if has_explicit_media_id and not normalized_media_id:
        return _SchemaResponse(success=False, message="媒体ID格式无效")
    if normalized_media_id and not media_source:
        return _SchemaResponse(success=False, message="指定媒体ID时必须同时指定媒体数据源")
    if normalized_media_id and not _is_valid_source_media_id(media_source, normalized_media_id):
        return _SchemaResponse(success=False, message="媒体ID格式无效")

    is_music = (
        type_name == MediaType.MUSIC or is_music_media_source(media_source) or MediaChain.is_audio_path(fileitem.path)
    )
    if is_music:
        if type_name not in (None, MediaType.MUSIC):
            return _SchemaResponse(success=False, message="音乐元数据源只能用于音乐刮削")
        music_info: Optional[MusicInfo] = None
        if normalized_media_id:
            normalized_music_type = normalize_music_type(
                music_type or MUSIC_ENTITY_RECORDING,
                allow_artist=False,
            )
            if not normalized_music_type:
                return _SchemaResponse(
                    success=False,
                    message="音乐实体类型无效，仅支持 recording 或 album",
                )
            # 音乐与影视共用统一识别入口，按媒体源和原生 ID 恢复音乐详情
            recognized_music = MediaChain().recognize_media(
                media_source=media_source or MediaSource.MusicBrainz,
                media_id=normalized_media_id,
                mtype=MediaType.MUSIC,
                music_type=normalized_music_type,
            )
            if not isinstance(recognized_music, MusicInfo):
                return _SchemaResponse(success=False, message="刮削失败，无法识别音乐信息")
            music_info = recognized_music
        success, message = ScrapingChain().scrape_music_metadata(
            fileitem=fileitem,
            mediainfo=music_info,
            overwrite=True,
            media_source=media_source,
        )
        return _SchemaResponse(success=success, message=message)

    chain = MediaChain()
    meta_info: Optional[MetaBase]
    media_info: Optional[Union[MediaInfo, MusicInfo]]
    if normalized_media_id:
        meta_info = MetaInfoPath(Path(fileitem.path))
        media_info = chain.recognize_media(
            meta=meta_info,
            mtype=type_name,
            media_source=media_source,
            media_id=normalized_media_id,
            episode_group=episode_group,
        )
        if media_info and media_source:
            media_info.scrape_source = media_source
            chain.obtain_images(mediainfo=media_info)
    else:
        context = chain.recognize_by_path(
            fileitem.path,
            media_source=media_source,
            episode_group=episode_group,
            obtain_images=True,
        )
        meta_info = context.meta_info if context else None
        media_info = context.media_info if context else None

    if not media_info:
        return _SchemaResponse(success=False, message="刮削失败，无法识别媒体信息")
    if media_source:
        media_info.scrape_source = media_source
    if storage == "local":
        if not Path(fileitem.path).exists():
            return _SchemaResponse(success=False, message="刮削路径不存在")
    # 手动刮削 (暂时使用同步版本，可以后续优化为异步)
    success, message = ScrapingChain().scrape_metadata(
        fileitem=fileitem,
        meta=meta_info,
        mediainfo=media_info,
        overwrite=True,
    )
    return _SchemaResponse(success=success, message=message)


@router.post("/scrape/{storage}", summary="刮削媒体信息", response_model=_SchemaResponse[None])
def scrape(
    fileitem: _SchemaFileItem,
    storage: Optional[str] = "local",
    media_source: Optional[MediaSource] = None,
    media_id: Optional[str] = None,
    type_name: Optional[MediaType] = None,
    music_type: Optional[str] = None,
    episode_group: Annotated[
        Optional[str],
        Query(description="TMDB 剧集组编号，用于按指定季集顺序识别电视剧"),
    ] = None,
    _: object = Depends(require_web_operation("media.scrape")),
) -> Any:
    """
    按请求级媒体身份、剧集组和音乐实体设置刮削单项媒体；会覆盖目标目录的图片和 NFO，与文件管理一样要求管理权限。

    专辑曲目标题、艺人和曲序仅在音乐标签策略为覆盖且曲目可靠对位时更新；
    未匹配或保留的情况通过响应消息说明。
    """
    return _scrape_impl(
        fileitem,
        storage,
        media_source,
        media_id,
        type_name,
        music_type,
        episode_group,
    )


@router.get(
    "/category/config",
    summary="获取分类策略配置",
    response_model=_SchemaResponse[_SchemaCategoryConfig],
)
def get_category_config(
    _: object = Depends(get_current_active_user),
    classification: ClassificationRuntime = Depends(get_classification_runtime),
) -> Any:
    """
    获取分类策略配置
    """
    config = classification.legacy_config()
    return _SchemaResponse(success=True, data=config.model_dump())


@router.get(
    "/category",
    summary="查询自动分类配置",
    response_model=_SchemaMediaCategoryMap,
)
async def category(
    _: _SchemaTokenPayload = Depends(verify_token),
    classification: ClassificationRuntime = Depends(get_classification_runtime),
) -> Any:
    """
    查询自动分类配置
    """
    return classification.media_categories()


@router.get(
    "/group/seasons/{episode_group}",
    summary="查询剧集组季信息",
    response_model=List[_SchemaMediaSeason],
)
async def group_seasons(
    episode_group: str,
    _: _SchemaTokenPayload = Depends(verify_token),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    查询 TMDB 剧集组季信息。

    :param episode_group: 剧集组原生标识
    :param _: 已验证的访问令牌
    :param page: 兼容客户端的分页参数，此接口不据此分页
    :param count: 兼容客户端的数量参数，此接口不据此截断
    :return: 剧集组季信息；标识无效时返回空列表
    """
    _resolved_source, normalized_group_id = resolve_media_identity(
        media_source=MediaSource.TMDB,
        media_id=episode_group,
    )
    if not normalized_group_id:
        return []
    return await TmdbChain().async_tmdb_group_seasons(group_id=normalized_group_id)


@router.get(
    "/groups/{tmdbid}",
    summary="查询媒体剧集组",
    response_model=List[_SchemaMediaEpisodeGroup],
)
async def groups(
    tmdbid: int,
    _: _SchemaTokenPayload = Depends(verify_token),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    查询媒体剧集组列表（themoviedb）
    """
    media_source, media_id = resolve_media_identity(
        media_source=MediaSource.TMDB,
        media_id=tmdbid,
    )
    if not media_source or not media_id:
        return []
    mediainfo = await MediaChain().async_recognize_media(
        media_source=media_source,
        media_id=media_id,
        mtype=MediaType.TV,
    )
    if not mediainfo:
        return []
    return mediainfo.episode_groups


@router.get("/seasons", summary="查询媒体季信息", response_model=List[_SchemaMediaSeason])
async def seasons(
    media_source: Optional[MediaSource] = None,
    media_id: Optional[str] = None,
    title: Optional[str] = None,
    year: Optional[str] = None,
    season: Optional[int] = None,
    _: _SchemaTokenPayload = Depends(verify_token),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    按明确媒体身份或标题查询季信息。

    :param media_source: 可选的媒体来源，需与媒体 ID 成对提供
    :param media_id: 来源内的原生媒体标识
    :param title: 未提供媒体身份时用于识别的标题
    :param year: 标题识别使用的可选年份
    :param season: 可选的目标季号
    :param _: 已验证的访问令牌
    :param page: 兼容客户端的分页参数，此接口不据此分页
    :param count: 兼容客户端的数量参数，此接口不据此截断
    :return: 匹配的季信息；未识别到媒体时返回空列表
    """
    if media_source is not None or media_id is not None:
        normalized_source, normalized_media_id = resolve_media_identity(
            media_source=media_source,
            media_id=media_id,
        )
        if not normalized_source or not normalized_media_id:
            return []
        if normalized_source == MediaSource.TMDB and normalized_media_id.isdigit():
            tmdbid = int(normalized_media_id)
            seasons_info = await TmdbChain().async_tmdb_seasons(tmdbid=tmdbid)
            if seasons_info:
                if season is not None:
                    return [sea for sea in seasons_info if sea.season_number == season]
                return seasons_info
        else:
            mediainfo = await MediaChain().async_recognize_media(
                media_source=normalized_source,
                media_id=normalized_media_id,
                mtype=MediaType.TV,
                cache=False,
            )
            if mediainfo:
                return _build_media_seasons(mediainfo, season)
        # 明确来源的查询不能按标题切换到默认识别源，避免辅助 TMDB 信息替换主身份。
        return []
    if title:
        meta = MetaInfo(title)
        if year:
            meta.year = year
        meta.type = MediaType.TV
        mediainfo = await MediaChain().async_recognize_by_meta(
            meta,
            obtain_images=False,
        )
        if mediainfo:
            recognized_source, recognized_media_id = resolve_media_identity(media=mediainfo)
            if recognized_source == MediaSource.TMDB and recognized_media_id and recognized_media_id.isdigit():
                seasons_info = await TmdbChain().async_tmdb_seasons(tmdbid=int(recognized_media_id))
                if seasons_info:
                    if season is not None:
                        return [sea for sea in seasons_info if sea.season_number == season]
                    return seasons_info
            return _build_media_seasons(mediainfo, season)
    return []


@router.get("/{media_id}", summary="查询媒体详情", response_model=_SchemaMediaDetailResult)
async def detail(
    media_id: str,
    media_source: MediaSource,
    type_name: str,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    根据媒体来源和原生 ID 查询影视或音乐信息
    """
    mtype = MediaType.from_agent(type_name)
    if not mtype:
        try:
            mtype = MediaType(type_name)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="不支持的媒体类型") from error
    normalized_source, normalized_media_id = resolve_media_identity(
        media_source=media_source,
        media_id=media_id,
    )
    if not normalized_source or not normalized_media_id:
        return _SchemaMediaInfo()
    mediachain = MediaChain()
    mediainfo = await mediachain.async_recognize_media(
        media_source=normalized_source,
        media_id=normalized_media_id,
        mtype=mtype,
    )
    # 识别
    if mediainfo:
        await mediachain.async_obtain_images(mediainfo)
        # 电视剧且有 TVDB ID 时，补充获取 slug 用于构建 TheTvDb 直达链接
        if mediainfo.type == MediaType.TV and mediainfo.tvdb_id and not mediainfo.tvdb_slug:
            slug = mediachain.tvdb_slug(mediainfo.tvdb_id)
            if slug:
                mediainfo.tvdb_slug = slug
        return mediainfo.to_dict()

    return _SchemaMediaInfo()
