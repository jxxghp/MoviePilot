"""
年度报告应用层流式聚合、时间窗、彩蛋与脱敏行为测试。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import pytest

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
from app.application.annual_report.service import (
    ANNUAL_REPORT_YEAR,
    AnnualReportService,
    AnnualReportYearError,
)

_CST = timezone(timedelta(hours=8))


class _FakeAnnualReportRepository:
    """
    按批次流式产出预设快照并记录查询窗口的测试替身仓储。

    :param summary: 轻量汇总快照
    :param transfer_batches: 整理事实批次列表
    :param download_batches: 下载事实批次列表
    """

    def __init__(
        self,
        summary: AnnualReportSummarySnapshot,
        *,
        transfer_batches: tuple[tuple[TransferFact, ...], ...] = (),
        download_batches: tuple[tuple[DownloadFact, ...], ...] = (),
    ) -> None:
        """
        保存待返回的汇总快照与流式批次。

        :param summary: 轻量汇总对象
        :param transfer_batches: 整理事实批次序列
        :param download_batches: 下载事实批次序列
        """
        self.summary = summary
        self.transfer_batches = transfer_batches
        self.download_batches = download_batches
        self.calls: list[dict[str, object]] = []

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
        记录查询边界并返回预设汇总快照。

        :param start_text: 常规起点文本
        :param end_text: 常规终点文本
        :param exact_end_text: 精确计数上界文本
        :param invocation_start_text: UTC 放宽起点文本
        :param invocation_end_text: UTC 放宽终点文本
        :param window_start_ts: 窗口起点时间戳
        :param window_end_ts: 窗口终点时间戳
        :return: 预设汇总快照
        """
        self.calls.append(
            {
                "start_text": start_text,
                "end_text": end_text,
                "exact_end_text": exact_end_text,
                "invocation_start_text": invocation_start_text,
                "invocation_end_text": invocation_end_text,
                "window_start_ts": window_start_ts,
                "window_end_ts": window_end_ts,
            }
        )
        return self.summary

    async def iter_transfer_batches(
        self,
        *,
        start_text: str,
        end_text: str,
    ) -> AsyncIterator[tuple[TransferFact, ...]]:
        """
        逐批产出整理事实。

        :param start_text: 起点文本
        :param end_text: 终点文本
        :yields: 单批整理事实
        """
        del start_text, end_text
        for batch in self.transfer_batches:
            yield batch

    async def iter_download_batches(
        self,
        *,
        start_text: str,
        end_text: str,
    ) -> AsyncIterator[tuple[DownloadFact, ...]]:
        """
        逐批产出下载事实。

        :param start_text: 起点文本
        :param end_text: 终点文本
        :yields: 单批下载事实
        """
        del start_text, end_text
        for batch in self.download_batches:
            yield batch


