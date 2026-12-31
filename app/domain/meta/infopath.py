"""
从文件路径逐级提取媒体名称、季集和资源信息。
"""

from typing import Optional

import regex as re

from app.domain.meta.metabase import MetaBase
from app.foundation import text as text_tools

AUXILIARY_CN_STEM_FULLMATCH_RE = re.compile(
    r"^(双语|字幕|特效|内封|外挂|官译|简体|繁体|繁中|简中|中英|简英|多语|"
    r"国英|台粤|音轨|评论|国配|台配|粤语|韩语|日语|杜比|全景声|无损|中字|"
    r"国语|原声)+$"
)
PARENT_LATIN_TITLE_RE = re.compile(r"[A-Za-z]{2,}")
SEASON_EPISODE_CN_RE = re.compile(r"[第共]\s*[0-9一二三四五六七八九十百零]+\s*[季集话話]")
# 多盘原盘的盘片目录标记，与整理阶段的盘片目录识别共用同一套规则。
DISC_FOLDER_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:disc|disk|dvd|cd)[\s._-]*0*(\d{1,3})(?:[^A-Za-z0-9]|$)",
    re.IGNORECASE,
)
SEASON_DISC_FOLDER_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])S\d{1,3}D0*(\d{1,3})(?:[^A-Za-z0-9]|$)",
    re.IGNORECASE,
)


def normalize_disc_folder_name(value: Optional[str]) -> Optional[str]:
    """
    从盘片目录名或分段标记中提取盘号并规范名称。

    :param value: 待识别的盘片目录名或分段标记；可为空
    :return: Disc N 格式的盘片名；无匹配时返回 None
    """
    if not value:
        return None
    match = DISC_FOLDER_RE.search(value) or SEASON_DISC_FOLDER_RE.search(value)
    return f"Disc {int(match.group(1))}" if match else None


def should_use_parent_title_for_file_stem(
    stem: str, parent_dir_name: str, file_meta: MetaBase
) -> bool:
    """
    文件名（无后缀）是否仅为简繁体/字幕/特效等辅助说明，应改用父目录标题识别。
    要求：
    - stem 纯中文且能被辅助关键词完全覆盖（无残留有意义汉字）
    - 父目录含拉丁字母，避免纯中文资源目录误把正片中文名当标签清空。
    """
    if not file_meta.isfile or not stem or not parent_dir_name:
        return False
    if file_meta.media_source and file_meta.media_id:
        return False
    if not PARENT_LATIN_TITLE_RE.search(parent_dir_name):
        return False
    if not text_tools.is_all_chinese(stem):
        return False
    if len(stem) > 16:
        return False
    if not AUXILIARY_CN_STEM_FULLMATCH_RE.match(stem):
        return False
    if SEASON_EPISODE_CN_RE.search(stem):
        return False
    return True


def clear_parsed_title_for_parent_merge(meta: MetaBase) -> None:
    """
    在父目录合并前清理会干扰二次识别的标题字段。
    """
    meta.cn_name = None
    meta.en_name = None
    meta.original_name = None
