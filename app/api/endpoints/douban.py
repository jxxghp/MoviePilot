"""
提供豆瓣媒体搜索、详情和关联内容查询接口。
"""

import asyncio
from typing import Any, List, Optional, Sequence

from fastapi import Depends, HTTPException

from app.adapters.web.security.access import verify_token
from app.api.response import (
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.chain.douban import DoubanChain
from app.chain.media import MediaChain
from app.domain.context import MediaInfo
from app.runtime.log import logger
from app.schemas.comment import MediaCommentPage as _SchemaMediaCommentPage
from app.schemas.comment import MediaCommentTarget as _SchemaMediaCommentTarget
from app.schemas.comment import MediaReviewPage as _SchemaMediaReviewPage
from app.schemas.context import MediaInfo as _SchemaMediaInfo
from app.schemas.context import MediaPerson as _SchemaMediaPerson
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.schemas.types import MediaSource, MediaType

router = ResponseAPIRouter()


def _paginate_medias(medias: Sequence[Any], page: int, count: int) -> list[Any]:
    """
    按 browse 端点统一的页码协议切片媒体结果。
    """
    normalized_page = max(page, 1)
    normalized_count = max(count, 1)
    start = (normalized_page - 1) * normalized_count
    return list(medias[start : start + normalized_count])


def _resolve_media_type(type_name: str) -> Optional[MediaType]:
    """
    把 Agent 类型名或中文类型名解析为媒体类型。
    """
    mediatype = MediaType.from_agent(type_name)
    if mediatype:
        return mediatype
    try:
        return MediaType(type_name)
    except ValueError as error:
        raise HTTPException(status_code=400, detail="不支持的媒体类型") from error


# TMDB 反查豆瓣的最长等待时间；超时即静默降级，避免阻塞详情页
_TMDB_TO_DOUBAN_TIMEOUT_SECONDS = 5.0


@router.get(
    "/person/{person_id}", summary="人物详情", response_model=_SchemaMediaPerson
)
async def douban_person(
    person_id: int, _: _SchemaTokenPayload = Depends(verify_token)
) -> Any:
    """
    根据人物ID查询人物详情
    """
    return await DoubanChain().async_person_detail(person_id=person_id)


@router.get(
    "/person/credits/{person_id}",
    summary="人物参演作品",
    response_model=List[_SchemaMediaInfo],
)
async def douban_person_credits(
    person_id: int,
    page: Optional[int] = 1,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    根据人物ID查询人物参演作品
    """
    medias = await DoubanChain().async_person_credits(person_id=person_id, page=page)
    if medias:
        return [media.to_dict() for media in medias]
    return []


@router.get(
    "/credits/{doubanid}/{type_name}",
    summary="豆瓣演员阵容",
    response_model=List[_SchemaMediaPerson],
)
async def douban_credits(
    doubanid: str, type_name: str, _: _SchemaTokenPayload = Depends(verify_token),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    根据豆瓣ID查询演员阵容，type_name: 电影/movie、电视剧/tv
    """
    mediatype = _resolve_media_type(type_name)
    if mediatype == MediaType.MOVIE:
        return await DoubanChain().async_movie_credits(doubanid=doubanid)
    elif mediatype == MediaType.TV:
        return await DoubanChain().async_tv_credits(doubanid=doubanid)
    return []


@router.get(
    "/recommend/{doubanid}/{type_name}",
    summary="豆瓣推荐电影/电视剧",
    response_model=List[_SchemaMediaInfo],
)
async def douban_recommend(
    doubanid: str,
    type_name: str,
    page: int = 1,
    count: int = 20,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    根据豆瓣ID查询推荐电影/电视剧，type_name: 电影/movie、电视剧/tv
    """
    mediatype = _resolve_media_type(type_name)
    if mediatype == MediaType.MOVIE:
        medias = await DoubanChain().async_movie_recommend(doubanid=doubanid)
    elif mediatype == MediaType.TV:
        medias = await DoubanChain().async_tv_recommend(doubanid=doubanid)
    else:
        return []
    if medias:
        return [media.to_dict() for media in _paginate_medias(medias, page, count)]
    return []


@router.get(
    "/interests/{doubanid}/{type_name}",
    summary="豆瓣短评",
    response_model=_SchemaMediaCommentPage,
)
async def douban_interests(
    doubanid: str,
    type_name: str,
    start: int = 0,
    count: int = 20,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    根据豆瓣ID查询短评，type_name: 电影/movie、电视剧/tv
    """
    mediatype = _resolve_media_type(type_name)
    if mediatype == MediaType.MOVIE:
        return await DoubanChain().async_movie_interests(doubanid=doubanid, start=start, count=count)
    elif mediatype == MediaType.TV:
        return await DoubanChain().async_tv_interests(doubanid=doubanid, start=start, count=count)
    return _SchemaMediaCommentPage()


@router.get(
    "/reviews/{doubanid}/{type_name}",
    summary="豆瓣影评",
    response_model=_SchemaMediaReviewPage,
)
async def douban_reviews(
    doubanid: str,
    type_name: str,
    start: int = 0,
    count: int = 20,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    根据豆瓣ID查询影评，type_name: 电影/movie、电视剧/tv
    """
    mediatype = _resolve_media_type(type_name)
    if mediatype == MediaType.MOVIE:
        return await DoubanChain().async_movie_reviews(doubanid=doubanid, start=start, count=count)
    elif mediatype == MediaType.TV:
        return await DoubanChain().async_tv_reviews(doubanid=doubanid, start=start, count=count)
    return _SchemaMediaReviewPage()


@router.get(
    "/match/{tmdbid}/{type_name}",
    summary="按 TMDB ID 匹配豆瓣 ID",
    response_model=_SchemaMediaCommentTarget,
)
async def douban_match_by_tmdb(
    tmdbid: str,
    type_name: str,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    根据 TMDB 影视 ID 反查对应的豆瓣条目 ID。

    详情页的 TMDB 来源只带 tmdb_id，缺 douban_id 时无法展示豆瓣评论。
    这里复用订阅链的 TMDB→豆瓣身份转换：优先用 IMDb 标识精确匹配，未命中再退回名称筛选。
    超时或未命中都返回空结果，由页面静默降级为不展示评论区。

    :param tmdbid: TMDB 原生影视 ID
    :param type_name: 媒体类型，支持中文类型名与 Agent 类型名
    :return: 对应的豆瓣条目；无对应条目时 douban_id 为空
    """
    mediatype = _resolve_media_type(type_name)
    if mediatype not in (MediaType.MOVIE, MediaType.TV):
        return _SchemaMediaCommentTarget()
    try:
        info = await asyncio.wait_for(
            MediaChain().async_convert_media_identity(
                target_source=MediaSource.Douban,
                media_source=MediaSource.TMDB,
                media_id=str(tmdbid),
                mtype=mediatype,
            ),
            timeout=_TMDB_TO_DOUBAN_TIMEOUT_SECONDS,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning(f"TMDB {tmdbid} 反查豆瓣失败：{error}")
        return _SchemaMediaCommentTarget()
    douban_id = (info or {}).get("id")
    return _SchemaMediaCommentTarget(douban_id=str(douban_id) if douban_id else None)


@router.get("/{doubanid}", summary="查询豆瓣详情", response_model=_SchemaMediaInfo)
async def douban_info(
    doubanid: str, _: _SchemaTokenPayload = Depends(verify_token)
) -> Any:
    """
    根据豆瓣ID查询豆瓣媒体信息
    """
    doubaninfo = await DoubanChain().async_douban_info(doubanid=doubanid)
    if doubaninfo:
        return MediaInfo(douban_info=doubaninfo).to_dict()
    else:
        return _SchemaMediaInfo()
