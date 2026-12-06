"""
模块调用的局部 provider 适配端口，不依赖扩展宿主或业务应用实现。
"""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class ModuleProviderInvocation:
    """
    描述本次 provider 实际接收的参数与结果投影。

    :param args: provider 的位置参数视图
    :param kwargs: provider 的关键字参数视图
    :param result_mapper: 可选结果投影，不得修改 provider 持有的缓存对象
    """

    args: tuple[Any, ...]
    kwargs: Mapping[str, Any]
    result_mapper: Callable[[Any], Any] | None = None

    def map_result(self, value: Any) -> Any:
        """
        在统一契约诊断和聚合之前投影本次结果，未登记投影时原样返回。
        """
        return self.result_mapper(value) if self.result_mapper is not None else value


class ModuleProviderCallPolicy(Protocol):
    """
    由应用用例提供插件调用兼容视图；运行时不解释具体业务身份。
    """

    def prepare_call(
        self, method: str, provider: Callable[..., Any],
        args: tuple[Any, ...], kwargs: Mapping[str, Any],
    ) -> ModuleProviderInvocation | None:
        """
        决定是否调用 provider 以及其本次参数、结果视图。

        :param method: 当前模块方法名称
        :param provider: 即将调用的实际插件方法
        :param args: 宿主调用的位置参数
        :param kwargs: 宿主调用的关键字参数
        :return: 调用视图；None 表示此 provider 不具备处理该请求的能力，继续后续调度
        """


_provider_policy: ContextVar[ModuleProviderCallPolicy | None] = ContextVar(
    "module_provider_call_policy", default=None,
)


@contextmanager
def module_provider_call_policy(policy: ModuleProviderCallPolicy) -> Iterator[None]:
    """
    在本次调用内安装 provider 策略，嵌套调用、异常和并发任务结束后恢复原上下文。

    :param policy: 应用提供的调用策略，仅作用于当前上下文
    :yields: 调度调用的上下文范围
    """
    token = _provider_policy.set(policy)
    try:
        yield
    finally:
        _provider_policy.reset(token)


def prepare_module_provider_call(
    method: str, provider: Callable[..., Any],
    args: tuple[Any, ...], kwargs: Mapping[str, Any],
) -> ModuleProviderInvocation | None:
    """
    读取当前策略并创建插件调用视图，未安装策略时保持原来的透明调用。
    """
    policy = _provider_policy.get()
    return policy.prepare_call(method, provider, args, kwargs) if policy else ModuleProviderInvocation(args, kwargs)
