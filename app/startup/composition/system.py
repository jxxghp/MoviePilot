"""
System API 外部能力的唯一启动组合根。
"""

from __future__ import annotations

import asyncio
import gzip
import os
import re
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, List
from urllib.parse import urlparse

import aiofiles
from anyio import Path as AsyncPath

from app.adapters.external.github import GITHUB_DEVICE_CLIENT_ID, GithubAuthClient
from app.adapters.external.plugin.client import extract_plugin_market_repos_from_wiki
from app.adapters.external.server import MoviePilotServerHelper
from app.adapters.network.http import AsyncRequestUtils
from app.adapters.system import rust as rust_accel
from app.adapters.system.update import system_update_manager
from app.application.community.medals import CommunityMedalService
from app.application.configuration import RuntimeSettingsService, SystemConfigService
from app.application.github_auth import GithubAuthService
from app.application.plugin.runtime import plugin_system_config_mutation
from app.application.security.url import SecurityUtils
from app.application.system import (
    ConfigurationEventPort,
    LlmCapabilityPort,
    LogFileData,
    LogNotFoundError,
    MarketFetchResult,
    PluginMarketPort,
    ReleaseCatalogPort,
    RuntimeFeaturePort,
    ServerInfoPort,
    SystemControlPort,
    SystemLogPort,
    SystemService,
    SystemUpdatePort,
)
from app.domain.metainfo import clear_rust_parse_options_cache
from app.runtime.events import eventmanager
from app.runtime.state import SystemHelper
from app.runtime.stop import runtime_stop_state
from app.schemas.event import ConfigChangeEventData
from app.schemas.system import SystemUpdateStatus, SystemUpdateTarget
from app.schemas.types import EventType, SystemConfigKey

if TYPE_CHECKING:
    from app.application.history import HistoryQueryService
    from app.application.messaging.template.preview import NotificationTemplatePreviewService
    from app.application.subscription.query import SubscriptionQueryService
    from app.domain.context import MediaInfo, MusicInfo
    from app.domain.meta.metamusic import MetaMusic
    from app.domain.meta.metavideo import MetaVideo
    from app.schemas.message import Message
    from app.schemas.tmdb import TmdbEpisode


_LOG_DOWNLOAD_LIMIT = 10
_LOG_DOWNLOAD_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_RUST_METAINFO_OPTION_SETTING_KEYS = frozenset({
    SystemConfigKey.CustomIdentifiers.value,
    SystemConfigKey.CustomReleaseGroups.value,
    SystemConfigKey.Customization.value,
    SystemConfigKey.ContentVariantRules.value,
    "RMT_MEDIAEXT",
    "RMT_SUBEXT",
    "RMT_LYRICSEXT",
    "RMT_AUDIOEXT",
})


