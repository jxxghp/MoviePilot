"""
提供系统运维、升级、资源代理及兼容设置路由入口。
"""

import asyncio
import json
import zipfile
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import datetime
from tempfile import TemporaryFile
from typing import Annotated, Any, BinaryIO, Literal, Optional
from urllib.parse import urlsplit

import anyio
from fastapi import Body, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from app.adapters.web.security.access import verify_apitoken, verify_resource_token, verify_token
from app.api.context import get_host_runtime
from app.api.dependencies.auth import (
    agent_access_allowed,
    get_current_active_superuser,
    get_current_active_superuser_async,
    get_current_active_user_async,
    require_web_operation,
    require_web_operation_async,
)
from app.api.dependencies.notification import get_notification_template_preview_service
from app.api.endpoints.identifier import router as system_identifiers_router
from app.api.endpoints.module import router as module_router
from app.api.endpoints.settings import (
    catalog_settings,
    describe_setting,
    get_setting,
    query_settings,
    set_setting,
    update_settings,
)
from app.api.endpoints.settings import router as system_settings_router
from app.api.principal import ApiPrincipal
from app.api.response import CompatibleCountParam, CompatiblePageParam, ResponseAPIRouter
from app.application.backup import DatabaseBackupInProgressError
from app.application.configuration import (
    get_configured_system_config,
    get_runtime_settings,
)
from app.application.database import get_database_governance
from app.application.image import ImageHelper
from app.application.mediaserver import get_mediaserver_configs
from app.application.messaging.image import verify_synologychat_image_url, verify_wechat_image_url
from app.application.messaging.message import MessageHelper
from app.application.messaging.template.preview import NotificationTemplatePreviewService
from app.application.network import get_configured_network_test_service
from app.application.rules import FilterDiagnostics, RuleHelper, capture_filter_diagnostics
from app.application.scheduling import get_scheduler
from app.application.security.image import normalize_image_domain, site_image_domains
from app.application.security.url import SecurityUtils
from app.application.settings.service import build_setting_revision
from app.application.site.query import get_configured_site_query_service

# 站点目录由外部资源加载，静态检查无法解析其动态导出。
from app.application.site.sites import SitesHelper  # pylint: disable=import-error,no-name-in-module
from app.application.system import LogFileData, LogNotFoundError
from app.chain.media import MediaChain
from app.chain.mediaserver import MediaServerChain
from app.chain.search.facade import SearchChain
from app.domain.context import TorrentInfo as _DomainTorrentInfo
from app.domain.metainfo import MetaInfo
from app.foundation.crypto import HashUtils
from app.foundation.environment import is_free_threaded_runtime, is_gil_enabled
from app.runtime.execution import run_in_threadpool_to_completion
from app.runtime.localization import LocaleHelper
from app.runtime.log import logger
from app.runtime.progress import AsyncProgressHelper
from app.runtime.stop import runtime_stop_state
from app.runtime.version import get_app_version, get_frontend_version
from app.schemas.common import JsonObject as _SchemaJsonObject
from app.schemas.common import JsonObjectList as _SchemaJsonObjectList
from app.schemas.common import TimeData as _SchemaTimeData
from app.schemas.common import ValueData as _SchemaValueData
from app.schemas.notification import NotificationTemplateKey as _SchemaNotificationTemplateKey
from app.schemas.notification import PluginNotificationTypes as _SchemaPluginNotificationTypes
from app.schemas.notification import TemplateContextDescription as _SchemaTemplateContextDescription
from app.schemas.notification import TemplateContextOptions as _SchemaTemplateContextOptions
from app.schemas.notification import TemplatePreviewRequest as _SchemaTemplatePreviewRequest
from app.schemas.notification import TemplatePreviewResponse as _SchemaTemplatePreviewResponse
from app.schemas.notification import TemplateTestRequest as _SchemaTemplateTestRequest
from app.schemas.notification import TemplateTestResponse as _SchemaTemplateTestResponse
from app.schemas.response import Response as _SchemaResponse
from app.schemas.system import DatabaseBackupArtifactData as _SchemaDatabaseBackupArtifactData
from app.schemas.system import DatabaseBackupVerificationData as _SchemaDatabaseBackupVerificationData
from app.schemas.system import NetTestTarget as _SchemaNetTestTarget
from app.schemas.system import PluginMarketSyncData as _SchemaPluginMarketSyncData
from app.schemas.system import PluginMarketSyncRequest as _SchemaPluginMarketSyncRequest
from app.schemas.system import RuleTestData as _SchemaRuleTestData
from app.schemas.system import RuleTestLevel as _SchemaRuleTestLevel
from app.schemas.system import SystemEnvironmentUpdateData as _SchemaSystemEnvironmentUpdateData
from app.schemas.system import SystemUpdateRequest as _SchemaSystemUpdateRequest
from app.schemas.system import SystemUpdateStatus as _SchemaSystemUpdateStatus
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.schemas.types import SystemConfigKey
from app.startup.composition.context import HostRuntime

router = ResponseAPIRouter()
router.routes.extend(system_identifiers_router.routes)
router.routes.extend(module_router.routes)

# 重导出设置处理函数，兼容既有端点路径的导入和测试。
__all__ = [
    "catalog_settings",
    "describe_setting",
    "get_setting",
    "query_settings",
    "set_setting",
    "update_settings",
]

_PUBLIC_SYSTEM_CONFIG_KEYS = {
    item.value: item
    for item in (
        SystemConfigKey.Directories,
        SystemConfigKey.Storages,
        SystemConfigKey.IndexerSites,
        SystemConfigKey.MusicIndexerSites,
        SystemConfigKey.EpisodeFormatRuleTable,
        SystemConfigKey.DefaultMovieSubscribeConfig,
        SystemConfigKey.DefaultTvSubscribeConfig,
        SystemConfigKey.DefaultMusicSubscribeConfig,
        SystemConfigKey.FollowSubscribers,
    )
}
_PUBLIC_SETTINGS_KEYS = {"PLUGIN_MARKET"}


