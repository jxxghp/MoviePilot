"""
提供媒体服务器配置对应的媒体库、条目与播放信息查询接口。
"""

from asyncio import sleep
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, List, Literal, Optional

from fastapi import Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from app.adapters.mediastream import (
    _AUDIO_EXTENSIONS,
    _VIDEO_EXTENSIONS,
    _extract_local_strm_direct_url,
    _file_stream_response,
    _file_stream_ticket_media_type,
    _find_lyrics_path,
    _find_subtitle_path,
    _is_audio_path,
    _is_file_stream_ticket,
    _merge_stream_user_agent,
    _remote_stream_response,
    _resolve_file_stream_ticket,
    _resolve_storage_file_stream_ticket,
    _sanitize_strm_direct_url,
    _stream_origin,
    _stream_source,
    _subtitle_tracks,
    _validate_stream_url,
    storage_stream_response,
    upstream_media_ranges,
)
from app.adapters.mediastream import _configured_stream_hosts as _configured_media_stream_hosts
from app.adapters.mediastream import _create_file_stream_ticket as _create_media_file_stream_ticket
from app.adapters.mediastream import (
    _create_storage_file_stream_ticket as _create_media_storage_file_stream_ticket,
)
from app.adapters.system import locallibrary as media_files
from app.adapters.system.mediainput import media_input
from app.api.dependencies.auth import (
    ensure_web_operation,
    get_current_active_superuser_async,
    get_user_service,
    require_operation_token,
    require_web_operation,
)
from app.api.dependencies.history import (
    get_mediaserver_favorite_service,
    get_mediaserver_query_service,
    get_optional_mediaserver_favorite_service,
)
from app.api.dependencies.locallibrary import (
    LibraryChange,
    LibrarySettings,
    LocalMediaAccess,
    _render,
    available,
    hls_response,
    manage_libraries,
    member_candidates,
    playback_denied,
    watch_segment,
)
from app.api.endpoints.storage import _ensure_manage_storage_item
from app.api.principal import ApiPrincipal
from app.api.response import (
    COLLECTION_PAGINATION_OPENAPI_KEY,
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.application.configuration import get_chain_runtime_config_snapshot
from app.application.danmaku import is_danmaku_enabled
from app.application.image import WallpaperHelper
from app.application.mediaserver import (
    MEDIA_SERVER_EXISTENCE_QUERY,
    MediaServerBrowseIndexUnavailable,
    MediaServerItemUnavailable,
    MediaServerQueryError,
    MediaServerQueryService,
    get_builtin_media_config,
    get_enabled_external_mediaservers,
    get_mediaserver_configs,
    media_library_scope,
    member_library_restricted,
)
from app.application.mediaserverfavorite import (
    MediaServerFavoriteError,
    MediaServerFavoriteRecord,
    MediaServerFavoriteService,
)
from app.application.playback import (
    BINDABLE_MEDIA_SERVER_TYPES,
    PlaybackSessionState,
    build_client_playback_routes,
    delete_user_mediaserver_credential,
    get_playback_session_registry,
    get_user_mediaserver_credential,
    list_user_mediaserver_bindings,
    mark_user_mediaserver_credential_invalid,
    resolve_server_sync_mode,
    save_user_mediaserver_credential,
)
from app.application.playbackcontrol import PlaybackDenied, PlaybackSnapshot, local_playback
from app.application.security.user import UserService
from app.application.storage import StorageHelper, StorageModuleCallPolicy, StorageSnapshot, storage_module_invocation
from app.application.subscription.cards import match_library_candidate
from app.chain.download import DownloadChain
from app.chain.mediaserver import MediaServerChain
from app.chain.storage import StorageChain
from app.chain.tmdb import TmdbChain
from app.domain.context import MediaInfo
from app.domain.context import MusicInfo as _DomainMusicInfo
from app.domain.metainfo import MetaInfo
from app.runtime.features import media_enabled, music_enabled
from app.runtime.log import logger
from app.schemas.common import ServiceClientInfo as _SchemaServiceClientInfo
from app.schemas.context import MediaInfo as _SchemaMediaInfo
from app.schemas.file import FileItem as _SchemaFileItem
from app.schemas.media import MediaStatusQuery, build_media_key, resolve_media_identity
from app.schemas.mediaserver import (
    LOCAL_MEDIA_SERVER,
    MediaServerField,
    MediaServerPlaybackCommand,
    MediaServerPlaybackLease,
    MediaServerQueryOptions,
    NotExistMediaInfo,
)
from app.schemas.mediaserver import MediaServerAccountBinding as _SchemaMediaServerAccountBinding
from app.schemas.mediaserver import MediaServerAccountBindRequest as _SchemaMediaServerAccountBindRequest
from app.schemas.mediaserver import MediaServerBrowseIndex as _SchemaMediaServerBrowseIndex
from app.schemas.mediaserver import MediaServerBrowseIndexQuery as _SchemaMediaServerBrowseIndexQuery
from app.schemas.mediaserver import MediaServerBrowseItem as _SchemaMediaServerBrowseItem
from app.schemas.mediaserver import MediaServerBrowsePage as _SchemaMediaServerBrowsePage
from app.schemas.mediaserver import MediaServerDeleteRequest as _SchemaMediaServerDeleteRequest
from app.schemas.mediaserver import MediaServerExistingEpisodes as _SchemaMediaServerExistingEpisodes
from app.schemas.mediaserver import MediaServerExistsData as _SchemaMediaServerExistsData
from app.schemas.mediaserver import MediaServerFavoriteRequest as _SchemaMediaServerFavoriteRequest
from app.schemas.mediaserver import MediaServerFileStreamTicket as _SchemaMediaServerFileStreamTicket
from app.schemas.mediaserver import MediaServerFileStreamTicketRequest as _SchemaMediaServerFileStreamTicketRequest
from app.schemas.mediaserver import MediaServerFilterOptions as _SchemaMediaServerFilterOptions
from app.schemas.mediaserver import MediaServerItem as _SchemaMediaServerItem
from app.schemas.mediaserver import MediaServerItemDetail as _SchemaMediaServerItemDetail
from app.schemas.mediaserver import MediaServerLibrary as _SchemaMediaServerLibrary
from app.schemas.mediaserver import MediaServerMusicStreamRequest as _SchemaMediaServerMusicStreamRequest
from app.schemas.mediaserver import MediaServerPlaybackRoute as _SchemaMediaServerPlaybackRoute
from app.schemas.mediaserver import MediaServerPlayData as _SchemaMediaServerPlayData
from app.schemas.mediaserver import MediaServerPlayedRequest as _SchemaMediaServerPlayedRequest
from app.schemas.mediaserver import MediaServerPlayItem as _SchemaMediaServerPlayItem
from app.schemas.mediaserver import MediaServerProgressReportMode as _SchemaMediaServerProgressReportMode
from app.schemas.mediaserver import MediaServerProgressReportRequest as _SchemaMediaServerProgressReportRequest
from app.schemas.mediaserver import MediaServerProgressReportResult as _SchemaMediaServerProgressReportResult
from app.schemas.mediaserver import MediaServerStreamInfo as _SchemaMediaServerStreamInfo
from app.schemas.mediaserver import MediaServerSubtitleTrack as _SchemaMediaServerSubtitleTrack
from app.schemas.mediaserver import MediaServerSyncMode as _SchemaMediaServerSyncMode
from app.schemas.mediaserver import NotExistMediaInfo as _SchemaNotExistMediaInfo
from app.schemas.response import Response as _SchemaResponse
from app.schemas.system import MediaServerConf as _SchemaMediaServerConf
from app.schemas.tmdb import TmdbEpisode as _SchemaTmdbEpisode
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.schemas.types import MediaSource, MediaType

router = ResponseAPIRouter()

# 每次读取当前授权，已有播放地址、客户端令牌和封面 Cookie 均不能延续已撤销的权限。
require_library = require_operation_token("library.browse")
require_library_image = require_operation_token("library.browse", resource=True)
require_library_stream = require_operation_token("library.browse", stream=True)


def _configured_stream_hosts(path: Optional[Path], *, include_media_servers: bool = False) -> set[str]:
    """
    从应用层配置读取允许 STRM 使用的媒体服务器和云存储主机。

    :param path: 可选的本机文件或 STRM 文件路径
    :param include_media_servers: 是否允许代理已配置媒体服务器的原始流地址
    :return: 管理员明确配置的主机名集合
    """
    if not include_media_servers and (not path or path.suffix.casefold() != ".strm"):
        return set()
    return _configured_media_stream_hosts(get_mediaserver_configs(), StorageHelper.get_storagies())


def _find_stream_item(
    itemid: str, server: Optional[str] = None
) -> tuple[str, _SchemaMediaServerItem, Optional[Path]]:
    """
    查找已入库媒体条目，同时保留本机可读取时的文件路径。

    :param itemid: 媒体服务器条目标识
    :param server: 可选的媒体服务器配置名，用于精确定位同 ID 条目
    :return: 媒体服务器名称、条目和当前主机可读取时的文件路径
    :raises HTTPException: 媒体服务器条目不存在时
    """
    find_options = {"server": server} if server else {}
    result = MediaServerChain().find_item(
        itemid,
        **find_options,
        query=MediaServerQueryOptions(fields=frozenset({MediaServerField.PATH})),
    )
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到已入库媒体")
    server, item = result
    path = Path(item.path) if item.path else None
    return server, item, path if path and path.is_file() else None


def _resolve_stream_item(
    itemid: str, user_id: Optional[int], server: Optional[str] = None
) -> tuple[Optional[str], _SchemaMediaServerItem, Optional[Path]]:
    """
    解析媒体服务器条目或当前用户的单文件播放票据。

    :param itemid: 媒体服务器条目标识或单文件票据
    :param user_id: 当前已认证用户主键，用于限制票据使用人
    :param server: 可选的媒体服务器配置名，用于精确定位同 ID 条目
    :return: 媒体服务器名称、播放条目及可选的本地媒体路径
    :raises HTTPException: 条目缺失或票据不属于当前用户时
    """
    if not _is_file_stream_ticket(itemid):
        server_name, item, path = _find_stream_item(itemid, **({"server": server} if server else {}))
        return server_name, item, path
    snapshot = StorageSnapshot.capture()

    def validate_storage(instance_id: str, kind: str) -> bool:
        """
        将加密类型证明与入口身份表及仍存在的账号同时核验。
        """
        return (instance_id in snapshot.references and snapshot.get_id(instance_id) == instance_id
                and snapshot.get_type(instance_id) == kind
                and StorageModuleCallPolicy(instance_id, snapshot=snapshot).is_valid)

    try:
        storage_ticket = _resolve_storage_file_stream_ticket(itemid, user_id, validate_storage=validate_storage)
    except HTTPException:
        storage_ticket = None
    if storage_ticket is not None:
        storage_item, ticket_media_type = storage_ticket
        item_type = "Audio" if ticket_media_type == "audio" else "Episode"
        filename = storage_item.name or Path(storage_item.path or "").name or itemid
        return (
            None,
            _SchemaMediaServerItem(
                item_id=itemid,
                title=Path(filename).stem or filename,
                item_type=item_type,
                path=storage_item.path,
                note={"storage_file_item": snapshot.bind_fileitem(storage_item).model_dump(exclude_none=True),
                      "storage_identity": snapshot.to_payload()},
            ),
            None,
        )
    path = _resolve_file_stream_ticket(itemid, user_id)
    item_type = "Audio" if _file_stream_ticket_media_type(itemid) == "audio" else "Episode"
    return None, _SchemaMediaServerItem(item_id=itemid, title=path.stem, item_type=item_type, path=str(path)), path


def _find_music_stream_item(
    music: _SchemaMediaServerMusicStreamRequest,
) -> tuple[str, _SchemaMediaServerItem, Optional[Path]]:
    """
    通过标准录音信息匹配已入库单曲，并从对应媒体服务器读取实际路径。

    :param music: 单曲来源身份、标题和表演者信息
    :return: 匹配的服务器配置名、单曲条目和可选的本地文件路径
    :raises HTTPException: 曲目未入库或实际条目不是可播放音频时
    """
    chain = MediaServerChain()
    mediainfo = _DomainMusicInfo(
        media_source=music.media_source,
        media_id=music.media_id,
        title=music.title,
        artists=music.artists,
        album=music.album,
        album_artist=music.album_artist,
        year=music.year,
        track_number=music.track_number,
        disc_number=music.disc_number,
    )
    match = chain.media_exists(
        mediainfo=mediainfo,
        query=MediaServerQueryOptions(fields=frozenset({MediaServerField.IDENTITY, MediaServerField.MUSIC})),
    )
    if not match or not match.server or not match.itemid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到已入库音乐")
    item = chain.iteminfo(
        server=match.server,
        item_id=match.itemid,
        query=MediaServerQueryOptions(fields=frozenset({MediaServerField.PATH, MediaServerField.MUSIC})),
    )
    if not item or str(item.item_id or item.id or "") != str(match.itemid):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到已入库音乐")
    path = Path(item.path) if item.path else None
    path = path if path and path.is_file() else None
    if not _is_audio_item(item, path):
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="该音乐格式不支持在线播放")
    return match.server, item, path


_VALID_CLIENT_PLATFORMS = frozenset({"iOS", "Android", "HarmonyOS", "Web"})


def _extract_client_playback_context(request: Request) -> dict[str, Optional[str]]:
    """
    从请求头或查询参数提取客户端播放设备上下文，供会话创建和设备展示使用。

    :param request: 当前 HTTP 请求对象
    :return: 包含 `client_id`、`device_name`、`platform`、`app_version` 的上下文字典
    """
    raw_platform = (request.headers.get("x-mp-platform") or "").strip()
    platform = raw_platform if raw_platform in _VALID_CLIENT_PLATFORMS else None
    client_id = (request.headers.get("x-mp-client-id") or request.query_params.get("client_id") or "").strip() or None
    device_name = (request.headers.get("x-mp-device-name") or "").strip() or None
    app_version = (request.headers.get("x-mp-app-version") or "").strip() or None
    return {
        "client_id": client_id,
        "device_name": device_name,
        "platform": platform,
        "app_version": app_version,
    }


def _find_mediaserver_config(server: Optional[str]) -> Optional[_SchemaMediaServerConf]:
    """
    按配置名称查找已启用的媒体服务器配置。

    :param server: 媒体服务器配置名称
    :return: 匹配的配置对象；未找到或配置未初始化时返回 None
    """
    if not server:
        return None
    try:
        configs = get_mediaserver_configs()
    except Exception:
        return None
    return next((conf for conf in configs if conf.enabled and conf.name == server), None)


