"""
媒体服务器发现、统一媒体身份匹配与媒体库缓存同步。
"""

import json
import re
import threading
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from pathlib import Path
from typing import Any, NamedTuple, Optional, Protocol, Union

from cachetools import TTLCache, cached

from app.application.configuration import get_configured_system_config
from app.application.service import ServiceBaseHelper
from app.domain.context import MusicInfo
from app.domain.title import media_title_initial
from app.runtime.features import music_enabled
from app.runtime.log import logger
from app.schemas.exception import BusinessRejectedError
from app.schemas.media import normalize_media_source, resolve_media_identity
from app.schemas.mediaserver import (
    LOCAL_MEDIA_SERVER,
    MediaServerBrowseIndex,
    MediaServerBrowseIndexEntry,
    MediaServerField,
    MediaServerQueryOptions,
)
from app.schemas.mediaserver import MediaServerItem as _SchemaMediaServerItem
from app.schemas.mediaserver import MediaServerItemUserState as _SchemaMediaServerItemUserState
from app.schemas.system import MediaServerConf, ServiceInfo
from app.schemas.token import TokenPayload
from app.schemas.types import (
    MUSIC_ENTITY_ALBUM,
    MediaSource,
    ModuleType,
    SystemConfigKey,
)

# 查重只需要来源身份与年份；具体音乐匹配由模块补充专辑完整性证据。
MEDIA_SERVER_EXISTENCE_QUERY = MediaServerQueryOptions(fields=frozenset({
    MediaServerField.IDENTITY, MediaServerField.YEAR,
}))

_BROWSE_INDEX_CACHE: TTLCache[tuple[object, ...], MediaServerBrowseIndex] = TTLCache(maxsize=128, ttl=60)
_BROWSE_INDEX_CONDITION = threading.Condition()
_BROWSE_MUSIC_TYPES = {"music", "音乐", "musicalbum", "audio", "song", "album", "track", "artist"}


class MediaServerBrowseIndexUnavailable(RuntimeError):
    """
    媒体服务器索引快照未能完整生成。
    """


def cached_media_server_browse_index(
    scope: tuple[object, ...],
    load: Callable[[], MediaServerBrowseIndex],
    *,
    refresh: bool = False,
) -> MediaServerBrowseIndex:
    """
    同账号、媒体库及筛选条件的并发索引请求共享一次构建。失败可重新请求。

    :param scope: 包含当前身份和查询条件的不可变缓存键
    :param load: 从当前用户可见条目中读取完整索引的函数
    :param refresh: 丢弃过期位置后重新读取
    :return: 索引快照
    """
    if refresh:
        with _BROWSE_INDEX_CONDITION:
            _BROWSE_INDEX_CACHE.pop(scope, None)
    return _read_browse_index(scope, load)


@cached(_BROWSE_INDEX_CACHE, key=lambda scope, _load: scope, condition=_BROWSE_INDEX_CONDITION)
def _read_browse_index(
    scope: tuple[object, ...],  # pylint: disable=unused-argument
    load: Callable[[], MediaServerBrowseIndex],
) -> MediaServerBrowseIndex:
    """
    使用范围键合并同一索引的并发读，构建失败时不缓存。
    """
    return load()


@dataclass(frozen=True, slots=True)
class MediaServerBrowseName:
    """
    媒体库轻量名称投影。

    :param offset: 上游名称排序列表的零基位置
    :param item_id: 媒体服务器分配的条目标识
    :param title: 条目的原始展示标题
    :param item_type: 上游条目类型，用于应用音乐开关
    :param initial: 来自同代本地索引的首字母，未提供时按原始标题计算
    """

    offset: int
    item_id: str
    title: str
    item_type: str
    initial: Optional[str] = None


def build_media_server_browse_index(
    pages: Iterable[list[MediaServerBrowseName]],
    read_initials: Callable[[list[str]], dict[str, tuple[str, str]]],
) -> MediaServerBrowseIndex:
    """
    按名称排序的原始位置收集各首字母第一次出现的位置。

    :param pages: 保留名称排序及原始位置的媒体服务器分页
    :param read_initials: 读取同步保存的（原始标题、拼音首字母）
    :return: 最多 27 个已命中字母的索引，顺序为 #、A–Z
    """
    entries: dict[str, MediaServerBrowseIndexEntry] = {}
    include_music = music_enabled()
    # 本地查询可能一次交付全部名称。保留原始偏移，为服务器参数预留数据库绑定变量。
    batches = (batch for page in pages for batch in batched(
        (row for row in page if row.item_id and row.title
         and (include_music or row.item_type.casefold() not in _BROWSE_MUSIC_TYPES)), 500,
    ))
    for visible in batches:
        keys = [row.item_id for row in visible if row.initial is None]
        cached = read_initials(keys) if keys else {}
        for row in visible:
            known = cached.get(row.item_id)
            letter = row.initial or (known[1] if known is not None and known[0] == row.title else
                                     media_title_initial(row.title))
            if letter not in entries:
                entries[letter] = MediaServerBrowseIndexEntry(
                    letter=letter, offset=row.offset, item_id=row.item_id,
                )
        if len(entries) == 27:
            break
    return MediaServerBrowseIndex(entries=[entries[letter] for letter in sorted(entries)])


class MediaServerItemUnavailable(BusinessRejectedError):
    """
    当前成员不能访问条目或版本。条目不存在与权限失效使用同一结果，不触发模块故障通知。
    """


