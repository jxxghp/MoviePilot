"""
Agent 轻量公共合同，不触发模型、工具或编排运行时加载。
"""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

from app.schemas.types import ReplyMode

AGENT_EXECUTION_ERROR_PREFIX = "智能助手执行失败"
GUARDRAIL_REPLY_PREFIX = "本轮未完成："
HEARTBEAT_SESSION_PREFIX = "__agent_heartbeat_"

@dataclass
class SessionUsageSnapshot:
    """
    保存当前会话的最近请求预算与累计模型用量。

    :param model: 最近一次请求使用的模型标识；未记录时为 None
    :param context_window_tokens: 模型上下文窗口的 token 容量；未知时为 None
    :param last_input_usage_available: 最近响应是否提供可用输入用量
    :param last_input_tokens: 最近请求的输入 token 数；不可用时为 None
    :param last_output_tokens: 最近请求的输出 token 数；不可用时为 None
    :param last_total_tokens: 最近请求的总 token 数；不可用时为 None
    :param last_context_usage_ratio: 最近输入占上下文容量的比例；无法计算时为 None
    :param last_request_sequence: 本会话最近一次模型请求的递增序号
    :param last_request_estimate_available: 最近请求是否取得输入预算估算
    :param last_estimated_input_tokens: 最近请求预估的总输入 token 数；未知时为 None
    :param last_estimated_message_tokens: 最近请求中消息正文预估 token 数；未知时为 None
    :param last_estimated_system_tokens: 最近请求中系统提示词预估 token 数；未知时为 None
    :param last_estimated_tool_tokens: 最近请求中工具声明预估 token 数；未知时为 None
    :param last_estimated_multimodal_tokens: 最近请求中多模态内容预估 token 数；未知时为 None
    :param last_estimated_input_ratio: 预估输入占允许输入预算的比例；无法计算时为 None
    :param last_estimated_remaining_input_tokens: 预估剩余可用输入 token 数；无法计算时为 None
    :param last_estimated_over_input_limit: 预估输入是否超过可用预算；无法判断时为 None
    :param last_message_count: 最近请求中的消息数量
    :param last_tool_count: 最近请求携带的工具数量
    :param last_image_count: 最近请求中的图片数量
    :param last_unknown_multimodal_count: 最近请求中无法估算的多模态内容数量
    :param model_max_output_tokens: 模型允许的最大输出 token 数；未知时为 None
    :param configured_output_limit_tokens: 当前配置的输出 token 上限；未配置或未知时为 None
    :param last_actual_input_tokens: 最近响应返回的实际输入 token 数；不可用时为 None
    :param last_estimate_error_tokens: 最近实际输入与预估输入的 token 差值；无法比较时为 None
    :param last_estimate_error_ratio: 最近输入估算误差的比例；无法计算时为 None
    :param last_cache_usage_available: 最近响应是否提供可用的提示词缓存用量
    :param last_cache_read_input_tokens: 最近请求从缓存读取的输入 token 数
    :param last_cache_write_input_tokens: 最近请求写入缓存的输入 token 数
    :param last_uncached_input_tokens: 最近请求未命中缓存的输入 token 数
    :param last_cache_hit_ratio: 最近输入 token 的缓存命中比例；无法计算时为 None
    :param total_input_tokens: 当前会话累计输入 token 数
    :param total_output_tokens: 当前会话累计输出 token 数
    :param total_tokens: 当前会话累计总 token 数
    :param total_cache_read_input_tokens: 当前会话累计从缓存读取的输入 token 数
    :param total_cache_write_input_tokens: 当前会话累计写入缓存的输入 token 数
    :param total_uncached_input_tokens: 当前会话累计未命中缓存的输入 token 数
    :param cache_usage_available: 当前会话是否曾取得可用缓存统计
    :param model_call_count: 当前会话累计模型调用次数
    :param last_updated_at: 最近更新用量快照的时间；尚未更新时为 None
    """
    model: Optional[str] = None
    context_window_tokens: Optional[int] = None
    last_input_usage_available: bool = False
    last_input_tokens: Optional[int] = None
    last_output_tokens: Optional[int] = None
    last_total_tokens: Optional[int] = None
    last_context_usage_ratio: Optional[float] = None
    last_request_sequence: int = 0
    last_request_estimate_available: bool = False
    last_estimated_input_tokens: Optional[int] = None
    last_estimated_message_tokens: Optional[int] = None
    last_estimated_system_tokens: Optional[int] = None
    last_estimated_tool_tokens: Optional[int] = None
    last_estimated_multimodal_tokens: Optional[int] = None
    last_estimated_input_ratio: Optional[float] = None
    last_estimated_remaining_input_tokens: Optional[int] = None
    last_estimated_over_input_limit: Optional[bool] = None
    last_message_count: int = 0
    last_tool_count: int = 0
    last_image_count: int = 0
    last_unknown_multimodal_count: int = 0
    model_max_output_tokens: Optional[int] = None
    configured_output_limit_tokens: Optional[int] = None
    last_actual_input_tokens: Optional[int] = None
    last_estimate_error_tokens: Optional[int] = None
    last_estimate_error_ratio: Optional[float] = None
    last_cache_usage_available: bool = False
    last_cache_read_input_tokens: int = 0
    last_cache_write_input_tokens: int = 0
    last_uncached_input_tokens: int = 0
    last_cache_hit_ratio: Optional[float] = None
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    total_cache_read_input_tokens: int = 0
    total_cache_write_input_tokens: int = 0
    total_uncached_input_tokens: int = 0
    cache_usage_available: bool = False
    model_call_count: int = 0
    last_updated_at: Optional[datetime] = None

    def to_dict(self, session_id: str) -> dict[str, Any]:
        """
        把用量快照投影为带会话 ID 的状态响应。
        """
        return {
            "session_id": session_id,
            "model": self.model,
            "context_window_tokens": self.context_window_tokens,
            "last_input_usage_available": self.last_input_usage_available,
            "last_input_tokens": self.last_input_tokens,
            "last_output_tokens": self.last_output_tokens,
            "last_total_tokens": self.last_total_tokens,
            "last_context_usage_ratio": self.last_context_usage_ratio,
            "last_request_sequence": self.last_request_sequence,
            "last_request_estimate_available": self.last_request_estimate_available,
            "last_estimated_input_tokens": self.last_estimated_input_tokens,
            "last_estimated_message_tokens": self.last_estimated_message_tokens,
            "last_estimated_system_tokens": self.last_estimated_system_tokens,
            "last_estimated_tool_tokens": self.last_estimated_tool_tokens,
            "last_estimated_multimodal_tokens": self.last_estimated_multimodal_tokens,
            "last_estimated_input_ratio": self.last_estimated_input_ratio,
            "last_estimated_remaining_input_tokens": self.last_estimated_remaining_input_tokens,
            "last_estimated_over_input_limit": self.last_estimated_over_input_limit,
            "last_message_count": self.last_message_count,
            "last_tool_count": self.last_tool_count,
            "last_image_count": self.last_image_count,
            "last_unknown_multimodal_count": self.last_unknown_multimodal_count,
            "model_max_output_tokens": self.model_max_output_tokens,
            "configured_output_limit_tokens": self.configured_output_limit_tokens,
            "last_actual_input_tokens": self.last_actual_input_tokens,
            "last_estimate_error_tokens": self.last_estimate_error_tokens,
            "last_estimate_error_ratio": self.last_estimate_error_ratio,
            "last_cache_usage_available": self.last_cache_usage_available,
            "last_cache_read_input_tokens": self.last_cache_read_input_tokens,
            "last_cache_write_input_tokens": self.last_cache_write_input_tokens,
            "last_uncached_input_tokens": self.last_uncached_input_tokens,
            "last_cache_hit_ratio": self.last_cache_hit_ratio,
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_tokens": self.total_tokens,
            "total_cache_read_input_tokens": self.total_cache_read_input_tokens,
            "total_cache_write_input_tokens": self.total_cache_write_input_tokens,
            "total_uncached_input_tokens": self.total_uncached_input_tokens,
            "cache_usage_available": self.cache_usage_available,
            "total_cache_hit_ratio": (
                self.total_cache_read_input_tokens / self.total_input_tokens
                if self.cache_usage_available and self.total_input_tokens
                else None
            ),
            "model_call_count": self.model_call_count,
            "last_updated_at": self.last_updated_at.strftime("%Y-%m-%d %H:%M:%S") if self.last_updated_at else None,
        }



def build_display_message(
    role: str,
    content: str = "",
    attachments: Optional[Sequence[Mapping[str, object]]] = None,
    status: str = "done",
) -> dict[str, Any]:
    """
    构造前后端共享的 Agent 会话展示消息。

    附件只读且不复制非空输入，字段值可以保留嵌套展示数据。
    """
    normalized_content = content or ""
    return {
        "id": f"{role}-{uuid.uuid4().hex}",
        "role": role,
        "content": normalized_content,
        "createdAt": int(datetime.now().timestamp() * 1000),
        "status": status,
        "tools": [],
        "segments": (
            [{"type": "text", "content": normalized_content}]
            if normalized_content
            else []
        ),
        "attachments": attachments or [],
        "choices": [],
    }


__all__ = ["ReplyMode", "build_display_message"]
