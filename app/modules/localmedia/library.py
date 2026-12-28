"""
为当前已认证成员建立只读媒体库视图，目录快照可复用，授权与观看记录不跨请求缓存。
"""

import random
import re
import time
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException

import app.schemas.mediaserver as media
from app.adapters.mediastream import _is_matching_subtitle
from app.adapters.system import locallibrary as files
from app.application.localwatch import WatchHistory
from app.application.mediaserver import MediaServerBrowseName, build_media_server_browse_index
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER as SERVER
from app.schemas.token import TokenPayload
from app.schemas.types import MediaSource

_TYPE = "local"
_EPISODE = re.compile(r"(?i)^(.*?)S(\d{1,3})E(\d{1,4})(?!\d)")
_QUALITY = re.compile(r"(?i)[ ._-]+(?:2160p|1080[pi]|720p|480p|4k|uhd|web-dl|bluray|remux|hdr10|dv|x26[45])\b")
_YEAR = re.compile(r"(?:^|[ ._(])((?:19|20)\d{2})(?:$|[ ._)])")
_ITEM_TYPE_ALIASES = {
    "movie": "movie",
    "movies": "movie",
    "电影": "movie",
    "電影": "movie",
    "series": "series",
    "tv": "series",
    "show": "series",
    "电视剧": "series",
    "電視劇": "series",
    "剧集": "series",
    "劇集": "series",
    "season": "season",
    "季": "season",
    "episode": "episode",
    "集": "episode",
}


def _split_tags(raw: str | None) -> list[str]:
    """
    拆分多值 NFO 标签，去除空白并保持去重后的原始顺序。
    """
    if not raw:
        return []
    return list(dict.fromkeys(part.strip() for part in raw.splitlines() if part.strip()))


def _parse_rating(raw: str | None) -> float | None:
    """
    将 NFO 评分文本归一化到 0 至 10 区间，忽略无效值。
    """
    if not raw:
        return None
    try:
        value = round(float(raw.strip()), 1)
    except ValueError:
        return None
    return value if 0.0 < value <= 10.0 else None


def _parse_runtime_ms(raw: str | None) -> int | None:
    """
    将 NFO 分钟时长文本转换为毫秒。
    """
    if not raw:
        return None
    matched = re.search(r"(\d+(?:\.\d+)?)", raw)
    if not matched:
        return None
    minutes = float(matched.group(1))
    return int(minutes * 60000) if 0 < minutes <= 1440 else None


def _normalize_item_types(raw: object) -> set[str]:
    """
    将中英文媒体维度别名归一化为标准条目类型集合。
    """
    values = [part.strip().casefold() for part in str(raw or "").split(",") if part.strip()]
    return {_ITEM_TYPE_ALIASES.get(value, value) for value in values}


def _nfo_metadata_fields(tags: dict[str, str]) -> dict[str, Any]:
    """
    将已解析的本地 NFO 字段映射为媒体卡片公共元数据。
    """
    tmdb_id = tags.get("tmdbid")
    fields: dict[str, Any] = {
        "overview": tags.get("plot"),
        "original_title": tags.get("originaltitle"),
        "tagline": tags.get("tagline"),
        "premiere_date": tags.get("premiered") or tags.get("aired"),
        "rating": _parse_rating(tags.get("rating")),
        "duration_ms": _parse_runtime_ms(tags.get("runtime")),
        "tmdb_id": tmdb_id,
        "imdb_id": tags.get("imdbid"),
        "genres": _split_tags(tags.get("genre")),
        "studios": _split_tags(tags.get("studio")),
    }
    if tmdb_id and re.fullmatch(r"[1-9][0-9]*", tmdb_id):
        fields["media_source"] = MediaSource.TMDB
        fields["media_id"] = tmdb_id
    return fields


def _number(value: Any) -> int:
    """
    仅接受非负整数计数和时间。

    :param value: 本地元数据值
    :return: 合法值或零
    """
    return value if type(value) is int and value > 0 else 0


