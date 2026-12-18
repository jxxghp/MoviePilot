"""
整理终态结算、历史事件与失败通知。
"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union, cast

from app.application.chain.events import TransferResultSettlement
from app.application.configuration import get_configured_system_config
from app.application.history import (
    TransferHistoryRepository,
    TransferHistorySnapshot,
    TransferHistoryStagingPort,
    add_transfer_fail,
    add_transfer_success,
)
from app.application.history.retry import (
    clear_transfer_failures,
    max_failed_retries,
    next_failed_retry_count,
    record_transfer_failure,
)
from app.application.outbox import (
    AUDIO_TRANSFER_COMPLETED_TOPIC,
    AUDIO_TRANSFER_FAILED_TOPIC,
    SUBTITLE_TRANSFER_COMPLETED_TOPIC,
    SUBTITLE_TRANSFER_FAILED_TOPIC,
    TRANSFER_COMPLETED_TOPIC,
    TRANSFER_FAILED_TOPIC,
)
from app.application.transfer.execution import (
    TransferExecutionConflictError,
    TransferExecutionRepository,
    TransferSettlementResult,
)
from app.application.transfer.feedback import (
    TransferFailureNotification,
    render_transfer_failure_notification,
)
from app.application.transfer.recovery import TransferRecoveryCommand
from app.application.transfer.workflow import (
    TransferLeaseLostError,
    TransferPlanCheckpoint,
    TransferTask,
    build_transfer_failure_group_key,
    job_lock,
)
from app.chain.storage import StorageChain
from app.chain.transfer.contract import _TransferOwnerBase
from app.chain.transfer.format import build_failure_notification
from app.domain.context import MediaInfo, MusicInfo
from app.domain.meta.metabase import MetaBase
from app.runtime.locks import downloader_task_locks
from app.runtime.log import logger
from app.runtime.loop import main_loop_registry
from app.schemas.message import Message
from app.schemas.transfer import DownloaderTorrent, TransferInfo
from app.schemas.types import (
    EventType,
    MediaType,
    MessageType,
    SystemConfigKey,
)


def _discard_corrupt_transfer_task(
    repository: TransferExecutionRepository, task: TransferTask, error: object,
) -> None:
    """
    清理失败时继续结束内存作业，持久层保留的证据仍可用于后续恢复。
    """
    if not task.preview:
        try:
            TransferRecoveryCommand(repository).discard_conflict(
                task_id=task.admission_task_id, lease_token=task.lease_token, error=error,
            )
        except Exception as cleanup_error:
            logger.error(f"清理损坏整理任务 durable 证据失败：{task.admission_task_id} - {cleanup_error}")


def _normalize_legacy_fileitem_timestamps(current: object, frozen: object) -> None:
    """
    比对旧快照时移除模型恢复新增的空时间字段，保留实际记录的时间证据。

    :param current: 本次结果新建的 JSON 比对副本
    :param frozen: 原始持久文件项快照，只读且不更新其指纹
    """
    if not isinstance(current, dict) or not isinstance(frozen, dict):
        return
    for key in ("modify_time_ns", "change_time_ns"):
        if key not in frozen and current.get(key) is None:
            current.pop(key, None)
    children = current.get("children")
    frozen_children = frozen.get("children")
    if isinstance(children, list) and isinstance(frozen_children, list):
        for child, frozen_child in zip(children, frozen_children):
            _normalize_legacy_fileitem_timestamps(child, frozen_child)


def _build_transfer_result_settlement(
        task: TransferTask,
        transferinfo: TransferInfo,
        *,
        overwrite_declined: bool = False,
) -> Optional[TransferResultSettlement]:
    """
    由执行结果与已核实的覆盖裁决构造受 lease fencing 保护的终态命令。
    """
    checkpoint = task.execution_checkpoint
    if checkpoint is None:
        if task.preview:
            return None
        raise RuntimeError("非预览整理终态缺少持久执行检查点")
    if not task.admission_task_id or not task.lease_token:
        raise TransferLeaseLostError("整理终态缺少持久任务身份或租约")
    successful_outcome = bool(transferinfo.success or overwrite_declined)
    settlement_outcome = "succeeded" if successful_outcome else "failed"
    checkpoint.validate_settlement_outcome(settlement_outcome)
    frozen_transferinfo = checkpoint.payload.get("transferinfo")
    current_transferinfo = transferinfo.model_dump(mode="json")
    # 新增的用户反馈字段对旧检查点保持向后兼容；只有明确写入的值才参与指纹比较。
    for key in ("failure_stage", "recovery_action", "cleanup_status", "cleanup_error"):
        if current_transferinfo.get(key) is None:
            current_transferinfo.pop(key, None)
    normalized_frozen_transferinfo = (
        dict(frozen_transferinfo) if isinstance(frozen_transferinfo, dict) else frozen_transferinfo
    )
    if isinstance(normalized_frozen_transferinfo, dict):
        for key in ("failure_stage", "recovery_action", "cleanup_status", "cleanup_error"):
            if normalized_frozen_transferinfo.get(key) is None:
                normalized_frozen_transferinfo.pop(key, None)
        for field in ("fileitem", "target_diritem", "target_item"):
            _normalize_legacy_fileitem_timestamps(
                current_transferinfo.get(field), normalized_frozen_transferinfo.get(field),
            )
    if (
            isinstance(normalized_frozen_transferinfo, dict)
            and normalized_frozen_transferinfo != current_transferinfo
    ):
        raise TransferExecutionConflictError(
            "整理任务状态已发生变化，请刷新整理历史后再试"
        )
    return TransferResultSettlement(
        task_id=task.admission_task_id,
        lease_token=task.lease_token,
        execution_fingerprint=checkpoint.fingerprint,
        outcome=settlement_outcome,
        error=(
            None
            if successful_outcome
            else (transferinfo.message or "整理失败")
        ),
    )


def _record_downloader_cleanup_failure(
        transferhis: TransferHistoryRepository,
        *,
        download_hash: str,
        fallback_history_id: Optional[int],
        cleanup_error: str,
) -> None:
    """
    把同一下载任务下所有成功入库记录标记为清理失败，单条写入失败不阻断其余记录。
    """
    try:
        history_ids = {
            item.id
            for item in transferhis.list_by_hash(download_hash)
            if item.status and item.id
        }
    except Exception as cleanup_history_error:
        logger.error(
            "查询下载器清理关联历史异常：任务 %s - %s",
            download_hash,
            cleanup_history_error,
        )
        history_ids = set()
    if fallback_history_id:
        history_ids.add(fallback_history_id)
    for history_id in history_ids:
        try:
            transferhis.update_cleanup_status(
                history_id,
                "failed",
                cleanup_error,
            )
        except Exception as cleanup_record_error:
            logger.error(
                "记录下载器清理失败状态异常：历史 #%s - %s",
                history_id,
                cleanup_record_error,
            )


def _selected_part_downloaded(torrent: Any) -> bool:
    """
    判断下载器任务选中下载的文件是否都已下完，用于打"已整理"标签前的确认。

    qBittorrent、Transmission 的完成百分比只算选中的文件；rTorrent 按全部数据计算，只选了部分文件时选中部分下完也
    不到 100，由下载器模块提供的 ``selected_completed`` 表示。

    :param torrent: 按 hash 查询到的下载器任务；没有 ``selected_completed`` 时按完成百分比判断
    :return: 选中的文件都已下完时返回 True
    """
    selected_completed = getattr(torrent, "selected_completed", None)
    if selected_completed is not None:
        return bool(selected_completed)
    return (torrent.progress or 0) >= 100


class TransferSettlementOwner(_TransferOwnerBase):
    """
    唯一持有整理终态结算、历史事件和失败通知。
    """

    @staticmethod
    def _TransferChain__transfer_plan_fingerprint(checkpoint: TransferPlanCheckpoint) -> str:
        """
        由完整冻结计划生成执行步骤使用的稳定 SHA-256 身份。
        """
        return checkpoint.fingerprint

    @staticmethod
    def _transfer_result_payload(
        task: TransferTask,
        transferinfo: TransferInfo,
        history_id: int | None = None,
    ) -> dict[str, Any]:
        """
        构造保持插件旧对象字段不变的整理结果事件 payload。
        """
        return {
            "fileitem": task.fileitem,
            "meta": task.meta,
            "mediainfo": task.mediainfo,
            "transferinfo": transferinfo,
            "downloader": task.downloader,
            "download_hash": task.download_hash,
            "transfer_history_id": history_id,
        }

    def _durable_transfer_event(
        self,
        task: TransferTask,
        *,
        success: bool,
    ) -> Optional[tuple[str, EventType]]:
        """
        返回当前整理结果应持久化的 topic 与兼容事件类型。
        """
        if success:
            if self._is_primary_media_file(task.fileitem, task.mediainfo):
                return TRANSFER_COMPLETED_TOPIC, EventType.TransferComplete
            if self._is_subtitle_file(task.fileitem):
                return (
                    SUBTITLE_TRANSFER_COMPLETED_TOPIC,
                    EventType.SubtitleTransferComplete,
                )
            if self._is_audio_file(task.fileitem):
                return AUDIO_TRANSFER_COMPLETED_TOPIC, EventType.AudioTransferComplete
            return None
        if self._is_media_file(task.fileitem):
            return TRANSFER_FAILED_TOPIC, EventType.TransferFailed
        if self._is_subtitle_file(task.fileitem):
            return SUBTITLE_TRANSFER_FAILED_TOPIC, EventType.SubtitleTransferFailed
        if self._is_audio_file(task.fileitem):
            return AUDIO_TRANSFER_FAILED_TOPIC, EventType.AudioTransferFailed
        return None

    _TransferChain__build_transfer_result_settlement = staticmethod(_build_transfer_result_settlement)

    def _TransferChain__settle_legacy_transfer_result(
            self,
            task: TransferTask,
            transferinfo: TransferInfo,
    ) -> None:
        """
        无公开事件地原子提交旧同步调用的历史回执与任务终态。
        """
        transferhis = self.transfer_history_repository
        overwrite_declined = self._is_overwrite_declined(
            task,
            transferinfo,
            transferhis,
        )
        settlement = self._TransferChain__build_transfer_result_settlement(
            task,
            transferinfo,
            overwrite_declined=overwrite_declined,
        )
        if settlement is None:
            raise RuntimeError("旧整理兼容命令缺少可验证的执行检查点")
        writer = getattr(self, "durable_event_writer", None)
        if writer is None:
            raise RuntimeError("旧整理兼容命令缺少 durable 原子写入端口")

        def stage_history(
                staging: TransferHistoryStagingPort,
        ) -> Optional[TransferHistorySnapshot]:
            """
            按兼容结果暂存成功、失败或覆盖跳过的唯一历史投影。
            """
            if not task.fileitem or not task.fileitem.path:
                raise ValueError("整理终态缺少源文件路径")
            if overwrite_declined:
                return staging.get_success_by_src(
                    task.fileitem.path,
                    task.fileitem.storage,
                )
            if transferinfo.success:
                return add_transfer_success(
                    fileitem=task.fileitem,
                    mode=transferinfo.transfer_type or "",
                    downloader=task.downloader,
                    download_hash=task.download_hash,
                    meta=cast(MetaBase, task.meta),
                    mediainfo=cast(Union[MediaInfo, MusicInfo], task.mediainfo),
                    transferinfo=transferinfo,
                    episode_format=task.episode_format,
                    episode_detail=task.episode_detail,
                    episode_offset=task.episode_offset,
                    episode_part=task.episode_part,
                    transfer_history_oper=staging,
                )
            return add_transfer_fail(
                fileitem=task.fileitem,
                mode=transferinfo.transfer_type or "",
                downloader=task.downloader,
                download_hash=task.download_hash,
                meta=cast(MetaBase, task.meta),
                mediainfo=task.mediainfo,
                transferinfo=transferinfo,
                episode_format=task.episode_format,
                episode_detail=task.episode_detail,
                episode_offset=task.episode_offset,
                episode_part=task.episode_part,
                transfer_history_oper=staging,
            )

        def write_result() -> Any:
            """
            以相同 task_id 和执行指纹提交或回读同一终态。
            """
            return writer.transfer_result(
                topic=None,
                stage_history=stage_history,
                event_payload=self._transfer_result_payload(task, transferinfo),
                publish=None,
                settlement=settlement,
            )

        try:
            result = write_result()
        except Exception as first_error:
            logger.warning(
                "旧整理兼容命令首次结算响应不确定，按同一 task_id 回读 durable 回执：%s",
                first_error,
            )
            result = write_result()
        if not isinstance(result, TransferSettlementResult):
            raise RuntimeError("旧整理兼容命令没有返回 durable 结算结果")
        task.mark_terminal_settled()
        if transferinfo.success:
            scrape_transferinfo = transferinfo
            if (
                    task.planning_input
                    and task.planning_input.need_scrape
                    and not transferinfo.need_scrape
            ):
                scrape_transferinfo = transferinfo.model_copy(
                    update={"need_scrape": True}
                )
            self._send_metadata_scrape_event(task, scrape_transferinfo)
        assert task.admission_task_id is not None
        assert task.lease_token is not None
        self._TransferChain__forget_owned_lease(task.admission_task_id, task.lease_token)

    @staticmethod
    def _TransferChain__transfer_history_id(
            history: Optional[
                Union[TransferHistorySnapshot, TransferSettlementResult]
            ],
    ) -> Optional[int]:
        """
        统一读取旧历史投影和 task-aware 结算结果的历史标识。
        """
        if isinstance(history, TransferSettlementResult):
            return history.history_id
        return getattr(history, "id", None) if history is not None else None

    _record_downloader_cleanup_failure = staticmethod(_record_downloader_cleanup_failure)

    def _publish_transfer_result(
        self,
        event_type: EventType,
        payload: dict[str, Any],
    ) -> None:
        """
        显式分派整理结果，使运行契约可追踪每种事件的生产者。
        """
        if event_type is EventType.TransferComplete:
            self.eventmanager.send_event(EventType.TransferComplete, payload)
        elif event_type is EventType.TransferFailed:
            self.eventmanager.send_event(EventType.TransferFailed, payload)
        elif event_type is EventType.SubtitleTransferComplete:
            self.eventmanager.send_event(EventType.SubtitleTransferComplete, payload)
        elif event_type is EventType.SubtitleTransferFailed:
            self.eventmanager.send_event(EventType.SubtitleTransferFailed, payload)
        elif event_type is EventType.AudioTransferComplete:
            self.eventmanager.send_event(EventType.AudioTransferComplete, payload)
        elif event_type is EventType.AudioTransferFailed:
            self.eventmanager.send_event(EventType.AudioTransferFailed, payload)
        else:
            raise ValueError(f"不支持的整理结果事件：{event_type}")

    def _TransferChain__default_callback(
            self, task: TransferTask, transferinfo: TransferInfo, /
    ) -> Tuple[bool, str]:
        """
        原子结算整理结果；成功但无目标项的静默跳过不发布完成事件。
        """
        ret_status = True
        ret_message = ""
        meta = cast(MetaBase, task.meta)
        mediainfo = cast(Union[MediaInfo, MusicInfo], task.mediainfo)
        transfer_mode = transferinfo.transfer_type or ""

        def __notify() -> None:
            """
            完成时发送消息、移除任务等
            """
            transferinfo.file_count = (
                self.jobview.count(task.mediainfo, meta.begin_season) or 1
            )
            # 移动整理或非本地目录整理完成时，源目录统计可能已归零，需保留执行结果已累计的字节数。
            transferinfo.total_size = (
                self.jobview.size(task.mediainfo, meta.begin_season)
                or transferinfo.total_size
                or task.fileitem.size
            )
            # 发送通知，实时手动整理时不发
            if (
                    transferinfo.need_notify and (task.background or not task.manual)
                    and not self.runtime_config.transfer_success_notification_aggregation
            ):
                season_episodes = (self.jobview.season_episodes(mediainfo, meta.begin_season)
                                   if mediainfo.type == MediaType.TV else [])
                self.send_transfer_message(
                    meta=meta,
                    mediainfo=mediainfo,
                    transferinfo=transferinfo,
                    organized_episodes=season_episodes,
                    episodes_info=task.episodes_info,
                    username=task.username,
                )

        transferhis = self.transfer_history_repository
        target_dir_path = self._TransferChain__get_transfer_target_dir_path(transferinfo)
        job_id = self.jobview.get_job_id(task)
        overwrite_declined = False
        automatic_takeover_history: Optional[TransferSettlementResult] = None
        failure_count = 0
        if not transferinfo.success:
            overwrite_declined = self._is_overwrite_declined(
                task, transferinfo, transferhis
            )
        settlement = self._TransferChain__build_transfer_result_settlement(
            task,
            transferinfo,
            overwrite_declined=overwrite_declined,
        )
        if settlement is None:
            raise RuntimeError("非预览整理终态无法建立 durable 结算命令")
        durable_writer = getattr(self, "durable_event_writer", None)
        if durable_writer is None:
            raise RuntimeError("非预览整理终态缺少 durable 原子写入端口")

        if not transferinfo.success:
            # 查重闸放行同路径新版本后由 overwrite_mode 判定不覆盖，是一次正常裁决而非故障：
            # 媒体库里原有版本仍然在位，写失败记录会按同源 replace 替换原成功记录，此后该路径
            # 永远处于失败态，每个新事件都会重试并重推失败通知。此时保留原记录、不写历史、
            # 不发事件与通知、不触发重试，仅把任务置为未入库
            history = None
            if overwrite_declined:
                logger.info(
                    f"{task.fileitem.name} 未入库并保留原整理记录：{transferinfo.message}"
                )
                history = durable_writer.transfer_result(
                    topic=None,
                    stage_history=lambda staging: staging.get_success_by_src(
                        task.fileitem.path,
                        task.fileitem.storage,
                    ),
                    event_payload=self._transfer_result_payload(task, transferinfo),
                    publish=None,
                    settlement=settlement,
                )
                if not isinstance(history, TransferSettlementResult):
                    raise RuntimeError("覆盖跳过的 durable 终态没有返回结算结果")
                task.mark_terminal_settled()
                ret_message = transferinfo.message or ""
            else:
                logger.warn(f"{task.fileitem.name} 入库失败：{transferinfo.message}")
                previous_history = transferhis.get_by_src(
                    task.fileitem.path,
                    task.fileitem.storage,
                )
                failure_count = next_failed_retry_count(
                    previous_history,
                    src_path=task.fileitem.path if task.fileitem else None,
                    storage=task.fileitem.storage if task.fileitem else None,
                    file_size=task.fileitem.size if task.fileitem else None,
                    file_modify_time=task.fileitem.modify_time if task.fileitem else None,
                    fileid=task.fileitem.fileid if task.fileitem else None,
                )
                durable_event = self._durable_transfer_event(task, success=False)
                topic = durable_event[0] if durable_event else None
                event_type = durable_event[1] if durable_event else None
                event_payload = self._transfer_result_payload(task, transferinfo)
                history = durable_writer.transfer_result(
                    topic=topic,
                    stage_history=lambda writer: add_transfer_fail(
                        fileitem=task.fileitem,
                        mode=transfer_mode,
                        downloader=task.downloader,
                        download_hash=task.download_hash,
                        meta=meta,
                        mediainfo=task.mediainfo,
                        transferinfo=transferinfo,
                        retry_count=failure_count,
                        auto_paused=failure_count >= max_failed_retries(),
                        episode_format=task.episode_format,
                        episode_detail=task.episode_detail,
                        episode_offset=task.episode_offset,
                        episode_part=task.episode_part,
                        transfer_history_oper=writer,
                    ),
                    event_payload=event_payload,
                    publish=(
                        lambda payload: self._publish_transfer_result(
                            event_type, payload
                        )
                        if event_type is not None
                        else None
                    ),
                    settlement=settlement,
                )
                if not isinstance(history, TransferSettlementResult):
                    raise RuntimeError("整理失败 durable 终态没有返回结算结果")
                task.mark_terminal_settled()
                automatic_takeover_history = history

                # 失败计数不是终态真相，只能在原子历史与 pending 结算成功后更新。
                record_transfer_failure(
                    task.fileitem.path if task.fileitem else None,
                    task.fileitem.storage if task.fileitem else None,
                    file_size=task.fileitem.size if task.fileitem else None,
                    file_modify_time=task.fileitem.modify_time if task.fileitem else None,
                    fileid=task.fileitem.fileid if task.fileitem else None,
                )

                self.queue_failed_transfer_notification(
                    task=task,
                    transferinfo=transferinfo,
                    history_id=self._TransferChain__transfer_history_id(history),
                    retry_count=failure_count,
                    auto_paused=failure_count >= max_failed_retries(),
                )
                ret_message = transferinfo.message or ""

            self.jobview.fail_task(task)

            ret_status = False

        else:
            logger.info(f"{task.fileitem.name} 入库成功：{target_dir_path or ''}")
            # 静默跳过沿用成功终态，但没有目标文件可供完成事件的消费者处理。
            durable_event = (
                self._durable_transfer_event(task, success=True)
                if transferinfo.target_item is not None
                else None
            )
            topic = durable_event[0] if durable_event else None
            event_type = durable_event[1] if durable_event else None
            event_payload = self._transfer_result_payload(task, transferinfo)
            history = durable_writer.transfer_result(
                topic=topic,
                stage_history=lambda writer: add_transfer_success(
                    fileitem=task.fileitem,
                    mode=transfer_mode,
                    downloader=task.downloader,
                    download_hash=task.download_hash,
                    meta=meta,
                    mediainfo=mediainfo,
                    transferinfo=transferinfo,
                    episode_format=task.episode_format,
                    episode_detail=task.episode_detail,
                    episode_offset=task.episode_offset,
                    episode_part=task.episode_part,
                    transfer_history_oper=writer,
                ),
                event_payload=event_payload,
                publish=(
                    lambda payload: self._publish_transfer_result(
                        event_type, payload
                    )
                    if event_type is not None
                    else None
                ),
                settlement=settlement,
            )
            if not isinstance(history, TransferSettlementResult):
                raise RuntimeError("整理成功 durable 终态没有返回结算结果")
            task.mark_terminal_settled()

            # 失败预算同样只能在 持久成功终态提交后重置。
            clear_transfer_failures(
                task.fileitem.path if task.fileitem else None,
                task.fileitem.storage if task.fileitem else None,
            )

            target_files = transferinfo.file_list_new
            if target_files:
                with job_lock:
                    if self._success_target_files.get(job_id):
                        self._success_target_files[job_id].extend(target_files)
                    else:
                        self._success_target_files[job_id] = list(target_files)

            self.jobview.finish_task(task)

            self._record_scrape_target(task, transferinfo)
            self.notify_successful_transfer(task, transferinfo)

        # 成功汇总需要季集元数据；缺少元数据的规划拒绝只走失败反馈。
        if task.meta is not None and self.jobview.is_finished(task):
            with job_lock:
                transferinfo.file_list_new = list(dict.fromkeys(
                    self._success_target_files.pop(job_id, [])
                    or transferinfo.file_list_new
                    or []
                ))
            __notify()
            if not task.transfer_batch_id:
                self._send_metadata_scrape_event(task, transferinfo)

        # 只要该种子的所有任务都已整理完成，则设置种子状态为已整理
        self._TransferChain__mark_torrent_completed_if_done(task.download_hash, task.downloader)

        # 种子按自身任务判定完成，避免同媒体的其它种子失败阻塞清理。
        if transferinfo.transfer_type == "move" and self._can_cleanup_transfer(task):
            self._cleanup_successful_transfer(task, transferhis, history)

        self._schedule_automatic_ai_takeover(
            task=task, transferinfo=transferinfo, history=automatic_takeover_history,
            retry_count=failure_count,
        )

        return ret_status, ret_message

    def _schedule_automatic_ai_takeover(
            self, *, task: TransferTask, transferinfo: TransferInfo,
            history: Optional[TransferSettlementResult], retry_count: int,
    ) -> None:
        """
        只为本次新提交的安全失败回执提交 AI 分析，避免重复结算重复唤醒。

        :param task: 产生失败回执的整理任务
        :param transferinfo: 本次整理结果与失败阶段
        :param history: 新结算回执；非 AI 场景为 None
        :param retry_count: 当前失败周期已消耗的次数
        """
        if history is None or history.already_settled:
            return
        try:
            self._maybe_take_over_failed_transfer(
                history_id=history.history_id, task_id=task.admission_task_id,
                error=transferinfo.message or "", failure_stage=transferinfo.failure_stage,
                retry_count=retry_count, username=task.username,
            )
        except Exception as error:
            logger.error("整理失败后的智能助手接管提交失败：%s", error, exc_info=True)

    def _can_cleanup_transfer(self, task: TransferTask) -> bool:
        """
        下载任务按种子判定成功；无种子整理沿用整个媒体作业的完成边界。

        :param task: 已完成结算的当前整理任务
        :return: 该种子或无种子作业是否全部成功
        """
        if task.download_hash:
            return cast(bool, self.jobview.is_torrent_success(task.download_hash))
        return cast(bool, self.jobview.is_success(task))

    def _cleanup_successful_transfer(
            self, task: TransferTask, transferhis: TransferHistoryRepository,
            history: TransferSettlementResult,
    ) -> None:
        """
        成功移动结算后清理下载器和空目录，清理失败仅更新反馈状态。
        """
        tasks = self.jobview.success_tasks(
            task.mediainfo, cast(MetaBase, task.meta).begin_season
        )
        system_config_oper = get_configured_system_config()
        transfer_exclude_words = system_config_oper.get(
            SystemConfigKey.TransferExcludeWords
        )
        # 挂载盘空目录清理默认开启
        delete_mounted_local_disk_empty_dirs = system_config_oper.get(
            SystemConfigKey.MountedLocalDiskDeleteEmptyDirs
        ) is not False
        mounted_filesystem_cache: Dict[Path, bool] = {}
        processed_hashes = set()
        for t in tasks:
            if t.download_hash and t.download_hash not in processed_hashes:
                # 检查该种子的所有任务（跨作业）是否都已成功
                if self.jobview.is_torrent_success(t.download_hash):
                    processed_hashes.add(t.download_hash)
                    # 检查与删除之间不能被下载链在同一任务上追加文件，否则会连同新文件一起删掉，
                    # 见 downloader_task_locks。
                    with downloader_task_locks.hold({t.download_hash}):
                        removable = self._can_delete_torrent(
                            t.download_hash, t.downloader, transfer_exclude_words
                        )
                        removed = removable and self.remove_torrents(
                            t.download_hash, downloader=t.downloader
                        )
                    if removable:
                        if removed:
                            logger.info(
                                f"移动模式删除种子成功：{t.download_hash}"
                            )
                        else:
                            cleanup_error = (
                                f"下载器 {t.downloader or '默认'} 未能清理任务 {t.download_hash}"
                            )
                            logger.error(
                                "媒体已入库，但下载器任务清理失败：%s",
                                t.download_hash,
                            )
                            self._record_downloader_cleanup_failure(
                                transferhis,
                                download_hash=t.download_hash,
                                fallback_history_id=(
                                    self._TransferChain__transfer_history_id(history)
                                ),
                                cleanup_error=cleanup_error,
                            )
                            self.post_message(
                                Message(
                                    mtype=MessageType.Manual,
                                    title="媒体已入库，但下载器清理失败",
                                    text=(
                                        f"任务：{t.download_hash}\n{cleanup_error}\n"
                                        "请检查下载器连接和任务状态后手动清理。"
                                    ),
                                    username=t.username,
                                    link=self.runtime_config.history_url,
                                )
                            )
            if (
                    not t.download_hash
                    and t.fileitem
                    and self._should_delete_empty_source_directories(
                        t,
                        delete_mounted_local_disk_empty_dirs,
                        mounted_filesystem_cache,
                    )
            ):
                try:
                    StorageChain().delete_media_file(t.fileitem, delete_self=False)
                except Exception as cleanup_error:
                    # 空源目录清理发生在成功结算与成功通知之后，失败只能记录，
                    # 不能中断回调尾部的 AI 接管登记等收尾，也不能把已入库结果改判失败。
                    logger.error(
                        "清理整理后的空源目录失败：%s - %s",
                        getattr(t.fileitem, "path", None),
                        cleanup_error,
                        exc_info=True,
                    )

    def queue_failed_transfer_notification(
            self,
            *,
            task: TransferTask,
            transferinfo: TransferInfo,
            history_id: Optional[int],
            manual_identity: bool = False,
            retry_count: Optional[int] = None,
            auto_paused: bool = False,
    ) -> None:
        """
        按配置逐条发送或按媒体聚合整理失败通知，供第三方整理补丁复用。
        """
        notification = build_failure_notification(
            task, transferinfo, history_id, manual_identity=manual_identity,
            retry_count=retry_count, auto_paused=auto_paused,
        )
        if not self.runtime_config.transfer_failure_notification_aggregation:
            self._send_transfer_failure_notifications([notification])
            return
        try:
            self.failure_notification_aggregator.schedule(
                group_key=build_transfer_failure_group_key(task),
                notification=notification,
                callback=self._send_transfer_failure_notifications,
                loop=main_loop_registry.require(),
            )
        except Exception as err:
            logger.error(f"加入整理失败通知聚合缓冲失败，将立即发送：{err}")
            self._send_transfer_failure_notifications([notification])

    def _send_transfer_failure_notifications(
            self,
            notifications: List[TransferFailureNotification],
    ) -> None:
        """
        渲染失败分组，并按单条或批量上下文选择交互按钮后发送。
        """
        if not notifications:
            return
        first = notifications[0]
        title, text = render_transfer_failure_notification(notifications)
        buttons = (
            self.build_failed_transfer_buttons(first.history_id)
            if len(notifications) == 1
            else [[{"text": "批量处理", "url": self.runtime_config.history_url}]]
        )
        self.post_message(Message(
            mtype=MessageType.Manual, title=title, text=text, image=first.image,
            username=first.username, link=self.runtime_config.history_url, buttons=buttons,
        ))

    def _TransferChain__mark_torrent_completed_if_done(
            self,
            download_hash: Optional[str],
            downloader: Optional[str],
            history_exists: bool = True,
    ) -> None:
        """
        当同一种子的内存任务全部成功、持久任务全部注销且下载完成时，回写已整理标签。

        "确认已完成"到"写入标签"整段持有 ``downloader_task_locks``：下载链在同一季包上追加新集时
        也持有这把锁。否则可能出现"这里刚确认完成 → 下载链追加了一个数据已齐的文件 → 这里写入标签"，
        下载器模块写标签后的复核看不到未完成文件，标签留下，追加的文件就再也不会进入下载器整理。

        :param download_hash: 下载任务的 Hash；为空时不打标
        :param downloader: 下载器实例名称
        :param history_exists: 是否有足以确认整理结果的历史依据
        """
        if (
                not history_exists
                or not download_hash
                or not self.jobview.is_torrent_success(download_hash)
        ):
            return
        with downloader_task_locks.hold({download_hash}):
            # 作业视图只包含已登记的整理任务；多集种子部分文件先下载完成时，
            # 剩余文件尚未产生任务，此时打已整理标签会使下载器轮询永久跳过
            # 剩余文件（#6009），因此必须确认种子已整体下载完成。
            if not self._TransferChain__is_torrent_download_completed(download_hash, downloader):
                logger.debug(
                    f"种子 {download_hash} 尚未下载完成或状态未知，暂不设置已整理标签"
                )
                return
            if not self.jobview.is_torrent_success(download_hash):
                logger.debug(
                    f"种子 {download_hash} 存在未成功的整理任务，暂不设置已整理标签"
                )
                return
            try:
                # 重启每次只回放部分文件，剩余文件及失败记录必须以持久层为准。
                if self.transfer_admission_repository.has_torrent_tasks(
                        download_hash=download_hash, downloader=downloader,
                ):
                    logger.debug(f"种子 {download_hash} 仍有未成功结算的持久整理任务，暂不设置已整理标签")
                    return
            except Exception as error:
                logger.error(f"核实种子 {download_hash} 持久整理任务失败，暂不设置已整理标签：{error}")
                return
            self.transfer_completed(hashs=download_hash, downloader=downloader)
            self._transfer_scan_size_records().pop((downloader, download_hash), None)

    def _TransferChain__is_torrent_download_completed(
            self, download_hash: str, downloader: Optional[str]
    ) -> bool:
        """
        确认种子下载完成；查询失败或缺失时记录原因，不把未知状态当作完成。
        """
        try:
            # Hash 已唯一定位任务；工作流自定义标签或调整 TORRENT_TAG 后的任务也要能回写。
            torrents = self.list_torrents(hashs=download_hash, downloader=downloader, include_all_tags=True)
            if not torrents:
                logger.warning(
                    f"下载器 {downloader} 中未查询到种子 {download_hash}，无法回写已整理标签，请检查种子是否已移除或历史关联是否正确"
                )
                return False
            if not all(_selected_part_downloaded(torrent) for torrent in torrents):
                return False
            return not self._TransferChain__selection_changed_since_scan(download_hash, downloader, torrents)
        except Exception as e:
            logger.error(f"检查种子 {download_hash} 下载进度失败：{e}")
            return False

    def _TransferChain__selection_changed_since_scan(
            self, download_hash: str, downloader: Optional[str], torrents: List[DownloaderTorrent],
    ) -> bool:
        """
        判断任务交给整理之后，选中的文件是否变了（同一季包被追加了新文件）。

        整理只处理扫描时已存在的文件；之后追加的文件如果在整理期间就下载完成，任务依然是"已完成"，
        直接打"已整理"会让新文件永远不再进入下载器整理。此时不打标签，任务留在待整理列表，
        下一轮整理会跳过已整理过的文件，只整理新文件。

        "已整理"必须对应实际扫描过的那批文件：
        - 发现变化后保留扫描记录、不删除：同一任务这一轮可能还有别的整理回调（例如同一种子的其他文件
          稍后整理完成，或"补打已整理"），删掉记录的话它们会退回"没有记录"的处理，把没整理过的新文件
          标成已整理。记录只在下一轮扫描时被新值覆盖，或在成功写入"已整理"后删除；例外是本轮有已下完的文件因依赖
          未下完而延期（见 ``_TransferCandidatePlanner.deferred_items``）：规划时即删除记录，按下面"没有扫描记录"处理；
        - 没有扫描记录（重启后回放的整理任务、手动整理等）时无法核实。任务在下载器整理轮询范围内的，
          按"已变化"处理不打标签，下一轮轮询会重新扫描、记录选中大小，跳过已整理过的文件后再打标签；
          不在轮询范围内的，标签不影响轮询（轮询本来就扫不到它），沿用原有判断，照常打标签供其他
          工具使用；
        - 下载器给不出选中大小时无法比较，沿用原有判断。

        :param download_hash: 任务 hash
        :param downloader: 下载器名称
        :param torrents: 刚查询到的任务
        :return: 选中大小与扫描时不同时返回 True
        """
        records = self._transfer_scan_size_records()
        key = (downloader, download_hash)
        if key not in records:
            if self._covered_by_downloader_polling(torrents[0]):
                logger.info(f"种子 {download_hash} 没有本轮扫描记录，无法核实整理的是哪批文件，留给下一轮下载器整理重新扫描")
                return True
            return False
        scanned = records[key]
        current = getattr(torrents[0], "selected_size", None)
        if scanned is None or current is None or current == scanned:
            return False
        logger.info(f"种子 {download_hash} 在整理期间追加了新文件，暂不设置已整理标签，等待下一轮整理")
        return True

    def _TransferChain__finish_job_execution(
            self,
            task: TransferTask,
            *,
            terminal: bool = True,
            terminal_settlement: Optional[bool] = None,
    ) -> bool:
        """
        结束内存执行，只接受原子终态回执并保留未结算任务供恢复。
        """
        marker = getattr(self.jobview, "finish_execution", None)
        if marker:
            marker(task)
        if task.preview:
            return True
        if terminal:
            if terminal_settlement:
                if task.admission_task_id and task.lease_token:
                    self._TransferChain__forget_owned_lease(
                        task.admission_task_id,
                        task.lease_token,
                    )
                return True
            self._TransferChain__release_task_claim(
                task,
                error="整理终态未完成 durable 原子结算",
            )
            return False
        self._TransferChain__release_task_claim(task)
        return True

    def _TransferChain__fail_transfer_task(
            self, task: TransferTask, error: object = "整理任务处理失败"
    ) -> None:
        """
        清理作业视图，并在执行冲突时原子删除 持久化 恢复证据。
        """
        _discard_corrupt_transfer_task(self.transfer_execution_repository, task, error)
        self.jobview.fail_unfinished_task(task)
        self.jobview.try_remove_job(task)
        self._finish_scrape_batch_task(task)
