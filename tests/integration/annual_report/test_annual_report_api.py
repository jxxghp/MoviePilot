"""
年度报告持久化流式适配器、依赖装配与 API 路由集成测试。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.dependencies.annualreport import get_annual_report_service
from app.api.dependencies.auth import get_current_active_superuser_async
from app.api.endpoints.annualreport import router as annual_report_router
from app.application.annual_report.contracts import (
    AnnualReportSummarySnapshot,
    DownloadFact,
    TransferFact,
)
from app.application.annual_report.service import AnnualReportService
from app.db.adapters.annualreport import SessionAnnualReportRepository
from app.db.base import Base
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
from app.db.models.subscribehistory import SubscribeHistory
from app.db.models.systemconfig import SystemConfig
from app.db.models.transferhistory import TransferHistory
from app.db.models.user import User
from app.db.models.workflow import Workflow
from app.schemas.types import SystemConfigKey
from app.startup.composition.context import HostRuntime

_CST = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class _FakePrincipal:
    """
    超管身份测试替身。

    :param id: 用户主键
    :param name: 用户名
    :param is_superuser: 是否超级管理员
    """

    id: int
    name: str
    is_superuser: bool


class _EmptyAnnualReportRepository:
    """
    返回空汇总与空流式批次的轻量仓储替身。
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
        忽略窗口参数并返回空汇总快照对象。

        :param start_text: 常规起点文本
        :param end_text: 常规终点文本
        :param exact_end_text: 精确计数上界文本
        :param invocation_start_text: UTC 起点文本
        :param invocation_end_text: UTC 终点文本
        :param window_start_ts: 窗口起点时间戳
        :param window_end_ts: 窗口终点时间戳
        :return: 空年度汇总快照
        """
        del (
            start_text,
            end_text,
            exact_end_text,
            invocation_start_text,
            invocation_end_text,
            window_start_ts,
            window_end_ts,
        )
        return AnnualReportSummarySnapshot()

    async def iter_transfer_batches(
        self,
        *,
        start_text: str,
        end_text: str,
    ) -> AsyncIterator[tuple[TransferFact, ...]]:
        """
        返回空整理批次流。

        :param start_text: 起点文本
        :param end_text: 终点文本
        :yields: 无产出
        """
        del start_text, end_text
        if False:
            yield ()

    async def iter_download_batches(
        self,
        *,
        start_text: str,
        end_text: str,
    ) -> AsyncIterator[tuple[DownloadFact, ...]]:
        """
        返回空下载批次流。

        :param start_text: 起点文本
        :param end_text: 终点文本
        :yields: 无产出
        """
        del start_text, end_text
        if False:
            yield ()


@pytest.mark.asyncio
async def test_repository_streams_keyset_batches_and_enforces_redaction() -> None:
    """
    使用极小批次（batch_size=2）与同秒时间戳验证大库键集分页不漏不重、跨表最早日期与脱敏红线。
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with session_factory() as session:
        user = User(name="admin", hashed_password="x", is_active=True, is_superuser=True)
        session.add(user)
        await session.flush()

        session.add_all(
            [
                # 空字符串、NULL 及不可解析脏日期记录均不应破坏跨表最早同行或键集分页。
                TransferHistory(
                    src="/secret/empty-date.mkv",
                    src_storage="local",
                    status=True,
                    date="",
                ),
                TransferHistory(
                    src="/secret/null-date.mkv",
                    src_storage="local",
                    status=True,
                    date=None,
                ),
                # 连续 4 条整理记录（整除 batch_size=2 且含同秒时间戳），验证行值键集分页不漏不重。
                *[
                    TransferHistory(
                        src=f"/secret/download/movie-{idx}.mkv",
                        src_storage="local",
                        src_fileitem={"path": f"/secret/download/movie-{idx}.mkv", "size": 1 * 1024**3},
                        dest=f"/media/movies/Inception-{idx}.mkv",
                        dest_storage="local",
                        mode="link",
                        type="电影",
                        category="科幻电影",
                        title="盗梦空间",
                        year="2010",
                        media_source="themoviedb",
                        media_id="27205",
                        image="https://image.tmdb.org/t/p/w500/inception.jpg",
                        status=True,
                        date="2026-05-10 02:30:00" if idx < 2 else f"2026-05-10 02:3{idx}:00",
                    )
                    for idx in range(4)
                ],
                *[
                    DownloadHistory(
                        path=f"/secret/download/dl-{idx}.mkv",
                        type="电影",
                        title="盗梦空间",
                        year="2010",
                        downloader="qBittorrent",
                        torrent_name="Inception.2010.SECRET.GROUP.mkv",
                        torrent_site="secret-pt.example.org",
                        channel="Telegram",
                        date="2026-05-10 02:15:00",
                    )
                    for idx in range(3)
                ],
                SubscribeHistory(
                    name="盗梦空间",
                    type="电影",
                    date="2026-05-10 02:40:00",
                ),
                # 未来完结订阅不应被计入截至 2026-12-22 的窗口。
                SubscribeHistory(
                    name="未来订阅",
                    type="电影",
                    date="2026-12-28 02:40:00",
                ),
                Site(
                    name="绝密PT站",
                    domain="secret-pt.example.org",
                    url="https://secret-pt.example.org",
                    lst_mod_date="2023-11-05 08:00:00",
                ),
                MediaServerItem(
                    server="emby",
                    item_id="emby-1",
                    item_type="movie",
                    title="盗梦空间",
                    seasoninfo={"bad": True},
                ),
                MediaServerItem(
                    server="emby",
                    item_id="emby-tv-1",
                    item_type="tv",
                    title="测试剧集",
                    seasoninfo={"1": [1, 2, 3], "bool_guard": True},
                ),
                AgentChat(
                    session_id="s-1",
                    channel="telegram",
                    title="绝密聊天标题",
                    preview="绝密对话正文",
                    message_count=10,
                    created_at="2026-06-01 10:00:00",
                    updated_at="2026-06-01 10:05:00",
                ),
                AgentInvocation(
                    principal_id="u-1",
                    session_id="s-1",
                    invocation_id="inv-1",
                    tool_name="add_subscribe",
                    arguments_digest="abc",
                    claim_token="tok",
                    status="succeeded",
                    summary="绝密参数摘要",
                    created_at="2025-12-31T16:30:00+00:00",
                    updated_at="2025-12-31T16:30:00+00:00",
                ),
                AgentTaskRun(
                    run_id="run-1",
                    task_id=1,
                    trigger_source="scheduled",
                    name="每日追更检查",
                    content="绝密任务提示词",
                    trigger_type="cron",
                    user_id="1",
                    session_id="s-1",
                    status="success",
                    started_at="2026-06-02 03:10:00",
                ),
                Message(
                    channel="Telegram",
                    action=1,
                    title="入库成功",
                    reg_time="2026-05-10 02:31:00",
                ),
                Message(
                    channel="Telegram",
                    action=1,
                    title="未来消息",
                    reg_time="2026-12-28 02:31:00",
                ),
                SystemConfig(
                    key=SystemConfigKey.UserInstalledPlugins.value,
                    value=["DoubanSync", "DisabledInstalled"],
                ),
                PluginInstance(
                    instance_id="DoubanSync",
                    source_plugin_id="DoubanSync",
                    plugin_name="豆瓣同步",
                    is_default_target=True,
                    is_enabled=True,
                    config_data={"enabled": True},
                    created_at="2025-01-15 00:00:00",
                    updated_at="2026-01-01 00:00:00",
                ),
                # 已在安装清单但业务开关关闭，不应计入已启用插件。
                PluginInstance(
                    instance_id="DisabledInstalled",
                    source_plugin_id="DisabledInstalled",
                    plugin_name="已停用插件",
                    is_default_target=False,
                    is_enabled=True,
                    config_data={"enabled": False},
                    created_at="2024-05-01 00:00:00",
                    updated_at="2026-01-01 00:00:00",
                ),
                # 不在 UserInstalledPlugins 中的历史残留行，不应计入已启用插件。
                PluginInstance(
                    instance_id="UninstalledLegacy",
                    source_plugin_id="UninstalledLegacy",
                    plugin_name="未安装残留",
                    is_default_target=False,
                    is_enabled=True,
                    config_data={"enabled": True},
                    created_at="2024-01-01 00:00:00",
                    updated_at="2026-01-01 00:00:00",
                ),
                Workflow(
                    name="秘密工作流名称",
                    state="W",
                    run_count=15,
                ),
                # 大小写混合域名且旧日时间较晚、新日时间较早，应仍取最新日期快照。
                SiteUserData(
                    domain="Secret-PT.Example.Org",
                    name="绝密PT站",
                    username="secret_user",
                    upload=100,
                    seeding_size=100,
                    seeding=1,
                    err_msg="",
                    updated_day="2026-12-01",
                    updated_time="23:59:59",
                ),
                SiteUserData(
                    domain="secret-pt.example.org",
                    name="绝密PT站",
                    username="secret_user",
                    upload=2 * 1024**4,
                    seeding_size=1 * 1024**4,
                    seeding=50,
                    err_msg="",
                    updated_day="2026-12-19",
                    updated_time=None,
                ),
                SiteUserData(
                    domain="secret-pt.example.org",
                    name="绝密PT站",
                    username="secret_user",
                    upload=0,
                    seeding_size=0,
                    seeding=0,
                    err_msg="请求超时",
                    updated_day="2026-12-20",
                    updated_time="12:00:00",
                ),
                McpApiKey(
                    key_id="mcp-key-uuid-1",
                    user_id=user.id,
                    owner="owner-1",
                    name="绝密MCP客户端名",
                    key_prefix="mp_mcp_secret",
                    secret_digest="digest-1",
                    created_at=datetime(2026, 4, 1, 10, 0, tzinfo=_CST).timestamp(),
                    last_used_at=datetime(2026, 11, 2, 10, 0, tzinfo=_CST).timestamp(),
                ),
            ]
        )
        await session.commit()

        repo = SessionAnnualReportRepository(session, batch_size=2)
        service = AnnualReportService(
            repository=repo,
            now_provider=lambda: datetime(2026, 12, 22, 15, 0, 0, tzinfo=_CST),
        )
        report = await service.build_report(year=2026)

    await engine.dispose()

    serialized = report.model_dump_json()
    assert report.companion is not None
    assert report.companion.since_date == "2023-11-05"
    assert report.overview.transfers_succeeded == 4
    assert report.overview.transfer_bytes == 4 * 1024**3
    assert report.overview.downloads_total == 3
    assert report.overview.subscribes_completed == 1
    assert report.taste.top_modes[0].code == "link"
    assert report.taste.top_modes[0].label == "硬链接"
    assert report.taste.library_inventory is not None
    assert report.taste.library_inventory.movies == 1
    assert report.taste.library_inventory.series == 1
    assert report.taste.library_inventory.episodes == 3
    assert report.ecosystem.agent.enabled is True
    assert report.ecosystem.agent.invocations_succeeded == 1
    assert report.ecosystem.agent.top_tools[0].label == "添加订阅"
    assert report.ecosystem.messages_sent == 1
    assert report.ecosystem.plugins_enabled == 1
    assert report.ecosystem.oldest_plugin is not None
    assert report.ecosystem.oldest_plugin.id == "DoubanSync"
    assert report.ecosystem.oldest_plugin.name == "豆瓣同步"
    assert report.ecosystem.mcp_active_clients == 1

    highlight_map = {item.key: item.value for item in report.verdict.highlights}
    assert highlight_map["site_upload"] == "2.00 TB"
    assert highlight_map["mcp_clients"] == "1 个活跃客户端"

    for forbidden in (
        "secret-pt.example.org",
        "绝密PT站",
        "secret_user",
        "SECRET.GROUP",
        "/secret/download",
        "/media/movies",
        "绝密聊天标题",
        "绝密对话正文",
        "绝密参数摘要",
        "绝密任务提示词",
        "秘密工作流名称",
        "绝密MCP客户端名",
        "mp_mcp_secret",
    ):
        assert forbidden not in serialized


