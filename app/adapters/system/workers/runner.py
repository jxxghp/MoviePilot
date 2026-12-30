"""
供受信任的宿主适配器共享进程额度与执行入口。
"""

from collections.abc import Callable
from threading import Event
from typing import Any

from app.adapters.system.workers.process import run_process
from app.runtime.settings import get_runtime_setting
from app.runtime.workers.manager import WorkerManager, WorkerSpec

manager = WorkerManager()


def run(spec: WorkerSpec, request: dict[str, Any], *, check: Callable[[], None] = lambda: None,
        progress: Callable[..., None] | None = None, handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        cancel: Event | None = None) -> dict[str, Any]:
    """
    排队和运行共用业务取消信号，退出后才释放进程配额。
    """
    parallel = bool(get_runtime_setting("BIG_MEMORY_MODE", False))
    with manager.reserve(spec, parallel=parallel, check=check, cancel=cancel) as task:
        return run_process(task, request, progress, handler)
