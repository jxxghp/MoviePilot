"""
把宿主模块装配为能力运行时资源，按配置选择并管理模块实例。
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from app.runtime.capabilities.model import (
    ActivationPolicy,
    AdapterExecutionMode,
    CapabilitySpec,
    SelectorSchema,
)
from app.runtime.capabilities.registry import CapabilityRegistry
from app.runtime.extensions.service import ServiceConfigHelper
from app.runtime.settings import get_runtime_setting, has_runtime_setting
from app.schemas.channel import CHANNEL_EXTENSION_API_VERSION
from app.schemas.types import (
    DownloaderType,
    MediaRecognizeType,
    MediaServerType,
    ModuleType,
    NotificationChannel,
    OtherModulesType,
    StorageSchema,
    SystemConfigKey,
)

HOST_MODULE_KIND = "host_module"
MODULE_ENABLE_SETTING = "MODULE_ENABLE"
NON_SWITCHABLE_HOST_MODULE_IDS = frozenset(
    {
        "FileManagerModule",
        "FilterModule",
        "IndexerModule",
        "MusicBrainzModule",
        "PostgreSQLModule",
        "RedisModule",
        "SubtitleModule",
        "TheMovieDbModule",
    }
)
_SETTING_SELECTOR = "setting_truthy"
_SERVICE_SELECTOR = "system_config_item"
_MODULE_ROOT = Path(__file__).resolve().parents[3] / "modules"
_SERVICE_CONFIG_GETTERS: Mapping[str, Callable[[], Iterable[Any]]] = MappingProxyType({
    SystemConfigKey.Downloaders.value: ServiceConfigHelper.get_downloader_configs,
    SystemConfigKey.MediaServers.value: ServiceConfigHelper.get_mediaserver_configs,
    SystemConfigKey.Notifications.value: ServiceConfigHelper.get_notification_configs,
})
_SUBTYPE_NAMES = frozenset(
    item.name
    for enum_type in (
        DownloaderType,
        MediaServerType,
        NotificationChannel,
        StorageSchema,
        OtherModulesType,
        MediaRecognizeType,
    )
    for item in enum_type
)


@dataclass(frozen=True, slots=True)
class HostModuleConfigSnapshot:
    """
    一次 reconcile 使用的不可变配置视图，避免每个能力重复查询配置。

    :param settings: 本轮协调使用的部署配置视图
    :param services: 按服务类型分组的配置化服务快照
    """

    settings: Mapping[str, Any]
    services: Mapping[str, tuple[Any, ...]]


def _validate_setting_selector(config: Mapping[str, Any]) -> None:
    """
    限制 setting selector 只能读取已声明的应用设置。
    """
    key = config["key"]
    if not isinstance(key, str) or not key or not has_runtime_setting(key):
        raise ValueError(f"未知应用设置：{key!r}")


def _validate_service_selector(config: Mapping[str, Any]) -> None:
    """
    限制服务 selector 使用经过 Schema 校验的三个宿主服务配置。
    """
    key = config["key"]
    if key not in _SERVICE_CONFIG_GETTERS:
        raise ValueError(f"不支持的服务配置：{key!r}")
    if config["match_field"] != "type":
        raise ValueError("服务 selector 的 match_field 必须是 type")
    if config["enabled_field"] != "enabled":
        raise ValueError("服务 selector 的 enabled_field 必须是 enabled")
    match_value = config["match_value"]
    if not isinstance(match_value, str) or not match_value:
        raise ValueError("服务 selector 的 match_value 必须是非空字符串")


HOST_MODULE_SELECTOR_SCHEMAS = MappingProxyType({
    _SETTING_SELECTOR: SelectorSchema(
        required_fields=frozenset({"key"}),
        validator=_validate_setting_selector,
    ),
    _SERVICE_SELECTOR: SelectorSchema(
        required_fields=frozenset({
            "key",
            "match_field",
            "match_value",
            "enabled_field",
        }),
        validator=_validate_service_selector,
    ),
})


def _validate_manifest_inventory(registry: CapabilityRegistry) -> None:
    """
    校验一级模块包与 manifest 一一对应，并固定宿主声明合同。
    """
    module_packages = {
        child.name
        for child in _MODULE_ROOT.iterdir()
        if child.is_dir()
        and not child.name.startswith("_")
        and (child / "__init__.py").is_file()
    }
    specs = registry.list_specs()
    manifest_packages = {spec.source.parent.name for spec in specs}
    if module_packages != manifest_packages:
        missing = sorted(module_packages - manifest_packages)
        unknown = sorted(manifest_packages - module_packages)
        raise ValueError(
            f"Host Module manifest inventory 不一致：missing={missing} unknown={unknown}"
        )

    allowed_metadata = {"name", "type", "subtype", "priority"}
    module_type_values = {item.value for item in ModuleType}
    for spec in specs:
        if spec.source.parent.parent != _MODULE_ROOT:
            raise ValueError(f"Host Module manifest 必须位于一级模块包：{spec.source}")
        module_name, symbol_name = spec.entrypoint.split(":", maxsplit=1)
        expected_module = f"app.modules.{spec.source.parent.name}"
        if module_name != expected_module or symbol_name != spec.id:
            raise ValueError(
                f"{spec.source}: entrypoint 必须指向同包且类名等于 capability id"
            )
        if (set(spec.metadata) - {"channel_extension", "channel_interaction", "channel_api_version"}) != allowed_metadata:
            raise ValueError(
                f"{spec.source}: metadata 字段必须是 {sorted(allowed_metadata)}"
            )
        _validate_channel_extension(spec, expected_module)
        if spec.metadata["type"] not in module_type_values:
            raise ValueError(f"{spec.source}: 非法 metadata.type={spec.metadata['type']!r}")
        if spec.metadata["subtype"] not in _SUBTYPE_NAMES and not _extended_notification_subtype(spec):
            raise ValueError(f"{spec.source}: 非法 metadata.subtype={spec.metadata['subtype']!r}")
        priority = spec.metadata["priority"]
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError(f"{spec.source}: metadata.priority 必须是整数")
        if spec.activation is ActivationPolicy.WHEN_CONFIGURED:
            selector = spec.selector
            if selector is None:
                raise ValueError(f"{spec.source}: WHEN_CONFIGURED 必须声明 selector")
            selector_key = str(selector.config["key"])
            if selector_key not in spec.watch:
                raise ValueError(
                    f"{spec.source}: activation.watch 必须包含 selector 配置键"
                )


def channel_extension_api_version(spec: CapabilitySpec) -> int:
    """
    读取既有清单的扩展版本，未声明的旧宿主扩展按第一版解释；拒绝未知版本。

    :param spec: 声明渠道实现的宿主模块清单
    :return: 当前支持的渠道类型契约版本
    :raises ValueError: 版本未知或不是整数
    """
    value = spec.metadata.get("channel_api_version", CHANNEL_EXTENSION_API_VERSION)
    if type(value) is not int or value != CHANNEL_EXTENSION_API_VERSION:
        raise ValueError(f"{spec.source}: 不支持的渠道扩展契约版本")
    return value


def _validate_channel_extension(spec: CapabilitySpec, expected_module: str) -> None:
    """
    同包扩展声明与类型契约一起校验，能力和版本都不赋予入口信任。
    """
    extension = spec.metadata.get("channel_extension")
    if extension is None:
        if "channel_api_version" in spec.metadata:
            raise ValueError(f"{spec.source}: 渠道版本必须随同平台实现声明")
        return
    expected_prefix = f"{expected_module}.channel:"
    if (spec.metadata["type"] != ModuleType.Notification.value
            or not isinstance(extension, str) or not extension.startswith(expected_prefix)
            or not extension.removeprefix(expected_prefix).isidentifier()
            or type(spec.metadata.get("channel_interaction")) is not bool):
        raise ValueError(f"{spec.source}: 渠道扩展必须属于本通知模块的 channel 契约")
    channel_extension_api_version(spec)


def _extended_notification_subtype(spec: CapabilitySpec) -> bool:
    """
    仅有显式平台实现的通知模块可声明独立的扩展传输标识。
    """
    if not spec.metadata.get("channel_extension") or spec.metadata.get("type") != ModuleType.Notification.value:
        return False
    try:
        return NotificationChannel(str(spec.metadata["subtype"])).value.startswith("platform:")
    except ValueError:
        return False


def build_host_module_registry() -> CapabilityRegistry:
    """
    扫描现有物理模块包的声明，构建无需导入实现的宿主模块注册表。
    """
    registry = CapabilityRegistry.discover(
        (_MODULE_ROOT,),
        kinds={HOST_MODULE_KIND},
        selector_schemas=HOST_MODULE_SELECTOR_SCHEMAS,
    )
    _validate_manifest_inventory(registry)
    return registry


def capture_host_module_config(
    specs: tuple[CapabilitySpec, ...],
) -> HostModuleConfigSnapshot:
    """
    对本轮涉及的设置和服务配置各读取一次并冻结容器。
    """
    setting_keys: set[str] = {"MUSIC_ENABLE"}
    service_keys: set[str] = set()
    if any(spec.activation is ActivationPolicy.BOOTSTRAP for spec in specs):
        setting_keys.add(MODULE_ENABLE_SETTING)
    for spec in specs:
        selector = spec.selector
        if selector is None:
            continue
        key = str(selector.config["key"])
        if selector.kind == _SETTING_SELECTOR:
            setting_keys.add(key)
        elif selector.kind == _SERVICE_SELECTOR:
            service_keys.add(key)

    setting_values = {
        key: get_runtime_setting(key)
        for key in sorted(setting_keys)
    }
    service_values: dict[str, tuple[Any, ...]] = {
        key: tuple(_SERVICE_CONFIG_GETTERS[key]())
        for key in sorted(service_keys)
    }
    return HostModuleConfigSnapshot(
        settings=MappingProxyType(setting_values),
        services=MappingProxyType(service_values),
    )


def should_run_host_module(
    spec: CapabilitySpec,
    snapshot: HostModuleConfigSnapshot,
) -> bool:
    """
    依据有限 selector 语法判断能力是否应拥有运行资源。
    """
    if spec.id in {"MusicBrainzModule", "ListenBrainzModule", "TheAudioDbModule",
                   "AmllModule", "LrclibModule", "NavidromeModule"} and snapshot.settings.get("MUSIC_ENABLE", True) is False:
        return False
    if spec.activation is ActivationPolicy.BOOTSTRAP:
        if spec.id in NON_SWITCHABLE_HOST_MODULE_IDS:
            return True
        module_settings = snapshot.settings.get(MODULE_ENABLE_SETTING, {})
        if not isinstance(module_settings, Mapping):
            return True
        return module_settings.get(spec.id, True) is not False
    if spec.activation is ActivationPolicy.ON_FIRST_USE:
        return False
    selector = spec.selector
    if selector is None:
        return False
    if selector.kind == _SETTING_SELECTOR:
        return bool(snapshot.settings[selector.config["key"]])
    if selector.kind == _SERVICE_SELECTOR:
        config = selector.config
        return any(
            getattr(item, config["match_field"]) == config["match_value"]
            and bool(getattr(item, config["enabled_field"]))
            for item in snapshot.services[config["key"]]
        )
    raise ValueError(f"未支持的 Host Module selector：{selector.kind}")


def should_expose_host_module_option(
    spec: CapabilitySpec,
    snapshot: HostModuleConfigSnapshot,
) -> bool:
    """
    判断模块是否应作为前端服务类型选项暴露。

    服务模块在尚未创建任何实例时仍需展示，才能允许用户新增首个实例；
    已存在的服务配置全部关闭时则隐藏该类型，保持关闭模块后的选择器语义。
    """
    if spec.id == "NavidromeModule" and snapshot.settings.get("MUSIC_ENABLE", True) is False:
        return False
    if spec.activation is not ActivationPolicy.WHEN_CONFIGURED:
        return should_run_host_module(spec, snapshot)
    selector = spec.selector
    if selector is None or selector.kind != _SERVICE_SELECTOR:
        return should_run_host_module(spec, snapshot)
    config = selector.config
    matching = [
        item
        for item in snapshot.services[config["key"]]
        if getattr(item, config["match_field"]) == config["match_value"]
    ]
    return not matching or any(
        bool(getattr(item, config["enabled_field"])) for item in matching
    )


class HostModuleAdapter:
    """
    把现有模块类接入 Capability Runtime，保持类路径与对象 identity 不变。
    """

    execution_mode = AdapterExecutionMode.SYNC

    @staticmethod
    def materialize(spec: CapabilitySpec) -> type:
        """
        按 manifest entrypoint 导入并返回原始模块类。
        """
        module_name, symbol_name = spec.entrypoint.split(":", maxsplit=1)
        implementation = getattr(importlib.import_module(module_name), symbol_name)
        if not isinstance(implementation, type):
            raise TypeError(f"{spec.entrypoint} 不是模块类")
        return implementation

    @staticmethod
    def create(
        spec: CapabilitySpec,
        implementation: type,
        generation: int,
        previous: Any = None,
    ) -> Any:
        """
        首次创建实例；配置重载继续使用原实例以保留既有模块语义。
        """
        del spec, generation
        return previous if previous is not None else implementation()

    @staticmethod
    def start(spec: CapabilitySpec, candidate: Any, generation: int) -> None:
        """
        初始化候选实例拥有的连接、线程或客户端资源。
        """
        del spec, generation
        candidate.init_module()

    @staticmethod
    def stop(spec: CapabilitySpec, instance: Any, generation: int) -> None:
        """
        停止实例拥有的资源；Runtime 会先撤销其运行态可见性。
        """
        del generation
        if instance.stop() is False:
            raise RuntimeError(f"Host Module {spec.id} 资源未完成收口")

    @staticmethod
    def cleanup(
        spec: CapabilitySpec,
        candidate: Any,
        generation: int,
        error: BaseException,
    ) -> None:
        """
        启动失败后尽力回收候选实例已创建的部分资源。
        """
        del spec, generation, error
        candidate.stop()
