"""
年度报告 SQLAlchemy 异步流式只读聚合适配器（同时兼容 SQLite 与 PostgreSQL）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.annual_report.contracts import (
    AgentChatFact,
    AgentInvocationFact,
    AgentTaskRunFact,
    AnnualReportSummarySnapshot,
    DownloadFact,
    LibraryInventoryFact,
    MessageFact,
    PluginFact,
    SiteTotalsFact,
    TransferFact,
    WorkflowFact,
)
from app.db.models.agentchat import AgentChat
from app.db.models.agentinvocation import AgentInvocation
from app.db.models.agenttaskrun import AgentTaskRun
from app.db.models.downloadhistory import DownloadHistory
from app.db.models.mcpkey import McpApiKey
from app.db.models.mediaserver import MediaServerItem
from app.db.models.message import Message
from app.db.models.plugininstance import PluginInstance
from app.db.models.site import Site
from app.db.models.siteuserdata import SiteUserData
from app.db.models.subscribe import Subscribe
from app.db.models.subscribehistory import SubscribeHistory
from app.db.models.systemconfig import SystemConfig
from app.db.models.transferhistory import TransferHistory
from app.db.models.workflow import Workflow
from app.schemas.types import SystemConfigKey

# MoviePilot 首个公开版本晚于 2022 年，用于排除空串或 1970 纪元脏日期，同时保持各表日期索引命中。
_EARLIEST_VALID_DATE = "2022-01-01"
_SERIES_ITEM_TYPES_LOWER = ("tv", "series", "show", "电视剧")
DEFAULT_STREAM_BATCH_SIZE = 1000


def _extract_config_enabled(config_data: Any) -> bool | None:
    """
    从插件实例配置字典中提取业务启用开关 ``enabled``。

    :param config_data: 实例持久化配置
    :return: 布尔启用状态；配置未声明该字段时返回 None
    """
    if not isinstance(config_data, dict) or "enabled" not in config_data:
        return None
    raw = config_data.get("enabled")
    if isinstance(raw, bool):
        return raw
    return bool(raw) if raw is not None else None


def _extract_size_bytes(fileitem: Any) -> int:
    """
    从整理记录序列化文件项中安全读取非负字节数。

    :param fileitem: ``src_fileitem`` 字段值
    :return: 非负字节数，缺失或非法时返回 0
    """
    if not isinstance(fileitem, dict):
        return 0
    raw = fileitem.get("size")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0
    return int(raw) if raw > 0 else 0


class SessionAnnualReportRepository:
    """
    绑定单个请求级 ``AsyncSession`` 的年度报告流式只读仓储。

    大表（整理历史、下载历史）按既有 ``(date, id)`` 复合索引键集分批拉取，每批处理完即释放，
    确保十万级大库仍保持 O(1) 峰值内存；严禁读取消息正文、Agent 对话正文、路径、种子名与站点凭据。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        batch_size: int = DEFAULT_STREAM_BATCH_SIZE,
    ) -> None:
        """
        保存请求级异步数据库会话与键集分批大小。

        :param session: 当前请求持有的只读异步会话
        :param batch_size: 大表分批拉取条数，默认 1000
        """
        self._session = session
        self._batch_size = max(1, batch_size)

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
        拉取除大表流式明细外的轻量汇总与数据库侧预聚合计数。

        :param start_text: 常规本地时间表窗口起点（含）
        :param end_text: 常规本地时间表窗口终点（不含）
        :param exact_end_text: 数据库侧直接 COUNT 使用的精确上界（不含）
        :param invocation_start_text: UTC 存放表放宽后的起点（含）
        :param invocation_end_text: UTC 存放表放宽后的终点（不含）
        :param window_start_ts: 统计窗口起点 Unix 秒（含）
        :param window_end_ts: 统计窗口终点 Unix 秒（不含）
        :return: 轻量汇总快照
        """
        earliest_candidates = await self._load_earliest_date_candidates()
        subscribes_completed = await self._count_subscribes(start_text, exact_end_text)
        inventory = await self._load_library_inventory()
        agent_chats = await self._load_agent_chats(start_text, end_text)
        agent_invocations = await self._load_agent_invocations(invocation_start_text, invocation_end_text)
        agent_task_runs = await self._load_agent_task_runs(start_text, end_text)
        messages = await self._load_messages(start_text, exact_end_text)
        plugins = await self._load_enabled_plugins()
        workflow = await self._load_workflow_summary()
        site_totals = await self._load_site_totals()
        mcp_active_clients = await self._load_mcp_active_clients(window_start_ts, window_end_ts)

        return AnnualReportSummarySnapshot(
            earliest_record_candidates=earliest_candidates,
            subscribes_completed=subscribes_completed,
            library_inventory=inventory,
            agent_chats=agent_chats,
            agent_invocations=agent_invocations,
            agent_task_runs=agent_task_runs,
            messages=messages,
            enabled_plugins=plugins,
            workflow=workflow,
            site_totals=site_totals,
            mcp_active_clients=mcp_active_clients,
        )

    async def iter_transfer_batches(
        self,
        *,
        start_text: str,
        end_text: str,
    ) -> AsyncIterator[tuple[TransferFact, ...]]:
        """
        按 ``ix_transferhistory_date_id`` 键集分页流式读取整理记录，大库下杜绝全量载入内存。

        :param start_text: 窗口起点（含）
        :param end_text: 窗口终点（不含）
        :yields: 单批脱敏整理事实元组
        """
        last_date: str | None = None
        last_id: int | None = None
        while True:
            # 后续批次用行值比较 tuple_(date, id) > (last_date, last_id) 替换 date >= start_text，
            # 让 SQLite 3.15+ 与 PostgreSQL 均走复合索引精确 seek，保持严格 O(N) 扫描而非 O(N^2)。
            if last_date is not None and last_id is not None:
                conditions = [
                    tuple_(TransferHistory.date, TransferHistory.id) > (last_date, last_id),
                    TransferHistory.date < end_text,
                ]
            else:
                conditions = [
                    TransferHistory.date >= start_text,
                    TransferHistory.date < end_text,
                ]
            stmt = (
                select(
                    TransferHistory.id,
                    TransferHistory.date,
                    TransferHistory.status,
                    TransferHistory.type,
                    TransferHistory.category,
                    TransferHistory.mode,
                    TransferHistory.src_storage,
                    TransferHistory.dest_storage,
                    TransferHistory.title,
                    TransferHistory.year,
                    TransferHistory.media_source,
                    TransferHistory.media_id,
                    TransferHistory.image,
                    TransferHistory.src_fileitem,
                )
                .where(*conditions)
                .order_by(TransferHistory.date.asc(), TransferHistory.id.asc())
                .limit(self._batch_size)
            )
            rows = (await self._session.execute(stmt)).all()
            if not rows:
                break
            yield tuple(
                TransferFact(
                    date=row.date,
                    status=bool(row.status),
                    media_type=row.type,
                    category=row.category,
                    mode=row.mode,
                    src_storage=row.src_storage,
                    dest_storage=row.dest_storage,
                    title=row.title,
                    year=row.year,
                    media_source=row.media_source,
                    media_id=row.media_id,
                    image=row.image,
                    size_bytes=_extract_size_bytes(row.src_fileitem),
                )
                for row in rows
            )
            if len(rows) < self._batch_size:
                break
            last_row = rows[-1]
            last_date = last_row.date
            last_id = int(last_row.id)

    async def iter_download_batches(
        self,
        *,
        start_text: str,
        end_text: str,
    ) -> AsyncIterator[tuple[DownloadFact, ...]]:
        """
        按 ``ix_downloadhistory_date_id`` 键集分页流式读取下载记录（不读站点与种子名）。

        :param start_text: 窗口起点（含）
        :param end_text: 窗口终点（不含）
        :yields: 单批脱敏下载事实元组
        """
        last_date: str | None = None
        last_id: int | None = None
        while True:
            if last_date is not None and last_id is not None:
                conditions = [
                    tuple_(DownloadHistory.date, DownloadHistory.id) > (last_date, last_id),
                    DownloadHistory.date < end_text,
                ]
            else:
                conditions = [
                    DownloadHistory.date >= start_text,
                    DownloadHistory.date < end_text,
                ]
            stmt = (
                select(
                    DownloadHistory.id,
                    DownloadHistory.date,
                    DownloadHistory.type,
                    DownloadHistory.downloader,
                    DownloadHistory.channel,
                    DownloadHistory.title,
                    DownloadHistory.poster,
                )
                .where(*conditions)
                .order_by(DownloadHistory.date.asc(), DownloadHistory.id.asc())
                .limit(self._batch_size)
            )
            rows = (await self._session.execute(stmt)).all()
            if not rows:
                break
            yield tuple(
                DownloadFact(
                    date=row.date,
                    media_type=row.type,
                    downloader=row.downloader,
                    channel=row.channel,
                    title=row.title,
                    poster=row.poster,
                )
                for row in rows
            )
            if len(rows) < self._batch_size:
                break
            last_row = rows[-1]
            last_date = last_row.date
            last_id = int(last_row.id)

    async def _load_earliest_date_candidates(self) -> tuple[str, ...]:
        """
        跨 10 张持久业务表各采样最早日期候选并交由服务层按目标时区解析过滤。

        避免 UTC 与本地字符串直接字典序比较失真，也避免单表脏日期抹空整套同行记录。

        :return: 非空候选日期字符串元组（最多 10 条）
        """
        columns = (
            TransferHistory.date,
            DownloadHistory.date,
            SubscribeHistory.date,
            Subscribe.date,
            Message.reg_time,
            SiteUserData.updated_day,
            Site.lst_mod_date,
            PluginInstance.created_at,
            Workflow.add_time,
            AgentChat.created_at,
        )
        candidates: list[str] = []
        for col in columns:
            earliest = await self._session.scalar(
                select(func.min(col)).where(col.is_not(None), col >= _EARLIEST_VALID_DATE)
            )
            if isinstance(earliest, str) and earliest.strip():
                candidates.append(earliest.strip())
        return tuple(candidates)

    async def _count_subscribes(self, start_text: str, end_text: str) -> int:
        """
        在数据库侧直接按索引计数窗口内完结订阅数，零行物化开销。

        :param start_text: 窗口起点（含）
        :param end_text: 精确窗口终点（不含）
        :return: 完结订阅计数
        """
        if end_text <= start_text:
            return 0
        count = await self._session.scalar(
            select(func.count(SubscribeHistory.id)).where(
                SubscribeHistory.date >= start_text,
                SubscribeHistory.date < end_text,
            )
        )
        return int(count or 0)

    async def _load_library_inventory(self) -> LibraryInventoryFact:
        """
        按类型分组聚合媒体服务器缓存数，并仅对剧集行读取 ``seasoninfo`` 统计集数。

        :return: 媒体库家底汇总
        """
        count_stmt = select(
            MediaServerItem.server,
            MediaServerItem.item_type,
            func.count(MediaServerItem.id),
        ).group_by(MediaServerItem.server, MediaServerItem.item_type)
        count_rows = (await self._session.execute(count_stmt)).all()

        movies = 0
        series = 0
        servers: set[str] = set()
        for server, raw_type, count in count_rows:
            qty = int(count or 0)
            if qty <= 0:
                continue
            if server and server.strip():
                servers.add(server.strip())
            item_type = (raw_type or "").strip().lower()
            if item_type in {"movie", "电影"}:
                movies += qty
            elif item_type in {"tv", "series", "show", "电视剧"}:
                series += qty

        episodes = 0
        if series > 0:
            season_stmt = select(MediaServerItem.seasoninfo).where(
                func.lower(MediaServerItem.item_type).in_(_SERIES_ITEM_TYPES_LOWER),
                MediaServerItem.seasoninfo.is_not(None),
            )
            for seasoninfo in (await self._session.execute(season_stmt)).scalars().all():
                if not isinstance(seasoninfo, dict):
                    continue
                for ep_list in seasoninfo.values():
                    if isinstance(ep_list, list):
                        episodes += len(ep_list)
                    elif not isinstance(ep_list, bool) and isinstance(ep_list, int) and ep_list > 0:
                        episodes += ep_list

        return LibraryInventoryFact(
            movies=movies,
            series=series,
            episodes=episodes,
            servers=tuple(sorted(servers)),
        )

    async def _load_agent_chats(self, start_text: str, end_text: str) -> tuple[AgentChatFact, ...]:
        """
        按更新时间索引读取窗口内 AI 会话轻量统计列（不读对话 JSON 正文）。

        :param start_text: 窗口起点（含）
        :param end_text: 窗口终点（不含）
        :return: AI 会话事实元组
        """
        stmt = select(
            AgentChat.channel,
            AgentChat.message_count,
            AgentChat.updated_at,
        ).where(
            AgentChat.updated_at >= start_text,
            AgentChat.updated_at < end_text,
        )
        rows = (await self._session.execute(stmt)).all()
        return tuple(
            AgentChatFact(
                channel=row.channel,
                message_count=int(row.message_count or 0),
                updated_at=row.updated_at,
            )
            for row in rows
        )

    async def _load_agent_invocations(
        self,
        start_text: str,
        end_text: str,
    ) -> tuple[AgentInvocationFact, ...]:
        """
        按状态与更新时间索引读取窗口内 AI 成功写工具回执。

        :param start_text: 放宽后的起点（含）
        :param end_text: 放宽后的终点（不含）
        :return: 成功工具调用事实元组
        """
        stmt = select(
            AgentInvocation.tool_name,
            AgentInvocation.updated_at,
        ).where(
            AgentInvocation.status == "succeeded",
            AgentInvocation.updated_at >= start_text,
            AgentInvocation.updated_at < end_text,
        )
        rows = (await self._session.execute(stmt)).all()
        return tuple(
            AgentInvocationFact(
                tool_name=row.tool_name,
                updated_at=row.updated_at,
            )
            for row in rows
        )

    async def _load_agent_task_runs(
        self,
        start_text: str,
        end_text: str,
    ) -> tuple[AgentTaskRunFact, ...]:
        """
        按状态与启动时间索引读取窗口内 AI 定时任务成功运行记录。

        :param start_text: 窗口起点（含）
        :param end_text: 窗口终点（不含）
        :return: 成功定时任务事实元组
        """
        stmt = select(AgentTaskRun.started_at).where(
            AgentTaskRun.status == "success",
            AgentTaskRun.started_at >= start_text,
            AgentTaskRun.started_at < end_text,
        )
        rows = (await self._session.execute(stmt)).all()
        return tuple(AgentTaskRunFact(started_at=row.started_at) for row in rows)

    async def _load_messages(self, start_text: str, end_text: str) -> MessageFact:
        """
        按登记时间索引按方向聚合窗口内通知汇报与用户互动消息数。

        :param start_text: 窗口起点（含）
        :param end_text: 精确窗口终点（不含）
        :return: 消息方向聚合事实
        """
        if end_text <= start_text:
            return MessageFact()
        stmt = (
            select(Message.action, func.count(Message.id))
            .where(
                Message.reg_time >= start_text,
                Message.reg_time < end_text,
            )
            .group_by(Message.action)
        )
        rows = (await self._session.execute(stmt)).all()
        sent = 0
        received = 0
        for action, count in rows:
            if action == 1:
                sent += int(count or 0)
            elif action == 0:
                received += int(count or 0)
        return MessageFact(sent_count=sent, received_count=received)

    async def _load_enabled_plugins(self) -> tuple[PluginFact, ...]:
        """
        读取当前位于用户安装清单（``UserInstalledPlugins``）且实例行启用的插件摘要。

        卸载后残留的历史实例行或不在安装清单中的插件一律不计入年度统计。

        :return: 已安装且装载启用的插件事实元组
        """
        raw_installed = await self._session.scalar(
            select(SystemConfig.value).where(
                SystemConfig.key == SystemConfigKey.UserInstalledPlugins.value
            )
        )
        installed_ids = (
            {
                item.strip()
                for item in raw_installed
                if isinstance(item, str) and item.strip()
            }
            if isinstance(raw_installed, list)
            else set()
        )
        if not installed_ids:
            return ()

        stmt = select(
            PluginInstance.instance_id,
            PluginInstance.source_plugin_id,
            PluginInstance.plugin_name,
            PluginInstance.created_at,
            PluginInstance.config_data,
        ).where(
            PluginInstance.is_enabled.is_(True),
            PluginInstance.source_plugin_id.in_(installed_ids),
        )
        rows = (await self._session.execute(stmt)).all()
        return tuple(
            PluginFact(
                plugin_id=row.source_plugin_id,
                plugin_name=row.plugin_name,
                created_at=row.created_at,
                instance_id=row.instance_id,
                config_enabled=_extract_config_enabled(row.config_data),
            )
            for row in rows
        )

    async def _load_workflow_summary(self) -> WorkflowFact:
        """
        汇总工作流累计运行次数，不暴露具体工作流名称或上下文。

        :return: 工作流汇总事实
        """
        stmt = select(Workflow.run_count).where(Workflow.run_count > 0)
        rows = (await self._session.execute(stmt)).scalars().all()
        total_runs = sum(int(value or 0) for value in rows if value and value > 0)
        return WorkflowFact(total_runs=total_runs, active_workflows=len(rows))

    async def _load_site_totals(self) -> SiteTotalsFact:
        """
        按每站点最新有效快照汇总总上传与总保种量级，排除失败快照并兼容 SQLite/PG 排序语义。

        绝不返回任何站点域名、名称或账号。

        :return: 脱敏站点汇总事实
        """
        valid_filter = and_(
            SiteUserData.domain.is_not(None),
            SiteUserData.updated_day.is_not(None),
            SiteUserData.updated_day >= _EARLIEST_VALID_DATE,
            or_(SiteUserData.err_msg.is_(None), SiteUserData.err_msg == ""),
        )
        latest_day_subq = (
            select(
                SiteUserData.domain.label("domain"),
                func.max(SiteUserData.updated_day).label("max_day"),
            )
            .where(valid_filter)
            .group_by(SiteUserData.domain)
            .subquery()
        )
        stmt = (
            select(
                SiteUserData.domain,
                SiteUserData.upload,
                SiteUserData.seeding_size,
                SiteUserData.seeding,
            )
            .join(
                latest_day_subq,
                and_(
                    SiteUserData.domain == latest_day_subq.c.domain,
                    SiteUserData.updated_day == latest_day_subq.c.max_day,
                ),
            )
            .where(valid_filter)
            .order_by(
                SiteUserData.updated_day.desc(),
                SiteUserData.updated_time.desc().nulls_last(),
                SiteUserData.id.desc(),
            )
        )
        rows = (await self._session.execute(stmt)).all()
        seen_domains: set[str] = set()
        total_upload = 0.0
        total_seeding_size = 0.0
        total_seeding = 0
        for row in rows:
            domain = (row.domain or "").strip().lower()
            if not domain or domain in seen_domains:
                continue
            seen_domains.add(domain)
            if row.upload and row.upload > 0:
                total_upload += float(row.upload)
            if row.seeding_size and row.seeding_size > 0:
                total_seeding_size += float(row.seeding_size)
            if row.seeding and row.seeding > 0:
                total_seeding += int(row.seeding)
        return SiteTotalsFact(
            total_upload_bytes=total_upload,
            total_seeding_bytes=total_seeding_size,
            total_seeding_count=total_seeding,
        )

    async def _load_mcp_active_clients(
        self,
        window_start_ts: float,
        window_end_ts: float,
    ) -> int:
        """
        统计窗口内存在真实调用记录的外部 MCP 密钥数，绝不暴露密钥名称或前缀。

        :param window_start_ts: 窗口起点 Unix 秒（含）
        :param window_end_ts: 窗口终点 Unix 秒（不含）
        :return: 活跃 MCP 密钥计数
        """
        if window_end_ts <= window_start_ts:
            return 0
        count = await self._session.scalar(
            select(func.count(McpApiKey.id)).where(
                McpApiKey.last_used_at.is_not(None),
                McpApiKey.last_used_at >= window_start_ts,
                McpApiKey.last_used_at < window_end_ts,
            )
        )
        return int(count or 0)