def test_annual_report_dependency_handles_uninitialized_and_wired_runtime() -> None:
    """
    验证依赖装配在仓储未初始化时返回 503，装配完成后正确构造服务。
    """
    fake_db = cast(AsyncSession, object())
    uninitialized_runtime = cast(
        HostRuntime,
        SimpleNamespace(history=SimpleNamespace(annual_report_repository=None)),
    )
    with pytest.raises(HTTPException) as exc_info:
        get_annual_report_service(db=fake_db, runtime=uninitialized_runtime)
    assert exc_info.value.status_code == 503

    captured: list[object] = []

    def _factory(session: object) -> _EmptyAnnualReportRepository:
        captured.append(session)
        return _EmptyAnnualReportRepository()

    wired_runtime = cast(
        HostRuntime,
        SimpleNamespace(history=SimpleNamespace(annual_report_repository=_factory)),
    )
    service = get_annual_report_service(db=fake_db, runtime=wired_runtime)
    assert isinstance(service, AnnualReportService)
    assert captured == [fake_db]


def test_annual_report_endpoint_enforces_superuser_and_year_validation() -> None:
    """
    验证接口校验超管权限、正常返回 2026 报告并对非法年份返回 400。
    """
    app = FastAPI()
    app.include_router(annual_report_router, prefix="/api/v1/annual-report")

    app.dependency_overrides[get_annual_report_service] = lambda: AnnualReportService(
        repository=_EmptyAnnualReportRepository(),
        now_provider=lambda: datetime(2026, 12, 22, 15, 0, 0, tzinfo=_CST),
    )

    def _reject_non_superuser() -> _FakePrincipal:
        raise HTTPException(status_code=403, detail="权限不足")

    app.dependency_overrides[get_current_active_superuser_async] = _reject_non_superuser
    client = TestClient(app)
    forbidden = client.get("/api/v1/annual-report?year=2026")
    assert forbidden.status_code == 403

    app.dependency_overrides[get_current_active_superuser_async] = lambda: _FakePrincipal(
        id=1,
        name="admin",
        is_superuser=True,
    )
    ok = client.get("/api/v1/annual-report?year=2026")
    assert ok.status_code == 200
    body = ok.json()
    assert body["success"] is True
    assert body["data"]["year"] == 2026
    assert body["data"]["verdict"]["persona_title"] == "片库启航者"

    bad = client.get("/api/v1/annual-report?year=2025")
    assert bad.status_code == 400