@pytest.mark.asyncio
async def test_build_report_streams_batches_and_aggregates_2026_metrics() -> None:
    """
    验证多批流式整理/下载聚合、音乐按条计数、UTC 跨年工具调用、模式标签与演职员表口径。
    """
    summary = AnnualReportSummarySnapshot(
        earliest_record_candidates=("2022-invalid-dirty", "2024-06-01 10:00:00", "2024-05-31T20:00:00+00:00"),
        subscribes_completed=1,
        library_inventory=LibraryInventoryFact(
            movies=120,
            series=35,
            episodes=880,
            servers=("emby",),
        ),
        agent_chats=(
            AgentChatFact(channel="telegram", message_count=18, updated_at="2026-10-01 21:00:00"),
            AgentChatFact(channel="web", message_count=6, updated_at="2026-11-01 22:00:00"),
        ),
        agent_invocations=(
            # 北京时间 2026-01-01 00:30:00 对应的 UTC 时间戳应被准确计入 2026 年。
            AgentInvocationFact(tool_name="add_subscribe", updated_at="2025-12-31T16:30:00+00:00"),
            # 北京时间 2025-12-31 23:30:00 应被排除在 2026 年之外。
            AgentInvocationFact(tool_name="add_subscribe", updated_at="2025-12-31T15:30:00+00:00"),
            # 外部 MCP 工具名应统一归一化为 external_tool，绝不透出私有服务器名。
            AgentInvocationFact(tool_name="mcp_my_private_nas_secret_op", updated_at="2026-10-03T13:02:00+00:00"),
        ),
        agent_task_runs=(
            AgentTaskRunFact(started_at="2026-10-05 03:20:00"),
        ),
        messages=MessageFact(sent_count=320, received_count=45),
        enabled_plugins=(
            PluginFact(plugin_id="DoubanSync", plugin_name="豆瓣同步", created_at="2025-02-01 09:00:00"),
            PluginFact(plugin_id="AutoSignIn", plugin_name="站点签到", created_at="2024-09-10 09:00:00"),
        ),
        workflow=WorkflowFact(total_runs=88, active_workflows=2),
        site_totals=SiteTotalsFact(
            total_upload_bytes=12.5 * 1024**4,
            total_seeding_bytes=3.2 * 1024**4,
            total_seeding_count=420,
        ),
        mcp_active_clients=2,
    )

    transfer_batches = (
        (
            TransferFact(
                date="2026-01-03 20:10:00",
                status=True,
                media_type="电影",
                category="华语电影",
                mode="link",
                src_storage="local",
                dest_storage="local",
                title="流浪地球",
                year="1980",
                media_source="themoviedb",
                media_id="535167",
                image="https://image.tmdb.org/t/p/w500/p1.jpg",
                size_bytes=20 * 1024**3,
            ),
            TransferFact(
                date="2026-08-10 01:15:00",
                status=True,
                media_type="电视剧",
                category="日番",
                mode="link",
                src_storage="local",
                dest_storage="local",
                title="葬送的芙莉莲",
                year="2023",
                media_source="themoviedb",
                media_id="209867",
                image="https://image.tmdb.org/t/p/w500/p2.jpg",
                size_bytes=4 * 1024**3,
            ),
        ),
        (
            TransferFact(
                date="2026-08-11 04:42:00",
                status=True,
                media_type="电视剧",
                category="日番",
                mode="move",
                src_storage="local",
                dest_storage="u115",
                title="葬送的芙莉莲",
                year="2023",
                media_source="themoviedb",
                media_id="209867",
                image="/local/unsafe/path.jpg",
                size_bytes=4 * 1024**3,
            ),
            TransferFact(
                date="2026-08-12 12:00:00",
                status=True,
                media_type="音乐",
                category="无损音乐",
                mode="copy",
                src_storage="local",
                dest_storage="local",
                title="Album A - Track 1",
                year="2026",
                media_source="musicbrainz",
                media_id="mb-1",
                image=None,
                size_bytes=50 * 1024**2,
            ),
            TransferFact(
                date="2026-08-12 12:01:00",
                status=True,
                media_type="音乐",
                category="无损音乐",
                mode="copy",
                src_storage="local",
                dest_storage="local",
                title="Album A - Track 2",
                year="2026",
                media_source="musicbrainz",
                media_id="mb-2",
                image=None,
                size_bytes=48 * 1024**2,
            ),
            TransferFact(
                date="2026-08-12 13:00:00",
                status=False,
                media_type="电影",
                category="欧美电影",
                mode="link",
                src_storage="local",
                dest_storage="local",
                title="失败记录",
                year="2025",
                media_source="themoviedb",
                media_id="999",
                image=None,
                size_bytes=10 * 1024**3,
            ),
        ),
    )

    download_batches = (
        (
            DownloadFact(
                date="2026-08-10 00:30:00",
                media_type="电视剧",
                downloader="qBittorrent",
                channel="Telegram",
                title="葬送的芙莉莲",
                poster="https://image.tmdb.org/t/p/w500/p2.jpg",
            ),
        ),
        (
            DownloadFact(
                date="2026-08-11 19:00:00",
                media_type="电影",
                downloader="qBittorrent",
                channel="Telegram",
                title="流浪地球",
                poster=None,
            ),
        ),
    )

    repo = _FakeAnnualReportRepository(
        summary,
        transfer_batches=transfer_batches,
        download_batches=download_batches,
    )
    service = AnnualReportService(
        repository=repo,
        now_provider=lambda: datetime(2026, 12, 22, 14, 30, 0, tzinfo=_CST),
    )

    report = await service.build_report(year=ANNUAL_REPORT_YEAR)

    assert repo.calls[0]["exact_end_text"] == "2026-12-22 14:30:01"
    assert repo.calls[0]["invocation_start_text"] == "2025-12-31T00:00:00"

    assert report.year == 2026
    assert report.is_final is False
    assert report.period_label == "截至 2026 年 12 月 22 日"
    assert report.campaign.entry_visible is True
    assert report.companion is not None
    assert report.companion.since_date == "2024-06-01"

    assert report.overview.transfers_total == 6
    assert report.overview.transfers_succeeded == 5
    assert report.overview.movies_transferred == 1
    assert report.overview.tv_transfers == 2
    assert report.overview.music_transfers == 2
    assert report.overview.music_tracks == 2
    assert report.overview.downloads_total == 2
    assert report.overview.subscribes_completed == 1
    assert report.overview.oldest_year == 1980
    assert report.overview.newest_year == 2026

    assert report.night_guard.night_transfers == 2
    assert report.night_guard.night_downloads == 1
    assert report.night_guard.night_agent_runs == 1
    assert report.night_guard.night_total == 4
    assert report.night_guard.latest_event is not None
    assert report.night_guard.latest_event.time == "04:42"
    assert report.night_guard.latest_event.poster_url is None

    assert report.taste.top_modes[0].code == "link"
    assert report.taste.top_modes[0].label == "硬链接"
    assert report.taste.top_titles[0].title == "葬送的芙莉莲"
    assert report.taste.top_titles[0].count == 2
    assert report.taste.top_titles[0].poster_url == "https://image.tmdb.org/t/p/w500/p2.jpg"

    # AI 助手正确计入 UTC 跨年调用、add_subscribe 映射为“添加订阅”且屏蔽外部 MCP 原始服务名。
    assert report.ecosystem.agent.enabled is True
    assert report.ecosystem.agent.invocations_succeeded == 2
    tool_map = {tool.name: tool.label for tool in report.ecosystem.agent.top_tools}
    assert tool_map["add_subscribe"] == "添加订阅"
    assert tool_map["external_tool"] == "智能代办"
    assert "my_private_nas" not in report.model_dump_json()
    assert report.ecosystem.mcp_active_clients == 2

    assert report.verdict.easter_egg is not None
    assert report.verdict.easter_egg.key == "cinema_time_travel"
    highlight_keys = {item.key for item in report.verdict.highlights}
    assert {"transfer_bytes", "mcp_clients", "workflow_runs", "music_tracks"}.issubset(highlight_keys)


