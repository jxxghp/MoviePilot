"""
提供文件整理任务查询、执行、重试和控制接口。
"""

import re
from pathlib import Path
from typing import Annotated, Any, List, Literal, Optional, Union

from fastapi import Depends, HTTPException, Query, status

from app.adapters.web.security.access import verify_apitoken
from app.api.dependencies.auth import (
    ensure_web_operation,
    get_current_active_manage_user,
    require_web_operation,
    require_web_operation_async,
)
from app.api.dependencies.history import get_transfer_execution_repository, get_transfer_history_lookup_service
from app.api.endpoints.transferhistory import restore_manual_transfer_history_metadata
from app.api.response import (
    COLLECTION_MAX_PAGE_SIZE,
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.application.configuration import get_api_runtime_config_snapshot
from app.application.directory import DirectoryHelper, build_media_library_path
from app.application.history import ManualTransferHistory, TransferHistoryLookupService
from app.application.transfer.execution import (
    TransferExecutionCommand,
    TransferExecutionConflictError,
    TransferExecutionRepository,
    TransferExecutionState,
    TransferManualReviewDecision,
    TransferManualReviewQuery,
    TransferManualReviewTaskView,
    TransferStepResult,
)
from app.application.transfer.history import refused_existing_target
from app.chain.media import MediaChain
from app.chain.transfer.facade import TransferChain
from app.domain.context import MediaInfo, MusicInfo
from app.domain.media import is_music_media_source
from app.domain.meta.metabase import MetaBase
from app.domain.meta.metamusic import MetaMusic
from app.domain.metainfo import MetaInfo, MetaInfoPath
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.schemas.common import NameData as _SchemaNameData
from app.schemas.file import FileItem
from app.schemas.file import FileItem as _SchemaFileItem
from app.schemas.response import Response as _SchemaResponse
from app.schemas.system import TransferDirectoryConf as _SchemaTransferDirectoryConf
from app.schemas.transfer import EpisodeFormat as _SchemaEpisodeFormat
from app.schemas.transfer import EpisodeFormatRecommendData as _SchemaEpisodeFormatRecommendData
from app.schemas.transfer import EpisodeFormatRecommendItem, ManualTransferItem
from app.schemas.transfer import ManualTransferHistoryInfo as _SchemaManualTransferHistoryInfo
from app.schemas.transfer import ManualTransferResultData as _SchemaManualTransferResultData
from app.schemas.transfer import ManualTransferSubmissionData as _SchemaManualTransferSubmissionData
from app.schemas.transfer import ManualTransferSubmissionItem as _SchemaManualTransferSubmissionItem
from app.schemas.transfer import ManualTransferTargetPath as _SchemaManualTransferTargetPath
from app.schemas.transfer import TransferJob as _SchemaTransferJob
from app.schemas.transfer import TransferManualReviewData as _SchemaTransferManualReviewData
from app.schemas.transfer import TransferManualReviewDiscardData as _SchemaTransferManualReviewDiscardData
from app.schemas.transfer import TransferManualReviewDiscardRequest as _SchemaTransferManualReviewDiscardRequest
from app.schemas.transfer import TransferManualReviewPageData as _SchemaTransferManualReviewPageData
from app.schemas.transfer import TransferManualReviewRequest as _SchemaTransferManualReviewRequest
from app.schemas.transfer import TransferManualReviewTaskData as _SchemaTransferManualReviewTaskData
from app.schemas.transfer import TransferNamePreviewData as _SchemaTransferNamePreviewData
from app.schemas.transfer import TransferQueueClearData as _SchemaTransferQueueClearData
from app.schemas.transfer import TransferQueuePageData as _SchemaTransferQueuePageData
from app.schemas.types import MUSIC_ENTITY_ALBUM, MUSIC_ENTITY_RECORDING, MediaSource, MediaType

router = ResponseAPIRouter()


def _public_transfer_message(message: Optional[object]) -> Optional[str]:
    """
    把整理链返回的错误转换为前端可直接展示的文案。
    """
    if message is None or not str(message).strip():
        return None
    from app.runtime.errors import public_error_message

    return public_error_message(message, context="transfer")


def _public_transfer_result(data: dict[str, Any]) -> dict[str, Any]:
    """
    裁剪整理结果中的错误字段，保留预览数据的原有结构。
    """
    from app.application.transfer.feedback import classify_transfer_failure

    result = dict(data)
    if result.get("message"):
        result["message"] = _public_transfer_message(result["message"])
    items = result.get("items")
    if isinstance(items, list):
        public_items = []
        for item in items:
            if not isinstance(item, dict):
                public_items.append(item)
                continue
            public_item = {
                **item,
                "message": _public_transfer_message(item.get("message")),
            }
            if public_item.get("success") is False:
                feedback = classify_transfer_failure(
                    public_item.get("message"),
                    overwrite_skipped=bool(public_item.get("overwrite_skipped")),
                )
                public_item["failure_stage"] = public_item.get("failure_stage") or feedback.stage.value
                public_item["recovery_action"] = public_item.get("recovery_action") or feedback.action
            public_items.append(public_item)
        result["items"] = public_items
    return result


def _build_failure_preview_item(
        file_item: FileItem, message: Optional[str]
) -> dict[str, Any]:
    """
    构造手动整理预览失败项。
    """
    from app.application.transfer.feedback import classify_transfer_failure

    feedback = classify_transfer_failure(message)
    return {
        "source": file_item.path if file_item else None,
        "source_storage": file_item.storage if file_item else None,
        "source_item": file_item.model_dump(exclude={"children", "url", "thumbnail"}) if file_item else None,
        "target": None,
        "target_dir": None,
        "success": False,
        "message": _public_transfer_message(message),
        "failure_stage": feedback.stage.value,
        "recovery_action": feedback.action,
        "overwrite_skipped": False,
        "type": None,
        "title": None,
        "season": None,
        "episode": None,
        "episode_end": None,
        "part": None,
        "org_string": None,
        "apply_words": [],
        "resource_team": None,
        "customization": None,
    }


def _restore_history_fileitem(payload: object) -> Optional[FileItem]:
    """
    从整理历史的 JSON 快照恢复文件项，拒绝缺失或非对象载荷。
    """
    if not isinstance(payload, dict):
        return None
    return FileItem.model_validate(payload)


def _format_manual_transfer_failure(
    *,
    message: Optional[object],
    source_path: Optional[str],
    target_path: Optional[str] = None,
) -> str:
    """
    把手动整理失败转换为包含路径、阶段和下一步动作的用户提示。
    """
    from app.application.transfer.feedback import format_transfer_failure_message

    public_message = _public_transfer_message(message) or "整理失败"
    return format_transfer_failure_message(
        public_message,
        source_path=source_path,
        target_path=target_path,
    )


def _merge_transfer_messages(messages: List[str]) -> str:
    """
    合并手动整理批量预览提示信息，并统一转换错误文案。
    """
    valid_messages = [
        public_message
        for msg in messages
        if msg
        for public_message in [_public_transfer_message(msg)]
        if public_message
    ]
    if not valid_messages:
        return ""
    return "、".join(valid_messages[:2]) + (
        f"，等{len(valid_messages)}条消息" if len(valid_messages) > 2 else ""
    )


def _manual_submission_items(
    fileitem: FileItem, success: bool, result: object, target_path: Optional[Path],
) -> list[_SchemaManualTransferSubmissionItem]:
    """
    映射真实执行回执，旧返回值最多确认接收，不能推断入库完成。
    """
    if isinstance(result, dict):
        items = _public_transfer_result(result).get("items")
        if isinstance(items, list):
            return [_SchemaManualTransferSubmissionItem.model_validate(item) for item in items]
    message = _public_transfer_message(result)
    data = _public_transfer_result({"items": [{
        "source": fileitem.path, "success": success,
        "state": "accepted" if success else "failed", "message": message,
        "target_dir": target_path.as_posix() if target_path else None,
    }]})
    return [_SchemaManualTransferSubmissionItem.model_validate(item) for item in data["items"]]


def _manual_submission_response(
    success: bool, items: list[_SchemaManualTransferSubmissionItem],
) -> Any:
    """
    保留部分成功文件，并继续为旧客户端提供包含失败路径的总提示。
    """
    errors = [
        _format_manual_transfer_failure(
            message=item.message, source_path=item.source,
            target_path=item.target or item.target_dir,
        )
        for item in items if item.state in {"failed", "retry_wait", "manual_review"} and item.message
    ]
    message = _merge_transfer_messages(errors or [item.message for item in items if item.message and not success])
    return _SchemaResponse(
        success=success, message=message,
        data=_SchemaManualTransferSubmissionData(items=items, message=message),
    )


# 显式音乐批次允许一并提交的旁挂扩展名，实际归属仍由整理链按同名音轨确认。
_MUSIC_COMPANION_SUFFIXES = (
    ".cue",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
)
_MUSIC_LEGACY_LYRICS_SUFFIXES = (".txt", ".lyricsfile.yaml")
_MEDIA_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")


def _is_music_companion_file(fileitem: FileItem) -> bool:
    """
    判断显式多选项是否属于音乐音轨可携带的旁挂文件。

    :param fileitem: 待判断的文件项
    :return: 文件名以支持的歌词、CUE 或封面扩展名结尾时返回 True
    """
    name = str(fileitem.path or fileitem.name or "").casefold()
    config = get_api_runtime_config_snapshot()
    lyrics_extensions = tuple(
        str(extension).casefold()
        for extension in getattr(config, "lyrics_extensions", ())
    )
    return name.endswith(_MUSIC_COMPANION_SUFFIXES + _MUSIC_LEGACY_LYRICS_SUFFIXES) or any(
        name.endswith(extension) for extension in lyrics_extensions
    )


def _is_media_companion_file(fileitem: FileItem, media_type: MediaType) -> bool:
    """
    判断显式影视批次中的文件是否为可随主媒体迁移的附属文件。

    :param fileitem: 用户选中的文件项
    :param media_type: 当前批次的影视类型
    :return: 文件属于字幕、歌词、外挂音轨或标准图片后缀时返回 True
    """
    config = get_api_runtime_config_snapshot()
    name = str(fileitem.path or fileitem.name or "").casefold()
    suffix = Path(fileitem.path or fileitem.name or "").suffix.lower()
    lyrics_extensions = tuple(
        str(extension).casefold()
        for extension in getattr(config, "lyrics_extensions", ())
    )
    if suffix in getattr(config, "subtitle_extensions", ()) or any(
        name.endswith(extension) for extension in lyrics_extensions
    ):
        return True
    if suffix in getattr(config, "audio_extensions", ()):
        return True
    return suffix in _MEDIA_IMAGE_SUFFIXES and media_type in (MediaType.MOVIE, MediaType.TV)


def _is_media_file_batch(fileitems: List[FileItem], media_type: MediaType) -> bool:
    """
    判断显式影视选择是否包含主视频及其附属文件。

    :param fileitems: 用户在整理界面显式选中的文件项
    :param media_type: 当前批次的影视类型
    :return: 至少包含一个视频且其他文件均为支持的附属文件时返回 True
    """
    if len(fileitems) < 2 or any(fileitem.type != "file" for fileitem in fileitems):
        return False
    video_extensions = set(getattr(get_api_runtime_config_snapshot(), "video_extensions", ()))
    video_count = 0
    for fileitem in fileitems:
        suffix = Path(fileitem.path or fileitem.name or "").suffix.lower()
        if suffix in video_extensions:
            video_count += 1
            continue
        if not _is_media_companion_file(fileitem, media_type):
            return False
    return video_count > 0


def _is_music_file_batch(fileitems: List[FileItem]) -> bool:
    """
    判断显式选中项是否为可按音乐批次识别的音轨与旁挂文件。

    显式列表可以包含单个或多个音轨，只要其余项是歌词、CUE 或封面；
    这些项必须一起进入整理链，才能复用对应音轨的媒体上下文。

    :param fileitems: 用户在整理界面显式选中的文件项
    :return: 列表包含至少一个音轨且其余项均为音乐旁挂文件时返回 True
    """
    if len(fileitems) < 2 or any(fileitem.type != "file" for fileitem in fileitems):
        return False
    audio_extensions = set(get_api_runtime_config_snapshot().audio_extensions)
    audio_count = 0
    for fileitem in fileitems:
        if Path(fileitem.path or fileitem.name or "").suffix.lower() in audio_extensions:
            audio_count += 1
            continue
        if not _is_music_companion_file(fileitem):
            return False
    return audio_count > 0


def _music_batch_entity_type(fileitems: List[FileItem]) -> str:
    """
    根据显式批次中的音轨数量选择默认音乐实体类型。

    :param fileitems: 已确认属于同一音乐批次的文件项
    :return: 多音轨时返回专辑实体，单音轨时返回录音实体
    """
    audio_extensions = set(get_api_runtime_config_snapshot().audio_extensions)
    audio_count = sum(
        Path(fileitem.path or fileitem.name or "").suffix.lower() in audio_extensions
        for fileitem in fileitems
    )
    return MUSIC_ENTITY_ALBUM if audio_count > 1 else MUSIC_ENTITY_RECORDING


def _resolve_music_batch_entity_type(
    fileitems: Optional[List[FileItem]], requested: Optional[str],
) -> Optional[str]:
    """
    合并请求指定的音乐实体类型与显式批次的默认类型。

    :param fileitems: 已识别的音乐批次；未成批时为 None
    :param requested: 请求明确指定的音乐实体类型
    :return: 批次实体类型；未成批时返回 None
    """
    if fileitems is None:
        return None
    return requested or _music_batch_entity_type(fileitems)


def _selected_music_fileitems(
    fileitems: List[FileItem],
    *,
    explicitly_selected: bool,
    media_type: Optional[MediaType],
) -> Optional[List[FileItem]]:
    """
    仅在用户明确选择音乐类型时，将显式多选音轨作为专辑批次处理。
    """
    if not explicitly_selected or media_type != MediaType.MUSIC:
        return None
    if not _is_music_file_batch(fileitems):
        return None
    paths = [Path(fileitem.path) for fileitem in fileitems if fileitem.path]
    parent_counts: dict[Path, int] = {}
    for path in paths:
        parent_counts[path.parent] = parent_counts.get(path.parent, 0) + 1
    album_roots = [
        parent
        for parent in parent_counts
        if all(path.parent == parent or parent in path.parents for path in paths)
    ]
    if not album_roots:
        return fileitems
    album_root = max(album_roots, key=lambda path: len(path.parts))
    filtered = []
    for fileitem, path in zip(fileitems, paths):
        if path.parent == album_root:
            filtered.append(fileitem)
            continue
        relative_parent = path.parent.relative_to(album_root)
        first_directory = relative_parent.parts[0] if relative_parent.parts else ""
        if re.fullmatch(r"(?:cd|disc|disk)\s*\d{1,2}", first_directory.strip(), re.IGNORECASE):
            filtered.append(fileitem)
    if filtered and len(filtered) < len(fileitems):
        logger.info(
            "音乐专辑批次忽略 %s 个非碟片子目录中的重复或附加音频",
            len(fileitems) - len(filtered),
        )
        return filtered
    return fileitems


def _selected_media_fileitems(
    fileitems: List[FileItem],
    *,
    explicitly_selected: bool,
    media_type: Optional[MediaType],
) -> Optional[List[FileItem]]:
    """
    将显式影视主文件与字幕、歌词和封面作为一个批次交给整理链。

    :param fileitems: 用户显式选中的文件项
    :param explicitly_selected: 是否来自前端多选或历史恢复
    :param media_type: 请求指定的媒体类型
    :return: 可批次整理的文件列表；不满足条件时返回 None
    """
    if not explicitly_selected or media_type not in (MediaType.MOVIE, MediaType.TV):
        return None
    if not _is_media_file_batch(fileitems, media_type):
        return None
    return fileitems


def _manual_review_actor(current_user: object) -> str:
    """
    按名称、用户名和用户 ID 的稳定顺序提取人工复核操作者。
    """
    for attribute in ("name", "username", "id"):
        value = getattr(current_user, attribute, None)
        if value is not None and str(value).strip():
            return str(value).strip()
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="当前管理用户缺少可审计身份",
    )


