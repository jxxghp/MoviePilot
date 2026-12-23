"""
音乐名称、版本与站点候选匹配的纯业务规则。
"""

import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from fnmatch import fnmatchcase
from functools import partial
from pathlib import Path
from typing import Any, Callable, Generator, Iterable, Literal, Optional
from unicodedata import combining, normalize

from app.domain.context import Context, MusicAlbumInfo, MusicInfo
from app.domain.meta.metamusic import MetaMusic, music_credit_values
from app.foundation.text import convert as zhconv_convert
from app.schemas.types import MUSIC_ENTITY_ALBUM, MUSIC_ENTITY_RECORDING, MediaSource, MediaType

# 自动整理音乐专辑允许的曲目对齐策略，禁止无人核对时按文件顺序盲套。
AutoMusicTrackMatch = Literal["strict", "fallback_ignore_duration", "ignore_duration"]

# 自动整理曲目对齐策略的有序合法值集合。
AUTO_MUSIC_TRACK_MATCH_MODES: tuple[AutoMusicTrackMatch, ...] = (
    "strict",
    "fallback_ignore_duration",
    "ignore_duration",
)


def normalize_auto_music_track_match(value: Optional[str]) -> AutoMusicTrackMatch:
    """
    规范化自动整理音乐专辑的曲目对齐策略，空值或未知取值安全回退为严格校验。

    :param value: 原始配置字符串或空值
    :return: 合法的自动整理曲目对齐策略
    """
    normalized = str(value or "").strip().lower()
    if normalized == "ignore_duration":
        return "ignore_duration"
    if normalized == "fallback_ignore_duration":
        return "fallback_ignore_duration"
    return "strict"


def music_cover_priority(path: str, patterns: str) -> Optional[int]:
    """
    按配置顺序匹配同目录封面，忽略大小写且只允许可内嵌的常见图片格式。
    """
    name = Path(path).name.casefold()
    if name.startswith(".") or Path(name).suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
        return None
    return next((index for index, pattern in enumerate(patterns.split(","))
                 if pattern.strip() and fnmatchcase(name, pattern.strip().casefold())), None)

_EDITION = re.compile(
    r"\s*[\[(（【](?:[^\])）】]*\b(?:deluxe|expanded|special|limited|anniversary|remaster(?:ed)?)\b"
    r"[^\])）】]*|[^\])）】]*(?:豪华版|典藏版|纪念版|重制版|周年版)[^\])）】]*)[\])）】]",
    re.IGNORECASE,
)
_VERSIONS = {
    "live": r"\blive\b|现场|現場|演唱会|演唱會",
    "remix": r"\bremix(?:ed)?\b|混音",
    "instrumental": r"\binstrumental\b|\bkaraoke\b|伴奏|纯音乐|純音樂",
    "acoustic": r"\bacoustic\b|\bunplugged\b|不插电|不插電",
    "demo": r"\bdemo\b",
    "rerecorded": r"\btaylor(?:'|’)?s version\b|\bre-?record(?:ed|ing)\b|重录|重錄",
}
_VERSION_SUFFIX = re.compile(
    r"\s*[\[(（【][^\])）】]*(?:\blive\b|\bremix\b|\binstrumental\b|\bacoustic\b|"
    r"\bunplugged\b|\bdemo\b|\bkaraoke\b|现场|現場|混音|伴奏|不插电|不插電)[^\])）】]*[\])）】]",
    re.IGNORECASE,
)
_BARE_VERSION_SUFFIX = re.compile(
    r"\s+[-/]\s+(?:live\b|remix\b|instrumental\b|acoustic\b|unplugged\b|demo\b|karaoke\b|"
    r"现场|現場|混音|伴奏|不插电|不插電).*$", re.IGNORECASE,
)
_TITLE_LABEL = re.compile(r"^(?:专辑(?:名|名称)?|專輯(?:名|名稱)?|曲名|歌曲|album|title)\s*[:：]\s*", re.I)
_TITLE_CREDIT = re.compile(
    r"\s*[（(]\s*(?:feat(?:uring)?\.?\s+[^()（）]+|"
    r"(?:电视剧|電視劇|电影|電影|影视剧|影視劇|动画|動畫)?\s*《[^《》]+》"
    r"\s*(?:电视剧|電視劇|电影|電影|影视剧|影視劇|动画|動畫)?"
    r"\s*(?:[“「][^”」]+[”」])?\s*(?:主题曲|主題曲|片头曲|片頭曲|片尾曲|插曲))\s*[）)]",
    re.IGNORECASE,
)
_SOUNDTRACK_CREDIT = re.compile(
    r"\s*[\[(（【]\s*from\s+(?:the\s+)?(?:original\s+)?"
    r"(?:motion\s+picture|film|movie)\b[^\])）】]*[\])）】]",
    re.IGNORECASE,
)
_CJK_SOUNDTRACK_SUFFIX = re.compile(
    r"\s*《[^《》]+》\s*(?:电视剧|電視劇|电影|電影|影视剧|影視劇|动画|動畫)?\s*"
    r"(?:原声|原聲)?\s*(?:主题曲|主題曲|片头曲|片頭曲|片尾曲|插曲)\s*$",
    re.IGNORECASE,
)
_FEATURED_CREDIT = re.compile(r"[（(]\s*feat(?:uring)?\.?\s+([^()（）]+)[）)]", re.IGNORECASE)
_COLLECTIVE_ARTISTS = ("Various Artists", "Various", "VA", "群星", "众艺人", "眾藝人")
_VERSION_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_VERSION_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?:[-./]|年)\s*(\d{1,2})(?:[-./]|月)\s*(\d{1,2})日?(?!\d)")
_ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", re.IGNORECASE | re.ASCII)
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


class MusicDirectoryMatch(dict[str, MusicInfo]):
    """
    保持旧文件映射合同，同时保存专辑目录识别的可解释诊断。
    """

    def __init__(self, values: Optional[dict[str, MusicInfo]] = None, *, recognition: Optional[dict[str, Any]] = None) -> None:
        """
        复制映射与诊断，读取和缓存使用方不共享可变摘要。
        """
        super().__init__(values or {})
        self.recognition = deepcopy(recognition or {})


@dataclass(frozen=True, slots=True)
class MusicAlbumLookup:
    """
    专辑来源匹配所需的一次搜索或详情动作，不在领域层执行I/O。

    :param meta: 用于按名称搜索的音乐信息；按标识查询时可为 None
    :param album_id: 待获取详情的专辑标识；按名称搜索时为 None
    :param truncated: 是否因查询预算限制截断了待执行动作
    """

    meta: Optional[MetaMusic] = None
    album_id: Optional[str] = None
    truncated: bool = False


def music_album_queries(meta: MetaMusic, tracks: list[MetaMusic]) -> list[MetaMusic]:
    """
    优先按已知专辑检索；专辑名缺失时最多用三首有效曲名反查所属专辑。
    """
    artists = music_usable_artists([meta.album_artist] if meta.album_artist else meta.artists)
    if not music_album_title_is_weak(meta):
        title = meta.album or meta.title
        return [MetaMusic(**music_credit_values(meta), title=title, album=title, artists=artists, album_artist=meta.album_artist,
                          version=meta.version, music_type=MUSIC_ENTITY_ALBUM)]
    queries = []
    seen = set()
    for track in tracks:
        if music_track_title_is_weak(track) or music_text_key(track.title) in seen:
            continue
        seen.add(music_text_key(track.title))
        queries.append(MetaMusic(**music_credit_values(track), title=track.title, artists=music_usable_artists(track.artists) or artists,
                                 version=track.version, music_type=MUSIC_ENTITY_RECORDING))
        if len(queries) == 3:
            break
    return queries


