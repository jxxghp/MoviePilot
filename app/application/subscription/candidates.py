"""
订阅候选的无损路由合同。
"""

from __future__ import annotations

import copy
import pickle
import zlib
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from types import SimpleNamespace
from typing import Any, List, NamedTuple, Optional, Protocol, cast

from app.application.subscription.contract import SubscriptionSnapshot
from app.domain.context import Context, MediaInfo
from app.foundation import text as text_tools
from app.schemas.media import resolve_media_identity
from app.schemas.types import MediaSource, MediaType


def _candidate_codec() -> tuple[Callable[[bytes], bytes], Callable[[bytes], bytes]]:
    """
    为本轮的临时候选选择可用的快速压缩器。
    """
    try:
        # 自编译 Python 可以省略可选的 libzstd，临时数据仍可使用已有的 zlib。
        from compression import zstd  # pylint: disable=import-outside-toplevel
    except ImportError:
        return partial(zlib.compress, level=1), zlib.decompress
    return partial(zstd.compress, level=1), zstd.decompress


_compress_candidate, _decompress_candidate = _candidate_codec()


class CandidateIndexAccelerator(Protocol):
    """
    声明订阅候选索引所需的可选原生加速端口。

    应用层只依赖这组窄接口，具体的 Rust 开关、扩展版本和异常回退由启动组合根注入。
    """

    def is_enabled(self) -> bool:
        """
        返回当前进程是否实际启用候选索引加速。
        """

    def build_cache_candidate_index(
        self,
        rows: list[tuple[list[tuple[str, str]], list[str]]],
    ) -> Optional[Any]:
        """
        从候选身份与标题行构建紧凑索引。

        :param rows: 每条候选的身份键和规范化标题
        :return: 原生索引句柄；不可用时返回 None
        """

    def load_cache_candidate_index(self, payload: bytes) -> Optional[Any]:
        """
        从持久化字节串恢复紧凑索引。

        :param payload: 缓存中的索引字节串
        :return: 原生索引句柄；不可用或损坏时返回 None
        """


_candidate_index_accelerator: Optional[CandidateIndexAccelerator] = None


def configure_candidate_index_accelerator(port: CandidateIndexAccelerator) -> None:
    """
    注入订阅候选索引的可选原生加速端口。

    :param port: 由启动组合根装配的候选索引端口
    """
    global _candidate_index_accelerator
    _candidate_index_accelerator = port


def reset_candidate_index_accelerator() -> None:
    """
    清除候选索引加速端口，供生命周期退出和隔离测试使用。
    """
    global _candidate_index_accelerator
    _candidate_index_accelerator = None


def _get_candidate_index_accelerator() -> Optional[CandidateIndexAccelerator]:
    """
    返回当前已装配的候选索引加速端口。
    """
    return _candidate_index_accelerator


class _MediaRoute(NamedTuple):
    """
    已识别媒体的候选路由字段。

    :ivar media_source: 当前识别结果的来源
    :ivar media_id: 当前识别结果的媒体 ID
    :ivar type: 当前识别结果的媒体类型
    :ivar season: 当前识别结果的季号
    """

    media_source: MediaSource | None
    media_id: str | None
    type: MediaType | None
    season: int | None


class _TorrentRoute(NamedTuple):
    """
    候选的站点范围和音乐分类。

    :ivar site: 种子所属站点编号
    :ivar category: 种子分类，用于选择音乐候选
    """

    site: int | None
    category: str | None


class PackedMatchCandidate(NamedTuple):
    """
    订阅匹配期间使用的单条候选。

    :ivar meta_info: 标题身份、类型和季范围，仅用于保守路由
    :ivar media_info: 已识别结果的身份、类型及季号
    :ivar torrent_info: 原始种子的站点编号及分类
    :ivar payload: 由本进程保存的候选字节，进入实际匹配时按条恢复
    """

    meta_info: SimpleNamespace | None
    media_info: _MediaRoute | None
    torrent_info: _TorrentRoute | None
    payload: bytes

    @classmethod
    def from_context(cls, context: Context) -> PackedMatchCandidate:
        """
        只保留路由所需的字段和可按条恢复的原始候选。
        """
        meta, media, torrent = context.meta_info, context.media_info, context.torrent_info
        meta_source, meta_id = resolve_media_identity(media=meta)
        media_source, media_id = resolve_media_identity(media=media)
        return cls(
            meta_info=SimpleNamespace(
                media_source=meta_source, media_id=meta_id, type=meta.type,
                season_list=tuple(CandidateIndex.meta_seasons(meta)),
            ) if meta is not None else None,
            media_info=_MediaRoute(
                media_source, media_id, media.type, getattr(media, "season", None),
            ) if media is not None else None,
            torrent_info=_TorrentRoute(torrent.site, torrent.category) if torrent else None,
            payload=_compress_candidate(pickle.dumps(context, protocol=pickle.HIGHEST_PROTOCOL)),
        )

    def unpack(self) -> Context:
        """
        恢复本进程保存的候选，让每次真正匹配使用独立的上下文。
        """
        return cast(Context, pickle.loads(_decompress_candidate(self.payload)))


