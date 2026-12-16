"""
插件运行时钩子契约。
"""

from dataclasses import dataclass
from typing import Any

from app.foundation.reflection import ObjectUtils


class PluginRuntimeError(Exception):
    """
    插件运行时调用失败的基础异常。
    """


class PluginNotFoundError(PluginRuntimeError):
    """
    目标插件未加载。
    """


class PluginDashboardError(PluginRuntimeError):
    """
    插件仪表板返回值不符合宿主契约。
    """


@dataclass(frozen=True)
class PluginHookContract:
    """
    描述宿主识别一个插件钩子时必须保持的运行语义。

    :param name: 宿主识别的插件钩子方法名称
    :param requires_enabled: 调用前是否要求插件已启用
    :param isolates_errors: 钩子异常是否由宿主隔离，避免影响其他插件
    """

    name: str
    requires_enabled: bool = False
    isolates_errors: bool = True


PLUGIN_HOOK_CONTRACTS = {
    contract.name: contract
    for contract in (
        PluginHookContract("get_command", requires_enabled=True),
        PluginHookContract("get_api"),
        PluginHookContract("get_service", requires_enabled=True),
        PluginHookContract("get_module", requires_enabled=True),
        PluginHookContract("get_media_source", requires_enabled=True),
        PluginHookContract("get_actions", requires_enabled=True),
        PluginHookContract("get_agent_tools", requires_enabled=True),
        PluginHookContract("get_auth_providers", requires_enabled=True),
        PluginHookContract("get_sidebar_nav", requires_enabled=True),
        PluginHookContract("get_agent_pets", requires_enabled=True),
        PluginHookContract("get_dashboard", requires_enabled=True),
        PluginHookContract("get_dashboard_meta", requires_enabled=True),
        PluginHookContract("get_form"),
        PluginHookContract("get_page"),
        PluginHookContract("get_render_mode", isolates_errors=False),
        PluginHookContract("get_notification_types"),
    )
}


def supports_plugin_hook(plugin: Any, name: str) -> bool:
    """
    按旧插件的方法判定规则检查实例是否实现指定钩子。
    """
    method = getattr(plugin, name, None)
    return bool(method and ObjectUtils.check_method(method))
