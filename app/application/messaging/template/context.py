"""
统一通知场景的上下文规则，并将业务对象投影为有界的展示数据。
"""

from copy import deepcopy
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from enum import Enum
from math import isfinite
from typing import TYPE_CHECKING, Any, Optional, Union, cast

from pydantic import BaseModel

from app.application.security.secrets import is_secret_setting_key
from app.domain.context import MediaInfo, MusicAlbumInfo, MusicArtistInfo, MusicInfo, MusicRelease, TorrentInfo
from app.domain.episode import format_ranges
from app.domain.meta.metaanime import MetaAnime
from app.domain.meta.metabase import MetaBase
from app.domain.meta.metamusic import MetaMusic
from app.domain.meta.metavideo import MetaVideo
from app.foundation.url import URL_QUERY_CREDENTIAL_PATTERN, URL_USERINFO_CREDENTIAL_PATTERN
from app.schemas.category import ClassificationResult, ClassificationSelection
from app.schemas.file import FileItem
from app.schemas.music import MusicMeta
from app.schemas.tmdb import TmdbEpisode, TmdbEpisodeCrew, TmdbEpisodeGuestStar
from app.schemas.transfer import TransferInfo
from app.schemas.types import ContentType, MediaSource, MediaType

if TYPE_CHECKING:
    from app.application.messaging.message import TemplateContextBuilder


@dataclass(frozen=True, slots=True)
class NotificationFacts:
    """
    仅供通知场景推导使用的业务事实，不进入展示变量或投递参数。

    :param best_version: 订阅记录的洗版标记
    :param organized_episodes: 作业实际入库集号，空列表表示仅展示季号；单条历史未提供清单时使用记录的元数据
    :param season_actors: 当前季演职人员名单，为空时回退媒体整体演员
    """

    best_version: Optional[int] = None
    organized_episodes: Optional[list[int]] = None
    season_actors: Optional[list[dict[str, Any]]] = None


def format_notification_time(timestamp: datetime) -> str:
    """
    统一通知模板和队列扩展参数使用的本地时间格式。

    :param timestamp: 业务发生时间或本次投递时间
    :return: 精确到秒的展示文本
    """
    return timestamp.strftime("%Y-%m-%d %H:%M:%S")


class NotificationContextBuilder:
    """
    正式通知、预览和试发共用的场景规则。通用变量仍交给无状态模板构建器生成。
    """

    def __init__(self, builder: "TemplateContextBuilder") -> None:
        """
        保存可跨请求使用的通用构建器，不保留单次业务数据。
        """
        self._builder = builder

    def build(
        self, scene: Optional[ContentType], facts: Optional[NotificationFacts] = None, /, **kwargs: Any,
    ) -> dict[str, Any]:
        """
        将场景事实转换为模板参数，显式展示值优先，其他插件变量原样传递。

        :param scene: 消息内容类型，位置参数不占用插件的同名变量
        :param facts: 独立传递的内部事实，不占用插件变量名
        :param kwargs: 本次业务对象和调用方补充的展示变量
        :return: 包含业务对象引用的独立上下文
        """
        if scene == ContentType.SubscribeComplete:
            kwargs.setdefault("msgstr", "洗版" if facts and facts.best_version else "订阅")
        elif scene == ContentType.DownloadAdded and "season_episode" not in kwargs:
            meta = kwargs.get("meta")
            if isinstance(meta, MetaBase) and meta._explicit_episodes:
                check_episode_range(meta)
                kwargs["season_episode"] = f"{meta.season or ''}{format_ranges(meta.episode_list)}"
        elif scene == ContentType.OrganizeSuccess and facts is not None and "season_episode" not in kwargs:
            kwargs["season_episode"] = self._organized_range(
                kwargs.get("meta"), kwargs.get("mediainfo"), facts.organized_episodes,
            )
        if (
            facts is not None
            and facts.season_actors
            and "season_actors" not in kwargs
            and isinstance((media := kwargs.get("mediainfo")), MediaInfo)
            and media.type == MediaType.TV
        ):
            formatted_season_actors = self._builder.format_actors(facts.season_actors)
            if formatted_season_actors:
                kwargs["season_actors"] = formatted_season_actors
        timestamp = kwargs.get("current_time")
        if isinstance(timestamp, datetime):
            kwargs["current_time"] = format_notification_time(timestamp)
        return self._builder.build(aggregate_music_album=True, **kwargs)

    @staticmethod
    def _organized_range(
        meta: MetaBase | None, media: MediaInfo | MusicInfo | None, numbers: Optional[list[int]],
    ) -> Optional[str]:
        """
        作业清单与单条历史共用季集格式，只有作业管理器持有的多集列表需要复制后排序。
        """
        if not meta or not media or media.type != MediaType.TV:
            return None
        season = meta.season or ""
        if numbers is None:
            check_episode_range(meta)
            numbers = meta.episode_list
        elif len(numbers) > 1:
            numbers = numbers.copy()
        return f"{season} {format_ranges(numbers)}" if season and numbers else season


