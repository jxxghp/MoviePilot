"""
手动整理历史的 HTTP 适配辅助函数。
"""

from typing import Any, Optional

from app.application.history import ManualTransferHistory
from app.schemas.transfer import ManualTransferItem

_EPISODE_RULE_ATTRS = ("episode_format", "episode_detail", "episode_offset", "episode_part")


def _parse_history_season(seasons: Any) -> Optional[int]:
    """
    将整理历史保存的季号文本解析为季号。

    :param seasons: 整理历史保存的季号或季范围文本
    :return: 解析出的季号，缺失或不合法时返回 None
    """
    if not seasons:
        return None
    try:
        return int(str(seasons).replace("S", ""))
    except ValueError:
        return None


def _parse_history_episodes(episodes: Any) -> Optional[str]:
    """
    将整理历史保存的集号文本解析为指定集数明细。

    :param episodes: 整理历史保存的集号或集范围文本
    :return: 逗号分隔的集数明细，缺失或不合法时返回 None
    """
    if not episodes:
        return None
    text = str(episodes)
    if "-" not in text:
        return text.replace("E", "")
    parts = text.split("-")
    if len(parts) != 2:
        return None
    try:
        episode_start = int(parts[0].replace("E", ""))
        episode_end = int(parts[1].replace("E", ""))
    except ValueError:
        return None
    if episode_end < episode_start:
        return None
    return ",".join(str(episode) for episode in range(episode_start, episode_end + 1))


def restore_manual_transfer_history_metadata(
    transer_item: ManualTransferItem, history: ManualTransferHistory,
) -> None:
    """
    使用单条历史还原媒体身份及合并集范围，保留未提供字段的用户输入。
    """
    history_type = getattr(history, "type", None)
    transer_item.type_name = history_type if history_type else transer_item.type_name
    transer_item.media_source = (
        getattr(history, "media_source", None) or transer_item.media_source
    )
    transer_item.media_id = (
        getattr(history, "media_id", None) or transer_item.media_id
    )
    transer_item.music_type = (
        getattr(history, "music_type", None) or transer_item.music_type
    )
    season = _parse_history_season(getattr(history, "seasons", None))
    if season is not None:
        transer_item.season = season
    transer_item.episode_group = (
        getattr(history, "episode_group", None) or transer_item.episode_group
    )
    if any(getattr(history, attr, None) for attr in _EPISODE_RULE_ATTRS):
        for attr in _EPISODE_RULE_ATTRS:
            value = getattr(history, attr, None)
            if value:
                setattr(transer_item, attr, value)
    else:
        episode_detail = _parse_history_episodes(getattr(history, "episodes", None))
        if episode_detail is not None:
            transer_item.episode_detail = episode_detail
