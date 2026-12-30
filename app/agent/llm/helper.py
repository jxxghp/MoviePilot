"""
LLM模型相关辅助功能
"""

import asyncio
import inspect
import json
import time
from functools import wraps
from typing import TYPE_CHECKING, Any, Callable, List, Optional, cast
from urllib.parse import urlsplit
from uuid import uuid4

from langchain_core.messages import AIMessage, AIMessageChunk

from app.agent.llm.gateway import LLMProviderRuntimePort, resolve_llm_provider_runtime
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


def _patch_gemini_thought_signature() -> None:
    """
    修复 langchain-google-genai 中 Gemini 2.5 思考模型的 thought_signature 兼容问题。

    问题 1：_is_gemini_3_or_later() 仅检查 "gemini-3"，不包含 Gemini 2.5 模型，
    导致 _parse_chat_history 的 thought_signature 强制注入逻辑被跳过。

    问题 2：强制注入逻辑使用 first_fc_seen 标志，只给每个 model 消息中
    第一个缺少 thought_signature 的 function_call 补 dummy，后续并行
    function_call 仍缺失签名，导致 Gemini API 返回 400。

    此补丁同时修复以上两个问题。
    """
    try:
        import langchain_google_genai.chat_models as _cm

        # 检查版本：需要 >= 4.0 才支持 _is_gemini_3_or_later
        try:
            from importlib.metadata import version
            _version = version("langchain-google-genai") or ""
        except Exception:
            _version = ""
        try:
            _major = int(_version.split(".")[0]) if _version else 0
        except (ValueError, TypeError):
            _major = 0
        if _major < 4:
            logger.error(
                f"langchain-google-genai 版本 {_version or '未知'} 过旧，"
                f"不支持 Gemini 2.5+ 模型的 thought_signature 处理，"
                f"请恢复 MoviePilot 锁定依赖或更新主程序"
            )
            return

        # 仅在未修补时执行
        if getattr(_cm, "_thought_signature_patched", False):
            return

        if not hasattr(_cm, "_is_gemini_3_or_later"):
            logger.error(
                "langchain-google-genai 缺少 _is_gemini_3_or_later，"
                "无法修补 thought_signature 兼容性，请检查包版本"
            )
            return

        # 补丁 1：扩展 _is_gemini_3_or_later，使 Gemini 2.5 模型也能触发
        # _parse_chat_history 中的 thought_signature 强制注入逻辑
        def _patched_is_gemini_3_or_later(model_name: str) -> bool:
            """
            让 Gemini 2.5 与 3 系列共享工具调用签名兼容逻辑。
            """
            if not model_name:
                return False
            name = model_name.lower().replace("models/", "")
            return "gemini-3" in name or "gemini-2.5" in name

        _cm._is_gemini_3_or_later = _patched_is_gemini_3_or_later

        # 补丁 2：修复 _parse_chat_history 中 first_fc_seen 只修复第一个
        # function_call 的问题。用 wrapper 在原函数返回后，确保所有 model
        # 消息中所有 function_call 都带有 thought_signature。
        _original_parse_chat_history = _cm._parse_chat_history  # noqa

        def _patched_parse_chat_history(*args: Any, **kwargs: Any) -> Any:
            """
            为同一消息中的每个 Gemini 工具调用补齐缺失签名。
            """
            result = _original_parse_chat_history(*args, **kwargs)
            system_instruction, formatted_messages = result

            # 从参数中提取 model 名称
            model = kwargs.get("model")
            if model is None and len(args) >= 4:
                model = args[3]

            if model and _patched_is_gemini_3_or_later(model):
                dummy = _cm.DUMMY_THOUGHT_SIGNATURE
                for content_msg in formatted_messages:
                    if content_msg.role == "model":
                        for part in content_msg.parts or []:
                            if part.function_call and not part.thought_signature:
                                part.thought_signature = dummy

            return result

        _cm._parse_chat_history = _patched_parse_chat_history
        _cm._thought_signature_patched = True
        logger.debug(
            "已修补 langchain-google-genai thought_signature 兼容性"
            "（覆盖 Gemini 2.5 模型 + 修复并行 function_call 签名缺失）"
        )
    except Exception as e:
        logger.warning(f"修补 langchain-google-genai thought_signature 失败: {e}")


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


def _is_deepseek_thinking_enabled(model_name: str | None, extra_body: Any) -> bool:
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


