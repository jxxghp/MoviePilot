"""
按 MCP API 输入合同规范化请求，使相同调用使用稳定参数身份。
"""

import json
import re
from copy import deepcopy
from typing import Any

from pydantic import TypeAdapter, ValidationError

from app.application.mcpapi import resolve_api_route

_SCALAR_ADAPTERS: dict[
    str, TypeAdapter[bool] | TypeAdapter[int] | TypeAdapter[float] | TypeAdapter[str]
] = {
    "boolean": TypeAdapter(bool),
    "integer": TypeAdapter(int),
    "number": TypeAdapter(float),
    "string": TypeAdapter(str),
}
_MISSING = object()
_CONTRACT_DESCRIPTION_MAX_CHARS = 180


def coerce_string_body(value: Any) -> Any:
    """
    把模型联合类型 schema 下常见的 JSON 字符串请求体还原为原生值。

    部分模型在 body 声明为 anyOf（对象/数组/字面量）时会把整个请求体
    编码成 JSON 字符串；此处仅在解析成功且结果为对象或数组时替换，
    其余输入保持原值，交由 operation 合同继续校验并给出纠错回执。
    """
    if not isinstance(value, str):
        return value
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return value
    if isinstance(parsed, (dict, list, type(None))):
        return parsed
    return value


class ApiArgumentError(ValueError):
    """
    只携带字段位置和合同说明，不回显模型提交的参数值。
    """

    def __init__(self, message: str, *, path: str = "") -> None:
        """
        保留独立字段路径，便于嵌套对象逐层补齐错误位置。
        """
        self.detail = message
        self.path = path
        super().__init__(f"{path}: {message}" if path else message)


def _field_error(field: str, error: ValueError) -> ApiArgumentError:
    """
    拼接由合同声明的字段路径，同时移除 Pydantic 错误中的原始输入。
    """
    if isinstance(error, ApiArgumentError):
        path = f"{field}.{error.path}" if error.path else field
        return ApiArgumentError(error.detail, path=path)
    detail = "API 参数类型不符合输入合同" if isinstance(error, ValidationError) else str(error)
    return ApiArgumentError(detail, path=field)


def _unknown_fields_message(fields: set[str]) -> str:
    """
    仅展示有界参数标识符，避免把误作字段名的 URL 或凭据带回模型。
    """
    names = sorted(name for name in fields if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name))
    suffix = "；其余字段名已省略" if len(names) != len(fields) or len(names) > 8 else ""
    return f"API 参数包含合同未声明的字段：{', '.join(names[:8])}{suffix}"


def _validate_argument_locations(arguments: dict[str, Any], schema: dict[str, Any]) -> None:
    """
    在通用模型丢弃额外字段前拒绝平铺参数，并按精确合同提示合法位置。
    """
    unknown = set(arguments) - {"operation_id", "path_params", "query", "body"}
    if not unknown:
        return
    contract = api_input_contract(str(arguments.get("operation_id") or ""), schema)
    hints = []
    for container in ("path_params", "query", "body"):
        fields = contract.get(container, {}).get("fields", {})
        for name in sorted(unknown.intersection(fields))[:8]:
            hints.append(f"{name} 应移入 {container}.{name}")
    message = _unknown_fields_message(unknown)
    if hints:
        message += "；" + "；".join(hints)
    raise ApiArgumentError(message)


def _resolve_schema(schema: dict[str, Any], definitions: dict[str, Any]) -> dict[str, Any]:
    """
    只展开缓存合同的本地引用，拒绝循环引用和任何远程 schema。
    """
    seen = set()
    while "$ref" in schema:
        reference = schema["$ref"]
        if not isinstance(reference, str) or not reference.startswith("#/$defs/") or reference in seen:
            raise ValueError("API 参数合同引用无效")
        seen.add(reference)
        name = reference.removeprefix("#/$defs/").replace("~1", "/").replace("~0", "~")
        target = definitions.get(name)
        if not isinstance(target, dict):
            raise ValueError("API 参数合同引用缺失")
        schema = {**target, **{key: value for key, value in schema.items() if key != "$ref"}}
    return schema