def _cards(path: Path, folder: files.LocalFolder, aliases: dict[str, str],
           sidecars: files.Sidecars | None = None) -> list[media.MediaServerItemDetail]:
    """
    同一库内按元数据、年份及剧集坐标建立逻辑身份。

    :param path: 已确认在目录内的文件
    :param folder: 授权的媒体库
    :param aliases: 记录合并前可沿用的本库编号
    :param sidecars: 可复用的 NFO 描述字段
    :return: 由父至子的卡片列表
    """
    tags = files.metadata(folder.root, path, sidecars)
    match = _EPISODE.search(path.stem)
    raw = _QUALITY.split(path.stem, maxsplit=1)[0]
    year = _YEAR.search(raw)
    title = tags.get("title") or raw.replace(".", " ").strip()
    common = {
        "server": SERVER,
        "server_type": _TYPE,
        "year": tags.get("year") or (year[1] if year else None),
        **_nfo_metadata_fields(tags),
    }
    if not match and re.fullmatch(r"\d{1,3}", tags.get("season", "")) and re.fullmatch(r"\d{1,4}", tags.get("episode", "")):
        match = _EPISODE.match(f"S{tags['season']}E{tags['episode']}")
    if not match:
        key = tags.get("tmdbid") or _YEAR.sub("", title).strip().casefold()
        movie = files.identity(folder.id, "movie", key, None if tags.get("tmdbid") else common["year"])
        if folder.merge_group and re.fullmatch(r"[1-9][0-9]*", tags.get("tmdbid", "")):
            merged_movie = files.identity("local-group", folder.merge_group, "movie", key)
            aliases[movie] = merged_movie
            movie = merged_movie
        return [media.MediaServerItemDetail.model_validate({
            **common, "item_id": movie,
            "title": title, "item_type": "Movie", "media_type": "电影", "can_play": True,
        })]
    parent = path.parent
    if re.fullmatch(r"(?i)season[ ._-]*[0-9]+|s[0-9]+|第.+季|specials", parent.name) and parent.parent.is_relative_to(folder.root):
        parent = parent.parent
    show_tags = (sidecars.get(parent / "tvshow.nfo") or {}) if sidecars else files.show_metadata(folder.root, parent)
    show = show_tags.get("title") or tags.get("showtitle") or match[1].replace(".", " ").strip(" -_") or parent.name
    show_year_match = _YEAR.search(parent.name)
    show_year = show_tags.get("year") or (show_year_match[1] if show_year_match else None) or common["year"]
    season_num = int(match[2])
    episode_num = int(match[3])
    season_title = "特别篇" if season_num == 0 else f"第 {season_num} 季"
    series = files.identity(folder.id, "series", show.casefold())
    season = files.identity(series, season_num)
    if folder.merge_group:
        tmdb = tags.get("showtmdbid") or show_tags.get("tmdbid") or ""
        if re.fullmatch(r"[1-9][0-9]*", tmdb):
            merged = files.identity("local-group", folder.merge_group, "series", tmdb)
            merged_season = files.identity(merged, season_num)
            for legacy, current in ((series, merged), (season, merged_season),
                                    (files.identity(season, episode_num), files.identity(merged_season, episode_num))):
                # 旧库中同名不同剧可能共用过一个编号，不能把旧记录猜给任一部。
                aliases[legacy] = current if aliases.get(legacy, current) == current else ""
            series, season = merged, merged_season
    series_info = {"server": SERVER, "server_type": _TYPE, "media_type": "电视剧", "series_name": show}
    return [
        media.MediaServerItemDetail.model_validate({
            **series_info,
            **_nfo_metadata_fields(show_tags),
            "item_id": series,
            "title": show,
            "item_type": "Series",
            "year": show_year,
        }),
        media.MediaServerItemDetail.model_validate({
            **series_info, "item_id": season, "series_id": series, "parent_id": series,
            "season_number": season_num, "title": season_title, "season_name": season_title, "item_type": "Season"}),
        media.MediaServerItemDetail.model_validate({
            **common, **series_info, "item_id": files.identity(season, episode_num),
            "series_id": series, "season_id": season, "parent_id": season, "title": title, "item_type": "Episode",
            "season_number": season_num, "season_name": season_title, "episode_number": episode_num, "can_play": True}),
    ]


