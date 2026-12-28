"""
管理目录配置，按当前请求授权生成本地库播放链接、字幕、海报及流式响应。
"""

import re
import subprocess
from pathlib import Path
from typing import Any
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
from app.adapters.system.readonlystorage import storage_account, storage_labels
from app.api.principal import ApiPrincipal
from app.application.danmaku import is_danmaku_enabled
from app.application.localrefresh import local_scan_status, request_local_scan
from app.application.scheduling import update_local_library_job
from app.application.subscription.cards import LibraryCandidate
from app.chain.mediaserver import MediaServerChain
from app.runtime.features import music_enabled
from app.runtime.thread import ThreadHelper
from app.schemas.token import TokenPayload

LibraryChange = files.LibraryChange
LibrarySettings = files.LibrarySettings


def manage_libraries(members: dict[int, str], change: LibraryChange | None = None) -> LibrarySettings:
    """
    管理端变更按版本提交，成功后异步校准对应索引，不移除媒体或用户数据。
    """
    try:
        result = files.library_settings(members, change)
    except files.StaleLibrarySettings as exc:
        raise HTTPException(409, "配置已更改，请重新加载后再保存") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "请检查媒体库配置文件的读写权限") from exc
    result.storages, result.storage_types = storage_labels()
    if change:
        if change.action != "refresh":
            update_local_library_job()
        result.scan = request_local_scan(change.id or None if change.action == "refresh" else None)
    else:
        result.scan = local_scan_status()
    return result


SERVER = media.LOCAL_MEDIA_SERVER
_TYPE = "local"


def account_library(user: TokenPayload, item_id: str | None = None, *, history: bool = True, paged: bool = False) -> Any:
    """
    获取成员视图。宿主不可用时拒绝请求，不能回退到同名外部服务器。
    """
    view = MediaServerChain().user_library(user, item_id, history=history, paged=paged)
    if view is None:
        raise HTTPException(503, "本地媒体库未就绪")
    return view


def item_library(user: TokenPayload, server: str | None, item_id: str, *, children: bool = False) -> Any:
    """
    解析播放和选集链接所属的成员视图。显式来源不可跨库回退，旧链接仅在授权视图命中时选择本地库。

    :param user: 已验证的成员
    :param server: 链接中的媒体服务器名称，旧链接可不传
    :param item_id: 条目编号或合并前的别名
    :param children: 选集时同时装载可见的子项
    :return: 指定或命中的成员视图，外部服务器由调用方继续解析
    """
    if server and server != SERVER:
        return None
    if not server and not available(user):
        return None
    view = account_library(user, None if children else item_id, history=False)
    if server or view.aliases.get(item_id, item_id) in view.items:
        return view
    return None


def member_token(principal: ApiPrincipal) -> TokenPayload:
    """
    仅从已认证主体提取本机身份。缺少主键的旧调用不获得目录授权。
    """
    return TokenPayload(sub=getattr(principal, "id", None), super_user=principal.is_superuser is True)


async def member_candidates(user: TokenPayload, ids: set[str], titles: set[str]) -> list[LibraryCandidate]:
    """
    一批卡片只加载一次成员视图，逐版本分级后再计算季集。后台缓存不得作为成员授权依据。
    """
    if not getattr(user, "sub", None):
        return []

    def read() -> list[LibraryCandidate]:
        """
        在线程池执行配置和目录读取，不阻塞 API 事件循环。
        """
        if not available(user):
            return []
        view = account_library(user, history=False)
        seasons: dict[str, set[str]] = {}
        for row in view.items.values():
            if row.item_type == "Season" and row.series_id:
                seasons.setdefault(row.series_id, set()).add(str(row.season_number))
        return [LibraryCandidate(str(row.media_source) if row.media_source else None, row.media_id, row.title,
                                 str(row.year) if row.year else None, row.media_type, SERVER, row.item_id,
                                 frozenset(seasons.get(row.item_id, ())))
                for row in view.items.values() if not row.parent_id and (row.media_id in ids or row.title in titles)]

    return await ThreadHelper().run(read)


def _storage_resource(request: Request, folder: files.LocalFolder, path: Path) -> StreamingResponse:
    """从当前授权目录精确解析文件并代理原始内容，任何存储异常均不回退宿主机同名路径。"""
    try:
        directory = folder.remote
        if directory is None:
            raise OSError
        item = directory.get(path)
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


