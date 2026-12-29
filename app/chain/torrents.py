"""
站点种子刷新、预识别缓存和订阅候选准备。
"""

import hashlib
import pickle
import threading
import time
import zlib
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any, Callable, Dict, List, NamedTuple, Optional, Union, cast

from app.application.configuration import (
    get_chain_runtime_config_snapshot,
    get_configured_system_config,
)
from app.application.rss import (
    RssHelper,
    RssLinkResult,
    ensure_site_rss,
    extract_rss_torrent_metadata,
)
from app.application.site.access import site_resource_access_allowed
from app.application.site.observation import SiteSearchObservation, capture_site_search_observation
from app.application.site.protocol import site_domain, torrent_resource_identity

# 站点资源包在启动时加载，静态检查环境可能无法解析其实现。
from app.application.site.sites import SitesHelper  # pylint: disable=import-error,no-name-in-module
from app.application.site.throttle import site_request_cooldown
from app.application.subscription.candidates import CacheCandidateIndex, CandidateIndex
from app.application.subscription.contract import SubscriptionSnapshot
from app.application.subscription.refresh import RefreshPolicy
from app.application.torrent.download import TorrentHelper
from app.chain.base import ChainBase
from app.chain.media import MediaChain
from app.domain import site as site_rules
from app.domain.context import Context, MediaInfo, MusicInfo, TorrentInfo
from app.domain.meta.metabase import MetaBase
from app.domain.meta.metamusic import MetaMusic
from app.domain.metainfo import MetaInfo
from app.foundation.url import UrlUtils
from app.runtime.cache import cache_mutation
from app.runtime.features import music_enabled
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.runtime.thread import ThreadHelper
from app.schemas.media import resolve_media_identity
from app.schemas.message import Message
from app.schemas.types import MediaType, MessageType, NotificationChannel, SystemConfigKey

if TYPE_CHECKING:
    from app.application.torrent.cache import TorrentCacheWindow

# 标记带版本号；旧程序会把此派生缓存视为不可读取并重新生成。
_SITE_CACHE_MAGIC = b"\x00MP-TORRENTS\x01"
# 每个站点分别压缩，使用快速级别以减少缓存读写量。
_SITE_COMPRESSION_LEVEL = 1
_SiteCacheEntry = Union[bytes, tuple[bytes, bytes], List[Context]]


class _CacheSnapshot(NamedTuple):
    """
    一份影视或音乐缓存的站点目录。

    :ivar cache: 站点到压缩字节的映射，旧版快照的值为已解码的候选列表
    :ivar digest: 原始内容摘要；缺失或无法解析时为 None，不用于复用
    """

    cache: Dict[str, _SiteCacheEntry]
    digest: Optional[bytes]


class _SiteCacheSnapshot(NamedTuple):
    """
    单次站点刷新使用的预读或提交快照。

    :ivar snapshot: 本次读取的站点目录
    :ivar contexts: 本站去除失效链接后的候选
    :ivar stored_count: 清理前的本站条目数；没有有效的历史记录时为 None
    """

    snapshot: _CacheSnapshot
    contexts: List[Context]
    stored_count: Optional[int]


class _CandidateSnapshot(NamedTuple):
    """
    插件候选查询复用的站点目录及轻量索引。

    :ivar snapshot: 影视或音乐缓存目录，含原始摘要和各站压缩数据
    :ivar indexes: 各站的候选位置索引，仅持有身份和标题
    """

    snapshot: _CacheSnapshot
    indexes: dict[str, CacheCandidateIndex]


class _RecognitionUpdate(NamedTuple):
    """
    回写识别失败次数及身份所需的最小变更。

    :ivar title: 识别时的种子标题，用于验证刷新后仍是同一内容
    :ivar description: 识别时的副标题
    :ivar media_info: 更新后的识别结果
    :ivar match_source: 身份匹配依据
    :ivar candidate_recognized: 候选自身身份是否已知
    :ivar media_info_is_target: 媒体信息是否来自订阅目标
    :ivar fail_count: 累计重识别失败次数
    """

    title: str | None
    description: str | None
    media_info: MediaInfo | MusicInfo | None
    match_source: str
    candidate_recognized: bool
    media_info_is_target: bool
    fail_count: int