class _FileLogAdapter(SystemLogPort):
    """
    以受限日志根实现文件读取、尾随和归档数据源。
    """

    def __init__(self, settings: RuntimeSettingsService) -> None:
        """
        保存日志根设置提供器。
        """
        self._settings = settings

    async def read(self, logfile: str) -> str:
        """
        校验路径后异步读取完整日志文本。
        """
        path = await self._resolve_logfile(logfile)
        async with aiofiles.open(path, mode="r", encoding="utf-8", errors="replace") as file:
            return await file.read()

    async def follow(
        self,
        logfile: str,
        length: int,
        disconnected: Callable[[], Awaitable[bool]],
    ) -> AsyncIterator[str]:
        """
        先返回历史尾部，再轮询并返回新增日志行及空字符串心跳。

        :param logfile: 日志根内受准入规则保护的日志文件标识
        :param length: 首次发送的历史尾部行数
        :param disconnected: 异步判断客户端是否断开，返回 True 时停止跟随
        :return: 日志行与空字符串心跳的异步迭代器；心跳由传输层编码为 SSE 注释
        """
        if re.fullmatch(r"subscriptions/[1-9][0-9]*\.log", logfile):
            path = Path(self._settings.get("LOG_PATH")) / logfile
            return self._follow_path(path, length, disconnected)
        path = await self._resolve_logfile(logfile)
        return self._follow_path(path, length, disconnected)

    async def collect(self, name: str) -> list[LogFileData]:
        """
        在线程中发现并读取允许归档的日志文件。
        """
        return await asyncio.to_thread(self._collect_sync, name)

    async def _resolve_logfile(self, logfile: str) -> Path:
        """
        把相对日志名解析为日志根内的现存 .log 文件。
        """
        root = Path(self._settings.get("LOG_PATH"))
        path = root / str(logfile or "")
        safe = await SecurityUtils.async_is_safe_path(
            base_path=AsyncPath(root),
            user_path=AsyncPath(path),
            allowed_suffixes={".log"},
        )
        subscription = str(logfile).startswith("subscriptions/")
        if (subscription and (await AsyncPath(path).is_symlink() or await AsyncPath(path.parent).is_symlink())) or not safe or not await asyncio.to_thread(path.is_file):
            raise LogNotFoundError(logfile)
        return path

    async def _follow_path(
        self,
        path: Path,
        length: int,
        disconnected: Callable[[], Awaitable[bool]],
    ) -> AsyncIterator[str]:
        """
        有界读取尾部及完整新增行，每轮提供空字符串心跳以维持空闲连接。

        重开文件以追踪滚动，并等待订阅首次产生日志；心跳不改变文件游标。
        """
        cursor: tuple[int, int] | None = None
        initial = True
        while not runtime_stop_state.is_system_stopped and not await disconnected():
            lines, cursor = await asyncio.to_thread(self._log_chunk, path, cursor, length if initial else 0)
            if cursor is not None:
                initial = False
            for line in lines:
                yield line
            yield ""
            await asyncio.sleep(0.5)

    def _log_chunk(
        self,
        path: Path,
        cursor: tuple[int, int] | None,
        length: int,
    ) -> tuple[list[str], tuple[int, int] | None]:
        """
        在一个工作线程内校验路径并读取完整行，保留末尾未写完的行供下次读取。
        """
        root = Path(self._settings.get("LOG_PATH"))
        subscription = path.parent.name == "subscriptions"
        if (subscription and (path.is_symlink() or path.parent.is_symlink())) or not SecurityUtils.is_safe_path(root, path, {".log"}):
            raise LogNotFoundError(path.name)
        try:
            with path.open("rb") as file:
                stat = os.fstat(file.fileno())
                position = cursor[1] if cursor and cursor[0] == stat.st_ino and cursor[1] <= stat.st_size else 0
                tail_start = max(0, stat.st_size - 100 * 1024) if length else position
                file.seek(tail_start)
                content = file.read(1024 * 1024)
                end = content.rfind(b"\n") + 1
                complete = content[:end]
                if length and tail_start:
                    complete = complete.partition(b"\n")[2]
                lines = complete.decode("utf-8", errors="replace").splitlines()
                return (lines[-length:] if length else lines), (stat.st_ino, tail_start + end)
        except FileNotFoundError:
            return [], None

    @staticmethod
    def _read_log(path: Path, identity: os.stat_result) -> Iterator[bytes]:
        """
        打开后复核授权时的文件身份，轮转后不读替代文件，也不无限追随追加写入。
        """
        try:
            with path.open("rb") as stream:
                if not os.path.samestat(identity, os.fstat(stream.fileno())):
                    return
                if re.fullmatch(r".+[.]log[.][1-9][0-9]*[.]gz", path.name):
                    # 仅处理归档器实际支持的尺寸，避免不受限地展开外部归档。
                    if os.fstat(stream.fileno()).st_size != identity.st_size or identity.st_size > 64 * 1024 * 1024:
                        return
                    with gzip.GzipFile(fileobj=stream, mode="rb") as archive:
                        remaining = 64 * 1024 * 1024
                        while remaining and (chunk := archive.read(min(65536, remaining))):
                            remaining -= len(chunk)
                            yield chunk
                    return
                remaining = identity.st_size
                while remaining and (chunk := stream.read(min(65536, remaining))):
                    remaining -= len(chunk)
                    yield chunk
        except FileNotFoundError:
            return
        except (gzip.BadGzipFile, EOFError, zlib.error):
            yield "\n[日志归档损坏，部分内容无法读取]\n".encode()

    def _collect_sync(self, name: str) -> list[LogFileData]:
        """
        同步发现最多十个已授权日志，只记录文件身份和当前长度。
        """
        normalized = str(name or "").strip().lower()
        subscription = re.fullmatch(r"subscriptions/([1-9][0-9]*)", normalized)
        if not normalized or not (subscription or _LOG_DOWNLOAD_NAME_PATTERN.fullmatch(normalized)):
            raise LogNotFoundError(name)
        root = Path(self._settings.get("LOG_PATH"))
        directory = root / "subscriptions" if subscription else root if normalized == "moviepilot" else root / "plugins"
        prefix = f"{subscription[1]}.log" if subscription else "moviepilot.log" if normalized == "moviepilot" else f"{normalized}.log"
        if not directory.is_dir() or (subscription and directory.is_symlink()):
            raise LogNotFoundError(name)
        current = directory / prefix
        # 轮转或压缩期间文件可能被替换，同一编号优先保留明文并只导出一份。
        backups: dict[str, tuple[Path, os.stat_result]] = {}
        for item in directory.iterdir():
            if item != current and not item.name.startswith(f"{prefix}."):
                continue
            try:
                if not item.is_file():
                    continue
                info = item.stat()
            except FileNotFoundError:
                continue
            filename = re.sub(r"([.]log[.][1-9][0-9]*)[.]gz$", r"\1", item.name)
            if filename == item.name or filename not in backups:
                backups[filename] = (item, info)
        paths = sorted(backups.items(), key=lambda row: (row[0] == prefix, row[1][1].st_mtime_ns), reverse=True)
        entries: list[LogFileData] = []
        for filename, (path, identity) in paths[:_LOG_DOWNLOAD_LIMIT]:
            if (subscription and path.is_symlink()) or not SecurityUtils.is_safe_path(base_path=root, user_path=path):
                raise LogNotFoundError(name)
            entries.append(LogFileData(name=filename, chunks=partial(self._read_log, path, identity)))
        if not entries:
            raise LogNotFoundError(name)
        return entries


