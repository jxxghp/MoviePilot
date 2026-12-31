"""
逐页搜索的用例编排：每页先收集，再决定续页或提交就绪目标。
"""

import hashlib
import json
import time
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, cast

from app.application.configuration import get_configured_system_config
from app.application.download.failures import DownloadFailureSnapshot
from app.application.search.session import (
    SearchSessionRepository,
    SearchSessionSnapshot,
    collection_snapshot,
    encode_search_state,
    restore_collection,
    torrent_snapshot,
)
from app.application.site.observation import SiteSearchObservation, capture_site_search_observation
from app.application.subscription.activity import current_activity_run
from app.application.subscription.execution import SubscriptionExecutionContext, SubscriptionSiteSearchFailed
from app.application.subscription.sitebudget import (
    SubscriptionSearchCancelled,
    SubscriptionSearchDeferred,
    SubscriptionSiteBudget,
    SubscriptionSiteBudgetUnavailable,
)
from app.chain.base import ChainBase
from app.chain.search.contract import _SearchOwnerBase
from app.chain.search.execution import MediaSearchPlan
from app.chain.search.provider import (
    _site_keyword,
    _site_rate_limit_backoff,
    _site_request_interval,
    log_site_skipped,
)
from app.chain.search.result import DisambiguationCache, SearchResultOwner, _resource_targets, stored_meta
from app.domain.context import Context, MediaInfo, TorrentInfo
from app.domain.episode import format_ranges
from app.domain.search import UNMATCHED_PAGE_LIMIT, SearchCollection, SearchSourceCursor
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.runtime.thread import ThreadHelper
from app.schemas.types import MediaType, SystemConfigKey

SEARCH_SLICE_SECONDS = 60
AUTOMATIC_REQUEST_INTERVAL = 10
# 检查点超过该时长未更新就丢弃旧进度重新搜索，已提交的目标保留。
RESTART_AFTER_SECONDS = 36 * 3600
# 当前检查点结构版本；兼容恢复 V2，无法识别的格式从第一页重新搜索。
_CHECKPOINT_FORMAT = 3
# 重取临时下载票据所在原页连续失败达到该次数后放弃该候选，避免一个候选卡住整个订阅。
RECOVERY_ATTEMPTS = 3
# 站点要等超过该秒数才能再请求时，本轮不再等它，先用其他站点的结果提交，下一轮重新带上；
# 出错暂停中的站点不论要等多久都直接跳过。请求间隔、其他订阅占用这类短暂停顿照常等待。
LONG_WAIT_SECONDS = 600.0
# 等待超过该秒数才写入常规日志；更短的停顿是正常搜索节奏，只写调试日志。
VISIBLE_WAIT_SECONDS = 120.0
# 一批最多几个来源同时在网络上取页：只并发不同站点，同一站点的来源始终串行。
# 取 4 是因为一遍来源的站点等待大致降到四分之一，60 秒时间片通常够走完一遍；
# 再放大一方面受同站串行和共享线程池容量限制，另一方面会让同站多关键词更容易
# 撞上站点请求间隔，反而把整轮推迟到下一次搜索。
SOURCE_FETCH_CONCURRENCY = 4
# 站点出错暂停或要等太久时，来源在本轮记为这两类结果并跳过；下一轮重新搜索。
SKIPPED_THIS_ROUND = frozenset({"unavailable", "deferred"})
# 等待原因给用户看的说明，接在站点名后面。
_WAIT_REASON_TEXT = {
    "rate_limit": "设置的访问次数已用完",
    "busy": "正在被其他订阅搜索",
    "cooldown": "两次搜索之间需要间隔一会儿",
}


def _local_time(value: str) -> str:
    """
    把检查点里的 UTC 时间转成用户所在时区的「时:分」，用于日志和状态说明。
    """
    return datetime.fromisoformat(value).astimezone().strftime("%H:%M")


def search_targets(plan: MediaSearchPlan) -> set[str]:
    """
    空 episodes 表示整季；不能将占位集数或未来日期当成真实缺集范围。
    """
    if plan.mediainfo.type == MediaType.MOVIE:
        return {"movie"}
    targets: set[str] = set()
    for seasons in (plan.no_exists or {}).values():
        for season, missing in seasons.items():
            episodes = list(missing.episodes or [])
            if not episodes and missing.total_episode and missing.total_episode < 9999:
                episodes = list(range(max(1, missing.start_episode or 1), missing.total_episode + 1))
            targets.update(f"{season}:{episode}" for episode in episodes)
            if not episodes:
                targets.add(f"{season}:season")
    season = plan.mediainfo.season if plan.mediainfo.season is not None else 1
    return targets or {f"{season}:season"}


@dataclass(frozen=True, slots=True)
class ScanPage:
    """
    原始页事实与临时等待独立，空列表本身不是末页证据。

    :param torrents: 本页原始资源；空列表不单独证明已到末页
    :param observation: 本次站点请求的成功、失败和分页观察事实
    :param retry_at: 因预算或流控延迟时允许恢复的 UTC 时间字符串，None 表示未延迟
    :param wait_reason: 需要暂缓本页请求的原因，None 表示未延迟
    :param unavailable: 站点预算拒绝本次请求的原因与站点失败情况，只在预算拒绝时存在
    """

    torrents: list[TorrentInfo]
    observation: SiteSearchObservation
    retry_at: Optional[str] = None
    wait_reason: Optional[str] = None
    unavailable: Optional[SubscriptionSiteBudgetUnavailable] = None


@dataclass(frozen=True, slots=True)
class _PrefetchedPage:
    """
    已经并发取回、等待按原顺序处理的来源页。

    :param page: 结果对应的请求页号；与来源当前待请求页不一致时作废
    :param result: 取回的原始页事实；取页抛出异常时为 None
    :param error: 取页抛出的异常，留到该来源原本的处理顺序再抛出
    """

    page: int
    result: Optional[ScanPage] = None
    error: Optional[Exception] = None