# 同时限制节点、深度与文本总量，防止小容器嵌套和共享引用放大投影成本。
MAX_CONTEXT_ITEMS = 10000
MAX_CONTEXT_DEPTH = 16
MAX_TEXT_LENGTH = 131072
MAX_INTEGER_BITS = 128
_MEDIA_ID_FIELDS = {
    MediaSource.TMDB: "tmdb_id", MediaSource.IMDb: "imdb_id", MediaSource.Douban: "douban_id",
    MediaSource.Bangumi: "bangumi_id", MediaSource.AniList: "anilist_id", MediaSource.TVDB: "tvdb_id",
}
# 只展开通知会使用的模型。字段随模型声明更新，不枚举实例动态挂载的属性。
_EXCLUDED_FIELDS: dict[type, set[str]] = {
    TorrentInfo: {"site_cookie", "enclosure", "search_resource_id"},
    FileItem: {"pickcode", "url", "thumbnail"},
}
# 来源原文只使用普通字段投影后的剩余预算，顺序固定以便复现裁剪结果。
_SOURCE_FIELDS: dict[type, tuple[str, ...]] = {
    MediaInfo: ("tmdb_info", "douban_info", "bangumi_info", "anilist_info"),
    MusicInfo: ("raw_data",),
    MusicAlbumInfo: ("raw_data",),
    MusicArtistInfo: ("raw_data",),
}
# 限制自动补全路径的单段长度，避免超长公共前缀在大量子路径中重复展开。
_MAX_SOURCE_KEY_LENGTH = 256
_OMIT = object()


def _public_source_key(key: str) -> bool:
    """
    仅对来源原文过滤私有键和凭据，调用方自定义的展示变量沿用原规则。

    :param key: 来源 JSON 的字段名
    :return: 是否允许继续读取该字段
    """
    if not key or len(key) > _MAX_SOURCE_KEY_LENGTH or key.startswith("_"):
        return False
    if is_secret_setting_key(key) or _has_url_credentials(key):
        return False
    lowered = key.lower()
    return not any(part in lowered for part in ("secret", "credential", "cookie")) and lowered not in {
        "auth", "authkey", "access_key", "signature", "enclosure", "pickcode", "search_resource_id",
    }


def _has_url_credentials(text: str) -> bool:
    """
    来源中的带凭据地址不进入展示快照，普通媒体链接保留原文。

    :param text: 已通过长度检查的来源字符串
    :return: 是否含有凭据查询参数或地址口令
    """
    return bool(
        ("?" in text or "&" in text) and URL_QUERY_CREDENTIAL_PATTERN.search(text)
        or "://" in text and "@" in text and URL_USERINFO_CREDENTIAL_PATTERN.search(text)
    )


def _display_fields(model: type) -> tuple[str, ...]:
    """
    按模型缓存声明字段和业务计算属性，跳过框架属性、方法和该类型的排除项。

    :param model: 已确认支持的业务模型类型
    :return: 保持声明顺序且不重复的展示字段名
    """
    if is_dataclass(model):
        names = dict.fromkeys(field.name for field in fields(model))
    elif issubclass(model, BaseModel):
        names = dict.fromkeys(model.model_fields)
    else:
        raise TypeError("通知展示模型必须声明数据字段")
    if model is MetaMusic:
        # 音乐解析器继承基础数据类，额外的实例字段由音乐元数据契约声明。
        names.update(dict.fromkeys(MusicMeta.model_fields))
    for base in model.__mro__:
        if base in (BaseModel, object):
            break
        for name, member in vars(base).items():
            if isinstance(member, property):
                names[name] = None
    excluded = _EXCLUDED_FIELDS.get(model, set()).union(_SOURCE_FIELDS.get(model, ()))
    return tuple(name for name in names if not name.startswith("_") and name not in excluded)