class _PluginMarketAdapter(PluginMarketPort):
    """
    通过统一异步 HTTP 客户端读取并解析 Wiki 市场清单。
    """

    def __init__(self, settings: RuntimeSettingsService) -> None:
        """
        保存代理、GitHub 镜像与请求头设置提供器。
        """
        self._settings = settings

    async def fetch(self, url: str) -> MarketFetchResult:
        """
        按镜像站、Contents API 与原始地址顺序读取 Wiki 文本。

        镜像返回验证页或空清单时继续降级，全部失败后仍保留原有状态码合同。
        """
        proxies = self._settings.get("PROXY")
        last_response = None
        for target_url, headers, bypass_proxy in self._wiki_routes(url):
            request = self._wiki_request(
                headers=headers,
                proxies=proxies,
                bypass_proxy=bypass_proxy,
            )
            try:
                response = await request.get_res(target_url, raise_exception=True)
            except Exception:  # noqa: BLE001
                continue
            if response is None:
                continue
            last_response = response
            if response.status_code == 200:
                repos = extract_plugin_market_repos_from_wiki(response.text)
                if repos:
                    return MarketFetchResult(status_code=200, repos=repos)
        if last_response is None:
            return MarketFetchResult(status_code=None, repos=[])
        repos = (
            extract_plugin_market_repos_from_wiki(last_response.text)
            if last_response.status_code == 200
            else []
        )
        return MarketFetchResult(status_code=last_response.status_code, repos=repos)

    def _wiki_routes(self, url: str) -> list[tuple[str, dict[str, str], bool]]:
        """
        返回 Wiki 清单的出口顺序：镜像站、Contents API、原始地址。

        :param url: 已通过来源校验的 Wiki raw 地址
        :return: 请求地址、附加请求头与是否绕过部署代理
        """
        routes: list[tuple[str, dict[str, str], bool]] = []
        mirror = str(self._settings.get("GITHUB_PROXY") or "").strip()
        if mirror:
            if not mirror.endswith("/"):
                mirror += "/"
            if not mirror.startswith(("http://", "https://")):
                mirror = f"http://{mirror}"
            routes.append((f"{mirror}{url}", {}, True))
        api_url = self._wiki_api_url(url)
        github_headers = self._settings.get("GITHUB_HEADERS")
        if api_url and isinstance(github_headers, dict) and github_headers.get("Authorization"):
            routes.append(
                (
                    api_url,
                    {**github_headers, "Accept": "application/vnd.github.raw"},
                    False,
                )
            )
        routes.append((url, {}, False))
        return routes

    @staticmethod
    def _wiki_api_url(url: str) -> str | None:
        """
        将 raw.githubusercontent.com 的 Wiki 文件地址转换为 Contents API 地址。

        :param url: 待转换的原始文件地址
        :return: 可用的 Contents API 原文地址；无法推导时为 None
        """
        parsed = urlparse(url)
        parts = [part for part in parsed.path.split("/") if part]
        if (
            parsed.scheme != "https"
            or (parsed.hostname or "").lower() != "raw.githubusercontent.com"
            or len(parts) < 4
        ):
            return None
        owner, repo, branch, *path_parts = parts
        path = "/".join(path_parts)
        return f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"

    def _wiki_request(
        self,
        *,
        headers: dict[str, str],
        proxies: Any,
        bypass_proxy: bool,
    ) -> AsyncRequestUtils:
        """
        构造单个出口的 Wiki 请求客户端。

        :param headers: 非空时使用的完整请求头，供 Contents API 携带认证
        :param proxies: 部署代理设置
        :param bypass_proxy: 是否跳过部署代理，供镜像站出口使用
        """
        if headers:
            return AsyncRequestUtils(headers=headers, proxies=proxies, timeout=30, verify=True)
        return AsyncRequestUtils(
            ua=self._settings.get("USER_AGENT"),
            proxies=None if bypass_proxy else proxies,
            timeout=30,
            accept_type="text/plain,*/*",
            verify=True,
        )


