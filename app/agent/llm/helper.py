"""
LLM模型相关辅助功能
"""

import asyncio
import inspect
import time
from typing import TYPE_CHECKING, Any, List, Optional, cast

from app.agent.llm.gateway import LLMProviderRuntimePort, resolve_llm_provider_runtime
from app.agent.llm.patches import loader as model_patches
from app.agent.llm.patches.common import matches_endpoint_host, positive_token_limit
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.runtime.thread import ThreadHelper

if TYPE_CHECKING:
    import httpx

    from app.agent.llm.tools import ServerToolResolution


_TEMPERATURE_UNSET = object()
# SDK 的请求级 None 会关闭 HTTP 客户端默认超时；非 Agent 的同步调用也必须有网络等待上限。
_LLM_REQUEST_TIMEOUT = 180.0


class LLMTestError(RuntimeError):
    """
    LLM 测试调用异常，附带请求耗时。
    """

    def __init__(self, message: str, duration_ms: int | None = None) -> None:
        """
        保存测试错误与本次请求耗时。
        """
        super().__init__(message)
        self.duration_ms = duration_ms


class LLMTestTimeout(TimeoutError):
    """
    LLM 测试调用超时，附带请求耗时。
    """

    def __init__(self, message: str, duration_ms: int | None = None) -> None:
        """
        保存超时错误与本次请求耗时。
        """
        super().__init__(message)
        self.duration_ms = duration_ms


def _get_httpx_proxy_key() -> str:
    """
    获取当前 httpx 版本支持的代理参数名。
    httpx < 0.28 使用 "proxies"（复数），>= 0.28 使用 "proxy"（单数）。
    google-genai SDK 会静默过滤掉不在 httpx.Client.__init__ 签名中的参数，
    因此必须使用与当前 httpx 版本匹配的参数名。
    """
    try:
        import httpx

        params = inspect.signature(httpx.Client.__init__).parameters
        if "proxy" in params:
            return "proxy"
        return "proxies"
    except Exception as e:
        logger.warning(f"检测 httpx 代理参数失败，默认使用 'proxies'：{e}")
        return "proxies"


def _resolve_llm_proxy(use_proxy: bool | None = None) -> str | None:
    """
    解析本次 LLM 调用应使用的系统代理地址。
    """
    should_use_proxy = get_runtime_setting('LLM_USE_PROXY') if use_proxy is None else use_proxy
    return get_runtime_setting('PROXY_HOST') if should_use_proxy and get_runtime_setting('PROXY_HOST') else None


def _build_httpx_proxy_kwargs(proxy_url: str | None) -> dict[str, str]:
    """
    构造兼容当前 httpx 版本的代理参数。
    """
    if not proxy_url:
        return {}
    return {_get_httpx_proxy_key(): proxy_url}


def _build_google_client_args(proxy_url: str | None) -> dict[str, Any]:
    """
    构造 Google SDK 透传给 httpx 的客户端参数。
    """
    return {
        "trust_env": False,
        **_build_httpx_proxy_kwargs(proxy_url),
    }


def _build_httpx_client(
        proxy_url: str | None,
        *,
        async_client: bool = False,
        timeout: float = _LLM_REQUEST_TIMEOUT,
) -> "httpx.Client | httpx.AsyncClient":
    """
    构造显式代理策略的 httpx 客户端。

    当关闭 LLM 代理时也返回 trust_env=False 的客户端，避免 httpx 自动读取
    进程环境变量中的代理配置。连接、读取、写入和连接池等待均保留有限超时。

    :param proxy_url: 显式代理地址；为空时直连
    :param async_client: 是否创建异步客户端
    :param timeout: 各类网络等待的超时秒数，SDK 请求层需同时保留此限制
    :return: 由模型持有并在不再使用时关闭的独占客户端
    """
    import httpx

    client_cls = httpx.AsyncClient if async_client else httpx.Client
    kwargs: dict[str, Any] = {
        "trust_env": False,
        "timeout": timeout,
        **_build_httpx_proxy_kwargs(proxy_url),
    }
    return client_cls(**kwargs)


