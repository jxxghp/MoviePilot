"""
统一装载模型兼容补丁，并将请求选项路由到对应的供应商模块。
"""

from typing import Any, Literal

from app.agent.llm.patches import deepseek, google, kimi, openai, prompt_cache
from app.agent.llm.patches.common import normalize_model_name


def install(client: Literal["deepseek", "google", "openai"], model_cls: type) -> None:
    """
    为实际使用的 SDK 安装幂等补丁。导入本模块不会导入任何供应商 SDK。
    """
    if client == "google":
        google.install()
    elif client == "deepseek":
        deepseek.install(model_cls)
    else:
        openai.install(model_cls)


def thinking_options(
        provider: str,
        model: str | None,
        thinking_level: str | None = None,
        model_metadata: Any = None,
) -> dict[str, Any]:
    """
    通过供应商或模型族选择统一思考级别对应的请求参数。
    """
    provider_name = (provider or "").strip().lower()
    model_name = normalize_model_name(model)
    if provider_name == "deepseek":
        return deepseek.thinking_options(thinking_level)
    options = kimi.thinking_options(model_name, thinking_level)
    if options is not None:
        return options
    if not model_name:
        return {}
    if provider_name in {"openai", "chatgpt"}:
        return openai.thinking_options(model_name, thinking_level, model_metadata)
    if provider_name == "google":
        return google.thinking_options(model_name, thinking_level)
    return {}


def messages_options(
        runtime: dict[str, Any], thinking_level: str | None, catalog_max_tokens: int | None,
) -> dict[str, Any]:
    """
    为 Anthropic Messages 兼容客户端合入目录预算和匹配端点的模型限制。
    """
    options = {"max_tokens": catalog_max_tokens} if catalog_max_tokens is not None else {}
    return options | kimi.messages_options(runtime, thinking_level, catalog_max_tokens)


prompt_cache_model = prompt_cache.cached_model
openai_prompt_cache_options = openai.prompt_cache_options
should_force_openai_streaming = openai.should_force_streaming
