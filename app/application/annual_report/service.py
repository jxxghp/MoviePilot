"""
MoviePilot 2026 年度报告核心流式聚合与脱敏装配服务。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo

from app.application.annual_report.contracts import (
    AgentChatFact,
    AgentInvocationFact,
    AgentTaskRunFact,
    AnnualReportSummarySnapshot,
    AsyncAnnualReportRepository,
    DownloadFact,
    LibraryInventoryFact,
    PluginFact,
    TransferFact,
)
from app.application.annual_report.persona import derive_persona
from app.schemas.annualreport import (
    AnnualReportAgentSummary,
    AnnualReportAgentTool,
    AnnualReportCampaign,
    AnnualReportCompanion,
    AnnualReportData,
    AnnualReportEasterEgg,
    AnnualReportEcosystem,
    AnnualReportHighlight,
    AnnualReportLibraryInventory,
    AnnualReportMilestoneTitle,
    AnnualReportModeItem,
    AnnualReportNightEvent,
    AnnualReportNightGuard,
    AnnualReportOldestPlugin,
    AnnualReportOverview,
    AnnualReportShareItem,
    AnnualReportStorageFlow,
    AnnualReportTaste,
    AnnualReportTopTitle,
    AnnualReportVerdict,
)

ANNUAL_REPORT_YEAR = 2026
ANNUAL_REPORT_EXPIRES_AT = "2027-02-28T23:59:59"
_EXPIRES_AT_NAIVE = datetime(2027, 2, 28, 23, 59, 59)
# 极端大库（如导入数十万首单曲）时对作品频次映射执行有界修剪，保障 O(1) 内存上限。
_TITLE_MAP_SOFT_LIMIT = 4096

_MODE_LABELS: dict[str, str] = {
    "link": "硬链接",
    "softlink": "软链接",
    "copy": "复制",
    "move": "移动",
    "rclone_copy": "Rclone 复制",
    "rclone_move": "Rclone 移动",
    "rclone_copy_delete": "Rclone 移动",
    "delete": "删除整理",
}

_STORAGE_LABELS: dict[str, str] = {
    "local": "本地",
    "u115": "115 网盘",
    "alipan": "阿里云盘",
    "quark": "夸克网盘",
    "u123": "123 云盘",
    "smb": "SMB",
    "rclone": "Rclone",
    "alist": "OpenList",
    "openlist": "OpenList",
}

_CHANNEL_LABELS: dict[str, str] = {
    "telegram": "Telegram",
    "wechat": "企业微信",
    "slack": "Slack",
    "synologychat": "Synology Chat",
    "vocechat": "VoceChat",
    "webpush": "Web 推送",
    "qq": "QQ",
    "feishu": "飞书",
    "web": "WebUI",
    "webui": "WebUI",
    "douban": "豆瓣同步",
    "api": "API",
}

# 更具体的工具前缀必须位于泛化词之前；外部 mcp_* 工具统一归并脱敏为 external_tool。
_AGENT_TOOL_PREFIX_RULES: tuple[tuple[str, str, str], ...] = (
    ("add_subscribe", "add_subscribe", "添加订阅"),
    ("subscribe", "subscribe", "订阅管理"),
    ("search", "search", "资源检索"),
    ("download", "download", "触发下载"),
    ("transfer", "transfer", "媒体整理"),
    ("reorganize", "transfer", "媒体整理"),
    ("plugin", "plugin", "插件调度"),
    ("site", "site", "站点操作"),
    ("workflow", "workflow", "工作流调度"),
    ("task", "task", "定时任务"),
    ("media", "media", "媒体库管理"),
    ("notification", "message", "消息通知"),
    ("message", "message", "消息通知"),
)

_TIB = 1024 ** 4
_GIB = 1024 ** 3
_MIB = 1024 ** 2
_KIB = 1024


class AnnualReportYearError(ValueError):
    """
    请求了当前未开放统计的年度报告年份。
    """


@dataclass(frozen=True)
class _TimedNightCandidate:
    """
    凌晨值守候选事件的内部比较载体。

    :param dt: 发生本地时间
    :param kind: 事件种类（transfer/download/agent_task）
    :param title: 脱敏作品标题
    :param poster_url: 作品海报地址
    """

    dt: datetime
    kind: str
    title: str | None
    poster_url: str | None


@dataclass
class _NightAccumulator:
    """
    24 小时活跃分布与凌晨最晚值守事件的 O(1) 增量累加器。

    :param hourly: 0 至 23 点每小时自动化计数
    :param night_transfers: 凌晨自动整理数
    :param night_downloads: 凌晨自动下载数
    :param night_agent_runs: 凌晨 AI 定时任务数
    :param latest: 当前距当日零点偏移最晚的凌晨事件
    """

    hourly: list[int] = field(default_factory=lambda: [0] * 24)
    night_transfers: int = 0
    night_downloads: int = 0
    night_agent_runs: int = 0
    latest: _TimedNightCandidate | None = None

    def record(
        self,
        *,
        dt: datetime,
        kind: str,
        title: str | None = None,
        poster_url: str | None = None,
    ) -> None:
        """
        增量登记一次自动化事件的时间分布与凌晨值守候选。

        :param dt: 事件本地时间
        :param kind: 事件种类（transfer/download/agent_task）
        :param title: 可选脱敏标题
        :param poster_url: 可选海报地址
        """
        self.hourly[dt.hour] += 1
        if not 0 <= dt.hour < 5:
            return
        if kind == "transfer":
            self.night_transfers += 1
        elif kind == "download":
            self.night_downloads += 1
        elif kind == "agent_task":
            self.night_agent_runs += 1
        candidate = _TimedNightCandidate(dt=dt, kind=kind, title=title, poster_url=poster_url)
        if self.latest is None or _night_sort_key(candidate) > _night_sort_key(self.latest):
            self.latest = candidate

    def build(self) -> AnnualReportNightGuard:
        """
        产出不可变的深夜值守统计对象。

        :return: 深夜值守统计结果
        """
        all_events = sum(self.hourly)
        night_total = self.night_transfers + self.night_downloads + self.night_agent_runs
        night_ratio = round(night_total / all_events, 4) if all_events > 0 else 0.0
        latest_event: AnnualReportNightEvent | None = None
        if self.latest is not None:
            latest_event = AnnualReportNightEvent(
                date=self.latest.dt.strftime("%Y-%m-%d"),
                time=self.latest.dt.strftime("%H:%M"),
                kind=self.latest.kind,
                title=self.latest.title,
                poster_url=self.latest.poster_url,
            )
        return AnnualReportNightGuard(
            hourly_counts=self.hourly,
            night_total=night_total,
            night_ratio=night_ratio,
            night_transfers=self.night_transfers,
            night_downloads=self.night_downloads,
            night_agent_runs=self.night_agent_runs,
            latest_event=latest_event,
        )


@dataclass
class _TransferAccumulator:
    """
    整理历史流式增量聚合器，保持 O(1) 有界内存占用。

    :param total: 整理总条数
    :param succeeded: 成功整理条数
    :param transfer_bytes: 成功整理总字节数
    :param movies: 电影整理数
    :param tvs: 剧集整理数
    :param musics: 音乐曲目整理数
    :param monthly: 12 个月入库计数
    :param day_counter: 年度按日入库计数（最多 366 天）
    :param oldest_year: 最早作品发行年份
    :param newest_year: 最新作品发行年份
    :param first_pair: 年度首部命名入库（时间与里程碑）
    :param last_pair: 年度收官命名入库（时间与里程碑）
    :param categories: 二级分类计数
    :param modes: 整理模式计数
    :param flows: 存储流向计数
    :param title_counts: 作品频次有界计数
    :param title_meta: 作品展示元信息有界映射
    :param fallback_titles: 仅出现 1 次的前 3 部兜底作品
    """

    total: int = 0
    succeeded: int = 0
    transfer_bytes: int = 0
    movies: int = 0
    tvs: int = 0
    musics: int = 0
    monthly: list[int] = field(default_factory=lambda: [0] * 12)
    day_counter: Counter[date] = field(default_factory=Counter)
    oldest_year: int | None = None
    newest_year: int | None = None
    first_pair: tuple[datetime, AnnualReportMilestoneTitle] | None = None
    last_pair: tuple[datetime, AnnualReportMilestoneTitle] | None = None
    categories: Counter[str] = field(default_factory=Counter)
    modes: Counter[str] = field(default_factory=Counter)
    flows: Counter[tuple[str, str]] = field(default_factory=Counter)
    title_counts: Counter[tuple[str, str, str]] = field(default_factory=Counter)
    title_meta: dict[tuple[str, str, str], tuple[str, str | None, str, str | None]] = field(default_factory=dict)
    title_limit: int = _TITLE_MAP_SOFT_LIMIT

    def add(self, dt: datetime, fact: TransferFact, night: _NightAccumulator) -> None:
        """
        将单条落在统计窗口内的整理记录并入各维度累加器。

        :param dt: 本地解析时间
        :param fact: 单条整理事实
        :param night: 24 小时与深夜值守累加器
        """
        self.total += 1
        if not fact.status:
            return
        self.succeeded += 1
        self.monthly[dt.month - 1] += 1
        self.day_counter[dt.date()] += 1
        self.transfer_bytes += max(0, fact.size_bytes)

        media_type = _normalize_media_type(fact.media_type)
        if media_type == "电影":
            self.movies += 1
        elif media_type == "电视剧":
            self.tvs += 1
        elif media_type == "音乐":
            self.musics += 1

        self._record_year(fact.year)
        clean_title = _sanitize_title(fact.title)
        poster = _sanitize_poster_url(fact.image)
        night.record(dt=dt, kind="transfer", title=clean_title, poster_url=poster)

        if clean_title:
            self._record_milestones(dt, clean_title, media_type)
            self._record_title(fact, clean_title, media_type, poster)

        cat = (fact.category or "").strip()
        if cat:
            self.categories[cat] += 1
        mode = (fact.mode or "").strip().lower()
        if mode:
            self.modes[mode] += 1
        src_st = (fact.src_storage or "local").strip().lower() or "local"
        dest_st = (fact.dest_storage or src_st).strip().lower() or src_st
        self.flows[(src_st, dest_st)] += 1

    def _record_year(self, raw: str | None) -> None:
        """
        更新年度作品最早与最新发行年份。

        :param raw: 原始年份字符串
        """
        raw_year = (raw or "").strip()
        if len(raw_year) == 4 and raw_year.isdigit():
            parsed_year = int(raw_year)
            if 1900 <= parsed_year <= 2035:
                if self.oldest_year is None or parsed_year < self.oldest_year:
                    self.oldest_year = parsed_year
                if self.newest_year is None or parsed_year > self.newest_year:
                    self.newest_year = parsed_year

    def _record_milestones(self, dt: datetime, title: str, media_type: str) -> None:
        """
        维护年度首条与末条命名整理作品。

        :param dt: 本地时间
        :param title: 脱敏标题
        :param media_type: 归一化媒体类型
        """
        milestone = AnnualReportMilestoneTitle(
            date=dt.strftime("%Y-%m-%d"),
            title=title,
            media_type=media_type,
        )
        if self.first_pair is None or dt < self.first_pair[0]:
            self.first_pair = (dt, milestone)
        if self.last_pair is None or dt >= self.last_pair[0]:
            self.last_pair = (dt, milestone)

    def _record_title(
        self,
        fact: TransferFact,
        clean_title: str,
        media_type: str,
        poster: str | None,
    ) -> None:
        """
        采用有界重元素裁剪维护作品频次映射，保障大库内存严格受限于 ``title_limit`` 且均摊 O(1)。

        :param fact: 原始整理事实
        :param clean_title: 脱敏标题
        :param media_type: 归一化媒体类型
        :param poster: 合法远程海报地址
        """
        identity_key = (
            (fact.media_source or "").strip().lower(),
            (fact.media_id or clean_title).strip(),
            media_type,
        )
        meta = (clean_title, (fact.year or "").strip() or None, media_type, poster)
        if identity_key not in self.title_counts and len(self.title_counts) >= self.title_limit:
            self._prune_title_map()
        self.title_counts[identity_key] += 1
        existing = self.title_meta.get(identity_key)
        if existing is None or (existing[3] is None and poster is not None):
            self.title_meta[identity_key] = meta

    def _prune_title_map(self) -> None:
        """
        当不同作品键达到上限时保留频次最高的前半数，确保内存严格有界且均摊 O(1) 不触发平方退化。
        """
        target_size = max(3, self.title_limit // 2)
        top_entries = self.title_counts.most_common(target_size)
        kept = Counter(dict(top_entries))
        self.title_counts = kept
        self.title_meta = {key: self.title_meta[key] for key in kept if key in self.title_meta}

    def build_overview(self, *, downloads_total: int, subscribes_completed: int) -> AnnualReportOverview:
        """
        由流式累加结果构造年度总览对象。

        :param downloads_total: 窗口内下载总数
        :param subscribes_completed: 窗口内完结订阅数
        :return: 年度总览模型
        """
        success_rate = round(self.succeeded / self.total, 4) if self.total > 0 else 0.0
        peak_month = 0
        peak_month_count = 0
        for idx, count in enumerate(self.monthly, start=1):
            if count > peak_month_count:
                peak_month = idx
                peak_month_count = count

        busiest_day_date: str | None = None
        busiest_day_count = 0
        if self.day_counter:
            busiest_day, busiest_day_count = self.day_counter.most_common(1)[0]
            busiest_day_date = busiest_day.strftime("%Y-%m-%d")

        return AnnualReportOverview(
            transfers_total=self.total,
            transfers_succeeded=self.succeeded,
            transfer_success_rate=success_rate,
            transfer_bytes=self.transfer_bytes,
            movies_transferred=self.movies,
            tv_transfers=self.tvs,
            music_transfers=self.musics,
            music_tracks=self.musics,
            downloads_total=downloads_total,
            subscribes_completed=subscribes_completed,
            monthly_counts=self.monthly,
            peak_month=peak_month,
            peak_month_count=peak_month_count,
            active_days=len(self.day_counter),
            longest_streak_days=_longest_streak(set(self.day_counter.keys())),
            busiest_day_date=busiest_day_date,
            busiest_day_count=busiest_day_count,
            first_transfer=self.first_pair[1] if self.first_pair else None,
            last_transfer=self.last_pair[1] if self.last_pair else None,
            oldest_year=self.oldest_year,
            newest_year=self.newest_year,
        )

    def build_taste(self, inventory: LibraryInventoryFact) -> AnnualReportTaste:
        """
        由流式累加结果构造口味与片库档案对象。

        :param inventory: 媒体服务器缓存家底
        :return: 口味与流派模型
        """
        total_flows = sum(self.flows.values())
        storage_flows: list[AnnualReportStorageFlow] = []
        if total_flows > 0:
            for (src_st, dest_st), count in self.flows.most_common(4):
                label = (
                    f"{_label_storage(src_st)}整理"
                    if src_st == dest_st
                    else f"{_label_storage(src_st)} → {_label_storage(dest_st)}"
                )
                storage_flows.append(
                    AnnualReportStorageFlow(
                        from_storage=src_st,
                        to_storage=dest_st,
                        label=label,
                        count=count,
                        ratio=round(count / total_flows, 4),
                    )
                )

        top_titles: list[AnnualReportTopTitle] = []
        for identity_key, count in self.title_counts.most_common(3):
            meta = self.title_meta.get(identity_key)
            if meta is None:
                continue
            title, year_text, media_type, poster_url = meta
            top_titles.append(
                AnnualReportTopTitle(
                    title=title,
                    year=year_text,
                    media_type=media_type,
                    count=count,
                    poster_url=poster_url,
                )
            )

        library_inventory: AnnualReportLibraryInventory | None = None
        if inventory.movies > 0 or inventory.series > 0 or inventory.episodes > 0:
            library_inventory = AnnualReportLibraryInventory(
                movies=inventory.movies,
                series=inventory.series,
                episodes=inventory.episodes,
                servers=list(inventory.servers),
            )

        return AnnualReportTaste(
            top_categories=_top_share_items(self.categories, limit=5),
            top_modes=_top_mode_items(self.modes, limit=4),
            storage_flows=storage_flows,
            top_titles=top_titles,
            library_inventory=library_inventory,
        )


@dataclass
class _DownloadAccumulator:
    """
    下载历史流式增量聚合器，保持 O(1) 内存占用。

    :param total: 窗口内下载总数
    :param downloaders: 下载器使用频次
    :param channels: 下单渠道使用频次
    """

    total: int = 0
    downloaders: Counter[str] = field(default_factory=Counter)
    channels: Counter[str] = field(default_factory=Counter)

    def add(self, dt: datetime, fact: DownloadFact, night: _NightAccumulator) -> None:
        """
        将单条下载记录并入总量、渠道与深夜累加器。

        :param dt: 本地解析时间
        :param fact: 单条下载事实
        :param night: 深夜值守累加器
        """
        self.total += 1
        if fact.downloader and fact.downloader.strip():
            self.downloaders[fact.downloader.strip()] += 1
        if fact.channel and fact.channel.strip():
            self.channels[_label_channel(fact.channel)] += 1
        night.record(
            dt=dt,
            kind="download",
            title=_sanitize_title(fact.title),
            poster_url=_sanitize_poster_url(fact.poster),
        )


def _night_sort_key(item: _TimedNightCandidate) -> tuple[int, int, datetime]:
    """
    深夜最晚比较键：按距当日零点偏移秒数优先（04:52 晚于 01:15），其次优先有标题与较新日期。

    :param item: 深夜候选事件
    :return: 可比较元组
    """
    return (
        item.dt.hour * 3600 + item.dt.minute * 60 + item.dt.second,
        1 if item.title else 0,
        item.dt,
    )


def _local_now() -> datetime:
    """
    返回当前系统本地时间（含时区信息）。
    """
    return datetime.now().astimezone()


def _parse_local_datetime(
    raw: str | None,
    *,
    target_tz: tzinfo | None = None,
) -> datetime | None:
    """
    将数据库中的日期时间字符串解析为目标本地时区的无时区 ``datetime``。

    :param raw: 原始日期或时间戳文本
    :param target_tz: 目标本地时区；带时区的 ISO 时间会换算至此后再剥离 tzinfo
    :return: 解析成功的本地无时区时间，无法解析时返回 None
    """
    text = (raw or "").strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if parsed.tzinfo is not None:
        converted = parsed.astimezone(target_tz) if target_tz is not None else parsed.astimezone()
        return converted.replace(tzinfo=None)
    return parsed


def _sanitize_poster_url(raw: str | None) -> str | None:
    """
    仅放行常规 HTTP/HTTPS 海报地址，拒绝本地文件路径或异常协议。

    :param raw: 原始图片字段值
    :return: 清洗后的远程 URL 或 None
    """
    text = (raw or "").strip()
    if text.startswith(("https://", "http://")):
        return text
    return None


def _sanitize_title(raw: str | None) -> str | None:
    """
    剥离控制字符并截断超长作品标题。

    :param raw: 原始作品标题
    :return: 清洗后的非空标题或 None
    """
    if not raw:
        return None
    cleaned = "".join(ch for ch in raw if ord(ch) >= 0x20 and ord(ch) != 0x7F).strip()
    if not cleaned:
        return None
    return cleaned[:80]


def _format_bytes(value: float) -> str:
    """
    将字节数格式化为易读的 TB / GB / MB 字符串。

    :param value: 非负字节数
    :return: 带单位的展示字符串
    """
    if value >= _TIB:
        return f"{value / _TIB:.2f} TB"
    if value >= _GIB:
        return f"{value / _GIB:.2f} GB"
    if value >= _MIB:
        return f"{value / _MIB:.1f} MB"
    if value >= _KIB:
        return f"{value / _KIB:.0f} KB"
    return f"{int(value)} B"


def _label_mode(code: str | None) -> str:
    """
    将整理模式编码映射为中文标签。

    :param code: 整理模式原始值
    :return: 中文展示名
    """
    key = (code or "").strip().lower()
    if not key:
        return "其他"
    return _MODE_LABELS.get(key, key)


def _label_storage(code: str | None) -> str:
    """
    将存储类型编码映射为中文标签。

    :param code: 存储类型原始值
    :return: 中文展示名
    """
    key = (code or "").strip().lower()
    if not key:
        return "本地"
    return _STORAGE_LABELS.get(key, key)


def _label_channel(code: str | None) -> str:
    """
    将消息或下单渠道名称归一化为展示标签。

    :param code: 原始渠道名
    :return: 归一化展示名
    """
    raw = (code or "").strip()
    if not raw:
        return "WebUI"
    return _CHANNEL_LABELS.get(raw.lower(), raw)


def _normalize_agent_tool(tool_name: str) -> tuple[str, str]:
    """
    将 AI 助手工具名归一化为白名单规范能力键与中文标签，屏蔽外部 MCP 私有服务名。

    :param tool_name: 工具原始名称
    :return: ``(canonical_code, label)`` 脱敏二元组
    """
    lowered = tool_name.strip().lower()
    if lowered.startswith("mcp_"):
        return ("external_tool", "智能代办")
    for token, canonical_code, label in _AGENT_TOOL_PREFIX_RULES:
        if token in lowered:
            return (canonical_code, label)
    return ("external_tool", "智能代办")


def _normalize_media_type(raw: str | None) -> str:
    """
    统一媒体类型文本为电影、电视剧、音乐或其他。

    :param raw: 原始媒体类型字段
    :return: 归一化后的媒体类型标签
    """
    text = (raw or "").strip()
    lowered = text.lower()
    if text in {"电影", "映画"} or lowered == "movie":
        return "电影"
    if text in {"电视剧", "劇集", "剧集"} or lowered in {"tv", "series", "show"}:
        return "电视剧"
    if text in {"音乐", "音樂"} or lowered in {"music", "audio"}:
        return "音乐"
    return text


def _longest_streak(days: set[date]) -> int:
    """
    计算去重日期集合中的最长连续天数。

    :param days: 有活动发生的日期集合
    :return: 最长连续天数
    """
    if not days:
        return 0
    ordered = sorted(days)
    best = 1
    current = 1
    for prev, curr in zip(ordered, ordered[1:]):
        if (curr - prev).days == 1:
            current += 1
            if current > best:
                best = current
        else:
            current = 1
    return best


def _top_share_items(
    counter: Counter[str],
    *,
    limit: int,
    label_fn: Callable[[str], str] | None = None,
    include_code: bool = False,
) -> list[AnnualReportShareItem]:
    """
    将计数表按降序转换为带占比的排行列表。

    :param counter: 原始计数表
    :param limit: 返回条数上限
    :param label_fn: 可选的键转展示名函数
    :param include_code: 是否在条目中保留原始键
    :return: 占比排行列表
    """
    total = sum(counter.values())
    if total <= 0:
        return []
    items: list[AnnualReportShareItem] = []
    for key, count in counter.most_common(limit):
        if count <= 0:
            continue
        items.append(
            AnnualReportShareItem(
                name=label_fn(key) if label_fn else key,
                code=key if include_code else None,
                count=count,
                ratio=round(count / total, 4),
            )
        )
    return items


def _top_mode_items(counter: Counter[str], *, limit: int) -> list[AnnualReportModeItem]:
    """
    将整理模式计数表转换为含 ``code`` 与 ``label`` 的排行列表。

    :param counter: 整理模式原始计数表
    :param limit: 返回条数上限
    :return: 整理模式占比排行列表
    """
    total = sum(counter.values())
    if total <= 0:
        return []
    return [
        AnnualReportModeItem(
            code=code,
            label=_label_mode(code),
            count=count,
            ratio=round(count / total, 4),
        )
        for code, count in counter.most_common(limit)
        if count > 0
    ]


class AnnualReportService:
    """
    流式汇总并装配 MoviePilot 2026 年度报告的应用服务。
    """

    def __init__(
        self,
        repository: AsyncAnnualReportRepository,
        *,
        now_provider: Callable[[], datetime] = _local_now,
        plugin_name_resolver: Callable[[str], str | None] | None = None,
        plugin_state_resolver: Callable[[str], bool | None] | None = None,
    ) -> None:
        """
        注入只读年度数据仓储、时间提供器与可选插件运行时解析回调。

        :param repository: 年度统计事实只读仓储
        :param now_provider: 返回当前本地时间的无参函数
        :param plugin_name_resolver: 按插件标识解析本地中文展示名的回调，缺失时回退为插件标识
        :param plugin_state_resolver: 按插件标识查询业务启用状态的回调，未物化时回退配置启用位
        """
        self._repository = repository
        self._now_provider = now_provider
        self._plugin_name_resolver = plugin_name_resolver
        self._plugin_state_resolver = plugin_state_resolver

    async def build_report(self, *, year: int = ANNUAL_REPORT_YEAR) -> AnnualReportData:
        """
        流式扫描大表并生成指定年份的完整脱敏年度报告。

        :param year: 统计年份，当前仅支持 2026
        :return: 可直接下发前端展示与本地导图的年度报告载荷
        :raises AnnualReportYearError: 请求了不支持的年份
        """
        if year != ANNUAL_REPORT_YEAR:
            raise AnnualReportYearError(f"仅支持查询 {ANNUAL_REPORT_YEAR} 年度报告")

        now_aware = self._now_provider()
        target_tz = now_aware.tzinfo
        now_naive = now_aware.replace(tzinfo=None)
        is_final = now_naive.year > year
        window_start = datetime(year, 1, 1, 0, 0, 0)
        year_end = datetime(year + 1, 1, 1, 0, 0, 0)
        window_end = year_end if is_final else min(year_end, now_naive + timedelta(seconds=1))
        exact_end = max(window_start, window_end)

        window_start_aware = window_start.replace(tzinfo=target_tz) if target_tz else window_start.astimezone()
        window_end_aware = exact_end.replace(tzinfo=target_tz) if target_tz else exact_end.astimezone()

        start_text = f"{year}-01-01 00:00:00"
        end_text = f"{year + 1}-01-01 00:00:00"
        # 终版采用次年纯日期上界避免旧的日期短串（如 "2027-01-01"）被字典序误判为小于 "2027-01-01 00:00:00"。
        exact_end_text = f"{year + 1}-01-01" if is_final else exact_end.strftime("%Y-%m-%d %H:%M:%S")
        summary = await self._repository.load_summary_snapshot(
            start_text=start_text,
            end_text=end_text,
            exact_end_text=exact_end_text,
            # AgentInvocation 按 UTC ISO-8601 落库，SQL 区间前后各宽 1 天后再按本地时区精确裁剪。
            invocation_start_text=f"{year - 1}-12-31T00:00:00",
            invocation_end_text=f"{year + 1}-01-02T00:00:00",
            window_start_ts=window_start_aware.timestamp(),
            window_end_ts=window_end_aware.timestamp(),
        )

        night_acc = _NightAccumulator()
        transfer_acc = _TransferAccumulator()
        async for transfer_batch in self._repository.iter_transfer_batches(start_text=start_text, end_text=end_text):
            for transfer_fact in transfer_batch:
                dt = _parse_local_datetime(transfer_fact.date, target_tz=target_tz)
                if dt is not None and window_start <= dt < window_end:
                    transfer_acc.add(dt, transfer_fact, night_acc)

        download_acc = _DownloadAccumulator()
        async for download_batch in self._repository.iter_download_batches(start_text=start_text, end_text=end_text):
            for download_fact in download_batch:
                dt = _parse_local_datetime(download_fact.date, target_tz=target_tz)
                if dt is not None and window_start <= dt < window_end:
                    download_acc.add(dt, download_fact, night_acc)

        timed_agent_runs = self._filter_agent_runs(summary.agent_task_runs, window_start, window_end, target_tz)
        for run_dt in timed_agent_runs:
            night_acc.record(dt=run_dt, kind="agent_task")

        companion = self._build_companion(summary.earliest_record_candidates, now_naive, target_tz)
        overview = transfer_acc.build_overview(
            downloads_total=download_acc.total,
            subscribes_completed=max(0, summary.subscribes_completed),
        )
        night_guard = night_acc.build()
        taste = transfer_acc.build_taste(summary.library_inventory)
        ecosystem = self._build_ecosystem(
            summary=summary,
            download_acc=download_acc,
            timed_agent_runs_count=len(timed_agent_runs),
            window_start=window_start,
            window_end=window_end,
            target_tz=target_tz,
            plugin_name_resolver=self._plugin_name_resolver,
            plugin_state_resolver=self._plugin_state_resolver,
        )
        verdict = self._build_verdict(
            companion=companion,
            overview=overview,
            night_guard=night_guard,
            taste=taste,
            ecosystem=ecosystem,
            summary=summary,
        )

        period_label = (
            f"{year} 全年终版"
            if is_final
            else f"截至 {now_naive.year} 年 {now_naive.month} 月 {now_naive.day} 日"
        )

        return AnnualReportData(
            year=year,
            is_final=is_final,
            period_label=period_label,
            generated_at=now_aware.isoformat(timespec="seconds"),
            campaign=AnnualReportCampaign(
                entry_visible=now_naive <= _EXPIRES_AT_NAIVE,
                expires_at=ANNUAL_REPORT_EXPIRES_AT,
            ),
            companion=companion,
            overview=overview,
            night_guard=night_guard,
            taste=taste,
            ecosystem=ecosystem,
            verdict=verdict,
        )

    @staticmethod
    def _filter_agent_runs(
        runs: tuple[AgentTaskRunFact, ...],
        start: datetime,
        end: datetime,
        target_tz: tzinfo | None,
    ) -> list[datetime]:
        """
        解析并筛出落在统计窗口内的 AI 定时任务成功执行时间。

        :param runs: 原始运行记录集合
        :param start: 窗口起点（含）
        :param end: 窗口终点（不含）
        :param target_tz: 目标本地时区
        :return: 执行时间列表
        """
        result: list[datetime] = []
        for fact in runs:
            dt = _parse_local_datetime(fact.started_at, target_tz=target_tz)
            if dt is not None and start <= dt < end:
                result.append(dt)
        return result

    @staticmethod
    def _build_companion(
        earliest_candidates: tuple[str, ...],
        now: datetime,
        target_tz: tzinfo | None,
    ) -> AnnualReportCompanion | None:
        """
        逐条按目标本地时区解析跨表候选最早日期，过滤脏值与未来时间后取真实最早日期。

        :param earliest_candidates: 跨表采样的候选最早日期字符串元组
        :param now: 当前本地时间
        :param target_tz: 目标本地时区
        :return: 同行跨度对象，无有效历史记录时返回 None
        """
        valid_dates: list[datetime] = []
        for raw in earliest_candidates:
            parsed = _parse_local_datetime(raw, target_tz=target_tz)
            if parsed is not None and parsed.year >= 2022 and parsed.date() <= now.date():
                valid_dates.append(parsed)
        if not valid_dates:
            return None
        earliest = min(valid_dates)
        days = max(1, (now.date() - earliest.date()).days + 1)
        return AnnualReportCompanion(
            since_date=earliest.strftime("%Y-%m-%d"),
            days=days,
        )

    @staticmethod
    def _build_ecosystem(
        *,
        summary: AnnualReportSummarySnapshot,
        download_acc: _DownloadAccumulator,
        timed_agent_runs_count: int,
        window_start: datetime,
        window_end: datetime,
        target_tz: tzinfo | None,
        plugin_name_resolver: Callable[[str], str | None] | None = None,
        plugin_state_resolver: Callable[[str], bool | None] | None = None,
    ) -> AnnualReportEcosystem:
        """
        汇总 AI 助手搭档、主力下载器、下单渠道、消息汇报、MCP 接入与插件生态。

        :param summary: 轻量汇总快照
        :param download_acc: 下载流式累加器
        :param timed_agent_runs_count: 窗口内 AI 定时任务成功运行数
        :param window_start: 窗口起点（含）
        :param window_end: 窗口终点（不含）
        :param target_tz: 目标本地时区
        :param plugin_name_resolver: 可选插件展示名解析回调
        :param plugin_state_resolver: 可选插件业务启用状态解析回调
        :return: 生态统计对象
        """
        agent = _build_agent_summary(
            chats=summary.agent_chats,
            invocations=summary.agent_invocations,
            task_runs_count=timed_agent_runs_count,
            start=window_start,
            end=window_end,
            target_tz=target_tz,
        )

        top_downloaders = _top_share_items(download_acc.downloaders, limit=1)
        top_channels = _top_share_items(download_acc.channels, limit=1)
        active_plugins = tuple(
            plugin
            for plugin in summary.enabled_plugins
            if _is_plugin_active(plugin, plugin_state_resolver=plugin_state_resolver)
        )
        oldest_plugin = _pick_oldest_plugin(
            active_plugins,
            target_tz,
            plugin_name_resolver=plugin_name_resolver,
        )

        return AnnualReportEcosystem(
            agent=agent,
            top_downloader=top_downloaders[0] if top_downloaders else None,
            top_channel=top_channels[0] if top_channels else None,
            messages_sent=max(0, summary.messages.sent_count),
            messages_received=max(0, summary.messages.received_count),
            plugins_enabled=len(active_plugins),
            oldest_plugin=oldest_plugin,
            mcp_active_clients=max(0, summary.mcp_active_clients),
        )

    @staticmethod
    def _build_verdict(
        *,
        companion: AnnualReportCompanion | None,
        overview: AnnualReportOverview,
        night_guard: AnnualReportNightGuard,
        taste: AnnualReportTaste,
        ecosystem: AnnualReportEcosystem,
        summary: AnnualReportSummarySnapshot,
    ) -> AnnualReportVerdict:
        """
        生成年度称号、专属行为彩蛋与动态片尾演职员表亮点（按 > 0 自动补位）。

        :param companion: 同行跨度
        :param overview: 年度总览
        :param night_guard: 深夜值守统计
        :param taste: 媒体口味与流派
        :param ecosystem: 生态统计
        :param summary: 轻量汇总快照
        :return: 年度评语、彩蛋与演职员表对象
        """
        persona_title, persona_subtitle = derive_persona(
            overview=overview,
            night_guard=night_guard,
            taste=taste,
            ecosystem=ecosystem,
        )
        easter_egg = _pick_easter_egg(
            companion=companion,
            overview=overview,
            taste=taste,
            ecosystem=ecosystem,
        )
        highlights = _collect_highlights(
            overview=overview,
            ecosystem=ecosystem,
            summary=summary,
        )

        return AnnualReportVerdict(
            persona_title=persona_title,
            persona_subtitle=persona_subtitle,
            easter_egg=easter_egg,
            highlights=highlights[:6],
        )


def _collect_highlights(
    *,
    overview: AnnualReportOverview,
    ecosystem: AnnualReportEcosystem,
    summary: AnnualReportSummarySnapshot,
) -> list[AnnualReportHighlight]:
    """
    按优先级收集片尾演职员表动态亮点，确保零值项自动省略。

    :param overview: 年度总览
    :param ecosystem: 生态统计
    :param summary: 轻量汇总快照
    :return: 非空亮点列表
    """
    highlights: list[AnnualReportHighlight] = []
    if overview.transfer_bytes > 0:
        highlights.append(
            AnnualReportHighlight(
                key="transfer_bytes",
                label="全年自动搬运体量",
                value=_format_bytes(overview.transfer_bytes),
            )
        )
    if ecosystem.mcp_active_clients > 0:
        highlights.append(
            AnnualReportHighlight(
                key="mcp_clients",
                label="MCP 外部智能体接入",
                value=f"{ecosystem.mcp_active_clients} 个活跃客户端",
            )
        )
    if summary.workflow.total_runs > 0:
        highlights.append(
            AnnualReportHighlight(
                key="workflow_runs",
                label="自动化工作流静默执行",
                value=f"{summary.workflow.total_runs:,} 次",
            )
        )
    if overview.music_tracks > 0:
        highlights.append(
            AnnualReportHighlight(
                key="music_tracks",
                label="音乐库自动整理",
                value=f"{overview.music_tracks:,} 首",
            )
        )
    if summary.site_totals.total_upload_bytes > 0:
        highlights.append(
            AnnualReportHighlight(
                key="site_upload",
                label="跨站累计上传量级",
                value=_format_bytes(summary.site_totals.total_upload_bytes),
            )
        )
    if summary.site_totals.total_seeding_bytes > 0:
        highlights.append(
            AnnualReportHighlight(
                key="site_seeding",
                label="在保总体积量级",
                value=_format_bytes(summary.site_totals.total_seeding_bytes),
            )
        )
    if overview.transfers_total > 0:
        highlights.append(
            AnnualReportHighlight(
                key="transfer_success_rate",
                label="自动化整理成功率",
                value=f"{overview.transfer_success_rate * 100:.1f}%",
            )
        )
    if overview.active_days > 0:
        highlights.append(
            AnnualReportHighlight(
                key="active_days",
                label="年度自动化运转天数",
                value=f"{overview.active_days:,} 天",
            )
        )
    if ecosystem.messages_sent > 0:
        highlights.append(
            AnnualReportHighlight(
                key="messages_sent",
                label="全年状态汇报推送",
                value=f"{ecosystem.messages_sent:,} 条",
            )
        )
    return highlights


def _pick_easter_egg(
    *,
    companion: AnnualReportCompanion | None,
    overview: AnnualReportOverview,
    taste: AnnualReportTaste,
    ecosystem: AnnualReportEcosystem,
) -> AnnualReportEasterEgg | None:
    """
    按「个人记忆点优先、普遍基线后置」挑选最贴合的一条轻量趣味彩蛋。

    :param companion: 同行跨度
    :param overview: 年度总览
    :param taste: 媒体口味与精选作品
    :param ecosystem: 生态统计
    :return: 命中的彩蛋对象，未命中返回 None
    """
    top_series = next(
        (item for item in taste.top_titles if item.media_type == "电视剧" and item.count >= 30),
        None,
    )
    if top_series is not None:
        return AnnualReportEasterEgg(
            key="long_chase",
            tag="长情追更",
            text=f"全年自动整理入库 {top_series.count} 次，一路追更全程零手动。",
            title=top_series.title,
        )
    if overview.oldest_year and overview.newest_year and (overview.newest_year - overview.oldest_year) >= 40:
        span = overview.newest_year - overview.oldest_year
        return AnnualReportEasterEgg(
            key="cinema_time_travel",
            tag="影史考古",
            text=f"一年之间，你的片库穿越了 {span} 年银幕时光（{overview.oldest_year} → {overview.newest_year}）。",
        )
    if overview.transfer_bytes >= 12 * _TIB:
        disks = max(1, round(overview.transfer_bytes / (4 * _TIB)))
        return AnnualReportEasterEgg(
            key="storage_disks",
            tag="仓鼠本色",
            text=f"今年自动搬运的数据，约等于默默填满了 {disks} 块 4TB 硬盘。",
        )
    top_channel = ecosystem.top_channel
    if ecosystem.agent.sessions >= 15 or (
        top_channel is not None
        and top_channel.name != "WebUI"
        and top_channel.ratio >= 0.7
        and overview.downloads_total >= 30
    ):
        return AnnualReportEasterEgg(
            key="voice_command",
            tag="动口不动手",
            text="动动嘴皮就管好了整座片库，连 Web 后台都懒得常开。",
        )
    if overview.transfers_total >= 100 and overview.transfer_success_rate >= 0.99:
        rate_pct = overview.transfer_success_rate * 100
        return AnnualReportEasterEgg(
            key="steady_autopilot",
            tag="装完就忘",
            text=f"{rate_pct:.1f}% 零人工介入，真正把自动化跑成了空气一样的存在。",
        )
    if companion is None or companion.days <= 30 or overview.transfers_total < 10:
        return AnnualReportEasterEgg(
            key="new_captain",
            tag="新舰启航",
            text="刚刚启航的新舰长，自动化轨道已就位，2027 精彩才刚开始。",
        )
    return None


def _build_agent_summary(
    *,
    chats: tuple[AgentChatFact, ...],
    invocations: tuple[AgentInvocationFact, ...],
    task_runs_count: int,
    start: datetime,
    end: datetime,
    target_tz: tzinfo | None,
) -> AnnualReportAgentSummary:
    """
    聚合窗口内的 AI 助手对话、工具执行与自主定时任务统计。

    :param chats: 会话事实列表
    :param invocations: 成功写工具调用事实列表
    :param task_runs_count: 窗口内成功定时任务次数
    :param start: 窗口起点（含）
    :param end: 窗口终点（不含）
    :param target_tz: 目标本地时区
    :return: AI 助手年度摘要
    """
    sessions = 0
    messages = 0
    chat_channels: Counter[str] = Counter()
    for chat in chats:
        dt = _parse_local_datetime(chat.updated_at, target_tz=target_tz)
        if dt is not None and start <= dt < end:
            sessions += 1
            messages += max(0, chat.message_count)
            chat_channels[_label_channel(chat.channel)] += 1

    tool_counter: Counter[tuple[str, str]] = Counter()
    invocations_succeeded = 0
    for inv in invocations:
        dt = _parse_local_datetime(inv.updated_at, target_tz=target_tz)
        if dt is not None and start <= dt < end:
            invocations_succeeded += 1
            tool_counter[_normalize_agent_tool(inv.tool_name)] += 1

    top_tools: list[AnnualReportAgentTool] = [
        AnnualReportAgentTool(
            name=canonical_code,
            label=label,
            count=count,
        )
        for (canonical_code, label), count in tool_counter.most_common(3)
    ]

    top_channel = chat_channels.most_common(1)[0][0] if chat_channels else None
    enabled = sessions > 0 or invocations_succeeded > 0 or task_runs_count > 0
    return AnnualReportAgentSummary(
        enabled=enabled,
        sessions=sessions,
        messages=messages,
        top_channel=top_channel,
        invocations_succeeded=invocations_succeeded,
        top_tools=top_tools,
        task_runs_succeeded=task_runs_count,
    )


def _is_plugin_active(
    plugin: PluginFact,
    *,
    plugin_state_resolver: Callable[[str], bool | None] | None = None,
) -> bool:
    """
    判断位于安装清单中的插件实例是否真正处于业务启用态。

    优先采用运行期 ``get_state()`` 结果；运行时尚未物化或未实例化时回退至持久化配置中的 ``enabled`` 位。

    :param plugin: 单条插件实例事实
    :param plugin_state_resolver: 可选运行态启用检查回调
    :return: 该插件是否应计入已启用统计
    """
    if plugin_state_resolver is not None:
        target_id = (plugin.instance_id or "").strip() or plugin.plugin_id
        runtime_state = plugin_state_resolver(target_id)
        if runtime_state is not None:
            return bool(runtime_state)
    if plugin.config_enabled is not None:
        return plugin.config_enabled
    return True


def _pick_oldest_plugin(
    plugins: tuple[PluginFact, ...],
    target_tz: tzinfo | None,
    *,
    plugin_name_resolver: Callable[[str], str | None] | None = None,
) -> AnnualReportOldestPlugin | None:
    """
    从已启用插件中挑选陪伴时间最早的一枚。

    展示名按「实例覆盖名 → 运行时插件中文名 → 源插件标识」顺序解析，仅在无法拿到展示名时回退标识。

    :param plugins: 已启用插件事实列表
    :param target_tz: 目标本地时区
    :param plugin_name_resolver: 可选插件展示名解析回调
    :return: 元老插件摘要或 None
    """
    candidates: list[tuple[datetime, PluginFact]] = []
    for plugin in plugins:
        dt = _parse_local_datetime(plugin.created_at, target_tz=target_tz)
        if dt is not None:
            candidates.append((dt, plugin))
    if not candidates:
        return None
    earliest_dt, plugin = min(candidates, key=lambda item: item[0])
    display_name = (plugin.plugin_name or "").strip()
    if not display_name and plugin_name_resolver is not None:
        lookup_ids: list[str] = []
        if plugin.instance_id and plugin.instance_id.strip():
            lookup_ids.append(plugin.instance_id.strip())
        if plugin.plugin_id and plugin.plugin_id.strip() not in lookup_ids:
            lookup_ids.append(plugin.plugin_id.strip())
        for lookup_id in lookup_ids:
            resolved = plugin_name_resolver(lookup_id)
            if isinstance(resolved, str) and resolved.strip():
                display_name = resolved.strip()
                break
    if not display_name:
        display_name = plugin.plugin_id
    return AnnualReportOldestPlugin(
        id=plugin.plugin_id,
        name=display_name,
        since_date=earliest_dt.strftime("%Y-%m-%d"),
    )
