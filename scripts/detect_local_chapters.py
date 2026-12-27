"""
按季对比自有库多集重复画面，离线生成与原始版本绑定的片头片尾候选。

只使用受授权的本机媒体和配置目录。默认预览，写入必须显式提供 --write。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.adapters.system import locallibrary as files
from app.api.dependencies.locallibrary import LocalLibrary
from app.runtime.settings import get_runtime_setting
from app.schemas.token import TokenPayload

# 每秒取一幅 16 × 8 灰度图。候选必须有至少二十秒连续内容和足够多的不同画面。
_PIXELS = 128
_MIN_SECONDS = 20
_MAX_WINDOW = 360
Frame = tuple[int, int]
Interval = tuple[int, int]


@dataclass(frozen=True)
class Sample:
    """
    一个真实文件版本的短窗视觉特征，时间均以秒计。

    :ivar episode: 同一分集的所有文件共用的条目标识
    :ivar source: 真实原画版本标识
    :ivar path: 已核验的媒体路径，仅在进程内使用
    :ivar size: 文件字节数
    :ivar mtime_ns: 文件修改时间的纳秒值
    :ivar head: 文件开头的灰度特征
    :ivar tail: 文件末尾的灰度特征
    :ivar tail_start: 尾部采样起点相对文件开头的位置
    """

    episode: str
    source: str
    path: Path
    size: int
    mtime_ns: int
    head: list[Frame]
    tail: list[Frame]
    tail_start: int


def _frame(pixels: bytes) -> Frame:
    """
    用相对亮度模式和均值表示一幅图。丢弃黑场、白场和对比度过低的画面。

    :param pixels: 固定尺寸的灰度像素
    :return: 亮度模式和均值，模式零不可匹配
    """
    mean = sum(pixels) // _PIXELS
    bits = sum(1 << index for index, pixel in enumerate(pixels) if pixel > mean)
    if max(pixels) - min(pixels) < 28 or not 12 <= bits.bit_count() <= _PIXELS - 12:
        return 0, 0
    return bits, mean


def _sample_window(path: Path, start: int, length: int) -> list[Frame]:
    """
    仅读取授权文件的首个非封面视频流，不加载字幕或音频，限制解码时间和输出帧数。

    :param path: 已验证的本地普通文件
    :param start: 采样起点秒数
    :param length: 采样窗口秒数
    :return: 逐秒的视觉特征
    """
    command = [
        "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mpegts,avi,mpeg",
        "-threads", "2", "-ss", str(start), "-i", str(path), "-t", str(length), "-map", "0:V:0",
        "-an", "-sn", "-dn", "-vf", "fps=1,scale=16:8:flags=area,format=gray", "-frames:v", str(length),
        "-threads", "1", "-f", "rawvideo", "pipe:1",
    ]
    result = subprocess.run(command, check=True, timeout=180, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if len(result.stdout) != length * _PIXELS:
        raise ValueError("采样窗口不完整")
    return [_frame(result.stdout[i:i + _PIXELS]) for i in range(0, len(result.stdout), _PIXELS)]


def _sample(root: Path, episode: str, source: str, path: Path) -> Optional[Sample]:
    """
    采样时核对目录边界。跳过链接、远端占位、原盘及无法确定时长的条目。

    :param root: 获准读取的媒体根目录
    :param episode: 当前分集条目标识
    :param source: 原始源标识
    :param path: 索引发现的本地媒体
    :return: 版本采样，输入不适用时为空
    """
    if not files.contained(root, path) or path.suffix.lower() in {".strm", ".iso"}:
        return None
    info = path.stat()
    duration = (files.source(path, source).duration_ms or 0) // 1000
    window = min(_MAX_WINDOW, duration // 4)
    if window < _MIN_SECONDS + 3:
        return None
    start = duration - window
    head = _sample_window(path, 0, window)
    if not files.contained(root, path):
        return None
    tail = _sample_window(path, start, window)
    return Sample(episode, source, path, info.st_size, info.st_mtime_ns, head, tail, start)


def _similar(first: Frame, second: Frame) -> bool:
    """
    同时限制明暗偏差和像素分布差异，排除不可辨识的画面。

    :param first: 目标帧
    :param second: 参考帧
    :return: 是否可能为同一画面
    """
    return bool(first[0] and second[0] and abs(first[1] - second[1]) <= 20
                and (first[0] ^ second[0]).bit_count() <= 16)


def _moving(frames: list[Frame]) -> bool:
    """
    要求至少十幅不同画面，并在多个时间点有明显运动。静态台标和缓慢闪烁不足以确认。

    :param frames: 已按顺序匹配的帧
    :return: 是否有足够的画面变化
    """
    transitions = sum((a[0] ^ b[0]).bit_count() >= 18 for a, b in zip(frames, frames[1:]))
    return len({frame[0] for frame in frames}) >= 10 and transitions >= max(8, len(frames) // 4)


def _runs(left: list[Frame], right: list[Frame], offset: int, intro: bool) -> list[Interval]:
    """
    从固定时差的共同画面提取连续区间。允许一秒剪辑噪声，拒绝被采样窗内缘截断的候选。

    :param left: 当前分集
    :param right: 同季的另一分集
    :param offset: 两个采样窗口之间的帧序号差
    :param intro: 是否在片头窗口
    :return: 当前集窗口内共同片段的起止秒数
    """
    groups: list[list[int]] = []
    for i in range(max(0, -offset), min(len(left), len(right) - offset)):
        if not _similar(left[i], right[i + offset]):
            continue
        if not groups or i - groups[-1][-1] > 2:
            groups.append([])
        groups[-1].append(i)
    matches = []
    for group in groups:
        start, end = group[0], group[-1]
        if end - start < _MIN_SECONDS or len(group) < (end - start + 1) * 0.9:
            continue
        if intro and (end == len(left) - 1 or end + offset == len(right) - 1):
            continue
        if not intro and (start == 0 or start + offset == 0):
            continue
        if _moving([left[i] for i in group]) and _moving([right[i + offset] for i in group]):
            matches.append((start, end))
    return matches


def _pair(left: list[Frame], right: list[Frame], intro: bool) -> Optional[Interval]:
    """
    先按时差统计匹配票数，再检查连续性。多个不同的重复片段无法区分时放弃判断。

    :param left: 当前分集
    :param right: 同季另一集
    :param intro: 是否在片头窗口
    :return: 单一共同区间，或无可靠匹配
    """
    votes = Counter(j - i for i in range(0, len(left), 2) for j, frame in enumerate(right)
                    if _similar(left[i], frame))
    intervals = [interval for offset, count in votes.most_common(6) if count >= 8
                 for interval in _runs(left, right, offset, intro)]
    return _agree(intervals)


def _agree(intervals: list[Interval]) -> Optional[Interval]:
    """
    仅接受首尾偏差均不超过两秒的结果，取交集保护相邻剧情。

    :param intervals: 重复片段候选
    :return: 收紧后的共同区间
    """
    if not intervals:
        return None
    starts, ends = zip(*intervals)
    start, end = max(starts), min(ends)
    if start - min(starts) > 2 or max(ends) - end > 2 or end - start < _MIN_SECONDS:
        return None
    return start, end


def _detect(current: Sample, peers: list[Sample]) -> dict:
    """
    至少由另外两集独立确认。每个分集只投一次票，不把多版本视为不同的集。

    :param current: 待处理的真实版本
    :param peers: 同季其他集的样本
    :return: 以毫秒表示的起止区间，不含未匹配字段
    """
    others: dict[str, Sample] = {}
    for peer in peers:
        if peer.episode != current.episode:
            others.setdefault(peer.episode, peer)
        if len(others) == 5:
            break
    result = {}
    if len(others) < 2:
        return result
    for key, base in (("intro", 0), ("credits", current.tail_start)):
        intro = key == "intro"
        votes = []
        for peer in others.values():
            hit = _pair(current.head if intro else current.tail, peer.head if intro else peer.tail, intro)
            if hit:
                votes.append(hit)
        interval = _agree(votes) if len(votes) >= 2 else None
        if interval:
            result[key] = [(base + value) * 1000 for value in interval]
    return result


def _publish(directory: Path, source: str, payload: dict) -> None:
    """
    在可信配置目录内独占创建临时文件，再原子替换候选。拒绝目录和目标文件软链接。

    :param directory: 独立的配置目录
    :param source: 原始版本编号
    :param payload: 长度、修改时间和跳过区间
    """
    if not re.fullmatch(r"[0-9a-f]{32}", source):
        raise ValueError("非法版本编号")
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.resolve(strict=True) != directory or not directory.is_dir():
        raise ValueError("无效的章节目录")
    target = directory / (source + ".json")
    if target.is_symlink():
        raise ValueError("拒绝写入链接")
    temporary = directory / (uuid.uuid4().hex + ".tmp")
    with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as handle:
        try:
            handle.write(json.dumps(payload, sort_keys=True).encode())
            handle.flush()
            os.fsync(handle.fileno())
        except OSError:
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def _process(samples: list[Sample], root: Path, output: Optional[Path]) -> int:
    """
    每季独立匹配，并在发布之前再次核对文件修订。

    :param samples: 同一季的所有可用样本
    :param root: 授权目录
    :param output: 写入目录，省略仅预览
    :return: 有可靠片段的版本数
    """
    count = 0
    for sample in samples:
        marks = _detect(sample, samples)
        if not marks or not files.contained(root, sample.path):
            continue
        stat = sample.path.stat()
        if (stat.st_size, stat.st_mtime_ns) != (sample.size, sample.mtime_ns):
            continue
        payload = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, **marks}
        if output:
            _publish(output, sample.source, payload)
        print(json.dumps({"source": sample.source, **payload}, sort_keys=True))
        count += 1
    return count


def _scan(library: LocalLibrary, folder: files.LocalFolder, output: Optional[Path]) -> int:
    """
    从实际索引分组，只处理所选目录中至少有三集的正季。

    :param library: 按成员筛选后的索引
    :param folder: 要分析的授权库
    :param output: 可选配置输出目录
    :return: 识别成功的版本数
    """
    seasons = defaultdict(list)
    for item_id, item in library.items.items():
        if (item.item_type == "Episode" and item.season_id and (item.season_number or 0) > 0
                and folder.id in library.membership[item_id] and item_id in library.paths):
            seasons[item.season_id].append(item_id)
    count = 0
    for episodes in seasons.values():
        if len(episodes) < 3:
            continue
        samples = []
        for episode in episodes:
            for source, path in library.paths[episode].items():
                if library.source_folder(source).id != folder.id:
                    continue
                try:
                    sample = _sample(folder.root, episode, source, path)
                except (OSError, ValueError, subprocess.SubprocessError):
                    print(f"采样失败，已跳过版本 {source}", file=sys.stderr)
                    continue
                if sample:
                    samples.append(sample)
        count += _process(samples, folder.root, output)
    return count


def main(argv: Optional[list[str]] = None) -> int:
    """
    运行一次离线批处理。目录必须在配置中明确授权给指定成员。

    :param argv: 命令选项
    :return: 成功返回零，配置或写入失败返回二
    """
    parser = argparse.ArgumentParser(description="对比同季多集画面，预览重复片头和片尾")
    parser.add_argument("--user-id", required=True, type=int, help="目录明确授权的成员编号")
    parser.add_argument("--library", required=True, help="要分析的本地库编号")
    parser.add_argument("--write", action="store_true", help="写入配置目录，默认只打印预览")
    args = parser.parse_args(argv)
    try:
        config = Path(os.environ.get("CONFIG_DIR", ""))
        if (not config.is_absolute() or config.resolve() != config or not config.is_dir()
                or config != Path(get_runtime_setting("CONFIG_PATH")) or args.user_id <= 0):
            raise ValueError("配置路径或成员编号无效")
        library = LocalLibrary(TokenPayload(sub=args.user_id, super_user=False), history=False)
        folder = next((entry for entry in library.folders if entry.id == args.library), None)
        directory = config / "media-chapters"
        if not folder or any(directory.is_relative_to(entry.root) or entry.root.is_relative_to(directory)
                             for entry in library.folders):
            raise ValueError("库未授权或配置目录与媒体目录重叠")
        count = _scan(library, folder, directory if args.write else None)
        print(f"{'写入' if args.write else '预览'} {count} 个媒体版本", file=sys.stderr)
        return 0
    except (ValueError, OSError):
        print("请检查 CONFIG_DIR、目录授权和写入权限。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