class MediaServerQueryError(RuntimeError):
    """
    媒体服务器存在性查询失败，未能确认媒体是否已入库。

    与“未找到”不同：查询失败时调用方不得把目标当作缺失处理。订阅入口遇到
    该异常应跳过本轮，不更新缺集、不触发补下；异常消息携带失败的服务器名
    称与媒体标题，供日志定位。
    """


class MediaServerQueryDeferred(MediaServerQueryError, BusinessRejectedError):
    """
    目录离线或正在建库时暂缓缺集判断。严格调用仍能识别查询未完成，宿主无需发送模块故障通知。
    """


@dataclass(frozen=True, slots=True)
class MediaServerSyncItem:
    """
    媒体库同步写端使用的脱离远端响应与数据库会话的冻结条目。

    :param server: 媒体服务器配置名称，用于隔离不同服务器的本地缓存
    :param library: 所属媒体库标识，未提供时为 None
    :param item_id: 媒体服务器分配的条目标识
    :param item_type: 服务器条目类型，未提供时为 None
    :param title: 条目展示标题，未提供时为 None
    :param original_title: 条目原语种标题，未提供时为 None
    :param year: 条目发行年份，未提供时为 None
    :param media_source: 统一媒体身份的数据来源，未识别时为 None
    :param media_id: 对应来源的原生媒体标识，未识别时为 None
    :param path: 媒体服务器报告的文件或目录路径，未提供时为 None
    :param seasoninfo: 按季冻结的已入库集数，每项包含季号及集数元组
    :param note_json: 条目附加信息的 JSON 文本，无附加信息时为 None
    :param lst_mod_date: 本轮同步时间字符串，用于识别未被更新的陈旧缓存
    :param title_initial: 同步时预先计算的标题首字母
    """

    server: str
    library: Optional[str]
    item_id: str
    item_type: Optional[str]
    title: Optional[str]
    original_title: Optional[str]
    year: Optional[Union[str, int]]
    media_source: Optional[MediaSource]
    media_id: Optional[str]
    path: Optional[str]
    seasoninfo: tuple[tuple[int, tuple[int, ...]], ...]
    note_json: Optional[str]
    lst_mod_date: str
    title_initial: Optional[str] = None

    @classmethod
    def from_item(
        cls,
        item: _SchemaMediaServerItem,
        *,
        item_type: Optional[str],
        seasoninfo: Mapping[int, Optional[list[int]]],
        sync_time: str,
        server: Optional[str] = None,
    ) -> "MediaServerSyncItem":
        """
        冻结远端媒体条目和本轮剧集快照，供短事务持久化。

        :param server: 媒体服务器配置名称；模块条目只携带 emby/jellyfin 等类型名，
            陈旧清理、排除清理与存在性检查均按配置名称隔离缓存，同步写入必须使用同一键。
        """
        return cls(
            server=str(server or item.server or ""),
            library=str(item.library) if item.library is not None else None,
            item_id=str(item.item_id or ""),
            item_type=item_type,
            title=item.title,
            original_title=item.original_title,
            year=item.year,
            media_source=item.media_source,
            media_id=item.media_id,
            path=item.path,
            seasoninfo=tuple(
                (season, tuple(episodes or ()))
                for season, episodes in seasoninfo.items()
            ),
            note_json=(
                json.dumps(item.note, ensure_ascii=False)
                if item.note is not None
                else None
            ),
            lst_mod_date=sync_time,
            title_initial=media_title_initial(item.title) if item.title else None,
        )


@dataclass(frozen=True, slots=True)
class MediaServerItemRef:
    """
    本地媒体库缓存命中的条目及其所属服务器。

    条目标识只在所属服务器内唯一，多台服务器之间可能重号，因此两者必须取自同一条缓存记录。

    :param server: 媒体服务器配置名称；旧缓存缺少服务器名称时为空字符串
    :param item_id: 该服务器分配的条目标识
    """

    server: str
    item_id: str


# 顶层列表只需按（分库、整剧、季）汇总有权访问的分集编号，播放视图仍读取完整详情。
type LocalPageEpisodes = dict[tuple[str, str, str], list[str]]


@dataclass(frozen=True, slots=True)
class LocalPageQuery:
    """
    只由已授权且未分级的目录构造的分页请求，不将账号、文件名和路径交给 SQL。

    :param revisions: 已授权分库编号及其目录指纹
    :param item_types: 已归一化的媒体类型集合
    :param keyword: 已转为小写的标题片段
    :param year: 可选年份
    :param sort: 受支持的排序键
    :param descending: 是否倒序
    :param offset: 起始位置
    :param limit: 单次请求的最大条目数
    :param receive: 本次请求接收同代的电影页卡片，支持季集还原的调用方也可接收混合页
    :param merged: 允许按当前分库顺序合并同编号作品
    :param member_library: 合并时要求作品属于选中的分库，展示字段仍按全部已授权来源归并
    :param receive_names: 请求每个首字母的首个名称及原始位置，缺少同代索引时回退
    :param include_music: 名称索引是否显示音乐作品，隐藏时仍保留原分页位置
    :param include_series: 接收当页整剧和关联季集，未启用时非电影页仍走分块恢复
    :param receive_episodes: 仅返回作品卡片时分开接收同代分集编号，省去单集详情和路径
    """

    revisions: dict[str, str]
    item_types: set[str]
    keyword: str
    year: Optional[str]
    sort: str
    descending: bool
    offset: int
    limit: int
    receive: Optional[Callable[[list[tuple[str, bytes]]], None]] = None
    merged: bool = False
    member_library: Optional[str] = None
    receive_names: Optional[Callable[[list[MediaServerBrowseName]], None]] = None
    include_music: bool = False
    include_series: bool = False
    receive_episodes: Optional[Callable[[LocalPageEpisodes], None]] = None