def _manual_review_task_data(
    task: TransferManualReviewTaskView,
) -> _SchemaTransferManualReviewTaskData:
    """
    把 Application 人工复核投影映射为严格公开响应。
    """
    return _SchemaTransferManualReviewTaskData.model_validate({
            "task_id": task.task_id,
            "source": {
                "storage": task.source.storage,
                "path": task.source.path,
            },
            "state": task.state.value,
            "step": {
                "operation_id": task.step.operation_id,
                "kind": task.step.kind,
                "intent": task.step.intent,
                "evidence": task.step.evidence,
                "error": _public_transfer_message(task.step.error),
            },
            "review_revision": task.review_revision,
        })


@router.get(
    "/tasks/manual-reviews",
    summary="分页查询 durable 整理人工复核任务",
    response_model=_SchemaResponse[_SchemaTransferManualReviewPageData],
)
def list_transfer_manual_reviews(
    state_filter: Literal["manual_review", "retry_wait"] = Query(
        default="manual_review",
        alias="state",
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
    current_user: object = Depends(require_web_operation("transfer.manual_reviews")),
    repository: TransferExecutionRepository = Depends(
        get_transfer_execution_repository
    ),
) -> Any:
    """
    分页返回待复核或已判定等待 durable 恢复的任务。
    """
    del current_user
    result = TransferManualReviewQuery(repository).list(
        state=TransferExecutionState(state_filter),
        page=page,
        page_size=page_size,
    )
    return _SchemaResponse(
        success=True,
        data=_SchemaTransferManualReviewPageData(
            items=[_manual_review_task_data(item) for item in result.items],
            total=result.total,
            page=result.page,
            page_size=result.page_size,
        ),
    )


@router.get(
    "/tasks/{task_id}/manual-review",
    summary="查询 durable 整理人工复核详情",
    response_model=_SchemaResponse[_SchemaTransferManualReviewTaskData],
)
def get_transfer_manual_review(
    task_id: str,
    current_user: object = Depends(require_web_operation("transfer.manual_review")),
    repository: TransferExecutionRepository = Depends(
        get_transfer_execution_repository
    ),
) -> Any:
    """
    按任务标识返回严格裁剪的人工复核详情。
    """
    del current_user
    task = TransferManualReviewQuery(repository).get(task_id=task_id)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="人工复核任务不存在",
        )
    return _SchemaResponse(success=True, data=_manual_review_task_data(task))


