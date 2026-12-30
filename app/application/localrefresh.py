"""
合并本地媒体目录的整理、刮削和存储变更，按启动生命周期提交到宿主管理的工作线程。
"""

import time
from collections.abc import Callable, Iterable
from contextvars import Context
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from time import time as timestamp
from typing import Optional

from app.application.mediaserver import (
    LibraryChangePath,
    LocalCandidateQuery,
    LocalIndexBatch,
    MediaLibraryScope,
    MediaServerRepository,
)
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.runtime.thread import ThreadHelper
from app.schemas.exception import BusinessRejectedError
from app.schemas.mediaserver import LocalScanStatus

_MAX_PENDING_PATHS = 4096

type LocalScanExecutor = Callable[
    [MediaLibraryScope, MediaServerRepository, dict[str, str], Callable[..., None]], tuple[int, int, int]
]


class LocalScanStopped(BusinessRejectedError):
    """
    管理员停止或进程退出时中断扫描，严格分发将信号交回任务处理，不发送模块故障通知。
    """


class LocalRefreshQueue:
    """
    一个进程同一时刻最多执行一个事件批次。执行期间的新事件进入下一批，失败后有限退避重试。
    """

    def __init__(self, refresh: Callable[[set[LibraryChangePath]], None], enabled: Callable[[], bool],
                 scan: Optional[Callable[[Optional[str]], object]] = None, *,
                 execute: LocalScanExecutor | None = None,
                 restore: Optional[Callable[[str, str], Optional[LocalIndexBatch]]] = None,
                 candidates: Optional[Callable[[LocalCandidateQuery], Optional[dict[str, list[bytes]]]]] = None):
        """
        绑定当前生命周期的刷新入口及轻量配置探测，队列不保存用户身份或媒体对象。
        """
        self.execute = execute
        self.restore = restore
        self.candidates = candidates
        self._refresh = refresh
        self._scan = scan
        self._requested: set[Optional[str]] = set()
        self.status = LocalScanStatus()
        self._enabled = enabled
        self._lock = Lock()
        self._stop_event = Event()
        self._paths: set[LibraryChangePath] = set()
        self._queued_at: Optional[float] = None
        self._running = False
        self._closed = False

    def close(self) -> None:
        """
        生命周期结束后阻止新批次调度，已提交的文件操作由宿主线程池统一收尾。
        """
        with self._lock:
            self._closed = True
            self._stop_event.set()
            self._paths.clear()
            self._requested.clear()
            self._queued_at = None

    def is_stop_requested(self) -> bool:
        """返回当前扫描批次是否已被请求停止。"""
        return self._stop_event.is_set()

    def can_scan(self) -> bool:
        """仅装配全量校准入口的运行时可以接管冷启动，增量事件队列不能单独恢复索引。"""
        return self._scan is not None and not self._closed

    def stop_scan(self) -> LocalScanStatus:
        """
        清空待执行扫描队列并向正在运行的扫描批次发出协作停止信号，保留已提交索引。
        """
        with self._lock:
            self._stop_event.set()
            self._paths.clear()
            self._requested.clear()
            self._queued_at = None
            if self._running or self.status.state in ("queued", "running"):
                self.status = LocalScanStatus(
                    state="stopped",
                    library_id=self.status.library_id,
                    progress=self.status.progress,
                    updated_at=int(timestamp()),
                    message="已停止媒体库索引",
                )
            return self.status.model_copy()

    def request_scan(self, library_id: Optional[str] = None, *, recovery: bool = False,
                     coalesce: bool = False) -> None:
        """
        冷启动时只登记缺少可读快照的分库。停止和失败后等管理员或定时服务重试。

        :param library_id: 指定分库，省略时扫描全部
        :param recovery: 首次读取时按分库合并，不能唤醒已停止或失败的扫描
        :param coalesce: 已有任务覆盖本次刷新时直接复用，配置变更仍需另行校准
        """
        if not self._scan or not self._enabled():
            return
        with self._lock:
            if self._closed:
                return
            if recovery and (self.status.state not in ("idle", "complete", "queued")
                             or (self._running and self.status.state != "queued") or None in self._requested):
                return
            if (coalesce and self.status.state in ("queued", "running")
                    and self.status.library_id in (None, library_id)):
                return
            if not self._running:
                self._stop_event.clear()
            if library_id is None:
                self._requested = {None}
                self._paths.clear()
            elif None not in self._requested:
                self._requested.add(library_id)
            if self._queued_at is None:
                self._queued_at = monotonic()
            if not self._running or self._stop_event.is_set() or self.status.state == "queued":
                target = next(iter(self._requested)) if len(self._requested) == 1 else None
                self.status = LocalScanStatus(state="queued", library_id=target, updated_at=int(timestamp()))
        self._schedule()

    def run_scheduled(self, scan: Callable[[], object]) -> bool:
        """
        让独立定时任务持有本次扫描直到提交。已有工作时直接跳过，期间的新文件事件仍交给下一批。

        :param scan: 绑定当前任务进度的同步扫描入口
        :return: 本次是否取得队列并执行扫描
        """
        if not self._enabled():
            return False
        with self._lock:
            if self._closed or self._running or self._requested or self._paths:
                return False
            self._stop_event.clear()
            self._running = True
        try:
            scan()
            return True
        finally:
            with self._lock:
                self._running = False
            self._schedule()

    def request(self, paths: Iterable[LibraryChangePath]) -> None:
        """
        只收集存储内的绝对路径。事件仅用于选库，不能授予扫描其他目录的权限。
        """
        if not self._enabled():
            return
        with self._lock:
            if self._closed:
                return
            self._queue_paths(paths)
            if (self._paths or self._requested) and self._queued_at is None:
                self._queued_at = monotonic()
        self._schedule()

    def _queue_paths(self, paths: Iterable[LibraryChangePath]) -> None:
        """
        在队列锁内合并路径。宿主有完整校准入口时，达到容量上限就改为一次完整校准。
        正在执行的校准已取走请求，后续事件仍进入下一批。
        """
        if None in self._requested:
            return
        for entry in paths:
            path = entry if isinstance(entry, Path) else entry[1]
            if not path.is_absolute() or ".." in path.parts:
                continue
            self._paths.add(entry)
            if self._scan and len(self._paths) > _MAX_PENDING_PATHS:
                self._paths.clear()
                self._requested = {None}
                logger.debug("本地媒体库待处理文件变更超过 %d 条，合并为一次完整校准", _MAX_PENDING_PATHS)
                break

    def _retry_batch(self, paths: set[LibraryChangePath], requests: set[Optional[str]],
                     queued_at: Optional[float]) -> None:
        """
        将失败批次合入新事件。完整校准覆盖此前的提示，合并后仍限制待处理路径数。
        """
        self._requested.update(requests)
        if None in self._requested:
            self._requested = {None}
            self._paths.clear()
        else:
            self._queue_paths(paths)
        if queued_at is not None and (self._queued_at is None or queued_at < self._queued_at):
            self._queued_at = queued_at

    def _schedule(self) -> None:
        """
        在同一把锁内判断所有待处理任务，防止并发写入重复启动消费者。
        """
        with self._lock:
            if self._closed or self._running or not (self._paths or self._requested):
                return
            self._running = True
        try:
            # 宿主线程池会复制当前上下文。独立索引任务不能继承唤醒它的成员授权或请求事务。
            Context().run(ThreadHelper().submit, self._drain)
        except RuntimeError:
            with self._lock:
                self._running = False
            self.status = LocalScanStatus(state="failed", message="刷新任务暂不可用，请稍后重试", updated_at=int(timestamp()))
            logger.warning("本地媒体库刷新队列暂不可用，等待下次刷新")

    def _drain(self) -> None:
        """
        合并短时间重复写入。失败后保留上次已提交索引，最多重试两次，随后由定时校准恢复。
        """
        retries = 0
        while True:
            time.sleep((0.4, 1.0, 3.0)[retries])
            with self._lock:
                if self._closed or runtime_stop_state.is_system_stopped or not (self._paths or self._requested):
                    self._running = False
                    return
                # 停止后的新请求必须等上一批真正退出，不能提前撤销旧任务的停止信号。
                self._stop_event.clear()
                paths, self._paths = self._paths, set()
                requests, self._requested = self._requested, set()
                queued_at, self._queued_at = self._queued_at, None
            # 入队后总开关可能已关闭，不执行积压的刷新或旧目录的增量任务。
            if not self._enabled():
                self.status = LocalScanStatus()
                retries = 0
                continue
            started = monotonic()
            try:
                if requests and self._scan:
                    targets: list[Optional[str]] = [None] if None in requests else sorted(requests, key=str)
                    for library_id in targets:
                        if self._stop_event.is_set():
                            break
                        self._scan(library_id)
                if paths and None not in requests and not self._stop_event.is_set():
                    self._refresh(paths)
                retries = 0
            except LocalScanStopped:
                retries = 0
            except Exception as exc:
                logger.warning("本地媒体库变更刷新失败，已保留原索引：%s", type(exc).__name__)
                with self._lock:
                    if retries < 2 and not self._closed and not self._stop_event.is_set():
                        self._retry_batch(paths, requests, queued_at)
                        retries += 1
                    else:
                        retries = 0
            finally:
                logger.debug("本地媒体库刷新批次，路径数 %d，扫描请求 %d，等待 %.3f 秒，执行 %.3f 秒",
                             len(paths), len(requests), started - queued_at if queued_at is not None else 0,
                             monotonic() - started)
            with self._lock:
                if not (self._paths or self._requested):
                    self._running = False
                    return