@dataclass(frozen=True, slots=True)
class LocalCandidateQuery:
    """
    已授权的发现或查重候选查询。

    :param revisions: 当前请求可见的分库及其目录指纹
    :param ids: 发现卡片的原生编号与已缓存跨源映射编号
    :param titles: 允许标题回退的名称
    :param include_episodes: 严格查重同时读取命中作品的实际分集
    """

    revisions: dict[str, str]
    ids: set[str]
    titles: set[str]
    include_episodes: bool = False


class LocalEntryRow(NamedTuple):
    """
    单条已冻结的逻辑条目。事务只为当前 SQL 批次展开参数字典。
    """

    # 分库、条目、顶层作品和直接父项的稳定编号。
    library: str
    item_id: str
    work_id: str
    parent_id: str
    # 条目类型和经核验的媒体来源身份。
    kind: str
    provider: str
    provider_id: str
    # 规范化标题、原始标题及顶层首字母。
    title: str
    original: str
    initial: str
    # 年份、首播日期、评分和纳秒级更新时间。
    year: str
    premiere: str
    rating: float
    modified: int
    # 成员状态填充前的展示详情及各版本定位。
    detail: bytes


class LocalVersionRow(NamedTuple):
    """
    单条已冻结的物理文件记录，保存相对路径和版本分级证据。
    """

    # 所属分库、目录、文件版本、可播放叶子及顶层作品的稳定编号。
    library: str
    directory_id: str
    version_id: str
    item_id: str
    work_id: str
    # 相对于分库根的路径及纳秒级更新时间。
    relative_path: str
    modified: int
    # 已核验的分级以及同名描述文件修订凭据，缺失时为空。
    classification: str
    nfo_stamp: tuple[int, ...]


@dataclass(slots=True)
class LocalIndexBatch:
    """
    仅在后台校准期间传递的单库关系快照。媒体目录读写均在传入写事务之前完成。

    :param library: 当前已复核的分库
    :param scope_key: 存储和配置的联合摘要
    :param fingerprint: 与兼容投影一致的内容指纹
    :param manifest: 恢复时用于核对条目数量与目录状态的摘要
    :param directories: 目录编号到原始清单及卡片
    :param entries: 按库归并的作品及子项
    :param versions: 各物理文件的来源、分类和路径
    :param base_fingerprint: 局部批次所用的原分库指纹，完整快照时为空
    :param removed_directories: 仅在局部批次中显式确认已删除的目录编号
    :param works: 局部批次需重新聚合的顶层作品编号
    :param directory_rows: 子进程提交时按需顺序读取目录原始行，directories 只携带摘要
    """

    library: str
    scope_key: str
    fingerprint: str
    manifest: dict[str, Any]
    directories: dict[str, dict[str, Any]]
    entries: Iterable[LocalEntryRow]
    versions: Iterable[LocalVersionRow]
    base_fingerprint: str | None = None
    removed_directories: frozenset[str] = frozenset()
    works: frozenset[str] = frozenset()
    directory_rows: Iterable[dict[str, Any]] | None = None