@router.post(
    "/tasks/{task_id}/manual-review",
    summary="人工判定整理步骤的外部执行结果",
    response_model=_SchemaResponse[_SchemaTransferManualReviewData],
)
def resolve_transfer_manual_review(
    task_id: str,
    review: _SchemaTransferManualReviewRequest,
    current_user: object = Depends(require_web_operation("transfer.manual_review.resolve")),
    repository: TransferExecutionRepository = Depends(
        get_transfer_execution_repository
    ),
) -> Any:
    """
    提交无租约人工判定，并返回不含 attempt 与 lease 的公开状态。
    """
    result = (
        TransferStepResult(payload=dict(review.result_payload))
        if review.result_payload is not None
        else None
    )
    try:
        resolved = TransferExecutionCommand(repository).resolve_manual_review(
            task_id=task_id,
            operation_id=review.operation_id,
            decision=TransferManualReviewDecision(review.decision),
            actor=_manual_review_actor(current_user),
            reason=review.reason,
            result=result,
        )
    except TransferExecutionConflictError as error:
        logger.warning(f"整理人工复核请求冲突：{error}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="整理任务状态已变化，请刷新后重试",
        ) from error
    return _SchemaResponse(
        success=True,
        data=_SchemaTransferManualReviewData(
            task_id=resolved.task_id,
            operation_id=resolved.operation_id,
            decision=(
                "applied"
                if resolved.decision is TransferManualReviewDecision.APPLIED
                else "not_applied"
            ),
            state=resolved.state.value,
            review_revision=resolved.review_revision,
        ),
    )


@router.post(
    "/tasks/{task_id}/manual-review/discard",
    summary="放弃人工复核整理任务但保留文件",
    response_model=_SchemaResponse[_SchemaTransferManualReviewDiscardData],
)
def discard_transfer_manual_review(
    task_id: str,
    review: _SchemaTransferManualReviewDiscardRequest,
    current_user: object = Depends(require_web_operation("transfer.manual_review.resolve")),
    repository: TransferExecutionRepository = Depends(get_transfer_execution_repository),
) -> Any:
    """解除无法确认的整理任务；不删除、不移动且不回滚任何文件。"""
    try:
        discarded = TransferExecutionCommand(repository).discard_manual_review(
            task_id=task_id,
            operation_id=review.operation_id,
            actor=_manual_review_actor(current_user),
            reason=review.reason,
        )
    except TransferExecutionConflictError as error:
        logger.warning(f"整理人工复核放弃请求冲突：{error}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="整理任务状态已变化，请刷新后重试",
        ) from error
    return _SchemaResponse(
        success=True,
        data=_SchemaTransferManualReviewDiscardData(
            task_id=discarded.task_id,
            operation_id=discarded.operation_id,
            discarded=discarded.discarded,
            message=discarded.message,
        ),
    )


