"""
历史删除命令及其事务端口。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from app.application.storage import StorageSnapshot, storage_module_invocation
from app.application.transfer.execution import (
    TransferExecutionRepository,
)
from app.application.transfer.recovery import TransferRecoveryCommand
from app.schemas.common import JsonData
from app.schemas.file import FileURI
from app.schemas.history import TransferHistoryDeleteResult, TransferHistoryDeleteStep


@dataclass(frozen=True, slots=True)
class HistoryMutationResult:
    """
    描述历史记录维护操作是否成功及兼容提示。

    :param success: 历史维护操作是否成功
    :param message: 操作结果的可读说明，默认空字符串
    """

    success: bool
    message: str = ""


class DownloadHistoryMutationRepository(Protocol):
    """
    下载历史删除用例需要的最小持久化端口。

    只暂存删除，由调用方通过工作单元提交或回滚。
    """

    def stage_delete_history(self, history_id: int) -> None:
        """
        暂存下载历史删除。

        :param history_id: 目标历史记录的数据库主键
        """
        ...


class TransferHistoryMutationRecord(Protocol):
    """
    整理历史删除用例读取的稳定字段投影。
    """

    @property
    def status(self) -> bool:
        """
        返回整理是否成功，用于区分未生成目标与目标快照缺失。

        :return: 整理成功时为 True，失败时为 False
        """
        ...

    @property
    def mode(self) -> Optional[str]:
        """
        返回整理方式标识（如 link、copy、move、softlink、reflink）。

        :return: 记录保存的整理方式；旧记录或未记录时为 None
        """
        ...

    @property
    def dest(self) -> Optional[str]:
        """
        返回历史记录保存的目标路径。

        :return: 已记录的目标文件或目录路径；未生成目标时为 None
        """
        ...

    @property
    def dest_storage(self) -> Optional[str]:
        """
        返回目标存储标识。

        :return: 目标文件所在的存储配置标识；未记录时为 None
        """
        ...

    @property
    def transfer_task_id(self) -> Optional[str]:
        """
        返回持久整理任务标识。

        :return: 关联的持久整理任务标识；旧历史未记录时为 None
        """
        ...

    @property
    def transfer_settlement_revision(self) -> Optional[int]:
        """
        返回持久整理失败回执的结算版本。

        :return: 对应持久任务终态回执的结算版本；未记录时为 None
        """
        ...

    @property
    def src(self) -> Optional[str]:
        """
        返回源路径。

        :return: 整理前的源文件或目录路径；未记录时为 None
        """
        ...

    @property
    def src_storage(self) -> Optional[str]:
        """
        返回源存储标识。

        :return: 源文件所在的存储配置标识；未记录时为 None
        """
        ...

    @property
    def src_fileitem(self) -> Optional[JsonData]:
        """
        返回源文件项快照。

        :return: 源文件项的冻结 JSON 快照；未记录时为 None
        """
        ...

    @property
    def dest_fileitem(self) -> Optional[JsonData]:
        """
        返回目标文件项快照。

        :return: 目标文件项的冻结 JSON 快照；未记录时为 None
        """
        ...

    @property
    def title(self) -> Optional[str]:
        """
        返回识别出的标准媒体标题。

        :return: 记录保存的标准媒体标题；未识别或未记录时为 None
        """
        ...

    @property
    def year(self) -> Optional[str]:
        """
        返回媒体发行年份。

        :return: 记录保存的发行年份文本；未知时为 None
        """
        ...

    @property
    def type(self) -> Optional[str]:
        """
        返回媒体类型。

        :return: 电影、电视剧或音乐等类型文本；未记录时为 None
        """
        ...

    @property
    def media_source(self) -> Optional[str]:
        """
        返回标准媒体数据源标识。

        :return: 记录保存的媒体数据源标识；未识别或未记录时为 None
        """
        ...

    @property
    def media_id(self) -> Optional[str]:
        """
        返回数据源原生媒体标识。

        :return: 记录保存的数据源原生媒体 ID；未识别或未记录时为 None
        """
        ...

    @property
    def seasons(self) -> Optional[str]:
        """
        返回已识别的季号或季范围文本。

        :return: 剧集记录的季号文本；电影或未记录时为 None
        """
        ...

    @property
    def episodes(self) -> Optional[str]:
        """
        返回已识别的集号或集范围文本。

        :return: 剧集记录的集号文本；电影或未记录时为 None
        """
        ...

    @property
    def image(self) -> Optional[str]:
        """
        返回关联媒体的展示图片地址。

        :return: 历史记录保存的海报或封面地址；未记录时为 None
        """
        ...

    @property
    def downloader(self) -> Optional[str]:
        """
        返回关联下载器名称。

        :return: 记录保存的下载器配置名称；未关联或未记录时为 None
        """
        ...

    @property
    def download_hash(self) -> Optional[str]:
        """
        返回下载任务 Hash。

        :return: 下载器中的任务哈希标识；未记录时为 None
        """
        ...

    @property
    def cleanup_status(self) -> Optional[str]:
        """
        返回媒体入库后的下载器清理状态。

        :return: 媒体入库后下载器清理的当前状态；未记录时为 None
        """
        ...


class TransferHistoryMutationRepository(Protocol):
    """
    整理历史删除与清理用例需要的最小持久化端口。

    变更只在调用方事务内暂存，不自行提交。
    """

    def get(self, history_id: int) -> Optional[TransferHistoryMutationRecord]:
        """
        读取整理历史。

        :param history_id: 目标历史记录的数据库主键
        :return: 删除前需要的稳定历史字段；记录不存在时返回 None
        """
        ...

    def stage_delete(self, history_id: int) -> None:
        """
        暂存整理历史删除。

        :param history_id: 目标历史记录的数据库主键
        """
        ...

    def stage_truncate(self) -> None:
        """
        暂存全部整理历史删除。
        """
        ...

    def stage_update_cleanup_status(
        self,
        history_id: int,
        cleanup_status: str,
        cleanup_error: Optional[str] = None,
    ) -> None:
        """
        暂存整理历史的下载器清理状态更新。

        :param history_id: 目标历史记录的数据库主键
        :param cleanup_status: 拟写入的下载器清理状态
        :param cleanup_error: 清理失败的错误说明；无错误时为 None
        """
        ...


class DownloadFileMutationRepository(Protocol):
    """
    整理历史删除时关联下载文件状态更新端口。

    只暂存文件删除标记，由历史用例统一提交，不删除真实文件。
    """

    def stage_delete_file_by_fullpath(self, fullpath: str) -> None:
        """
        暂存下载文件删除状态。

        :param fullpath: 下载文件的完整路径
        """
        ...


class HistoryUnitOfWork(Protocol):
    """
    同步历史维护用例使用的事务端口。
    """

    def commit(self) -> None:
        """
        提交当前事务。
        """
        ...

    def rollback(self) -> None:
        """
        回滚当前事务。
        """
        ...


class DownloadHistoryMutationCommand:
    """
    统一提交下载历史删除，避免 API 直接持有数据库事务。
    """

    def __init__(
        self,
        *,
        repository: DownloadHistoryMutationRepository,
        unit_of_work: HistoryUnitOfWork,
    ) -> None:
        """
        保存下载历史持久化和事务端口。
        """
        self._repository = repository
        self._unit_of_work = unit_of_work

    def delete(self, history_id: int) -> HistoryMutationResult:
        """
        暂存并提交单条下载历史删除。
        """
        self._repository.stage_delete_history(history_id)
        self._commit()
        return HistoryMutationResult(True)

    def _commit(self) -> None:
        """
        提交事务，失败时回滚。
        """
        try:
            self._unit_of_work.commit()
        except Exception:
            self._unit_of_work.rollback()
            raise


class TransferHistoryMutationCommand:
    """
    协调整理历史、关联文件状态和外部存储删除。
    """

    def __init__(
        self,
        *,
        repository: TransferHistoryMutationRepository,
        download_repository: DownloadFileMutationRepository,
        transfer_execution_repository: TransferExecutionRepository,
        unit_of_work: HistoryUnitOfWork,
        file_item_factory: Callable[[dict[str, JsonData]], Any],
        delete_media_file: Callable[[Any], bool],
        publish_download_file_deleted: Callable[[dict[str, Any]], None],
        publish_history_deleted: Callable[[dict[str, Any]], None],
        clear_failures: Callable[[Optional[str], Optional[str]], None],
        file_exists: Optional[Callable[[Any], Optional[bool]]] = None,
    ) -> None:
        """
        保存历史事务、存储删除、事件和失败状态清理端口。
        """
        self._repository = repository
        self._download_repository = download_repository
        self._transfer_execution_repository = transfer_execution_repository
        self._unit_of_work = unit_of_work
        self._file_item_factory = file_item_factory
        self._file_exists = file_exists or (lambda _fileitem: True)
        self._delete_media_file = delete_media_file
        self._publish_download_file_deleted = publish_download_file_deleted
        self._publish_history_deleted = publish_history_deleted
        self._clear_failures = clear_failures

    @storage_module_invocation()
    def delete(
        self,
        history_id: int,
        *,
        delete_source: bool = False,
        delete_destination: bool = False,
    ) -> TransferHistoryDeleteResult:
        """
        删除整理记录并返回源、目标文件及历史记录的分项结果。
        """
        history = self._repository.get(history_id)
        if not history:
            return TransferHistoryDeleteResult(
                source=TransferHistoryDeleteStep(status="not_requested"),
                destination=TransferHistoryDeleteStep(status="not_requested"),
                history="not_found",
                message="记录不存在",
            )
        if history.transfer_task_id:
            settlement_revision = history.transfer_settlement_revision
            if not settlement_revision:
                return TransferHistoryDeleteResult(
                    source=TransferHistoryDeleteStep(status="not_requested"),
                    destination=TransferHistoryDeleteStep(status="not_requested"),
                    history="retained",
                    message="持久整理失败记录缺少结算版本，请刷新后重试",
                )
            discard = TransferRecoveryCommand(
                self._transfer_execution_repository
            ).discard_failed(
                task_id=history.transfer_task_id,
                history_id=history_id,
                settlement_revision=settlement_revision,
            )
            if not discard.discarded:
                return TransferHistoryDeleteResult(
                    source=TransferHistoryDeleteStep(status="not_requested"),
                    destination=TransferHistoryDeleteStep(status="not_requested"),
                    history="retained",
                    message=discard.message,
                )

        snapshot = StorageSnapshot.capture()
        src_fileitem = self._bind_fileitem_payload(history.src_fileitem, snapshot)
        dest_fileitem = self._bind_fileitem_payload(history.dest_fileitem, snapshot)
        source_result, destination_result = self._delete_requested_files(
            history,
            src_fileitem=src_fileitem,
            dest_fileitem=dest_fileitem,
            delete_source=delete_source,
            delete_destination=delete_destination,
        )
        source_completed = source_result.status in {"deleted", "already_missing"}
        all_requested_completed = all(
            step.status in {"not_requested", "deleted", "already_missing"}
            for step in (source_result, destination_result)
        )

        if source_completed:
            self._stage_source_deleted(src_fileitem, snapshot=snapshot)

        if all_requested_completed:
            self._repository.stage_delete(history_id)

        if source_completed or all_requested_completed:
            self._commit()
        if source_completed:
            self._publish_download_file_deleted({
                "src": history.src,
                "hash": history.download_hash,
            })
        if all_requested_completed:
            self._clear_failures(history.src, history.src_storage)
        self._publish_history_deleted(
            self._history_deleted_payload(
                history_id=history_id,
                history=history,
                src_fileitem=src_fileitem,
                dest_fileitem=dest_fileitem,
                delete_source=delete_source,
                delete_destination=delete_destination,
                source_result=source_result,
                destination_result=destination_result,
                history_deleted=all_requested_completed,
                snapshot=snapshot,
            )
        )

        return TransferHistoryDeleteResult(
            source=source_result,
            destination=destination_result,
            history="deleted" if all_requested_completed else "retained",
            message=(
                "已删除整理记录"
                if all_requested_completed
                else next(
                    (
                        step.message
                        for step in (source_result, destination_result)
                        if step.status == "failed" and step.message
                    ),
                    "整理记录已保留，部分文件处理失败",
                )
            ),
        )

    def resolve_cleanup(self, history_id: int) -> HistoryMutationResult:
        """
        确认下载器任务已由用户清理，并关闭历史中的独立清理失败状态。
        """
        history = self._repository.get(history_id)
        if not history:
            return HistoryMutationResult(False, "整理记录不存在")
        if history.cleanup_status == "resolved":
            return HistoryMutationResult(True, "下载器清理状态已确认")
        if history.cleanup_status != "failed":
            return HistoryMutationResult(False, "这条记录没有待确认的下载器清理失败")
        self._repository.stage_update_cleanup_status(history_id, "resolved", None)
        self._commit()
        return HistoryMutationResult(True, "已标记下载器任务为人工清理完成")

    def _delete_requested_files(
        self,
        history: TransferHistoryMutationRecord,
        *,
        src_fileitem: Optional[dict[str, Any]],
        dest_fileitem: Optional[dict[str, Any]],
        delete_source: bool,
        delete_destination: bool,
    ) -> tuple[TransferHistoryDeleteStep, TransferHistoryDeleteStep]:
        """
        按整理方式决定源与目标文件的删除先后，两步都会执行且互不短路。

        源与目标各占一份目录项时先删源文件：删除大文件的耗时发生在媒体库目录仍存在
        期间，目标目录消失后随即提交并通知订阅方。以下情况保持先删目标再删源：

        - 软链接：先删源会使目标变为断链，本地存储依赖 ``stat`` 判定存在性时会误判为
          目标已不存在而残留。整理方式为空的旧记录无法排除软链接，按同样顺序处理。
        - 移动：整理后源文件已不在原处，先删源没有收益；部分网盘移动后两端文件项共用
          同一文件标识，原路径又有新文件时先删源会跳过目标目录的清理。
        """
        if not history.mode or history.mode == "softlink" or "move" in history.mode:
            destination_result = self._delete_destination(
                history,
                bound_fileitem=dest_fileitem,
                requested=delete_destination,
            )
            source_result = self._delete_file(
                src_fileitem if delete_source else None,
                requested=delete_source,
                label="源文件",
            )
            return source_result, destination_result

        source_result = self._delete_file(
            src_fileitem if delete_source else None,
            requested=delete_source,
            label="源文件",
        )
        destination_result = self._delete_destination(
            history,
            bound_fileitem=dest_fileitem,
            requested=delete_destination,
        )
        return source_result, destination_result

    def _delete_destination(
        self,
        history: TransferHistoryMutationRecord,
        *,
        bound_fileitem: Optional[dict[str, Any]],
        requested: bool,
    ) -> TransferHistoryDeleteStep:
        """
        失败且没有任何目标证据时跳过文件清理，残缺的已有目标仍按原校验处理。

        :param history: 仓储读取的历史快照，不使用请求体中的路径或整理状态
        :param bound_fileitem: 已按本次删除快照绑定的目标文件项副本；缺失或无效时为 None
        :param requested: 用户是否请求删除目标文件
        :return: 未生成目标时返回 already_missing，其余情况返回实际文件清理结果
        """
        if requested and history.dest_fileitem is None and history.status is False and not history.dest:
            return TransferHistoryDeleteStep(status="already_missing", message="整理失败，未生成目标文件")
        return self._delete_file(
            bound_fileitem if requested else None,
            requested=requested,
            label="目标文件",
        )

    def _delete_file(
        self,
        payload: Optional[dict[str, Any]],
        *,
        requested: bool,
        label: str,
    ) -> TransferHistoryDeleteStep:
        """
        删除一个文件目标；原目标已不存在时按完成处理，失败不抛出以便继续汇总其他步骤。
        """
        if not requested:
            return TransferHistoryDeleteStep(status="not_requested")
        if payload is None:
            return TransferHistoryDeleteStep(
                status="failed",
                message=f"{label}历史数据无效",
            )
        try:
            fileitem = self._file_item_factory(payload)
            if self._file_exists(fileitem) is False:
                return TransferHistoryDeleteStep(status="already_missing")
            if not self._delete_media_file(fileitem):
                return TransferHistoryDeleteStep(
                    status="failed",
                    message=f"{fileitem.path} 删除失败",
                )
        except Exception:
            return TransferHistoryDeleteStep(status="failed", message=f"{label}删除失败")
        return TransferHistoryDeleteStep(status="deleted")

    def _stage_source_deleted(
        self,
        bound: Optional[dict[str, Any]],
        *,
        snapshot: StorageSnapshot,
    ) -> None:
        """
        只标记同一账号的下载文件 URI，首实例可兼容旧类型键，远端不触碰本地裸路径。

        :param bound: 已按本次删除快照绑定的源文件项副本；无效时跳过
        :param snapshot: 本次删除入口冻结的存储身份快照
        """
        if bound is None:
            return
        storage = bound.get("storage", "local")
        if not isinstance(storage, str) or not storage:
            return
        source = self._file_item_factory(bound)
        path = Path(source.path).as_posix()
        for reference in snapshot.get_aliases(storage):
            self._download_repository.stage_delete_file_by_fullpath(FileURI(storage=reference, path=path).uri)

    @classmethod
    def _bind_fileitem_payload(
        cls,
        value: Optional[JsonData],
        snapshot: StorageSnapshot,
    ) -> Optional[dict[str, Any]]:
        """
        使用本次删除快照绑定合法文件项并生成普通可写副本，缺失或无效数据返回 None。
        """
        payload = cls._file_item_payload(value)
        return snapshot.bind_fileitem_payload(payload) if payload is not None else None

    @staticmethod
    def _history_deleted_payload(
        *,
        history_id: int,
        history: TransferHistoryMutationRecord,
        src_fileitem: Optional[dict[str, Any]],
        dest_fileitem: Optional[dict[str, Any]],
        delete_source: bool,
        delete_destination: bool,
        source_result: TransferHistoryDeleteStep,
        destination_result: TransferHistoryDeleteStep,
        history_deleted: bool,
        snapshot: StorageSnapshot,
    ) -> dict[str, Any]:
        """
        构造整理历史删除事件载荷，复用本次删除已解析的存储实例身份与文件项副本。

        历史中缺失或结构无效的文件项保持为空值，不影响删除结果。
        """
        return {
            "history_id": history_id,
            "title": history.title,
            "year": history.year,
            "type": history.type,
            "media_source": (
                str(history.media_source)
                if history.media_source is not None
                else None
            ),
            "media_id": history.media_id,
            "seasons": history.seasons,
            "episodes": history.episodes,
            "image": history.image,
            "src": history.src,
            "src_storage": (
                snapshot.get_id(history.src_storage)
                if history.src_storage is not None
                else None
            ),
            "src_fileitem": src_fileitem,
            "dest": history.dest,
            "dest_storage": (
                snapshot.get_id(history.dest_storage)
                if history.dest_storage is not None
                else None
            ),
            "dest_fileitem": dest_fileitem,
            "downloader": history.downloader,
            "download_hash": history.download_hash,
            "delete_source": delete_source,
            "delete_destination": delete_destination,
            "source_status": source_result.status,
            "destination_status": destination_result.status,
            "history_deleted": history_deleted,
        }

    @staticmethod
    def _file_item_payload(value: JsonData) -> Optional[dict[str, JsonData]]:
        """
        仅接受可安全构造文件项的历史 JSON 对象。
        """
        return value if isinstance(value, dict) else None

    def truncate(self) -> HistoryMutationResult:
        """
        在单一事务中清空旧历史，并保留当前失败任务记录。
        """
        self._repository.stage_truncate()
        self._commit()
        return HistoryMutationResult(True, "已清空旧整理记录，失败任务记录已保留")

    def _commit(self) -> None:
        """
        提交历史事务，失败时回滚且不发布事件或清缓存。
        """
        try:
            self._unit_of_work.commit()
        except Exception:
            self._unit_of_work.rollback()
            raise
