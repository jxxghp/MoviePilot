"""
为当前已认证成员建立只读媒体库视图，目录快照可复用，授权与观看记录不跨请求缓存。
"""

import hashlib
import random
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Lock
from typing import Any, Literal, NamedTuple, Optional
from urllib.parse import urlencode
from weakref import ReferenceType, ref

from pydantic import ConfigDict, TypeAdapter
from pydantic_core import from_json

import app.schemas.mediaserver as media
from app.adapters.cache.localmedia import IndexCache, LiveIndexCache
from app.adapters.system import locallibrary as files
from app.application.audio import AudioMetadataHelper
from app.application.localrefresh import (
    LocalScanStopped,
    committed_local_candidates,
    committed_local_snapshot,
    is_local_scan_stopped,
    local_scan_status,
    managed_local_scan,
    recover_local_scan,
)
from app.application.localwatch import WatchHistory
from app.application.mediaserver import (
    LibraryChangePath,
    LocalCandidateQuery,
    LocalEntryRow,
    LocalIndexBatch,
    LocalPageEpisodes,
    LocalPageQuery,
    LocalVersionRow,
    MediaLibraryScope,
    MediaServerBrowseName,
    MediaServerItemUnavailable,
    MediaServerQueryDeferred,
    MediaServerQueryError,
    MusicMediaServerHelper,
    build_media_server_browse_index,
    changed_storage_paths,
    current_library_scope,
)
from app.application.subscription.cards import LibraryCandidate
from app.domain.context import MediaInfo, MusicInfo
from app.domain.mediafiles import _is_audio_path, _is_matching_subtitle
from app.domain.meta.metabase import MetaBase
from app.domain.metainfo import MetaInfo, MetaInfoPath
from app.domain.title import media_title_initial
from app.runtime.features import music_enabled
from app.runtime.log import logger
from app.schemas.common import JsonData
from app.schemas.dashboard import Statistic
from app.schemas.media import resolve_media_identity
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER as SERVER
from app.schemas.mediaserver import ExistMediaInfo, MediaServerItem, MediaServerItemDetail
from app.schemas.token import TokenPayload
from app.schemas.types import MUSIC_ENTITY_ALBUM, MediaSource, MediaType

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
    "album": "musicalbum",
    "track": "audio",
}
# 本地媒体库中属于音乐维度的条目类型集合，不参与影视继续观看栏目。
_MUSIC_ITEM_TYPES = frozenset({"audio", "musicalbum", "musicartist"})


def _is_music_item(item: media.MediaServerBrowseItem) -> bool:
    """
    判断本地媒体条目是否为音乐专辑或音频曲目。

    :param item: 本地媒体条目
    :return: 属于音乐条目时返回 True
    """
    return (
        item.media_type == MediaType.MUSIC.value
        or (item.item_type or "").casefold() in _MUSIC_ITEM_TYPES
    )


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
    elif tags.get("media_source") and tags.get("media_id"):
        source, native_id = resolve_media_identity(media_source=tags["media_source"], media_id=tags["media_id"])
        fields.update(media_source=source, media_id=native_id)
    elif tags.get("imdbid"):
        fields.update(media_source=MediaSource.IMDb, media_id=tags["imdbid"])
    return fields


def _number(value: Any) -> int:
    """
    仅接受非负整数计数和时间。

    :param value: 本地元数据值
    :return: 合法值或零
    """
    return value if type(value) is int and value > 0 else 0


_SEASON_PARENT = re.compile(r"(?i)(?:season[ ._-]*|s)([0-9]{1,3})(?: *\([0-9]{4}\))?")
_PATH_HINT = re.compile(r"(?i)tmdb|bangumi|anilist|doubanid|media_source=|第[^/]{1,12}[季集话]|(?:^|[ ._-])ep?\d")


def _path_info(root: Path, path: Path) -> Optional[MetaBase]:
    """
    仅对含显式整理标记或额外季集线索的相对路径调用 MP 识别，避免扫描时进行外部查询。

    :param root: 当前授权的媒体根目录，根目录本身的名称不作为识别依据
    :param path: 该库内的文件或蓝光主片描述路径
    :return: 文件名与上级目录合并的识别结果
    """
    relative = path.relative_to(root)
    if not _PATH_HINT.search(str(relative)):
        return None
    return MetaInfoPath(relative, force_video=True)


def _coordinates(path: Path, tags: dict[str, str], parsed: Optional[MetaBase]) -> Optional[tuple[str, int, int]]:
    """
    保持已有季集编号优先级，只有能确定单集时才从中文集号或季文件夹补齐。
    """
    match = _EPISODE.search(path.stem)
    if match:
        return match[1].replace(".", " ").strip(" -_"), int(match[2]), int(match[3])
    if re.fullmatch(r"\d{1,3}", tags.get("season", "")) and re.fullmatch(r"\d{1,4}", tags.get("episode", "")):
        return "", int(tags["season"]), int(tags["episode"])
    if not parsed or parsed.begin_episode is None or parsed.end_episode not in (None, parsed.begin_episode):
        return None
    folder = _SEASON_PARENT.fullmatch(path.parent.name)
    season = int(folder[1]) if folder else parsed.begin_season
    if season is None:
        return None
    return ("" if folder else parsed.name), season, parsed.begin_episode


def _complete_identity(tags: dict[str, str], parsed: Optional[MetaBase]) -> dict[str, str]:
    """
    在未提供有效媒体身份时使用 MP 整理路径中的显式来源，不把路径分级当作授权依据。
    """
    if not parsed or not parsed.media_source or not parsed.media_id or any(
            tags.get(field) for field in ("tmdbid", "media_id", "imdbid")):
        return tags
    if parsed.media_source == MediaSource.TMDB:
        return dict(tags, tmdbid=str(parsed.media_id))
    return dict(tags, media_source=str(parsed.media_source), media_id=str(parsed.media_id))


def _movie_card(folder: files.LocalFolder, tags: dict[str, str], title: str, common: dict[str, Any],
                aliases: dict[str, str], parsed: Optional[MetaBase]) -> media.MediaServerItemDetail:
    """
    保留旧片名、年份和版本链接，优先用规范身份归并电影，跨目录只按可信 TMDB 编号合并。
    """
    key = _YEAR.sub("", title).strip().casefold()
    legacy = files.identity(folder.id, "movie", key, common["year"])
    tags = _complete_identity(tags, parsed)
    common.update(_nfo_metadata_fields(tags))
    movie = legacy
    if common.get("media_id"):
        if common["media_source"] == MediaSource.TMDB:
            movie = files.identity(folder.id, "movie", common["media_id"], None)
            if folder.merge_group:
                aliases[movie] = files.identity("local-group", folder.merge_group, "movie", common["media_id"])
                movie = aliases[movie]
        else:
            movie = files.identity(folder.id, "movie", common["media_source"], common["media_id"])
        aliases[legacy] = movie if aliases.get(legacy, movie) == movie else ""
    if not tags.get("title"):
        title = (parsed.name if parsed else "") or _YEAR.sub(" ", title).strip(" ._-()") or title
    return media.MediaServerItemDetail.model_validate({
        **common, "item_id": movie, "title": title, "item_type": "Movie", "media_type": "电影", "can_play": True,
    })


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
    parsed = _path_info(folder.root, path)
    raw = _QUALITY.split(path.stem, maxsplit=1)[0]
    year = _YEAR.search(raw)
    title = tags.get("title") or raw.replace(".", " ").strip()
    common = {
        "server": SERVER,
        "server_type": _TYPE,
        "year": tags.get("year") or (year[1] if year else getattr(parsed, "year", None)),
    }
    coordinates = _coordinates(path.relative_to(folder.root), tags, parsed)
    if not coordinates:
        return [_movie_card(folder, tags, title, common, aliases, parsed)]
    common.update(_nfo_metadata_fields(tags))
    parent = path.parent
    if (_SEASON_PARENT.fullmatch(parent.name) or re.fullmatch(r"(?i)第.+季|specials", parent.name)) \
            and parent.parent.is_relative_to(folder.root):
        parent = parent.parent
    show_tags = (sidecars.get(parent / "tvshow.nfo") or {}) if sidecars else files.show_metadata(folder.root, parent)
    show_tags = _complete_identity(show_tags, parsed)
    name, season_num, episode_num = coordinates
    show = show_tags.get("title") or tags.get("showtitle") or name
    if not show:
        show = (MetaInfo(parent.name).name if parsed and parent != folder.root else "") or parent.name
    show_year_match = _YEAR.search(parent.name)
    show_year = show_tags.get("year") or (show_year_match[1] if show_year_match else None) or common["year"]
    season_title = "特别篇" if season_num == 0 else f"第 {season_num} 季"
    series = files.identity(folder.id, "series", show.casefold())
    season = files.identity(series, season_num)
    # 单集编号和整剧编号不可互换，仅采纳明确的整剧字段、整剧 NFO 或整理路径。
    tmdb = tags.get("showtmdbid") or show_tags.get("tmdbid") or ""
    if folder.merge_group and re.fullmatch(r"[1-9][0-9]*", tmdb):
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
            **_nfo_metadata_fields({**show_tags, "tmdbid": tmdb} if tmdb else show_tags),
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


def _music_cards(folder: files.LocalFolder, path: Path) -> list[MediaServerItemDetail]:
    """
    用 MP 音频标签和库内相对路径建立专辑与曲目。只把确切的录音及发行组编号作为来源身份。

    :param folder: 已授权的目录范围
    :param path: 已核对过的本地文件
    :return: 可选专辑卡片及可播放曲目
    """
    relative = path.relative_to(folder.root)
    tags = AudioMetadataHelper.read_tags(path) if folder.storage == "local" else None
    meta = tags.apply_path_context(relative) if tags else AudioMetadataHelper.read_filename(relative)
    artist = next(iter(meta.artists), None) or meta.album_artist
    album_artist = meta.album_artist or artist
    title = meta.title or path.stem
    cards = []
    parent = None
    if meta.album:
        group = meta.musicbrainz_release_group_id
        key = group or (meta.album.casefold(), (album_artist or "").casefold(), meta.year)
        parent = files.identity(folder.id, "album", key)
        cards.append(MediaServerItemDetail(
            server=SERVER, server_type=_TYPE, item_id=parent, item_type="MusicAlbum", media_type=MediaType.MUSIC.value,
            title=meta.album, year=meta.year, subtitle=album_artist, artist=album_artist, album=meta.album,
            media_source=MediaSource.MusicBrainz if group else None, media_id=group,
        ))
    recording = meta.media_id if meta.media_source and meta.music_type != MUSIC_ENTITY_ALBUM else None
    track_key = recording or (meta.disc_number or 1, meta.track_number, title.casefold(), (artist or "").casefold())
    cards.append(MediaServerItemDetail(
        server=SERVER, server_type=_TYPE, item_type="Audio", media_type=MediaType.MUSIC.value,
        item_id=files.identity(folder.id, "track", parent, track_key), parent_id=parent, title=title,
        subtitle=artist, artist=artist, album=meta.album, year=meta.year, disc_number=meta.disc_number,
        track_number=meta.track_number, can_play=True, media_id=recording,
        media_source=meta.media_source if recording else None,
    ))
    return cards


def _image_links(key: str, poster: bool, backdrop: bool, thumb: bool) -> dict[str, str]:
    """仅生成带条目标识的受控图片链接，不把文件系统路径写入公共卡片。"""
    return {
        field: "/api/v1/mediaserver/chapter-image?" + urlencode({"server": SERVER, "itemid": key, "index": number})
        for field, number, present in (("poster", -1, poster), ("backdrop", -2, backdrop), ("thumb", -3, thumb))
        if present
    }


class _Cards:
    """
    一层目录的卡片与版本。独立保留原始卡片，避免聚合季集数量或用户状态时污染下一轮。
    """

    def __init__(self, folder: files.LocalFolder, videos: dict[Path, int], sidecars: files.Sidecars | None = None,
                 ambiguous: frozenset[str] = frozenset()):
        """
        只在当前目录变化时读取 NFO 和定位图片。

        :param folder: 稳定的库标识与绝对根路径
        :param videos: 本次可见的媒体文件与修改时间
        :param sidecars: 初次构建或目录变更时可复用的描述数据
        :param ambiguous: 全库存在多个整剧编号的旧条目标识
        """
        self.signature = ""
        self.shows: dict[str, set[str]] = defaultdict(set)
        self.aliases: dict[str, str] = {}
        self.items: dict[str, media.MediaServerItemDetail] = {}
        self.paths: dict[str, dict[str, Path]] = {}
        self.updated: dict[str, int] = {}
        self.art: dict[str, Path] = {}
        self.backdrop_art: dict[str, Path] = {}
        self.thumb_art: dict[str, Path] = {}
        for path, modified in videos.items():
            if not sidecars and (folder.storage != "local" or not files.contained(folder.root, path)):
                continue
            description = self._description_path(folder.root, path)
            if _is_audio_path(path):
                if not music_enabled() or (folder.storage == "local" and not files.contained(folder.root, path)):
                    continue
                cards = _music_cards(folder, path)
            else:
                cards = _cards(description, folder, self.aliases, sidecars)
            if cards[0].item_type == "Series":
                self._identify_series(cards, ambiguous)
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
            versions[folder.version_id(path)] = path
        for key, card in self.items.items():
            for field, link in _image_links(key, key in self.art, key in self.backdrop_art, key in self.thumb_art).items():
                setattr(card, field, link)

    @staticmethod
    def _description_path(root: Path, path: Path) -> Path:
        """蓝光主片按光盘目录匹配同名元数据和图片，保留实际播放文件路径。"""
        if (path.suffix.lower() == ".m2ts" and path.parent.name.upper() == "STREAM"
                and path.parent.parent.name.upper() == "BDMV" and path.parents[2].is_relative_to(root)):
            disc = path.parents[2]
            return disc / (disc.name + ".m2ts")
        return path

    def _identify_series(self, cards: list[media.MediaServerItemDetail], ambiguous: frozenset[str]) -> None:
        """
        收集同名剧的可信整剧编号。只有发生冲突才改用带来源编号的父子标识，保留其他旧链接。

        :param cards: 尚未归并的剧、季、集卡片
        :param ambiguous: 在全部可用版本中出现冲突的剧集标识，分级过滤不能重新合并这些剧
        """
        show, season, episode = cards
        legacy = show.item_id
        if show.media_id:
            self.shows[legacy].add(f"{show.media_source}:{show.media_id}")
        if legacy not in ambiguous:
            return
        show.item_id = files.identity(legacy, show.media_source, show.media_id)
        season.item_id = files.identity(show.item_id, season.season_number)
        season.series_id = season.parent_id = episode.series_id = show.item_id
        episode.season_id = episode.parent_id = season.item_id
        episode.item_id = files.identity(season.item_id, episode.episode_number)


