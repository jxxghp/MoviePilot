"""
宿主模块与插件模块的统一调用算法。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, cast

from app.domain.site import is_music_only_site
from app.foundation.reflection import ObjectUtils
from app.runtime.execution import run_in_threadpool_to_completion
from app.runtime.extensions.module.contracts import (
    ModuleResultAggregation,
    compatible_module_kwargs,
    diagnose_module_callable,
    diagnose_module_result,
    get_module_method_contract,
    is_explicit_module_method,
)
from app.runtime.features import media_enabled, music_enabled
from app.runtime.invocation import prepare_module_provider_call
from app.runtime.log import logger
from app.runtime.network import site_request_allowed
from app.runtime.observability import observe_duration, record_metric
from app.schemas.exception import RateLimitExceededException
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER


def _resolve_module_host(method: str, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> tuple[str | None, bool]:
    """
    按方法契约选择独占处理的宿主模块。保留来源即使未启用或无结果，也不允许其他模块接替。
    查重和统计仍由调用方决定是否传播异常，显式成员操作必须区分业务拒绝与空结果。

    :param method: 当前模块方法名
    :param args: 按契约顺序提供的位置参数
    :param kwargs: 调用方传递的关键字参数
    :return: 限定的宿主模块与是否必须传播异常。没有限定时保持原有聚合规则
    """
    contract = get_module_method_contract(method)
    if contract.family != "media-server":
        return None, False
    if method in {"mediaserver_user_library", "mediaserver_member_source"}:
        return "LocalMediaModule", True
    server = kwargs.get("server")
    if "server" not in kwargs and args:
        parameters = contract.required_parameters + contract.optional_parameters
        if "server" in parameters and (position := parameters.index("server")) < len(args):
            server = args[position]
    if server == LOCAL_MEDIA_SERVER:
        return "LocalMediaModule", method.startswith("mediaserver_")
    return None, False


class ModuleCatalog(Protocol):
    """
    声明模块调度器消费的最小模块目录能力。
    """

    def get_running_modules(self, method: str) -> Any:
        """
        返回实现指定方法的运行中宿主模块。

        :param method: 需要查找实现方的模块方法名称
        :return: 可迭代的运行模块快照，仅包含实现指定方法的宿主模块
        """


class PluginModuleCatalog(Protocol):
    """
    声明模块调度器消费的最小插件模块目录能力。
    """

    def get_plugin_modules(
        self,
    ) -> Mapping[tuple[str, str], Mapping[str, Callable[..., Any]]]:
        """
        返回插件标识到模块方法表的当前快照。

        :return: 插件标识到其模块方法映射的当前快照
        """


ModuleErrorHandler = Callable[..., None]
AsyncFunctionRunner = Callable[..., Any]


def _music_site_resource_request(method: str, site: object) -> bool:
    """
    识别纯音乐站点的资源请求，避免未指定媒体类型的搜索绕过业务关闭策略。

    :param method: 模块方法名称
    :param site: 调用方提供的站点索引配置
    :return: 是否为纯音乐站点的搜索或种子刷新请求
    """
    return (
        method in {"search_torrents", "async_search_torrents", "refresh_torrents", "async_refresh_torrents"}
        and isinstance(site, Mapping) and is_music_only_site(site)
    )


def _request_disabled(method: str, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> bool:
    """
    在插件与宿主提供方执行前检查即时音乐门禁、站点策略及资源边界。

    保留站点维护访问只允许签到和账号状态等维护请求，不会放行纯音乐资源抓取。

    :param method: 模块方法名称
    :param args: 模块调用的位置参数
    :param kwargs: 模块调用的命名参数
    :return: 请求包含已关闭的音乐能力或被禁止站点时返回 True
    """
    site = kwargs.get("site")
    if isinstance(site, Mapping) and not site_request_allowed(str(site.get("url") or site.get("domain") or "")):
        return True
    if music_enabled():
        return False
    if _music_site_resource_request(method, site) or get_module_method_contract(method).family == "music":
        return True
    for value in (*args, *kwargs.values()):
        if not media_enabled(value) or not media_enabled(getattr(value, "type", None)):
            return True
    source = kwargs.get("media_source")
    return getattr(source, "value", source) in ("musicbrainz", "theaudiodb", "doubanmusic")


class FrozenModuleProviderMissingError(LookupError):
    """
    表示冻结插件 provider 已无法在当前精确目录中解析。
    """


@dataclass(frozen=True, slots=True)
class FrozenPluginProviderRef:
    """
    保存可持久化的插件 provider 身份及其冻结方法。

    :param plugin_id: 冻结时选中的插件实例标识，不接受空字符串
    :param plugin_name: 冻结时的插件显示名称，不接受空字符串
    :param method: 冻结的模块方法名称，不接受空字符串
    """

    plugin_id: str
    plugin_name: str
    method: str

    def __post_init__(self) -> None:
        """
        拒绝无法精确解析的空插件身份。

        :raises ValueError: 插件标识、显示名称或方法名为空字符串
        """
        if not self.plugin_id or not self.plugin_name or not self.method:
            raise ValueError("冻结插件 provider 缺少 id、名称或方法")

    def to_payload(self) -> dict[str, str]:
        """
        生成可直接写入 JSON 的稳定插件引用。

        :return: 包含插件标识、显示名称和冻结方法名的字典
        """
        return {
            "plugin_id": self.plugin_id,
            "plugin_name": self.plugin_name,
            "method": self.method,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "FrozenPluginProviderRef":
        """
        从持久化映射恢复并校验插件引用。

        :param payload: 包含 plugin_id、plugin_name 和 method 的持久化字段映射
        :return: 已通过非空检查的冻结引用
        :raises ValueError: 必需身份字段缺失或为空字符串
        """
        return cls(
            plugin_id=str(payload.get("plugin_id") or ""),
            plugin_name=str(payload.get("plugin_name") or ""),
            method=str(payload.get("method") or ""),
        )


@dataclass(frozen=True, slots=True)
class _PluginProvider:
    """
    绑定一次目录解析得到的插件身份和可调用对象。

    :param plugin_id: 提供模块能力的插件实例标识
    :param plugin_name: 供日志和结果说明使用的插件名称
    :param func: 本次目录解析得到的能力调用对象
    """

    plugin_id: str
    plugin_name: str
    func: Callable[..., Any]


class _ProviderCallMode(StrEnum):
    """
    描述当前 provider 应采用的兼容调用方式。
    """

    # 使用调用方原始参数调用提供方
    ORIGINAL = "original"
    # 将上一提供方的结果接力传入下一提供方
    RELAY = "relay"
    # 停止继续调用后续提供方
    STOP = "stop"


class ModuleInvocationDispatcher:
    """
    按既有聚合、短路和异常规则执行插件与宿主模块。
    """

    def __init__(
        self,
        *,
        module_catalog: ModuleCatalog,
        plugin_catalog: PluginModuleCatalog,
        plugin_error_handler: ModuleErrorHandler,
        system_error_handler: ModuleErrorHandler,
        rate_limit_handler: ModuleErrorHandler,
        async_function_runner: AsyncFunctionRunner = run_in_threadpool_to_completion,
    ) -> None:
        """
        保存模块目录和策略回调，不主动发现或创建任何运行时资源。
        """
        self._module_catalog = module_catalog
        self._plugin_catalog = plugin_catalog
        self._plugin_error_handler = plugin_error_handler
        self._system_error_handler = system_error_handler
        self._rate_limit_handler = rate_limit_handler
        self._async_function_runner = async_function_runner

    @staticmethod
    def is_valid_empty(result: Any) -> bool:
        """
        保持旧协议中 ``None`` 与全 ``None`` 元组的空结果定义。
        """
        if isinstance(result, tuple):
            return all(value is None for value in result)
        return result is None

    def freeze_plugin_providers(
        self,
        method: str,
    ) -> tuple[FrozenPluginProviderRef, ...]:
        """
        按当前插件目录顺序冻结实现指定方法的精确 provider 引用。
        """
        return tuple(
            FrozenPluginProviderRef(
                plugin_id=provider.plugin_id,
                plugin_name=provider.plugin_name,
                method=method,
            )
            for provider in self._collect_plugin_providers(method, error_kwargs={})
        )

    def execute_frozen_plugin_providers(
        self,
        method: str,
        providers: tuple[FrozenPluginProviderRef, ...],
        *args: Any,
        initial_result: Any = None,
        before_invoke: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> Any:
        """
        解析全部冻结引用，仅在首个可调用提供方执行前运行一次前置钩子。
        """
        if _request_disabled(method, args, kwargs):
            return initial_result
        resolved = self._resolve_frozen_plugin_providers(method, providers)
        return self._execute_plugin_provider_sequence(
            method,
            initial_result,
            resolved,
            *args,
            strict_errors=True,
            before_invoke=before_invoke,
            **kwargs,
        )

    def dispatch(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """
        先执行插件模块，再按优先级执行宿主模块。
        """
        return self._dispatch(method, *args, strict_errors=False, **kwargs)

    def dispatch_strict(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """
        执行模块并传播 provider 异常，使空结果与查询失败保持可区分。
        """
        return self._dispatch(method, *args, strict_errors=True, **kwargs)

    def _dispatch(
        self,
        method: str,
        *args: Any,
        strict_errors: bool,
        **kwargs: Any,
    ) -> Any:
        """
        按统一聚合规则调度，并由调用方选择是否隔离 provider 异常。
        """
        if _request_disabled(method, args, kwargs):
            return None
        contract = get_module_method_contract(method)
        logger.debug("模块方法契约：%s -> %s", method, contract.family)
        result = None
        requested = kwargs.pop("_host_module", None)
        owner, propagate = _resolve_module_host(method, args, kwargs)
        host_module = owner or requested
        if host_module is not None:
            # 保留来源与已认证 SDK 解析只交给指定模块，不能先由插件或其他平台接管。
            return self.execute_system_modules(
                method, result, *args, strict_errors=strict_errors or propagate,
                _host_module=host_module, **kwargs,
            )
        if contract.public_to_plugins:
            with observe_duration(
                "module.provider.duration", method=method, provider_type="plugin"
            ):
                result = self.execute_plugin_modules(
                    method,
                    None,
                    *args,
                    strict_errors=strict_errors,
                    **kwargs,
                )
        if (
            contract.plugin_short_circuit
            and not self.is_valid_empty(result)
            and not isinstance(result, list)
        ):
            return result
        with observe_duration(
            "module.provider.duration", method=method, provider_type="system"
        ):
            return self.execute_system_modules(
                method,
                result,
                *args,
                strict_errors=strict_errors,
                **kwargs,
            )

    async def async_dispatch(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """
        以与同步路径相同的聚合规则执行同步或异步模块方法。
        """
        if _request_disabled(method, args, kwargs):
            return None
        contract = get_module_method_contract(method)
        logger.debug("异步模块方法契约：%s -> %s", method, contract.family)
        result = None
        requested = kwargs.pop("_host_module", None)
        owner, propagate = _resolve_module_host(method, args, kwargs)
        host_module = owner or requested
        if host_module is not None:
            return await self.async_execute_system_modules(
                method, result, *args, _host_module=host_module, strict_errors=propagate, **kwargs,
            )
        if contract.public_to_plugins:
            with observe_duration(
                "module.provider.duration", method=method, provider_type="plugin"
            ):
                result = await self.async_execute_plugin_modules(
                    method,
                    None,
                    *args,
                    **kwargs,
                )
        if (
            contract.plugin_short_circuit
            and not self.is_valid_empty(result)
            and not isinstance(result, list)
        ):
            return result
        with observe_duration(
            "module.provider.duration", method=method, provider_type="system"
        ):
            return await self.async_execute_system_modules(
                method,
                result,
                *args,
                **kwargs,
            )

    def execute_plugin_modules(
        self,
        method: str,
        result: Any,
        *args: Any,
        strict_errors: bool = False,
        **kwargs: Any,
    ) -> Any:
        """
        同步执行插件方法，保留插件顺序、短路和列表合并语义。
        """
        if _request_disabled(method, args, kwargs):
            return result
        providers = self._collect_plugin_providers(
            method,
            error_kwargs=kwargs,
            strict_errors=strict_errors,
        )
        return self._execute_plugin_provider_sequence(
            method,
            result,
            providers,
            *args,
            strict_errors=strict_errors,
            **kwargs,
        )

    def _collect_plugin_providers(
        self,
        method: str,
        *,
        error_kwargs: Mapping[str, Any],
        strict_errors: bool = False,
    ) -> tuple[_PluginProvider, ...]:
        """
        从同一插件目录快照收集 provider，并隔离损坏的方法表。
        """
        providers = []
        for plugin, module_dict in self._plugin_catalog.get_plugin_modules().items():
            plugin_id, plugin_name = plugin
            try:
                if not isinstance(module_dict, Mapping):
                    raise TypeError(
                        f"插件 {plugin_id} 的模块声明必须是映射，实际是 "
                        f"{type(module_dict).__name__}"
                    )
                func = module_dict.get(method)
                if not func:
                    continue
                providers.append(
                    _PluginProvider(
                        plugin_id=plugin_id,
                        plugin_name=plugin_name,
                        func=func,
                    )
                )
            except Exception as err:
                self._record_timeout(method, "plugin", err)
                self._plugin_error_handler(
                    err,
                    plugin_id,
                    plugin_name,
                    method,
                    **error_kwargs,
                )
                if strict_errors:
                    raise
        return tuple(providers)

    def _resolve_frozen_plugin_providers(
        self,
        method: str,
        providers: tuple[FrozenPluginProviderRef, ...],
    ) -> tuple[_PluginProvider, ...]:
        """
        一次性精确解析全部冻结引用，缺失时在执行任何副作用前失败。
        """
        module_catalog = self._plugin_catalog.get_plugin_modules()
        resolved = []
        for provider in providers:
            if provider.method != method:
                raise FrozenModuleProviderMissingError(
                    f"冻结插件 provider 方法不匹配："
                    f"{provider.plugin_id}/{provider.plugin_name} "
                    f"冻结为 {provider.method}，请求执行 {method}"
                )
            module_dict = module_catalog.get(
                (provider.plugin_id, provider.plugin_name)
            )
            func = module_dict.get(method) if isinstance(module_dict, Mapping) else None
            if not callable(func):
                raise FrozenModuleProviderMissingError(
                    f"冻结插件 provider 已缺失："
                    f"{provider.plugin_id}/{provider.plugin_name}.{method}"
                )
            resolved.append(
                _PluginProvider(
                    plugin_id=provider.plugin_id,
                    plugin_name=provider.plugin_name,
                    func=func,
                )
            )
        return tuple(resolved)

    def _execute_plugin_provider_sequence(
        self,
        method: str,
        result: Any,
        providers: tuple[_PluginProvider, ...],
        *args: Any,
        strict_errors: bool = False,
        before_invoke: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> Any:
        """
        按统一契约执行已解析插件序列，并按调用模式处理 provider 故障。
        """
        aggregation = get_module_method_contract(method).aggregation
        running_before_invoke = False
        for provider in providers:
            try:
                invocation = prepare_module_provider_call(method, provider.func, args, kwargs)
                if invocation is None:
                    continue
                self._record_legacy_hit(
                    method,
                    caller_type="plugin",
                    abi_source="third_party_plugin",
                )
                self._diagnose_callable(
                    method,
                    provider.func,
                    f"插件 {provider.plugin_id}",
                )
                logger.info("请求插件 %s 执行：%s ...", provider.plugin_name, method)
                call_mode = self._provider_call_mode(
                    aggregation,
                    result,
                    provider.func,
                    allow_relay=False,
                )
                if call_mode is _ProviderCallMode.STOP:
                    break
                if before_invoke is not None:
                    running_before_invoke = True
                    before_invoke()
                    running_before_invoke = False
                    before_invoke = None
                provider_result = invocation.map_result(provider.func(
                    *invocation.args, **compatible_module_kwargs(method, provider.func, dict(invocation.kwargs)),
                ))
                self._diagnose_result(method, provider_result, "plugin")
                result = self._aggregate_provider_result(
                    result,
                    provider_result,
                    call_mode,
                    aggregation,
                )
            except RateLimitExceededException as err:
                if running_before_invoke:
                    raise
                self._rate_limit_handler(
                    err,
                    "插件",
                    provider.plugin_id,
                    method,
                    **kwargs,
                )
                if strict_errors:
                    raise
            except Exception as err:
                if running_before_invoke:
                    raise
                self._record_timeout(method, "plugin", err)
                self._plugin_error_handler(
                    err,
                    provider.plugin_id,
                    provider.plugin_name,
                    method,
                    **kwargs,
                )
                if strict_errors:
                    raise
        return result

    async def async_execute_plugin_modules(
        self,
        method: str,
        result: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """
        异步执行插件方法，并把同步函数移入线程池。
        """
        if _request_disabled(method, args, kwargs):
            return result
        aggregation = get_module_method_contract(method).aggregation
        for plugin, module_dict in self._plugin_catalog.get_plugin_modules().items():
            plugin_id, plugin_name = plugin
            try:
                # 防御坏插件把方法表声明成非映射类型，避免击穿整个模块调度
                if not isinstance(module_dict, Mapping):
                    raise TypeError(
                        f"插件 {plugin_id} 的模块声明必须是映射，实际是 {type(module_dict).__name__}"
                    )
                func = module_dict.get(method)
                if not func:
                    continue
                invocation = prepare_module_provider_call(method, func, args, kwargs)
                if invocation is None:
                    continue
                self._record_legacy_hit(
                    method,
                    caller_type="plugin",
                    abi_source="third_party_plugin",
                )
                self._diagnose_callable(method, func, f"插件 {plugin_id}")
                logger.info("请求插件 %s 执行：%s ...", plugin_name, method)
                call_mode = self._provider_call_mode(
                    aggregation,
                    result,
                    func,
                    allow_relay=False,
                )
                if call_mode is _ProviderCallMode.STOP:
                    break
                provider_result = invocation.map_result(await self._async_call(
                    func, *invocation.args, **compatible_module_kwargs(method, func, dict(invocation.kwargs)),
                ))
                self._diagnose_result(method, provider_result, "plugin")
                result = self._aggregate_provider_result(
                    result,
                    provider_result,
                    call_mode,
                    aggregation,
                )
            except RateLimitExceededException as err:
                self._rate_limit_handler(
                    err,
                    "插件",
                    plugin_id,
                    method,
                    **kwargs,
                )
            except Exception as err:
                self._record_timeout(method, "plugin", err)
                self._plugin_error_handler(
                    err,
                    plugin_id,
                    plugin_name,
                    method,
                    **kwargs,
                )
        return result

    def execute_system_modules(
        self,
        method: str,
        result: Any,
        *args: Any,
        strict_errors: bool = False,
        _host_module: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """
        同步执行按优先级排序的宿主模块，并支持签名接力。
        """
        if _request_disabled(method, args, kwargs):
            return result
        logger.debug("请求系统模块执行：%s ...", method)
        aggregation = get_module_method_contract(method).aggregation
        modules = sorted(
            self._module_catalog.get_running_modules(method),
            key=lambda module: module.get_priority(),
        )
        for module in modules:
            module_id = module.__class__.__name__
            if _host_module is not None and module_id != _host_module:
                continue
            module_name = self._module_name(module, module_id)
            try:
                func = getattr(module, method)
                self._record_legacy_hit(
                    method,
                    caller_type="system",
                    abi_source="host_module",
                )
                self._diagnose_callable(method, func, f"宿主模块 {module_id}")
                call_mode = self._provider_call_mode(
                    aggregation,
                    result,
                    func,
                    allow_relay=True,
                )
                if call_mode is _ProviderCallMode.STOP:
                    break
                if call_mode is _ProviderCallMode.RELAY:
                    provider_result = func(result)
                else:
                    provider_result = func(*args, **compatible_module_kwargs(method, func, kwargs))
                self._diagnose_result(method, provider_result, "system")
                result = self._aggregate_provider_result(
                    result,
                    provider_result,
                    call_mode,
                    aggregation,
                )
            except RateLimitExceededException as err:
                self._rate_limit_handler(
                    err,
                    "模块",
                    module_id,
                    method,
                    **kwargs,
                )
                if strict_errors:
                    raise
            except Exception as err:
                self._record_timeout(method, "system", err)
                self._system_error_handler(
                    err,
                    module_id,
                    module_name,
                    method,
                    **kwargs,
                )
                if strict_errors:
                    raise
        return result

    async def async_execute_system_modules(
        self,
        method: str,
        result: Any,
        *args: Any,
        strict_errors: bool = False,
        _host_module: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """
        异步执行宿主模块，并保持同步路径的签名接力与聚合顺序。
        """
        if _request_disabled(method, args, kwargs):
            return result
        logger.debug("请求系统模块执行：%s ...", method)
        aggregation = get_module_method_contract(method).aggregation
        modules = sorted(
            self._module_catalog.get_running_modules(method),
            key=lambda module: module.get_priority(),
        )
        for module in modules:
            module_id = module.__class__.__name__
            if _host_module is not None and module_id != _host_module:
                continue
            module_name = self._module_name(module, module_id)
            try:
                func = getattr(module, method)
                self._record_legacy_hit(
                    method,
                    caller_type="system",
                    abi_source="host_module",
                )
                self._diagnose_callable(method, func, f"宿主模块 {module_id}")
                call_mode = self._provider_call_mode(
                    aggregation,
                    result,
                    func,
                    allow_relay=True,
                )
                if call_mode is _ProviderCallMode.STOP:
                    break
                if call_mode is _ProviderCallMode.RELAY:
                    provider_result = await self._async_call(func, result)
                else:
                    provider_result = await self._async_call(func, *args, **compatible_module_kwargs(method, func, kwargs))
                self._diagnose_result(method, provider_result, "system")
                result = self._aggregate_provider_result(
                    result,
                    provider_result,
                    call_mode,
                    aggregation,
                )
            except RateLimitExceededException as err:
                self._rate_limit_handler(
                    err,
                    "模块",
                    module_id,
                    method,
                    **kwargs,
                )
                if strict_errors:
                    raise
            except Exception as err:
                self._record_timeout(method, "system", err)
                self._system_error_handler(
                    err,
                    module_id,
                    module_name,
                    method,
                    **kwargs,
                )
                if strict_errors:
                    raise
        return result

    @classmethod
    def _provider_call_mode(
        cls,
        aggregation: ModuleResultAggregation,
        result: Any,
        func: Callable[..., Any],
        *,
        allow_relay: bool,
    ) -> _ProviderCallMode:
        """
        按契约选择下一 provider 的调用方式，并冻结 legacy 接力语义。
        """
        if aggregation is ModuleResultAggregation.FAN_OUT:
            return _ProviderCallMode.ORIGINAL
        if cls.is_valid_empty(result):
            return _ProviderCallMode.ORIGINAL
        if aggregation is ModuleResultAggregation.FIRST_NON_EMPTY:
            return _ProviderCallMode.STOP
        if aggregation is ModuleResultAggregation.ORDERED_LIST_MERGE:
            return (
                _ProviderCallMode.ORIGINAL
                if isinstance(result, list)
                else _ProviderCallMode.STOP
            )
        if aggregation is ModuleResultAggregation.ORDERED_MAPPING_MERGE:
            return (
                _ProviderCallMode.ORIGINAL
                if isinstance(result, dict)
                else _ProviderCallMode.STOP
            )
        if aggregation in {
            ModuleResultAggregation.LEGACY,
            ModuleResultAggregation.PIPELINE_RELAY,
        }:
            if allow_relay and ObjectUtils.check_signature(func, result):
                return _ProviderCallMode.RELAY
            if isinstance(result, list):
                return _ProviderCallMode.ORIGINAL
        return _ProviderCallMode.STOP

    @staticmethod
    def _aggregate_provider_result(
        result: Any,
        provider_result: Any,
        call_mode: _ProviderCallMode,
        aggregation: ModuleResultAggregation,
    ) -> Any:
        """
        合并单个 provider 结果，接力调用则用新结果替换旧结果。
        """
        if aggregation is ModuleResultAggregation.FAN_OUT:
            return result
        if call_mode is _ProviderCallMode.RELAY:
            return provider_result
        if isinstance(result, list) and isinstance(provider_result, list):
            result.extend(provider_result)
        elif isinstance(result, dict) and isinstance(provider_result, dict):
            result.update(provider_result)
        elif not isinstance(result, (list, dict)):
            return provider_result
        return result

    @staticmethod
    def _record_timeout(method: str, provider_type: str, error: Exception) -> None:
        """
        仅把真实超时归入低基数模块超时指标。
        """
        if isinstance(error, TimeoutError):
            record_metric(
                "module.provider.timeout",
                method=method,
                provider_type=provider_type,
            )

    @staticmethod
    def _record_legacy_hit(
        method: str,
        *,
        caller_type: str,
        abi_source: str,
    ) -> None:
        """
        记录未知动态方法的兼容命中，便于按真实调用逐项迁移。
        """
        if not is_explicit_module_method(method):
            record_metric(
                "module.contract.legacy_hit",
                method=method,
                caller_type=caller_type,
                abi_source=abi_source,
            )

    @staticmethod
    def _diagnose_callable(
        method: str,
        callback: Callable[..., Any],
        owner: str,
    ) -> None:
        """
        记录 Contract V2 签名偏差，兼容阶段不阻断旧插件执行。
        """
        problems = diagnose_module_callable(method, callback)
        if problems:
            logger.warning(
                "%s 的模块方法 %s 与契约不一致：%s；当前仅诊断",
                owner,
                method,
                ", ".join(problems),
            )

    @staticmethod
    def _diagnose_result(method: str, result: Any, provider_type: str) -> None:
        """
        记录 provider 结果形状偏差，保持旧插件返回值原样继续执行。
        """
        problems = diagnose_module_result(method, result)
        if problems:
            record_metric(
                "module.contract.result_mismatch",
                method=method,
                provider_type=provider_type,
                problem=problems[0],
            )
            logger.warning(
                "模块方法 %s 的 %s provider 返回值与契约不一致：%s；当前仅诊断",
                method,
                provider_type,
                ", ".join(problems),
            )

    async def _async_call(
        self,
        func: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """
        调用协程函数，或通过注入的线程池执行器运行同步函数。
        """
        if inspect.iscoroutinefunction(func):
            return await func(*args, **kwargs)
        return await self._async_function_runner(func, *args, **kwargs)

    @staticmethod
    def _module_name(module: Any, fallback: str) -> str:
        """
        读取模块展示名，失败时回退到稳定类名。
        """
        try:
            return cast(str, module.get_name())
        except Exception as err:
            logger.debug("获取模块名称出错：%s", str(err))
            return fallback
