"""
年度报告 API 的应用服务依赖装配。
"""

import ast
from pathlib import Path
from typing import cast

from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.context import get_async_session, get_host_runtime
from app.application.annual_report.contracts import AsyncAnnualReportRepository
from app.application.annual_report.service import AnnualReportService
from app.application.plugin.runtime import get_existing_plugin_manager
from app.startup.composition.context import HostRuntime

_PLUGINS_ROOT = Path(__file__).resolve().parents[2] / "plugins"


def _extract_class_plugin_name(class_node: ast.ClassDef) -> str | None:
    """
    从插件类 AST 定义体中静态提取字符串字面量 ``plugin_name``。

    :param class_node: 插件类的抽象语法树节点
    :return: 非空展示名，未声明字面量时返回 None
    """
    for stmt in class_node.body:
        value_node: ast.expr | None = None
        if isinstance(stmt, ast.Assign):
            if any(isinstance(target, ast.Name) and target.id == "plugin_name" for target in stmt.targets):
                value_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "plugin_name":
                value_node = stmt.value
        if isinstance(value_node, ast.Constant) and isinstance(value_node.value, str):
            text = value_node.value.strip()
            if text:
                return text
    return None


def _read_local_plugin_name(plugin_id: str, *, plugins_root: Path | None = None) -> str | None:
    """
    从本地插件源码包 ``__init__.py`` 静态解析 ``plugin_name``，不触发插件导入或网络请求。

    :param plugin_id: 插件源标识
    :param plugins_root: 可选本地插件源码根目录，未指定时使用模块级默认目录
    :return: 静态解析到的中文展示名，文件不存在或无法解析时返回 None
    """
    if not plugin_id or not plugin_id.isidentifier():
        return None
    root = plugins_root if plugins_root is not None else _PLUGINS_ROOT
    init_file = root / plugin_id.lower() / "__init__.py"
    if not init_file.is_file():
        return None
    try:
        tree = ast.parse(init_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return None
    fallback_name: str | None = None
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        parsed_name = _extract_class_plugin_name(node)
        if not parsed_name:
            continue
        if node.name == plugin_id:
            return parsed_name
        if fallback_name is None and any(
            isinstance(base, ast.Name) and base.id == "_PluginBase" for base in node.bases
        ):
            fallback_name = parsed_name
    return fallback_name


def _resolve_plugin_name(plugin_id: str) -> str | None:
    """
    依次从运行实例、已加载插件类与本地插件源码静态元数据解析插件展示名称。

    :param plugin_id: 插件实例标识或源插件标识
    :return: 插件中文展示名，无法获取时返回 None
    """
    manager = get_existing_plugin_manager()
    if manager is not None:
        raw_name = manager.get_plugin_attr(plugin_id, "plugin_name")
        if isinstance(raw_name, str) and raw_name.strip():
            return raw_name.strip()
        plugin_class = manager.plugins.get(plugin_id)
        if plugin_class is not None:
            class_name = getattr(plugin_class, "plugin_name", None)
            if isinstance(class_name, str) and class_name.strip():
                return class_name.strip()
    return _read_local_plugin_name(plugin_id)


def _resolve_plugin_state(plugin_id: str) -> bool | None:
    """
    从已就绪的插件运行时读取插件业务启用状态；未物化或未实例化时返回 None。

    :param plugin_id: 插件实例标识或源插件标识
    :return: 插件是否处于业务启用态；无法在运行期判定时返回 None
    """
    manager = get_existing_plugin_manager()
    if manager is None:
        return None
    if plugin_id not in manager.running_plugins:
        return None
    try:
        return bool(manager.get_plugin_state(plugin_id))
    except Exception:  # noqa: BLE001
        return False


def get_annual_report_service(
    db: AsyncSession = Depends(get_async_session),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> AnnualReportService:
    """
    为当前请求组装年度报告只读聚合服务。

    :param db: 当前请求持有的异步数据库会话
    :param runtime: 启动阶段装配的宿主运行时
    :return: 年度报告应用服务实例
    """
    factory = runtime.history.annual_report_repository
    if factory is None:
        raise HTTPException(status_code=503, detail="年度报告服务尚未初始化")
    return AnnualReportService(
        repository=cast(
            AsyncAnnualReportRepository,
            factory(db),
        ),
        plugin_name_resolver=_resolve_plugin_name,
        plugin_state_resolver=_resolve_plugin_state,
    )