class LocalStream:
    """
    将已授权的本地媒体源转换为 HTTP 播放响应。
    """

    def __init__(self, view: Any):
        """
        仅持有本次请求的成员视图。
        """
        self.view = view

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
        url = str(request.url_for("stream_item_content").include_query_params(**query))
        audio = item.item_type == "Audio"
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
        return media.MediaServerStreamInfo(
            item_id=item_id, server=SERVER, server_type=_TYPE, title=item.title, file_name="stream.m3u8" if source.container == "hls" else path.name,
            file_size=source.size, media_source_id=source.id, duration_ms=source.duration_ms,
            resume_position_ms=item.resume_position_ms, play_session_id=self.view.history.begin(item_id, source.id),
            playback_routes=[media.MediaServerPlaybackRoute(kind="mp_proxy", url=url, requires_same_origin_auth=True)],
            subtitles=subtitles, content_url=url, chapters=chapters, progress_sync_mode="userdata",
            media_type="audio" if audio else "video", artist=item.artist, album=item.album, lyrics_url=lyrics,
            danmaku_enabled=not audio and is_danmaku_enabled(),
            series_name=item.series_name, season_number=item.season_number, episode_number=item.episode_number,
            year=parsed_year, tmdb_id=parsed_tmdb_id,
        )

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
            if asset and roots[item_id].storage != "local":
                return _storage_resource(request, roots[item_id], asset)
            if not asset or not files.contained(roots[item_id].root, asset):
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
        return _render(path, position / 1000, "preview")

    def convert(self, request: Request, item_id: str, path: Path, source: media.MediaServerMediaSource) -> StreamingResponse:
        """
        对已启用转换的库按需生成兼容清单或单个受限分片。

        :param request: 资源请求
        :param item_id: 当前媒体标识
        :param path: 已核验路径
        :param source: 已核验的转换档位
        :return: 清单或分片
        """
        segment = request.query_params.get("segment")
        duration = source.duration_ms or 0
        mode = source.id.split("_", 1)[1]
        query = urlencode({"itemid": item_id, "server": SERVER, "media_source_id": source.id})
        url = "stream?" + query
        quality = request.query_params.get("quality")
        if mode == "auto" and quality is None and segment is None:
            return _playlist_response(request, files.master_playlist(url))
        if mode == "auto":
            if quality not in ("480.m3u8", "720.m3u8"):
                raise HTTPException(404, "未知清晰度")
            mode = str(quality).split(".", 1)[0]
            url += "&quality=" + str(quality)
        elif quality is not None:
            raise HTTPException(404, "当前版本不支持自适应码率")
        burn = self.view.burns.get(source.id)
        if burn and not files.contained(self.view.source_folder(source.id).root, burn.path):
            raise HTTPException(404, "字幕不可用")
        try:
            points = files.boundaries(path, path.stat().st_mtime_ns, duration, mode in ("aac", "remux"))
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(503, "无法生成分片索引，请改用原画或兼容 720p") from exc
        if segment is None:
            return _playlist_response(request, files.playlist(url, points))
        if not re.fullmatch(r"[0-9]{1,7}[.]ts", segment) or int(segment[:-3]) >= len(points) - 1:
            raise HTTPException(404, "无此媒体分片")
        if request.method == "HEAD":
            return StreamingResponse(iter([]), media_type="video/mp2t")
        index = int(segment[:-3])
        original = files.source(path, source.id.split("_", 1)[0])
        return _render(path, points[index], "720" if burn else mode,
                       any(track.video_range in {"PQ", "HLG"} for track in original.streams),
                       points[index + 1] - points[index], burn)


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


def _render(path: Path, position: float, mode: str, hdr: bool = False,
            length: float = files.SEGMENT_SECONDS, burn: files.BurnTrack | None = None) -> StreamingResponse:
    """
    不向客户端回显命令行、源文件或进程错误内容。

    :param path: 已授权媒体
    :param position: 时间轴位置
    :param mode: 转换档位
    :param length: 分片的准确时长
    :param burn: 可选的烧录字幕轨
    :param hdr: 是否映射动态范围
    :return: 转换输出
    """
    try:
        data = files.render(path, position, mode, hdr, length, burn)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise HTTPException(503, "当前无法生成兼容媒体") from exc
    if not data:
        raise HTTPException(503, "当前无法生成兼容媒体")
    return StreamingResponse(iter([data]), media_type="image/jpeg" if mode == "preview" else "video/mp2t")


def available(user: TokenPayload) -> bool:
    """
    只检查可见性，不在客户端列表请求中扫描目录。

    :param user: 已验证登录身份
    :return: 是否存在获准访问的目录
    """
    return bool(files.folders(getattr(user, "sub", None), getattr(user, "super_user", False) is True))


def local_response(request: Request, user: TokenPayload, item_id: str, version: str | None) -> StreamingResponse:
    """
    对所有资源请求重做权限校验。相对 STRM 目标也必须是本库已收录文件。

    :param request: HTTP 资源请求
    :param user: 已验证的成员
    :param item_id: 条目标识
    :param version: 可选版本
    :return: 经过授权的文件或兼容媒体
    """
    library = account_library(user, item_id, history=False)
    path, source = library.select(item_id, version)
    folder = library.source_folder(source.id)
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
    if source.container == "hls":
        return LocalStream(library).convert(request, item_id, path, source)
    if path.suffix.lower() == ".strm":
        kind, target = _stream_source(path, set())
        if kind == "remote":
            return _remote_stream_response(str(target), request.headers.get("range"), set(), head_only=request.method == "HEAD")
        path = Path(target)
        folder = library.source_folder(source.id)
        if not library.permits_target(folder, path):
            raise HTTPException(404, "未授权的 STRM 目标")
    return _file_stream_response(path, request.headers.get("range"), head_only=request.method == "HEAD")
