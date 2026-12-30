"""
按缺集范围选择资源并编排批量下载。
"""

import copy
import inspect
from typing import TYPE_CHECKING, Callable, Dict, List, Literal, Optional, Set, Tuple, TypedDict, cast

from app.application.download import selection as _selection
from app.application.download.admission import SubscriptionDownloadGovernance
from app.application.download.pending import (
    ConfirmedPendingDownload,
    DownloadPendingSnapshot,
    pending_blocked_tv_scope,
)
from app.application.torrent.download import TorrentHelper
from app.chain.download.contract import _DownloadOwnerBase
from app.domain import episode as episode_rules
from app.domain import torrent as torrent_rules
from app.domain.context import (
    Context,
)
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.schemas.download import ExistingTaskRejection, is_unconfirmed_download_message
from app.schemas.mediaserver import NotExistMediaInfo
from app.schemas.types import (
    MediaType,
    NotificationChannel,
)

if TYPE_CHECKING:
    from app.application.download.failures import DownloadFailureSnapshot


def _new_torrent_helper() -> TorrentHelper:
    """
    构造保留动态初始化行为但具有静态返回类型的种子助手。
    """
    factory = cast(Callable[[], TorrentHelper], TorrentHelper)
    return factory()


def _accepts_keyword(func: Callable[..., object], name: str) -> bool:
    """
    判断可调用对象能否接受指定的关键字参数，用于兼容插件替换的旧签名下载入口。

    :param func: 待调用的对象
    :param name: 关键字参数名
    :return: 签名里有该参数或 ``**kwargs`` 时返回 True；读不到签名时返回 False，按旧签名调用
    """
    try:
        parameters = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        or (parameter.name == name and parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
        ))
        for parameter in parameters
    )

class DownloadBatchOwner(_DownloadOwnerBase):
    """
    按缺集范围选择资源并编排批量下载。
    """

    def batch_download(
            self,
            contexts: List[Context],
            no_exists: Optional[Dict[str, Dict[int, NotExistMediaInfo]]] = None,
            save_path: Optional[str] = None,
            channel: Optional[NotificationChannel] = None,
            source: Optional[str] = None,
            userid: Optional[str] = None,
            username: Optional[str] = None,
            downloader: Optional[str] = None,
            custom_words: Optional[str] = None, governance: Optional[SubscriptionDownloadGovernance] = None,
            allowed_episodes: Optional[Set[int]] = None,
    ) -> Tuple[
        List[Context],
        Optional[Dict[str, Dict[int, NotExistMediaInfo]]],
    ]:
        """
        兼容批量下载公开入口，委托给内部候选匹配阶段。

        该签名被订阅链、消息入口和插件调用；内部策略拆分不改变候选排序、失败冷却、
        完整覆盖判断或剩余缺集的返回结构。
        allowed_episodes 限制本次调用的电视剧集数，在插件替换候选后仍生效；None 沿用
        既有行为，空集合拒绝所有剧集，候选自身的限制只会进一步收窄范围。
        """
        return self._execute_batch_download(
            contexts=contexts,
            no_exists=no_exists,
            save_path=save_path,
            channel=channel,
            source=source,
            userid=userid,
            username=username,
            downloader=downloader,
            custom_words=custom_words, governance=governance, allowed_episodes=allowed_episodes,
        )

    def _execute_batch_download(self,
                                contexts: List[Context],
                                no_exists: Optional[Dict[str, Dict[int, NotExistMediaInfo]]] = None,
                                save_path: Optional[str] = None,
                                channel: Optional[NotificationChannel] = None,
                                source: Optional[str] = None,
                                userid: Optional[str] = None,
                                username: Optional[str] = None,
                                downloader: Optional[str] = None,
                                custom_words: Optional[str] = None,
                                governance: Optional[SubscriptionDownloadGovernance] = None,
                                allowed_episodes: Optional[Set[int]] = None,
                                ) -> Tuple[
        List[Context],
        Optional[Dict[str, Dict[int, NotExistMediaInfo]]],
    ]:
        """
        根据缺失数据，自动种子列表中组合择优下载

        :param contexts:  资源上下文列表
        :param no_exists:  缺失的剧集信息
        :param save_path:  保存路径, 支持<storage>:<path>, 如rclone:/MP, smb:/server/share/Movies等
        :param channel:  通知渠道
        :param source:  来源（消息通知、订阅、手工下载等）
        :param userid:  用户ID
        :param username: 调用下载的用户名/插件名
        :param downloader: 下载器
        :param custom_words: 下载来源自定义词
        :param governance: 订阅取消与下载器副作用边界
        :param allowed_episodes: 本批电视剧允许集数，在资源选择事件之后与候选限制取交集
        :return: 已下载资源列表及剩余缺集，键格式为 no_exists[source:id]
        """
        missing = no_exists if no_exists is not None else {}
        options = _BatchDownloadOptions(
            save_path=save_path, channel=channel, source=source, userid=userid,
            username=username, downloader=downloader, custom_words=custom_words,
            governance=governance,
        )
        batch = _BatchDownloadRun(self, contexts, missing, options, allowed_episodes)
        batch.run()
        return batch.downloaded, None if no_exists is None else missing