class _ConfigurationEventAdapter(ConfigurationEventPort):
    """
    把已提交设置变更发布到宿主事件总线。
    """

    _MODULE_CONFIG_HANDLER_ID = (
        "app.runtime.extensions.module.manager.ModuleManager.handle_config_changed"
    )

    async def publish(self, key: Any, value: Any = None) -> None:
        """
        同步失效派生缓存并等待全部配置重载处理器完成。

        :param key: 已提交设置键或同一事务提交的键集合
        :param value: 单键设置的新值；批量变化默认不广播值
        """
        payload = ConfigChangeEventData(key=key, value=value, change_type="update")
        if payload.key.intersection(_RUST_METAINFO_OPTION_SETTING_KEYS):
            # 必须在写入入口返回前失效缓存，避免下一次识别读取旧配置。
            clear_rust_parse_options_cache()
        await eventmanager.async_send_event_strict(
            etype=EventType.ConfigChanged,
            data=payload,
        )

    async def recover_modules(self, key: Any) -> None:
        """
        配置值未变化时，仅定向触发模块管理器恢复关联的异常或未就绪宿主模块。

        :param key: 本次保存涉及的配置键或键集合
        """
        payload = ConfigChangeEventData(key=key, value=None, change_type="recover")
        await eventmanager.async_send_event_strict(
            etype=EventType.ConfigChanged,
            data=payload,
            handler_id=self._MODULE_CONFIG_HANDLER_ID,
        )