def _prepare_manifest_playback_session(
    *,
    server_name: Optional[str],
    item_id: str,
    media_source_id: Optional[str],
    userinfo: _SchemaTokenPayload,
    request: Request,
) -> tuple[Optional[str], Optional[str], _SchemaMediaServerSyncMode]:
    """
    为 `stream-info` / `stream-info/music` 准备上游播放会话并登记进程内注册表。

    :param server_name: 媒体服务器配置名称；单文件票据为 None
    :param item_id: 媒体条目标识
    :param media_source_id: 可选多版本媒体源标识
    :param userinfo: 当前已验证用户的令牌载荷
    :param request: 当前 HTTP 请求对象
    :return: 本地会话、服务器类型、进度同步方式
    """
    if not server_name:
        return None, None, "none"
    conf = _find_mediaserver_config(server_name)
    server_type = (conf.type or "").strip().casefold() if conf and conf.type else None
    cred = get_user_mediaserver_credential(userinfo.username, server_name)
    sync_mode = resolve_server_sync_mode(server_type, cred, conf.config if conf else None)
    client_ctx = _extract_client_playback_context(request)
    session_info = MediaServerChain().prepare_playback_session(
        server=server_name,
        item_id=item_id,
        media_source_id=media_source_id,
        username=userinfo.username,
        user_token=cred.token if cred else None,
        client_id=client_ctx["client_id"],
        device_name=client_ctx["device_name"],
        platform=client_ctx["platform"],
        app_version=client_ctx["app_version"],
    )
    if not isinstance(session_info, dict):
        if request.query_params.get("web_playback") != "1" or server_type == "trimemedia":
            return None, server_type, sync_mode
        # 部分原始流没有上游会话，Web 仍需一个绑定成员和媒体版本的本机会话。
        session_info = {}
    upstream_session_id = str(session_info.get("play_session_id") or "").strip() or None
    reported_sync_mode = session_info.get("sync_mode")
    if reported_sync_mode in {"session", "userdata", "scrobble", "none"}:
        sync_mode = reported_sync_mode
    raw_headers = session_info.get("stream_headers")
    upstream_headers = {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
    registered = get_playback_session_registry().register(
        play_session_id=upstream_session_id,
        upstream_play_session_id=upstream_session_id,
        user_id=userinfo.sub,
        username=userinfo.username,
        server=server_name,
        server_type=server_type or "",
        item_id=item_id,
        media_source_id=str(session_info.get("media_source_id") or media_source_id or "") or None,
        client_id=client_ctx["client_id"],
        device_name=client_ctx["device_name"],
        platform=client_ctx["platform"],
        app_version=client_ctx["app_version"],
        upstream_headers=upstream_headers,
        upstream_stream_url=str(session_info.get("stream_url") or "") if server_type == "trimemedia" else None,
    )
    return registered.play_session_id, server_type, sync_mode


def _manifest_playback(
    request: Request,
    user: _SchemaTokenPayload,
    server: Optional[str],
    item_id: str,
    item: _SchemaMediaServerItem,
    path: Optional[Path],
    *,
    source_id: Optional[str],
    selected: Optional[str],
    strm_url: Optional[str],
) -> tuple[Optional[str], Optional[str], _SchemaMediaServerSyncMode, Optional[str]]:
    """
    普通服务器先校验可用流。飞牛由一次播放登记同时确定文件版本、凭据和真实地址。

    :param request: 当前清单请求
    :param user: 当前用户
    :param server: 已解析的媒体服务器
    :param item_id: 请求条目编号
    :param item: 用户可访问的条目
    :param path: 可用的本地文件
    :param source_id: 客户端明确选择的版本
    :param selected: 已选择的默认或手动版本
    :param strm_url: 可用的直连地址
    :return: 会话标识、服务器类型、同步方式及选定的文件版本
    """
    trime = getattr(_find_mediaserver_config(server), "type", None) == "trimemedia"
    if not trime:
        try:
            _playback_source(server, item_id, item, path, media_source_id=source_id)
        except HTTPException as exc:
            if not (strm_url and exc.status_code == status.HTTP_501_NOT_IMPLEMENTED):
                raise
    session_id, server_type, sync = _prepare_manifest_playback_session(
        server_name=server, item_id=item.item_id or item_id,
        media_source_id=source_id if trime else selected, userinfo=user, request=request,
    )
    if trime:
        state = get_playback_session_registry().get_for_stream(
            session_id, user_id=user.sub, server=server, item_id=item.item_id or item_id
        )
        if state and state.upstream_stream_url and state.media_source_id:
            selected = state.media_source_id
        elif source_id or (not path and not strm_url):
            raise HTTPException(502, "飞牛未返回可用的播放文件或会话")
    return session_id, server_type, sync, selected


def _playback_source(
    server: Optional[str],
    itemid: str,
    item: _SchemaMediaServerItem,
    path: Optional[Path],
    media_source_id: Optional[str] = None,
    *,
    play_session_id: Optional[str] = None,
    user_token: Optional[str] = None,
) -> tuple[str, Path | str, set[str]]:
    """
    优先选择媒体服务器原始流，适配器不支持时才解析本地文件或 STRM。

    单文件票据没有媒体服务器来源，不会进入媒体服务器查询。

    :param server: 已定位的媒体服务器配置名，单文件票据为 None
    :param itemid: 已授权的条目标识或单文件票据
    :param item: 已授权的媒体服务器条目
    :param path: 可选的本机媒体文件路径
    :param media_source_id: 可选指定多版本媒体源标识
    :param play_session_id: 可选上游播放会话标识
    :param user_token: 可选用户绑定的访问令牌
    :return: 流来源类型、文件路径或上游 URL，以及允许的已配置主机名
    :raises HTTPException: 媒体服务器不支持原始流且本地文件不可读取时
    """
    if server:
        chain = MediaServerChain()
        extra_kwargs: dict[str, Any] = {}
        if media_source_id:
            extra_kwargs["media_source_id"] = media_source_id
        if play_session_id:
            extra_kwargs["play_session_id"] = play_session_id
        if user_token:
            extra_kwargs["user_token"] = user_token
        upstream = (
            chain.get_stream_url(server, itemid, item.item_type, **extra_kwargs)
            if extra_kwargs
            else chain.get_stream_url(server, itemid, item.item_type)
        )
        if upstream:
            hosts = _configured_stream_hosts(path, include_media_servers=True)
            return "server", _validate_stream_url(upstream, configured_hosts=hosts), hosts
    if not path:
        if isinstance(item.note, dict) and isinstance(item.note.get("storage_file_item"), dict):
            return "storage", itemid, set()
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="媒体服务器不支持文件流且本地文件不可读取")
    hosts = _configured_stream_hosts(path)
    source_type, source = _stream_source(path, hosts)
    return source_type, source, hosts


def _server_subtitle_tracks(
    detail: Optional[_SchemaMediaServerItemDetail],
    itemid: str,
    request: Request,
    server: Optional[str],
    media_source_id: Optional[str],
) -> list[_SchemaMediaServerSubtitleTrack]:
    """
    从媒体服务器详情的媒体源轨道中收集可代理的外挂字幕清单。

    :param detail: 可选媒体服务器详情模型
    :param itemid: 条目标识
    :param request: 当前请求，用于构造本实例字幕代理地址
    :param server: 媒体服务器配置名
    :param media_source_id: 可选目标媒体源标识；省略时采用首个媒体源
    :return: 代理后的服务端外挂字幕列表
    """
    if not detail or not detail.media_sources:
        return []
    target_source = next(
        (src for src in detail.media_sources if media_source_id and src.id == media_source_id),
        detail.media_sources[0],
    )
    tracks: list[_SchemaMediaServerSubtitleTrack] = []
    for stream in target_source.streams:
        if stream.type != "subtitle" or not stream.subtitle_id:
            continue
        query = {"itemid": itemid, "subtitle_id": stream.subtitle_id}
        if server:
            query["server"] = server
        url = str(request.url_for("stream_item_subtitle").include_query_params(**query))
        tracks.append(
            _SchemaMediaServerSubtitleTrack(
                subtitle_id=stream.subtitle_id,
                title=stream.display_title or stream.title or stream.language or "外挂字幕",
                language=stream.language,
                url=url,
            )
        )
    return tracks


def _stream_item_note(item: _SchemaMediaServerItem, key: str) -> Optional[str]:
    """
    从媒体服务器的扩展信息中读取可展示的音乐文本，忽略非文本值。

    :param item: 已解析的媒体条目
    :param key: 音乐扩展信息的字段名
    :return: 字符串字段；缺失或格式不符时返回 None
    """
    value = item.note.get(key) if isinstance(item.note, dict) else None
    return value if isinstance(value, str) else None


def _lyrics_url(
    itemid: str, path: Path, request: Request, server: Optional[str] = None
) -> Optional[str]:
    """
    为音频的同目录同名 LRC 歌词创建当前实例流地址。

    :param itemid: 媒体服务器条目标识或短期文件票据
    :param path: 已验证的音频或 STRM 文件路径
    :param request: 当前请求，用于构造本实例歌词流地址
    :param server: 可选媒体服务器配置名，精确绑定搜索结果来源
    :return: 歌词文件存在时的同源地址，否则返回 None
    """
    if not _find_lyrics_path(path):
        return None
    query = {"itemid": itemid}
    if server:
        query["server"] = server
    return str(request.url_for("stream_item_lyrics").include_query_params(**query))


def _is_audio_item(item: _SchemaMediaServerItem, path: Optional[Path]) -> bool:
    """
    通过音频扩展名或媒体服务器的 Audio 类型识别普通音频和音频 STRM。

    :param item: 已解析的媒体服务器条目
    :param path: 条目报告的本地媒体路径，缺失时使用条目的媒体类型
    :return: 可作为音频播放时返回 True
    """
    return (path is not None and _is_audio_path(path)) or (item.item_type or "").casefold() in {
        "audio", "music", "track", MediaType.MUSIC.value.casefold(),
    }


@router.post(
    "/stream-ticket",
    summary="为文件管理器选中的媒体文件签发流式播放票据",
    response_model=_SchemaResponse[_SchemaMediaServerFileStreamTicket],
)
def create_file_stream_ticket(
    request: _SchemaMediaServerFileStreamTicketRequest,
    current_user: ApiPrincipal = Depends(require_web_operation("storage.list")),
) -> _SchemaResponse[_SchemaMediaServerFileStreamTicket]:
    """
    验证管理用户可访问的媒体文件（本地或支持 Range 流式的远端存储，如 SMB / OpenList / 阿里云盘 / 115）并签发短期票据。

    :param request: 文件管理器提交的文件条目
    :param current_user: 已验证且拥有管理权限的当前用户
    :return: 与当前用户及文件身份绑定的短期播放标识
    :raises HTTPException: 用户无权访问文件、存储不支持在线流、文件不可读或格式不受支持时
    """
    ensure_web_operation(current_user, "library.browse")
    return _create_file_stream_ticket_response(request.file, current_user, request.media_type)


@storage_module_invocation()
def _create_file_stream_ticket_response(
    fileitem: _SchemaFileItem, current_user: ApiPrincipal, media_type: Literal["video", "audio"],
) -> _SchemaResponse[_SchemaMediaServerFileStreamTicket]:
    """
    在授权、能力查询和票据签发之间固定同一账号及提供方类型。

    :param fileitem: 用户提交的媒体文件项
    :param current_user: 当前管理用户
    :param media_type: 音频或视频类型
    :return: 绑定用户与账号身份的加密票据
    :raises HTTPException: 文件、权限或流能力不满足时返回对应失败
    """
    snapshot = StorageSnapshot.capture()
    if fileitem.type != "file":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="仅支持媒体文件")
    authorized_item = _ensure_manage_storage_item(fileitem, current_user)
    raw_path = authorized_item.path or ""
    path = Path(raw_path)
    supported_extensions = _AUDIO_EXTENSIONS if media_type == "audio" else _VIDEO_EXTENSIONS
    suffix = Path(authorized_item.name or raw_path).suffix.casefold()
    if authorized_item.storage == "local":
        if not path.is_absolute():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="媒体文件路径无效")
        if suffix != ".strm" and suffix not in supported_extensions:
            raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="该文件格式不支持在线播放")
        item_id = _create_media_file_stream_ticket(path, current_user.id, media_type)
        return _SchemaResponse(
            success=True,
            data=_SchemaMediaServerFileStreamTicket(
                item_id=item_id, title=authorized_item.name or path.stem, media_type=media_type
            ),
        )
    if suffix == ".strm" or suffix not in supported_extensions:
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="该文件格式不支持在线流式播放")
    if not authorized_item.storage or not StorageChain().supports_file_stream(authorized_item.storage):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该存储暂不支持在线流式播放")
    item_id = _create_media_storage_file_stream_ticket(
        authorized_item, current_user.id, media_type,
        storage_type=(snapshot.get_type(authorized_item.storage) if authorized_item.storage in snapshot.references else None),
    )
    return _SchemaResponse(
        success=True,
        data=_SchemaMediaServerFileStreamTicket(
            item_id=item_id, title=authorized_item.name or path.stem, media_type=media_type
        ),
    )


def _storage_stream_response(
    fileitem: _SchemaFileItem, range_header: Optional[str], *, head_only: bool,
    storage_snapshot: Optional[StorageSnapshot] = None,
    client_user_agent: Optional[str] = None,
) -> StreamingResponse:
    """
    在同一账号作用域内优先获取远端地址，再回退可随机读取的文件句柄。

    :param fileitem: 票据中的精确账号或旧类型文件视图
    :param range_header: 客户端的字节范围请求
    :param head_only: 是否仅返回响应头
    :param storage_snapshot: 票据解析时已经核验的纯身份表；不可在回退时重新取样
    :param client_user_agent: 播放器请求头，存储未指定签链 UA 时透传给上游
    :return: 保持 Range 语义的远端或可寻址文件响应
    :raises HTTPException: 两种能力均无法提供流时返回不支持状态
    """
    snapshot = storage_snapshot or StorageSnapshot.capture()
    fileitem = snapshot.bind_fileitem(fileitem)
    with StorageModuleCallPolicy(fileitem.storage or "local", methods=(), snapshot=snapshot).reference_scope():
        return storage_stream_response(
            StorageChain(), fileitem, range_header, head_only=head_only,
            hosts=lambda: _configured_stream_hosts(None, include_media_servers=True),
            client_user_agent=client_user_agent, proxy=_remote_stream_response,
        )


def _web_compatible_url(
    request: Request, user: _SchemaTokenPayload, server: Optional[str], item_id: str,
    detail: Optional[_SchemaMediaServerItemDetail], source_id: Optional[str], session_id: Optional[str],
) -> Optional[str]:
    """
    仅在 Web 请求兼容播放时为当前原画登记可信时长。客户端不能指定转码时长或输入地址。

    :param request: 当前播放清单请求
    :param user: 已认证成员
    :param server: 已解析的外部媒体服务器
    :param item_id: 播放条目编号
    :param detail: 服务端读取的当前条目及各版轨道信息
    :param source_id: 清单选定的原画版本
    :param session_id: 本机播放会话编号
    :return: 同源 HLS 主清单地址，缺少必要信息或转换能力时仅保留原画
    """
    if request.query_params.get("web_playback") != "1" or not (detail and server and session_id and user.sub):
        return None
    session = get_playback_session_registry().get_for_stream(
        session_id, user_id=user.sub, server=server, item_id=item_id,
    )
    if not session or session.media_source_id != source_id:
        return None
    source = next((row for row in detail.media_sources if row.id == source_id), None)
    if detail.media_sources and not source:
        return None
    duration = (source.duration_ms if source else None) or detail.duration_ms or 0
    hdr = any(track.type == "video" and (track.video_range or "").upper() in {"PQ", "HLG", "HDR", "HDR10", "HDR10+"}
              for track in (source.streams if source else []))
    if not media_files.supports_adaptive(duration, hdr):
        return None
    session.web_transcode = duration, hdr
    params = _web_stream_params(session)
    return str(request.url_for("stream_item_content").include_query_params(**params))