# Anthropic 分块协议及其兼容别名：这些分块承载供应商思考协议，
# LangChain 在还原请求时会整体丢弃，需要兼容层原样回传。
_THINKING_CONTENT_BLOCK_TYPES = frozenset(
    {"thinking", "redacted_thinking", "reasoning", "reasoning_content"}
)


def _is_thinking_content_block(value: Any) -> bool:
    """
    识别承载供应商思考协议的内容分块。
    """
    return (
        isinstance(value, dict)
        and str(value.get("type") or "").strip().lower()
        in _THINKING_CONTENT_BLOCK_TYPES
    )


def _extract_thinking_content_blocks(content: Any) -> list[dict[str, Any]]:
    """
    提取内容数组中的思考分块。

    部分兼容端点沿用 Anthropic 分块协议，把思考内容放在 assistant
    `content[].thinking`，并要求后续请求原样回传；分块里的签名字段
    由端点校验，必须按原样保留，不能在重建时丢弃或合并。
    """
    if not isinstance(content, list):
        return []
    return [dict(block) for block in content if _is_thinking_content_block(block)]


def _restore_thinking_content_blocks(
        payload_message: dict[str, Any],
        message: AIMessage,
) -> None:
    """
    把历史响应中的思考分块回填到续轮请求。

    LangChain 在还原请求时会过滤 `thinking`/`reasoning` 分块，这里按
    分块协议放回 assistant 内容最前，保持端点返回时的顺序；流式聚合
    产生的裸字符串正文统一转成文本分块，避免混排分块被端点拒绝。
    """
    thinking_blocks = _extract_thinking_content_blocks(message.content)
    if not thinking_blocks:
        return

    content = payload_message.get("content")
    if isinstance(content, list):
        text_blocks = [
            {"type": "text", "text": block} if isinstance(block, str) else block
            for block in content
            if not _is_thinking_content_block(block)
        ]
    elif content:
        text_blocks = [{"type": "text", "text": str(content)}]
    else:
        text_blocks = []

    payload_message["content"] = [*thinking_blocks, *text_blocks]


def _patch_interleaved_reasoning_request_support(
        model_cls: Any,
        *,
        patch_marker: str,
        thinking_filter: Any = None,
        normalize_deepseek_messages: bool = False,
        inject_missing_as_empty: bool = False,
) -> None:
    """
    为兼容模型统一补回工具调用历史中的 reasoning_content 和思考分块。
    """
    if getattr(model_cls, patch_marker, False):
        return

    original_get_request_payload = getattr(model_cls, "_get_request_payload", None)
    if not callable(original_get_request_payload):
        logger.warning(
            f"{model_cls.__name__} 缺少 _get_request_payload，无法修补 reasoning_content"
        )
        return

    @wraps(original_get_request_payload)
    def _patched_get_request_payload(
            self: Any, input_: Any, *, stop: Any = None, **kwargs: Any
    ) -> Any:
        """
        按模型思考协议把历史消息中的思考内容补回出站请求。
        """
        payload = original_get_request_payload(self, input_, stop=stop, **kwargs)
        if "messages" not in payload:
            return payload

        extra_body = getattr(self, "extra_body", None)
        if extra_body is None:
            extra_body = (getattr(self, "model_kwargs", None) or {}).get("extra_body")
        if thinking_filter is not None and not thinking_filter(
                getattr(self, "model_name", None) or getattr(self, "model", None),
                extra_body,
        ):
            return payload

        messages = self._convert_input(input_).to_messages()
        for index, payload_message in enumerate(payload["messages"]):
            if normalize_deepseek_messages:
                if payload_message.get("role") == "tool" and isinstance(
                        payload_message.get("content"), list
                ):
                    payload_message["content"] = json.dumps(payload_message["content"])
                elif payload_message.get("role") == "assistant" and isinstance(
                        payload_message.get("content"), list
                ):
                    payload_message["content"] = "".join(
                        block.get("text", "")
                        for block in payload_message["content"]
                        if isinstance(block, dict) and block.get("type") == "text"
                    )

            if (
                    payload_message.get("role") != "assistant"
                    or index >= len(messages)
                    or not isinstance(messages[index], AIMessage)
            ):
                continue

            _restore_thinking_content_blocks(payload_message, messages[index])

            if "reasoning_content" in payload_message:
                continue

            reasoning_content = messages[index].additional_kwargs.get(
                "reasoning_content"
            )
            if reasoning_content is not None:
                payload_message["reasoning_content"] = reasoning_content
            elif inject_missing_as_empty:
                payload_message["reasoning_content"] = ""

        return payload

    model_cls._get_request_payload = _patched_get_request_payload
    setattr(model_cls, patch_marker, True)


