"""
订阅下载事实、缺失集与完成状态收敛
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple, Union, cast

from app.application.classification.reference import effective_classification_snapshot
from app.application.download import selection as _download_selection
from app.application.download.pending import (
    ConfirmedPendingDownload,
    PendingReconciliationResult,
)
from app.application.mediaserver import MediaServerQueryDeferred, MediaServerQueryError
from app.application.subscription.contract import (
    SubscriptionSnapshot,
    subscribe_media_key,
    subscribe_media_keys,
)
from app.application.subscription.mutation import SubscriptionActor
from app.application.subscription.observability import subscription_log_scope
from app.chain.download import DownloadChain
from app.chain.subscribe.contract import _SubscribeOwnerBase
from app.chain.subscribe.policy import SubscribePolicyOwner
from app.domain.context import (
    Context,
    MediaInfo,
    MusicInfo,
)
from app.domain.meta.metabase import MetaBase
from app.domain.music import music_album_download_matches
from app.runtime.log import logger
from app.schemas.common import JsonData
from app.schemas.event import SubscribeCompletionCheckEventData
from app.schemas.media import resolve_media_identity
from app.schemas.mediaserver import NotExistMediaInfo as _SchemaNotExistMediaInfo
from app.schemas.types import (
    MUSIC_ENTITY_ALBUM,
    ChainEventType,
    MediaType,
)


class SubscribeCompletionOwner(_SubscribeOwnerBase):
    """
    订阅下载事实、缺失集与完成状态收敛，作为 SubscribeChain 的单一职责组件。
    """

    def _SubscribeChain__update_movie_download_priority(
        self,
        subscribe: SubscriptionSnapshot,
        mediainfo: MediaInfo,
        downloads: Optional[List[Context]],
    ) -> SubscriptionSnapshot:
        """
        记录电影本轮下载资源优先级，用作后续电影洗版的起始质量状态。
        """
        if not downloads:
            return subscribe
        priorities = [
            item.torrent_info.pri_order
            for item in downloads
            if item.torrent_info is not None
        ]
        if not priorities:
            return subscribe
        priority = max(priorities)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if subscribe.type != MediaType.MOVIE.value:
            return subscribe

        updated = self._SubscribeChain__apply_subscribe_update(
            subscribe,
            {"current_priority": priority, "last_update": now},
            scene="movie_download",
        )
        if subscribe.best_version and priority != 100:
            # 正在洗版，更新资源优先级
            logger.info(f"{mediainfo.title_year} 正在洗版，更新资源优先级为 {priority}")
        return updated or subscribe

    def _SubscribeChain__finish_subscribe(
        self,
        subscribe: SubscriptionSnapshot,
        mediainfo: MediaInfo,
        meta: MetaBase,
    ) -> None:
        """
        完成订阅事务，并在提交成功后委托通知组件 投递副作用。
        """
        if subscribe.state == "P":
            return
        completion_event = self.eventmanager.send_event(
            ChainEventType.SubscribeCompletionCheck,
            SubscribeCompletionCheckEventData(
                subscribe=subscribe,
                mediainfo=mediainfo,
                meta=meta,
            ),
        )
        if completion_event and completion_event.event_data:
            completion_data: SubscribeCompletionCheckEventData = completion_event.event_data
            if completion_data.cancel:
                logger.info(f"{mediainfo.title_year} 完成被 [{completion_data.source}] 否决：{completion_data.reason}")
                return

        msgstr = "订阅" if not subscribe.best_version else "洗版"
        logger.info(f"{mediainfo.title_year} 完成{msgstr}")
        completion_message = self._SubscribeChain__build_completion_notification(
            subscribe=subscribe,
            mediainfo=mediainfo,
            meta=meta,
        )

        def notify() -> None:
            """
            提交成功后发送完成通知，保持历史消息 ABI。
            """
            self.post_message(completion_message)

        def notify_owned(owner_identity: str) -> None:
            """
            按完成事务核验的归属投递。
            """
            self.post_message(completion_message.model_copy(update={"subscription_owner_identity": owner_identity}))

        with self.subscription_completion_scope() as command:
            command.execute(
                subscribe_id=subscribe.id,
                subscribe_info=subscribe.to_dict(),
                mediainfo=mediainfo.to_dict(),
                notify=notify,
                report=self._SubscribeChain__report_completed,
                notification=completion_message.model_dump(mode="json"),
                notify_owned=notify_owned,
                classification_snapshot=effective_classification_snapshot(mediainfo),
            )

    def finish_subscribe_or_not(
        self,
        subscribe: SubscriptionSnapshot,
        meta: MetaBase,
        mediainfo: MediaInfo,
        downloads: Optional[List[Context]] = None,
        lefts: Optional[Dict[Union[int | str], Dict[int, _SchemaNotExistMediaInfo]]] = None,
        force: Optional[bool] = False,
    ) -> None:
        """
        判断是否应完成订阅
        """
        with subscription_log_scope(subscribe.id, "completion"):
            return self._evaluate_subscription_completion(subscribe, meta, mediainfo, downloads, lefts, force)

    def _evaluate_subscription_completion(
        self,
        subscribe: SubscriptionSnapshot,
        meta: MetaBase,
        mediainfo: MediaInfo,
        downloads: Optional[List[Context]] = None,
        lefts: Optional[Dict[Union[int | str], Dict[int, _SchemaNotExistMediaInfo]]] = None,
        force: Optional[bool] = False,
    ) -> None:
        """
        在所属订阅日志上下文内检查剩余内容并执行原有完成策略。
        """
        media_keys = subscribe_media_keys(subscribe)
        no_lefts = not lefts or not any(lefts.get(media_key) for media_key in media_keys)
        if downloads and meta.type == MediaType.TV:
            facts = self._SubscribeChain__record_subscribe_download_facts(
                subscribe=subscribe,
                mediainfo=mediainfo,
                downloads=downloads,
            )
            subscribe = facts["subscribe"]
        elif downloads and meta.type == MediaType.MUSIC:
            apply_update = self._SubscribeChain__apply_subscribe_update
            update_note = self._SubscribeChain__update_subscribe_note
            subscribe = _record_music_download_facts(apply_update, update_note, subscribe, downloads, mediainfo)
        elif downloads:
            subscribe = self._SubscribeChain__update_subscribe_note(
                subscribe=subscribe,
                downloads=downloads,
            )
        if downloads and meta.type == MediaType.MOVIE:
            subscribe = self._SubscribeChain__update_movie_download_priority(
                subscribe=subscribe,
                mediainfo=mediainfo,
                downloads=downloads,
            )
        if not subscribe.best_version:
            # 普通订阅先保存本次下载后剩余缺集，再判断是否完成。
            if meta.type == MediaType.TV:
                self._SubscribeChain__refresh_subscribe_progress_with_no_exists(
                    no_exists=lefts,
                    subscribe=subscribe,
                    touch_last_update=bool(downloads),
                    scene="download",
                )
            if (
                (no_lefts and meta.type == MediaType.TV)
                or (downloads and meta.type == MediaType.MOVIE)
                or (meta.type == MediaType.MUSIC and self._is_music_download_complete(subscribe, mediainfo, downloads))
                or force
            ):
                self._SubscribeChain__finish_subscribe(subscribe=subscribe, meta=meta, mediainfo=mediainfo)
            else:
                logger.info(f"{mediainfo.title_year} 未下载完整，继续订阅 ...")
            return

        if meta.type == MediaType.TV:
            self._SubscribeChain__refresh_subscribe_progress_with_no_exists(
                no_exists=lefts,
                subscribe=subscribe,
                touch_last_update=bool(downloads),
                scene="download",
            )
        if meta.type == MediaType.MUSIC and not self._is_music_download_complete(
            subscribe,
            mediainfo,
            downloads,
        ):
            logger.info(f"{mediainfo.title_year} 未下载完整，继续洗版 ...")
            return
        if self._SubscribeChain__is_best_version_complete(subscribe):
            self._SubscribeChain__finish_subscribe(subscribe=subscribe, meta=meta, mediainfo=mediainfo)
        elif not downloads:
            logger.info(f"{mediainfo.title_year} 继续洗版 ...")

    def reconcile_pending_downloads(
        self,
        *,
        target_keys: Optional[list[str]] = None,
        subscription_id: Optional[int] = None,
    ) -> PendingReconciliationResult:
        """
        核对待确认下载任务，并将刚在下载器确认的订阅提交收敛到订阅进度或完成状态。

        :param target_keys: 可选的媒体目标键列表
        :param subscription_id: 可选的订阅主键筛选条件
        :return: 本轮待确认核对结果
        """
        download_chain = DownloadChain()
        reconcile = getattr(download_chain, "reconcile_pending_downloads", None)
        if not callable(reconcile):
            return PendingReconciliationResult()
        result: PendingReconciliationResult = reconcile(
            target_keys=target_keys,
            subscription_id=subscription_id,
        )
        if result.confirmed:
            self.settle_confirmed_pending_downloads(result.confirmed)
        return result

    def settle_confirmed_pending_downloads(
        self,
        confirmed: Iterable[ConfirmedPendingDownload],
    ) -> int:
        """
        根据核对确认的待确认下载回执更新对应订阅的下载事实、剩余缺集与完成状态。

        :param confirmed: 已补齐下载历史的待确认核对回执集合
        :return: 成功执行订阅结算的条数
        """
        settled = 0
        for item in confirmed:
            if self._settle_single_confirmed_pending(item):
                settled += 1
        return settled

    def _settle_single_confirmed_pending(self, item: ConfirmedPendingDownload) -> bool:
        """
        对单条归属订阅的已确认待确认回执做身份核对并调用既有完成判断。
        """
        subscription_id = item.record.subscription_id
        if subscription_id is None:
            return False
        subscribe = self.subscription_repository.get(subscription_id)
        if subscribe is None:
            return False
        meta = item.context.meta_info
        mediainfo = item.context.media_info
        if meta is None or not isinstance(mediainfo, (MediaInfo, MusicInfo)):
            return False
        if not self._confirmed_pending_matches_subscribe(subscribe, mediainfo):
            return False
        if (
            subscribe.type == MediaType.MOVIE.value
            and subscribe.best_version
            and item.context.torrent_info is not None
            and (subscribe.current_priority or 0) >= (item.context.torrent_info.pri_order or 0)
        ):
            # 已有更高或同优先级洗版完成/推进时，不再用旧待确认任务覆写优先级。
            return False
        lefts = self._confirmed_pending_lefts(subscribe, meta, mediainfo, item)
        self.finish_subscribe_or_not(
            subscribe=subscribe,
            meta=meta,
            mediainfo=cast(MediaInfo, mediainfo),
            downloads=[item.context],
            lefts=lefts,
        )
        return True

    @staticmethod
    def _confirmed_pending_matches_subscribe(
        subscribe: SubscriptionSnapshot,
        mediainfo: MediaInfo | MusicInfo,
    ) -> bool:
        """
        确认待确认回执对应的媒体身份仍与当前订阅一致，防止订阅被修改为其他作品后误结算。
        """
        sub_source, sub_id = resolve_media_identity(media=subscribe)
        media_source, media_id = resolve_media_identity(media=mediainfo)
        if sub_id and media_id:
            return (sub_source, sub_id) == (media_source, media_id)
        return bool(subscribe.name and mediainfo.title and subscribe.name == mediainfo.title)

    def _confirmed_pending_lefts(
        self,
        subscribe: SubscriptionSnapshot,
        meta: MetaBase,
        mediainfo: MediaInfo | MusicInfo,
        item: ConfirmedPendingDownload,
    ) -> Optional[Dict[Union[int, str], Dict[int, _SchemaNotExistMediaInfo]]]:
        """
        为延迟确认的电视剧提交计算扣减后的剩余缺集；媒体库查询失败时保留缺集不误完成。
        """
        if subscribe.type != MediaType.TV.value or not isinstance(mediainfo, MediaInfo):
            return None
        mediakey = subscribe_media_key(subscribe)
        if mediakey is None:
            return None
        try:
            _exists, raw_missing = self.resolve_subscribe_missing(
                subscribe=subscribe,
                meta=meta,
                mediainfo=mediainfo,
                mediakey=mediakey,
            )
        except MediaServerQueryDeferred:
            return None
        except MediaServerQueryError as err:
            logger.warning(f"核对待确认任务时查询订阅 {subscribe.name} 媒体库失败，暂不扣减完成状态：{err}")
            return None
        missing_by_str: Dict[str, Dict[int, _SchemaNotExistMediaInfo]] = {
            str(key): value for key, value in raw_missing.items()
        }
        key_text = str(mediakey)
        seasons = missing_by_str.get(key_text)
        if not seasons:
            return cast(Dict[Union[int, str], Dict[int, _SchemaNotExistMediaInfo]], missing_by_str)
        covered_seasons = list(item.record.covered_seasons) or list(seasons)
        if not item.record.episodes:
            _download_selection.update_no_exists_seasons(missing_by_str, key_text, list(seasons), covered_seasons)
            return cast(Dict[Union[int, str], Dict[int, _SchemaNotExistMediaInfo]], missing_by_str)
        for season in covered_seasons:
            info = seasons.get(season)
            if info is None:
                continue
            needed = info.episodes or list(range(info.start_episode or 1, (info.total_episode or 0) + 1))
            _download_selection.update_no_exists_episodes(
                missing_by_str, key_text, season, needed, set(item.record.episodes),
            )
        return cast(Dict[Union[int, str], Dict[int, _SchemaNotExistMediaInfo]], missing_by_str)

    def reconcile_subscription_completion(
        self,
        subscribe: SubscriptionSnapshot,
        meta: MetaBase,
        mediainfo: MediaInfo,
    ) -> bool:
        """
        使用已取得的新鲜媒体事实独立对账订阅完成状态。

        媒体库查询失败时返回未完成，不把未知状态当作已完成。
        """
        mediakey = subscribe_media_key(subscribe)
        try:
            completed, _no_exists = self.check_and_handle_existing_media(
                subscribe=subscribe,
                meta=meta,
                mediainfo=mediainfo,
                mediakey=mediakey,
            )
        except MediaServerQueryDeferred:
            return False
        except MediaServerQueryError as err:
            logger.warning(f"订阅 {subscribe.name} 媒体库查询失败，本轮不对账完成状态：{err}")
            return False
        return bool(completed)

    def _SubscribeChain__update_subscribe_note(
        self,
        subscribe: SubscriptionSnapshot,
        downloads: Optional[List[Context]],
    ) -> SubscriptionSnapshot:
        """
        更新已下载信息到note字段
        """
        if not downloads:
            return subscribe
        note = []
        if subscribe.note:
            note = subscribe.note or []
        for context in downloads:
            meta = context.meta_info
            mediainfo = context.media_info
            if meta is None or not isinstance(mediainfo, (MediaInfo, MusicInfo)):
                continue
            subscribe_source, subscribe_media_id = resolve_media_identity(media=subscribe)
            media_source, media_id = resolve_media_identity(media=mediainfo)
            if (
                subscribe_source != media_source
                or not subscribe_media_id
                or not media_id
                or subscribe_media_id != media_id
            ):
                continue
            items: list[int] = []
            if mediainfo.type == MediaType.TV:
                # 电视剧有集数，使用 episode_list
                items = meta.episode_list
            elif mediainfo.type == MediaType.MOVIE:
                # 电影只有一个条目，设置为 [1]
                items = [1]
            elif mediainfo.type == MediaType.MUSIC:
                # 单曲任一成功任务即可完成；专辑由独立音轨事实记录，不写入 note。
                if getattr(subscribe, "music_type", None) != MUSIC_ENTITY_ALBUM:
                    items = [1]
            if not items:
                continue
            # 合并已下载的集数或电影项（去重）
            note = list(set(note).union(set(items)))
        if note:
            updated = self._SubscribeChain__apply_subscribe_update(
                subscribe,
                {"note": list[JsonData](note)},
                scene="download_note",
            )
            return updated or subscribe
        return subscribe

    @staticmethod
    def _SubscribeChain__get_downloaded(subscribe: SubscriptionSnapshot) -> List[int]:
        """
        获取已下载过的集数或电影。

        洗版分支只返回 priority==100 的完成集；priority<100 的集仍要继续搜索更高
        优先级版本，不能并入返回值（会让下游把 pending 减空、订阅卡死）。
        note 由非洗版分支消费，用于洗版关闭后的迁移读取。
        """
        if subscribe.best_version:
            if subscribe.type == MediaType.TV.value:
                completed = SubscribePolicyOwner._SubscribeChain__get_best_version_completed_episodes(subscribe)
                if completed:
                    logger.info(f"订阅 {subscribe.name} 第{subscribe.season}季 已完成洗版剧集：{completed}")
                return completed
            return []
        note = subscribe.note or []
        if not note:
            return []
        # 针对 TV 类型，返回已下载的集数
        if subscribe.type == MediaType.TV.value:
            logger.info(f"订阅 {subscribe.name} 第{subscribe.season}季 已下载集数：{note}")
            return note
        # 针对 Movie/Music 类型，直接返回已下载的单项内容
        if subscribe.type in (MediaType.MOVIE.value, MediaType.MUSIC.value):
            logger.info(f"订阅 {subscribe.name} 已下载内容：{note}")
            return note
        return []

    def _SubscribeChain__apply_subscribe_update(
        self,
        subscribe: SubscriptionSnapshot,
        update_data: Mapping[str, JsonData],
        *,
        scene: str = "progress",
        rebase: Optional[Callable[[SubscriptionSnapshot], dict[str, JsonData]]] = None,
    ) -> SubscriptionSnapshot:
        """
        写入订阅字段并同步当前内存对象，保证后续事件和判断读取最终快照。

        :param rebase: 可选合并函数，事务内基于锁定重读的最新订阅重新计算写入字段
        """
        if not update_data:
            return subscribe
        # 仅在需要事务内合并时传入 rebase，保持既有调用方与替身的参数合同不变
        extra: dict[str, Any] = {"rebase": rebase} if rebase is not None else {}
        with self.sync_subscription_mutation_scope() as mutation:
            change = mutation.update(
                subscribe.id,
                dict(update_data),
                SubscriptionActor(name="chain", is_superuser=True),
                existing=subscribe,
                scene=scene,
                **extra,
            )
        return change.snapshot if change else subscribe

    def _SubscribeChain__download_facts_rebase(
        self,
        covered_episodes: set[int],
        written_priorities: Mapping[str, int],
        update_data: Mapping[str, Any],
    ) -> Callable[[SubscriptionSnapshot], dict[str, JsonData]]:
        """
        构造下载事实的事务内合并函数：已下载集合取并集、单集优先级与整体优先级只升不降。

        下载事实只会增加覆盖集数、提升优先级，因此在最新快照上合并本轮增量即可保留
        其他执行线程在读取旧快照之后提交的进度，不会把它们覆盖回旧值。
        """

        def rebase(current: SubscriptionSnapshot) -> dict[str, JsonData]:
            payload: dict[str, JsonData] = {}
            if covered_episodes:
                note = {int(episode) for episode in current.note or [] if str(episode).isdigit()}
                payload["note"] = cast(JsonData, sorted(note | covered_episodes))
                if current.type == MediaType.TV.value:
                    priority = dict(self._SubscribeChain__get_episode_priority(current))
                    for episode_key, value in written_priorities.items():
                        if priority.get(episode_key) is None or value > priority[episode_key]:
                            priority[episode_key] = value
                    payload["episode_priority"] = cast(JsonData, priority)
                payload["last_update"] = update_data.get("last_update")
            new_priority = update_data.get("current_priority")
            if isinstance(new_priority, int) and new_priority > (current.current_priority or 0):
                payload["current_priority"] = new_priority
            return payload

        return rebase

    def _SubscribeChain__record_subscribe_download_facts(
        self,
        subscribe: SubscriptionSnapshot,
        *,
        mediainfo: MediaInfo,
        downloads: Optional[List[Context]],
    ) -> Dict[str, Any]:
        """
        记录主程序本轮下载产生的订阅事实，并返回本轮覆盖摘要。
        """
        if not downloads:
            return {
                "episodes": [],
                "fields": [],
                "updated": False,
                "subscribe": subscribe,
            }

        covered_episodes = set()
        written_priorities: Dict[str, int] = {}
        used_full_coverage_fallback = False
        episode_priority = self._SubscribeChain__get_episode_priority(subscribe)
        note_set = {int(episode) for episode in subscribe.note or [] if str(episode).isdigit()}
        update_data: Dict[str, Any] = {}

        for download in downloads:
            media = cast(Union[MediaInfo, MusicInfo], download.media_info)
            subscribe_identity = resolve_media_identity(media=subscribe)
            media_identity = resolve_media_identity(media=media)
            if subscribe_identity != media_identity:
                continue

            if subscribe.type == MediaType.MOVIE.value and media.type == MediaType.MOVIE:
                note_set.add(1)
                covered_episodes.add(1)
                continue

            if subscribe.type != MediaType.TV.value or media.type != MediaType.TV:
                continue

            selected_episodes = getattr(download, "selected_episodes", None)
            if selected_episodes:
                episodes = selected_episodes
            elif download.meta_info and download.meta_info.episode_list:
                episodes = download.meta_info.episode_list
            elif download.confirmed_full_coverage:
                episodes = self._SubscribeChain__get_best_version_target_episodes(subscribe)
                used_full_coverage_fallback = True
            else:
                episodes = []

            valid_episodes = []
            for episode in episodes:
                try:
                    episode_number = int(episode)
                except (TypeError, ValueError):
                    continue
                if episode_number not in self._SubscribeChain__get_best_version_target_episodes(subscribe):
                    continue
                valid_episodes.append(episode_number)
            if not valid_episodes:
                continue

            priority = cast(Any, download.torrent_info).pri_order
            if (
                self._SubscribeChain__is_full_best_version_enabled(subscribe)
                and download.confirmed_full_coverage
                and isinstance(priority, int)
                and not isinstance(priority, bool)
                and priority > (subscribe.current_priority or 0)
            ):
                update_data["current_priority"] = priority
            for episode_number in valid_episodes:
                note_set.add(episode_number)
                covered_episodes.add(episode_number)
                episode_key = str(episode_number)
                old_priority = episode_priority.get(episode_key)
                if (
                    isinstance(priority, int)
                    and not isinstance(priority, bool)
                    and (old_priority is None or priority > old_priority)
                ):
                    episode_priority[episode_key] = priority
                    written_priorities[episode_key] = priority

        if covered_episodes:
            update_data["note"] = sorted(note_set)
            if subscribe.type == MediaType.TV.value:
                update_data["episode_priority"] = episode_priority
            update_data["last_update"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if update_data:
            subscribe = self._SubscribeChain__apply_subscribe_update(
                subscribe,
                update_data,
                rebase=self._SubscribeChain__download_facts_rebase(
                    covered_episodes, written_priorities, update_data,
                ),
            )
            logger.info(
                f"{mediainfo.title_year} 订阅 {subscribe.id} 第 {subscribe.season} 季记录下载事实："
                f"mode=best_version:{subscribe.best_version},full:{subscribe.best_version_full}，"
                f"covered_episodes={sorted(covered_episodes)}，episode_priority={written_priorities}，"
                f"confirmed_full_coverage_fallback={used_full_coverage_fallback}"
            )
        return {
            "episodes": sorted(covered_episodes),
            "fields": list(update_data),
            "updated": bool(update_data),
            "subscribe": subscribe,
        }

    @staticmethod
    def _SubscribeChain__get_subscribe_no_exits(
        subscribe_name: str,
        no_exists: Dict[Union[int, str], Dict[int, _SchemaNotExistMediaInfo]],
        mediakey: Union[str, int],
        begin_season: int,
        total_episode: Optional[int],
        start_episode: Optional[int],
        downloaded_episodes: Optional[List[int]] = None,
    ) -> Tuple[bool, Dict[Union[int, str], Dict[int, _SchemaNotExistMediaInfo]]]:
        """
        根据订阅开始集数和总集数，结合TMDB信息计算当前订阅的缺失集数

        :param subscribe_name: 订阅名称
        :param no_exists: 缺失季集列表
        :param mediakey: TMDB ID或豆瓣ID
        :param begin_season: 开始季
        :param total_episode: 订阅设定总集数
        :param start_episode: 订阅设定开始集数
        :param downloaded_episodes: 已下载集数；None 按空集数处理
        """
        # 用订阅限定的总集数和起始集裁剪缺集范围。
        if not no_exists or not no_exists.get(mediakey):
            return False, no_exists
        no_exists_item = no_exists[mediakey]
        if total_episode or start_episode:
            logger.info(f"订阅 {subscribe_name} 设定的开始集数：{start_episode}、总集数：{total_episode}")
            no_exist_season = no_exists_item.get(begin_season)
            if no_exist_season:
                episode_list = no_exist_season.episodes
                total = no_exist_season.total_episode
                start = no_exist_season.start_episode

                if not episode_list:
                    start_episode = start_episode or start
                    total_episode = total_episode or total
                    original_start = start if start is not None else 1
                    # 空集列表会被下载链解释为整季下载；当订阅开始集裁掉季初范围时，需要转成显式集数。
                    if start_episode and total_episode and start_episode > original_start:
                        episodes = list(range(start_episode, total_episode + 1))
                        if not episodes:
                            return True, {}
                    else:
                        episodes = []
                else:
                    if not start_episode and not total_episode:
                        return False, no_exists
                    if not start_episode:
                        start_episode = start
                    if not total_episode:
                        total_episode = total
                    effective_start = start_episode if start_episode is not None else (start or 1)
                    effective_total = total_episode if total_episode is not None else (total or effective_start - 1)
                    new_episodes = list(range(max(effective_start, start or effective_start), effective_total + 1))
                    episodes = list(set(episode_list).intersection(set(new_episodes)))
                    # 交集为空时，说明订阅的剧集均已入库
                    if not episodes:
                        return True, {}
                no_exists[mediakey][begin_season] = _SchemaNotExistMediaInfo(
                    season=begin_season,
                    episodes=episodes,
                    total_episode=total_episode,
                    start_episode=start_episode,
                    require_complete_coverage=no_exist_season.require_complete_coverage,
                )
        # 根据订阅已下载集数更新缺失集数
        if downloaded_episodes:
            logger.info(f"订阅 {subscribe_name} 已下载集数：{downloaded_episodes}")
            no_exist_season = no_exists_item.get(begin_season)
            if no_exist_season:
                episode_list = no_exist_season.episodes
                total = no_exist_season.total_episode
                start = no_exist_season.start_episode
                if not episode_list:
                    episode_list = list(range(start or 1, (total or (start or 1) - 1) + 1))
                episodes = list(set(episode_list).difference(set(downloaded_episodes)))
                # 如果存在已下载剧集，则差集为空时，说明所有均已存在
                if not episodes:
                    return True, {}
                no_exists[mediakey][begin_season] = _SchemaNotExistMediaInfo(
                    season=begin_season,
                    episodes=episodes,
                    total_episode=total,
                    start_episode=start,
                    require_complete_coverage=no_exist_season.require_complete_coverage,
                )
            else:
                start = start_episode or 1
                effective_start = start or 1
                effective_total = total_episode or (effective_start - 1)
                episodes = list(set(range(effective_start, effective_total + 1)).difference(set(downloaded_episodes)))
                # 如果存在已下载剧集，则差集为空时，说明所有均已存在
                if not episodes:
                    return True, {}
                no_exists[mediakey][begin_season] = _SchemaNotExistMediaInfo(
                    season=begin_season,
                    episodes=episodes,
                    total_episode=total_episode,
                    start_episode=start,
                    require_complete_coverage=False,
                )
        logger.info(f"订阅 {subscribe_name} 缺失剧集数更新为：{no_exists}")
        return False, no_exists


def _record_music_download_facts(
        apply_update: Callable[..., SubscriptionSnapshot],
        update_note: Callable[..., SubscriptionSnapshot],
        subscribe: SubscriptionSnapshot,
        downloads: Optional[List[Context]],
        mediainfo: Union[MediaInfo, MusicInfo],
) -> SubscriptionSnapshot:
    """
    合并经专辑身份校验的曲目；仅完整入库证据可调整发行版完成上界。
    """
    if not downloads:
        return subscribe
    if getattr(subscribe, "music_type", None) != MUSIC_ENTITY_ALBUM:
        return update_note(subscribe=subscribe, downloads=downloads)

    if not isinstance(mediainfo, MusicInfo):
        return subscribe
    downloaded_tracks = {
        item
        for item in (getattr(subscribe, "downloaded_tracks", None) or [])
        if isinstance(item, str) and item
    }
    total_tracks = subscribe.total_tracks
    for context in downloads:
        media = context.media_info
        if not media or media.type != MediaType.MUSIC:
            continue
        if not music_album_download_matches(mediainfo, context):
            logger.warning(
                f"订阅 {subscribe.id} 丢弃专辑曲目事实：目标={resolve_media_identity(media=mediainfo)}，"
                f"目标发行组={mediainfo.musicbrainz_release_group_id}，发行={mediainfo.musicbrainz_release_id}，"
                f"资源={resolve_media_identity(media=media)}，发行组={getattr(media, "musicbrainz_release_group_id", None)}，"
                f"资源发行={getattr(media, "musicbrainz_release_id", None)}，曲目键数={len(context.music_track_keys or [])}"
            )
            continue
        if context.confirmed_full_coverage and context.music_track_keys:
            # 此标志由入库标签/CUE 的逐盘完整校验产生，不能由种子标题或文件数量设置。
            total_tracks = len(set(context.music_track_keys))
            downloaded_tracks = set(context.music_track_keys)
            break
        downloaded_tracks.update(
            item
            for item in (getattr(context, "music_track_keys", None) or [])
            if isinstance(item, str) and item
        )
    if not downloaded_tracks:
        return subscribe

    updated = apply_update(
        subscribe,
        {
            "downloaded_tracks": sorted(downloaded_tracks),
            "total_tracks": total_tracks,
            "last_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
        scene="music_download_tracks",
    )
    logger.info(
        f"订阅 {subscribe.name} 记录已下载专辑曲目："
        f"{len(downloaded_tracks)}/{total_tracks or 0}"
    )
    return updated or subscribe
