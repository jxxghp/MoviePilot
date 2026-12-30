"""
OpenAI 兼容协议的思考、工具调用、缓存和 Responses 适配。
"""

from functools import wraps
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage, AIMessageChunk

from app.agent.llm.patches import reasoning, tool_schema
from app.agent.llm.patches.common import matches_endpoint_host
from app.runtime.log import logger

_OPENAI_REASONING_EFFORT_ORDER = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)


_CODEX_ENDPOINT = "chatgpt.com/backend-api/codex"
_CODEX_UNSUPPORTED_KEYS = (
    "presence_penalty", "frequency_penalty", "top_p", "n", "user",
    "stop", "metadata", "logit_bias", "logprobs", "top_logprobs",
    "stream_options", "temperature",
)


def patch_interleaved_reasoning(model_cls: type) -> None:
    """
    修补 OpenAI-compatible 模型的 interleaved reasoning 内容回传。

    小米 MiMo、部分 Kimi/GLM 等兼容端点会把思考内容放在响应顶层
    `reasoning_content` 字段；DeepSeek 中转网关等端点则沿用 Anthropic
    分块协议，把思考内容放在响应 `content[].thinking` 分块中。如果下一轮
    请求没有把它们随历史 assistant 消息带回，工具调用后续请求会被服务端
    以 400 拒绝。

    这里不按 provider 白名单判断，而是只在历史 AIMessage 真实保存过
    `reasoning_content` 或思考分块时回传，避免以后每接入一个同类模型
    都要单独适配。
    """
    try:
        import langchain_openai.chat_models.base as _openai_base
    except Exception as err:
        logger.debug(f"跳过 langchain-openai reasoning_content 修补：{err}")
        return

    if not getattr(_openai_base, "_moviepilot_reasoning_response_patched", False):
        original_convert_dict = getattr(_openai_base, "_convert_dict_to_message", None)
        original_convert_delta = getattr(
            _openai_base, "_convert_delta_to_message_chunk", None
        )

        if callable(original_convert_dict):
            @wraps(original_convert_dict)
            def _patched_convert_dict_to_message(message_dict: Any) -> Any:
                """
                保留普通响应中的 reasoning_content 以供后续工具轮次复用。
                """
                message = original_convert_dict(message_dict)
                if (
                        isinstance(message, AIMessage)
                        and "reasoning_content" in message_dict
                ):
                    message.additional_kwargs["reasoning_content"] = (
                        message_dict.get("reasoning_content") or ""
                    )
                return message

            _openai_base._convert_dict_to_message = _patched_convert_dict_to_message

        if callable(original_convert_delta):
            @wraps(original_convert_delta)
            def _patched_convert_delta_to_message_chunk(
                    delta: Any, default_class: Any
            ) -> Any:
                """
                保留流式思考增量，避免聚合后丢失工具轮次所需的思考内容。
                """
                chunk = original_convert_delta(delta, default_class)
                if (
                        isinstance(chunk, AIMessageChunk)
                        and "reasoning_content" in delta
                ):
                    chunk.additional_kwargs["reasoning_content"] = (
                        delta.get("reasoning_content") or ""
                    )
                return chunk

            _openai_base._convert_delta_to_message_chunk = (
                _patched_convert_delta_to_message_chunk
            )

        _openai_base._moviepilot_reasoning_response_patched = True

    reasoning.patch_request(
        model_cls,
        patch_marker="_moviepilot_interleaved_reasoning_patched",
    )
    logger.debug("已修补 langchain-openai interleaved reasoning_content 回传兼容性")


def _patch_responses_instructions(model_cls: Any) -> None:
    """
    修补 langchain-openai 在使用 use_responses_api=True 时，
    提取 system 消息为顶层 instructions 字段。
    由于 Codex 等模型 (Responses API) 强依赖 instructions 字段，
    如果没有该字段会报 400 "Instructions are required"。
    """
    if getattr(model_cls, "_moviepilot_responses_instructions_patched", False):
        return

    original_get_request_payload = getattr(model_cls, "_get_request_payload", None)
    if not callable(original_get_request_payload):
        logger.warning("langchain-openai 缺少 _get_request_payload，无法修补 instructions")
        return

    @wraps(original_get_request_payload)
    def _patched_get_request_payload(
            self: Any, input_: Any, *, stop: Any = None, **kwargs: Any
    ) -> Any:
        """
        适配 Copilot 与 Codex 端点的参数限制及 Responses 系统指令。
        """
        payload = original_get_request_payload(self, input_, stop=stop, **kwargs)

        base_url = str(getattr(self, "openai_api_base", "") or "").lower()

        # 处理 GitHub Copilot 端点兼容性
        if "githubcopilot.com" in base_url:
            payload.pop("stream_options", None)
            payload.pop("metadata", None)

        # 处理 ChatGPT 官方 Responses API (Codex) 端点兼容性
        is_codex = _CODEX_ENDPOINT in base_url

        if is_codex and (getattr(self, "use_responses_api", False) or "input" in payload):
            instructions = payload.get("instructions", "")
            inputs = payload.get("input", [])
            new_inputs = []

            for msg in inputs:
                if isinstance(msg, dict) and msg.get("role") == "system":
                    content = msg.get("content")
                    if isinstance(content, str) and content.strip():
                        if instructions:
                            instructions += "\n\n" + content
                        else:
                            instructions = content
                else:
                    new_inputs.append(msg)

            payload["input"] = new_inputs
            payload["instructions"] = instructions or "You are a helpful assistant."
            payload["store"] = False

            # Codex 端点不支持的部分常见补全参数，统一清理避免 400 报错
            for key in _CODEX_UNSUPPORTED_KEYS:
                payload.pop(key, None)

        return payload

    model_cls._get_request_payload = _patched_get_request_payload
    model_cls._moviepilot_responses_instructions_patched = True
    logger.debug("已修补 langchain-openai responses API 的 instructions 兼容性")


