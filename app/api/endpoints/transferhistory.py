"""
手动整理历史批次的 HTTP 适配辅助函数。
"""

from collections.abc import Sequence
from typing import Any, List, Optional

from app.application.history import ManualTransferHistory, TransferHistoryLookupService
from app.runtime.log import logger
from app.schemas.file import FileItem
from app.schemas.transfer import ManualTransferItem

_EPISODE_RULE_ATTRS = ("episode_format", "episode_detail", "episode_offset", "episode_part")


def _common_history_value(
    histories: Sequence[ManualTransferHistory], attribute: str,
) -> Any:
    """
    返回一组整理历史中完全一致的非空字段值。
    """
    values = [getattr(history, attribute, None) for history in histories]
    nonempty_values = [value for value in values if value is not None and value != ""]
    if not nonempty_values or len(nonempty_values) != len(values):
        return None
    first_value = nonempty_values[0]
    return first_value if all(value == first_value for value in nonempty_values) else None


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


def restore_manual_transfer_history_batch(
    transer_item: ManualTransferItem,
    history_query: TransferHistoryLookupService,
) -> tuple[List[FileItem], bool, Optional[str], Optional[str], Optional[str]]:
    """
    还原多选历史的源文件集合与可安全复用的共同媒体身份、季集编号及下载上下文。
    """
    histories = []
    src_fileitems = []
    for logid in transer_item.logids or []:
        history = history_query.get(logid)
        if not history:
            return [], False, None, None, f"整理记录不存在，ID：{logid}"
        histories.append(history)
        source_payload = (
            history.dest_fileitem
            if history.status and history.mode and "move" in history.mode
            else history.src_fileitem
        )
        if not source_payload:
            return [], False, None, None, f"整理记录缺少文件信息，ID：{logid}"
        src_fileitems.append(FileItem.model_validate(source_payload))

    force = bool(histories) and all(bool(history.status) for history in histories)
    downloader = None
    download_hash = None
    if transer_item.from_history and histories:
        transer_item.type_name = (
            _common_history_value(histories, "type") or transer_item.type_name
        )
        transer_item.media_source = (
            _common_history_value(histories, "media_source")
            or transer_item.media_source
        )
        transer_item.media_id = (
            _common_history_value(histories, "media_id") or transer_item.media_id
        )
        transer_item.music_type = (
            _common_history_value(histories, "music_type")
            or transer_item.music_type
        )
        transer_item.episode_group = (
            _common_history_value(histories, "episode_group")
            or transer_item.episode_group
        )
        season = _parse_history_season(_common_history_value(histories, "seasons"))
        if season is not None:
            transer_item.season = season
        if any(
            getattr(history, attr, None)
            for history in histories
            for attr in _EPISODE_RULE_ATTRS
        ):
            for attr in _EPISODE_RULE_ATTRS:
                value = _common_history_value(histories, attr)
                if value:
                    setattr(transer_item, attr, value)
        else:
            episode_detail = _parse_history_episodes(
                _common_history_value(histories, "episodes")
            )
            if episode_detail is not None:
                transer_item.episode_detail = episode_detail
        downloader = _common_history_value(histories, "downloader")
        download_hash = _common_history_value(histories, "download_hash")
    logger.info("手动整理历史批次还原 %s 个源文件", len(src_fileitems))
    return src_fileitems, force, downloader, download_hash, None


def restore_manual_transfer_history_metadata(
    transer_item: ManualTransferItem, history: ManualTransferHistory,
) -> None:
    """
    使用单条历史还原媒体身份及合并集范围，保留未提供字段的用户输入。
    """
    transer_item.type_name = (
        history.type if history.type else transer_item.type_name
    )
    transer_item.media_source = (
        history.media_source or transer_item.media_source
    )
    transer_item.media_id = (
        history.media_id or transer_item.media_id
    )
    transer_item.music_type = (
        getattr(history, "music_type", None) or transer_item.music_type
    )
    season = _parse_history_season(history.seasons)
    if season is not None:
        transer_item.season = season
    transer_item.episode_group = (
        history.episode_group or transer_item.episode_group
    )
    if any(getattr(history, attr, None) for attr in _EPISODE_RULE_ATTRS):
        for attr in _EPISODE_RULE_ATTRS:
            value = getattr(history, attr, None)
            if value:
                setattr(transer_item, attr, value)
    else:
        episode_detail = _parse_history_episodes(history.episodes)
        if episode_detail is not None:
            transer_item.episode_detail = episode_detail
