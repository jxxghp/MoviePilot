"""
媒体卡片的本地状态投影。一次读取两组候选行，随后只在内存中按输入顺序匹配。
"""

from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import Literal, Optional, Protocol

from app.domain.metainfo import MetaInfo
from app.schemas.mapping import MediaMapping
from app.schemas.media import MediaStatusQuery, MediaStatusResult
from app.schemas.types import MUSIC_ENTITY_RECORDING, MediaSource, MediaType

_VIDEO_TYPES = (MediaType.MOVIE, MediaType.TV)
_Identity = tuple[str, str]
_Mode = Literal["normal", "best_version", "best_version_full"]


@dataclass(frozen=True, slots=True)
class LibraryCandidate:
    """
    媒体库匹配必需的列，同一行的条目标识和服务器不可拆分。

    :param media_source: 原生来源
    :param media_id: 原生媒体标识
    :param title: 入库标题
    :param year: 发行年份
    :param mtype: 媒体类型
    :param server: 所属服务器名称
    :param item_id: 服务器内的条目标识
    :param seasons: 本地已有季的字符串键，未要求查季时为空
    """

    media_source: Optional[str]
    media_id: Optional[str]
    title: Optional[str]
    year: Optional[str]
    mtype: Optional[str]
    server: str
    item_id: str
    seasons: frozenset[str]


@dataclass(frozen=True, slots=True)
class SubscriptionCandidate:
    """
    已在读取时按当前用户过滤的活动订阅，不携带完整订阅、进度或凭据。

    :param media_source: 原生来源
    :param media_id: 原生媒体标识
    :param title: 订阅名称
    :param year: 发行年份，空值可作为标题回退
    :param mtype: 订阅媒体类型
    :param season: 已订阅季号
    :param music_type: 音乐实体，旧单曲可能为空
    :param episode_group: 自定义剧集组，不参加默认跨源投影
    :param best_version: 是否洗版
    :param best_version_full: 是否只洗全集
    """

    media_source: Optional[str]
    media_id: Optional[str]
    title: str
    year: Optional[str]
    mtype: Optional[str]
    season: Optional[int]
    music_type: Optional[str]
    episode_group: Optional[str]
    best_version: Optional[int]
    best_version_full: Optional[int]

    @property
    def mode(self) -> _Mode:
        """
        返回卡片选季弹窗使用的订阅模式。
        """
        if not self.best_version:
            return "normal"
        return "best_version_full" if self.best_version_full else "best_version"


class CardLibraryPort(Protocol):
    """
    仅从已同步的本地媒体库表读取候选。
    """

    async def async_card_items(
        self,
        media_ids: set[str],
        titles: set[str],
        include_seasons: bool,
        *,
        servers: Optional[Collection[str]] = None,
    ) -> list[LibraryCandidate]:
        """
        一次读取命中标识或标题的条目，按主键升序排列。

        :param media_ids: 原生及已有映射对应的标识集合，返回后再限定来源
        :param titles: 需要标题回退的影视名称
        :param include_seasons: 是否需要检查已有季
        :param servers: 允许命中的外部媒体服务器名称集合；省略时不额外限定服务器集合
        :return: 本地条目投影，两个集合都空时不查询
        """
        ...


class CardSubscriptionPort(Protocol):
    """
    按当前用户可见范围读取轻量订阅候选。
    """

    async def async_card_subscriptions(
        self, media_ids: set[str], titles: set[str], *, username: Optional[str], owner_identity: Optional[str],
    ) -> list[SubscriptionCandidate]:
        """
        一次读取命中标识或标题的可见订阅，按主键升序排列。

        :param media_ids: 包括本机已知跨源别名的媒体标识，返回后再限定来源
        :param titles: 可参与影视提示回退的标题
        :param username: 兼容无账号身份的旧主体，管理员传 None
        :param owner_identity: 服务端账号身份，有值时优先使用，空字符串拒绝匹配
        :return: 已隔离归属的候选订阅，两个集合都空时不查询
        """
        ...


@dataclass(frozen=True, slots=True)
class _Target:
    """
    本机已确认的 TMDB 目标。

    :param media_id: TMDB 原生标识
    :param mtype: 目标影视类型
    :param season: 目标季号，未限定时为 None
    """

    media_id: str
    mtype: str
    season: Optional[int]