_DISPLAY_FIELDS = {model: _display_fields(model) for model in (
    *_EXCLUDED_FIELDS, *_SOURCE_FIELDS, MusicRelease, MetaBase, MetaVideo, MetaAnime, MetaMusic, TransferInfo,
    TmdbEpisode, TmdbEpisodeCrew, TmdbEpisodeGuestStar, ClassificationResult, ClassificationSelection,
)}


def media_display_ids(media: MediaInfo) -> dict[str, Any]:
    """
    保留已有辅助标识，只有主来源明确时才从原生 ID 补齐该来源的展示字段。

    :param media: 正式通知或历史摘要恢复的媒体信息
    :return: 以业务对象属性名为键的展示标识，不改写原媒体对象
    """
    ids = {name: getattr(media, name) for name in _MEDIA_ID_FIELDS.values()}
    field = _MEDIA_ID_FIELDS.get(media.media_source) if media.media_source else None
    if not field or ids[field] is not None or not media.media_id:
        return ids
    if field in {"imdb_id", "douban_id"}:
        ids[field] = media.media_id
    elif len(media.media_id) <= 20 and media.media_id.isdecimal():
        ids[field] = int(media.media_id)
    return ids


def check_episode_range(meta: MetaBase) -> None:
    """
    在读取集号列表或间接展开列表的计算属性之前校验季集规模。

    :param meta: 文件或历史记录解析出的元数据
    :raises ValueError: 离散集号或连续季集范围超过节点预算
    """
    if meta.begin_season is not None and meta.end_season is not None:
        if abs(meta.end_season - meta.begin_season) >= MAX_CONTEXT_ITEMS:
            raise ValueError("模板季集区间超过限制")
    # 离散集号不会展开首尾之间的空档，只按实际清单计量。
    if meta._explicit_episodes is not None:
        if len(meta._explicit_episodes) > MAX_CONTEXT_ITEMS:
            raise ValueError("模板离散集号超过限制")
    elif meta.begin_episode is not None and meta.end_episode is not None:
        if abs(meta.end_episode - meta.begin_episode) >= MAX_CONTEXT_ITEMS:
            raise ValueError("模板季集区间超过限制")


class _ProjectionLimit(ValueError):
    """
    单次投影预算已耗尽。仅变量目录允许省略整个根变量，其他数据错误仍需上报。
    """