def _web_stream_params(session: PlaybackSessionState) -> dict[str, str]:
    """
    所有清单仅携带已登记的身份关联参数，不复制请求中的其他查询字段。

    :param session: 已核验的原始播放会话
    :return: 主清单、档位与分片共用的查询参数
    """
    params = {"itemid": session.item_id, "server": session.server,
              "play_session_id": session.play_session_id, "transcode": "auto"}
    if session.media_source_id:
        params["media_source_id"] = session.media_source_id
    return params


class _ConfiguredStream:
    """
    处理外部媒体服务器和独立的文件票据。绑定当前请求身份，保留远端会话及代理策略。
    """

    def __init__(self, server: str | None, user: _SchemaTokenPayload) -> None:
        """
        记录请求指定的服务名和身份，未指定时交由查询链解析。
        """
        self.server = server
        self.user = user

    def manifest(self, request: Request, itemid: str, media_source_id: str | None) -> _SchemaMediaServerStreamInfo:
        """
        解析条目、版本与绑定账号，生成播放地址、字幕和章节清单。
        """
        server, userinfo = self.server, self.user
        server_name, item, path = _resolve_stream_item(itemid, userinfo.sub, server=server)
        is_audio = _is_audio_item(item, path)
        detail: Optional[_SchemaMediaServerItemDetail] = None
        item_path_is_strm = bool(item.path and item.path.strip().casefold().endswith(".strm"))
        if server_name and (not is_audio or item_path_is_strm):
            raw_detail = MediaServerChain().item_detail(
                server=server_name, item_id=item.item_id or itemid, username=userinfo.username
            )
            detail = raw_detail if isinstance(raw_detail, _SchemaMediaServerItemDetail) else None
        strm_url = _resolve_manifest_strm_url(item, path, detail, media_source_id=media_source_id)
        resolved_source_id = media_source_id or (
            detail.media_sources[0].id if detail and detail.media_sources else None
        )
        play_session_id, server_type, sync_mode, resolved_source_id = _manifest_playback(
            request, userinfo, server_name, itemid, item, path,
            source_id=media_source_id, selected=resolved_source_id, strm_url=strm_url,
        )
        chapters = []
        if detail and not is_audio:
            selected_source = next((source for source in detail.media_sources if source.id == resolved_source_id), None)
            chapters = selected_source.chapters if selected_source else []
            # 条目级章节只属于默认版本，避免切换剪辑版本后使用错误的时间点。
            if not chapters and (not detail.media_sources or resolved_source_id == detail.media_sources[0].id):
                chapters = detail.chapters
        for chapter in chapters:
            if chapter.image_index is None or not server_name:
                continue
            chapter.image_url = str(
                request.url_for("mediaserver_chapter_image").include_query_params(
                    itemid=item.item_id or itemid,
                    index=chapter.image_index,
                    server=server_name,
                )
            )
        stream_query = {"itemid": itemid}
        stream_query.update({key: value for key, value in (
            ("server", server_name), ("media_source_id", media_source_id), ("play_session_id", play_session_id)
        ) if value})
        content_url = str(request.url_for("stream_item_content").include_query_params(**stream_query))
        playback_routes = _build_manifest_playback_routes(
            content_url=content_url,
            strm_url=strm_url,
            server_name=server_name,
            item_id=itemid,
            item=item,
            path=path,
            media_source_id=resolved_source_id,
            play_session_id=play_session_id,
            userinfo=userinfo,
        )
        subtitles: list[_SchemaMediaServerSubtitleTrack] = (
            [] if not path or is_audio else _subtitle_tracks(itemid, path, request, server_name)
        )
        if detail and not is_audio:
            seen_ids = {track.subtitle_id for track in subtitles}
            for track in _server_subtitle_tracks(detail, itemid, request, server_name, media_source_id):
                if track.subtitle_id not in seen_ids:
                    seen_ids.add(track.subtitle_id)
                    subtitles.append(track)
        parsed_year, resolved_tmdb_id, safe_file_name, resolved_file_size = _extract_stream_danmaku_metadata(
            item, path, detail, resolved_source_id
        )
        return _SchemaMediaServerStreamInfo(
            item_id=item.item_id or itemid,
            server=server_name,
            server_type=server_type,
            title=item.title or (path.stem if path else itemid),
            content_url=content_url,
            compatible_url=None if is_audio else _web_compatible_url(
                request, userinfo, server_name, item.item_id or itemid, detail, resolved_source_id, play_session_id,
            ),
            strm_url=strm_url,
            playback_routes=playback_routes,
            media_type="audio" if is_audio else "video",
            artist=_stream_item_note(item, "artist"),
            album=_stream_item_note(item, "album"),
            subtitles=subtitles,
            chapters=chapters,
            lyrics_url=_lyrics_url(itemid, path, request, server_name) if path and is_audio else None,
            media_source_id=resolved_source_id,
            play_session_id=play_session_id,
            progress_sync_mode=sync_mode,
            resume_position_ms=detail.resume_position_ms if detail else None,
            duration_ms=detail.duration_ms if detail else None,
            danmaku_enabled=False if is_audio else is_danmaku_enabled(),
            series_name=detail.series_name if detail else None,
            season_number=detail.season_number if detail else None,
            episode_number=detail.episode_number if detail else None,
            year=parsed_year,
            tmdb_id=resolved_tmdb_id,
            file_name=safe_file_name,
            file_size=resolved_file_size,
        )

    def music(self, request: Request, itemid: str, music: _SchemaMediaServerMusicStreamRequest,
              item: _SchemaMediaServerItem, path: Path | None) -> _SchemaMediaServerStreamInfo:
        """
        复用已匹配的单曲和文件信息，不重新跨服查找。
        """
        server, userinfo = self.server, self.user
        if not server:
            raise HTTPException(status_code=404, detail="未找到已入库音乐")
        detail: Optional[_SchemaMediaServerItemDetail] = None
        if item.path and item.path.strip().casefold().endswith(".strm"):
            raw_detail = MediaServerChain().item_detail(
                server=server, item_id=itemid, username=userinfo.username
            )
            detail = raw_detail if isinstance(raw_detail, _SchemaMediaServerItemDetail) else None
        strm_url = _resolve_manifest_strm_url(item, path, detail)
        play_session_id, server_type, sync_mode, _ = _manifest_playback(
            request, userinfo, server, itemid, item, path, source_id=None, selected=None, strm_url=strm_url,
        )
        stream_query = {"itemid": itemid, "server": server}
        if play_session_id:
            stream_query["play_session_id"] = play_session_id
        content_url = str(request.url_for("stream_item_content").include_query_params(**stream_query))
        playback_routes = _build_manifest_playback_routes(
            content_url=content_url,
            strm_url=strm_url,
            server_name=server,
            item_id=itemid,
            item=item,
            path=path,
            media_source_id=None,
            play_session_id=play_session_id,
            userinfo=userinfo,
        )
        return _SchemaMediaServerStreamInfo(
            item_id=itemid,
            server=server,
            server_type=server_type,
            title=item.title or music.title,
            content_url=content_url,
            strm_url=strm_url,
            playback_routes=playback_routes,
            media_type="audio",
            artist=music.artist or music.album_artist or next(iter(music.artists), None) or _stream_item_note(item, "artist"),
            album=music.album or _stream_item_note(item, "album"),
            lyrics_url=_lyrics_url(itemid, path, request, server) if path else None,
            play_session_id=play_session_id,
            progress_sync_mode=sync_mode,
        )

    def content(self, request: Request, itemid: str, media_source_id: str | None,
                play_session_id: str | None) -> StreamingResponse:
        """
        复核上游会话、独立文件票据和代理范围，按请求处理完整流或字节区间。
        """
        server, userinfo = self.server, self.user
        server_name, item, path = _resolve_stream_item(itemid, userinfo.sub, server=server)
        session_state = (
            get_playback_session_registry().get_for_stream(
                play_session_id,
                user_id=userinfo.sub,
                server=server_name,
                item_id=item.item_id or itemid,
            )
            if play_session_id and server_name
            else None
        )
        if "transcode" in request.query_params:
            return self._web_content(request, itemid, item, path, media_source_id, session_state)
        if server_name and session_state and session_state.server_type == "trimemedia":
            target, hosts = _trime_session_source(server_name, media_source_id, session_state)
            headers = _merge_stream_user_agent(session_state.upstream_headers, request.headers.get("user-agent"))
            return _remote_stream_response(target, request.headers.get("range"), hosts, extra_headers=headers,
                                           head_only=request.method == "HEAD")
        if server_name and getattr(_find_mediaserver_config(server_name), "type", None) == "trimemedia":
            if play_session_id or media_source_id or not path:
                raise HTTPException(403, "飞牛播放会话不可用")
            # 未获上游会话时，只允许清单已确认可读的本地文件或 STRM 回退路径。
            server_name = None
        source_type, source, configured_hosts = self._original(
            server_name, itemid, item, path, media_source_id, session_state,
        )
        range_header = request.headers.get("range")
        client_user_agent = request.headers.get("user-agent")
        head_only = request.method.upper() == "HEAD"
        upstream_headers = session_state.upstream_headers if session_state and session_state.upstream_headers else None
        if source_type == "server":
            server_headers = _merge_stream_user_agent(upstream_headers, client_user_agent)
            try:
                return _remote_stream_response(
                    str(source), range_header, configured_hosts, extra_headers=server_headers, head_only=head_only
                )
            except HTTPException as error:
                if not path or error.status_code not in {status.HTTP_404_NOT_FOUND, status.HTTP_501_NOT_IMPLEMENTED}:
                    raise
                configured_hosts = _configured_stream_hosts(path)
                source_type, source = _stream_source(path, configured_hosts)
        if source_type == "storage":
            storage_note = item.note if isinstance(item.note, dict) else {}
            raw_storage_item = storage_note.get("storage_file_item")
            if not isinstance(raw_storage_item, dict):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到远端媒体文件")
            storage_file = _SchemaFileItem.model_validate(raw_storage_item)
            return _storage_stream_response(
                storage_file, range_header, head_only=head_only, client_user_agent=client_user_agent,
                storage_snapshot=(StorageSnapshot.from_payload(storage_note["storage_identity"])
                                  if "storage_identity" in storage_note else None),
            )
        if source_type == "file":
            return _file_stream_response(Path(source), range_header, head_only=head_only)
        remote_headers = _merge_stream_user_agent(None, client_user_agent)
        return _remote_stream_response(
            str(source), range_header, configured_hosts, extra_headers=remote_headers, head_only=head_only
        )

    def _original(
        self, server: Optional[str], itemid: str, item: _SchemaMediaServerItem, path: Optional[Path],
        source_id: Optional[str], session: Optional[PlaybackSessionState],
    ) -> tuple[str, Path | str, set[str]]:
        """
        原画和兼容播放均使用当前成员的有效绑定及同一上游版本。

        :param server: 当前服务器配置名
        :param itemid: 条目或票据编号
        :param item: 已授权的条目
        :param path: 本机可读的原始路径
        :param source_id: 选定版本
        :param session: 已验证的播放会话
        :return: 来源类型、已核验的原画地址及允许的主机
        """
        credential = (get_user_mediaserver_credential(self.user.username, server)
                      if session and server and self.user.username else None)
        return _playback_source(
            server, itemid, item, path, media_source_id=source_id,
            play_session_id=session.upstream_play_session_id if session else None,
            user_token=credential.token if credential else None,
        )

    def _web_content(
        self, request: Request, itemid: str, item: _SchemaMediaServerItem, path: Optional[Path],
        source_id: Optional[str], session: Optional[PlaybackSessionState],
    ) -> StreamingResponse:
        """
        每次取流都复核会话与版本，主清单、档位和 HEAD 请求无需读取视频内容。

        :param request: 已认证的资源请求
        :param itemid: 请求指向的条目
        :param item: 已重新查询的条目
        :param path: 本机可读的原始路径
        :param source_id: 当前请求指定的原始版本
        :param session: 已核验的播放会话
        :return: 自适应兼容清单或分片
        """
        if (not session or not session.web_transcode or session.stopped_reported
                or session.user_id != self.user.sub or session.server != self.server or session.item_id != itemid
                or session.media_source_id != source_id or request.query_params.get("transcode") != "auto"):
            raise HTTPException(403, "兼容播放会话不可用")
        duration, hdr = session.web_transcode

        def render_segment(position: float, quality: str, length: float) -> StreamingResponse:
            """
            按本次分片的有效时间段打开原片，流地址和上游认证信息仅留在媒体代理内。
            """
            if session.server_type == "trimemedia":
                source, hosts = _trime_session_source(session.server, source_id, session)
                kind = "server"
            else:
                kind, original, hosts = self._original(session.server, itemid, item, path, source_id, session)
                if kind == "file":
                    return _render(request, Path(original), position, quality, hdr, length)
                source = str(original)
            headers = _merge_stream_user_agent(session.upstream_headers if kind == "server" else None,
                                               request.headers.get("user-agent"))
            return _render(request, media_input(upstream_media_ranges(source, hosts, headers)),
                           position, quality, hdr, length)

        return hls_response(request, _web_stream_params(session), "auto",
                            media_files.segment_times(duration), render_segment)

    def preview(self, request: Request, itemid: str, index: int) -> StreamingResponse:
        """
        只代理当前服务下校验通过的章节缩略图。
        """
        server, userinfo = self.server, self.user
        server_name, item, video_path = _resolve_stream_item(itemid, userinfo.sub, server=server)
        upstream = (
            MediaServerChain().get_chapter_image_url(
                server=server_name, item_id=item.item_id or itemid, index=index
            )
            if server_name
            else None
        )
        if not upstream:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到章节缩略图")
        hosts = _configured_stream_hosts(video_path, include_media_servers=True)
        validated = _validate_stream_url(upstream, configured_hosts=hosts)
        return _remote_stream_response(validated, None, hosts)

    def subtitle(self, request: Request, itemid: str, subtitle_id: str) -> StreamingResponse:
        """
        按轨道来源选择媒体服务器字幕或同名外挂字幕。
        """
        server, userinfo = self.server, self.user
        server_name, item, video_path = _resolve_stream_item(itemid, userinfo.sub, server=server)
        if subtitle_id.startswith("ms:") and server_name:
            upstream = MediaServerChain().get_subtitle_url(
                server=server_name, item_id=item.item_id or itemid, subtitle_id=subtitle_id
            )
            if not upstream:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到媒体服务器字幕")
            hosts = _configured_stream_hosts(video_path, include_media_servers=True)
            validated = _validate_stream_url(upstream, configured_hosts=hosts)
            return _remote_stream_response(validated, request.headers.get("range"), hosts)
        if not video_path:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到同名字幕")
        subtitle_path = _find_subtitle_path(video_path, subtitle_id)
        return _file_stream_response(subtitle_path, request.headers.get("range"))

    def lyrics(self, request: Request, itemid: str, _version: str | None) -> StreamingResponse:
        """
        文件票据或外部服务器仅允许读取音频旁的同名歌词。
        """
        _, item, audio_path = _resolve_stream_item(itemid, self.user.sub, server=self.server)
        is_audio = _is_audio_item(item, audio_path)
        if not audio_path or not is_audio:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到音乐歌词")
        lyrics_path = _find_lyrics_path(audio_path)
        if not lyrics_path:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到音乐歌词")
        return _file_stream_response(lyrics_path, request.headers.get("range"))