class _ServerInfoAdapter(ServerInfoPort):
    """
    适配 MoviePilot Server 的用户权限与统计接口。
    """

    def __init__(self, settings: RuntimeSettingsService) -> None:
        """
        保存运行设置提供器，用于读取本机社区勋章开关。
        """
        self._settings = settings
        # 组合根绑定同一勋章服务，用户设置只读后台已经完成的开关核验。
        self.community: CommunityMedalService | None = None

    async def user_global(self) -> dict[str, Any]:
        """
        合并用户 UUID、两项共享管理权限与社区勋章有效开关。
        """
        is_admin = await MoviePilotServerHelper.async_is_admin_user()
        return {
            "USER_UNIQUE_ID": MoviePilotServerHelper.get_user_uuid(),
            "SUBSCRIBE_SHARE_MANAGE": is_admin,
            "WORKFLOW_SHARE_MANAGE": is_admin,
            "COMMUNITY_MEDALS_ENABLED": self.community.enabled if self.community else False,
            "COMMUNITY_MEDALS_REFRESHING": self.community.refreshing if self.community else False,
        }

    async def community_medals_enabled(self) -> bool:
        """
        社区勋章有效开关。

        有效 = 本机 COMMUNITY_MEDALS_ENABLE 且（服务端 ``/user/features`` 的 community_medals
        或已登录 GitHub 用户在服务端预览名单中，即权限的 community_medals_preview）。
        本机关闭时不发任何勋章相关的服务端请求。未登录 GitHub 时只看全局开关，便于前端在
        功能已开放时提示配置 Token。字段缺失、非 200 或服务端不可达均视为关闭。全局开关
        单独短时缓存；预览判定与共享管理权限命中同一份按用户名缓存的权限结果。
        """
        if not self._settings.get("COMMUNITY_MEDALS_ENABLE"):
            return False
        features = await MoviePilotServerHelper.async_get_features()
        if features.get("community_medals") is True:
            return True
        permissions = await MoviePilotServerHelper.async_get_user_permissions()
        return permissions.get("community_medals_preview") is True

    async def usage(self) -> dict[str, Any]:
        """
        读取安装版本统计。
        """
        return await MoviePilotServerHelper.async_get_usage_statistic()


class _ReleaseCatalogAdapter(ReleaseCatalogPort):
    """
    通过 GitHub API 读取主程序 Release 列表。
    """

    _RELEASES_URL = "https://api.github.com/repos/jxxghp/MoviePilot/releases"
    _MAX_ATTEMPTS = 3
    _RETRY_BASE_DELAY = 0.5
    _CACHE_TTL_SECONDS = 300.0
    _STALE_CACHE_TTL_SECONDS = 3600.0

    def __init__(self, settings: RuntimeSettingsService) -> None:
        """
        保存 GitHub 代理与请求头设置提供器，并初始化进程内缓存。
        """
        self._settings = settings
        self._lock = asyncio.Lock()
        self._cached_releases: list[dict[str, Any]] | None = None
        self._cached_at: float = 0.0

    async def list(self) -> list[dict[str, Any]] | None:
        """
        读取 Release 列表。

        成功结果在短时间内复用；请求失败时退回一小时内的旧缓存。
        """
        cached = self._cached_releases
        if cached is not None and time.monotonic() - self._cached_at < self._CACHE_TTL_SECONDS:
            return cached
        async with self._lock:
            cached = self._cached_releases
            if cached is not None and time.monotonic() - self._cached_at < self._CACHE_TTL_SECONDS:
                return cached
            releases = await self._fetch_releases()
            if releases is not None:
                self._cached_releases = releases
                self._cached_at = time.monotonic()
                return releases
            if cached is not None and time.monotonic() - self._cached_at < self._STALE_CACHE_TTL_SECONDS:
                return cached
            return None

    async def _fetch_releases(self) -> List[dict[str, Any]] | None:
        """
        请求 GitHub Release 列表，对网络异常、限流与 5xx 做退避重试。
        """
        for attempt in range(1, self._MAX_ATTEMPTS + 1):
            delay = self._RETRY_BASE_DELAY * (2 ** (attempt - 1))
            try:
                response = await AsyncRequestUtils(
                    proxies=self._settings.get("PROXY"),
                    headers=self._settings.get("GITHUB_HEADERS"),
                    verify=True,
                ).get_res(self._RELEASES_URL)
            except Exception:
                response = None
            if response is not None:
                status_code = getattr(response, "status_code", None)
                if status_code == 200:
                    try:
                        payload = response.json()
                    except Exception:
                        return None
                    return payload if isinstance(payload, list) else None
                if status_code != 429 and not (isinstance(status_code, int) and status_code >= 500):
                    return None
                delay = max(delay, self._retry_after(response))
            if attempt < self._MAX_ATTEMPTS:
                await asyncio.sleep(delay)
        return None

    @staticmethod
    def _retry_after(response: Any) -> float:
        """
        解析 Retry-After 响应头，非法或缺失时按零处理。
        """
        headers = getattr(response, "headers", None) or {}
        try:
            return min(max(float(headers.get("Retry-After") or 0), 0.0), 30.0)
        except (TypeError, ValueError):
            return 0.0


