"""
将显式启用的本地目录映射为已有媒体库接口中的服务器、季、集与文件版本。
"""

import re
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

import app.schemas.mediaserver as media
from app.adapters.mediastream import (
    _file_stream_response,
    _find_subtitle_path,
    _remote_stream_response,
    _stream_source,
    _subtitle_tracks,
)
from app.adapters.system import locallibrary as files
from app.application.localwatch import WatchHistory
from app.schemas.token import TokenPayload

SERVER = "MoviePilot Local"
_TYPE = "local"
_EPISODE = re.compile(r"(?i)^(.*?)S(\d{1,3})E(\d{1,4})(?!\d)")
_QUALITY = re.compile(r"(?i)[ ._-]+(?:2160p|1080[pi]|720p|480p|4k|uhd|web-dl|bluray|remux|hdr10|dv|x26[45])\b")
_YEAR = re.compile(r"(?:^|[ ._(])((?:19|20)\d{2})(?:$|[ ._)])")


def _number(value: Any) -> int:
    """
    仅接受非负整数计数和时间。

    :param value: 本地元数据值
    :return: 合法值或零
    """
    return value if type(value) is int and value > 0 else 0


def _cards(path: Path, folder: files.LocalFolder) -> list[media.MediaServerItemDetail]:
    """
    同一库内按元数据、年份及剧集坐标建立逻辑身份。

    :param path: 已确认在目录内的文件
    :param folder: 授权的媒体库
    :return: 由父至子的卡片列表
    """
    tags = files.metadata(folder.root, path)
    match = _EPISODE.search(path.stem)
    raw = _QUALITY.split(path.stem, maxsplit=1)[0]
    year = _YEAR.search(raw)
    title = tags.get("title") or raw.replace(".", " ").strip()
    common = {"server": SERVER, "server_type": _TYPE, "overview": tags.get("plot"),
              "year": tags.get("year") or (year[1] if year else None), "tmdb_id": tags.get("tmdbid"),
              "genres": [tags["genre"]] if tags.get("genre") else []}
    if not match and re.fullmatch(r"\d{1,3}", tags.get("season", "")) and re.fullmatch(r"\d{1,4}", tags.get("episode", "")):
        match = _EPISODE.match(f"S{tags['season']}E{tags['episode']}")
    if not match:
        key = tags.get("tmdbid") or _YEAR.sub("", title).strip().casefold()
        return [media.MediaServerItemDetail.model_validate({
            **common, "item_id": files.identity(folder.id, "movie", key, None if tags.get("tmdbid") else common["year"]),
            "title": title, "item_type": "Movie", "media_type": "电影", "can_play": True,
        })]
    parent = path.parent
    if re.fullmatch(r"(?i)season[ ._-]*[0-9]+|s[0-9]+|第.+季", parent.name) and parent.parent.is_relative_to(folder.root):
        parent = parent.parent
    show = tags.get("showtitle") or match[1].replace(".", " ").strip(" -_") or parent.name
    series = files.identity(folder.id, "series", show.casefold())
    season = files.identity(series, int(match[2]))
    series_info = {"server": SERVER, "server_type": _TYPE, "media_type": "电视剧", "series_name": show}
    return [
        media.MediaServerItemDetail.model_validate({
            **series_info, "item_id": series, "title": show, "item_type": "Series"}),
        media.MediaServerItemDetail.model_validate({
            **series_info, "item_id": season, "series_id": series, "parent_id": series,
            "season_number": int(match[2]), "title": f"第 {int(match[2])} 季", "item_type": "Season"}),
        media.MediaServerItemDetail.model_validate({
            **common, **series_info, "item_id": files.identity(season, int(match[3])),
            "series_id": series, "season_id": season, "parent_id": season, "title": title, "item_type": "Episode",
            "season_number": int(match[2]), "episode_number": int(match[3]), "can_play": True}),
    ]