def _patch_openai_interleaved_reasoning_content_support() -> None:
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
        from langchain_openai import ChatOpenAI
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

    _patch_interleaved_reasoning_request_support(
        ChatOpenAI,
        patch_marker="_moviepilot_interleaved_reasoning_patched",
    )
    logger.debug("已修补 langchain-openai interleaved reasoning_content 回传兼容性")


def _patch_openai_responses_instructions_support() -> None:
    """
    修补 langchain-openai 在使用 use_responses_api=True 时，
    提取 system 消息为顶层 instructions 字段。
    由于 Codex 等模型 (Responses API) 强依赖 instructions 字段，
    如果没有该字段会报 400 "Instructions are required"。
    """
    try:
        from langchain_openai import ChatOpenAI
    except Exception as err:
        logger.debug(f"跳过 langchain-openai instructions 修补：{err}")
        return

    _patch_openai_interleaved_reasoning_content_support()
    _patch_openai_responses_empty_output_support()

    if getattr(ChatOpenAI, "_moviepilot_responses_instructions_patched", False):
        return

    original_get_request_payload = getattr(ChatOpenAI, "_get_request_payload", None)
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
        is_codex = "chatgpt.com/backend-api/codex" in base_url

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
            unsupported_keys = [
                "presence_penalty", "frequency_penalty", "top_p", "n", "user",
                "stop", "metadata", "logit_bias", "logprobs", "top_logprobs",
                "stream_options", "temperature"
            ]
            for key in unsupported_keys:
                payload.pop(key, None)

        return payload

    ChatOpenAI._get_request_payload = _patched_get_request_payload
    ChatOpenAI._moviepilot_responses_instructions_patched = True
    logger.debug("已修补 langchain-openai responses API 的 instructions 兼容性")


def _patch_openai_responses_empty_output_support() -> None:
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


_SCHEMA_MAP_KEYWORDS = frozenset({"properties", "$defs", "definitions"})
_SCHEMA_LIST_KEYWORDS = frozenset({"anyOf", "oneOf", "allOf"})
_SCHEMA_NODE_KEYWORDS = frozenset({"items", "additionalProperties"})
_SCHEMA_UNION_KEYWORDS = ("anyOf", "oneOf")


def _schema_variant_type(variant: Any) -> str | None:
    """
    返回联合分支声明的单一 JSON 类型，无法确定时返回 None。
    """
    schema_type = variant.get("type") if isinstance(variant, dict) else None
    return schema_type if isinstance(schema_type, str) else None


def _collapse_schema_union(schema: dict[str, Any], *, gemini_compatible: bool) -> dict[str, Any]:
    """
    把不带顶层 type 的 anyOf/oneOf 折叠为单一分支，字段级关键字优先保留。
    """
    if "type" in schema:
        return schema
    for keyword in _SCHEMA_UNION_KEYWORDS:
        variants = schema.get(keyword)
        if not isinstance(variants, list):
            continue
        candidates = [variant for variant in variants if _schema_variant_type(variant) != "null"]
        candidate_types = {_schema_variant_type(variant) for variant in candidates}
        single_type = len(candidate_types) == 1 and None not in candidate_types
        if not candidates or not (single_type or gemini_compatible):
            return schema
        chosen = next(
            (variant for variant in candidates if _schema_variant_type(variant)),
            candidates[0],
        )
        field_keywords = {key: value for key, value in schema.items() if key != keyword}
        return {**(chosen if isinstance(chosen, dict) else {}), **field_keywords}
    return schema


def _infer_gemini_schema_type(schema: dict[str, Any]) -> dict[str, Any]:
    """
    为 Gemini 补齐无法从联合推断类型的节点，默认 string 与原生转换一致。
    """
    if "type" in schema or any(key in schema for key in ("$ref", *_SCHEMA_LIST_KEYWORDS)):
        return schema
    if "properties" in schema:
        return {**schema, "type": "object"}
    if "items" in schema:
        return {**schema, "type": "array"}
    return {**schema, "type": "string"}