class _BatchDownloadOptions(TypedDict):
    """
    各阶段原样传递给单资源下载的调用参数，包括订阅副作用治理边界。

    :ivar save_path: 指定保存路径，可含 storage:path 前缀；None 时按目录规则选择
    :ivar channel: 用于反馈下载结果的通知渠道，None 表示未指定
    :ivar source: 下载请求的业务或消息入口来源标识
    :ivar userid: 接收下载结果通知的用户标识，未指定时为 None
    :ivar username: 发起下载的用户名或插件名称，用于历史归属和诊断
    :ivar downloader: 指定下载器配置名称，None 时按站点或系统配置选择
    :ivar custom_words: 附加的下载来源识别词，None 表示不附加
    :ivar governance: 订阅取消与下载器副作用准入边界，None 表示普通下载调用
    """

    save_path: Optional[str]
    channel: Optional[NotificationChannel]
    source: Optional[str]
    userid: Optional[str]
    username: Optional[str]
    downloader: Optional[str]
    custom_words: Optional[str]
    governance: Optional[SubscriptionDownloadGovernance]


class _BatchDownloadRun:
    """
    单次批量调用的状态；候选、失败冷却与缺集记账不保存在共享 Chain 上。
    """

    def __init__(
            self, owner: _DownloadOwnerBase, contexts: List[Context],
            no_exists: Dict[str, Dict[int, NotExistMediaInfo]], options: _BatchDownloadOptions,
            allowed_episodes: Optional[Set[int]],
    ) -> None:
        """
        隔离本批候选、集数限制及失败记账，避免共享下载链串扰。
        """
        self.owner = owner
        self.contexts = contexts
        self.no_exists = no_exists
        self.options = options
        self.allowed_episodes = set(allowed_episodes) if allowed_episodes is not None else None
        self.downloaded: List[Context] = []
        self.failures: Dict[str, Optional[DownloadFailureSnapshot]] = {}
        # 本批内已被下载器以"只针对这几集"的原因拒绝的（候选, 目标集），见 _submit。候选按对象身份（id）区分：
        # 本批始终持有这些 Context，身份在批内稳定；资源指纹在缺少媒体或资源身份时为空，不能作这里的键。
        self.target_failures: Set[Tuple[int, frozenset[int]]] = set()
        # 本批开始前核对得到的仍待确认与刚确认转正记录，以及本批内新产生的电视剧待确认范围。
        self.pending_records: tuple[DownloadPendingSnapshot, ...] = ()
        self.confirmed_pending: tuple[ConfirmedPendingDownload, ...] = ()
        self.unconfirmed_seasons: Set[Tuple[str, int]] = set()
        self.unconfirmed_episodes: Set[Tuple[str, int, int]] = set()
        # 最近一次种子预读是否拿到磁力链；磁力链无法预读文件清单，但不应按普通下载失败冷却。
        self._last_torrent_probe_was_magnet = False
        words = options["custom_words"]
        self.custom_words = words.splitlines() if words else None

    def run(self) -> None:
        """
        只准备一次候选，先核对关联待确认提交，再依次匹配电影/音乐、整季、完整集和拆包补集。
        """
        self.contexts, self.failures = self.owner._prepare_batch_download_contexts(
            contexts=self.contexts,
            downloader=self.options["downloader"], source=self.options["source"],
        )
        # 插件可替换整个候选列表，批次范围必须独立保留并作用于最终候选。
        if self.allowed_episodes is not None:
            for context in self.contexts:
                if context.media_info and context.media_info.type == MediaType.TV:
                    context.allowed_episodes = _selection.apply_allowed_episodes(self.allowed_episodes, context)
        self._reconcile_batch_pending()
        movie_music_extra: Dict[str, object] = {}
        if _accepts_keyword(self.owner._download_movie_music_candidates, "pending_records"):
            movie_music_extra["pending_records"] = self.pending_records
        if _accepts_keyword(self.owner._download_movie_music_candidates, "confirmed_pending"):
            movie_music_extra["confirmed_pending"] = self.confirmed_pending
        self.owner._download_movie_music_candidates(
            contexts=self.contexts, downloaded_list=self.downloaded,
            active_failure_records=self.failures, **self.options, **movie_music_extra,
        )
        if self.no_exists:
            self._download_whole_seasons()
        if self.no_exists:
            self._download_episode_packs()
        if self.no_exists:
            self._download_partial_packs()
        logger.info(f"成功下载种子数：{len(self.downloaded)}，剩余未下载的剧集：{self.no_exists}")

    def _reconcile_batch_pending(self) -> None:
        """
        在提交新候选前按已知种子标识核对本批关联媒体的待确认提交，并建立本批防重保护。
        """
        target_keys = list(
            dict.fromkeys(
                key
                for context in self.contexts
                if context.media_info is not None
                and (key := self.owner._build_pending_target_key(context.media_info))
            )
        )
        for media_key in self.no_exists:
            tv_key = f"{MediaType.TV.value}:{media_key}"
            if tv_key not in target_keys:
                target_keys.append(tv_key)
        if not target_keys:
            return
        reconciled = self.owner.reconcile_pending_downloads(target_keys=target_keys)
        self.pending_records = reconciled.still_pending
        self.confirmed_pending = reconciled.confirmed
        self._apply_confirmed_pending_to_batch()
        self._apply_tv_pending_guards()

    def _apply_confirmed_pending_to_batch(self) -> None:
        """
        将本批刚确认转正的同源待确认任务纳入已下载结果并扣减缺集，避免同批重复提交替代版本。
        """
        batch_source = self.options["source"]
        for item in self.confirmed_pending:
            record = item.record
            same_source = record.source == batch_source
            if same_source:
                self.downloaded.append(item.context)
            if record.media_type != MediaType.TV.value:
                continue
            self._apply_confirmed_tv_pending(record, deduct_missing=same_source)

    def _apply_confirmed_tv_pending(
        self,
        record: DownloadPendingSnapshot,
        *,
        deduct_missing: bool,
    ) -> None:
        """
        将刚确认转正的电视剧待确认提交同步到本批缺集或防重集合。
        """
        prefix = f"{MediaType.TV.value}:"
        if not record.target_key.startswith(prefix):
            return
        media_key = record.target_key[len(prefix):]
        seasons = self.no_exists.get(media_key)
        if not seasons:
            return
        covered_seasons = list(record.covered_seasons) or list(seasons)
        if not record.episodes:
            if deduct_missing:
                _selection.update_no_exists_seasons(self.no_exists, media_key, list(seasons), covered_seasons)
            else:
                for season in covered_seasons:
                    self.unconfirmed_seasons.add((media_key, season))
            return
        for season in covered_seasons:
            info = seasons.get(season)
            if info is None:
                continue
            if deduct_missing:
                needed = info.episodes or list(range(info.start_episode or 1, (info.total_episode or 0) + 1))
                _selection.update_no_exists_episodes(self.no_exists, media_key, season, needed, set(record.episodes))
            else:
                for episode in record.episodes:
                    self.unconfirmed_episodes.add((media_key, season, episode))

    def _apply_tv_pending_guards(self) -> None:
        """
        按当前仍待确认的持久化记录填充本批电视剧季/集防重集合。
        """
        if not self.pending_records or not self.no_exists:
            return
        for media_key, seasons in self.no_exists.items():
            tv_key = f"{MediaType.TV.value}:{media_key}"
            for season in seasons:
                whole_blocked, blocked_episodes = pending_blocked_tv_scope(self.pending_records, tv_key, season)
                if whole_blocked:
                    self.unconfirmed_seasons.add((media_key, season))
                else:
                    for episode in blocked_episodes:
                        self.unconfirmed_episodes.add((media_key, season, episode))

    def _unconfirmed_episodes_for(self, media_key: str, season: int) -> Set[int]:
        """
        返回指定剧集单季内已进入待确认状态的离散集号集合。
        """
        return {
            episode
            for item_media, item_season, episode in self.unconfirmed_episodes
            if item_media == media_key and item_season == season
        }

    def _in_failure_cooldown(self, context: Context) -> bool:
        """
        按持久化或本批失败指纹拦截候选，并保留原冷却日志。
        """
        fingerprint = self.owner._build_download_failure_fingerprint(context)
        if fingerprint and fingerprint in self.failures:
            self.owner._log_download_failure_cooldown(context, self.failures[fingerprint])
            return True
        return False

    def _remember_failure(self, context: Context) -> None:
        """
        按当前识别集数记录失败，后续阶段不得重复提交本轮失败候选。
        """
        fingerprint = self.owner._build_download_failure_fingerprint(context)
        if fingerprint:
            self.failures[fingerprint] = None

    def _submit(
            self, context: Context, *, by_keyword: bool = True, **submission: object,
    ) -> Literal["accepted", "unconfirmed", "rejected"]:
        """
        提交单个资源，区分下载器确认受理、已受理但暂未确认与明确拒绝。

        下载器返回“添加已受理但任务信息尚未确认”时返回 ``unconfirmed``，不将其按普通失败写入
        单候选冷却，而由调用阶段封锁对应季/集目标，阻止本批继续提交其他版本。
        下载器以"只针对这几集"的原因拒绝（同一任务上的目标集找不到、目标文件被取消）时，只记"这个候选 +
        这几集"：后续阶段从同一个包里补别的集（例如备用种子补上被取消的 E03 后，拆包阶段只要 E04）仍可提交。
        其余失败照旧记整个候选，本批内不再重复提交。

        :param context: 待提交的候选
        :param by_keyword: 是否以关键字参数传入候选；沿用各阶段原有的调用形状，插件替换的下载入口不受影响
        :param submission: 透传给单资源下载的 ``episodes``、``torrent_content`` 等参数
        :return: ``accepted``、``unconfirmed`` 或 ``rejected``
        """
        episodes = cast(Optional[Set[int]], submission.get("episodes"))
        key = (id(context), frozenset(episodes or ()))
        if key in self.target_failures:
            logger.info(f"{context.torrent_info.title if context.torrent_info else '未知资源'} 本批已因同样的目标被拒绝，跳过")
            return "rejected"
        # 插件替换的下载入口可能是不接受 return_detail 的旧签名：不传，按旧方式只取任务 ID。
        detail = {"return_detail": True} if _accepts_keyword(self.owner.download_single, "return_detail") else {}
        if by_keyword:
            result = self.owner.download_single(context=context, **submission, **self.options, **detail)
        else:
            result = self.owner.download_single(context, **submission, **self.options, **detail)
        # 插件替换的下载入口可能仍只返回任务 ID。
        download_id, message = result if isinstance(result, tuple) else (result, None)
        if download_id:
            return "accepted"
        if is_unconfirmed_download_message(message):
            return "unconfirmed"
        rejection = ExistingTaskRejection.from_message(message)
        if rejection is not None and rejection.is_target_specific:
            self.target_failures.add(key)
        else:
            self._remember_failure(context)
        return "rejected"

    def _read_torrent(
            self, context: Context, *, partial: bool = False,
    ) -> Optional[Tuple[bytes, List[int]]]:
        """
        读取真实文件集数；保留站点失败原因，单次无效内容使用瞬时冷却，磁力链只跳过当前阶段。

        :param context: 包含种子与识别信息的候选
        :param partial: 是否处于拆包阶段，用于选择日志级别和说明
        :return: 种子内容和识别出的集数；无法读取或核对文件时返回 None
        """
        assert context.torrent_info is not None
        torrent = context.torrent_info
        meta = context.meta_info
        assert meta is not None
        self._last_torrent_probe_was_magnet = False
        logger.info(f"读取种子文件以核对集数：{torrent.title} ...")
        errors: List[str] = []
        content, _, files = self.owner.download_torrent(
            torrent, on_failure=errors.append, retry=False, notify=False,
        )
        if not content:
            log_failure = logger.info if partial else logger.warn
            log_failure(f"{torrent.title} 种子下载失败！")
            error_msg = errors[-1] if errors else "下载种子内容为空"
            self.owner._record_download_failure(
                context=context, error_msg=error_msg,
                downloader=self.options["downloader"], source=self.options["source"],
                ttl_seconds=self.owner._download_failure_ttl(error_msg, episode_probe=True),
            )
            self._remember_failure(context)
            governance = self.options["governance"]
            if governance:
                governance.report(context, "failed", "种子内容获取失败，未提交下载")
            return None
        if isinstance(content, str):
            self._last_torrent_probe_was_magnet = True
            reason = "无法解析" if partial else "无法确定"
            logger.warn(f"{meta.org_string} 下载地址是磁力链，{reason}种子文件集数")
            return None
        episodes = _new_torrent_helper().get_torrent_episodes(
            files, custom_words=self.custom_words,
            episode_selection=torrent_rules.episode_selection_for_context(context),
        )
        if partial:
            logger.info(f"{torrent.site_name} - {meta.org_string} 解析种子文件集数：{episodes}")
        else:
            logger.info(f"{meta.org_string} 解析种子文件集数为 {episodes}")
        return content, episodes

    def _download_whole_seasons(self) -> None:
        """
        按候选优先级补缺失整季，仅在成功提交后扣减缺季。
        """
        logger.info(f"开始匹配电视剧整季：{self.no_exists}")
        needed: Dict[str, List[int]] = {}
        for media_key, missing_seasons in self.no_exists.items():
            for info in missing_seasons.values():
                if info and not info.episodes:
                    needed.setdefault(media_key, []).append(info.season if info.season is not None else 1)
        logger.info(f"缺失整季：{needed}")
        for media_key, need_seasons in needed.items():
            for context in self.contexts:
                if runtime_stop_state.is_system_stopped:
                    break
                seasons = self._whole_season_candidate(context, media_key, need_seasons)
                if not seasons or not self._submit_whole_season(context, media_key, seasons):
                    continue
                need_seasons = _selection.update_no_exists_seasons(
                    self.no_exists, media_key, need_seasons, seasons,
                )
                logger.info(f"{media_key} 剩余需要季：{need_seasons}")
                if not need_seasons:
                    break

    def _whole_season_candidate(
            self, context: Context, media_key: str, needed: List[int],
    ) -> List[int]:
        """
        筛选身份、季范围及完整覆盖要求都满足的整季候选。
        """
        media, meta = context.media_info, context.meta_info
        if media is None or meta is None or media.type != MediaType.TV:
            return []
        seasons = meta.season_list or [1]
        if not self.owner._matches_media_identity(media, media_key):
            return []
        if context in self.downloaded or self._in_failure_cooldown(context):
            return []
        if not set(seasons).issubset(set(needed)):
            return []
        if any(
            (media_key, season) in self.unconfirmed_seasons or self._unconfirmed_episodes_for(media_key, season)
            for season in seasons
        ):
            return []
        required = _selection.get_required_episodes(self.no_exists, media_key, seasons[0])
        # 标注集数的单季包只在完整覆盖目标范围时与无集数整季包同轮按优先级竞争，
        # 否则低优先级整季包会先清空缺季，使高优先级完整包失去下载机会。
        # 准入后同样解析种子文件核对真实集数；未知总集数或部分范围仍交给后续阶段。
        if meta.episode_list and (
                len(seasons) != 1 or not required or not required.issubset(set(meta.episode_list))
        ):
            return []
        if not _selection.allows_full_season(seasons, required, context):
            return []
        return seasons

    def _inspect_whole_season(
            self, context: Context, media_key: str, season: int,
    ) -> Optional[Tuple[bytes, bool, Optional[Set[int]]]]:
        """
        整季不合格也保留识别集数，供后续完整集阶段继续判断该候选。

        必须按种子内真实文件写入离散集号；若用起止集连续填洞，断档中间集会被
        误记为已覆盖，后续阶段不再补下。

        :return: 种子内容、是否完整覆盖目标范围及提交选集；种子含目标范围外的集时
            只选目标集，否则选集为 None 并沿用整包提交
        """
        parsed = self._read_torrent(context)
        if parsed is None:
            return None
        content, episodes = parsed
        if not episodes or not _selection.allows_full_pack(set(episodes), context):
            return None
        meta = context.meta_info
        assert meta is not None
        meta.set_episode_list(list(episodes))
        info = _selection.get_no_exist_media(self.no_exists, media_key, season)
        required = _selection.get_required_episodes(self.no_exists, media_key, season) \
            if _selection.requires_complete_coverage(info) else set()
        total = _selection.get_season_episodes(self.no_exists, media_key, season)
        complete = bool(required) and required.issubset(set(episodes))
        if complete:
            logger.info(
                f"{meta.org_string} 解析文件集数已完整覆盖目标范围："
                f"{episode_rules.format_ranges(sorted(required))}")
        if required and not complete:
            missing = sorted(required.difference(episodes))
            logger.info(
                f"{meta.org_string} 解析文件集数未覆盖目标范围，"
                f"缺少 {episode_rules.format_ranges(missing)}，先放弃这个种子")
            return None
        if not required and total and len(episodes) < total:
            logger.info(f"{meta.org_string} 解析文件集数发现不是完整合集，先放弃这个种子")
            return None
        # 完整覆盖范围来自订阅起止集；整包超出范围时只选目标集，不下载订阅外的剧集。
        selected = required if complete and required != set(episodes) else None
        if selected:
            logger.info(f"{meta.org_string} 种子包含目标范围外的剧集，仅选择："
                        f"{episode_rules.format_ranges(sorted(selected))}")
        return content, complete, selected

    def _allow_uninspected_magnet_whole_season(
            self, context: Context, media_key: str, season: int,
    ) -> bool:
        """
        磁力链无法预读文件列表时，仅放行无离散集数标注且不要求完整覆盖校验的整季包。
        """
        if not self._last_torrent_probe_was_magnet:
            return False
        meta = context.meta_info
        if meta is None or meta.episode_list:
            return False
        info = _selection.get_no_exist_media(self.no_exists, media_key, season)
        if _selection.requires_complete_coverage(info):
            return False
        return True

    def _submit_whole_season(
            self, context: Context, media_key: str, seasons: List[int],
    ) -> bool:
        """
        单季核对真实文件后提交，多季沿用整包提交；成功后标记下载。
        """
        assert context.torrent_info is not None
        complete = False
        if len(seasons) == 1:
            inspected = self._inspect_whole_season(context, media_key, seasons[0])
            if inspected is None:
                if not self._allow_uninspected_magnet_whole_season(
                    context, media_key, seasons[0],
                ):
                    return False
                logger.info(
                    f"{context.torrent_info.title} 为磁力链且无法预读文件列表，"
                    "按整季资源直接提交下载器 ..."
                )
                outcome = self._submit(context, by_keyword=False)
            else:
                content, complete, selected = inspected
                logger.info(f"开始下载 {context.torrent_info.title} ...")
                outcome = self._submit(context, torrent_content=content, episodes=selected)
        else:
            logger.info(f"开始下载 {context.torrent_info.title} ...")
            outcome = self._submit(context, by_keyword=False)
        if outcome == "unconfirmed":
            for season in seasons:
                self.unconfirmed_seasons.add((media_key, season))
            logger.warning(
                f"{context.torrent_info.title} 已被下载器受理但暂未确认任务信息，"
                f"本轮停止为 {media_key} 季 {seasons} 提交其他版本"
            )
            return False
        if outcome != "accepted":
            return False
        if complete:
            context.confirmed_full_coverage = True
        logger.info(f"{context.torrent_info.title} 添加下载成功")
        self.downloaded.append(context)
        return True

    def _download_episode_packs(self) -> None:
        """
        按季快照遍历完整集包，避免成功记账重写缺集字典时漏处理。
        """
        logger.info(f"开始电视剧完整集匹配：{self.no_exists}")
        for media_key in list(self.no_exists):
            seasons = self.no_exists.get(media_key)
            if not seasons:
                continue
            # 单季成功会重写缺集字典；每个媒体仍按阶段开始时的季快照遍历。
            for season, info in copy.deepcopy(seasons).items():
                self._download_season_episode_packs(media_key, season, info)

    def _download_season_episode_packs(
            self, media_key: str, season: int, info: NotExistMediaInfo,
    ) -> None:
        """
        优先提交能完整匹配缺集的包，逐次更新该季剩余缺集。
        """
        needed = info.episodes or list(range(info.start_episode or 1, (info.total_episode or 0) + 1))
        for context in self.contexts:
            if runtime_stop_state.is_system_stopped:
                break
            episodes = self._episode_pack_candidate(context, media_key, season, needed, info)
            if not episodes:
                continue
            meta = context.meta_info
            assert meta is not None
            logger.info(f"开始下载 {meta.title} ...")
            outcome = self._submit(context, by_keyword=False, episodes=episodes)
            if outcome == "unconfirmed":
                for episode in episodes:
                    self.unconfirmed_episodes.add((media_key, season, episode))
                logger.warning(
                    f"{meta.title} 已被下载器受理但暂未确认任务信息，"
                    f"本轮停止为 {media_key} 季 {season} 集 {sorted(episodes)} 提交其他版本"
                )
                continue
            if outcome != "accepted":
                continue
            if _selection.requires_complete_coverage(info):
                context.confirmed_full_coverage = True
            logger.info(f"{meta.title} 添加下载成功")
            self.downloaded.append(context)
            needed = _selection.update_no_exists_episodes(
                self.no_exists, media_key, season, needed, episodes,
            )
            logger.info(f"季 {season} 剩余需要集：{needed}")

    def _episode_pack_candidate(
            self, context: Context, media_key: str, season: int,
            needed: List[int], info: NotExistMediaInfo,
    ) -> Set[int]:
        """
        区分完整覆盖与普通补集，返回符合本批集数限制的待提交集数。

        完整覆盖只返回目标范围内的集，标注集数超出订阅范围时不扩大下载。
        """
        media, meta = context.media_info, context.meta_info
        if media is None or meta is None or media.type != MediaType.TV:
            return set()
        if not self.owner._matches_media_identity(media, media_key):
            return set()
        if context in self.downloaded or self._in_failure_cooldown(context):
            return set()
        if len(meta.season_list) != 1 or meta.season_list[0] != season:
            return set()
        if (media_key, season) in self.unconfirmed_seasons:
            return set()
        episodes = set(meta.episode_list)
        if not episodes:
            return set()
        blocked_episodes = self._unconfirmed_episodes_for(media_key, season)
        effective = _selection.apply_allowed_episodes(set(needed), context) - blocked_episodes
        if not effective:
            return set()
        if _selection.requires_complete_coverage(info):
            required = _selection.get_required_episodes(self.no_exists, media_key, season)
            if required.intersection(blocked_episodes):
                return set()
            matches = bool(required) and required.issubset(episodes) \
                and _selection.allows_full_pack(episodes, context)
            return required if matches else set()
        return episodes if episodes.issubset(effective) else set()

    def _download_partial_packs(self) -> None:
        """
        只为允许部分补集且仍有明确缺集的季进入拆包阶段。
        """
        logger.info(f"开始电视剧多集拆包匹配：{self.no_exists}")
        for media_key in list(self.no_exists):
            seasons = self.no_exists.get(media_key)
            if not seasons:
                continue
            for season in list(seasons):
                info = seasons.get(season)
                if info is None or _selection.requires_complete_coverage(info) or not info.episodes:
                    continue
                self._download_season_partial_packs(media_key, season, info.episodes)

    def _download_season_partial_packs(
            self, media_key: str, season: int, needed: List[int],
    ) -> None:
        """
        按优先级解析多集包，只扣减已成功提交的选中集数。
        """
        if (media_key, season) in self.unconfirmed_seasons:
            return
        for context in self.contexts:
            if runtime_stop_state.is_system_stopped:
                break
            media, meta = context.media_info, context.meta_info
            if media is None or meta is None or media.type != MediaType.TV:
                continue
            # 拆包阶段沿用先检查重复/冷却、再检查缺集与媒体身份的顺序。
            if context in self.downloaded or self._in_failure_cooldown(context):
                continue
            if not needed:
                break
            blocked_episodes = self._unconfirmed_episodes_for(media_key, season)
            effective = _selection.apply_allowed_episodes(set(needed), context) - blocked_episodes
            if not effective or not self._matches_partial_pack(context, media_key, season, effective):
                continue
            selected = self._submit_partial_pack(
                context,
                effective,
                media_key=media_key,
                season=season,
            )
            if selected:
                needed = _selection.update_no_exists_episodes(
                    self.no_exists, media_key, season, needed, selected,
                )
                logger.info(f"季 {season} 剩余需要集：{needed}")

    def _matches_partial_pack(
            self, context: Context, media_key: str, season: int, effective: Set[int],
    ) -> bool:
        """
        按媒体身份和单季范围预筛拆包候选，真实集数随后由种子核对。
        """
        meta = context.meta_info
        assert meta is not None
        return self.owner._matches_media_identity(context.media_info, media_key) \
            and (not meta.episode_list or bool(set(meta.episode_list).intersection(effective))) \
            and len(meta.season_list) == 1 and meta.season_list[0] == season

    def _submit_partial_pack(
            self,
            context: Context,
            effective: Set[int],
            *,
            media_key: Optional[str] = None,
            season: Optional[int] = None,
    ) -> Set[int]:
        """
        只在成功提交选中文件后更新识别集数，失败时保留原候选供换源记账。

        :param context: 待提交的多集拆包候选
        :param effective: 本轮允许选中的目标缺集集合
        :param media_key: 可选媒体标识键；提供时在未确认状态下封锁对应季集防重
        :param season: 可选季号；与 ``media_key`` 配合记录未确认集数
        :return: 确认提交成功的集号集合
        """
        assert context.torrent_info is not None
        parsed = self._read_torrent(context, partial=True)
        if parsed is None:
            return set()
        content, episodes = parsed
        torrent = context.torrent_info
        selected = set(episodes).intersection(effective)
        if not selected:
            logger.info(f"{torrent.site_name} - {torrent.title} 没有需要的集，跳过...")
            return set()
        logger.info(f"{torrent.site_name} - {torrent.title} 选中集数：{selected}")
        logger.info(f"开始下载 {torrent.title} ...")
        outcome = self._submit(context, torrent_content=content, episodes=selected)
        if outcome == "unconfirmed":
            if media_key is not None and season is not None:
                for episode in selected:
                    self.unconfirmed_episodes.add((media_key, season, episode))
            logger.warning(
                f"{torrent.title} 已被下载器受理但暂未确认任务信息，"
                f"本轮停止为 {media_key or '当前目标'} 季 {season} 集 {sorted(selected)} 提交其他版本"
            )
            return set()
        if outcome != "accepted":
            return set()
        logger.info(f"{torrent.title} 添加下载成功")
        self.downloaded.append(context)
        meta = context.meta_info
        assert meta is not None
        # 保留种子内真实文件集号，避免断档被连续区间吞掉。
        meta.set_episode_list(list(episodes))
        return selected