class _ConfiguredMediaAccess:
    """
    当前请求的外部媒体服务访问方式。保留各服务器的个人绑定、远端会话和离线快照语义。
    """

    filter_favorites = False

    def __init__(self, server: str | None, user: _SchemaTokenPayload) -> None:
        """
        只记录本次请求的来源和身份，空来源表示由外部查询链选库。
        """
        self.server = server or ""
        self.user = user

    @contextmanager
    def browse(self, *, paged: bool = False) -> Iterator[tuple[MediaServerChain, dict[str, Any]]]:
        """
        选择已验证的个人绑定，外部服务自行完成上游分页。

        :param paged: 兼容内建库的分页参数
        :yields: 处理链及当前绑定的上游账号参数
        """
        del paged
        yield MediaServerChain(), _browse_user_options(self.user.username, self.server)

    def stream(self, _item_id: str, *, history: bool = False) -> _ConfiguredStream:
        """
        由外部播放请求决定是否读取上游状态，取流不提前查询详情。
        """
        del history
        return _ConfiguredStream(self.server or None, self.user)

    def play(self, itemid: str) -> _SchemaResponse[dict[str, Any]]:
        """
        查询原媒体服务器的播放页，指定来源时禁止回退到同编号的其他服务器。
        """
        server = self.server
        configs = get_mediaserver_configs()
        if not configs:
            return _SchemaResponse(success=False, message="未配置媒体服务器")
        media_chain = MediaServerChain()
        for config in configs:
            name = config.name
            if not name or (server and name != server):
                continue
            item = media_chain.iteminfo(
                server=name,
                item_id=itemid,
                query=MediaServerQueryOptions(fields=frozenset()),
            )
            if item:
                play_url = media_chain.get_play_url(server=name, item_id=itemid)
                if play_url:
                    return _SchemaResponse(
                        success=True,
                        data={
                            "url": play_url,
                            "item_id": item.item_id or itemid,
                            "server_id": item.server_id,
                            "server_type": item.server,
                        },
                    )
        return _SchemaResponse(success=False, message="未找到播放地址")

    def _find_series(self, item_id: str, *, children: bool) -> tuple[str, _SchemaMediaServerItem, MediaServerChain]:
        """
        查询实际命中的服务和作品，集元数据仅请求作品身份。
        """
        server = self.server
        chain = MediaServerChain()
        fields: frozenset[MediaServerField] = frozenset() if children else frozenset({MediaServerField.IDENTITY})
        options = {"server": server} if server else {}
        result = chain.find_item(item_id, **options, query=MediaServerQueryOptions(fields=fields))
        if not result:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到已入库电视剧")
        return result[0], result[1], chain

    def identity(self, item_id: str) -> _SchemaMediaServerItem:
        """
        返回作品的媒体身份，供集元数据查询。
        """
        return self._find_series(item_id, children=False)[1]

    def episodes(self, item_id: str, season: int | None = None) -> dict[int, dict[int, str]]:
        """
        单季仅请求该季，整剧按已入库的集号过滤对应服务返回的可播编号。
        """
        server, item, chain = self._find_series(item_id, children=True)
        item_id = item.item_id or item_id
        if season is not None:
            return {season: chain.get_season_episode_ids(server=server, item_id=item_id, season=season) or {}}
        seasons = chain.episodes(server=server, item_id=item_id, query=MediaServerQueryOptions(fields=frozenset()))
        if seasons is None:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="媒体服务器剧集查询失败")
        result_map: dict[int, dict[int, str]] = {}
        for season_info in seasons:
            season = season_info.season
            if season is None:
                continue
            episode_ids = chain.get_season_episode_ids(server=server, item_id=item_id, season=season)
            existing_numbers = {int(number) for number in season_info.episodes or []}
            playable = {
                int(episode): str(episode_id)
                for episode, episode_id in episode_ids.items()
                if episode_id and (not existing_numbers or int(episode) in existing_numbers)
            }
            if playable:
                result_map[season] = playable
        return result_map

    def latest(self, count: int | None, page: int | None) -> list[_SchemaMediaServerPlayItem]:
        """
        外部服务沿用个人绑定和最多两百条的兼容分页，未传页码时保持原始计数。
        """
        server, userinfo = self.server, self.user
        credential = get_user_mediaserver_credential(userinfo.username, server)
        options: dict[str, Any] = {"username": credential.remote_username if credential else userinfo.username}
        if credential:
            options["user_token"] = credential.token
            if remote_user_id := getattr(credential, "remote_user_id", None):
                options["remote_user_id"] = remote_user_id
        offset = 0
        requested = count
        if page and page > 0:
            size = max(1, min(count or 20, 50))
            offset = (page - 1) * size
            if offset >= 200:
                return []
            requested = min(offset + size, 200)
        rows = _require_mediaserver_result(
            MediaServerChain().latest(server=server, count=requested, query=_LATEST_QUERY, **options)
        )
        return rows[offset:requested] if page and page > 0 else rows

    def set_played(self, item_id: str, played: bool) -> None:
        """
        使用绑定账号修改远端已看状态，要求媒体服务器明确确认。
        """
        credential = get_user_mediaserver_credential(self.user.username, self.server)
        if credential is None:
            raise HTTPException(status_code=403, detail="请先绑定有效的媒体服务器账号")
        remote_user_id = getattr(credential, "remote_user_id", None)
        if not MediaServerChain().set_played(
            self.server, item_id, played=played,
            user_token=credential.token, username=credential.remote_username,
            **({"remote_user_id": remote_user_id} if remote_user_id else {}),
        ):
            raise HTTPException(status_code=502, detail="媒体服务器未确认修改，请检查账号权限与服务支持")

    def delete(self, item_id: str) -> None:
        """
        仅使用具有删除权限的绑定账号或管理员配置，未确认成功不得清理收藏。
        """
        credential = get_user_mediaserver_credential(self.user.username, self.server, include_invalid=True)
        user_token: Optional[str] = None
        query_username: Optional[str] = self.user.username
        if credential is not None:
            if credential.invalid or not credential.token:
                raise HTTPException(status_code=403, detail="媒体服务器账号绑定已失效，请重新绑定")
            user_token = credential.token
            query_username = credential.remote_username
        elif not self.user.super_user:
            raise HTTPException(status_code=403, detail="请先绑定具有删除权限的媒体服务器账号")

        result = MediaServerChain().delete_item(
            self.server,
            item_id,
            user_token=user_token,
            username=query_username,
        )
        if result is None:
            raise HTTPException(status_code=400, detail="当前媒体服务器暂不支持删除操作")
        if not result.get("deleted"):
            status_code = int(result.get("status_code") or 0)
            if status_code in {401, 403}:
                raise HTTPException(status_code=403, detail="媒体服务器拒绝删除，请检查账号删除权限或服务器设置")
            if status_code == 404:
                raise HTTPException(status_code=404, detail="媒体服务器中未找到该条目")
            raise HTTPException(status_code=502, detail="媒体服务器未确认删除，请检查账号权限与服务状态")

    def visible(self, _item_id: str) -> bool:
        """
        外部收藏按 MP 账号隔离，离线时仍展示本人的历史快照。
        """
        return True

    def favorite_card(self, record: MediaServerFavoriteRecord) -> _SchemaMediaServerPlayItem:
        """
        仅为当前页外部收藏补充实时卡片。
        """
        return _enrich_favorite_play_item(record, chain=MediaServerChain(), username=self.user.username)

    def favorite_id(self, item_id: str, *, removing: bool = False) -> str:
        """
        外部收藏保持服务自身编号，删除时也不重写。
        """
        del removing
        return item_id

    def favorite_detail(self, item_id: str, title: str | None) -> _SchemaMediaServerItemDetail | None:
        """
        仅在快照缺少标题时尝试向所属服务查询，保留离线收藏能力。
        """
        if title:
            return None
        try:
            with self.browse() as (reader, options):
                return reader.item_detail(server=self.server, item_id=item_id, **options)
        except Exception:
            return None

    def report(self, payload: _SchemaMediaServerProgressReportRequest) -> _SchemaResponse[_SchemaMediaServerProgressReportResult]:
        """
        复核绑定账号与远端播放会话，向上游传递顺序有效的进度事件。
        """
        userinfo = self.user
        conf = _find_mediaserver_config(payload.server)
        server_type = (conf.type or "").strip().casefold() if conf and conf.type else ""
        raw_cred = get_user_mediaserver_credential(userinfo.username, payload.server, include_invalid=True)
        valid_cred = raw_cred if (raw_cred and not raw_cred.invalid and raw_cred.token) else None
        registry = get_playback_session_registry()
        session, should_skip, allow_userdata_write = registry.begin_progress_event(
            play_session_id=payload.play_session_id,
            user_id=userinfo.sub,
            username=userinfo.username,
            server=payload.server,
            server_type=server_type,
            item_id=payload.item_id,
            media_source_id=payload.media_source_id,
            state=payload.state,
            seq=payload.seq,
            client_id=payload.client_id,
            device_name=payload.device_name,
            platform=payload.platform,
            app_version=payload.app_version,
            play_method=payload.play_method,
        )
        if should_skip:
            sync_mode = resolve_server_sync_mode(server_type, valid_cred, conf.config if conf else None)
            report_mode = _coerce_progress_report_mode("unsupported" if sync_mode == "none" else sync_mode)
            return _SchemaResponse(
                success=True,
                data=_SchemaMediaServerProgressReportResult(
                    reported=True,
                    mode=report_mode,
                    play_session_id=session.play_session_id,
                    needs_account_bind=bool(raw_cred and raw_cred.invalid),
                    detail="过期或重复的播放事件已忽略",
                ),
            )

        outcome = _dispatch_progress_report(
            MediaServerChain(),
            payload,
            username=userinfo.username,
            session=session,
            user_token=valid_cred.token if valid_cred else None,
            allow_userdata_write=allow_userdata_write,
        )
        if outcome.get("token_invalid") and userinfo.username:
            mark_user_mediaserver_credential_invalid(userinfo.username, payload.server)
        reported = bool(outcome.get("reported"))
        registry.record_progress_outcome(
            session,
            state=payload.state,
            seq=payload.seq,
            reported=reported,
            started_sent=bool(outcome.get("started_sent")),
            scrobbled=bool(outcome.get("scrobbled")),
            userdata_written=bool(outcome.get("userdata_written")),
        )
        mode = _coerce_progress_report_mode(outcome.get("mode"))
        needs_bind = bool(outcome.get("needs_account_bind") or outcome.get("token_invalid") or (raw_cred and raw_cred.invalid))
        detail_msg = str(outcome.get("detail") or "") or (
            "媒体服务器账号凭据已失效，请在设置中重新绑定以恢复实时播放会话"
            if outcome.get("token_invalid")
            else None
        )
        result = _SchemaMediaServerProgressReportResult(
            reported=reported,
            mode=mode,
            play_session_id=session.play_session_id,
            needs_account_bind=needs_bind,
            detail=detail_msg,
        )
        return _SchemaResponse(
            success=reported,
            message="" if reported else (detail_msg or "当前媒体服务器未记录播放进度"),
            data=result,
        )


_MediaAccess = _ConfiguredMediaAccess | LocalMediaAccess


def _media_access(server: str | None, user: _SchemaTokenPayload, *, legacy_item: str | None = None,
                  children: bool = False) -> _MediaAccess:
    """
    每次请求只确定一次来源。保留名只交给内建服务，旧播放和选集链接可按成员可见编号解析。

    :param server: 请求明确指定的服务器
    :param user: 已验证的当前账号
    :param legacy_item: 未携带来源的旧链接条目
    :param children: 选集时是否需要子项
    :return: 绑定当前账号的服务访问对象
    """
    provider = LocalMediaAccess.resolve(user, server, legacy_item=legacy_item, children=children)
    return provider or _ConfiguredMediaAccess(server, user)


@router.get(
    "/search",
    summary="搜索已配置媒体服务器中的电影、电视剧和音乐单曲",
    response_model=_SchemaResponse[List[_SchemaMediaServerPlayItem]],
)
def search_library(
    keyword: str = Query(min_length=1, max_length=120),
    type_filter: Optional[List[str]] = Query(default=None, alias="type"),
    limit: int = Query(default=30, ge=1, le=50),
    server: Optional[str] = None,
    library_id: Optional[str] = None,
    _: _SchemaTokenPayload = Depends(require_library),
) -> _SchemaResponse[List[_SchemaMediaServerPlayItem]]:
    """
    使用已配置媒体服务器自身的搜索接口查找电影、电视剧和音乐单曲。

    :param keyword: 搜索关键词
    :param type_filter: 可选业务类型，省略时搜索电影、电视剧和音乐
    :param limit: 最多返回的结果数
    :param server: 可选媒体服务器配置名，限定单一服务器搜索
    :param library_id: 可选媒体库标识，限定单一媒体库内搜索
    :param _: 已验证的访问令牌
    :return: 带海报、服务器来源和本地播放标识的媒体列表
    """
    allowed_types = {MediaType.MOVIE.value, MediaType.TV.value, MediaType.MUSIC.value}
    default_types = [MediaType.MOVIE.value, MediaType.TV.value, MediaType.MUSIC.value]
    selected_types = list(
        dict.fromkeys(value for value in (type_filter or default_types) if value in allowed_types and media_enabled(value))
    )
    if not selected_types:
        return _SchemaResponse(success=True, data=[])
    options = {key: value for key, value in (("server", server), ("library_id", library_id)) if value}
    with media_library_scope(member=_):
        results = MediaServerChain().search_library(keyword, selected_types, limit, **options)
    return _SchemaResponse(success=True, data=results or [])


def _resolve_manifest_strm_url(
    item: _SchemaMediaServerItem,
    path: Optional[Path],
    detail: Optional[_SchemaMediaServerItemDetail],
    media_source_id: Optional[str] = None,
) -> Optional[str]:
    """
    提取当前播放条目可用的无凭据 STRM HTTP(S) 客户端直链地址。

    优先读取本机 STRM 文件中的目标直链，其次采用媒体服务器详情报告的远端 STRM 媒体源，
    最后兼容媒体服务器条目路径本身即为 HTTP(S) STRM 目标的场景。

    :param item: 已解析的媒体服务器条目或文件票据条目
    :param path: 本机可读取的媒体或 STRM 文件路径
    :param detail: 可选媒体服务器完整详情
    :param media_source_id: 可选指定的多版本媒体源标识
    :return: 规范化后的 HTTP(S) 直链地址；非 STRM 或为本地路径时返回 None
    """
    if path is not None and path.suffix.casefold() == ".strm":
        local_direct = _extract_local_strm_direct_url(path)
        if local_direct:
            return local_direct
    if detail and detail.media_sources:
        target_source = next(
            (src for src in detail.media_sources if media_source_id and src.id == media_source_id),
            detail.media_sources[0],
        )
        if target_source.direct_url:
            sanitized = _sanitize_strm_direct_url(target_source.direct_url)
            if sanitized:
                return sanitized
    if item.path and item.path.strip().casefold().startswith(("http://", "https://")):
        return _sanitize_strm_direct_url(item.path)
    return None