def _project_public_storages(value: Any) -> list[dict[str, Any]]:
    """
    存储配置只公开实例身份、名称和类型，与 /storage/options 一致，不返回连接配置。
    """
    if not isinstance(value, list):
        return []
    from app.application.storage import normalize_storage_configurations

    return [
        {"id": item["id"], "name": item.get("name") or item["type"], "type": item["type"]}
        for item in normalize_storage_configurations(value) or []
        if isinstance(item, dict) and item.get("type")
    ]


async def _get_image_proxy_allowed_domains() -> set[str]:
    """
    合并站点快照与当前图片代理配置，仍逐请求执行 DNS 安全校验。
    """
    runtime_settings = get_runtime_settings()
    allowed_domains = set(runtime_settings.get("SECURITY_IMAGE_DOMAINS", []))
    allowed_domains.update(await site_image_domains.get(get_configured_site_query_service()))
    image_keys = [
        "TMDB_IMAGE_DOMAIN", "MUSIC_COVER_PROXY",
        "FANART_IMAGE_DOMAIN",
        "WALLPAPER_IMAGE_URL", "CUSTOMIZE_WALLPAPER_API_URL",
    ]
    if runtime_settings.get("BANGUMI_PROXY_ENABLE"):
        image_keys.append("BANGUMI_IMAGE_DOMAIN")
    for key in image_keys:
        domain = normalize_image_domain(runtime_settings.get(key))
        if domain:
            allowed_domains.add(domain)
    return allowed_domains


def _get_image_proxy_trusted_hosts() -> set[str]:
    """
    返回已启用媒体服务器的主机（host / play_host），图片代理可直接信任。
    """
    trusted_hosts: set[str] = set()
    try:
        for conf in get_mediaserver_configs():
            for key in ("host", "play_host"):
                host = str((conf.config or {}).get(key) or "").strip()
                if not host:
                    continue
                parsed = urlsplit(host if "://" in host else f"https://{host}")
                if parsed.scheme in {"http", "https"} and parsed.netloc:
                    trusted_hosts.add(parsed.netloc.lower())
    # 配置异常时继续执行图片代理的兼容回退，不阻断请求。
    except Exception as err:  # noqa: BLE001 - 配置不可用时不影响图片代理
        logger.debug(f"读取媒体服务器配置失败，图片代理不信任任何媒体服务器主机：{err}")
        return set()
    return trusted_hosts


def _database_backup_artifact_data(artifact: Any) -> _SchemaDatabaseBackupArtifactData:
    """
    将内部备份制品映射为不含宿主路径的 Web DTO。
    """
    return _SchemaDatabaseBackupArtifactData(
        name=artifact.name,
        db_type=artifact.db_type,
        created_at=artifact.created_at,
        size=artifact.size,
    )


def _verify_log_resource_superuser(
    token_payload: _SchemaTokenPayload = Depends(verify_resource_token),
) -> _SchemaTokenPayload:
    """
    校验日志资源访问权限。

    日志接口通过浏览器新窗口和 EventSource 访问，不能依赖普通 API 请求头；
    因此这里复用资源 Cookie 完成身份识别，再额外要求管理员身份，避免普通
    登录用户读取可能包含敏感信息的日志。
    """
    if not token_payload.super_user:
        raise HTTPException(status_code=403, detail="用户权限不足")
    return token_payload


async def _build_log_zip_response(
    name: str,
    runtime: HostRuntime,
    allow_empty: bool = False,
) -> StreamingResponse:
    """
    读取受限日志条目并生成兼容 ZIP 响应。
    """
    try:
        entries = await runtime.system.collect_logs(name)
    except LogNotFoundError as error:
        if not allow_empty:
            raise HTTPException(status_code=404, detail="Not Found") from error
        entries = [LogFileData(name="README.txt", content="暂无执行日志，下一次搜索或 RSS 匹配后开始记录。".encode("utf-8"))]
    zip_data, zip_stem = await anyio.to_thread.run_sync(
        _build_log_zip_data, name, entries, anyio.from_thread.check_cancelled
    )
    headers = {"Content-Disposition": f'attachment; filename="{zip_stem}.zip"', "Cache-Control": "no-store"}

    def chunks() -> Iterator[bytes]:
        """
        每次只读一个固定大小的块，退出或中断后回收匿名 ZIP。
        """
        with zip_data:
            yield from iter(lambda: zip_data.read(65536), b"")

    return StreamingResponse(chunks(), media_type="application/zip", headers=headers,
                             background=BackgroundTask(zip_data.close))


def _build_log_zip_data(
    name: str,
    entries: list[LogFileData],
    check_cancelled: Callable[[], None] = lambda: None,
) -> tuple[BinaryIO, str]:
    """
    逐成员流式写入匿名临时 ZIP，压缩失败时关闭并自动清理。
    """
    filename_time = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_name = (name or "logs").strip().lower().replace("/", "-") or "logs"
    zip_stem = f"{safe_name}-logs-{filename_time}"
    zip_buffer = TemporaryFile()
    try:
        with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
            for entry in entries:
                with archive.open(f"{zip_stem}/{entry.name}", "w", force_zip64=True) as member:
                    for block in entry.chunks() if entry.chunks else (entry.content,):
                        check_cancelled()
                        member.write(block)
        zip_buffer.seek(0)
        return zip_buffer, zip_stem
    except BaseException:
        zip_buffer.close()
        raise