def music_album_lookup_plan(
        source: MediaSource, meta: MetaMusic, tracks: list[MetaMusic],
) -> Generator[MusicAlbumLookup, list[MusicInfo] | MusicAlbumInfo | None, list[MusicAlbumInfo]]:
    """
    收集同来源的专辑ID并优先读取被多首歌共同支持的候选，最多核验五个详情。
    """
    support: dict[str, int] = {}
    artist_aliases: dict[str, list[str]] = {}
    for query in music_album_queries(meta, tracks):
        cards = yield MusicAlbumLookup(meta=query)
        if not isinstance(cards, list):
            continue
        ids = set()
        for card in cards:
            if card.media_source != source or card.music_type != query.music_type:
                continue
            if not music_title_matches(card, query.title, preserve_editions=True) or not music_version_matches(card, query):
                continue
            if len(card.artist_ids) == 1 and card.artist_ids[0] and card.artist_aliases:
                identity = card.artist_ids[0]
                artist_aliases[identity] = unique_music_texts([*artist_aliases.get(identity, []), *card.artist_aliases])
            album_id = card.media_id if query.music_type == MUSIC_ENTITY_ALBUM else card.album_id
            if album_id and album_id not in ids:
                ids.add(album_id)
                support[album_id] = support.get(album_id, 0) + 1
    if len(support) > 5:
        yield MusicAlbumLookup(truncated=True)
        return []
    albums = []
    for album_id in sorted(support, key=support.__getitem__, reverse=True):
        album = yield MusicAlbumLookup(album_id=album_id)
        if isinstance(album, MusicAlbumInfo) and album.media_source == source and album.media_id == album_id:
            albums.append(music_album_with_artist_aliases(album, artist_aliases))
    return albums


def music_album_with_artist_aliases(album: MusicAlbumInfo, aliases: dict[str, list[str]]) -> MusicAlbumInfo:
    """
    把同来源且已绑定Artist ID的搜索证据传给详情副本，不污染缓存或其它演唱者。
    """
    result = deepcopy(album)
    candidates: list[MusicInfo | MusicAlbumInfo] = [result, *result.tracks]
    for candidate in candidates:
        if candidate.media_source != album.media_source:
            continue
        values = [name for identity in candidate.artist_ids for name in aliases.get(identity, [])]
        candidate.artist_aliases = unique_music_texts([*candidate.artist_aliases, *values])
    return result


def music_album_has_consistent_tracks(album: MusicAlbumInfo) -> bool:
    """
    专辑与曲目须处于同一来源和发行身份中；缺失的可选身份不构成冲突。
    """
    source = album.media_source or next((track.media_source for track in album.tracks if track.media_source), None)
    identities = {
        "album_id": album.media_id,
        "musicbrainz_release_id": album.musicbrainz_release_id,
        "musicbrainz_release_group_id": album.musicbrainz_release_group_id,
    }
    if source == MediaSource.MusicBrainz:
        identities["musicbrainz_release_group_id"] = album.musicbrainz_release_group_id or album.media_id
        if album.media_id and album.musicbrainz_release_group_id and album.media_id != album.musicbrainz_release_group_id:
            return False
    return all(
        track.media_source == source and all(
            not expected or not getattr(track, key) or getattr(track, key) == expected
            for key, expected in identities.items()
        ) for track in album.tracks
    )


def music_subscription_album_matches(target: MusicInfo, candidate: MusicInfo) -> bool:
    """
    核验订阅专辑身份；发行组冲突不可用同名覆盖，缺失身份须同时有专辑和艺人证据。
    """
    if target.music_type != MUSIC_ENTITY_ALBUM or candidate.music_type != MUSIC_ENTITY_ALBUM:
        return False
    left, right = target.musicbrainz_release_group_id, candidate.musicbrainz_release_group_id
    if left and right and left != right:
        return False
    candidate_title = candidate.album or candidate.title
    if (target.album or target.title) and candidate_title and not music_album_matches(target, candidate_title):
        return False
    if left and right:
        return True
    if (target.media_source and target.media_id
            and (target.media_source, target.media_id) == (candidate.media_source, candidate.media_id)):
        return True
    return bool(music_album_matches(target, candidate.album or candidate.title)
                and music_artist_matches(target, [candidate.album_artist] if candidate.album_artist else candidate.artists))


def music_album_download_matches(target: MusicInfo, context: Context) -> bool:
    """
    跨发行版曲序不能直接拼接；完整入库对账可提供独立发行版的覆盖证明。
    """
    candidate = context.media_info
    if not isinstance(candidate, MusicInfo) or not music_subscription_album_matches(target, candidate):
        return False
    releases = (target.musicbrainz_release_id, candidate.musicbrainz_release_id)
    return bool(not all(releases) or releases[0] == releases[1] or context.confirmed_full_coverage)


def music_completed_album_keys(metas: list[MetaMusic], target: MusicInfo) -> list[str]:
    """
    以成功入库文件的标签和有效 CUE 证明各盘完整覆盖，不从现有文件数量推断总数。
    """
    tracks, _ = expand_music_tracks(metas)
    if not tracks:
        return []
    discs: dict[int, set[int]] = {}
    totals: dict[int, set[int]] = {}
    disc_totals = {meta.total_discs for meta in tracks if meta.total_discs}
    releases = {meta.musicbrainz_release_id for meta in tracks if meta.musicbrainz_release_id}
    if len(disc_totals) > 1 or len(releases) > 1:
        return []
    expected_discs = next(iter(disc_totals), target.total_discs or 1)
    for meta in tracks:
        disc = meta.disc_number or 1
        if not meta.track_number or not meta.total_tracks or meta.organization_error:
            return []
        discs.setdefault(disc, set()).add(meta.track_number)
        totals.setdefault(disc, set()).add(meta.total_tracks)
    if set(discs) != set(range(1, expected_discs + 1)):
        return []
    if any(len(totals[disc]) != 1 or keys != set(range(1, next(iter(totals[disc])) + 1))
           for disc, keys in discs.items()):
        return []
    keys = [f"[{disc},{track}]" for disc in sorted(discs) for track in sorted(discs[disc])]
    known_discs = bool(disc_totals) or bool(target.total_discs and releases == {target.musicbrainz_release_id})
    if len(keys) < (target.total_tracks or 0) and not known_discs:
        return []
    return keys