def _build_manifest_playback_routes(
    *,
    content_url: str,
    strm_url: Optional[str],
    server_name: Optional[str],
    item_id: str,
    item: _SchemaMediaServerItem,
    path: Optional[Path],
    media_source_id: Optional[str],
    play_session_id: Optional[str],
    userinfo: _SchemaTokenPayload,
) -> list[_SchemaMediaServerPlaybackRoute]:
    """
    为 `stream-info` / `stream-info/music` 构造安全有序的客户端播放路由候选。

    仅在当前用户已绑定该媒体服务器的有效个人令牌时附加局域网/外网直连路由，未绑定用户仅返回代理及无凭据 STRM 路由。
    """
    if not server_name:
        return build_client_playback_routes(content_url=content_url, strm_url=strm_url)
    conf = _find_mediaserver_config(server_name)
    server_type = (conf.type or "").strip().casefold() if conf and conf.type else None
    cred = get_user_mediaserver_credential(userinfo.username, server_name)
    user_token = cred.token if cred and cred.token else None
    session_state = (
        get_playback_session_registry().get_for_stream(
            play_session_id,
            user_id=userinfo.sub,
            server=server_name,
            item_id=item.item_id or item_id,
        )
        if play_session_id
        else None
    )
    upstream_stream_url: Optional[str] = None
    if user_token:
        try:
            src_type, src_val, _ = _playback_source(
                server_name,
                item_id,
                item,
                path,
                media_source_id=media_source_id,
                play_session_id=session_state.upstream_play_session_id if session_state else None,
                user_token=user_token,
            )
            if src_type == "server":
                upstream_stream_url = str(src_val)
        except HTTPException:
            upstream_stream_url = None
    return build_client_playback_routes(
        content_url=content_url,
        strm_url=strm_url,
        server_type=server_type,
        server_config=conf.config if conf else None,
        upstream_stream_url=upstream_stream_url,
        user_token=user_token,
        upstream_headers=session_state.upstream_headers if session_state else None,
    )


def _extract_stream_danmaku_metadata(
    item: _SchemaMediaServerItem,
    path: Optional[Path],
    detail: Optional[_SchemaMediaServerItemDetail],
    resolved_source_id: Optional[str],
) -> tuple[Optional[int], Optional[str], Optional[str], Optional[int]]:
    """
    从已加载的条目与详情中安全提取年份、TMDB 标识、纯文件名与文件大小，不触发额外媒体服务器请求。

    :param item: 媒体服务器条目
    :param path: 可选本地文件路径
    :param detail: 可选媒体服务器详情
    :param resolved_source_id: 解析出的媒体源标识
    :return: ``(year, tmdb_id, file_name, file_size)`` 四元组
    """
    target_source = (
        next(
            (src for src in detail.media_sources if resolved_source_id and src.id == resolved_source_id),
            detail.media_sources[0],
        )
        if detail and detail.media_sources
        else None
    )
    raw_year = detail.year if detail and detail.year is not None else item.year
    parsed_year: Optional[int] = None
    if raw_year is not None and not isinstance(raw_year, bool):
        try:
            parsed_year = int(str(raw_year).strip())
        except ValueError:
            parsed_year = None
    resolved_tmdb_id = (
        str(detail.tmdb_id).strip()
        if detail and detail.tmdb_id
        else (
            str(item.media_id).strip()
            if item.media_source == MediaSource.TMDB and item.media_id
            else None
        )
    ) or None
    safe_file_name: Optional[str] = None
    if path is not None:
        safe_file_name = path.name or None
    elif item.path and not item.path.strip().casefold().startswith(("http://", "https://")):
        safe_file_name = Path(item.path).name or None
    resolved_file_size = target_source.size if target_source and target_source.size is not None else None
    if resolved_file_size is None and path is not None:
        try:
            resolved_file_size = path.stat().st_size
        except OSError:
            resolved_file_size = None
    return parsed_year, resolved_tmdb_id, safe_file_name, resolved_file_size


@router.get(
    "/stream-info",
    summary="查询媒体流与外挂字幕",
    response_model=_SchemaResponse[_SchemaMediaServerStreamInfo],
)
def stream_info(
    itemid: str,
    request: Request,
    server: Optional[str] = None,
    media_source_id: Optional[str] = None,
    userinfo: _SchemaTokenPayload = Depends(require_library),
) -> _SchemaResponse[_SchemaMediaServerStreamInfo]:
    """
    返回当前实例代理的媒体流地址；当条目确认为无内嵌凭据的 HTTP(S) STRM 时同时附带客户端直链地址。

    :param itemid: 媒体服务器条目标识
    :param request: 当前请求，用于构造本实例流地址
    :param server: 可选媒体服务器配置名，精确绑定搜索结果来源
    :param media_source_id: 可选多版本媒体源标识
    :param userinfo: 已验证的访问令牌
    :return: 可供原生播放器读取的媒体流清单
    """
    stream = _media_access(server, userinfo).stream(itemid, history=True)
    return _SchemaResponse(success=True, data=stream.manifest(request, itemid, media_source_id))


@router.post(
    "/stream-info/music",
    summary="查找并返回已入库音乐曲目的流地址",
    response_model=_SchemaResponse[_SchemaMediaServerStreamInfo],
)
def music_stream_info(
    music: _SchemaMediaServerMusicStreamRequest,
    request: Request,
    userinfo: _SchemaTokenPayload = Depends(require_library),
) -> _SchemaResponse[_SchemaMediaServerStreamInfo]:
    """
    将音乐元数据源的曲目身份匹配到媒体服务器中的单曲并返回流与 LRC 歌词。

    :param music: 详情页选中的单曲元数据，不接受专辑或艺术家 ID
    :param request: 当前请求，用于生成当前实例流地址
    :param userinfo: 已验证的访问令牌
    :return: 实际媒体服务器单曲的音频流和可选同名歌词清单
    """
    if not music_enabled():
        raise HTTPException(status_code=403, detail="音乐功能已关闭")
    with media_library_scope(member=userinfo):
        server, item, path = _find_music_stream_item(music)
    itemid = str(item.item_id or item.id or "")
    stream = _media_access(server, userinfo).stream(itemid, history=True)
    return _SchemaResponse(success=True, data=stream.music(request, itemid, music, item, path))


def _trime_session_source(
    server: str, source_id: Optional[str], session: PlaybackSessionState,
) -> tuple[str, set[str]]:
    """
    只向当前配置的飞牛源站转发服务端会话，避免每个 Range 请求重新选版或暴露凭据。

    :param server: 媒体服务器名称
    :param source_id: 可选的显式版本
    :param session: 已核验成员及条目归属的服务端会话
    :return: 经过同源验证的原始流地址和允许的主机
    :raises HTTPException: 版本或源站改变，或上游未返回可用会话
    """
    if source_id and source_id != session.media_source_id:
        raise HTTPException(404, "飞牛播放版本与会话不一致")
    conf = _find_mediaserver_config(server)
    host = str((conf.config or {}).get("host") or "").strip() if conf and conf.type == "trimemedia" else ""
    url = session.upstream_stream_url or ""
    if host and "://" not in host:
        host = "http://" + host
    try:
        if not host or not url or _stream_origin(url) != _stream_origin(host):
            raise HTTPException(502, "飞牛播放地址不可用，请重新打开影片")
    except ValueError as exc:
        raise HTTPException(502, "飞牛服务地址异常") from exc
    hosts = _configured_stream_hosts(None, include_media_servers=True)
    target = _validate_stream_url(url, configured_hosts=hosts)
    return target, hosts


@router.api_route(
    "/stream",
    methods=["GET", "HEAD"],
    summary="流式读取已入库媒体",
    name="stream_item_content",
    dependencies=[Depends(watch_segment, scope="function")],
    response_class=StreamingResponse,
    response_model=None,
    responses={
        206: {"description": "部分媒体内容"},
        416: {"model": _SchemaResponse[None], "description": "字节范围无效"},
    },
)
def stream_item_content(
    itemid: str,
    request: Request,
    server: Optional[str] = None,
    media_source_id: Optional[str] = None,
    play_session_id: Optional[str] = None,
    userinfo: _SchemaTokenPayload = Depends(require_library_stream),
) -> StreamingResponse:
    """
    媒体服务器条目优先代理原始流，明确不支持时回退本地；文件票据只读本地。
    同时支持 `GET` 分块传输与 `HEAD` 元数据/Range 探测，确保本地音视频边加载边播放。

    :param itemid: 媒体服务器条目标识
    :param request: 当前请求，包含可选 Range 头
    :param server: 可选媒体服务器配置名，精确绑定搜索结果来源
    :param media_source_id: 可选指定的多版本媒体源标识
    :param play_session_id: 可选本次播放会话标识，用于向同源媒体服务器透传会话头
    :param userinfo: 已验证的访问令牌
    :return: 本地文件或受控 STRM 上游流式响应
    """
    return _media_access(server, userinfo).stream(itemid).content(request, itemid, media_source_id, play_session_id)


@router.get(
    "/chapter-image",
    summary="代理读取章节缩略图",
    name="mediaserver_chapter_image",
    response_class=StreamingResponse,
    response_model=None,
    responses={
        404: {"model": _SchemaResponse[None], "description": "章节缩略图不存在"},
    },
)
def stream_chapter_image(
    itemid: str,
    index: int,
    request: Request,
    userinfo: _SchemaTokenPayload = Depends(require_library_image),
    server: Optional[str] = None,
) -> StreamingResponse:
    """
    代理媒体服务器的章节缩略图，避免把上游凭据传给客户端。

    图片由客户端图片加载器直接请求，因此复用资源 Cookie 鉴权，与 `/system/img` 保持一致。

    :param itemid: 媒体服务器条目标识
    :param index: 章节图片索引，本地库用负数表示作品图片或分库封面
    :param request: 当前请求
    :param server: 可选媒体服务器配置名，精确绑定搜索结果来源
    :param userinfo: 已验证的资源令牌
    :return: 章节缩略图流式响应
    :raises HTTPException: 章节缩略图不存在时返回 404
    """
    access = _media_access(server, userinfo)
    if isinstance(access, LocalMediaAccess) and index == access.cover_index:
        return access.cover(itemid)
    return access.stream(itemid).preview(request, itemid, index)


@router.get(
    "/stream-subtitle",
    summary="流式读取同名外挂字幕",
    name="stream_item_subtitle",
    response_class=StreamingResponse,
    response_model=None,
    responses={
        206: {"description": "部分字幕内容"},
        416: {"model": _SchemaResponse[None], "description": "字节范围无效"},
    },
)
def stream_item_subtitle(
    itemid: str,
    subtitle_id: str,
    request: Request,
    userinfo: _SchemaTokenPayload = Depends(require_library),
    server: Optional[str] = None,
) -> StreamingResponse:
    """
    读取影片同目录外挂字幕或代理媒体服务器托管的外挂字幕流。

    :param itemid: 媒体服务器条目标识
    :param subtitle_id: 字幕文件名或 `ms:` 前缀的服务端字幕标识
    :param request: 当前请求，包含可选 Range 头
    :param server: 可选媒体服务器配置名，精确绑定搜索结果来源
    :param userinfo: 已验证的访问令牌
    :return: 字幕文件流式响应
    :raises HTTPException: 字幕不存在或不属于当前影片时返回 404
    """
    return _media_access(server, userinfo).stream(itemid).subtitle(request, itemid, subtitle_id)


@router.get(
    "/stream-lyrics",
    summary="流式读取音乐同名 LRC 歌词",
    name="stream_item_lyrics",
    response_class=StreamingResponse,
    response_model=None,
)
def stream_item_lyrics(
    itemid: str,
    request: Request,
    userinfo: _SchemaTokenPayload = Depends(require_library),
    server: Optional[str] = None,
    media_source_id: Optional[str] = None,
) -> StreamingResponse:
    """
    只读取当前音频同目录且基础文件名一致的 LRC 歌词。

    :param itemid: 媒体服务器条目标识或当前用户的单文件票据
    :param request: 当前请求，包含可选 Range 头
    :param server: 可选媒体服务器配置名，精确绑定搜索结果来源
    :param userinfo: 已验证的访问令牌
    :param media_source_id: 本地库成员当前选择的歌曲版本
    :return: UTF-8 文本歌词的流式响应
    :raises HTTPException: 歌词不存在或条目不是音频时返回 404
    """
    return _media_access(server, userinfo).stream(itemid).lyrics(request, itemid, media_source_id)


@router.get(
    "/episodes",
    summary="查询电视剧全部可播放单集",
    response_model=_SchemaResponse[dict[int, dict[int, str]]],
)
def episode_ids(
    itemid: str,
    _: _SchemaTokenPayload = Depends(require_library),
    server: Optional[str] = None,
) -> _SchemaResponse[dict[int, dict[int, str]]]:
    """
    按媒体服务器的季集编号返回所有已入库单集的条目标识。

    :param itemid: 媒体服务器中的电视剧系列条目标识
    :param server: 可选媒体服务器配置名，精确绑定搜索结果来源
    :param _: 已验证的访问令牌
    :return: 季号到集号及其可播放条目标识的映射
    """
    source = _media_access(server, _, legacy_item=itemid, children=True)
    return _SchemaResponse(success=True, data=source.episodes(itemid))