class MediaServerRepository(Protocol):
    """
    Chain 查询与同步媒体服务器本地缓存所需的最小持久化端口。
    """

    def get_item_id(
        self,
        *,
        server: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[Union[str, int]] = None,
        mtype: Optional[str] = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        season: Optional[int] = None,
    ) -> Optional[str]:
        """
        返回匹配条目的服务器 item_id，未命中时返回 None。

        :param server: 媒体服务器配置名称，None 表示不限定服务器
        :param title: 匹配的媒体标题，也用于来源身份未命中时的跨来源回退
        :param year: 媒体发行年份，None 表示未提供年份条件
        :param mtype: 媒体条目类型，None 表示不限定类型
        :param media_source: 统一媒体身份的数据来源，需与 media_id 配合使用
        :param media_id: 对应来源的原生媒体标识，缺少完整身份时按标题查询
        :param season: 要求本地缓存包含的季号，None 表示不限定季
        :return: 命中条目的服务器原生标识；不存在、来源匹配歧义或所需季不存在时为 None
        """
        ...

    def upsert(self, item: MediaServerSyncItem) -> bool:
        """
        在短事务中新增或更新一个冻结媒体条目。

        :param item: 本轮同步得到的冻结媒体条目，服务器名称与条目标识共同定位记录
        :return: 新增记录时为 True；更新既有记录或缺少服务器、条目标识时为 False
        """
        ...

    def local_page(self, query: LocalPageQuery) -> Optional[tuple[list[str], int]]:
        """
        仅从与已授权目录同一代的缓存中读取当前页。

        :param query: 已校验的分库、筛选与排序条件
        :return: 有序条目标识及总数，快照尚未发布时返回 None
        """
        ...

    def local_snapshot(self, library: str, scope_key: str) -> Optional[LocalIndexBatch]:
        """
        按当前根目录和配置身份恢复同一代的原始目录及卡片，缺失或跨代时返回空值。
        """
        ...

    def local_candidates(self, query: LocalCandidateQuery) -> Optional[dict[str, list[bytes]]]:
        """
        一次读取指定分库及目录代中的匹配作品和直接季子项。

        :param query: 已授权的分库回执及待查候选
        :return: 各库命中的卡片。回执过期或旧库还未回填时返回 None
        """
        ...

    def local_generations(self) -> dict[str, str]:
        """
        取得本次扫描的起始代号，提交前在事务中重新核验。
        """
        ...

    def local_revisions(self, expected: dict[str, str]) -> dict[str, str]:
        """
        仅返回关系索引与兼容投影均已发布且提交代未改变的目录指纹。

        :param expected: 扫描开始前已读取的提交代号
        :return: 可以复用的分库到内容指纹的映射
        """
        ...

    def replace_local(self, items: Iterable[MediaServerSyncItem], libraries: Optional[set[str]],
                      revisions: dict[str, str], *, batches: Optional[list[LocalIndexBatch]] = None,
                      expected: Optional[dict[str, str]] = None, incremental: bool = False,
                      before_commit: Callable[[], None] | None = None) -> tuple[int, int]:
        """
        原子发布一次完整的本地目录快照，失败回滚且不修改外部缓存。

        :param items: 按作品去重的本地同步条目
        :param libraries: 指定分库及同组合并库，None 表示完整配置
        :param revisions: 已确认目录的版本摘要
        :param batches: 与投影共同发布的分库快照
        :param expected: 启动扫描前的代号，已被其他写者替换时拒绝发布
        :param incremental: 允许使用同代关系计算兼容投影的受影响作品范围
        :param before_commit: 当前事务提交前最后一次检查任务是否仍可发布
        :return: 有变化及过期删除的条目数
        """
        ...

    def get_browse_initials(self, server: str, item_ids: list[str]) -> dict[str, tuple[str, str]]:
        """
        批量读取本地同步生成的片名索引缓存。

        :param server: 媒体服务器配置名称
        :param item_ids: 上游已授权返回的条目标识
        :return: 条目标识到（原始标题、首字母）的映射
        """
        ...

    def delete_item(self, *, server: str, item_id: str) -> int:
        """
        删除指定服务器中单个已删除媒体条目的本地缓存记录。

        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 删除的本地缓存记录数
        """
        ...

    def delete_stale(self, *, server: str, sync_time: str) -> int:
        """
        删除指定服务器本轮同步未更新的本地条目。

        :param server: 需要清理的媒体服务器配置名称
        :param sync_time: 本轮成功写入条目统一使用的同步时间字符串
        :return: 被删除的陈旧缓存记录数
        """
        ...

    def delete_excluded_servers(self, servers: list[str]) -> int:
        """
        删除已停用或已移除服务器的本地条目。

        :param servers: 仍启用的服务器配置名称；空列表表示清空全部服务器缓存
        :return: 被删除的缓存记录数
        """
        ...


class AsyncMediaServerQueryRepository(Protocol):
    """
    媒体服务器本地条目查询所需的异步持久化端口。
    """

    async def async_get_item_id(
        self,
        *,
        server: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[Union[str, int]] = None,
        mtype: Optional[str] = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        season: Optional[int] = None,
    ) -> Optional[str]:
        """
        按标题或统一媒体身份返回已同步条目的标量 ID。

        :param server: 媒体服务器配置名称，None 表示不限定服务器
        :param title: 匹配的媒体标题，也用于来源身份未命中时的跨来源回退
        :param year: 媒体发行年份，None 表示未提供年份条件
        :param mtype: 媒体条目类型，None 表示不限定类型
        :param media_source: 统一媒体身份的数据来源，需与 media_id 配合使用
        :param media_id: 对应来源的原生媒体标识，缺少完整身份时按标题查询
        :param season: 要求本地缓存包含的季号，None 表示不限定季
        :return: 命中条目的服务器原生标识；不存在、来源匹配歧义或所需季不存在时为 None
        """
        ...

    async def async_get_item_ref(
        self,
        *,
        title: Optional[str] = None,
        year: Optional[Union[str, int]] = None,
        mtype: Optional[str] = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        season: Optional[int] = None,
        servers: Optional[Collection[str]] = None,
    ) -> Optional[tuple[str, str]]:
        """
        按与 async_get_item_id 相同的匹配规则，返回命中记录的服务器名称与条目标识。

        :param title: 匹配的媒体标题，也用于来源身份未命中时的跨来源回退
        :param year: 媒体发行年份，None 表示未提供年份条件
        :param mtype: 媒体条目类型，None 表示不限定类型
        :param media_source: 统一媒体身份的数据来源，需与 media_id 配合使用
        :param media_id: 对应来源的原生媒体标识，缺少完整身份时按标题查询
        :param season: 要求本地缓存包含的季号，None 表示不限定季
        :param servers: 允许命中的外部媒体服务器名称集合；None 表示不额外限定服务器集合
        :return: 同一条记录的（服务器配置名称, 条目标识），服务器名称缺失时为空字符串；
            不存在、来源匹配歧义或所需季不存在时为 None
        """
        ...


