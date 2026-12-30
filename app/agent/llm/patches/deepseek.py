"""
DeepSeek 原生客户端的思考级别和历史消息适配。
"""

from typing import Any

from app.agent.llm.patches import reasoning
from app.runtime.log import logger


def _deepseek_thinking_toggle(extra_body: Any) -> bool | None:
    """
    解析 DeepSeek extra_body 中显式传入的 thinking 开关。
    """
    if not isinstance(extra_body, dict):
        return None

    thinking = extra_body.get("thinking")
    if not isinstance(thinking, dict):
        return None

    thinking_type = str(thinking.get("type") or "").strip().lower()
    if thinking_type == "enabled":
        return True
    if thinking_type == "disabled":
        return False
    return None


def is_thinking_enabled(model_name: str | None, extra_body: Any) -> bool:
    """
    判断本次 DeepSeek 调用是否处于 thinking mode。
    """
    explicit_toggle = _deepseek_thinking_toggle(extra_body)
    if explicit_toggle is not None:
        return explicit_toggle

    normalized_model_name = str(model_name or "").strip().lower()
    if normalized_model_name == "deepseek-reasoner":
        return True
    if normalized_model_name.startswith("deepseek-v4-"):
        # DeepSeek V4 默认启用 thinking mode，除非显式关闭。
        return True
    return False


def _normalize_reasoning_effort(
        thinking_level: str | None = None
) -> str | None:
    """
    DeepSeek 文档当前建议使用 high/max；兼容常见 effort 别名。
    """
    if not thinking_level or thinking_level in {"off", "auto"}:
        return None

    if thinking_level in {"minimal", "low", "medium", "high"}:
        return "high"
    if thinking_level in {"max", "xhigh"}:
        return "max"

    logger.warning(f"忽略不支持的 DeepSeek reasoning_effort 配置: {thinking_level}")
    return None


def thinking_options(thinking_level: str | None) -> dict[str, Any]:
    """
    将统一思考级别转换为 DeepSeek 原生请求字段。
    """
    if thinking_level == "off":
        return {"extra_body": {"thinking": {"type": "disabled"}}}
    if thinking_level == "auto":
        return {}

    kwargs: dict[str, Any] = {"extra_body": {"thinking": {"type": "enabled"}}}
    deepseek_effort = _normalize_reasoning_effort(thinking_level)
    if deepseek_effort:
        kwargs["reasoning_effort"] = deepseek_effort
    return kwargs


def install(model_cls: type) -> None:
    """
    让 DeepSeek 原生客户端在启用思考时重放历史推理内容。
    """
    reasoning.patch_request(
        model_cls,
        patch_marker="_moviepilot_reasoning_content_patched",
        thinking_filter=is_thinking_enabled,
        normalize_deepseek_messages=True,
        inject_missing_as_empty=True,
    )