def music_album_candidate_matches(
        album: MusicAlbumInfo,
        meta: MetaMusic,
        tracks: list[MetaMusic],
        *,
        track_match: Literal["strict", "ignore_duration"] = "strict",
) -> bool:
    """
    核验名称、署名、版本与本地对位；普通年份可缺省，弱专辑名需要额外曲目证据。

    :param album: 候选专辑详情及其曲目表
    :param meta: 目录或资源级专辑线索
    :param tracks: 本地逻辑曲目列表
    :param track_match: 曲目对齐策略，支持 strict 或 ignore_duration
    :return: 候选专辑满足当前对齐策略与身份约束时返回 True
    """
    if not tracks or not album.tracks or not music_album_has_consistent_tracks(album):
        return False
    info = album.to_music_info()
    known_title = not music_album_title_is_weak(meta)
    if known_title and not music_title_matches(info, meta.album or meta.title, preserve_editions=True):
        return False
    artists = music_usable_artists([meta.album_artist] if meta.album_artist else meta.artists)
    if (artists or any(music_credit_values(meta).values())) and not music_album_artist_evidence_matches(album, meta):
        return False
    evidence = MetaMusic(title=meta.album or meta.title, version=meta.version)
    if not music_version_matches(info, evidence) or not music_album_year_matches(info, meta):
        return False
    aligned = align_music_tracks(tracks, album.tracks, track_match=track_match)
    if len(aligned) != len(tracks):
        return False
    if known_title and artists:
        return True
    named = sum(not music_track_title_is_weak(track) for track in tracks)
    if track_match == "ignore_duration":
        # 忽略时长模式下不再把物理时长当作弱专辑名或缺失艺人时的内容确认证据。
        return named >= 2
    durations = 0
    for index, track in enumerate(tracks):
        remote_duration = album.tracks[aligned[index]].duration
        if track.duration and remote_duration and abs(track.duration - remote_duration) <= max(2, min(5, track.duration * .02)):
            durations += 1
    return named >= 2 or (durations == len(tracks) and durations >= 2)


def music_album_artist_evidence_matches(album: MusicAlbumInfo, meta: MetaMusic) -> bool:
    """
    古典发行的阵容可由实际曲目关系证实，不要求来源把逐曲关系复制到专辑层。
    """
    info = album.to_music_info()
    artists = music_usable_artists([meta.album_artist] if meta.album_artist else meta.artists)
    if music_credit_conflicts(info, meta):
        return False
    if music_artist_evidence_matches(info, meta, artists):
        return True
    if not any(music_credit_values(meta).values()) or not album.tracks:
        return False
    return (not any(music_credit_conflicts(track, meta) for track in album.tracks)
            and any(music_artist_evidence_matches(track, meta, artists) for track in album.tracks))