class _RuntimeFeatureAdapter(RuntimeFeaturePort):
    """
    适配本机 Rust 加速能力探测。
    """

    def snapshot(self) -> dict[str, bool]:
        """
        返回现有环境接口使用的四项 Rust 状态。
        """
        return {
            "RUST_ACCEL": rust_accel.is_config_enabled(),
            "RUST_ACCEL_AVAILABLE": rust_accel.is_available(),
            "RUST_ACCEL_ENABLED": rust_accel.is_enabled(),
            "RUST_ACCEL_REQUIRED": rust_accel.is_required(),
        }


class _SystemControlAdapter(SystemControlPort):
    """
    适配宿主进程的重启与开发分支更新控制。
    """

    def can_restart(self) -> bool:
        """
        查询部署环境重启能力。
        """
        return SystemHelper.can_restart()

    def restart(self) -> tuple[bool, str]:
        """
        请求宿主重启。
        """
        return SystemHelper.restart()

    def upgrade_dev(self) -> tuple[bool, str]:
        """
        执行开发分支更新。
        """
        return SystemHelper.upgrade_dev()


class _SystemUpdateAdapter(SystemUpdatePort):
    """
    适配后台 Release 更新状态机。
    """

    def status(self) -> SystemUpdateStatus:
        """
        读取当前更新状态。
        """
        return system_update_manager.get_status()

    def check(self) -> SystemUpdateStatus:
        """
        管理员主动检查可用更高版本替换旧待安装目标，失败时保留原包。
        """
        return system_update_manager.check(refresh_ready=True)

    def download(self, target: SystemUpdateTarget = "application") -> SystemUpdateStatus:
        """
        启动指定升级类型的后台下载。
        """
        return system_update_manager.start_download(target)

    def prepare_install(self, target: SystemUpdateTarget = "application") -> tuple[bool, str]:
        """
        确认指定升级类型的安装准备。
        """
        return system_update_manager.request_install(target)

    def cancel_install(self, message: str) -> None:
        """
        撤销失败的安装请求。
        """
        system_update_manager.cancel_install(message)


class _LlmCapabilityAdapter(LlmCapabilityPort):
    """
    适配 Agent 目录中的服务端工具能力注册表。
    """

    def validate(self, env: dict[str, Any], settings: RuntimeSettingsService) -> str | None:
        """
        拒绝所选模型不支持的强制内建联网搜索。
        """
        from app.agent.llm.tools import ServerToolRegistry, ServerToolUnavailableError

        mode = ServerToolRegistry.normalize_web_search_mode(
            env.get("LLM_WEB_SEARCH_MODE", settings.get("LLM_WEB_SEARCH_MODE", "local"))
        )
        if mode != "builtin":
            return None
        provider = str(env.get("LLM_PROVIDER", settings.get("LLM_PROVIDER", "")) or "").strip()
        model = str(env.get("LLM_MODEL", settings.get("LLM_MODEL", "")) or "").strip()
        base_url = env.get("LLM_BASE_URL", settings.get("LLM_BASE_URL"))
        if ServerToolRegistry.get_capability(
            provider=provider,
            model=model,
            base_url=str(base_url or "").strip() or None,
            tool_id="web_search",
        ):
            return None
        return str(ServerToolUnavailableError(provider=provider, model=model, tool_id="web_search"))