class _Cards:
    """
    一层目录的卡片与版本。独立保留原始卡片，避免聚合季集数量或用户状态时污染下一轮。
    """

    def __init__(self, folder: files.LocalFolder, videos: dict[Path, int], sidecars: files.Sidecars | None = None):
        """
        只在当前目录变化时读取 NFO 和定位图片。

        :param folder: 稳定的库标识与绝对根路径
        :param videos: 本次可见的媒体文件与修改时间
        :param sidecars: 初次构建或目录变更时可复用的描述数据
        """
        self.aliases: dict[str, str] = {}
        self.items: dict[str, media.MediaServerItemDetail] = {}
        self.paths: dict[str, dict[str, Path]] = {}
        self.updated: dict[str, int] = {}
        self.art: dict[str, Path] = {}
        self.backdrop_art: dict[str, Path] = {}
        self.thumb_art: dict[str, Path] = {}
        for path, modified in videos.items():
            if not sidecars and not files.contained(folder.root, path):
                continue
            description = path
            if (path.suffix.lower() == ".m2ts" and path.parent.name.upper() == "STREAM"
                    and path.parent.parent.name.upper() == "BDMV" and path.parents[2].is_relative_to(folder.root)):
                disc = path.parents[2]
                description = disc / (disc.name + ".m2ts")
            cards = _cards(description, folder, self.aliases, sidecars)
            for card in cards:
                self.items.setdefault(card.item_id, card)
                if card.item_id not in self.art:
                    poster = files.artwork(folder.root, description, card.item_type, sidecars)
                    if poster:
                        self.art[card.item_id] = poster
                if card.item_id not in self.backdrop_art:
                    backdrop = files.backdrop_artwork(folder.root, description, card.item_type, sidecars)
                    if backdrop:
                        self.backdrop_art[card.item_id] = backdrop
                if card.item_type == "Episode" and card.item_id not in self.thumb_art:
                    thumb = files.episode_thumb(folder.root, description, sidecars)
                    if thumb:
                        self.thumb_art[card.item_id] = thumb
                self.updated[card.item_id] = max(modified, self.updated.get(card.item_id, 0))
            versions = self.paths.setdefault(cards[-1].item_id, {})
            versions[files.identity(folder.id, str(path.relative_to(folder.root)))] = path


class _Index:
    """
    不包含观看记录的只读汇总。按路径排序确保跨目录版本和海报选择稳定。
    """

    def __init__(self, groups: dict[Path, _Cards]):
        """
        从有效目录合并当前可见条目，删除最后一份文件时自动移除父级和旧版本。

        :param groups: 每层目录的可复用卡片
        """
        self.aliases: dict[str, str] = {}
        self.items: dict[str, media.MediaServerItemDetail] = {}
        self.paths: dict[str, dict[str, Path]] = {}
        self.updated: dict[str, int] = {}
        self.art: dict[str, Path] = {}
        self.backdrop_art: dict[str, Path] = {}
        self.thumb_art: dict[str, Path] = {}
        for directory in sorted(groups):
            self._merge(groups[directory])
        self.previous: dict[str, list[str]] = {}
        for legacy, current in self.aliases.items():
            if current and legacy not in self.items:
                self.previous.setdefault(current, []).append(legacy)
        for item in self.items.values():
            if item.parent_id:
                parent = self.items[item.parent_id]
                parent.child_count = (parent.child_count or 0) + 1
                if item.item_type == "Season":
                    parent.season_count = parent.child_count
            if item.item_id in self.art:
                item.poster = "/api/v1/mediaserver/chapter-image?" + urlencode(
                    {"server": SERVER, "itemid": item.item_id, "index": -1})
            if item.item_id in self.backdrop_art:
                item.backdrop = "/api/v1/mediaserver/chapter-image?" + urlencode(
                    {"server": SERVER, "itemid": item.item_id, "index": -2})
            if item.item_id in self.thumb_art:
                item.thumb = "/api/v1/mediaserver/chapter-image?" + urlencode(
                    {"server": SERVER, "itemid": item.item_id, "index": -3})

    def restricted(self, folder: files.LocalFolder, ratings: list[str], item_id: str | None) -> "_Index":
        """
        从通过分级的版本重建卡片，避免不允许的版本泄漏简介、海报、季集或总数。
        播放请求只复核目标的版本，分级调整无需等待目录重新扫描。

        :param folder: 当前已授权媒体库
        :param ratings: 当前用户的分级白名单
        :param item_id: 单个资源请求的条目标识
        :return: 不与其他成员共享的受限索引
        """
        allowed = {name.strip().casefold() for name in ratings if name.strip()}
        if not allowed or (item_id and item_id not in self.items):
            return _Index({})
        candidates = (self.paths[item_id],) if item_id in self.paths else self.paths.values()
        videos: dict[Path, int] = {}
        for versions in candidates:
            for path in versions.values():
                if files.rating_allowed(folder.root, path, allowed):
                    try:
                        videos[path] = path.lstat().st_mtime_ns
                    except OSError:
                        continue
        return _Index({folder.root: _Cards(folder, videos)})

    def _merge(self, group: _Cards) -> None:
        """
        多个目录可以包含同一剧集或同一作品的不同版本，取各自最新修改时间。

        :param group: 一层目录的只读卡片集合
        """
        for legacy, current in group.aliases.items():
            self.aliases[legacy] = current if self.aliases.get(legacy, current) == current else ""
        for key, item in group.items.items():
            if key not in self.items:
                self.items[key] = item.model_copy()
            self.updated[key] = max(group.updated[key], self.updated.get(key, 0))
            if key in group.art:
                self.art.setdefault(key, group.art[key])
            if key in group.backdrop_art:
                self.backdrop_art.setdefault(key, group.backdrop_art[key])
            if key in group.thumb_art:
                self.thumb_art.setdefault(key, group.thumb_art[key])
            if key in group.paths:
                self.paths.setdefault(key, {}).update(group.paths[key])


