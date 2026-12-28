"""
订阅候选准备、身份复核与资源匹配
"""

import copy
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any, Callable, Dict, List, Literal, Optional, cast

from app.application.configuration import get_configured_system_config
from app.application.mediaserver import MediaServerQueryDeferred
from app.application.subscription.activity import (
    current_activity_run,
    filter_torrents_with_activity,
    subscription_activity_scope,
)
from app.application.subscription.candidates import CandidateIndex, PackedMatchCandidate
from app.application.subscription.contract import (
    SubscriptionSnapshot,
    build_subscribe_meta,
    subscribe_media_key,
)
from app.application.subscription.execution import (
    SubscriptionExecutionAdmission,
    SubscriptionExecutionContext,
    SubscriptionExecutionLease,
)
from app.application.subscription.facts import FreshFactLease
from app.application.subscription.observability import MatchExecutionSummary, subscription_log_scope
from app.application.subscription.sitebudget import SubscriptionSearchCancelled
from app.application.torrent.download import TorrentHelper
from app.chain.media import MediaChain
from app.chain.subscribe.contract import _SubscribeOwnerBase
from app.chain.subscribe.identity import subscribe_recognize_kwargs
from app.chain.subscribe.metadata import apply_subscription_classification
from app.domain.context import (
    Context,
    MediaInfo,
    TorrentInfo,
)
from app.domain.meta.metabase import MetaBase
from app.domain.meta.words import WordsMatcher, is_global_custom_words_token
from app.domain.metainfo import MetaInfo
from app.runtime.features import media_enabled
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.schemas.media import resolve_media_identity
from app.schemas.types import (
    MediaType,
    SystemConfigKey,
)

_MatchOutcome = Literal["completed", "skipped", "failed"]
_MatchCandidate = Context | PackedMatchCandidate
_MatchSites = Iterable[tuple[str, list[Context]]]
_MatchGroups = Mapping[str, Sequence[_MatchCandidate]]


def _record_match_resource(context: Context, decision: str, reason: Optional[str] = None) -> None:
    """
    在已关联的业务候选边界记录判断，普通调用没有活动作用域时直接返回。
    """
    activity = current_activity_run()
    if activity:
        activity.resource(context, decision, reason)


def _should_reparse_torrent_meta(
    wordsmatcher: WordsMatcher,
    torrent_info: TorrentInfo,
    torrent_meta: MetaBase,
    custom_words_list: list[str],
) -> bool:
    """
    判断订阅自定义识别词是否需要对候选种子重新执行元数据识别。

    普通覆盖模式下仅在订阅规则命中原始标题或副标题时重算；包含 ``@global`` 时仅在预处理结果相对默认全局规则发生变化
    （或与候选缓存中的 ``org_string`` 不一致）时重算，避免仅命中全局规则的无关候选重复触发外部元数据查询。

    :param wordsmatcher: 识别词匹配器实例
    :param torrent_info: 候选种子原始信息
    :param torrent_meta: 候选种子当前缓存的解析元数据
    :param custom_words_list: 按行拆分的订阅自定义识别词列表
    :return: 需要按订阅识别词重新构造 ``MetaInfo`` 并识别媒体时返回 True
    """
    raw_title = torrent_info.title or torrent_meta.org_string or ""
    raw_subtitle = torrent_info.description
    if not hasattr(wordsmatcher, "prepare_with_subtitle"):
        _, apply_words = wordsmatcher.prepare(
            torrent_meta.org_string or raw_title,
            custom_words=custom_words_list,
        )
        return bool(apply_words)
    custom_title, custom_subtitle, apply_words = wordsmatcher.prepare_with_subtitle(
        raw_title, raw_subtitle, custom_words=custom_words_list
    )
    if not any(is_global_custom_words_token(word) for word in custom_words_list):
        return bool(apply_words)
    default_title, default_subtitle, _ = wordsmatcher.prepare_with_subtitle(
        raw_title, raw_subtitle
    )
    if (custom_title, custom_subtitle) != (default_title, default_subtitle):
        return True
    cached_org = getattr(torrent_meta, "org_string", None)
    return bool(apply_words and cached_org is not None and custom_title != cached_org)


def _record_filter_rejection(helper: TorrentHelper, context: Context, params: Dict[str, Any]) -> None:
    """
    由筛选组件 提供未满足条件的解释，兼容旧插件和测试替身。
    """
    explain = getattr(helper, "filter_torrent_reason", None)
    if explain and context.torrent_info:
        _record_match_resource(context, "rejected", explain(context.torrent_info, params))


def _record_match_downloads(downloads: Optional[List[Context]]) -> None:
    """
    仅累计下载链确认提交的资源，提交数量不代表下载或入库完成。
    """
    for download in downloads or []:
        _record_match_resource(download, "submitted")



def _report_match_progress(
    progress_callback: Optional[Callable[..., None]],
    summary: MatchExecutionSummary,
    *,
    value: float,
    text: str,
    current: Optional[int] = None,
) -> None:
    """
    发布 Match 进度，并始终携带真实的完成、跳过和失败计数。
    """
    if progress_callback:
        progress_callback(
            value=value,
            text=text,
            data=summary.as_data(current=current),
        )


def _match_stop_reason(context: SubscriptionExecutionContext) -> Optional[str]:
    """
    区分 Match 安全停止来自 TTL 还是取消请求。
    """
    if context.is_expired():
        return "ttl_timeout"
    if context.is_cancel_requested():
        return "cancelled"
    return None