class CacheCandidateIndex:
    """
    记录单站缓存可用于订阅查询的身份、标题和位置。

    索引不持有完整资源对象。已知身份与标题兜底互斥，查询方只需解码可能命中的站点，
    再用原资源字段确认类型、季和身份。
    """

    def __init__(self, candidates: List[Context]) -> None:
        """
        用候选在原快照中的位置建索引，允许旧数据夹有空条目。
        """
        self._rust_index: Any = self._build_rust_index(candidates)
        self._identities: dict[tuple[str, str], list[int]] = {}
        self._titles: dict[int, tuple[str, ...]] = {}
        if self._rust_index is not None:
            return
        for position, context in enumerate(candidates):
            if not context:
                continue
            identities = CandidateIndex.context_identities(context)
            for identity in identities:
                self._identities.setdefault(identity, []).append(position)
            if not identities:
                self._titles[position] = CandidateIndex.cache_titles(context)

    @classmethod
    def from_serialized(cls, payload: bytes) -> Optional["CacheCandidateIndex"]:
        """
        从 Rust 生成的紧凑字节串恢复索引，扩展不支持时返回空值。

        :param payload: 缓存中保存的身份与标题索引字节串
        :return: 可查询的索引实例；扩展缺失或数据损坏时返回 None
        """
        accelerator = _get_candidate_index_accelerator()
        if accelerator is None or not accelerator.is_enabled():
            return None
        try:
            rust_index = accelerator.load_cache_candidate_index(payload)
            if rust_index is None:
                return None
            instance = cls.__new__(cls)
            instance._rust_index = rust_index
            instance._identities = {}
            instance._titles = {}
            return instance
        except Exception:  # pylint: disable=broad-exception-caught
            return None

    def serialize(self) -> Optional[bytes]:
        """
        导出 Rust 紧凑索引，用于随站点压缩缓存一同持久化。

        :return: 紧凑索引字节串；当前运行时不支持 Rust 索引时返回 None
        """
        if self._rust_index is None:
            return None
        accelerator = _get_candidate_index_accelerator()
        if accelerator is None or not accelerator.is_enabled():
            return None
        try:
            payload = self._rust_index.to_bytes()
            return bytes(payload)
        except Exception:  # pylint: disable=broad-exception-caught
            return None

    @staticmethod
    def _build_rust_index(candidates: List[Context]) -> Any:
        """
        将单站候选的轻量身份和标题交给 Rust 保存，失败时保持 Python 兜底。

        :param candidates: 当前站点的候选上下文
        :return: Rust 索引句柄或 None
        """
        try:
            rows: list[tuple[list[tuple[str, str]], list[str]]] = []
            for context in candidates:
                if not context:
                    rows.append(([], []))
                    continue
                identities = [
                    (source, media_id)
                    for source, media_id in CandidateIndex.context_identities(context)
                ]
                titles = list(CandidateIndex.cache_titles(context)) if not identities else []
                rows.append((identities, titles))
            accelerator = _get_candidate_index_accelerator()
            if accelerator is None or not accelerator.is_enabled():
                return None
            return accelerator.build_cache_candidate_index(rows)
        except Exception:  # pylint: disable=broad-exception-caught
            return None

    def positions(self, identity: Optional[tuple[str, str]], title: str) -> list[int]:
        """
        按原顺序返回身份命中或标题可能命中的候选位置。
        """
        if self._rust_index is not None:
            source, media_id = identity if identity is not None else (None, None)
            try:
                return list(self._rust_index.positions(source, media_id, title))
            except Exception:  # pylint: disable=broad-exception-caught
                return []
        known = self._identities.get(identity, []) if identity is not None else []
        if not title:
            return known
        fallback = [position for position, titles in self._titles.items()
                    if any(title in candidate for candidate in titles)]
        return sorted(known + fallback)