class _Index:
    """
    不包含观看记录的只读汇总。按路径排序确保跨目录版本和海报选择稳定。
    """

    def __init__(self, groups: dict[Path, _Cards], ambiguous: frozenset[str] = frozenset(), *,
                 pages: Optional["_CardPages"] = None):
        """
        从有效目录合并当前可见条目，删除最后一份文件时自动移除父级和旧版本。

        :param groups: 每层目录的可复用卡片
        :param ambiguous: 需要按整剧编号区分的同名作品
        :param pages: 从已提交分块读取时，复用同代旧编号映射及其反向索引
        """
        self.fingerprint = ""
        self.deferred: _LibraryIndex | None = None
        self.pages: _CardPages | None = None
        self.directory_delta: tuple[str, frozenset[Path], frozenset[str]] | None = None
        self.groups: dict[Path, _Cards] = {}
        self._descendants: dict[str, tuple[str, ...]] | None = None
        self.ambiguous = ambiguous
        self.aliases: dict[str, str] = {}
        self.items: dict[str, media.MediaServerItemDetail] = {}
        self.paths: dict[str, dict[str, Path]] = {}
        self.updated: dict[str, int] = {}
        self.art: dict[str, Path] = {}
        self.backdrop_art: dict[str, Path] = {}
        self.thumb_art: dict[str, Path] = {}
        combined: set[str] = set()
        for directory in sorted(groups):
            self._merge(groups[directory], combined)
        self.previous = self._previous_ids(pages)
        for item in self.items.values():
            if item.parent_id:
                # 按单集键取分块时，父项可能在另一个块中。整剧分页会同时加载全部下级块。
                if parent := self.items.get(item.parent_id):
                    parent.child_count = (parent.child_count or 0) + 1
                    if item.item_type == "Season":
                        parent.season_count = parent.child_count

    def children(self, key: str) -> tuple[str, ...]:
        """
        首次按作品取下级时才建立关系。扫描与兼容投影使用已有的父子编号和统计，不复制完整映射。

        :param key: 整剧、季或专辑编号
        :return: 本快照中按原顺序排列的所有下级编号
        """
        if self._descendants is None:
            groups: dict[str, list[str]] = defaultdict(list)
            for item in self.items.values():
                if item.parent_id:
                    groups[item.parent_id].append(item.item_id)
                    if item.series_id and item.series_id != item.parent_id:
                        groups[item.series_id].append(item.item_id)
            self._descendants = {parent: tuple(items) for parent, items in groups.items()}
        return self._descendants.get(key, ())

    def publication_receipt(self) -> "_Index":
        """
        关系批次冻结后只保留可发布的定位表。缓存不可写时继续持有完整候选快照。

        :return: 用于同一事务完成后切换读者的快照或分块回执
        """
        if self.pages is None:
            return self
        receipt = _Index({})
        receipt.fingerprint = self.fingerprint
        receipt.pages = self.pages
        return receipt

    def _previous_ids(self, pages: Optional["_CardPages"]) -> dict[str, list[str]]:
        """
        回填本次取出的条目所用旧编号。已发布快照通过同代反向映射避免每页遍历整库。
        """
        if pages is not None:
            self.aliases = pages.aliases
            return {key: previous for key in self.items if (previous := pages.previous(key))}
        previous_by_key: dict[str, list[str]] = {}
        for legacy, current in self.aliases.items():
            if current in self.items and legacy not in self.items:
                previous_by_key.setdefault(current, []).append(legacy)
        return previous_by_key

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
        if folder.storage != "local":
            tree = files.folder_tree(folder)
            relevant = {parent for versions in candidates for path in versions.values()
                        for parent in (path.parent, _Cards._description_path(folder.root, path).parent,
                                       _Cards._description_path(folder.root, path).parent.parent)
                        if parent.is_relative_to(folder.root)}
            directories = tree.select(relevant)
            sidecars = files.Sidecars(folder.root, directories, remote=True)
            for versions in candidates:
                for path in versions.values():
                    entry = directories.get(path.parent)
                    if not entry or path not in entry.videos:
                        continue
                    nfo = path.with_suffix(".nfo")
                    tags = sidecars.get(nfo) or {}
                    if tags.get("mpaa", "").casefold() not in allowed:
                        continue
                    if item_id and not files.verify_storage_rating(folder, nfo, allowed):
                        continue
                    videos[path] = entry.videos[path]
            return _Index({folder.root: _Cards(folder, videos, sidecars, self.ambiguous)}, self.ambiguous)
        for versions in candidates:
            for path in versions.values():
                if files.rating_allowed(folder.root, path, allowed):
                    try:
                        videos[path] = path.lstat().st_mtime_ns
                    except OSError:
                        continue
        return _Index({folder.root: _Cards(folder, videos, ambiguous=self.ambiguous)}, self.ambiguous)

    def _merge(self, group: _Cards, combined: set[str]) -> None:
        """
        多个目录可以包含同一剧集或同一作品的不同版本，取各自最新修改时间。

        :param group: 一层目录的只读卡片集合
        :param combined: 已创建独立版本映射的条目，允许就地合入后续目录
        """
        for legacy, current in group.aliases.items():
            self.aliases[legacy] = current if self.aliases.get(legacy, current) == current else ""
        for key, item in group.items.items():
            if key not in self.items:
                # 叶节点不累加子项数，直接复用原卡。仅父节点和从其他版本补图的条目需要副本。
                self.items[key] = item if item.can_play else item.model_copy()
            else:
                first = self.items[key]
                extra = _image_links(key, key in group.art and not first.poster,
                                     key in group.backdrop_art and not first.backdrop,
                                     key in group.thumb_art and not first.thumb)
                if extra:
                    self.items[key] = first.model_copy(update=extra)
            self.updated[key] = max(group.updated[key], self.updated.get(key, 0))
            if key in group.art:
                self.art.setdefault(key, group.art[key])
            if key in group.backdrop_art:
                self.backdrop_art.setdefault(key, group.backdrop_art[key])
            if key in group.thumb_art:
                self.thumb_art.setdefault(key, group.thumb_art[key])
            if key in group.paths:
                versions = group.paths[key]
                if key in combined:
                    self.paths[key].update(versions)
                elif key in self.paths:
                    self.paths[key] = {**self.paths[key], **versions}
                    combined.add(key)
                else:
                    # 目录组是已冻结的数据。只有同一条目来自多个目录时才创建合并映射。
                    self.paths[key] = versions


# 分块只保存成员进度填充前的展示字段及根目录内相对路径。不要把整个用户视图序列化。
_CardRow = tuple[MediaServerItemDetail, int, dict[str, str], str, str, str]
_GroupRow = tuple[str, str, dict[str, list[str]], dict[str, str], list[_CardRow]]
# 仅本次扫描保留已验块中的目录顺序、元数据位置和卡片顺序，不改变磁盘格式。
type _BlockLayout = dict[int, list[tuple[Path, bool, list[str]]]]
# 分块中短路径、标题和编号多数只使用一次。只缓存字段名，避免全局字符串缓存长期占用扫描临时对象所在的内存页。
_CARD_ROWS = TypeAdapter(list[_GroupRow], config=ConfigDict(cache_strings="keys"))
_CARD_DETAIL: TypeAdapter[_CardRow] = TypeAdapter(_CardRow)
_CARD_BLOCK = 128
# 仅复用同一块内重复出现的字符串，不缓存标题、简介、账号或路径。
_SHARED_FIELDS = frozenset(("server", "server_type", "item_type", "media_type", "year", "series_id",
                            "series_name", "season_id", "parent_id", "season_name"))


class _Overview(NamedTuple):
    """
    已发布分库的顶层统计。不缓存库名、成员权限、签名或播放状态。
    """

    # 当前分库顶层作品数。
    item_count: int
    # 前四张海报的站内相对地址。
    posters: list[str]
    # 仅从顶层作品提取的筛选条件。
    filters: media.MediaServerFilterOptions

    @classmethod
    def collect(cls, rows: list[MediaServerItemDetail]) -> "_Overview":
        """
        从同一批可见作品生成库封面、计数和筛选项，分级视图与后台快照共用此规则。

        :param rows: 已按分库和可见性筛选的顶层作品
        :return: 不含用户信息的统计结果
        """
        posters = []
        for row in rows:
            if row.poster:
                posters.append(row.poster)
                if len(posters) == 4:
                    break
        return cls(len(rows), posters, media.MediaServerFilterOptions(
            item_types=sorted({item.item_type for item in rows}),
            genres=sorted({genre for item in rows for genre in item.genres}),
            years=sorted({int(str(item.year)) for item in rows if re.fullmatch(r"[0-9]{4}", str(item.year))},
                         reverse=True)))


class _CatalogRow(NamedTuple):
    """
    已发布卡片的查询字段。不含简介、图片文件、媒体版本、播放会话或成员授权。
    """

    # 稳定条目标识及所属作品。
    key: str
    kind: str
    parent: str | None
    series: str | None
    # 名称、上映与分类用于列表筛选和排序。
    title: str
    original: str | None
    year: str | int | None
    premiere: str | None
    rating: float | None
    genres: tuple[str, ...]
    updated: int
    # 影视来源、季集与音乐实体用于查重。
    source: str | None
    media_id: str | None
    season: int | None
    episode: int | None
    artist: str | None
    album: str | None
    track: int | None
    disc: int | None
    # 是否存在可用图片与可播放叶子，用于选择需还原的卡片。
    artwork: bool
    playable: bool

    @classmethod
    def from_card(cls, card: dict[str, Any], updated: int, *,
                  shared: dict[Any, Any] | None = None) -> "_CatalogRow":
        """
        从卡片提取查询字段。仅构建常驻查询表时复用同代不可变值，不改变原始卡片。

        :param card: 当前或历史卡片
        :param updated: 最后更新时间
        :param shared: 本轮构建的编号、类型与分类值，建表结束即释放映射
        :return: 供检索和排序的轻量行
        """
        key, kind = card["item_id"], card.get("item_type", "Movie")
        parent, series = card.get("parent_id"), card.get("series_id")
        genres, source = tuple(card.get("genres", ())), card.get("media_source")
        if shared is not None:
            key = shared.get(key, key)
            kind = shared.setdefault(kind, kind)
            parent = shared.setdefault(parent, parent)
            series = shared.setdefault(series, series)
            genres = shared.setdefault(genres, genres)
            source = shared.setdefault(source, source)
        return cls(key, kind, parent, series,
                   card["title"], card.get("original_title"), card.get("year"), card.get("premiere_date"),
                   card.get("rating"), genres, updated, source,
                   card.get("media_id"), card.get("season_number"), card.get("episode_number"), card.get("artist"),
                   card.get("album"), card.get("track_number"), card.get("disc_number"),
                   bool(card.get("poster") or card.get("backdrop")), bool(card.get("can_play")))


class _CatalogRows:
    """
    同一代分库的轻量查询表，先定位作品编号，再按需读取原始卡片。
    """

    def __init__(self, rows: Iterator[_CatalogRow]):
        """
        建立按名称和来源检索的顶层作品，以及查重与观看筛选所需的季集编号。
        """
        self.rows: dict[str, _CatalogRow] = {}
        self.titles: dict[str, list[str]] = defaultdict(list)
        self.identities: dict[tuple[str, str], list[str]] = defaultdict(list)
        self.music: dict[tuple[str, str], list[str]] = defaultdict(list)
        self.episodes: dict[str, list[str]] = defaultdict(list)
        self.children: dict[str, list[str]] = defaultdict(list)
        self.top: list[str] = []
        self.music_keys: list[str] = []
        for row in rows:
            self.rows[row.key] = row
            if row.parent:
                self.children[row.parent].append(row.key)
            else:
                self.top.append(row.key)
                self.titles[row.title.strip().casefold()].append(row.key)
                if row.source and row.media_id:
                    self.identities[row.source, row.media_id].append(row.key)
            if row.kind == "Episode" and row.series:
                self.episodes[row.series].append(row.key)
            if row.kind in ("MusicAlbum", "Audio"):
                self.music_keys.append(row.key)
                title = (row.album or row.title) if row.kind == "MusicAlbum" else row.title
                self.music[row.kind, MusicMediaServerHelper.normalize_name(title)].append(row.key)


type _DirectoryRows = Iterator[tuple[dict[str, Any], list[LocalVersionRow]]]
type _StageRows = Callable[[str, _DirectoryRows, Iterator[LocalEntryRow]], None]