class _Index:
    """
    与用户无关的目录索引。每个物理文件只在更新索引时读取描述。
    """

    def __init__(self, folder: files.LocalFolder, generation: int):
        """
        生成目录下全部文件及其父项关系。

        :param folder: 当前库
        :param generation: 目录快照代数
        """
        self.items: dict[str, media.MediaServerItemDetail] = {}
        self.paths: dict[str, dict[str, Path]] = {}
        self.updated: dict[str, int] = {}
        self.art: dict[str, Path] = {}
        for path in files.scan(folder.root, generation):
            self._append(folder, path)
        for item in self.items.values():
            if item.parent_id:
                parent = self.items[item.parent_id]
                parent.child_count = (parent.child_count or 0) + 1
                if item.item_type == "Season":
                    parent.season_count = parent.child_count

    def _append(self, folder: files.LocalFolder, path: Path) -> None:
        """
        将文件加入条目的可选版本集合，扫描中移动的文件留待下一轮。

        :param folder: 当前库
        :param path: 扫描得到的媒体路径
        """
        try:
            if not files.contained(folder.root, path):
                return
            stat = path.stat()
            cards = _cards(path, folder)
        except OSError:
            return
        for card in cards:
            self.items.setdefault(card.item_id, card)
            if card.item_id not in self.art:
                poster = files.artwork(folder.root, path, card.item_type)
                if poster:
                    self.art[card.item_id] = poster
                    self.items[card.item_id].poster = "/api/v1/mediaserver/chapter-image?" + urlencode(
                        {"server": SERVER, "itemid": card.item_id, "index": -1})
            self.updated[card.item_id] = max(stat.st_mtime_ns, self.updated.get(card.item_id, 0))
        versions = self.paths.setdefault(cards[-1].item_id, {})
        versions[files.identity(folder.id, str(path.relative_to(folder.root)))] = path


@lru_cache(maxsize=12)
def _index(library_id: str, root: Path, generation: int) -> _Index:
    """
    合并一分钟内的重复读取，缓存键不依赖账号，权限在每次请求上独立复核。

    :param library_id: 稳定库标识
    :param root: 库的绝对路径
    :param generation: 分钟时间桶
    :return: 不含观看记录的目录快照
    """
    return _Index(files.LocalFolder(id=library_id, name=library_id, root=root), generation)