class _Mappings:
    """
    同一批卡片和候选订阅共用的本地关系，未命中时绝不调用身份转换或中心查询。
    """

    def __init__(self, mappings: tuple[MediaMapping, ...]) -> None:
        """
        关系按原来源、标识、类型和季号严格隔离。
        """
        self._relations: dict[tuple[str, str, str, Optional[int]], MediaMapping] = {
            (row.media_source, row.media_id, row.type, row.season): row for row in mappings
        }

    def target(
        self, source: Optional[str], media_id: Optional[str], mtype: Optional[str], season: Optional[int],
    ) -> Optional[_Target]:
        """
        只解析原生 TMDB 或缓存命中，保留第零季和来源季约束。
        """
        if not source or not media_id or mtype not in (MediaType.MOVIE.value, MediaType.TV.value):
            return None
        if source == MediaSource.TMDB:
            return _Target(media_id, mtype, season)
        kind = "movie" if mtype == MediaType.MOVIE.value else "tv"
        relation_season = None if kind == "movie" else season
        row = self._relations.get((source, media_id, kind, relation_season))
        if row is None and kind == "tv" and season is not None:
            # 整剧级关系的来源季为 None，按映射契约对任意具体季生效，具体季关系优先。
            row = self._relations.get((source, media_id, kind, None))
        if row is None:
            return None
        if row.tmdb_type == "movie":
            return _Target(str(row.tmdb_id), MediaType.MOVIE.value, None)
        return _Target(str(row.tmdb_id), MediaType.TV.value, row.tmdb_season if row.tmdb_season is not None else season)


class _Candidates[T: (LibraryCandidate, SubscriptionCandidate)]:
    """
    按原生身份和标题分别建立索引，跨来源同数字 ID 不能共享结果。
    """

    def __init__(self, rows: list[T]) -> None:
        """
        保留查询顺序，优先返回主键较小的入库条目。
        """
        self.by_identity: dict[_Identity, list[T]] = defaultdict(list)
        self.by_title: dict[str, list[T]] = defaultdict(list)
        for row in rows:
            if row.media_source and row.media_id:
                self.by_identity[row.media_source, row.media_id].append(row)
            if row.title:
                self.by_title[row.title].append(row)

    def direct(self, item: MediaStatusQuery) -> list[T]:
        """
        先按成对身份，再按请求的可选类型限定。
        """
        rows = self.by_identity.get((item.media_source or "", item.media_id or ""), [])
        return [row for row in rows if item.mtype is None or item.mtype.value == row.mtype]


def _with_season(rows: list[LibraryCandidate], season: Optional[int]) -> Optional[LibraryCandidate]:
    """
    同一作品可分布在不同服务器，选择实际含有所需季的那一行。
    """
    return next((row for row in rows if season is None or str(season) in row.seasons), None)


def _library_match(
    item: MediaStatusQuery, library: _Candidates[LibraryCandidate], target: Optional[_Target],
) -> Optional[LibraryCandidate]:
    """
    依次检查主身份、同名同年且无歧义的跨源作品和本机已知的映射目标。
    """
    if item.mtype == MediaType.MUSIC:
        return None
    rows = library.direct(item)
    if not rows and item.title and (not item.media_id or item.year):
        rows = [
            row for row in library.by_title.get(item.title, [])
            if (not item.mtype or row.mtype == item.mtype.value)
            and (not item.year or row.year == item.year)
            and (not item.media_source or row.media_source != item.media_source)
        ]
        if item.media_source and len({(row.media_source, row.media_id) for row in rows if row.media_id}) > 1:
            rows = []
    found = _with_season(rows, item.season)
    if found or not target or item.media_source == MediaSource.TMDB:
        return found
    mapped = library.by_identity.get((MediaSource.TMDB, target.media_id), [])
    return _with_season([row for row in mapped if row.mtype == target.mtype], target.season)


def match_library_candidate(item: MediaStatusQuery, rows: list[LibraryCandidate]) -> Optional[LibraryCandidate]:
    """
    单条已入库查询沿用卡片的来源冲突、同年回退和指定季语义。
    """
    return _library_match(item, _Candidates(rows), None)


class _Subscriptions(_Candidates[SubscriptionCandidate]):
    """
    活动订阅仅在原生身份未命中时按共同 TMDB 身份匹配，标题回退不产生虚构的季模式。
    """

    def __init__(self, rows: list[SubscriptionCandidate], mappings: _Mappings) -> None:
        """
        从已过滤归属的订阅构造本地跨源索引，避免逐卡扫描所有订阅。
        """
        super().__init__(rows)
        self._projected: dict[tuple[str, str], list[tuple[_Target, SubscriptionCandidate]]] = defaultdict(list)
        for row in rows:
            if row.episode_group is not None:
                continue
            target = mappings.target(row.media_source, row.media_id, row.mtype, row.season)
            if target and target.mtype == row.mtype:
                self._projected[target.media_id, target.mtype].append((target, row))

    def _title_matches(self, item: MediaStatusQuery) -> bool:
        """
        兼容旧影视记录的空年份，年份有值时只接受精确匹配。
        """
        if not item.title or item.mtype not in _VIDEO_TYPES:
            return False
        year = (item.year or "").strip()
        return any(
            row.mtype == item.mtype.value and (item.season is None or row.season == item.season)
            and (row.year or "").strip() in ("", year)
            for row in self.by_title.get(item.title, [])
        )

    def match(self, item: MediaStatusQuery, target: Optional[_Target]) -> tuple[bool, dict[int, _Mode]]:
        """
        保留原生各季模式。共同身份匹配限定媒体类型、来源、剧集组和季号。
        """
        rows = self.direct(item)
        if item.music_type:
            rows = [row for row in rows if (row.music_type or MUSIC_ENTITY_RECORDING) == item.music_type]
        matched = any(item.season is None or row.season == item.season for row in rows)
        if not matched and target and item.mtype and target.mtype == item.mtype.value:
            projected = [
                row for other, row in self._projected.get((target.media_id, target.mtype), [])
                if row.media_source != item.media_source
                and (target.season is None or target.season == other.season)
                and (item.season is None or item.season == row.season)
            ]
            rows.extend(projected)
            matched = bool(projected)
        seasons = {row.season: row.mode for row in rows if row.mtype == MediaType.TV.value and row.season is not None}
        return matched or self._title_matches(item), seasons