class _CardPages:
    """
    进程只保留条目到分块的定位表，媒体详情、文件路径和简介由宿主缓存按需提供。
    """

    def __init__(self, folder: files.LocalFolder, snapshot: _Index, slot: int):
        """
        仅为已完整生成的只读快照建立定位表，交替写入两个位置，避免影响并发中的旧读者。

        :param folder: 不含成员信息的库标识
        :param snapshot: 未绑定用户的索引
        :param slot: 本次发布使用的缓存位置
        """
        self.slot = slot
        self._folder = folder
        self.root = folder.root
        self.fingerprint = snapshot.fingerprint
        self.aliases = snapshot.aliases
        self.ambiguous = snapshot.ambiguous
        self.overview: _Overview | None = None
        self._summary: _CatalogRows | None = None
        self._summary_lock = Lock()
        self._previous: Optional[dict[str, list[str]]] = None
        self._lookup: dict[str, int] = {}
        self._children: dict[str, set[int]] = defaultdict(set)
        self._music: set[str] = set()
        self.music_indexed: bool = False
        self._blocks: dict[int, tuple[int, bytes]] = {}
        self._key = files.identity("cards-v2", folder.root_key(), folder.id, folder.merge_group, music_enabled())

    def previous(self, key: str) -> list[str]:
        """
        首次读取兼容观看记录时才为这一代建立反向别名表。
        """
        with self._summary_lock:
            if self._previous is None:
                previous: dict[str, list[str]] = defaultdict(list)
                for legacy, current in self.aliases.items():
                    if current and legacy not in self._lookup:
                        previous[current].append(legacy)
                self._previous = previous
            return self._previous.get(key, [])

    def manifest(self, directories: dict[str, Any]) -> dict[str, Any]:
        """
        保存无用户信息的分块定位表及目录回执，重启后仍可只取当前页。
        """
        return dict(slot=self.slot, fingerprint=self.fingerprint, directories=directories, overview=self.overview,
                    aliases=self.aliases, ambiguous=sorted(self.ambiguous), lookup=self._lookup,
                    children={key: sorted(values) for key, values in self._children.items()},
                    music=sorted(self._music),
                    blocks=[(number, slot, digest.hex()) for number, (slot, digest) in self._blocks.items()])

    @classmethod
    def resume(cls, folder: files.LocalFolder, manifest: dict[str, Any]) -> "_CardPages":
        """
        恢复经本机摘要核验的定位表。读取具体卡片时仍须逐块核对内容摘要。
        """
        snapshot = _Index({}, frozenset(manifest["ambiguous"]))
        snapshot.fingerprint = manifest["fingerprint"]
        snapshot.aliases = manifest["aliases"]
        pages = cls(folder, snapshot, manifest["slot"])
        if overview := manifest.get("overview"):
            pages.overview = _Overview(overview[0], overview[1], media.MediaServerFilterOptions.model_validate(overview[2]))
        pages._lookup = manifest["lookup"]
        pages._children = {key: set(values) for key, values in manifest["children"].items()}
        pages._music = set(manifest.get("music") or ())
        pages.music_indexed = "music" in manifest
        pages._blocks = {number: (slot, bytes.fromhex(digest)) for number, slot, digest in manifest["blocks"]}
        return pages

    def _cache(self, number: int, slot: int) -> IndexCache:
        """
        每块单独选择备用位置。未变化的块在两次提交间共享，不受总清单轮换影响。
        """
        return files.index_cache(self.root, f"{self._key}-{number}-{slot}")

    def _row(self, snapshot: _Cards | _Index, key: str) -> _CardRow:
        """
        只编码本目录未聚合的卡片和相对路径，便于下一次只重建发生变化的目录。

        :param snapshot: 当前只读快照
        :param key: 条目标识
        :return: 一行可重新验证类型的缓存数据
        """
        def relative(paths: dict[str, Path]) -> str:
            """
            将属于此库的图片转换为相对路径，缺失时保留空值。
            """
            return str(paths[key].relative_to(self.root)) if key in paths else ""

        paths = {version: str(path.relative_to(self.root)) for version, path in snapshot.paths.get(key, {}).items()}
        return (snapshot.items[key], snapshot.updated[key], paths, relative(snapshot.art),
                relative(snapshot.backdrop_art), relative(snapshot.thumb_art))

    def relations(self, snapshot: _Index, candidate: files.FolderTree, committed: str | None,
                  stage: _StageRows | None) -> LocalIndexBatch:
        """
        将目录、版本和条目交给同一个消费者。进程内调用保留可重复读取的批次，扫描进程直接写盘。

        :param snapshot: 已核验的完整卡片快照
        :param candidate: 产生该快照的目录工作副本
        :param committed: 用于确认局部变更的旧库指纹
        :param stage: 一次消费完两个行迭代器的临时文件写入器
        """
        delta = snapshot.directory_delta
        base, dirty, works = delta if delta and delta[0] == committed else (None, frozenset(), frozenset())
        pending = set(dirty) if base is not None else None
        rows = self._directory_relations(snapshot, candidate, pending)
        details = self._entry_relations(snapshot, works if base is not None else None)
        records: dict[str, dict[str, Any]] = {}
        versions: list[LocalVersionRow] = []
        entries: list[LocalEntryRow] = []
        if stage:
            stage(self._folder.id, rows, details)
        else:
            for record, files_in_directory in rows:
                records[record["directory_id"]] = record
                versions.extend(files_in_directory)
            entries.extend(details)
        removed = frozenset(files.identity(str(path.relative_to(self.root))) for path in pending or ())
        manifest = dict(directories=candidate.directory_count, entries=len(snapshot.items),
                        versions=sum(map(len, snapshot.paths.values())),
                        works=sum(not item.parent_id for item in snapshot.items.values()),
                        ambiguous=sorted(snapshot.ambiguous))
        return LocalIndexBatch(self._folder.id, files.IndexCheckpoint(self._folder, music_enabled()).key,
                               snapshot.fingerprint, manifest, records, entries, versions, base, removed, works)

    def _directory_relations(self, snapshot: _Index, candidate: files.FolderTree,
                             pending: set[Path] | None) -> _DirectoryRows:
        """
        每次只编码一个目录。遍历完成后，变更集中未遇到的路径才确认为删除。
        """
        library = self._folder.id
        for path, entry in candidate.publication_directories():
            if is_local_scan_stopped():
                raise LocalScanStopped()
            if pending is not None:
                if path not in pending:
                    continue
                pending.remove(path)
            versions = []
            relative = str(path.relative_to(self.root))
            key = files.identity(relative)
            parent = files.identity(str(path.parent.relative_to(self.root))) if path != self.root else ""
            group = snapshot.groups.get(path)
            cards = b"[]"
            if group:
                rows: list[_GroupRow] = [(relative, group.signature, {k: sorted(v) for k, v in group.shows.items()},
                                         group.aliases, [self._row(group, item) for item in group.items])]
                cards = _CARD_ROWS.dump_json(rows, exclude_defaults=True)
                for item, versions_by_id in group.paths.items():
                    card = snapshot.items[item]
                    for version, video in versions_by_id.items():
                        versions.append(LocalVersionRow(library, key, version, item, card.series_id or card.parent_id or item,
                                                        str(video.relative_to(self.root)), entry.videos[video],
                                                        files.classification(entry, video),
                                                        entry.sidecars.get(video.with_suffix(".nfo").name, ())))
            listing = files.directory_record(entry)
            digest = hashlib.sha256(listing)
            digest.update(cards)
            yield dict(library=library, directory_id=key, parent_id=parent, relative_path=relative,
                       listing=listing, cards=cards, digest=digest.hexdigest()), versions

    def _entry_relations(self, snapshot: _Index, works: frozenset[str] | None) -> Iterator[LocalEntryRow]:
        """
        逐条生成本轮需要替换的作品和子项，不额外持有全库详情编码。
        """
        for key, card in snapshot.items.items():
            work = card.series_id or card.parent_id or key
            if works is not None and work not in works:
                continue
            yield LocalEntryRow(library=self._folder.id, item_id=key, work_id=work,
                                parent_id=card.parent_id or "", kind=card.item_type,
                                provider=card.media_source.value if card.media_source else "", provider_id=card.media_id or "",
                                title=card.title.casefold(), original=(card.original_title or "").casefold(),
                                initial=media_title_initial(card.title) if not card.parent_id else "",
                                year=str(card.year or ""), premiere=card.premiere_date or str(card.year or ""),
                                rating=card.rating or 0.0, modified=snapshot.updated[key],
                                detail=_CARD_DETAIL.dump_json(self._row(snapshot, key), exclude_defaults=True))

    def _partition(self, snapshot: _Index, previous: Optional["_CardPages"]) -> None:
        """
        保留既有条目的块号，新增条目优先补空位，避免插入一集导致之后的分块全部移位。

        :param snapshot: 新一代的完整卡片
        :param previous: 上一次成功发布的分块
        """
        if previous:
            self._lookup = {key: block for key, block in previous._lookup.items() if key in snapshot.items}
        counts = Counter(self._lookup.values())
        available = 0
        for key, item in snapshot.items.items():
            if key not in self._lookup:
                while counts[available] >= _CARD_BLOCK:
                    available += 1
                self._lookup[key] = available
                counts[available] += 1
            if item.parent_id:
                self._children[item.parent_id].add(self._lookup[key])
                if item.series_id:
                    self._children[item.series_id].add(self._lookup[key])
        self._music = {key for key, item in snapshot.items.items() if _is_music_item(item)}
        self.music_indexed = True

    def _reuse_tables(self, previous: "_CardPages") -> None:
        """
        沿用内容相同的只读定位表，避免新一代长期引用散落在扫描临时对象中的字符串。

        :param previous: 已发布的上一代，不能在原表上更新或跨代共享查询结果
        """
        if self._children == previous._children:
            self._children = previous._children
        if self._music == previous._music:
            self._music = previous._music
        if self.aliases == previous.aliases:
            self.aliases = previous.aliases
        if self.overview == previous.overview:
            self.overview = previous.overview
        if self._lookup == previous._lookup:
            self._lookup = previous._lookup

    def _fragments(self, groups: dict[Path, _Cards]) -> dict[int, dict[Path, list[str]]]:
        """
        按原目录保存所有同编号的版本。每个目录的冲突记录和别名只保存一次。
        """
        fragments: dict[int, dict[Path, list[str]]] = defaultdict(dict)
        for path, group in sorted(groups.items()):
            for key in group.items:
                fragments[self._lookup[key]].setdefault(path, []).append(key)
        return fragments

    def publish(self, snapshot: _Index, previous: Optional["_CardPages"], *, verified: bool,
                layout: _BlockLayout | None = None) -> bool:
        """
        逐块核对摘要，写入中断时不能覆盖当前在用的块。目录版本在读取时再归并。

        :param snapshot: 已验证的完整快照
        :param previous: 已发布的分块及位置，首次建库时为空
        :param verified: 本轮已读回并校验过上次提交的全部分块
        :param layout: 当前扫描核验过的原始分块布局，不跨发布代使用
        :return: 所有新块均已确认写入或可复用
        """
        self.overview = _Overview.collect([row for row in snapshot.items.values() if not row.parent_id])
        self._partition(snapshot, previous)
        if previous:
            self._reuse_tables(previous)
        delta = snapshot.directory_delta
        dirty = delta[1] if verified and previous and delta and delta[0] == previous.fingerprint else None
        seen: set[Path] = set()
        for number, fragments in self._fragments(snapshot.groups).items():
            old = previous._blocks.get(number) if previous else None
            # 目录可能跨块，分块迭代顺序变化时首片承担的来源摘要、别名和冲突信息也会迁移。
            if (old and layout and dirty is not None and dirty.isdisjoint(fragments)
                    and layout.get(number) == [(path, path not in seen, keys) for path, keys in fragments.items()]):
                self._blocks[number] = old
                seen.update(fragments)
                continue
            rows: list[_GroupRow] = []
            for path, keys in fragments.items():
                group = snapshot.groups[path]
                shows = {key: sorted(ids) for key, ids in group.shows.items()} if path not in seen else {}
                rows.append((str(path.relative_to(self.root)), group.signature if path not in seen else "", shows,
                             group.aliases if path not in seen else {}, [self._row(group, key) for key in keys]))
                seen.add(path)
            data = _CARD_ROWS.dump_json(rows, exclude_defaults=True)
            digest = hashlib.sha256(data).digest()
            if old and old[1] == digest and verified:
                self._blocks[number] = old
                continue
            slot = 1 - old[0] if old else self.slot
            if not self._cache(number, slot).write(data):
                return False
            self._blocks[number] = slot, digest
        return True

    def summary(self) -> _CatalogRows | None:
        """
        逐块恢复查询字段，首次使用旧清单时也只暂存一个原始块。
        仅全部卡片通过既有摘要验证后，才允许通过查询表判断作品缺失。
        """
        with self._summary_lock:
            if self._summary is not None:
                return self._summary
            rows: dict[str, tuple[tuple[str, ...], _CatalogRow]] = {}
            shared: dict[Any, Any] = {key: key for key in self._lookup}
            for number in sorted(self._blocks):
                slot, digest = self._blocks[number]
                if not (data := self._cache(number, slot).verified(digest)):
                    return None
                for directory, _, _, _, cards in from_json(data, cache_strings=False):
                    order = Path(directory).parts
                    for card, updated, *_ in cards:
                        row = _CatalogRow.from_card(card, updated, shared=shared)
                        if previous := rows.get(row.key):
                            earlier = previous[0] <= order
                            primary = previous[1] if earlier else row
                            row = primary._replace(updated=max(row.updated, previous[1].updated),
                                                   artwork=row.artwork or previous[1].artwork)
                            directory_key = previous[0] if earlier else order
                        else:
                            directory_key = order
                        rows[row.key] = directory_key, row
            del shared
            self._summary = _CatalogRows(row for _, row in sorted(rows.values(), key=lambda pair: pair[0]))
            return self._summary

    def watch_keys(self, history: WatchHistory) -> Iterator[str]:
        """
        从定位表取继续观看候选编号，排除音乐条目并保留唯一匹配的旧编号。调用方已核对分库授权。

        :param history: 本次筛选专用的成员历史读取器
        :yields: 无下级的非音乐本库条目编号
        """
        for legacy, current in self.aliases.items():
            if current in self._lookup and current not in self._music and legacy not in self._lookup:
                history.previous.setdefault(current, []).append(legacy)
        yield from (key for key in self._lookup if key not in self._children and key not in self._music)

    def watch_target(self, key: str) -> str | None:
        """
        在已授权定位表中查找真实可继续观看的叶子条目，排除音乐条目且当前编号优先于同名别名。

        :param key: 观看记录中的条目标识或旧别名
        :return: 命中的非音乐叶子条目标识；不匹配或属于音乐条目时返回 None
        """
        target = key if key in self._lookup else self.aliases.get(key)
        return target if target in self._lookup and target not in self._children and target not in self._music else None

    def _select(self, keys: tuple[str, ...] | None) -> list[int]:
        """
        播放只读目标所在块。整剧和专辑连同下级条目一起装载，避免逐集请求。
        """
        if keys is None:
            return sorted(self._blocks)
        selected: set[int] = set()
        for key in keys:
            target = self.aliases.get(key) or key
            if target in self._lookup:
                selected.add(self._lookup[target])
                selected.update(self._children.get(target, ()))
        return sorted(selected)

    def groups(self, keys: tuple[str, ...] | None = None, *,
               layout: _BlockLayout | None = None) -> dict[Path, _Cards] | None:
        """
        按发布时的摘要校验并还原原始目录卡片。任一必需块缺失时，整次读取按未命中处理。

        :param keys: 本次需要的条目标识，省略时用于全库合并或增量比较
        :param layout: 后台发布时记录经核验的分块布局，浏览时省略
        :return: 未合并的目录卡片
        """
        groups: dict[Path, _Cards] = {}
        for number in self._select(keys):
            shared: dict[str, str] | None = {} if layout is not None else None
            slot, digest = self._blocks[number]
            data = self._cache(number, slot).verified(digest)
            if not data:
                return None
            for relative, signature, shows, aliases, rows in _CARD_ROWS.validate_json(data):
                path = self.root / relative
                if layout is not None:
                    layout.setdefault(number, []).append((path, bool(signature or shows or aliases),
                                                          [row[0].item_id for row in rows]))
                if path not in groups:
                    groups[path] = _Cards(self._folder, {})
                group = groups[path]
                if signature:
                    group.signature = signature
                group.shows.update({key: set(ids) for key, ids in shows.items()})
                group.aliases.update(aliases)
                self._restore_rows(group, rows, shared)
        return groups

    def _restore_rows(self, group: _Cards, rows: list[_CardRow], shared: dict[str, str] | None = None) -> None:
        """
        把同一目录的跨块版本和图片还原到当前授权根目录下，保留目录合并前的原始值。

        :param group: 当前目录的卡片组
        :param rows: 已验证的原始行
        :param shared: 仅供本次扫描使用的单块字符串表，成员读取无需构造
        """
        for item, updated, paths, art, backdrop, thumb in rows:
            key = item.item_id
            if any(Path(name).is_absolute() or ".." in Path(name).parts
                   for name in (*paths.values(), art, backdrop, thumb) if name):
                raise ValueError("媒体索引含非相对路径")
            if shared is not None:
                # 只替换原本显式设置的字段，保留未设置与显式空值的区别。浅拷贝同时收紧字段集合。
                values = {name: shared.setdefault(value, value) for name in item.model_fields_set & _SHARED_FIELDS
                          if isinstance(value := getattr(item, name), str)}
                item = item.model_copy(update=values)
            group.items[key] = item
            group.updated[key] = updated
            if paths:
                group.paths[key] = {version: self.root / path for version, path in paths.items()}
            for target, filename in ((group.art, art), (group.backdrop_art, backdrop), (group.thumb_art, thumb)):
                if filename:
                    target[key] = self.root / filename

    def read(self, keys: tuple[str, ...] | None, *, keep_groups: bool = False) -> _Index | None:
        """
        只合并当前页需要的分块，同一部作品的所有版本与剧集在同次读取中汇总。

        :param keys: 请求的条目标识，省略时取完整索引
        :param keep_groups: 扫描时保留原始分组供计算目录差异
        """
        groups = self.groups(keys)
        if groups is None:
            return None
        snapshot = _Index(groups, self.ambiguous, pages=self)
        if keys is None and self.overview is None:
            # 旧清单在首次完整读取时补齐统计，无需重建或提前覆盖上次已提交的清单。
            self.overview = _Overview.collect([row for row in snapshot.items.values() if not row.parent_id])
        if keys and len(keys) == 1:
            target = self.aliases.get(keys[0]) or keys[0]
            item = snapshot.items.get(target)
            # 旧定位表只记录整剧的子块。沿整剧补读，避免误把季所在块当成全部分集。
            if item and item.item_type == "Season" and item.series_id and target not in self._children:
                groups = self.groups((item.series_id,))
                if groups is None:
                    return None
                snapshot = _Index(groups, self.ambiguous, pages=self)
        if keep_groups and keys is None:
            snapshot.groups = groups
        snapshot.fingerprint = self.fingerprint
        snapshot.pages = self
        return snapshot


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
        self._version: object | None = None
        self._active: ReferenceType[_Index] | None = None
        self._pages: _CardPages | None = None
        self._fallback: _Index | None = None
        self._checkpoint = files.IndexCheckpoint(folder, music_enabled())

    def restore(self, tree: files.FolderTree) -> None:
        """
        按需恢复最后一次成功提交的目录与卡片。冷启动不等待网络存储，也不借用成员身份。
        """
        if self._version is not None and tree.complete:
            return
        with self._lock:
            if self._version is not None and tree.complete:
                return
            manifest = self._checkpoint.load()
            if manifest and (version := tree.resume(manifest["directories"], pending=manifest["pending"])) is not None:
                self._pages = _CardPages.resume(self._folder, manifest)
                self._version = version
            elif not manifest:
                self._recover(tree)

    def _recover(self, tree: files.FolderTree) -> bool:
        """
        用提交记录重建丢失的缓存。原始分组按摘要和相对路径核验，拒绝残缺或跨代数据。
        """
        batch = committed_local_snapshot(self._folder.id, self._checkpoint.key)
        if not batch or (self._pages and self._pages.fingerprint != batch.fingerprint):
            return False
        root = self._folder.root
        groups = {}
        records = {}
        pages = _CardPages(self._folder, _Index({}), 0)
        try:
            # 每次消费一个目录的原始列，避免已还原的卡片仍与全部原始字节同时驻留。
            for key in list(batch.directories):
                record = batch.directories.pop(key)
                relative = record["relative_path"]
                path = root / relative
                if files.identity(relative) != key or Path(relative).is_absolute() or ".." in Path(relative).parts:
                    return False
                digest = hashlib.sha256(record["listing"])
                digest.update(record["cards"])
                if digest.hexdigest() != record["digest"]:
                    return False
                records[path] = record["listing"]
                for name, signature, shows, aliases, rows in _CARD_ROWS.validate_json(record["cards"]):
                    if name != relative:
                        return False
                    group = _Cards(self._folder, {})
                    group.signature = signature
                    group.shows.update({item: set(ids) for item, ids in shows.items()})
                    group.aliases = aliases
                    pages._restore_rows(group, rows)
                    groups[path] = group
            snapshot = _Index(groups, frozenset(batch.manifest["ambiguous"]))
            if (len(snapshot.items) != batch.manifest["entries"] or
                    sum(map(len, snapshot.paths.values())) != batch.manifest["versions"]):
                return False
            snapshot.groups = groups
            snapshot.fingerprint = batch.fingerprint
            pending = self._checkpoint.needs_confirmation()
            version = tree.restore_records(records, pending=pending)
        except (KeyError, TypeError, ValueError, IndexError):
            return False
        previous = self._pages
        pages = _CardPages(self._folder, snapshot, 1 - previous.slot if previous else 0)
        if pages.publish(snapshot, previous, verified=False):
            self._pages, self._fallback = pages, None
        else:
            self._pages, self._fallback = None, snapshot
        self._version = version
        if self._pages and not pending and (directories := tree.checkpoint()):
            self._checkpoint.save(pages.slot, pages.manifest(directories))
        return True

    def stage(self, tree: files.FolderTree) -> files.FolderTree:
        """
        在提交新结果前标记严格查重不可用，保留上一份清单供浏览与中断恢复。
        """
        self.restore(tree)
        self._checkpoint.pending()
        return tree.stage()

    def commit(self, candidate: files.FolderTree, snapshot: _Index) -> None:
        """
        数据库提交后一次发布对应目录与卡片，构建失败或中途停止不改变读者使用的版本。
        """
        tree = files.folder_tree(self._folder)
        with self._lock:
            version = tree.commit(candidate)
            self._pages = snapshot.pages
            # 缓存暂时不可写时保留本次已核验结果，下一轮恢复分块后立即释放。
            self._fallback = None if self._pages else snapshot
            self._active = ref(snapshot) if snapshot.items else None
            self._version = version
            if self._pages and (directories := candidate.checkpoint()):
                self._checkpoint.save(self._pages.slot, self._pages.manifest(directories))

    def adopt(self, candidate: files.FolderTree, receipt: dict[str, Any] | None) -> None:
        """
        主进程只切换目录摘要。变更库的卡片定位表由下次实际阅读惰性恢复，旧请求保留自己的快照。
        """
        with self._lock:
            version = files.folder_tree(self._folder).commit(candidate)
            if receipt is None:
                self._checkpoint.confirm()
                if self._pages:
                    self._version = version
                return
            self._checkpoint.activate(receipt)
            self._active = self._fallback = self._pages = self._version = None

    def unchanged_revision(self, candidate: files.FolderTree) -> str | None:
        """
        仅在目录代号仍与缓存回执一致时复用上次的内容指纹。
        """
        with self._lock:
            if self._pages and self._version is not None and candidate.matches_version(self._version):
                return self._pages.fingerprint
            return None

    def confirm_unchanged(self, tree: files.FolderTree, candidate: files.FolderTree) -> None:
        """
        确认不变的扫描清单，保留原卡片槽，恢复严格查重。
        """
        with self._lock:
            self._version = tree.commit(candidate)
            self._checkpoint.confirm()

    @staticmethod
    def _metadata_parent(path: Path) -> Path:
        """
        返回季目录或蓝光流依赖的元数据目录，增量判断与签名使用相同边界。

        :param path: 实际媒体所在目录
        :return: 上层作品目录
        """
        if path.name.upper() == "STREAM" and path.parent.name.upper() == "BDMV":
            return path.parent.parent
        return path.parent

    @staticmethod
    def _signature(path: Path, directories: dict[Path, files.DirectorySnapshot]) -> str:
        """
        只比较影响本目录卡片的媒体、描述和图片。季目录依赖父级整剧信息，蓝光依赖光盘目录。

        :param path: 存放实际媒体文件的目录
        :param directories: 经本轮核对的完整清单
        :return: 可跨进程比较的卡片来源摘要
        """
        entry = directories[path]
        owner = directories.get(_LibraryIndex._metadata_parent(path))
        return files.identity(str(path), [(p.name, modified) for p, modified in entry.videos.items()],
                              entry.sidecars, entry.metadata, owner.sidecars if owner else None,
                              owner.metadata if owner else None)

    def _previous_groups(self, layout: _BlockLayout | None) -> tuple[dict[Path, _Cards], bool]:
        """
        校验已提交分块供增量构建与发布共同使用。未命中时仍可复用在途请求持有的原始卡片。

        :param layout: 本次扫描的旧分块布局，只有完整命中时才允许复用
        :return: 可参与比较的目录组和完整校验结果
        """
        if self._pages and (groups := self._pages.groups(layout=layout)) is not None:
            return groups, True
        previous = self._active() if self._active else None
        return (previous.groups if previous else {}), False

    def _combine(self, groups: dict[Path, _Cards], sidecars: files.Sidecars) -> _Index:
        """
        全库核对重名冲突，只对有歧义的目录重新分组，原始卡片保留用于增量比较。

        :param groups: 按原始片名归并的各层快照
        :param sidecars: 本次目录扫描复用的元数据
        :return: 已分开同名作品的索引
        """
        shows: dict[str, set[str]] = defaultdict(set)
        for group in groups.values():
            for legacy, identities in group.shows.items():
                shows[legacy].update(identities)
        ambiguous = frozenset(key for key, identities in shows.items() if len(identities) > 1)
        if not ambiguous:
            snapshot = _Index(groups)
            snapshot.groups = groups
            return snapshot
        separated = {
            path: group if ambiguous.isdisjoint(group.shows)
            else _Cards(self._folder, sidecars.directories[path].videos, sidecars, ambiguous)
            for path, group in groups.items()
        }
        snapshot = _Index(separated, ambiguous)
        # 发生冲突的目录不保留来源摘要，下一次重算时仍有机会解除歧义。
        snapshot.groups = separated
        return snapshot

    def current(self, keys: tuple[str, ...] | None) -> tuple[_Index | None, Literal["indexing", "offline"] | None]:
        """
        托管请求只读最近已提交的完整结果。无快照时由后台恢复，停止后浏览不会唤醒任务。
        """
        tree = files.folder_tree(self._folder)
        if not tree.attempted or tree.complete:
            self.restore(tree)
        if self._version is not None:
            if not tree.readable():
                return None, "offline"
            if (snapshot := self.published(keys)) is not None:
                return snapshot, None
            with self._lock:
                if self._recover(tree) and (snapshot := self.published(keys)) is not None:
                    return snapshot, None
        status = (local_scan_status() if tree.attempted and not tree.complete and self._version is None
                  else recover_local_scan(self._folder.id))
        return None, "indexing" if status and status.state in ("queued", "running") else "offline"

    def published(self, keys: tuple[str, ...] | None = None) -> _Index | None:
        """
        校准期间不等扫描锁。只有同一授权根目录仍然可读时才可取出旧卡片。

        :param keys: 本次所需条目，缺省时取出全部
        :return: 活跃请求正在使用的完整索引，或从缓存恢复的只读卡片
        """
        if not files.folder_tree(self._folder).readable():
            return None
        active = self._active() if self._active else None
        pages = self._pages
        if active is not None and (keys is None or pages is None):
            return active
        snapshot = pages.read(keys) if pages else self._fallback
        if snapshot and keys == ():
            snapshot.deferred = self
        return snapshot

    def confirmed_pages(self, pages: _CardPages) -> bool:
        """
        只对查重正在消费的发布代号核对存储，正在重建时立即暂缓。
        """
        if not self._lock.acquire(blocking=False):
            return False
        try:
            return self._pages is pages and files.folder_tree(self._folder).confirmed()
        finally:
            self._lock.release()

    def read(self, generation: int, progress: Callable[[float, str], None] | None = None,
             keys: tuple[str, ...] | None = None, *, candidate: files.FolderTree | None = None) -> _Index:
        """
        目录未变化时只取目标所在分块。进程不持有完整卡片，缺片时从经核验的目录重新构建。

        :param generation: 单调时钟的分钟数
        :param progress: 当次任务的描述文件和卡片构建进度
        :param keys: 本次实际请求的条目标识
        :param candidate: 后台尚未提交的工作副本，生成的卡片不能提前发布
        :return: 当前完整索引或所需条目所在的只读分块
        """
        with self._lock:
            tree = candidate or files.folder_tree(self._folder)
            if self._version is tree.version(generation):
                if candidate is None:
                    cached = self.published(keys)
                else:
                    cached = self._pages.read(keys, keep_groups=True) if self._pages else None
                if cached is not None:
                    if keys is None and candidate is None:
                        self._active = ref(cached)
                    return cached
            version, directories = tree.snapshot(generation)
            try:
                if not directories or not tree.readable():
                    raise OSError("未能读取完整目录")
                layout: _BlockLayout | None = {} if candidate is not None else None
                previous, verified = self._previous_groups(layout)
                changed = candidate.directory_changes(self._version) if verified and candidate is not None else None
                snapshot = self._build(directories, progress, previous, changed)
                if verified and candidate is not None:
                    self._bind_directory_delta(snapshot, candidate, previous)
                del previous
            finally:
                # 远端清单已按块落盘，写关系行时逐块取回，避免发布卡片时继续持有整棵目录树。
                if candidate is None or isinstance(tree, files.StorageTree):
                    tree.release(directories)
            del directories
            pages = _CardPages(self._folder, snapshot, 1 - self._pages.slot if self._pages else 0)
            snapshot.pages = pages if pages.publish(snapshot, self._pages, verified=verified, layout=layout) else None
            if candidate is None:
                self._pages = snapshot.pages
                self._active = ref(snapshot)
                self._version = version
            return snapshot

    def _bind_directory_delta(self, snapshot: _Index, candidate: files.FolderTree,
                              previous: dict[Path, _Cards]) -> None:
        """
        合并扫描变化与卡片变化。父级元数据和重名冲突也可能使未重列的目录贡献发生变化。
        """
        changed = candidate.directory_changes(self._version)
        if changed is None or self._pages is None:
            return
        groups = snapshot.groups
        dirty = changed | (previous.keys() - groups.keys()) | {path for path in groups if previous.get(path) is not groups[path]}
        works = frozenset(item.series_id or item.parent_id or key
                          for source in (previous, groups) for path in dirty if (group := source.get(path))
                          for key, item in group.items.items())
        snapshot.directory_delta = self._pages.fingerprint, frozenset(dirty), works

    def _build(self, directories: dict[Path, files.DirectorySnapshot],
               progress: Callable[[float, str], None] | None, previous: dict[Path, _Cards],
               changed: frozenset[Path] | None = None) -> _Index:
        """
        增量构建变更目录的卡片。合并之前的版本、父子关系和重名标识按最新完整清单重新汇总。

        :param directories: 当前验证过的目录清单
        :param progress: 同步任务进度回调
        :param previous: 上一代完整快照中未聚合的目录卡片
        :param changed: 同代目录差异，缺失时重新比对全部卡片签名
        :return: 尚未写入成员历史的完整快照
        """
        def metadata_progress(done: int, total: int) -> None:
            """
            仅报告读取数量，不公开目录或文件路径。
            """
            if progress and is_local_scan_stopped():
                raise LocalScanStopped()
            if progress:
                progress(0.6 * done / total, f"读取元数据（{done}/{total}）")

        sidecars = files.Sidecars(self._folder.root, directories, progress=metadata_progress)
        groups = {}
        for number, (path, entry) in enumerate(directories.items(), 1):
            if progress and is_local_scan_stopped():
                raise LocalScanStopped()
            if entry.videos:
                group = previous.get(path)
                if (not group or not group.signature or changed is None or path in changed
                        or self._metadata_parent(path) in changed):
                    signature = self._signature(path, directories)
                    if not group or group.signature != signature:
                        group = _Cards(self._folder, entry.videos, sidecars)
                        group.signature = signature
                groups[path] = group
            if progress and (number % 128 == 0 or number == len(directories)):
                progress(0.6 + 0.4 * number / len(directories), f"整理条目（{number}/{len(directories)}）")
        snapshot = self._combine(groups, sidecars)
        del sidecars
        snapshot.fingerprint = files.directory_fingerprint(self._folder, directories, music=music_enabled())
        return snapshot