class _LibraryIndex:
    """
    按库和授权目录保留一份汇总；刷新完成后一次替换，旧请求继续使用自己的快照。
    """

    def __init__(self, folder: files.LocalFolder):
        """
        仅创建与库标识绑定的空索引，不缓存用户列表或转换权限。

        :param folder: 不含用户授权的库标识和根路径
        """
        self._folder = folder
        self._lock = Lock()
        self._directories: dict[Path, files.DirectorySnapshot] = {}
        self._groups: dict[Path, _Cards] = {}
        self._snapshot = _Index({})

    def _reuse(self, path: Path, directories: dict[Path, files.DirectorySnapshot]) -> bool:
        """
        剧集海报可以来自父级目录，父级新增或删除海报时也需要更新子级卡片。

        :param path: 当前目录
        :param directories: 本次扫描结果
        :return: 当前层是否可以沿用上次的卡片
        """
        if self._directories.get(path) is not directories[path]:
            return False
        if path.name.upper() == "STREAM" and path.parent.name.upper() == "BDMV":
            return self._directories.get(path.parent.parent) is directories.get(path.parent.parent)
        old_parent = self._directories.get(path.parent)
        parent = directories.get(path.parent)
        return old_parent is parent or bool(
            old_parent and parent and all(old_parent.sidecars.get(name) == parent.sidecars.get(name)
                                          for name in set(old_parent.sidecars) | set(parent.sidecars))
        )

    def read(self, generation: int) -> _Index:
        """
        未变化时直接返回快照。仅重建发生变化的目录，不依赖请求用户。

        :param generation: 单调时钟的分钟数
        :return: 与该目录树对应的汇总
        """
        with self._lock:
            directories = files.scan(self._folder.root).read(generation)
            if directories is not self._directories:
                sidecars = files.Sidecars(self._folder.root, directories)
                groups = {
                    path: self._groups[path] if self._reuse(path, directories)
                    else _Cards(self._folder, entry.videos, sidecars)
                    for path, entry in directories.items() if entry.videos
                }
                self._snapshot = _Index(groups)
                self._groups = groups
                self._directories = directories
            return self._snapshot


