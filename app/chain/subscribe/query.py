"""
订阅查询、关注与现存媒体投影
"""

from typing import Any, Callable, Dict, List, Optional, Tuple, Union, cast

from app.application.configuration import get_configured_system_config
from app.application.mediaserver import MEDIA_SERVER_EXISTENCE_QUERY, MediaServerHelper, member_library_restricted
from app.application.site.sites import SitesHelper  # pylint: disable=import-error,no-name-in-module
from app.application.subscription.contract import (
    SubscriptionIdentity,
    SubscriptionRepository,
    SubscriptionSnapshot,
    build_subscribe_meta,
    resolve_subscribe_media_type,
)
from app.chain.download import DownloadChain
from app.chain.media import MediaChain
from app.chain.mediaserver import MediaServerChain
from app.chain.subscribe.contract import _SubscribeOwnerBase
from app.chain.subscribe.identity import subscribe_recognize_kwargs
from app.chain.subscribe.notify import _subscription_share_snapshot
from app.chain.tmdb import TmdbChain
from app.domain.context import (
    MediaInfo,
    MusicInfo,
)
from app.domain.meta.metabase import MetaBase
from app.domain.metainfo import MetaInfo
from app.domain.site import music_subscription_sites
from app.domain.torrent import normalize_filter_pattern
from app.runtime.features import media_enabled, music_enabled
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.schemas.media import normalize_media_source
from app.schemas.mediaserver import MediaServerQueryOptions
from app.schemas.mediaserver import NotExistMediaInfo as _SchemaNotExistMediaInfo
from app.schemas.subscribe import SubscrbieInfo as _SchemaSubscrbieInfo
from app.schemas.subscribe import Subscribe as _SchemaSubscribe
from app.schemas.subscribe import SubscribeDownloadFileInfo as _SchemaSubscribeDownloadFileInfo
from app.schemas.subscribe import SubscribeEpisodeInfo as _SchemaSubscribeEpisodeInfo
from app.schemas.subscribe import SubscribeLibraryFileInfo as _SchemaSubscribeLibraryFileInfo
from app.schemas.subscribe import compute_subscribe_completed_tracks
from app.schemas.types import (
    MUSIC_ENTITY_ALBUM,
    MediaSource,
    MediaType,
    SystemConfigKey,
)


def _build_valid_subscribe_meta(subscribe: SubscriptionSnapshot) -> Optional[MetaBase]:
    """
    校验订阅名称与媒体类型后构造元数据；损坏或空白记录记录告警并返回 None。
    """
    if not (subscribe.name or "").strip() or resolve_subscribe_media_type(subscribe.type) is None:
        logger.warning(
            f"跳过无效订阅文件查询：id={subscribe.id}，标题={subscribe.name or '<空>'}，"
            f"类型={subscribe.type or '<空>'}"
        )
        return None
    try:
        return build_subscribe_meta(subscribe)
    except ValueError:
        logger.warning(
            f"跳过类型异常的订阅文件查询：id={subscribe.id}，标题={subscribe.name or '<空>'}，"
            f"类型={subscribe.type or '<空>'}"
        )
        return None


def _build_fallback_subscribe_mediainfo(
    subscribe: SubscriptionSnapshot,
    meta: MetaBase,
) -> MediaInfo:
    """
    在远端媒体识别不可用时，依据订阅记录构造最小媒体信息供本地库与媒体服务器匹配。

    :param subscribe: 当前查询的订阅快照
    :param meta: 已通过基础校验的订阅元数据
    :return: 包含类型、标题、年份与规范来源标识的降级 `MediaInfo`
    """
    kwargs = subscribe_recognize_kwargs(subscribe)
    media_source = kwargs.get("media_source")
    media_id = kwargs.get("media_id")
    extra_ids: dict[str, Any] = {}
    if media_source == MediaSource.TMDB and media_id and str(media_id).isdigit():
        extra_ids["tmdb_id"] = int(media_id)
    elif media_source == MediaSource.Douban and media_id:
        extra_ids["douban_id"] = str(media_id)
    elif media_source == MediaSource.Bangumi and media_id and str(media_id).isdigit():
        extra_ids["bangumi_id"] = int(media_id)
    elif media_source == MediaSource.AniList and media_id and str(media_id).isdigit():
        extra_ids["anilist_id"] = int(media_id)
    elif media_source == MediaSource.IMDb and media_id:
        extra_ids["imdb_id"] = str(media_id)
    return MediaInfo(
        media_source=media_source,
        media_id=media_id,
        type=meta.type,
        title=subscribe.name,
        year=subscribe.year,
        season=subscribe.season,
        **extra_ids,
    )