def test_resolve_plugin_name_checks_running_attr_then_loaded_class_then_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: object,
) -> None:
    """
    验证插件展示名解析依次读取运行实例、已加载插件类与本地源码静态定义，无法解析时返回 None。
    """
    from pathlib import Path

    from app.api.dependencies import annualreport as annualreport_deps

    plugins_dir = Path(str(tmp_path))
    source_dir = plugins_dir / "syntheticlocalplugin"
    source_dir.mkdir(parents=True)
    (source_dir / "__init__.py").write_text(
        'class SyntheticLocalPlugin(_PluginBase):\n    plugin_name = "本地静态插件"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(annualreport_deps, "_PLUGINS_ROOT", plugins_dir)

    # 运行时尚未物化时，仍可从本地插件源码静态解析中文名；不存在或非法标识返回 None。
    monkeypatch.setattr(annualreport_deps, "get_existing_plugin_manager", lambda: None)
    assert annualreport_deps._resolve_plugin_name("SyntheticLocalPlugin") == "本地静态插件"
    assert annualreport_deps._resolve_plugin_name("MissingPlugin") is None
    assert annualreport_deps._resolve_plugin_name("../escape") is None

    class _ClassOnlyPlugin:
        """
        仅登记插件类而未实例化的测试替身。
        """

        plugin_name = "分类编辑"

    fake_manager = SimpleNamespace(
        get_plugin_attr=lambda pid, attr: (
            "运行态名称" if pid == "CustomHosts" and attr == "plugin_name" else None
        ),
        plugins={"CategoryEditor": _ClassOnlyPlugin},
        running_plugins={"CustomHosts": object(), "BrokenPlugin": object()},
        get_plugin_state=lambda pid: (
            True
            if pid == "CustomHosts"
            else (_ for _ in ()).throw(RuntimeError("boom"))
        ),
    )
    monkeypatch.setattr(annualreport_deps, "get_existing_plugin_manager", lambda: fake_manager)

    assert annualreport_deps._resolve_plugin_name("CustomHosts") == "运行态名称"
    assert annualreport_deps._resolve_plugin_name("CategoryEditor") == "分类编辑"
    assert annualreport_deps._resolve_plugin_name("MissingPlugin") is None
    assert annualreport_deps._resolve_plugin_state("CustomHosts") is True
    assert annualreport_deps._resolve_plugin_state("BrokenPlugin") is False
    assert annualreport_deps._resolve_plugin_state("CategoryEditor") is None
