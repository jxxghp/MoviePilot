"""
本地媒体库只读目录、元数据探测及按需兼容流。只接受部署者显式提供的根目录。
"""

import hashlib
import json
import math
import os
import shutil
import subprocess
import time
from contextlib import ExitStack
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Lock
from typing import Any, Optional

from lxml import etree
from pydantic import BaseModel, Field

from app.runtime.settings import get_runtime_setting
from app.schemas.mediaserver import MediaServerChapter, MediaServerMediaSource, MediaServerMediaStream

_VIDEO = frozenset({".mp4", ".mkv", ".m4v", ".mov", ".avi", ".webm", ".mts", ".m2ts", ".ts", ".iso", ".strm"})
_SLOTS = BoundedSemaphore(2)
# 禁止媒体容器通过外部协议发起二次请求。
_INPUT = ["-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm,mpegts,avi,mpeg,mov,mp4,m4a,3gp,3g2,mj2"]
SEGMENT_SECONDS = 6


class LocalFolder(BaseModel):
    """
    仅由部署者维护的文件夹，授权使用本实例用户主键。
    """

    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,48}$", description="库的固定标识")
    name: str = Field(min_length=1, max_length=100, description="媒体库名称")
    root: Path = Field(description="媒体文件绝对根目录")
    users: list[int] = Field(default_factory=list, description="获准访问的用户编号")
    merge_group: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,48}$", description="共享 TMDB 身份的库组")
    convert: bool = Field(default=False, description="是否允许按需生成兼容流")
    allowed_ratings: dict[int, list[str]] = Field(default_factory=dict, description="按成员编号指定允许观看的 NFO 分级")


def folders(user_id: int | None, administrator: bool = False) -> list[LocalFolder]:
    """
    每次请求重新核验目录授权。配置错误时不暴露任何目录。

    :param user_id: 当前成员编号
    :param administrator: 可信登录上下文中的管理员标记
    :return: 允许浏览的媒体库
    """
    if not user_id:
        return []
    try:
        raw = json.loads((Path(get_runtime_setting("CONFIG_PATH")) / "media-libraries.json").read_text(encoding="utf-8"))
        entries = [LocalFolder.model_validate(row, strict=False) for row in raw]
        if len({entry.id for entry in entries}) != len(entries):
            return []
        return [entry for entry in entries if (administrator or user_id in entry.users)
                and entry.root.is_absolute() and entry.root.parent != entry.root and entry.root.resolve() == entry.root]
    except (ValueError, TypeError, OSError, RuntimeError):
        return []


def identity(*values: object) -> str:
    """
    将库和条目身份压缩成不含私有路径的客户端标识。

    :param values: 参与标识的有序字段
    :return: 定长条目标识
    """
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()[:32]


def contained(root: Path, path: Path) -> bool:
    """
    拒绝软链接及非普通文件，读取流和缓存命中时再次校验。

    :param root: 已授权根目录
    :param path: 待访问的绝对文件名
    :return: 是否可以读取
    """
    try:
        return path.is_relative_to(root) and path.resolve(strict=True) == path and path.is_file()
    except (OSError, RuntimeError):
        return False


# 目录改名和增删通常更新目录时间，原地写入 NFO 或部分挂载不更新，定期重查。
_CALIBRATION_MINUTES = 15
type _Stamp = tuple[int, int, int, int, int]


def _stamp(info: os.stat_result) -> _Stamp:
    """
    文件被原子替换时，即便保留原修改时间也要识别新文件。

    :param info: 不跟随符号链接取得的属性
    :return: 设备、文件编号、修改时间、状态变更时间和大小
    """
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


@dataclass(frozen=True, slots=True)
class DirectorySnapshot:
    """
    已验证目录的直接子项，发布后只读，供同一根目录下多个库复用。

    :param stamp: 目录自身的身份和时间戳
    :param children: 非隐藏的直接子目录
    :param videos: 视频文件及其修改时间
    :param sidecars: 描述文件和海报的变更标记
    """

    stamp: _Stamp
    children: tuple[Path, ...]
    videos: dict[Path, int]
    sidecars: dict[str, _Stamp]