class MediaServerQueryService:
    """
    封装媒体服务器本地存在性标量查询。
    """

    def __init__(self, repository: AsyncMediaServerQueryRepository):
        """
        使用显式媒体服务器查询端口初始化服务。
        """
        self._repository = repository
        self._item_cache: dict[tuple[object, ...], Optional[MediaServerItemRef]] = {}

    async def find_item_id(
            self,
            *,
            server: Optional[str] = None,
            title: Optional[str] = None,
            year: Optional[Union[str, int]] = None,
            mtype: Optional[str] = None,
            media_source: Optional[MediaSource] = None,
            media_id: Optional[str] = None,
            season: Optional[int] = None,
    ) -> Optional[str]:
        """
        返回匹配条目的服务器 item_id，未命中时返回 None。
        """
        if server is None:
            return await self._repository.async_get_item_id(
                title=title,
                year=year,
                mtype=mtype,
                media_source=media_source,
                media_id=media_id,
                season=season,
            )
        return await self._repository.async_get_item_id(
            server=server,
            title=title,
            year=year,
            mtype=mtype,
            media_source=media_source,
            media_id=media_id,
            season=season,
        )

    async def find_item(
            self,
            *,
            title: Optional[str] = None,
            year: Optional[Union[str, int]] = None,
            mtype: Optional[str] = None,
            media_source: Optional[MediaSource] = None,
            media_id: Optional[str] = None,
            season: Optional[int] = None,
            servers: Optional[Collection[str]] = None,
    ) -> Optional[MediaServerItemRef]:
        """
        返回匹配条目及其所属服务器，匹配规则与 find_item_id 不限定服务器时相同。

        :param title: 匹配的媒体标题，也用于来源身份未命中时的跨来源回退
        :param year: 媒体发行年份，None 表示未提供年份条件
        :param mtype: 媒体条目类型，None 表示不限定类型
        :param media_source: 统一媒体身份的数据来源，需与 media_id 配合使用
        :param media_id: 对应来源的原生媒体标识，缺少完整身份时按标题查询
        :param season: 要求本地缓存包含的季号，None 表示不限定季
        :param servers: 允许命中的外部媒体服务器名称集合；传入空集合时直接未命中
        :return: 取自同一条缓存记录的服务器名称与条目标识；未命中时为 None
        """
        servers_key = tuple(sorted(servers)) if servers is not None else None
        cache_key = (title, str(year) if year is not None else None, mtype, media_source, media_id, season, servers_key)
        if cache_key in self._item_cache:
            return self._item_cache[cache_key]
        if servers is not None and not servers:
            self._item_cache[cache_key] = None
            return None
        query_kwargs: dict[str, Any] = {
            "title": title,
            "year": year,
            "mtype": mtype,
            "media_source": media_source,
            "media_id": media_id,
            "season": season,
        }
        if servers is not None:
            query_kwargs["servers"] = servers
        found = await self._repository.async_get_item_ref(**query_kwargs)
        if found is None:
            self._item_cache[cache_key] = None
            return None
        server, item_id = found
        result = MediaServerItemRef(server=server, item_id=item_id)
        self._item_cache[cache_key] = result
        return result


class MediaServerIdentityHelper:
    """
    将媒体服务器专有 ProviderIds 适配为统一媒体身份。
    """

    _provider_keys = (
        (MediaSource.TMDB, ("Tmdb", "TMDB", "tmdb", "tmdb_id")),
        (MediaSource.Douban, ("Douban", "douban", "douban_id")),
        (MediaSource.Bangumi, ("Bangumi", "bangumi", "bangumi_id")),
        (MediaSource.AniList, ("AniList", "Anilist", "anilist", "anilist_id")),
        (MediaSource.IMDb, ("Imdb", "IMDb", "imdb", "imdb_id")),
        (MediaSource.TVDB, ("Tvdb", "TVDB", "tvdb", "tvdb_id")),
        (MediaSource.MusicBrainz, ("MusicBrainz", "musicbrainz", "musicbrainz_id")),
    )

    @classmethod
    def from_provider_ids(
        cls,
        provider_ids: Optional[Mapping[str, Any]],
    ) -> tuple[Optional[MediaSource], Optional[str]]:
        """
        按来源和别名的优先级选择首个有效身份，跳过媒体服务器用作占位符的零值和空值。

        :param provider_ids: 媒体服务器返回的来源标识映射
        :return: 规范来源与原生 ID，没有有效标识时两者均为 None
        """
        if not isinstance(provider_ids, Mapping):
            return None, None
        for media_source, keys in cls._provider_keys:
            for key in keys:
                value = provider_ids.get(key)
                if value is None:
                    continue
                source, media_id = resolve_media_identity(media_source=media_source, media_id=value)
                if media_id is not None:
                    return source, media_id
        return None, None

    @staticmethod
    def are_compatible(
        left_source: Optional[MediaSource | str],
        left_id: Optional[str],
        right_source: Optional[MediaSource | str],
        right_id: Optional[str],
    ) -> bool:
        """
        判断两组身份是否没有可证实的同来源 ID 冲突。
        """
        left_source, left_id = resolve_media_identity(
            media_source=left_source,
            media_id=left_id,
        )
        right_source, right_id = resolve_media_identity(
            media_source=right_source,
            media_id=right_id,
        )
        if not left_source or not right_source:
            return True
        if normalize_media_source(left_source) != normalize_media_source(right_source):
            return True
        return left_id == right_id

    @classmethod
    def is_compatible(
        cls,
        item: _SchemaMediaServerItem,
        media_source: Optional[MediaSource | str],
        media_id: Optional[str],
    ) -> bool:
        """
        判断目标与媒体库条目是否无明确身份冲突。
        """
        item_source, item_id = resolve_media_identity(media=item)
        return cls.are_compatible(item_source, item_id, media_source, media_id)


