"""
管理一次性进程的准入、排队、停止与观测。业务调度器保留触发、合并和提交的所有权。
"""

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Condition, Event
from time import monotonic
from uuid import uuid4

from app.runtime.stop import runtime_stop_state


class WorkerCancelled(OSError):
    """
    任务已取消，调用方不得发布其候选。
    """


@dataclass(frozen=True, slots=True)
class WorkerSpec:
    """
    由宿主声明一次执行的资源上限。

    :ivar name: 注册的任务名称
    :ivar heavy: 是否独占重型任务额度
    :ivar timeout: 运行秒数上限，无上限时仍响应取消
    :ivar wait: 排队秒数上限，交互请求可缩短等待
    """

    name: str
    heavy: bool = False
    timeout: float | None = None
    wait: float | None = None


@dataclass(slots=True, eq=False)
class Execution:
    """
    持有单次执行的停止信号及不含参数的观测数据。

    :ivar spec: 调度策略
    :ivar check_owner: 业务停止检查，保留业务异常类型
    :ivar key: 本次管道标识
    :ivar cancelled: 独立取消信号
    :ivar submitted: 提交时刻
    :ivar started: 取得配额时刻
    :ivar peak: 已采样的最大常驻字节数
    """

    spec: WorkerSpec
    check_owner: Callable[[], None]
    key: str = field(default_factory=lambda: uuid4().hex)
    cancelled: Event = field(default_factory=Event)
    submitted: float = field(default_factory=monotonic)
    started: float | None = None
    peak: int = 0

    def check(self) -> None:
        """
        在排队、读写管道及交接前检查对应阶段的期限。
        """
        self.check_owner()
        if self.cancelled.is_set() or runtime_stop_state.is_system_stopped:
            raise WorkerCancelled("子进程任务已取消")
        since = self.started or self.submitted
        limit = self.spec.wait if self.started is None else self.spec.timeout
        if limit is not None and monotonic() - since >= limit:
            raise TimeoutError("子进程排队超时" if self.started is None else "子进程执行超时")


class WorkerManager:
    """
    共享有界等待队列，不持有工作线程或空闲进程。仅在执行方确认退出后释放配额。
    """

    def __init__(self, capacity: int = 32) -> None:
        """
        限制排队数量和已完成记录，不存储任务参数。
        """
        self._capacity = capacity
        self._condition = Condition()
        self._waiting: list[Execution] = []
        self._active: set[Execution] = set()
        self._closed = False
        self._history: deque[dict[str, str | float]] = deque(maxlen=64)

    def _ready(self, task: Execution, parallel: bool) -> bool:
        """
        同类按入队顺序执行。双配额下轻任务允许跳过被重型配额阻塞的任务。
        """
        if len(self._active) >= (2 if parallel else 1):
            return False
        heavy = any(item.spec.heavy for item in self._active)
        return next((item for item in self._waiting if not (heavy and item.spec.heavy)), None) is task

    def _admit(self, task: Execution, parallel: bool) -> None:
        """
        业务停止检查在锁外执行，避免阻塞其它任务的停止或退出。
        """
        with self._condition:
            if self._closed:
                raise WorkerCancelled("子进程调度已关闭")
            if len(self._waiting) >= self._capacity:
                raise BlockingIOError("子进程等待队列已满")
            self._waiting.append(task)
        while True:
            task.check()
            with self._condition:
                if self._closed or task.cancelled.is_set():
                    raise WorkerCancelled("子进程调度已取消")
                if self._ready(task, parallel):
                    self._waiting.remove(task)
                    task.started = monotonic()
                    self._active.add(task)
                    self._condition.notify_all()
                    return
                self._condition.wait(0.1)

    @contextmanager
    def reserve(self, spec: WorkerSpec, *, parallel: bool = False, check: Callable[[], None] = lambda: None,
                cancel: Event | None = None) -> Iterator[Execution]:
        """
        持有配额直到进程被回收，排队期间取消也移除记录并唤醒后继。
        """
        task = Execution(spec, check, cancelled=cancel or Event())
        status = "failed"
        try:
            self._admit(task, parallel)
            yield task
            task.check()
            status = "success"
        except WorkerCancelled:
            status = "cancelled"
            raise
        except TimeoutError:
            status = "timeout"
            raise
        finally:
            end = monotonic()
            with self._condition:
                if task in self._waiting:
                    self._waiting.remove(task)
                self._active.discard(task)
                self._history.append(dict(name=spec.name, status=status, peak_bytes=task.peak,
                                          wait=(task.started or end) - task.submitted,
                                          duration=end - (task.started or end)))
                self._condition.notify_all()

    def history(self) -> list[dict[str, str | float]]:
        """
        返回有界执行历史副本，峰值为采样值。
        """
        with self._condition:
            return [dict(record) for record in self._history]

    def stop(self, timeout: float = 5) -> bool:
        """
        拒绝新任务，请求全部停止。超时保留在途所有权供下一次关停确认。
        """
        with self._condition:
            self._closed = True
            for task in (*self._waiting, *self._active):
                task.cancelled.set()
            self._condition.notify_all()
            return self._condition.wait_for(lambda: not self._active and not self._waiting, timeout)

    def reopen(self) -> bool:
        """
        仅在前一轮的所有进程已被回收时允许新生命周期接收任务。
        """
        with self._condition:
            if self._closed and (self._waiting or self._active):
                return False
            self._closed = False
            return True
