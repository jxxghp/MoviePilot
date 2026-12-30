"""
Gemini 原生工具调用签名和思考参数适配。
"""

from typing import Any, Optional

from app.runtime.log import logger


def _fill_tool_call_signatures(formatted_messages: Any, dummy: Any) -> None:
    """
    给每条 Gemini 模型消息中的全部函数调用补齐缺失签名。
    """
    for message in formatted_messages:
        if message.role != "model":
            continue
        for part in message.parts or []:
            if part.function_call and not part.thought_signature:
                part.thought_signature = dummy


def install() -> None:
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
                _fill_tool_call_signatures(formatted_messages, _cm.DUMMY_THOUGHT_SIGNATURE)

            return result

        _cm._parse_chat_history = _patched_parse_chat_history
        _cm._thought_signature_patched = True
        logger.debug(
            "已修补 langchain-google-genai thought_signature 兼容性"
            "（覆盖 Gemini 2.5 模型 + 修复并行 function_call 签名缺失）"
        )
    except Exception as e:
        logger.warning(f"修补 langchain-google-genai thought_signature 失败: {e}")


def thinking_options(
        model_name: str, thinking_level: Optional[str]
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
