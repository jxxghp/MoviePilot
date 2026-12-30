"""
兼容请求中交错思考内容的保留与序列化。
"""

import json
from functools import wraps
from typing import Any

from langchain_core.messages import AIMessage

from app.runtime.log import logger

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


def patch_request(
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