@router.get(
    "/episode-metadata",
    summary="查询已入库电视剧单季的集展示信息",
    response_model=_SchemaResponse[list[_SchemaTmdbEpisode]],
)
def episode_metadata(
    itemid: str,
    season: int = Query(ge=0),
    server: Optional[str] = None,
    _: _SchemaTokenPayload = Depends(require_library),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[list[_SchemaTmdbEpisode]]:
    """
    沿用已入库系列的明确 TMDB 身份补充集海报、名称和简介，不按标题猜测作品。

    :param itemid: 媒体服务器中的系列条目标识
    :param season: 媒体服务器的原生季号，0 表示特别篇
    :param server: 搜索结果提供的媒体服务器配置名称
    :param _: 已验证的访问令牌
    :param page: 兼容分页参数，省略时返回该季全部展示信息
    :param count: 兼容分页大小，由统一响应路由处理显式分页窗口
    :return: 该季的可选展示信息；缺少明确 TMDB 身份时为空，不改变可播放集映射
    :raises HTTPException: 系列条目不存在时返回 404
    """
    item = _media_access(server, _, legacy_item=itemid).identity(itemid)
    source, media_id = resolve_media_identity(media=item)
    if source != MediaSource.TMDB or not media_id or not media_id.isdigit():
        return _SchemaResponse(success=True, data=[])
    episodes = TmdbChain().tmdb_episodes(tmdbid=int(media_id), season=season)
    return _SchemaResponse(success=True, data=episodes)


@router.get(
    "/episodes/{itemid}/{season}",
    summary="查询电视剧单集条目标识",
    response_model=_SchemaResponse[dict[int, str]],
)
def season_episode_ids(
    itemid: str,
    season: int,
    _: _SchemaTokenPayload = Depends(require_library),
    server: Optional[str] = None,
) -> _SchemaResponse[dict[int, str]]:
    """
    按电视剧系列条目和季号返回可播放单集的媒体服务器 ID。

    :param itemid: 媒体服务器中的电视剧系列条目标识
    :param season: 季号，特别篇使用 0
    :param server: 可选媒体服务器配置名，精确绑定搜索结果来源
    :param _: 已验证的访问令牌
    :return: 集数到已入库单集条目标识的映射
    """
    source = _media_access(server, _, legacy_item=itemid, children=True)
    return _SchemaResponse(success=True, data=source.episodes(itemid, season).get(season, {}))


# 最新入库和继续观看均读取用户状态；普通展示投影不额外查询播放信息。
_CARD_QUERY = MediaServerQueryOptions(fields=frozenset({MediaServerField.YEAR, MediaServerField.IMAGES, MediaServerField.LINK}))
_RESUME_QUERY = _CARD_QUERY.with_fields(MediaServerField.USER_STATE)
_LATEST_QUERY = _CARD_QUERY.with_fields(MediaServerField.USER_STATE)
_LIBRARY_QUERY = MediaServerQueryOptions(fields=frozenset({
    MediaServerField.PATH, MediaServerField.IMAGES, MediaServerField.COUNTS, MediaServerField.LINK,
}))


def _require_mediaserver_result(result: Optional[List[Any]]) -> List[Any]:
    """
    保留媒体服务器成功空列表，并把提供方失败转换为明确的网关错误。
    """
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="媒体服务器请求失败",
        )
    return result


@router.get(
    "/play/{itemid:path}",
    summary="在线播放",
    response_model=_SchemaResponse[_SchemaMediaServerPlayData],
)
def play_item(
    itemid: str, _: _SchemaTokenPayload = Depends(require_library), server: Optional[str] = None,
) -> _SchemaResponse[dict[str, Any]]:
    """
    在已授权的媒体库中解析规范条目编号及播放地址，兼容未携带来源的旧链接。

    :param itemid: 当前条目或合并前的兼容编号
    :param _: 已验证成员身份
    :param server: 已入库状态返回的媒体服务名称，指定时不跨服务回退
    :return: 播放页面或未找到的业务响应
    """
    if not itemid:
        return _SchemaResponse(success=False, message="参数错误")
    return _media_access(server, _, legacy_item=itemid).play(itemid)


@router.get(
    "/exists",
    summary="查询本地是否存在（数据库）",
    response_model=_SchemaResponse[_SchemaMediaServerExistsData],
)
async def exists_local(
    title: Optional[str] = None,
    year: Optional[str] = None,
    mtype: Optional[str] = None,
    media_source: Optional[MediaSource] = None,
    media_id: Optional[str] = None,
    season: Optional[int] = None,
    service: MediaServerQueryService = Depends(get_mediaserver_query_service),
    _: _SchemaTokenPayload = Depends(require_operation_token("library.exists")),
) -> Any:
    """
    判断本地是否存在
    """
    if bool(media_source) != bool(media_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="media_source 和 media_id 必须同时提供",
        )
    meta = MetaInfo(title) if title else None
    if season is None:
        season = meta.begin_season if meta else None
    # 返回对象
    ret_info = {}
    # 本地数据库是否存在（已禁用或已移除的外部媒体服务器缓存不参与命中）
    enabled_servers = get_enabled_external_mediaservers()
    if enabled_servers is not None and not enabled_servers:
        found = None
    else:
        find_kwargs: dict[str, Any] = {
            "title": meta.name if meta else None,
            "year": year,
            "mtype": mtype,
            "media_source": media_source,
            "media_id": media_id,
            "season": season,
        }
        if enabled_servers is not None:
            find_kwargs["servers"] = enabled_servers
        found = await service.find_item(**find_kwargs)
    if not found and getattr(_, "sub", None):
        kind = MediaType.from_agent(mtype or "") or next((t for t in MediaType if t.value == mtype), None)
        target = MediaStatusQuery(title=meta.name if meta else None, year=year, mtype=kind,
                                  media_source=media_source, media_id=media_id, season=season)
        rows = await member_candidates(_, {media_id} if media_id else set(), {target.title} if target.title else set())
        if local := match_library_candidate(target, rows):
            ret_info = {"id": local.item_id, "server": local.server}
    if found and found.item_id:
        ret_info = {"id": found.item_id}
        # 条目标识只在所属服务器内唯一；旧缓存缺少服务器名称时省略该键，不输出空值
        if found.server:
            ret_info["server"] = found.server
    return _SchemaResponse(success=True, data={"item": ret_info})


@router.post(
    "/exists_remote",
    summary="查询已存在的剧集信息（媒体服务器）",
    response_model=_SchemaMediaServerExistingEpisodes,
)
def exists(media_in: _SchemaMediaInfo, _: _SchemaTokenPayload = Depends(require_library)) -> Any:
    """
    根据媒体信息查询媒体库已存在的剧集信息
    """
    # 转化为媒体信息对象
    mediainfo = MediaInfo()
    mediainfo.from_dict(media_in.model_dump())
    with media_library_scope(member=_):
        if available(_) or member_library_restricted():
            try:
                existsinfo = DownloadChain().existing_media(mediainfo)
            except MediaServerQueryError as exc:
                raise HTTPException(503, "媒体库查询未完成，请稍后重试") from exc
        else:
            existsinfo = MediaServerChain().media_exists(
                mediainfo=mediainfo, query=MEDIA_SERVER_EXISTENCE_QUERY
            )
    if not existsinfo:
        return {}
    seasons = existsinfo.seasons or {}
    if media_in.season is not None:
        return {media_in.season: seasons.get(media_in.season) or []}
    return seasons


