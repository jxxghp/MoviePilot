"""
本地媒体库只读目录、元数据探测及按需兼容流。只接受部署者显式提供的根目录。
"""

import hashlib
import json
import math
import shutil
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any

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
    convert: bool = Field(default=False, description="是否允许按需生成兼容流")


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


@lru_cache(maxsize=48)
def scan(root: Path, generation: int) -> tuple[Path, ...]:
    """
    按分钟合并同一目录的扫描，排除链接与隐藏目录。

    :param root: 已授权的绝对目录
    :param generation: 缓存时间桶
    :return: 按完整相对路径排序的候选
    """
    del generation
    result: list[Path] = []
    for directory, names, files in root.walk():
        names[:] = [name for name in names if not name.startswith(".")]
        result.extend(directory / name for name in files if not name.startswith(".")
                      and Path(name).suffix.lower() in _VIDEO and contained(root, directory / name))
    return tuple(sorted(result))


def inventory(root: Path) -> tuple[Path, ...]:
    """
    取得当前目录最新可见的文件集合。

    :param root: 已授权根目录
    :return: 本次扫描结果
    """
    return scan(root, int(time.monotonic() // 60))


@lru_cache(maxsize=4096)
def _nfo(path: Path, stamp: int) -> dict[str, str]:
    """
    只读取已整理的本地描述字段，禁止解析外部实体。

    :param path: 同目录描述文件
    :param stamp: 文件修改时间
    :return: 非空元数据字段
    """
    del stamp
    with path.open("rb") as handle:
        root = etree.fromstring(handle.read(1024 * 1024), etree.XMLParser(resolve_entities=False, no_network=True))
    return {key: value for key in ("title", "year", "showtitle", "plot", "season", "episode", "tmdbid", "genre")
            if (value := root.findtext(key))}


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
                return _nfo(candidate, candidate.stat().st_mtime_ns)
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
               "color_transfer:stream_tags=language,title:stream_disposition=default,forced:chapter=start_time:"
               "chapter_tags=title", "-of", "json", str(path)]
    with _SLOTS:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                check=True, timeout=12)
    return dict(json.loads(result.stdout))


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


def render(path: Path, start: float, mode: str, hdr: bool = False, length: float = SEGMENT_SECONDS) -> bytes:
    """
    限并发、时长和输出大小，按需生成单张预览或独立媒体分片。

    :param path: 已校验的原始视频
    :param start: 服务端核对过的起始秒数
    :param mode: 预览或受支持的转换档位
    :param length: 当前分片时长
    :param hdr: 是否需要映射到标准动态范围
    :return: 本次请求的数据
    """
    command = ["ffmpeg", "-nostdin", "-v", "error", *_INPUT, "-threads", "2", "-ss", str(start), "-i", str(path)]
    if mode == "preview":
        command.extend(["-frames:v", "1", "-vf", "scale=320:-2", "-f", "image2pipe", "-vcodec", "mjpeg"])
    else:
        command.extend(["-t", str(length), "-map", "0:v:0", "-map", "0:a:0?", "-threads", "2"])
        if mode in ("aac", "remux"):
            command.extend(["-c:v", "copy"])
        else:
            scale = "scale=-2:min(720\\,ih),format=yuv420p"
            if hdr:
                scale = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable,"
                         "zscale=t=bt709:m=bt709:r=tv," + scale)
            command.extend(["-vf", scale, "-c:v", "libx264", "-preset", "veryfast", "-b:v", "3500k"])
        command.extend(["-c:a", "copy"] if mode == "remux" else ["-c:a", "aac", "-ac", "2", "-b:a", "192k"])
        command.extend(["-avoid_negative_ts", "disabled", "-output_ts_offset", str(start), "-f", "mpegts"])
    command.extend(["-fs", "33554432", "pipe:1"])
    with _SLOTS:
        data = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=45).stdout
    if len(data) >= 33554432:
        raise ValueError("分片超过大小限制")
    return data