_queue: Optional[LocalRefreshQueue] = None


def configure_local_refresh(queue: Optional[LocalRefreshQueue]) -> None:
    """
    由启动组合根装配或撤销本地变更队列，禁止跨运行周期复用旧任务。
    """
    global _queue
    previous, _queue = _queue, queue
    if previous and previous is not queue:
        previous.close()


def request_local_refresh(paths: Iterable[LibraryChangePath]) -> None:
    """
    仅对已经成功的文件操作提交刷新提示。刷新异常不能令已落盘的操作重试。
    """
    queue = _queue
    if queue is not None:
        try:
            queue.request(paths)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("暂时无法登记本地媒体库变更：%s", type(exc).__name__)


def managed_local_scan() -> bool:
    """判断当前生命周期能否在后台校准，独立命令行工具不依赖宿主队列。"""
    return bool(_queue and _queue.can_scan())


def committed_local_snapshot(library: str, scope_key: str) -> Optional[LocalIndexBatch]:
    """
    仅使用当前生命周期注入的只读端口。独立命令行未装配时沿用文件缓存。
    """
    queue = _queue
    return queue.restore(library, scope_key) if queue and queue.can_scan() and queue.restore else None


def committed_local_candidates(query: LocalCandidateQuery) -> Optional[dict[str, list[bytes]]]:
    """
    通过当前运行周期注入的端口查询指定分库的同代候选。离线工具沿用文件视图。
    """
    queue = _queue
    return queue.candidates(query) if queue and queue.can_scan() and queue.candidates else None


