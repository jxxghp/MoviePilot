"""
Anthropic Messages 和 Bedrock Converse 的原生缓存绑定。
"""

from typing import Any, Callable, cast

from app.agent.llm.patches.common import matches_endpoint_host


def _with_prompt_cache_control(
        model_cls: type,
        cache_control: dict[str, str],
) -> type:
    """
    创建在最终模型绑定阶段保留缓存控制参数的适配类。
    """

    base_bind = cast(Callable[..., Any], getattr(model_cls, "bind"))

    def bind(self: Any, **kwargs: Any) -> Any:
        """
        绑定调用参数，并补入当前 Provider 的默认缓存控制。
        """
        kwargs.setdefault("cache_control", dict(cache_control))
        return base_bind(self, **kwargs)

    model_name = f"PromptCaching{model_cls.__name__}"
    return type(
        model_name,
        (model_cls,),
        {"__doc__": "保留提示词缓存参数的模型适配器。", "bind": bind},
    )


def uses_anthropic_cache(
        *,
        provider: str,
        runtime: dict[str, Any],
        prompt_cache_key: str | None,
) -> bool:
    """
    判断当前运行时是否为可安全启用缓存的 Anthropic 官方端点。
    """
    return (
        bool(str(prompt_cache_key or "").strip())
        and str(provider or "").strip().lower() == "anthropic"
        and str(runtime.get("runtime") or "").strip().lower()
        == "anthropic_compatible"
        and matches_endpoint_host(
            runtime.get("base_url"),
            "api.anthropic.com",
        )
    )


def cached_model(
        model_cls: type, *, provider: str, runtime: dict[str, Any], prompt_cache_key: str | None
) -> type | None:
    """
    为支持缓存的原生客户端选择对应缓存控制参数。
    """
    if runtime.get("runtime") == "bedrock" and str(prompt_cache_key or "").strip() and runtime.get("supports_prompt_cache"):
        return _with_prompt_cache_control(model_cls, {"type": "default"})
    if uses_anthropic_cache(provider=provider, runtime=runtime, prompt_cache_key=prompt_cache_key):
        return _with_prompt_cache_control(model_cls, {"type": "ephemeral"})
    return None