class LocalLibrary:
    """
    一次请求的本地媒体访问视图。客户端不能传入文件路径或用户编号。
    """

    def __init__(self, user: TokenPayload, item_id: str | None = None, *, history: bool = True):
        """
        只加载当前请求可见的目录。

        :param history: 纯目录和资源请求不读取用户记录
        :param item_id: 仅查询指定条目时避免全量读取历史
        :param user: 宿主已核验的登录或资源令牌
        """
        self.history = WatchHistory(getattr(user, "username", None) or "")
        self.folders = files.folders(getattr(user, "sub", None), getattr(user, "super_user", False) is True)
        self.items: dict[str, media.MediaServerItemDetail] = {}
        self.locations: dict[str, files.LocalFolder] = {}
        self.paths: dict[str, dict[str, Path]] = {}
        self.updated: dict[str, int] = {}
        self.watched: dict[str, int] = {}
        self.art: dict[str, Path] = {}
        generation = int(time.monotonic() // 60)
        for folder in self.folders:
            snapshot = _index(folder.id, folder.root, generation)
            for key in ((item_id,) if item_id else snapshot.items.keys()):
                if key not in snapshot.items:
                    continue
                self.items[key] = snapshot.items[key].model_copy()
                self.locations[key] = folder
                self.updated[key] = snapshot.updated[key]
                if key in snapshot.art:
                    self.art[key] = snapshot.art[key]
                if key in snapshot.paths:
                    self.paths[key] = snapshot.paths[key]
        if history:
            self._populate()

    def _populate(self) -> None:
        """
        统计子项并按当前成员填充进度，无权访问的目录不会参与统计。
        """
        for item in self.items.values():
            if not item.can_play:
                continue
            data = self.history.read(item.item_id)
            item.played = data.get("played") is True
            item.resume_position_ms = _number(data.get("position"))
            item.duration_ms = _number(data.get("duration")) or None
            self.watched[item.item_id] = _number(data.get("updated"))
            if item.duration_ms:
                item.played_percentage = min(100, 100 * item.resume_position_ms / item.duration_ms)

        for item in self.items.values():
            if item.item_type == "Episode":
                for parent_id in (item.series_id, item.season_id):
                    if parent_id and parent_id in self.items:
                        parent = self.items[parent_id]
                        parent.episode_count = (parent.episode_count or 0) + 1
                        parent.unplayed_count = (parent.unplayed_count or 0) + int(not item.played)
                        parent.played = parent.unplayed_count == 0

    def mark_played(self, item_id: str, played: bool) -> None:
        """
        整季或整剧操作仅更新本成员能访问的分集，父项状态在查询时重新汇总。

        :param item_id: 当前条目、季或剧
        :param played: 已观看标记
        """
        item = self.require(item_id)
        if item.can_play:
            self.history.played(item_id, played)
            return
        for episode in self.items.values():
            if episode.item_type == "Episode" and item_id in (episode.series_id, episode.season_id):
                self.history.played(episode.item_id, played)

    def filters(self, library_id: str | None) -> media.MediaServerFilterOptions:
        """
        从实际可见条目生成筛选项。

        :param library_id: 需要列出的目录
        :return: 该库可用的筛选及排序方式
        """
        rows = [item for item in self.items.values() if not item.parent_id and
                (not library_id or self.locations[item.item_id].id == library_id)]
        return media.MediaServerFilterOptions(
            sort_options=["date_created", "name"], item_types=sorted({item.item_type for item in rows}),
            genres=sorted({genre for item in rows for genre in item.genres}),
            years=sorted({int(str(item.year)) for item in rows if re.fullmatch(r"[0-9]{4}", str(item.year))},
                         reverse=True))

    def require(self, item_id: str) -> media.MediaServerItemDetail:
        """
        找不到条目和无权访问均返回相同结果。

        :param item_id: 不含路径的条目标识
        :return: 已授权条目
        """
        if item_id not in self.items:
            raise HTTPException(404, "媒体条目不可用")
        return self.items[item_id]

    def detail(self, item_id: str) -> media.MediaServerItemDetail:
        """
        仅在详情或播放时按需探测真实轨道。

        :param item_id: 条目标识
        :return: 包含当前所有可用版本的详情
        """
        item = self.require(item_id)
        item.media_sources = []
        for key, path in self.paths.get(item_id, {}).items():
            if files.contained(self.locations[item_id].root, path):
                item.media_sources.append(files.source(path, key))
        if item.media_sources:
            item.duration_ms = item.media_sources[0].duration_ms or item.duration_ms
            item.chapters = item.media_sources[0].chapters
            if self.locations[item_id].convert:
                for original in list(item.media_sources):
                    for profile in files.compatible(original):
                        profile.name = f"{profile.name} · {original.name}"
                        item.media_sources.append(profile)
        return item

    def select(self, item_id: str, version: str | None) -> tuple[Path, media.MediaServerMediaSource]:
        """
        版本必须属于当前文件。无效的版本不回退到默认版本。

        :param item_id: 条目标识
        :param version: 可选文件或转换档位标识
        :return: 已授权的本地路径和版本
        """
        self.require(item_id)
        if version:
            key = version.split("_", 1)[0]
            path = self.paths.get(item_id, {}).get(key)
            if path is None:
                raise HTTPException(404, "媒体版本不可用")
            self.paths[item_id] = {key: path}
        for source in self.detail(item_id).media_sources:
            if version and version != source.id:
                continue
            path = self.paths[item_id][source.id.split("_", 1)[0]]
            if files.contained(self.locations[item_id].root, path):
                return path, source
        raise HTTPException(404, "媒体版本不可用")

    def libraries(self) -> list[media.MediaServerLibrary]:
        """
        返回库列表，避免暴露物理目录。

        :return: 各库顶层作品数量
        """
        return [media.MediaServerLibrary(id=folder.id, item_id=folder.id, server=SERVER, server_type=_TYPE,
                                         name=folder.name, type="mixed", item_count=sum(
                                             self.locations[item.item_id] == folder and not item.parent_id
                                             for item in self.items.values())) for folder in self.folders]

    def browse(self, *, offset: int, limit: int, **query: Any) -> media.MediaServerBrowsePage:
        """
        对已授权的目录、剧集或季做筛选和稳定分页。

        :param offset: 起始偏移
        :param limit: 每页数量
        :param query: 库、类型、关键词和观看状态过滤参数
        :return: 浏览分页
        """
        rows = [item for item in self.items.values() if self._matches(item, query)]
        if query.get("parent_id"):
            rows.sort(key=lambda item: (item.season_number or 0, item.episode_number or 0))
        else:
            rows.sort(key=lambda item: item.title.casefold())
            if query.get("sort_by") != "name":
                rows.sort(key=lambda item: self.updated[item.item_id])
            if query.get("sort_order") == "desc":
                rows.reverse()
        end = min(len(rows), offset + limit)
        return media.MediaServerBrowsePage(items=list(rows[offset:end]), total_count=len(rows), start_index=offset,
                                           limit=limit, has_more=end < len(rows), next_start_index=end)

    def _matches(self, item: media.MediaServerItemDetail, query: dict[str, Any]) -> bool:
        """
        只有命中全部非空条件的卡片才可见。

        :param item: 候选卡片
        :param query: 当前浏览条件
        :return: 是否显示
        """
        library = query.get("library_id")
        kinds = str(query.get("item_type") or "").casefold().split(",")
        played = query.get("played_filter")
        return all((
            item.parent_id == (query.get("parent_id") or None),
            not library or self.locations[item.item_id].id == library,
            not kinds[0] or item.item_type.casefold() in kinds,
            not query.get("year") or str(query["year"]) == str(item.year),
            not query.get("genre") or query["genre"] in item.genres,
            played not in ("played", "unplayed") or bool(item.played) == (played == "played"),
            str(query.get("keyword") or "").strip().casefold() in item.title.casefold(),
        ))

    def home(self, limit: int, resume: bool = False, offset: int = 0, **query: Any) -> list[media.MediaServerPlayItem]:
        """
        统一生成最新入库、继续观看和搜索结果。

        :param limit: 最大条目数
        :param resume: 仅列出有效断点
        :param offset: 分页偏移
        :param query: 可选搜索条件
        :return: 首页卡片
        """
        rows: list[media.MediaServerBrowseItem]
        if resume:
            rows = [item for item in self.items.values() if item.resume_position_ms and not item.played]
            rows.sort(key=lambda item: self.watched.get(item.item_id, 0), reverse=True)
        else:
            rows = self.browse(offset=0, limit=len(self.items), sort_order="desc", **query).items
        return [media.MediaServerPlayItem(server=SERVER, item_id=item.item_id, id=item.item_id, title=item.title,
                                          type=item.media_type, item_type=item.item_type, year=item.year,
                                          server_type=_TYPE, played=item.played, percent=item.played_percentage,
                                          image=item.poster, unplayed_count=item.unplayed_count)
                for item in rows[offset:offset + limit]]

    def manifest(self, request: Request, item_id: str, version: str | None) -> media.MediaServerStreamInfo:
        """
        生成同源清单，字幕和章节与当前播放版本一致。

        :param request: 资源链接来源
        :param item_id: 当前作品
        :param version: 用户所选版本
        :return: 播放上下文
        """
        path, source = self.select(item_id, version)
        item = self.require(item_id)
        query = {"itemid": item_id, "server": SERVER, "media_source_id": source.id}
        url = str(request.url_for("stream_item_content").include_query_params(**query))
        subtitles = _subtitle_tracks(item_id, path, request, SERVER)
        for track in subtitles:
            track.url = str(request.url_for("stream_item_subtitle").include_query_params(**query, subtitle_id=track.subtitle_id))
        chapters = [chapter.model_copy() for chapter in source.chapters]
        if source.duration_ms and not chapters:
            step = max(60000, source.duration_ms // 100)
            chapters = [media.MediaServerChapter(start_ms=ms, title=f"预览 {ms // 60000} 分钟") for ms in range(0, source.duration_ms, step)]
        for index, chapter in enumerate(chapters):
            chapter.image_url = str(request.url_for("mediaserver_chapter_image").include_query_params(**query, index=index))
        return media.MediaServerStreamInfo(
            item_id=item_id, server=SERVER, server_type=_TYPE, title=item.title, file_name="stream.m3u8" if source.container == "hls" else path.name,
            file_size=source.size, media_source_id=source.id, duration_ms=source.duration_ms,
            resume_position_ms=item.resume_position_ms, play_session_id=self.history.begin(item_id, source.id),
            playback_routes=[media.MediaServerPlaybackRoute(kind="mp_proxy", url=url, requires_same_origin_auth=True)],
            subtitles=subtitles, content_url=url, chapters=chapters, progress_sync_mode="userdata",
            series_name=item.series_name, season_number=item.season_number, episode_number=item.episode_number,
        )

    def subtitle(self, request: Request, item_id: str, track: str) -> StreamingResponse:
        """
        在当前已授权版本的同目录查找匹配字幕。

        :param request: 当前字幕请求
        :param item_id: 当前作品
        :param track: 字幕文件名
        :return: 字幕文件流
        """
        path, _ = self.select(item_id, request.query_params.get("media_source_id"))
        subtitle = _find_subtitle_path(path, track)
        if not files.contained(self.locations[item_id].root, subtitle):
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
        if index == -1:
            poster = self.art.get(item_id)
            if not poster or not files.contained(self.locations[item_id].root, poster):
                raise HTTPException(404, "无海报")
            return _file_stream_response(poster, request.headers.get("range"))
        path, source = self.select(item_id, request.query_params.get("media_source_id"))
        if index < 0 or not source.duration_ms:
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
        try:
            points = files.boundaries(path, path.stat().st_mtime_ns, duration, mode != "720")
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(503, "无法生成分片索引，请改用原画或兼容 720p") from exc
        if segment is None:
            query = urlencode({"itemid": item_id, "server": SERVER, "media_source_id": source.id})
            body = files.playlist("stream?" + query, points)
            return StreamingResponse(iter([] if request.method == "HEAD" else [body]),
                                     headers={"Content-Length": str(len(body)), "Cache-Control": "private, no-store"},
                                     media_type="application/vnd.apple.mpegurl")
        if not re.fullmatch(r"[0-9]{1,7}[.]ts", segment) or int(segment[:-3]) >= len(points) - 1:
            raise HTTPException(404, "无此媒体分片")
        if request.method == "HEAD":
            return StreamingResponse(iter([]), media_type="video/mp2t")
        index = int(segment[:-3])
        original = files.source(path, source.id.split("_", 1)[0])
        return _render(path, points[index], mode, any(track.video_range in {"PQ", "HLG"} for track in original.streams),
                       points[index + 1] - points[index])


def _render(path: Path, position: float, mode: str, hdr: bool = False, length: float = files.SEGMENT_SECONDS) -> StreamingResponse:
    """
    不向客户端回显命令行、源文件或进程错误内容。

    :param path: 已授权媒体
    :param position: 时间轴位置
    :param mode: 转换档位
    :param length: 分片的准确时长
    :param hdr: 是否映射动态范围
    :return: 转换输出
    """
    try:
        data = files.render(path, position, mode, hdr, length)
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
    library = LocalLibrary(user, item_id, history=False)
    path, source = library.select(item_id, version)
    if source.container == "hls":
        return library.convert(request, item_id, path, source)
    if path.suffix.lower() == ".strm":
        kind, target = _stream_source(path, set())
        if kind == "remote":
            return _remote_stream_response(str(target), request.headers.get("range"), set(), head_only=request.method == "HEAD")
        path = Path(target)
        folder = library.locations[item_id]
        if path not in files.inventory(folder.root) or not files.contained(folder.root, path):
            raise HTTPException(404, "未授权的 STRM 目标")
    return _file_stream_response(path, request.headers.get("range"), head_only=request.method == "HEAD")