def _read_directory(directory: Path, stamp: _Stamp) -> DirectorySnapshot:
    """
    只枚举一层，忽略隐藏项、链接及设备文件。扫描异常时由调用者舍弃该目录。

    :param directory: 已通过边界检查的目录
    :param stamp: 枚举前的目录属性
    :return: 供后续增量比较的快照
    """
    children: list[Path] = []
    videos: dict[Path, int] = {}
    sidecars: dict[str, _Stamp] = {}
    for path in sorted(directory.iterdir()):
        if path.name.startswith("."):
            continue
        info = path.lstat()
        if S_ISDIR(info.st_mode):
            children.append(path)
        elif S_ISREG(info.st_mode):
            if path.suffix.lower() in _VIDEO:
                videos[path] = info.st_mtime_ns
            elif path.suffix.lower() in {".nfo", ".jpg", ".png"}:
                sidecars[path.name] = _stamp(info)
    return DirectorySnapshot(stamp, tuple(children), videos, sidecars)


def _directory_snapshot(directory: Path, previous: Optional[DirectorySnapshot],
                        calibrate: bool) -> Optional[DirectorySnapshot]:
    """
    每轮仅检查已知目录本身。挂载离线、访问被拒或目录替换为链接时立即排除整棵子树。

    :param directory: 本轮从根目录向下到达的路径
    :param previous: 同一路径的旧快照
    :param calibrate: 是否强制重新枚举并检查文件属性
    :return: 未变化时复用原快照，无法验证时返回空
    """
    try:
        info = directory.lstat()
        if not S_ISDIR(info.st_mode):
            return None
        stamp = _stamp(info)
        if not calibrate and previous and previous.stamp == stamp:
            return previous
        if directory.resolve(strict=True) != directory:
            return None
        current = _read_directory(directory, stamp)
        if _stamp(directory.lstat()) != stamp or directory.resolve(strict=True) != directory:
            return None
        return previous if previous == current else current
    except (OSError, RuntimeError):
        return None


class _DirectoryTree:
    """
    每个授权根目录保留最新一代，按需检查目录。不同根目录更新互不等待。
    """

    def __init__(self, root: Path):
        """
        初始化空快照和本目录专用的刷新锁。

        :param root: 授权绝对路径
        """
        self._root = root
        self._lock = Lock()
        self._generation = -1
        self._calibrated = -1
        self._directories: dict[Path, DirectorySnapshot] = {}
        self._inventory: Optional[tuple[Path, ...]] = None

    def inventory(self, generation: int) -> tuple[Path, ...]:
        """
        同一批目录只合并一次完整路径列表。

        :param generation: 来自单调时钟的分钟数
        :return: 当前可用的路径
        """
        self.read(generation)
        with self._lock:
            if self._inventory is None:
                self._inventory = tuple(sorted(path for entry in self._directories.values() for path in entry.videos))
            return self._inventory

    def read(self, generation: int) -> dict[Path, DirectorySnapshot]:
        """
        同一分钟的用户请求复用一次检查。按父子关系访问，消失的目录不会留在新快照中。

        :param generation: 来自单调时钟的分钟数
        :return: 已完整发布的目录快照
        """
        with self._lock:
            if generation <= self._generation:
                return self._directories
            full = self._calibrated < 0 or generation - self._calibrated >= _CALIBRATION_MINUTES
            pending = [self._root]
            current: dict[Path, DirectorySnapshot] = {}
            while pending:
                path = pending.pop()
                entry = _directory_snapshot(path, self._directories.get(path), full)
                if entry:
                    current[path] = entry
                    pending.extend(entry.children)
            if current != self._directories:
                self._directories = current
                self._inventory = None
            if full:
                self._calibrated = generation
            self._generation = generation
            return self._directories