@pytest.mark.asyncio
async def test_build_report_locks_final_in_2027_and_handles_empty_snapshot() -> None:
    """
    验证跨年后自动锁定终版、过活动期隐藏入口，以及空库时零除零与新舰长彩蛋兜底。
    """
    repo = _FakeAnnualReportRepository(AnnualReportSummarySnapshot())
    service = AnnualReportService(
        repository=repo,
        now_provider=lambda: datetime(2027, 3, 2, 10, 0, 0, tzinfo=_CST),
    )

    report = await service.build_report(year=2026)

    assert report.is_final is True
    assert report.period_label == "2026 全年终版"
    assert report.campaign.entry_visible is False
    assert report.companion is None
    assert report.overview.transfers_total == 0
    assert report.overview.transfer_success_rate == 0.0
    assert report.night_guard.night_total == 0
    assert report.night_guard.latest_event is None
    assert report.taste.library_inventory is None
    assert report.ecosystem.agent.enabled is False
    assert report.ecosystem.mcp_active_clients == 0
    assert report.verdict.persona_title == "片库启航者"
    assert report.verdict.easter_egg is not None
    assert report.verdict.easter_egg.key == "new_captain"
    assert report.verdict.highlights == []


@pytest.mark.asyncio
async def test_build_report_rejects_unsupported_year() -> None:
    """
    验证请求非 2026 年份时抛出领域校验异常。
    """
    service = AnnualReportService(repository=_FakeAnnualReportRepository(AnnualReportSummarySnapshot()))
    with pytest.raises(AnnualReportYearError):
        await service.build_report(year=2025)


