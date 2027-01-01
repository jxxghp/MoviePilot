"""
管理目录配置，按当前请求授权生成本地库播放链接、字幕、海报及流式响应。
"""

import asyncio
import re
import subprocess
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import Future
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, Self, cast
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

import app.schemas.mediaserver as media
from app.adapters.mediastream import (
    _STRM_MAX_BYTES,
    _SUBTITLE_EXTENSIONS,
    _configured_stream_hosts,
    _file_stream_response,
    _find_lyrics_path,
    _find_subtitle_path,
    _is_audio_path,
    _is_matching_subtitle,
    _remote_stream_response,
    _stream_source,
    _subtitle_tracks,
    resolve_strm_text,
    storage_stream_response,
)
from app.adapters.system import locallibrary as files
from app.adapters.system.readonlystorage import StorageDirectory, storage_account, storage_labels
from app.api.context import get_background_task_registry_compat
from app.api.principal import ApiPrincipal
from app.application.danmaku import is_danmaku_enabled
from app.application.localrefresh import local_scan_status, managed_local_scan, request_local_scan, stop_local_scan
from app.application.localwatch import video_completion_ms
from app.application.mediaserver import MediaServerItemUnavailable, get_builtin_media_config, media_library_scope
from app.application.mediaserverfavorite import MediaServerFavoriteRecord
from app.application.playbackcontrol import (
    PlaybackContext,
    PlaybackDenied,
    PlaybackSnapshot,
    local_playback,
    new_playback_id,
)
from app.application.scheduling import update_local_library_job
from app.application.subscription.cards import LibraryCandidate
from app.chain.mediaserver import MediaServerChain
from app.runtime.features import music_enabled
from app.runtime.thread import ThreadHelper
from app.schemas.response import Response
from app.schemas.token import TokenPayload

LibraryChange = files.LibraryChange
LibrarySettings = files.LibrarySettings


def manage_libraries(members: dict[int, str], change: LibraryChange | None = None) -> LibrarySettings:
    """
    管理端变更按版本提交，成功后异步校准对应索引，不移除媒体或用户数据。
    """
    try:
        result = files.library_settings(members, change, defer_refresh=managed_local_scan())
    except files.StaleLibrarySettings as exc:
        raise HTTPException(409, "配置已更改，请重新加载后再保存") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "请检查媒体库配置文件的读写权限") from exc
    result.storages, result.storage_types = storage_labels()
    if change and change.action not in ("refresh", "stop"):
        update_local_library_job()
    if change and change.action == "stop":
        result.scan = stop_local_scan()
    elif result.active:
        if change:
            target = (change.id or None) if change.action == "refresh" else None
            result.scan = request_local_scan(target, coalesce=change.action == "refresh")
        else:
            result.scan = local_scan_status()
    return result


SERVER = media.LOCAL_MEDIA_SERVER
_TYPE = "local"
# 播放器重连同一分片时复用在途转码。只推迟断连清理，不推迟接收或交付分片。
_SEGMENT_RECONNECT_SECONDS = 0.15


def account_library(user: TokenPayload, item_id: str | None = None, *, history: bool = True,
                    paged: bool = False, candidates: bool = False) -> Any:
    """
    获取成员视图。宿主不可用时拒绝请求，不能回退到同名外部服务器。
    """
    view = MediaServerChain().user_library(user, item_id, history=history, paged=paged, candidates=candidates)
    if view is None:
        raise HTTPException(503, "本地媒体库未就绪")
    return view


def member_token(principal: ApiPrincipal) -> TokenPayload:
    """
    仅从已认证主体提取本机身份。缺少主键的旧调用不获得目录授权。
    """
    return TokenPayload(sub=getattr(principal, "id", None), super_user=principal.is_superuser is True)


async def member_candidates(user: TokenPayload, ids: set[str], titles: set[str]) -> list[LibraryCandidate]:
    """
    按当前成员授权匹配一批影视卡片，不读取观看记录。
    """
    if not getattr(user, "sub", None) or not (ids or titles):
        return []

    def read() -> list[LibraryCandidate]:
        """
        在线程池执行配置和目录读取，不阻塞 API 事件循环。
        """
        if not available(user):
            return []
        view = account_library(user, history=False, candidates=True)
        return cast(list[LibraryCandidate], view.discover_candidates(ids, titles))

    return await ThreadHelper().run(read)