class SearchSources:
    """
    站点与实际关键词组成的搜索来源，以及单页请求；自动订阅与手动分页共用。
    """

    def __init__(self, owner: ChainBase, plan: MediaSearchPlan) -> None:
        """
        固定本轮站点与关键词，避免恢复分页时重新展开出重复查询。
        """
        self.activity = current_activity_run()
        self.owner = cast(_SearchOwnerBase, owner)
        self.media = cast(MediaInfo, plan.mediainfo)
        indexers = self.owner._sync_indexers(plan.sites, media_type=self.media.type)
        self.sites = {str(site["id"]): site for site in indexers}
        if self.activity:
            self.activity.plan_sites(int(site_id) for site_id in self.sites)
        self.season_episodes, self.keywords = self.owner._prepare_params(
            mediainfo=plan.mediainfo, keyword=plan.keyword, no_exists=plan.no_exists)
        if plan.area == "imdbid" and plan.mediainfo.imdb_id:
            self.keywords = [plan.mediainfo.imdb_id]
        self.keyword_index = 0
        self.queries: dict[str, dict[str, Any]] = {}

    def add_keywords(self, *, all_names: bool = False) -> list[str]:
        """
        加入下一个（或全部）名称对应的来源；返回新增来源键。
        """
        added: list[str] = []
        while self.keyword_index < len(self.keywords):
            keyword = self.keywords[self.keyword_index]
            self.keyword_index += 1
            for site_id, site in self.sites.items():
                actual = _site_keyword(site, keyword, self.media)
                key = f"{site_id}:{actual}"
                if key not in self.queries:
                    self.queries[key] = {"site": site_id, "keyword": actual}
                    added.append(key)
            plugin_key = f"plugin:{keyword}"
            if plugin_key not in self.queries:
                self.queries[plugin_key] = {"site": "plugin", "keyword": keyword}
                added.append(plugin_key)
            if not all_names:
                break
        return added

    def pageable(self, key: str) -> bool:
        """
        站点搜索入口是否支持分页；插件只有一页。
        """
        query = self.queries[key]
        if query["site"] == "plugin":
            return False
        return self.owner.get_search_page_size(site=self.sites[query["site"]], keyword=query["keyword"]) is not None

    def fetch(self, key: str, page: int, *, budget: Optional[SubscriptionSiteBudget] = None) -> ScanPage:
        """
        请求来源指定页；自动订阅额外经过站点预算，所有入口共用站点请求额度。
        """
        query = self.queries[key]
        # 标题搜索未指定类型时沿用 None；UNKNOWN 可能被站点解释为电影分区。
        media_type = None if self.media.type == MediaType.UNKNOWN else self.media.type
        if query["site"] == "plugin":
            items = self.owner.search_plugin_torrents(keyword=query["keyword"], mtype=media_type) or []
            if self.activity:
                self.activity.discover(len(items))
            return ScanPage(items, SiteSearchObservation(True, "success", raw_count=len(items), has_more=False))
        site = self.sites[query["site"]]
        claim = None
        if budget:
            try:
                claim = budget.acquire(int(query["site"]),
                                       minimum_interval=max(AUTOMATIC_REQUEST_INTERVAL, _site_request_interval(site)))
            except SubscriptionSiteBudgetUnavailable as error:
                if self.activity:
                    # 出错暂停的站本轮直接跳过，活动里记为失败，不显示成「等待继续」。
                    self.activity.site(error.site_id, name=str(site.get("name") or ""),
                                       status="failed" if error.wait_reason == "failing" else "waiting")
                return ScanPage([], SiteSearchObservation(error=str(error)), error.retry_at, error.wait_reason, error)
        with capture_site_search_observation() as observation:
            deferral_seconds = 0.0
            try:
                items = self.owner.search_site_torrents(site=site, keyword=query["keyword"],
                                                       mtype=media_type, page=page) or []
                if self.activity:
                    self.activity.site(int(query["site"]), name=str(site.get("name") or ""), candidates=len(items), status=observation.outcome, attempted=observation.attempted)
                if observation.outcome == "deferred":
                    # 本地流控未发出请求，只按实际受限规则退避，不能把短间隔扩大为小时计数窗口。
                    deferral_seconds = _site_rate_limit_backoff(site, observation.error) or float(AUTOMATIC_REQUEST_INTERVAL)
                    retry_at = (datetime.now(timezone.utc) + timedelta(seconds=deferral_seconds)).isoformat(timespec="seconds")
                    return ScanPage(items, observation, retry_at, "rate_limit")
                if claim and budget:
                    budget.record_request(claim.site_id, len(items))
                    if observation.outcome == "success":
                        budget.record_success(claim.site_id)
                return ScanPage(items, observation)
            except Exception as error:
                observation.attempted = True
                observation.outcome = "error"
                observation.error = str(error)
                if self.activity:
                    self.activity.site(int(query["site"]), name=str(site.get("name") or ""), status="failed")
                return ScanPage([], observation)
            finally:
                if claim and budget:
                    budget.finish(claim, observation, deferral_seconds=deferral_seconds)