@lru_cache(maxsize=12)
def scan(root: Path) -> _DirectoryTree:
    """
    以实际目录为键复用文件层快照，不保存可访问该目录的账号。

    :param root: 已授权的绝对目录
    :return: 对应目录的增量扫描器
    """
    return _DirectoryTree(root)


def inventory(root: Path) -> tuple[Path, ...]:
    """
    返回授权目录的媒体清单，供本地 STRM 复核。

    :param root: 已授权根目录
    :return: 按完整相对路径排序的媒体路径
    """
    return scan(root).inventory(int(time.monotonic() // 60))


@lru_cache(maxsize=4096)
def _nfo(path: Path, stamp: _Stamp) -> dict[str, str]:
    """
    只读取已整理的本地描述字段，禁止解析外部实体。

    :param path: 同目录描述文件
    :param stamp: 文件修改时间
    :return: 非空元数据字段
    """
    del stamp
    with path.open("rb") as handle:
        root = etree.fromstring(handle.read(1024 * 1024), etree.XMLParser(resolve_entities=False, no_network=True))
    tags = {key: value for key in ("title", "year", "showtitle", "plot", "season", "episode", "tmdbid", "showtmdbid", "genre")
            if (value := root.findtext(key))}
    if not tags.get("tmdbid"):
        ids = {entry.text.strip() for entry in root.findall("uniqueid")
               if entry.text and entry.get("type", "").casefold() == "tmdb"}
        if len(ids) == 1:
            tags["tmdbid"] = ids.pop()
    ratings = root.findall("mpaa")
    if len(ratings) == 1 and len(ratings[0]) == 0 and ratings[0].text:
        tags["mpaa"] = ratings[0].text.strip()
    return tags


def show_identity(root: Path, directory: Path) -> str:
    """
    仅从当前库内剧集目录的 TVShow 信息读取整剧编号，单集编号不能用作整剧身份。

    :param root: 允许的媒体根目录
    :param directory: 剧集目录
    :return: 整剧 TMDB 编号，缺失时为空
    """
    nfo = directory / "tvshow.nfo"
    if not contained(root, nfo):
        return ""
    try:
        return _nfo(nfo, _stamp(nfo.lstat())).get("tmdbid", "")
    except (OSError, etree.XMLSyntaxError, ValueError):
        return ""


def rating_allowed(root: Path, path: Path, allowed: set[str]) -> bool:
    """
    只信任当前版本同名 NFO 的单一分级。不得借用目录内其他影片的分级来授权。

    :param root: 已授权的媒体库目录
    :param path: 当前媒体文件
    :param allowed: 已去掉空值并规范大小写的分级集合
    :return: 当前版本是否符合家庭成员的限制
    """
    candidate = path.with_suffix(".nfo")
    if not allowed or not contained(root, candidate):
        return False
    try:
        return _nfo(candidate, _stamp(candidate.lstat())).get("mpaa", "").casefold() in allowed
    except (OSError, etree.XMLSyntaxError, ValueError):
        return False


def metadata(root: Path, path: Path) -> dict[str, str]:
    """
    优先文件同名信息，缺失时读取同目录电影信息。

    :param root: 当前库目录
    :param path: 媒体路径
    :return: 本地元数据或空映射
    """
    for candidate in (path.with_suffix(".nfo"), path.with_name("movie.nfo")):
        if contained(root, candidate):
            try:
                return _nfo(candidate, _stamp(candidate.lstat()))
            except (OSError, etree.XMLSyntaxError, ValueError):
                continue
    return {}


def artwork(root: Path, path: Path, kind: str) -> Path | None:
    """
    只读同名或同目录本地海报，剧集允许读取上级剧目录海报。

    :param root: 当前授权目录
    :param path: 索引中的文件
    :param kind: 卡片类型
    :return: 位于授权范围内的图片
    """
    names = [path.with_name(path.stem + "-poster.jpg"), path.with_name("poster.jpg"),
             path.with_name("poster.png")]
    if kind in ("Series", "Season"):
        names.append(path.parent.parent / "poster.jpg")
    if kind == "Episode":
        names.insert(0, path.with_name(path.stem + "-thumb.jpg"))
    return next((candidate for candidate in names if candidate.is_file() and contained(root, candidate)), None)


def _track(row: dict[str, Any]) -> MediaServerMediaStream:
    """
    归一化视频、音频与字幕信息，不转发可能含路径的附件。

    :param row: 探测到的原始流
    :return: 轨道数据
    """
    tags = row.get("tags", {})
    flags = row.get("disposition", {})
    dynamic_range = {"smpte2084": "PQ", "arib-std-b67": "HLG", "bt709": "SDR"}.get(row.get("color_transfer", ""))
    return MediaServerMediaStream(
        index=row.get("index"), type=row["codec_type"], codec=row.get("codec_name"),
        language=tags.get("language"), title=tags.get("title"), width=row.get("width"), height=row.get("height"),
        channels=row.get("channels"), channel_layout=row.get("channel_layout"), video_range=dynamic_range,
        is_default=bool(flags.get("default")), is_forced=bool(flags.get("forced")),
    )


@lru_cache(maxsize=512)
def _probe(path: Path, stamp: int, size: int) -> dict[str, Any]:
    """
    限时探测单一文件，文件变化后自动失效。

    :param path: 当前媒体文件
    :param stamp: 文件修订时间
    :param size: 文件字节数
    :return: 探测信息
    """
    del stamp, size
    command = ["ffprobe", "-v", "error", *_INPUT, "-show_entries",
               "format=duration,bit_rate:stream=index,codec_type,codec_name,width,height,channels,channel_layout,"
               "color_transfer,color_space,pix_fmt:stream_tags=language,title:stream_disposition=default,forced:chapter=start_time:"
               "chapter_tags=title", "-of", "json", str(path)]
    with _SLOTS:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                check=True, timeout=12)
    info = dict(json.loads(result.stdout))
    video = next((track for track in info.get("streams", []) if track.get("codec_type") == "video"), None)
    if video and video.get("color_transfer") in (None, "unknown", "unspecified"):
        if video.get("color_space", "").startswith("bt2020") or "10" in video.get("pix_fmt", ""):
            video["color_transfer"] = _frame_transfer(path)
    return info


def _frame_transfer(path: Path) -> str | None:
    """
    对只有帧级颜色标记的高位深或广色域文件限量解码，失败仍保留原轨道信息。

    :param path: 已授权视频
    :return: 首个可识别的传递特性
    """
    command = ["ffprobe", "-v", "error", *_INPUT, "-threads", "2", "-select_streams", "v:0",
               "-read_intervals", "%+#12", "-show_frames", "-show_entries", "frame=color_transfer",
               "-of", "json", str(path)]
    try:
        with _SLOTS:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    check=True, timeout=6)
        frames = json.loads(result.stdout).get("frames", [])
        return next((str(frame["color_transfer"]) for frame in frames if
                     frame.get("color_transfer") in {"smpte2084", "arib-std-b67", "bt709"}), None)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _window(raw: object, duration: int, intro: bool) -> tuple[int, int] | None:
    """
    丢弃异常时间、越界片段和不符合播控跳过范围的标记。

    :param raw: 离线检测得到的起止毫秒数
    :param duration: 原始版本时长
    :param intro: 是否为片头
    :return: 可用跳过范围或空值
    """
    if not isinstance(raw, list) or len(raw) != 2 or not all(type(value) is int for value in raw):
        return None
    start, end = raw
    if start < 0 or end > duration or not 5000 <= end - start <= 600000:
        return None
    if (intro and end > duration // 2) or (not intro and start < duration // 2):
        return None
    return start, end


def _chapter_record(source_id: str, path: Path) -> dict[str, Any]:
    """
    限制输入为配置目录下的定长版本标识。文件替换后立即使旧标记失效。

    :param source_id: 服务端生成的原始版本标识
    :param path: 受当前成员权限约束的文件
    :return: 当前文件版本的标记记录
    """
    if len(source_id) != 32 or any(char not in "0123456789abcdef" for char in source_id):
        return {}
    root = Path(get_runtime_setting("CONFIG_PATH")) / "media-chapters"
    record = root / f"{source_id}.json"
    if not contained(root, record):
        return {}
    try:
        with record.open("rb") as handle:
            raw = json.loads(handle.read(4096))
        stat = path.stat()
        if isinstance(raw, dict) and raw.get("size") == stat.st_size and raw.get("mtime_ns") == stat.st_mtime_ns:
            return raw
    except (OSError, ValueError, RecursionError):
        return {}
    return {}


def apply_detected_chapters(path: Path, original: MediaServerMediaSource) -> None:
    """
    将重复片段检测结果转换为各端已支持的命名章节，优先保留片源已有边界和片尾彩蛋。

    :param path: 已验证文件
    :param original: 仅当前请求使用的真实来源
    """
    if not original.duration_ms:
        return
    raw = _chapter_record(original.id, path)
    if not raw:
        return
    by_time = {chapter.start_ms: chapter for chapter in original.chapters}
    names = {chapter.title.strip().casefold() for chapter in original.chapters}
    kinds = (
        ("intro", "片头", {"opening", "intro", "op", "opening credits", "片头", "片头曲", "片頭"}),
        ("credits", "片尾", {"credits", "end credits", "ending", "ending credits", "ed", "outro", "片尾", "片尾曲", "片尾字幕"}),
    )
    for key, title, aliases in kinds:
        window = _window(raw.get(key), original.duration_ms, key == "intro")
        if not window or names & aliases:
            continue
        start, end = window
        if any(start <= ms < end for ms in by_time):
            continue
        by_time[start] = MediaServerChapter(start_ms=start, title=title)
        by_time.setdefault(end, MediaServerChapter(start_ms=end, title="正片" if key == "intro" else "片尾结束"))
    original.chapters = [by_time[ms] for ms in sorted(by_time)]


def source(path: Path, source_id: str) -> MediaServerMediaSource:
    """
    提取版本、音轨、章节，缺少探测工具时仍提供原画。

    :param path: 已复核的文件
    :param source_id: 媒体版本标识
    :return: 只包含文件名的版本说明
    """
    stat = path.stat()
    info = MediaServerMediaSource(id=source_id, container=path.suffix[1:].lower(), size=stat.st_size, name=path.stem)
    if info.container in ("strm", "iso"):
        return info
    try:
        raw = _probe(path, stat.st_mtime_ns, stat.st_size)
        fmt = raw.get("format", {})
        info.duration_ms = int(float(fmt.get("duration") or 0) * 1000) or None
        info.bitrate = int(fmt.get("bit_rate") or 0) or None
        info.streams = [_track(row) for row in raw.get("streams", [])
                        if row.get("codec_type") in {"video", "audio", "subtitle"}]
        info.chapters = [MediaServerChapter(start_ms=int(float(row["start_time"]) * 1000),
                                            title=row.get("tags", {}).get("title", ""))
                         for row in raw.get("chapters", [])[:500]]
    except (OSError, ValueError, TypeError, KeyError, OverflowError, subprocess.SubprocessError):
        pass
    return info


@lru_cache(maxsize=4)
def _ffmpeg_capabilities(binary: str, stamp: int) -> frozenset[str]:
    """
    读取当前可执行文件编入的编码器和滤镜。替换程序后自动重新检查。

    :param binary: 已定位的 FFmpeg 路径
    :param stamp: 程序最后修改时间
    :return: 可用于兼容播放的能力名称
    """
    del stamp
    names = set()
    with _SLOTS:
        for option in ("-encoders", "-filters"):
            result = subprocess.run(
                [binary, "-nostdin", "-hide_banner", option], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, check=True, timeout=5,
            )
            for line in result.stdout.decode("utf-8", errors="replace").splitlines():
                columns = line.split()
                if len(columns) > 1:
                    names.add(columns[1])
    return frozenset(names)


def conversion_capabilities() -> frozenset[str]:
    """
    探测失败时只保留直接播放，不对客户端承诺不能生成的格式。

    :return: 当前服务器可以使用的编码器和滤镜
    """
    binary = shutil.which("ffmpeg")
    if not binary:
        return frozenset()
    try:
        return _ffmpeg_capabilities(binary, Path(binary).stat().st_mtime_ns)
    except (OSError, subprocess.SubprocessError):
        return frozenset()


def compatible(original: MediaServerMediaSource) -> list[MediaServerMediaSource]:
    """
    为可转换视频列出副本，原画始终在前。保留原视频的版本只针对普通 H.264。

    :param original: 经过探测的源信息
    :return: 可按需生成的兼容版本
    """
    video = next((track for track in original.streams if track.type == "video"), None)
    if not video or not 0 < (original.duration_ms or 0) <= 43200000:
        return []
    features = conversion_capabilities()
    if not features:
        return []
    audio = next((track for track in original.streams if track.type == "audio"), None)
    options: list[tuple[str, str]] = []
    hdr = video.video_range in {"HLG", "PQ"}
    if video.codec == "h264" and not hdr and 0 < (original.bitrate or 0) < 16000000:
        if not audio or audio.codec == "aac":
            options.append(("remux", "仅转换封装 · 保留音画"))
        elif "aac" in features:
            options.append(("aac", "保留视频 · AAC 音频"))
    required = {"libx264", "scale", "format", "aac"}
    if hdr:
        required.update({"zscale", "tonemap"})
    if required <= features:
        options.append(("auto", "自适应 · 480p / 720p"))
        options.append(("720", "兼容 720p · H.264 + AAC"))
    return [MediaServerMediaSource(id=f"{original.id}_{profile}", name=name, container="hls",
                                   duration_ms=original.duration_ms, chapters=original.chapters)
            for profile, name in options]


@lru_cache(maxsize=48)
def boundaries(path: Path, stamp: int, duration: int, copy_video: bool) -> tuple[float, ...]:
    """
    保留视频时必须从关键帧开始。限时探测，失败时不输出无法独立解码的片段。

    :param path: 已校验的源文件
    :param stamp: 文件变更标识
    :param duration: 媒体总毫秒数
    :param copy_video: 是否直接复制视频
    :return: 含起点和终点的分片时间表
    """
    del stamp
    if not copy_video:
        return (*range(0, math.ceil(duration / 1000), SEGMENT_SECONDS), duration / 1000)
    command = ["ffprobe", "-v", "error", *_INPUT, "-threads", "2", "-skip_frame", "nokey",
               "-select_streams", "v:0", "-show_frames", "-show_entries", "frame=best_effort_timestamp_time",
               "-of", "csv=p=0", str(path)]
    with _SLOTS:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                check=True, timeout=25)
    points = [0.0]
    for line in result.stdout.splitlines():
        if not line[:1].isdigit():
            continue
        stamp_seconds = float(line.split(b",", 1)[0])
        if points[-1] + SEGMENT_SECONDS <= stamp_seconds < duration / 1000 - 0.25:
            points.append(stamp_seconds)
    points.append(duration / 1000)
    if max(end - start for start, end in zip(points, points[1:])) > 15:
        raise ValueError("关键帧间隔过长")
    return tuple(points)