def _poster_response(data: bytes) -> StreamingResponse:
    """
    仅为本次已授权的请求返回缩略图，避免浏览器绕过后续权限检查。

    :param data: 已验证的 JPEG 数据
    :return: 禁止共享缓存的图片响应
    """
    return StreamingResponse(iter((data,)), media_type="image/jpeg",
                             headers={"Content-Length": str(len(data)), "Cache-Control": "private, no-store"})


def _storage_resource(request: Request, folder: files.LocalFolder, path: Path, *,
                      poster_width: int | None = None) -> StreamingResponse:
    """
    仅在请求图片时尝试按档取图，媒体和附件沿用授权代理，不回退宿主机同名路径。

    :param request: 当前已授权的资源请求
    :param folder: 已选定的分库
    :param path: 索引内的资源路径
    :param poster_width: 海报、剧照或背景图的可选缩略图宽度
    :return: 缩略图或原始内容
    """
    try:
        directory = folder.remote
        if directory is None:
            raise OSError
        item = directory.get(path)
        if poster_width and (data := files.poster_image(folder, path, poster_width, remote_item=item)):
            return _poster_response(data)
        return storage_stream_response(
            directory.reader(), item, request.headers.get("range"), head_only=request.method == "HEAD",
            hosts=lambda: _configured_stream_hosts([], [storage_account(directory.storage, directory.kind)]),
            client_user_agent=request.headers.get("user-agent"), proxy=_remote_stream_response,
        )
    except OSError as exc:
        raise HTTPException(404, "媒体资源不可用") from exc


def _lyrics_file(folder: files.LocalFolder, path: Path) -> Path | None:
    """歌词只从所选版本的同一存储、同一目录和同名文件中选择。"""
    if folder.storage == "local":
        return _find_lyrics_path(path)
    return next((item for item in files.storage_sidecars(folder, path)
                 if item.suffix.casefold() == ".lrc" and item.stem.casefold() == path.stem.casefold()), None)


@contextmanager
def _media_item_response() -> Iterator[None]:
    """
    在 HTTP 边界将当前成员不可访问的条目统一映射为 404，隐藏未授权版本的存在性。

    :yields: 保留模块和处理链共用的业务异常，其他故障按原协议传播
    """
    try:
        yield
    except MediaServerItemUnavailable as exc:
        raise HTTPException(404, str(exc)) from exc


def playback_denied(message: str, code: str = "playback_denied") -> HTTPException:
    """保留普通 API 客户端可展示的拒绝文案及机器可读错误码。"""
    return HTTPException(403, detail=message, headers={"X-MP-Playback-Error": code, "Cache-Control": "private, no-store"})


def _guard_media_response(response: StreamingResponse, member_id: int | None, session_id: str | None,
                          item_id: str, source_id: str) -> StreamingResponse:
    """停止发出撤销后的内容块，同时保留原响应的资源回收。"""
    body = aiter(response.body_iterator)

    def allowed() -> bool:
        """没有会话的旧流在策略启用后失去播放权。"""
        if not session_id:
            return not local_playback.controlled(member_id)
        try:
            local_playback.check_stream(session_id, member_id, item_id, source_id)
        except PlaybackDenied:
            return False
        return True

    async def guarded() -> AsyncIterator[bytes | str | memoryview]:
        """读下一块前后均检查，避免发送撤销期间读出的字节。"""
        while allowed():
            try:
                chunk = await anext(body)
            except StopAsyncIteration:
                break
            if not allowed():
                break
            yield chunk

    response.body_iterator = guarded()
    return response