@lru_cache(maxsize=12)
def _index(library_id: str, root: Path, merge_group: str = "", version: int = 0) -> _LibraryIndex:
    """
    同一路径可配置为不同媒体库，每个库独立生成条目标识和版本标识。

    :param library_id: 稳定库标识
    :param root: 库的绝对路径
    :param merge_group: 受信任的跨库归并范围
    :param version: 本地媒体库配置变更代数，保存或刷新后自动隔离旧索引
    :return: 该库的增量索引
    """
    del version
    return _LibraryIndex(files.LocalFolder(id=library_id, name=library_id, root=root, merge_group=merge_group))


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
        self.burns: dict[str, files.BurnTrack] = {}
        self.history = WatchHistory(getattr(user, "username", None) or "")
        member = getattr(user, "sub", None)
        administrator = getattr(user, "super_user", False) is True
        self.folders = files.folders(member, administrator)
        self.aliases: dict[str, str] = {}
        self.items: dict[str, media.MediaServerItemDetail] = {}
        self.locations: dict[str, files.LocalFolder] = {}
        self.paths: dict[str, dict[str, Path]] = {}
        self.updated: dict[str, int] = {}
        self.watched: dict[str, int] = {}
        self.art: dict[str, Path] = {}
        self.backdrop_art: dict[str, Path] = {}
        self.thumb_art: dict[str, Path] = {}
        self.poster_roots: dict[str, Path] = {}
        self.backdrop_roots: dict[str, Path] = {}
        self.thumb_roots: dict[str, Path] = {}
        self.membership: dict[str, set[str]] = {}
        self.sources: dict[str, files.LocalFolder] = {}
        self._ratings: dict[str, list[str]] = {}
        generation = int(time.monotonic() // 60)
        config_version = files.settings_version()
        snapshots = [(folder, _index(folder.id, folder.root, folder.merge_group, config_version).read(generation))
                     for folder in self.folders]
        target = next((index.aliases[item_id] for _, index in snapshots
                       if item_id and index.aliases.get(item_id)), item_id)
        for folder, snapshot in snapshots:
            ratings = folder.allowed_ratings.get(member) if member is not None else None
            if ratings is not None and not administrator:
                self._ratings[folder.id] = ratings
                snapshot = snapshot.restricted(folder, ratings, target)
            self._include(folder, snapshot, target)
        if not item_id and any(folder.merge_group for folder in self.folders):
            self._count_children()
        if history:
            self._populate()

    def _include(self, folder: files.LocalFolder, snapshot: _Index, target: str | None) -> None:
        """
        合并已授权目录。每个版本保留各自的根目录、转换权限和独立的版本编号。

        :param folder: 本成员可见的目录
        :param snapshot: 当前目录已过滤分级的快照
        :param target: 资源请求只装载本条目的各个版本
        """
        for key in ((target,) if target else snapshot.items.keys()):
            if key not in snapshot.items:
                continue
            self.membership.setdefault(key, set()).add(folder.id)
            if previous := snapshot.previous.get(key):
                self.aliases.update(dict.fromkeys(previous, key))
                self.history.previous.setdefault(key, []).extend(previous)
            if key not in self.items:
                self.items[key] = snapshot.items[key].model_copy()
                self.locations[key] = folder
            self.updated[key] = max(snapshot.updated[key], self.updated.get(key, 0))
            if key in snapshot.art and key not in self.art:
                self.art[key] = snapshot.art[key]
                self.poster_roots[key] = folder.root
                self.items[key].poster = snapshot.items[key].poster
            if key in snapshot.backdrop_art and key not in self.backdrop_art:
                self.backdrop_art[key] = snapshot.backdrop_art[key]
                self.backdrop_roots[key] = folder.root
                self.items[key].backdrop = snapshot.items[key].backdrop
            if key in snapshot.thumb_art and key not in self.thumb_art:
                self.thumb_art[key] = snapshot.thumb_art[key]
                self.thumb_roots[key] = folder.root
                self.items[key].thumb = snapshot.items[key].thumb
            if key in snapshot.paths:
                self.paths.setdefault(key, {}).update(snapshot.paths[key])
                self.sources.update(dict.fromkeys(snapshot.paths[key], folder))

    def _count_children(self) -> None:
        """
        同一剧集可跨目录补齐不同季，重复的不同版本不增加季集数量。
        """
        for item in self.items.values():
            if item.item_type in ("Series", "Season"):
                item.child_count = 0
        for item in self.items.values():
            if item.parent_id:
                parent = self.items[item.parent_id]
                parent.child_count = (parent.child_count or 0) + 1
                if item.item_type == "Season":
                    parent.season_count = parent.child_count

    def source_folder(self, version: str) -> files.LocalFolder:
        """
        由源编号查找实际授权目录，同源转换沿用原始版本的权限。

        :param version: 原画或兼容版本的编号
        :return: 已对当前成员授权的目录
        """
        return self.sources[version.split("_", 1)[0]]

    def permits_target(self, folder: files.LocalFolder, path: Path) -> bool:
        """
        本地 STRM 指向的文件也必须符合当前成员分级，避免目录内绕过。

        :param folder: 指针文件的授权目录
        :param path: 已解析的本地目标
        :return: 是否允许读取
        """
        ratings = self._ratings.get(folder.id)
        return (files.contained(folder.root, path) and path in files.inventory(folder.root)
                and (ratings is None or files.rating_allowed(folder.root, path,
                                                            {name.strip().casefold() for name in ratings if name.strip()})))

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
            item.duration_ms = _number(data.get("duration")) or item.duration_ms or None
            self.watched[item.item_id] = _number(data.get("updated"))
            if item.duration_ms and item.resume_position_ms:
                item.played_percentage = min(100, 100 * item.resume_position_ms / item.duration_ms)

        for item in self.items.values():
            if item.item_type == "Episode":
                for parent_id in (item.series_id, item.season_id):
                    if parent_id and parent_id in self.items:
                        parent = self.items[parent_id]
                        parent.episode_count = (parent.episode_count or 0) + 1
                        parent.unplayed_count = (parent.unplayed_count or 0) + int(not item.played)
                        parent.played = parent.unplayed_count == 0

    def report(self, payload: media.MediaServerProgressReportRequest) -> bool:
        """
        合并作品仍需逐版本鉴权。已撤销的来源不能借助同组其他版本写入迟到的断点。

        :param payload: 客户端回传的播放状态
        :return: 仅当前版本与会话均有效时接受
        """
        item = self.require(payload.item_id)
        source = payload.media_source_id or self.history.read(item.item_id).get("source")
        if not isinstance(source, str) or source.split("_", 1)[0] not in self.paths.get(item.item_id, {}):
            return False
        if "_" in source and not self.source_folder(source).convert:
            return False
        return self.history.report(payload.model_copy(update={"item_id": item.item_id, "media_source_id": source}))

    def mark_played(self, item_id: str, played: bool) -> None:
        """
        整季或整剧操作仅更新本成员能访问的分集，父项状态在查询时重新汇总。

        :param item_id: 当前条目、季或剧
        :param played: 已观看标记
        """
        item = self.require(item_id)
        item_id = item.item_id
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
                (not library_id or library_id in self.membership[item.item_id])]
        return media.MediaServerFilterOptions(
            sort_options=["date_created", "premiere_date", "rating", "name"],
            item_types=sorted({item.item_type for item in rows}),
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
            item_id = self.aliases.get(item_id, item_id)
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
        item_id = item.item_id
        item.media_sources = []
        for key, path in self.paths.get(item_id, {}).items():
            folder = self.source_folder(key)
            if files.contained(folder.root, path):
                original_source = files.source(path, key)
                if len(self.membership[item_id]) > 1:
                    original_source.name = f"{folder.name} · {original_source.name or path.stem}"
                if item.item_type == "Episode":
                    files.apply_detected_chapters(path, original_source)
                item.media_sources.append(original_source)
        if item.media_sources:
            item.duration_ms = item.media_sources[0].duration_ms or item.duration_ms
            item.chapters = item.media_sources[0].chapters
            for original in list(item.media_sources):
                if self.source_folder(original.id).convert:
                    for profile in self._profiles(item_id, original):
                        profile.name = f"{profile.name} · {original.name}"
                        item.media_sources.append(profile)
        return item

    def _profiles(self, item_id: str, original: media.MediaServerMediaSource) -> list[media.MediaServerMediaSource]:
        """
        烧录档只在服务端可转视频时提供。独立字幕在列出和读取时分别核对目录。

        :param item_id: 当前作品
        :param original: 对应的真实文件版本
        :return: 可用转换档位
        """
        profiles = files.compatible(original)
        if not any(profile.id.endswith("_720") for profile in profiles):
            return profiles
        path = self.paths[item_id][original.id]
        root = self.source_folder(original.id).root
        try:
            sidecars = sorted(candidate for candidate in path.parent.iterdir()
                              if candidate.suffix.lower() in {".srt", ".ass", ".ssa", ".vtt"}
                              and _is_matching_subtitle(path, candidate) and files.contained(root, candidate))
            for track in files.burn_tracks(path, original, sidecars):
                profile = media.MediaServerMediaSource(
                    id=f"{original.id}_{track.profile}", container="hls",
                    name=f"烧录字幕 · {track.title} · 720p", duration_ms=original.duration_ms,
                    chapters=original.chapters,
                )
                self.burns[profile.id] = track
                profiles.append(profile)
        except OSError:
            return profiles
        return profiles

    def select(self, item_id: str, version: str | None) -> tuple[Path, media.MediaServerMediaSource]:
        """
        版本必须属于当前文件。无效的版本不回退到默认版本。

        :param item_id: 条目标识
        :param version: 可选文件或转换档位标识
        :return: 已授权的本地路径和版本
        """
        item_id = self.require(item_id).item_id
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
            if files.contained(self.source_folder(source.id).root, path):
                return path, source
        raise HTTPException(404, "媒体版本不可用")

    def libraries(self) -> list[media.MediaServerLibrary]:
        """
        返回库列表，避免暴露物理目录。

        :return: 各库顶层作品数量
        """
        result = []
        for folder in self.folders:
            rows = [item for item in self.items.values() if not item.parent_id
                    and folder.id in self.membership[item.item_id]]
            result.append(media.MediaServerLibrary(
                id=folder.id, item_id=folder.id, server=SERVER, server_type=_TYPE,
                name=folder.name, type="mixed", item_count=len(rows),
                image_list=[item.poster for item in rows if item.poster][:4],
            ))
        return result

    def browse(self, *, offset: int, limit: int, **query: Any) -> media.MediaServerBrowsePage:
        """
        对已授权的目录、剧集或季做筛选和稳定分页。

        :param offset: 起始偏移
        :param limit: 每页数量
        :param query: 库、类型、关键词和观看状态过滤参数
        :return: 浏览分页
        """
        if query.get("parent_id"):
            parent_id = query["parent_id"]
            query["parent_id"] = self.aliases.get(parent_id, parent_id)
        rows = [item for item in self.items.values() if self._matches(item, query)]
        if query.get("parent_id"):
            rows.sort(key=lambda item: (item.season_number or 0, item.episode_number or 0))
        else:
            sort_by = str(query.get("sort_by") or "date_created").strip().casefold()
            sort_order = str(query.get("sort_order") or ("asc" if sort_by == "name" else "desc")).strip().casefold()
            if sort_by == "random":
                random.shuffle(rows)
            else:
                rows.sort(key=lambda item: item.title.casefold())
                if sort_by == "premiere_date":
                    rows.sort(key=lambda item: str(item.premiere_date or item.year or ""))
                elif sort_by == "rating":
                    rows.sort(key=lambda item: float(item.rating or 0.0))
                elif sort_by != "name":
                    rows.sort(key=lambda item: self.updated[item.item_id])
                if sort_order == "desc":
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
        kinds = _normalize_item_types(query.get("item_type"))
        played = query.get("played_filter")
        keyword = str(query.get("keyword") or "").strip().casefold()
        return all((
            item.parent_id == (query.get("parent_id") or None),
            not library or library in self.membership[item.item_id],
            not kinds or item.item_type.casefold() in kinds,
            not query.get("year") or str(query["year"]) == str(item.year),
            not query.get("genre") or query["genre"] in item.genres,
            played not in ("played", "unplayed") or bool(item.played) == (played == "played"),
            not keyword or keyword in item.title.casefold() or keyword in (item.original_title or "").casefold(),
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
        return [self.card(item, landscape=resume) for item in rows[offset:offset + limit]]

    @staticmethod
    def card(item: media.MediaServerBrowseItem, *, landscape: bool = False) -> media.MediaServerPlayItem:
        """
        从当前成员可见的版本生成卡片，避免复用收藏时已失效的标题或链接。
        """
        subtitle = item.subtitle
        if not subtitle and item.item_type == "Episode":
            parts = []
            if item.series_name:
                parts.append(item.series_name)
            if item.season_number is not None and item.episode_number is not None:
                parts.append(f"S{item.season_number:02d}E{item.episode_number:02d}")
            subtitle = " · ".join(parts) or None
        image = (item.thumb or item.backdrop or item.poster) if landscape else item.poster
        return media.MediaServerPlayItem(
            server=SERVER, item_id=item.item_id, id=item.item_id, title=item.title, subtitle=subtitle,
            type=item.media_type, item_type=item.item_type, year=item.year, server_type=_TYPE,
            played=item.played, percent=item.played_percentage, image=image,
            unplayed_count=item.unplayed_count,
        )

    def episodes_map(self, item_id: str) -> dict[int, dict[int, str]]:
        """
        按季号和集号返回当前成员可见的所有可播放单集标识映射。
        """
        series = self.require(item_id).item_id
        result: dict[int, dict[int, str]] = {}
        for entry in sorted(
            (row for row in self.items.values() if row.series_id == series and row.item_type == "Episode"),
            key=lambda row: (row.season_number or 0, row.episode_number or 0),
        ):
            if entry.season_number is None or entry.episode_number is None:
                continue
            result.setdefault(entry.season_number, {})[entry.episode_number] = entry.item_id
        return result

    def librarys(self, **_options: Any) -> list[media.MediaServerLibrary]:
        """
        返回此成员已获授权的目录，物理路径始终不返回给浏览接口。
        """
        return self.libraries()

    def browse_items(self, *, start_index: int, limit: int, **query: Any) -> media.MediaServerBrowsePage:
        """
        使用媒体服务器统一的分页参数。
        """
        return self.browse(offset=start_index, limit=limit, **query)

    def browse_index(self, query: media.MediaServerBrowseIndexQuery, **_options: Any) -> media.MediaServerBrowseIndex:
        """
        以同一成员和筛选条件生成名称跳转位置，不能跨账号复用。
        """
        rows = self.browse(offset=0, limit=len(self.items), sort_by="name", **query.model_dump()).items
        names = [MediaServerBrowseName(i, row.item_id, row.title, row.item_type) for i, row in enumerate(rows)]
        return build_media_server_browse_index([names], lambda _: {})

    def filter_options(self, *, library_id: str | None, **_options: Any) -> media.MediaServerFilterOptions:
        """
        根据授权后的实际可见作品生成筛选项。
        """
        return self.filters(library_id)

    def item_detail(self, *, item_id: str, **_options: Any) -> media.MediaServerItemDetail:
        """
        获取当前条目及其全部可用版本。
        """
        return self.detail(item_id)

    def seasons(self, *, item_id: str, **_options: Any) -> list[media.MediaServerBrowseItem]:
        """
        获取当前成员允许观看的季列表。
        """
        parent = self.require(item_id)
        return self.browse(offset=0, limit=len(self.items), parent_id=parent.item_id).items

    def season_episodes(self, *, item_id: str, season_id: str | None, season: int | None,
                        **_options: Any) -> list[media.MediaServerItemDetail]:
        """
        按季集顺序列出指定剧集，旧季标识按当前授权重新解析。
        """
        series = self.require(item_id).item_id
        selected = self.require(season_id).item_id if season_id else None
        return sorted((entry for entry in self.items.values() if entry.series_id == series and
                       entry.item_type == "Episode" and (entry.season_id == selected if selected else
                       season is None or entry.season_number == season)),
                      key=lambda entry: (entry.season_number or 0, entry.episode_number or 0))

    def playing(self, *, count: int | None, **_options: Any) -> list[media.MediaServerPlayItem]:
        """
        按最近播放时间返回有效断点。
        """
        return self.home(max(1, min(count or 12, 100)), resume=True)

    def search_library(self, keyword: str, types: list[str], limit: int,
                       **query: Any) -> list[media.MediaServerPlayItem]:
        """
        将统一的搜索媒体类型映射到本地作品维度。
        """
        kinds = ",".join(kind for name, kind in (("电影", "Movie"), ("电视剧", "Series")) if name in types)
        return self.home(limit, keyword=keyword, item_type=kinds, **query) if kinds else []
