"""
本地媒体扫描与播放共享的音频类型及字幕文件名规则，避免扫描进程加载 HTTP 播放服务。
"""

import re
from pathlib import Path

_AUDIO_EXTENSIONS = frozenset(
    {
        ".aac", ".ac3", ".aif", ".aifc", ".aiff", ".alac", ".amr", ".ape", ".caf", ".dff",
        ".dsf", ".flac", ".m4a", ".m4b", ".m4p", ".mid", ".midi", ".mka", ".mp3", ".mpc",
        ".oga", ".ogg", ".opus", ".pcm", ".tak", ".tta", ".wav", ".wma", ".wv",
    }
)


def _is_matching_subtitle(video_path: Path, subtitle_path: Path) -> bool:
    """
    判断字幕是否与视频使用相同的基础文件名。

    :param video_path: 视频或 STRM 文件路径
    :param subtitle_path: 候选字幕文件路径
    :return: 字幕名与视频名完全相同或仅附加语言/标记时返回 True
    """
    video_stem = video_path.stem.casefold()
    subtitle_stem = subtitle_path.stem.casefold()
    if subtitle_stem == video_stem:
        return True
    if not subtitle_stem.startswith(video_stem):
        return False
    suffix = subtitle_stem[len(video_stem) :]
    if not suffix or suffix[0] not in "._-":
        return False
    parts = re.split(r"[._-]+", suffix[1:])
    flags = {"cc", "forced", "hi", "sdh"}
    return bool(
        parts
        and (re.fullmatch(r"[a-z]{2,3}", parts[0]) or parts[0] in flags)
        and all(re.fullmatch(r"[a-z0-9]{2,8}", part) for part in parts[1:])
    )


def _is_audio_path(path: Path) -> bool:
    """
    根据媒体条目的扩展名判断其是否属于受支持的本地音频格式。

    :param path: 媒体或 STRM 文件路径
    :return: 扩展名属于音频集合时返回 True
    """
    return path.suffix.casefold() in _AUDIO_EXTENSIONS
