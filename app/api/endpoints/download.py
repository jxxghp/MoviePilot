"""
提供下载任务查询、控制和手动添加接口，保留当前用户与媒体身份。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, List, Optional, Union

import anyio
from fastapi import Body, Depends, HTTPException

from app.api.dependencies.auth import (
    get_current_download_viewer,
    require_web_operation,
    require_web_operation_async,
)
from app.api.dependencies.site import get_site_sync_query_service
from app.api.principal import ApiPrincipal
from app.api.response import (
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.application.configuration import (
    get_configured_system_config,
    get_runtime_settings,
)
from app.application.directory import DirectoryHelper
from app.application.download.admission import DownloadAuthorizationError, scoped_download_authorization
from app.application.download.organization import organize_existing_source
from app.application.download.tasks import DownloadTaskMutationService
from app.application.history import scoped_download_owner
from app.application.security.authorization import get_channel_authorization
from app.application.security.url import SecurityUtils
from app.application.site.query import (
    SiteQueryService,
    get_configured_site_query_service,
)
from app.chain.download import DownloadChain
from app.chain.download.submission import convert_download_identity_to_tmdb
from app.chain.media import MediaChain
from app.domain.authorization import has_web_permission
from app.domain.context import Context, MediaInfo, MusicInfo, SubtitleInfo, TorrentInfo
from app.domain.media import is_music_media_source, normalize_music_type
from app.domain.meta.metabase import MetaBase
from app.domain.metainfo import MetaInfo
from app.foundation.url import UrlUtils
from app.schemas.common import JsonData
from app.schemas.common import ServiceClientInfo as _SchemaServiceClientInfo
from app.schemas.context import MediaInfo as _SchemaMediaInfo
from app.schemas.context import SubtitleInfo as _SchemaSubtitleInfo
from app.schemas.context import TorrentInfo as _SchemaTorrentInfo
from app.schemas.download import DownloadAddedData as _SchemaDownloadAddedData
from app.schemas.download import DownloadDirectory as _SchemaDownloadDirectory
from app.schemas.download import DownloadSourceClassificationData as _SchemaDownloadSourceClassificationData
from app.schemas.download import DownloadSourceClassificationRequest as _SchemaDownloadSourceClassificationRequest
from app.schemas.download import DownloadTaskUpdateData as _SchemaDownloadTaskUpdateData
from app.schemas.download import DownloadTaskUpdateRequest as _SchemaDownloadTaskUpdateRequest
from app.schemas.download import SubtitleDownloadData as _SchemaSubtitleDownloadData
from app.schemas.file import FileURI as _SchemaFileURI
from app.schemas.media import normalize_media_source, resolve_media_identity
from app.schemas.music import MusicInfo as _SchemaMusicInfo
from app.schemas.response import Response as _SchemaResponse
from app.schemas.transfer import DownloaderTorrent as _SchemaDownloaderTorrent
from app.schemas.types import (
    MUSIC_ARTIST_COLLECTION_CATEGORY,
    MUSIC_ENTITY_ARTIST,
    MUSIC_ENTITY_RECORDING,
    MediaSource,
    MediaType,
    MusicTargetEntityType,
    SystemConfigKey,
)

router = ResponseAPIRouter()


def _prepare_subtitle_download(
    subtitle: SubtitleInfo,
    query: SiteQueryService | None = None,
) -> tuple[bool, str]:
    """
    校验字幕下载签名，并用服务端站点配置覆盖请求凭据。
    """
    if subtitle.site is None:
        return False, "字幕站点信息为空"
    if not subtitle.enclosure:
        return False, "字幕下载链接为空"

    clean_url = SecurityUtils.verify_signed_url(
        subtitle.enclosure,
        purpose=SecurityUtils.subtitle_download_purpose(subtitle.site),
    )
    if not clean_url:
        return False, "字幕下载链接签名无效"

    site_query = query or get_configured_site_query_service()
    site = site_query.get_sync(subtitle.site)
    if not site:
        return False, "字幕站点信息不存在"

    subtitle.enclosure = clean_url
    subtitle.site_cookie = site.cookie if UrlUtils.same_origin(site.url, clean_url) else None
    subtitle.site_ua = site.ua
    subtitle.site_proxy = bool(site.proxy)
    return True, ""


def _build_unrecognized_media_info(
    torrent: _SchemaTorrentInfo,
    metainfo: MetaBase,
    is_music: bool = False,
    music_type: Optional[str] = None,
) -> MediaInfo | MusicInfo:
    """
    为用户确认的未识别资源构造最小下载上下文，影视与音乐统一处理。

    影视以种子分类兜底媒体类型并保留标题年份，音乐按解析标题构造音乐信息，
    两者都不再要求识别出统一媒体信息即可继续下载。
    """
    if is_music:
        raw_year = metainfo.year
        music_year = int(raw_year) if isinstance(raw_year, str) and raw_year.isdigit() else raw_year if isinstance(raw_year, int) else None
        return MusicInfo(
            title=metainfo.title or torrent.title,
            year=music_year,
            music_type=music_type or MUSIC_ENTITY_RECORDING,
        )
    try:
        media_type = MediaType(torrent.category)
    except (TypeError, ValueError):
        media_type = MediaType.from_agent(torrent.category or "") or MediaType.UNKNOWN
    if media_type == MediaType.COLLECTION:
        media_type = MediaType.MOVIE
    if media_type not in (MediaType.MOVIE, MediaType.TV):
        media_type = metainfo.type or MediaType.UNKNOWN
        # 合集类型在回退到元数据后同样归一为电影，避免落到 UNKNOWN
        if media_type == MediaType.COLLECTION:
            media_type = MediaType.MOVIE
    if media_type not in (MediaType.MOVIE, MediaType.TV):
        media_type = MediaType.UNKNOWN
    return MediaInfo(
        type=media_type,
        title=metainfo.name or torrent.title,
        year=str(metainfo.year) if metainfo.year is not None else None,
    )


def _is_tmdb_recognize_source() -> bool:
    """
    判断当前系统影视识别源配置是否为 TMDB。
    """
    return normalize_media_source(get_runtime_settings().get("RECOGNIZE_SOURCE")) == MediaSource.TMDB


def _should_convert_download_identity_to_tmdb(
    torrent_in: _SchemaTorrentInfo,
    media_source: MediaSource,
    media_id: str,
) -> bool:
    """
    判断下载请求携带的非 TMDB 影视身份是否应转换为 TMDB 主身份。

    当系统识别源为 TMDB 时，IMDb 标识以及种子自身携带的非 TMDB 线索（如站点资源附带的
    IMDb 或豆瓣 ID）优先投影为 TMDB 身份，以避免后续下载记录和整理锁死为外部来源标题或季级身份；
    用户在高级选项中主动切换的其他非 TMDB 来源则保持原来源。
    """
    if media_source == MediaSource.TMDB or not _is_tmdb_recognize_source():
        return False
    if media_source == MediaSource.IMDb:
        return True
    return resolve_media_identity(media=torrent_in) == (media_source, media_id)


def _resolve_converted_tmdb_media(
    media_chain: MediaChain,
    metainfo: MetaBase,
    media_source: MediaSource,
    media_id: str,
    *,
    source_media: Optional[MediaInfo] = None,
) -> tuple[MetaBase, MediaInfo, dict[str, JsonData]] | None:
    """
    复用统一下载身份转换规则，将非 TMDB 影视身份投影并核验为完整 TMDB 媒体信息。
    """
    return convert_download_identity_to_tmdb(
        media_chain,
        metainfo,
        media_source,
        media_id,
        source_media=source_media,
    )


def _convert_manual_download_media(
    metainfo: MetaBase,
    mediainfo: MediaInfo | MusicInfo,
) -> tuple[MetaBase, MediaInfo | MusicInfo, Optional[dict[str, JsonData]]]:
    """
    在全局识别源为 TMDB 时，将手动下载携带的非 TMDB 影视媒体对象转换为 TMDB 主身份。

    仅对电影和电视剧生效；已有 TMDB 身份、音乐、非 TMDB 识别源以及无法可靠转换或核验的目标
    均保持原媒体与元数据对象不变。

    :param metainfo: 种子标题解析出的元数据
    :param mediainfo: 请求传入的影视或音乐媒体对象
    :return: ``(最终元数据, 最终媒体对象, 原来源追溯字典)``；未转换时追溯字典为 None
    """
    if (
        not isinstance(mediainfo, MediaInfo)
        or mediainfo.type not in (MediaType.MOVIE, MediaType.TV)
        or not _is_tmdb_recognize_source()
    ):
        return metainfo, mediainfo, None
    source, media_id = resolve_media_identity(media=mediainfo)
    if not source or not media_id or source == MediaSource.TMDB:
        return metainfo, mediainfo, None
    converted = _resolve_converted_tmdb_media(
        MediaChain(),
        metainfo,
        source,
        media_id,
        source_media=mediainfo,
    )
    if converted is None:
        return metainfo, mediainfo, None
    return converted


def _origin_media_for_converted_add(
    media_source: MediaSource | None,
    media_id: str | None,
    mediainfo: MediaInfo | MusicInfo,
) -> Optional[dict[str, JsonData]]:
    """
    判断无媒体信息下载是否发生了非 TMDB 到 TMDB 的主身份转换，并返回原来源追溯记录。

    :param media_source: 请求提交的原媒体来源
    :param media_id: 请求提交的原来源原生标识
    :param mediainfo: 最终用于提交下载的媒体对象
    :return: 发生跨来源转换时返回 ``{"media_source": ..., "media_id": ...}``，否则返回 None
    """
    if not isinstance(mediainfo, MediaInfo) or media_source is None or media_id is None:
        return None
    origin_source, origin_id = resolve_media_identity(
        media_source=media_source,
        media_id=media_id,
    )
    final_source, final_id = resolve_media_identity(media=mediainfo)
    if (
        origin_source
        and origin_id
        and origin_source != MediaSource.TMDB
        and final_source == MediaSource.TMDB
        and final_id
    ):
        return {
            "media_source": origin_source.value,
            "media_id": origin_id,
        }
    return None


def _resolve_explicit_download_media(
    torrent_in: _SchemaTorrentInfo,
    metainfo: MetaBase,
    media_source: MediaSource,
    media_id: str,
    *,
    is_music: bool,
    music_type: Optional[str],
) -> tuple[MetaBase, MediaInfo | MusicInfo | None]:
    """
    使用显式来源身份识别下载媒体，适用时优先按 TMDB 识别源转换主身份并保留失败回退。
    """
    media_chain = MediaChain()
    normalized_source, normalized_id = resolve_media_identity(
        media_source=media_source,
        media_id=media_id,
    )
    if (
        not is_music
        and normalized_source
        and normalized_id
        and _should_convert_download_identity_to_tmdb(
            torrent_in,
            normalized_source,
            normalized_id,
        )
    ):
        converted = _resolve_converted_tmdb_media(
            media_chain,
            metainfo,
            normalized_source,
            normalized_id,
        )
        if converted is not None:
            converted_meta, converted_media, _origin_media = converted
            return converted_meta, converted_media
    mediainfo = media_chain.recognize_media(
        meta=metainfo,
        media_source=media_source,
        media_id=media_id,
        mtype=MediaType.MUSIC if is_music else None,
        music_type=music_type,
    )
    return metainfo, mediainfo


def _resolve_add_media(
    torrent_in: _SchemaTorrentInfo,
    media_source: MediaSource | None,
    media_id: str | None,
    music_type: MusicTargetEntityType | None,
    allow_unrecognized: bool,
) -> tuple[MetaBase | None, MediaInfo | MusicInfo | None,
           _SchemaResponse[_SchemaDownloadAddedData] | None]:
    """
    校验媒体身份并为无媒体信息下载构建识别上下文。
    """
    normalized_music_type = normalize_music_type(music_type, allow_artist=False)
    if music_type is not None and not normalized_music_type:
        return (
            None,
            None,
            _SchemaResponse(
                success=False,
                message="音乐实体类型无效，仅支持 recording 或 album",
            ),
        )
    if (media_source is None) != (media_id is None):
        return (
            None,
            None,
            _SchemaResponse(
                success=False,
                message="媒体来源和媒体 ID 必须同时提供",
            ),
        )
    is_music = (
        torrent_in.category in (MediaType.MUSIC, MediaType.MUSIC.value, "music")
        or is_music_media_source(media_source)
        or normalized_music_type is not None
    )
    if is_music and media_source and not is_music_media_source(media_source):
        return (
            None,
            None,
            _SchemaResponse(
                success=False,
                message="音乐下载只能使用音乐元数据源",
            ),
        )
    if is_music and not normalized_music_type:
        normalized_music_type = MUSIC_ENTITY_RECORDING
    metainfo = MetaInfo(title=torrent_in.title or "", subtitle=torrent_in.description,
                        mtype=MediaType.MUSIC if is_music else None)
    if media_source and media_id:
        metainfo, mediainfo = _resolve_explicit_download_media(
            torrent_in,
            metainfo,
            media_source,
            media_id,
            is_music=is_music,
            music_type=normalized_music_type,
        )
    else:
        mediainfo = MediaChain().recognize_by_meta(
            metainfo,
            media_source=media_source,
            obtain_images=False,
            mtype=MediaType.MUSIC if is_music else None,
            music_type=normalized_music_type,
        )
    if mediainfo:
        return metainfo, mediainfo, None
    if not allow_unrecognized:
        return (
            metainfo,
            None,
            _SchemaResponse(
                success=False,
                message="无法识别媒体信息",
                data=_SchemaDownloadAddedData(requires_confirmation=True),
            ),
        )
    return (
        metainfo,
        _build_unrecognized_media_info(
            torrent_in,
            metainfo,
            is_music=is_music,
            music_type=normalized_music_type,
        ),
        None,
    )


@router.get("/", summary="正在下载", response_model=List[_SchemaDownloaderTorrent])
def current(name: Optional[str] = None, _: ApiPrincipal = Depends(get_current_download_viewer), page: CompatiblePageParam = None, count: CompatibleCountParam = None) -> Any:
    """
    管理员及下载管理权限用户查询全局下载任务，其余已授权用户仅查询自己发起的任务。
    """
    can_view_all = bool(
        _.is_superuser
        or (
            not getattr(_, "authorization_id", None)
            and has_web_permission(False, getattr(_, "permissions", None), "manage", "manage.downloading")
        )
    )
    if not can_view_all and getattr(_, "authorization_id", None):
        if not _.notification_identity:
            return []
        return DownloadChain().downloading(name, owner_identity=_.notification_identity)
    tasks = DownloadChain().downloading(name)
    return tasks if can_view_all else [task for task in tasks if task.username == _.name]


@router.post(
    "/",
    summary="添加下载（含媒体信息）",
    response_model=_SchemaResponse[_SchemaDownloadAddedData],
)
def download(
    media_in: Union[_SchemaMusicInfo, _SchemaMediaInfo],
    torrent_in: _SchemaTorrentInfo,
    downloader: Annotated[str | None, Body()] = None,
    save_path: Annotated[str | None, Body()] = None,
    current_user: ApiPrincipal = Depends(require_web_operation("download.add")),
) -> Any:
    """
    添加下载任务（含媒体信息）
    """
    mediainfo: MediaInfo | MusicInfo
    if isinstance(media_in, _SchemaMusicInfo):
        mediainfo = MusicInfo.from_dict(media_in.model_dump())
    else:
        mediainfo = MediaInfo()
        mediainfo.from_dict(media_in.model_dump())
    metainfo = MetaInfo(title=torrent_in.title or "", subtitle=torrent_in.description, mtype=mediainfo.type)
    metainfo, mediainfo, origin_media = _convert_manual_download_media(metainfo, mediainfo)
    # 种子信息
    torrentinfo = TorrentInfo()
    torrentinfo.from_dict(torrent_in.model_dump())
    # 手动下载始终使用选择的下载器
    torrentinfo.site_downloader = downloader
    # 上下文
    context = Context(meta_info=metainfo, media_info=mediainfo, torrent_info=torrentinfo, origin_media=origin_media)
    with _download_request_scope(current_user, "download.add"):
        did = DownloadChain().download_single(
            context=context,
            username=current_user.name,
            save_path=save_path,
            source="Manual",
            user_specified=True,
        )
    if not did:
        return _SchemaResponse(success=False, message="任务添加失败")
    return _SchemaResponse(success=True, data={"download_id": did})


@router.post(
    "/artist-collection",
    summary="添加艺术家合集下载",
    response_model=_SchemaResponse[_SchemaDownloadAddedData],
)
def download_artist_collection(
    artist_name: Annotated[str, Body(min_length=1)],
    artist_id: Annotated[str, Body(min_length=1)],
    media_source: Annotated[MediaSource, Body()],
    torrent_in: _SchemaTorrentInfo,
    downloader: Annotated[str | None, Body()] = None,
    save_path: Annotated[str | None, Body()] = None,
    current_user: ApiPrincipal = Depends(require_web_operation("download.artist_collection")),
) -> Any:
    """
    按艺术家身份添加一个合集种子，不将其伪装为单张专辑。

    艺术家身份保留到下载历史和后续合集整理中。library_category 是下载目录分类快照；
    启用资源分类子目录时，任务直接下载到 Artist Collection 下，避免事后移动文件破坏做种。

    :param artist_name: 艺术家名称，会去除首尾空白
    :param artist_id: 对应音乐来源中的艺术家标识
    :param media_source: 提供艺术家身份的音乐元数据来源
    :param torrent_in: 待下载的种子信息
    :param downloader: 指定下载器，None 使用默认选择
    :param save_path: 指定下载目录，None 使用配置目录
    :param current_user: 经过认证的操作用户，作为下载历史归属
    :return: 下载添加结果，成功时包含下载任务标识
    """
    name = artist_name.strip()
    identity = artist_id.strip()
    if not is_music_media_source(media_source):
        return _SchemaResponse(success=False, message="艺术家合集只能使用音乐元数据源")

    mediainfo = MusicInfo(
        media_source=media_source,
        media_id=identity,
        music_type=MUSIC_ENTITY_ARTIST,
        title=f"{name} 艺术家合集",
        artists=[name],
        album_artist=name,
        album_type=MUSIC_ARTIST_COLLECTION_CATEGORY,
        library_category=MUSIC_ARTIST_COLLECTION_CATEGORY,
    )
    metainfo = MetaInfo(
        title=torrent_in.title or "",
        subtitle=torrent_in.description,
        mtype=MediaType.MUSIC,
    )
    torrentinfo = TorrentInfo()
    torrentinfo.from_dict(torrent_in.model_dump())
    if downloader is not None:
        torrentinfo.site_downloader = downloader
    context = Context(meta_info=metainfo, media_info=mediainfo, torrent_info=torrentinfo)
    with _download_request_scope(current_user, "download.artist_collection"):
        did = DownloadChain().download_single(
            context=context,
            username=current_user.name,
            save_path=save_path,
            source="Manual",
            user_specified=True,
        )
    if not did:
        return _SchemaResponse(success=False, message="艺术家合集任务添加失败")
    return _SchemaResponse(success=True, data={"download_id": did})


@router.post(
    "/add",
    summary="添加下载（不含媒体信息）",
    response_model=_SchemaResponse[_SchemaDownloadAddedData],
)
def add(
    torrent_in: _SchemaTorrentInfo,
    media_source: Annotated[MediaSource | None, Body()] = None,
    media_id: Annotated[str | None, Body()] = None,
    music_type: Annotated[MusicTargetEntityType | None, Body()] = None,
    allow_unrecognized: Annotated[bool, Body()] = False,
    downloader: Annotated[str | None, Body()] = None,
    # 保存路径, 支持<storage>:<path>（如rclone:/MP, smb:/server/share/Movies）或已配置下载目录的名称（别名）
    save_path: Annotated[str | None, Body()] = None,
    current_user: ApiPrincipal = Depends(require_web_operation("download.add")),
) -> Any:
    """
    添加下载任务（不含媒体信息）
    """
    metainfo, mediainfo, error = _resolve_add_media(
        torrent_in,
        media_source,
        media_id,
        music_type,
        allow_unrecognized,
    )
    if error:
        return error
    if metainfo is None or mediainfo is None:
        return _SchemaResponse(success=False, message="无法识别媒体信息")
    # 种子信息
    torrentinfo = TorrentInfo()
    torrentinfo.from_dict(torrent_in.model_dump())
    # 上下文
    context = Context(
        meta_info=metainfo,
        media_info=mediainfo,
        torrent_info=torrentinfo,
        origin_media=_origin_media_for_converted_add(media_source, media_id, mediainfo),
    )

    with _download_request_scope(current_user, "download.add"):
        did = DownloadChain().download_single(
            context=context,
            username=current_user.name,
            downloader=downloader,
            save_path=save_path,
            source="Manual",
            user_specified=True,
        )
    if not did:
        return _SchemaResponse(success=False, message="任务添加失败")
    return _SchemaResponse(success=True, data={"download_id": did})


@contextmanager
def _download_request_scope(user: ApiPrincipal, operation: str) -> Iterator[None]:
    """
    保留本次下载的账号归属，并为渠道令牌安装提交前的权限复核。

    :param user: 已认证的本次 API 请求主体
    :param operation: 该路由对应的渠道操作标识
    """
    identity = getattr(user, "notification_identity", None)
    member_id = getattr(user, "authorization_id", None)

    def authorize() -> None:
        """
        核对授权当前仍允许原操作，且归属仍匹配本次 API 请求。
        """
        service = get_channel_authorization()
        if service is None or not member_id:
            raise PermissionError("当前渠道授权不可用，请重新发起下载")
        actor = service.authorize_operation(member_id, operation)
        if actor.notification_identity != identity:
            raise PermissionError("渠道账号归属已改变，请重新发起下载")

    with scoped_download_owner(identity), scoped_download_authorization(authorize if member_id else None):
        try:
            yield
        except DownloadAuthorizationError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error


@router.post(
    "/subtitle",
    summary="下载字幕",
    response_model=_SchemaResponse[_SchemaSubtitleDownloadData],
)
def download_subtitle(
    subtitle_in: _SchemaSubtitleInfo,
    media_source: Annotated[MediaSource, Body()],
    media_id: Annotated[str, Body()],
    save_path: Annotated[str | None, Body()] = None,
    current_user: ApiPrincipal = Depends(require_web_operation("download.add")),
    query: SiteQueryService = Depends(get_site_sync_query_service),
) -> Any:
    """
    下载字幕资源。
    """
    subtitle_info = SubtitleInfo()
    subtitle_info.from_dict(subtitle_in.model_dump())
    # 直接调用 endpoint 的旧测试/插件入口不会经过 FastAPI 依赖解析；此时让
    # 应用查询端口自行提供服务，仍保留真实请求中的注入对象。
    if not hasattr(query, "get_sync"):
        valid, message = _prepare_subtitle_download(subtitle_info)
    else:
        valid, message = _prepare_subtitle_download(subtitle_info, query)
    if not valid:
        return _SchemaResponse(success=False, message=message)

    success, message, saved_files = DownloadChain().download_subtitle(
        subtitle=subtitle_info,
        media_source=media_source,
        media_id=media_id,
        save_path=save_path,
        username=current_user.name,
    )
    return _SchemaResponse(
        success=success,
        message=message,
        data={"files": saved_files} if saved_files else None,
    )


@router.get("/start/{hashString}", summary="开始任务", response_model=_SchemaResponse[None])
def start(
    hashString: str,
    name: Optional[str] = None,
    _: ApiPrincipal = Depends(require_web_operation("download.manage")),
) -> Any:
    """
    由管理用户启动指定下载任务。
    """
    ret = DownloadChain().set_downloading(hashString, "start", name=name)
    return _SchemaResponse(success=True if ret else False)


@router.get("/stop/{hashString}", summary="暂停任务", response_model=_SchemaResponse[None])
def stop(
    hashString: str,
    name: Optional[str] = None,
    _: ApiPrincipal = Depends(require_web_operation("download.manage")),
) -> Any:
    """
    由管理用户暂停指定下载任务。
    """
    ret = DownloadChain().set_downloading(hashString, "stop", name=name)
    return _SchemaResponse(success=True if ret else False)


@router.patch(
    "/{hashString}",
    summary="高级更新下载任务",
    response_model=_SchemaResponse[_SchemaDownloadTaskUpdateData],
)
async def update_task(
    hashString: str,
    payload: _SchemaDownloadTaskUpdateRequest,
    _: ApiPrincipal = Depends(require_web_operation_async("download.manage")),
) -> _SchemaResponse[Any]:
    """
    由管理用户执行下载任务启停、标签、限速、Tracker 和保存位置修改。
    """
    chain = DownloadChain()
    service = DownloadTaskMutationService(
        list_torrents=chain.list_torrents,
        set_tags=chain.set_torrents_tag,
        set_downloading=chain.set_downloading,
        update_torrent=chain.update_torrent,
    )
    try:
        data = await anyio.to_thread.run_sync(
            lambda: service.update(
                hash_value=hashString,
                **payload.model_dump(),
            )
        )
    except ValueError as error:
        return _SchemaResponse(success=False, message=str(error))
    return _SchemaResponse(
        success=all(item.get("success") for item in data["results"]),
        data=data,
    )


@router.post(
    "/{hashString}/classify-source",
    summary="识别并归类已有下载任务",
    response_model=_SchemaResponse[_SchemaDownloadSourceClassificationData],
)
async def classify_source(
    hashString: str,
    payload: _SchemaDownloadSourceClassificationRequest,
    _: ApiPrincipal = Depends(require_web_operation_async("download.manage")),
) -> _SchemaResponse[Any]:
    """
    复用媒体识别链生成资源目录和根目录名，确认后仅通过下载器执行。
    """
    chain = DownloadChain()
    try:
        data = await anyio.to_thread.run_sync(
            lambda: organize_existing_source(hashString, payload, chain, MediaChain())
        )
    except ValueError as error:
        return _SchemaResponse(success=False, message=str(error))
    return _SchemaResponse(success=True, data=data)


@router.get(
    "/clients",
    summary="查询可用下载器",
    response_model=List[_SchemaServiceClientInfo],
    response_model_exclude_none=True,
)
async def clients(
    _: ApiPrincipal = Depends(require_web_operation_async("download.clients")),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    查询已启用的下载器名称与类型。

    :param _: 具备下载器查询权限的当前用户
    :param page: 兼容客户端的分页参数，此接口不据此分页
    :param count: 兼容客户端的数量参数，此接口不据此截断
    :return: 已启用下载器的名称和类型列表
    """
    downloaders: List[dict[str, object]] = get_configured_system_config().get(SystemConfigKey.Downloaders)
    if downloaders:
        return [{"name": d.get("name"), "type": d.get("type")} for d in downloaders if d.get("enabled")]
    return []