@LiveIndexCache
def _index(library_id: str, root: Path, merge_group: str = "", version: int = 0,
           storage: str = "local", storage_type: str = "") -> _LibraryIndex:
    """
    同一路径可配置为不同媒体库，每个库独立生成条目标识和版本标识。

    :param library_id: 稳定库标识
    :param root: 库的绝对路径
    :param merge_group: 受信任的跨库归并范围
    :param version: 本地媒体库配置变更代数，保存或刷新后自动隔离旧索引
    :return: 该库的增量索引
    """
    del version
    return _LibraryIndex(files.LocalFolder(id=library_id, name=library_id, root=root, merge_group=merge_group,
                                           storage=storage, storage_type=storage_type))


def _folder_index(folder: files.LocalFolder) -> _LibraryIndex:
    """
    同一个库的读取、后台构建及发布共用索引，不将授权或播放选项保存在缓存中。
    """
    return _index(folder.id, folder.root, folder.merge_group, int(music_enabled()), folder.storage, folder.storage_type)


class _ScanProgress:
    """
    合并各分库的枚举、元数据和条目进度。1% 到 80% 由本地模块负责，后续由同步链复核、提交。
    """

    def __init__(self, folders: list[files.LocalFolder], report: Callable[..., None]):
        """
        沿用目录 34、元数据 27、条目 18 的阶段权重。公共存储在枚举时读取 NFO，提前计入这份工作。

        :param folders: 本轮选中的分库，固定顺序以免离线分库改变后续进度
        :param report: 管理页与定时服务共用的状态回调
        """
        self._report = report
        self._total = len(folders)
        self._last = 1.0
        self._directories = [0]
        self._building: dict[str, int] = {}
        for folder in folders:
            weight = 34 if folder.storage == "local" else 61
            self._directories.append(self._directories[-1] + weight)
        offset = self._directories[-1]
        for folder in folders:
            self._building[folder.id] = offset
            offset += 45 if folder.storage == "local" else 18

    def directories(self, number: int, count: int, fraction: float) -> None:
        """
        随发现的子目录调整估算。深层目录展开后总量可能增加，百分比不倒退，计数始终按实际报告。

        :param number: 从零开始的分库序号
        :param count: 当前分库已检查的目录数
        :param fraction: 由目录清单和当前遍历队列估算的分库完成比例
        """
        start = self._directories[number]
        span = self._directories[number + 1] - start
        self._last = max(self._last, 1 + (start + span * fraction) / self._total)
        self._report(value=self._last, text=f"分库 {number + 1}/{self._total} · 已检查 {count} 个目录")

    def building(self, folder: files.LocalFolder, fraction: float, text: str) -> None:
        """
        映射分库内构建进度。远端元数据已经随目录读完，只计剩余的条目整理。

        :param folder: 正在构建条目的分库
        :param fraction: 分库内元数据和条目两步的合计进度
        :param text: 本批处理数量
        """
        completed = 45 * fraction - (0 if folder.storage == "local" else 27)
        value = 1 + (self._building[folder.id] + completed) / self._total
        self._report(value=value, text=f"{folder.name} · {text}")