def _patch_responses_empty_output() -> None:
    """
    修补 langchain-openai Responses API 流式完成事件 output 为空的兼容性。

    ChatGPT Codex 后端有时会在 `response.completed` chunk 里返回
    `response.output = None`，但前面的 delta chunk 已经包含实际文本。
    langchain-openai 在收尾阶段遍历 output 会抛出 TypeError，这里将缺失
    output 规整为空列表，让收尾 chunk 只承载 usage/metadata。
    """
    try:
        import langchain_openai.chat_models.base as _openai_base
    except Exception as err:
        logger.debug(f"跳过 langchain-openai responses output 修补：{err}")
        return

    if getattr(_openai_base, "_moviepilot_responses_empty_output_patched", False):
        return

    original_construct = getattr(
        _openai_base, "_construct_lc_result_from_responses_api", None
    )
    if not callable(original_construct):
        logger.warning("langchain-openai 缺少 Responses API 结果构造函数，无法修补 output")
        return

    def _clone_response_with_empty_output(response: object) -> object:
        """
        复制 Responses 对象，把缺失 output 规整为空列表。
        """
        model_copy = getattr(response, "model_copy", None)
        if callable(model_copy):
            try:
                return model_copy(update={"output": []})
            except Exception as e:
                logger.debug(f"复制 Responses 对象失败，回退原地修补 output：{e}")

        try:
            setattr(response, "output", [])
        except Exception as e:
            logger.debug(f"原地修补 Responses output 失败：{e}")
        return response

    @wraps(original_construct)
    def _patched_construct_lc_result_from_responses_api(
            response: Any, *args: Any, **kwargs: Any
    ) -> Any:
        """
        在 Responses API 收尾 chunk 缺少 output 时跳过空内容遍历。
        """
        if hasattr(response, "output") and getattr(response, "output", None) is None:
            response = _clone_response_with_empty_output(response)
        return original_construct(response, *args, **kwargs)

    _openai_base._construct_lc_result_from_responses_api = (
        _patched_construct_lc_result_from_responses_api
    )
    _openai_base._moviepilot_responses_empty_output_patched = True
    logger.debug("已修补 langchain-openai responses API 空 output 兼容性")


def normalize_reasoning_effort(
        thinking_level: str | None = None,
        supported_efforts: set[str] | None = None,
) -> str | None:
    """
    将统一思考级别映射为 OpenAI reasoning_effort。

    max 与 xhigh 是独立级别；保留原值，仅在已知模型不支持时按目录能力降级。

    :param thinking_level: MoviePilot 统一思考级别
    :param supported_efforts: 模型目录声明的可用 effort，未知时不限制
    :return: 可发送的 reasoning_effort；不支持时返回 None
    """
    if not thinking_level or thinking_level == "auto":
        return None
    if thinking_level == "off":
        normalized_effort = "none"
    else:
        normalized_effort = thinking_level

    if supported_efforts is None or normalized_effort in supported_efforts:
        return normalized_effort
    if normalized_effort == "none":
        return None

    effort_order = _OPENAI_REASONING_EFFORT_ORDER
    try:
        requested_index = effort_order.index(normalized_effort)
    except ValueError:
        return None

    supported_indexes = [
        effort_order.index(effort)
        for effort in supported_efforts
        if effort in effort_order and effort != "none"
    ]
    if not supported_indexes:
        return None

    lower_or_equal = [index for index in supported_indexes if index <= requested_index]
    if lower_or_equal:
        return effort_order[max(lower_or_equal)]
    return effort_order[min(supported_indexes)]


