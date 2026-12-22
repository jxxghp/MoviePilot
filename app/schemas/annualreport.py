"""
年度报告响应模型定义。
"""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field


class AnnualReportCampaign(BaseModel):
    """
    年度报告活动窗口与入口展示状态。
    """

    entry_visible: bool = Field(default=True, description="当前时刻是否在活动入口可见窗口内")
    expires_at: str = Field(..., description="入口自动隐藏截止时间（ISO 8601 本地时间）")


class AnnualReportCompanion(BaseModel):
    """
    实例最早可溯历史记录至今的同行跨度。
    """

    since_date: str = Field(..., description="最早可溯记录日期（YYYY-MM-DD）")
    days: int = Field(..., ge=1, description="可溯同行累计天数")


class AnnualReportMilestoneTitle(BaseModel):
    """
    年度首部或收官入库作品摘要。
    """

    date: str = Field(..., description="记录日期（YYYY-MM-DD）")
    title: str = Field(..., description="作品标题")
    media_type: str = Field(default="", description="媒体类型（电影/电视剧/音乐）")


class AnnualReportOverview(BaseModel):
    """
    年度自动化入库、下载与订阅总览。
    """

    transfers_total: int = Field(default=0, ge=0, description="年度整理记录总数")
    transfers_succeeded: int = Field(default=0, ge=0, description="年度成功整理次数")
    transfer_success_rate: float = Field(default=0.0, ge=0.0, le=1.0, description="整理成功率（0..1）")
    transfer_bytes: int = Field(default=0, ge=0, description="年度成功整理文件总字节数")
    movies_transferred: int = Field(default=0, ge=0, description="电影整理次数")
    tv_transfers: int = Field(default=0, ge=0, description="剧集整理次数")
    music_transfers: int = Field(default=0, ge=0, description="音乐整理次数")
    music_tracks: int = Field(default=0, ge=0, description="音乐整理曲目数")
    downloads_total: int = Field(default=0, ge=0, description="年度下载任务总数")
    subscribes_completed: int = Field(default=0, ge=0, description="年度完结订阅数")
    monthly_counts: List[int] = Field(
        default_factory=lambda: [0] * 12,
        description="1 至 12 月自动化入库计数",
    )
    peak_month: int = Field(default=0, ge=0, le=12, description="入库最多的月份（1..12，无数据为 0）")
    peak_month_count: int = Field(default=0, ge=0, description="波峰月入库计数")
    active_days: int = Field(default=0, ge=0, description="年度发生自动化的去重天数")
    longest_streak_days: int = Field(default=0, ge=0, description="最长连续自动化入库天数")
    busiest_day_date: Optional[str] = Field(default=None, description="单日入库最多日期（YYYY-MM-DD）")
    busiest_day_count: int = Field(default=0, ge=0, description="单日最高入库次数")
    first_transfer: Optional[AnnualReportMilestoneTitle] = Field(default=None, description="年度首部入库作品")
    last_transfer: Optional[AnnualReportMilestoneTitle] = Field(default=None, description="年度收官入库作品")
    oldest_year: Optional[int] = Field(default=None, description="年度入库作品最早发行年份")
    newest_year: Optional[int] = Field(default=None, description="年度入库作品最新发行年份")


class AnnualReportNightEvent(BaseModel):
    """
    凌晨时段最晚一次自动值守事件摘要。
    """

    date: str = Field(..., description="发生日期（YYYY-MM-DD）")
    time: str = Field(..., description="发生时刻（HH:MM）")
    kind: str = Field(..., description="事件类型（transfer/download/agent_task）")
    title: Optional[str] = Field(default=None, description="关联作品标题（已脱敏，不含路径与种子名）")
    poster_url: Optional[str] = Field(default=None, description="关联作品海报地址")


