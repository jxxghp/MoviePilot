"""
年度报告应用层事实快照与流式只读持久化端口。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class TransferFact:
    """
    单条整理历史记录的脱敏投影事实，不包含源/目标路径。

    :param date: 整理时间文本
    :param status: 整理是否成功
    :param media_type: 媒体类型（电影/电视剧/音乐等）
    :param category: 二级分类名称
    :param mode: 整理方式编码
    :param src_storage: 源存储标识
    :param dest_storage: 目标存储标识
    :param title: 作品标题
    :param year: 作品发行年份文本
    :param media_source: 媒体数据源标识
    :param media_id: 媒体原生标识
    :param image: 作品海报地址
    :param size_bytes: 整理文件字节数
    """

    date: str | None
    status: bool
    media_type: str | None
    category: str | None
    mode: str | None
    src_storage: str | None
    dest_storage: str | None
    title: str | None
    year: str | None
    media_source: str | None
    media_id: str | None
    image: str | None
    size_bytes: int


@dataclass(frozen=True)
class DownloadFact:
    """
    单条下载历史记录的脱敏投影事实，不包含站点名、种子名与路径。

    :param date: 下载登记时间文本
    :param media_type: 媒体类型
    :param downloader: 下载器名称
    :param channel: 触发渠道标识
    :param title: 作品标题
    :param poster: 作品海报地址
    """

    date: str | None
    media_type: str | None
    downloader: str | None
    channel: str | None
    title: str | None
    poster: str | None


@dataclass(frozen=True)
class LibraryInventoryFact:
    """
    媒体服务器缓存条目的按类型汇总事实。

    :param movies: 电影条目数
    :param series: 剧集条目数
    :param episodes: 单集条目数
    :param servers: 已同步媒体服务器列表
    """

    movies: int = 0
    series: int = 0
    episodes: int = 0
    servers: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentChatFact:
    """
    单条 AI 助手会话索引的轻量统计事实，不包含任何消息正文。

    :param channel: 对话渠道
    :param message_count: 展示消息计数
    :param updated_at: 最近更新时间文本
    """

    channel: str | None
    message_count: int
    updated_at: str | None


@dataclass(frozen=True)
class AgentInvocationFact:
    """
    单条 AI 助手成功写工具回执的轻量事实。

    :param tool_name: 工具名称
    :param updated_at: 更新时间文本
    """

    tool_name: str
    updated_at: str | None


@dataclass(frozen=True)
class AgentTaskRunFact:
    """
    单条 AI 自主定时任务成功运行记录的轻量事实。

    :param started_at: 开始执行时间文本
    """

    started_at: str | None


@dataclass(frozen=True)
class MessageFact:
    """
    年度通知与消息记录的方向聚合事实。

    :param sent_count: 向用户发送的通知总数
    :param received_count: 接收的用户互动消息总数
    """

    sent_count: int = 0
    received_count: int = 0


@dataclass(frozen=True)
class PluginFact:
    """
    单条已安装且装载启用插件实例的轻量事实。

    :param plugin_id: 源插件标识
    :param plugin_name: 插件实例级覆盖展示名
    :param created_at: 创建时间文本
    :param instance_id: 插件运行实例标识（本体与源插件标识一致，分身为独立标识）
    :param config_enabled: 插件配置中声明的业务启用位，未显式声明时为 None
    """

    plugin_id: str
    plugin_name: str | None
    created_at: str | None
    instance_id: str | None = None
    config_enabled: bool | None = None


@dataclass(frozen=True)
class WorkflowFact:
    """
    工作流运行次数汇总事实。

    :param total_runs: 工作流累计运行次数总和
    :param active_workflows: 有运行记录的工作流数量
    """

    total_runs: int = 0
    active_workflows: int = 0


@dataclass(frozen=True)
class SiteTotalsFact:
    """
    站点数据跨站汇总的完全脱敏量级事实（不含任何站点名、域名或账号）。

    :param total_upload_bytes: 各站点最新快照累计上传字节数
    :param total_seeding_bytes: 各站点最新快照累计保种体积字节数
    :param total_seeding_count: 各站点最新快照累计保种数
    """

    total_upload_bytes: float = 0.0
    total_seeding_bytes: float = 0.0
    total_seeding_count: int = 0


@dataclass(frozen=True)
class AnnualReportSummarySnapshot:
    """
    除大表流式明细外的轻量汇总快照。

    :param earliest_record_candidates: 跨多张持久化业务表采样到的最早候选日期文本列表
    :param subscribes_completed: 统计窗口内完结订阅计数
    :param library_inventory: 媒体服务器本地缓存汇总
    :param agent_chats: 统计窗口内的 AI 助手会话事实列表
    :param agent_invocations: 统计窗口内的 AI 助手成功写操作事实列表
    :param agent_task_runs: 统计窗口内的 AI 定时任务成功运行事实列表
    :param messages: 统计窗口内的消息收发汇总
    :param enabled_plugins: 当前已启用插件实例列表
    :param workflow: 工作流运行汇总
    :param site_totals: 站点数据脱敏总量汇总
    :param mcp_active_clients: 统计窗口内有真实调用记录的 MCP 密钥计数
    """

    earliest_record_candidates: tuple[str, ...] = ()
    subscribes_completed: int = 0
    library_inventory: LibraryInventoryFact = field(default_factory=LibraryInventoryFact)
    agent_chats: tuple[AgentChatFact, ...] = ()
    agent_invocations: tuple[AgentInvocationFact, ...] = ()
    agent_task_runs: tuple[AgentTaskRunFact, ...] = ()
    messages: MessageFact = field(default_factory=MessageFact)
    enabled_plugins: tuple[PluginFact, ...] = ()
    workflow: WorkflowFact = field(default_factory=WorkflowFact)
    site_totals: SiteTotalsFact = field(default_factory=SiteTotalsFact)
    mcp_active_clients: int = 0


class AsyncAnnualReportRepository(Protocol):
    """
    年度报告异步只读查询端口（大表分批流式扫描 + 小表/聚合单次加载）。
    """

    async def load_summary_snapshot(
        self,
        *,
        start_text: str,
        end_text: str,
        exact_end_text: str,
        invocation_start_text: str,
        invocation_end_text: str,
        window_start_ts: float,
        window_end_ts: float,
    ) -> AnnualReportSummarySnapshot:
        """
        读取轻量汇总快照与预聚合计数。

        :param start_text: 常规本地时间表窗口起点（含）
        :param end_text: 常规本地时间表窗口终点（不含）
        :param exact_end_text: 数据库侧直接 COUNT 聚合使用的精确上界（不含）
        :param invocation_start_text: UTC 存放表放宽后的起点（含）
        :param invocation_end_text: UTC 存放表放宽后的终点（不含）
        :param window_start_ts: 统计窗口起点 Unix 秒（含）
        :param window_end_ts: 统计窗口终点 Unix 秒（不含）
        :return: 轻量汇总快照
        """
        ...

    def iter_transfer_batches(
        self,
        *,
        start_text: str,
        end_text: str,
    ) -> AsyncIterator[tuple[TransferFact, ...]]:
        """
        按 ``(date, id)`` 索引顺序分批产出窗口内的整理历史事实，控制大库峰值内存。

        :param start_text: 窗口起点（含）
        :param end_text: 窗口终点（不含）
        :return: 整理事实批次异步迭代器
        """
        ...

    def iter_download_batches(
        self,
        *,
        start_text: str,
        end_text: str,
    ) -> AsyncIterator[tuple[DownloadFact, ...]]:
        """
        按 ``(date, id)`` 索引顺序分批产出窗口内的下载历史事实，控制大库峰值内存。

        :param start_text: 窗口起点（含）
        :param end_text: 窗口终点（不含）
        :return: 下载事实批次异步迭代器
        """
        ...