class _ContextProjection:
    """
    持有单次上下文复制的预算和祖先引用，不跨渲染共享状态。

    :ivar sources: 待展开的来源字段、目标副本及所在模型的上下文深度
    :ivar sources_complete: 来源字段是否全部适配当前节点和文本预算
    :ivar items: 剩余节点数
    :ivar text: 剩余文本字符数
    :ivar active: 当前递归路径中的原对象标识
    :ivar integer_keys: 仅预览记录投影副本中的整数键，渲染结束后转换成 JSON 键
    """

    def __init__(self) -> None:
        """
        初始化独立投影预算。
        """
        self.sources: list[tuple[dict[str, Any], dict[str, Any], int]] = []
        self.sources_complete = True
        self.items = MAX_CONTEXT_ITEMS
        self.text = MAX_TEXT_LENGTH
        self.active: set[int] = set()
        self.integer_keys: list[tuple[dict[Any, Any], int]] | None = None

    def project(self, value: Any, depth: int = 0) -> Any:
        """
        复制已批准的数据类型，并在展开之前检查节点和祖先引用。
        """
        self.items -= 1
        if self.items < 0 or depth > MAX_CONTEXT_DEPTH:
            raise _ProjectionLimit("模板上下文超过节点或深度限制")
        if value is None or type(value) in (bool, float):
            return value
        if type(value) is int:
            if value.bit_length() > MAX_INTEGER_BITS:
                raise ValueError("模板整数超过限制")
            return value
        if type(value) is str:
            self.text -= len(value)
            if self.text < 0:
                raise _ProjectionLimit("模板上下文文本超过限制")
            return value
        if id(value) in self.active:
            raise ValueError("模板上下文包含循环引用")
        self.active.add(id(value))
        try:
            return self._container(value, depth)
        finally:
            self.active.remove(id(value))

    def _container(self, value: Any, depth: int) -> Any:
        """
        仅展开枚举、JSON 容器与已批准业务对象。
        """
        if isinstance(value, str) and isinstance(value, Enum):
            return value.value
        if isinstance(value, Enum):
            return self.project({"name": value.name, "value": value.value}, depth + 1)
        if type(value) in (dict, list, tuple):
            if len(value) > MAX_CONTEXT_ITEMS:
                raise _ProjectionLimit("模板上下文容器超过限制")
            if type(value) is dict:
                return self._mapping(value, depth)
            return [self.project(item, depth + 1) for item in value]
        names = _DISPLAY_FIELDS.get(type(value))
        if names is None:
            raise ValueError("模板上下文对象类型不受支持")
        self._check_properties(value)
        result = {name: self.project(getattr(value, name, None), depth + 1) for name in names}
        if source_fields := _SOURCE_FIELDS.get(type(value)):
            sources = {key: raw for key in source_fields if type(raw := getattr(value, key, None)) is dict and raw}
            if sources:
                self.sources.append((sources, result, depth))
        if type(value) is MediaInfo:
            for name, identifier in media_display_ids(value).items():
                if result[name] is None and identifier is not None:
                    result[name] = self.project(identifier, depth + 1)
        return result

    def add_sources(self) -> None:
        """
        普通字段全部就绪后再填入来源数据，避免大响应挤占业务字段的预算。
        """
        for source, target, depth in self.sources:
            self._source_mapping(source, target, depth)
        self.sources.clear()

    def _source_mapping(self, source: dict[str, Any], target: dict[str, Any], depth: int) -> None:
        """
        优先保留同层字段，再展开子容器。跳过的键也扣减遍历预算，防止大量无效节点放大工作量。

        :param source: 来源数据或模型上的来源字段集合
        :param target: 当前字典的独立副本
        :param depth: 字典在整个上下文中的深度
        """
        if depth >= MAX_CONTEXT_DEPTH:
            return
        children: list[tuple[str, Any]] = []
        for key, value in source.items():
            if self.items < 2:
                self.sources_complete = False
                break
            self.items -= 2
            if type(key) is not str or not _public_source_key(key):
                continue
            if len(key) + (len(value) if type(value) is str else 0) > self.text:
                self.sources_complete = False
                continue
            self.text -= len(key)
            if type(value) in (dict, list, tuple):
                children.append((key, value))
            elif (child := self._source_value(value, depth + 1)) is not _OMIT:
                target[key] = child
        for key, value in children:
            if (child := self._source_value(value, depth + 1)) is not _OMIT:
                target[key] = child

    def _source_value(self, value: Any, depth: int) -> Any:
        """
        只接收可展示的 JSON 数据。循环只跳过当前回边，其他分支可复用相同数据。

        :param value: 已扣减节点预算的来源值
        :param depth: 节点在整个上下文中的深度
        :return: 独立容器、标量或跳过此节点的内部标记
        """
        if value is None or type(value) is bool:
            return value
        if type(value) is str:
            self.text -= len(value)
            return _OMIT if _has_url_credentials(value) else value
        if type(value) is int:
            return value if value.bit_length() <= MAX_INTEGER_BITS else _OMIT
        if type(value) is float:
            return value if isfinite(value) else _OMIT
        if type(value) not in (dict, list, tuple) or id(value) in self.active:
            return _OMIT
        self.active.add(id(value))
        try:
            if type(value) is dict:
                result: dict[str, Any] = {}
                self._source_mapping(value, result, depth)
                return result
            return self._source_list(value, depth)
        finally:
            self.active.remove(id(value))

    def _source_list(self, source: Union[list[Any], tuple[Any, ...]], depth: int) -> list[Any]:
        """
        按顺序展开每项的内容，避免长数组耗尽节点后只留下大量空对象。

        :param source: 来源数组或元组
        :param depth: 数组在整个上下文中的深度
        :return: 预算内可展示的数组项
        """
        if depth >= MAX_CONTEXT_DEPTH:
            return []
        result = []
        for value in source:
            # 超预算时保留数组前缀，不能让后续短值顶替原索引。
            if not self.items or (type(value) is str and len(value) > self.text):
                self.sources_complete = False
                break
            self.items -= 1
            if (child := self._source_value(value, depth + 1)) is not _OMIT:
                result.append(child)
        return result

    def _mapping(self, value: dict[Any, Any], depth: int) -> dict[Any, Any]:
        """
        普通字典由调用方提供展示内容，嵌套私有键不可读，内部业务对象仍按实际类型投影。
        """
        result: dict[Any, Any] = {}
        for key, item in value.items():
            if type(key) not in (str, int):
                raise ValueError("模板字典键类型不受支持")
            if depth and type(key) is str and key.startswith("_"):
                continue
            self.project(key, depth + 1)
            if type(key) is int and self.integer_keys is not None:
                if str(key) in value:
                    raise ValueError("模板字典中的整数键与字符串键在 JSON 中重名")
                self.integer_keys.append((result, key))
            result[key] = self.project(item, depth + 1)
        return result

    @staticmethod
    def _check_properties(value: Any) -> None:
        """
        在读取会展开评分和季集区间的展示属性前限制其规模。
        """
        if type(value) is MediaInfo and value.vote_average and abs(value.vote_average) > MAX_TEXT_LENGTH:
            raise ValueError("模板媒体评分超过限制")
        if isinstance(value, MetaBase):
            check_episode_range(value)