def _contract_description(value: Any) -> str | None:
    """
    为错误回执保留有界字段说明，避免把原始请求值带回模型。
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split())
    if len(text) <= _CONTRACT_DESCRIPTION_MAX_CHARS:
        return text
    return text[: _CONTRACT_DESCRIPTION_MAX_CHARS - 1].rstrip() + "…"


def _contract_node(
    schema: dict[str, Any],
    definitions: dict[str, Any],
    *,
    depth: int = 0,
) -> dict[str, Any]:
    """
    把单个 JSON Schema 节点压缩成可直接纠错的输入提示。
    """
    try:
        resolved = _resolve_schema(schema, definitions)
    except ValueError:
        return {"type": "unknown"}

    result: dict[str, Any] = {}
    description = _contract_description(resolved.get("description"))
    if description:
        result["description"] = description
    if "const" in resolved:
        result["const"] = resolved["const"]
    if isinstance(resolved.get("enum"), list):
        result["enum"] = deepcopy(resolved["enum"])
    if "default" in resolved:
        result["default"] = deepcopy(resolved["default"])
    if isinstance(resolved.get("type"), str):
        result["type"] = resolved["type"]
    for key in ("minimum", "maximum", "minItems", "maxItems", "minLength", "maxLength", "minProperties"):
        if key in resolved:
            result[key] = resolved[key]

    alternatives = resolved.get("oneOf", resolved.get("anyOf"))
    if isinstance(alternatives, list):
        result["one_of"] = [
            _contract_node(item, definitions, depth=depth + 1)
            for item in alternatives
            if isinstance(item, dict)
        ]

    properties = resolved.get("properties")
    if isinstance(properties, dict):
        required = resolved.get("required")
        if isinstance(required, list) and required:
            result["required"] = [item for item in required if isinstance(item, str)]
        if depth < 4:
            result["fields"] = {
                name: _contract_node(value, definitions, depth=depth + 1)
                for name, value in properties.items()
                if isinstance(name, str) and isinstance(value, dict)
            }
        else:
            result["fields"] = sorted(name for name in properties if isinstance(name, str))
        if resolved.get("additionalProperties") is False:
            result["additional_properties"] = False
    elif isinstance(resolved.get("items"), dict) and depth < 4:
        result["items"] = _contract_node(resolved["items"], definitions, depth=depth + 1)
    return result


def api_input_contract(operation_id: str, schema: dict[str, Any]) -> dict[str, Any]:
    """
    返回一个 operation 的有界输入合同，供调用失败时指导模型纠正参数。
    """
    branch = next(
        (
            item
            for item in schema.get("oneOf", [])
            if isinstance(item, dict)
            and item.get("properties", {}).get("operation_id", {}).get("const") == operation_id
        ),
        None,
    )
    if not isinstance(branch, dict):
        return {"operation_id": operation_id, "available": False}
    properties = branch.get("properties", {})
    contract: dict[str, Any] = {
        "operation_id": operation_id,
        "allowed_arguments": [
            name for name in properties if isinstance(name, str) and name != "operation_id"
        ],
    }
    required = branch.get("required")
    if isinstance(required, list):
        contract["required_arguments"] = [
            name for name in required if isinstance(name, str) and name != "operation_id"
        ]
    definitions = schema.get("$defs", {})
    for name in ("path_params", "query", "body"):
        node = properties.get(name)
        if isinstance(node, dict):
            contract[name] = _contract_node(node, definitions)
    return contract


def _value_type(value: Any) -> str:
    """
    按 JSON 原始类型选择联合分支，布尔值不能误当成整数。
    """
    return {
        type(None): "null", bool: "boolean", int: "integer", float: "number",
        str: "string", dict: "object", list: "array",
    }.get(type(value), "")


def _normalize_union(value: Any, schema: dict[str, Any], definitions: dict[str, Any], depth: int) -> Any:
    """
    优先选择原始类型匹配的联合，歧义时不猜测不同分支的默认值。
    """
    alternatives = [_resolve_schema(item, definitions) for item in schema.get("oneOf", schema.get("anyOf", []))]
    exact = [item for item in alternatives if item.get("type") == _value_type(value)]
    if len(exact) == 1:
        return _normalize_value(value, exact[0], definitions, depth + 1)
    # 空字符串表示模型未提供该值；仅在没有精确类型分支且联合含 null 时归一为 None，
    # 保留 anyOf[string, null] 等以空字符串为合法值的语义。
    if not exact and isinstance(value, str) and not value.strip():
        if any(item.get("type") == "null" for item in alternatives):
            return None
    candidates = []
    for option in exact or alternatives:
        try:
            candidates.append(_normalize_value(value, option, definitions, depth + 1))
        except (TypeError, ValueError):
            continue
    if not candidates:
        raise ValueError("API 参数不符合联合类型合同")
    if all(candidate == candidates[0] for candidate in candidates):
        return candidates[0]
    # 同一输入可合法落入多个不同对象分支时保留原值，避免合并不同业务意图。
    return deepcopy(value)


def _normalize_object(value: dict[str, Any], schema: dict[str, Any], definitions: dict[str, Any], depth: int) -> dict[str, Any]:
    """
    按模型字段补明确默认值；自由字典保留原内容，forbid 额外字段明确拒绝。
    """
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return deepcopy(value)
    extra = schema.get("additionalProperties")
    unknown = set(value) - set(properties)
    if unknown and extra is False:
        raise ApiArgumentError(_unknown_fields_message(unknown))
    normalized = {key: deepcopy(value[key]) for key in unknown} if extra is True or isinstance(extra, dict) else {}
    required = schema.get("required", [])
    for key, declaration in properties.items():
        field_schema = _resolve_schema(declaration, definitions)
        current = value.get(key, field_schema.get("default", _MISSING))
        if current is _MISSING:
            if key in required:
                raise ApiArgumentError("API 参数缺少必需字段", path=key)
            continue
        try:
            normalized[key] = _normalize_value(current, field_schema, definitions, depth + 1)
        except ValueError as error:
            raise _field_error(key, error) from error
    return normalized


def _normalize_value(value: Any, declaration: dict[str, Any], definitions: dict[str, Any], depth: int = 0) -> Any:
    """
    递归规范有限深度的 JSON 值，类型转换与实际请求共用同一份参数。
    """
    if depth > 32:
        raise ValueError("API 参数嵌套过深")
    schema = _resolve_schema(declaration, definitions)
    if "anyOf" in schema or "oneOf" in schema:
        return _normalize_union(value, schema, definitions, depth)
    kind = schema.get("type")
    # JSON 布尔值不是数字；尤其不能把路径中的 true 改成 ID 1 后执行写入。
    if kind in {"integer", "number"} and isinstance(value, bool):
        raise ValueError("API 数值参数不能使用布尔值")
    if kind == "object":
        if not isinstance(value, dict):
            raise ValueError("API 参数必须是对象")
        normalized = _normalize_object(value, schema, definitions, depth)
        # 约束最终写入对象，避免空配置绕过公开的 minProperties 合同。
        minimum = schema.get("minProperties")
        if isinstance(minimum, int) and len(normalized) < minimum:
            raise ValueError(f"API 对象至少需要 {minimum} 个字段")
        return normalized
    if kind == "array":
        if not isinstance(value, list):
            raise ValueError("API 参数必须是数组")
        return [_normalize_value(item, schema.get("items", {}), definitions, depth + 1) for item in value]
    if kind == "null" and value is not None:
        raise ValueError("API 参数必须为空值")
    adapter = _SCALAR_ADAPTERS.get(kind) if isinstance(kind, str) else None
    if adapter is not None:
        value = adapter.validate_python(value)
    if "const" in schema and value != schema["const"]:
        raise ValueError("API 参数常量不匹配")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("API 参数枚举值无效")
    return deepcopy(value)


def canonical_api_arguments(arguments: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """
    先采用执行器真实 GET 参数投影，再按唯一 operation 合同规范请求。
    """
    operation_id = arguments.get("operation_id")
    branch = next((item for item in schema.get("oneOf", [])
                   if item.get("properties", {}).get("operation_id", {}).get("const") == operation_id), None)
    route = resolve_api_route(str(operation_id or ""))
    if branch is None or route is None:
        raise ValueError("API 操作没有规范参数合同")
    _validate_argument_locations(arguments, schema)
    values = deepcopy(arguments)
    # 模型可能把联合类型的 body 编码为 JSON 字符串；先还原再按合同规范。
    if "body" in values:
        values["body"] = coerce_string_body(values["body"])
    if route.method == "GET" and isinstance(values.get("body"), dict):
        values["query"] = {**(values.get("query") or {}), **values.pop("body")}
    properties = branch.get("properties", {})
    # 网关公共 schema 的空容器只代表没有参数，不应被 operation 分支当作额外字段。
    for field in ("path_params", "query", "body"):
        if field not in properties and values.get(field) in (None, {}):
            values.pop(field, None)
        elif field in {"path_params", "query"} and field in properties:
            values.setdefault(field, {})
    try:
        normalized = _normalize_object(values, branch, schema.get("$defs", {}), 0)
    except ValidationError as error:
        raise ValueError("API 参数类型不符合输入合同") from error
    # ToolNode 会按网关公共 schema 注入这些缺省字段，指纹与 handler 实参保持相同。
    for key, default in (("path_params", {}), ("query", {}), ("body", None)):
        normalized.setdefault(key, default)
    return normalized