class LLMHelper:
    """
    LLM模型相关辅助功能
    """

    _DEFAULT_MAX_INPUT_TOKENS = 256_000

    @staticmethod
    def _source_input_limit(source: dict[str, Any]) -> int | None:
        """
        合并同一事实源的 input/context 上限，采用更严格的约束。
        """
        candidates = [
            positive_token_limit(source.get("input_tokens")),
            positive_token_limit(source.get("context_tokens")),
        ]
        valid = [candidate for candidate in candidates if candidate is not None]
        return min(valid) if valid else None

    @staticmethod
    def _catalog_output_limit(runtime: dict[str, Any]) -> int | None:
        """
        只采用与请求端点匹配的目录输出上限，避免把其他网关的模型能力当成当前事实。

        :param runtime: 已解析的模型运行时及目录数据
        :return: 目录输出上限（token），没有可信值时为 None
        """
        if runtime.get("model_profile_endpoint_matched") is not True:
            return None
        record = runtime.get("model_record") or {}
        limit = (runtime.get("model_metadata") or {}).get("limit") or {}
        return positive_token_limit(record.get("output_tokens")) or positive_token_limit(limit.get("output"))

    @classmethod
    def _normalize_model_profile(
            cls,
            model_profile: Any,
            runtime: dict[str, Any],
    ) -> dict[str, Any]:
        """
        合并窗口事实，未匹配端点仅在无有效配置时使用 256K 回退。
        """
        profile = dict(model_profile) if isinstance(model_profile, dict) else {}
        model_record = runtime.get("model_record") or {}
        model_metadata = runtime.get("model_metadata") or {}
        metadata_limit = model_metadata.get("limit") or {}
        metadata_source = {
            "input_tokens": metadata_limit.get("input"),
            "context_tokens": metadata_limit.get("context"),
        }

        record_input = cls._source_input_limit(model_record)
        metadata_input = cls._source_input_limit(metadata_source)
        profile_input = positive_token_limit(profile.get("max_input_tokens"))
        configured_k = positive_token_limit(get_runtime_setting('LLM_MAX_CONTEXT_TOKENS'))
        configured_input = configured_k * 1000 if configured_k else None

        endpoint_matched = runtime.get("model_profile_endpoint_matched") is True

        if endpoint_matched:
            max_input_tokens = next(
                (
                    candidate
                    for candidate in (
                        record_input,
                        metadata_input,
                        profile_input,
                        configured_input,
                    )
                    if candidate is not None
                ),
                cls._DEFAULT_MAX_INPUT_TOKENS,
            )
        else:
            constraints = [
                candidate
                for candidate in (
                    record_input,
                    metadata_input,
                    profile_input,
                    configured_input,
                )
                if candidate is not None
            ]
            if configured_input is None:
                constraints.append(cls._DEFAULT_MAX_INPUT_TOKENS)
            max_input_tokens = min(constraints)
        profile["max_input_tokens"] = max_input_tokens

        profile_output = positive_token_limit(profile.get("max_output_tokens"))
        max_output_tokens = cls._catalog_output_limit(runtime) or profile_output
        if max_output_tokens is not None:
            profile["max_output_tokens"] = max_output_tokens
        else:
            profile.pop("max_output_tokens", None)
        return profile

    _SUPPORTED_THINKING_LEVELS = frozenset(
        {"off", "auto", "minimal", "low", "medium", "high", "max", "xhigh"}
    )

    @staticmethod
    def _metadata_supports_image_input(metadata: Any) -> Optional[bool]:
        """
        从模型元数据中读取图片输入能力，未知时返回 None。
        """
        if not isinstance(metadata, dict):
            return None

        modalities = metadata.get("modalities") or {}
        input_modalities = modalities.get("input")
        if isinstance(input_modalities, str):
            input_modalities = [input_modalities]
        if isinstance(input_modalities, list):
            normalized_modalities = {
                str(item or "").strip().lower() for item in input_modalities
            }
            return "image" in normalized_modalities
        return None

    @classmethod
    def _resolve_catalog_image_input_support(
            cls,
            provider: Optional[str] = None,
            model: Optional[str] = None,
            base_url: Optional[str] = None,
            base_url_preset: Optional[str] = None,
    ) -> Optional[bool]:
        """
        复用 provider 目录缓存解析当前模型是否支持图片输入。
        """
        provider_name = str(provider if provider is not None else get_runtime_setting('LLM_PROVIDER')).strip()
        model_name = str(model if model is not None else get_runtime_setting('LLM_MODEL')).strip()
        if not provider_name or not model_name:
            return None

        try:
            metadata = resolve_llm_provider_runtime().resolve_cached_model_metadata(
                provider_id=provider_name,
                model_id=model_name,
                base_url=base_url if base_url is not None else get_runtime_setting('LLM_BASE_URL'),
                base_url_preset_id=(
                    base_url_preset
                    if base_url_preset is not None
                    else get_runtime_setting('LLM_BASE_URL_PRESET')
                ),
            )
        except Exception as err:
            logger.debug(f"解析模型图片能力失败: {err}")
            return None

        return cls._metadata_supports_image_input(metadata)

    @classmethod
    def supports_image_input(
            cls,
            provider: Optional[str] = None,
            model: Optional[str] = None,
            base_url: Optional[str] = None,
            base_url_preset: Optional[str] = None,
    ) -> bool:
        """
        判断当前模型是否启用了图片输入能力。

        用户开关为总开关；当内置模型目录明确标注当前模型不支持 image 输入时，
        即使总开关开启也降级为纯文本，避免文本模型收到 `image_url` 内容块后
        被兼容端点以 400 拒绝。无参调用保持旧版“只读总开关”语义，
        未知自定义模型也保持原有开关语义。
        """
        if not get_runtime_setting('LLM_SUPPORT_IMAGE_INPUT'):
            return False
        if provider is None and model is None:
            return True

        image_support = cls._resolve_catalog_image_input_support(
            provider=provider,
            model=model,
            base_url=base_url,
            base_url_preset=base_url_preset,
        )
        if image_support is not None:
            return image_support
        return True

    @classmethod
    def supports_model_image_input(cls, model: Any) -> bool:
        """
        按实际模型优先读取缓存目录能力，未知时回退到依赖包 profile。

        依赖包静态档案可能滞后于提供商能力；目录中的明确声明与用户附件
        使用相同判定。每次请求重新读取总开关，不查询其他全局默认模型。
        """
        if not get_runtime_setting('LLM_SUPPORT_IMAGE_INPUT'):
            return False
        profile = getattr(model, "profile", None)
        profile = profile if isinstance(profile, dict) else {}
        provider = getattr(model, "_moviepilot_llm_provider_id", None) or profile.get("moviepilot_provider_id")
        model_name = next((value for name in ("model_name", "model", "model_id")
                           if isinstance(value := getattr(model, name, None), str) and value), None)
        if provider and model_name:
            base_url = getattr(model, "_moviepilot_llm_base_url", None) or profile.get("moviepilot_base_url") or ""
            supported = cls._resolve_catalog_image_input_support(
                provider=str(provider), model=model_name, base_url=str(base_url), base_url_preset="",
            )
            if supported is not None:
                return supported
        supported = profile.get("image_inputs")
        return supported if isinstance(supported, bool) else True

    @staticmethod
    def is_unsupported_image_url_format_error(error: BaseException) -> bool:
        """
        识别服务方对图片 URL 格式的明确拒绝，保留与模型不具备视觉能力的区别。

        :param error: 模型 SDK 返回的异常
        :return: 400 或 422 图片 URL 格式错误，或未携带状态码的同义错误
        """
        status = getattr(error, "status_code", None)
        if isinstance(status, int) and status not in {400, 422}:
            return False
        return any(
            "unsupported image_url format" in str(value).lower()
            for value in (error, getattr(error, "message", None), getattr(error, "body", None))
        )

    @staticmethod
    def is_unsupported_image_input_error(error: BaseException) -> bool:
        """
        仅识别图片能力拒绝，不把认证、限流或普通请求故障降级为图片问题。
        """
        status = getattr(error, "status_code", None)
        if isinstance(status, int) and status not in {400, 404, 422}:
            return False
        parts = [str(error)]
        for name in ("message", "code", "body"):
            value = getattr(error, name, None)
            if value is not None:
                parts.append(str(value))
        detail = " ".join(parts).lower()
        if "no endpoints found that support image input" in detail:
            return True
        if "not a vlm" in detail or "text-only prompts" in detail:
            return True
        if "unknown variant" in detail and "image_url" in detail:
            return True
        return ("image input" in detail or "images" in detail) and any(
            marker in detail for marker in ("does not support", "do not support", "not support", "unsupported", "no endpoint")
        )

    @staticmethod
    def _build_openai_default_headers(
            default_headers: dict[str, str] | None = None,
            user_agent: str | None = None,
    ) -> dict[str, str] | None:
        """
        合并 OpenAI 兼容接口默认请求头。

        :param default_headers: provider 运行时已解析的默认请求头
        :param user_agent: 用户配置的 User-Agent，非空时写入标准请求头
        :return: 可传给 OpenAI SDK 的请求头字典
        """
        headers = dict(default_headers or {})
        normalized_user_agent = str(user_agent or "").strip()
        if normalized_user_agent:
            for key in list(headers.keys()):
                if key.lower() == "user-agent":
                    headers.pop(key)
            headers["User-Agent"] = normalized_user_agent
        return headers or None

    @classmethod
    def _should_use_openai_responses_api(
            cls,
            provider: str,
            runtime: dict[str, Any],
            api_protocol: str | None = None,
    ) -> bool | None:
        """
        判断本次 OpenAI 兼容调用是否应使用 Responses API。

        优先级：
        1. 运行时显式要求（ChatGPT Plus/Pro OAuth、Codex 等端点契约），始终保留；
        2. 用户通过 ``LLM_API_PROTOCOL`` 显式指定 ``responses`` / ``chat_completions``；
        3. 官方 ChatGPT API Key 优先 Responses；目录仅声明 Chat Completions 时使用该协议。

        :param api_protocol: 显式传入的 API 协议，未传入时读取 ``LLM_API_PROTOCOL``
        :return: True/False 强制指定协议；None 表示交由 LangChain 默认行为
        """
        runtime_use_responses_api = runtime.get("use_responses_api")
        if runtime_use_responses_api is not None:
            return bool(runtime_use_responses_api)

        protocol = cls._normalize_api_protocol(api_protocol)
        if protocol == "responses":
            return True
        if protocol == "chat_completions":
            return False

        provider_name = (provider or "").strip().lower()
        if provider_name != "chatgpt":
            return None

        base_url = str(runtime.get("base_url") or "").strip().lower()
        if not matches_endpoint_host(base_url, "api.openai.com"):
            return None

        metadata = runtime.get("model_metadata") or {}
        endpoints = metadata.get("supported_endpoints")
        if isinstance(endpoints, list) and "/v1/chat/completions" in endpoints and "/v1/responses" not in endpoints:
            return False
        return True

    @staticmethod
    def _normalize_api_protocol(api_protocol: str | None) -> str:
        """
        规范化 API 协议配置，未知值统一回退为 ``auto`` 以保持兼容。
        """
        normalized = str(api_protocol or get_runtime_setting('LLM_API_PROTOCOL') or "").strip().lower()
        if normalized in {"auto", "chat_completions", "responses"}:
            return normalized
        if normalized:
            logger.warning(f"忽略不支持的 LLM_API_PROTOCOL 配置: {api_protocol}")
        return "auto"

    @staticmethod
    def _attach_runtime_metadata(model: Any, runtime: dict[str, Any]) -> None:
        """
        将 MoviePilot 已解析出的 provider 运行时信息挂到模型实例上。

        这些字段只供内部中间件识别协议能力，不参与 LangChain 请求序列化。
        """
        runtime_metadata = {
            "runtime": runtime.get("runtime"),
            "provider_id": runtime.get("provider_id"),
            "base_url": runtime.get("base_url"),
        }

        def _set_metadata_attr(name: str, value: Any) -> None:
            """
            兼容模型属性限制，写入仅供内部使用的运行时元数据。
            """
            try:
                setattr(model, name, value)
            except Exception:
                object.__setattr__(model, name, value)

        try:
            _set_metadata_attr("_moviepilot_llm_runtime", runtime_metadata["runtime"])
            _set_metadata_attr(
                "_moviepilot_llm_provider_id",
                runtime_metadata["provider_id"],
            )
            _set_metadata_attr("_moviepilot_llm_base_url", runtime_metadata["base_url"])
        except Exception as err:
            logger.debug(f"LLM运行时元数据附加失败: {str(err)}")

        profile = getattr(model, "profile", None)
        if isinstance(profile, dict):
            profile["moviepilot_runtime"] = runtime_metadata["runtime"]
            profile["moviepilot_provider_id"] = runtime_metadata["provider_id"]
            profile["moviepilot_base_url"] = runtime_metadata["base_url"]

    @staticmethod
    def _attach_server_tool_metadata(
            model: Any,
            resolution: "ServerToolResolution",
    ) -> None:
        """
        把服务端工具解析结果挂到模型实例，供 Agent 组装工具列表。
        """
        metadata = {
            "mode": resolution.mode,
            "use_local_web_search": resolution.use_local_web_search,
            "server_tools": [dict(tool) for tool in resolution.server_tools],
            "available": resolution.available,
            "reason": resolution.reason,
        }
        try:
            setattr(model, "_moviepilot_server_tool_metadata", metadata)
        except Exception:
            object.__setattr__(model, "_moviepilot_server_tool_metadata", metadata)

    @staticmethod
    def get_server_tools(model: Any) -> list[dict[str, Any]]:
        """
        读取模型已解析的服务端工具定义。
        """
        metadata = getattr(model, "_moviepilot_server_tool_metadata", {}) or {}
        return [dict(tool) for tool in metadata.get("server_tools", [])]

    @staticmethod
    def should_use_local_web_search(model: Any) -> bool:
        """
        判断当前模型是否应保留 MoviePilot 本地联网搜索工具。
        """
        metadata = getattr(model, "_moviepilot_server_tool_metadata", {}) or {}
        return bool(metadata.get("use_local_web_search", True))

    @classmethod
    def _resolve_thinking_level(
            cls,
            thinking_level: str | None = None,
    ) -> str | None:
        """
        统一兼容新旧 thinking 参数。
        """

        def _normalize(value: str | None) -> str | None:
            """
            统一旧思考级别别名并拒绝未支持的配置值。
            """
            normalized = str(value or "").strip().lower()
            if not normalized:
                return None
            alias_map = {
                "none": "off",
                "disabled": "off",
                "disable": "off",
                "enabled": "auto",
                "enable": "auto",
                "default": "auto",
                "dynamic": "auto",
            }
            normalized = alias_map.get(normalized, normalized)
            if normalized in cls._SUPPORTED_THINKING_LEVELS:
                return normalized
            logger.warning(f"忽略不支持的思考级别: {value}")
            return None

        normalized_thinking_level = _normalize(thinking_level)
        if normalized_thinking_level:
            return normalized_thinking_level

        return "off"

    @classmethod
    async def get_llm(
            cls,
            streaming: bool = False,
            provider: str | None = None,
            model: str | None = None,
            thinking_level: str | None = None,
            api_key: str | None = None,
            base_url: str | None = None,
            base_url_preset: str | None = None,
            user_agent: str | None = None,
            temperature: Optional[float] = cast(Optional[float], _TEMPERATURE_UNSET),
            use_proxy: bool | None = None,
            api_protocol: str | None = None,
            web_search_mode: str | None = None,
            prompt_cache_key: str | None = None,
            provider_runtime: LLMProviderRuntimePort | None = None,
    ) -> Any:
        """
        获取 LLM 实例；调用方负责在请求或缓存图不再使用模型时调用 close_llm。

        非 Bedrock 模型显式设置 180 秒的网络请求超时，防止 SDK 以 None 关闭超时。
        此限制针对网络等待；包含重试的总时长由 Agent 或插件调用方控制。

        :param streaming: 是否启用流式输出
        :param provider: LLM提供商，默认为配置项LLM_PROVIDER
        :param model: 模型名称，默认为配置项LLM_MODEL
        :param thinking_level: 思考模式级别，默认为 None（即自动判断
            是否启用思考模式）。支持的级别包括 "off"（关闭）、"auto"（自动）、"minimal"、"low"、"medium"、"high"、"max"/"xhigh"（最大）。
            不同模型对思考模式的支持和表现不同，具体映射关系请
            参考代码实现。对于不支持思考模式的模型，该参数将被忽略。
        :param api_key: API Key。未显式传入时使用当前配置项 LLM_API_KEY。对于某些提供商（如 DeepSeek），可能需要同时提供 base_url。
        :param base_url: API Base URL。未显式传入时使用当前配置项 LLM_BASE_URL。
        :param base_url_preset: Base URL 预设。未显式传入时使用当前配置项 LLM_BASE_URL_PRESET。
        :param user_agent: OpenAI兼容接口请求 User-Agent。未显式传入时使用配置项 LLM_USER_AGENT。
        :param temperature: LLM 温度参数。未传入时使用配置项 LLM_TEMPERATURE；显式 None 不覆盖提供商默认值。
        :param use_proxy: 是否为本次 LLM 调用使用系统代理。未显式传入时使用配置项 LLM_USE_PROXY。
        :param api_protocol: OpenAI 兼容接口 API 协议
            （auto/chat_completions/responses）。未显式传入时使用配置项 LLM_API_PROTOCOL。
            仅对 OpenAI 兼容运行时生效；``responses`` 强制走 Responses API，
            ``chat_completions`` 强制走 Chat Completions，``auto`` 保持原有自动判断。
        :param web_search_mode: 联网搜索模式
            （local/builtin/auto/disabled）。未显式传入时使用配置项
            ``LLM_WEB_SEARCH_MODE``。
        :param prompt_cache_key: 同一 Agent 会话内稳定且脱敏的提示词缓存路由键。
        :param provider_runtime: 已由调用方解析的 Provider 运行时；管理入口传入自身以避免回绕 Gateway。
        :return: LLM实例
        """
        provider_name = str(provider if provider is not None else get_runtime_setting('LLM_PROVIDER')).lower()
        model_name = model if model is not None else get_runtime_setting('LLM_MODEL')
        api_key_value = api_key if api_key is not None else get_runtime_setting('LLM_API_KEY')
        base_url_value = base_url if base_url is not None else get_runtime_setting('LLM_BASE_URL')
        base_url_preset_value = (
            base_url_preset if base_url_preset is not None else get_runtime_setting('LLM_BASE_URL_PRESET')
        )
        user_agent_value = user_agent if user_agent is not None else get_runtime_setting('LLM_USER_AGENT')
        temperature_value = (
            get_runtime_setting('LLM_TEMPERATURE')
            if temperature is _TEMPERATURE_UNSET
            else temperature
        )
        normalized_thinking_level = cls._resolve_thinking_level(
            thinking_level=thinking_level,
        )
        runtime_owner = provider_runtime or resolve_llm_provider_runtime()
        runtime = await runtime_owner.resolve_runtime(
            provider_id=provider_name,
            model=model_name,
            api_key=api_key_value,
            base_url=base_url_value,
            base_url_preset_id=base_url_preset_value,
            user_agent=user_agent_value,
            use_proxy=use_proxy,
        )
        model_name = runtime.get("model_id") or model_name
        from app.agent.llm.tools import (
            ServerToolRegistry,
            ServerToolUnavailableError,
        )

        server_tool_resolution = ServerToolRegistry.resolve_web_search(
            provider=provider_name,
            model=model_name,
            mode=(
                web_search_mode
                if web_search_mode is not None
                else get_runtime_setting("LLM_WEB_SEARCH_MODE", "local")
            ),
            api_protocol=(
                api_protocol
                if api_protocol is not None
                else get_runtime_setting('LLM_API_PROTOCOL')
            ),
            base_url=runtime.get("base_url"),
        )
        if (
                server_tool_resolution.mode == "builtin"
                and not server_tool_resolution.available
        ):
            raise ServerToolUnavailableError(
                provider=provider_name,
                model=str(model_name or ""),
                tool_id="web_search",
            )
        effective_api_protocol = (
            server_tool_resolution.required_api_protocol
            if server_tool_resolution.required_api_protocol == "responses"
            else api_protocol
        )
        default_headers = cls._build_openai_default_headers(
            runtime.get("default_headers"),
            user_agent=user_agent_value,
        )
        thinking_kwargs = model_patches.thinking_options(
            provider=provider_name,
            model=model_name,
            thinking_level=normalized_thinking_level,
            model_metadata=runtime.get("model_metadata"),
        )
        use_responses_api = cls._should_use_openai_responses_api(
            provider=provider_name,
            runtime=runtime,
            api_protocol=effective_api_protocol,
        )
        default_headers, openai_model_kwargs = model_patches.openai_prompt_cache_options(
            provider=provider_name,
            base_url=runtime.get("base_url"),
            use_responses_api=use_responses_api,
            prompt_cache_key=prompt_cache_key,
            default_headers=default_headers,
            model_kwargs=thinking_kwargs,
        )
        llm_proxy = _resolve_llm_proxy(use_proxy)

        llm_model: Any
        if runtime["runtime"] == "google":
            # 统一使用 langchain-google-genai 原生接口
            # 不使用 OpenAI 兼容端点，因其不支持 Gemini 思考模型的 thought_signature，
            # 会导致工具调用时报错 400
            from langchain_google_genai import ChatGoogleGenerativeAI

            # Google SDK 不接受 None；留空时保留 SDK 对各模型默认温度的选择。
            model_patches.install("google", ChatGoogleGenerativeAI)
            llm_model = ChatGoogleGenerativeAI(
                model=model_name,
                api_key=runtime["api_key"],
                retries=3,
                timeout=_LLM_REQUEST_TIMEOUT,
                **({"temperature": temperature_value} if temperature_value is not None else {}),
                streaming=streaming,
                client_args=_build_google_client_args(llm_proxy),
                **thinking_kwargs,
            )
        elif (
                runtime["runtime"] == "deepseek"
                and server_tool_resolution.client_adapter != "openai_responses"
                and use_responses_api is not True
        ):
            from langchain_deepseek import ChatDeepSeek

            model_patches.install("deepseek", ChatDeepSeek)
            llm_model = ChatDeepSeek(
                model=model_name,
                api_key=runtime["api_key"],
                api_base=runtime["base_url"],
                max_retries=3,
                request_timeout=_LLM_REQUEST_TIMEOUT,
                temperature=temperature_value,
                streaming=streaming,
                stream_usage=True,
                http_client=_build_httpx_client(llm_proxy),
                http_async_client=_build_httpx_client(llm_proxy, async_client=True),
                **thinking_kwargs,
            )
        elif runtime["runtime"] == "bedrock":
            from langchain_aws import ChatBedrockConverse

            bedrock_model_cls = ChatBedrockConverse
            if cached_model_cls := model_patches.prompt_cache_model(
                    ChatBedrockConverse, provider=provider_name, runtime=runtime, prompt_cache_key=prompt_cache_key,
            ):
                bedrock_model_cls = cached_model_cls

            aws_region = runtime.get("aws_region") or "us-east-1"
            aws_auth = runtime.get("aws_auth") or {}
            # Bearer 认证需要跳过 SigV4 签名并注入 Authorization 头，SigV4 认证
            # 直接以 AK/SK 签名；两种方式统一由 provider 管理器构造 boto3 客户端。
            bedrock_client = runtime_owner.create_bedrock_client(
                "bedrock-runtime",
                region=aws_region,
                credentials=aws_auth,
                base_url=runtime.get("base_url"),
                use_proxy=use_proxy,
                read_timeout=get_runtime_setting('LLM_TOOL_TIMEOUT'),
            )
            llm_model = bedrock_model_cls(
                model_id=model_name,
                client=bedrock_client,
                temperature=temperature_value,
                disable_streaming=not streaming,
            )
        elif runtime["runtime"] in {"anthropic_compatible", "copilot_anthropic"}:
            from langchain_anthropic import ChatAnthropic

            anthropic_model_cls = ChatAnthropic
            if cached_model_cls := model_patches.prompt_cache_model(
                    ChatAnthropic, provider=provider_name, runtime=runtime, prompt_cache_key=prompt_cache_key,
            ):
                anthropic_model_cls = cached_model_cls

            llm_model = anthropic_model_cls(
                model=model_name,
                api_key=runtime["api_key"],
                base_url=runtime["base_url"],
                max_retries=3,
                timeout=_LLM_REQUEST_TIMEOUT,
                temperature=temperature_value,
                streaming=streaming,
                stream_usage=True,
                anthropic_proxy=llm_proxy,
                default_headers=default_headers,
                **model_patches.messages_options(
                    runtime, normalized_thinking_level, cls._catalog_output_limit(runtime),
                ),
                **thinking_kwargs,
            )
        else:
            from langchain_openai import ChatOpenAI

            model_patches.install("openai", ChatOpenAI)
            if model_patches.should_force_openai_streaming(runtime):
                streaming = True

            llm_model = ChatOpenAI(
                model=model_name,
                api_key=runtime["api_key"],
                max_retries=3,
                request_timeout=_LLM_REQUEST_TIMEOUT,
                base_url=runtime.get("base_url"),
                temperature=temperature_value,
                streaming=streaming,
                stream_usage=True,
                openai_proxy=llm_proxy,
                **(
                    {}
                    if llm_proxy
                    else {
                        "http_client": _build_httpx_client(llm_proxy),
                        "http_async_client": _build_httpx_client(llm_proxy, async_client=True),
                    }
                ),
                default_headers=default_headers,
                use_responses_api=use_responses_api,
                output_version=("responses/v1" if use_responses_api else None),
                **openai_model_kwargs,
            )

        llm_model.profile = cls._normalize_model_profile(
            model_profile=getattr(llm_model, "profile", None),
            runtime=runtime,
        )
        # ChatBedrockConverse 等模型类没有 model 属性，模型名存放在 model_id。
        logged_model_name = getattr(llm_model, "model", None) or getattr(
            llm_model, "model_id", model_name
        )
        logger.debug(f"使用LLM模型: {logged_model_name}，Profile: {llm_model.profile}")

        cls._attach_runtime_metadata(llm_model, runtime)
        cls._attach_server_tool_metadata(llm_model, server_tool_resolution)
        return llm_model

    @staticmethod
    async def close_llm(model: Any) -> bool:
        """
        释放 OpenAI/DeepSeek 模型独占的 HTTP 客户端，失败时保留 owner 供调用方重试。

        只关闭显式挂在模型上的 transport，不遍历 SDK 私有字段，避免误关其他
        提供商内部缓存并共享的客户端。异步连接必须在原事件循环中关闭。
        """
        closed = True
        for name, method in (("http_async_client", "aclose"), ("http_client", "close")):
            client = getattr(model, name, None)
            if client is None or getattr(client, "is_closed", False) is True:
                continue
            try:
                if method == "aclose":
                    await client.aclose()
                else:
                    await asyncio.wrap_future(ThreadHelper().submit(client.close))
            except Exception as error:
                logger.warning(f"关闭 LLM HTTP 客户端失败: {name}, {type(error).__name__}")
                closed = False
        return closed

    @staticmethod
    def extract_text_content(content: Any, fallback_to_string: bool = False) -> str:
        """
        从响应内容中提取纯文本，仅保留真实文本块。

        :param content: 模型响应内容，可能是字符串、字典或内容块列表
        :param fallback_to_string: 未识别为文本内容时是否回退为字符串
        :return: 提取后的纯文本内容
        """
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            text_parts = []
            for block in content:
                if isinstance(block, str):
                    text_parts.append(block)
                    continue

                if isinstance(block, dict) or hasattr(block, "get"):
                    block_type = block.get("type")
                    if block.get("thought") or block_type in (
                            "thinking",
                            "reasoning_content",
                            "reasoning",
                            "thought",
                    ):
                        continue
                    if block_type == "text":
                        text_value = block.get("text", "")
                        if isinstance(text_value, str):
                            text_parts.append(text_value)
                        continue
                    if not block_type and isinstance(block.get("text"), str):
                        text_parts.append(block.get("text", ""))
            return "".join(text_parts)
        if isinstance(content, dict) or hasattr(content, "get"):
            if content.get("thought"):
                return ""
            if content.get("type") == "text":
                text_value = content.get("text", "")
                return text_value if isinstance(text_value, str) else ""
            if not content.get("type") and isinstance(content.get("text"), str):
                text_value = content.get("text", "")
                return text_value if isinstance(text_value, str) else ""
        return str(content) if fallback_to_string else ""

    @staticmethod
    async def test_current_settings(
            prompt: str = "请只回复 OK",
            timeout: int = 20,
            provider: str | None = None,
            model: str | None = None,
            thinking_level: str | None = None,
            api_key: str | None = None,
            base_url: str | None = None,
            base_url_preset: str | None = None,
            user_agent: str | None = None,
            temperature: Optional[float] = cast(Optional[float], _TEMPERATURE_UNSET),
            use_proxy: bool | None = None,
            api_protocol: str | None = None,
            web_search_mode: str | None = None,
            provider_runtime: LLMProviderRuntimePort | None = None,
    ) -> dict[str, Any]:
        """
        使用当前配置或显式传入的临时配置执行一次最小 LLM 调用。

        :param temperature: LLM 温度参数。未传入时沿用已保存配置；显式 None 不覆盖提供商默认值。
        :param api_protocol: OpenAI 兼容接口 API 协议，未显式传入时沿用已保存配置。
        :param web_search_mode: 联网搜索模式，未显式传入时沿用已保存配置。
        :param provider_runtime: 已解析的 Provider 运行时，用于阻断管理入口回绕 Gateway。
        """
        provider_name = provider if provider is not None else get_runtime_setting('LLM_PROVIDER')
        model_name = model if model is not None else get_runtime_setting('LLM_MODEL')
        start = time.perf_counter()
        llm_kwargs: dict[str, Any] = {
            "streaming": False,
            "provider": provider_name,
            "model": model_name,
            "thinking_level": thinking_level,
            "api_key": api_key,
            "base_url": base_url,
            "base_url_preset": base_url_preset,
            "user_agent": user_agent,
            "use_proxy": use_proxy,
            "api_protocol": api_protocol,
            "web_search_mode": web_search_mode,
        }
        if provider_runtime is not None:
            llm_kwargs["provider_runtime"] = provider_runtime
        if temperature is not _TEMPERATURE_UNSET:
            llm_kwargs["temperature"] = temperature

        llm = await LLMHelper.get_llm(**llm_kwargs)
        try:
            response = await asyncio.wait_for(llm.ainvoke(prompt), timeout=timeout)
        except TimeoutError as err:
            duration_ms = round((time.perf_counter() - start) * 1000)
            raise LLMTestTimeout("LLM 调用超时", duration_ms=duration_ms) from err
        except Exception as err:
            duration_ms = round((time.perf_counter() - start) * 1000)
            raise LLMTestError(str(err), duration_ms=duration_ms) from err
        finally:
            await LLMHelper.close_llm(llm)

        reply_text = LLMHelper.extract_text_content(
            getattr(response, "content", response)
        ).strip()
        duration_ms = round((time.perf_counter() - start) * 1000)

        data = {
            "provider": provider_name,
            "model": model_name,
            "duration_ms": duration_ms,
        }
        if reply_text:
            data["reply_preview"] = reply_text[:120]
        return data

    async def get_models(
            self,
            provider: str,
            api_key: str | None = None,
            base_url: str | None = None,
            base_url_preset: str | None = None,
            user_agent: str | None = None,
            use_proxy: bool | None = None,
            force_refresh: bool = False,
    ) -> List[dict[str, Any]]:
        """
        获取模型列表。

        返回值会带上 context/supports_reasoning 等元数据，供前端直接渲染并自动
        回填上下文大小。
        """
        logger.info(f"获取 {provider} 模型列表...")
        models = await resolve_llm_provider_runtime().list_models(
            provider_id=provider,
            api_key=api_key,
            base_url=base_url,
            base_url_preset_id=base_url_preset,
            user_agent=user_agent,
            use_proxy=use_proxy,
            force_refresh=force_refresh,
        )
        return self._attach_server_tool_capabilities(
            provider,
            models,
            base_url=base_url,
        )

    @staticmethod
    def _attach_server_tool_capabilities(
            provider: str,
            models: List[dict[str, Any]],
            base_url: Optional[str] = None,
    ) -> List[dict[str, Any]]:
        """
        为模型目录附加通用服务端工具能力元数据。
        """
        from app.agent.llm.discovery import attach_server_tool_capabilities

        return attach_server_tool_capabilities(provider, models, base_url)