def _match_result_reason(
    outcome: Optional[str],
    context: SubscriptionExecutionContext,
) -> Optional[str]:
    """
    为跳过结果补充停止边界或业务原因。
    """
    if outcome != "skipped":
        return None
    return _match_stop_reason(context) or "business_skip"


def _release_match_admission(
    admission: SubscriptionExecutionAdmission,
    lease: SubscriptionExecutionLease,
    subscription_id: int,
    summary: MatchExecutionSummary,
) -> None:
    """
    结束当前订阅资源检查，并记录未能恢复的状态。
    """
    if admission.release(lease):
        return
    summary.release_failures += 1
    logger.error(f"订阅 {subscription_id} 的搜索状态没有正常恢复，系统稍后会继续检查")


def _report_match_finished(
    progress_callback: Optional[Callable[..., None]],
    summary: MatchExecutionSummary,
) -> None:
    """
    按实际计数发布 Match 最终进度。
    """
    if not progress_callback:
        return
    final_text = "订阅资源检查完成"
    if summary.finished < summary.total:
        final_text = "订阅资源检查已停止，部分订阅这次未检查"
    elif summary.failed:
        final_text = "订阅资源检查结束，部分订阅没有完成"
    elif summary.skipped:
        final_text = "订阅资源检查完成，部分订阅这次未检查"
    _report_match_progress(progress_callback, summary, value=100, text=final_text)


def _is_title_match_allowed(
    mediainfo: MediaInfo,
    torrent_meta: MetaBase,
    torrent_info: TorrentInfo,
) -> bool:
    """
    判断识别不到作品的资源能否按标题或别名对上订阅目标。

    只有资源自身识别不到作品时才会走到这里，没有反证；无年份别名也按订阅目标处理，
    宁可偶尔下错同名作品，也不能让资源一直下不下来。
    """
    return TorrentHelper.match_torrent(
        mediainfo=mediainfo,
        torrent_meta=torrent_meta,
        torrent=torrent_info,
    )


def _get_media_id_match_source(mediainfo: Optional[MediaInfo]) -> str:
    """
    返回候选自身识别命中的明确媒体 ID 类型。
    """
    media_source, media_id = resolve_media_identity(media=mediainfo)
    if media_source and media_id:
        return str(media_source)
    return "unknown"


def _reconcile_candidate_media(
    target_mediainfo: MediaInfo,
    candidate_mediainfo: MediaInfo,
    torrent_meta: MetaBase,
    torrent_info: TorrentInfo,
    context: Context,
) -> Optional[MediaInfo]:
    """
    严格核对候选自身的媒体身份和类型，冲突时直接拒绝。

    同名真人、动漫及翻拍作品可能拥有相同标题、别名或年份，不能据此覆盖
    已识别出的不同媒体 ID。TMDB 的电影和电视剧数字 ID 也不可跨类型比较。

    :param target_mediainfo: 订阅目标媒体信息
    :param candidate_mediainfo: 候选自身的识别结果，通过时保留原对象
    :param torrent_meta: 为既有调用入口保留的标题元数据，不再用于覆盖候选身份
    :param torrent_info: 候选资源信息，用于记录拒绝原因
    :param context: 为既有调用入口保留的上下文，本方法不修改其匹配依据或媒体信息
    :return: 身份和类型未冲突的候选；冲突时返回 None
    """
    if candidate_mediainfo.type != target_mediainfo.type:
        logger.debug(
            f"{torrent_info.site_name} - {torrent_info.title} "
            f"媒体类型 {(candidate_mediainfo.type or MediaType.UNKNOWN).value} != "
            f"{(target_mediainfo.type or MediaType.UNKNOWN).value}，已跳过"
        )
        return None

    candidate_source, candidate_id = resolve_media_identity(media=candidate_mediainfo)
    target_source, target_id = resolve_media_identity(media=target_mediainfo)
    if candidate_id and (candidate_source, candidate_id) != (target_source, target_id):
        logger.debug(
            f"{torrent_info.site_name} - {torrent_info.title} 候选媒体ID与订阅目标不匹配："
            f"{candidate_source}:{candidate_id} != {target_source}:{target_id}，已跳过"
        )
        return None
    return candidate_mediainfo


def _prepare_subscription_match(
    owner: Any,
    subscribe: SubscriptionSnapshot,
    candidate_index: CandidateIndex[_MatchCandidate],
    fresh_fact_lease: FreshFactLease,
) -> Optional[
    tuple[MetaBase, MediaInfo, dict[str, list[_MatchCandidate]], List[str], List[int]]
]:
    """
    为单个订阅路由候选，并在本轮新鲜事实租约中加载媒体信息。
    """
    try:
        meta = build_subscribe_meta(subscribe)
    except ValueError:
        logger.error(f"订阅《{subscribe.name}》的媒体类型不受支持，暂时无法检查资源")
        return None
    domains = owner.site_repository.get_domains_by_ids(subscribe.sites) if subscribe.sites else []
    sub_sites = owner.get_sub_sites(subscribe)
    routed_torrents = candidate_index.route_for_match(
        subscribe,
        domains=set(domains) if domains else None,
        site_ids=set(sub_sites) if sub_sites else None,
    )
    if not routed_torrents:
        logger.debug(f"订阅 {subscribe.name} 本轮没有可能相关的资源，跳过资源匹配准备")
        return None
    mediainfo = fresh_fact_lease.get_or_load(
        subscribe,
        lambda: MediaChain().recognize_media(
            meta=meta,
            mtype=meta.type,
            **subscribe_recognize_kwargs(subscribe),
            episode_group=subscribe.episode_group,
            cache=False,
        ),
    )
    if not mediainfo:
        logger.warning(
            f"未识别到媒体信息，标题：{subscribe.name}，"
            f"媒体来源：{subscribe.media_source}，媒体 ID：{subscribe.media_id}"
        )
        return None
    mediainfo = apply_subscription_classification(mediainfo, subscribe)
    return meta, mediainfo, routed_torrents, domains, sub_sites