def project_context(context: dict[str, Any]) -> dict[str, Any]:
    """
    复制 JSON 值，按模型类型排除敏感字段，不向模板传递原对象或可调用方法。

    顶层变量不按名称过滤，普通嵌套字典仅移除私有键。媒体来源原文过滤凭据并按剩余预算裁剪。
    返回容器与调用方容器没有共享引用。

    :param context: 本次通知的业务上下文
    :return: 只含独立字典、列表和标量的展示快照
    :raises ValueError: 类型未知、循环引用或上下文超过规模限制
    """
    if type(context) is not dict:
        raise ValueError("模板上下文必须是对象")
    projection = _ContextProjection()
    values = cast(dict[str, Any], projection.project(context))
    projection.add_sources()
    return values


class TemplateSnapshot:
    """
    预览与试发共用的有界变量目录。渲染所需数据不能因目录预算不足而被截断。

    :ivar values: 通过类型和规模检查的独立展示数据
    :ivar _sources_complete: 来源字段是否全部适配目录预算
    :ivar _integer_keys: 渲染后需要转换的整数键及其所在字典
    """

    def __init__(self, context: dict[str, Any], overrides: dict[str, Any]) -> None:
        """
        先校验手填值，超限的普通根变量整项省略，剩余预算用于来源数据。

        :param context: 已合并覆盖值的本次通知上下文
        :param overrides: 用户手填值，超过预算时拒绝整个请求
        """
        self._context = context
        self._overrides = overrides
        self._integer_keys: list[tuple[dict[Any, Any], int]] = []
        projection = _ContextProjection()
        projection.integer_keys = self._integer_keys
        self.values: dict[str, Any] = projection.project(overrides)
        for name, value in context.items():
            if name in overrides:
                continue
            items, text, keys = projection.items, projection.text, len(self._integer_keys)
            sources = len(projection.sources)
            try:
                projection.project(name, 1)
                self.values[name] = projection.project(value, 1)
            except _ProjectionLimit:
                projection.items, projection.text = items, text
                del self._integer_keys[keys:]
                del projection.sources[sources:]
        projection.add_sources()
        self._sources_complete = projection.sources_complete
        self._apply_links(self.values)

    def _apply_links(self, values: dict[str, Any]) -> None:
        """
        只在投影副本同步手填链接，清空时移除原链接，目录省略的对象不补造局部数据。

        :param values: 预览目录或单个模板字段的展示快照
        """
        for name, root, field in (
            ("detail_link", "__mediainfo__", "detail_link"),
            ("torrent_page_url", "__torrentinfo__", "page_url"),
        ):
            if name not in self._overrides or root in self._overrides:
                continue
            if root in self._context and root not in values:
                continue
            obj = values.setdefault(root, {})
            link = self._overrides[name]
            if isinstance(link, str) and link:
                obj[field] = link
            else:
                obj.pop(field, None)

    def for_render(self, required: set[str]) -> dict[str, Any]:
        """
        仅复制当前字段引用的展示容器，避免嵌套修改影响其他字段和响应目录。
        目录裁剪了来源数据或省略了引用的根变量时，按正式通知的单字段预算重新投影。

        :param required: 当前模板实际引用的根变量名
        :return: 可供沙箱读取的独立展示数据
        :raises ValueError: 当前字段所需数据超限或不受支持
        """
        if self._sources_complete and all(name in self.values or name not in self._context for name in required):
            return {name: deepcopy(self.values[name]) for name in required if name in self.values}
        values = project_context({name: value for name, value in self._context.items() if name in required})
        self._apply_links(values)
        return values

    def response_values(self) -> dict[str, Any]:
        """
        完成全部模板渲染后，将快照中的整数季号等转换为 JSON 对象键。

        :return: 可提交给预览响应校验的快照，不再用于渲染
        """
        for mapping, key in self._integer_keys:
            mapping[str(key)] = mapping.pop(key)
        self._integer_keys.clear()
        return self.values