def _normalize_tool_schema(schema: Any, *, gemini_compatible: bool) -> Any:
    """
    返回规整后的工具参数 JSON Schema 副本，不修改入参。

    非 Gemini 模型保留联合类型及 null 分支；上游可能自动把可选字段转为必填，
    仅保留 default=None 无法表达可空语义。
    Gemini 模型：其函数声明要求每个节点都带 type 且不支持 additionalProperties，
    多类型联合取首个非 null 分支、丢弃 schema 形式的 additionalProperties、无法
    推断类型的节点按 string 处理，与 langchain-google-genai 的原生转换保持一致。

    :param schema: 工具参数 schema 节点，非字典节点原样返回
    :param gemini_compatible: 是否输出 Gemini 函数声明可接受的 schema
    :return: 规整后的新 schema
    """
    if not isinstance(schema, dict):
        return schema

    def _normalize(child: Any) -> Any:
        """
        按同一模型兼容策略递归处理子节点。
        """
        return _normalize_tool_schema(child, gemini_compatible=gemini_compatible)

    normalized: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _SCHEMA_MAP_KEYWORDS and isinstance(value, dict):
            normalized[key] = {name: _normalize(child) for name, child in value.items()}
        elif key in _SCHEMA_LIST_KEYWORDS and isinstance(value, list):
            normalized[key] = [_normalize(child) for child in value]
        elif key in _SCHEMA_NODE_KEYWORDS and isinstance(value, dict):
            if gemini_compatible and key == "additionalProperties":
                continue
            normalized[key] = _normalize(value)
        else:
            normalized[key] = value
    if gemini_compatible:
        normalized = _collapse_schema_union(normalized, gemini_compatible=True)
        return _infer_gemini_schema_type(normalized)
    return normalized


def _normalize_function_tool(tool: Any, *, gemini_compatible: bool) -> Any:
    """
    规整 Chat Completions 或 Responses 格式的函数工具；strict 工具保持原样。
    """
    if not isinstance(tool, dict) or tool.get("type") != "function":
        return tool
    function = tool.get("function")
    definition = function if isinstance(function, dict) else tool
    parameters = definition.get("parameters")
    if definition.get("strict") is True or not isinstance(parameters, dict):
        return tool
    normalized = {
        **definition,
        "parameters": _normalize_tool_schema(parameters, gemini_compatible=gemini_compatible),
    }
    return {**tool, "function": normalized} if definition is function else normalized


def _patch_tool_schema_request_support(model_cls: Any, *, patch_marker: str) -> None:
    """
    为 OpenAI 兼容模型在请求上线前规整函数工具的参数 schema。

    Pydantic 为 Optional[T] 字段生成不带顶层 type 的 anyOf；把 OpenAI tools 转成
    Gemini functionDeclaration 的网关不处理 anyOf，整次请求会因字段缺少 type 被
    400 拒绝。在请求构造出口统一规整，可覆盖主 Agent、子代理与内部模型调用的
    全部工具，仅对 Gemini 模型折叠联合类型，且不修改已绑定的工具定义。

    :param model_cls: 需要修补的 ChatOpenAI 兼容模型类
    :param patch_marker: 记录已修补状态的类属性名
    """
    if getattr(model_cls, patch_marker, False):
        return
    original_get_request_payload = getattr(model_cls, "_get_request_payload", None)
    if not callable(original_get_request_payload):
        logger.debug(f"{model_cls.__name__} 缺少 _get_request_payload，跳过工具 schema 规整")
        return

    @wraps(original_get_request_payload)
    def _patched_get_request_payload(self: Any, input_: Any, *, stop: Any = None, **kwargs: Any) -> Any:
        """
        按模型规整出站工具副本，保留非 Gemini 的原始参数语义。
        """
        payload = original_get_request_payload(self, input_, stop=stop, **kwargs)
        tools = payload.get("tools") if isinstance(payload, dict) else None
        if not isinstance(tools, list):
            return payload
        model_name = getattr(self, "model_name", None) or getattr(self, "model", None)
        gemini_compatible = "gemini" in str(model_name or "").lower()
        return {
            **payload,
            "tools": [
                _normalize_function_tool(tool, gemini_compatible=gemini_compatible)
                for tool in tools
            ],
        }

    setattr(model_cls, "_get_request_payload", _patched_get_request_payload)
    setattr(model_cls, patch_marker, True)