class SearchScan:
    """
    一轮订阅搜索持有的候选和来源游标，数据库在每页安全边界短暂使用。
    """

    def __init__(
        self, *, owner: ChainBase, plan: MediaSearchPlan, full: bool = False,
        execution: Optional[SubscriptionExecutionContext] = None,
        repository: Optional[SearchSessionRepository] = None,
        snapshot: Optional[SearchSessionSnapshot] = None,
        target_scope: Optional[tuple[int, int]] = None,
        page_limit: Optional[int] = None,
        prefer_complete: bool = False,
        complete_scan: Optional[bool] = None,
        candidate_cooldowns: Optional[Callable[[list[Context]], dict[str, DownloadFailureSnapshot]]] = None,
    ) -> None:
        """
        创建或恢复一轮搜索，候选与匹配前史由检查点一起持有。

        :param prefer_complete: 提交分集前先准备覆盖全部目标的候选；由订阅当前整包优先策略决定
        :param complete_scan: 是否翻完所有页再择优（用户选了完整搜索或洗版）；否则各站第一页到齐就先提交，
            凑不齐的目标再继续翻页。未指定时跟随 full
        :param candidate_cooldowns: 按搜索资源键查询有效下载冷却；仅智能搜索据此暂缓目标的深页兜底
        """
        if not isinstance(plan.mediainfo, MediaInfo):
            raise ValueError("分页影视搜索不适用于音乐")
        self.media = plan.mediainfo
        self.owner, self.plan, self.execution = cast(_SearchOwnerBase, owner), plan, execution
        self.repository, self.snapshot = repository, snapshot
        targets = search_targets(plan)
        # 整季缺失即使展开为逐集结算目标，各站第一页也要到齐才提交，避免快的站散集抢先、慢的站整季包没机会参与。
        self.full = (full or any(target.endswith(":season") for target in targets)
                     or (self.media.type == MediaType.TV and any(
                         not missing.episodes for seasons in (plan.no_exists or {}).values()
                         for missing in seasons.values())))
        self.complete_scan = full if complete_scan is None else complete_scan
        self.candidate_cooldowns = candidate_cooldowns
        self.target_scope = target_scope
        self.page_limit = page_limit
        self.prefer_complete = prefer_complete
        self.ended = False
        self.restart = False
        self.collection = SearchCollection(targets)
        self.identity: dict[str, Any] = {}
        self.candidates: dict[str, Any] = {}
        self.live: dict[str, Context] = {}
        # 本轮已处理（过滤淘汰、已提交或下载失败）的候选随检查点恢复，
        # 避免重复重取原页抢占翻页预算；新的搜索轮次仍重新判断。
        self.attempted: set[str] = set()
        self.disambiguation: DisambiguationCache = {}
        self.retry: dict[str, str] = {}
        self.retry_reasons: dict[str, str] = {}
        # 候选原页重取的连续失败次数；站点等待不计入，只统计真实请求未成功。
        self.recovery_failures: dict[str, int] = {}
        # 本轮已提交下载的目标，仅用于进度展示。
        self.submitted: set[str] = set()
        # 本进程已写过「本轮跳过」日志的站点，同一站点多个关键词只提示一次。
        self.skipped_sites: set[str] = set()
        # 各来源第一页到齐后是否已先按现有资源提交过一次；随检查点保存，续跑不会把深页资源当成第一页提前提交。
        self.first_pass_done = False
        # 本轮因要等很久而先跳过的来源及其可再搜时间和原因；整轮什么都没交时改为等它们，不判搜索失败。
        self.long_waits: dict[str, tuple[str, str]] = {}
        # 暂缓目标的原因与最早重试时间随检查点保存，不能当成已提交或站点限流。
        self.cooldowns: dict[str, tuple[Optional[str], Optional[str]]] = {}
        self.sources = SearchSources(owner, plan)
        # 并发取回但尚未处理的来源页，以及仍在途的取页请求；只存在于本进程，不进检查点。
        self._prefetched: dict[str, _PrefetchedPage] = {}
        self._inflight: dict[str, tuple[int, Future[ScanPage]]] = {}
        self._media_identity = encode_search_state({
            "source": self.media.media_source, "id": self.media.media_id, "type": self.media.type,
            "season": self.media.season, "episode_group": self.media.episode_group,
        })
        self._contract = self._contract_signature()
        # 最近一次写入的检查点内容（不含保存时间），内容未变时跳过重复写入。
        self._saved_body: Optional[str] = None
        if snapshot:
            data = json.loads(snapshot.payload)
            # V2 检查点没有查询匹配计数，恢复时保守沿用进度，不据缺失的前史提前停止。
            if data.get("format") in {2, _CHECKPOINT_FORMAT}:
                self._restore(data)
            else:
                self.restart = True
        else:
            self._add_sources(all_names=bool(self.owner.runtime_config.search_multiple_name))

    @property
    def queries(self) -> dict[str, dict[str, Any]]:
        """
        来源键到站点和实际关键词。
        """
        return self.sources.queries

    def _contract_signature(self, *, include_area: bool = True) -> str:
        """
        影响候选或范围的条件；兼容读取旧签名时搜索范围另由保存的关键词核对。
        """
        configuration = get_configured_system_config()
        media = self.media
        values = {"media": [media.media_source, media.media_id, media.type, media.title, media.season, media.episode_group],
                  "keyword": self.plan.keyword,
                  "custom_words": self.plan.custom_words,
                  "rules": self.plan.rule_groups_signature
                  if self.plan.rule_groups_signature is not None else self.plan.rule_groups,
                  "filter": self.plan.filter_params,
                  "sites": sorted(self.sources.sites), "full": self.full, "target_scope": self.target_scope,
                  "prefer_complete": self.prefer_complete,
                  "raw_title": False, "multiple_names": self.owner.runtime_config.search_multiple_name,
                  "identifiers": configuration.get(SystemConfigKey.CustomIdentifiers),
                  "release_groups": configuration.get(SystemConfigKey.CustomReleaseGroups),
                  "filter_groups": configuration.get(SystemConfigKey.UserFilterRuleGroups)}
        if include_area:
            values["area"] = self.plan.area
        if self.page_limit is not None:
            values["page_limit"] = self.page_limit
        return hashlib.sha256(encode_search_state(values).encode()).hexdigest()

    def _add_sources(self, *, all_names: bool = False) -> bool:
        """
        为新增名称查询创建独立游标，每个来源遵守同一页数预算。
        """
        added = self.sources.add_keywords(all_names=all_names)
        for key in added:
            self.collection.sources[key] = SearchSourceCursor(page_limit=self.page_limit)
        return bool(added)

    def _restore(self, data: dict[str, Any]) -> None:
        """
        校验搜索合同并恢复候选、处理记录和连续页进度，已提交目标仍受媒体身份约束。
        """
        # 搜索条件变化或进度太久未更新时重新搜索。
        contract_matches = data.get("contract") == self._contract
        if data.get("format") == 2 and data.get("contract") == self._contract_signature(include_area=False):
            contract_matches = self._legacy_query_area_matches(data)
        self.restart = (not contract_matches
                        or time.time() - data.get("saved_at", 0) > RESTART_AFTER_SECONDS)
        self.collection = restore_collection(data["collection"])
        self.identity, self.candidates = data["identity"], data["candidates"]
        self.attempted = set(data.get("attempted", []))
        self.sources.queries = data["queries"]
        self.sources.keyword_index = data["keyword_index"]
        self.retry = data.get("retry", {})
        self.retry_reasons = data.get("retry_reasons", {})
        self.recovery_failures = data.get("recovery_failures", {})
        self.submitted = set(data.get("submitted", []))
        # 旧检查点没有这两项：按未先提交处理，升级后卡在整季屏障的任务能先交第一页已有的资源。
        self.first_pass_done = bool(data.get("first_pass_done", False))
        self.long_waits = {key: (value[0], value[1]) for key, value in data.get("long_waits", {}).items()}
        self.cooldowns = {key: (value[0], value[1]) for key, value in data.get("cooldowns", {}).items()}
        same_media = data["media_identity"] == self._media_identity
        if not same_media:
            self.restart = True
            self.collection.settled.clear()
            self.submitted.clear()
        if not self.restart:
            self.collection.settle(self.collection.targets - search_targets(self.plan))
            self._restore_target_scope()
            self.sources.keywords = data.get("keywords", self.sources.keywords)

    def _legacy_query_area_matches(self, data: dict[str, Any]) -> bool:
        """
        V2 签名未包含搜索范围，实际关键词必须与当前 IMDb/名称查询模式一致才能续搜。
        """
        keywords = {query["keyword"] for query in data["queries"].values() if query["site"] != "plugin"}
        was_imdb_query = bool(self.media.imdb_id) and keywords == {self.media.imdb_id}
        return was_imdb_query == (self.plan.area == "imdbid" and bool(self.media.imdb_id))

    def _restore_target_scope(self) -> None:
        """
        新增必要目标复用已识别元数据并重新评估候选，补查头部后继续历史；已提交目标仍不重复。
        """
        fresh = search_targets(self.plan) - self.collection.targets
        if not fresh:
            return
        self.attempted.clear()
        self.collection.targets.update(fresh)
        for record in self.identity.values():
            if record["source"] and record["targets"] is not None:
                record["targets"] = sorted(_resource_targets(stored_meta(record), self.collection.targets, self.media.type))
        for source in self.collection.sources.values():
            if not source.exhausted and not source.failed:
                source.last_request_at = 0

    def state(self) -> dict[str, Any]:
        """
        页候选、处理记录、关闭状态及下一页作为同一检查点保存。

        只持久化仍覆盖剩余缺集的候选及其识别结果；不相关资源的识别缓存只留在本进程，
        恢复后再次遇到时重新识别，避免检查点随翻页无限增长。
        """
        remaining = self.collection.remaining
        candidates = {key: value for key, value in self.candidates.items()
                      if set(self.identity[key]["targets"] or []) & remaining}
        return {"format": _CHECKPOINT_FORMAT, "contract": self._contract, "media_identity": self._media_identity,
                "collection": collection_snapshot(self.collection),
                "identity": {key: self.identity[key] for key in candidates}, "candidates": candidates,
                "attempted": sorted(self.attempted.intersection(candidates)),
                "queries": self.queries,
                "keywords": self.sources.keywords, "keyword_index": self.sources.keyword_index,
                "retry": self.retry, "retry_reasons": self.retry_reasons,
                "recovery_failures": {key: count for key, count in self.recovery_failures.items() if key in candidates},
                "submitted": sorted(self.submitted), "first_pass_done": self.first_pass_done,
                "long_waits": self.long_waits, "cooldowns": self.cooldowns, "saved_at": time.time()}

    def cooldown_text(self) -> str:
        """
        汇总仍缺失且因下载冷却暂缓的目标，供日志及任务终态保留原因和最早重试时间。
        """
        targets = self.collection.deferred & self.collection.remaining
        if not targets:
            return ""
        episodes = [int(target.split(":")[1]) for target in targets
                    if ":" in target and target.split(":")[1].isdigit()]
        label = format_ranges(episodes) or ("影片" if self.media.type == MediaType.MOVIE else "整季")
        records = [self.cooldowns[target] for target in sorted(targets) if target in self.cooldowns]
        reasons = "；".join(dict.fromkeys(reason or "下载失败" for reason, _ in records))
        retry_at = min((retry for _, retry in records if retry), default=None)
        retry = f"，最早 {retry_at} 后可重试" if retry_at else ""
        return f"{label} 的候选资源暂时跳过（原因：{reasons or '下载失败'}）{retry}"

    def progress_text(self) -> str:
        """
        写入日志的进度摘要：已添加下载、还缺哪些和本轮是否结束分开说，不把翻页结束说成补齐。
        """
        episodes = [int(target.split(":")[1]) for target in self.collection.remaining
                    if ":" in target and not target.endswith(":season")]
        remaining = format_ranges(episodes) or (("影片" if self.media.type == MediaType.MOVIE else "整季")
                                                 if self.collection.remaining else "")
        submitted = format_ranges([int(target.split(":")[1]) for target in self.submitted
                                   if ":" in target and not target.endswith(":season")])
        if not submitted and self.submitted:
            submitted = "影片" if self.media.type == MediaType.MOVIE else "整季"
        added = f"已添加下载 {submitted}" if submitted else "还没有添加下载"
        missing = f"，还缺 {remaining}" if remaining else "，不缺了"
        unreleased = "" if self.full else format_ranges([int(target.split(":")[1]) for target in self.collection.unreleased()])
        if not unreleased:
            waiting = ""
        elif unreleased == remaining:
            waiting = "（站点上还没有，之后的定时检查会继续找）"
        else:
            waiting = f"（其中 {unreleased} 站点上还没有，之后的定时检查会继续找）"
        cooling = f"。{self.cooldown_text()}" if self.collection.deferred else ""
        if self.ended:
            skipped = sorted({self._site_name(key) for key, source in self.collection.sources.items()
                              if source.failed and not key.startswith("plugin:")})
            note = f"。{('、'.join(skipped))} 这次没有搜成" if skipped else ""
            return f"搜索结束，{added}{missing}{waiting}{note}{cooling}"
        page = max((source.next_page for source in self.collection.sources.values()), default=0)
        return f"已搜到第 {page} 页，{added}{missing}{waiting}{cooling}"

    def _site_name(self, key: str) -> str:
        """
        搜索来源对应的站点名，日志里给用户看，不暴露「站点编号:关键词」这种内部键。
        """
        site_id = self.queries[key]["site"]
        if site_id == "plugin":
            return "插件"
        return str(self.sources.sites.get(site_id, {}).get("name") or f"站点 {site_id}")

    def _lost_ownership(self) -> None:
        """
        检查点写入被租约拒绝时立即交还执行，迟到 worker 不再提交候选。
        """
        if self.execution and self.execution.is_cancel_requested():
            raise SubscriptionSearchCancelled("搜索已停止")
        raise RuntimeError("搜索检查点所有权已失效")

    def checkpoint(self) -> None:
        """
        任务租约失效后停止运行，不能继续副作用或跳过尚未持久化的页面。
        """
        if not self.repository or not self.execution:
            return
        state = self.state()
        saved_at = state.pop("saved_at")
        body = encode_search_state(state)
        if self.snapshot is not None and body == self._saved_body:
            return
        payload = encode_search_state({**state, "saved_at": saved_at})
        lease = self.execution.task_lease
        if self.snapshot is None:
            saved = self.repository.create(task_id=self.execution.task_id or "", payload=payload, task_lease=lease)
        else:
            saved = self.repository.save(snapshot=self.snapshot, payload=payload, task_lease=lease)
        if saved is None:
            self._lost_ownership()
        self.snapshot = saved
        self._saved_body = body

    def _budget(self) -> Optional[SubscriptionSiteBudget]:
        """
        读取宿主注入的自动订阅预算，普通搜索不借用站点队列配额。
        """
        budget = getattr(self.owner, "_subscription_site_budget", None)
        return budget if isinstance(budget, SubscriptionSiteBudget) else None

    def _stop_unmatched_query(self, key: str) -> bool:
        """
        仅普通 IMDb 精确查询启用异常来源早停，全量、整季和深度兜底保留分页策略。
        """
        return (self.plan.area == "imdbid" and bool(self.media.imdb_id) and not self.full
                and not self.collection.fallback and not key.startswith("plugin:"))

    def _page(self, key: str, page: int) -> ScanPage:
        """
        取来源的当前页：先用已并发取回的结果，没有就在调用线程自己请求。

        :param key: 当前处理的搜索来源
        :param page: 来源当前待请求的页号
        """
        prefetched = self._prefetched.pop(key, None)
        if prefetched is None or prefetched.page != page:
            return self.sources.fetch(key, page, budget=self._budget())
        if prefetched.error is not None:
            # 并发取页的异常保留到该来源原本的处理顺序，和串行取页抛出的时机一致。
            raise prefetched.error
        return cast(ScanPage, prefetched.result)

    def _start_prefetch(self, pending_keys: list[str]) -> None:
        """
        为后续来源并发开始网络取页，一批全部取回后才开始下一批。

        同一站点不并发：一批里每个站点最多一个来源，站点请求间隔仍由站点预算按站点结算。

        :param pending_keys: 本轮尚未处理的来源，按原处理顺序排列
        """
        if self._inflight or self._prefetched or not pending_keys:
            return
        budget = self._budget()
        now_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        claimed: set[str] = set()
        for key in pending_keys:
            if len(self._inflight) >= SOURCE_FETCH_CONCURRENCY:
                return
            site = self.queries[key]["site"]
            retry_at = self.retry.get(key)
            if site in claimed or (retry_at and retry_at > now_at):
                continue
            claimed.add(site)
            page = self.collection.sources[key].page_to_request(time.time())
            try:
                future = ThreadHelper().submit(self.sources.fetch, key, page, budget=budget)
            except RuntimeError:
                # 共享线程池正在关停：本轮不再并发，剩下的来源由调用线程逐个请求。
                return
            self._inflight[key] = (page, future)

    def _collect_prefetch(self) -> None:
        """
        在调用线程收口全部在途取页，之后的处理和重取原页都不会与并发请求抢同一个站点。
        """
        for key, (page, future) in list(self._inflight.items()):
            del self._inflight[key]
            self._prefetched[key] = self._resolve_prefetch(key, page, future)

    def _resolve_prefetch(self, key: str, page: int, future: Future[ScanPage]) -> _PrefetchedPage:
        """
        取回一个在途结果；共享线程池没能开始的请求改在调用线程补做，不会相互等待。

        :param key: 在途取页所属的搜索来源
        :param page: 在途取页的页号
        :param future: 共享线程池中的取页任务
        """
        try:
            if future.cancel():
                return _PrefetchedPage(page, self.sources.fetch(key, page, budget=self._budget()))
            return _PrefetchedPage(page, future.result())
        except Exception as error:  # noqa: BLE001
            # 取页异常不在这里改变任何状态，留到该来源原本的处理顺序抛出。
            return _PrefetchedPage(page, error=error)

    def step(self, key: str) -> bool:
        """
        执行来源的当前一页并先保存结果，再决定是否续页。
        """
        source = self.collection.sources[key]
        page = source.page_to_request(time.time())
        result = self._page(key, page)
        observation = result.observation
        if result.retry_at:
            self._record_budget_wait(key, result)
            self.checkpoint()
            return False
        self.retry.pop(key, None)
        self.retry_reasons.pop(key, None)
        if not observation.attempted or observation.outcome != "success":
            source.error = observation.error or "本页没有成功请求，保留页号"
            if source.head_refresh:
                # 补拉第一页可以放弃：不关闭来源，下次回到原历史页；站点冷却由预算记录的失败退避负责。
                source.cancel_head_refresh()
                self.checkpoint()
                return False
            source.failure_outcome = observation.outcome
            source.failed = True
            source.cancel_head_refresh()
            self.checkpoint()
            return False
        evidence, contexts = SearchResultOwner._identify_page(
            torrents=result.torrents, mediainfo=self.media, targets=self.collection.targets,
            custom_words=self.plan.custom_words or [], cache=self.identity, disambiguation=self.disambiguation,
        )
        self.collection.observe(evidence)
        exhausted = key.startswith("plugin:") or observation.has_more is False or observation.raw_count == 0
        # 个别资源识别未知时本页仍然推进，只是不把本页当作任何目标的缺席证据。
        accepted = source.accept_page(page=page, evidence=evidence, targets=self.collection.remaining,
                                      exhausted=exhausted, now=time.time(), matched_work=bool(contexts),
                                      stop_unmatched=self._stop_unmatched_query(key))
        if accepted:
            if source.unmatched_pages == UNMATCHED_PAGE_LIMIT:
                logger.info(f"{self.media.title_year} 在 {self._site_name(key)} 用「{self.queries[key]['keyword']}」"
                            f"连续 {UNMATCHED_PAGE_LIMIT} 页都不是这部作品，这个站不再往后翻")
            source.failure_outcome = None
            self.retry.pop(key, None)
            self.retry_reasons.pop(key, None)
            self.live.update(contexts)
            # 其他缺集仍驱动分页时，新发现的替代资源应重新参与择源，不能继承旧候选的冷却结论。
            for candidate_id in contexts:
                if candidate_id not in self.attempted:
                    self.collection.deferred.difference_update(self.identity[candidate_id]["targets"] or [])
            for candidate_id, context in contexts.items():
                self.candidates[candidate_id] = {"torrent": torrent_snapshot(context.torrent_info),
                                                  "source": key, "page": page}
            if not key.startswith("plugin:") and not self.sources.pageable(key):
                # 不支持分页的入口只检查第一页，按检查范围结束，不算来源失败。
                source.page_limit = 1
        self.checkpoint()
        return bool(accepted)

    def _record_budget_wait(self, key: str, result: ScanPage) -> None:
        """
        站点暂时不能请求时决定等还是本轮跳过：出错暂停中的站和要等很久的站本轮不等，
        先用其他站点的结果提交，下一轮重新带上；请求间隔这类短暂停顿照常等待。

        :param key: 当前页或待恢复候选所属的搜索来源
        :param result: 携带重试时间和等待原因的页面结果
        """
        source = self.collection.sources[key]
        wait_reason = result.wait_reason or "busy"
        retry_at = cast(str, result.retry_at)
        source.error = result.observation.error
        wait_seconds = (datetime.fromisoformat(retry_at) - datetime.now(timezone.utc)).total_seconds()
        if wait_reason != "failing" and wait_seconds <= LONG_WAIT_SECONDS:
            self.retry[key] = retry_at
            self.retry_reasons[key] = wait_reason
            return
        source.failure_outcome = "unavailable" if wait_reason == "failing" else "deferred"
        source.failed = True
        self.retry.pop(key, None)
        self.retry_reasons.pop(key, None)
        if wait_reason != "failing":
            self.long_waits[key] = (retry_at, wait_reason)
        site = self._site_name(key)
        if site in self.skipped_sites:
            return
        self.skipped_sites.add(site)
        if wait_reason == "failing" and result.unavailable:
            log_site_skipped(self.sources.sites[self.queries[key]["site"]], result.unavailable,
                             subject=self.media.title_year)
        else:
            logger.info(f"{self.media.title_year} {site}：{result.observation.error}，"
                        f"要到 {_local_time(retry_at)} 才能再搜，先用其他站点的结果")

    def _candidate_context(self, key: str) -> Optional[Context]:
        """
        取本进程的实时候选；重启后由站点模块按白名单快照恢复种子。
        """
        context = self.live.get(key)
        if context is None:
            saved = self.candidates[key]
            site_id = self.queries[saved["source"]]["site"]
            if site_id == "plugin":
                torrent = TorrentInfo()
                torrent.from_dict(saved["torrent"])
            else:
                torrent = self.owner.run_module("restore_search_torrent", site=self.sources.sites.get(site_id, {}),
                                                record=saved["torrent"], allow_missing=True)
            if not torrent:
                return None
            meta = stored_meta(self.identity[key])
            meta.type = self.media.type or MediaType.UNKNOWN
            context = Context(torrent_info=torrent, meta_info=meta, media_info=self.media,
                              resource_source="search", media_info_is_target=True, match_status="exact")
            self.live[key] = context
        if context.torrent_info is None:
            return None
        context.torrent_info.search_resource_id = key
        return context

    def _coverage(self, key: str) -> set[str]:
        """
        只返回候选仍覆盖的未提交目标，不重复结算已有下载。
        """
        return set(self.identity[key]["targets"] or []) & self.collection.remaining

    def _contexts(self, ready: set[str]) -> tuple[list[Context], set[str]]:
        """
        只恢复覆盖目标全部就绪的未尝试候选，整包不得绕过收集屏障。
        """
        contexts, keys = [], set()
        for key in self.candidates:
            coverage = self._coverage(key)
            if key in self.attempted or not coverage or not coverage <= ready:
                continue
            context = self._candidate_context(key)
            if context is None:
                continue
            contexts.append(context)
            keys.add(key)
        return contexts, keys

    def _recover_candidate(self, key: str) -> Optional[Context]:
        """
        只重取当前最优待提交候选的原页，避免凭据不可持久化时反复重取已提交页面。
        """
        record = self.candidates[key]
        source, page = record["source"], record["page"]
        cursor = self.collection.sources[source]
        if cursor.failure_outcome in SKIPPED_THIS_ROUND:
            # 所在站点本轮已跳过，临时下载票据取不回来，让其他站点的候选继续提交。
            del self.candidates[key]
            self.checkpoint()
            return None
        retry_at = self.retry.get(source)
        if retry_at and retry_at > datetime.now(timezone.utc).isoformat(timespec="seconds"):
            self._defer(waiting_source=source)
        result = self.sources.fetch(source, page, budget=self._budget())
        if result.retry_at:
            self._record_budget_wait(source, result)
            if cursor.failure_outcome not in SKIPPED_THIS_ROUND:
                self._defer(waiting_source=source)
            # 临时票据尚未恢复时不能下载；放弃该候选，让仍可用的次优候选继续提交。
            del self.candidates[key]
            self.checkpoint()
            return None
        if result.observation.outcome != "success":
            failures = self.recovery_failures.get(key, 0) + 1
            if failures < RECOVERY_ATTEMPTS:
                self.recovery_failures[key] = failures
                self._defer()
            # 多次重取仍失败时放弃该候选，让排在后面的候选和兜底继续推进，下一轮搜索再重新发现。
            self.recovery_failures.pop(key, None)
            del self.candidates[key]
            logger.warning(f"{self.media.title_year} 资源所在的 {self._site_name(source)} 第 {page + 1} 页连续 {failures} 次"
                           f"没打开（{result.observation.error or '请求未成功'}），这一轮先不下载它")
            self.checkpoint()
            return None
        self.recovery_failures.pop(key, None)
        self.retry.pop(source, None)
        self.retry_reasons.pop(source, None)
        _, contexts = SearchResultOwner._identify_page(
            torrents=result.torrents, mediainfo=self.media, targets=self.collection.targets,
            custom_words=self.plan.custom_words or [], cache=self.identity, disambiguation=self.disambiguation)
        for resource_id, context in contexts.items():
            if resource_id in self.candidates:
                if context.torrent_info is None:
                    continue
                context.torrent_info.search_resource_id = resource_id
                self.live[resource_id] = context
                self.candidates[resource_id]["torrent"] = torrent_snapshot(context.torrent_info)
        # 原页上已经没有的候选直接移除。
        for resource_id, candidate in list(self.candidates.items()):
            if (candidate["source"], candidate["page"]) == (source, page) and resource_id not in contexts:
                del self.candidates[resource_id]
        self.checkpoint()
        return self.live.get(key) if key in self.candidates else None

    def _filter(self, contexts: list[Context]) -> list[Context]:
        """
        按订阅规则、参数和候选校验过滤并排序。
        """
        return SearchResultOwner._filter_identified_contexts(
            cast(Any, self.owner), contexts, self.media, self.plan.rule_groups or [], self.plan.filter_params or {},
            self.plan.candidate_filter, season_episodes=self.sources.season_episodes,
        )

    def _prepared_batch(self, contexts: list[Context], ready: set[str]) -> tuple[list[Context], set[str]]:
        """
        整包优先时集中恢复覆盖全部目标的候选，其余场景沿用可用前缀分批。

        :param contexts: 已按订阅规则筛选并排序的候选
        :param ready: 本批允许下载的目标
        :return: 通过复核的最新候选及其实际覆盖的目标
        """
        ordered = {cast(str, item.torrent_info.search_resource_id): item
                   for item in contexts if item.torrent_info is not None}
        if self.prefer_complete:
            # 只调整整包与分集的先后，两类内部仍保留规则排序；不能在更早的
            # 缺票据分集处切批，导致后面的整包根本没有机会参与下载选择。
            contexts = sorted(contexts, key=lambda item: item.torrent_info is None or self._coverage(
                cast(str, item.torrent_info.search_resource_id)) != ready)
        batch: set[str] = set()
        for context in contexts:
            if context.torrent_info is None:
                continue
            key = cast(str, context.torrent_info.search_resource_id)
            # 前面的恢复重取原页时，可能已移除同页其他已失效的候选。
            if key not in self.candidates:
                continue
            context = self.live.get(key, context)
            if context.torrent_info is None:
                continue
            coverage = self._coverage(key)
            if not context.torrent_info.enclosure:
                # 全部整包候选须一起交给下载层校验；否则前一个不完整整包可能
                # 在后一个仍待恢复票据时，就被下载层按分集回退并提交。
                complete_pack = self.prefer_complete and coverage == ready
                if batch and not complete_pack:
                    break
                restored = self._recover_candidate(key)
                if (restored is None or restored.torrent_info is None
                        or not restored.torrent_info.enclosure or not self._filter([restored])):
                    # 被拒绝的候选不能占用批次，否则会阻止继续恢复后面的备用资源。
                    self.attempted.add(key)
                    continue
                ordered[key] = restored
                coverage = self._coverage(key)
            if not coverage or not coverage <= ready:
                continue
            batch.add(key)
        # 恢复顺序只用于保证整包能参与选择，下载层回退时仍须沿用原有规则排序。
        prepared = self._recheck_refreshed_candidates(ordered, batch)
        goals = {target for key in prepared for target in self._coverage(key)}
        return list(prepared.values()), goals

    def _recheck_refreshed_candidates(self, ordered: dict[str, Context], batch: set[str]) -> dict[str, Context]:
        """
        重取票据会同时更新同页其他资源，包括已选入批次的资源。提交前只复核尚未筛选过的新对象。

        :param ordered: 各资源最近一次通过筛选的上下文，保留原有规则排序
        :param batch: 本批已准备的资源键
        :return: 仍在站点且符合订阅条件的最新上下文，按原顺序排列
        """
        current = {key: self.live.get(key, item) for key, item in ordered.items()
                   if key in batch and key in self.candidates}
        refreshed = {key: item for key, item in current.items() if item is not ordered[key]}
        if refreshed:
            accepted = self._filter([item for item in refreshed.values()
                                     if item.torrent_info is not None and item.torrent_info.enclosure])
            accepted_keys = {item.torrent_info.search_resource_id for item in accepted if item.torrent_info is not None}
            for key in refreshed.keys() - accepted_keys:
                self.attempted.add(key)
                del current[key]
        return current

    def choose(self, ready: set[str], submit: Callable[[list[Context], set[str]], set[str]]) -> None:
        """
        合集覆盖目标全就绪才提交；同轮已处理候选跨队列恢复不重试，剩余缓存先于共享游标兜底。
        """
        ready = ready - self.collection.deferred
        contexts, keys = self._contexts(ready)
        contexts = self._filter(contexts)
        accepted = {
            cast(str, context.torrent_info.search_resource_id)
            for context in contexts
            if context.torrent_info is not None
        }
        self.attempted.update(keys - accepted)
        batch, goals = self._prepared_batch(contexts, ready)
        settled = submit(batch, goals) if batch else set()
        self.attempted.update(
            cast(str, context.torrent_info.search_resource_id)
            for context in batch
            if context.torrent_info is not None
        )
        self.submitted.update(settled)
        self.collection.settle(settled)
        cached = {target for key, record in self.identity.items() if key in self.candidates and key not in self.attempted
                  for target in record["targets"] or []} & ready
        self._defer_cooling_targets(batch, ready - settled - cached)
        self.collection.deepen(ready - settled - cached)
        self.checkpoint()

    def _defer_cooling_targets(self, batch: list[Context], targets: set[str]) -> None:
        """
        智能模式在已收集候选全冷却时暂缓该目标；无退避事实的失败仍继续寻找替代资源。

        :param batch: 刚交给下载层处理的候选，冷却查询须包含本次新记录的失败
        :param targets: 尚未成功提交且没有待处理缓存候选的目标
        """
        if self.complete_scan or self.candidate_cooldowns is None or not batch or not targets:
            return
        records = self.candidate_cooldowns(batch)
        for target in targets:
            covering = [cast(str, item.torrent_info.search_resource_id) for item in batch
                        if item.torrent_info is not None
                        and target in self._coverage(cast(str, item.torrent_info.search_resource_id))]
            if not covering or any(key not in records for key in covering):
                continue
            first = min((records[key] for key in covering), key=lambda item: item.next_retry_at or "")
            self.collection.deferred.add(target)
            self.cooldowns[target] = (first.error_message, first.next_retry_at)
        if self.collection.deferred & targets:
            logger.info(f"{self.media.title_year} {self.cooldown_text()}，本轮不再为这些目标翻页")

    def _refresh_deferred_targets(self) -> None:
        """
        恢复检查点时复核退避；到期或手工清除后只重新放行对应目标及其候选。
        """
        deferred = self.collection.deferred & self.collection.remaining
        if not deferred:
            return
        contexts = [context for key in self.candidates if self._coverage(key) & deferred
                    and (context := self._candidate_context(key)) is not None]
        records = self.candidate_cooldowns(contexts) if self.candidate_cooldowns else {}
        for target in deferred:
            covering = [cast(str, item.torrent_info.search_resource_id) for item in contexts
                        if item.torrent_info is not None
                        and target in self._coverage(cast(str, item.torrent_info.search_resource_id))]
            if covering and all(key in records for key in covering):
                continue
            self.collection.deferred.discard(target)
            self.cooldowns.pop(target, None)
            self.attempted.difference_update(key for key in self.candidates if target in self._coverage(key))

    def _covered_targets(self) -> set[str]:
        """
        未尝试候选仍覆盖的未提交目标，供第一页先交和站点未收录早停判断使用。
        """
        return {target for key in self.candidates if key not in self.attempted
                for target in self._coverage(key)}

    def _first_pass_targets(self) -> set[str]:
        """
        各站第一页到齐后可以先提交的目标，和只搜第一页时一样快；没选中的由 choose 转入深页兜底。

        只放行已有候选覆盖的目标，没有候选的目标仍按原规则继续翻页，不提前转成完整兜底。
        逐集缺失时各集独立，有候选就先提交。整季缺失时只有第一页已经凑齐全部缺集（整季包或全套散集）
        才先提交，否则继续收集到底：先下一部分散集、后面再来整季包会重复下载。首次下载优先整包时，
        只有整包能先交，全套散集不算，避免深页的整季包失去被选中的机会。
        """
        untried = [key for key in self.candidates if key not in self.attempted]
        covered = self._covered_targets()
        remaining = set(self.collection.remaining)
        if self.prefer_complete:
            # 首次下载优先整包：只有单个资源就覆盖全部缺集才先交，散集凑齐也继续找整包。
            return remaining if any(self._coverage(key) >= remaining for key in untried) else set()
        if self.full:
            return remaining if covered >= remaining else set()
        return covered

    def _has_cached_ready(self) -> bool:
        """
        末页后仍有分批未提交的就绪候选时，先处理缓存，不能提前结束整轮。
        """
        ready = self.collection.ready(full=self.full)
        return any(key not in self.attempted and bool(coverage := self._coverage(key)) and coverage <= ready
                   for key in self.candidates)

    def _reset_changed_contract(self) -> None:
        """
        重搜仅保留经恢复时媒体身份校验的已提交目标。
        """
        self.collection = SearchCollection(search_targets(self.plan), settled=self.collection.settled)
        self.identity, self.candidates, self.live, self.retry, self.retry_reasons = {}, {}, {}, {}, {}
        self.recovery_failures = {}
        self.first_pass_done = False
        self.long_waits = {}
        self.cooldowns = {}
        self.sources.queries = {}
        self.sources.keyword_index = 0
        self.attempted.clear()
        self.restart = False
        self._add_sources(all_names=bool(self.owner.runtime_config.search_multiple_name))
        self.checkpoint()

    def _defer(self, *, waiting_source: Optional[str] = None) -> None:
        """
        按仍可搜索来源的有效冷却时间交还队列，避免过期检查点让任务立即重领。

        :param waiting_source: 等待恢复候选票据的来源；即使已搜到末页也必须保留该来源的冷却
        """
        now = datetime.now(timezone.utc)
        now_at = now.isoformat(timespec="seconds")
        active_sources = self.collection.active_sources(full=self.full)
        if waiting_source is not None and waiting_source not in active_sources:
            active_sources.append(waiting_source)
        active = set(active_sources)
        self.retry = {key: retry_at for key, retry_at in self.retry.items()
                      if key in active and retry_at > now_at}
        self.retry_reasons = {key: reason for key, reason in self.retry_reasons.items() if key in self.retry}
        self.checkpoint()
        # 检查点只保存到秒，向上留一秒可确保实际等待不短于请求间隔。
        future_at = now + timedelta(seconds=AUTOMATIC_REQUEST_INTERVAL + 1)
        default_retry_at = future_at.replace(microsecond=0).isoformat(timespec="seconds")
        retry_at = min(self.retry.values(), default=default_retry_at)
        site_ids = tuple(int(self.queries[key]["site"]) for key in active_sources
                         if self.queries[key]["site"] != "plugin")
        waiting_key = min(self.retry, key=lambda key: self.retry[key], default=None)
        reason = self.retry_reasons.get(waiting_key, "busy") if waiting_key else "slice"
        message = None
        if waiting_key and (datetime.fromisoformat(retry_at) - now).total_seconds() > VISIBLE_WAIT_SECONDS:
            # 只有明显的等待才告诉用户在等哪个站、为什么、几点继续；请求间隔这类停顿属于正常搜索节奏。
            message = f"{self._site_name(waiting_key)} {_WAIT_REASON_TEXT.get(reason, '暂时不能搜索')}，{_local_time(retry_at)} 继续搜索"
            logger.info(f"{self.media.title_year} {message}。{self.progress_text()}")
        else:
            logger.debug(f"{self.media.title_year} 搜索稍停，{_local_time(retry_at)} 继续。{self.progress_text()}")
        raise SubscriptionSearchDeferred(retry_at=retry_at, site_ids=tuple(dict.fromkeys(site_ids)),
                                         wait_reason=reason, message=message)

    def _stopping(self) -> bool:
        """
        在页面和提交边界检查系统停机或当前任务的取消要求。
        """
        return runtime_stop_state.is_system_stopped or bool(self.execution and self.execution.should_stop())

    def _advance_sources(self, keys: list[str], submit: Callable[[list[Context], set[str]], set[str]],
                         started: float) -> bool:
        """
        各来源执行当前一页，处理后才续页；时间片在安全边界交还队列。

        只有网络取页在不同站点之间并发，识别、收集、择源和检查点仍按来源顺序串行。
        """
        advanced = False
        active = set(keys)
        # 上一批没走到的预取页只对本批仍要搜索的来源有效，否则会一直占住下一批并发额度。
        self._prefetched = {key: cached for key, cached in self._prefetched.items() if key in active}
        try:
            for position, key in enumerate(keys):
                if self._stopping():
                    return advanced
                # 先收口上一批并发取页，之后的识别、择源和重取原页都不与在途请求抢同一个站点。
                self._collect_prefetch()
                retry_at = self.retry.get(key)
                if retry_at and retry_at > datetime.now(timezone.utc).isoformat(timespec="seconds"):
                    # 站点已进入等待，先前并发取回的页作废，下一轮重新请求。
                    self._prefetched.pop(key, None)
                    continue
                advanced = self.step(key) or advanced
                chosen = self._settle_ready(submit)
                if self.execution and time.monotonic() - started >= SEARCH_SLICE_SECONDS:
                    self._defer()
                # 提交后可能只剩站点尚未收录的缺集；本批来源列表仍是提交前按旧缺集选出的。
                if chosen and not self.collection.active_sources(full=self.full):
                    break
                # 当前来源处理完才开始下一批：本轮已可结束或要交还队列时不会多发请求。
                self._start_prefetch(keys[position + 1:])
        finally:
            # 异常或提前返回时也要收口在途请求，站点租约不能悬空到租约过期。
            self._collect_prefetch()
        return advanced

    def _settle_ready(self, submit: Callable[[list[Context], set[str]], set[str]]) -> bool:
        """
        按当前就绪目标提交一次。

        :param submit: 择源结果的下载提交入口
        :return: 本次确实有就绪目标并已择源提交时为 True
        """
        ready = self.collection.ready(full=self.full)
        if not self.complete_scan and self.collection.first_pages_ready():
            if not self.first_pass_done:
                self.first_pass_done = True
                ready |= self._first_pass_targets()
            elif (not self.full and self.collection.pending and self.collection.unreleased()
                  and self.collection.pending <= self._covered_targets()):
                # 已就绪集都有候选、其余缺集均为站点未收录时，提交后即可结束本轮；
                # 否则来源无法累积关闭证据，只能翻到页数上限才释放这些集。
                ready |= self.collection.pending
        if not ready:
            return False
        self.choose(ready, submit)
        return True

    def _wait_for_long_waits(self) -> bool:
        """
        本轮没有添加任何下载、又有站只是要等很久（不是出错）时，改为等最早能再搜的站，
        避免把一次到点就能完成的搜索判成失败、拖到下一次定时搜索。

        :return: 已把等待中的来源放回重试队列时为 True，调用方继续循环并按重试时间交还队列
        """
        if self.submitted or not self.long_waits or not (self.collection.remaining - self.collection.deferred):
            return False
        for key, (retry_at, reason) in self.long_waits.items():
            source = self.collection.sources[key]
            source.failed = False
            source.failure_outcome = None
            self.retry[key] = retry_at
            self.retry_reasons[key] = reason
        self.long_waits = {}
        return True

    def _finish_round(self) -> None:
        """
        本轮结束：删除检查点，避免已完成任务的候选与识别缓存长期留存；没有任何成功来源时沿用任务失败语义。
        """
        self.ended = True
        logger.info(f"{self.media.title_year} {self.progress_text()}")
        if self.repository and self.execution and self.snapshot:
            self.repository.delete(snapshot=self.snapshot, task_lease=self.execution.task_lease)
            self.snapshot = None
        sites = [source for key, source in self.collection.sources.items() if not key.startswith("plugin:")]
        plugin_result = any(source.found for key, source in self.collection.sources.items() if key.startswith("plugin:"))
        requested_failure = any(source.failure_outcome not in {None, "skipped"} for source in sites)
        if self.collection.remaining and requested_failure and sites and all(source.failed and not source.next_page for source in sites) and not plugin_result:
            raise SubscriptionSiteSearchFailed("；".join(dict.fromkeys(source.error or "站点搜索失败" for source in sites)))

    def run(self, submit: Callable[[list[Context], set[str]], set[str]]) -> None:
        """
        运行约 60 秒时间片，网络等待交还现有持久队列。
        """
        started = time.monotonic()
        if self.restart:
            self._reset_changed_contract()
        self._refresh_deferred_targets()
        while self.collection.remaining:
            if self._stopping():
                return
            keys = self.collection.active_sources(full=self.full)
            if not keys:
                self.choose(self.collection.ready(full=self.full), submit)
                if self._has_cached_ready() or self.collection.active_sources(full=self.full):
                    continue
                # 智能模式只剩站点未收录目标时不再尝试别名；完整模式仍保留别名的深页收集机会。
                if (not (self.collection.remaining - self.collection.deferred)
                        or not (self.full or self.collection.pending) or not self._add_sources()):
                    if self._wait_for_long_waits():
                        continue
                    self._finish_round()
                    return
                self.checkpoint()
                continue
            advanced = self._advance_sources(keys, submit, started)
            if self._stopping():
                return
            if not advanced:
                if self.execution:
                    self._defer()
                return
        self._finish_round()
