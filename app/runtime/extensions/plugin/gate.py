"""
插件生命周期的互斥执行权、卡住停机钩子隔离和慢钩子诊断，仅在更新所有权时短暂持锁。
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Optional

from app.schemas.exception import PluginMutationRejectedError
from app.schemas.plugin import PluginLifecycleActivity

# 停机钩子超过该时长后视为卡住，其它插件不再随它一起被拒绝
STOP_HOOK_ISOLATION_SECONDS = 30.0
_STOP_HOOKS = frozenset({"close", "stop_service"})


@dataclass(frozen=True, slots=True)
class _Operation:
    """
    同一执行线程内嵌套的生命周期操作或钩子。

    :param operation: 操作名称
    :param plugin_id: 当前处理的插件 ID；全局准备阶段为空
    :param hook: 当前钩子或加载阶段；未进入时为空
    :param started_at: 单调时钟记录的进入时刻，单位为秒
    """

    operation: str
    plugin_id: Optional[str]
    hook: Optional[str]
    started_at: float


class PluginLifecycleGate:
    """
    保留共享注册表的串行约束，竞争者立即拒绝，不持锁运行第三方代码。

    单插件事务卡在停机钩子时只隔离它操作的插件，其它插件的事务可作为访客进入。
    钩子不会被终止；返回时若仍有访客在执行，原事务须放弃后续步骤。
    """

    def __init__(self) -> None:
        """
        初始化各执行线程的嵌套操作栈与隔离状态。
        """
        self._lock = threading.RLock()
        self._stacks: dict[int, list[_Operation]] = {}
        self._isolated: set[int] = set()
        self._guests = 0

    @contextmanager
    def hold(
        self, operation: str, plugin_id: Optional[str] = None, hook: Optional[str] = None,
    ) -> Iterator[None]:
        """
        为当前线程取得执行权，允许同步停启嵌套，其他线程快速失败。

        :raises PluginMutationRejectedError: 另一个线程仍持有真实执行权
        """
        current_thread = threading.get_ident()
        with self._lock:
            if any(
                self._blocks(owner, plugin_id)
                for owner in self._stacks
                if owner != current_thread
            ):
                activity = self.activity()
                assert activity is not None
                raise PluginMutationRejectedError(
                    operation,
                    f"插件生命周期正忙：{activity.plugin_id or '全部插件'} "
                    f"{activity.operation}/{activity.hook or '准备'} "
                    f"已执行 {activity.elapsed_seconds:.2f} 秒",
                )
            self._stacks.setdefault(current_thread, []).append(
                _Operation(operation, plugin_id, hook, time.monotonic())
            )
        try:
            yield
        finally:
            with self._lock:
                stack = self._stacks[current_thread]
                finished = stack.pop()
                # 没有访客在执行时，迟到返回的事务仍独占注册表，可以继续
                if finished.hook in _STOP_HOOKS and not self._guests:
                    self._isolated.discard(current_thread)
                if not stack:
                    del self._stacks[current_thread]
                    self._isolated.discard(current_thread)

    def _blocks(self, owner: int, plugin_id: Optional[str]) -> bool:
        """
        判断另一线程的事务是否阻止目标插件进入；全局操作不能越过任何事务。
        """
        return (
            owner not in self._isolated
            or plugin_id is None
            or self._involves(owner, plugin_id)
        )

    def _involves(self, owner: int, plugin_id: str) -> bool:
        """
        判断指定线程的事务栈是否正在操作目标插件。
        """
        return any(
            item.plugin_id and item.plugin_id.casefold() == plugin_id.casefold()
            for item in self._stacks[owner]
        )

    def _is_stuck(self, owner: int) -> bool:
        """
        仅单插件事务中超时的停机钩子可被隔离，全局事务仍会遍历其它插件。
        """
        stack = self._stacks[owner]
        current = stack[-1]
        return owner in self._isolated or (
            current.hook in _STOP_HOOKS
            and all(item.plugin_id for item in stack)
            and time.monotonic() - current.started_at >= STOP_HOOK_ISOLATION_SECONDS
        )

    def admit_guest(
        self, plugin_id: str, owners: int,
    ) -> Optional[Callable[[], None]]:
        """
        在现有事务全部卡住时，允许操作其它插件的访客事务进入。

        :param plugin_id: 访客事务操作的插件 ID
        :param owners: 当前持有变更准入的根事务数量，须与卡住的事务一一对应
        :return: 访客结束时调用的释放函数；不允许进入时为 None
        """
        with self._lock:
            if len(self._stacks) != owners or not all(
                self._is_stuck(owner) and not self._involves(owner, plugin_id)
                for owner in self._stacks
            ):
                return None
            self._isolated.update(self._stacks)
            self._guests += 1

        def release() -> None:
            """
            结束一次访客事务。
            """
            with self._lock:
                self._guests -= 1

        return release

    def overtaken(self) -> bool:
        """
        判断当前线程的事务是否已被访客越过且不能继续变更注册表。
        """
        with self._lock:
            return threading.get_ident() in self._isolated

    def activity(self) -> Optional[PluginLifecycleActivity]:
        """
        返回最早的真实执行者及钩子耗时，不等待其第三方代码完成。
        """
        with self._lock:
            stack = next(iter(self._stacks.values()), None)
            if not stack:
                return None
            root, current = stack[0], stack[-1]
            now = time.monotonic()
            return PluginLifecycleActivity(
                operation=root.operation, plugin_id=current.plugin_id,
                hook=current.hook, elapsed_seconds=now - root.started_at,
                hook_elapsed_seconds=now - current.started_at if current.hook else 0,
            )