def test_transfer_accumulator_bounds_memory_on_high_cardinality_library() -> None:
    """
    验证当不同作品数超过上限时有界裁剪生效且保持高频热门作品不丢失。
    """
    from app.application.annual_report.service import _NightAccumulator, _TransferAccumulator

    acc = _TransferAccumulator(title_limit=8)
    night = _NightAccumulator()
    base_dt = datetime(2026, 6, 1, 12, 0, 0)

    # 先灌入 12 部出现 2 次的不同作品触发裁剪，再灌入 1 部出现 6 次的热门长剧。
    for idx in range(12):
        for rep in range(2):
            acc.add(
                base_dt + timedelta(minutes=idx * 10 + rep),
                TransferFact(
                    date="2026-06-01 12:00:00",
                    status=True,
                    media_type="电视剧",
                    category="日番",
                    mode="link",
                    src_storage="local",
                    dest_storage="local",
                    title=f"普通剧集 {idx}",
                    year="2026",
                    media_source="themoviedb",
                    media_id=f"id-{idx}",
                    image=None,
                    size_bytes=1024,
                ),
                night,
            )
    for ep in range(6):
        acc.add(
            base_dt + timedelta(hours=3, minutes=ep),
            TransferFact(
                date="2026-06-01 15:00:00",
                status=True,
                media_type="电视剧",
                category="日番",
                mode="link",
                src_storage="local",
                dest_storage="local",
                title="年度长剧王",
                year="2026",
                media_source="themoviedb",
                media_id="hot-1",
                image=None,
                size_bytes=1024,
            ),
            night,
        )

    assert len(acc.title_counts) <= 8
    taste = acc.build_taste(LibraryInventoryFact())
    assert taste.top_titles[0].title == "年度长剧王"
    assert taste.top_titles[0].count == 6


