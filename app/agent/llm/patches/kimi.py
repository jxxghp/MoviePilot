"""
Kimi K2 思考开关及 Kimi Coding K3.2 Flash 请求约束。
"""

from typing import Any, Optional

from app.agent.llm.patches.common import normalize_model_name

# Kimi 目录中的模型输出能力可达整个上下文窗口，单次请求仍使用较小的输出预算。
_KIMI_K32_MAX_TOKENS = 16_384
_KIMI_K32_EFFORT = {
    "off": "low",
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "max",
    "max": "max",
}


_KIMI_K2_THINKING_PREFIXES = ("kimi-k2.5", "kimi-k2.6", "kimi-k2-thinking")


def thinking_options(
        model_name: str, thinking_level: Optional[str]
) -> dict[str, Any] | None:
    """
    Kimi K2 系列仅支持思考开关。返回 None 表示当前模型不适用。
    """
    if not model_name.startswith(_KIMI_K2_THINKING_PREFIXES):
        return None
    if model_name.startswith("kimi-k2-thinking"):
        return {}
    if thinking_level == "off":
        return {"extra_body": {"thinking": {"type": "disabled"}}}
    return {}


def messages_options(
        runtime: dict[str, Any], thinking_level: str | None, catalog_max_tokens: int | None
) -> dict[str, Any]:
    """
    为官方 Kimi Coding K3.2 Flash 设置安全输出预算和必开的思考参数。

    自动沿用服务端默认级别，自定义网关不继承此处的预算及思考参数。
    """
    if not (
        runtime.get("provider_id") == "moonshot"
        and normalize_model_name(runtime.get("model_id")) == "k3.2-flash"
        and str(runtime.get("base_url") or "").rstrip("/") == "https://api.kimi.com/coding"
    ):
        return {}
    options: dict[str, Any] = {
        "max_tokens": min(catalog_max_tokens or _KIMI_K32_MAX_TOKENS, _KIMI_K32_MAX_TOKENS),
    }
    if effort := _KIMI_K32_EFFORT.get(thinking_level or ""):
        options["effort"] = effort
    return options