def _recognition_candidates(
    torrents: Dict[str, List[Context]], subscribes: list[SubscriptionSnapshot],
) -> Dict[str, List[Context]]:
    """
    外部重识别前按当前订阅的明确类型和标题季号裁剪未知身份候选。

    自定义识别词可能改变类型和季号，因此保留完整候选；未知类型、未标季、别名和年份差异
    同样保留。已经识别出的身份仍交给原有索引及严格匹配处理，不能用预筛替代身份复核。

    :param torrents: 按站点组织的共享资源，不修改输入及候选本身
    :param subscribes: 本轮实际需要匹配的活动订阅
    :return: 仍可能被当前订阅使用的候选，保持原站点及资源顺序
    """
    if not subscribes:
        return {}
    if any(subscribe.custom_words for subscribe in subscribes):
        return torrents
    scopes = {(CandidateIndex.normalize_media_type(subscribe.type), CandidateIndex.normalize_int(subscribe.season))
              for subscribe in subscribes}
    selected: Dict[str, List[Context]] = {}
    for domain, contexts in torrents.items():
        selected[domain] = []
        for context in contexts:
            meta = getattr(context, "meta_info", None)
            media = getattr(context, "media_info", None)
            if meta is None or (media and resolve_media_identity(media=media)[1]):
                selected[domain].append(context)
                continue
            media_type = CandidateIndex.normalize_media_type(getattr(meta, "type", None))
            seasons = CandidateIndex.meta_seasons(meta)
            if any((not media_type or not target_type or media_type == target_type)
                   and (not seasons or season is None or season in seasons) for target_type, season in scopes):
                selected[domain].append(context)
    return selected


def _prepare_match_torrents(
    torrents: Dict[str, List[Context]],
    changed: Optional[List[Context]] = None,
) -> Dict[str, List[Context]]:
    """
    预识别待匹配资源，并保留原上下文供后续订阅复用。

    :param torrents: 按站点组织的候选资源
    :param changed: 可选收集器，追加本轮重识别后状态发生变化的上下文，供调用方回写缓存
    :return: 按站点组织、已完成预识别的候选资源
    """
    processed_torrents: Dict[str, List[Context]] = {}
    for domain, contexts in torrents.items():
        if runtime_stop_state.is_system_stopped:
            break
        processed_torrents[domain] = []
        for context in contexts:
            if runtime_stop_state.is_system_stopped:
                break
            if context.torrent_info and getattr(context.torrent_info, "category", None) in (
                MediaType.MUSIC,
                MediaType.MUSIC.value,
            ):
                # 音乐 RSS 使用订阅目标做实体匹配，不应进入影视识别并累计失败次数。
                processed_torrents[domain].append(context)
                continue
            if context.torrent_info is None or context.meta_info is None:
                processed_torrents[domain].append(context)
                continue
            if (
                not context.media_info or not resolve_media_identity(media=context.media_info)[1]
            ) and context.media_recognize_fail_count < 3:
                logger.debug(
                    f"尝试重新识别种子：{context.torrent_info.title}，当前失败次数："
                    f"{context.media_recognize_fail_count}/3"
                )
                re_mediainfo = MediaChain().recognize_by_meta(
                    context.meta_info,
                    obtain_images=False,
                )
                if re_mediainfo:
                    re_mediainfo.clear()
                    context.media_info = re_mediainfo
                    context.match_source = _get_media_id_match_source(re_mediainfo)
                    context.candidate_recognized = bool(resolve_media_identity(media=re_mediainfo)[1])
                    context.media_info_is_target = False
                    context.media_recognize_fail_count = 0
                    logger.debug(f"种子 {context.torrent_info.title} 重新识别成功")
                    if changed is not None:
                        changed.append(context)
                else:
                    context.media_recognize_fail_count += 1
                    logger.debug(
                        f"种子 {context.torrent_info.title} 媒体识别失败，失败次数："
                        f"{context.media_recognize_fail_count}/3"
                    )
                    if changed is not None:
                        changed.append(context)
            elif context.media_recognize_fail_count >= 3:
                logger.debug(f"种子 {context.torrent_info.title} 已达到最大识别失败次数(3次)，跳过识别")
            processed_torrents[domain].append(context)
    return processed_torrents


def _restore_match_contexts(
    candidates: Iterable[_MatchCandidate], target: MediaInfo, *, use_custom_words: bool,
) -> Iterator[Context]:
    """
    按序恢复真实匹配需要的上下文。

    目标在本轮已重新识别。常规候选有明确的冲突身份时，完整匹配也会在类型、
    身份复核处跳过。自定义识别词可能改写身份，仍交给原有复核流程。
    """
    target_identity = resolve_media_identity(media=target)
    for candidate in candidates:
        if not isinstance(candidate, PackedMatchCandidate):
            yield candidate
            continue
        media = candidate.media_info
        if not use_custom_words and media and media.media_id and (
            media.type != target.type or (media.media_source, media.media_id) != target_identity
        ):
            continue
        yield candidate.unpack()