async def fetch_image(
    url: str,
    proxy: Optional[bool] = None,
    use_cache: bool = False,
    if_none_match: Optional[str] = None,
    cookies: Optional[str | dict[str, str]] = None,
    allowed_domains: Optional[set[str]] = None,
    max_width: Optional[int] = None,
    quality: Optional[int] = None,
) -> Optional[Response]:
    """
    校验原始图片目标后获取图片，支持 HTTP 缓存、磁盘缓存与上游媒体服务器缩略。

    :param max_width: 媒体服务器图片的最大宽度，单位为像素；不传时保留原图语义
    :param quality: 上游编码质量，0 至 100；不传时沿用原图参数
    """
    if not url:
        return None

    if allowed_domains is None:
        allowed_domains = await _get_image_proxy_allowed_domains()

    fetch_url = SecurityUtils.strip_url_signature(url)
    private_ranges = get_runtime_settings().get("IMAGE_PROXY_ALLOWED_PRIVATE_RANGES", [])
    trusted_hosts = _get_image_proxy_trusted_hosts()
    # 验证URL安全性
    if not await SecurityUtils.is_safe_image_url_async(
        url,
        allowed_domains,
        allowed_private_ranges=private_ranges,
        trusted_hosts=trusted_hosts,
    ):
        return None

    async def validate_redirect(target: str) -> bool:
        """
        逐跳重新验证目标，不把原图片的签名或主机信任扩散给跳转地址。
        """
        return await SecurityUtils.is_safe_image_redirect_url_async(
            target,
            allowed_domains,
            allowed_private_ranges=private_ranges,
            trusted_hosts=trusted_hosts,
        )

    image_result = await ImageHelper().async_fetch_image_with_mime_type(
        url=(ImageHelper.thumbnail_url(fetch_url, max_width, quality)
             if max_width is not None or quality is not None else fetch_url),
        proxy=proxy,
        use_cache=use_cache,
        cookies=cookies,
        redirect_validator=validate_redirect,
    )

    if image_result:
        content, media_type = image_result

        # 检查 If-None-Match
        etag = HashUtils.md5(content)
        headers = {
            "ETag": etag,
            "Cache-Control": f"private, max-age={86400 * 7}",
            "Vary": "Cookie, Authorization",
        }
        headers["Content-Type"] = media_type
        headers["X-Content-Type-Options"] = "nosniff"
        if if_none_match == etag:
            return Response(status_code=304, headers=headers)
        # 返回缓存图片
        return Response(
            content=content,
            media_type=media_type,
            headers=headers,
        )
    return None


@router.get(
    "/img/{proxy}",
    summary="图片代理",
    response_model=None,
    response_class=Response,
    responses={
        200: {
            "description": "代理图片内容",
            "content": {
                "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}},
                "image/webp": {"schema": {"type": "string", "format": "binary"}},
            },
        },
        304: {"description": "图片缓存未修改"},
    },
)
async def proxy_img(
    imgurl: str,
    proxy: bool = False,
    cache: bool = False,
    use_cookies: bool = False,
    if_none_match: Annotated[str | None, Header()] = None,
    _: _SchemaTokenPayload = Depends(verify_resource_token),
    max_width: Annotated[
        Optional[int], Query(alias="maxWidth", ge=1, le=2048, description="媒体服务器图片最大宽度，单位为像素")
    ] = None,
    quality: Annotated[
        Optional[int], Query(ge=0, le=100, description="媒体服务器图片编码质量")
    ] = None,
) -> Optional[Response]:
    """
    代理图片并保留资源鉴权，可显式请求媒体服务器的缩略版本。
    """
    allowed_domains = await _get_image_proxy_allowed_domains()
    cookies = MediaServerChain().get_image_cookies(server=None, image_url=imgurl) if use_cookies else None
    return await fetch_image(
        url=imgurl,
        proxy=proxy,
        use_cache=cache,
        cookies=cookies,
        if_none_match=if_none_match,
        allowed_domains=allowed_domains,
        max_width=max_width,
        quality=quality,
    )


@router.get(
    "/cache/image",
    summary="图片缓存",
    response_model=None,
    response_class=Response,
    responses={
        200: {
            "description": "缓存图片内容",
            "content": {
                "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}},
                "image/webp": {"schema": {"type": "string", "format": "binary"}},
            },
        },
        304: {"description": "图片缓存未修改"},
    },
)
async def cache_img(
    url: str,
    if_none_match: Annotated[str | None, Header()] = None,
    _: _SchemaTokenPayload = Depends(verify_resource_token),
) -> Optional[Response]:
    """
    本地缓存图片文件，支持 HTTP 缓存，如果启用全局图片缓存，则使用磁盘缓存
    """
    # 如果没有启用全局图片缓存，则不使用磁盘缓存
    return await fetch_image(
        url=url,
        use_cache=bool(get_runtime_settings().get("GLOBAL_IMAGE_CACHE")),
        if_none_match=if_none_match,
    )