class MusicMediaServerHelper:
    """
    统一音乐媒体库条目的字段转换、精确匹配和整专完整性判断。
    """

    _name_pattern = re.compile(r"[\W_]+", re.UNICODE)

    @classmethod
    def normalize_name(cls, value: object) -> str:
        """
        将来源字段转成文本后忽略大小写、空白和标点，用于精确比较。
        """
        return cls._name_pattern.sub("", str(value or "").casefold())

    @classmethod
    def same_name(cls, left: object, right: object) -> bool:
        """
        判断两个非空音乐名称在规范化后是否完全一致。
        """
        normalized_left = cls.normalize_name(left)
        normalized_right = cls.normalize_name(right)
        return bool(normalized_left) and normalized_left == normalized_right

    @staticmethod
    def _first_value(data: Mapping[str, Any], *keys: str) -> Any:
        """
        按候选键顺序返回第一个非空字段，兼容不同媒体服务器命名。
        """
        for key in keys:
            value = data.get(key)
            if value not in (None, "", []):
                return value
        return None

    @classmethod
    def _extract_names(cls, value: Any) -> list[str]:
        """
        从字符串、对象列表或名称列表中提取非空名称。
        """
        if isinstance(value, str):
            return [value] if value.strip() else []
        if isinstance(value, Mapping):
            name = cls._first_value(value, "Name", "name", "Title", "title")
            return [str(name)] if name and str(name).strip() else []
        if not isinstance(value, Iterable) or isinstance(value, bytes):
            return []
        names: list[str] = []
        for item in value:
            if isinstance(item, Mapping):
                name = cls._first_value(item, "Name", "name", "Title", "title")
            else:
                name = item
            if name and str(name).strip():
                names.append(str(name))
        return names

    @classmethod
    def build_note(cls, item: Mapping[str, Any]) -> dict[str, Any]:
        """
        把 Emby 系和 NAS 搜索结果中的音乐字段转换为统一备注结构。
        """
        artists = cls._extract_names(
            cls._first_value(item, "Artists", "artists", "ArtistItems", "artist_items")
        )
        album_artists = cls._extract_names(
            cls._first_value(item, "AlbumArtists", "album_artists")
        )
        artist = cls._first_value(
            item,
            "AlbumArtist",
            "album_artist",
            "Artist",
            "artist",
            "artist_name",
            "singer",
        )
        explicit_artists = cls._extract_names(artist)
        if explicit_artists:
            artist = explicit_artists[0]
        if not artist:
            artist = next(iter(album_artists or artists), None)

        item_type = cls.normalize_name(
            cls._first_value(item, "Type", "type", "item_type")
        )
        album = cls._first_value(item, "Album", "album", "album_name")
        if not album and item_type in {"musicalbum", "album"}:
            album = cls._first_value(item, "Name", "name", "Title", "title")

        song_count = cls._first_value(
            item,
            "ChildCount",
            "child_count",
            "SongCount",
            "songCount",
            "song_count",
            "TrackCount",
            "trackCount",
            "track_count",
            "LeafCount",
            "leafCount",
        )
        return {
            "artist": str(artist) if artist is not None else None,
            "artists": artists or album_artists,
            "album": str(album) if album is not None else None,
            "song_count": song_count,
        }

    @staticmethod
    def search_params(mediainfo: MusicInfo) -> dict[str, Optional[str]]:
        """
        按单曲或专辑实体构造媒体服务器音乐搜索参数。
        """
        is_album = getattr(mediainfo, "music_type", None) == MUSIC_ENTITY_ALBUM
        artists = getattr(mediainfo, "artists", None) or []
        artist = (
            getattr(mediainfo, "album_artist", None)
            or next(iter(artists), None)
            or getattr(mediainfo, "artist", None)
        )
        title = getattr(mediainfo, "title", None)
        album = getattr(mediainfo, "album", None) or title
        return {
            "title": None if is_album else title,
            "artist": artist,
            "album": album if is_album else None,
        }

    @classmethod
    def item_matches(
        cls,
        mediainfo: MusicInfo,
        item: _SchemaMediaServerItem,
    ) -> bool:
        """
        校验媒体库条目是否精确对应单曲，或完整覆盖目标专辑。
        """
        note = item.note if isinstance(item.note, Mapping) else {}
        is_album = getattr(mediainfo, "music_type", None) == MUSIC_ENTITY_ALBUM
        target_title = getattr(mediainfo, "title", None)
        actual_title: object = item.title
        if is_album:
            target_title = getattr(mediainfo, "album", None) or target_title
            actual_title = note.get("album") or actual_title
        if not cls.same_name(actual_title, target_title):
            return False

        target_artists = [
            getattr(mediainfo, "artist", None),
            getattr(mediainfo, "album_artist", None),
            *(getattr(mediainfo, "artists", None) or []),
        ]
        target_artists = [artist for artist in target_artists if artist]
        actual_artists = [note.get("artist"), *cls._extract_names(note.get("artists"))]
        actual_artists = [artist for artist in actual_artists if artist]
        if target_artists and not any(
            cls.same_name(actual, target)
            for actual in actual_artists
            for target in target_artists
        ):
            return False

        if not is_album:
            target_album = getattr(mediainfo, "album", None)
            actual_album = note.get("album")
            if target_album and actual_album and not cls.same_name(actual_album, target_album):
                return False
            return True
        try:
            expected_tracks = int(getattr(mediainfo, "total_tracks", None) or 0)
            song_count = note.get("song_count") or 0
            if isinstance(song_count, (dict, list)):
                return False
            actual_tracks = int(song_count)
        except (TypeError, ValueError):
            return False
        return expected_tracks > 0 and actual_tracks >= expected_tracks

    @classmethod
    def find_match(
        cls,
        mediainfo: MusicInfo,
        items: Optional[Iterable[_SchemaMediaServerItem]],
    ) -> Optional[_SchemaMediaServerItem]:
        """
        返回首个满足单曲精确匹配或整专完整性要求的媒体库条目。
        """
        return next(
            (item for item in items or [] if item and cls.item_matches(mediainfo, item)),
            None,
        )