@router.get(
    "/name",
    summary="查询整理后的名称",
    response_model=_SchemaResponse[_SchemaNameData],
)
def query_name(
    path: str, filetype: str, _: object = Depends(require_web_operation("transfer.name"))
) -> Any:
    """
    查询整理后的名称

    :param path: 文件路径
    :param filetype: 文件类型
    :param _: 通过对应操作权限校验的当前用户
    """
    context = MediaChain().recognize_by_path(
        path,
        obtain_images=False,
    )
    if not context or not context.media_info:
        return _SchemaResponse(success=False, message="未识别到媒体信息")
    new_path = TransferChain().recommend_name(
        meta=context.meta_info, mediainfo=context.media_info
    )
    if not new_path:
        return _SchemaResponse(success=False, message="未识别到新名称")
    if filetype == "dir":
        media_type = context.media_info.type
        if media_type is None:
            return _SchemaResponse(success=False, message="未识别到媒体类型")
        media_path = DirectoryHelper.get_media_root_path(
            rename_format=get_api_runtime_config_snapshot().rename_format(
                media_type
            ),
            rename_path=Path(new_path),
            media_type=media_type,
        )
        if media_path:
            new_name = media_path.name
        else:
            # 模板未提供媒体根目录时，沿用已有父目录层级推导名称。
            parents = Path(new_path).parents
            if len(parents) > 2:
                new_name = parents[1].name
            else:
                new_name = parents[0].name
    else:
        new_name = Path(new_path).name
    return _SchemaResponse(success=True, data={"name": new_name})


def _build_preview_metainfo(
    title: str,
    subtitle: Optional[str],
    custom_words: Optional[str],
    media_source: Optional[MediaSource],
) -> tuple[MetaBase, Optional[Path]]:
    """
    按与标题识别接口一致的口径构建整理预览元数据及可选源路径。

    :param title: 种子名、文件名或完整路径
    :param subtitle: 可选副标题
    :param custom_words: 可选临时识别词（按行分隔）
    :param media_source: 可选请求级识别数据源
    :return: 解析后的元数据对象及路径形式输入的源路径
    """
    custom_word_list = custom_words.split("\n") if custom_words else None
    has_path_sep = ("/" in title or "\\" in title) and "://" not in title
    normalized_title = title.replace("\\", "/")
    title_path = Path(normalized_title)
    src_path = title_path if has_path_sep else None

    config = get_api_runtime_config_snapshot()
    known_extensions = {
        ext.lower()
        for ext in (*config.media_extensions, *config.audio_extensions)
    }
    if has_path_sep and title_path.suffix.lower() in known_extensions:
        metainfo: MetaBase = MetaInfoPath(
            title_path,
            custom_words=custom_word_list,
        )
        metainfo.title = title
    else:
        metainfo = MetaInfo(title, subtitle, custom_words=custom_word_list)

    if is_music_media_source(media_source) and not isinstance(metainfo, MetaMusic):
        metainfo = MetaMusic.parse_query(title)
    return metainfo, src_path


def _resolve_preview_target_dir(
    new_path: str,
    media_type: Optional[MediaType],
) -> Optional[str]:
    """
    从重命名相对路径中推导媒体目标根目录名称。

    :param new_path: 按当前重命名模板生成的相对路径
    :param media_type: 已识别媒体类型
    :return: 目标根目录路径文本；无目录层级时返回 None
    """
    rename_path = Path(new_path)
    if media_type is not None:
        media_path = DirectoryHelper.get_media_root_path(
            rename_format=get_api_runtime_config_snapshot().rename_format(media_type),
            rename_path=rename_path,
            media_type=media_type,
        )
        if media_path:
            normalized = media_path.as_posix()
            if normalized and normalized != ".":
                return normalized
    parents = rename_path.parents
    fallback = parents[1].name if len(parents) > 2 else (parents[0].name if parents else "")
    return fallback or None


def _resolve_preview_library_path(
    dir_helper: DirectoryHelper,
    mediainfo: Union[MediaInfo, MusicInfo],
    src_path: Optional[Path],
) -> Optional[str]:
    """
    根据当前整理目录配置解析命中的媒体库目标父目录。

    :param dir_helper: 目录配置与分类路径助手
    :param mediainfo: 已识别的影视或音乐信息
    :param src_path: 输入为文件路径时的源路径；种子名场景为空
    :return: 包含类型和分类子目录的媒体库父目录文本；未配置匹配整理目录时返回 None
    """
    matched_dir = dir_helper.get_dir(media=mediainfo, src_path=src_path)
    if not matched_dir or not matched_dir.library_path:
        return None
    return build_media_library_path(
        matched_dir,
        mediainfo,
        directory_helper=dir_helper,
    ).as_posix()


@router.get(
    "/name/preview",
    summary="预览整理后的名称与目标目录",
    response_model=_SchemaResponse[_SchemaTransferNamePreviewData],
)
def preview_name(
    title: str,
    subtitle: Optional[str] = None,
    custom_words: Optional[str] = None,
    media_source: Optional[MediaSource] = None,
    media_id: Optional[str] = None,
    mtype: Optional[MediaType] = None,
    music_type: Optional[str] = None,
    _: object = Depends(require_web_operation("transfer.name")),
) -> Any:
    """
    按当前重命名模板和分类、目录配置预览识别结果整理后的目录与文件名。

    支持与标题识别测试相同的副标题、临时识别词与数据源参数；传入已识别的
    ``media_source`` 与 ``media_id`` 时直接复用对应媒体身份，保证与识别结果一致。

    :param title: 种子名、发布标题、文件名或完整文件路径
    :param subtitle: 可选副标题
    :param custom_words: 可选临时识别词（每行一条规则），仅用于本次预览
    :param media_source: 可选请求级识别数据源
    :param media_id: 可选已识别的原生媒体 ID，须与 ``media_source`` 配套使用
    :param mtype: 可选已识别媒体类型
    :param music_type: 可选音乐实体类型
    :param _: Token 校验载荷
    :return: 包含分类路径、目标目录名、最终文件名及完整目标路径的预览响应
    """
    metainfo, src_path = _build_preview_metainfo(
        title=title,
        subtitle=subtitle,
        custom_words=custom_words,
        media_source=media_source,
    )
    mediainfo = MediaChain().recognize_by_meta(
        metainfo,
        media_source=media_source,
        mtype=mtype,
        music_type=music_type,
        media_id=media_id if media_source and media_id else None,
    )
    if not mediainfo:
        return _SchemaResponse(success=False, message="未识别到媒体信息")

    dir_helper = DirectoryHelper()
    category_resolution = dir_helper.resolve_media_category(mediainfo)
    if category_resolution.state == "invalid_path":
        return _SchemaResponse(
            success=False,
            message=category_resolution.message or "媒体分类目录路径无效",
        )
    category_path = "/".join(category_resolution.path) or None

    try:
        new_path = TransferChain().recommend_name(
            meta=metainfo,
            mediainfo=mediainfo,
        )
    except Exception as err:
        logger.warning(f"预览整理名称失败：{err}")
        return _SchemaResponse(
            success=False,
            message=f"重命名模板渲染失败：{err}",
        )
    if not new_path:
        return _SchemaResponse(success=False, message="未识别到新名称")

    normalized_rename_path = Path(new_path).as_posix()
    file_name = Path(normalized_rename_path).name or None
    target_dir = _resolve_preview_target_dir(normalized_rename_path, mediainfo.type)
    library_path = _resolve_preview_library_path(dir_helper, mediainfo, src_path)
    full_path = (
        (Path(library_path) / normalized_rename_path).as_posix()
        if library_path
        else None
    )
    return _SchemaResponse(
        success=True,
        data=_SchemaTransferNamePreviewData(
            category=category_path,
            target_dir=target_dir,
            file_name=file_name,
            rename_path=normalized_rename_path,
            library_path=library_path,
            full_path=full_path,
        ),
    )