def compose_system_service(
    *,
    settings: RuntimeSettingsService,
    system_config: SystemConfigService,
    rule_group_mutation: Callable[[], Any],
) -> SystemService:
    """
    构造 System API 应用服务并注入全部具体外部能力。
    """
    github_client = GithubAuthClient(settings)
    github_auth = GithubAuthService(
        settings=settings,
        system_config=system_config,
        transport=github_client,
        client_id=GITHUB_DEVICE_CLIENT_ID,
    )
    server_info = _ServerInfoAdapter(settings)
    community = CommunityMedalService(
        token_reader=github_auth.access_token,
        token_snapshot=lambda: str(settings.get("GITHUB_TOKEN") or "").strip(),
        local_enabled=lambda: bool(settings.get("COMMUNITY_MEDALS_ENABLE")),
        transport=github_client, enabled_reader=server_info.community_medals_enabled,
    )
    server_info.community = community
    return SystemService(
        settings=settings,
        system_config=system_config,
        logs=_FileLogAdapter(settings),
        market=_PluginMarketAdapter(settings),
        events=_ConfigurationEventAdapter(),
        server=server_info,
        releases=_ReleaseCatalogAdapter(settings),
        features=_RuntimeFeatureAdapter(),
        control=_SystemControlAdapter(),
        updates=_SystemUpdateAdapter(),
        llm=_LlmCapabilityAdapter(),
        plugin_mutation=plugin_system_config_mutation,
        rule_group_mutation=rule_group_mutation,
        github_auth=github_auth,
        github_community=community,
    )


def compose_notification_template_preview_service(
    *, subscriptions: SubscriptionQueryService, history: HistoryQueryService,
) -> NotificationTemplatePreviewService:
    """
    为管理预览注入记录查询、按身份识别媒体、插件通知类型目录和正式通知发送入口。

    :param subscriptions: 请求级订阅公开查询服务
    :param history: 请求级历史公开查询服务
    :return: 只有显式测试操作才能调用发送的模板应用服务
    """
    from app.adapters.external.telegram import TelegramTemplateFormat
    from app.application.messaging.template.preview import NotificationTemplatePreviewService
    from app.application.plugin.runtime import get_plugin_manager
    from app.chain.media import MediaChain
    from app.chain.tmdb import TmdbChain
    from app.schemas.types import MediaType

    async def recognize(meta: MetaVideo | MetaMusic) -> MediaInfo | MusicInfo | None:
        """
        使用正式媒体识别缓存，媒体源或插件不可用时允许编辑器继续使用记录摘要。

        :param meta: 当前选中记录的独立识别参数
        :return: 已分类的媒体详情，查询失败时返回 None
        """
        try:
            return await MediaChain().async_recognize_media(
                meta=meta, mtype=meta.type, media_source=meta.media_source, media_id=meta.media_id,
                episode_group=meta.episode_group, music_type=getattr(meta, "music_type", None), cache=True,
            )
        except (OSError, RuntimeError, ValueError):
            return None

    async def season_episodes(tmdb_id: int, season: int, episode_group: str | None) -> list[TmdbEpisode]:
        """
        按正式整理使用的季号及剧集组查询，来源不可用时保留历史季集信息。

        :param tmdb_id: 电视剧的 TMDB 标识
        :param season: 目标季，零表示特别篇
        :param episode_group: 自定义剧集组
        :return: 当季剧集详情，查询失败时为空列表
        """
        try:
            return await TmdbChain().async_tmdb_episodes(tmdbid=tmdb_id, season=season, episode_group=episode_group)
        except (OSError, RuntimeError, ValueError):
            return []

    async def season_detail(tmdb_id: int, season: int) -> dict[str, Any]:
        """
        按 TMDB 标识与季号读取当季详情字典，来源不可用时返回空字典。

        :param tmdb_id: 电视剧的 TMDB 标识
        :param season: 目标季，零表示特别篇
        :return: 当季详情字典，查询失败时为空字典
        """
        try:
            detail = await TmdbChain().async_tmdb_info(tmdbid=tmdb_id, mtype=MediaType.TV, season=season)
        except (OSError, RuntimeError, ValueError):
            return {}
        return detail if isinstance(detail, dict) else {}

    async def send(message: Message) -> None:
        """
        通过既有异步正式入口，沿用通知开关、接收范围和结果记录。

        :param message: 已完整渲染的当前草稿，不传入预览记录身份或业务覆盖参数
        """
        await MediaChain().async_post_message(message)

    return NotificationTemplatePreviewService(
        subscriptions=subscriptions, history=history, recognize=recognize, season_episodes=season_episodes,
        season_detail=season_detail, send=send, formatter=TelegramTemplateFormat(),
        plugin_catalog=lambda: get_plugin_manager().get_plugin_notification_types(),
    )