def playlist(url: str, points: tuple[float, ...]) -> bytes:
    """
    生成可按时间寻址的同源点播清单。每个分片单独经过资源鉴权。

    :param url: 不含身份凭据的相对地址
    :param points: 含起点与终点的时间表
    :return: 播放列表
    """
    lengths = [end - start for start, end in zip(points, points[1:])]
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{math.ceil(max(lengths))}",
             "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for index, seconds in enumerate(lengths):
        lines.extend([f"#EXTINF:{seconds:.6f},", f"{url}&segment={index}.ts"])
    return ("\n".join([*lines, "#EXT-X-ENDLIST", ""])).encode()


def master_playlist(url: str) -> bytes:
    """
    提供两档对齐的 ABR 清单，不包含令牌和物理路径。

    :param url: 已核验的同源相对地址
    :return: 由播放器按带宽切换的主清单
    """
    return ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n"
            f"#EXT-X-STREAM-INF:BANDWIDTH=4800000,AVERAGE-BANDWIDTH=3850000\n{url}&quality=720.m3u8\n"
            f"#EXT-X-STREAM-INF:BANDWIDTH=1900000,AVERAGE-BANDWIDTH=1400000\n{url}&quality=480.m3u8\n").encode()


class BurnTrack(BaseModel):
    """
    由服务端枚举的字幕轨，客户端不能传递文件名、滤镜或轨道编号。
    """

    title: str
    path: Path
    index: int | None = None
    bitmap: bool = False

    @property
    def profile(self) -> str:
        """
        绑定当前文件和字幕轨道。文件改名或切集后不能沿用同一档位标识。

        :return: 可公开的短标识
        """
        return "burn" + identity(self.path.name, self.index)[:12]