@router.get("/queue", summary="查询整理队列", response_model=List[_SchemaTransferJob])
async def query_queue(
    _: object = Depends(require_web_operation_async("transfer.queue")),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    查询整理队列

    :param _: 通过对应操作权限校验的当前用户
    """
    return TransferChain().get_queue_tasks()


@router.get(
    "/queue/page",
    summary="查询受限整理队列快照",
    response_model=_SchemaTransferQueuePageData,
)
async def query_queue_page(
    _: object = Depends(require_web_operation_async("transfer.queue")),
    page: int = Query(1, ge=1),
    count: int = Query(100, ge=1, le=COLLECTION_MAX_PAGE_SIZE),
) -> _SchemaTransferQueuePageData:
    """
    返回前端所需的有限整理队列窗口，避免序列化完整云盘目录树。
    """
    chain = TransferChain()
    items, total = chain.get_queue_tasks_page(page, count)
    pending_total = (
        chain.count_unclaimed_pending_tasks()
        if hasattr(chain, "count_unclaimed_pending_tasks")
        else 0
    )
    return _SchemaTransferQueuePageData(
        items=items,
        total=total,
        pending_total=pending_total,
        page=page,
        count=count,
    )


@router.delete(
    "/queue/all",
    summary="批量停止并清空整理队列",
    response_model=_SchemaResponse[_SchemaTransferQueueClearData],
)
def clear_queue(
    _: Any = Depends(require_web_operation("transfer.queue.delete")),
) -> _SchemaResponse[_SchemaTransferQueueClearData]:
    """
    批量取消所有尚未开始外部步骤的整理任务，并向运行中任务发出停止信号。

    待人工复核任务不会被此操作删除，需在人工复核面板单独或批量处理。

    :param _: 管理权限校验
    :return: 包含已取消数与停止中运行任务数的响应
    """
    result = TransferChain().clear_queue()
    cancelled = int(result.get("cancelled", 0))
    stopping = int(result.get("stopping", 0))
    if cancelled == 0 and stopping == 0:
        message = "当前没有可停止的整理任务"
    elif stopping > 0 and cancelled > 0:
        message = f"已取消 {cancelled} 个待整理任务，并向 {stopping} 个运行中任务发送停止信号"
    elif stopping > 0:
        message = f"已向 {stopping} 个运行中整理任务发送停止信号"
    else:
        message = f"已停止并清空 {cancelled} 个待整理任务"
    return _SchemaResponse(
        success=True,
        message=message,
        data=_SchemaTransferQueueClearData(
            cancelled=cancelled,
            stopping=stopping,
        ),
    )


@router.delete(
    "/queue", summary="从整理队列中删除任务", response_model=_SchemaResponse[None]
)
async def remove_queue(
    fileitem: _SchemaFileItem, _: Any = Depends(require_web_operation_async("transfer.queue.delete"))
) -> Any:
    """
    从整理队列中移除指定任务，并取消其未开始排队状态或停止运行中传输。

    :param fileitem: 文件项
    :param _: 管理权限校验
    """
    TransferChain().remove_from_queue(fileitem)
    # 取消整理
    if not fileitem.path:
        return _SchemaResponse(success=False, message="文件路径为空")
    runtime_stop_state.stop_transfer(fileitem.path)
    return _SchemaResponse(success=True)


def _resolve_manual_transfer_source_fileitems(
    transer_item: ManualTransferItem,
    history_query: TransferHistoryLookupService,
) -> tuple[List[FileItem], Optional[str]]:
    """
    从手动整理请求中解析源文件项。
    """
    if transer_item.logids:
        fileitems: List[FileItem] = []
        for logid in transer_item.logids:
            history = history_query.get(logid)
            if not history:
                return [], f"整理记录不存在，ID：{logid}"
            if history.status and ("move" in (history.mode or "")):
                fileitem = _restore_history_fileitem(history.dest_fileitem)
            else:
                fileitem = _restore_history_fileitem(history.src_fileitem)
            if fileitem is None:
                return [], f"整理记录缺少文件项，ID：{logid}"
            fileitems.append(fileitem)
        return fileitems, None

    if transer_item.logid:
        history = history_query.get(transer_item.logid)
        if not history:
            return [], f"整理记录不存在，ID：{transer_item.logid}"
        if history.status and ("move" in (history.mode or "")):
            fileitem = _restore_history_fileitem(history.dest_fileitem)
        else:
            fileitem = _restore_history_fileitem(history.src_fileitem)
        if fileitem is None:
            return [], f"整理记录缺少文件项，ID：{transer_item.logid}"
        return [fileitem], None

    if transer_item.fileitems:
        return [fileitem for fileitem in transer_item.fileitems if fileitem], None
    if transer_item.fileitem:
        return [transer_item.fileitem], None
    return [], None


def _deduplicate_fileitems(fileitems: List[FileItem]) -> List[FileItem]:
    """
    按存储和路径去重文件项。
    """
    dedup_fileitems: List[FileItem] = []
    seen_paths = set()
    for current_fileitem in fileitems:
        storage = current_fileitem.storage or "local"
        path = current_fileitem.path
        if not path:
            continue
        key = (storage, path)
        if key in seen_paths:
            continue
        seen_paths.add(key)
        dedup_fileitems.append(current_fileitem)
    return dedup_fileitems


def _build_manual_transfer_target_path(
    directory: Optional[_SchemaTransferDirectoryConf] = None,
) -> _SchemaManualTransferTargetPath:
    """
    根据目录配置生成手动整理目的路径响应。
    """
    if not directory or not directory.library_path:
        return _SchemaManualTransferTargetPath()

    return _SchemaManualTransferTargetPath(
        target_storage=directory.library_storage or "local",
        target_path=directory.library_path,
        transfer_type=directory.transfer_type,
        scrape=directory.scraping or False,
        library_type_folder=directory.library_type_folder or False,
        library_category_folder=directory.library_category_folder or False,
    )


def _get_manual_transfer_target_key(
    directory: _SchemaTransferDirectoryConf,
) -> tuple[Optional[str], Optional[str]]:
    """
    生成目的目录唯一键。
    """
    return (
        directory.library_storage or "local",
        Path(directory.library_path).as_posix() if directory.library_path else None,
    )


def _authorize_manual_transfer(
    transer_item: ManualTransferItem,
    current_user: Any = Depends(get_current_active_manage_user),
) -> Any:
    """
    按实际使用的来源授权，历史重整与直接选择文件分别遵循历史和文件管理开关。
    """
    operation = "transfer.history" if transer_item.logid or transer_item.logids else "transfer.file"
    return ensure_web_operation(current_user, operation)


@router.post(
    "/manual/target-path",
    summary="匹配手动转移目的路径",
    response_model=_SchemaResponse[_SchemaManualTransferTargetPath],
)
def match_manual_transfer_target_path(
    transer_item: ManualTransferItem,
    history_query: TransferHistoryLookupService = Depends(
        get_transfer_history_lookup_service
    ),
    _: object = Depends(_authorize_manual_transfer),
) -> Any:
    """
    根据源文件匹配手动整理目的路径。

    :param transer_item: 手工整理项
    :param history_query: 整理历史投影服务
    :param _: 通过对应操作权限校验的当前用户
    """
    src_fileitems, error_message = _resolve_manual_transfer_source_fileitems(
        transer_item=transer_item,
        history_query=history_query,
    )
    if error_message:
        return _SchemaResponse(success=False, message=error_message)

    matched_directories: List[_SchemaTransferDirectoryConf] = []
    target_storage = transer_item.target_storage or None
    for src_fileitem in _deduplicate_fileitems(src_fileitems):
        if not src_fileitem.path:
            return _SchemaResponse(success=False, message="源文件路径为空")
        directory = DirectoryHelper().get_dir(
            media=None,
            storage=src_fileitem.storage or "local",
            src_path=Path(src_fileitem.path),
            target_storage=target_storage,
        )
        if not directory or not directory.library_path:
            return _SchemaResponse(
                success=True,
                data=_SchemaManualTransferTargetPath().model_dump(),
            )
        matched_directories.append(directory)

    if not matched_directories:
        return _SchemaResponse(
            success=True,
            data=_SchemaManualTransferTargetPath().model_dump(),
        )

    first_directory = matched_directories[0]
    first_key = _get_manual_transfer_target_key(first_directory)
    if any(
        _get_manual_transfer_target_key(directory) != first_key
        for directory in matched_directories[1:]
    ):
        return _SchemaResponse(
            success=True,
            data=_SchemaManualTransferTargetPath().model_dump(),
        )

    return _SchemaResponse(
        success=True,
        data=_build_manual_transfer_target_path(first_directory).model_dump(),
    )


@router.post(
    "/manual/history",
    summary="查询手动转移成功历史",
    response_model=_SchemaResponse[_SchemaManualTransferHistoryInfo],
)
def query_manual_transfer_history(
    transer_item: ManualTransferItem,
    history_query: TransferHistoryLookupService = Depends(
        get_transfer_history_lookup_service
    ),
    _: object = Depends(_authorize_manual_transfer),
) -> Any:
    """
    查询文件或目录命中的成功整理记录。

    :param transer_item: 手工整理项
    :param history_query: 整理历史投影服务
    :param _: 通过对应操作权限校验的当前用户
    """
    src_fileitems, error_message = _resolve_manual_transfer_source_fileitems(
        transer_item=transer_item,
        history_query=history_query,
    )
    if error_message:
        return _SchemaResponse(success=False, message=error_message)

    histories = TransferChain().get_manual_transfer_histories(
        _deduplicate_fileitems(src_fileitems)
    )
    history_info = _SchemaManualTransferHistoryInfo(
        reorganize=bool(histories),
        history_count=len(histories),
    )
    return _SchemaResponse(success=True, data=history_info.model_dump())


@router.post(
    "/manual",
    summary="手动转移",
    response_model=_SchemaResponse[_SchemaManualTransferSubmissionData | _SchemaManualTransferResultData],
)
def manual_transfer(
    transer_item: ManualTransferItem,
    background: Optional[bool] = False,
    history_query: TransferHistoryLookupService = Depends(
        get_transfer_history_lookup_service
    ),
    _: object = Depends(_authorize_manual_transfer),
) -> Any:
    """
    解析手动整理 HTTP 请求并委托兼容用例处理器。

    :param transer_item: 手工整理项
    :param background: 后台运行
    :param history_query: 整理历史投影服务
    :param _: 通过对应操作权限校验的当前用户
    """
    return _route_manual_transfer(
        transer_item=transer_item,
        background=background,
        history_query=history_query,
    )


def _manual_transfer_history_group_key(
    context_item: ManualTransferItem,
    force: bool,
    downloader: Optional[str],
    download_hash: Optional[str],
) -> tuple[Any, ...]:
    """
    生成历史复用上下文的分组键，同一上下文的记录仍作为一个批次提交。
    """
    return (
        context_item.type_name,
        context_item.media_source,
        context_item.media_id,
        context_item.music_type,
        context_item.season,
        context_item.episode_group,
        context_item.episode_format,
        context_item.episode_detail,
        context_item.episode_part,
        context_item.episode_offset,
        force,
        downloader,
        download_hash,
    )


def _merge_manual_transfer_preview_responses(
    results: list[tuple[list[FileItem], Any]],
) -> Any:
    """
    合并多组历史重整的预览结果，保持原有去重与汇总口径。
    """
    preview_items: list[dict[str, Any]] = []
    error_messages: list[str] = []
    for fileitems, response in results:
        data = response.data
        if hasattr(data, "model_dump"):
            data = data.model_dump()
        if isinstance(data, dict):
            raw_items = data.get("items")
            if isinstance(raw_items, list):
                for raw_item in raw_items:
                    item = raw_item.model_dump() if hasattr(raw_item, "model_dump") else raw_item
                    if isinstance(item, dict):
                        preview_items.append(_public_transfer_result(item))
            message = data.get("message") or response.message
            if message:
                error_messages.append(str(message))
            continue
        message = response.message or (data if isinstance(data, str) else "")
        if message:
            error_messages.append(str(message))
        for fileitem in fileitems:
            preview_items.append(_build_failure_preview_item(fileitem, message or None))

    merged_preview_items: list[dict[str, Any]] = []
    seen_sources: set[tuple[Any, Any]] = set()
    for preview_item in preview_items:
        source_key = (preview_item.get("source_storage"), preview_item.get("source"))
        if source_key in seen_sources:
            continue
        seen_sources.add(source_key)
        merged_preview_items.append(preview_item)

    merged_message = _merge_transfer_messages(error_messages)
    success_count = len([item for item in merged_preview_items if item.get("success")])
    preview_data = {
        "summary": {
            "total": len(merged_preview_items),
            "success": success_count,
            "failed": len(merged_preview_items) - success_count,
        },
        "items": merged_preview_items,
        "message": merged_message,
    }
    return _SchemaResponse(
        success=True,
        message=merged_message or "",
        data=preview_data,
    )


def _merge_manual_transfer_submission_responses(
    results: list[tuple[list[FileItem], Any]],
    target_path: Optional[Path],
) -> Any:
    """
    合并多组历史重整的提交回执，保留部分成功与失败文件明细。
    """
    all_success = True
    submission_items: list[_SchemaManualTransferSubmissionItem] = []
    for fileitems, response in results:
        data = response.data
        group_items: list[_SchemaManualTransferSubmissionItem] = []
        if isinstance(data, _SchemaManualTransferSubmissionData):
            group_items = list(data.items)
        elif hasattr(data, "model_dump"):
            data = data.model_dump()
            raw_items = data.get("items") if isinstance(data, dict) else None
            if isinstance(raw_items, list):
                group_items = [
                    _SchemaManualTransferSubmissionItem.model_validate(item)
                    for item in raw_items
                ]
        elif isinstance(data, dict):
            raw_items = data.get("items")
            if isinstance(raw_items, list):
                group_items = [
                    _SchemaManualTransferSubmissionItem.model_validate(item)
                    for item in raw_items
                ]
        if not group_items and not response.success:
            for fileitem in fileitems:
                group_items.extend(
                    _manual_submission_items(fileitem, False, response.message, target_path)
                )
        all_success = all_success and bool(response.success)
        submission_items.extend(group_items)
    return _manual_submission_response(all_success, submission_items)


def _resolve_manual_transfer_history_records(
    transer_item: ManualTransferItem,
    history_query: TransferHistoryLookupService,
) -> tuple[list[tuple[ManualTransferHistory, FileItem]], Optional[str]]:
    """
    逐条读取并校验历史来源文件，按源文件去重后返回。
    """
    records: list[tuple[ManualTransferHistory, FileItem]] = []
    seen_sources: set[tuple[str, str]] = set()
    for logid in transer_item.logids or []:
        history = history_query.get(logid)
        if not history:
            return [], f"整理记录不存在，ID：{logid}"
        mode = getattr(history, "mode", None)
        source_payload = (
            getattr(history, "dest_fileitem", None)
            if history.status and mode and "move" in mode
            else getattr(history, "src_fileitem", None)
        )
        fileitem = _restore_history_fileitem(source_payload)
        if fileitem is None:
            return [], f"整理记录缺少文件信息，ID：{logid}"
        if not fileitem.path:
            continue
        source_key = (fileitem.storage or "local", fileitem.path)
        if source_key in seen_sources:
            continue
        seen_sources.add(source_key)
        records.append((history, fileitem))
    return records, None


def _group_manual_transfer_history_records(
    transer_item: ManualTransferItem,
    records: list[tuple[ManualTransferHistory, FileItem]],
) -> list[tuple[list[FileItem], ManualTransferItem, bool, Optional[str], Optional[str]]]:
    """
    按逐条历史还原后的上下文分组，同一上下文继续作为一个批次提交。
    """
    groups: dict[tuple[Any, ...], list[tuple[FileItem, ManualTransferItem, bool, Optional[str], Optional[str]]]] = {}
    for history, fileitem in records:
        context_item = transer_item.model_copy(deep=True)
        context_item.logid = None
        context_item.logids = None
        context_item.fileitem = None
        context_item.fileitems = None
        if transer_item.from_history:
            restore_manual_transfer_history_metadata(context_item, history)
        force = bool(history.status)
        downloader = getattr(history, "downloader", None) if transer_item.from_history else None
        download_hash = getattr(history, "download_hash", None) if transer_item.from_history else None
        key = _manual_transfer_history_group_key(context_item, force, downloader, download_hash)
        groups.setdefault(key, []).append((fileitem, context_item, force, downloader, download_hash))
    return [
        (
            [entry[0] for entry in entries],
            entries[0][1],
            entries[0][2],
            entries[0][3],
            entries[0][4],
        )
        for entries in groups.values()
    ]


def _route_manual_transfer(
    transer_item: ManualTransferItem,
    background: Optional[bool],
    history_query: TransferHistoryLookupService,
) -> Any:
    """
    执行历史恢复、批量预览与 TransferChain 兼容编排。
    """
    if not transer_item.logids:
        return _execute_manual_transfer(
            transer_item=transer_item,
            background=background,
            history_query=history_query,
        )

    records, history_error = _resolve_manual_transfer_history_records(
        transer_item=transer_item,
        history_query=history_query,
    )
    if history_error or not records:
        return _SchemaResponse(
            success=False,
            message=history_error or "缺少参数",
        )

    grouped_records = _group_manual_transfer_history_records(transer_item, records)
    results: list[tuple[list[FileItem], Any]] = []
    for fileitems, context_item, force, downloader, download_hash in grouped_records:
        context_item.fileitems = fileitems
        response = _execute_manual_transfer(
            transer_item=context_item,
            background=background,
            history_query=history_query,
            force=force,
            downloader=downloader,
            download_hash=download_hash,
        )
        results.append((fileitems, response))
    if len(results) == 1:
        return results[0][1]
    if transer_item.preview:
        return _merge_manual_transfer_preview_responses(results)
    target_path = Path(transer_item.target_path) if transer_item.target_path else None
    return _merge_manual_transfer_submission_responses(results, target_path)


def _manual_music_transfer_options(item: ManualTransferItem) -> dict[str, Any]:
    """
    仅传递显式启用的音乐选项，兼容未使用新能力的旧整理调用。
    """
    options: dict[str, Any] = {}
    if item.musicbrainz_release_id is not None:
        options["musicbrainz_release_id"] = item.musicbrainz_release_id
    if item.music_track_match != "strict":
        options["music_track_match"] = item.music_track_match
    if item.music_target_path:
        options["music_target_path"] = Path(item.music_target_path)
    return options


def _execute_manual_transfer(
    transer_item: ManualTransferItem,
    background: Optional[bool],
    history_query: TransferHistoryLookupService,
    force: bool = False,
    downloader: Optional[str] = None,
    download_hash: Optional[str] = None,
) -> Any:
    """
    执行已还原源文件项的手动整理兼容编排。
    """
    src_fileitems: List[FileItem] = []
    cleanup_dest_fileitem: Optional[FileItem] = None
    target_path = Path(transer_item.target_path) if transer_item.target_path else None
    if transer_item.logid:
        # 查询历史记录
        history = history_query.get(transer_item.logid)
        if not history:
            return _SchemaResponse(
                success=False, message=f"整理记录不存在，ID：{transer_item.logid}"
            )
        # 失败历史必须经过整理链的重试/重整判定，不能绕过旧任务直接重新准入。
        force = bool(history.status)
        # 下载器与 Hash 是同一组下载上下文，重新识别时由当前文件路径重新匹配。
        downloader = history.downloader if transer_item.from_history else None
        download_hash = history.download_hash if transer_item.from_history else None
        if history.status and ("move" in (history.mode or "")):
            # 重新整理成功的转移，则使用成功的 dest 做 in_path
            fileitem = _restore_history_fileitem(history.dest_fileitem)
        else:
            # 源路径
            fileitem = _restore_history_fileitem(history.src_fileitem)
            if (
                history.dest_fileitem
                and not transer_item.preview
                and not transer_item.reorganize
                and not refused_existing_target(history)
            ):
                cleanup_dest_fileitem = _restore_history_fileitem(history.dest_fileitem)
        src_fileitems = [fileitem] if fileitem else []

        # 从历史数据获取信息
        if transer_item.from_history:
            restore_manual_transfer_history_metadata(transer_item, history)

    elif transer_item.fileitems:
        src_fileitems = [fileitem for fileitem in transer_item.fileitems if fileitem]
    elif transer_item.fileitem:
        src_fileitems = [transer_item.fileitem]
    else:
        return _SchemaResponse(success=False, message="缺少参数")

    src_fileitems = _deduplicate_fileitems(src_fileitems)
    if not src_fileitems:
        return _SchemaResponse(success=False, message="缺少参数")

    # 类型（“自动/auto/none”按未指定处理）
    mtype = None
    type_name = str(transer_item.type_name).strip() if transer_item.type_name else ""
    if type_name and type_name.lower() not in {"自动", "auto", "none"}:
        # 先按 Agent 使用的 movie/tv/music 取值解析，再回退到原生中文枚举值。
        try:
            mtype = MediaType.from_agent(type_name) or MediaType(type_name)
        except ValueError:
            return _SchemaResponse(
                success=False, message=f"不支持的媒体类型：{type_name}"
            )

    def _resolve_music_type(file_item: FileItem) -> Optional[str]:
        """
        为未显式指定实体的旧客户端按源项类型补全音乐命名空间。
        """
        if mtype != MediaType.MUSIC or transer_item.music_type:
            return transer_item.music_type
        return (
            MUSIC_ENTITY_ALBUM
            if file_item.type == "dir"
            else MUSIC_ENTITY_RECORDING
        )
    # 自定义格式
    epformat = None
    if (
        transer_item.episode_offset
        or transer_item.episode_part
        or transer_item.episode_detail
        or transer_item.episode_format
    ):
        epformat = _SchemaEpisodeFormat(
            format=transer_item.episode_format,
            detail=transer_item.episode_detail,
            part=transer_item.episode_part,
            offset=transer_item.episode_offset,
        )
    explicit_selected_files = bool(transer_item.fileitems or transer_item.logids)
    selected_music_fileitems = _selected_music_fileitems(
        src_fileitems, explicitly_selected=explicit_selected_files, media_type=mtype
    )
    selected_media_fileitems = selected_music_fileitems or _selected_media_fileitems(
        src_fileitems, explicitly_selected=explicit_selected_files, media_type=mtype,
    )
    mtype = MediaType.MUSIC if selected_music_fileitems is not None else mtype
    explicit_selected_files = explicit_selected_files and selected_media_fileitems is None
    selected_music_type = _resolve_music_batch_entity_type(
        selected_music_fileitems, transer_item.music_type,
    )

    release_kwargs = _manual_music_transfer_options(transer_item)

    # 前端显式传入文件列表时，按选中的文件逐个处理，避免将目录整体展开。
    if explicit_selected_files:
        preview_items: List[dict[str, Any]] = []
        submission_items: list[_SchemaManualTransferSubmissionItem] = []
        error_messages: List[str] = []
        all_success = True
        for src_fileitem in src_fileitems:
            state, errormsg = TransferChain().manual_transfer(
                fileitem=src_fileitem,
                target_storage=transer_item.target_storage,
                target_path=target_path,
                media_source=transer_item.media_source,
                media_id=transer_item.media_id,
                music_type=_resolve_music_type(src_fileitem),
                music_release_regions=transer_item.music_release_regions,
                music_release_scripts=transer_item.music_release_scripts,
                music_cue_enable=transer_item.music_cue_enable,
                **release_kwargs,
                mtype=mtype,
                season=transer_item.season,
                episode_group=transer_item.episode_group,
                transfer_type=transer_item.transfer_type,
                epformat=epformat,
                min_filesize=transer_item.min_filesize,
                scrape=transer_item.scrape,
                library_type_folder=transer_item.library_type_folder,
                library_category_folder=transer_item.library_category_folder,
                force=force,
                background=background,
                downloader=downloader,
                download_hash=download_hash,
                preview=transer_item.preview,
                reorganize=transer_item.reorganize,
                skip_success=transer_item.skip_success,
                sync_extra_files=False,
                cleanup_dest_fileitem=cleanup_dest_fileitem,
                report_results=not transer_item.preview,
            )
            if transer_item.preview:
                if isinstance(errormsg, dict):
                    preview_items.extend(
                        _public_transfer_result(errormsg).get("items") or []
                    )
                    if errormsg.get("message"):
                        message = _public_transfer_message(errormsg.get("message"))
                        error_messages.append(message or "")
                    if not state:
                        all_success = False
                else:
                    if errormsg:
                        public_message = _public_transfer_message(errormsg)
                        if public_message:
                            error_messages.append(public_message)
                    preview_items.append(
                        _build_failure_preview_item(
                            src_fileitem,
                            _public_transfer_message(errormsg),
                        )
                    )
                    all_success = False
            else:
                all_success = all_success and state
                submission_items.extend(_manual_submission_items(src_fileitem, state, errormsg, target_path))

        if transer_item.preview:
            merged_preview_items: List[dict[str, Any]] = []
            seen_sources = set()
            for preview_item in preview_items:
                source = (preview_item.get("source_storage"), preview_item.get("source"))
                if source in seen_sources:
                    continue
                seen_sources.add(source)
                merged_preview_items.append(
                    _public_transfer_result(preview_item)
                    if isinstance(preview_item, dict)
                    else preview_item
                )
            merged_message = _merge_transfer_messages(error_messages)
            preview_data = {
                "summary": {
                    "total": len(merged_preview_items),
                    "success": len(
                        [item for item in merged_preview_items if item.get("success")]
                    ),
                    "failed": len(
                        [item for item in merged_preview_items if not item.get("success")]
                    ),
                },
                "items": merged_preview_items,
                "message": merged_message,
            }
            return _SchemaResponse(
                success=True,
                message=merged_message or "",
                data=preview_data,
            )

        return _manual_submission_response(all_success, submission_items)

    src_fileitem = src_fileitems[0]
    # 开始转移
    state, errormsg = TransferChain().manual_transfer(
        fileitem=src_fileitem,
        target_storage=transer_item.target_storage,
        target_path=target_path,
        media_source=transer_item.media_source,
        media_id=transer_item.media_id,
        music_type=(
            selected_music_type
            if selected_music_fileitems is not None
            else _resolve_music_type(src_fileitem)
        ),
        music_release_regions=transer_item.music_release_regions,
        music_release_scripts=transer_item.music_release_scripts,
        music_cue_enable=transer_item.music_cue_enable,
        **release_kwargs,
        mtype=mtype,
        season=transer_item.season,
        episode_group=transer_item.episode_group,
        transfer_type=transer_item.transfer_type,
        epformat=epformat,
        min_filesize=transer_item.min_filesize,
        scrape=transer_item.scrape,
        library_type_folder=transer_item.library_type_folder,
        library_category_folder=transer_item.library_category_folder,
        force=force,
        background=background,
        downloader=downloader,
        download_hash=download_hash,
        preview=transer_item.preview,
        reorganize=transer_item.reorganize,
        skip_success=transer_item.skip_success,
        # 单文件/目录入口和显式媒体批次都必须保留可识别的旁挂文件。
        sync_extra_files=True,
        cleanup_dest_fileitem=cleanup_dest_fileitem,
        selected_fileitems=selected_media_fileitems,
        report_results=not transer_item.preview,
    )
    if not transer_item.preview:
        return _manual_submission_response(state, _manual_submission_items(src_fileitem, state, errormsg, target_path))
    # 预览失败仍返回完整预览列表，实际提交的总状态已在上方独立处理。
    if isinstance(errormsg, dict):
        public_result = _public_transfer_result(errormsg)
        return _SchemaResponse(success=True, message=public_result.get("message") or "", data=public_result)
    if state:
        return _SchemaResponse(success=True, data=errormsg or {})
    return _SchemaResponse(success=False, message=_format_manual_transfer_failure(
        message=errormsg, source_path=src_fileitem.path,
        target_path=target_path.as_posix() if target_path else None,
    ))


@router.post(
    "/episode-format/recommend",
    summary="推荐集数定位模板",
    response_model=_SchemaResponse[_SchemaEpisodeFormatRecommendData],
)
def recommend_episode_format(
    recommend_item: EpisodeFormatRecommendItem,
    _: object = Depends(require_web_operation("transfer.episode_format.recommend")),
) -> Any:
    """
    根据目录样本推荐集数定位模板

    :param recommend_item: 推荐请求
    :param _: 通过对应操作权限校验的当前用户
    """
    target_path = recommend_item.fileitem.path if recommend_item.fileitem else None
    logger.info(f"开始推荐集数定位模板：{target_path}")
    state, errmsg, data = TransferChain().recommend_episode_format(
        fileitem=recommend_item.fileitem,
        fileitems=recommend_item.fileitems,
    )
    if not state:
        logger.warn(f"推荐集数定位模板失败：{target_path} - {errmsg}")
        return _SchemaResponse(
            success=False,
            message=_public_transfer_message(errmsg) or "",
        )
    logger.info(
        f"推荐集数定位模板成功：{target_path} - 规则 {data.get('rule_name') if data else None}"
    )
    return _SchemaResponse(success=True, data=data)


@router.get("/now", summary="立即执行下载器文件整理", response_model=_SchemaResponse[None])
def now(_: Annotated[str, Depends(verify_apitoken)]) -> Any:
    """
    立即执行下载器文件整理 API_TOKEN认证（?token=xxx）
    """
    TransferChain().process()
    return _SchemaResponse(success=True)