class LLMHelper:
    """
    LLM模型相关辅助功能
    """

    _DEFAULT_MAX_INPUT_TOKENS = 256_000
    _DEFAULT_ANTHROPIC_COMPATIBLE_MAX_OUTPUT_TOKENS = 16_384
    _ANTHROPIC_PROTOCOLS = frozenset({"anthropic_compatible", "copilot_anthropic"})
    _KIMI_THINKING_PREFIXES = (
        "kimi-k2.5",
        "kimi-k2.6",
        "kimi-k2-thinking",
        "kimi-for-coding",
        "k2p5",
        "k3.2-",
    )
    _OPENAI_REASONING_EFFORT_ORDER = (
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )

    @staticmethod
    def _positive_token_limit(value: Any) -> int | None:
        """
        只接受可直接作为模型窗口上限的正整数。
        """
        return value if type(value) is int and value > 0 else None

    @classmethod
    def _source_input_limit(cls, source: dict[str, Any]) -> int | None:
        """
        合并同一事实源的 input/context 上限，采用更严格的约束。
        """
        candidates = [
            cls._positive_token_limit(source.get("input_tokens")),
            cls._positive_token_limit(source.get("context_tokens")),
        ]
        valid = [candidate for candidate in candidates if candidate is not None]
        return min(valid) if valid else None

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
        profile_input = cls._positive_token_limit(profile.get("max_input_tokens"))
        configured_k = cls._positive_token_limit(get_runtime_setting('LLM_MAX_CONTEXT_TOKENS'))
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

        record_output = (
            cls._positive_token_limit(model_record.get("output_tokens"))
            if endpoint_matched
            else None
        )
        metadata_output = (
            cls._positive_token_limit(metadata_limit.get("output"))
            if endpoint_matched
            else None
        )
        profile_output = cls._positive_token_limit(profile.get("max_output_tokens"))
        max_output_tokens = record_output or metadata_output or profile_output
        if max_output_tokens is not None:
            profile["max_output_tokens"] = max_output_tokens
        else:
            profile.pop("max_output_tokens", None)
        return profile

    _SUPPORTED_THINKING_LEVELS = frozenset(
        {"off", "auto", "minimal", "low", "medium", "high", "max", "xhigh"}
    )

    @staticmethod
    def _normalize_model_name(model_name: str | None) -> str:
        """
        统一清理模型名称，便于按模型族做能力映射。
        """
        return (model_name or "").strip().lower()

    @classmethod
    def _normalize_deepseek_reasoning_effort(
            cls, thinking_level: str | None = None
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

    @classmethod
    def _normalize_openai_reasoning_effort(
            cls,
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

        effort_order = cls._OPENAI_REASONING_EFFORT_ORDER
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

    @staticmethod
    def _resolve_openai_reasoning_efforts(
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

    @classmethod
    def _build_google_thinking_kwargs(
            cls, model_name: str, thinking_level: Optional[str]
    ) -> dict[str, Any]:
        """
        Gemini 3 使用 thinking_level；Gemini 2.5 使用 thinking_budget。

        Gemini 3.8 Flash 与 Gemini 3 Pro 不接受 minimal，也不能完全关闭思考，因此将关闭和最小映射到 low。

        :param model_name: 已规范化的模型标识
        :param thinking_level: 用户选择的统一思考级别
        :return: 当前模型支持的 Google 原生思考参数
        """
        level = thinking_level or "auto"
        if not model_name or level == "auto":
            return {}

        if "gemini-2.5" in model_name:
            if level == "off":
                if "pro" in model_name:
                    # Gemini 2.5 Pro 官方不支持完全关闭思考，回退到最小预算。
                    return {
                        "thinking_budget": 128,
                        "include_thoughts": False,
                    }
                return {
                    "thinking_budget": 0,
                    "include_thoughts": False,
                }

            budget_map = {
                "minimal": 512,
                "low": 1024,
                "medium": 4096,
                "high": 8192,
                "max": 24576,
                "xhigh": 24576,
            }
            budget = budget_map.get(level)
            return (
                {
                    "thinking_budget": budget,
                    "include_thoughts": False,
                }
                if budget is not None
                else {}
            )

        if "gemini-3" in model_name:
            is_pro = "-pro" in model_name
            minimum_level = (
                "low" if "gemini-3.8-flash" in model_name or is_pro else "minimal"
            )
            level_map = {
                "off": minimum_level,
                "minimal": minimum_level,
                "low": "low",
                "medium": "medium",
                "high": "high",
                "max": "high",
                "xhigh": "high",
            }
            google_level = level_map.get(level)
            return (
                {
                    "thinking_level": google_level,
                    "include_thoughts": False,
                }
                if google_level
                else {}
            )

        return {}

    @classmethod
    def _resolve_anthropic_catalog_max_tokens(
            cls,
            runtime: dict[str, Any],
    ) -> int | None:
        """
        从已匹配端点的运行时元数据解析 Anthropic 兼容客户端的输出 token 上限。
        """
        if runtime.get("model_profile_endpoint_matched") is not True:
            return None
        model_record = runtime.get("model_record") or {}
        model_metadata = runtime.get("model_metadata") or {}
        metadata_limit = model_metadata.get("limit") or {}
        return (
            cls._positive_token_limit(model_record.get("output_tokens"))
            or cls._positive_token_limit(metadata_limit.get("output"))
        )

    @classmethod
    def _apply_anthropic_max_tokens_fallback(
            cls,
            llm_model: Any,
            configured_max_tokens: int | None,
    ) -> None:
        """
        目录缺失且 SDK 未提供模型档案上限时，避免非 Claude 兼容模型被锁死在 4096。
        """
        if configured_max_tokens is not None:
            return
        sdk_profile = getattr(llm_model, "profile", None)
        sdk_output = (
            cls._positive_token_limit(sdk_profile.get("max_output_tokens"))
            if isinstance(sdk_profile, dict)
            else None
        )
        if sdk_output is None:
            llm_model.max_tokens = cls._DEFAULT_ANTHROPIC_COMPATIBLE_MAX_OUTPUT_TOKENS

    @classmethod
    def _build_kimi_thinking_kwargs(
            cls,
            model_name: str,
            thinking_level: Optional[str],
            *,
            anthropic_protocol: bool = False,
    ) -> dict[str, Any]:
        """
        Kimi 当前公开文档仅支持思考开关，不支持显式深度调节。
        """
        if model_name.startswith("kimi-k2-thinking"):
            return {}
        if thinking_level == "off":
            if anthropic_protocol:
                return {"thinking": {"type": "disabled"}}
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        return {}

    @classmethod
    def _build_thinking_kwargs(
            cls,
            provider: str,
            model: str | None,
            thinking_level: str | None = None,
            model_metadata: Any = None,
            runtime_type: str | None = None,
    ) -> dict[str, Any]:
        """
        按 provider/model 生成思考模式相关参数。

        优先使用 LangChain/OpenAI SDK 已支持的原生字段；仅在 provider
        明确要求自定义请求体时，才回退到 extra_body。
        """
        provider_name = (provider or "").strip().lower()
        model_name = cls._normalize_model_name(model)
        anthropic_protocol = runtime_type in cls._ANTHROPIC_PROTOCOLS

        if provider_name == "deepseek":
            if thinking_level == "off":
                return {"extra_body": {"thinking": {"type": "disabled"}}}
            if thinking_level == "auto":
                return {}

            kwargs: dict[str, Any] = {"extra_body": {"thinking": {"type": "enabled"}}}
            deepseek_effort = cls._normalize_deepseek_reasoning_effort(
                thinking_level
            )
            if deepseek_effort:
                kwargs["reasoning_effort"] = deepseek_effort
            return kwargs

        if model_name == "k3.2" or model_name.startswith(cls._KIMI_THINKING_PREFIXES):
            return cls._build_kimi_thinking_kwargs(
                model_name,
                thinking_level,
                anthropic_protocol=anthropic_protocol,
            )

        if (
                anthropic_protocol
                and thinking_level == "off"
                and isinstance(model_metadata, dict)
                and model_metadata.get("reasoning") is True
        ):
            return {"thinking": {"type": "disabled"}}

        if not model_name:
            return {}

        # OpenAI-compatible 端点的模型名可能是用户自定义值，不能用官方模型前缀
        # 判断能力；已知目录能力优先约束，未知目录则保留兼容端点的透传能力。
        if provider_name in {"openai", "chatgpt"}:
            supported_efforts = cls._resolve_openai_reasoning_efforts(model_metadata)
            if supported_efforts is not None and not supported_efforts:
                if thinking_level not in {None, "auto", "off"}:
                    logger.warning(
                        f"模型 {model_name} 未声明 OpenAI reasoning_effort 能力，"
                        f"忽略思考级别: {thinking_level}"
                    )
                return {}

            requested_effort = cls._normalize_openai_reasoning_effort(thinking_level)
            openai_effort = cls._normalize_openai_reasoning_effort(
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

        # Gemini 使用 google-genai / langchain-google-genai 内置思考控制参数。
        if provider_name == "google":
            return cls._build_google_thinking_kwargs(
                model_name, thinking_level
            )

        return {}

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

    @staticmethod
    def _matches_endpoint_host(base_url: str | None, expected_host: str) -> bool:
        """
        严格匹配官方 API 主机，避免向兼容端点发送供应商专属参数。
        """
        try:
            return (urlsplit(str(base_url or "")).hostname or "").lower() == expected_host
        except ValueError:
            return False

    @classmethod
    def _build_openai_prompt_cache_options(
            cls,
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
        if cls._matches_endpoint_host(base_url, "opencode.ai"):
            # 主对话沿用脱敏缓存键；独立测试、摘要调用的标识在模型实例内复用。
            headers["x-opencode-session"] = cache_key or f"moviepilot-{uuid4().hex}"
            if not any(key.lower() == "user-agent" for key in headers):
                headers["User-Agent"] = "MoviePilot"
            return headers, kwargs
        if not cache_key:
            return headers or None, kwargs

        is_openai = provider_name in {"chatgpt", "openai"} and cls._matches_endpoint_host(
            base_url,
            "api.openai.com",
        )
        is_xai = provider_name == "xai" and cls._matches_endpoint_host(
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

    @staticmethod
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

    @classmethod
    def _use_anthropic_prompt_cache(
            cls,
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
            and cls._matches_endpoint_host(
                runtime.get("base_url"),
                "api.anthropic.com",
            )
        )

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
        if not cls._matches_endpoint_host(base_url, "api.openai.com"):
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
        thinking_kwargs = cls._build_thinking_kwargs(
            provider=provider_name,
            model=model_name,
            thinking_level=normalized_thinking_level,
            model_metadata=runtime.get("model_metadata"),
            runtime_type=runtime.get("runtime"),
        )
        use_responses_api = cls._should_use_openai_responses_api(
            provider=provider_name,
            runtime=runtime,
            api_protocol=effective_api_protocol,
        )
        default_headers, openai_model_kwargs = cls._build_openai_prompt_cache_options(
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
            # 修补 Gemini 2.5 思考模型的 thought_signature 兼容性
            _patch_gemini_thought_signature()

            # 统一使用 langchain-google-genai 原生接口
            # 不使用 OpenAI 兼容端点，因其不支持 Gemini 思考模型的 thought_signature，
            # 会导致工具调用时报错 400
            from langchain_google_genai import ChatGoogleGenerativeAI

            # Google SDK 不接受 None；留空时保留 SDK 对各模型默认温度的选择。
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

            _patch_interleaved_reasoning_request_support(
                ChatDeepSeek,
                patch_marker="_moviepilot_reasoning_content_patched",
                thinking_filter=lambda model_name, extra_body: (
                    _is_deepseek_thinking_enabled(model_name, extra_body)
                ),
                normalize_deepseek_messages=True,
                inject_missing_as_empty=True,
            )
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
            if (
                    str(prompt_cache_key or "").strip()
                    and runtime.get("supports_prompt_cache")
            ):
                bedrock_model_cls = cls._with_prompt_cache_control(
                    ChatBedrockConverse,
                    {"type": "default"},
                )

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
            if cls._use_anthropic_prompt_cache(
                    provider=provider_name,
                    runtime=runtime,
                    prompt_cache_key=prompt_cache_key,
            ):
                anthropic_model_cls = cls._with_prompt_cache_control(
                    ChatAnthropic,
                    {"type": "ephemeral"},
                )

            anthropic_max_tokens = cls._resolve_anthropic_catalog_max_tokens(runtime)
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
                **({"max_tokens": anthropic_max_tokens} if anthropic_max_tokens is not None else {}),
                **thinking_kwargs,
            )
            cls._apply_anthropic_max_tokens_fallback(llm_model, anthropic_max_tokens)
        else:
            from langchain_openai import ChatOpenAI

            _patch_openai_responses_instructions_support()
            _patch_tool_schema_request_support(
                ChatOpenAI,
                patch_marker="_moviepilot_tool_schema_patched",
            )

            # ChatGPT Codex 端点强制要求 stream: True
            if runtime.get("use_responses_api") and "chatgpt.com/backend-api/codex" in str(runtime.get("base_url") or ""):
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