def recover_local_scan(library_id: str) -> Optional[LocalScanStatus]:
    """
    仅为缺少可读快照的分库登记恢复，不让一份过期清单触发所有存储重新校准。

    :param library_id: 当前请求已获授权且缺少快照的分库
    :return: 当前队列状态，未装配任务的离线工具继续使用同步读取
    """
    queue = _queue
    if not queue or not queue.can_scan():
        return None
    queue.request_scan(library_id, recovery=True)
    return queue.status.model_copy()


def request_local_scan(library_id: Optional[str] = None, *, coalesce: bool = False) -> LocalScanStatus:
    """
    调度一次管理员或定时扫描，未装配的离线工具不启动任务。
    """
    queue = _queue
    if queue:
        queue.request_scan(library_id, coalesce=coalesce)
    return local_scan_status()


def stop_local_scan() -> LocalScanStatus:
    """
    请求停止当前排队或执行中的本地媒体库扫描，不影响已提交索引。
    """
    queue = _queue
    if queue:
        return queue.stop_scan()
    return LocalScanStatus(state="stopped", updated_at=int(timestamp()), message="已停止媒体库索引")


def is_local_scan_stopped() -> bool:
    """判断当前本地媒体库扫描是否应当立即协作中止。"""
    queue = _queue
    return bool(runtime_stop_state.is_system_stopped or (queue is not None and queue.is_stop_requested()))


def run_scheduled_scan(scan: Callable[[], object]) -> bool:
    """复用宿主队列的互斥边界，不把过期的定时触发排到下一次扫描。"""
    queue = _queue
    return bool(queue and queue.run_scheduled(scan))


def local_scan_status() -> LocalScanStatus:
    """
    取当前生命周期最近一次已发布的扫描状态副本。
    """
    queue = _queue
    return queue.status.model_copy() if queue else LocalScanStatus()


def record_local_scan(status: LocalScanStatus) -> None:
    """
    单写者在扫描锁内发布不含路径的状态，读取端始终看到完整对象。
    """
    queue = _queue
    if queue:
        queue.status = status.model_copy(update={"updated_at": int(timestamp())})


def local_scan_executor() -> LocalScanExecutor | None:
    """
    索引进程由当前宿主装配，独立嵌入调用可保留自己的模块和事务实现。
    """
    return _queue.execute if _queue else None