@router.get(
    "/notification-image",
    summary="通知图片代理",
    response_model=None,
    response_class=Response,
    responses={
        200: {
            "description": "通知图片内容",
            "content": {
                "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}},
                "image/webp": {"schema": {"type": "string", "format": "binary"}},
            },
        },
        304: {"description": "图片缓存未修改"},
    },
)
async def notification_image(
    url: str,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """
    返回带企业微信通知签名的外部图片。

    企业微信取图请求不携带用户 Cookie，因此只接受绑定原图和用途的签名地址，
    再复用统一图片代理的域名、DNS 和图片内容校验。
    """
    source_url = verify_wechat_image_url(url)
    if not source_url:
        raise HTTPException(status_code=404, detail="Not Found")

    response = await fetch_image(
        url=source_url,
        use_cache=bool(get_runtime_settings().get("GLOBAL_IMAGE_CACHE")),
        if_none_match=if_none_match,
    )
    if response is None:
        raise HTTPException(status_code=502, detail="Failed to fetch the image")
    return response


@router.get(
    "/img/{proxy}/{token}",
    summary="通知图片中转",
    response_model=None,
    response_class=Response,
    responses={
        200: {
            "description": "代理图片内容",
            "content": {
                "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}},
                "image/webp": {"schema": {"type": "string", "format": "binary"}},
            },
        },
        304: {"description": "图片缓存未修改"},
    },
)
async def proxy_notification_img(
    proxy: bool,
    token: str,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Optional[Response]:
    """
    按限时凭证代理通知渠道使用的图片。

    群晖 Chat 只接受路径以图片扩展名结尾、查询串不含百分号编码的 file_url，
    因此路径里只放发送端登记过的随机标识。凭证带过期时间并可撤销，回源继续
    走统一图片代理的域名、DNS 与图片内容校验。
    """
    image_id = token[:-4] if token.lower().endswith(".jpg") else token
    source_url = verify_synologychat_image_url(image_id)
    if not source_url:
        raise HTTPException(status_code=404, detail="Not Found")
    response = await fetch_image(
        url=source_url,
        proxy=proxy,
        use_cache=bool(get_runtime_settings().get("GLOBAL_IMAGE_CACHE")),
        if_none_match=if_none_match,
    )
    if response is None:
        raise HTTPException(status_code=502, detail="Failed to fetch the image")
    return response


@router.get(
    "/global",
    summary="查询非敏感系统设置",
    response_model=_SchemaResponse[_SchemaJsonObject],
)
def get_global_setting(token: str) -> _SchemaResponse[dict[str, Any]]:
    """
    查询非敏感系统设置（默认鉴权）
    仅包含登录前UI初始化必需的字段
    """
    if token != "moviepilot":
        raise HTTPException(status_code=403, detail="Forbidden")

    # 白名单模式，仅包含登录前UI初始化必需的字段
    runtime_settings = get_runtime_settings()
    info = runtime_settings.snapshot(
        include={
            "BANGUMI_PROXY_ENABLE",
            "BANGUMI_IMAGE_DOMAIN",
            "FANART_IMAGE_DOMAIN",
            "TMDB_IMAGE_DOMAIN",
            "GLOBAL_IMAGE_CACHE",
            "WALLPAPER_ROTATION_INTERVAL",
        }
    )
    # 追加版本信息（用于版本检查）
    info.update(
        {
            "FRONTEND_VERSION": get_frontend_version(),
            "BACKEND_VERSION": get_app_version(),
        }
    )
    # 仅在后端开发模式下返回该标记，避免生产环境暴露无意义运行态信息
    if runtime_settings.get("DEV"):
        info.update({"BACKEND_DEV": True})
    return _SchemaResponse(success=True, data=info)


@router.get(
    "/global/user",
    summary="查询用户相关系统设置",
    response_model=_SchemaResponse[_SchemaJsonObject],
)
async def get_user_global_setting(
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> _SchemaResponse[dict[str, Any]]:
    """
    查询用户相关系统设置（登录后获取）
    包含业务功能相关的配置和用户权限信息
    """
    # 业务功能相关的配置字段
    runtime_settings = get_runtime_settings()
    info = runtime_settings.snapshot(
        include={
            "AI_AGENT_ENABLE",
            "AI_AGENT_HIDE_ENTRY",
            "APP_AGENT_ENABLE",
            "AI_AGENT_PET",
            "BANGUMI_PROXY_ENABLE",
            "BANGUMI_IMAGE_DOMAIN",
            "FANART_IMAGE_DOMAIN",
            "LLM_SUPPORT_AUDIO_INPUT",
            "LLM_SUPPORT_AUDIO_OUTPUT",
            "RECOGNIZE_SOURCE",
            "SEARCH_SOURCE",
            "APP_RESOURCE_SEARCH_ENABLE",
            "TMDB_LOCALE",
            "MUSIC_CUE_ENABLE",
            "MUSIC_ENABLE",
            "AI_RECOMMEND_ENABLED",
        }
    )
    agent_enabled = bool(runtime_settings.get("AI_AGENT_ENABLE"))
    if agent_enabled and not agent_access_allowed(current_user):
        agent_enabled = False
    info["AI_AGENT_ENABLE"] = agent_enabled
    # 智能助手不可用时，智能推荐及语音能力强制返回False
    if not agent_enabled:
        info["AI_RECOMMEND_ENABLED"] = False
        info["LLM_SUPPORT_AUDIO_INPUT"] = False
        info["LLM_SUPPORT_AUDIO_OUTPUT"] = False

    # 追加用户唯一ID和订阅分享管理权限
    info.update(
        {
            "PYTHON_FREE_THREADED": is_free_threaded_runtime(),
            "PYTHON_GIL_ENABLED": is_gil_enabled(),
        }
    )
    info.update(await runtime.system.user_global())
    return _SchemaResponse(success=True, data=info)


@router.get("/database/backups", summary="查询受管数据库备份", response_model=list[_SchemaDatabaseBackupArtifactData])
async def list_database_backups(
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> list[_SchemaDatabaseBackupArtifactData]:
    """
    列出当前备份目录中的正式制品，不触发内容校验。
    """
    try:
        artifacts = await run_in_threadpool_to_completion(get_database_governance().list_backups)
    except Exception as error:
        logger.exception("读取数据库备份列表失败")
        raise HTTPException(status_code=500, detail="读取数据库备份列表失败，请查看日志") from error
    return [_database_backup_artifact_data(artifact) for artifact in artifacts]


@router.post(
    "/database/backups",
    summary="立即创建数据库备份",
    response_model=_SchemaDatabaseBackupArtifactData,
)
async def create_database_backup(
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
) -> _SchemaDatabaseBackupArtifactData:
    """
    创建、校验并原子发布当前活动数据库的一致快照。
    """
    try:
        artifact = await run_in_threadpool_to_completion(get_database_governance().create_backup)
    except DatabaseBackupInProgressError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as error:
        logger.exception("创建数据库备份失败")
        raise HTTPException(status_code=500, detail="创建数据库备份失败，请查看日志") from error
    return _database_backup_artifact_data(artifact)


@router.post(
    "/database/backups/{name}/verify",
    summary="校验受管数据库备份",
    response_model=_SchemaDatabaseBackupVerificationData,
)
async def verify_database_backup(
    name: str,
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
) -> _SchemaDatabaseBackupVerificationData:
    """
    校验一个受管制品，响应不包含宿主路径或适配器错误明细。
    """
    try:
        verification = await run_in_threadpool_to_completion(
            get_database_governance().verify_backup,
            name,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail="数据库备份文件名无效") from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="数据库备份不存在") from error
    except Exception as error:
        logger.exception("校验数据库备份失败：%s", name)
        raise HTTPException(status_code=500, detail="校验数据库备份失败，请查看日志") from error
    return _SchemaDatabaseBackupVerificationData(
        valid=verification.valid,
        method=verification.method,
    )


@router.delete(
    "/database/backups/{name}",
    summary="删除受管数据库备份",
    response_model=_SchemaResponse[None],
)
async def delete_database_backup(
    name: str,
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
) -> _SchemaResponse[None]:
    """
    删除一个受管制品，只接受备份目录内的合法文件名。
    """
    try:
        await run_in_threadpool_to_completion(
            get_database_governance().delete_backup,
            name,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail="数据库备份文件名无效") from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="数据库备份不存在") from error
    except Exception as error:
        logger.exception("删除数据库备份失败：%s", name)
        raise HTTPException(status_code=500, detail="删除数据库备份失败，请查看日志") from error
    return _SchemaResponse(success=True)


@router.get(
    "/env",
    summary="查询系统配置",
    response_model=_SchemaResponse[_SchemaJsonObject],
)
async def get_env_setting(
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> _SchemaResponse[dict[str, Any]]:
    """
    查询系统环境变量，包括当前版本号（仅管理员）
    """
    info = get_runtime_settings().snapshot(
        exclude={"SECRET_KEY", "RESOURCE_SECRET_KEY", "VAPID_PRIVATE_KEY"}
    )
    # GitHub Token 只通过专用授权状态接口返回脱敏摘要，不能随系统设置快照进入浏览器。
    if "GITHUB_TOKEN" in info:
        info["GITHUB_TOKEN"] = None
    info.update(
        {
            "VERSION": get_app_version(),
            "AUTH_VERSION": SitesHelper().auth_version,
            "INDEXER_VERSION": SitesHelper().indexer_version,
            "FRONTEND_VERSION": get_frontend_version(),
            "PYTHON_FREE_THREADED": is_free_threaded_runtime(),
            "PYTHON_GIL_ENABLED": is_gil_enabled(),
        }
    )
    info.update(runtime.system.runtime_features())
    return _SchemaResponse(success=True, data=info)


@router.get(
    "/usage/statistic",
    summary="查询安装版本统计报表",
    response_model=_SchemaResponse[_SchemaJsonObject],
)
async def usage_statistic(
    _: ApiPrincipal = Depends(require_web_operation_async("system.usage.statistics")),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> _SchemaResponse[dict[str, Any]]:
    """
    查询安装版本统计报表
    """
    return _SchemaResponse(success=True, data=await runtime.system.usage())


@router.get("/ping", summary="服务存活检测", response_model=_SchemaResponse[None])
async def ping(_: ApiPrincipal = Depends(get_current_active_user_async)) -> _SchemaResponse[None]:
    """
    检测服务是否可用
    """
    return _SchemaResponse(success=True)


@router.post(
    "/env",
    summary="更新系统配置",
    response_model=_SchemaResponse[_SchemaSystemEnvironmentUpdateData],
)
async def set_env_setting(
    env: dict[str, Any],
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> _SchemaResponse[_SchemaSystemEnvironmentUpdateData]:
    """
    更新系统环境变量（仅管理员）
    """
    result = await runtime.system.update_environment(env)
    return _SchemaResponse(
        success=result.success,
        message=result.message or "",
        data=result.data,
    )


@router.get(
    "/progress/{process_type}",
    summary="实时进度",
    response_model=None,
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "处理进度 SSE 事件流",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
)
async def get_progress(
    request: Request,
    process_type: str,
    _: _SchemaTokenPayload = Depends(verify_resource_token),
) -> StreamingResponse:
    """
    实时获取处理进度，返回格式为SSE
    """
    progress = AsyncProgressHelper(process_type)
    locale = LocaleHelper.get_current_locale()

    async def event_generator() -> AsyncIterator[str]:
        """
        定期输出当前处理进度，在断开或系统停止时退出。
        """
        try:
            while not runtime_stop_state.is_system_stopped:
                if await request.is_disconnected():
                    break
                detail = await progress.get(locale=locale)
                yield f"data: {json.dumps(detail)}\n\n"
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            return

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.get(
    "/setting/public/{key}",
    summary="查询公开系统设置",
    response_model=_SchemaResponse[_SchemaValueData],
)
async def get_public_setting(key: str, _: ApiPrincipal = Depends(get_current_active_user_async)) -> _SchemaResponse[dict[str, Any]]:
    """
    查询普通用户可读取的非敏感系统设置，存储配置只返回名称和类型
    """
    if key in _PUBLIC_SETTINGS_KEYS:
        return _SchemaResponse(
            success=True,
            data={"value": get_runtime_settings().get(key)},
        )
    if key not in _PUBLIC_SYSTEM_CONFIG_KEYS:
        raise HTTPException(status_code=404, detail="配置项不存在")
    config_key = _PUBLIC_SYSTEM_CONFIG_KEYS[key]
    value = get_configured_system_config().get(config_key)
    if config_key is SystemConfigKey.Storages:
        value = _project_public_storages(value)
    return _SchemaResponse(success=True, data={"value": value})


@router.post(
    "/setting/PLUGIN_MARKET/sync-wiki",
    summary="从Wiki同步插件市场仓库",
    response_model=_SchemaResponse[_SchemaPluginMarketSyncData],
)
async def sync_plugin_market_from_wiki(
    request: Optional[_SchemaPluginMarketSyncRequest] = Body(default=None),
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> _SchemaResponse[_SchemaPluginMarketSyncData]:
    """
    从 Wiki 插件文档同步插件市场仓库地址。
    """
    result = await runtime.system.sync_plugin_market(request.wiki_url if request else None)
    return _SchemaResponse(
        success=result.success,
        message=result.message or "",
        data=result.data,
    )


@router.get(
    "/message",
    summary="实时消息",
    response_model=None,
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "系统消息 SSE 事件流",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
)
async def get_message(
    request: Request,
    role: Optional[str] = "system",
    _: _SchemaTokenPayload = Depends(verify_resource_token),
) -> StreamingResponse:
    """
    实时获取系统消息，返回格式为SSE
    """
    message = MessageHelper()

    async def event_generator() -> AsyncIterator[str]:
        """
        输出积压消息和空闲心跳，在断开或系统停止时退出。
        """
        try:
            while not runtime_stop_state.is_system_stopped:
                if await request.is_disconnected():
                    break
                # 一次推送全部积压消息，避免页面重新打开后按 3 秒一条逐条补弹
                details = message.drain(role or "system")
                if details:
                    for detail in details:
                        yield f"data: {detail}\n\n"
                else:
                    # 空消息作为心跳，维持连接并定期检测客户端是否断开
                    yield "data: \n\n"
                await asyncio.sleep(3)
        except asyncio.CancelledError:
            return

    return StreamingResponse(event_generator(), media_type="text/event-stream")


async def _get_logging_impl(
    request: Request,
    length: Optional[int] = 50,
    logfile: Optional[str] = "moviepilot.log",
    _: _SchemaTokenPayload = Depends(_verify_log_resource_superuser),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> Response | StreamingResponse:
    """
    把应用服务提供的日志数据映射为文本或 SSE 响应。
    """
    resolved_logfile = logfile or "moviepilot.log"
    if length == -1:
        try:
            return Response(
                content=await runtime.system.read_log(resolved_logfile),
                media_type="text/plain",
            )
        except LogNotFoundError as error:
            raise HTTPException(status_code=404, detail="Not Found") from error
        except Exception as error:
            return Response(content=f"读取日志文件失败: {error}", media_type="text/plain")
    try:
        source = await runtime.system.follow_log(resolved_logfile, length or 50, request.is_disconnected)
    except LogNotFoundError as error:
        raise HTTPException(status_code=404, detail="Not Found") from error

    async def event_generator() -> AsyncIterator[str]:
        """
        原始日志行编码为 data 消息，空字符串心跳编码为不触发消息事件的 SSE 注释。
        """
        try:
            async for line in source:
                yield f"data: {line}\n\n" if line else ": keepalive\n\n"
        except asyncio.CancelledError:
            return
        except Exception as error:
            logger.error("日志读取异常: %s", error)
            yield f"data: 日志读取异常: {error}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get(
    "/logging",
    summary="实时日志",
    response_model=None,
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "实时日志流或完整日志文本",
            "content": {
                "text/event-stream": {"schema": {"type": "string"}},
                "text/plain": {"schema": {"type": "string"}},
            },
        }
    },
)
async def get_logging(
    request: Request,
    length: Optional[int] = 50,
    logfile: Optional[str] = "moviepilot.log",
    _: _SchemaTokenPayload = Depends(_verify_log_resource_superuser),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> Response | StreamingResponse:
    """
    实时日志的兼容公开入口。
    """
    return await _get_logging_impl(request, length, logfile, _, runtime)


@router.get(
    "/logging/download/{name}",
    summary="下载日志",
    response_model=None,
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "日志 ZIP 文件",
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def download_logging(
    name: str,
    _: _SchemaTokenPayload = Depends(_verify_log_resource_superuser),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> StreamingResponse:
    """
    按日志标识下载主程序或插件滚动日志，返回 zip 文件。
    """
    return await _build_log_zip_response(name, runtime)


@router.get(
    "/versions",
    summary="查询Github所有Release版本",
    response_model=_SchemaResponse[_SchemaJsonObjectList],
)
async def latest_version(
    _: _SchemaTokenPayload = Depends(verify_token),
    runtime: HostRuntime = Depends(get_host_runtime),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[list[dict[str, Any]]]:
    """
    查询Github所有Release版本
    """
    releases = await runtime.system.releases()
    if releases:
        return _SchemaResponse(success=True, data=releases)
    return _SchemaResponse(success=False, message="获取 Release 列表失败，请稍后重试")


def _rule_test_levels(rule_string: str, diagnostics: FilterDiagnostics) -> list[_SchemaRuleTestLevel]:
    """
    将单条测试资源的实际检查顺序转换为本地化响应，跳过的档位只展示表达式。

    :param rule_string: 本次测试使用的规则组快照中的原始表达式
    :param diagnostics: 已成功执行的单资源、单组过滤记录
    :return: 实际检查和跳过的各档，旧版引擎没有逐档记录时返回空列表
    """
    expressions = [part.strip() for part in rule_string.split(">") if part.strip()]
    if not diagnostics.groups:
        reason = LocaleHelper.translate_text("媒体类型或分类不适用")
        return [
            _SchemaRuleTestLevel(priority=index, expression=expression, status="skipped", reason=reason)
            for index, expression in enumerate(expressions, 1)
        ]

    separator = ", " if LocaleHelper.get_current_locale() == "en-US" else "，"
    levels = []
    for _, _, priority, matched, checks in diagnostics.levels:
        # 同一条件可在表达式中出现多次，页面按首次执行顺序展示一次。
        reasons = dict(checks)
        levels.append(_SchemaRuleTestLevel(
            priority=priority,
            expression=expressions[priority - 1],
            status="matched" if matched else "failed",
            reason=separator.join(f"{name} {LocaleHelper.translate_text(reason)}" for name, reason in reasons.items()),
            rule_ids=list(reasons),
        ))
        if matched:
            reason = f"P{priority} {LocaleHelper.translate_text('已命中')}"
            levels.extend(
                _SchemaRuleTestLevel(priority=index, expression=expression, status="skipped", reason=reason)
                for index, expression in enumerate(expressions[priority:], priority + 1)
            )
    return levels


@router.get(
    "/ruletest",
    summary="过滤规则测试",
    response_model=_SchemaResponse[_SchemaRuleTestData],
)
def ruletest(
    title: str,
    rulegroup_name: str,
    subtitle: Optional[str] = None,
    _: _SchemaTokenPayload = Depends(require_web_operation("filter.test")),
    trace: Annotated[bool, Query(description="返回已保存规则组每一档的实际求值结果和跳过原因")] = False,
) -> _SchemaResponse[dict[str, Any]]:
    """
    根据资源标题识别媒体并测试指定规则组。

    :param trace: 开启逐档解释时，全部未命中或规则组不适用也是有效测试结果
    :return: 识别与过滤结果；规则组不存在、媒体识别或过滤执行失败时返回失败说明
    """
    metainfo = MetaInfo(title=title, subtitle=subtitle)
    torrent = _DomainTorrentInfo(
        title=title,
        description=subtitle or "",
    )
    # 查询规则组详情
    rulegroup = RuleHelper().get_rule_group(rulegroup_name)
    result_data: dict[str, object] = {
        "title": title,
        "subtitle": subtitle,
        "rulegroup_name": rulegroup_name,
        "rulegroup": rulegroup.model_dump() if rulegroup else None,
        "meta_info": metainfo.to_dict(),
        "media_info": None,
        "torrent_info": torrent.to_dict(),
        "priority": None,
        "matched": False,
    }
    if not rulegroup:
        return _SchemaResponse(
            success=False,
            message=f"过滤规则组 {rulegroup_name} 不存在！",
            data=result_data,
        )

    # 根据标题查询媒体信息
    media_info = MediaChain().recognize_by_meta(
        metainfo,
        obtain_images=False,
    )
    result_data["media_info"] = media_info.to_dict() if media_info else None
    if not media_info:
        return _SchemaResponse(
            success=False,
            message="未识别到媒体信息！",
            data=result_data,
        )

    group_names = [rulegroup_name]
    torrents = [torrent]
    with RuleHelper.use_rule_group_snapshot(rulegroup), capture_filter_diagnostics(enabled=trace) as diagnostics:
        result = SearchChain().filter_torrents(
            rule_groups=group_names,
            torrent_list=torrents,
            mediainfo=media_info,
        )
    if not result and diagnostics is not None and not diagnostics.completed:
        return _SchemaResponse(success=False, message="规则测试执行失败！", data=result_data)
    if not result and not trace:
        return _SchemaResponse(success=False, message="不符合过滤规则！", data=result_data)

    selected = result[0] if result else None
    # 插件可原地增删组或资源，只有原单组、单资源的执行明细能直接解释本次测试。
    original_input = group_names == [rulegroup_name] and len(torrents) == 1 and torrents[0] is torrent
    host_match = False
    if diagnostics is not None and diagnostics.completed and original_input:
        # 不适用的规则组会原样放行，逐档测试中应标记为全部跳过。
        skipped = not diagnostics.groups or not rulegroup.rule_string
        if selected is torrent and skipped and not selected.pri_order:
            selected = None
        # 插件可返回独立候选，也可保留宿主拒绝的原种子，避免把宿主失败明细附到插件结果上。
        host_match = selected is torrent and bool(diagnostics.has_candidates) and not skipped
        if selected is None or host_match:
            result_data["levels"] = _rule_test_levels(rulegroup.rule_string or "", diagnostics)
    if selected is not None:
        result_data.update(matched=True, torrent_info=selected.to_dict())
        # 插件独立选中的资源可能没有设置优先级，默认值 0 只有宿主实际命中时才能解释成 P101。
        if not trace or selected.pri_order or host_match:
            result_data["priority"] = 101 - selected.pri_order
    return _SchemaResponse(success=True, data=result_data)


@router.get(
    "/nettest/targets",
    summary="获取网络测试目标",
    response_model=_SchemaResponse[list[_SchemaNetTestTarget]],
)
async def nettest_targets(
    _: ApiPrincipal = Depends(get_current_active_superuser_async), page: CompatiblePageParam = None, count: CompatibleCountParam = None
) -> _SchemaResponse[list[dict[str, Any]]]:
    """
    获取网络测试目标。

    这里只返回前端渲染所需的最小信息；展示地址只包含来源主机，隐藏请求路径、
    查询参数和凭据，内容校验规则与跳转白名单也不会暴露给客户端。
    """
    targets = get_configured_network_test_service().list_targets()
    return _SchemaResponse(
        success=True,
        data=[
            {
                "id": item.id,
                "name": item.name,
                "address": item.address,
                "icon": item.icon,
            }
            for item in targets
        ],
    )


@router.get(
    "/nettest",
    summary="测试网络连通性",
    response_model=_SchemaResponse[_SchemaTimeData],
)
async def nettest(
    target_id: Optional[str] = None,
    url: Optional[str] = None,
    include: Optional[str] = None,
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
) -> _SchemaResponse[dict[str, Any]]:
    """
    测试内置目标的网络连通性。

    `target_id` 是当前前端使用的正式入口。`url/proxy/include` 仅作兼容保留，
    其中 `include` 不再参与客户端可控的内容匹配，具体校验由服务端规则决定。
    """
    result = await get_configured_network_test_service().execute(
        target_id=target_id,
        url=url,
        include=include,
    )
    data = {"time": result.elapsed_ms} if result.elapsed_ms is not None else None
    return _SchemaResponse(
        success=result.success,
        message=result.message or "",
        data=data if data is not None else None,
    )


@router.get("/restart", summary="重启系统", response_model=_SchemaResponse[None])
def restart_system(
    _: ApiPrincipal = Depends(get_current_active_superuser),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> _SchemaResponse[None]:
    """
    重启系统（仅管理员）
    """
    result = runtime.system.restart()
    return _SchemaResponse(success=result.success, message=result.message or "")


@router.post("/upgrade", summary="Dev 更新并重启系统", response_model=_SchemaResponse[None])
def upgrade_system(
    mode: Annotated[str | None, Body()] = None,
    _: ApiPrincipal = Depends(get_current_active_superuser),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> _SchemaResponse[None]:
    """
    保留 Dev 更新入口；Release 更新必须使用后台下载与确认安装流程。
    """
    result = runtime.system.upgrade(mode)
    return _SchemaResponse(success=result.success, message=result.message or "")


@router.get(
    "/update/status",
    summary="查询系统更新状态",
    response_model=_SchemaResponse[_SchemaSystemUpdateStatus],
)
def system_update_status(
    _: ApiPrincipal = Depends(get_current_active_superuser),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> _SchemaResponse[_SchemaSystemUpdateStatus]:
    """
    返回后台检查、下载或待安装状态（仅管理员）。
    """
    return _SchemaResponse(success=True, data=runtime.system.update_status())


@router.post(
    "/update/check",
    summary="立即检查系统更新",
    response_model=_SchemaResponse[_SchemaSystemUpdateStatus],
)
def check_system_update(
    _: ApiPrincipal = Depends(get_current_active_superuser),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> _SchemaResponse[_SchemaSystemUpdateStatus]:
    """
    查询最高正式 V3 版本和站点资源，可刷新旧待安装目标（仅管理员）。
    """
    return _SchemaResponse(success=True, data=runtime.system.check_update())


@router.post(
    "/update/download",
    summary="后台下载系统更新",
    response_model=_SchemaResponse[_SchemaSystemUpdateStatus],
)
def download_system_update(
    _: ApiPrincipal = Depends(get_current_active_superuser),
    runtime: HostRuntime = Depends(get_host_runtime),
    request: Annotated[_SchemaSystemUpdateRequest | None, Body()] = None,
) -> _SchemaResponse[_SchemaSystemUpdateStatus]:
    """
    单类或合并下载更新并立即返回状态；all 准备全部最新制品（仅管理员）。
    """
    result = runtime.system.download_update(request.target if request else "application")
    return _SchemaResponse(success=result.success, data=result.data, message=result.message or "")


@router.post(
    "/update/install",
    summary="确认重启安装系统更新",
    response_model=_SchemaResponse[None],
)
def install_system_update(
    _: ApiPrincipal = Depends(get_current_active_superuser),
    runtime: HostRuntime = Depends(get_host_runtime),
    request: Annotated[_SchemaSystemUpdateRequest | None, Body()] = None,
) -> _SchemaResponse[None]:
    """
    校验所选制品后重启安装；all 要求全部更新就绪并只重启一次（仅管理员）。
    """
    result = runtime.system.install_update(request.target if request else "application")
    return _SchemaResponse(success=result.success, message=result.message or "")


@router.get("/runscheduler", summary="运行服务", response_model=_SchemaResponse[None])
def run_scheduler(jobid: str, _: ApiPrincipal = Depends(get_current_active_superuser)) -> _SchemaResponse[None]:
    """
    执行命令（仅管理员）
    """
    if not jobid:
        return _SchemaResponse(success=False, message="命令不能为空！")
    if jobid in {"recommend_refresh", "cookiecloud"}:
        get_scheduler().start(jobid, manual=True)
    else:
        get_scheduler().start(jobid)
    return _SchemaResponse(success=True)


@router.get("/runscheduler2", summary="运行服务（API_TOKEN）", response_model=_SchemaResponse[None])
def run_scheduler2(jobid: str, _: Annotated[str, Depends(verify_apitoken)]) -> _SchemaResponse[None]:
    """
    执行命令（API_TOKEN认证）
    """
    if not jobid:
        return _SchemaResponse(success=False, message="命令不能为空！")

    if jobid in {"recommend_refresh", "cookiecloud"}:
        get_scheduler().start(jobid, manual=True)
    else:
        get_scheduler().start(jobid)
    return _SchemaResponse(success=True)


# 设置实现由独立模块维护，路由仍挂载到原有 system 入口。
router.routes.extend(system_settings_router.routes)


@router.get(
    "/notification/template/plugin/types",
    summary="查询声明了通知类型的插件及插件模板覆盖",
    response_model=_SchemaResponse[_SchemaPluginNotificationTypes],
)
async def notification_template_plugin_types(
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    service: NotificationTemplatePreviewService = Depends(get_notification_template_preview_service),
) -> _SchemaResponse[_SchemaPluginNotificationTypes]:
    """
    列出插件声明的通知类型、是否已有覆盖，以及插件未加载或未声明通知类型的覆盖，仅管理员可用。
    """
    value = get_configured_system_config().get(SystemConfigKey.NotificationTemplates)
    return _SchemaResponse(success=True, data=service.plugin_types(value))


@router.get(
    "/notification/template/{template_type}/context",
    summary="查询通知模板默认内容与固定来源名称",
    response_model=_SchemaResponse[_SchemaTemplateContextDescription], response_model_exclude_none=True,
)
async def notification_template_context(
    template_type: _SchemaNotificationTemplateKey,
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    service: NotificationTemplatePreviewService = Depends(get_notification_template_preview_service),
) -> _SchemaResponse[_SchemaTemplateContextDescription]:
    """
    返回默认模板、公开变量、最近可用记录及完整配置修订，仅管理员可用，不渲染或发送。
    """
    value = get_configured_system_config().get(SystemConfigKey.NotificationTemplates)
    data = await service.describe_with_default(template_type)
    data.configuration = {"value": value, "revision": build_setting_revision(value)}
    return _SchemaResponse(success=True, data=data)


@router.get(
    "/notification/template/{template_type}/context/options",
    summary="分页查询通知模板真实上下文记录",
    response_model=_SchemaResponse[_SchemaTemplateContextOptions], response_model_exclude_none=True,
)
async def notification_template_options(
    template_type: _SchemaNotificationTemplateKey,
    page: Annotated[int, Query(ge=1, description="页码，从一开始")] = 1,
    count: Annotated[int, Query(ge=1, le=100, description="每页条数上限")] = 20,
    media_type: Annotated[Literal["电影", "电视剧", "音乐"] | None, Query(description="媒体类型筛选；省略表示全部来源媒体类型")] = None,
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    service: NotificationTemplatePreviewService = Depends(get_notification_template_preview_service),
    query: Annotated[str | None, Query(max_length=100, description="记录标题或种子名关键词")] = None,
) -> _SchemaResponse[_SchemaTemplateContextOptions]:
    """
    仅查询当前场景固定来源的分页记录，不返回敏感模型或投递身份。
    """
    try:
        data = await service.options(template_type, page=page, count=count, media_type=media_type, query=query)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return _SchemaResponse(success=True, data=data)


@router.post(
    "/notification/template/preview",
    summary="预览完整通知模板草稿",
    response_model=_SchemaResponse[_SchemaTemplatePreviewResponse],
)
async def notification_template_preview(
    payload: _SchemaTemplatePreviewRequest,
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    service: NotificationTemplatePreviewService = Depends(get_notification_template_preview_service),
) -> _SchemaResponse[_SchemaTemplatePreviewResponse]:
    """
    执行同一内容渲染与渠道选择，无保存和发送副作用。
    """
    try:
        data = await service.preview(payload)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return _SchemaResponse(success=True, data=data)


@router.post(
    "/notification/template/test",
    summary="显式试发当前通知模板草稿",
    response_model=_SchemaResponse[_SchemaTemplateTestResponse],
)
async def notification_template_test(
    payload: _SchemaTemplateTestRequest,
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    service: NotificationTemplatePreviewService = Depends(get_notification_template_preview_service),
) -> _SchemaResponse[_SchemaTemplateTestResponse]:
    """
    重新校验草稿并调用实际通知入口，accepted 不代表所有渠道已送达。
    """
    try:
        data = await service.test(payload)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return _SchemaResponse(success=True, data=data)