def _public_subscribe_view(subscribe: SubscriptionSnapshot) -> _SchemaSubscribe:
    """
    将订阅内部快照投影为公开 DTO，并隐藏活动音轨事实。
    """
    payload = subscribe.to_dict()
    payload["completed_tracks"] = compute_subscribe_completed_tracks(subscribe)
    payload.pop("downloaded_tracks", None)
    return _SchemaSubscribe.model_validate(payload)


def _music_sites() -> list[int]:
    """
    解析音乐订阅专用目录，避免空列表被搜索或种子链解释为常规默认站点。
    """
    configured = get_configured_system_config().get(SystemConfigKey.MusicRssSites) or []
    return music_subscription_sites(SitesHelper().get_indexers(), configured)


def _selected_music_sites(available: list[int], subscribe: SubscriptionSnapshot) -> list[int]:
    """
    单条音乐订阅只能缩小范围，已选站点全部失效时保持空集。
    """
    return [site for site in available if not subscribe.sites or site in subscribe.sites]


class SubscribeQueryOwner(_SubscribeOwnerBase):
    """
    订阅查询、关注与现存媒体投影，作为 SubscribeChain 的单一职责组件。
    """

    @staticmethod
    def get_sub_sites(subscribe: SubscriptionSnapshot) -> List[int]:
        """
        获取订阅中涉及的站点清单

        :param subscribe: 订阅信息对象
        :return: 涉及的站点清单
        """
        if subscribe.type == MediaType.MUSIC.value:
            return _selected_music_sites(_music_sites(), subscribe)
        default_sites = get_configured_system_config().get(SystemConfigKey.RssSites) or []
        # 如果订阅未指定站点，直接返回默认站点
        if not subscribe.sites:
            return default_sites
        # 如果默认订阅站点未设置，直接返回订阅指定站点
        if not default_sites:
            return subscribe.sites or []
        user_sites = subscribe.sites
        intersection_sites = [site for site in user_sites if site in default_sites]
        # 如果交集为空，返回默认站点
        return intersection_sites if intersection_sites else default_sites

    def get_subscribed_sites(
        self, mtype: Optional[str] = None, *, music_sites: Optional[set[int]] = None,
    ) -> Optional[List[int]]:
        """
        汇总本轮订阅站点，混合刷新时从同一份订阅快照中记录需要音乐入口的站点。

        :param mtype: 可选媒体类型
        :param music_sites: 调用方提供的空集合，接收确实有音乐订阅的站点主键
        :return: 常规订阅不限制站点时返回空列表；无可刷新站点时返回 None
        """
        selected: set[int] = set()
        available = None
        unrestricted = False
        states = self.get_states_for_search("R")
        for subscribe in self.subscription_repository.list() or []:
            if not media_enabled(subscribe.type) or (mtype is not None and subscribe.type != mtype):
                continue
            if subscribe.state not in states:
                continue
            if subscribe.type == MediaType.MUSIC.value:
                if available is None:
                    available = _music_sites()
                sites = _selected_music_sites(available, subscribe)
                if music_sites is not None:
                    music_sites.update(sites)
            else:
                sites = self.get_sub_sites(subscribe)
                unrestricted |= not sites
            selected.update(sites)
        if unrestricted:
            return []
        return sorted(selected) or None

    def has_music_subscribe(self, mtype: Optional[str] = None) -> bool:
        """
        判断指定范围内是否存在音乐订阅，用于决定是否额外刷新站点音乐入口。
        """
        if not music_enabled() or (mtype is not None and mtype != MediaType.MUSIC.value):
            return False
        return cast(bool, self._subscription_query().has_music(self.get_states_for_search("R")))

    def get_subscribe_by_source(self, source: str) -> Optional[SubscriptionSnapshot]:
        """
        从来源获取订阅
        """
        return cast(
            Optional[SubscriptionSnapshot],
            self._subscription_query().get_by_source(self.parse_subscribe_source_keyword(source)),
        )

    @classmethod
    def follow(
        cls,
        progress_callback: Optional[Callable[..., None]] = None,
        repository: Optional[SubscriptionRepository] = None,
    ) -> None:
        """
        刷新follow的用户分享，并自动添加订阅

        :param progress_callback: 定时服务进度更新回调
        """
        self = cls()
        if repository is not None:
            self.subscription_repository = repository
        follow_users: List[str] = get_configured_system_config().get(SystemConfigKey.FollowSubscribers)
        if not follow_users:
            if progress_callback:
                progress_callback(value=100, text="未配置 Follow 订阅用户，跳过刷新")
            return
        logger.info("开始刷新follow用户分享订阅 ...")
        success_count = 0
        repository = self.subscription_repository
        share_subscribes = _subscription_share_snapshot().list_shares() or []
        total_num = len(share_subscribes)
        if progress_callback:
            progress_callback(
                value=0,
                text=f"开始刷新 Follow 订阅分享，共 {total_num} 条 ...",
                data={"total": total_num, "finished": 0},
            )
        for index, share_sub in enumerate(share_subscribes, start=1):
            if runtime_stop_state.is_system_stopped:
                break
            if progress_callback:
                progress_callback(
                    value=(index - 1) / total_num * 100 if total_num else 100,
                    text=f"正在处理 Follow 订阅分享（{index}/{total_num}）...",
                    data={"total": total_num, "finished": index - 1},
                )
            uid = share_sub.get("share_uid")
            if uid and uid in follow_users:
                # 订阅已存在则跳过
                media_source = normalize_media_source(share_sub.get("media_source"))
                media_id = str(share_sub.get("media_id") or "").strip()
                if not media_source or not media_id:
                    continue
                identity = SubscriptionIdentity(
                    media_source=media_source,
                    media_id=media_id,
                    type=share_sub.get("type"),
                    music_type=share_sub.get("music_type"),
                    season=share_sub.get("season"),
                    episode_group=share_sub.get("episode_group"),
                )
                if repository.exists(identity):
                    continue
                # 已经订阅过跳过
                if repository.history_exists(identity):
                    continue
                for key in list(share_sub.keys()):
                    if not hasattr(_SchemaSubscribe(), key):
                        share_sub.pop(key)
                subscribe_in = _SchemaSubscribe(**share_sub)
                mtype = MediaType(subscribe_in.type)
                # 非 TMDB 标题可能携带季号，入库前统一拆分。
                if mtype != MediaType.MUSIC and normalize_media_source(subscribe_in.media_source) not in (
                    None,
                    MediaSource.TMDB,
                ):
                    meta = MetaInfo(subscribe_in.name or "")
                    subscribe_in.name = meta.name
                    if subscribe_in.season is None:
                        subscribe_in.season = meta.begin_season
                if subscribe_in.name:
                    title = subscribe_in.name
                else:
                    title = ""
                sid, message = type(self)().add(
                    mtype=mtype,
                    title=title,
                    year=subscribe_in.year,
                    season=subscribe_in.season,
                    episode_group=subscribe_in.episode_group,
                    media_source=subscribe_in.media_source,
                    media_id=subscribe_in.media_id,
                    music_type=subscribe_in.music_type,
                    total_tracks=subscribe_in.total_tracks,
                    username="订阅分享",
                    best_version=subscribe_in.best_version,
                    save_path=subscribe_in.save_path,
                    search_imdbid=subscribe_in.search_imdbid,
                    custom_words=subscribe_in.custom_words,
                    media_category_id=subscribe_in.media_category_id,
                    media_category=subscribe_in.media_category,
                    filter_groups=subscribe_in.filter_groups,
                    exist_ok=True,
                )
                if sid:
                    success_count += 1
                    logger.info(f"follow用户分享订阅 {title} 添加成功")
                else:
                    logger.error(f"follow用户分享订阅 {title} 添加失败：{message}")
        logger.info(f"follow用户分享订阅刷新完成，共添加 {success_count} 个订阅")
        if progress_callback:
            progress_callback(
                value=100,
                text=f"Follow 订阅分享刷新完成，新增 {success_count} 个订阅",
                data={
                    "total": total_num,
                    "finished": total_num,
                    "added": success_count,
                },
            )

    @staticmethod
    def _SubscribeChain__get_default_subscribe_config(mtype: MediaType, default_config_key: str) -> Optional[str]:
        """
        获取默认订阅配置
        """
        default_subscribe_key = None
        if mtype == MediaType.TV:
            default_subscribe_key = SystemConfigKey.DefaultTvSubscribeConfig.value
        if mtype == MediaType.MOVIE:
            default_subscribe_key = SystemConfigKey.DefaultMovieSubscribeConfig.value
        if mtype == MediaType.MUSIC:
            default_subscribe_key = SystemConfigKey.DefaultMusicSubscribeConfig.value

        if not default_subscribe_key:
            return None

        # 默认订阅规则属于持久化用户配置，不再从部署 Settings 猜测同名属性。
        value = get_configured_system_config().get(default_subscribe_key)

        if not value:
            return None
        return value.get(default_config_key) or None

    @staticmethod
    def get_params(subscribe: SubscriptionSnapshot) -> dict[str, Any]:
        """
        获取订阅默认参数，并将存量或默认配置中的枚举短标签规范化为等价正则。
        """
        default_rule = get_configured_system_config().get(SystemConfigKey.SubscribeDefaultParams) or {}
        return {
            key: value
            for key, value in {
                "include": subscribe.include or default_rule.get("include"),
                "exclude": subscribe.exclude or default_rule.get("exclude"),
                "quality": normalize_filter_pattern("quality", subscribe.quality or default_rule.get("quality")),
                "resolution": normalize_filter_pattern(
                    "resolution", subscribe.resolution or default_rule.get("resolution")
                ),
                "effect": normalize_filter_pattern("effect", subscribe.effect or default_rule.get("effect")),
                "audio_quality": getattr(subscribe, "audio_quality", None),
                "audio_format": getattr(subscribe, "audio_format", None),
                "min_bitrate": getattr(subscribe, "min_bitrate", None),
                "min_bit_depth": getattr(subscribe, "min_bit_depth", None),
                "min_sample_rate": getattr(subscribe, "min_sample_rate", None),
                "tv_size": default_rule.get("tv_size"),
                "movie_size": default_rule.get("movie_size"),
                "min_seeders": default_rule.get("min_seeders"),
                "min_seeders_time": default_rule.get("min_seeders_time"),
            }.items()
            if value is not None
        }

    def subscribe_files_info(self, subscribe: SubscriptionSnapshot) -> Optional[_SchemaSubscrbieInfo]:
        """
        查询订阅相关的下载与媒体库文件统计详情。

        详情页属于只读展示入口，优先复用媒体识别缓存；当远端元数据源暂时不可用导致
        分集查询或媒体识别失败时，退化为订阅记录自身的集数与身份信息，继续展示订阅概览、
        下载记录及可匹配的媒体库条目，避免整页误显示为空数据。

        :param subscribe: 目标订阅快照
        :return: 订阅概览及按集号归组的文件详情；输入为空时返回 None
        """
        if not subscribe:
            return None

        subscribe_info = _SchemaSubscrbieInfo()
        resolved_type = resolve_subscribe_media_type(subscribe.type)
        is_tv = resolved_type == MediaType.TV

        episodes = self._build_subscribe_episodes(subscribe, is_tv=is_tv)
        self._append_subscribe_download_files(subscribe, episodes, is_tv=is_tv)

        meta = _build_valid_subscribe_meta(subscribe)
        if meta is None:
            return subscribe_info

        mediainfo = self._resolve_subscribe_files_mediainfo(subscribe, meta)
        if not member_library_restricted():
            self._append_subscribe_library_files(subscribe, mediainfo, episodes, is_tv=is_tv)
        self._append_subscribe_media_servers(subscribe, mediainfo, episodes)

        subscribe_info.subscribe = _public_subscribe_view(subscribe)
        subscribe_info.episodes = episodes
        return subscribe_info

    def _build_subscribe_episodes(
        self,
        subscribe: SubscriptionSnapshot,
        *,
        is_tv: bool,
    ) -> Dict[int, _SchemaSubscribeEpisodeInfo]:
        """
        构造订阅文件统计的分集骨架；TMDB 分集拉取失败或为空时回退到订阅集数范围。
        """
        episodes: Dict[int, _SchemaSubscribeEpisodeInfo] = {}
        if not is_tv:
            info = _SchemaSubscribeEpisodeInfo()
            info.title = subscribe.name
            episodes[0] = info
            return episodes

        if (
            subscribe.media_source == MediaSource.TMDB.value
            and subscribe.media_id
            and str(subscribe.media_id).isdigit()
        ):
            season = subscribe.season if subscribe.season is not None else 1
            tmdb_episodes = TmdbChain().tmdb_episodes(
                tmdbid=int(subscribe.media_id), season=season, episode_group=subscribe.episode_group
            )
            for episode in tmdb_episodes or []:
                if episode.episode_number is None:
                    continue
                info = _SchemaSubscribeEpisodeInfo()
                info.title = episode.name
                info.description = episode.overview
                info.backdrop = self.runtime_config.tmdb_image_url(episode.still_path, "w500")
                episodes[int(episode.episode_number)] = info

        if not episodes:
            # 非 TMDB 来源或 TMDB 分集接口暂时不可用时，按订阅起止集补齐分集槽位。
            total_episode = subscribe.total_episode or 0
            for i in range(subscribe.start_episode or 1, total_episode + 1):
                info = _SchemaSubscribeEpisodeInfo()
                info.title = f"第 {i} 集"
                episodes[i] = info

        return episodes

    def _append_subscribe_download_files(
        self,
        subscribe: SubscriptionSnapshot,
        episodes: Dict[int, _SchemaSubscribeEpisodeInfo],
        *,
        is_tv: bool,
    ) -> None:
        """
        将下载历史中尚未删除的文件记录归并到对应集号。
        """
        if not (subscribe.media_source and subscribe.media_id):
            return
        downloadhis = self.download_history_repository
        download_his = downloadhis.get_by_media_identity(
            media_source=subscribe.media_source,
            media_id=subscribe.media_id,
            music_type=getattr(subscribe, "music_type", None),
        )
        for his in download_his or []:
            if not his.download_hash:
                continue
            files = downloadhis.get_files_by_hash(his.download_hash, state=1)
            for file in files or []:
                if not file.filepath:
                    continue
                download_file_info = _SchemaSubscribeDownloadFileInfo(
                    torrent_title=his.torrent_name,
                    site_name=his.torrent_site,
                    downloader=file.downloader,
                    hash=his.download_hash,
                    file_path=file.fullpath,
                )
                target_episode = self._match_episode_bucket(
                    subscribe, episodes, file.filepath, is_tv=is_tv
                )
                if target_episode is not None:
                    downloads = target_episode.download or []
                    target_episode.download = downloads
                    downloads.append(download_file_info)

    def _resolve_subscribe_files_mediainfo(
        self,
        subscribe: SubscriptionSnapshot,
        meta: MetaBase,
    ) -> MediaInfo:
        """
        查询用于本地库与媒体服务器匹配的媒体信息；远端识别失败时返回订阅降级媒体对象。
        """
        mediainfo = MediaChain().recognize_media(
            meta=meta,
            mtype=meta.type,
            **subscribe_recognize_kwargs(subscribe),
            episode_group=subscribe.episode_group,
            cache=True,
        )
        if mediainfo:
            return mediainfo
        logger.warn(
            f"未识别到媒体信息，将使用订阅基础信息降级展示文件统计，标题：{subscribe.name}，"
            f"媒体来源：{subscribe.media_source}，媒体 ID：{subscribe.media_id}"
        )
        return _build_fallback_subscribe_mediainfo(subscribe, meta)

    def _append_subscribe_library_files(
        self,
        subscribe: SubscriptionSnapshot,
        mediainfo: MediaInfo,
        episodes: Dict[int, _SchemaSubscribeEpisodeInfo],
        *,
        is_tv: bool,
    ) -> None:
        """
        将本地或网盘媒体库扫描到的文件归并到对应集号。
        """
        library_fileitems = self.media_files(mediainfo)
        for fileitem in library_fileitems or []:
            if not fileitem.path:
                continue
            library_file_info = _SchemaSubscribeLibraryFileInfo(
                storage=fileitem.storage,
                file_path=fileitem.path,
            )
            target_episode = self._match_episode_bucket(
                subscribe, episodes, fileitem.path, is_tv=is_tv
            )
            if target_episode is not None:
                library = target_episode.library or []
                target_episode.library = library
                library.append(library_file_info)

    @staticmethod
    def _match_episode_bucket(
        subscribe: SubscriptionSnapshot,
        episodes: Dict[int, _SchemaSubscribeEpisodeInfo],
        filepath: str,
        *,
        is_tv: bool,
    ) -> Optional[_SchemaSubscribeEpisodeInfo]:
        """
        根据文件路径解析季集并返回匹配的分集条目；不匹配当前季或不存在槽位时返回 None。
        """
        if not is_tv:
            return episodes.get(0)
        file_meta = MetaInfo(filepath)
        season_number = file_meta.begin_season
        if season_number is not None and season_number != subscribe.season:
            return None
        episode_number = file_meta.begin_episode
        if not episode_number:
            return None
        return episodes.get(episode_number)

    def _append_subscribe_media_servers(
        self,
        subscribe: SubscriptionSnapshot,
        mediainfo: MediaInfo,
        episodes: Dict[int, _SchemaSubscribeEpisodeInfo],
    ) -> None:
        """
        合并媒体服务器条目，跳过已经由本地媒体库记录覆盖的服务。
        """
        resolved_is_tv = resolve_subscribe_media_type(subscribe.type) == MediaType.TV
        mediaserver_chain = MediaServerChain()
        server_names = list(MediaServerHelper().get_services().keys())

        def has_server_entry(
            library_list: Optional[List[_SchemaSubscribeLibraryFileInfo]],
            server_name: Optional[str],
            server_type: Optional[str],
        ) -> bool:
            """
            判断媒体库列表是否已经包含目标服务条目。
            """
            for info in library_list or []:
                if info.server and server_name and info.server == server_name:
                    return True
                if (
                    info.server_type
                    and server_type
                    and info.server_type == server_type
                    and info.server == server_name
                    and (not info.file_path or str(info.file_path).startswith(("http://", "https://")))
                ):
                    return True
            return False

        for server_name in server_names:
            exists_media = self.media_exists(
                mediainfo=mediainfo, server=server_name, query=MEDIA_SERVER_EXISTENCE_QUERY
            )
            if not exists_media or not (exists_media.server or exists_media.server_type):
                continue
            resolved_server = exists_media.server or server_name
            server_storage = exists_media.server_type or resolved_server
            server_itemid = str(exists_media.itemid) if exists_media.itemid is not None else None
            series_detail_url = None
            if resolved_server and exists_media.itemid is not None:
                series_detail_url = mediaserver_chain.get_play_url(
                    server=resolved_server,
                    item_id=exists_media.itemid,
                )

            if not resolved_is_tv:
                episode_info = episodes.get(0)
                if episode_info and not has_server_entry(
                    episode_info.library, resolved_server, exists_media.server_type
                ):
                    library = episode_info.library or []
                    episode_info.library = library
                    library.append(
                        _SchemaSubscribeLibraryFileInfo(
                            storage=server_storage,
                            file_path=series_detail_url,
                            server=resolved_server,
                            server_type=exists_media.server_type,
                            itemid=server_itemid,
                        )
                    )
                continue

            season_number = subscribe.season if subscribe.season is not None else 1
            exist_episodes = (exists_media.seasons or {}).get(season_number) or []
            episode_item_ids: Dict[int, str] = {}
            if resolved_server and exists_media.itemid is not None:
                episode_item_ids = mediaserver_chain.get_season_episode_ids(
                    server=resolved_server,
                    item_id=exists_media.itemid,
                    season=season_number,
                    query=MediaServerQueryOptions(fields=frozenset()),
                )
            for episode_number in exist_episodes:
                episode_info = episodes.get(episode_number)
                if not episode_info or has_server_entry(
                    episode_info.library, resolved_server, exists_media.server_type
                ):
                    continue
                episode_itemid = episode_item_ids.get(episode_number) or server_itemid
                detail_url = series_detail_url
                if resolved_server and episode_item_ids.get(episode_number):
                    detail_url = (
                        mediaserver_chain.get_play_url(
                            server=resolved_server,
                            item_id=cast(str, episode_itemid),
                        )
                        or series_detail_url
                    )
                library = episode_info.library or []
                episode_info.library = library
                library.append(
                    _SchemaSubscribeLibraryFileInfo(
                        storage=server_storage,
                        file_path=detail_url,
                        server=resolved_server,
                        server_type=exists_media.server_type,
                        itemid=(str(episode_itemid) if episode_itemid is not None else None),
                    )
                )

    def check_and_handle_existing_media(
        self, subscribe: SubscriptionSnapshot, meta: MetaBase, mediainfo: MediaInfo, mediakey: Union[str, int]
    ) -> Tuple[bool, Dict[Union[str, int], Dict[int, _SchemaNotExistMediaInfo]]]:
        """
        检查媒体是否已经存在，并根据情况执行相应的操作
        1. 查询缺失的媒体信息
        2. 判断是否已经下载完毕
        3. 根据媒体类型（电视剧或电影）执行不同的处理

        :param subscribe: 订阅信息对象
        :param meta: 媒体元数据
        :param mediainfo: 媒体信息
        :param mediakey: 媒体标识符
        :return: 是否已经全部下载或入库，以及按媒体键和季号组织的缺集范围
        """
        if isinstance(mediainfo, MusicInfo) and subscribe.music_type == MUSIC_ENTITY_ALBUM:
            subscribe = self._reconcile_music_album_progress(subscribe, mediainfo)
            if not subscribe.best_version and self._is_music_download_complete(subscribe, mediainfo, None):
                self.finish_subscribe_or_not(subscribe=subscribe, meta=meta, mediainfo=mediainfo)
                return True, {}

        subscribe = self._SubscribeChain__refresh_total_episode_before_completion(
            subscribe=subscribe,
            mediainfo=mediainfo,
            meta=meta,
            mediakey=mediakey,
        )

        exist_flag, no_exists = self.resolve_subscribe_missing(
            subscribe=subscribe,
            meta=meta,
            mediainfo=mediainfo,
            mediakey=mediakey,
        )

        # 如果已下载完毕，执行订阅完成操作
        if exist_flag:
            logger.info(f"{mediainfo.title_year} 已全部下载")
            clear_pending = getattr(DownloadChain(), "clear_pending_downloads_for_media", None)
            if callable(clear_pending):
                clear_pending(mediainfo)
            self.finish_subscribe_or_not(subscribe=subscribe, meta=meta, mediainfo=mediainfo, force=True)
            return True, no_exists

        # 手动下载不会写入订阅 note，检查到部分入库时也需同步卡片进度。
        if subscribe.type == MediaType.TV.value and not subscribe.best_version and no_exists:
            self._SubscribeChain__refresh_subscribe_progress_with_no_exists(
                subscribe=subscribe,
                no_exists=no_exists,
                scene="existing_media",
            )

        return False, no_exists