_SIDECAR_FORMATS = {".srt": "srt", ".ass": "ass", ".ssa": "ass", ".vtt": "webvtt"}
_CAPTION_LIMIT = 8 * 1024 * 1024


def burn_tracks(path: Path, source_info: MediaServerMediaSource, sidecars: list[Path]) -> list[BurnTrack]:
    """
    按本机滤镜能力列出可单独手选的内封和外挂字幕，限制异常目录返回量。

    :param path: 播放版本的原始文件
    :param source_info: 已探测轨道信息
    :param sidecars: 同目录、已授权且与视频匹配的字幕
    :return: 当前版本允许烧录的字幕
    """
    features = conversion_capabilities()
    can_text = {"ass", "setpts"} <= features
    tracks = []
    if can_text:
        for candidate in sidecars:
            if candidate.suffix.lower() in _SIDECAR_FORMATS and candidate.stat().st_size <= _CAPTION_LIMIT:
                tracks.append(BurnTrack(title=candidate.name, path=candidate))
    for track in source_info.streams:
        if track.type != "subtitle" or track.index is None or track.index < 0:
            continue
        bitmap = track.codec in {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}
        if bitmap and "overlay" not in features:
            continue
        if not bitmap and (not can_text or track.codec not in {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}):
            continue
        label = track.title or track.language or track.codec
        tracks.append(BurnTrack(title=f"内封 {track.index} · {label}", path=path, index=track.index, bitmap=bitmap))
    return tracks[:32]


