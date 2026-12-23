"""
Lite 插件浏览器兼容入口。只保留能力查询和失败语义，不启动进程或代发请求。
"""

from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, NoReturn


class BrowserUnavailableError(RuntimeError):
    """
    插件请求真实浏览器时提示其改用自身的非渲染路径。
    """


class BrowserQueueCancelledError(RuntimeError):
    """
    供已有插件声明取消异常处理分支。
    """


class BrowserOperationTimeoutError(RuntimeError):
    """
    供已有插件声明超时异常处理分支。
    """


@dataclass(frozen=True)
class BrowserQueueStatus:
    """
    浏览器容量快照，Lite 默认没有实例名额。

    :param active: 活跃实例数
    :param waiting: 等待实例数
    :param limit: 上限
    """

    active: int = 0
    waiting: int = 0
    limit: int = 0

    @property
    def available(self) -> int:
        """
        返回可用名额，供插件在调用前跳过仿真。
        """
        return max(0, self.limit - self.active)


def get_browser_queue_status() -> BrowserQueueStatus:
    """
    返回零容量快照，不创建队列。
    """
    return BrowserQueueStatus()


def browser_request(*_args: Any, **_kwargs: Any) -> nullcontext[None]:
    """
    允许插件在请求范围内执行普通逻辑，直到实际要求浏览器实例。
    """
    return nullcontext()


class PlaywrightHelper:
    """
    保留旧签到插件的空结果约定。普通 HTTP 请求由插件自行发起。
    """

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        """
        接受旧版启动选项，不保存插件传入的数据。
        """

    def get_page_source(self, *_args: Any, **_kwargs: Any) -> None:
        """
        无法渲染时返回空结果，不重放带凭据的请求。
        """
        return None

    def action(self, *_args: Any, **_kwargs: Any) -> None:
        """
        无页面可供操作，跳过回调并返回空结果。
        """
        return None


def launch_browser_context(*_args: Any, **_kwargs: Any) -> NoReturn:
    """
    需要真实上下文时明确告知插件不可用，交由插件选择普通请求或跳过。
    """
    raise BrowserUnavailableError("MoviePilot Lite 不提供浏览器仿真")


async def launch_browser_context_async(*args: Any, **kwargs: Any) -> NoReturn:
    """
    在插件等待异步启动时报告同样的能力限制。
    """
    launch_browser_context(*args, **kwargs)


# with 和 async with 的工厂均为同步调用，不能向插件交付伪造的页面对象。
browser_context = launch_browser_context
browser_context_async = launch_browser_context

__all__ = [
    "BrowserOperationTimeoutError",
    "BrowserQueueCancelledError",
    "BrowserQueueStatus",
    "BrowserUnavailableError",
    "PlaywrightHelper",
    "browser_context",
    "browser_context_async",
    "browser_request",
    "get_browser_queue_status",
    "launch_browser_context",
    "launch_browser_context_async",
]