@router.post(
    "/notexists",
    summary="查询媒体库缺失信息（媒体服务器）",
    response_model=List[_SchemaNotExistMediaInfo],
    openapi_extra={COLLECTION_PAGINATION_OPENAPI_KEY: True},
)
def not_exists(
    media_in: _SchemaMediaInfo, _: _SchemaTokenPayload = Depends(require_library),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    根据媒体信息查询缺失电影/剧集，媒体类型兼容英文与中文值
    """
    # 媒体信息
    meta = MetaInfo(title=media_in.title or "")
    mtype = MediaType.from_agent(media_in.type) or MediaType(media_in.type) if media_in.type else None
    if mtype:
        meta.type = mtype
    if media_in.season is not None:
        meta.begin_season = media_in.season
        meta.type = MediaType.TV
    if media_in.year:
        meta.year = media_in.year
    # 转化为媒体信息对象
    mediainfo = MediaInfo()
    # 复用已解析的类型，避免领域对象再次将 Agent 英文值按中文枚举解析。
    mediainfo.from_dict({**media_in.model_dump(), "type": mtype})
    try:
        with media_library_scope(member=_):
            exist_flag, no_exists = DownloadChain().get_no_exists_info(
                meta=meta, mediainfo=mediainfo, raise_on_query_failure=True,
            )
    except MediaServerQueryError as exc:
        raise HTTPException(503, "媒体库查询未完成，请稍后重试") from exc
    media_source, media_id = resolve_media_identity(media=mediainfo)
    mediakey = build_media_key(media_source, media_id)
    if mediainfo.type in {MediaType.MOVIE, MediaType.MUSIC}:
        # 电影和音乐都是原子存在性结果；专辑内部曲目完整性由下载入口校验。
        return [] if exist_flag else [NotExistMediaInfo()]
    elif no_exists and no_exists.get(mediakey):
        # 电视剧返回缺失的剧集
        return list(no_exists.get(mediakey).values())
    return []


def _browse_user_options(username: Optional[str], server: str) -> dict[str, Any]:
    """
    选择当前用户的浏览身份，已绑定但失效时禁止回退配置账号。

    :param username: 当前已认证 MoviePilot 用户名
    :param server: 目标媒体服务器配置名
    :return: 可传递给媒体查询链的用户名、可选绑定令牌及已持久化的远端用户标识
    :raises HTTPException: 已绑定凭据失效或无法解密时
    """
    credential = get_user_mediaserver_credential(username, server, include_invalid=True)
    if credential is None:
        return {"username": username}
    if credential.invalid or not credential.token:
        raise HTTPException(status_code=403, detail="媒体服务器账号绑定已失效，请重新绑定")
    options: dict[str, Any] = {"username": credential.remote_username, "user_token": credential.token}
    remote_user_id = getattr(credential, "remote_user_id", None)
    if remote_user_id:
        options["remote_user_id"] = remote_user_id
    return options


@router.post("/played", summary="修改当前账号已播放状态", response_model=_SchemaResponse[bool])
def set_played(
    body: _SchemaMediaServerPlayedRequest,
    userinfo: _SchemaTokenPayload = Depends(require_library),
) -> _SchemaResponse[bool]:
    """
    使用当前用户的有效绑定凭据标记或取消已播放，不伪造播放会话与时长。

    :param body: 服务器、条目标识和目标状态
    :param userinfo: 当前已认证 MoviePilot 用户
    :return: 成功回执，data 为目标状态，取消时合法返回 False
    :raises HTTPException: 未绑定账号或媒体服务器未确认写入时
    """
    _media_access(body.server, userinfo).set_played(body.item_id, body.played)
    return _SchemaResponse(success=True, data=body.played)


@router.post("/delete", summary="删除媒体服务器条目", response_model=_SchemaResponse[bool])
def delete_item(
    body: _SchemaMediaServerDeleteRequest,
    userinfo: _SchemaTokenPayload = Depends(require_library),
    favorite_service: Optional[MediaServerFavoriteService] = Depends(get_optional_mediaserver_favorite_service),
) -> _SchemaResponse[bool]:
    """
    同步删除媒体服务器中的指定媒体条目，确认删除后清理本地缓存与失效收藏记录。

    已绑定个人媒体服务器账号时严格使用该绑定令牌；未绑定时仅允许超级管理员使用实例配置凭据执行。

    :param body: 目标媒体服务器与条目标识
    :param userinfo: 当前已认证 MoviePilot 用户
    :param favorite_service: 可选收藏用例服务，用于清理已删除条目的失效收藏
    :return: 确认删除时返回 `success=True, data=True`
    :raises HTTPException: 凭据失效、权限不足、条目不存在或服务端未确认删除时
    """
    _media_access(body.server, userinfo).delete(body.item_id)

    if favorite_service is not None:
        try:
            favorite_service.remove_item_favorites(body.server, body.item_id)
        except Exception as err:
            logger.warning(f"清理已删除媒体条目的收藏记录失败（{body.server}/{body.item_id}）：{err}")
    return _SchemaResponse(success=True, data=True)


def _stamp_favorite_flags(
    items: List[Any],
    *,
    server: str,
    user_id: Optional[int],
    favorite_service: Optional[MediaServerFavoriteService],
) -> None:
    """
    使用单次批量查询为卡片列表回填当前登录用户的收藏状态，不引入逐条查询开销。

    :param items: 媒体浏览卡片或播放卡片列表
    :param server: 默认媒体服务器配置名
    :param user_id: 当前登录用户主键
    :param favorite_service: 可选收藏用例服务
    """
    if not items or favorite_service is None or not user_id:
        return
    try:
        fav_keys = favorite_service.list_favorite_keys(user_id, server=server)
    except MediaServerFavoriteError:
        return
    for item in items:
        item_server = getattr(item, "server", None) or server
        item_id = getattr(item, "item_id", None) or getattr(item, "id", None)
        if item_server and item_id is not None:
            item.favorite = (str(item_server), str(item_id)) in fav_keys


def _enrich_favorite_play_item(
    record: MediaServerFavoriteRecord,
    *,
    chain: MediaServerChain,
    username: Optional[str],
) -> _SchemaMediaServerPlayItem:
    """
    将收藏表记录补充为与 `/latest` 一致的播放卡片模型，并实时读取图片与未看集数。

    :param record: 数据库收藏记录快照
    :param chain: 媒体服务器业务链
    :param username: 当前登录用户名，用于选用个人媒体服务器绑定凭据
    :return: 填充实时观看状态（服务器离线时回退快照）的卡片模型
    """
    detail: Optional[_SchemaMediaServerItemDetail] = None
    try:
        detail = chain.item_detail(
            server=record.server,
            item_id=record.item_id,
            **_browse_user_options(username, record.server),
        )
    except Exception:
        detail = None
    if detail is not None:
        item_type = detail.item_type or record.item_type
        media_type = detail.media_type or record.media_type or item_type
        return _SchemaMediaServerPlayItem(
            id=detail.item_id or record.item_id,
            item_id=detail.item_id or record.item_id,
            server=detail.server or record.server,
            server_type=detail.server_type or record.server_type,
            title=detail.title or record.title,
            subtitle=detail.subtitle,
            year=detail.year if detail.year is not None else record.year,
            type=media_type,
            item_type=item_type,
            played=detail.played,
            unplayed_count=detail.unplayed_count,
            image=detail.poster or detail.thumb or detail.backdrop,
            backdrop=detail.backdrop or detail.thumb,
            genres=list(detail.genres) if detail.genres else None,
            link=detail.play_url or record.link,
            percent=detail.played_percentage,
            use_cookies=detail.use_cookies if detail.use_cookies is not None else record.use_cookies,
            favorite=True,
        )
    return _SchemaMediaServerPlayItem(
        id=record.item_id,
        item_id=record.item_id,
        server=record.server,
        server_type=record.server_type,
        title=record.title,
        year=record.year,
        type=record.media_type or record.item_type,
        item_type=record.item_type,
        link=record.link,
        use_cookies=record.use_cookies,
        favorite=True,
    )


def _favorite_cards(
    service: MediaServerFavoriteService, user: _SchemaTokenPayload, server: Optional[str], page: int, count: int,
) -> list[_SchemaMediaServerPlayItem]:
    """
    先按成员可见性补齐当前页，再向服务取卡片。每个来源在请求结束时释放，不复用其他账号的授权。
    """
    sources: dict[str, _MediaAccess] = {}

    def source(name: str) -> _MediaAccess:
        """
        只为实际出现的来源创建访问对象，同一页的不同条目共用目录和历史。
        """
        if name not in sources:
            sources[name] = _media_access(name, user)
        return sources[name]

    if server and not source(server).filter_favorites:
        records = service.list_favorites(user.sub, server=server, page=page, count=count)
    else:
        visible: list[MediaServerFavoriteRecord] = []
        offset = (page - 1) * count
        cursor = 1
        while len(visible) < offset + count:
            batch = service.list_favorites(user.sub, server=server, page=cursor, count=100)
            visible.extend(record for record in batch if source(record.server).visible(record.item_id))
            if len(batch) < 100:
                break
            cursor += 1
        records = visible[offset:offset + count]
    selected: dict[str, list[str]] = {}
    for record in records:
        selected.setdefault(record.server, []).append(record.item_id)
    for name, keys in selected.items():
        reader = source(name)
        if isinstance(reader, LocalMediaAccess):
            reader.load_favorite_cards(tuple(keys))
    return [source(record.server).favorite_card(record) for record in records]


@router.get("/favorites", summary="当前用户收藏的媒体库条目", response_model=List[_SchemaMediaServerPlayItem])
def list_favorites(
    server: Optional[str] = None,
    count: int = Query(default=20, ge=1, le=100),
    page: int = Query(default=1, ge=1),
    userinfo: _SchemaTokenPayload = Depends(require_library),
    favorite_service: MediaServerFavoriteService = Depends(get_mediaserver_favorite_service),
) -> List[_SchemaMediaServerPlayItem]:
    """
    按收藏时间倒序返回当前用户的收藏列表，并实时补齐签名海报与剧集未看集数。

    :param server: 可选媒体服务器配置名称过滤
    :param count: 单页数量上限
    :param page: 1 基分页页码
    :param userinfo: 当前已认证 MoviePilot 用户
    :param favorite_service: 收藏用例服务
    :return: 与 `/latest` 结构一致的媒体卡片列表
    """
    try:
        return _favorite_cards(favorite_service, userinfo, server, page, count)
    except MediaServerFavoriteError as err:
        raise HTTPException(status_code=err.status, detail=str(err)) from err


@router.get("/favorites/status", summary="查询单个条目是否已收藏", response_model=_SchemaResponse[bool])
def get_favorite_status(
    server: str = Query(..., min_length=1, max_length=120),
    item_id: str = Query(..., min_length=1, max_length=200),
    userinfo: _SchemaTokenPayload = Depends(require_library),
    favorite_service: MediaServerFavoriteService = Depends(get_mediaserver_favorite_service),
) -> _SchemaResponse[bool]:
    """
    返回当前登录用户是否已收藏指定媒体服务器条目。

    :param server: 媒体服务器配置名称
    :param item_id: 媒体服务器条目标识
    :param userinfo: 当前已认证 MoviePilot 用户
    :param favorite_service: 收藏用例服务
    :return: data 为收藏状态布尔值
    """
    item_id = _media_access(server, userinfo).favorite_id(item_id)
    try:
        favorited = favorite_service.is_favorite(userinfo.sub, server, item_id)
    except MediaServerFavoriteError as err:
        raise HTTPException(status_code=err.status, detail=str(err)) from err
    return _SchemaResponse(success=True, data=favorited)


@router.post("/favorite", summary="收藏或取消收藏媒体库条目", response_model=_SchemaResponse[bool])
def set_favorite(
    body: _SchemaMediaServerFavoriteRequest,
    userinfo: _SchemaTokenPayload = Depends(require_library),
    favorite_service: MediaServerFavoriteService = Depends(get_mediaserver_favorite_service),
) -> _SchemaResponse[bool]:
    """
    将指定媒体服务器条目标记为当前用户的收藏或取消收藏，持久化到独立收藏表。

    :param body: 收藏请求体（server、item_id、favorite 及可选元数据快照）
    :param userinfo: 当前已认证 MoviePilot 用户
    :param favorite_service: 收藏用例服务
    :return: data 为更新后的目标收藏状态
    """
    title = body.title
    server_type = body.server_type
    item_type = body.item_type
    media_type = body.media_type
    year = body.year
    link = body.link
    use_cookies = body.use_cookies
    source = _media_access(body.server, userinfo)
    target_item_id = source.favorite_id(body.item_id, removing=not body.favorite)
    if body.favorite and (detail := source.favorite_detail(target_item_id, title)) is not None:
        title = detail.title
        server_type = server_type or detail.server_type
        item_type = item_type or detail.item_type
        media_type = media_type or detail.media_type
        year = year or (str(detail.year) if detail.year is not None else None)
        link = link or detail.play_url
        if use_cookies is None:
            use_cookies = detail.use_cookies
    try:
        result = favorite_service.set_favorite(
            userinfo.sub,
            server=body.server,
            item_id=target_item_id,
            favorite=body.favorite,
            title=title,
            server_type=server_type,
            item_type=item_type,
            media_type=media_type,
            year=year,
            link=link,
            use_cookies=use_cookies,
        )
        if not body.favorite and target_item_id != body.item_id:
            favorite_service.set_favorite(userinfo.sub, server=body.server, item_id=body.item_id, favorite=False)
    except MediaServerFavoriteError as err:
        raise HTTPException(status_code=err.status, detail=str(err)) from err
    return _SchemaResponse(success=True, data=result)


@router.get("/latest", summary="最新入库条目", response_model=List[_SchemaMediaServerPlayItem])
def latest(
    server: str,
    count: Optional[int] = 20,
    page: Optional[int] = None,
    userinfo: _SchemaTokenPayload = Depends(require_operation_token("library.latest")),
    favorite_service: Optional[MediaServerFavoriteService] = Depends(get_optional_mediaserver_favorite_service),
) -> Any:
    """
    获取媒体服务器最新入库条目；传入 `page` 时按 `count` 分页切片返回，支持客户端无限滚动加载。

    观看状态优先使用当前用户绑定的媒体服务器账号，缺失的未看集数保持 None。
    """
    result_items = _media_access(server, userinfo).latest(count, page)
    _stamp_favorite_flags(
        result_items, server=server, user_id=getattr(userinfo, "sub", None), favorite_service=favorite_service,
    )
    return result_items


# 继续观看栏目仅展示影视内容，过滤所有音乐及音频播放条目。
_MUSIC_PLAY_ITEM_TYPES = frozenset(
    {"audio", "musicalbum", "musicartist", "music", "track", "album", "song", "音频"}
)


def _is_music_play_item(item: _SchemaMediaServerPlayItem) -> bool:
    """
    判断继续观看返回的条目是否属于音乐或音频内容。

    :param item: 媒体服务器返回的续播条目
    :return: 属于音乐条目时返回 True
    """
    media_type = str(getattr(item, "type", None) or "").strip()
    item_type = str(getattr(item, "item_type", None) or "").strip().casefold()
    server_type = str(getattr(item, "server_type", None) or "").strip().casefold()
    return (
        media_type == MediaType.MUSIC.value
        or media_type.casefold() in _MUSIC_PLAY_ITEM_TYPES
        or item_type in _MUSIC_PLAY_ITEM_TYPES
        or server_type == "navidrome"
    )


@router.get("/playing", summary="正在播放条目", response_model=List[_SchemaMediaServerPlayItem])
def playing(
    server: str,
    count: Optional[int] = 12,
    userinfo: _SchemaTokenPayload = Depends(require_library),
    favorite_service: Optional[MediaServerFavoriteService] = Depends(get_optional_mediaserver_favorite_service),
) -> Any:
    """
    获取媒体服务器继续观看的影视条目；已绑定个人账号时严格使用绑定令牌，未绑定时按用户名回退。

    音乐及音频播放条目不会出现在继续观看栏目中。
    """
    with _media_access(server, userinfo).browse() as (reader, user_options):
        result_items = _require_mediaserver_result(
            reader.playing(
                server=server,
                count=count,
                query=_RESUME_QUERY,
                **user_options,
            )
        )
    result_items = [item for item in result_items if not _is_music_play_item(item)]
    _stamp_favorite_flags(
        result_items,
        server=server,
        user_id=getattr(userinfo, "sub", None),
        favorite_service=favorite_service,
    )
    return result_items


@router.get("/library", summary="媒体库列表", response_model=List[_SchemaMediaServerLibrary])
def library(
    server: str,
    hidden: Optional[bool] = False,
    userinfo: _SchemaTokenPayload = Depends(require_library),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    获取媒体服务器媒体库列表；已绑定个人账号时严格使用绑定令牌，未绑定时按用户名回退。
    """
    with _media_access(server, userinfo).browse() as (reader, user_options):
        return _require_mediaserver_result(
            reader.librarys(
                server=server,
                hidden=hidden if hidden is not None else False,
                query=_LIBRARY_QUERY,
                **user_options,
            )
        )


@router.get("/wallpapers", summary="当前用户可见的媒体库壁纸", response_model=list[str])
def member_wallpapers(
    response: Response, user: _SchemaTokenPayload = Depends(require_library),
    page: CompatiblePageParam = None, count: CompatibleCountParam = None,
) -> list[str]:
    """
    与匿名登录页的全局缓存隔离。其他壁纸来源和没有本地图片的账号沿用已有来源。

    :param response: 禁止缓存成员专属图片列表的响应
    :param user: 已验证的成员身份
    :param page: 可选页码，由响应路由统一分页
    :param count: 可选每页数量，由响应路由统一分页
    :return: 当前成员可用的壁纸地址
    """
    response.headers["Cache-Control"] = "private, no-store"
    if get_chain_runtime_config_snapshot().wallpaper == "mediaserver":
        with media_library_scope(member=user):
            config = get_builtin_media_config()
            if config and config.name and config.enabled:
                images = MediaServerChain().get_latest_wallpapers(server=config.name, count=10)
                if images:
                    return images
    return WallpaperHelper().get_wallpapers()


@router.get(
    "/browse",
    summary="分页浏览媒体服务器媒体库内容",
    response_model=_SchemaResponse[_SchemaMediaServerBrowsePage],
)
def browse_library(
    server: str,
    library_id: Optional[str] = None,
    parent_id: Optional[str] = None,
    item_type: Optional[str] = None,
    genre: Optional[str] = None,
    year: Optional[int] = None,
    played_filter: Optional[str] = None,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = None,
    keyword: Optional[str] = None,
    start_index: int = Query(default=0, ge=0),
    limit: int = Query(default=30, ge=1, le=100),
    userinfo: _SchemaTokenPayload = Depends(require_library),
    favorite_service: Optional[MediaServerFavoriteService] = Depends(get_optional_mediaserver_favorite_service),
) -> _SchemaResponse[_SchemaMediaServerBrowsePage]:
    """
    按统一契约分页浏览媒体服务器媒体库，支持筛选、排序和库内搜索。

    :param server: 媒体服务器配置名称
    :param library_id: 可选媒体库标识
    :param parent_id: 可选父目录标识
    :param item_type: 可选维度或媒体类型过滤
    :param genre: 可选风格过滤
    :param year: 可选年份过滤
    :param played_filter: 可选观看状态过滤（played / unplayed）
    :param sort_by: 排序字段（date_created / premiere_date / rating / name / random）
    :param sort_order: 排序方向（asc / desc）
    :param keyword: 可选关键词搜索
    :param start_index: 零基分页偏移
    :param limit: 单页数量上限
    :param userinfo: 已验证的访问令牌
    :param favorite_service: 可选收藏用例服务，用于批量回填当前用户收藏状态
    :return: 分页浏览结果
    """
    with _media_access(server, userinfo).browse(paged=True) as (reader, user_options):
        page = reader.browse_items(
            server=server,
            library_id=library_id,
            parent_id=parent_id,
            item_type=item_type,
            genre=genre,
            year=year,
            played_filter=played_filter,
            sort_by=sort_by,
            sort_order=sort_order,
            keyword=keyword,
            start_index=start_index,
            limit=limit,
            **user_options,
        )
    if page is None:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="媒体服务器浏览请求失败")
    _stamp_favorite_flags(
        page.items,
        server=server,
        user_id=getattr(userinfo, "sub", None),
        favorite_service=favorite_service,
    )
    return _SchemaResponse(success=True, data=page)


@router.get(
    "/browse/index",
    summary="查询按名称排序的媒体库首字母索引",
    response_model=_SchemaResponse[_SchemaMediaServerBrowseIndex],
)
def browse_library_index(
    query: Annotated[_SchemaMediaServerBrowseIndexQuery, Query()],
    response: Response,
    userinfo: _SchemaTokenPayload = Depends(require_library),
) -> _SchemaResponse[_SchemaMediaServerBrowseIndex]:
    """
    返回当前账号在全库筛选结果中可见的字母和跳转位置。

    :param query: 与媒体库分页相同的范围及筛选条件
    :param response: 响应对象，用于禁止跨账号 HTTP 缓存
    :param userinfo: 已验证的当前账号
    :return: 媒体库名称索引
    """
    try:
        with _media_access(query.server, userinfo).browse(paged=True) as (reader, user_options):
            index = reader.browse_index(
                query, account=userinfo.sub or userinfo.username or "",
                **user_options,
            )
    except MediaServerBrowseIndexUnavailable as err:
        raise HTTPException(status_code=502, detail="媒体服务器索引请求失败") from err
    if index is None:
        raise HTTPException(status_code=404, detail="媒体服务器未提供名称索引")
    response.headers["Cache-Control"] = "private, no-store"
    return _SchemaResponse(success=True, data=index)


@router.get(
    "/filters",
    summary="查询媒体库可用的筛选与排序选项",
    response_model=_SchemaResponse[_SchemaMediaServerFilterOptions],
)
def library_filters(
    server: str,
    library_id: Optional[str] = None,
    userinfo: _SchemaTokenPayload = Depends(require_library),
) -> _SchemaResponse[_SchemaMediaServerFilterOptions]:
    """
    返回指定媒体服务器媒体库支持的风格、年份和排序键列表。

    :param server: 媒体服务器配置名称
    :param library_id: 可选媒体库标识
    :param userinfo: 已验证的访问令牌
    :return: 可用筛选项模型
    """
    with _media_access(server, userinfo).browse() as (reader, user_options):
        options = reader.filter_options(
            server=server, library_id=library_id, **user_options
        )
    return _SchemaResponse(
        success=True,
        data=options
        or _SchemaMediaServerFilterOptions(
            sort_options=["date_created", "premiere_date", "rating", "name"]
        ),
    )


@router.get(
    "/detail",
    summary="查询媒体服务器单个条目完整详情",
    response_model=_SchemaResponse[_SchemaMediaServerItemDetail],
)
def item_detail(
    itemid: str,
    server: Optional[str] = None,
    userinfo: _SchemaTokenPayload = Depends(require_library),
    favorite_service: Optional[MediaServerFavoriteService] = Depends(get_optional_mediaserver_favorite_service),
) -> _SchemaResponse[_SchemaMediaServerItemDetail]:
    """
    返回电影、剧集、季、集或音乐条目的完整详情（含多版本、分卷与音轨字幕轨道），并附带当前用户的收藏状态。

    :param itemid: 媒体服务器条目标识；Emby/Jellyfin 切换版本时可传该版本自身的条目标识以读取其分卷
    :param server: 可选媒体服务器配置名称；省略时依次查询已启用服务器
    :param userinfo: 已验证的访问令牌
    :param favorite_service: 可选收藏服务，用于回填当前用户收藏标记
    :return: 条目完整详情
    :raises HTTPException: 未找到条目时返回 404
    """
    with media_library_scope(member=userinfo):
        servers = [server] if server else [c.name for c in get_mediaserver_configs() if c.name]
    for server_name in servers:
        try:
            with _media_access(server_name, userinfo).browse() as (reader, user_options):
                detail = reader.item_detail(
                    server=server_name, item_id=itemid, **user_options
                )
        except HTTPException as exc:
            if not server and exc.status_code == status.HTTP_404_NOT_FOUND:
                detail = None
            else:
                raise
        if detail:
            if favorite_service is not None and userinfo.sub:
                try:
                    detail.favorite = favorite_service.is_favorite(
                        userinfo.sub,
                        detail.server or server_name,
                        detail.item_id or itemid,
                    )
                except MediaServerFavoriteError:
                    detail.favorite = None
            return _SchemaResponse(success=True, data=detail)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到媒体服务器条目详情")