@lru_cache(maxsize=8)
def _captions(path: Path, index: int | None, stamp: int, size: int) -> bytes:
    """
    将已授权字幕强制按指定格式转成 ASS。原始文件名不会进入滤镜表达式。

    :param path: 视频或匹配的独立字幕
    :param index: 内封轨道，外挂时为空
    :param stamp: 文件修订时间
    :param size: 文件大小
    :return: 限长的 ASS 字幕数据
    """
    del stamp
    if index is None and size > _CAPTION_LIMIT:
        raise ValueError("外挂字幕过大")
    options = _INPUT if index is not None else [
        "-protocol_whitelist", "file", "-f", _SIDECAR_FORMATS[path.suffix.lower()],
    ]
    command = ["ffmpeg", "-nostdin", "-v", "error", *options, "-i", str(path),
               "-map", f"0:{index}" if index is not None else "0:s:0",
               "-c:s", "ass", "-f", "ass", "-fs", str(_CAPTION_LIMIT), "pipe:1"]
    data = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=20).stdout
    if len(data) >= _CAPTION_LIMIT or b"Dialogue:" not in data:
        raise ValueError("无法转换字幕")
    return data


def _video_options(mode: str, hdr: bool, start: float, burn: BurnTrack | None) -> list[str]:
    """
    两个码率的分片从同一时间点独立编码。字幕按原片时间轴合成。

    :param mode: 编码档位
    :param hdr: 是否需要映射至 SDR
    :param start: 当前分片起始秒数
    :param burn: 可选字幕
    :return: FFmpeg 输出视频参数
    """
    if mode in ("aac", "remux"):
        return ["-map", "0:v:0", "-c:v", "copy"]
    low = mode == "480"
    height, rate, peak = (480, 1150, 1400) if low else (720, 3500, 4000)
    filters = []
    if hdr:
        filters.append("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable,"
                       "zscale=t=bt709:m=bt709:r=tv")
    filters.append(f"scale=-2:min({height}\\,trunc(ih/2)*2),format=yuv420p")
    if burn and not burn.bitmap:
        filters.append(f"setpts=PTS+{start}/TB,ass=captions.ass,setpts=PTS-{start}/TB")
    if burn and burn.bitmap:
        graph = f"[0:v:0][0:{burn.index}]overlay=eof_action=pass," + ",".join(filters) + "[out]"
        options = ["-filter_complex", graph, "-map", "[out]"]
    else:
        options = ["-map", "0:v:0", "-vf", ",".join(filters)]
    return [*options, "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{rate}k",
            "-maxrate", f"{peak}k", "-bufsize", f"{peak * 2}k"]