@router.get("/paths", summary="查询可用下载路径", response_model=List[_SchemaDownloadDirectory])
def paths(
    _: ApiPrincipal = Depends(require_web_operation("download.paths")),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    查询可直接用于下载接口 save_path 参数的下载路径；返回项的非空 name 也可直接作为 save_path 提交
    """
    return [
        _SchemaDownloadDirectory(
            name=dir_info.name,
            storage=dir_info.storage or "local",
            download_path=dir_info.download_path,
            save_path=_SchemaFileURI(
                storage=dir_info.storage or "local",
                path=dir_info.download_path,
            ).uri,
            priority=dir_info.priority,
            media_type=dir_info.media_type,
            media_category=dir_info.media_category,
            media_category_id=dir_info.media_category_id,
        )
        for dir_info in DirectoryHelper().get_download_dirs()
        if dir_info.download_path
    ]


@router.delete("/{hashString}", summary="删除下载任务", response_model=_SchemaResponse[None])
def delete(
    hashString: str,
    name: Optional[str] = None,
    _: ApiPrincipal = Depends(require_web_operation("download.manage")),
) -> Any:
    """
    由管理用户删除下载任务及其源文件。
    """
    ret = DownloadChain().remove_downloading(hashString, name=name)
    return _SchemaResponse(success=True if ret else False)