@router.get(
    "/seasons",
    summary="查询电视剧全部季卡片信息",
    response_model=_SchemaResponse[List[_SchemaMediaServerBrowseItem]],
)
def item_seasons(
    itemid: str,
    server: str,
    userinfo: _SchemaTokenPayload = Depends(require_library),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[List[_SchemaMediaServerBrowseItem]]:
    """
    按季号升序返回媒体服务器中指定电视剧的全部季信息。

    :param itemid: 电视剧在媒体服务器中的条目标识
    :param server: 媒体服务器配置名称
    :param userinfo: 已验证的访问令牌
    :param page: 兼容客户端的分页页码，由统一响应路由按需切片
    :param count: 兼容客户端的每页数量，由统一响应路由按需切片
    :return: 季卡片列表
    """
    _ = page, count
    with _media_access(server, userinfo).browse() as (reader, user_options):
        seasons = reader.seasons(
            server=server, item_id=itemid, **user_options
        )
    if seasons is None:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="媒体服务器季列表查询失败")
    return _SchemaResponse(success=True, data=seasons)


@router.get(
    "/season-episodes",
    summary="查询指定季的全部单集详情卡片",
    response_model=_SchemaResponse[List[_SchemaMediaServerBrowseItem]],
)
def item_season_episodes(
    itemid: str,
    server: str,
    season_id: Optional[str] = None,
    season: Optional[int] = Query(default=None, ge=0),
    userinfo: _SchemaTokenPayload = Depends(require_library),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[List[_SchemaMediaServerBrowseItem]]:
    """
    返回媒体服务器中指定电视剧单季的全部单集详情卡片（含剧照、时长、简介与播放状态）。

    :param itemid: 电视剧或专辑条目标识
    :param server: 媒体服务器配置名称
    :param season_id: 可选季条目标识，优先级高于 season
    :param season: 可选季号，0 表示特别篇
    :param userinfo: 已验证的访问令牌
    :param page: 兼容客户端的分页页码，由统一响应路由按需切片
    :param count: 兼容客户端的每页数量，由统一响应路由按需切片
    :return: 单集卡片列表
    """
    _ = page, count
    with _media_access(server, userinfo).browse() as (reader, user_options):
        episodes = reader.season_episodes(
            server=server,
            item_id=itemid,
            season_id=season_id,
            season=season,
            **user_options,
        )
    if episodes is None:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="媒体服务器分集列表查询失败")
    return _SchemaResponse(success=True, data=episodes)


def _coerce_progress_report_mode(raw_mode: Any) -> _SchemaMediaServerProgressReportMode:
    """
    将适配器返回的模式字符串规整为受契约约束的枚举字面量。
    """
    if raw_mode == "session":
        return "session"
    if raw_mode == "userdata":
        return "userdata"
    if raw_mode == "scrobble":
        return "scrobble"
    return "unsupported"


def _dispatch_progress_report(
    chain: MediaServerChain,
    payload: _SchemaMediaServerProgressReportRequest,
    *,
    username: Optional[str],
    session: Any,
    user_token: Optional[str],
    allow_userdata_write: bool,
) -> dict[str, Any]:
    """
    调用媒体服务器链执行进度上报，兼容仅实现旧布尔回执的测试桩与扩展适配器。
    """
    raw = chain.report_progress_detail(
        server=payload.server,
        item_id=payload.item_id,
        position_ms=payload.position_ms,
        media_source_id=payload.media_source_id or session.media_source_id,
        duration_ms=payload.duration_ms,
        is_paused=payload.is_paused,
        state=payload.state,
        username=username,
        play_session_id=session.upstream_play_session_id,
        event_name=payload.event_name,
        client_id=payload.client_id or session.client_id,
        device_name=payload.device_name or session.device_name,
        platform=payload.platform or session.platform,
        app_version=payload.app_version or session.app_version,
        play_method=payload.play_method or session.play_method,
        playback_time_ms=payload.playback_time_ms,
        audio_stream_index=payload.audio_stream_index,
        subtitle_stream_index=payload.subtitle_stream_index,
        user_token=user_token,
        started_reported=session.started_reported,
        allow_userdata_write=allow_userdata_write,
        scrobbled=session.scrobbled,
    )
    if isinstance(raw, dict):
        return raw
    # 兼容仅对 chain.report_progress 打桩的旧单测
    legacy_ok = bool(
        chain.report_progress(
            server=payload.server,
            item_id=payload.item_id,
            position_ms=payload.position_ms,
            media_source_id=payload.media_source_id,
            duration_ms=payload.duration_ms,
            is_paused=payload.is_paused,
            state=payload.state,
            username=username,
        )
    )
    return {
        "reported": legacy_ok,
        "mode": "session" if legacy_ok else "unsupported",
        "started_sent": legacy_ok and payload.state in {"started", "playing"},
        "scrobbled": False,
        "userdata_written": False,
        "token_invalid": False,
        "needs_account_bind": False,
        "detail": None,
    }


def _playback_receipt(snapshot: PlaybackSnapshot) -> _SchemaResponse[MediaServerPlaybackLease]:
    """返回当前会话的有限控制信息，不回显成员或媒体数据。"""
    return _SchemaResponse(success=True, data=MediaServerPlaybackLease(
        state=snapshot.state, remaining_ms=snapshot.remaining_ms, reason=snapshot.reason,
    ))


def _playback_member(user: _SchemaTokenPayload) -> int:
    """只允许直接登录的真实成员操作自己的播放会话。"""
    if user.sub is None or user.agent_authorization_id or user.agent_channel or user.agent_channel_user:
        raise playback_denied("请使用本地成员账号")
    return user.sub


@router.get("/playback/{session_id}", response_model=_SchemaResponse[MediaServerPlaybackLease],
            summary="等待当前播放会话的停播指令")
async def watch_playback(session_id: str, request: Request, response: Response,
                         userinfo: _SchemaTokenPayload = Depends(require_library)) -> _SchemaResponse[MediaServerPlaybackLease]:
    """等待该会话终止，短时间内无变更则返回当前状态供客户端重新连接。"""
    member_id = _playback_member(userinfo)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        for _ in range(40):
            snapshot = local_playback.status(session_id, member_id)
            if snapshot.state == "stopped" or await request.is_disconnected():
                return _playback_receipt(snapshot)
            await sleep(0.25)
        return _playback_receipt(local_playback.status(session_id, member_id))
    except PlaybackDenied as exc:
        raise playback_denied(str(exc)) from exc


@router.post("/playback/{session_id}", response_model=_SchemaResponse[MediaServerPlaybackLease],
             summary="提交在线播放控制")
def update_playback(session_id: str, command: MediaServerPlaybackCommand, response: Response,
                    userinfo: _SchemaTokenPayload = Depends(require_library)) -> _SchemaResponse[MediaServerPlaybackLease]:
    """续期、暂停、恢复或结束本次会话，观看断点补报不能调用此入口。"""
    member_id = _playback_member(userinfo)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        snapshot = local_playback.status(session_id, member_id)
        if snapshot.state != "stopped" and command.sequence > snapshot.sequence and command.action in {"renew", "resume"}:
            try:
                access = LocalMediaAccess.resolve(userinfo, LOCAL_MEDIA_SERVER)
                if access is None:
                    raise MediaServerItemUnavailable("本地媒体库已关闭")
                view = access.stream(snapshot.context.item_id).view
                view.select(snapshot.context.item_id, snapshot.context.media_source_id)
            except (HTTPException, MediaServerItemUnavailable):
                local_playback.terminate(session_id, "此媒体的分库授权已失效")
        return _playback_receipt(local_playback.update(
            session_id, member_id, command.sequence, command.position_ms, command.action,
        ))
    except PlaybackDenied as exc:
        raise playback_denied(str(exc)) from exc


@router.post(
    "/progress",
    summary="回传原生播放器播放进度到媒体服务器",
    response_model=_SchemaResponse[_SchemaMediaServerProgressReportResult],
)
def report_progress(
    payload: _SchemaMediaServerProgressReportRequest,
    userinfo: _SchemaTokenPayload = Depends(require_library),
) -> _SchemaResponse[_SchemaMediaServerProgressReportResult]:
    """
    将客户端当前播放位置与会话生命周期同步回源媒体服务器，更新正在播放、继续观看与已看标记。

    :param payload: 播放进度与会话生命周期请求体
    :param userinfo: 已验证的访问令牌
    :return: 包含同步模式与账号绑定建议的结构化回执
    """
    return _media_access(payload.server, userinfo).report(payload)


@router.get(
    "/account-bindings",
    summary="查询当前用户的媒体服务器账号绑定状态",
    response_model=_SchemaResponse[List[_SchemaMediaServerAccountBinding]],
)
def list_account_bindings(
    userinfo: _SchemaTokenPayload = Depends(require_library),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[List[_SchemaMediaServerAccountBinding]]:
    """
    返回当前登录用户在全部已启用媒体服务器上的账号绑定状态与播放同步模式。

    :param userinfo: 已验证的访问令牌
    :param page: 兼容客户端的分页页码，由统一响应路由按需切片
    :param count: 兼容客户端的每页数量，由统一响应路由按需切片
    :return: 不含任何敏感令牌或密码的绑定状态列表
    """
    _ = page, count
    if not userinfo.username:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="当前登录身份缺少用户名")
    bindings = list_user_mediaserver_bindings(userinfo.username, get_mediaserver_configs())
    return _SchemaResponse(success=True, data=bindings)


@router.post(
    "/account-bindings",
    summary="绑定当前用户的媒体服务器账号以启用实时播放会话",
    response_model=_SchemaResponse[_SchemaMediaServerAccountBinding],
)
def bind_account(
    payload: _SchemaMediaServerAccountBindRequest,
    userinfo: _SchemaTokenPayload = Depends(require_library),
) -> _SchemaResponse[_SchemaMediaServerAccountBinding]:
    """
    一次性验证用户提供的媒体服务器账号密码或 Plex 访问令牌，并加密持久化用户级令牌。

    :param payload: 媒体服务器绑定请求体（密码仅用于本次换取令牌，绝不落库）
    :param userinfo: 已验证的访问令牌
    :return: 绑定后的脱敏状态摘要
    :raises HTTPException: 服务器不存在、类型不支持绑定、输入不完整或媒体服务器认证失败时
    """
    if not userinfo.username:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="当前登录身份缺少用户名")
    configs = get_mediaserver_configs()
    conf = next((item for item in configs if item.enabled and item.name == payload.server), None)
    if not conf or not conf.type:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到对应的已启用媒体服务器")
    server_type = conf.type.strip().casefold()
    if server_type not in BINDABLE_MEDIA_SERVER_TYPES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="当前媒体服务器无需单独绑定账号")

    clean_token = (payload.token or "").strip()
    clean_username = (payload.username or "").strip()
    clean_password = payload.password or ""
    if clean_token:
        if server_type != "plex":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="仅 Plex 支持直接提交访问令牌绑定")
        auth_result = MediaServerChain().authenticate_user(
            server=payload.server,
            username=clean_username or userinfo.username,
            token=clean_token,
        )
    else:
        if not clean_username:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="请填写媒体服务器用户名")
        if server_type == "plex" and not clean_password:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="请填写媒体服务器用户名和密码")
        auth_result = MediaServerChain().authenticate_user(
            server=payload.server,
            username=clean_username,
            password=clean_password,
        )
    if not auth_result or not auth_result.token:
        # MoviePilot 会话本身有效，此处为远端媒体服务器凭据校验失败，返回 400 避免前端/App 误判登录失效退出
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="媒体服务器账号验证失败，请核对凭据后重试")

    save_user_mediaserver_credential(
        username=userinfo.username,
        server=payload.server,
        token=auth_result.token,
        remote_username=auth_result.username or clean_username or userinfo.username,
        remote_user_id=auth_result.remote_user_id,
        source="manual",
    )
    bindings = list_user_mediaserver_bindings(userinfo.username, configs)
    updated = next((item for item in bindings if item.server == payload.server), None)
    if not updated:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="保存媒体服务器账号绑定失败")
    return _SchemaResponse(success=True, message="媒体服务器账号绑定成功", data=updated)


@router.delete(
    "/account-bindings/{server}",
    summary="解绑当前用户的媒体服务器账号",
    response_model=_SchemaResponse[None],
)
def unbind_account(
    server: str,
    userinfo: _SchemaTokenPayload = Depends(require_library),
) -> _SchemaResponse[None]:
    """
    清除当前用户在指定媒体服务器上绑定的访问令牌，恢复为服务器默认同步模式。

    :param server: 目标媒体服务器配置名称
    :param userinfo: 已验证的访问令牌
    :return: 操作结果响应
    """
    if not userinfo.username:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="当前登录身份缺少用户名")
    removed = delete_user_mediaserver_credential(userinfo.username, server)
    return _SchemaResponse(
        success=True,
        message="已解除媒体服务器账号绑定" if removed else "当前服务器未绑定账号",
    )


async def _local_members(
    admin: ApiPrincipal = Depends(get_current_active_superuser_async),
    service: UserService = Depends(get_user_service),
) -> dict[int, str]:
    """
    仅允许本地管理员管理目录和成员，禁止渠道代理令牌读取服务器路径。
    """
    if getattr(admin, "authorization_id", None):
        raise HTTPException(403, "请使用管理员账号")
    return {user.id: user.name for user in await service.list()
            if user.is_active and user.account_type == "local" and not user.is_superuser}


@router.get("/local-libraries", summary="读取本地媒体库配置", response_model=_SchemaResponse[LibrarySettings])
def read_local_libraries(
    response: Response, members: dict[int, str] = Depends(_local_members),
) -> _SchemaResponse[LibrarySettings]:
    """
    返回当前配置及可授权的成员，管理数据不允许客户端缓存。
    """
    response.headers["Cache-Control"] = "private, no-store"
    return _SchemaResponse(success=True, data=manage_libraries(members))


@router.post("/local-libraries", summary="编辑本地媒体库或刷新索引", response_model=_SchemaResponse[LibrarySettings])
def edit_local_libraries(
    body: LibraryChange, response: Response, members: dict[int, str] = Depends(_local_members),
) -> _SchemaResponse[LibrarySettings]:
    """
    按版本更新指定库，移除操作只撤销目录配置。
    """
    response.headers["Cache-Control"] = "private, no-store"
    return _SchemaResponse(success=True, data=manage_libraries(members, body))


@router.get(
    "/clients",
    summary="查询可用媒体服务器",
    response_model=List[_SchemaServiceClientInfo],
)
def clients(
    _: _SchemaTokenPayload = Depends(require_library),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    查询已启用的媒体服务器名称与类型。

    :param _: 已验证的访问令牌
    :param page: 兼容客户端的分页参数，此接口不据此分页
    :param count: 兼容客户端的数量参数，此接口不据此截断
    :return: 已启用媒体服务器的名称和类型列表
    """
    with media_library_scope(member=_):
        return [{"name": conf.name, "type": conf.type} for conf in get_mediaserver_configs()]