def render(path: Path, start: float, mode: str, hdr: bool = False, length: float = SEGMENT_SECONDS,
           burn: BurnTrack | None = None) -> bytes:
    """
    限并发、时长和输出大小，按需生成单张预览或独立媒体分片。

    :param path: 已校验的原始视频
    :param start: 服务端核对过的起始秒数
    :param mode: 预览或受支持的转换档位
    :param length: 当前分片时长
    :param hdr: 是否需要映射到标准动态范围
    :param burn: 需要合成到画面的已授权字幕
    :return: 本次请求的数据
    """
    command = ["ffmpeg", "-nostdin", "-v", "error", *_INPUT, "-threads", "2", "-ss", str(start), "-i", str(path)]
    if mode == "preview":
        command.extend(["-frames:v", "1", "-vf", "scale=320:-2", "-f", "image2pipe", "-vcodec", "mjpeg"])
    else:
        command.extend(["-t", str(length), *_video_options(mode, hdr, start, burn), "-map", "0:a:0?", "-threads", "2"])
        command.extend(["-c:a", "copy"] if mode == "remux" else ["-c:a", "aac", "-ac", "2", "-b:a", "192k"])
        command.extend(["-avoid_negative_ts", "disabled", "-output_ts_offset", str(start), "-f", "mpegts"])
    command.extend(["-fs", "33554432", "pipe:1"])
    with _SLOTS, ExitStack() as stack:
        directory = None
        if burn and not burn.bitmap:
            stat = burn.path.stat()
            captions = _captions(burn.path, burn.index, stat.st_mtime_ns, stat.st_size)
            directory = stack.enter_context(TemporaryDirectory(prefix="mp-captions-"))
            (Path(directory) / "captions.ass").write_bytes(captions)
        data = subprocess.run(command, cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              check=True, timeout=45).stdout
    if len(data) >= 33554432:
        raise ValueError("分片超过大小限制")
    return data
