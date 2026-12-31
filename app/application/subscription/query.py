"""
订阅存在性、来源定位和类型状态查询应用服务。
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.application.subscription.contract import (
    SubscriptionHistoryQueryPort,
    SubscriptionIdentity,
    SubscriptionPageWindow,
    SubscriptionQueryPort,
    SubscriptionSnapshot,
)
from app.application.subscription.lookup import SubscriptionIdentityLookup
from app.application.subscription.ownership import subscription_owner_revision
from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.schemas.common import JsonData
from app.schemas.media import resolve_media_identity
from app.schemas.subscribe import Subscribe as SubscribeView
from app.schemas.subscribe import SubscribeTypeCounts, compute_subscribe_completed_tracks
from app.schemas.types import MediaSource, MediaType

_SUBSCRIBE_MEDIA_TYPE_ALIASES: dict[str, str] = {
    "movie": MediaType.MOVIE.value,
    "movies": MediaType.MOVIE.value,
    "电影": MediaType.MOVIE.value,
    "tv": MediaType.TV.value,
    "tvs": MediaType.TV.value,
    "series": MediaType.TV.value,
    "电视剧": MediaType.TV.value,
    "music": MediaType.MUSIC.value,
    "音乐": MediaType.MUSIC.value,
}

_SUBSCRIBE_STATUS_ALIASES: dict[str, str] = {
    "all": "all",
    "active": "active",
    "enabled": "active",
    "paused": "paused",
    "pending": "pending",
    "best_version": "best_version",
    "not_started": "not_started",
    "subscribing": "subscribing",
}

_SUBSCRIBE_SORT_ALIASES: dict[str, str] = {
    "custom": "custom",
    "date": "date",
    "date_desc": "date",
    "datedesc": "date",
    "last_update": "last_update",
    "last_update_desc": "last_update",
    "lastupdatedesc": "last_update",
    "lack_episode": "lack_episode",
    "lack_episode_desc": "lack_episode",
    "lackepisodedesc": "lack_episode",
    "progress": "progress",
    "progress_desc": "progress",
    "progressdesc": "progress",
    "name": "name",
    "title": "name",
    "title_asc": "name",
    "titleasc": "name",
}


def normalize_subscribe_media_type(value: Optional[str]) -> Optional[str]:
    """
    将订阅媒体类型查询参数归一化为标准中文类型值。

    :param value: 客户端传入的媒体类型参数
    :return: 标准媒体类型值；为空或表示全部时返回 None
    """
    raw = str(value or "").strip()
    if not raw or raw.lower() == "all":
        return None
    mapped = _SUBSCRIBE_MEDIA_TYPE_ALIASES.get(raw.lower())
    if mapped:
        return mapped
    return raw


def normalize_subscribe_status(value: Optional[str]) -> Optional[str]:
    """
    将订阅状态筛选参数归一化为服务端支持的状态标识。

    :param value: 客户端传入的状态筛选参数
    :return: 规范状态值；为空或 ``all`` 时返回 None
    """
    raw = str(value or "").strip().lower()
    if not raw or raw == "all":
        return None
    return _SUBSCRIBE_STATUS_ALIASES.get(raw, raw)


def normalize_subscribe_sort_by(value: Optional[str]) -> Optional[str]:
    """
    将订阅排序字段归一化为服务端支持的排序标识。

    :param value: 客户端传入的排序字段参数
    :return: 规范排序字段；未提供时返回 None
    """
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    return _SUBSCRIBE_SORT_ALIASES.get(raw, "date")


def normalize_subscribe_sort_order(value: Optional[str], sort_by: Optional[str]) -> str:
    """
    根据排序字段推导默认排序方向。

    :param value: 客户端显式传入的排序方向
    :param sort_by: 已归一化的排序字段
    :return: ``asc`` 或 ``desc``
    """
    raw = str(value or "").strip().lower()
    if raw in ("asc", "desc"):
        return raw
    if sort_by in ("name", "custom"):
        return "asc"
    return "desc"


def _parse_subscribe_timestamp(value: Optional[str]) -> float:
    """
    将订阅时间字符串解析为可比较的 UTC 时间戳，解析失败返回 0。

    :param value: 订阅创建或最后更新时间字符串
    :return: Unix 时间戳秒数
    """
    text = str(value or "").strip()
    if not text:
        return 0.0
    normalized = text.replace("/", "-")
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(normalized, fmt)
                break
            except ValueError:
                continue
        else:
            return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _compute_subscribe_effective_progress(item: SubscribeView) -> tuple[int, int]:
    """
    计算订阅用于状态筛选和完成度排序的有效已完成数与总数。

    :param item: 公开订阅 DTO
    :return: ``(已完成数, 有效总数)`` 二元组
    """
    if item.type == MediaType.MUSIC.value:
        total_tracks = max(int(item.total_tracks or 0), 0)
        completed_tracks = max(int(item.completed_tracks or 0), 0)
        if total_tracks > 0:
            return min(completed_tracks, total_tracks), total_tracks
        return 0, 0

    if item.type == MediaType.TV.value:
        total_episode = max(int(item.total_episode or 0), 0)
        if total_episode <= 0:
            return 0, 0
        start_episode = int(item.start_episode or 0)
        skipped = start_episode - 1 if start_episode > 1 else 0
        effective_total = max(0, total_episode - skipped)
        if item.best_version and item.completed_episode is not None:
            completed = max(0, int(item.completed_episode) - skipped)
            return min(completed, effective_total), effective_total
        lack = int(item.lack_episode) if item.lack_episode is not None else total_episode
        completed = max(0, effective_total - max(lack, 0))
        return min(completed, effective_total), effective_total

    return 0, 0


def _compute_subscribe_status(item: SubscribeView) -> str:
    """
    按与前端一致的口径计算订阅展示状态。

    :param item: 公开订阅 DTO
    :return: ``pending``、``paused``、``completed``、``subscribing``、``not_started`` 或 ``all``
    """
    if item.state == "P":
        return "pending"
    if item.state == "S":
        return "paused"
    if item.type == MediaType.MOVIE.value or (item.type == MediaType.MUSIC.value and item.music_type != "album"):
        return "all"
    if item.type == MediaType.MUSIC.value and item.music_type == "album":
        total_tracks = int(item.total_tracks or 0)
        if total_tracks <= 0:
            return "all"
        completed_tracks = min(max(int(item.completed_tracks or 0), 0), total_tracks)
        if completed_tracks >= total_tracks:
            return "completed"
        return "subscribing" if completed_tracks > 0 else "not_started"
    if item.type == MediaType.TV.value and item.total_episode and item.total_episode > 0:
        lack_episode = int(item.lack_episode or 0)
        start_episode = max(int(item.start_episode or 1), 1)
        skipped_episodes = min(start_episode - 1, int(item.total_episode))
        completed_in_scope = max(int(item.completed_episode or 0) - skipped_episodes, 0)
        if lack_episode == 0:
            return "completed"
        return "subscribing" if completed_in_scope > 0 else "not_started"
    return "not_started"


def _matches_subscribe_status(item: SubscribeView, status: Optional[str]) -> bool:
    """
    判断订阅是否命中服务端状态筛选条件。

    :param item: 公开订阅 DTO
    :param status: 已归一化的状态筛选值
    :return: 命中条件返回 True
    """
    if not status or status == "all":
        return True
    if status == "active":
        return item.state != "S"
    if status == "paused":
        return item.state == "S"
    if status == "pending":
        return item.state == "P"
    if status == "best_version":
        return bool(item.best_version)
    return _compute_subscribe_status(item) == status


def _matches_subscribe_keyword(item: SubscribeView, keyword: str) -> bool:
    """
    在服务端按大小写不敏感子串匹配订阅名称、搜索词、年份、用户名与简介。

    :param item: 公开订阅 DTO
    :param keyword: 已去首尾空白并转小写的搜索词
    :return: 任意候选字段包含关键词时返回 True
    """
    fields = (
        item.name,
        item.keyword,
        item.year,
        item.username,
        item.description,
    )
    return any(keyword in str(field).lower() for field in fields if field)


def _sort_subscribe_views(
    items: list[SubscribeView],
    *,
    sort_by: str,
    sort_order: str,
    custom_order_ids: Sequence[int] = (),
) -> list[SubscribeView]:
    """
    在全量用户可见订阅上执行稳定排序，确保分页切片前后顺序一致。

    :param items: 已完成筛选的公开订阅列表
    :param sort_by: 规范排序字段
    :param sort_order: 排序方向（``asc`` 或 ``desc``）
    :param custom_order_ids: 用户自定义排序的订阅 ID 序列
    :return: 排序后的新列表
    """
    ascending = sort_order == "asc"

    if sort_by == "custom":
        order_map = {sub_id: index for index, sub_id in enumerate(custom_order_ids)}
        return sorted(
            items,
            key=lambda item: (
                order_map.get(item.id or -1, sys.maxsize),
                -_parse_subscribe_timestamp(item.date),
                -(item.id or 0),
            ),
        )

    if sort_by == "name":
        sorted_items = sorted(
            items,
            key=lambda item: (
                str(item.name or "").strip().casefold(),
                int(item.season or 0),
                int(item.id or 0),
            ),
        )
        return sorted_items if ascending else list(reversed(sorted_items))

    if sort_by == "last_update":
        if ascending:
            return sorted(
                items,
                key=lambda item: (
                    _parse_subscribe_timestamp(item.last_update),
                    _parse_subscribe_timestamp(item.date),
                    int(item.id or 0),
                ),
            )
        return sorted(
            items,
            key=lambda item: (
                -_parse_subscribe_timestamp(item.last_update),
                -_parse_subscribe_timestamp(item.date),
                -int(item.id or 0),
            ),
        )

    if sort_by == "lack_episode":
        if ascending:
            return sorted(
                items,
                key=lambda item: (
                    int(item.lack_episode or 0),
                    _parse_subscribe_timestamp(item.date),
                    int(item.id or 0),
                ),
            )
        return sorted(
            items,
            key=lambda item: (
                -int(item.lack_episode or 0),
                -_parse_subscribe_timestamp(item.date),
                -int(item.id or 0),
            ),
        )

    if sort_by == "progress":
        def progress_tuple(item: SubscribeView) -> tuple[float, int]:
            """
            计算进度排序键所需的完成比例和已完成数。
            """
            completed, total = _compute_subscribe_effective_progress(item)
            ratio = (completed / total) if total > 0 else 0.0
            return ratio, completed

        if ascending:
            return sorted(
                items,
                key=lambda item: (
                    *progress_tuple(item),
                    _parse_subscribe_timestamp(item.date),
                    int(item.id or 0),
                ),
            )
        return sorted(
            items,
            key=lambda item: (
                -progress_tuple(item)[0],
                -progress_tuple(item)[1],
                -_parse_subscribe_timestamp(item.date),
                -int(item.id or 0),
            ),
        )

    if ascending:
        return sorted(
            items,
            key=lambda item: (
                _parse_subscribe_timestamp(item.date),
                int(item.id or 0),
            ),
        )
    return sorted(
        items,
        key=lambda item: (
            -_parse_subscribe_timestamp(item.date),
            -int(item.id or 0),
        ),
    )


def _compute_type_counts(items: Sequence[SubscribeView]) -> SubscribeTypeCounts:
    """
    统计当前用户可见订阅在各媒体类型下的数量分布。

    :param items: 当前用户权限范围内的全部订阅
    :return: 按类型汇总的订阅计数
    """
    movie = 0
    tv = 0
    music = 0
    for item in items:
        if item.type == MediaType.MOVIE.value:
            movie += 1
        elif item.type == MediaType.TV.value:
            tv += 1
        elif item.type == MediaType.MUSIC.value:
            music += 1
    return SubscribeTypeCounts(
        all=len(items),
        movie=movie,
        tv=tv,
        music=music,
    )


class SubscriptionQueryService:
    """
    封装订阅列表、存在性和跨源身份查询，不修改订阅记录。

    身份投影和候选快照缓存仅在配置了跨源查询能力的请求级实例内复用。
    """

    _SOURCE_FIELDS = {
        "type",
        "season",
        "media_source",
        "media_id",
        "music_type",
        "episode_group",
    }
    _LEGACY_ID_FIELDS: tuple[tuple[str, MediaSource], ...] = (
        ("tmdbid", MediaSource.TMDB),
        ("doubanid", MediaSource.Douban),
        ("bangumiid", MediaSource.Bangumi),
        ("anilistid", MediaSource.AniList),
        ("imdbid", MediaSource.IMDb),
        ("tvdbid", MediaSource.TVDB),
    )

    def __init__(
        self,
        repository: SubscriptionQueryPort,
        *,
        async_repository: Optional[SubscriptionQueryPort] = None,
        history_repository: Optional[SubscriptionHistoryQueryPort] = None,
        identity_lookup: Optional[SubscriptionIdentityLookup] = None,
    ) -> None:
        """
        保存订阅查询仓储端口。
        """
        self._repository = repository
        self._async_repository = async_repository
        self._history_repository = history_repository
        self._identity_lookup = identity_lookup
        self._projection_records: Optional[list[SubscriptionSnapshot]] = None
        self._media_identity_records: dict[tuple[MediaSource, str, Optional[str]], list[SubscribeView]] = {}
        self._video_metadata_records: dict[tuple[str, Optional[int]], list[SubscriptionSnapshot]] = {}

    @staticmethod
    def _to_public_view(record: Any) -> SubscribeView:
        """
        把活动订阅内部快照投影为公开 DTO，并派生专辑曲目进度。
        """
        payload = record.to_dict()
        payload["completed_tracks"] = compute_subscribe_completed_tracks(record)
        payload.pop("downloaded_tracks", None)
        owner = payload.pop("owner_identity", None)
        view = SubscribeView.model_validate(payload)
        view._owner_identity = owner if isinstance(owner, str) else None
        view.ownership_pending = not view._owner_identity
        if view.ownership_pending:
            view.ownership_revision = subscription_owner_revision(record)
        return view

    async def list_template_records(
        self, *, completed: bool = False, page: int = 1, count: int = 20,
        media_type: str | None = None, keyword: str | None = None,
        latest_only: bool = False,
    ) -> tuple[list[SubscribeView], int]:
        """
        管理员选择器按媒体身份查询当前或已完成订阅，不改变普通历史页语义。

        :param completed: 是否查询已完成订阅历史
        :param page: 从一开始的页码
        :param count: 每页记录上限
        :param media_type: 可选电影、电视剧或音乐筛选
        :param keyword: 订阅标题的字面包含检索
        :param latest_only: 仅查询最新一条，结果总数为零或一
        :return: 每组最新记录的公开 DTO 和去重后的总数
        """
        repository = self._history_repository if completed else self._async_repository
        if repository is None:
            raise RuntimeError("通知上下文查询端口未注册")
        records, total = await repository.async_template_page(
            page=page, count=count, media_type=media_type, keyword=keyword, latest_only=latest_only,
        )
        return [self._to_public_view(record) for record in records], total

    async def list_public(
        self,
        username: Optional[str] = None,
        page: Optional[int] = None,
        count: Optional[int] = None,
        *,
        owner_identity: str | None = None,
    ) -> list[SubscribeView]:
        """
        按 owner 和可选数据库窗口读取公开订阅 DTO。
        """
        if self._async_repository is None:
            raise RuntimeError("异步订阅查询端口未注册")
        if owner_identity is not None:
            records = await self._async_repository.async_list_by_username(
                username or "", page=page, count=count, owner_identity=owner_identity,
            )
        elif username:
            if page is None and count is None:
                records = await self._async_repository.async_list_by_username(
                    username=username
                )
            else:
                records = await self._async_repository.async_list_by_username(
                    username=username,
                    page=page,
                    count=count,
                )
        else:
            if page is None and count is None:
                records = await self._async_repository.async_list()
            else:
                records = await self._async_repository.async_list(
                    page=page,
                    count=count,
                )
        return [self._to_public_view(record) for record in records]

    async def owned_ids(self, username: str, *, owner_identity: str | None = None) -> set[int]:
        """
        仅查询当前成员可见的订阅主键，稳定账号标识优先于用户名。

        :param username: 本地用户名
        :param owner_identity: 已认证的稳定账号标识
        :return: 授权范围内的活动订阅编号集合
        """
        if self._async_repository is None:
            raise RuntimeError("异步订阅查询端口未注册")
        return await self._async_repository.async_owned_ids(username, owner_identity=owner_identity)

    async def count_public(self, username: Optional[str] = None, *, owner_identity: str | None = None) -> int:
        """
        按 owner 范围返回公开订阅精确总数。
        """
        if self._async_repository is None:
            raise RuntimeError("异步订阅查询端口未注册")
        if owner_identity is not None:
            return await self._async_repository.async_count(owner_identity=owner_identity)
        return await self._async_repository.async_count(username=username)

    async def query_public_page(
        self,
        username: Optional[str] = None,
        *,
        owner_identity: str | None = None,
        page: Optional[int] = None,
        count: Optional[int] = None,
        mtype: Optional[str] = None,
        status: Optional[str] = None,
        keyword: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        custom_order_ids: Sequence[int] = (),
        include_type_counts: bool = False,
    ) -> tuple[list[SubscribeView], int, SubscribeTypeCounts]:
        """
        在服务端对当前用户可见订阅执行全量筛选、搜索、排序并返回分页窗口。

        常用排序由数据库统计并分页。依赖派生进度、用户配置或文本归一化的查询
        在当前用户可见范围内计算后再切片。

        :param username: 普通用户的本地用户名；超级用户传 None
        :param owner_identity: 已认证账号的稳定身份标识
        :param page: 从 1 开始的页码；与 count 同时为空时返回全部匹配结果
        :param count: 每页最多返回的条目数
        :param mtype: 可选媒体类型筛选（电影、电视剧、音乐）
        :param status: 可选订阅状态筛选
        :param keyword: 可选搜索关键词
        :param sort_by: 可选排序字段（custom、date、last_update、lack_episode、progress、name）
        :param sort_order: 可选排序方向（asc、desc）
        :param custom_order_ids: ``sort_by == "custom"`` 时使用的订阅 ID 顺序
        :param include_type_counts: 是否返回当前用户权限范围内各媒体类型计数
        :return: ``(当前页订阅列表, 筛选后总数, 类型计数)``
        """
        if self._async_repository is None:
            raise RuntimeError("异步订阅查询端口未注册")

        normalized_type = normalize_subscribe_media_type(mtype)
        normalized_status = normalize_subscribe_status(status)
        normalized_keyword = str(keyword or "").strip().lower()
        normalized_sort_by = normalize_subscribe_sort_by(sort_by)
        normalized_sort_order = normalize_subscribe_sort_order(sort_order, normalized_sort_by)

        if (
            page is not None and count is not None and not normalized_keyword
            and normalized_status in (None, "active", "paused", "pending", "best_version")
            and normalized_sort_by in ("date", "last_update", "lack_episode")
        ):
            result = await self._async_repository.async_sorted_page(SubscriptionPageWindow(
                username=username, owner_identity=owner_identity, media_type=normalized_type,
                status=normalized_status, sort_by=normalized_sort_by, ascending=normalized_sort_order == "asc",
                page=page, count=count,
            ))
            if result is not None:
                rows, total, counts = result
                type_counts = SubscribeTypeCounts(
                    all=sum(counts.values()), movie=counts.get(MediaType.MOVIE.value, 0),
                    tv=counts.get(MediaType.TV.value, 0), music=counts.get(MediaType.MUSIC.value, 0),
                ) if include_type_counts else SubscribeTypeCounts()
                return [self._to_public_view(row) for row in rows], total, type_counts

        # 需要返回分类计数时必须读取用户全部类型订阅；否则可先按类型缩窄普通用户查询范围。
        if owner_identity is not None:
            records = await self._async_repository.async_list_by_username(
                username or "",
                mtype=None if include_type_counts else normalized_type,
                owner_identity=owner_identity,
            )
        elif username:
            records = await self._async_repository.async_list_by_username(
                username=username,
                mtype=None if include_type_counts else normalized_type,
            )
        else:
            records = await self._async_repository.async_list()

        views = [self._to_public_view(record) for record in records]
        type_counts = _compute_type_counts(views) if include_type_counts else SubscribeTypeCounts()

        filtered = [
            item
            for item in views
            if (not normalized_type or item.type == normalized_type)
            and _matches_subscribe_status(item, normalized_status)
            and (not normalized_keyword or _matches_subscribe_keyword(item, normalized_keyword))
        ]

        if normalized_sort_by is not None:
            filtered = _sort_subscribe_views(
                filtered,
                sort_by=normalized_sort_by,
                sort_order=normalized_sort_order,
                custom_order_ids=custom_order_ids,
            )

        total = len(filtered)
        if page is not None and count is not None:
            start = (page - 1) * count
            page_items = filtered[start : start + count]
        else:
            page_items = filtered
        return page_items, total, type_counts

    async def get_public(self, subscribe_id: int) -> Optional[SubscribeView]:
        """
        按 ID 读取订阅 DTO。
        """
        if self._async_repository is None:
            raise RuntimeError("异步订阅查询端口未注册")
        record = await self._async_repository.async_get(subscribe_id)
        return self._to_public_view(record) if record else None

    async def list_by_media_identity(
        self,
        media_source: MediaSource,
        media_id: str,
        music_type: Optional[str] = None,
    ) -> list[SubscribeView]:
        """
        按媒体身份读取订阅 DTO，并兼容旧音乐记录。
        """
        if self._async_repository is None:
            raise RuntimeError("异步订阅查询端口未注册")
        cache_key = (media_source, str(media_id).strip(), music_type)
        cached = self._media_identity_records.get(cache_key)
        if cached is not None:
            return list(cached)
        records = await self._async_repository.async_list_by_media_identity(
            media_source=media_source,
            media_id=media_id,
            music_type=music_type,
        )
        result = [
            self._to_public_view(record)
            for record in records
            if self._matches_music_type(record, music_type)
        ]
        self._media_identity_records[cache_key] = result
        return list(result)

    async def list_by_projected_identity(
        self,
        identity: SubscriptionIdentity,
        username: Optional[str] = None,
    ) -> list[SubscribeView]:
        """
        通过共同 TMDB 身份读取跨源订阅，转换前先限制用户可见范围。

        :param identity: 请求媒体的类型、来源及季集身份
        :param username: 普通用户的 owner 限定；管理员传 None
        :return: 身份转换确认等价的订阅；没有转换能力或转换失败时为空列表
        """
        if self._async_repository is None or self._identity_lookup is None:
            return []
        if self._projection_records is None:
            self._projection_records = await self._async_repository.async_list()
        matches = await self._identity_lookup.async_find(identity, self._projection_records, username)
        return [self._to_public_view(record) for record in matches]

    async def list_by_video_metadata(
        self,
        *,
        title: str,
        year: Optional[str],
        media_type: MediaType,
        season: Optional[int] = None,
    ) -> list[SubscribeView]:
        """
        按影视类型、规范标题和可用年份读取跨来源订阅，优先精确年份。
        """
        if self._async_repository is None:
            raise RuntimeError("异步订阅查询端口未注册")
        if media_type not in (MediaType.MOVIE, MediaType.TV):
            return []
        cache_key = (title, season)
        cached = self._video_metadata_records.get(cache_key)
        if cached is None:
            records = await self._async_repository.async_list_by_title(
                title=title,
                season=season,
            )
            self._video_metadata_records[cache_key] = records
        else:
            records = cached
        expected_year = str(year or "").strip()
        matching_type = [record for record in records if record.type == media_type.value]
        exact_year = [
            record for record in matching_type
            if expected_year and str(record.year or "").strip() == expected_year
        ]
        unknown_year = [record for record in matching_type if not str(record.year or "").strip()]
        return [self._to_public_view(record) for record in exact_year + unknown_year]

    async def list_history(
        self,
        mtype: str,
        *,
        page: int = 1,
        count: int = 30,
        username: Optional[str] = None,
        owner_identity: str | None = None,
    ) -> list[SubscribeView]:
        """
        分页读取订阅历史 DTO。
        """
        if self._history_repository is None:
            raise RuntimeError("订阅历史查询端口未注册")
        if owner_identity is not None:
            records = await self._history_repository.async_list_by_type_and_username(
                mtype, username or "", page, count, owner_identity=owner_identity,
            )
        elif username:
            records = await self._history_repository.async_list_by_type_and_username(
                mtype,
                username,
                page,
                count,
            )
        else:
            records = await self._history_repository.async_list_by_type(
                mtype,
                page,
                count,
            )
        result = []
        for record in records:
            item = self._to_public_view(record)
            if item.type == MediaType.TV.value:
                item.total_episode = 0
                item.lack_episode = 0
            result.append(item)
        return result

    async def get_history_public(self, history_id: int) -> Optional[SubscribeView]:
        """
        读取已完成订阅的公开模板上下文来源。

        :param history_id: 订阅历史主键
        :return: 公开订阅 DTO；不存在时为空
        """
        if self._history_repository is None:
            raise RuntimeError("订阅历史查询端口未注册")
        record = await self._history_repository.async_get(history_id)
        return self._to_public_view(record) if record else None

    async def count_history(
        self,
        mtype: str,
        *,
        username: Optional[str] = None,
        owner_identity: str | None = None,
    ) -> int:
        """
        按与历史列表相同的 owner 范围返回精确总数。
        """
        if self._history_repository is None:
            raise RuntimeError("订阅历史查询端口未注册")
        if owner_identity is not None:
            return await self._history_repository.async_count_by_type_and_username(
                mtype, username or "", owner_identity=owner_identity,
            )
        if username:
            return await self._history_repository.async_count_by_type_and_username(
                mtype,
                username,
            )
        return await self._history_repository.async_count_by_type(mtype)

    @staticmethod
    def _matches_music_type(
        record: SubscriptionSnapshot,
        music_type: Optional[str],
    ) -> bool:
        """
        把迁移前未标注音乐类型的记录兼容为单曲。
        """
        if not music_type:
            return True
        value = record.music_type
        return value == music_type or (music_type == "recording" and value is None)

    def exists(
        self,
        mediainfo: MediaInfo,
        meta: Optional[MetaBase] = None,
    ) -> bool:
        """
        按媒体身份、季、剧集组和音乐实体类型判断订阅是否存在。
        """
        media_source, media_id = resolve_media_identity(media=mediainfo)
        if media_source is None or media_id is None:
            return False
        return self._repository.exists(
            SubscriptionIdentity(
                media_source=media_source,
                media_id=str(media_id),
                type=mediainfo.type.value if mediainfo.type else None,
                music_type=getattr(mediainfo, "music_type", None) if mediainfo.type == MediaType.MUSIC else None,
                season=meta.begin_season if meta else None,
                episode_group=mediainfo.episode_group,
            )
        )

    @classmethod
    def _has_media_identity(cls, identity: Mapping[str, JsonData]) -> bool:
        """
        判断来源关键字是否已带成对的媒体身份。
        """
        media_id = identity.get("media_id")
        return bool(identity.get("media_source")) and media_id not in (
            None,
            "",
            0,
            "0",
        )

    @classmethod
    def _legacy_media_identity(
        cls,
        source_keyword: Mapping[str, JsonData],
    ) -> dict[str, JsonData]:
        """
        把 v2 订阅来源里的 tmdbid/doubanid 等补成 media_source + media_id。
        """
        for field, source in cls._LEGACY_ID_FIELDS:
            raw = source_keyword.get(field)
            if raw in (None, "", 0, "0"):
                continue
            return {
                "media_source": source,
                "media_id": str(raw),
            }
        return {}

    def get_by_source(
        self,
        source_keyword: Optional[Mapping[str, JsonData]],
    ) -> Optional[SubscriptionSnapshot]:
        """
        从已解析来源关键字筛出稳定身份字段并读取订阅。
        """
        if not source_keyword:
            return None
        identity = {key: value for key, value in source_keyword.items() if key in self._SOURCE_FIELDS}
        if not self._has_media_identity(identity):
            identity.update(self._legacy_media_identity(source_keyword))
        if not identity.get("type") or not self._has_media_identity(identity):
            return None
        raw_source = identity.get("media_source")
        raw_id = identity.get("media_id")
        raw_type = identity.get("type")
        if not isinstance(raw_source, (str, MediaSource)):
            return None
        if not isinstance(raw_id, (str, int)) or not isinstance(raw_type, str):
            return None
        raw_season = identity.get("season")
        raw_music_type = identity.get("music_type")
        raw_episode_group = identity.get("episode_group")
        return self._repository.get_by(
            SubscriptionIdentity(
                media_source=MediaSource(raw_source),
                media_id=str(raw_id),
                type=raw_type,
                episode_group=raw_episode_group if isinstance(raw_episode_group, str) else None,
                season=raw_season if isinstance(raw_season, int) else None,
                music_type=raw_music_type if isinstance(raw_music_type, str) else None,
            )
        )

    def has_music(self, searchable_states: str) -> bool:
        """
        判断给定可搜索状态内是否至少存在一个音乐订阅。
        """
        return any(
            subscribe.type == MediaType.MUSIC.value for subscribe in self._repository.list(searchable_states) or []
        )


def subscription_search_due(
    subscribe: SubscriptionSnapshot,
    default_interval: int,
    now: datetime,
) -> bool:
    """
    按最近一次主动搜索计算定时搜索到期；旧记录以本地创建时间起算。
    """
    if subscribe.state not in {"R", "P"}:
        return False
    previous = subscribe.last_search or subscribe.date
    if not previous:
        return True
    try:
        started = datetime.fromisoformat(previous)
    except ValueError:
        return True
    # 旧创建时间没有时区，保持其本地时间语义；新搜索时间始终携带 UTC 时区。
    if started.tzinfo is None:
        started = started.astimezone()
    interval = subscribe.search_interval or default_interval
    return now >= started + timedelta(hours=interval)
