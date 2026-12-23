"""
非关键调度任务的有限避让，保留原调度所有权和重入保护。
"""

from collections.abc import Callable
from typing import Any

# 安全检查、持久副作用补偿与生命周期维护不得等待用户对话结束。
_CRITICAL_OWNERS = frozenset({"outbox", "security", "runtime", "database"})


def invoke_background(
    job: dict[str, Any], accepting: Callable[[], bool], func: Callable[..., Any],
    *args: Any, **kwargs: Any,
) -> Any:
    """
    在线程入口有限避让后以普通执行归属调用业务函数。

    已在事件循环中的旧同步入口不能阻塞等待；这类入口沿用原立即调用合同。
    """
    if not accepting():
        raise RuntimeError("调度器正在关闭，尚未开始的任务已取消")
    return func(*args, **kwargs)