class AnnualReportNightGuard(BaseModel):
    """
    24 小时自动化活跃分布与凌晨静默值守统计。
    """

    hourly_counts: List[int] = Field(
        default_factory=lambda: [0] * 24,
        description="0 至 23 点每小时自动化次数",
    )
    night_total: int = Field(default=0, ge=0, description="00:00-04:59 凌晨自动值守总次数")
    night_ratio: float = Field(default=0.0, ge=0.0, le=1.0, description="凌晨值守占比（0..1）")
    night_transfers: int = Field(default=0, ge=0, description="凌晨自动整理次数")
    night_downloads: int = Field(default=0, ge=0, description="凌晨自动下载次数")
    night_agent_runs: int = Field(default=0, ge=0, description="凌晨 AI 定时任务执行次数")
    latest_event: Optional[AnnualReportNightEvent] = Field(default=None, description="凌晨最晚一次值守事件")


class AnnualReportShareItem(BaseModel):
    """
    通用占比排行条目（分类、下载器、下单入口等）。
    """

    name: str = Field(..., description="展示名称")
    code: Optional[str] = Field(default=None, description="原始类型码")
    count: int = Field(..., ge=0, description="出现次数")
    ratio: float = Field(..., ge=0.0, le=1.0, description="占比（0..1）")


class AnnualReportModeItem(BaseModel):
    """
    整理模式占比条目。
    """

    code: str = Field(..., description="整理模式编码")
    label: str = Field(..., description="整理模式中文展示名")
    count: int = Field(..., ge=0, description="出现次数")
    ratio: float = Field(..., ge=0.0, le=1.0, description="占比（0..1）")


class AnnualReportStorageFlow(BaseModel):
    """
    存储流向统计项。
    """

    from_storage: str = Field(..., description="源存储标识")
    to_storage: str = Field(..., description="目标存储标识")
    label: str = Field(..., description="人类可读流向标签")
    count: int = Field(..., ge=0, description="流转次数")
    ratio: float = Field(..., ge=0.0, le=1.0, description="占比（0..1）")


class AnnualReportTopTitle(BaseModel):
    """
    年度入库次数最多的精选作品项。
    """

    title: str = Field(..., description="作品标题")
    year: Optional[str] = Field(default=None, description="发行年份")
    media_type: str = Field(default="", description="媒体类型")
    count: int = Field(..., ge=1, description="年度入库次数")
    poster_url: Optional[str] = Field(default=None, description="作品海报地址")


class AnnualReportLibraryInventory(BaseModel):
    """
    媒体服务器本地缓存总家底。
    """

    movies: int = Field(default=0, ge=0, description="在库电影数")
    series: int = Field(default=0, ge=0, description="在库剧集数")
    episodes: int = Field(default=0, ge=0, description="在库单集数")
    servers: List[str] = Field(default_factory=list, description="已同步的媒体服务器类型")


class AnnualReportTaste(BaseModel):
    """
    媒体分类偏好、整理流派与精选片库档案。
    """

    top_categories: List[AnnualReportShareItem] = Field(default_factory=list, description="二级分类 TOP 5")
    top_modes: List[AnnualReportModeItem] = Field(default_factory=list, description="整理方式分布")
    storage_flows: List[AnnualReportStorageFlow] = Field(default_factory=list, description="存储流向分布")
    top_titles: List[AnnualReportTopTitle] = Field(default_factory=list, description="年度入库最多作品 TOP 3")
    library_inventory: Optional[AnnualReportLibraryInventory] = Field(default=None, description="媒体服务器在库总规模")


class AnnualReportAgentTool(BaseModel):
    """
    AI 助手高频代办能力项。
    """

    name: str = Field(..., description="工具标识")
    label: str = Field(..., description="中文能力标签")
    count: int = Field(..., ge=1, description="成功调用次数")


class AnnualReportAgentSummary(BaseModel):
    """
    AI 助手年度搭档统计。
    """

    enabled: bool = Field(default=False, description="年度是否存在 AI 助手活跃记录")
    sessions: int = Field(default=0, ge=0, description="年度会话数")
    messages: int = Field(default=0, ge=0, description="年度累计对话消息条数")
    top_channel: Optional[str] = Field(default=None, description="最常对话渠道")
    invocations_succeeded: int = Field(default=0, ge=0, description="成功执行的写工具调用次数")
    top_tools: List[AnnualReportAgentTool] = Field(default_factory=list, description="最常代办能力 TOP 3")
    task_runs_succeeded: int = Field(default=0, ge=0, description="自主定时任务成功执行次数")


