"""
模块调用调度器的同步、异步协议回归测试。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from unittest.mock import AsyncMock, Mock

import pytest

from app.domain.torrent import ConfirmedSelection, EpisodeSelection
from app.runtime.extensions.module.dispatcher import (
    FrozenModuleProviderMissingError,
    FrozenPluginProviderRef,
    ModuleInvocationDispatcher,
)
from app.runtime.invocation import ModuleProviderInvocation, module_provider_call_policy


@pytest.mark.parametrize("provider_type", ["plugin", "system"])
@pytest.mark.parametrize("async_dispatch", [False, True])
@pytest.mark.parametrize("accepts_custom_words", [False, True])
@pytest.mark.asyncio
async def test_download_optional_mapping_keeps_legacy_provider_signatures(
    provider_type, async_dispatch, accepts_custom_words,
):
    """
    同步/异步调度只为旧签名移除新增可选参数，新 provider 收到原规则。
    """
    calls = []

    def legacy(content, download_dir, cookie, episodes, category, label, downloader):
        """
        模拟未添加识别词参数的既有插件或宿主模块。
        """
        calls.append((content, download_dir, cookie, episodes, category, label, downloader))
        return "legacy"

    def current(**kwargs):
        """
        模拟接受完整可选输入的新 provider。
        """
        calls.append(kwargs["custom_words"])
        return "current"

    callback = current if accepts_custom_words else legacy
    module = _Module("下载器", 10, callback)
    module.download = callback
    dispatcher, plugin_error, system_error, _ = _dispatcher(
        plugins={("legacy", "旧插件"): {"download": callback}} if provider_type == "plugin" else None,
        modules=[module] if provider_type == "system" else None,
    )
    kwargs = {
        "content": b"torrent", "download_dir": "/downloads", "cookie": "", "episodes": {170},
        "category": None, "label": None, "downloader": "test", "custom_words": "EP+165",
    }
    result = (
        await dispatcher.async_dispatch("download", **kwargs)
        if async_dispatch else dispatcher.dispatch("download", **kwargs)
    )
    assert result == ("current" if accepts_custom_words else "legacy")
    assert calls == (["EP+165"] if accepts_custom_words else [(b"torrent", "/downloads", "", {170}, None, None, "test")])
    plugin_error.assert_not_called()
    system_error.assert_not_called()


@pytest.mark.parametrize("provider_type", ["plugin", "system"])
@pytest.mark.parametrize("async_dispatch", [False, True])
@pytest.mark.parametrize("accepts_selection", [False, True])
@pytest.mark.asyncio
async def test_download_season_mapping_preserves_custom_words_provider(
        provider_type, async_dispatch, accepts_selection,
):
    """
    只支持识别词的旧签名继续可用，支持季集依据的模块收到同一个冻结对象。
    """
    selection = EpisodeSelection(2, 1, ((20, 8),))
    calls = []

    def previous(content, download_dir, cookie, episodes, category, label, downloader, custom_words=None):
        """
        模拟支持识别词、尚未支持季集依据的插件下载器。
        """
        calls.append(custom_words)
        return "previous"

    def current(**kwargs):
        """
        保存新下载器收到的季集依据和来源识别词。
        """
        calls.append((kwargs["custom_words"], kwargs["episode_selection"]))
        return "current"

    callback = current if accepts_selection else previous
    module = _Module("下载器", 10, callback)
    module.download = callback
    dispatcher, plugin_error, system_error, _ = _dispatcher(
        plugins={("legacy", "旧插件"): {"download": callback}} if provider_type == "plugin" else None,
        modules=[module] if provider_type == "system" else None,
    )
    kwargs = {
        "content": b"torrent", "download_dir": "/downloads", "cookie": "", "episodes": {8},
        "category": None, "label": None, "downloader": "test", "custom_words": "words",
        "episode_selection": selection,
    }
    result = await dispatcher.async_dispatch("download", **kwargs) if async_dispatch else dispatcher.dispatch("download", **kwargs)
    assert result == ("current" if accepts_selection else "previous")
    assert calls == ([("words", selection)] if accepts_selection else ["words"])
    plugin_error.assert_not_called()
    system_error.assert_not_called()


@pytest.mark.parametrize("provider_type", ["plugin", "system"])
def test_existing_task_parameters_skip_legacy_downloaders(provider_type):
    """
    确认记录与"用户手动指定"是新增可选参数：尚未支持的插件下载器照常被调用，只是收不到这两个参数。
    """
    calls = []
    new_parameters = {"confirmed_selection", "user_specified"}
    kwargs = {
        "content": b"torrent", "download_dir": "/downloads", "cookie": "", "episodes": {8}, "category": None,
        "label": None, "downloader": "test",
        "confirmed_selection": ConfirmedSelection(downloaders=(("test", frozenset({0})),)),
        "user_specified": True,
    }

    def legacy(**received):
        """
        模拟只接受旧参数的下载器方法。
        """
        calls.append(received)
        return True

    legacy.__signature__ = inspect.Signature([
        inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY) for name in kwargs if name not in new_parameters
    ])
    module = _Module("下载器", 10, legacy)
    setattr(module, "download", legacy)
    dispatcher, plugin_error, system_error, _ = _dispatcher(
        plugins={("legacy", "旧插件"): {"download": legacy}} if provider_type == "plugin" else None,
        modules=[module] if provider_type == "system" else None,
    )

    assert dispatcher.dispatch("download", **kwargs) is True
    assert calls == [{name: value for name, value in kwargs.items() if name not in new_parameters}]
    plugin_error.assert_not_called()
    system_error.assert_not_called()


class _PluginCatalog:
    """
    提供固定插件方法表的内存目录。
    """

    def __init__(self, modules: dict) -> None:
        """
        保存测试提供的插件模块快照。
        """
        self.modules = modules

    def get_plugin_modules(self) -> dict:
        """
        返回当前插件模块快照。
        """
        return self.modules


class _ModuleCatalog:
    """
    提供固定宿主模块序列的内存目录。
    """

    def __init__(self, modules: list) -> None:
        """
        保存测试提供的宿主模块。
        """
        self.modules = modules

    def get_running_modules(self, _method: str) -> list:
        """
        返回所有测试模块，由调度器负责优先级排序。
        """
        return list(self.modules)


class _Module:
    """
    实现可配置优先级和调用函数的测试宿主模块。
    """

    def __init__(self, name: str, priority: int, func: Callable) -> None:
        """
        保存展示名、优先级和测试调用函数。
        """
        self._name = name
        self._priority = priority
        self._func = func

    def get_name(self) -> str:
        """
        返回测试模块展示名。
        """
        return self._name

    def get_priority(self) -> int:
        """
        返回调度优先级。
        """
        return self._priority

    def execute(self, *args, **kwargs):
        """
        把模块调用转发到测试函数。
        """
        return self._func(*args, **kwargs)


def _dispatcher(
    *,
    plugins: dict | None = None,
    modules: list | None = None,
    async_runner: Callable | None = None,
) -> tuple[ModuleInvocationDispatcher, Mock, Mock, Mock]:
    """
    构造完全内存化的调度器及错误策略替身。
    """
    plugin_error = Mock()
    system_error = Mock()
    rate_error = Mock()

    async def default_runner(func, *args, **kwargs):
        """
        在测试事件循环中直接运行同步函数。
        """
        return func(*args, **kwargs)

    dispatcher = ModuleInvocationDispatcher(
        module_catalog=_ModuleCatalog(modules or []),
        plugin_catalog=_PluginCatalog(plugins or {}),
        plugin_error_handler=plugin_error,
        system_error_handler=system_error,
        rate_limit_handler=rate_error,
        async_function_runner=async_runner or default_runner,
    )
    return dispatcher, plugin_error, system_error, rate_error


def test_plugin_scalar_short_circuits_system_modules() -> None:
    """
    插件返回非空标量时不得继续执行宿主模块。
    """
    system_call = Mock(return_value="system")
    dispatcher, _, _, _ = _dispatcher(
        plugins={("P1", "插件一"): {"execute": lambda: "plugin"}},
        modules=[_Module("系统", 10, system_call)],
    )

    assert dispatcher.dispatch("execute") == "plugin"
    system_call.assert_not_called()


def test_strict_dispatch_propagates_plugin_failure_before_host_fallback() -> None:
    """
    严格查询不得把插件 provider 异常吞成空结果后继续宿主 fallback。
    """
    system_call = Mock(return_value=None)
    module = _Module("系统", 10, system_call)
    setattr(module, "get_file_item", module.execute)

    def failed_provider(**_kwargs):
        """
        模拟插件存储查询发生网络或 I/O 故障。
        """
        raise RuntimeError("provider lookup failed")

    dispatcher, plugin_error, _, _ = _dispatcher(
        plugins={("P1", "插件一"): {"get_file_item": failed_provider}},
        modules=[module],
    )

    with pytest.raises(RuntimeError, match="provider lookup failed"):
        dispatcher.dispatch_strict(
            "get_file_item",
            storage="plugin",
            path="/library/old.mkv",
        )

    plugin_error.assert_called_once()
    system_call.assert_not_called()


def test_strict_dispatch_preserves_confirmed_absence() -> None:
    """
    全部 provider 正常返回空值时，严格查询仍以 None 表示确认不存在。
    """
    module = _Module("系统", 10, lambda **_kwargs: None)
    setattr(module, "get_file_item", module.execute)
    dispatcher, _, _, _ = _dispatcher(
        plugins={("P1", "插件一"): {"get_file_item": lambda **_kwargs: None}},
        modules=[module],
    )

    assert (
        dispatcher.dispatch_strict(
            "get_file_item",
            storage="plugin",
            path="/library/missing.mkv",
        )
        is None
    )


def test_strict_dispatch_propagates_host_io_failure() -> None:
    """
    严格查询也必须传播宿主存储适配器的 I/O 故障。
    """
    def failed_host(**_kwargs):
        """
        模拟宿主存储 stat 或远端请求失败。
        """
        raise RuntimeError("host io failed")

    module = _Module("系统", 10, failed_host)
    setattr(module, "get_file_item", module.execute)
    dispatcher, _, system_error, _ = _dispatcher(modules=[module])

    with pytest.raises(RuntimeError, match="host io failed"):
        dispatcher.dispatch_strict(
            "get_file_item",
            storage="local",
            path="/library/old.mkv",
        )

    system_error.assert_called_once()


def test_frozen_plugin_providers_preserve_original_order_after_catalog_reorder() -> None:
    """
    冻结执行必须采用持久化顺序，不受当前插件目录重排影响。
    """
    calls = []
    plugins = {
        ("P1", "插件一"): {"transfer": lambda: calls.append("P1")},
        ("P2", "插件二"): {"transfer": lambda: calls.append("P2")},
    }
    dispatcher, _, _, _ = _dispatcher(plugins=plugins)

    providers = dispatcher.freeze_plugin_providers("transfer")
    payloads = [provider.to_payload() for provider in providers]
    restored = tuple(FrozenPluginProviderRef.from_payload(item) for item in payloads)
    plugins.clear()
    plugins.update(
        {
            ("P2", "插件二"): {"transfer": lambda: calls.append("new-P2")},
            ("P1", "插件一"): {"transfer": lambda: calls.append("new-P1")},
        }
    )

    assert dispatcher.execute_frozen_plugin_providers("transfer", restored) is None
    assert payloads == [
        {"plugin_id": "P1", "plugin_name": "插件一", "method": "transfer"},
        {"plugin_id": "P2", "plugin_name": "插件二", "method": "transfer"},
    ]
    assert calls == ["new-P1", "new-P2"]


def test_frozen_plugin_provider_propagates_failure_and_stops() -> None:
    """
    冻结序列中的插件异常必须向上抛出，不能伪装成空结果。
    """
    calls = []

    def fail() -> None:
        """
        记录调用后模拟旧插件执行失败。
        """
        calls.append("P1")
        raise RuntimeError("provider failed")

    dispatcher, plugin_error, _, _ = _dispatcher(
        plugins={
            ("P1", "插件一"): {"transfer": fail},
            ("P2", "插件二"): {
                "transfer": lambda: calls.append("P2") or "success"
            },
        }
    )
    providers = dispatcher.freeze_plugin_providers("transfer")

    with pytest.raises(RuntimeError, match="provider failed"):
        dispatcher.execute_frozen_plugin_providers("transfer", providers)

    assert calls == ["P1"]
    plugin_error.assert_called_once()
    assert plugin_error.call_args.args[1:4] == ("P1", "插件一", "transfer")


def test_frozen_plugin_provider_first_non_empty_short_circuits() -> None:
    """
    冻结 transfer 序列仍应在首个非空结果后停止。
    """
    second_provider = Mock(return_value="second")
    dispatcher, _, _, _ = _dispatcher(
        plugins={
            ("P1", "插件一"): {"transfer": lambda: "first"},
            ("P2", "插件二"): {"transfer": second_provider},
        }
    )
    providers = dispatcher.freeze_plugin_providers("transfer")

    assert (
        dispatcher.execute_frozen_plugin_providers("transfer", providers) == "first"
    )
    second_provider.assert_not_called()


def test_frozen_plugin_provider_missing_fails_before_any_execution() -> None:
    """
    任一冻结 provider 缺失时必须显式失败且不得产生部分执行。
    """
    first_provider = Mock(return_value=None)
    plugins = {
        ("P1", "插件一"): {"transfer": first_provider},
        ("P2", "插件二"): {"transfer": Mock(return_value=None)},
    }
    dispatcher, _, _, _ = _dispatcher(plugins=plugins)
    providers = dispatcher.freeze_plugin_providers("transfer")
    plugins.pop(("P2", "插件二"))

    with pytest.raises(
        FrozenModuleProviderMissingError,
        match=r"P2/插件二\.transfer",
    ):
        dispatcher.execute_frozen_plugin_providers("transfer", providers)

    first_provider.assert_not_called()


def test_frozen_plugin_provider_missing_fails_before_pre_invoke_hook() -> None:
    """
    全部冻结引用解析成功前不得触发 cleanup 等前置副作用。
    """
    first_provider = Mock(return_value=None)
    before_invoke = Mock()
    plugins = {
        ("P1", "插件一"): {"transfer": first_provider},
        ("P2", "插件二"): {"transfer": Mock(return_value=None)},
    }
    dispatcher, _, _, _ = _dispatcher(plugins=plugins)
    providers = dispatcher.freeze_plugin_providers("transfer")
    plugins.pop(("P2", "插件二"))

    with pytest.raises(FrozenModuleProviderMissingError):
        dispatcher.execute_frozen_plugin_providers(
            "transfer",
            providers,
            before_invoke=before_invoke,
        )

    before_invoke.assert_not_called()
    first_provider.assert_not_called()


def test_empty_frozen_plugin_provider_sequence_skips_pre_invoke_hook() -> None:
    """
    没有冻结 provider 时不得执行仅服务于 provider 的前置副作用。
    """
    before_invoke = Mock()
    dispatcher, _, _, _ = _dispatcher()

    assert (
        dispatcher.execute_frozen_plugin_providers(
            "transfer",
            (),
            before_invoke=before_invoke,
        )
        is None
    )
    before_invoke.assert_not_called()


@pytest.mark.parametrize("skip_all", [False, True])
def test_frozen_hook_runs_once_only_after_an_eligible_provider(skip_all):
    """
    能力过滤和聚合停止先于钩子，清理只为真正调用的提供方执行一次。
    """
    calls = []
    first = Mock(side_effect=lambda: calls.append("first"))
    second = Mock(side_effect=lambda: calls.append("second"))

    class Policy:
        """
        精确排除首提供方或全部提供方的运行时端口替身。
        """

        def prepare_call(self, method, provider, args, kwargs):
            """
            不解释存储业务，仅控制本次提供方是否具备调用能力。
            """
            del method
            return None if skip_all or provider is first else ModuleProviderInvocation(args, kwargs)

    dispatcher, _, _, _ = _dispatcher(plugins={
        ("first", "首插件"): {"transfer": first}, ("second", "后插件"): {"transfer": second},
    })
    with module_provider_call_policy(Policy()):
        dispatcher.execute_frozen_plugin_providers("transfer", dispatcher.freeze_plugin_providers("transfer"),
            before_invoke=lambda: calls.append("cleanup"))
    assert calls == ([] if skip_all else ["cleanup", "second"])


def test_frozen_hook_failure_is_not_attributed_to_plugin():
    """
    宿主清理失败保持原异常，不能记录为尚未调用的插件故障。
    """
    plugin = Mock()
    cleanup = Mock(side_effect=RuntimeError("cleanup failed"))
    dispatcher, plugin_error, _, rate_error = _dispatcher(plugins={("first", "首插件"): {"transfer": plugin}})
    with pytest.raises(RuntimeError, match="cleanup failed"):
        dispatcher.execute_frozen_plugin_providers("transfer", dispatcher.freeze_plugin_providers("transfer"),
            before_invoke=cleanup)
    plugin.assert_not_called()
    plugin_error.assert_not_called()
    rate_error.assert_not_called()


def test_ordinary_transfer_dispatch_remains_dynamic_and_compatible() -> None:
    """
    普通 transfer 调度仍按当前目录动态发现并采用既有短路语义。
    """
    system_call = Mock(return_value="system")
    module = _Module("系统", 10, system_call)
    setattr(module, "transfer", module.execute)
    dispatcher, _, _, _ = _dispatcher(
        plugins={("P1", "插件一"): {"transfer": lambda: "plugin"}},
        modules=[module],
    )

    assert dispatcher.dispatch("transfer") == "plugin"
    system_call.assert_not_called()


def test_host_internal_contract_skips_plugin_provider() -> None:
    """
    宿主内部两阶段协议不得暴露给同名第三方 provider。
    """
    plugin_call = Mock(return_value="plugin")
    system_call = Mock(return_value="system")
    module = _Module("系统", 10, system_call)
    setattr(module, "plan_transfer", module.execute)
    dispatcher, _, _, _ = _dispatcher(
        plugins={
            ("P1", "插件一"): {"plan_transfer": plugin_call},
        },
        modules=[module],
    )

    assert dispatcher.dispatch("plan_transfer") == "system"
    plugin_call.assert_not_called()
    system_call.assert_called_once()


@pytest.mark.asyncio
async def test_async_host_internal_contract_skips_plugin_provider() -> None:
    """
    异步调度同样只允许宿主执行内部检查点协议。
    """
    plugin_call = Mock(return_value="plugin")
    system_call = Mock(return_value="system")
    module = _Module("系统", 10, system_call)
    setattr(module, "execute_transfer_plan", module.execute)
    dispatcher, _, _, _ = _dispatcher(
        plugins={
            ("P1", "插件一"): {"execute_transfer_plan": plugin_call},
        },
        modules=[module],
    )

    assert await dispatcher.async_dispatch("execute_transfer_plan") == "system"
    plugin_call.assert_not_called()
    system_call.assert_called_once()


def test_fan_out_contract_runs_every_provider_and_ignores_results() -> None:
    """
    副作用广播应执行全部插件和宿主 provider，并稳定返回 None。
    """
    calls = []

    def record(name: str, result):
        """
        生成记录调用顺序并返回测试哨兵的 provider。
        """
        return lambda: calls.append(name) or result

    system_20 = _Module("系统二", 20, record("system-20", "ignored-system"))
    system_10 = _Module("系统一", 10, record("system-10", None))
    setattr(system_20, "clear_cache", system_20.execute)
    setattr(system_10, "clear_cache", system_10.execute)
    dispatcher, _, _, _ = _dispatcher(
        plugins={
            ("P1", "插件一"): {"clear_cache": record("plugin-1", "ignored-plugin")},
            ("P2", "插件二"): {"clear_cache": record("plugin-2", None)},
        },
        modules=[system_20, system_10],
    )

    assert dispatcher.dispatch("clear_cache") is None
    assert calls == ["plugin-1", "plugin-2", "system-10", "system-20"]


@pytest.mark.asyncio
async def test_async_fan_out_contract_matches_sync_execution() -> None:
    """
    异步广播也应忽略返回值并执行全部同步或异步 provider。
    """
    calls = []

    async def plugin_call():
        """
        记录异步插件调用并返回应被忽略的哨兵。
        """
        calls.append("plugin")
        return "ignored-plugin"

    def system_call():
        """
        记录同步宿主调用并返回应被忽略的哨兵。
        """
        calls.append("system")
        return "ignored-system"

    module = _Module("系统", 10, system_call)
    setattr(module, "clear_cache", module.execute)
    dispatcher, _, _, _ = _dispatcher(
        plugins={("P1", "插件一"): {"clear_cache": plugin_call}},
        modules=[module],
    )

    assert await dispatcher.async_dispatch("clear_cache") is None
    assert calls == ["plugin", "system"]


def test_list_results_merge_in_plugin_then_priority_order() -> None:
    """
    列表结果应先按插件顺序合并，再按宿主优先级继续合并。
    """
    calls = []

    def result(value: str) -> Callable:
        """
        生成记录调用顺序并返回单项列表的模块函数。
        """
        return lambda: calls.append(value) or [value]

    dispatcher, _, _, _ = _dispatcher(
        plugins={
            ("P1", "插件一"): {"execute": result("plugin-1")},
            ("P2", "插件二"): {"execute": result("plugin-2")},
        },
        modules=[
            _Module("慢模块", 20, result("system-20")),
            _Module("快模块", 10, result("system-10")),
        ],
    )

    assert dispatcher.dispatch("execute") == [
        "plugin-1",
        "plugin-2",
        "system-10",
        "system-20",
    ]
    assert calls == ["plugin-1", "plugin-2", "system-10", "system-20"]


def test_result_shape_diagnosis_does_not_break_system_dispatch() -> None:
    """
    provider 结果形状异常时只记录诊断，不得击穿宿主模块调度。
    """
    module = _Module("异常结果模块", 10, lambda: "unexpected")
    setattr(module, "search_medias", module.execute)
    dispatcher, _, system_error, _ = _dispatcher(modules=[module])

    assert dispatcher.dispatch("search_medias") == "unexpected"
    system_error.assert_not_called()


def test_system_signature_relay_passes_previous_result() -> None:
    """
    单参数宿主方法应接收上一模块的非列表结果。
    """
    class FirstModule:
        """
        产生首个字典结果的测试模块。
        """

        @staticmethod
        def get_name() -> str:
            """
            返回测试模块名。
            """
            return "第一步"

        @staticmethod
        def get_priority() -> int:
            """
            返回第一优先级。
            """
            return 10

        @staticmethod
        def execute() -> dict:
            """
            产生首个模块结果。
            """
            return {"value": 1}

    class SecondModule:
        """
        消费上一结果的测试模块。
        """

        @staticmethod
        def get_name() -> str:
            """
            返回测试模块名。
            """
            return "第二步"

        @staticmethod
        def get_priority() -> int:
            """
            返回第二优先级。
            """
            return 20

        @staticmethod
        def execute(previous: dict) -> dict:
            """
            接收上一模块结果并生成下一结果。
            """
            return {"value": previous["value"] + 1}

    dispatcher, _, _, _ = _dispatcher(
        modules=[SecondModule(), FirstModule()]
    )

    assert dispatcher.dispatch("execute") == {"value": 2}


def test_explicit_pipeline_contract_relays_previous_result() -> None:
    """
    图片补全契约应按优先级把上一 provider 结果交给下一 provider。
    """
    class ImageModule:
        """
        在统一媒体对象上记录当前图片 provider。
        """

        def __init__(self, name: str, priority: int) -> None:
            """
            保存 provider 名称和优先级。
            """
            self._name = name
            self._priority = priority

        def get_name(self) -> str:
            """
            返回测试模块名。
            """
            return self._name

        def get_priority(self) -> int:
            """
            返回测试优先级。
            """
            return self._priority

        def obtain_images(self, mediainfo: dict) -> dict:
            """
            追加当前 provider 名称并返回同一媒体结果。
            """
            return {
                **mediainfo,
                "providers": [*mediainfo.get("providers", []), self._name],
            }

    dispatcher, _, _, _ = _dispatcher(
        modules=[
            ImageModule("fanart", 20),
            ImageModule("tmdb", 10),
        ]
    )

    assert dispatcher.dispatch("obtain_images", mediainfo={}) == {
        "providers": ["tmdb", "fanart"]
    }


def test_first_non_empty_contract_stops_legacy_signature_relay() -> None:
    """
    显式首个非空契约不得再把结果交给后续宿主 provider 改写。
    """
    class FirstModule:
        """
        返回首个识别结果的宿主模块。
        """

        @staticmethod
        def get_name() -> str:
            """
            返回测试模块名。
            """
            return "第一识别源"

        @staticmethod
        def get_priority() -> int:
            """
            返回第一优先级。
            """
            return 10

        @staticmethod
        def recognize_media() -> str:
            """
            返回首个非空识别结果。
            """
            return "first"

    class RelayCompatibleModule:
        """
        模拟可接受上一结果的旧式宿主模块。
        """

        @staticmethod
        def get_name() -> str:
            """
            返回测试模块名。
            """
            return "旧式接力源"

        @staticmethod
        def get_priority() -> int:
            """
            返回第二优先级。
            """
            return 20

        @staticmethod
        def recognize_media(previous: str) -> str:
            """
            若被调用则改写上一结果。
            """
            return f"relayed:{previous}"

    dispatcher, _, _, _ = _dispatcher(
        modules=[RelayCompatibleModule(), FirstModule()]
    )

    assert dispatcher.dispatch("recognize_media") == "first"


def test_ordered_list_contract_bypasses_legacy_signature_relay() -> None:
    """
    显式列表聚合契约应按原参数调用并保留 provider 顺序。
    """
    class SearchModule:
        """
        区分原参数调用与旧式结果接力的搜索模块。
        """

        @staticmethod
        def get_name() -> str:
            """
            返回测试模块名。
            """
            return "系统搜索源"

        @staticmethod
        def get_priority() -> int:
            """
            返回稳定优先级。
            """
            return 10

        @staticmethod
        def search_medias(previous: list | None = None) -> list[str]:
            """
            原参数调用返回系统结果，接力调用返回可检测哨兵。
            """
            return ["relayed"] if previous is not None else ["system"]

    dispatcher, _, _, _ = _dispatcher(
        plugins={
            ("P1", "插件一"): {"search_medias": lambda: ["plugin"]},
        },
        modules=[SearchModule()],
    )

    assert dispatcher.dispatch("search_medias") == ["plugin", "system"]


def test_ordered_mapping_contract_merges_system_downloader_results() -> None:
    """
    未指定下载器时应按宿主优先级合并各 provider 的 Tracker 映射。
    """
    class TrackerModule:
        """
        返回单个下载器 Tracker 映射的测试模块。
        """

        def __init__(self, name: str, priority: int) -> None:
            """
            保存下载器名称和 provider 优先级。
            """
            self._name = name
            self._priority = priority

        def get_name(self) -> str:
            """
            返回测试模块名。
            """
            return self._name

        def get_priority(self) -> int:
            """
            返回测试优先级。
            """
            return self._priority

        def get_torrent_trackers(
            self,
            hash_string: str,
            downloader: str | None = None,
        ) -> dict[str, list[str]]:
            """
            返回当前测试下载器的 Tracker 映射。
            """
            assert hash_string == "hash"
            assert downloader is None
            return {self._name: [f"https://{self._name}.test/announce"]}

    dispatcher, _, _, _ = _dispatcher(
        modules=[
            TrackerModule("transmission", 20),
            TrackerModule("qbittorrent", 10),
        ]
    )

    assert dispatcher.dispatch(
        "get_torrent_trackers",
        hash_string="hash",
        downloader=None,
    ) == {
        "qbittorrent": ["https://qbittorrent.test/announce"],
        "transmission": ["https://transmission.test/announce"],
    }


def test_plugin_mapping_keeps_existing_host_short_circuit() -> None:
    """
    插件返回 Tracker 映射后仍应保持插件优先，不再调用宿主 provider。
    """
    system_call = Mock(return_value={"system": ["https://system.test"]})
    module = _Module("系统", 10, system_call)
    setattr(module, "get_torrent_trackers", module.execute)
    dispatcher, _, _, _ = _dispatcher(
        plugins={
            ("P1", "插件一"): {
                "get_torrent_trackers": lambda **_kwargs: {
                    "plugin": ["https://plugin.test"]
                }
            },
        },
        modules=[module],
    )

    assert dispatcher.dispatch(
        "get_torrent_trackers",
        hash_string="hash",
        downloader=None,
    ) == {"plugin": ["https://plugin.test"]}
    system_call.assert_not_called()


def test_module_exception_uses_error_policy_and_continues() -> None:
    """
    普通异常应交给错误策略，后续空结果模块仍可继续运行。
    """
    def broken():
        """
        模拟模块执行失败。
        """
        raise RuntimeError("broken")

    dispatcher, _, system_error, _ = _dispatcher(
        modules=[
            _Module("失败模块", 10, broken),
            _Module("后续模块", 20, lambda: "ok"),
        ],
    )

    assert dispatcher.dispatch("execute") == "ok"
    system_error.assert_called_once()


@pytest.mark.asyncio
async def test_async_dispatch_awaits_coroutines_and_offloads_sync_functions() -> None:
    """
    异步路径应直接等待协程，并通过注入执行器运行同步方法。
    """
    offloaded = []

    async def async_runner(func, *args, **kwargs):
        """
        记录被移出事件循环的同步函数。
        """
        offloaded.append(func)
        return func(*args, **kwargs)

    async def plugin_call():
        """
        返回插件列表结果。
        """
        return ["plugin"]

    sync_module = _Module("同步模块", 10, lambda: ["system"])
    dispatcher, _, _, _ = _dispatcher(
        plugins={("P1", "插件一"): {"execute": plugin_call}},
        modules=[sync_module],
        async_runner=async_runner,
    )

    assert await dispatcher.async_dispatch("execute") == ["plugin", "system"]
    assert offloaded == [sync_module.execute]


@pytest.mark.asyncio
async def test_async_ordered_list_contract_uses_same_aggregation_policy() -> None:
    """
    异步 dispatcher 应与同步路径共享显式列表聚合语义。
    """
    class SearchModule:
        """
        提供异步路径下可识别调用方式的同步 provider。
        """

        @staticmethod
        def get_name() -> str:
            """
            返回测试模块名。
            """
            return "异步系统搜索源"

        @staticmethod
        def get_priority() -> int:
            """
            返回稳定优先级。
            """
            return 10

        @staticmethod
        def search_medias(previous: list | None = None) -> list[str]:
            """
            原参数调用返回系统结果，接力调用返回可检测哨兵。
            """
            return ["relayed"] if previous is not None else ["system"]

    async def plugin_search() -> list[str]:
        """
        返回插件搜索结果。
        """
        return ["plugin"]

    dispatcher, _, _, _ = _dispatcher(
        plugins={
            ("P1", "插件一"): {"search_medias": plugin_search},
        },
        modules=[SearchModule()],
    )

    assert await dispatcher.async_dispatch("search_medias") == [
        "plugin",
        "system",
    ]


def test_plugin_non_mapping_module_decl_is_reported_and_skipped() -> None:
    """
    插件把方法表声明成 list 时走错误策略，且不影响后续健康插件。
    """
    dispatcher, plugin_error, _, _ = _dispatcher(
        plugins={
            ("Bad", "坏插件"): ["not-a-mapping"],
            ("Good", "好插件"): {"execute": lambda: "ok"},
        },
    )

    assert dispatcher.dispatch("execute") == "ok"
    plugin_error.assert_called_once()


def test_unknown_plugin_method_records_legacy_abi_hit(monkeypatch) -> None:
    """
    未知第三方方法继续执行，同时记录可迁移的 legacy ABI 来源。
    """
    hits = []
    monkeypatch.setattr(
        "app.runtime.extensions.module.dispatcher.record_metric",
        lambda name, **labels: hits.append((name, labels)),
    )
    dispatcher, _, _, _ = _dispatcher(
        plugins={("P1", "插件一"): {"third_party_custom": lambda: "ok"}},
    )

    assert dispatcher.dispatch("third_party_custom") == "ok"
    assert hits == [
        (
            "module.contract.legacy_hit",
            {
                "method": "third_party_custom",
                "caller_type": "plugin",
                "abi_source": "third_party_plugin",
            },
        )
    ]


def test_unknown_host_method_records_legacy_abi_hit(monkeypatch) -> None:
    """
    宿主临时新增而未登记的方法保持执行并留下迁移信号。
    """
    hits = []
    monkeypatch.setattr(
        "app.runtime.extensions.module.dispatcher.record_metric",
        lambda name, **labels: hits.append((name, labels)),
    )

    class LegacyModule:
        """
        提供未进入清单的宿主兼容方法。
        """

        @staticmethod
        def get_name() -> str:
            """
            返回测试模块名称。
            """
            return "旧模块"

        @staticmethod
        def get_priority() -> int:
            """
            返回稳定测试优先级。
            """
            return 1

        @staticmethod
        def third_party_host() -> str:
            """
            返回兼容方法结果。
            """
            return "ok"

    dispatcher, _, _, _ = _dispatcher(modules=[LegacyModule()])

    assert dispatcher.dispatch("third_party_host") == "ok"
    assert hits == [
        (
            "module.contract.legacy_hit",
            {
                "method": "third_party_host",
                "caller_type": "system",
                "abi_source": "host_module",
            },
        )
    ]


@pytest.mark.asyncio
async def test_async_plugin_non_mapping_module_decl_is_reported_and_skipped() -> None:
    """
    异步路径下坏插件同样被隔离，嵌套补丁场景不再冒泡击穿调度。
    """
    dispatcher, plugin_error, _, _ = _dispatcher(
        plugins={
            ("Bad", "坏插件"): ["not-a-mapping"],
            ("Good", "好插件"): {"execute": lambda: "ok"},
        },
    )

    assert await dispatcher.async_dispatch("execute") == "ok"
    plugin_error.assert_called_once()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("keep_access", [False, True])
@pytest.mark.parametrize(("method", "kwargs"), [
    ("search_music", {"name": "fixture"}),
    ("music_discover", {}),
    ("search_torrents", {"mtype": "音乐", "site": {}}),
    ("search_torrents", {"site": {"media_type": "music"}}),
    ("async_search_torrents", {"site": {"category": {"music": [1]}}}),
    ("refresh_torrents", {"site": {"media_type": "music"}}),
    ("async_refresh_torrents", {"site": {"category": {"music": [1]}}}),
    ("recognize_media", {"media_source": "musicbrainz"}),
])
@pytest.mark.asyncio
async def test_music_switch_prevents_host_and_plugin_dispatch(monkeypatch, asynchronous, method, kwargs, keep_access):
    """
    音乐关闭后即使保留站点访问也不分发音乐业务，重新开启后恢复原分发。
    """
    from app.runtime.config import settings

    dispatcher, _, _, _ = _dispatcher()
    plugins = Mock()
    modules = Mock()
    monkeypatch.setattr(dispatcher, "execute_plugin_modules", plugins)
    monkeypatch.setattr(dispatcher, "execute_system_modules", modules)
    monkeypatch.setattr(dispatcher, "async_execute_plugin_modules", AsyncMock())
    monkeypatch.setattr(dispatcher, "async_execute_system_modules", AsyncMock())
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", keep_access)
    result = await dispatcher.async_dispatch(method, **kwargs) if asynchronous else dispatcher.dispatch(method, **kwargs)
    assert result is None
    plugins.assert_not_called()
    modules.assert_not_called()
    dispatcher.async_execute_plugin_modules.assert_not_awaited()
    dispatcher.async_execute_system_modules.assert_not_awaited()
    monkeypatch.setattr(settings, "MUSIC_ENABLE", True)
    plugins.return_value = None
    modules.return_value = "resumed"
    dispatcher.async_execute_plugin_modules.return_value = None
    dispatcher.async_execute_system_modules.return_value = "resumed"
    result = await dispatcher.async_dispatch(method, **kwargs) if asynchronous else dispatcher.dispatch(method, **kwargs)
    assert result == "resumed"


@pytest.mark.parametrize("entry", [
    "execute_plugin_modules", "async_execute_plugin_modules",
    "execute_system_modules", "async_execute_system_modules",
    "execute_frozen_plugin_providers",
])
@pytest.mark.parametrize(("method", "kwargs"), [
    ("search_music", {}),
    ("search_torrents", {"site": {"media_type": "music"}}),
    ("async_refresh_torrents", {"site": {"category": {"music": [1]}}}),
])
@pytest.mark.asyncio
async def test_disabled_music_direct_provider_entries_preserve_previous_result(monkeypatch, entry, method, kwargs):
    """
    插件直接调用或冻结任务重放也须遵守即时开关，保留既有聚合结果且不读取提供方目录。
    """
    monkeypatch.setattr("app.runtime.config.settings.MUSIC_ENABLE", False)
    monkeypatch.setattr("app.runtime.config.settings.MUSIC_SITE_ACCESS_ENABLE", True)
    dispatcher, _, _, _ = _dispatcher()
    forbidden = Mock(side_effect=AssertionError("关闭音乐后不得解析提供方"))
    monkeypatch.setattr(dispatcher._module_catalog, "get_running_modules", forbidden)
    monkeypatch.setattr(dispatcher._plugin_catalog, "get_plugin_modules", forbidden)
    previous = ["existing"]
    if entry == "execute_frozen_plugin_providers":
        result = dispatcher.execute_frozen_plugin_providers(
            method, (FrozenPluginProviderRef("fixture", "音乐插件", method),),
            initial_result=previous, before_invoke=forbidden, **kwargs,
        )
    else:
        result = getattr(dispatcher, entry)(method, previous, **kwargs)
    if inspect.isawaitable(result):
        result = await result

    assert result is previous
    forbidden.assert_not_called()