def _music_match_contexts(candidates: _MatchGroups) -> Iterator[Context]:
    """
    逐条恢复音乐候选，保留音乐筛选入口对旧字典调用的处理方式。
    """
    for contexts in candidates.values():
        for candidate in contexts:
            if not isinstance(candidate, PackedMatchCandidate):
                yield candidate
            elif candidate.torrent_info and candidate.torrent_info.category in (MediaType.MUSIC, MediaType.MUSIC.value):
                yield candidate.unpack()


class SubscribeMatchOwner(_SubscribeOwnerBase):
    """
    订阅候选准备、身份复核与资源匹配组件。
    """

    def _prepare_match_torrents(
        self,
        torrents: Dict[str, List[Context]],
    ) -> Dict[str, List[Context]]:
        """
        保留既有实例入口，委托模块级实现执行资源预识别，并把识别状态变化写回资源快照。
        """
        changed: List[Context] = []
        processed = _prepare_match_torrents(torrents, changed)
        self._persist_match_recognitions(changed, len(changed))
        return processed

    @staticmethod
    def _persist_match_recognitions(changed: Iterable[Context], count: int) -> None:
        """
        将本轮新增识别状态一次写回，失败时仍保留本轮已经得到的候选。
        """
        if not count:
            return
        # 资源链依赖站点模块，保留原来的延迟导入顺序。
        from app.chain.torrents import TorrentsChain  # pylint: disable=import-outside-toplevel

        try:
            saved = TorrentsChain().persist_recognition_state(changed)
            logger.debug(f"订阅匹配重识别状态已回写资源缓存：{saved}/{count} 条")
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.warning(f"订阅匹配重识别状态回写资源缓存失败：{err}")

    def _prepare_match_sites(
        self, sites: _MatchSites, subscribes: list[SubscriptionSnapshot], summary: MatchExecutionSummary,
    ) -> dict[str, list[PackedMatchCandidate]]:
        """
        逐站完成预识别和打包，进入下一站前放弃完整资源的长期引用。

        :param sites: 本轮固定来源的单站候选
        :param subscribes: 本轮活跃订阅
        :param summary: 保存原始站点和候选计数
        :return: 本轮路由所需的字段及可按条读取的候选
        """
        packed: dict[str, list[PackedMatchCandidate]] = {}
        updates: list[PackedMatchCandidate] = []
        if not subscribes:
            return packed
        for domain, contexts in sites:
            summary.site_count += 1
            summary.candidate_count += len(contexts)
            changed: list[Context] = []
            selected = _recognition_candidates({domain: contexts}, subscribes)
            prepared = _prepare_match_torrents(selected, changed)
            changed_ids = {id(context) for context in changed}
            records: list[PackedMatchCandidate] = []
            for context in prepared.get(domain, ()):
                record = PackedMatchCandidate.from_context(context)
                records.append(record)
                if id(context) in changed_ids:
                    updates.append(record)
            packed[domain] = records
            del selected, prepared, changed
            if runtime_stop_state.is_system_stopped:
                break
        self._persist_match_recognitions((row.unpack() for row in updates), len(updates))
        return packed

    def _record_empty_match(
        self,
        progress_callback: Optional[Callable[..., None]],
        mtype: Optional[str],
        site_facts: tuple[dict[str, object], ...],
        source: str,
    ) -> None:
        """
        为没有候选站点的检查保留活动记录和完成进度。
        """
        for subscribe in self.subscription_repository.list():
            if not media_enabled(subscribe.type):
                continue
            if subscribe.state not in {"R", "P"} or (mtype and subscribe.type != mtype):
                continue
            with subscription_activity_scope(getattr(self, "subscription_activity", None), subscribe, "refresh", source) as activity:
                activity.counts["sites"] = len(site_facts)
                activity.details["sites"] = cast(Any, list(site_facts))
                activity.details["reason"] = "本轮没有可供此订阅匹配的共享候选"
        logger.warn("当前没有可检查的订阅资源")
        if progress_callback:
            progress_callback(value=100, text="当前没有可检查的订阅资源")

    def match(
        self,
        torrents: Dict[str, List[Context]] | _MatchSites,
        progress_callback: Optional[Callable[..., None]] = None,
        *,
        mtype: Optional[str] = None,
        site_facts: tuple[dict[str, object], ...] = (),
        source: str = "automatic",
    ) -> None:
        """
        从缓存中匹配订阅，并自动下载。

        该入口保持订阅刷新、定时任务和插件调用的稳定签名，具体匹配流程由内部阶段执行。

        :param torrents: 旧插件可传入现成字典；宿主传入惰性的单站候选
        :param mtype: 可选媒体类型，省略时匹配所有类型
        :param site_facts: 本轮实际检查的站点摘要，插件直接匹配时可以省略
        """
        if isinstance(torrents, dict) and not torrents:
            self._record_empty_match(progress_callback, mtype, site_facts, source)
            return
        return self._run_match(
            torrents=torrents,
            progress_callback=progress_callback,
            mtype=mtype,
            site_facts=site_facts,
            source=source,
        )

    def _run_match(
        self,
        torrents: Dict[str, List[Context]] | _MatchSites,
        progress_callback: Optional[Callable[..., None]] = None,
        *,
        mtype: Optional[str] = None,
        site_facts: tuple[dict[str, object], ...] = (),
        source: str = "automatic",
    ) -> None:
        """
        从缓存中匹配订阅，并自动下载

        :param torrents: 按站点分组的资源上下文
        :param progress_callback: 订阅匹配进度更新回调
        :param mtype: 可选媒体类型，省略时匹配所有类型
        """
        if progress_callback:
            progress_callback(value=0, text="正在整理订阅资源 ...")

        lock_acquired = False
        summary = MatchExecutionSummary.from_candidates(torrents) if isinstance(torrents, dict) else MatchExecutionSummary()
        summary_started = False
        try:
            lock_acquired = self._acquire_run_lock("match", progress_callback)
            if not lock_acquired:
                return

            subscribes = [item for item in self.subscription_repository.list(self.get_states_for_search("R"))
                          if media_enabled(item.type)]
            if mtype is not None:
                subscribes = [subscribe for subscribe in subscribes if subscribe.type == mtype]
            processed_torrents: dict[str, list[Context]] | dict[str, list[PackedMatchCandidate]]
            if isinstance(torrents, dict):
                processed_torrents = self._prepare_match_torrents(_recognition_candidates(torrents, subscribes))
            elif subscribes:
                processed_torrents = self._prepare_match_sites(torrents, subscribes, summary)
                if not summary.site_count:
                    self._record_empty_match(progress_callback, mtype, site_facts, source)
                    return
            else:
                processed_torrents = {}
            candidate_index: CandidateIndex[_MatchCandidate] = CandidateIndex(processed_torrents)
            fresh_fact_lease = FreshFactLease()
            total_num = len(subscribes)
            summary.total = total_num
            logger.info(summary.start_log())
            summary_started = True
            if progress_callback:
                _report_match_progress(
                    progress_callback,
                    summary,
                    value=20,
                    text=f"资源整理完成，开始检查 {total_num} 个订阅 ...",
                )
            try:
                for index, listed_subscribe in enumerate(subscribes, start=1):
                    if runtime_stop_state.is_system_stopped:
                        break
                    if progress_callback:
                        _report_match_progress(
                            progress_callback,
                            summary,
                            value=20 + ((index - 1) / total_num * 80 if total_num else 80),
                            text=(f"正在检查订阅（{index}/{total_num}）{listed_subscribe.name} ..."),
                            current=listed_subscribe.id,
                        )
                    self._check_match_subscription(
                        listed_subscribe, processed_torrents, candidate_index,
                        fresh_fact_lease, summary, progress_callback, total_num, site_facts, source,
                    )
            finally:
                processed_torrents.clear()
                del candidate_index, processed_torrents
                subscribes.clear()
                del subscribes
                _report_match_finished(progress_callback, summary)
        finally:
            if summary_started:
                logger.info(summary.finish_log())
            if lock_acquired:
                self._match_lock.release()
                logger.debug(f"订阅资源检查已结束：{datetime.now()}")

    def _check_match_subscription(
        self,
        listed_subscribe: SubscriptionSnapshot,
        processed_torrents: _MatchGroups,
        candidate_index: CandidateIndex[_MatchCandidate],
        fresh_fact_lease: FreshFactLease,
        summary: MatchExecutionSummary,
        progress_callback: Optional[Callable[..., None]],
        total_num: int,
        site_facts: tuple[dict[str, object], ...] = (),
        source: str = "automatic",
    ) -> None:
        """
        在独立日志作用域内检查一个订阅并收口准入、异常和进度。
        """
        with subscription_log_scope(listed_subscribe.id, "rss", summary.run_id):
            logger.scoped_info(f"开始 RSS 资源检查：{listed_subscribe.name}，本轮共享候选 {summary.candidate_count} 个")
            outcome: Optional[str] = "skipped"
            reason: Optional[str] = "not_eligible"
            lease = self._subscription_execution_admission.try_acquire(
                subscription_id=listed_subscribe.id,
                operation="match",
                ttl_seconds=self._SUBSCRIPTION_EXECUTION_TTL,
            )
            if lease is None:
                reason = "admission_conflict"
                logger.debug(f"订阅 {listed_subscribe.name} 正在处理中，本次不再重复检查资源")
            else:
                current_subscribe = None
                execution_context = SubscriptionExecutionContext(
                    lease=lease,
                    admission=self._subscription_execution_admission,
                    cancel_requested=lambda: runtime_stop_state.is_system_stopped,
                    source=source,
                    refresh_sites=site_facts,
                    refresh_candidates=summary.candidate_count,
                )
                try:
                    current_subscribe = self.subscription_repository.get(listed_subscribe.id)
                    if current_subscribe is None:
                        logger.debug(f"订阅 {listed_subscribe.id} 已删除，本次不再检查资源")
                    elif current_subscribe.state not in {"R", "P"}:
                        logger.debug(f"订阅 {current_subscribe.name} 当前不需要检查资源，本次跳过")
                    elif execution_context.should_stop():
                        reason = _match_stop_reason(execution_context)
                        logger.debug(f"订阅 {current_subscribe.name} 的资源检查已停止")
                    else:
                        outcome = self._match_subscription(
                            subscribe=current_subscribe,
                            processed_torrents=processed_torrents,
                            candidate_index=candidate_index,
                            fresh_fact_lease=fresh_fact_lease,
                            execution_context=execution_context,
                        )
                        reason = _match_result_reason(outcome, execution_context)
                except SubscriptionSearchCancelled as err:
                    outcome = "skipped"
                    reason = _match_stop_reason(execution_context) or "cancelled"
                    logger.debug(f"订阅 {listed_subscribe.name} 的资源检查已停止：{str(err)}")
                except Exception as err:
                    outcome = "failed"
                    reason = "error"
                    subscribe_name = (
                        current_subscribe.name if current_subscribe is not None else listed_subscribe.name
                    )
                    logger.error(f"订阅 {subscribe_name} 检查资源时出错：{str(err)}", exc_info=True)
                finally:
                    _release_match_admission(
                        self._subscription_execution_admission,
                        lease,
                        listed_subscribe.id,
                        summary,
                    )
            summary.record(outcome, reason)
            logger.scoped_info(f"本轮 RSS 检查结束：{outcome}，原因：{reason or '正常结束'}；检查完成不代表订阅完成")
            _report_match_progress(
                progress_callback,
                summary,
                value=20 + (summary.finished / total_num * 80 if total_num else 80),
                text=(f"已检查订阅（{summary.finished}/{total_num}）"),
            )

    def _reconcile_pending_before_match(
        self,
        subscribe: SubscriptionSnapshot,
    ) -> Optional[SubscriptionSnapshot]:
        """
        单条订阅进入匹配前先核对其待确认提交；若已确认并完成订阅则返回 None。
        """
        reconciled = self.reconcile_pending_downloads(subscription_id=subscribe.id)
        if not reconciled.confirmed:
            return subscribe
        return cast(Optional[SubscriptionSnapshot], self.subscription_repository.get(subscribe.id))

    def _match_subscription(
        self,
        *,
        subscribe: SubscriptionSnapshot,
        processed_torrents: _MatchGroups,
        candidate_index: CandidateIndex[_MatchCandidate],
        fresh_fact_lease: FreshFactLease,
        execution_context: SubscriptionExecutionContext,
    ) -> _MatchOutcome:
        """
        在订阅准入边界调用单订阅 Match 执行。
        """
        with subscription_activity_scope(getattr(self, "subscription_activity", None), subscribe, "refresh", execution_context.source) as activity:
            activity.counts["discovered"] = execution_context.refresh_candidates or sum(len(items) for items in processed_torrents.values())
            activity.counts["sites"] = len(execution_context.refresh_sites) or len(processed_torrents)
            activity.details["sites"] = cast(Any, list(execution_context.refresh_sites))
            activity.details["candidate_scope"] = "shared"
            current = self._reconcile_pending_before_match(subscribe)
            if current is None:
                return "completed"
            try:
                result = self._execute_match(
                    subscribe=current, processed_torrents=processed_torrents,
                    candidate_index=candidate_index, fresh_fact_lease=fresh_fact_lease,
                    execution_context=execution_context,
                )
            except MediaServerQueryDeferred as pending:
                # 保留本轮候选计数和跳过原因，下一轮重新核对，不结算订阅或提交下载。
                activity.status = "not_submitted"
                activity.details["reason"] = str(pending)
                return "skipped"
            if result == "skipped":
                activity.status = "cancelled"
            return result

    def _execute_match(
        self,
        *,
        subscribe: SubscriptionSnapshot,
        processed_torrents: _MatchGroups,
        candidate_index: CandidateIndex[_MatchCandidate],
        fresh_fact_lease: FreshFactLease,
        execution_context: SubscriptionExecutionContext,
    ) -> _MatchOutcome:
        """
        在单条订阅准入期间完成匹配、下载和完成判定。

        候选推断的媒体类型与身份一并严格复核，复核通过后再应用目标季集范围。
        """
        if not media_enabled(subscribe.type) or execution_context.should_stop():
            return "skipped"
        logger.debug(f"开始匹配订阅，标题：{subscribe.name} ...")
        if subscribe.type == MediaType.MUSIC.value:
            execution_context.report_phase("matching")
            if not execution_context.should_stop():
                self._match_music_subscribe(
                    subscribe,
                    _music_match_contexts(processed_torrents),
                    execution_context=execution_context,
                )
                return "completed"
            return "skipped"
        mediakey = subscribe_media_key(subscribe)
        prepared = _prepare_subscription_match(
            self, subscribe, candidate_index, fresh_fact_lease
        )
        if prepared is None:
            return "completed"
        if execution_context.should_stop():
            return "skipped"
        meta, mediainfo, routed_torrents, domains, sub_sites = prepared

        # 如果媒体已存在或已下载完毕，跳过当前订阅处理
        exist_flag, no_exists = self.check_and_handle_existing_media(
            subscribe=subscribe, meta=meta, mediainfo=mediainfo, mediakey=mediakey
        )
        if exist_flag:
            return "completed"

        # 匹配前聚合多来源别名；清理大字段时保留匹配所需的标题合集。
        mediainfo = cast(MediaInfo, MediaChain().supplement_media_info(mediainfo) or mediainfo)
        auxiliary_names = list(getattr(mediainfo, "names", None) or [])
        mediainfo.clear()
        mediainfo.names = auxiliary_names

        if subscribe.custom_words:
            custom_words_list = subscribe.custom_words.split("\n")
        else:
            custom_words_list = None

        _match_context = []
        torrenthelper = TorrentHelper()
        systemconfig = get_configured_system_config()
        wordsmatcher = WordsMatcher()
        execution_context.report_phase("matching")
        for domain, contexts in routed_torrents.items():
            if runtime_stop_state.is_system_stopped or execution_context.should_stop():
                break
            if domains and domain not in domains:
                continue
            logger.debug(f"开始匹配站点：{domain}，共缓存了 {len(contexts)} 个种子...")
            for context in _restore_match_contexts(contexts, mediainfo, use_custom_words=bool(custom_words_list)):
                if runtime_stop_state.is_system_stopped or execution_context.should_stop():
                    break
                _context = copy.copy(context)
                torrent_meta = cast(MetaBase, _context.meta_info)
                torrent_mediainfo = _context.media_info
                torrent_info = cast(TorrentInfo, _context.torrent_info)

                # 不在订阅站点范围的不处理
                if sub_sites and torrent_info.site not in sub_sites:
                    logger.debug(f"{torrent_info.site_name} - {torrent_info.title} 不符合订阅站点要求")
                    continue

                # 有自定义识别词时，仅在实际改变候选预处理结果或命中专属规则时重新识别
                if custom_words_list and _should_reparse_torrent_meta(
                    wordsmatcher, torrent_info, torrent_meta, custom_words_list
                ):
                    logger.debug(
                        f"{torrent_info.site_name} - {torrent_info.title} 因订阅存在自定义识别词，重新识别元数据..."
                    )
                    torrent_meta = MetaInfo(
                        title=cast(str, torrent_info.title),
                        subtitle=torrent_info.description,
                        custom_words=custom_words_list,
                    )
                    _context.meta_info = torrent_meta
                    torrent_mediainfo = MediaChain().recognize_by_meta(
                        torrent_meta,
                        episode_group=subscribe.episode_group,
                        obtain_images=False,
                    )
                    if torrent_mediainfo:
                        torrent_mediainfo.clear()
                        _context.media_info = torrent_mediainfo
                        _context.match_source = _get_media_id_match_source(
                            torrent_mediainfo
                        )
                        _context.candidate_recognized = bool(
                            resolve_media_identity(media=torrent_mediainfo)[1]
                        )
                        _context.media_info_is_target = False

                # 如果仍然没有识别到媒体信息，尝试标题匹配
                if not torrent_mediainfo or not resolve_media_identity(media=torrent_mediainfo)[1]:
                    logger.debug(
                        f"{torrent_info.site_name} - {torrent_info.title} 重新识别失败，尝试通过标题匹配..."
                    )
                    if not _is_title_match_allowed(
                        mediainfo=mediainfo,
                        torrent_meta=torrent_meta,
                        torrent_info=torrent_info,
                    ):
                        continue
                    logger.debug(
                        f"{mediainfo.title_year} 通过标题匹配到可选资源：{torrent_info.site_name} - {torrent_info.title}"
                    )
                    torrent_mediainfo = mediainfo
                    _context.media_info = mediainfo
                    _context.match_source = "title"
                    _context.candidate_recognized = False
                    _context.media_info_is_target = True

                if torrent_mediainfo and resolve_media_identity(media=torrent_mediainfo)[1]:
                    torrent_mediainfo = self._SubscribeChain__reconcile_candidate_media(
                        target_mediainfo=mediainfo,
                        candidate_mediainfo=cast(MediaInfo, torrent_mediainfo),
                        torrent_meta=torrent_meta,
                        torrent_info=torrent_info,
                        context=_context,
                    )
                    if not torrent_mediainfo:
                        continue
                    match_source = _context.match_source
                    if match_source == "title":
                        # 标题兜底使用的是订阅目标 media_info，不能标记为候选自身识别结果。
                        _context.candidate_recognized = False
                        _context.media_info_is_target = True
                        match_label = "标题复核"
                    elif match_source == "unknown":
                        _context.match_source = _get_media_id_match_source(
                            torrent_mediainfo
                        )
                        _context.candidate_recognized = True
                        _context.media_info_is_target = False
                        match_label = "媒体ID"
                    else:
                        _context.candidate_recognized = True
                        _context.media_info_is_target = False
                        match_label = "媒体ID"
                    logger.debug(
                        f"{mediainfo.title_year} 通过{match_label}匹配到可选资源："
                        f"{torrent_info.site_name} - {torrent_info.title}"
                    )
                else:
                    continue

                _record_match_resource(_context, "rejected", "季、集范围不符合订阅")
                if torrent_mediainfo.type == MediaType.TV:
                    # 有多季的不要
                    if len(torrent_meta.season_list) > 1:
                        logger.debug(f"{torrent_info.title} 有多季，不处理")
                        continue
                    if torrent_meta.begin_season is not None:
                        if meta.begin_season != torrent_meta.begin_season:
                            logger.debug(f"{torrent_info.title} 季不匹配")
                            continue
                    elif meta.begin_season != 1:
                        logger.debug(f"{torrent_info.title} 季不匹配")
                        continue
                    if not subscribe.best_version:
                        # 不是缺失的剧集不要
                        if no_exists and no_exists.get(mediakey):
                            no_exists_info = no_exists.get(mediakey).get(subscribe.season)
                            if no_exists_info:
                                if (
                                    no_exists_info.episodes
                                    and torrent_meta.episode_list
                                    and not set(no_exists_info.episodes).intersection(
                                        set(torrent_meta.episode_list)
                                    )
                                ):
                                    logger.debug(
                                        f"{torrent_info.title} 对应剧集 {torrent_meta.episode_list} 未包含缺失的剧集"
                                    )
                                    _record_match_resource(_context, "rejected", "对应内容不在缺失范围内，已获取或无需补齐")
                                    continue
                    else:
                        if not self._SubscribeChain__is_full_season_best_version_resource(
                            meta=torrent_meta,
                            subscribe=subscribe,
                        ):
                            logger.debug(
                                f"{subscribe.name} 正在全集洗版，{torrent_info.title} 不是全集资源"
                            )
                            continue
                        # 洗版时，不符合订阅集数的不要
                        if meta.type == MediaType.TV and not self._is_episode_range_covered(
                            meta=torrent_meta,
                            subscribe=subscribe,
                        ):
                            logger.debug(
                                f"{subscribe.name} 正在洗版，{torrent_info.title} 不符合订阅集数范围"
                            )
                            continue

                _record_match_resource(_context, "rejected", "不符合订阅筛选条件")
                if not torrenthelper.filter_torrent(
                    torrent_info=torrent_info, filter_params=self.get_params(subscribe)
                ):
                    _record_filter_rejection(torrenthelper, _context, self.get_params(subscribe))
                    continue

                if subscribe.best_version:
                    rule_groups = subscribe.filter_groups or systemconfig.get(
                        SystemConfigKey.BestVersionFilterRuleGroups
                    )
                else:
                    rule_groups = subscribe.filter_groups or systemconfig.get(
                        SystemConfigKey.SubscribeFilterRuleGroups
                    )
                result = filter_torrents_with_activity(
                    self.filter_torrents, rule_groups=rule_groups, torrent_list=[torrent_info], mediainfo=torrent_mediainfo,
                )
                if result is not None and not result:
                    logger.debug(f"{torrent_info.title} 不匹配过滤规则")
                    continue

                # 洗版时，优先级小于已下载优先级的不要
                if subscribe.best_version:
                    if meta.type == MediaType.TV:
                        if not self._SubscribeChain__prepare_best_version_tv_candidate(
                            subscribe=subscribe,
                            context=_context,
                            priority=torrent_info.pri_order,
                        ):
                            _record_match_resource(_context, "rejected", "优先级未达到当前模式的升级条件")
                            logger.debug(
                                f"{subscribe.name} 正在洗版，{torrent_info.title} "
                                f"优先级未达到当前模式的升级条件"
                            )
                            continue
                    if (
                        meta.type != MediaType.TV
                        and subscribe.current_priority
                        and torrent_info.pri_order <= subscribe.current_priority
                    ):
                        _record_match_resource(_context, "rejected", "优先级低于或等于已下载版本")
                        logger.debug(
                            f"{subscribe.name} 正在洗版，{torrent_info.title} 优先级低于或等于已下载优先级"
                        )
                        continue

                logger.debug(f"{mediainfo.title_year} 匹配成功：{torrent_info.title}")
                torrent_mediainfo = apply_subscription_classification(
                    torrent_mediainfo,
                    subscribe,
                )
                _context.media_info = torrent_mediainfo
                if subscribe.episode_group:
                    torrent_mediainfo.episode_group = subscribe.episode_group
                _match_context.append(_context)
                _record_match_resource(_context, "qualified")

        if execution_context.should_stop():
            return "skipped"

        if not _match_context:
            logger.debug(f"{mediainfo.title_year} 未匹配到符合条件的资源")
            self.finish_subscribe_or_not(
                subscribe=subscribe, meta=meta, mediainfo=mediainfo, lefts=no_exists
            )
            return "completed"

        if execution_context.should_stop():
            return "skipped"

        logger.debug(f"{mediainfo.title_year} 匹配完成，共匹配到{len(_match_context)}个资源")
        downloads, lefts = self._SubscribeChain__download_best_version_with_full_pack_first(
            contexts=_match_context,
            no_exists=no_exists,
            subscribe=subscribe,
            mediakey=mediakey,
            username=subscribe.username,
            save_path=subscribe.save_path,
            downloader=subscribe.downloader,
            source=self.get_subscribe_source_keyword(subscribe),
            execution_context=execution_context,
        )

        _record_match_downloads(downloads)
        logger.scoped_info(f"本轮新增下载 {len(downloads or [])} 个")
        updated_subscribe = self.subscription_repository.get(subscribe.id)

        if updated_subscribe:
            self.finish_subscribe_or_not(
                subscribe=updated_subscribe,
                meta=meta,
                mediainfo=mediainfo,
                downloads=downloads,
                lefts=lefts,
            )
        return "completed"

    @staticmethod
    def _SubscribeChain__reconcile_candidate_media(
        target_mediainfo: MediaInfo,
        candidate_mediainfo: MediaInfo,
        torrent_meta: MetaBase,
        torrent_info: TorrentInfo,
        context: Context,
    ) -> Optional[MediaInfo]:
        """
        保留组合宿主的稳定私有调用入口。
        """
        return _reconcile_candidate_media(
            target_mediainfo=target_mediainfo,
            candidate_mediainfo=candidate_mediainfo,
            torrent_meta=torrent_meta,
            torrent_info=torrent_info,
            context=context,
        )

    @staticmethod
    def _SubscribeChain__get_media_id_match_source(
        mediainfo: Optional[MediaInfo],
    ) -> str:
        """
        保留组合宿主解析媒体 ID 匹配来源的稳定入口。
        """
        return _get_media_id_match_source(mediainfo)