def test_persona_and_easter_egg_prioritize_distinct_habits_over_baselines() -> None:
    """
    验证两段组合式称号按口味与归一化强度竞赛选出最突出特征，且同口味不同习惯自然区分。
    """
    from app.application.annual_report.persona import derive_persona, pick_taste_prefix
    from app.application.annual_report.service import _pick_easter_egg
    from app.schemas.annualreport import (
        AnnualReportAgentSummary,
        AnnualReportCompanion,
        AnnualReportEcosystem,
        AnnualReportNightGuard,
        AnnualReportOverview,
        AnnualReportShareItem,
        AnnualReportStorageFlow,
        AnnualReportTaste,
        AnnualReportTopTitle,
    )

    tib = 1024**4
    cloud_flow = AnnualReportStorageFlow(
        from_storage="local",
        to_storage="u115",
        label="本地 → 115 网盘",
        count=100,
        ratio=1.0,
    )
    anime_cat = AnnualReportShareItem(name="动漫/国产", count=531, ratio=0.74)
    doc_cat = AnnualReportShareItem(name="纪录片", count=60, ratio=0.48)
    generic_cat = AnnualReportShareItem(name="剧集/国产", count=200, ratio=0.90)

    # 通用大类（国产/剧集）不产出口味前缀；动漫拆分合并跨多个分类名仍能准确识别。
    assert pick_taste_prefix(
        overview=AnnualReportOverview(transfers_succeeded=200),
        top_categories=[generic_cat],
    ) == ""
    assert pick_taste_prefix(
        overview=AnnualReportOverview(transfers_succeeded=200),
        top_categories=[
            AnnualReportShareItem(name="动漫/国产", count=60, ratio=0.30),
            AnnualReportShareItem(name="日番", count=40, ratio=0.20),
        ],
    ) == "动漫"

    # 同为动漫口味：单日爆量 vs 集数长跑，按归一化强度竞赛自动区分。
    burst_title, burst_sub = derive_persona(
        overview=AnnualReportOverview(
            transfers_total=718,
            transfers_succeeded=717,
            busiest_day_count=152,
            tv_transfers=707,
            movies_transferred=10,
            active_days=141,
        ),
        night_guard=AnnualReportNightGuard(night_total=32, night_ratio=0.02),
        taste=AnnualReportTaste(top_categories=[anime_cat]),
        ecosystem=AnnualReportEcosystem(plugins_enabled=52),
    )
    assert burst_title == "动漫爆量机长"
    assert "152" in burst_sub

    marathon_title, marathon_sub = derive_persona(
        overview=AnnualReportOverview(
            transfers_total=950,
            transfers_succeeded=950,
            busiest_day_count=20,
            tv_transfers=920,
            movies_transferred=10,
            active_days=150,
        ),
        night_guard=AnnualReportNightGuard(),
        taste=AnnualReportTaste(top_categories=[anime_cat]),
        ecosystem=AnnualReportEcosystem(),
    )
    assert marathon_title == "动漫长跑选手"
    assert "920" in marathon_sub

    # 各类组合与后置兜底断言。
    cases = [
        (
            "动漫 AI 掌柜",
            AnnualReportOverview(transfers_total=100, transfers_succeeded=100, busiest_day_count=10),
            AnnualReportNightGuard(),
            AnnualReportTaste(top_categories=[anime_cat]),
            AnnualReportEcosystem(
                agent=AnnualReportAgentSummary(enabled=True, sessions=50, invocations_succeeded=40),
            ),
        ),
        (
            "午夜守夜人",
            AnnualReportOverview(transfers_total=120, transfers_succeeded=120, busiest_day_count=8),
            AnnualReportNightGuard(night_total=45, night_ratio=0.38),
            AnnualReportTaste(),
            AnnualReportEcosystem(),
        ),
        (
            "音乐大仓鼠",
            AnnualReportOverview(
                transfers_total=200,
                transfers_succeeded=200,
                music_transfers=120,
                transfer_bytes=18 * tib,
            ),
            AnnualReportNightGuard(),
            AnnualReportTaste(),
            AnnualReportEcosystem(),
        ),
        (
            "电影收藏家",
            AnnualReportOverview(
                transfers_total=120,
                transfers_succeeded=120,
                movies_transferred=100,
                tv_transfers=20,
            ),
            AnnualReportNightGuard(),
            AnnualReportTaste(),
            AnnualReportEcosystem(),
        ),
        (
            "纪录片全勤领航员",
            AnnualReportOverview(
                transfers_total=200,
                transfers_succeeded=200,
                active_days=220,
                longest_streak_days=10,
            ),
            AnnualReportNightGuard(),
            AnnualReportTaste(top_categories=[doc_cat]),
            AnnualReportEcosystem(),
        ),
        (
            "云端调度师",
            AnnualReportOverview(transfers_total=80, transfers_succeeded=80, transfer_bytes=2 * tib),
            AnnualReportNightGuard(),
            AnnualReportTaste(storage_flows=[cloud_flow]),
            AnnualReportEcosystem(plugins_enabled=40),
        ),
        (
            "插件炼金师",
            AnnualReportOverview(transfers_total=60, transfers_succeeded=60, transfer_bytes=2 * tib),
            AnnualReportNightGuard(),
            AnnualReportTaste(),
            AnnualReportEcosystem(plugins_enabled=30),
        ),
        (
            "全自动管家",
            AnnualReportOverview(transfers_total=60, transfers_succeeded=60, transfer_bytes=2 * tib),
            AnnualReportNightGuard(),
            AnnualReportTaste(),
            AnnualReportEcosystem(plugins_enabled=15),
        ),
    ]
    for expected_title, ov, ng, ts, eco in cases:
        assert derive_persona(overview=ov, night_guard=ng, taste=ts, ecosystem=eco)[0] == expected_title

    # 行为彩蛋：99.9% 成功率与 6 TB 不应截胡高记忆点的「长情追更」。
    egg = _pick_easter_egg(
        companion=AnnualReportCompanion(since_date="2024-04-22", days=975),
        overview=AnnualReportOverview(
            transfers_total=718,
            transfers_succeeded=717,
            transfer_success_rate=0.999,
            transfer_bytes=6 * tib,
        ),
        taste=AnnualReportTaste(
            top_titles=[
                AnnualReportTopTitle(title="凡人修仙传", year="2020", media_type="电视剧", count=188),
            ]
        ),
        ecosystem=AnnualReportEcosystem(),
    )
    assert egg is not None
    assert egg.key == "long_chase"
    assert egg.title == "凡人修仙传"

    # 无更鲜明彩蛋时，>= 100 次且 >= 99% 成功率才落入「装完就忘」。
    steady_egg = _pick_easter_egg(
        companion=AnnualReportCompanion(since_date="2024-04-22", days=975),
        overview=AnnualReportOverview(
            transfers_total=150,
            transfers_succeeded=150,
            transfer_success_rate=1.0,
            transfer_bytes=2 * tib,
        ),
        taste=AnnualReportTaste(),
        ecosystem=AnnualReportEcosystem(),
    )
    assert steady_egg is not None
    assert steady_egg.key == "steady_autopilot"


