"""
插件通知模板的变量规则：把插件原始内容整理为 ``notice``，并约束插件自带的顶层变量。
"""

from collections.abc import Mapping
from dataclasses import asdict
from math import isfinite
from typing import Any

from app.application.messaging.template.context import MAX_CONTEXT_DEPTH
from app.application.messaging.template.sandbox import is_template_variable
from app.schemas.message import Message

# 插件变量不能覆盖宿主构建的通知、媒体对象和构建开关。
RESERVED_PLUGIN_VARIABLES = frozenset({
    "notice", "message", "meta", "mediainfo", "torrentinfo", "transferinfo", "file_extension",
    "episodes_info", "include_raw_objects", "aggregate_music_album", "instance_name",
})


def plugin_notice_variables(message: Message) -> dict[str, Any]:
    """
    把插件通知的原始内容整理为模板变量 ``notice``，缺失的文字统一为空串。

    :param message: 插件通过 SDK 发送、尚未生成文字的通知
    :return: 插件身份、通知类型、原始文字及结构化内容的标题、字段、链接、段落和页脚
    """
    ref = message.plugin_notice
    content = message.rich_content
    return {
        "title": message.title or "",
        "text": message.text or "",
        "content_title": (content.title or "") if content else "",
        "image": message.image or "",
        "link": message.link or "",
        "plugin_id": ref.plugin_id if ref else "",
        "instance_id": ref.instance_id if ref else "",
        "plugin_name": ref.plugin_name if ref else "",
        "type": ref.type if ref else "",
        "fields": [asdict(item) for item in content.fields] if content else [],
        "links": [asdict(item) for item in content.links] if content else [],
        "blocks": [asdict(item) for item in content.blocks] if content else [],
        "footer": (content.footer or "") if content else "",
    }


def validate_plugin_template_vars(values: Mapping[str, Any]) -> dict[str, Any]:
    """
    校验插件模板变量的名称和取值，返回与调用方数据隔离的副本。

    :param values: 插件发送通知或声明样本时提供的顶层变量
    :return: 名称可在模板中直接读取、取值只含 JSON 数据的变量副本
    :raises ValueError: 名称以下划线开头、是保留名或不能作为模板变量，或取值不是 JSON 数据
    """
    result = {}
    for name, value in values.items():
        if (
            not isinstance(name, str) or name.startswith("_") or name in RESERVED_PLUGIN_VARIABLES
            or not is_template_variable(name)
        ):
            raise ValueError(f"插件模板变量名 {name!r} 不可用")
        result[name] = _json_copy(value, name, 0)
    return result


def _json_copy(value: Any, path: str, depth: int) -> Any:
    """
    复制 JSON 标量、列表和字符串键字典，拒绝业务对象和非有限浮点数。

    标量按精确类型判断，与渲染时的上下文投影一致，``Markup`` 等字符串子类在此处即被拒绝。
    """
    if depth > MAX_CONTEXT_DEPTH:
        raise ValueError(f"插件模板变量 {path} 嵌套过深")
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float and isfinite(value):
        return value
    if type(value) in (list, tuple):
        return [_json_copy(item, f"{path}[{index}]", depth + 1) for index, item in enumerate(value)]
    if isinstance(value, Mapping) and all(type(key) is str for key in value):
        return {key: _json_copy(item, f"{path}.{key}", depth + 1) for key, item in value.items()}
    raise ValueError(f"插件模板变量 {path} 只能是 JSON 标量、列表或对象")