class TorrentsChain(ChainBase):
    """
    站点首页或RSS种子处理链，服务于订阅、刷流等。

    :cvar _refresh_sites_lock: 保护站点刷新准入集合的进程锁
    :cvar _refreshing_sites: 仍在抓取或识别的站点，真实结束前不释放
    :cvar _candidate_memo_lock: 保证同一时刻只有一个查询装载和更新索引
    :cvar _candidate_memo: 最近一次插件查询使用的分站索引和压缩数据
    """

    _refresh_sites_lock = threading.Lock()
    _refreshing_sites: set[int] = set()
    _candidate_memo_lock = threading.Lock()
    _candidate_memo: Optional[
        tuple[str, _CandidateSnapshot, Optional[_CandidateSnapshot]]
    ] = None

    _spider_file = "__torrents_cache__"
    _rss_file = "__rss_cache__"
    # 音乐资源独立缓存，与影视种子分开计算配额与存储，避免被影视资源挤出
    _music_spider_file = "__torrents_music_cache__"
    _music_rss_file = "__rss_music_cache__"

    def _is_torrent_cache(self, filename: str) -> bool:
        """
        判断缓存键是否属于影视或音乐候选快照。

        :param filename: Chain 使用的缓存键
        :return: RSS 或站点首页的候选缓存键返回 True
        """
        return filename in (self._spider_file, self._rss_file, self._music_spider_file, self._music_rss_file)

    def _encode_cache(self, filename: str, cache: Any) -> bytes:
        """
        按站点独立编码候选，直接复用未修改站点的压缩字节。

        :param filename: 缓存键
        :param cache: 站点候选或已编码的站点目录，其他缓存键沿用通用格式
        :return: 可由同步和异步缓存共用的字节
        """
        if not self._is_torrent_cache(filename) or not isinstance(cache, dict):
            return super()._encode_cache(filename, cache)
        directory = {
            domain: self._encode_site_entry(entry) if isinstance(entry, list) else entry
            for domain, entry in cache.items()
        }
        return _SITE_CACHE_MAGIC + pickle.dumps(directory)

    def _decode_cache(self, filename: str, content: bytes) -> Any:
        """
        对全量调用方还原原有的站点候选映射，同时兼容旧版快照。

        :param filename: 缓存键
        :param content: 站点目录或旧版缓存字节
        :return: 已解码的缓存值
        """
        if not self._is_torrent_cache(filename):
            return super()._decode_cache(filename, content)
        directory = self._decode_site_directory(content)
        return {domain: self._decode_site(filename, domain, entry) or [] for domain, entry in directory.items()}

    @staticmethod
    def _decode_site_directory(content: bytes) -> dict[str, _SiteCacheEntry]:
        """
        读取当前格式的外层目录，或者接纳旧格式直接保存的候选映射。

        :param content: 当前格式或旧版 pickle 缓存
        :return: 按原顺序排列的站点目录
        :raises ValueError: 缓存内容无法作为站点目录使用
        """
        if content.startswith(_SITE_CACHE_MAGIC):
            directory = pickle.loads(memoryview(content)[len(_SITE_CACHE_MAGIC):])
        else:
            directory = pickle.loads(content)
        if not isinstance(directory, dict):
            raise ValueError("种子缓存必须是站点目录")
        return directory

    @staticmethod
    def _encode_site(candidates: List[Context]) -> bytes:
        """
        保存单站所有候选及其完整识别信息。

        :param candidates: 本站候选列表，保持原顺序
        :return: 可独立解码的站点数据
        """
        return zlib.compress(pickle.dumps(candidates), level=_SITE_COMPRESSION_LEVEL)

    @classmethod
    def _encode_site_entry(cls, candidates: List[Context]) -> _SiteCacheEntry:
        """
        编码单站候选，并在 Rust 扩展支持时附带无需反序列化候选的紧凑索引。

        :param candidates: 本站候选列表，保持原顺序
        :return: 压缩候选字节，或压缩候选与 Rust 索引的二元组
        """
        payload = cls._encode_site(candidates)
        index = CacheCandidateIndex(candidates).serialize()
        return (payload, index) if index else payload

    @staticmethod
    def _decode_site(filename: str, domain: str, entry: _SiteCacheEntry) -> Optional[List[Context]]:
        """
        展开一个站点的压缩快照，旧版列表可以直接使用。

        :param filename: 所属的影视或音乐缓存键
        :param domain: 站点域名
        :param entry: 新版压缩字节或旧版候选列表，均来自应用的内部缓存
        :return: 本站候选；本站数据损坏时记录错误并返回 None
        """
        if isinstance(entry, list):
            return entry
        payload = entry[0] if isinstance(entry, tuple) else entry
        try:
            candidates = pickle.loads(zlib.decompress(payload))
            if not isinstance(candidates, list):
                raise ValueError("站点候选必须是列表")
            return candidates
        except Exception as err:
            logger.error(f"加载缓存 {filename} 的站点 {domain} 出错：{err}")
            return None

    def _cache_type(self, stype: Optional[str]) -> str:
        """
        把可选缓存类型统一为本次读取使用的明确订阅模式。
        """
        return stype or self.runtime_config.subscribe_mode

    def _cache_file_pair(self, stype: str) -> tuple[str, str]:
        """
        返回指定订阅模式下影视与音乐缓存的唯一文件映射。
        """
        if stype == 'spider':
            return self._spider_file, self._music_spider_file
        return self._rss_file, self._music_rss_file

    @staticmethod
    def _merge_torrent_caches(
        torrents_cache: Dict[str, List[Context]],
        music_cache: Dict[str, List[Context]],
    ) -> Dict[str, List[Context]]:
        """
        按站点稳定合并音乐独立缓存，空列表不创建无效站点键。
        """
        for domain, contexts in music_cache.items():
            if contexts:
                torrents_cache.setdefault(domain, []).extend(contexts)
        return torrents_cache

    @property
    def cache_file(self) -> str:
        """
        返回缓存文件列表
        """
        if self.runtime_config.subscribe_mode == 'spider':
            return self._spider_file
        return self._rss_file

    def remote_refresh(
        self, channel: NotificationChannel, userid: Optional[Union[str, int]] = None
    ) -> None:
        """
        远程刷新订阅，发送消息
        """
        self.post_message(Message(
            channel=channel,
            title="开始刷新种子 ...",
            userid=userid,
            save_history=False))
        self.refresh()
        self.post_message(Message(
            channel=channel,
            title="种子刷新完成！",
            userid=userid,
            save_history=False))

    def get_torrents(self, stype: Optional[str] = None) -> Dict[str, List[Context]]:
        """
        获取当前缓存的种子，包含独立缓存的音乐资源

        :param stype: 强制指定缓存类型，spider:爬虫缓存，rss:rss缓存
        """

        stype = self._cache_type(stype)
        video_file, _music_file = self._cache_file_pair(stype)
        torrents_cache = self.load_cache(video_file) or {}

        # 兼容性处理：为旧版本的Context对象补齐新增候选识别字段
        self._ensure_context_compatibility(torrents_cache, stype=stype)

        # 合并音乐独立缓存，供订阅匹配等消费方按站点读取完整候选
        music_cache = self.get_music_torrents(stype=stype)
        return self._merge_torrent_caches(torrents_cache, music_cache)

    def get_music_torrents(self, stype: Optional[str] = None) -> Dict[str, List[Context]]:
        """
        获取音乐独立缓存的种子

        :param stype: 强制指定缓存类型，spider:爬虫缓存，rss:rss缓存
        """
        if not music_enabled():
            return {}
        stype = self._cache_type(stype)
        _video_file, music_file = self._cache_file_pair(stype)
        music_cache = self.load_cache(music_file) or {}
        # 兼容性处理：为旧版本的Context对象补齐新增候选识别字段
        self._ensure_context_compatibility(music_cache, stype=stype)
        return music_cache

    def cache_files(self, stype: Optional[str] = None) -> tuple[str, str]:
        """
        返回影视与音乐缓存文件名，供按当前订阅模式回写各自缓存

        :param stype: 强制指定缓存类型，spider:爬虫缓存，rss:rss缓存
        """
        return self._cache_file_pair(self._cache_type(stype))

    @staticmethod
    def split_cache_contexts(
            torrents_cache: Dict[str, List[Context]],
    ) -> tuple[Dict[str, List[Context]], Dict[str, List[Context]]]:
        """
        将合并读取的缓存按种子分类拆分为影视缓存与音乐缓存，用于分别回写各自存储文件。
        """
        video_cache: Dict[str, List[Context]] = {}
        music_cache: Dict[str, List[Context]] = {}
        for domain, contexts in torrents_cache.items():
            for context in contexts:
                torrent = context.torrent_info
                if torrent and torrent.category in (MediaType.MUSIC, MediaType.MUSIC.value):
                    music_cache.setdefault(domain, []).append(context)
                else:
                    video_cache.setdefault(domain, []).append(context)
        return video_cache, music_cache

    async def async_get_torrents(self, stype: Optional[str] = None) -> Dict[str, List[Context]]:
        """
        异步获取当前缓存的种子，包含独立缓存的音乐资源

        :param stype: 强制指定缓存类型，spider:爬虫缓存，rss:rss缓存
        """

        stype = self._cache_type(stype)
        video_file, music_file = self._cache_file_pair(stype)
        torrents_cache = await self.async_load_cache(video_file) or {}
        music_cache = (await self.async_load_cache(music_file) or {}) if music_enabled() else {}

        # 兼容性处理：为旧版本的Context对象补齐新增候选识别字段
        self._ensure_context_compatibility(torrents_cache, stype=stype)
        self._ensure_context_compatibility(music_cache, stype=stype)

        # 合并音乐独立缓存，供订阅匹配等消费方按站点读取完整候选
        return self._merge_torrent_caches(torrents_cache, music_cache)

    def get_torrent_cache_page(
        self, stype: str, *, page: int, count: int, title: str | None, site: str | None,
    ) -> "TorrentCacheWindow":
        """
        逐站读取分站快照并计算当前种子页。

        :param stype: 订阅模式，决定读取 RSS 或站点首页缓存
        :param page: 从一开始的页码
        :param count: 当前页上限
        :param title: 可选的标题子串
        :param site: 可选的站点名称
        :return: 与完整缓存同序的分页及统计
        """
        # 分页用例随 API 加载，订阅链和安全模式的启动无需导入。
        from app.application.torrent.cache import (
            collect_torrent_cache_window,  # pylint: disable=import-outside-toplevel
        )

        video_file, music_file = self._cache_file_pair(stype)
        video = self.filecache.get(video_file)
        music = self.filecache.get(music_file) if music_enabled() else None
        sites = self._iter_site_contexts(
            video_file, self._read_site_directory(video_file, video),
            music_file, self._read_site_directory(music_file, music),
        )
        return collect_torrent_cache_window(
            sites, title=title, site=site, start=(page - 1) * count, stop=page * count,
        )

    def _read_site_directory(self, filename: str, content: bytes | None) -> dict[str, _SiteCacheEntry]:
        """
        读取分站或旧版目录。整份缓存损坏时记录日志并当作缺失处理。
        """
        if not content:
            return {}
        try:
            return self._decode_site_directory(content)
        except Exception as err:
            logger.error(f"加载缓存 {filename} 出错：{err}")
            return {}

    def _iter_site_contexts(
        self, video_file: str, video: dict[str, _SiteCacheEntry],
        music_file: str, music: dict[str, _SiteCacheEntry],
        domains: set[str] | None = None,
    ) -> Iterator[tuple[str, list[Context]]]:
        """
        按全量缓存的顺序逐站读取。影视目录保留空站，音乐仅追加非空条目。

        :param video_file: 日志使用的影视缓存键
        :param video: 本次读取固定的影视目录
        :param music_file: 日志使用的音乐缓存键
        :param music: 本次读取固定的音乐目录
        :param domains: 可选站点范围，空集合表示无站点
        :yields: 当前站点及按影视、音乐顺序合并的候选
        """
        for domain in dict.fromkeys((*video, *music)):
            if domains is not None and domain not in domains:
                continue
            video_entry, music_entry = video.get(domain), music.get(domain)
            contexts = self._decode_site(video_file, domain, video_entry) if video_entry is not None else None
            music_contexts = self._decode_site(music_file, domain, music_entry) if music_entry is not None else None
            if domain in video or music_contexts:
                yield domain, (contexts or []) + (music_contexts or [])

    def iter_cached_sites(
        self, stype: str | None = None, *, domains: set[str] | None = None,
    ) -> Iterator[tuple[str, list[Context]]]:
        """
        在同一个缓存读窗口取得影视和音乐目录，再按站展开本轮候选。

        :param stype: 指定缓存模式，缺省使用当前订阅模式
        :param domains: 可选的站点范围，空集合表示无站点
        :yields: 已补齐旧字段的单站候选
        """
        stype = self._cache_type(stype)
        video_file, music_file = self._cache_file_pair(stype)
        with cache_mutation("torrent-snapshots"):
            video = self._load_snapshot(video_file).cache
            music = self._load_snapshot(music_file).cache if music_enabled() else {}
        for domain, contexts in self._iter_site_contexts(video_file, video, music_file, music, domains):
            self._ensure_context_compatibility({domain: contexts}, stype=stype)
            yield domain, contexts

    def get_subscribe_cache_candidates(
            self,
            subscribe: SubscriptionSnapshot,
            stype: Optional[str] = None,
            allow_title_match: bool = False,
    ) -> List[Context]:
        """
        按订阅身份读取 RSS/spider 缓存候选，返回不会回写缓存的 Context 副本。

        主程序只提供缓存读取与轻量候选筛选，不在这里判断站点证据能否扩展
        订阅目标或放行完成；标题兜底候选会显式标记为低置信来源。
        """
        stype = self._cache_type(stype)
        sources = self._subscribe_candidate_snapshots(stype)
        identity = CandidateIndex.media_identity(subscribe)
        title = CandidateIndex.normalize_title(subscribe.name) if allow_title_match else ""
        domains = dict.fromkeys(domain for _, source in sources for domain in source.indexes)
        result: List[Context] = []
        for domain in domains:
            for filename, source in sources:
                index = source.indexes.get(domain)
                if index is None or not (positions := index.positions(identity, title)):
                    continue
                contexts = self._decode_site(filename, domain, source.snapshot.cache[domain])
                if contexts:
                    selected = [contexts[position] for position in positions]
                    self._ensure_context_compatibility({domain: selected}, stype=stype)
                    result.extend(CandidateIndex.select_cache_contexts(selected, subscribe, allow_title_match))
        return result

    def _subscribe_candidate_snapshots(self, stype: str) -> list[tuple[str, _CandidateSnapshot]]:
        """
        获取与当前缓存对应的索引，保留影视和音乐的原顺序。

        并发查询复用一次加载的结果，站点刷新写入后下一次查询立即读取新内容。
        """
        video_file, music_file = self._cache_file_pair(stype)
        with TorrentsChain._candidate_memo_lock:
            memo = TorrentsChain._candidate_memo
            if memo is not None and memo[0] != stype:
                memo = None
            video = self._load_candidate_snapshot(video_file, memo[1] if memo else None)
            music = self._load_candidate_snapshot(music_file, memo[2] if memo else None) if music_enabled() else None
            TorrentsChain._candidate_memo = (stype, video, music)
        sources = [(video_file, video)]
        if music is not None:
            sources.append((music_file, music))
        return sources

    def _load_candidate_snapshot(self, filename: str, previous: Optional[_CandidateSnapshot]) -> _CandidateSnapshot:
        """
        仅重建内容变化的站点索引，旧版快照在内存中转为压缩目录。
        """
        snapshot = self._load_snapshot(filename, previous.snapshot if previous is not None else None)
        if previous is not None and snapshot is previous.snapshot:
            return previous
        directory: dict[str, _SiteCacheEntry] = {}
        indexes: dict[str, CacheCandidateIndex] = {}
        for domain, entry in snapshot.cache.items():
            if previous is not None and entry == previous.snapshot.cache.get(domain):
                directory[domain] = previous.snapshot.cache[domain]
                indexes[domain] = previous.indexes[domain]
                continue
            if isinstance(entry, tuple) and len(entry) == 2:
                index = CacheCandidateIndex.from_serialized(entry[1])
                if index is not None:
                    directory[domain] = entry
                    indexes[domain] = index
                    continue
            contexts = self._decode_site(filename, domain, entry) or []
            directory[domain] = entry if isinstance(entry, bytes) else self._encode_site_entry(contexts)
            indexes[domain] = CacheCandidateIndex(contexts)
        return _CandidateSnapshot(_CacheSnapshot(directory, snapshot.digest), indexes)

    @classmethod
    def _context_matches_subscribe(
        cls, context: Context, subscribe: SubscriptionSnapshot
    ) -> bool:
        """
        严格身份匹配：候选自身识别出的媒体 ID 命中订阅，且季信息不排除订阅季。
        """
        return CandidateIndex.strict_matches(context, subscribe)

    @classmethod
    def _context_title_matches_subscribe(
        cls, context: Context, subscribe: SubscriptionSnapshot
    ) -> bool:
        """
        标题兜底只服务诊断：仅允许身份缺失候选按标题命中，显式冲突 ID 不兜底。
        """
        return CandidateIndex.title_matches(context, subscribe)

    @staticmethod
    def _mark_title_match_candidate(
        context: Context, subscribe: SubscriptionSnapshot
    ) -> None:
        """
        标记标题兜底候选，避免下游把目标媒体回填误认为候选自身识别结果。
        """
        CandidateIndex.mark_title_candidate(context, subscribe)

    @classmethod
    def _context_media_type_matches(
        cls, context: Context, subscribe: SubscriptionSnapshot
    ) -> bool:
        """
        类型已知且冲突时拒绝；缺失类型不作为缓存候选过滤条件。
        """
        return CandidateIndex.media_type_matches(context, subscribe)

    @classmethod
    def _context_season_matches_subscribe(
        cls, context: Context, subscribe: SubscriptionSnapshot
    ) -> bool:
        """
        资源季信息只要明确排除订阅季就拒绝；跨季覆盖目标季留给插件诊断。
        """
        return CandidateIndex.season_matches(context, subscribe)

    @classmethod
    def _context_meta_seasons(cls, meta_info: Optional[MetaBase]) -> set[int]:
        """
        提取标题解析出的显式季范围；多季包以该范围为准。
        """
        return CandidateIndex.meta_seasons(meta_info)

    @staticmethod
    def _context_has_media_identity(context: Context) -> bool:
        """
        判断候选是否已经带有明确媒体 ID。
        """
        return bool(CandidateIndex.context_identities(context))

    @staticmethod
    def _context_media_identities(context: Context) -> set[tuple[str, str]]:
        """
        提取候选媒体信息与标题标签中的通用媒体身份。
        """
        return CandidateIndex.context_identities(context)

    @staticmethod
    def _normalize_int(value: object) -> Optional[int]:
        """
        将季号等动态字段转为 int，无法解析时视为缺失。
        """
        return CandidateIndex.normalize_int(value)

    @staticmethod
    def _normalize_media_type(value: object) -> Optional[str]:
        """
        统一 MediaType 枚举与字符串形态。
        """
        return CandidateIndex.normalize_media_type(value)

    @staticmethod
    def _normalize_title(value: object) -> str:
        """
        归一标题用于低置信标题兜底匹配。
        """
        return CandidateIndex.normalize_title(value)

    def clear_torrents(self) -> None:
        """
        清理种子缓存数据，包含音乐独立缓存
        """
        logger.info('开始清理种子缓存数据 ...')
        self.remove_cache(self._spider_file)
        self.remove_cache(self._rss_file)
        self.remove_cache(self._music_spider_file)
        self.remove_cache(self._music_rss_file)
        logger.info('种子缓存数据清理完成')

    async def async_clear_torrents(self) -> None:
        """
        异步清理种子缓存数据，包含音乐独立缓存
        """
        logger.info('开始异步清理种子缓存数据 ...')
        await self.async_remove_cache(self._spider_file)
        await self.async_remove_cache(self._rss_file)
        await self.async_remove_cache(self._music_spider_file)
        await self.async_remove_cache(self._music_rss_file)
        logger.info('异步种子缓存数据清理完成')

    def browse(self, domain: str, keyword: Optional[str] = None, cat: Optional[str] = None,
               page: Optional[int] = 0,
               mtype: Optional[MediaType] = None) -> List[TorrentInfo]:
        """
        浏览站点首页内容，返回种子清单，TTL缓存5分钟

        :param domain: 站点域名
        :param keyword: 搜索标题
        :param cat: 搜索分类
        :param page: 页码
        :param mtype: 媒体类型
        """
        logger.info(f'开始获取站点 {domain} 最新种子 ...')
        site = SitesHelper().get_indexer(domain)
        if not site:
            logger.error(f'站点 {domain} 不存在！')
            return []
        return self.refresh_torrents(
            site=site, keyword=keyword, cat=cat, page=page, mtype=mtype
        )

    async def async_browse(self, domain: str, keyword: Optional[str] = None, cat: Optional[str] = None,
                           page: Optional[int] = 0,
                           mtype: Optional[MediaType] = None) -> List[TorrentInfo]:
        """
        异步浏览站点首页内容，返回种子清单，TTL缓存5分钟

        :param domain: 站点域名
        :param keyword: 搜索标题
        :param cat: 搜索分类
        :param page: 页码
        :param mtype: 媒体类型
        """
        logger.info(f'开始获取站点 {domain} 最新种子 ...')
        site = await SitesHelper().async_get_indexer(domain)
        if not site:
            logger.error(f'站点 {domain} 不存在！')
            return []
        return await self.async_refresh_torrents(
            site=site, keyword=keyword, cat=cat, page=page, mtype=mtype
        )

    def rss(self, domain: str) -> List[TorrentInfo]:
        """
        获取站点 RSS 内容，补全缺失地址，并在明确过期后同轮恢复一次。

        音乐业务关闭时不抓取纯音乐站点资源，即使启用了站点维护访问。

        :param domain: 站点域名
        :return: 本轮获取的种子清单；普通网络故障不触发凭据更新
        """
        logger.info(f'开始获取站点 {domain} RSS ...')
        site = SitesHelper().get_indexer(domain)
        if not site:
            logger.error(f'站点 {domain} 不存在！')
            return []
        if not site_resource_access_allowed(site):
            return []
        rss_items = self._rss_items(domain, site)
        if rss_items is None:
            return []
        if not isinstance(rss_items, list):
            logger.error(f'站点 {domain} RSS返回格式无效！')
            return []
        if not rss_items:
            logger.error(f'站点 {domain} 未获取到RSS数据！')
            return []
        # 站点级媒体类型，用于给缺少分类信息的 RSS 种子补充分类
        media_type_value = site.get("media_type")
        site_media_type = (
            MediaType.from_agent(media_type_value)
            if isinstance(media_type_value, str) else None
        )
        ret_torrents: List[TorrentInfo] = []
        try:
            for item in rss_items:
                if not item.get("title"):
                    continue
                description, labels = extract_rss_torrent_metadata(item)
                torrentinfo = TorrentInfo(
                    site=site.get("id"),
                    site_name=site.get("name"),
                    site_cookie=site.get("cookie"),
                    site_ua=site_rules.resolve_site_user_agent(
                        site.get("ua"),
                        getattr(self.runtime_config, "site_user_agent", None),
                        self.runtime_config.user_agent,
                    ),
                    site_proxy=bool(site.get("proxy")),
                    site_order=int(site.get("pri") or 0),
                    site_downloader=site.get("downloader"),
                    title=item.get("title"),
                    description=description,
                    enclosure=item.get("enclosure"),
                    page_url=item.get("link"),
                    size=float(item.get("size") or 0),
                    pubdate=item["pubdate"].strftime("%Y-%m-%d %H:%M:%S") if item.get("pubdate") else None,
                    # RSS 报文不带站点分类，按站点媒体类型补充，否则音乐资源无法进入音乐订阅匹配
                    category=site_media_type.value if site_media_type else None,
                    labels=labels,
                )
                ret_torrents.append(torrentinfo)
            logger.info(f"站点 {domain} RSS 获取到 {len(ret_torrents)} 条种子")
        finally:
            rss_items.clear()
            del rss_items
        return ret_torrents

    @staticmethod
    def _parse_rss_url(site: dict[str, Any], url: str) -> Union[List[dict[str, Any]], None, bool]:
        """
        使用当前站点的代理、超时和 User-Agent 读取订阅。
        """
        config = get_chain_runtime_config_snapshot()
        ua = site_rules.resolve_site_user_agent(
            site.get("ua"),
            getattr(config, "site_user_agent", None),
            config.user_agent,
        )
        return RssHelper().parse(
            url,
            proxy=bool(site.get("proxy")),
            timeout=int(site.get("timeout") or 30),
            ua=ua or None,
        )

    def _recovered_rss_items(self, result: RssLinkResult, site: dict[str, Any]) -> Union[List[dict[str, Any]], bool]:
        """
        复用续期时的验证结果；并发手工改成新地址时最多补抓一次，不递归续期。
        """
        if not result.url:
            return False
        if result.items is not None:
            return result.items
        items = self._parse_rss_url(site, result.url)
        return items if isinstance(items, list) else False

    def _rss_items(self, domain: str, site: dict[str, Any]) -> Union[List[dict[str, Any]], None, bool]:
        """
        区分空配置、手工无效地址、明确过期和临时故障，限制每轮只恢复一次。
        """
        rss_url = UrlUtils.normalize_http_url(site.get("rss"))
        if rss_url is None:
            if str(site.get("rss") or "").strip():
                logger.warning(f'站点 {domain} RSS地址无效，跳过获取')
                return None
            return self._recovered_rss_items(self.__renew_rss_url(domain, site, expired=False), site)
        items = self._parse_rss_url(site, rss_url)
        if items is None:
            return self._recovered_rss_items(self.__renew_rss_url(domain, site), site)
        return items

    @staticmethod
    def _music_browse_paths(site: dict[str, Any]) -> List[str]:
        """
        返回站点独立于默认浏览入口的音乐种子页面路径。

        部分站点的默认种子列表只显示电影和电视剧，音乐需要单独的菜单页面进入；
        这类站点在索引配置中用 type=music 的搜索路径声明音乐入口。
        默认入口已覆盖音乐（音乐站点或未定义独立入口）时返回空列表。
        """
        # 音乐站点全站都是音乐资源，默认浏览入口已经覆盖
        media_type_value = site.get("media_type")
        if isinstance(media_type_value, str) and MediaType.from_agent(media_type_value) == MediaType.MUSIC:
            return []
        paths = (site.get("search") or {}).get("paths") or []
        if len(paths) <= 1:
            return []
        # 计算默认浏览使用的路径，与其相同的音乐入口无需重复抓取
        browse_conf = site.get("browse") or {}
        default_path = browse_conf.get("path")
        if not default_path:
            default_path = next(
                (item.get("path") for item in paths if item.get("type") in (None, "all")),
                paths[0].get("path"),
            )
        return [
            item.get("path") for item in paths
            if item.get("type") == "music"
            and item.get("path")
            and item.get("path") != default_path
        ]

    def __append_music_browse_torrents(
            self,
            domain: str,
            torrents: List[TorrentInfo],
            observations: list[SiteSearchObservation],
    ) -> List[TorrentInfo]:
        """
        追加音乐专用入口并去重，逐页保存请求事实，避免后页限流抹掉前页的真实请求。
        """
        seen = {torrent.enclosure for torrent in torrents if torrent.enclosure}
        for page in range(2):
            with capture_site_search_observation() as observation:
                page_torrents = self.browse(domain=domain, page=page, mtype=MediaType.MUSIC)
            observations.append(observation)
            if not page_torrents:
                # 某一页没有数据，说明已经到最后一页，停止获取
                break
            for torrent in page_torrents:
                if torrent.enclosure and torrent.enclosure in seen:
                    continue
                if torrent.enclosure:
                    seen.add(torrent.enclosure)
                torrents.append(torrent)
        return torrents

    def _fetch_refresh_resources(
            self, indexer: dict[str, Any], stype: str, include_music: bool,
    ) -> tuple[List[TorrentInfo], dict[str, object]]:
        """
        在共享缓存锁外抓取站点页面，区分成功空页、失败和未发请求的限流。
        """
        domain = site_domain(indexer.get("domain"))
        torrents: List[TorrentInfo] = []
        observations = []
        for page in range(2 if stype == "spider" else 1):
            with capture_site_search_observation() as observation:
                page_torrents = self.browse(domain=domain, page=page) if stype == "spider" else self.rss(domain=domain)
            observations.append(observation)
            torrents.extend(page_torrents)
            if not page_torrents or runtime_stop_state.is_system_stopped:
                break
        if include_music and self._music_browse_paths(indexer) and not runtime_stop_state.is_system_stopped:
            torrents = self.__append_music_browse_torrents(domain, torrents, observations)
        reported = [item for item in observations if item.outcome != "skipped"]
        # RSS 和旧插件不报告观察事实时保留未知，不把空列表当作成功。
        outcome = "success" if torrents else "unknown"
        if reported:
            outcome = next((item.outcome for item in reported if item.outcome != "success"), "success")
        fact: dict[str, object] = {
            "id": indexer.get("id"), "name": indexer.get("name"), "status": outcome,
            "attempted": any(item.attempted for item in reported) if reported else True,
            "retry_after": max(60.0, site_request_cooldown(indexer)),
        }
        return torrents, fact

    def _load_snapshot(
            self, filename: str, previous: Optional[_CacheSnapshot] = None,
    ) -> _CacheSnapshot:
        """
        读取站点目录并按内容摘要复用未变化的快照。

        当前格式仅解析外层目录，各站候选按需展开。旧格式读取后仍可正常使用，
        首次写回会转换为分站格式。

        :param filename: 影视或音乐缓存键
        :param previous: 同一缓存键此前读取的目录，仅在内容相同时复用
        :return: 本次读取对应的站点目录
        """
        content = self.filecache.get(filename)
        if not content:
            return _CacheSnapshot({}, None)
        digest = hashlib.blake2b(content, digest_size=16).digest()
        if previous is not None and previous.digest == digest:
            return previous
        cache = self._read_site_directory(filename, content)
        if not cache:
            return _CacheSnapshot({}, None)
        return _CacheSnapshot(cache, digest)

    def _load_site_cache(
            self, filename: str, domain: str, stype: str,
            previous: Optional[_SiteCacheSnapshot] = None,
    ) -> _SiteCacheSnapshot:
        """
        仅展开及清理当前站点，保留其他站点的序列化内容。

        :param filename: 影视或音乐缓存键
        :param domain: 站点域名
        :param stype: 缓存模式，用于恢复旧 Context 的来源字段
        :param previous: 本轮预读结果，本站内容未变时可以复用
        :return: 当前站点目录及清理后的候选
        """
        snapshot = self._load_snapshot(filename, previous.snapshot if previous else None)
        entry = snapshot.cache.get(domain)
        candidates: Optional[List[Context]]
        if previous is not None and (
            snapshot is previous.snapshot
            or (isinstance(entry, bytes) and entry == previous.snapshot.cache.get(domain))
        ):
            candidates, stored_count = previous.contexts, previous.stored_count
        else:
            candidates = self._decode_site(filename, domain, entry) if entry is not None else None
            stored_count = None if candidates is None else len(candidates)
            if candidates:
                self._ensure_context_compatibility({domain: candidates}, stype=stype)
        helper = TorrentHelper()
        contexts = [context for context in candidates or [] if context.torrent_info
                    and not helper.is_invalid(context.torrent_info.enclosure)]
        return _SiteCacheSnapshot(snapshot, contexts, stored_count)

    def _refresh_site_cache(self, domain: str, stype: str) -> List[Context]:
        """
        在调用方持有短缓存锁时读取本站最新的影视及音乐候选。

        :param domain: 站点域名
        :param stype: RSS 或站点首页缓存模式
        :return: 去除了无效链接的本站候选，影视在前
        """
        video_file, music_file = self._cache_file_pair(stype)
        return (self._load_site_cache(video_file, domain, stype).contexts
                + self._load_site_cache(music_file, domain, stype).contexts)

    def _select_refresh_resources(self, torrents: List[TorrentInfo]) -> tuple[List[TorrentInfo], List[TorrentInfo]]:
        """
        保持影视与音乐各自的处理配额，并优先处理新发布资源。
        """
        torrents.sort(key=lambda item: item.pubdate or "", reverse=True)
        video = [item for item in torrents if item.category != MediaType.MUSIC.value]
        music = [item for item in torrents if item.category == MediaType.MUSIC.value] if music_enabled() else []
        return video[:self.runtime_config.refresh_batch_size], music[:self.runtime_config.refresh_batch_size]

    def _commit_refresh_resources(
            self, domain: str, stype: str, resources: tuple[List[TorrentInfo], List[TorrentInfo]],
            prepared: dict[tuple[object, ...], Context],
            preloaded: dict[str, _SiteCacheSnapshot],
    ) -> List[Context]:
        """
        重新读取并合并单站快照，保留并行站点写入及期间人工修正的识别结果。

        在锁内重新读取两份目录，本站内容与预读一致时复用候选。
        仅在本站条目变化时保存，且其他站点的压缩内容直接写回。

        :param preloaded: 本轮锁外预读的快照，按缓存键索引
        """
        clear_site = self._is_no_cache_site(domain) and any(resources)
        contexts: List[Context] = []
        video_file, music_file = self._cache_file_pair(stype)
        with cache_mutation("torrent-snapshots"):
            for filename, torrents in zip((video_file, music_file), resources):
                if filename == music_file and not music_enabled():
                    continue
                site = self._load_site_cache(filename, domain, stype, preloaded.get(filename))
                candidates = [] if clear_site else site.contexts
                for torrent in self._refresh_cached_torrents(torrents, candidates):
                    context = prepared.get(self._torrent_cache_key(torrent))
                    if context is not None:
                        candidates.append(context)
                candidates = candidates[-self.runtime_config.torrent_cache_size:]
                # 无本次资源时只有无效清理、免缓存或容量裁剪可能改变条目数。
                if torrents or len(candidates) != site.stored_count:
                    site.snapshot.cache[domain] = candidates
                    self.save_cache(site.snapshot.cache, filename, strict=True)
                contexts.extend(candidates)
        return contexts

    def refresh_site(
            self, indexer: dict[str, Any], stype: str = "spider", include_music: bool = False,
    ) -> tuple[str, List[Context], dict[str, object]]:
        """
        独占一个站点直至抓取、识别和缓存合并真实结束，其他站点可同时处理。

        网络和媒体识别不持有共享缓存锁；只在读取与合并时短暂持锁。
        音乐业务关闭时跳过纯音乐站点，站点维护访问不会放行资源抓取。

        :param indexer: 已选择的站点索引配置，不写入排程快照或日志
        :param stype: 缓存与抓取模式，spider 或 rss
        :param include_music: 是否追加音乐专用入口
        :return: 站点域名、该站最新共享候选和不含凭据的执行事实
        """
        if not site_resource_access_allowed(indexer):
            return site_domain(indexer.get("domain")), [], {"status": "skipped"}
        include_music = include_music and music_enabled()
        site_id = int(indexer["id"])
        domain = site_domain(indexer.get("domain"))
        with self._refresh_sites_lock:
            busy = site_id in self._refreshing_sites
            if not busy:
                self._refreshing_sites.add(site_id)
        if busy:
            with cache_mutation("torrent-snapshots"):
                contexts = self._refresh_site_cache(domain, stype)
            return domain, contexts, {
                "id": site_id, "name": indexer.get("name"),
                "status": "deferred", "attempted": False, "retry_after": 60,
            }
        started = time.monotonic()
        try:
            torrents, fact = self._fetch_refresh_resources(indexer, stype, include_music)
            resources = self._select_refresh_resources(torrents)
            prepared: dict[tuple[object, ...], Context] = {}
            preloaded: dict[str, _SiteCacheSnapshot] = {}
            for filename, items in zip(self._cache_file_pair(stype), resources):
                # 预读仅用于筛选新资源，提交时会在锁内重读最新快照，故此处无需持锁
                cached: List[Context] = []
                if items and not self._is_no_cache_site(domain):
                    preloaded[filename] = self._load_site_cache(filename, domain, stype)
                    cached = preloaded[filename].contexts
                for torrent in self._refresh_cached_torrents(items, cached):
                    if runtime_stop_state.is_system_stopped:
                        break
                    prepared[self._torrent_cache_key(torrent)] = self._build_refresh_context(torrent, stype)
            contexts = self._commit_refresh_resources(domain, stype, resources, prepared, preloaded)
            fact.update(candidates=len(contexts), new_candidates=len(prepared), seconds=time.monotonic() - started)
            return domain, contexts, fact
        finally:
            with self._refresh_sites_lock:
                self._refreshing_sites.remove(site_id)

    def persist_recognition_state(self, contexts: Iterable[Context], stype: Optional[str] = None) -> int:
        """
        把订阅匹配阶段的重识别结果写回最新影视快照，使识别失败次数跨轮次累计。

        按站依次解码，及时释放检查完成的候选。提交时重读最新快照，仅更新标题和描述
        仍一致的资源，并保留并行站点刷新写入的新条目。

        :param contexts: 本轮识别状态发生变化的资源上下文
        :param stype: 强制指定缓存类型，缺省使用当前订阅模式
        :return: 实际写回的条目数量
        """
        updates: dict[tuple[object, ...], _RecognitionUpdate] = {}
        for context in contexts:
            torrent = context.torrent_info
            if torrent is not None and torrent.category not in (MediaType.MUSIC, MediaType.MUSIC.value):
                updates[self._torrent_cache_key(torrent)] = _RecognitionUpdate(
                    torrent.title, torrent.description, context.media_info, context.match_source,
                    context.candidate_recognized, context.media_info_is_target, context.media_recognize_fail_count,
                )
        if not updates:
            return 0
        stype = self._cache_type(stype)
        video_file, _music_file = self._cache_file_pair(stype)
        with cache_mutation("torrent-snapshots"):
            cache = self._load_snapshot(video_file).cache
            changed = 0
            for domain, entry in cache.items():
                items = self._decode_site(video_file, domain, entry)
                if not items:
                    continue
                self._ensure_context_compatibility({domain: items}, stype=stype)
                updated = self._apply_recognition_updates(items, updates)
                if updated:
                    changed += updated
                    cache[domain] = self._encode_site_entry(items)
            if changed:
                self.save_cache(cache, video_file, strict=True)
        return changed

    def _apply_recognition_updates(self, items: List[Context], updates: dict[tuple[object, ...], _RecognitionUpdate]) -> int:
        """
        更新站点候选的识别状态，保留刷新后的原始种子数据。

        :param items: 单站最新的候选列表
        :param updates: 按稳定种子身份索引的识别结果
        :return: 状态实际变化的条目数
        """
        changed = 0
        for current in items:
            torrent = current.torrent_info
            if torrent is None:
                continue
            source = updates.get(self._torrent_cache_key(torrent))
            if source is None or (
                source.title, source.description,
            ) != (torrent.title, torrent.description):
                continue
            if (
                current.media_recognize_fail_count == source.fail_count
                and current.candidate_recognized == source.candidate_recognized
                and current.media_info == source.media_info
            ):
                continue
            current.media_info = source.media_info
            current.match_source = source.match_source
            current.candidate_recognized = source.candidate_recognized
            current.media_info_is_target = source.media_info_is_target
            current.media_recognize_fail_count = source.fail_count
            changed += 1
        return changed

    @staticmethod
    def _torrent_cache_key(torrent: TorrentInfo) -> tuple[object, ...]:
        """
        优先使用站点和种子 ID；缺少稳定身份的旧资源沿用标题、副标题去重。
        """
        identity = torrent_resource_identity(torrent)
        if identity:
            return ("resource", *identity)
        return "title", torrent.site, torrent.title, torrent.description

    @classmethod
    def _refresh_cached_torrents(cls, torrents: List[TorrentInfo], cached: List[Context]) -> List[TorrentInfo]:
        """
        刷新已有资源信息，保留未变标题的识别结果；标题变化时替换旧候选。
        """
        contexts: dict[tuple[object, ...], Context] = {}
        for item in cached:
            if item.torrent_info is not None:
                contexts[cls._torrent_cache_key(item.torrent_info)] = item
        new_torrents: dict[tuple[object, ...], TorrentInfo] = {}
        for torrent in torrents:
            if not torrent.enclosure:
                continue
            key = cls._torrent_cache_key(torrent)
            context = contexts.get(key)
            if context is None:
                new_torrents[key] = torrent
                continue
            previous = context.torrent_info
            if previous is None:
                new_torrents[key] = torrent
                continue
            if (previous.title, previous.description) == (torrent.title, torrent.description):
                context.torrent_info = torrent
            else:
                cached.remove(context)
                contexts.pop(key)
                new_torrents[key] = torrent
        return list(new_torrents.values())

    def _is_no_cache_site(self, domain: str) -> bool:
        """
        判断站点是否配置为不缓存资源。
        """
        keys = (key.strip() for key in self.runtime_config.no_cache_site_key.split(","))
        return any(key and key in domain for key in keys)

    def _build_refresh_context(self, torrent: TorrentInfo, stype: str) -> Context:
        """
        识别单个种子并构造缓存上下文。
        """
        logger.info(f'处理资源：{torrent.title} ...')
        meta: MetaBase
        mediainfo: MediaInfo | MusicInfo
        if torrent.category == MediaType.MUSIC.value:
            meta = MetaInfo(title=torrent.title or "", subtitle=torrent.description, mtype=MediaType.MUSIC)
            mediainfo = MusicInfo.from_meta(cast(MetaMusic, meta))
            candidate_recognized = False
            match_source = "unknown"
        else:
            video_meta = MetaInfo(title=torrent.title or "", subtitle=torrent.description)
            if torrent.title != video_meta.org_string:
                logger.info(
                    f'种子名称应用识别词后发生改变：{torrent.title} => {video_meta.org_string}'
                )
            if video_meta.type != MediaType.TV and torrent.category == MediaType.TV.value:
                video_meta.type = MediaType.TV
            video_mediainfo = (
                MediaChain().recognize_by_meta(video_meta, obtain_images=False) or MediaInfo()
            )
            video_mediainfo.clear()
            candidate_recognized = bool(
                video_mediainfo and all(resolve_media_identity(media=video_mediainfo))
            )
            match_source = self._get_media_id_match_source(video_mediainfo)
            meta = video_meta
            mediainfo = video_mediainfo
        context = Context(
            meta_info=meta,
            media_info=mediainfo,
            torrent_info=torrent,
            resource_source="spider" if stype == "spider" else "rss",
            match_source=match_source if candidate_recognized else "unknown",
            candidate_recognized=candidate_recognized,
            media_info_is_target=False,
        )
        if not mediainfo or not all(resolve_media_identity(media=mediainfo)):
            context.media_recognize_fail_count = 1
        return context

    def refresh(
            self,
            stype: Optional[str] = None,
            sites: Optional[List[int]] = None,
            progress_callback: Optional[Callable[..., None]] = None,
            include_music: bool = False,
            site_observer: Optional[Callable[[dict[str, object]], None]] = None,
            music_sites: Optional[set[int]] = None,
    ) -> Dict[str, List[Context]]:
        """
        刷新所选站点并合并共享候选，保留手工及插件入口的同步调用合同。

        :param stype: 强制指定 spider 或 rss，缺省使用当前订阅模式
        :param sites: 所选站点；空列表沿用默认订阅站点或全部站点的兼容语义
        :param progress_callback: 每个站点完成后更新进度
        :param include_music: 是否追加音乐专用入口
        :param site_observer: 接收各站点的请求、结果和候选事实
        :param music_sites: 只在指定站点追加音乐入口，旧调用未指定时沿用 include_music
        :return: 本次所选站点的最新共享候选
        """
        return self._refresh_sites(
            self._cache_type(stype), sites, progress_callback, include_music, site_observer, music_sites,
            lambda contexts: contexts,
        )

    def refresh_for_match(
        self,
        *,
        sites: list[int] | None,
        progress_callback: Callable[..., None] | None = None,
        music_sites: set[int] | None = None,
        site_observer: Callable[[dict[str, object]], None] | None = None,
    ) -> Iterator[tuple[str, list[Context]]]:
        """
        刷新站点后提供惰性的本轮候选，抓取阶段只保留已完成站点的压缩结果。

        :param sites: 本轮要刷新的站点，空列表沿用刷新入口的默认范围
        :param progress_callback: 同步汇报站点进度
        :param music_sites: 本轮需要追加音乐入口的站点
        :param site_observer: 接收实际访问和候选计数
        :return: 与同步刷新一致的站点次序和候选
        """
        stype = self._cache_type(None)
        groups = self._refresh_sites(
            stype, sites, progress_callback, bool(music_sites), site_observer, music_sites, self._encode_site,
        )
        filename, _ = self._cache_file_pair(stype)
        return ((domain, self._decode_site(filename, domain, entry) or []) for domain, entry in groups.items())

    def _refresh_sites[ResultT](
        self,
        stype: str,
        sites: list[int] | None,
        progress_callback: Callable[..., None] | None,
        include_music: bool,
        site_observer: Callable[[dict[str, object]], None] | None,
        music_sites: set[int] | None,
        collect_site: Callable[[list[Context]], ResultT],
    ) -> dict[str, ResultT]:
        """
        按既有并发和站点顺序收集刷新结果，由调用方决定结果的保存形式。
        """
        indexers = self.refresh_indexers(sites)
        results: dict[int, tuple[str, ResultT]] = {}
        state = {"next": 0, "finished": 0}
        state_lock = threading.Lock()

        def _next_indexer() -> Optional[tuple[int, dict[str, Any]]]:
            """
            按原顺序领取下一个待刷新站点；系统停止后不再领取新站点。
            """
            with state_lock:
                if runtime_stop_state.is_system_stopped or state["next"] >= len(indexers):
                    return None
                position = state["next"]
                state["next"] += 1
                if progress_callback:
                    progress_callback(
                        value=state["finished"] / len(indexers) * 100,
                        text=f"正在刷新站点资源（{position + 1}/{len(indexers)}）{indexers[position].get('name')} ...",
                        data={"total": len(indexers), "finished": state["finished"],
                              "current": indexers[position].get("id")},
                    )
                return position, indexers[position]

        def _worker() -> None:
            """
            循环领取站点并完整执行抓取、识别与缓存合并；同站由 refresh_site 自身保证串行。
            """
            while (claimed := _next_indexer()) is not None:
                position, indexer = claimed
                fetch_music = include_music and (music_sites is None or indexer.get("id") in music_sites)
                domain, contexts, fact = self.refresh_site(indexer, stype, fetch_music)
                result = collect_site(contexts)
                with state_lock:
                    results[position] = (domain, result)
                    state["finished"] += 1
                    if site_observer:
                        site_observer(fact)

        # 不同站点的抓取与识别互不依赖：本线程始终参与处理，其余名额交给共享线程池，
        # 即使线程池已满也能由当前线程完成全部站点，不会因等待自身所在的线程池而死锁。
        workers = min(RefreshPolicy().concurrency, len(indexers))
        futures = [ThreadHelper().submit(_worker) for _ in range(max(workers - 1, 0))]
        try:
            _worker()
        finally:
            for future in futures:
                future.result()
        candidates: dict[str, ResultT] = {}
        for position in sorted(results):
            domain, contexts = results[position]
            candidates[domain] = contexts
        if progress_callback:
            progress_callback(value=100, text="站点资源刷新完成",
                              data={"total": len(indexers), "finished": len(candidates)})
        return candidates

    @staticmethod
    def refresh_indexers(sites: Optional[List[int]]) -> list[dict[str, Any]]:
        """
        解析刷新入口共享的有效站点范围，空列表保留默认站点兼容语义。
        """
        if not sites:
            sites = get_configured_system_config().get(SystemConfigKey.RssSites) or []
        return [indexer for indexer in SitesHelper().get_indexers() if not sites or indexer.get("id") in sites]

    @staticmethod
    def _ensure_context_compatibility(
        torrents_cache: Dict[str, List[Context]], stype: Optional[str] = None
    ) -> None:
        """
        确保Context对象的兼容性，为旧版本添加缺失的字段
        """
        for domain, contexts in torrents_cache.items():
            for context in contexts:
                context_fields = vars(context)
                # 旧 pickle 实例会读到 dataclass 类默认值，必须检查实例字段，避免跳过兼容回填。
                if "media_recognize_fail_count" not in context_fields:
                    context.media_recognize_fail_count = 0
                    # 如果媒体信息未识别，设置初始失败次数
                    if not context.media_info or not all(
                            resolve_media_identity(media=context.media_info)
                    ):
                        context.media_recognize_fail_count = 1
                if "resource_source" not in context_fields:
                    context.resource_source = "spider" if stype == "spider" else "rss"
                if "candidate_recognized" not in context_fields:
                    context.candidate_recognized = bool(
                        context.media_info
                        and all(resolve_media_identity(media=context.media_info))
                    )
                if "match_source" not in context_fields:
                    context.match_source = (
                        TorrentsChain._get_media_id_match_source(context.media_info)
                        if context.candidate_recognized else "unknown"
                    )
                if "media_info_is_target" not in context_fields:
                    context.media_info_is_target = False

    @staticmethod
    def _get_media_id_match_source(
        mediainfo: Optional[Union[MediaInfo, MusicInfo]]
    ) -> str:
        """
        返回候选自身识别命中的媒体来源。
        """
        media_source, media_id = resolve_media_identity(media=mediainfo)
        if media_source and media_id:
            return str(media_source)
        return "unknown"

    def __renew_rss_url(self, domain: str, site: dict[str, Any], *, expired: bool = True) -> RssLinkResult:
        """
        通过统一用例补全或续期，只有被退避策略选中的过期失败才发送通知。

        :param domain: 站点域名
        :param site: 本轮抓取时的索引配置，保留实际过期地址作为比较依据
        :param expired: 是否由明确过期响应触发，False 仅补全空地址
        :return: 保存结果及供本轮复用的验证资源
        """
        if expired and any(not isinstance(site.get(key), str) for key in ("url", "cookie", "rss")):
            return RssLinkResult(message="站点配置不完整，无法自动续期")
        result = ensure_site_rss(domain, self.site_repository,
                                 expired_url=UrlUtils.normalize_http_url(site.get("rss")) if expired else None)
        if result.notify:
            site_id = site.get("id")
            self.post_message(Message(
                mtype=MessageType.SiteMessage, title=f"站点 {domain} RSS链接已过期，自动更新失败",
                text=result.message, link=self.runtime_config.site_url,
                icon=f"site:{site_id}" if isinstance(site_id, int) and site_id > 0 else None,
            ))
        return result