def _normalize(item: MediaStatusQuery) -> MediaStatusQuery:
    """
    复用原有标题解析，显式季优先，保持请求对象不变。
    """
    if not item.title or item.mtype == MediaType.MUSIC:
        return item
    meta = MetaInfo(item.title)
    return item.model_copy(update={
        "title": meta.name, "season": item.season if item.season is not None else meta.begin_season,
    })


class MediaStatusService:
    """
    只使用本地卡片查询端口。两个端口可共享一个请求会话，数据库操作之间不并发。
    """

    def __init__(self, library: CardLibraryPort, subscriptions: CardSubscriptionPort) -> None:
        """
        绑定当前请求的媒体库和订阅读取端口，不持有外部转换能力。
        """
        self._library = library
        self._subscriptions = subscriptions

    async def query(
        self, items: list[MediaStatusQuery], *, username: Optional[str], owner_identity: Optional[str],
        cached_mappings: Optional[Callable[[set[_Identity]], tuple[MediaMapping, ...]]],
        include_library: bool = True,
        local_candidates: Optional[Callable[[set[str], set[str]], Awaitable[list[LibraryCandidate]]]] = None,
        enabled_servers: Optional[Collection[str]] = None,
    ) -> list[MediaStatusResult]:
        """
        同批重复项只解析一次，所有候选分别批量读取，再按原顺序展开。

        :param items: 通过 HTTP 校验的卡片查询列表
        :param username: 非管理员用户名，管理员传 None
        :param owner_identity: 非管理员的稳定账号身份
        :param cached_mappings: 本机关系快照读取器，未装配时跳过跨源确认
        :param include_library: 当前账号是否可查询媒体库，关闭时只处理订阅状态
        :param local_candidates: 仅返回当前已认证账号可见的本地条目，省略时不查询本地目录
        :param enabled_servers: 允许命中的外部媒体服务器名称集合；传入空集合时直接跳过外部库缓存
        :return: 与输入等长且顺序相同的轻量状态
        """
        keys = [item.model_dump_json(exclude_none=True) for item in items]
        unique = {key: _normalize(item) for key, item in dict(zip(keys, items)).items()}
        video = [item for item in unique.values() if item.mtype in _VIDEO_TYPES]
        identities = {(str(item.media_source), item.media_id) for item in video if item.media_source and item.media_id}
        relations = cached_mappings(identities) if identities and cached_mappings else ()
        mappings = _Mappings(relations)
        targets = {
            key: mappings.target(item.media_source, item.media_id, item.mtype.value if item.mtype else None, item.season)
            for key, item in unique.items()
        }
        library_items = [item for item in unique.values() if item.mtype != MediaType.MUSIC]
        ids = {item.media_id for item in library_items if item.media_id}
        ids.update(target.media_id for target in targets.values() if target)
        titles = {item.title for item in library_items if item.title and (not item.media_id or item.year)}
        seasons = any(item.season is not None for item in library_items) or any(
            target and target.season is not None for target in targets.values()
        )
        if include_library and (ids or titles):
            if enabled_servers is None:
                candidates = await self._library.async_card_items(ids, titles, seasons)
            elif enabled_servers:
                candidates = await self._library.async_card_items(ids, titles, seasons, servers=enabled_servers)
            else:
                candidates = []
        else:
            candidates = []
        if include_library and local_candidates and (ids or titles):
            candidates = [*candidates, *await local_candidates(ids, titles)]
        library = _Candidates(candidates)
        ids = {item.media_id for item in unique.values() if item.media_id}
        ids.update(row.media_id for row in relations)
        ids.update(target.media_id for target in targets.values() if target)
        titles = {item.title for item in video if item.title}
        rows = await self._subscriptions.async_card_subscriptions(
            ids, titles, username=username, owner_identity=owner_identity,
        ) if ids or titles else []
        subscriptions = _Subscriptions(rows, mappings)
        results = {}
        for key, item in unique.items():
            found = _library_match(item, library, targets[key])
            subscribed, modes = subscriptions.match(item, targets[key])
            results[key] = MediaStatusResult(
                item_id=found.item_id if found else None, server=found.server if found else None,
                subscribed=subscribed, seasons=modes,
            )
        return [results[key] for key in keys]
