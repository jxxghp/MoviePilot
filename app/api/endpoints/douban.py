"""
提供豆瓣媒体搜索、详情和关联内容查询接口。
"""

from typing import Any, List, Optional, Sequence

from fastapi import Depends, HTTPException

from app.adapters.web.security.access import verify_token
from app.api.response import (
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.chain.douban import DoubanChain
from app.domain.context import MediaInfo
from app.schemas.comment import MediaCommentPage as _SchemaMediaCommentPage
from app.schemas.comment import MediaReviewPage as _SchemaMediaReviewPage
from app.schemas.context import MediaInfo as _SchemaMediaInfo
from app.schemas.context import MediaPerson as _SchemaMediaPerson
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.schemas.types import MediaType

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