def _resolve_reasoning_efforts(
        model_metadata: Any,
) -> set[str] | None:
    """
    从模型目录元数据提取 OpenAI reasoning_effort 能力。

    返回 None 表示目录没有提供可判断的能力信息，空集合表示已明确
    声明模型不支持 effort 控制。
    """
    if not isinstance(model_metadata, dict):
        return None

    if "reasoning_options" not in model_metadata:
        if model_metadata.get("reasoning") is False:
            return set()
        return None

    raw_options = model_metadata.get("reasoning_options")
    if raw_options is None:
        return set()
    if not isinstance(raw_options, list):
        return None

    efforts: set[str] = set()
    for option in raw_options:
        if not isinstance(option, dict) or option.get("type") != "effort":
            continue
        values = option.get("values") or []
        if not isinstance(values, list):
            continue
        for value in values:
            normalized_value = str(value or "").strip().lower()
            if normalized_value:
                efforts.add(normalized_value)
    return efforts


def thinking_options(
        model_name: str, thinking_level: str | None, model_metadata: Any
) -> dict[str, Any]:
    """
    根据目录数据选择兼容端点可接受的推理级别。
    """
    supported_efforts = _resolve_reasoning_efforts(model_metadata)
    if supported_efforts is not None and not supported_efforts:
        if thinking_level not in {None, "auto", "off"}:
            logger.warning(
                f"模型 {model_name} 未声明 OpenAI reasoning_effort 能力，"
                f"忽略思考级别: {thinking_level}"
            )
        return {}

    requested_effort = normalize_reasoning_effort(thinking_level)
    openai_effort = normalize_reasoning_effort(
        thinking_level,
        supported_efforts=supported_efforts,
    )
    if not openai_effort:
        return {}
    if supported_efforts is None:
        logger.debug(
            f"模型 {model_name} 未找到 reasoning_options，"
            f"按 OpenAI-compatible 约定透传 reasoning_effort: {openai_effort}"
        )
    elif requested_effort != openai_effort:
        logger.warning(
            f"模型 {model_name} 不支持思考级别 {thinking_level}，"
            f"降级为可用级别: {openai_effort}"
        )
    return {"reasoning_effort": openai_effort}


def prompt_cache_options(
        *,
        provider: str,
        base_url: str | None,
        use_responses_api: bool | None,
        prompt_cache_key: str | None,
        default_headers: dict[str, str] | None,
        model_kwargs: dict[str, Any],
) -> tuple[dict[str, str] | None, dict[str, Any]]:
    """
    为官方端点及通用 OpenAI 兼容 Responses 构造稳定缓存路由参数。

    :param provider: 提供商标识；openai 对应用户配置的通用兼容入口
    :param base_url: 实际 API 地址，用于识别供应商专属协议
    :param use_responses_api: 本次实际是否使用 Responses；None 表示未强制指定
    :param prompt_cache_key: 稳定且脱敏的会话键；空值不添加缓存参数
    :param default_headers: 原始请求头，不原地修改
    :param model_kwargs: 原始模型参数，不原地修改其 extra_body
    :return: 合入会话路由参数的请求头与模型参数副本
    """
    cache_key = str(prompt_cache_key or "").strip()
    headers = dict(default_headers or {})
    kwargs = dict(model_kwargs)
    provider_name = str(provider or "").strip().lower()
    if matches_endpoint_host(base_url, "opencode.ai"):
        # 主对话沿用脱敏缓存键；独立测试、摘要调用的标识在模型实例内复用。
        headers["x-opencode-session"] = cache_key or f"moviepilot-{uuid4().hex}"
        if not any(key.lower() == "user-agent" for key in headers):
            headers["User-Agent"] = "MoviePilot"
        return headers, kwargs
    if not cache_key:
        return headers or None, kwargs

    is_openai = provider_name in {"chatgpt", "openai"} and matches_endpoint_host(
        base_url,
        "api.openai.com",
    )
    is_xai = provider_name == "xai" and matches_endpoint_host(
        base_url,
        "api.x.ai",
    )
    # Responses 的标准缓存键也供 Sub2API 等网关维持会话路由；
    # 通用 Chat Completions 仍保留原有兼容边界，避免向旧服务增加参数。
    is_compatible_responses = provider_name == "openai" and use_responses_api is True
    if not is_openai and not is_xai and not is_compatible_responses:
        return headers or None, kwargs

    if is_xai and use_responses_api is not True:
        headers["x-grok-conv-id"] = cache_key
        return headers, kwargs

    extra_body = dict(kwargs.get("extra_body") or {})
    extra_body["prompt_cache_key"] = cache_key
    kwargs["extra_body"] = extra_body
    return headers or None, kwargs


def should_force_streaming(runtime: dict[str, Any]) -> bool:
    """
    判断运行时是否为要求流式请求的 ChatGPT Codex Responses 端点。
    """
    return bool(runtime.get("use_responses_api") and _CODEX_ENDPOINT in str(runtime.get("base_url") or ""))


def install(model_cls: type) -> None:
    """
    按请求包装顺序安装 OpenAI 兼容客户端所需的 SDK 补丁。
    """
    patch_interleaved_reasoning(model_cls)
    _patch_responses_empty_output()
    _patch_responses_instructions(model_cls)
    tool_schema.patch_request(model_cls, patch_marker="_moviepilot_tool_schema_patched")