class AnnualReportOldestPlugin(BaseModel):
    """
    安装陪伴最久的已启用插件。
    """

    id: str = Field(..., description="插件标识")
    name: str = Field(..., description="插件名称")
    since_date: str = Field(..., description="安装日期（YYYY-MM-DD）")


class AnnualReportEcosystem(BaseModel):
    """
    AI 助手、下载入口、通知、MCP 接入与插件生态统计。
    """

    agent: AnnualReportAgentSummary = Field(default_factory=AnnualReportAgentSummary, description="AI 助手年度统计")
    top_downloader: Optional[AnnualReportShareItem] = Field(default=None, description="主力下载器")
    top_channel: Optional[AnnualReportShareItem] = Field(default=None, description="最常下单入口")
    messages_sent: int = Field(default=0, ge=0, description="年度向用户发送的通知条数")
    messages_received: int = Field(default=0, ge=0, description="年度接收的用户互动消息数")
    plugins_enabled: int = Field(default=0, ge=0, description="当前已启用插件数")
    oldest_plugin: Optional[AnnualReportOldestPlugin] = Field(default=None, description="陪伴最久的已启用插件")
    mcp_active_clients: int = Field(default=0, ge=0, description="年度活跃的外部 MCP 接入密钥数（脱敏计数）")


class AnnualReportHighlight(BaseModel):
    """
    片尾演职员表动态亮点项。
    """

    key: str = Field(..., description="亮点标识键")
    label: str = Field(..., description="职务或能力说明")
    value: str = Field(..., description="已格式化的展示值")


class AnnualReportEasterEgg(BaseModel):
    """
    基于年度真实行为特征触发的一条轻量趣味彩蛋。
    """

    key: str = Field(..., description="彩蛋标识键")
    tag: str = Field(..., description="彩蛋短标签")
    text: str = Field(..., description="不含片名的脱敏彩蛋文案")
    title: Optional[str] = Field(default=None, description="可选关联作品名，导图隐藏片名时自动抹除")


class AnnualReportVerdict(BaseModel):
    """
    年度画像评语、趣味彩蛋与片尾演职员表。
    """

    persona_title: str = Field(..., description="年度管家称号")
    persona_subtitle: str = Field(..., description="年度评语副标题")
    easter_egg: Optional[AnnualReportEasterEgg] = Field(default=None, description="行为触发的专属轻量彩蛋")
    highlights: List[AnnualReportHighlight] = Field(default_factory=list, description="动态演职员表亮点列表")


class AnnualReportData(BaseModel):
    """
    MoviePilot 2026 年度报告完整载荷（严格脱敏白名单，不含站点名、路径与种子原名）。
    """

    year: int = Field(..., description="统计年份")
    is_final: bool = Field(..., description="是否已进入次年并锁定全年终版")
    period_label: str = Field(..., description="统计周期中文文案")
    generated_at: str = Field(..., description="本次报告生成时间（ISO 8601）")
    campaign: AnnualReportCampaign = Field(..., description="活动窗口状态")
    companion: Optional[AnnualReportCompanion] = Field(default=None, description="与实例同行跨度")
    overview: AnnualReportOverview = Field(default_factory=AnnualReportOverview, description="年度自动化战绩总览")
    night_guard: AnnualReportNightGuard = Field(default_factory=AnnualReportNightGuard, description="24 小时与深夜值守统计")
    taste: AnnualReportTaste = Field(default_factory=AnnualReportTaste, description="媒体口味与整理流派")
    ecosystem: AnnualReportEcosystem = Field(default_factory=AnnualReportEcosystem, description="AI 助手与生态搭配")
    verdict: AnnualReportVerdict = Field(..., description="年度画像与片尾演职员表")