class LocalLibrary:
    """
    一次请求的本地媒体访问视图。客户端不能传入文件路径或用户编号。
    """

    def __init__(self, user: TokenPayload | None, item_id: str | None = None, *, history: bool = True,
                 overview: bool = False, resume_limit: int = 0, deferred: bool = False,
                 _job_folders: list[files.LocalFolder] | None = None,
                 _job_progress: _ScanProgress | None = None,
                 _candidates: dict[str, files.FolderTree] | None = None,
                 page_reader: Callable[[LocalPageQuery], tuple[list[str], int] | None] | None = None,
                 candidate_reader: Callable[[LocalCandidateQuery], dict[str, list[bytes]] | None] | None = None):
        """
        只加载当前请求可见的目录。

        :param history: 纯目录和资源请求不读取用户记录
        :param resume_limit: 首页续播只装入指定数量的最新有效断点，零表示普通查询
        :param overview: 仅查询库列表或筛选项，优先读取已提交的分库统计
        :param deferred: 调用方先查询定位表，按需还原卡片
        :param item_id: 仅查询指定条目时避免全量读取历史
        :param user: 宿主已核验的登录或资源令牌
        :param _job_folders: 仅后台模块传入的已验证目录，不读取成员记录
        :param _job_progress: 后台扫描使用与目录枚举相同的分库顺序和进度范围
        :param _candidates: 本次后台即将提交的目录，成员请求始终使用已发布的版本
        :param page_reader: 仅在用户列表分页时提供，查出本页编号后再装入观看状态
        :param candidate_reader: 仅在发现页状态查询时提供，按授权回执定位匹配的作品和季
        """
        self._readonly = _job_folders is not None and not any(folder.merge_group for folder in _job_folders)
        self._projection_only = _candidates is not None and self._readonly
        self.burns: dict[str, files.BurnTrack] = {}
        self.history = WatchHistory(getattr(user, "username", None) or "")
        member = getattr(user, "sub", None)
        administrator = getattr(user, "super_user", False) is True
        if _job_folders is not None and (history or user is not None):
            raise ValueError("后台目录不能与成员记录共用")
        self.folders = files.folders(member, administrator) if _job_folders is None else _job_folders
        self.aliases: dict[str, str] = {}
        self.items: dict[str, media.MediaServerItemDetail] = {}
        self.locations: dict[str, files.LocalFolder] = {}
        self.paths: dict[str, dict[str, Path]] = {}
        self.updated: dict[str, int] = {}
        self.watched: dict[str, int] = {}
        self.art: dict[str, Path] = {}
        self.backdrop_art: dict[str, Path] = {}
        self.thumb_art: dict[str, Path] = {}
        self.poster_folders: dict[str, files.LocalFolder] = {}
        self.backdrop_folders: dict[str, files.LocalFolder] = {}
        self.thumb_folders: dict[str, files.LocalFolder] = {}
        self.membership: dict[str, set[str]] = {}
        self.sources: dict[str, files.LocalFolder] = {}
        self._ratings: dict[str, list[str]] = {}
        self._index_states: dict[str, Literal["indexing", "offline"]] = {}
        self._deferred = deferred or page_reader is not None or candidate_reader is not None
        wanted = (item_id,) if item_id else () if self._deferred or overview or resume_limit else None
        snapshots = self._take_snapshots(wanted, _job_progress, _candidates)
        self.revisions = {folder.id: snapshot.fingerprint for folder, snapshot in snapshots}
        self._page_reader = page_reader
        self._candidate_reader = candidate_reader
        self._browse_history = history
        self._snapshots = snapshots
        self._member = member
        self._administrator = administrator
        self._overviews: dict[str, _Overview] = {}
        if (overview or resume_limit) and self._can_use_manifest():
            if resume_limit and history:
                self._load_resume(resume_limit)
                return
            if overview and not history:
                self._overviews = {folder.id: index.pages.overview for folder, index in snapshots
                                   if index.pages and index.pages.overview}
                if len(self._overviews) != len(snapshots):
                    self._overviews.clear()
        if self._projection_only:
            self._load_projection(snapshots)
        elif not self._deferred and not self._overviews:
            self._load(item_id, history)

    def _load_projection(self, snapshots: list[tuple[files.LocalFolder, _Index]]) -> None:
        """
        普通分库发布只需要顶层视图。目录和单集继续由已冻结的分库快照承担关系写入。
        """
        for folder, snapshot in snapshots:
            for key, row in snapshot.items.items():
                if not row.parent_id:
                    self._include(folder, snapshot, key)

    def _take_snapshots(self, wanted: tuple[str, ...] | None, _job_progress: _ScanProgress | None,
                        _candidates: dict[str, files.FolderTree] | None) -> list[tuple[files.LocalFolder, _Index]]:
        """
        合并本次读到的分库回执。待提交卡片已有分块时立即释放生成阶段的目录分组。
        """
        generation = int(time.monotonic() // 60)
        # 成员、库名和播放选项逐请求复核，不能让每次保存设置都常驻一份旧的整库索引。
        snapshots = []
        managed = _candidates is None and managed_local_scan()
        for folder in self.folders:
            def building(fraction: float, text: str, target: files.LocalFolder = folder) -> None:
                """
                将构建进度绑定至当前已验证分库。
                """
                if _job_progress:
                    _job_progress.building(target, fraction, text)

            index = _folder_index(folder)
            try:
                if managed:
                    snapshot, pending = index.current(wanted)
                    if snapshot is None:
                        self._index_states[folder.id] = pending or "offline"
                        continue
                else:
                    snapshot = index.read(generation, building if _job_progress else None, wanted,
                                          candidate=_candidates.get(folder.id) if _candidates else None)
                snapshots.append((folder, snapshot))
            except OSError:
                # 成员看到离线状态，后台通过缺少该库的快照指纹阻止覆盖旧索引。
                self._index_states[folder.id] = "offline"
        return snapshots

    def _can_use_manifest(self) -> bool:
        """
        只有完整分库授权且无需跨库合并时，才允许直接使用已提交的卡片定位表。
        """
        return all(index.pages and not folder.merge_group and
                   (self._administrator or self._member not in folder.allowed_ratings)
                   for folder, index in self._snapshots)

    def visible_ids(self, item_ids: tuple[str, ...]) -> set[str]:
        """
        从已授权目录定位收藏候选，分级及合并组继续使用逐版本授权结果。
        """
        if not self._can_use_manifest():
            if self._deferred and not self.items:
                self._load(None, self._browse_history)
            return {key for key in item_ids if key in self.items or self.aliases.get(key) in self.items}
        return {key for _, snapshot in self._snapshots if (pages := snapshot.pages)
                for key in item_ids if key in pages._lookup or pages.aliases.get(key) in pages._lookup}

    def load_visible_items(self, item_ids: tuple[str, ...]) -> None:
        """
        收藏分页确定后才装载对应分块和历史。旧季定位表及跨代读取回退到完整授权视图。
        """
        if not item_ids or not self._deferred:
            return
        if self._can_use_manifest():
            keys = dict.fromkeys(key if key in pages._lookup else pages.aliases.get(key, key)
                                 for _, snapshot in self._snapshots if (pages := snapshot.pages) for key in item_ids
                                 if key in pages._lookup or pages.aliases.get(key) in pages._lookup)
            if keys and self._hydrate_rows(tuple(keys), history=self._browse_history):
                return
        self._load(None, self._browse_history)

    def discover_candidates(self, ids: set[str], titles: set[str]) -> list[LibraryCandidate]:
        """
        只从已授权的提交代查询指定候选。分级、合并和旧索引仍沿用逐版本视图。

        :param ids: 待匹配的来源编号集合，具体来源由匹配服务核对
        :param titles: 允许按原始大小写精确匹配的标题
        :return: 当前授权范围内的候选和可见季
        """
        rows = self._indexed_candidates(ids, titles)
        if rows is None:
            if self._deferred:
                self._load(None, history=False)
            rows = list(self.items.values())
        seasons: dict[str, set[str]] = defaultdict(set)
        for row in rows:
            if row.item_type == "Season" and row.series_id:
                seasons[row.series_id].add(str(row.season_number))
        return [LibraryCandidate(str(row.media_source) if row.media_source else None, row.media_id,
                                 row.title, str(row.year) if row.year else None, row.media_type,
                                 SERVER, row.item_id, frozenset(seasons.get(row.item_id, ())))
                for row in rows if not row.parent_id and (row.media_id in ids or row.title in titles)]

    def _indexed_candidates(self, ids: set[str], titles: set[str]) -> list[MediaServerItemDetail] | None:
        """
        仅解码命中候选的卡片，保持分库优先顺序。索引不完整时交给原来的读取路径。
        """
        if not self._candidate_reader or not self._can_use_manifest():
            return None
        if (cards := self._candidate_reader(LocalCandidateQuery(self.revisions, ids, titles))) is None:
            return None
        try:
            return [_CARD_DETAIL.validate_json(data)[0] for folder, _ in self._snapshots
                    for data in cards.get(folder.id, ())]
        except (ValueError, TypeError):
            return None

    def _clear_loaded(self) -> None:
        """
        清空本次视图已装载的条目与索引映射，便于切换或回退读取路径。
        """
        for mapping in (self.items, self.aliases, self.watched, self.membership, self.history.previous,
                        self.paths, self.locations, self.updated, self.art, self.backdrop_art, self.thumb_art,
                        self.poster_folders, self.backdrop_folders, self.thumb_folders, self.sources):
            mapping.clear()

    def _drop_music_candidates(self, batch_records: dict[str, dict[str, Any]], excluded: set[str]) -> bool:
        """
        旧版持久化清单缺少音乐索引时，按批校验候选类型并剔除音乐条目，避免挤占影视续播名额。

        :param batch_records: 当前批次读到的续播记录映射，会原地移除音乐条目
        :param excluded: 本次查询已确认需跳过的音乐条目标识集合
        :return: 本批候选分块均成功校验装载时返回 True；遇到快照变更或缺失时返回 False
        """
        new_keys = tuple(key for key in batch_records if key not in self.items)
        if new_keys and not self._hydrate_rows(new_keys, history=False):
            self._clear_loaded()
            return False
        for key in list(batch_records):
            if (item := self.items.get(key)) is not None and _is_music_item(item):
                excluded.add(key)
                batch_records.pop(key, None)
                self.items.pop(key, None)
        return True

    def _load_resume(self, limit: int) -> None:
        """
        优先倒序读取独立观看表。旧环境从授权编号读取观看配置，并跳过音乐条目。

        :param limit: 续播卡片上限
        """
        history = WatchHistory(self.history.username)
        if self._load_indexed_resume(limit, history):
            return
        records = history.read_many(key for _, index in self._snapshots if index.pages
                                    for key in index.pages.watch_keys(history))
        candidates = [key for key, row in records.items() if _number(row.get("position")) and row.get("played") is not True]
        if not candidates:
            return
        candidates.sort(key=lambda key: (_number(records[key].get("updated")), key), reverse=True)
        for offset in range(0, len(candidates), limit):
            batch = tuple(candidates[offset:offset + limit])
            for folder, snapshot in self._resolve_pages(self._snapshots, batch):
                for key in batch:
                    if key in snapshot.paths:
                        self._include(folder, snapshot, key)
            matched = sum(1 for key in candidates[:offset + len(batch)]
                          if (item := self.items.get(key)) is not None and not _is_music_item(item))
            if matched >= limit:
                break
        self._populate(records)

    def _load_indexed_resume(self, limit: int, history: WatchHistory) -> bool:
        """
        只读取成员有断点的非音乐条目。被撤权的作品、过期别名、已看作品和音乐条目不占用返回名额。
        """
        manifests = [index.pages for _, index in self._snapshots if index.pages]
        music_known = all(pages.music_indexed for pages in manifests)
        cursor = None
        records: dict[str, dict[str, Any]] = {}
        excluded: set[str] = set()
        batch_size = max(32, limit * 2)
        while True:
            page = history.recent(cursor, batch_size)
            if page is None:
                self._clear_loaded()
                return False
            if not page:
                break
            batch_records = self._resume_candidates(history, manifests, page, excluded)
            if not music_known and batch_records and not self._drop_music_candidates(batch_records, excluded):
                return False
            records.update(batch_records)
            cursor = page[-1]
            if len(page) < batch_size or self._resume_threshold(records, limit) > cursor[0]:
                break
        keys = sorted(records, key=lambda key: (_number(records[key].get("updated")), key), reverse=True)[:limit]
        missing = tuple(key for key in keys if key not in self.items)
        if missing and not self._hydrate_rows(missing, history=False):
            self._clear_loaded()
            return False
        self._populate(records)
        return True

    @staticmethod
    def _resume_candidates(history: WatchHistory, manifests: list[_CardPages],
                           page: list[tuple[int, str]],
                           excluded: set[str] | None = None) -> dict[str, dict[str, Any]]:
        """
        定点转换旧编号，再查当前编号及所有已授权旧别名，避免旧断点覆盖当前已看状态。
        """
        skipped = excluded or set()
        candidates = {
            target for _, key in page for pages in manifests
            if (target := pages.watch_target(key)) and target not in skipped
        }
        history.previous = {key: [old for pages in manifests for old in pages.previous(key)] for key in candidates}
        return {key: row for key, row in history.read_many(candidates).items()
                if _number(row.get("position")) and row.get("played") is not True}

    @staticmethod
    def _resume_threshold(records: dict[str, dict[str, Any]], limit: int) -> int:
        """
        没有足够条目时继续扫描。末位同时间的旧编号可能改变最终顺序。
        """
        if len(records) < limit:
            return -1
        return sorted((_number(row.get("updated")) for row in records.values()), reverse=True)[limit - 1]

    def _load(self, item_id: str | None, history: bool) -> None:
        """
        按当前登录账号装载完整授权视图，兼容未同步、分级筛选与合并版本的场景。
        """
        self._clear_loaded()
        snapshots = self._resolve_pages(self._snapshots, (item_id,) if item_id else None)
        member, administrator = self._member, self._administrator
        target = next((index.aliases[item_id] for _, index in snapshots
                       if item_id and index.aliases.get(item_id)), item_id)
        for folder, snapshot in snapshots:
            ratings = folder.allowed_ratings.get(member) if member is not None else None
            if ratings is not None and not administrator:
                self._ratings[folder.id] = ratings
                try:
                    snapshot = snapshot.restricted(folder, ratings, target)
                except OSError:
                    recover_local_scan(folder.id)
                    continue
            self._include(folder, snapshot, target)
            if target and target in snapshot.items:
                for child in snapshot.children(target):
                    self._include(folder, snapshot, child)
        if any(folder.merge_group for folder in self.folders):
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
                if not self._projection_only:
                    self.history.previous.setdefault(key, []).extend(previous)
            if key not in self.items:
                # 扫描与查重不填入成员进度，未合并的库共享只读卡片，避免常驻第三份全库对象。
                self.items[key] = snapshot.items[key] if self._readonly else snapshot.items[key].model_copy()
                self.locations[key] = folder
            self.updated[key] = max(snapshot.updated[key], self.updated.get(key, 0))
            if not self._projection_only:
                self._include_assets(folder, snapshot, key)
                if versions := snapshot.paths.get(key):
                    self.paths.setdefault(key, {}).update(versions)
                    self.sources.update(dict.fromkeys(versions, folder))

    def _include_assets(self, folder: files.LocalFolder, snapshot: _Index, key: str) -> None:
        """
        按可见分库顺序补齐图片并保留实际文件的授权来源。
        """
        for name, paths, sources, original in (
            ("poster", self.art, self.poster_folders, snapshot.art),
            ("backdrop", self.backdrop_art, self.backdrop_folders, snapshot.backdrop_art),
            ("thumb", self.thumb_art, self.thumb_folders, snapshot.thumb_art),
        ):
            if key in original and key not in paths:
                paths[key] = original[key]
                sources[key] = folder
                if not self._readonly:
                    setattr(self.items[key], name, getattr(snapshot.items[key], name))

    def _count_children(self) -> None:
        """
        同一剧集可跨目录补齐不同季，重复的不同版本不增加季集数量。
        """
        for item in self.items.values():
            if item.item_type in ("Series", "Season", "MusicAlbum"):
                item.child_count = 0
        for item in self.items.values():
            if item.parent_id and item.parent_id in self.items:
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
        if (not music_enabled() and _is_audio_path(path)) or not files.storage_contains(folder, path):
            return False
        if ratings is None:
            return folder.storage != "local" or files.contained(folder.root, path)
        allowed = {value.strip().casefold() for value in ratings if value.strip()}
        if folder.storage != "local":
            return files.verify_storage_rating(folder, path.with_suffix(".nfo"), allowed)
        return files.contained(folder.root, path) and files.rating_allowed(folder.root, path, allowed)

    def _populate(self, records: dict[str, dict[str, Any]] | None = None) -> None:
        """
        统计子项并按当前成员填充进度，无权访问的目录不会参与统计。

        :param records: 可复用本次筛选断点时读取的同一份成员记录
        """
        if records is None:
            records = self.history.read_many(item.item_id for item in self.items.values() if item.can_play)
        for item in self.items.values():
            if not item.can_play:
                continue
            data = records.get(item.item_id, {})
            item.played = data.get("played") is True
            item.resume_position_ms = _number(data.get("position"))
            item.duration_ms = _number(data.get("duration")) or item.duration_ms or None
            self.watched[item.item_id] = _number(data.get("updated"))
            if item.duration_ms and item.resume_position_ms:
                item.played_percentage = min(100, 100 * item.resume_position_ms / item.duration_ms)

        for item in self.items.values():
            if item.item_type in ("Series", "Season"):
                item.episode_count = item.unplayed_count = None
                item.played = None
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
        self.history.played_many((episode.item_id for episode in self.items.values()
                                  if episode.item_type == "Episode" and item_id in (episode.series_id, episode.season_id)),
                                 played)

    def filters(self, library_id: str | None) -> media.MediaServerFilterOptions:
        """
        从实际可见条目生成筛选项。

        :param library_id: 需要列出的目录
        :return: 该库可用的筛选及排序方式
        """
        if self._overviews:
            options = [value.filters for key, value in self._overviews.items() if not library_id or key == library_id]
        else:
            rows = [item for item in self.items.values() if not item.parent_id and
                    (not library_id or library_id in self.membership[item.item_id])]
            options = [_Overview.collect(rows).filters]
        return media.MediaServerFilterOptions(
            sort_options=["date_created", "premiere_date", "rating", "name"],
            item_types=sorted({kind for entry in options for kind in entry.item_types}),
            genres=sorted({genre for entry in options for genre in entry.genres}),
            years=sorted({year for entry in options for year in entry.years}, reverse=True))

    def require(self, item_id: str) -> media.MediaServerItemDetail:
        """
        找不到条目和无权访问均返回相同结果。

        :param item_id: 不含路径的条目标识
        :return: 已授权条目
        """
        if item_id not in self.items:
            item_id = self.aliases.get(item_id, item_id)
        if item_id not in self.items:
            raise MediaServerItemUnavailable("媒体条目不可用")
        return self.items[item_id]

    def detail(self, item_id: str) -> media.MediaServerItemDetail:
        """
        仅在详情或播放时按需探测真实轨道。

        :param item_id: 条目标识
        :return: 包含当前所有可用版本的详情
        """
        item = self.require(item_id)
        if self._readonly:
            item = item.model_copy()
        item_id = item.item_id
        item.media_sources = []
        for key, path in self.paths.get(item_id, {}).items():
            folder = self.source_folder(key)
            if folder.storage != "local":
                try:
                    directory = folder.remote
                    if directory is None:
                        continue
                    remote_item = directory.get(path)
                    if folder.convert and directory.kind == "smb" and item.item_type != "Audio":
                        original_source = files.smb_source(folder, remote_item, key)
                        original_source.duration_ms = original_source.duration_ms or item.duration_ms
                    else:
                        original_source = media.MediaServerMediaSource(
                            id=key, name=path.stem, container=path.suffix[1:].lower(), size=remote_item.size,
                            duration_ms=item.duration_ms,
                        )
                except OSError:
                    continue
            elif files.contained(folder.root, path):
                original_source = files.source(path, key)
                if item.item_type == "Episode":
                    files.apply_detected_chapters(path, original_source)
            else:
                continue
            if len(self.membership[item_id]) > 1:
                original_source.name = f"{folder.name} · {original_source.name or path.stem}"
            item.media_sources.append(original_source)
        if item.media_sources:
            item.duration_ms = item.media_sources[0].duration_ms or item.duration_ms
            item.chapters = item.media_sources[0].chapters
            self._attach_profiles(item_id, item)
        return item

    def _attach_profiles(self, item_id: str, item: media.MediaServerItemDetail) -> None:
        """
        为允许按需转换的视频原画追加 fMP4 直通、自适应及烧录档位，并回写原画关联标识。

        :param item_id: 当前条目标识
        :param item: 待补齐兼容版本的条目详情
        """
        if item.item_type == "Audio":
            return
        for original in list(item.media_sources):
            if not self.source_folder(original.id).convert:
                continue
            for profile in self._profiles(item_id, original):
                if profile.id.endswith("_fmp4"):
                    original.direct_stream_source_id = profile.id
                elif profile.id.endswith("_auto"):
                    original.compatible_source_id = profile.id
                profile.name = f"{profile.name} · {original.name}"
                item.media_sources.append(profile)

    def _profiles(self, item_id: str, original: media.MediaServerMediaSource) -> list[media.MediaServerMediaSource]:
        """
        烧录档只在服务端可转视频时提供。独立字幕在列出和读取时分别核对目录。

        :param item_id: 当前作品
        :param original: 对应的真实文件版本
        :return: 可用转换档位
        """
        profiles = files.compatible(original)
        if self.source_folder(original.id).storage != "local":
            # SMB 不扫描整片关键帧，也不在宿主机查找同名字幕。
            return [profile for profile in profiles if profile.id.endswith(("_auto", "_720"))]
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
                raise MediaServerItemUnavailable("媒体版本不可用")
            self.paths[item_id] = {key: path}
        for source in self.detail(item_id).media_sources:
            if version and version != source.id:
                continue
            path = self.paths[item_id][source.id.split("_", 1)[0]]
            folder = self.source_folder(source.id)
            if folder.storage != "local" or files.contained(folder.root, path):
                return path, source
        raise MediaServerItemUnavailable("媒体版本不可用")

    def libraries(self) -> list[media.MediaServerLibrary]:
        """
        返回库列表，避免暴露物理目录。

        :return: 各库顶层作品数量
        """
        result = []
        for folder in self.folders:
            summary = self._overviews.get(folder.id)
            if summary is None:
                rows = [item for item in self.items.values() if not item.parent_id
                        and folder.id in self.membership[item.item_id]]
                count = len(rows)
                posters = [item.poster for item in rows if item.poster][:4]
            else:
                count, posters = summary.item_count, summary.posters
            result.append(media.MediaServerLibrary(
                id=folder.id, item_id=folder.id, server=SERVER, server_type=_TYPE,
                name=folder.name, type="mixed", item_count=None if folder.id in self._index_states else count,
                index_state=self._index_states.get(folder.id),
                image=files.library_cover_url(folder.cover_id), image_list=posters,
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
            rows.sort(key=lambda item: (item.season_number or item.disc_number or 0,
                                        item.episode_number or item.track_number or 0))
        else:
            sort_by = str(query.get("sort_by") or "date_created").strip().casefold()
            sort_order = str(query.get("sort_order") or ("asc" if sort_by == "name" else "desc")).strip().casefold()
            if sort_by == "random":
                random.shuffle(rows)
            else:
                rows.sort(key=lambda item: (item.title.casefold(), item.item_id))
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
            rows = [
                item for item in self.items.values()
                if item.resume_position_ms and not item.played and not _is_music_item(item)
            ]
            rows.sort(key=lambda item: self.watched.get(item.item_id, 0), reverse=True)
        else:
            page = self.browse_items(start_index=offset, limit=limit, sort_order="desc", **query)
            # 搜索带有筛选条件，只有最近入库的海报需要随列表返回简介。
            return [self.card(item, latest=not query) for item in page.items]
        return [self.card(item, landscape=True) for item in rows[offset:offset + limit]]

    def wallpapers(self, limit: int) -> list[str]:
        """
        从当前成员的可见顶层作品选取横图，缺少横图时使用海报。仅返回再次鉴权的相对地址。
        """
        if self._deferred:
            rows = self._compact_browse({}, images=True)
            if rows is not None:
                keys = tuple(row.key for row in rows[:limit])
                if self._hydrate_rows(keys, history=False):
                    return [url for key in keys if (url := self.items[key].backdrop or self.items[key].poster)]
            self._load(None, False)
        ordered = sorted((row for row in self.items.values() if not row.parent_id),
                         key=lambda row: self.updated[row.item_id], reverse=True)
        return [url for row in ordered if (url := row.backdrop or row.poster)][:limit]

    @staticmethod
    def card(item: media.MediaServerBrowseItem, *, landscape: bool = False,
             latest: bool = False) -> media.MediaServerPlayItem:
        """
        从当前成员可见的版本生成卡片，避免复用收藏时已失效的标题或链接。

        :param item: 已按成员授权筛选的条目
        :param landscape: 继续观看优先使用横图
        :param latest: 最近入库从本页元数据补齐展示年份和简介
        :return: 保留原副标题和观看状态的首页卡片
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
        year = item.year
        if latest and not year:
            # 部分 NFO 仅提供首映或首播日期，展示用年份不参与作品编号和版本合并。
            premiere = re.fullmatch(r"([1-9][0-9]{3})(?:-[0-9]{2}-[0-9]{2})?", item.premiere_date or "")
            year = premiere[1] if premiere else None
        return media.MediaServerPlayItem(
            server=SERVER, item_id=item.item_id, id=item.item_id, title=item.title, subtitle=subtitle,
            type=item.media_type, item_type=item.item_type, year=year, server_type=_TYPE,
            overview=item.overview if latest else None,
            played=item.played, percent=item.played_percentage, image=image,
            backdrop=item.backdrop or item.thumb,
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

    @staticmethod
    def _resolve_pages(selected: list[tuple[files.LocalFolder, _Index]],
                       keys: tuple[str, ...] | None) -> list[tuple[files.LocalFolder, _Index]]:
        """
        数据库选出编号后再读取对应卡片，分级或非分页查询沿用原来的完整视图。

        :param selected: 本人可见分库及本次请求取得的指纹
        :param keys: 数据库本页实际返回的条目，空值表示完整视图
        :return: 仅限已选分库的可用快照
        """
        result = []
        for folder, index in selected:
            if index.deferred:
                reader = index.deferred
                if managed_local_scan():
                    snapshot, _ = reader.current(keys)
                    index = snapshot or _Index({})
                else:
                    index = reader.published(keys) or reader.read(int(time.monotonic() // 60), keys=keys)
            result.append((folder, index))
        return result

    @staticmethod
    def _detail_page(selected: list[tuple[files.LocalFolder, _Index]], details: list[tuple[str, bytes]],
                     episodes: LocalPageEpisodes) -> list[tuple[files.LocalFolder, _Index]]:
        """
        只还原本页作品和对应的季集、旧编号，不解码其他作品所在的卡片块。

        :param selected: 已授权且未按分级过滤的普通分库
        :param details: 同代的顶层卡片和本页关联子项
        :param episodes: 仅展示作品列表时按季提供的分集编号
        :return: 按授权分库顺序还原的页内快照
        :raises ValueError: 季集不完整或卡片内容无效，需回到分块恢复
        """
        grouped: dict[str, list[_CardRow]] = defaultdict(list)
        for library, data in details:
            grouped[library].append(_CARD_DETAIL.validate_json(data))
        resolved = []
        remaining = set(episodes)
        for folder, previous in selected:
            group = _Cards(folder, {})
            pages = previous.pages or _CardPages(folder, previous, 0)
            pages._restore_rows(group, grouped[folder.id])
            # 关系表保存合并后的父项统计。先清空再由实际子项重算，以识别读到半页或缺失季集。
            counts = {key: item.child_count for key, item in group.items.items()
                      if item.item_type in ("Series", "Season")}
            for key in counts:
                group.items[key].child_count = None
            snapshot = _Index({folder.root: group}, pages=pages)
            if episodes:
                known = pages._lookup if previous.pages else previous.items
                for season in snapshot.items.values():
                    if season.item_type != "Season":
                        continue
                    series = season.parent_id or ""
                    link = (folder.id, series, season.item_id)
                    if snapshot.items[series].item_type != "Series" or season.series_id != series:
                        raise ValueError("媒体页季所属作品不匹配")
                    if any(key not in known for key in episodes[link]):
                        raise ValueError("分集不属于当前授权分库")
                    remaining.remove(link)
                    season.child_count = len(episodes[link])
            if any(not count or snapshot.items[key].child_count != count for key, count in counts.items()):
                raise ValueError("媒体页季集不完整")
            snapshot.fingerprint = previous.fingerprint
            resolved.append((folder, snapshot))
        if remaining:
            raise ValueError("媒体页含未匹配的分集")
        return resolved

    def _indexed_page(self, offset: int, limit: int, query: dict[str, Any], *,
                      cards_only: bool) -> media.MediaServerBrowsePage | None:
        """
        目录指纹或成员分级不允许复用数据库时交给普通视图。电影和整剧可直接还原同代卡片，
        观看记录仍使用本次授权快照。

        :param offset: 顶层作品起始位置
        :param limit: 单页最多展示的作品数
        :param query: 当前请求的筛选及排序条件
        :param cards_only: 返回列表后不再使用当前视图定位播放资源
        :return: 同代目录的分页结果，无法复用时返回空值
        """
        details: list[tuple[str, bytes]] = []
        episodes: LocalPageEpisodes = {}
        indexed, selected = self._indexed_query(offset, limit, query, receive=details.extend,
                                                receive_episodes=episodes.update if cards_only else None)
        if indexed is None or self._page_reader is None:
            return None
        page = self._page_reader(indexed)
        if page is None:
            return None
        keys, total = page
        if indexed.merged:
            loaded = self._hydrate_rows(tuple(keys), history=self._browse_history)
        else:
            loaded = self._load_indexed_page(keys, selected, details, episodes)
        return self._ordered_page(keys, total, offset, limit) if loaded else None

    def _indexed_query(self, offset: int, limit: int, query: dict[str, Any], *,
                       receive: Callable[[list[tuple[str, bytes]]], None] | None = None,
                       receive_episodes: Callable[[LocalPageEpisodes], None] | None = None,
                       receive_names: Callable[[list[MediaServerBrowseName]], None] | None = None,
                       ) -> tuple[LocalPageQuery | None, list[tuple[files.LocalFolder, _Index]]]:
        """
        名称索引与卡片使用相同的分库、回执和筛选。需要实时复核的分级库仍使用成员视图。

        :param offset: 首项位置
        :param limit: 本次最多获取的作品数
        :param query: 成员指定的筛选和排序条件
        :param receive: 按需接收同代详情
        :param receive_episodes: 一次性列表可单独接收分集编号
        :param receive_names: 名称跳转查询的结果接收函数
        :return: 可用的分页请求及对应的授权分库快照
        """
        sort = str(query.get("sort_by") or "date_created").strip().casefold()
        if (query.get("parent_id") or query.get("genre") or sort == "random"
                or query.get("played_filter") in ("played", "unplayed")):
            return None, []
        library_id = query.get("library_id")
        merged = any(folder.merge_group for folder, _ in self._snapshots)
        selected = [(f, index) for f, index in self._snapshots if merged or not library_id or library_id == f.id]
        if not selected or any(not index.fingerprint or (not self._administrator and self._member in f.allowed_ratings)
                               for f, index in selected):
            return None, []
        kinds = _normalize_item_types(query.get("item_type"))
        if kinds - {"movie", "series"}:
            return None, []
        order = str(query.get("sort_order") or ("asc" if sort == "name" else "desc")).strip().casefold()
        return LocalPageQuery(
            {f.id: index.fingerprint for f, index in selected},
            {MediaType.MOVIE.value if k == "movie" else MediaType.TV.value for k in kinds},
            str(query.get("keyword") or "").strip().casefold(), str(query["year"]) if query.get("year") else None,
            sort, order == "desc", offset, limit, receive,
            merged=merged, member_library=library_id if merged else None,
            receive_names=receive_names, include_music=bool(receive_names) and music_enabled(),
            include_series=True, receive_episodes=receive_episodes,
        ), selected

    def _load_indexed_page(self, keys: list[str], selected: list[tuple[files.LocalFolder, _Index]],
                           details: list[tuple[str, bytes]], episodes: LocalPageEpisodes) -> bool:
        """
        还原普通分库的同代卡片。电影和整剧优先使用数据库内的详情，其他页只读取对应的分块。

        :param keys: 按数据库排序的本页作品编号
        :param selected: 参与本次查询的授权快照
        :param details: 作品及所需的季集详情
        :param episodes: 可选的分集编号，回退到分块后丢弃
        :return: 是否取得与请求代号一致的完整一页
        """
        if details:
            try:
                resolved = self._detail_page(selected, details, episodes)
            except (ValueError, KeyError, TypeError):
                # 单条详情无法解码时仍可用已核验的同代分块，保留原有成员和分级约束。
                episodes = {}
                resolved = self._resolve_pages(selected, tuple(keys))
        else:
            resolved = self._resolve_pages(selected, tuple(keys))
        if any(old.fingerprint != current.fingerprint for (_, old), (_, current) in zip(selected, resolved)):
            return False
        owners = {key: (folder, index) for folder, index in resolved for key in keys if key in index.items}
        if len(owners) != len(keys) or any(index.items[key].parent_id for key, (_, index) in owners.items()):
            return False
        for key in keys:
            folder, index = owners[key]
            self._include(folder, index, key)
            for child in index.children(key):
                self._include(folder, index, child)
        if self._browse_history and episodes:
            self._populate_cards(episodes, owners)
        elif self._browse_history:
            self._populate()
        return True

    def _populate_cards(self, episodes: LocalPageEpisodes, owners: dict[str, tuple[files.LocalFolder, _Index]]) -> None:
        """
        在一次成员历史读取中同时计算电影进度和整剧未看数，不还原分集路径或保存跨请求状态。

        :param episodes: 与当页分库、整剧和季核对过的分集编号
        :param owners: 本次授权的顶层作品及同代索引
        """
        keys = [item.item_id for item in self.items.values() if item.can_play]
        for (_, series, _), ids in episodes.items():
            keys.extend(ids)
            pages = owners[series][1].pages
            if pages and pages.aliases:
                for key in ids:
                    if previous := pages.previous(key):
                        self.history.previous[key] = previous.copy()
        records = self.history.read_many(keys)
        self._populate(records)
        for (_, series, _), ids in episodes.items():
            item = self.items[series]
            unseen = sum(records.get(key, {}).get("played") is not True for key in ids)
            item.episode_count = (item.episode_count or 0) + len(ids)
            item.unplayed_count = (item.unplayed_count or 0) + unseen
            item.played = item.unplayed_count == 0

    def _ordered_page(self, keys: list[str], total: int, offset: int, limit: int) -> media.MediaServerBrowsePage:
        """
        保留索引排序，为本次已验证的卡片生成统一分页响应。
        """
        end = min(total, offset + limit)
        return media.MediaServerBrowsePage(items=[self.items[key] for key in keys], total_count=total,
                                           start_index=offset, limit=limit, has_more=end < total, next_start_index=end)

    def _selected_rows(self, library_id: str | None) -> list[tuple[files.LocalFolder, _CardPages, _CatalogRows]] | None:
        """
        只使用当前授权的分库，分级查询需从允许的版本重建展示字段。
        """
        if any(not self._administrator and self._member in folder.allowed_ratings for folder, _ in self._snapshots):
            return None
        if library_id and not any(folder.id == library_id for folder in self.folders):
            return []
        result = []
        for folder, index in self._snapshots:
            if not index.pages or (rows := index.pages.summary()) is None:
                return None
            result.append((folder, index.pages, rows))
        return result

    def _compact_browse(self, query: dict[str, Any], *, images: bool = False) -> list[_CatalogRow] | None:
        """
        使用同代目录汇总做作品级排序和过滤，先筛出编号再还原卡片。

        :param query: 当前成员的浏览条件
        :param images: 只处理存在海报或横图的记录
        :return: 排序后的匹配条目；没有足够信息时回退完整授权视图
        """
        if query.get("parent_id"):
            return None
        library_id = query.get("library_id")
        selected = self._selected_rows(library_id)
        if selected is None:
            return None
        kinds = _normalize_item_types(query.get("item_type"))
        keyword = str(query.get("keyword") or "").strip().casefold()
        year, genre = query.get("year"), query.get("genre")
        primary: dict[str, _CatalogRow] = {}
        membership: set[str] = set()
        for folder, _, rows in selected:
            for key in rows.top:
                row = rows.rows[key]
                if key not in primary:
                    primary[key] = row
                elif (first := primary[key]).updated < row.updated or (row.artwork and not first.artwork):
                    primary[key] = first._replace(updated=max(first.updated, row.updated),
                                                  artwork=first.artwork or row.artwork)
                if not library_id or folder.id == library_id:
                    membership.add(key)
        matches = [row for key, row in primary.items() if key in membership
                   and (not kinds or row.kind.casefold() in kinds)
                   and (not year or str(row.year) == str(year)) and (not genre or genre in row.genres)
                   and (not keyword or keyword in row.title.casefold() or keyword in (row.original or "").casefold())
                   and (not images or row.artwork)]
        played = query.get("played_filter")
        if self._browse_history and played in ("played", "unplayed"):
            watched = self._played_works(matches, selected)
            matches = [row for row in matches if (row.key in watched) == (played == "played")]
        elif played == "played":
            matches = []
        self._sort_rows(matches, query, images=images)
        return matches

    def _played_works(self, matches: list[_CatalogRow],
                      selected: list[tuple[files.LocalFolder, _CardPages, _CatalogRows]]) -> set[str]:
        """
        只查询候选电影和剧集的叶子编号，按去重后的实际分集数判断整剧是否已看。
        """
        leaves: dict[str, set[str]] = {row.key: {row.key} for row in matches if row.playable}
        series = {row.key for row in matches if row.kind == "Series"}
        history = WatchHistory(self.history.username)
        for _, pages, rows in selected:
            for key in series.intersection(rows.episodes):
                leaves.setdefault(key, set()).update(rows.episodes[key])
            for legacy, key in pages.aliases.items():
                if key in pages._lookup and legacy not in pages._lookup:
                    history.previous.setdefault(key, []).append(legacy)
        records = history.read_many(leaf for keys in leaves.values() for leaf in keys)
        return {key for key, keys in leaves.items() if all(records.get(leaf, {}).get("played") is True for leaf in keys)}

    @staticmethod
    def _sort_rows(rows: list[_CatalogRow], query: dict[str, Any], *, images: bool) -> None:
        """
        维持海报页的名称平局规则，以及壁纸原有的入库时间排序。
        """
        sort = str(query.get("sort_by") or "date_created").strip().casefold()
        order = str(query.get("sort_order") or ("asc" if sort == "name" else "desc")).strip().casefold()
        if images:
            rows.sort(key=lambda row: row.updated, reverse=True)
            return
        if sort == "random":
            random.shuffle(rows)
            return
        rows.sort(key=lambda row: (row.title.casefold(), row.key))
        if sort == "premiere_date":
            rows.sort(key=lambda row: str(row.premiere or row.year or ""))
        elif sort == "rating":
            rows.sort(key=lambda row: float(row.rating or 0.0))
        elif sort != "name":
            rows.sort(key=lambda row: row.updated)
        if order == "desc":
            rows.reverse()

    def _hydrate_rows(self, keys: tuple[str, ...], *, history: bool) -> bool:
        """
        查询结果按原分库顺序合并。若加载期间提交了新一代，调用方重新走原来的恢复路径。
        """
        if not keys:
            return True
        selected = self._resolve_pages(self._snapshots, keys)
        if any(old.fingerprint != current.fingerprint for (_, old), (_, current) in zip(self._snapshots, selected)):
            return False
        if set(keys) - {key for _, index in selected for key in keys if key in index.items}:
            return False
        for folder, snapshot in selected:
            for key in keys:
                self._include(folder, snapshot, key)
                for child in snapshot.children(key):
                    self._include(folder, snapshot, child)
        if any(folder.merge_group for folder, _ in selected):
            self._count_children()
        if history:
            self._populate()
        return True

    def _compact_page(self, offset: int, limit: int, query: dict[str, Any]) -> media.MediaServerBrowsePage | None:
        """
        将当前页的轻量记录还原成和普通浏览一致的响应。
        """
        rows = self._compact_browse(query)
        if rows is None:
            return None
        end = min(len(rows), offset + limit)
        keys = tuple(row.key for row in rows[offset:end])
        if not self._hydrate_rows(keys, history=self._browse_history):
            return None
        return media.MediaServerBrowsePage(items=[self.items[key] for key in keys], total_count=len(rows),
                                           start_index=offset, limit=limit, has_more=end < len(rows), next_start_index=end)

    def browse_items(self, *, start_index: int, limit: int, _cards_only: bool = False,
                     **query: Any) -> media.MediaServerBrowsePage:
        """
        使用媒体服务器统一的分页参数。

        :param start_index: 首个结果位置
        :param limit: 单页作品数上限
        :param _cards_only: 一次性列表响应可跳过分集详情，默认保留完整的播放视图
        :param query: 筛选和排序条件
        :return: 当前成员可见的作品页
        """
        if self._deferred:
            page = self._indexed_page(start_index, limit, query, cards_only=_cards_only)
            if page is None:
                page = self._compact_page(start_index, limit, query)
            if page is not None:
                return page
            self._load(query.get("parent_id") or None, self._browse_history)
        return self.browse(offset=start_index, limit=limit, **query)

    def browse_index(self, query: media.MediaServerBrowseIndexQuery, **_options: Any) -> media.MediaServerBrowseIndex:
        """
        以同一成员和筛选条件生成名称跳转位置，不能跨账号复用。
        """
        return build_media_server_browse_index([self.browse_index_names(query)], lambda _: {})

    def browse_index_names(self, query: media.MediaServerBrowseIndexQuery) -> list[MediaServerBrowseName]:
        """
        只从同代持久化目录提取每个首字母的位置，旧目录及实时授权筛选沿用逐名称结果。
        """
        if self._page_reader:
            names: list[MediaServerBrowseName] = []
            indexed, _ = self._indexed_query(0, 0, dict(query.model_dump(), sort_by="name"),
                                            receive_names=names.extend)
            if indexed is not None and self._page_reader(indexed) is not None:
                return names
        return self.browse_names(query)

    def browse_names(self, query: media.MediaServerBrowseIndexQuery) -> list[MediaServerBrowseName]:
        """
        名称索引与海报页采用相同的过滤和排序，位置从零开始。

        :param query: 成员请求中的分库、筛选条件与排序方向
        :return: 有权访问的作品及其列表位置
        """
        options = dict(query.model_dump(), sort_by="name")
        if self._deferred:
            if (compact := self._compact_browse(options)) is not None:
                return [MediaServerBrowseName(i, row.key, row.title, row.kind) for i, row in enumerate(compact)]
            self._load(None, self._browse_history)
        rows = self.browse(offset=0, limit=len(self.items), **options).items
        return [MediaServerBrowseName(i, row.item_id, row.title, row.item_type) for i, row in enumerate(rows)]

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
        rows = self.home(limit, keyword=keyword, item_type=kinds, **query) if kinds else []
        if len(rows) < limit and music_enabled() and MediaType.MUSIC.value in types:
            library_id = query.get("library_id")
            if self._deferred:
                selected = self._selected_rows(library_id)
                if selected is not None:
                    keys = self._search_music_rows(selected, keyword, library_id, limit - len(rows))
                    if self._hydrate_rows(keys, history=self._browse_history):
                        return [*rows, *(self.card(self.items[key]) for key in keys)]
                self._load(None, self._browse_history)
            rows.extend(self.card(row) for row in self.items.values()
                        if row.media_type == MediaType.MUSIC.value and (not library_id or library_id in self.membership[row.item_id])
                        and keyword.casefold() in " ".join([row.title, row.artist or "", row.album or ""]).casefold())
        return rows[:limit]


    @staticmethod
    def _search_music_rows(selected: list[tuple[files.LocalFolder, _CardPages, _CatalogRows]], keyword: str,
                           library_id: str | None, limit: int) -> tuple[str, ...]:
        """
        依原分库顺序匹配音乐名称、艺人或专辑，保留合并后的首个显示字段和成员分库过滤。
        """
        keys = {key for folder, _, rows in selected if not library_id or folder.id == library_id
                for key in rows.music_keys}
        found = []
        needle = keyword.casefold()
        for _, _, rows in selected:
            for key in rows.music_keys:
                if key not in keys:
                    continue
                keys.remove(key)
                row = rows.rows[key]
                if needle in " ".join((row.title, row.artist or "", row.album or "")).casefold():
                    found.append(key)
                    if len(found) == limit:
                        return tuple(found)
        return tuple(found)

class LocalCatalog:
    """
    按作用域共享一次季集映射和顶层作品索引，避免同步每部剧时再次遍历所有文件。
    """

    def __init__(self, scope: MediaLibraryScope, *, stage: _StageRows | None = None):
        """
        发现服务只读取目录配置。后台配置损坏时保留失败语义，成员配置损坏则不暴露内容。

        :param scope: 当前请求或扫描的授权作用域
        :param stage: 独立扫描进程使用的逐行写入器
        """
        self._stage = stage
        self.scope = scope
        self._view: Optional[LocalLibrary] = None
        self._progress: _ScanProgress | None = None
        self.configured = False
        self.clear_empty = False
        # 扫描副本不能替代正在服务旧读者的目录树，两者须同时存活至事务发布完成。
        self._published: dict[str, tuple[_LibraryIndex, files.FolderTree]] = {}
        self._scans: dict[str, files.FolderTree] = {}
        self._ready: list[files.LocalFolder] | None = None
        self.reused = 0
        self.episodes: dict[str, dict[int, dict[int, str]]] = defaultdict(dict)
        self.versions: dict[str, list[str]] = defaultdict(list)
        self.titles: dict[str, list[str]] = defaultdict(list)
        self.identities: dict[tuple[str, str], list[str]] = defaultdict(list)
        try:
            if scope.background:
                settings = files.library_settings({})
                self.revision = settings.revision
                self.configured = settings.active
                self.folders = settings.folders if settings.active else []
                # 唯一清理路径是管理员明确移除全部目录后执行的全量同步，禁用现有库不能触发清库。
                self.clear_empty = bool(scope.refresh and not scope.library_id and not settings.folders
                                        and files.settings_file_exists())
                if self.folders and scope.library_id:
                    target = next((f for f in self.folders if f.id == scope.library_id), None)
                    if not target:
                        raise ValueError("指定媒体库不存在")
                    self.folders = [f for f in self.folders if f.id == target.id or
                                    (target.merge_group and f.merge_group == target.merge_group)]
            elif scope.member:
                self.configured, self.folders = files.member_folders(scope.member.sub, scope.member.super_user is True)
            else:
                self.folders = []
        except (OSError, ValueError, RuntimeError) as exc:
            raise MediaServerQueryError("本地媒体库配置读取失败") from exc

    def _refresh_folder(self, folder: files.LocalFolder, scan: files.FolderTree, number: int) -> bool:
        """
        校准一个目录。增量事件未涉及的同组目录留到读取视图时复用，并在提交前一起核对。

        :param folder: 当前分库配置
        :param scan: 绑定到该目录和存储实例的扫描器
        :param number: 本次扫描中从零开始的目录序号
        :return: 是否可以继续读取本库的卡片
        """
        dirty = changed_storage_paths(self.scope.changed_paths, folder.storage)
        repairing = bool(self.scope.changed_paths and scan.interrupted)
        if repairing:
            dirty = frozenset()
        elif self.scope.changed_paths and not any(path.is_relative_to(folder.root) for path in dirty):
            return True

        def enumerated(count: int, fraction: float) -> None:
            """
            把本库实际检查数量和动态估算比例交给本次任务。
            """
            if self._progress:
                self._progress.directories(number, count, fraction)

        enumerated(0, 0)
        if self.scope.recheck_metadata and self.scope.library_id in (None, folder.id):
            scan.invalidate()
        scan.refresh(calibrate=not dirty and not (self.scope.incremental or repairing),
                     changed_paths=dirty, progress=enumerated)
        return scan.confirmed()

    def _prepare_folders(self) -> list[files.LocalFolder]:
        """
        逐库核对授权根目录。存储不可用或枚举不完整时跳过本库，不让构建视图再次访问失败的存储。
        """
        ready = []
        for number, folder in enumerate(self.folders):
            try:
                if not folder.valid_root():
                    continue
                scan = files.folder_tree(folder)
                index = _folder_index(folder)
                self._published[folder.id] = index, scan
                if self.scope.refresh:
                    scan = index.stage(scan)
                    if not self._refresh_folder(folder, scan, number):
                        continue
                self._scans[folder.id] = scan
                ready.append(folder)
            except OSError as exc:
                # 远端错误文本可能包含完整路径或临时签名地址，仅记录可定位分库的标识和错误类型。
                logger.warning("本地媒体库分库 %s（%s）读取失败，跳过索引并保留旧记录（%s）",
                               folder.id, folder.storage_type or "local", type(exc).__name__)
                continue
        return ready

    @property
    def view(self) -> LocalLibrary:
        """
        从不含历史的视图建立本次操作的索引。离开原授权作用域后拒绝继续使用。
        """
        if current_library_scope() is not self.scope:
            raise MediaServerQueryError("本地媒体库授权已失效")
        if self._view is None:
            folders = self._prepare_refresh() if self.scope.refresh else self._prepare_folders()
            view = LocalLibrary(self.scope.member, history=False, _job_progress=self._progress,
                                _job_folders=folders if self.scope.background else None,
                                _candidates=self._scans if self.scope.refresh else None)
            self._build(view)
            self._view = view
        return self._view

    def _prepare_refresh(self) -> list[files.LocalFolder]:
        """
        每次后台操作只校准一次目录，即使之后需要回退到完整作品投影。
        """
        if self._ready is None:
            if self.scope.progress:
                self._progress = _ScanProgress(self.folders, self.scope.progress)
            self._ready = self._prepare_folders()
        return self._ready

    def unchanged_revisions(self) -> dict[str, str]:
        """
        先确认所有已配置目录的同代回执，再决定是否需要装载作品。未完成的分库要求沿用正常发布。
        """
        self.require_current_configuration()
        if len(self._prepare_refresh()) != len(self.folders):
            return {}
        self.require_current_configuration()
        return {key: revision for key, scan in self._scans.items() if scan.confirmed()
                and (revision := self._published[key][0].unchanged_revision(scan))}

    def confirm_unchanged(self, unchanged: dict[str, str], *, publish: bool = True) -> None:
        """
        数据库已确认相同指纹后结束校准，禁止将中途失效的目录重新标记为有效。

        :param unchanged: 目录代号、关系索引和兼容投影均相符的分库及指纹
        :param publish: 独立扫描进程只准备候选，回执由主进程复核后发布
        """
        self.require_current_configuration()
        if not all(scan.confirmed() for scan in self._scans.values()):
            raise MediaServerQueryError("本地媒体库在结束校准前发生变化")
        for key in unchanged:
            scan = self._scans[key]
            if is_local_scan_stopped():
                raise LocalScanStopped()
            index, tree = self._published[key]
            if publish:
                index.confirm_unchanged(tree, scan)
        # 仅缩小本轮候选视图。保留原分库列表供提交前复核和计算离线库数。
        self.reused = len(unchanged)
        self._ready = [folder for folder in self.folders if folder.id not in unchanged]

    def affected_libraries(self, paths: set[LibraryChangePath]) -> list[str]:
        """
        使用已配置的根目录定位事件所属分库。同组合并库只需发起一次同步。
        """
        groups: dict[tuple[str, str], str] = {}
        for folder in self.folders:
            if any(path.is_relative_to(folder.root) for path in changed_storage_paths(paths, folder.storage)):
                key = ("group", folder.merge_group) if folder.merge_group else ("library", folder.id)
                groups.setdefault(key, folder.id)
        return list(groups.values())

    def can_update_projection(self) -> bool:
        """
        文件事件或定时校准只剩一个普通分库时，按作品更新兼容投影。合并组与手动校验仍核对完整投影。
        """
        return (bool(self.scope.changed_paths or self.scope.incremental) and not self.scope.recheck_metadata
                and self._ready is not None and len(self._ready) == 1 and not self._ready[0].merge_group)

    def _confirmed_folders(self) -> set[str]:
        """
        仅返回已取得卡片指纹且存储身份仍然匹配的分库。
        """
        revisions = self.view.revisions
        return {key for key, scan in self._scans.items() if key in revisions and scan.confirmed()}

    def confirmed_revisions(self) -> dict[str, str]:
        """
        写入前复核配置及每个目录。合并组共用作品和季集，任一库不可用时整组保留旧索引。

        :return: 可以一起发布的分库及其目录指纹
        :raises MediaServerQueryError: 同步期间配置或授权作用域已变化
        """
        self.require_current_configuration()
        revisions = self.view.revisions
        ready = self._confirmed_folders()
        incomplete = {f.merge_group for f in self.folders if f.merge_group and f.id not in ready}
        return {f.id: revisions[f.id] for f in self.folders if f.id in ready and f.merge_group not in incomplete}

    def require_current_configuration(self) -> None:
        """
        发布索引或标记校准完成前核对当前后台作用域与配置版本。
        """
        if (self.scope is not current_library_scope() or not self.scope.background
                or files.library_settings({}).revision != self.revision):
            raise MediaServerQueryError("本地媒体库配置已变化，请重试")

    def prepare_batches(self, revisions: dict[str, str], committed: dict[str, str] | None = None) -> list[LocalIndexBatch]:
        """
        对待发布的分库逐一冻结关系数据。丢失候选目录时放弃整个事务，保留上一代。

        :param revisions: 已确认的候选分库指纹
        :param committed: 已核对的旧库回执。缺回执时保持全量准备
        :return: 等待原子发布的分库批次
        """
        bases = committed or {}
        batches = []
        snapshots = self.view._snapshots
        for position, (folder, snapshot) in enumerate(snapshots):
            if revisions.get(folder.id) != snapshot.fingerprint:
                continue
            candidate = self._scans[folder.id]
            if snapshot.items and not snapshot.groups:
                raise MediaServerQueryError("本地媒体库候选卡片不完整")
            pages = snapshot.pages or _CardPages(folder, snapshot, 0)
            batches.append(pages.relations(snapshot, candidate, bases.get(folder.id), self._stage))
            snapshots[position] = folder, snapshot.publication_receipt()
        return batches

    def scan_receipts(self, revisions: dict[str, str], reused: dict[str, str]) -> dict[str, Any]:
        """
        扫描进程冻结备用槽回执。只让目录摘要和槽号跨进程，不传卡片、作品定位表或扫描对象。
        """
        snapshots = {folder.id: row for folder, row in self._view._snapshots} if self._view else {}
        result = {}
        for key in revisions.keys() | reused.keys():
            directories = self._scans[key].checkpoint()
            if not directories:
                raise OSError("本地媒体库目录清单未能落盘")
            receipt = None
            if key in revisions:
                pages = snapshots[key].pages
                index = self._published[key][0]
                if not pages or not (receipt := index._checkpoint.prepare(pages.slot, pages.manifest(directories))):
                    raise OSError("本地媒体库卡片清单未能落盘")
            result[key] = dict(directories=directories, receipt=receipt)
        return result

    def begin_scan(self) -> None:
        """
        持有本轮可用库的发布对象，暂停严格查重。离线实例由扫描端按原有规则跳过。
        """
        for folder in self.folders:
            try:
                tree = files.folder_tree(folder)
            except OSError:
                continue
            tree.suspend_confirmation()
            self._published[folder.id] = _folder_index(folder), tree

    def verify_scan(self, receipts: dict[str, Any]) -> None:
        """
        提交前由主进程独立检查配置及各分库根目录。复核异常时整批候选作废。
        """
        self.require_current_configuration()
        for folder in self.folders:
            if folder.id in receipts:
                if folder.id not in self._published:
                    raise MediaServerQueryError("本地媒体库存储实例已变化")
                self._scans[folder.id] = files.verified_tree(folder, receipts[folder.id]["directories"])
        if self._scans.keys() != receipts.keys():
            raise MediaServerQueryError("扫描结果超出本地媒体库范围")

    def publish_scan(self, receipts: dict[str, Any]) -> None:
        """
        事务已完成，逐库切换已确认的清单，未列入本次回执的分库继续使用旧快照。
        """
        for key, data in receipts.items():
            self._published[key][0].adopt(self._scans[key], data["receipt"])

    def publish(self, revisions: dict[str, str]) -> None:
        """
        仅在事务成功后替换已确认的分库。其余分库继续使用之前的完整结果。
        """
        for folder, snapshot in self.view._snapshots:
            if revisions.get(folder.id) == snapshot.fingerprint:
                self._published[folder.id][0].commit(self._scans[folder.id], snapshot)

    def _build(self, view: LocalLibrary) -> None:
        """
        只按整剧身份查重，单集的来源编号不参与整剧匹配。
        """
        if view._projection_only:
            for _, snapshot in view._snapshots:
                self._record_projection(snapshot.items, snapshot.paths)
            return
        self._record_projection(view.items, view.paths)
        for key, row in view.items.items():
            if not row.parent_id:
                self.titles[(row.title or "").strip().casefold()].append(key)
                if row.media_source and row.media_id:
                    self.identities[str(row.media_source), row.media_id].append(key)

    def _record_projection(self, items: dict[str, MediaServerItemDetail], paths: dict[str, dict[str, Path]]) -> None:
        """
        兼容作品投影只需要实际版本编号和季集映射，不复制单集卡片、访问路径或图片来源。
        """
        for key, row in items.items():
            if versions := paths.get(key):
                self.versions[row.series_id or row.parent_id or key].extend(versions)
            if row.parent_id and row.series_id and row.episode_number is not None and row.season_number is not None:
                self.episodes[row.series_id].setdefault(row.season_number, {})[row.episode_number] = key

    def item(self, key: str, library_id: Optional[str] = None) -> Optional[MediaServerItem]:
        """
        根据当前可见条目生成脱离文件系统的同步对象，旧编号仅通过授权后的别名解析。
        """
        view = self.view
        key = view.aliases.get(key, key)
        row = view.items.get(key)
        if not row or (library_id and library_id not in view.membership[key]):
            return None
        note: dict[str, JsonData] | None = None
        if self.scope.background and not row.parent_id:
            note = {
                "local_index": 1, "libraries": [*sorted(view.membership[key])], "modified": view.updated[key],
                "versions": [*sorted(self.versions[key])], "title": row.title.casefold(),
                "original": (row.original_title or "").casefold(), "premiere": row.premiere_date or str(row.year or ""),
                "rating": row.rating or 0.0, "genres": [*row.genres],
                "root": files.identity(view.locations[key].root_key(), view.locations[key].merge_group),
            }
        if row.media_type == MediaType.MUSIC.value:
            note = dict(note or {}, artist=row.artist, album=row.album, song_count=row.child_count)
        return MediaServerItem(server=SERVER, server_type="local", library=library_id or view.locations[key].id, note=note,
                               item_id=key, title=row.title, original_title=row.original_title, year=row.year,
                               item_type=row.item_type, media_source=row.media_source, media_id=row.media_id,
                               seasoninfo={season: sorted(ids) for season, ids in self.episodes.get(key, {}).items()})

    def items(self, library_id: str, offset: int, limit: Optional[int]) -> Iterator[MediaServerItem]:
        """
        按稳定的库编号过滤顶层作品，合并版本不重复计数。
        """
        view = self.view
        keys = [key for key, row in view.items.items() if not row.parent_id and library_id in view.membership[key]]
        for key in keys[offset:None if limit is None or limit < 0 else offset + limit]:
            if item := self.item(key, library_id):
                yield item

    def projection_items(self, library_id: str, works: frozenset[str]) -> Iterator[MediaServerItem]:
        """
        仅为后台局部提交生成仍存在的顶层作品。已删除作品由数据库根据批次范围清理。

        :param library_id: 单个已确认的非合并分库
        :param works: 由变化目录和旧版本定位的受影响作品
        :return: 可写入兼容投影的当前条目
        """
        self.require_current_configuration()
        if not self.can_update_projection():
            raise MediaServerQueryError("此本地分库不能局部写入兼容投影")
        view = self.view
        for key in sorted(works):
            current = view.items.get(key)
            if current and not current.parent_id and (item := self.item(key, library_id)) and item.item_id == key:
                yield item

    def _query_rows(self) -> list[tuple[files.LocalFolder, _CardPages, _CatalogRows]] | None:
        """
        获取当前授权的分库汇总，无索引或受限分库交给原有授权和恢复路径。
        """
        if current_library_scope() is not self.scope:
            raise MediaServerQueryError("本地媒体库授权已失效")
        if self.scope.refresh or self._view is not None:
            return None
        member = self.scope.member
        if member and not member.super_user and any(member.sub in folder.allowed_ratings for folder in self.folders):
            return None
        folders = self._prepare_folders()
        managed = managed_local_scan()
        generation = int(time.monotonic() // 60)
        result = []
        for folder in folders:
            index, _ = self._published[folder.id]
            try:
                snapshot = index.current(())[0] if managed else index.read(generation, keys=())
            except OSError:
                continue
            if snapshot is not None:
                if not snapshot.pages:
                    return None
                if (rows := snapshot.pages.summary()) is None:
                    return None
                result.append((folder, snapshot.pages, rows))
        return result

    def statistic(self) -> Statistic:
        """
        按当前可见的逻辑条目统计，避免根据版本数或授权人数推断受限内容。
        """
        if (selected := self._query_rows()) is not None:
            items = {key: row.kind for _, _, entries in selected for key, row in entries.rows.items()}
            counts = Counter(items.values())
        else:
            counts = Counter(row.item_type for row in self.view.items.values())
        return Statistic(movie_count=counts["Movie"], tv_count=counts["Series"], episode_count=counts["Episode"],
                         music_count=counts["Audio"])

    def _compact_results(self, target: MediaInfo | MusicInfo, strict: bool) -> tuple[bool, ExistMediaInfo | None]:
        """
        从已授权汇总查重。严格查重需重新验证存储根；有离线分库时只允许返回已确认的电影。

        :return: 是否已由汇总处理，以及该媒体的存在结果
        """
        if (snapshots := self._query_rows()) is None:
            return False, None
        selected = [(folder, rows) for folder, _, rows in snapshots]
        incomplete = strict and len(selected) != len(self.folders)
        if strict:
            ready = {folder.id for folder, pages, _ in snapshots
                     if self._published[folder.id][0].confirmed_pages(pages)}
            incomplete = incomplete or len(ready) != len(selected)
        else:
            ready = set()
        if isinstance(target, MusicInfo):
            if incomplete:
                raise MediaServerQueryDeferred("部分媒体库暂不可用，暂缓判断缺失")
            return True, self._compact_music(target, selected)
        if target.type not in (MediaType.TV, MediaType.MOVIE):
            return True, None
        matches = self._compact_matches(target, selected)
        if incomplete:
            if target.type == MediaType.MOVIE:
                for key in matches:
                    if any(folder.id in ready and key in rows.rows for folder, rows in selected):
                        return True, ExistMediaInfo(type=target.type, server=SERVER, server_type="local", itemid=key)
            raise MediaServerQueryDeferred("部分媒体库暂不可用，暂缓判断缺失")
        return True, self._compact_hit(target, selected, matches)

    def _indexed_existence(self, target: MediaInfo) -> tuple[bool, ExistMediaInfo | None]:
        """
        从已校准的持久化索引读取命中的作品和分集。仅处理普通分库，保留多作品与离线回退。
        """
        if (not self.scope.background or self.scope.refresh or self._view is not None
                or not managed_local_scan() or any(folder.merge_group for folder in self.folders)):
            return False, None
        marked = self._confirmed_index_pages()
        if not marked:
            return False, None
        ids = {str(target.media_id)} if target.media_source and target.media_id else set()
        title = (target.title or "").strip().casefold()
        if not ids and not title:
            return False, None
        revisions = {folder.id: pages.fingerprint for folder, pages in marked}
        rows = committed_local_candidates(LocalCandidateQuery(revisions, ids, {title}, include_episodes=True))
        if rows is None:
            return False, None
        try:
            selected = [(folder, _CatalogRows(_CatalogRow.from_card(card, updated)
                         for card, updated, *_ in (from_json(data, cache_strings=False)
                                                  for data in rows.get(folder.id, ()))))
                        for folder, _ in marked]
        except (KeyError, TypeError, ValueError):
            return False, None
        if any(not self._published[folder.id][0].confirmed_pages(pages) for folder, pages in marked):
            raise MediaServerQueryDeferred("媒体库索引正在更新，暂缓判断缺失")
        matches = self._compact_matches(target, selected)
        # 多条候选沿用旧视图的目录顺序选择兼容条目编号。
        return (False, None) if len(matches) > 1 else (True, self._compact_hit(target, selected, matches))

    def _confirmed_index_pages(self) -> list[tuple[files.LocalFolder, _CardPages]]:
        """
        只核对分库回执和存储身份。缺少任何可确认分库时让既有查重处理不完整来源。
        """
        folders = self._prepare_folders()
        if len(folders) != len(self.folders):
            return []
        marked = []
        for folder in folders:
            index, tree = self._published[folder.id]
            index.restore(tree)
            pages = index._pages
            if pages is None or not index.confirmed_pages(pages):
                return []
            marked.append((folder, pages))
        return marked

    @staticmethod
    def _compact_hit(target: MediaInfo, selected: list[tuple[files.LocalFolder, _CatalogRows]],
                     matches: list[str]) -> ExistMediaInfo | None:
        """
        按确认匹配的作品合并实际分集。使用首个匹配条目的编号作为兼容定位。
        """
        if not matches:
            return None
        seasons: dict[int, set[int]] = defaultdict(set)
        for _, rows in selected:
            for key in matches:
                for child in rows.episodes.get(key, ()):
                    episode = rows.rows[child]
                    if episode.season is not None and episode.episode is not None:
                        seasons[episode.season].add(episode.episode)
        return ExistMediaInfo(type=target.type, server=SERVER, server_type="local", itemid=matches[0],
                              seasons={season: sorted(numbers) for season, numbers in seasons.items()})

    @staticmethod
    def _compact_matches(target: MediaInfo, selected: list[tuple[files.LocalFolder, _CatalogRows]]) -> list[str]:
        """
        精确来源编号优先。同名同年仅在没有同源冲突或多个已知身份时回退。
        """
        kind = "Series" if target.type == MediaType.TV else "Movie"
        title = (target.title or "").strip().casefold()
        source, identity = str(target.media_source or ""), str(target.media_id or "")
        exact: dict[str, tuple[int, _CatalogRow]] = {}
        candidates: dict[str, tuple[int, _CatalogRow]] = {}
        for number, (_, rows) in enumerate(selected):
            for key in rows.identities.get((source, identity), ()):
                exact.setdefault(key, (number, rows.rows[key]))
            for key in rows.titles.get(title, ()):
                candidates.setdefault(key, (number, rows.rows[key]))
        # 合并组采用首个分库的显示身份，同一作品可从后续分库补齐季集。
        def first(key: str, number: int, row: _CatalogRow) -> _CatalogRow:
            """
            仅从排序更靠前的分库选择合并作品的展示字段。
            """
            return next((rows.rows[key] for _, rows in selected[:number] if key in rows.rows), row)

        hits = [key for key, (number, row) in exact.items()
                if (original := first(key, number, row)).kind == kind
                and (original.source, original.media_id) == (source, identity)]
        if hits or (source and identity and not target.year):
            return hits
        display_rows = (first(key, number, row) for key, (number, row) in candidates.items())
        matches = [row for row in display_rows if row.kind == kind and row.title.strip().casefold() == title
                   and (not target.year or str(row.year) == str(target.year))
                   and not (identity and row.media_id and source == row.source)]
        known = {(row.source, row.media_id) for row in matches if row.source and row.media_id}
        return [row.key for row in matches] if len(known) <= 1 else []

    @staticmethod
    def _compact_music(music: MusicInfo, selected: list[tuple[files.LocalFolder, _CatalogRows]]) -> ExistMediaInfo | None:
        """
        只为同名音乐生成查重对象，专辑曲数按实际可见的唯一曲目计算。
        """
        if not music_enabled():
            return None
        kind = "MusicAlbum" if music.music_type == MUSIC_ENTITY_ALBUM else "Audio"
        title = (music.album or music.title) if kind == "MusicAlbum" else music.title
        name = MusicMediaServerHelper.normalize_name(title)
        for number, (folder, rows) in enumerate(selected):
            for key in rows.music.get((kind, name), ()):
                if any(key in earlier.rows for _, earlier in selected[:number]):
                    continue
                row = rows.rows[key]
                if music.media_source and row.source == music.media_source and music.media_id and row.media_id:
                    if str(music.media_id) != row.media_id:
                        continue
                if kind == "Audio" and any(a and b and a != b for a, b in (
                        (music.track_number, row.track), (music.disc_number, row.disc))):
                    continue
                item = MediaServerItem(server=SERVER, library=folder.id, title=row.title, note={
                    "artist": row.artist, "album": row.album,
                    "song_count": len({child for _, entries in selected for child in entries.children.get(key, ())}),
                })
                if MusicMediaServerHelper.item_matches(music, item):
                    return ExistMediaInfo(type=MediaType.MUSIC, server=SERVER, server_type="local", itemid=key)
        return None

    def _matches(self, media: MediaInfo) -> list[MediaServerItemDetail]:
        """
        优先精确来源身份。仅在同源没有冲突时允许跨源同名同年回退，不按缓存编号直接命中。
        """
        view = self.view
        kind = "Series" if media.type == MediaType.TV else "Movie"
        if media.media_id and media.media_source:
            keys = self.identities.get((str(media.media_source), str(media.media_id)), [])
            exact = [view.items[key] for key in keys if view.items[key].item_type == kind]
            if exact or not media.year:
                return exact
        candidates = [view.items[key] for key in self.titles.get((media.title or "").strip().casefold(), [])]
        matches = [row for row in candidates if row.item_type == kind
                   and (not media.year or str(row.year) == str(media.year))
                   and not (media.media_id and row.media_id and media.media_source == row.media_source)]
        # 与统一媒体条目查询保持一致，跨来源标题匹配不能借用另一部同名作品的季集。
        known = {(row.media_source, row.media_id) for row in matches if row.media_source and row.media_id}
        return matches if len(known) <= 1 else []

    def _match_music(self, music: MusicInfo) -> Optional[ExistMediaInfo]:
        """
        区分录音与发行组。同源编号冲突时不按名称回退，整专按去重后实际曲目数判断完整性。
        """
        if not music_enabled():
            return None
        kind = "MusicAlbum" if music.music_type == MUSIC_ENTITY_ALBUM else "Audio"
        for key, row in self.view.items.items():
            if row.item_type != kind:
                continue
            if music.media_source and row.media_source == music.media_source and music.media_id and row.media_id:
                if str(music.media_id) != row.media_id:
                    continue
            if kind == "Audio" and any(a and b and a != b for a, b in (
                    (music.track_number, row.track_number), (music.disc_number, row.disc_number))):
                continue
            candidate = self.item(key)
            if candidate and MusicMediaServerHelper.item_matches(music, candidate):
                return ExistMediaInfo(type=MediaType.MUSIC, server=SERVER, server_type="local", itemid=key)
        return None

    def exists(self, media: MediaInfo | MusicInfo, *, strict: bool = True) -> Optional[ExistMediaInfo]:
        """
        同一来源的多个目录取季集并集。严格补缺需核对所有来源，日常浏览可复用已发布快照。
        """
        if current_library_scope() is not self.scope:
            raise MediaServerQueryError("本地媒体库授权已失效")
        if strict:
            handled, existing = self._strict_indexed_existence(media)
            if handled:
                return existing
        if (result := self._compact_results(media, strict))[0]:
            return result[1]
        if strict:
            view = self.view
            ready = self._confirmed_folders()
            if len(ready) != len(self.folders):
                # 在线目录已确认存在的电影可以直接去重，缺失或部分季集不能从不完整的结果推断。
                if isinstance(media, MediaInfo) and media.type == MediaType.MOVIE:
                    for row in self._matches(media):
                        if ready.intersection(view.membership[row.item_id]):
                            return ExistMediaInfo(type=media.type, server=SERVER, server_type="local", itemid=row.item_id)
                raise MediaServerQueryDeferred("部分媒体库暂不可用，暂缓判断缺失")
        if isinstance(media, MusicInfo):
            return self._match_music(media)
        if not isinstance(media, MediaInfo) or media.type not in (MediaType.MOVIE, MediaType.TV):
            return None
        rows = self._matches(media)
        if not rows:
            return None
        seasons: dict[int, set[int]] = defaultdict(set)
        for row in rows:
            for season, episodes in self.episodes.get(row.item_id, {}).items():
                seasons[season].update(episodes)
        return ExistMediaInfo(type=media.type, server=SERVER, server_type="local", itemid=rows[0].item_id,
                              seasons={season: sorted(numbers) for season, numbers in seasons.items()})

    def _strict_indexed_existence(self, target: MediaInfo | MusicInfo) -> tuple[bool, ExistMediaInfo | None]:
        """
        有扫描涉及当前分库时统一暂缓。仅影视候选可使用关系索引。
        """
        status = local_scan_status()
        if (status.state in {"running", "queued"} and
                (not status.library_id or any(folder.id == status.library_id for folder in self.folders))):
            raise MediaServerQueryDeferred("媒体库索引正在更新，暂缓判断缺失")
        if isinstance(target, MediaInfo) and target.type in (MediaType.MOVIE, MediaType.TV):
            return self._indexed_existence(target)
        return False, None