@pytest.mark.asyncio
async def test_oldest_plugin_resolves_localized_name_and_falls_back_to_id() -> None:
    """
    验证元老插件优先保留实例覆盖名，缺失时通过运行时解析中文名，仍不可得时才回退插件标识。
    """
    resolved_map = {
        "CustomHosts": "自定义Hosts",
        "CategoryEditor": "自定义分类",
    }

    # 1. 实例行无 plugin_name（本体常见情况）→ 经解析器拿到中文名。
    repo_resolved = _FakeAnnualReportRepository(
        AnnualReportSummarySnapshot(
            enabled_plugins=(
                PluginFact(
                    plugin_id="CustomHosts",
                    plugin_name=None,
                    created_at="2026-09-27T19:16:16+00:00",
                    instance_id="CustomHosts",
                ),
            )
        )
    )
    report_resolved = await AnnualReportService(
        repository=repo_resolved,
        now_provider=lambda: datetime(2026, 12, 22, 15, 0, 0, tzinfo=_CST),
        plugin_name_resolver=resolved_map.get,
    ).build_report(year=2026)
    assert report_resolved.ecosystem.oldest_plugin is not None
    assert report_resolved.ecosystem.oldest_plugin.id == "CustomHosts"
    assert report_resolved.ecosystem.oldest_plugin.name == "自定义Hosts"

    # 2. 分身实例未自定义名称 → 先查 instance_id 未命中后再按源 plugin_id 解析中文名。
    repo_clone = _FakeAnnualReportRepository(
        AnnualReportSummarySnapshot(
            enabled_plugins=(
                PluginFact(
                    plugin_id="CategoryEditor",
                    plugin_name=None,
                    created_at="2026-09-27T19:16:16+00:00",
                    instance_id="CategoryEditor_clone_1",
                ),
            )
        )
    )
    report_clone = await AnnualReportService(
        repository=repo_clone,
        now_provider=lambda: datetime(2026, 12, 22, 15, 0, 0, tzinfo=_CST),
        plugin_name_resolver=resolved_map.get,
    ).build_report(year=2026)
    assert report_clone.ecosystem.oldest_plugin is not None
    assert report_clone.ecosystem.oldest_plugin.name == "自定义分类"

    # 3. 实例行自带自定义名称 → 直接使用，不被运行时默认名覆盖。
    repo_custom = _FakeAnnualReportRepository(
        AnnualReportSummarySnapshot(
            enabled_plugins=(
                PluginFact(
                    plugin_id="CustomHosts",
                    plugin_name="内网 Hosts 分身",
                    created_at="2026-09-27T19:16:16+00:00",
                    instance_id="CustomHosts_lan",
                ),
            )
        )
    )
    report_custom = await AnnualReportService(
        repository=repo_custom,
        now_provider=lambda: datetime(2026, 12, 22, 15, 0, 0, tzinfo=_CST),
        plugin_name_resolver=resolved_map.get,
    ).build_report(year=2026)
    assert report_custom.ecosystem.oldest_plugin is not None
    assert report_custom.ecosystem.oldest_plugin.name == "内网 Hosts 分身"

    # 4. 运行时解析不到 → 回退为插件标识。
    repo_fallback = _FakeAnnualReportRepository(
        AnnualReportSummarySnapshot(
            enabled_plugins=(
                PluginFact(
                    plugin_id="LegacyPlugin",
                    plugin_name=None,
                    created_at="2026-09-27T19:16:16+00:00",
                    instance_id="LegacyPlugin",
                ),
            )
        )
    )
    report_fallback = await AnnualReportService(
        repository=repo_fallback,
        now_provider=lambda: datetime(2026, 12, 22, 15, 0, 0, tzinfo=_CST),
        plugin_name_resolver=resolved_map.get,
    ).build_report(year=2026)
    assert report_fallback.ecosystem.oldest_plugin is not None
    assert report_fallback.ecosystem.oldest_plugin.name == "LegacyPlugin"