class CandidateIndex[CandidateT = Context]:
    """
    一次构建并保持原顺序的订阅候选身份索引。
    """

    def __init__(self, candidates: Mapping[str, Iterable[CandidateT]]) -> None:
        """
        记录候选顺序、明确身份和必须保守处理的候选集合。
        """
        self._ordered: list[tuple[str, CandidateT]] = []
        self._by_identity: dict[tuple[str, str], set[int]] = {}
        self._unknown: set[int] = set()
        self._reconcilable: set[int] = set()
        self.last_examined_count = 0
        for domain, contexts in candidates.items():
            for context in contexts:
                position = len(self._ordered)
                self._ordered.append((domain, context))
                media_identity = self.media_identity(getattr(context, "media_info", None))
                meta_identity = self.media_identity(getattr(context, "meta_info", None))
                identities = {identity for identity in (media_identity, meta_identity) if identity}
                for identity in identities:
                    self._by_identity.setdefault(identity, set()).add(position)
                if not media_identity:
                    # 主识别失败时 canonical Match 仍允许标题兜底，不能因标题标签 ID 提前排除。
                    self._unknown.add(position)
                elif not meta_identity:
                    # 无显式标题 ID 的候选保守路由，最终匹配仍须严格核对识别身份。
                    self._reconcilable.add(position)

    def select_cache_candidates(
        self: CandidateIndex[Context],
        subscribe: SubscriptionSnapshot,
        *,
        allow_title_match: bool = False,
    ) -> List[Context]:
        """
        返回严格身份候选，并按需附加显式标记的标题兜底副本。

        匹配判断只读取候选字段，先在原对象上判断，仅对命中的候选深拷贝，
        避免每个订阅都复制全部缓存候选。
        """
        return self.select_cache_contexts((context for _, context in self._ordered), subscribe, allow_title_match)

    @classmethod
    def select_cache_contexts(
        cls,
        candidates: Iterable[Context],
        subscribe: SubscriptionSnapshot,
        allow_title_match: bool,
    ) -> List[Context]:
        """
        复核身份、季号和类型，仅复制通过严格匹配或标题兜底的候选。
        """
        results: List[Context] = []
        for context in candidates:
            if cls.strict_matches(context, subscribe):
                results.append(copy.deepcopy(context))
                continue
            if allow_title_match and cls.title_matches(context, subscribe):
                copied = copy.deepcopy(context)
                cls.mark_title_candidate(copied, subscribe)
                results.append(copied)
        return results

    def route_for_match(
        self,
        subscribe: SubscriptionSnapshot,
        *,
        domains: Optional[set[str]] = None,
        site_ids: Optional[set[int]] = None,
    ) -> dict[str, list[CandidateT]]:
        """
        保守路由可能命中的候选，并在外部事实查询前应用站点范围。

        路由只收集候选，不代表允许下载；媒体身份和类型由最终匹配严格核对。
        标题解析出的类型和季范围仍须符合订阅要求。
        """
        if subscribe.custom_words:
            positions = set(range(len(self._ordered)))
        else:
            target_identity = self.media_identity(subscribe)
            positions = set(self._unknown)
            positions.update(self._reconcilable)
            if target_identity:
                positions.update(self._by_identity.get(target_identity, set()))

        routed: dict[str, list[CandidateT]] = {}
        self.last_examined_count = 0
        for position in sorted(positions):
            domain, context = self._ordered[position]
            self.last_examined_count += 1
            if domains and domain not in domains:
                continue
            torrent_info = getattr(context, "torrent_info", None)
            if site_ids and getattr(torrent_info, "site", None) not in site_ids:
                continue
            if not subscribe.custom_words and (
                not self.media_type_matches(
                    context, subscribe, include_recognized=position not in self._reconcilable
                )
                or not self.season_matches(context, subscribe)
            ):
                continue
            routed.setdefault(domain, []).append(context)
        return routed

    @classmethod
    def strict_matches(cls, context: Context, subscribe: SubscriptionSnapshot) -> bool:
        """
        判断候选自身明确身份、类型和季是否严格命中订阅。
        """
        if not cls.media_type_matches(context, subscribe):
            return False
        if not cls.season_matches(context, subscribe):
            return False
        subscribe_identity = cls.media_identity(subscribe)
        return bool(subscribe_identity and subscribe_identity in cls.context_identities(context))

    @classmethod
    def title_matches(cls, context: Context, subscribe: SubscriptionSnapshot) -> bool:
        """
        仅允许身份缺失候选按标题进入低置信诊断兜底。
        """
        if cls.context_identities(context):
            return False
        if not cls.media_type_matches(context, subscribe):
            return False
        if not cls.season_matches(context, subscribe):
            return False
        subscribe_title = cls.normalize_title(subscribe.name)
        if not subscribe_title:
            return False
        return any(subscribe_title in title for title in cls.cache_titles(context))

    @classmethod
    def cache_titles(cls, context: Context) -> tuple[str, ...]:
        """
        提取供缓存候选和低置信标题匹配共用的规范化标题。
        """
        meta_info = getattr(context, "meta_info", None)
        torrent_info = getattr(context, "torrent_info", None)
        titles = (getattr(torrent_info, "title", None), getattr(meta_info, "title", None),
                  getattr(meta_info, "name", None))
        return tuple(title for value in titles if (title := cls.normalize_title(value)))

    @staticmethod
    def mark_title_candidate(context: Context, subscribe: SubscriptionSnapshot) -> None:
        """
        把标题兜底副本标记为目标回填，避免伪装成候选自身识别结果。
        """
        context.match_source = "title"
        context.candidate_recognized = False
        context.media_info_is_target = True
        context.media_info = MediaInfo(
            type=cast(MediaType, subscribe.type),
            title=subscribe.name,
            media_source=cast(MediaSource, subscribe.media_source),
            media_id=cast(str, subscribe.media_id),
            season=cast(int, subscribe.season),
        )

    @classmethod
    def media_type_matches(
        cls,
        context: object,
        subscribe: SubscriptionSnapshot,
        *,
        include_recognized: bool = True,
    ) -> bool:
        """
        类型已知且冲突时拒绝，缺失类型保持保守候选。

        :param include_recognized: 是否同时检查识别结果的类型；仅在路由可复核推断时忽略
        """
        subscribe_type = cls.normalize_media_type(subscribe.type)
        media_info = getattr(context, "media_info", None)
        meta_info = getattr(context, "meta_info", None)
        context_types = {
            cls.normalize_media_type(value)
            for value in (
                getattr(media_info, "type", None) if include_recognized else None,
                getattr(meta_info, "type", None),
            )
        }
        context_types.discard(None)
        return not subscribe_type or not context_types or all(
            context_type == subscribe_type for context_type in context_types
        )

    @classmethod
    def season_matches(cls, context: object, subscribe: SubscriptionSnapshot) -> bool:
        """
        仅在资源季信息明确排除目标季时拒绝。
        """
        target_season = cls.normalize_int(subscribe.season)
        if target_season is None:
            return True
        meta_info = getattr(context, "meta_info", None)
        explicit_meta_seasons = cls.meta_seasons(meta_info)
        if explicit_meta_seasons:
            return target_season in explicit_meta_seasons
        media_info = getattr(context, "media_info", None)
        media_season = cls.normalize_int(getattr(media_info, "season", None))
        return media_season is None or target_season == media_season

    @classmethod
    def meta_seasons(cls, meta_info: Any) -> set[int]:
        """
        提取标题解析出的显式季范围。
        """
        meta_fields = vars(meta_info) if meta_info else {}
        if "season_list" in meta_fields:
            season_list = {
                season
                for season in (
                    cls.normalize_int(item)
                    for item in (meta_fields.get("season_list") or [])
                )
                if season is not None
            }
            if season_list:
                return season_list
        begin_season = cls.normalize_int(getattr(meta_info, "begin_season", None))
        end_season = cls.normalize_int(getattr(meta_info, "end_season", None))
        if begin_season is not None and end_season is not None:
            start, end = sorted((begin_season, end_season))
            return set(range(start, end + 1))
        if begin_season is not None:
            return {begin_season}
        if end_season is not None:
            return {end_season}
        return set()

    @classmethod
    def context_identities(cls, context: Context) -> set[tuple[str, str]]:
        """
        提取候选媒体信息与标题标签中的通用媒体身份。
        """
        identities = {
            cls.media_identity(getattr(context, "media_info", None)),
            cls.media_identity(getattr(context, "meta_info", None)),
        }
        return {identity for identity in identities if identity}

    @staticmethod
    def media_identity(media: Any) -> Optional[tuple[str, str]]:
        """
        把动态媒体对象的身份归一为可索引键。
        """
        source, media_id = resolve_media_identity(media=media)
        if not source or not media_id:
            return None
        return str(source), media_id

    @staticmethod
    def normalize_int(value: Any) -> Optional[int]:
        """
        将季号等动态字段转为整数。
        """
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def normalize_media_type(value: Any) -> Optional[str]:
        """
        统一媒体类型枚举与字符串形态。
        """
        if isinstance(value, MediaType):
            value = value.value
        if value == MediaType.UNKNOWN.value:
            return None
        return str(value) if value is not None else None

    @staticmethod
    def normalize_title(value: Any) -> str:
        """
        归一标题用于低置信标题匹配。
        """
        return (text_tools.normalize_upper(value or "") or "").strip()