def format_emby_family_item(
    item: Mapping[str, Any],
    *,
    server: str,
    include_server_id: bool = False,
) -> Optional[_SchemaMediaServerItem]:
    """
    把 Emby 系服务条目转换为统一媒体服务器模型，并保留各服务既有字段差异。
    """
    try:
        user_data = item.get("UserData") or {}
        if not user_data:
            user_state = None
        else:
            playback_position_ticks = user_data.get("PlaybackPositionTicks")
            resume = playback_position_ticks and playback_position_ticks > 0
            last_played_date = user_data.get("LastPlayedDate")
            user_state = _SchemaMediaServerItemUserState(
                played=user_data.get("Played"),
                resume=resume,
                last_played_date=datetime.fromisoformat(last_played_date).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ) if last_played_date else None,
                play_count=user_data.get("PlayCount"),
                percentage=user_data.get("PlayedPercentage"),
            )
        media_source, media_id = MediaServerIdentityHelper.from_provider_ids(
            item.get("ProviderIds")
        )
        fields = {
            "server": server,
            "library": item.get("ParentId"),
            "item_id": item.get("Id"),
            "item_type": item.get("Type"),
            "title": item.get("Name"),
            "original_title": item.get("OriginalTitle"),
            "year": item.get("ProductionYear"),
            "media_source": media_source,
            "media_id": media_id,
            "path": item.get("Path"),
            "note": MusicMediaServerHelper.build_note(item)
            if item.get("Type") in {"MusicAlbum", "Audio"} else None,
            "user_state": user_state,
        }
        if include_server_id:
            fields["server_id"] = item.get("ServerId")
        return _SchemaMediaServerItem.model_validate(fields)
    except Exception as error:
        logger.error(error)
        return None


# 旧调用保留本地绝对路径，远端变更同时携带不可变的存储实例编号。
LibraryChangePath = Path | tuple[str, Path]


def library_change_path(storage: str | None, path: Path) -> LibraryChangePath:
    """文件操作回执没有存储时兼容旧版的本机路径，绝不从用户文件名猜测存储。"""
    return path if not storage or storage == "local" else (storage, path)


def changed_storage_paths(paths: Iterable[LibraryChangePath], storage: str) -> frozenset[Path]:
    """按精确实例分离同名路径，避免另一个账号发生写入时唤起本库扫描。"""
    if storage == "local":
        return frozenset(entry for entry in paths if isinstance(entry, Path))
    return frozenset(entry[1] for entry in paths if isinstance(entry, tuple) and entry[0] == storage)


@dataclass(slots=True)
class MediaLibraryScope:
    """
    一次业务调用的本地目录身份，离开作用域立即失效，不能被异步子任务长期复用。

    :param member: 仅保留本机账号编号、观看记录使用的用户名与管理员标记，不保存令牌和远端凭据
    :param background: 显式后台同步或自动查重任务
    :param library_id: 后台指定的单个目录，其合并组必须一起刷新
    :param refresh: 发布快照前同步复查目录，查重请求复用稳定快照
    :param recheck_metadata: 手动校准时重新读取时间与大小相同的元数据
    :param incremental: 周期任务只比较目录和文件属性，不强制重列未变化的目录
    :param changed_paths: 触发变更的路径，只用于增量校准，不能扩展授权目录
    :param progress: 后台任务专用的目录及描述文件进度回调
    :param catalog: 本次操作内惰性创建的只读提供方，避免按集重复扫描
    :param active: 创建者是否仍在作用域内
    :param page_reader: 由宿主注入的分页查询，不能由外部调用指定
    """

    member: Optional[TokenPayload]
    background: bool
    library_id: Optional[str] = None
    refresh: bool = False
    changed_paths: frozenset[LibraryChangePath] = frozenset()
    catalog: Any = None
    active: bool = True
    page_reader: Callable[[LocalPageQuery], tuple[list[str], int] | None] | None = None
    progress: Optional[Callable[..., None]] = None
    recheck_metadata: bool = False
    incremental: bool = False


_LIBRARY_SCOPE: ContextVar[Optional[MediaLibraryScope]] = ContextVar("media_library_scope", default=None)


def current_library_scope() -> Optional[MediaLibraryScope]:
    """
    只返回仍有效的身份。普通插件枚举、缺少登录主体的调用均不获得后台权限。
    """
    scope = _LIBRARY_SCOPE.get()
    return scope if scope and scope.active else None