@pytest.mark.asyncio
async def test_plugins_only_count_active_enabled_instances() -> None:
    """
    验证已安装但业务未启用的插件（运行态 get_state=False 或配置 enabled=False）不计入启用数与元老插件。
    """
    repo = _FakeAnnualReportRepository(
        AnnualReportSummarySnapshot(
            enabled_plugins=(
                PluginFact(
                    plugin_id="PlexEdition",
                    plugin_name=None,
                    created_at="2025-01-01 00:00:00",
                    instance_id="PlexEdition",
                    config_enabled=False,
                ),
                PluginFact(
                    plugin_id="PlexRefreshRecent",
                    plugin_name=None,
                    created_at="2025-06-01 00:00:00",
                    instance_id="PlexRefreshRecent",
                    config_enabled=True,
                ),
                PluginFact(
                    plugin_id="AgentPets",
                    plugin_name=None,
                    created_at="2026-02-01 00:00:00",
                    instance_id="AgentPets",
                    config_enabled=True,
                ),
            )
        )
    )
    runtime_states = {
        "PlexEdition": False,
        "PlexRefreshRecent": True,
        "AgentPets": False,
    }
    report = await AnnualReportService(
        repository=repo,
        now_provider=lambda: datetime(2026, 12, 22, 15, 0, 0, tzinfo=_CST),
        plugin_name_resolver={"PlexRefreshRecent": "Plex元数据刷新"}.get,
        plugin_state_resolver=runtime_states.get,
    ).build_report(year=2026)
    assert report.ecosystem.plugins_enabled == 1
    assert report.ecosystem.oldest_plugin is not None
    assert report.ecosystem.oldest_plugin.id == "PlexRefreshRecent"
    assert report.ecosystem.oldest_plugin.name == "Plex元数据刷新"

    # 无运行态解析器时回退持久化配置 enabled 位：排除 config_enabled=False，保留 True。
    report_no_runtime = await AnnualReportService(
        repository=repo,
        now_provider=lambda: datetime(2026, 12, 22, 15, 0, 0, tzinfo=_CST),
    ).build_report(year=2026)
    assert report_no_runtime.ecosystem.plugins_enabled == 2
    assert report_no_runtime.ecosystem.oldest_plugin is not None
    assert report_no_runtime.ecosystem.oldest_plugin.id == "PlexRefreshRecent"