def music_package_error(filename: str) -> Optional[str]:
    """
    明确音乐模式下拒绝尚未展开的发行包，不将整包误识别为单首歌曲。
    """
    lowered = filename.casefold()
    if lowered.endswith((".iso", ".img", ".nrg", ".bin", ".mdf")):
        return "音乐镜像暂不支持直接整理，请先提取音频和 CUE 后重试"
    if lowered.endswith((".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".001")):
        return "音乐压缩包暂不支持直接整理，请先解压音频后重试"
    return None


@dataclass(frozen=True, slots=True)
class MusicCueTrack:
    """
    CUE 中一个逻辑音轨的文件引用与 INDEX 01 起点，单位为每秒 75 帧。

    :param number: CUE 声明的音轨序号
    :param file_name: 音轨引用的音频文件名，保留 CUE 中的相对引用
    :param start_frame: INDEX 01 的起始帧位置，每秒为 75 帧
    :param title: 音轨标题；未声明时为 None
    :param artist: 音轨艺术家；未声明时为 None
    :param isrc: 音轨的国际标准录音代码；未声明时为 None
    """

    number: int
    file_name: str
    start_frame: int
    title: Optional[str] = None
    artist: Optional[str] = None
    isrc: Optional[str] = None


@dataclass(frozen=True, slots=True)
class MusicCueSheet:
    """
    不读取文件系统的 CUE 解析结果，专辑字段与逐轨字段保持独立。

    :param title: CUE 专辑标题；未声明时为 None
    :param artist: CUE 专辑艺术家；未声明时为 None
    :param year: 专辑年份；未声明或无法解析时为 None
    :param disc_number: 当前碟号；未声明时为 None
    :param total_discs: 总碟数；未声明时为 None
    :param tracks: 按 CUE 声明顺序保存的音轨
    """

    title: Optional[str]
    artist: Optional[str]
    year: Optional[int]
    disc_number: Optional[int]
    total_discs: Optional[int]
    tracks: tuple[MusicCueTrack, ...]


def _cue_text(value: str) -> str:
    """
    读取带引号或未加引号的文本，不执行反斜线转义或路径展开。
    """
    value = value.strip()
    if value.startswith('"'):
        if not value.endswith('"') or len(value) < 2:
            raise ValueError("CUE 文本引号未闭合")
        return value[1:-1]
    return value


def _cue_frames(value: str) -> int:
    """
    校验分、秒、帧或直接帧数，禁止负值和超范围的秒/帧。
    """
    if value.isdigit():
        return int(value)
    match = re.fullmatch(r"(\d{1,5}):(\d{2}):(\d{2})", value)
    if not match:
        raise ValueError("CUE 时间索引无效")
    minutes, seconds, frames = map(int, match.groups())
    if seconds >= 60 or frames >= 75:
        raise ValueError("CUE 时间索引超出范围")
    return (minutes * 60 + seconds) * 75 + frames


def parse_music_cue(text: str) -> MusicCueSheet:
    """
    解析音频 CUE 的专辑、FILE/TRACK/INDEX 结构，拒绝缺索引和逆序音轨。

    索引表示同一文件内的逻辑曲目，不代表已拆出独立音频。未消费的 REM、
    FLAGS 等信息继续保留在原文件中，解析器不重写用户内容。
    """
    album: dict[str, str] = {}
    rows: list[dict[str, str | int]] = []
    current: Optional[dict[str, str | int]] = None
    file_name: Optional[str] = None
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if not line:
            continue
        fields = line.split(maxsplit=1)
        command, value = fields[0].upper(), fields[1].strip() if len(fields) > 1 else ""
        if command == "FILE":
            match = re.fullmatch(r'(?:"([^"\r\n]+)"|(\S+))\s+(\w+)', value)
            if not match or match.group(3).upper() not in {"WAVE", "MP3", "FLAC", "AIFF"}:
                raise ValueError("CUE FILE 格式无效或不是受支持的音频")
            file_name = match.group(1) or match.group(2)
        elif command == "TRACK":
            match = re.fullmatch(r"(\d{1,3})\s+AUDIO", value, re.IGNORECASE)
            if not match or not file_name or len(rows) >= 999:
                raise ValueError("CUE 音轨缺少 FILE 或不是有效音频轨")
            number = int(match.group(1))
            if number < 1 or (rows and number <= int(rows[-1]["number"])):
                raise ValueError("CUE 音轨编号重复或逆序")
            current = {"number": number, "file_name": file_name}
            rows.append(current)
        elif command == "INDEX":
            match = re.fullmatch(r"(\d{1,2})\s+(\S+)", value)
            if current is None or not match:
                raise ValueError("CUE 索引缺少所属音轨")
            frames = _cue_frames(match.group(2))
            if int(match.group(1)) == 1:
                if "start_frame" in current:
                    raise ValueError("CUE 音轨重复声明 INDEX 01")
                current["start_frame"] = frames
        elif command in {"TITLE", "PERFORMER", "ISRC"}:
            key = {"TITLE": "title", "PERFORMER": "artist", "ISRC": "isrc"}[command]
            if current is not None:
                current[key] = _cue_text(value)
            elif command != "ISRC":
                album[key] = _cue_text(value)
        elif command == "REM" and current is None:
            fields = value.split(maxsplit=1)
            key, raw = (fields[0], fields[1]) if len(fields) == 2 else ("", "")
            if key.upper() in {"DATE", "DISCNUMBER", "TOTALDISCS"}:
                album[key.lower()] = _cue_text(raw)
    if not rows:
        raise ValueError("CUE 没有音轨")
    tracks = []
    previous: dict[str, int] = {}
    for row in rows:
        if "start_frame" not in row:
            raise ValueError("CUE 音轨缺少 INDEX 01")
        name, start = str(row["file_name"]), int(row["start_frame"])
        if start <= previous.get(name, -1):
            raise ValueError("CUE 同一文件的时间索引重复或逆序")
        previous[name] = start
        tracks.append(MusicCueTrack(
            number=int(row["number"]), file_name=name, start_frame=start,
            title=str(row["title"]) if row.get("title") else None,
            artist=str(row["artist"]) if row.get("artist") else None,
            isrc=str(row["isrc"]) if row.get("isrc") else None,
        ))
    year = album.get("date", "")[:4]
    return MusicCueSheet(
        title=album.get("title"), artist=album.get("artist"), year=int(year) if year.isdigit() else None,
        disc_number=int(album["discnumber"]) if album.get("discnumber", "").isdigit() else None,
        total_discs=int(album["totaldiscs"]) if album.get("totaldiscs", "").isdigit() else None,
        tracks=tuple(tracks),
    )


def music_tags_are_usable(meta: Optional[MetaMusic]) -> bool:
    """
    判断纯标签是否足以确定本地整理路径，不把文件名或目录猜测当作标签。

    年份和远端 ID 不影响本地可整理性；占位、乱码或宣传 URL 不能成为
    歌曲/专辑身份。调用方必须传入未经路径补写的原始标签证据。
    """
    if meta is None or music_track_title_is_weak(meta):
        return False
    artist = meta.album_artist or next(iter(meta.artists), None)
    required = [meta.title, meta.album, artist]
    return all(_usable_music_tag(value) for value in required)


def music_track_title_is_weak(meta: MetaMusic) -> bool:
    """
    编号或占位文件名不能否决实际曲目，但真实标签中的数字歌曲名仍是证据。
    """
    title = str(meta.title or "").strip()
    if not _usable_music_tag(title):
        return True
    if title.isdigit():
        if len(title) > 1 and title.startswith("0") and not meta.media_id and meta.music_type != MUSIC_ENTITY_ALBUM:
            return True
        return meta.field_sources.get("title") not in {"tag", "cue", "manual", "remote"}
    if meta.field_sources.get("title") not in {"tag", "cue", "manual", "remote"} and re.fullmatch(r"[a-f\d]{16,64}", title, re.I):
        return True
    return bool(re.fullmatch(r"(?:(?:track|audio|音轨|曲目)[\s._-]*\d*|unknown|untitled)", title, re.I))


def music_usable_artists(artists: Iterable[str]) -> list[str]:
    """
    剔除抓轨占位、宣传链接和乱码署名；缺失艺人不是与指纹候选冲突的证据。
    """
    return [artist for artist in artists if _usable_music_tag(artist)]


def music_album_title_is_weak(meta: MetaMusic) -> bool:
    """
    普通收件目录不是专辑证据，标签或种子明确提供的同名专辑仍有效。
    """
    title = meta.album or meta.title
    if not _usable_music_tag(title):
        return True
    source = meta.field_sources.get("album" if meta.album else "title")
    if source in {"tag", "album_tags", "cue", "torrent", "manual", "remote"}:
        return False
    return MetaMusic.is_generic_album_name(title)


def expand_music_tracks(metas: list[MetaMusic]) -> tuple[list[MetaMusic], list[int]]:
    """
    把整轨 CUE 投影为用于匹配的逻辑曲目，并保留各曲所属物理文件索引。
    """
    tracks: list[MetaMusic] = []
    owners: list[int] = []
    for owner, meta in enumerate(metas):
        if meta.organization_error:
            return [], []
        if meta.music_layout != "image_cue":
            tracks.append(meta)
            owners.append(owner)
            continue
        if not meta.cue_tracks:
            return [], []
        for index, cue in enumerate(meta.cue_tracks):
            start, number = cue.get("start_frame"), cue.get("number")
            end = meta.cue_tracks[index + 1].get("start_frame") if index + 1 < len(meta.cue_tracks) else (
                meta.duration * 75 if meta.duration else None
            )
            if not isinstance(start, int) or start < 0 or not isinstance(number, int) or not 1 <= number <= 999:
                return [], []
            if end is not None and (not isinstance(end, (int, float)) or end <= start):
                return [], []
            track = MetaMusic.from_dict(meta.to_dict())
            track.title = str(cue.get("title") or f"Track {number}")
            track.field_sources["title"] = "cue" if cue.get("title") else "filename"
            track.artists = [str(cue["artist"])] if cue.get("artist") else list(meta.artists)
            track.track_number = number
            track.duration = round((end - start) / 75) if end is not None else None
            track.isrc = str(cue["isrc"]) if cue.get("isrc") else None
            track.field_sources["track_number"] = "cue"
            for key in ("duration", "isrc"):
                if getattr(track, key) is not None:
                    track.field_sources[key] = "cue"
                else:
                    track.field_sources.pop(key, None)
            track.music_type = "recording"
            track.music_layout, track.cue_filename, track.cue_tracks = None, None, []
            track.media_id, track.media_source, track.musicbrainz_release_track_id = None, None, None
            tracks.append(track)
            owners.append(owner)
    return tracks, owners


def _alignment_title_key(title: Optional[str]) -> str:
    """
    对位仅忽略名称排版差异，保留 live/remix 等版本正文和纯符号歌曲名。
    """
    return music_text_key(title) or re.sub(r"\s+", "", normalize("NFKC", str(title or ""))).casefold()


def _music_track_identity_match(meta: MetaMusic, track: MusicInfo, allow_title_override: bool) -> Optional[bool]:
    """
    返回明确录音身份的命中状态；None表示冲突，手选纠正允许覆盖原标签身份。
    """
    if not allow_title_override and music_isrc_conflicts(track, meta):
        return None
    identity_match = music_isrc_matches(track, meta)
    for field in ("musicbrainz_release_id", "musicbrainz_release_track_id"):
        local_id, remote_id = getattr(meta, field), getattr(track, field)
        if local_id and remote_id:
            if local_id != remote_id and not allow_title_override:
                return None
            if field == "musicbrainz_release_track_id" and local_id == remote_id:
                identity_match = True
    if meta.media_id and track.media_id and meta.media_source == track.media_source and meta.music_type != MUSIC_ENTITY_ALBUM:
        if meta.media_id != track.media_id and not allow_title_override:
            return None
        identity_match = identity_match or meta.media_id == track.media_id
    return identity_match


def _music_track_pair_score(
        meta: MetaMusic, track: MusicInfo, allow_title_override: bool, ignore_duration: bool,
) -> float:
    """
    评估文件与发行曲目的证据，仅在明确启用忽略时长模式时跳过时长证据。
    """
    if not allow_title_override and music_credit_conflicts(track, meta):
        return 0.0
    if not allow_title_override and any(music_credit_values(meta).values()) and not music_artist_evidence_matches(track, meta):
        return 0.0
    identity_match = _music_track_identity_match(meta, track, allow_title_override)
    if identity_match is None:
        return 0.0
    artists = music_usable_artists(meta.artists)
    if (not allow_title_override and artists and track.artists
            and meta.field_sources.get("artists") not in {"directory", "torrent", "album_tags"}
            and not music_artist_evidence_matches(track, meta, artists)):
        return 0.0
    duration_close = False
    if not ignore_duration and meta.duration and track.duration:
        delta = abs(meta.duration - track.duration)
        longest = max(meta.duration, track.duration)
        if delta > max(10, longest * 0.08):
            return 0.0
        duration_close = delta <= max(3, min(8, longest * 0.025))
    title_key = _alignment_title_key(meta.title)
    weak_title = music_track_title_is_weak(meta)
    title_match = not weak_title and bool(title_key) and (any(
        title_key == _alignment_title_key(value) for value in music_titles(track)
    ) or bool(meta.version and music_title_matches(track, meta.title) and music_version_matches(track, meta)))
    position_match = bool(
        meta.track_number and meta.track_number == track.track_number
        and (not meta.disc_number or meta.disc_number == (track.disc_number or 1))
    )
    if not identity_match and not title_match and not weak_title and not (allow_title_override and position_match):
        return 0.0
    if not ignore_duration and not identity_match and not title_match and meta.duration and track.duration and not duration_close:
        return 0.0
    if not (identity_match or title_match or position_match or (weak_title and duration_close)):
        return 0.0
    # 同一容差内的多个时长候选保持同分，不能以一秒的测量差异打破歧义。
    return 1000 * identity_match + 60 * title_match + 30 * position_match + 20 * duration_close


def _unique_track_choice(scores: dict[int, float]) -> Optional[int]:
    """
    只选择有唯一最强证据的候选，不用列表顺序消除歧义。
    """
    if not scores:
        return None
    maximum = max(scores.values())
    choices = [index for index, score in scores.items() if score == maximum]
    return choices[0] if len(choices) == 1 else None


def align_music_tracks(
        metas: list[MetaMusic], tracks: list[MusicInfo], *, allow_title_override: bool = False,
        track_match: Literal["strict", "ignore_duration", "sequential"] = "strict",
) -> dict[int, int]:
    """
    以双向唯一证据对位曲目，返回本地索引到远端索引；无证据项保持未匹配。

    手选发行可依据唯一位置纠正旧曲名及旧身份，默认拒绝显著时长冲突。
    ignore_duration 跳过时长证据；sequential 按输入顺序对应且要求数量一致。
    严格与忽略时长模式通过双向检查消除重复版本歧义，输入排序不会改变歌曲身份。
    """
    if track_match == "sequential":
        return dict(enumerate(range(len(tracks)))) if len(metas) == len(tracks) else {}
    scores = {
        index: {
            remote: score for remote, track in enumerate(tracks)
            if (score := _music_track_pair_score(meta, track, allow_title_override, track_match == "ignore_duration")) > 0
        }
        for index, meta in enumerate(metas)
    }
    matched: dict[int, int] = {}
    while scores:
        choices = {index: choice for index, values in scores.items() if (choice := _unique_track_choice(values)) is not None}
        accepted = {
            index: remote for index, remote in choices.items()
            if _unique_track_choice({local: values[remote] for local, values in scores.items() if remote in values}) == index
        }
        if not accepted:
            break
        matched.update(accepted)
        used = set(accepted.values())
        scores = {
            index: {remote: score for remote, score in values.items() if remote not in used}
            for index, values in scores.items() if index not in accepted
        }
    return matched


def align_music_tracks_by_policy(
        metas: list[MetaMusic],
        tracks: list[MusicInfo],
        *,
        allow_title_override: bool = False,
        track_match: Literal["strict", "fallback_ignore_duration", "ignore_duration", "sequential"] = "strict",
) -> dict[int, int]:
    """
    按给定对齐策略执行曲目对位；回落模式仅在严格对位未完整覆盖时尝试忽略时长。

    :param metas: 本地逻辑曲目线索列表
    :param tracks: 远端专辑曲目列表
    :param allow_title_override: 是否允许通过唯一曲序覆盖旧曲名与旧身份
    :param track_match: 曲目对齐策略，支持 strict、fallback_ignore_duration、ignore_duration 或 sequential
    :return: 本地索引到远端曲目索引的唯一映射
    """
    if track_match == "fallback_ignore_duration":
        strict_aligned = align_music_tracks(
            metas, tracks, allow_title_override=allow_title_override, track_match="strict",
        )
        if len(strict_aligned) == len(metas):
            return strict_aligned
        fallback_aligned = align_music_tracks(
            metas, tracks, allow_title_override=allow_title_override, track_match="ignore_duration",
        )
        return fallback_aligned if len(fallback_aligned) > len(strict_aligned) else strict_aligned
    return align_music_tracks(
        metas, tracks, allow_title_override=allow_title_override, track_match=track_match,
    )


def _usable_music_tag(value: Optional[str]) -> bool:
    """
    保守排除占位值及乱码，不误删数字专辑名和包含 Unknown 的正常标题。
    """
    text = str(value or "").strip()
    placeholders = {"unknown", "unknown artist", "unknown album", "untitled", "未知", "未知艺术家", "未知专辑"}
    return bool(
        text
        and text.casefold() not in placeholders
        and "\ufffd" not in text
        and not re.search(r"https?://|www\.", text, re.IGNORECASE)
        and not re.fullmatch(r"(?:track|audio|音轨|曲目)\s*[-._ ]*\d+", text, re.IGNORECASE)
    )


@dataclass(frozen=True, slots=True)
class MusicMatch:
    """
    区分可自动采用的精确命中、仅可人工确认的候选和无关资源。

    :param status: 匹配结论：exact 可自动采用，candidate 待人工确认，album 为单曲的关联专辑，rejected 为拒绝
    :param reason: 说明匹配结论所依据的原因
    """

    status: Literal["exact", "candidate", "album", "rejected"]
    reason: str

    @property
    def reason_text(self) -> str:
        """
        为日志和订阅活动提供相同的匹配说明，未知原因保留原始标识。
        """
        return {
            "matched": "音乐资源与目标精确匹配",
            "category_mismatch": "资源分类不是音乐",
            "performance_mismatch": "资源演出署名与订阅目标不一致",
            "title_mismatch": "资源名称与目标单曲或专辑不匹配",
            "related_album": "仅匹配到单曲所属专辑，无法确认目标单曲，需人工确认",
            "target_artist_missing": "订阅目标缺少可核验的艺术家信息",
            "artist_unverified": "资源艺术家与目标的对应关系尚未确认",
            "category_unknown": "站点未明确将资源分类为音乐",
            "partial_album": "资源仅包含部分曲目，无法确认是完整专辑",
            "year_mismatch": "资源发行年份与订阅目标不一致",
            "version_mismatch": "资源录音版本与订阅目标不一致",
            "edition_unverified": "资源尚未确认属于目标专辑的指定发行版本",
        }.get(self.reason, self.reason)


def unique_music_texts(values: Iterable[Optional[str]]) -> list[str]:
    """
    保留原始文字和顺序，仅合并空白及大小写相同的名称。
    """
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            result.append(text)
    return result


def music_text_key(value: Optional[str]) -> str:
    """
    统一繁简、大小写、全半角和拉丁变音符，忽略名称排版符号。
    """
    text = normalize("NFKD", str(value or "")).casefold()
    return str(zhconv_convert("".join(char for char in text if char.isalnum() and not combining(char)), "zh-hans"))


def _music_name_key(
    value: Optional[str], names: set[str], key: Callable[[Optional[str]], str],
) -> str:
    """
    只有括号两侧均为同一实体的可信名称时，才把双语排版归并为其中一个名称。

    :param value: 待核验的完整名称，不剥离未知括号说明
    :param names: 同一作品或艺术家已确认的名称比较键
    :param key: 对应名称类型的归一化方法，作品名可保留发行版约束
    :return: 已确认的名称比较键；缺少任一侧证据时保留完整名称的比较键
    """
    text = normalize("NFKC", str(value or "")).strip()
    original = key(text)
    if original in names:
        return original
    bilingual = re.fullmatch(r"([^()]+?)\s*\(([^()]+)\)", text)
    if bilingual and all(key(part) in names for part in bilingual.groups()):
        return key(bilingual.group(1))
    return original


def music_titles(music: MusicInfo, *, album: bool = False) -> list[str]:
    """
    返回同一作品的可信名称，单曲绝不消费兼容 names 中的专辑名。
    """
    if album or music.music_type == MUSIC_ENTITY_ALBUM:
        return unique_music_texts([
            music.album or (music.title if music.music_type == MUSIC_ENTITY_ALBUM else None),
            *(music.album_aliases or []),
            *((music.title_aliases or []) if music.music_type == MUSIC_ENTITY_ALBUM else ()),
            *((music.names or []) if music.music_type == MUSIC_ENTITY_ALBUM else ()),
        ])
    return unique_music_texts([music.title, *(music.title_aliases or [])])


def music_artists(music: MusicInfo) -> list[str]:
    """
    合并实体艺术家和来源别名，仅为合辑署名扩展通用缩写。
    """
    album_artist = music.album_artist if music.music_type == MUSIC_ENTITY_ALBUM or not music.artists else None
    artists = unique_music_texts([album_artist, *(music.artists or []), *(music.artist_aliases or [])])
    collective_keys = {music_text_key(item) for item in _COLLECTIVE_ARTISTS}
    if music.music_type != MUSIC_ENTITY_ALBUM and any(music_text_key(artist) not in collective_keys for artist in music.artists):
        artists = [artist for artist in artists if music_text_key(artist) not in collective_keys]
    if any(music_text_key(artist) in collective_keys for artist in artists):
        artists = unique_music_texts([*artists, *_COLLECTIVE_ARTISTS])
    return artists


def music_artist_matches(music: MusicInfo, parsed_artists: Iterable[str]) -> bool:
    """
    使用同实体署名和别名核验艺人，兼容已确认的双语排版和被分隔的完整艺名。
    """
    artists = music_artists(music)
    parsed = unique_music_texts(parsed_artists)
    artist_keys = {music_text_key(artist) for artist in artists}
    keys = {_music_name_key(artist, artist_keys, music_text_key) for artist in parsed}
    if len(parsed) > 1 and any(any(separator in artist for separator in ("/", "&", ",")) for artist in artists):
        keys.add(music_text_key(" / ".join(parsed)))
    return bool(keys & artist_keys)


def music_credit_conflicts(music: MusicInfo, meta: MetaMusic) -> bool:
    """
    同角色的明确人名冲突不能被相同作品名或作曲家抵消，来源缺失字段不制造冲突。
    """
    pairs = [(getattr(meta, key), getattr(music, key)) for key in ("composers", "conductors", "orchestras")]
    pairs.extend((names, music.performers.get(role, [])) for role, names in meta.performers.items())
    for local, remote in pairs:
        left = {music_text_key(name) for name in music_usable_artists(local)}
        right = {music_text_key(name) for name in music_usable_artists(remote)}
        if left and right and not left & right:
            return True
    return False


def music_query_artists(meta: MetaMusic) -> list[str]:
    """
    作品署名为作曲家时用明确演奏者检索Recording，不改写原标签或专辑署名。
    """
    artists = music_usable_artists(meta.artists)
    composers = {music_text_key(name) for name in meta.composers}
    if artists and not {music_text_key(name) for name in artists} <= composers:
        return artists
    performers = [*(name for names in meta.performers.values() for name in names), *meta.orchestras, *meta.conductors]
    return music_usable_artists(performers) or artists


def music_artist_evidence_matches(
        music: MusicInfo, meta: MetaMusic, artists: Optional[Iterable[str]] = None,
) -> bool:
    """
    兼容古典作品署名与录音署名差异，必须有真实演奏证据，作曲家相同不足以确认录音。
    """
    if music_credit_conflicts(music, meta):
        return False
    known_identity = bool((meta.media_id and meta.media_source == music.media_source and meta.media_id == music.media_id)
                          or (meta.musicbrainz_release_id and meta.musicbrainz_release_id == music.musicbrainz_release_id))
    if known_identity and any(music_credit_values(meta).values()):
        return True
    expected = list(meta.artists if artists is None else artists)
    performers = [*music.conductors, *music.orchestras, *(name for names in music.performers.values() for name in names)]
    composers = {music_text_key(name) for name in [*meta.composers, *music.composers]}
    performance_keys = ({music_text_key(name) for name in music_artists(music)} - composers) | {
        music_text_key(name) for name in performers}
    local_performers = [*meta.conductors, *meta.orchestras, *(name for names in meta.performers.values() for name in names)]
    if not known_identity and local_performers and not {music_text_key(name) for name in local_performers} <= performance_keys:
        return False
    if not expected:
        return bool(local_performers) or known_identity
    if {music_text_key(name) for name in expected} <= composers and not local_performers:
        # 创作型歌手仍可由相同主艺人确认；来源已列出另一演奏阵容时不能只匹配作曲署名。
        return music_artist_matches(music, expected) and (
            not performers or bool({music_text_key(name) for name in expected} & {music_text_key(name) for name in performers}))
    if music_artist_matches(music, expected):
        return True
    if performance_keys & {music_text_key(name) for name in expected}:
        return True
    # 标签ARTIST采用作曲家时，只在明确演奏阵容得到来源证实后兼容这类署名。
    composers = {music_text_key(name) for name in meta.composers} & {music_text_key(name) for name in music.composers}
    if not expected or not {music_text_key(name) for name in expected} <= composers:
        return False
    return bool(performance_keys & {music_text_key(name) for name in local_performers})


def music_artist_alias_targets(
        pairs: Iterable[tuple[MetaMusic, MusicInfo | MusicAlbumInfo]], source: MediaSource,
) -> dict[str, list[MusicInfo | MusicAlbumInfo]]:
    """
    仅为其它证据合理且署名不一致的候选补证，按真实Artist ID去重并限制三个身份。

    返回当前候选的引用供应用层附加已验证别名；不从拼音推导身份，不改变署名与ID对应关系。
    """
    targets: dict[str, list[MusicInfo | MusicAlbumInfo]] = {}
    for meta, candidate in pairs:
        info = candidate.to_music_info() if isinstance(candidate, MusicAlbumInfo) else candidate
        artists = music_usable_artists([meta.album_artist] if info.music_type == MUSIC_ENTITY_ALBUM and meta.album_artist else meta.artists)
        if candidate.media_source != source or not artists or music_artist_evidence_matches(info, meta, artists):
            continue
        title = (meta.album or meta.title) if info.music_type == MUSIC_ENTITY_ALBUM else meta.title
        if not music_title_matches(info, title, preserve_editions=True) or not music_version_matches(info, meta):
            continue
        year_matches = (music_album_year_matches
                        if isinstance(candidate, MusicAlbumInfo) or info.music_type == MUSIC_ENTITY_ALBUM
                        else music_release_year_matches)
        if not year_matches(info, meta):
            continue
        for artist_id in candidate.artist_ids:
            if not artist_id or (artist_id not in targets and len(targets) >= 3):
                continue
            candidates = targets.setdefault(artist_id, [])
            if not any(item is candidate for item in candidates):
                candidates.append(candidate)
    return targets


def music_base_title(value: Optional[str], *, preserve_editions: bool = False) -> str:
    """
    剥离明确署名、影视用途和版本注释，保留未知括号中的作品名。
    """
    text = _CJK_SOUNDTRACK_SUFFIX.sub(
        "", _SOUNDTRACK_CREDIT.sub("", _TITLE_CREDIT.sub("", str(value or "")))
    )
    if not preserve_editions:
        text = _EDITION.sub("", text)

    def strip_version(match: re.Match[str]) -> str:
        """
        保留发行版声明，避免被包含它的录音版本标签一并删除。
        """
        return match.group(0) if preserve_editions and _EDITION.search(match.group(0)) else ""

    return _BARE_VERSION_SUFFIX.sub(strip_version, _VERSION_SUFFIX.sub(strip_version, text)).strip()


def _music_title_key(value: Optional[str], *, preserve_editions: bool = False) -> str:
    """
    生成音乐标题比较键，纯符号名称在普通归一化为空时保留其符号身份。
    """
    base = music_base_title(
        normalize("NFKC", str(value or "")),
        preserve_editions=preserve_editions,
    )
    key = music_text_key(base)
    if key:
        return key
    return re.sub(r"\s+", "", base).casefold()


def _music_album_main_title(value: Optional[str], *, preserve_editions: bool = False) -> str:
    """
    提取带冒号说明的专辑主标题，兼容资源名省略说明性副标题的常见命名。
    """
    text = normalize("NFKC", str(value or "")).strip()
    if not re.search(r"\s*[：:]\s*", text):
        return ""
    main = re.split(r"\s*[：:]\s*", text, maxsplit=1)[0]
    key = _music_title_key(main, preserve_editions=preserve_editions)
    return key if key != _music_title_key(text, preserve_editions=preserve_editions) else ""


def music_title_matches(music: MusicInfo, title: Optional[str], *, preserve_editions: bool = False) -> bool:
    """
    比较完整名称、可信别名及专辑主标题，保留纯符号名称和发行版的身份约束。
    """
    key = partial(_music_title_key, preserve_editions=preserve_editions)
    names = {key(name) for name in music_titles(music)}
    if music.music_type == MUSIC_ENTITY_ALBUM:
        names.update(
            main
            for name in music_titles(music, album=True)
            if (main := _music_album_main_title(name, preserve_editions=preserve_editions))
        )
    expected = _music_name_key(title, names, key)
    return bool(expected and expected in names)


def music_album_matches(music: MusicInfo, album: Optional[str]) -> bool:
    """
    核验所属专辑本体，忽略 Deluxe 等发行装帧说明但保留录音版本边界。
    """
    def album_key(value: Optional[str]) -> str:
        """
        目录常在发行说明后附加 CD1/Disc 2，不应改变专辑身份。
        """
        base = music_base_title(normalize("NFKC", str(value or "")))
        base = re.sub(r"[\s._-]*(?:cd|disc|disk)\s*\d+$", "", base, flags=re.I)
        return music_text_key(base)

    expected = album_key(album)
    return bool(expected and any(
        expected == album_key(name)
        for name in music_titles(music, album=True)
    ))


def music_year_matches(music: MusicInfo, meta: MetaMusic) -> bool:
    """
    双方都有发行年份时要求一致；任一侧未知时不凭空制造冲突。
    """
    if not music.year or not meta.year:
        return True
    try:
        return int(music.year) == int(meta.year)
    except (TypeError, ValueError):
        return str(music.year).strip() == str(meta.year).strip()


def music_album_year_matches(music: MusicInfo, meta: MetaMusic) -> bool:
    """
    普通年份仅作排名线索；双方明确的发行年才约束版本，来源首发年不能冒充发行年。
    """
    return not meta.release_year or not music.release_year or meta.release_year == music.release_year


def music_release_year_matches(music: MusicInfo, meta: MetaMusic) -> bool:
    """
    具体发行按当前发行年核验；已分离的原始年不能再冒充当前年制造再版冲突。
    """
    if meta.release_year:
        return not music.release_year or meta.release_year == music.release_year
    if meta.original_year or (meta.musicbrainz_release_id and meta.musicbrainz_release_id == music.musicbrainz_release_id):
        return True
    return music_year_matches(music, meta) or bool(meta.year and str(meta.year) == str(music.original_year))


def _isrc_key(value: Optional[str]) -> Optional[str]:
    """
    校验 12 位 ISRC 结构，兼容展示前缀、空白和分隔符，不接受占位值。
    """
    code = re.sub(r"[\s-]+", "", str(value or ""))
    if not _ISRC.fullmatch(code) and code[:4].lower() == "isrc":
        code = code[4:].lstrip(":")
    return code.upper() if _ISRC.fullmatch(code) else None


def music_isrc_codes(music: MusicInfo) -> set[str]:
    """
    保留同一MusicBrainz录音实际返回的多个ISRC，兼容旧缓存中的原始响应。
    """
    values = music.raw_data.get("isrcs") if music.media_source == MediaSource.MusicBrainz else None
    values = values if isinstance(values, (list, tuple)) else []
    return {key for value in (music.isrc, *values) if (key := _isrc_key(value))}


def music_isrc_matches(music: MusicInfo, meta: MetaMusic) -> bool:
    """
    只有格式有效且属于同一录音的ISRC才能作为优先于文本匹配的身份。
    """
    expected = _isrc_key(meta.isrc)
    return bool(expected and expected in music_isrc_codes(music))


def music_isrc_conflicts(music: MusicInfo, meta: MetaMusic) -> bool:
    """
    双方均有有效ISRC且没有交集才构成冲突，缺失或无效标签继续按其它证据核验。
    """
    expected = _isrc_key(meta.isrc)
    actual = music_isrc_codes(music)
    return bool(expected and actual and expected not in actual)


def _artist_match_text(text: str) -> str:
    """
    归一署名比较文本但保留分隔符，避免紧凑名称丢失单词边界。
    """
    normalized = str(zhconv_convert(normalize("NFKD", text).casefold(), "zh-hans"))
    return "".join(char for char in normalized if not combining(char))


def music_artist_affix_matches(title: str, artist: str, *, suffix: bool = False) -> bool:
    """
    核验首尾完整署名；保留中日韩连写习惯，但不能截断其它文字的单词。
    """
    key = music_text_key(artist)
    if not key:
        return False
    text = _artist_match_text(title)
    pattern = r"[\W_]*".join(re.escape(char) for char in key)
    match = re.search(rf"{pattern}[\W_]*$" if suffix else rf"^[\W_]*{pattern}", text)
    if not match:
        return False
    neighbor = text[match.start() - 1:match.start()] if suffix else text[match.end():match.end() + 1]
    edge = key[0] if suffix else key[-1]
    return not (neighbor.isalnum() and edge.isalnum() and not _CJK.search(neighbor + edge))


def _contains_artist(text: str, artist: str) -> bool:
    """
    匹配完整署名，避免短拉丁艺名命中另一个人名的子串。
    """
    normalized = _artist_match_text(text)
    key = music_text_key(artist)
    if not key:
        return False
    pattern = r"[\W_]*".join(re.escape(char) for char in key)
    return bool(re.search(r"(?<![a-z0-9])" + pattern + r"(?![a-z0-9])", normalized))


def _resource_names(primary: MetaMusic, artists: list[str], *, album: bool = False,
                    album_suffixes: Optional[list[str]] = None,
                    titles: Optional[list[str]] = None) -> list[str]:
    """
    提取作品片段，核验双语名称并去掉已确认的首尾艺术家署名。

    :param primary: 资源自身解析出的作品与专辑证据
    :param artists: 目标艺术家的正式署名与已确认别名
    :param album: 是否额外比较资源的所属专辑名
    :param album_suffixes: 单曲尾段可剥离的已确认所属专辑名
    :param titles: 同一作品的可信名称，仅用于核验双语排版
    :return: 可用于完整名称比较的作品片段，不生成未知别名
    """
    names: list[str] = []
    artist_keys = [(item, music_text_key(item)) for item in artists if item]
    title_keys = {_music_title_key(title) for title in titles or []}
    suffix_keys = {music_text_key(item) for item in album_suffixes or []}
    for value in (primary.title, primary.album if album else None):
        if not value:
            continue
        parts = re.split(r"\s+[-|/]\s+|[;；]", value)
        # 只有可核验为所属专辑的尾段才允许剥离，未知连字符后缀仍属于作品本身。
        variants = [value]
        if len(parts) > 1 and all(music_text_key(part) in suffix_keys for part in parts[1:]):
            variants.append(parts[0])
        for part in variants:
            name = music_base_title(_TITLE_LABEL.sub("", part.strip()))
            key = _music_name_key(name, title_keys, _music_title_key)
            if not key:
                continue
            names.append(key)
            for artist, artist_key in artist_keys:
                if key.startswith(artist_key) and key != artist_key and music_artist_affix_matches(name, artist):
                    remainder = re.sub(r"^[的之]", "", key[len(artist_key):])
                    if remainder:
                        names.append(remainder)
                if key.endswith(artist_key) and key != artist_key and music_artist_affix_matches(name, artist, suffix=True):
                    names.append(key[:-len(artist_key)])
    return names


def _version_markers(text: str) -> set[str]:
    """
    识别会改变录音身份的版本标记，普通发行后缀单独处理。
    """
    normalized = normalize("NFKC", text)
    return {name for name, pattern in _VERSIONS.items() if re.search(pattern, normalized, re.I)}


def _version_dates(title: Optional[str], version: Optional[str]) -> tuple[set[int], set[date]]:
    """
    只提取明确版本字段及版本后缀中的日期，不把数字作品名或发行年份当作录制日期。
    """
    title_text = normalize("NFKC", str(title or ""))
    text = normalize("NFKC", " ".join([
        str(version or ""), *_VERSION_SUFFIX.findall(title_text), *_BARE_VERSION_SUFFIX.findall(title_text),
    ]))
    years = {int(year) for year in _VERSION_YEAR.findall(text)}
    dates: set[date] = set()
    for match in _VERSION_DATE.finditer(text):
        try:
            dates.add(date(*(int(value) for value in match.groups())))
        except ValueError:
            continue
    return years, dates


def _resource_credits_match(music: MusicInfo, meta: MetaMusic) -> bool:
    """
    资源显式客串署名必须得到目标艺术家或同一署名注释确认，不能把合作版匹配为独唱。
    """
    credits = {
        music_text_key(artist)
        for value in _FEATURED_CREDIT.findall(meta.title or "")
        for artist in MetaMusic._split_artists(value)
    }
    confirmed = {music_text_key(artist) for artist in music_artists(music)}
    confirmed.update(
        music_text_key(artist)
        for value in _FEATURED_CREDIT.findall(music.title or "")
        for artist in MetaMusic._split_artists(value)
    )
    return credits <= confirmed


def music_version_matches(music: MusicInfo, meta: MetaMusic) -> bool:
    """
    资源匹配与候选确认共用录音版本约束，不从艺术家字段推断版本。
    """
    if not _resource_credits_match(music, meta):
        return False
    target_title = music.album or music.title if music.music_type == MUSIC_ENTITY_ALBUM else music.title
    # 专辑类型描述整专版本，但单曲的所属专辑类型不能代替该录音自身的版本。
    album_versions = " ".join(music.secondary_types or []) if music.music_type == MUSIC_ENTITY_ALBUM else ""
    expected = _version_markers(f"{target_title or ''} {music.version or ''} {album_versions}")
    if expected != _version_markers(f"{meta.title or ''} {meta.version or ''}"):
        return False
    expected_years, expected_dates = _version_dates(target_title, music.version)
    actual_years, actual_dates = _version_dates(meta.title, meta.version)
    # 多个时间值可能描述区间或重发记录，不能当作唯一录制时间互斥比较。
    if len(expected_dates) == len(actual_dates) == 1 and expected_dates != actual_dates:
        return False
    return not (len(expected_years) == len(actual_years) == 1 and expected_years != actual_years)


def match_music_resource(
    music: MusicInfo,
    title: str,
    description: Optional[str] = None,
    category: Optional[str] = MediaType.MUSIC.value,
    *,
    meta: Optional[MetaMusic] = None,
) -> MusicMatch:
    """
    以作品名称为基础验证艺术家、分类和版本，并保留可供人工确认的关联候选。
    """
    if category not in (None, "", MediaType.UNKNOWN, MediaType.UNKNOWN.value, MediaType.MUSIC, MediaType.MUSIC.value):
        return MusicMatch("rejected", "category_mismatch")
    description = description or ""
    resource = meta or MetaMusic.parse_resource(title, description)
    if music_credit_conflicts(music, resource):
        return MusicMatch("rejected", "performance_mismatch")
    artists = music_artists(music)
    albums = music_titles(music, album=True)
    titles = music_titles(music)
    names = _resource_names(resource, artists, album=music.music_type == MUSIC_ENTITY_ALBUM,
                            album_suffixes=albums if music.music_type != MUSIC_ENTITY_ALBUM else None,
                            titles=titles)
    title_matched = any(music_title_matches(music, name) for name in names)
    content = f"{title} {description}"
    artist_matched = music_artist_evidence_matches(music, resource) if resource.artists or any(music_credit_values(resource).values()) \
        else any(_contains_artist(content, artist) for artist in artists)
    if not title_matched:
        album_names = _resource_names(resource, artists, titles=albums)
        if music.music_type != MUSIC_ENTITY_ALBUM and artist_matched and any(
            _music_title_key(item) in album_names
            for item in music_titles(music, album=True)
        ):
            return MusicMatch("album", "related_album")
        return MusicMatch("rejected", "title_mismatch")
    if not artists or (music.music_type != MUSIC_ENTITY_ALBUM and not music.artists):
        return MusicMatch("candidate", "target_artist_missing")
    if not artist_matched:
        return MusicMatch("candidate", "artist_unverified")
    if category not in (MediaType.MUSIC, MediaType.MUSIC.value):
        return MusicMatch("candidate", "category_unknown")
    if music.music_type == MUSIC_ENTITY_ALBUM:
        # 所属专辑只说明单曲归属，不能代替资源主标题证明整专范围。
        primary_names = _resource_names(resource, artists, titles=titles)
        if resource.track_number or (resource.album and not any(
            _music_title_key(item) in primary_names for item in titles
        )):
            return MusicMatch("candidate", "partial_album")
        if music.year and resource.year and str(music.year) != str(resource.year):
            return MusicMatch("candidate", "year_mismatch")
    if not music_version_matches(music, resource):
        return MusicMatch("candidate", "version_mismatch")
    if _EDITION.search(music.title or "") and not any(music_text_key(item) in music_text_key(content) for item in titles):
        return MusicMatch("candidate", "edition_unverified")
    return MusicMatch("exact", "matched")