@contextmanager
def media_library_scope(*, member: Optional[TokenPayload] = None, background: bool = False,
                        library_id: Optional[str] = None, refresh: bool = False,
                        recheck_metadata: bool = False, incremental: bool = False,
                        changed_paths: frozenset[LibraryChangePath] = frozenset(),
                        page_reader: Callable[[LocalPageQuery], tuple[list[str], int] | None] | None = None,
                        ) -> Iterator[None]:
    """
    绑定一个成员请求或后台任务。成员调用内嵌的查重任务沿用原权限，禁止自动提权。

    :param member: 宿主已校验的本机成员
    :param background: 由宿主显式声明的全库任务，传入成员时无效
    :param library_id: 后台单库刷新范围
    :param refresh: 本次是否发布新的目录快照
    :param recheck_metadata: 仅后台校准任务可请求强制重读元数据
    :param incremental: 定时检查允许复用有效目录清单，手动校准仍可要求完整核对
    :param changed_paths: 需要强制重读文件属性的变更提示
    :param page_reader: 成员分页时注入的索引查询端口
    :yields: 作用域内标准媒体模块可使用的身份
    """
    # 上下文被异步复制后，即便原作用域已失效也不能自动提升为后台身份。
    if background and member is None and _LIBRARY_SCOPE.get() is not None:
        yield
        return
    identity = TokenPayload(
        sub=getattr(member, "sub", None), username=getattr(member, "username", None),
        super_user=getattr(member, "super_user", False) is True,
    ) if member is not None else None
    scope = MediaLibraryScope(identity, background and member is None, library_id, refresh, changed_paths)
    scope.recheck_metadata = scope.background and refresh and recheck_metadata
    scope.incremental = scope.background and refresh and incremental
    scope.page_reader = page_reader if identity else None
    token = _LIBRARY_SCOPE.set(scope)
    try:
        yield
    finally:
        scope.active = False
        scope.catalog = None
        scope.page_reader = None
        _LIBRARY_SCOPE.reset(token)


class MediaServerHelper(ServiceBaseHelper[MediaServerConf]):
    """
    管理媒体服务器配置，并按类型发现已启用的服务实例。
    """

    def __init__(self) -> None:
        """
        绑定媒体服务器配置键、配置模型和模块类型。
        """
        super().__init__(
            config_key=SystemConfigKey.MediaServers,
            conf_type=MediaServerConf,
            module_type=ModuleType.MediaServer,
        )

    def builtin_configs(self) -> Iterator[MediaServerConf]:
        """
        在有效身份内枚举宿主管理的媒体库，无需读取外部服务或账号配置。
        """
        if current_library_scope() is None:
            return
        for module in self.running_modules():
            provider = getattr(module, "builtin_media_config", None)
            if callable(provider) and isinstance(conf := provider(), MediaServerConf) and conf.name:
                yield conf

    def restrict_file_lookup(self) -> bool:
        """
        已配置本地媒体库的普通成员只能使用授权投影，禁止文件管理查重或路径列表绕过分级。
        """
        scope = current_library_scope()
        if not scope or scope.background or (scope.member and scope.member.super_user and scope.member.sub):
            return False
        if scope.catalog is None:
            next(self.builtin_configs(), None)
        return bool(scope.catalog and scope.catalog.configured)

    def get_configs(self, include_disabled: bool = False) -> dict[str, MediaServerConf]:
        """
        有明确身份时合并内建库。远端账号绑定和配置编辑不读取虚拟配置。
        """
        configs = super().get_configs(include_disabled)
        # 禁用、裁剪或撤权后，不能让同名外部配置接替内建库。
        configs.pop(LOCAL_MEDIA_SERVER, None)
        for conf in self.builtin_configs():
            if conf.name and (conf.enabled or include_disabled):
                configs[conf.name] = conf
        return configs

    def is_media_server(
        self,
        service_type: Optional[str] = None,
        service: Optional[ServiceInfo] = None,
        name: Optional[str] = None,
    ) -> bool:
        """
        判断给定服务或服务名称是否属于指定媒体服务器类型。
        """
        service = service or self.get_service(name=name)
        return bool(service and service.type == service_type)


def get_builtin_media_config() -> Optional[MediaServerConf]:
    """
    在任务作用域内读取内置媒体服务，避免为单库刷新访问任何外部服务实例。
    """
    return next(MediaServerHelper().builtin_configs(), None)


def member_library_restricted() -> bool:
    """
    判断当前目录请求是否必须使用已授权条目，禁止回退到独立文件扫描。
    """
    return MediaServerHelper().restrict_file_lookup()


def get_mediaserver_configs(
    include_disabled: bool = False,
) -> list[MediaServerConf]:
    """
    返回媒体服务器配置列表，并按调用方需要决定是否包含禁用项。
    """
    return list(
        MediaServerHelper().get_configs(include_disabled=include_disabled).values()
    )


def get_enabled_external_mediaservers() -> Optional[frozenset[str]]:
    """
    返回当前已启用的外部媒体服务器名称集合，用于过滤已禁用或已移除服务器的缓存行。

    仅当宿主已显式配置 ``MediaServers``（含全部禁用或清空后的空列表）时返回集合约束；
    未装配服务配置且未写入该键的隔离单元测试返回 ``None``，保持存量查询兼容。

    :return: 已启用外部服务器名称集合；未配置外部服务器列表时返回 None
    """
    try:
        configured = get_mediaserver_configs(include_disabled=True)
    except RuntimeError:
        configured = []
    if configured:
        return frozenset(
            conf.name
            for conf in configured
            if conf.enabled and conf.name and conf.name != LOCAL_MEDIA_SERVER
        )
    try:
        config = get_configured_system_config()
        raw = config.get(SystemConfigKey.MediaServers)
    except RuntimeError:
        return None
    if isinstance(raw, list):
        return frozenset(
            str(item["name"])
            for item in raw
            if isinstance(item, dict)
            and item.get("enabled")
            and item.get("name")
            and str(item["name"]) != LOCAL_MEDIA_SERVER
        )
    if raw is None:
        all_getter = getattr(config, "all", None)
        if callable(all_getter):
            try:
                all_values = all_getter()
            except RuntimeError:
                all_values = None
            if isinstance(all_values, dict) and SystemConfigKey.MediaServers.value in all_values:
                # 历史版本将清空后的 MediaServers 落盘为 None；键已存在即代表所有外部服务器已清空
                return frozenset()
    return None