class LocalStream:
    """
    将已授权的本地媒体源转换为 HTTP 播放响应。
    """

    def __init__(self, view: Any, member_id: int | None = None):
        """
        仅持有本次请求的成员视图。
        """
        self.view = view
        self.member_id = member_id

    @_media_item_response()
    def manifest(self, request: Request, item_id: str, version: str | None) -> media.MediaServerStreamInfo:
        """
        生成同源清单，字幕和章节与当前播放版本一致。

        :param request: 资源链接来源
        :param item_id: 当前作品
        :param version: 用户所选版本
        :return: 播放上下文
        """
        path, source = self.view.select(item_id, version)
        item = self.view.require(item_id)
        item_id = item.item_id
        query = {"itemid": item_id, "server": SERVER, "media_source_id": source.id}
        audio = item.item_type == "Audio"
        lease = self._open_playback(request, item, source.id, audio)
        stream_query = {**query, "play_session_id": lease.context.session_id} if lease else query
        url = str(request.url_for("stream_item_content").include_query_params(**stream_query))
        folder = self.view.source_folder(source.id)
        lyrics = (str(request.url_for("stream_item_lyrics").include_query_params(**query))
                  if audio and _lyrics_file(folder, path) else None)
        subtitles = [] if audio or source.id in self.view.burns else _subtitle_tracks(
            item_id, path, request, SERVER,
            storage_candidates=files.storage_sidecars(folder, path) if folder.storage != "local" else None,
        )
        for track in subtitles:
            track.url = str(request.url_for("stream_item_subtitle").include_query_params(**query, subtitle_id=track.subtitle_id))
        chapters = [chapter.model_copy(update={"preview_only": False}) for chapter in source.chapters]
        if not audio and folder.storage == "local" and source.duration_ms and not chapters:
            step = max(60000, source.duration_ms // 100)
            chapters = [
                media.MediaServerChapter(start_ms=ms, title=f"预览 {ms // 60000} 分钟", preview_only=True)
                for ms in range(0, source.duration_ms, step)
            ]
        for index, chapter in enumerate(chapters):
            chapter.image_url = str(request.url_for("mediaserver_chapter_image").include_query_params(**query, index=index))
        parsed_year = int(str(item.year)) if item.year is not None and str(item.year).isdigit() else None
        parsed_tmdb_id = str(item.tmdb_id) if item.tmdb_id is not None and str(item.tmdb_id).isdigit() else None
        credits_ms = 0 if audio else files.credits_start_ms(source)
        return media.MediaServerStreamInfo(
            item_id=item_id, server=SERVER, server_type=_TYPE, title=item.title, file_name="stream.m3u8" if source.container == "hls" else path.name,
            file_size=source.size, media_source_id=source.id, duration_ms=source.duration_ms,
            resume_position_ms=item.resume_position_ms,
            completion_position_ms=None if audio else video_completion_ms(source.duration_ms, credits_ms),
            play_session_id=self.view.history.begin(
                item_id, source.id, lease.context.session_id if lease else None,
                duration_ms=source.duration_ms, credits_ms=credits_ms, audio=audio,
            ),
            playback_lease=media.MediaServerPlaybackLease(state=lease.state, remaining_ms=lease.remaining_ms,
                                                           reason=lease.reason) if lease else None,
            playback_routes=[media.MediaServerPlaybackRoute(kind="mp_proxy", url=url, requires_same_origin_auth=True)],
            subtitles=subtitles, content_url=url, chapters=chapters, progress_sync_mode="userdata",
            media_type="audio" if audio else "video", artist=item.artist, album=item.album, lyrics_url=lyrics,
            danmaku_enabled=not audio and is_danmaku_enabled(),
            series_name=item.series_name, season_number=item.season_number, episode_number=item.episode_number,
            year=parsed_year, tmdb_id=parsed_tmdb_id,
        )

    def _open_playback(self, request: Request, item: media.MediaServerItemDetail,
                       source_id: str, audio: bool) -> PlaybackSnapshot | None:
        """已授权的成员与版本在签发媒体 URL 前通过插件准入。"""
        member_id = self.member_id
        if member_id is None or not local_playback.controlled(member_id):
            return None
        if request.query_params.get("playback_control") != "1" and request.headers.get("x-mp-playback-control") != "1":
            raise playback_denied("此成员需要支持播放控制的客户端，请更新后重试", "playback_upgrade_required")
        try:
            return local_playback.open(PlaybackContext(
                new_playback_id(), member_id, item.item_id, source_id, item.title or "",
                "audio" if audio else "video", item.season_number, item.episode_number,
                (request.headers.get("x-mp-client-id") or "")[:128] or None,
                (request.headers.get("x-mp-platform") or "")[:32] or None,
            ))
        except PlaybackDenied as exc:
            raise playback_denied(str(exc)) from exc

    def music(self, request: Request, item_id: str, _music: media.MediaServerMusicStreamRequest,
              _item: media.MediaServerItem, _path: Path | None) -> media.MediaServerStreamInfo:
        """
        已匹配的本地单曲与其他条目统一按成员授权取流，忽略外部路径。
        """
        return self.manifest(request, item_id, None)

    @_media_item_response()
    def content(self, request: Request, item_id: str, version: str | None, session_id: str | None) -> StreamingResponse:
        """
        只代理当前成员可用的版本。相对 STRM 目标也必须是本库已收录文件。

        :param request: 当前资源请求
        :param item_id: 条目标识
        :param version: 可选版本
        :param session_id: 受控成员必须携带已批准的会话号
        :return: 已授权的原始流或兼容流
        """
        library = self.view
        path, source = library.select(item_id, version)
        controlled = local_playback.controlled(self.member_id)
        if not controlled and not local_playback.contains(session_id):
            session_id = None
        item_id = library.require(item_id).item_id if session_id or controlled else item_id
        if session_id or controlled:
            try:
                local_playback.check_stream(session_id or "", self.member_id, item_id, source.id)
            except PlaybackDenied as exc:
                raise playback_denied(str(exc)) from exc
        response = self._content_response(request, item_id, path, source, session_id)
        return _guard_media_response(response, self.member_id, session_id, item_id, source.id)

    def _content_response(self, request: Request, item_id: str, path: Path,
                          source: media.MediaServerMediaSource, session_id: str | None) -> StreamingResponse:
        """从已选定的版本构造原画或兼容流响应。"""
        library = self.view
        folder = library.source_folder(source.id)
        if source.container == "hls":
            return self.convert(request, item_id, path, source, session_id)
        if folder.storage != "local":
            if path.suffix.lower() == ".strm":
                try:
                    directory = folder.remote
                    content = directory.read_small(directory.get(path), _STRM_MAX_BYTES).decode("utf-8-sig").strip()
                    kind, target = resolve_strm_text(path, content, set())
                    if kind == "remote":
                        return _remote_stream_response(str(target), request.headers.get("range"), set(),
                                                       head_only=request.method == "HEAD")
                    path = Path(target)
                    if not library.permits_target(folder, path):
                        raise HTTPException(404, "未授权的 STRM 目标")
                except (OSError, ValueError) as exc:
                    raise HTTPException(404, "STRM 文件不可读取") from exc
            return _storage_resource(request, folder, path)
        if path.suffix.lower() == ".strm":
            kind, target = _stream_source(path, set())
            if kind == "remote":
                return _remote_stream_response(str(target), request.headers.get("range"), set(), head_only=request.method == "HEAD")
            path = Path(target)
            folder = library.source_folder(source.id)
            if not library.permits_target(folder, path):
                raise HTTPException(404, "未授权的 STRM 目标")
        return _file_stream_response(path, request.headers.get("range"), head_only=request.method == "HEAD")

    @_media_item_response()
    def lyrics(self, request: Request, item_id: str, version: str | None) -> StreamingResponse:
        """在音乐开关、成员和版本核对通过后，从对应存储读取歌词。"""
        path, source = self.view.select(item_id, version)
        folder = self.view.source_folder(source.id)
        lyrics = _lyrics_file(folder, path) if music_enabled() and _is_audio_path(path) else None
        if not lyrics:
            raise HTTPException(404, "未找到音乐歌词")
        if folder.storage != "local":
            return _storage_resource(request, folder, lyrics)
        return _file_stream_response(lyrics, request.headers.get("range"))

    @_media_item_response()
    def subtitle(self, request: Request, item_id: str, track: str) -> StreamingResponse:
        """
        在当前已授权版本的同目录查找匹配字幕。

        :param request: 当前字幕请求
        :param item_id: 当前作品
        :param track: 字幕文件名
        :return: 字幕文件流
        """
        path, source = self.view.select(item_id, request.query_params.get("media_source_id"))
        folder = self.view.source_folder(source.id)
        if folder.storage != "local":
            for candidate in files.storage_sidecars(folder, path):
                if (candidate.name == track and candidate.suffix.casefold() in _SUBTITLE_EXTENSIONS
                        and _is_matching_subtitle(path, candidate)):
                    return _storage_resource(request, folder, candidate)
            raise HTTPException(404, "字幕不可用")
        subtitle = _find_subtitle_path(path, track)
        if not files.contained(self.view.source_folder(source.id).root, subtitle):
            raise HTTPException(404, "字幕不可用")
        return _file_stream_response(subtitle, request.headers.get("range"))

    @_media_item_response()
    def preview(self, request: Request, item_id: str, index: int) -> StreamingResponse:
        """
        按真实章节或时间轴采样点返回缩略图。

        :param request: 当前资源请求
        :param item_id: 当前作品
        :param index: 章节下标
        :return: 限宽的预览图
        """
        if index in (-1, -2, -3):
            item_id = self.view.require(item_id).item_id
            if index == -1:
                asset, roots = self.view.art.get(item_id), self.view.poster_folders
            elif index == -2:
                asset, roots = self.view.backdrop_art.get(item_id), self.view.backdrop_folders
            else:
                asset, roots = self.view.thumb_art.get(item_id), self.view.thumb_folders
            if not asset:
                raise HTTPException(404, "无海报")
            folder = roots[item_id]
            width = request.query_params.get("poster_width")
            size = int(width) if (width in ("512", "768", "1280") and request.method == "GET"
                                  and "range" not in request.headers) else None
            if folder.storage != "local":
                return _storage_resource(request, folder, asset, poster_width=size)
            if size and (data := files.poster_image(folder, asset, size)):
                return _poster_response(data)
            if not files.contained(folder.root, asset):
                raise HTTPException(404, "无海报")
            return _file_stream_response(asset, request.headers.get("range"))
        path, source = self.view.select(item_id, request.query_params.get("media_source_id"))
        if self.view.source_folder(source.id).storage != "local" or index < 0 or not source.duration_ms:
            raise HTTPException(404, "无预览")
        if source.chapters:
            if index >= len(source.chapters):
                raise HTTPException(404, "无预览")
            position = source.chapters[index].start_ms
        else:
            position = index * max(60000, source.duration_ms // 100)
        if position >= source.duration_ms:
            raise HTTPException(404, "无预览")
        return _render(request, path, position / 1000, "preview")

    def convert(self, request: Request, item_id: str, path: Path, source: media.MediaServerMediaSource, session_id: str | None = None) -> StreamingResponse:
        """
        对已启用转换的库按需生成兼容清单或单个受限分片。

        :param request: 资源请求
        :param item_id: 当前媒体标识
        :param path: 已核验路径
        :param source: 已核验的转换档位
        :param session_id: 需要传给所有后续 HLS 请求的受控会话号
        :return: 清单或分片
        """
        duration = source.duration_ms or 0
        mode = source.id.split("_", 1)[1]
        params = {"itemid": item_id, "server": SERVER, "media_source_id": source.id}
        if session_id:
            params["play_session_id"] = session_id
        folder = self.view.source_folder(source.id)
        burn = self.view.burns.get(source.id)
        if burn and not files.contained(folder.root, burn.path):
            raise HTTPException(404, "字幕不可用")
        try:
            remote = folder.remote
            if remote and (remote.kind != "smb" or mode not in ("auto", "720") or burn):
                raise HTTPException(404, "媒体版本不可用")
            stamp = 0 if remote else path.stat().st_mtime_ns
            points = files.boundaries(path, stamp, duration, mode in ("aac", "remux", "fmp4"))
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(503, "无法生成分片索引，请改用原画或兼容 720p") from exc

        def render_segment(position: float, quality: str, length: float) -> StreamingResponse:
            """
            按选定原画的动态范围或直通轨道生成单个分片，共享文件不交给本机文件接口。
            """
            base_id = source.id.split("_", 1)[0]
            sources = self.view.require(item_id).media_sources
            original = next((item for item in sources if item.id == base_id), sources[0])
            video = next((track for track in original.streams if track.type == "video"), None)
            audio = files.default_audio_track(original.streams)
            copy_audio = not audio or (audio.codec or "").lower() == "aac"
            return _render(
                request, path, position, "720" if burn else quality,
                any(track.video_range in {"PQ", "HLG"} for track in original.streams),
                length, burn, remote,
                video_codec=video.codec if video else None,
                copy_audio=copy_audio,
                audio_index=audio.index if audio else None,
            )

        return hls_response(request, params, mode, points, render_segment)


async def watch_segment(request: Request) -> AsyncIterator[None]:
    """
    仅在生成分片期间等待 ASGI 断连通知。返回响应前结束监听，不与流式响应竞争接收消息。

    :param request: 当前的媒体请求
    :yields: 继续执行原有的授权和读取流程
    """
    if request.method != "GET" or "segment" not in request.query_params:
        yield
        return

    disconnect: Future[None] = Future()
    request.state.segment_disconnect = disconnect

    async def receive_disconnect() -> None:
        """
        等到客户端明确关闭连接，未收到断连消息时不干预转码。
        """
        while True:
            if (await request.receive())["type"] == "http.disconnect":
                await asyncio.sleep(_SEGMENT_RECONNECT_SECONDS)
                disconnect.set_result(None)
                return

    watcher = get_background_task_registry_compat(request).create(
        receive_disconnect(), owner="mediaserver.segment.disconnect"
    )
    try:
        yield
    finally:
        if not disconnect.done():
            disconnect.set_result(None)
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def _fmp4_hls_response(request: Request, url: str, points: tuple[float, ...], segment: str | None,
                       render_segment: Callable[[float, str, float], StreamingResponse]) -> StreamingResponse:
    """
    校验并响应分段 MP4 直通清单、初始化段（init.mp4）和媒体片段（*.m4s）。

    :param request: 播放器的清单或分片请求
    :param url: 已绑定授权参数的同源相对地址
    :param points: 当前原画的关键帧分片边界
    :param segment: 查询参数中的分片名
    :param render_segment: 按起点、档位和时长渲染单个片段的回调
    :return: 清单、初始化段或媒体分片响应
    """
    if segment is None:
        return _playlist_response(request, files.fmp4_playlist(url, points))
    if segment == "init.mp4":
        if request.method == "HEAD":
            return StreamingResponse(iter([]), media_type="video/mp4", headers={"Cache-Control": "private, no-store"})
        return render_segment(0.0, "fmp4_init", 0.1)
    if not re.fullmatch(r"[0-9]{1,7}[.]m4s", segment) or int(segment[:-4]) >= len(points) - 1:
        raise HTTPException(404, "无此媒体分片")
    if request.method == "HEAD":
        return StreamingResponse(iter([]), media_type="video/iso.segment", headers={"Cache-Control": "private, no-store"})
    index = int(segment[:-4])
    return render_segment(points[index], "fmp4", points[index + 1] - points[index])


def hls_response(request: Request, params: dict[str, str], mode: str, points: tuple[float, ...],
                 render_segment: Callable[[float, str, float], StreamingResponse]) -> StreamingResponse:
    """
    各来源共用同源清单、档位及分片边界校验，只有合法分片的 GET 请求才启动转码。

    :param request: 播放器的清单或分片请求
    :param params: 已授权的条目、版本、服务器和会话参数
    :param mode: 服务端选择的转换档位
    :param points: 当前原画的分片边界
    :param render_segment: 按起点、档位和长度生成一个已授权的分片
    :return: 主清单、媒体清单或分片响应
    """
    url = "stream?" + urlencode(params)
    quality = request.query_params.get("quality")
    segment = request.query_params.get("segment")
    if mode == "auto":
        if quality is None and segment is None:
            return _playlist_response(request, files.master_playlist(url))
        if quality not in ("480.m3u8", "720.m3u8"):
            raise HTTPException(404, "未知清晰度")
        mode = quality.split(".", 1)[0]
        url += "&quality=" + quality
    elif quality is not None:
        raise HTTPException(404, "当前版本不支持自适应码率")
    if mode == "fmp4":
        return _fmp4_hls_response(request, url, points, segment, render_segment)
    if segment is None:
        return _playlist_response(request, files.playlist(url, points))
    if not re.fullmatch(r"[0-9]{1,7}[.]ts", segment) or int(segment[:-3]) >= len(points) - 1:
        raise HTTPException(404, "无此媒体分片")
    if request.method == "HEAD":
        return StreamingResponse(iter([]), media_type="video/mp2t", headers={"Cache-Control": "private, no-store"})
    index = int(segment[:-3])
    return render_segment(points[index], mode, points[index + 1] - points[index])


def _playlist_response(request: Request, body: bytes) -> StreamingResponse:
    """
    主清单和媒体清单共享同一缓存策略，HEAD 仅返回原始长度。

    :param request: 当前资源请求
    :param body: 仅包含同源地址的清单
    :return: 不缓存的 HLS 清单
    """
    return StreamingResponse(iter([] if request.method == "HEAD" else [body]),
                             headers={"Content-Length": str(len(body)), "Cache-Control": "private, no-store"},
                             media_type="application/vnd.apple.mpegurl")


def _render(request: Request, path: Path | AbstractContextManager[str], position: float, mode: str, hdr: bool = False,
            length: float = files.SEGMENT_SECONDS, burn: files.BurnTrack | None = None,
            remote: StorageDirectory | None = None, *, video_codec: str | None = None,
            copy_audio: bool = False, audio_index: int | None = None) -> StreamingResponse:
    """
    不向客户端回显命令行、源文件或进程错误内容。

    :param request: 当前媒体请求，分片可携带独立的断连信号
    :param path: 已授权媒体路径或受控回环输入
    :param position: 时间轴位置
    :param mode: 转换档位
    :param length: 分片的准确时长
    :param burn: 可选的烧录字幕轨
    :param hdr: 是否映射动态范围
    :param remote: 已授权的共享目录
    :param video_codec: fMP4 直通时的源视频编码名
    :param copy_audio: fMP4 直通时是否直接复制默认音轨
    :param audio_index: fMP4 直通时默认音轨的流序号
    :return: 转换输出
    """
    try:
        data = files.render(
            path, position, mode, hdr, length, burn, remote=remote,
            disconnect=getattr(request.state, "segment_disconnect", None),
            video_codec=video_codec, copy_audio=copy_audio, audio_index=audio_index,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise HTTPException(503, "当前无法生成兼容媒体") from exc
    if not data:
        raise HTTPException(503, "当前无法生成兼容媒体")
    media_type = {
        "preview": "image/jpeg",
        "fmp4_init": "video/mp4",
        "fmp4": "video/iso.segment",
    }.get(mode, "video/mp2t")
    return StreamingResponse(iter([data]), media_type=media_type, headers={"Cache-Control": "private, no-store"})


def available(user: TokenPayload) -> bool:
    """
    只检查可见性，不在客户端列表请求中扫描目录。

    :param user: 已验证登录身份
    :return: 是否存在获准访问的目录
    """
    with media_library_scope(member=user):
        config = get_builtin_media_config()
        return bool(config and config.enabled)


class LocalMediaAccess:
    """
    当前成员的内建媒体服务。仅在单次请求内复用视图，不使用外部账号或管理员身份兜底。
    """

    name = SERVER
    kind = _TYPE
    filter_favorites = True
    cover_index = files.COVER_INDEX

    def __init__(self, user: TokenPayload, view: Any = None) -> None:
        """
        保存认证身份，可复用解析旧链接时已经授权的投影。
        """
        self.user = user
        self._view = view
        self._available: bool | None = None

    @classmethod
    def resolve(cls, user: TokenPayload, server: str | None, *, legacy_item: str | None = None,
                children: bool = False) -> Self | None:
        """
        在唯一的来源选择处识别保留名称。显式指定时即使已停用也不可回退到外部服务。

        :param user: 已验证的当前成员
        :param server: 显式服务名，未指定时只有兼容链接才尝试查找条目
        :param legacy_item: 旧链接中的条目编号或别名
        :param children: 选集需要同时装载子项
        :return: 此来源的请求对象，未命中时由外部服务处理
        """
        matched, view = MediaServerChain().member_source(user, server, legacy_item=legacy_item, children=children)
        return cls(user, view) if matched else None

    def _read(self, item_id: str | None = None, *, history: bool = False) -> Any:
        """
        选集、旧链接和同页收藏共享同一次授权视图。单条查询只装载目标作品。
        """
        if self._view is None:
            self._view = account_library(self.user, item_id, history=history)
        return self._view

    @contextmanager
    def browse(self, *, paged: bool = False) -> Iterator[tuple[MediaServerChain, dict[str, Any]]]:
        """
        只在本次调用期间绑定成员及必要的分页读取器，统一经媒体服务器链执行标准模块方法。

        :param paged: 浏览列表时允许按持久化索引取页
        :yields: 处理链及空的外部账号参数
        """
        chain = MediaServerChain()
        with _media_item_response(), chain.member_scope(self.user, paged=paged):
            yield chain, {}

    def cover(self, cover_id: str) -> StreamingResponse:
        """
        只为当前成员返回已授权的分库封面，禁止共用代理缓存。
        """
        data = files.library_cover(cover_id, self.user.sub, self.user.super_user is True)
        if not data:
            raise HTTPException(404, "媒体库封面不可用")
        return StreamingResponse(iter([data]), media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})

    def stream(self, item_id: str, *, history: bool = False) -> LocalStream:
        """
        播放清单读取断点，资源请求只复核条目和版本授权。
        """
        return LocalStream(self._read(item_id, history=history), self.user.sub)

    def play(self, item_id: str) -> Response[dict[str, Any]]:
        """
        将可见的旧编号转换成站内播放页或选集页，未授权时不透露条目。
        """
        view = self._read(item_id)
        item = view.items.get(view.aliases.get(item_id, item_id))
        if not item:
            return Response(success=False, message="未找到播放地址")
        page = "play" if item.can_play else "local"
        return Response(success=True, data={
            "url": f"/media-library/{page}?item={item.item_id}", "item_id": item.item_id,
            "server_type": self.kind, "server_id": self.name,
        })

    @_media_item_response()
    def identity(self, item_id: str) -> media.MediaServerItemDetail:
        """
        按成员权限解析规范编号，供集元数据和收藏查询使用。
        """
        return cast(media.MediaServerItemDetail, self._read(item_id).require(item_id))

    @_media_item_response()
    def episodes(self, item_id: str, season: int | None = None) -> dict[int, dict[int, str]]:
        """
        整剧与单季共用当前成员授权后的季集映射，保留特别篇。
        """
        rows: dict[int, dict[int, str]] = self._read(item_id).episodes_map(item_id)
        return rows if season is None else {season: rows.get(season, {})}

    def latest(self, count: int | None, page: int | None) -> list[media.MediaServerPlayItem]:
        """
        从同一份可见投影直接取页，不受远端最多返回条数的限制。
        """
        size = max(1, min(count or 20, 50))
        with self.browse(paged=True) as (chain, _):
            return chain.latest(server=self.name, count=size, offset=(max(page or 1, 1) - 1) * size) or []

    def set_played(self, item_id: str, played: bool) -> None:
        """
        按当前成员标记单片或整季的观看状态。
        """
        with self.browse() as (chain, _):
            if not chain.set_played(self.name, item_id, played=played, user_token=""):
                raise HTTPException(404, "媒体条目不可用")

    def delete(self, _item_id: str) -> None:
        """
        浏览服务始终只读，管理员也须经文件管理处理删除。
        """
        raise HTTPException(400, "本地媒体库只读，不支持删除文件")

    def report(self, payload: media.MediaServerProgressReportRequest) -> Response[media.MediaServerProgressReportResult]:
        """
        只有被接受的状态变更才通知宿主，迟到消息保持原有幂等回执。
        """
        with self.browse() as (chain, _):
            result = chain.report_progress_detail(**payload.model_dump())
        return Response(success=True, data=media.MediaServerProgressReportResult(
            reported=result["reported"], mode="userdata", play_session_id=payload.play_session_id,
        ))

    def visible(self, item_id: str) -> bool:
        """
        从当前目录定位收藏候选，禁用时不加载目录或历史。
        """
        if self._available is None:
            self._available = available(self.user)
        if not self._available:
            return False
        if self._view is None:
            self._view = account_library(self.user, history=True, paged=True)
        return bool(self._view.visible_ids((item_id,)))

    def load_favorite_cards(self, item_ids: tuple[str, ...]) -> None:
        """
        只为最终分页选择的作品装载可见卡片和观看状态。
        """
        if self._view is not None:
            self._view.load_visible_items(item_ids)

    @_media_item_response()
    def favorite_card(self, record: MediaServerFavoriteRecord) -> media.MediaServerPlayItem:
        """
        从当前授权视图生成卡片，禁止以历史快照替代已撤销的访问权限。
        """
        view = self._read(history=True)
        item: media.MediaServerPlayItem = view.card(view.require(record.item_id))
        item.favorite = True
        return item

    def favorite_id(self, item_id: str, *, removing: bool = False) -> str:
        """
        使用合并后的规范编号，取消收藏时允许清理失效记录。
        """
        try:
            return self.identity(item_id).item_id
        except HTTPException as exc:
            if removing and exc.status_code == 404:
                return item_id
            raise

    def favorite_detail(self, item_id: str, _title: str | None) -> media.MediaServerItemDetail:
        """
        仅以当前成员可读的真实元数据创建收藏。
        """
        return self.identity(item_id)
