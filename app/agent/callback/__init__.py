"""
管理 Agent 流式回复、工具调用摘要及消息渠道中的增量更新。
"""

import asyncio
import re
import threading
import time
from collections import deque
from typing import Any, Optional, Tuple

from app.agent.policy.sanitizer import sanitize_for_host
from app.chain.base import ChainBase
from app.runtime.execution import run_in_threadpool
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.schemas.message import Message, MessageResponse
from app.schemas.notification import ChannelCapability, ChannelCapabilityManager
from app.schemas.types import MessageType, NotificationChannel


class _StreamChain(ChainBase):
    """
    通过宿主消息模块发送、编辑和收口 Agent 流式回复。
    """


_PATCH_FILE_HEADER_PATTERN = re.compile(r"\*\*\* (?:Add|Update|Delete) File:\s*(\S+)")


def _extract_first_patch_path(patch: Optional[str]) -> Optional[str]:
    """
    从补丁文本中提取首个文件路径，作为流式消息展示目标。
    """
    if not patch:
        return None
    match = _PATCH_FILE_HEADER_PATTERN.search(patch)
    return match.group(1) if match else None


class StreamingHandler:
    """
    流式Token缓冲管理器

    负责从 LLM 流式 token 中积累文本，并在支持消息编辑的渠道上实时推送给用户。

    工作流程：
    1. Agent开始处理时调用 start_streaming()，检查渠道能力并启动定时刷新
    2. LLM 产生 token 时调用 emit() 积累到缓冲区
    3. 定时器周期性调用 _flush()：
       - 第一次有内容时发送新消息（通过 send_direct_message 获取 message_id）
       - 后续有新内容时编辑同一条消息（通过 edit_message）
       - 当消息长度接近渠道限制时，冻结当前消息并发送新消息继续输出
    4. 工具调用时：
       - 可编辑渠道：工具摘要实时写入 buffer；同一批次的后续调用会原地更新摘要块
       - 非流式渠道：调用 take() 取出已积累的文字，与工具消息合并独立发送
    5. Agent最终完成时调用 stop_streaming()：执行最后一次刷新，
       返回是否已通过流式发送完所有内容（调用方据此决定是否还需额外发送）
    """

    # 流式输出的刷新间隔（秒）
    FLUSH_INTERVAL = 0.3

    def __init__(self) -> None:
        """
        初始化文本缓冲、渠道消息身份及唯一刷新任务的生命周期状态。
        """
        self._lock = threading.Lock()
        self._buffer = ""
        # 流式输出相关状态
        self._streaming_enabled = False
        self._flush_task: Optional[asyncio.Task[None]] = None
        self._streaming_lifecycle_lock = asyncio.Lock()
        # 当前消息的发送信息（用于编辑消息）
        self._message_response: Optional[MessageResponse] = None
        # 已发送给用户的文本（用于追踪增量）
        self._sent_text = ""
        # 最近一次成功发送时附带的临时思考状态，不属于已交付正文。
        self._sent_thinking_status = ""
        # 当前消息的起始偏移量（buffer 中属于当前消息的起始位置）
        self._msg_start_offset = 0
        self._message_boundaries: deque[tuple[int, Optional[str]]] = deque()
        # 当前渠道的单条消息最大长度（0 表示不限制）
        self._max_message_length = 0
        # 消息发送所需的上下文信息
        self._channel: Optional[str] = None
        self._source: Optional[str] = None
        self._user_id: Optional[str] = None
        self._username: Optional[str] = None
        self._original_message_id: Optional[str] = None
        self._original_chat_id: Optional[str] = None
        self._thread_id: Optional[str] = None
        self._title: str = ""
        self._allow_dispatch_without_context = False
        # 非啰嗦模式下尚未写入展示的工具统计。
        self._pending_tool_stats: dict[str, dict[str, Any]] = {}
        # 当前正在实时更新的工具摘要块：(起始偏移, 完整块, 摘要行)。
        # 正文到来后清空，使下一次工具调用开启新的统计批次。
        self._live_tool_summary: Optional[tuple[int, str, str]] = None
        # 当前实时摘要批次的累计统计，不能随着每次渲染摘要被消费掉。
        self._live_tool_stats: dict[str, dict[str, Any]] = {}
        # 本轮已写入缓冲区的工具展示行，供 Telegram 富文本渲染时做区分样式
        self._tool_summaries: set[str] = set()
        # 当前模型思考状态，仅用于实时展示，不写入最终助手正文。
        self._thinking_started_at: Optional[float] = None
        self._thinking_active = False
        self._thinking_status_text = ""

    def _append_thinking_status_locked(self) -> None:
        """
        把思考状态追加到消息末尾，确保它始终是最新一行。
        """
        if not self._should_buffer_thinking_status():
            return
        status_text = self._thinking_status_text
        if not status_text or self._buffer.endswith(status_text):
            return
        if self._buffer:
            self._buffer = self._buffer.rstrip("\n") + "\n\n"
        self._buffer += status_text

    def _remove_thinking_status_text_locked(self) -> None:
        """
        移除消息中的思考文本，不改变思考生命周期状态。
        """
        status_text = self._thinking_status_text
        if not status_text or status_text not in self._buffer:
            return
        if self._buffer.endswith(status_text):
            self._buffer = self._buffer[: -len(status_text)]
            return
        self._buffer = self._buffer.replace(status_text, "", 1)

    def thinking_started(self) -> None:
        """
        开始展示模型思考状态，并记录本轮思考起始时间。
        """
        with self._lock:
            if self._thinking_active:
                return
            self._thinking_started_at = time.monotonic()
            self._thinking_active = True
            self._thinking_status_text = self._format_thinking_status(0)
            self._append_thinking_status_locked()

    def thinking_finished(self) -> None:
        """
        结束模型思考状态，移除尚未被正文替换的状态占位文本。
        """
        with self._lock:
            if not self._thinking_active:
                return
            self._remove_thinking_status_text_locked()
            self._thinking_active = False
            self._thinking_status_text = ""

    def _should_buffer_thinking_status(self) -> bool:
        """
        判断是否把思考状态写入消息渠道的可编辑正文。
        """
        return self._can_stream()

    def _remove_thinking_status_locked(self) -> None:
        """
        从正文缓冲区移除思考状态块，同时结束本轮计时。
        """
        self._remove_thinking_status_text_locked()
        self._thinking_active = False
        self._thinking_status_text = ""

    def _format_thinking_status(self, elapsed_seconds: int) -> str:
        """
        生成消息渠道可直接展示的思考状态文本。
        """
        return f"🤔 思考中 · 已用时 {max(0, elapsed_seconds)} 秒"

    def _refresh_thinking_status(self) -> None:
        """
        更新可编辑消息中的思考计时文本，保持正文尚未生成时也有反馈。
        """
        with self._lock:
            if not self._thinking_active or not self._should_buffer_thinking_status():
                return
            elapsed = int(max(0.0, time.monotonic() - (self._thinking_started_at or time.monotonic())))
            next_status_text = self._format_thinking_status(elapsed)
            if self._buffer.endswith(self._thinking_status_text):
                self._buffer = self._buffer[: -len(self._thinking_status_text)] + next_status_text
                self._thinking_status_text = next_status_text

    def set_dispatch_policy(self, allow_dispatch_without_context: bool = False) -> None:
        """
        设置在缺少渠道上下文时是否仍允许向默认通知渠道分发消息。
        后台 DISPATCH 任务允许，CAPTURE_ONLY 必须禁止。
        """
        self._allow_dispatch_without_context = allow_dispatch_without_context

    def emit(self, token: str) -> str:
        """
        接收 LLM 流式 token，积累到缓冲区。
        如果存在待输出的工具统计，则会先补上一句摘要再追加 token。
        """
        return self._append_buffer_text(token, finish_thinking=True)

    def _append_buffer_text(self, token: str, *, finish_thinking: bool) -> str:
        """
        追加一段缓冲文本，并按内容类型决定是否结束思考状态。
        """
        with self._lock:
            emitted = token or ""
            status_detached = False
            if emitted and finish_thinking and self._thinking_active:
                self._remove_thinking_status_locked()
            elif self._thinking_active and not finish_thinking:
                # 工具提示仍可能从兼容入口直接到达；先移除再追加，避免把思考行
                # 留在工具提示之前，最后恢复到缓冲区末尾。
                self._remove_thinking_status_text_locked()
                status_detached = True

            if self._pending_tool_stats:
                if self._live_tool_summary:
                    # 实时摘要已经直接更新了 buffer，正文只需继续追加，避免把
                    # 本次替换后的摘要块再次拼接到缓冲区末尾。
                    self._flush_live_tool_summary_locked()
                    summary = ""
                else:
                    summary = self._consume_pending_tool_summary_locked()
                if summary:
                    self._live_tool_summary = None
                    self._live_tool_stats = {}
                    if emitted:
                        emitted = f"{summary}{emitted.lstrip(chr(10))}"
                    else:
                        emitted = summary

            # 如果存量消息结束是两个换行，则去掉新消息前面的换行，避免过多空行
            if status_detached and not self._buffer and emitted.startswith("\n"):
                emitted = emitted.lstrip("\n")
            elif self._buffer.endswith("\n\n") and emitted.startswith("\n"):
                emitted = emitted.lstrip("\n")
            self._buffer += emitted
            if emitted:
                self._live_tool_summary = None
                self._live_tool_stats = {}
            if self._thinking_active and not finish_thinking:
                self._append_thinking_status_locked()
            return emitted

    def emit_tool_message(self, message: str) -> str:
        """
        将啰嗦模式的逐条工具提示写入缓冲区，并登记为独立展示行。

        Telegram Rich Markdown 依赖登记结果把工具提示渲染成引用块；
        其他渠道仍消费相同的纯文本缓冲内容。
        """
        normalized_message = str(message or "").strip()
        if not normalized_message:
            return ""

        tool_message = f"⚙️ => {normalized_message}"
        with self._lock:
            self._tool_summaries.update(
                line for line in tool_message.splitlines() if line
            )
        return self._append_buffer_text(
            f"\n\n{tool_message}\n\n",
            finish_thinking=False,
        )

    def _is_verbose_mode(self) -> bool:
        """
        判断当前是否启用逐条工具调用展示。
        """
        return bool(get_runtime_setting("AI_AGENT_VERBOSE"))

    def report_tool_call(
        self,
        tool_name: str,
        tool_message: Optional[str] = None,
        tool_kwargs: Optional[dict[str, Any]] = None,
    ) -> str:
        """
        按 Agent 详细模式逐条展示工具调用，或登记为延迟汇总。

        中间件私有工具不经过 ``MoviePilotTool._arun``，必须通过本入口复用
        相同的详细模式语义，避免无条件调用 ``record_tool_call`` 后只显示汇总。
        """
        self.thinking_finished()
        safe_message = sanitize_for_host(tool_message) if tool_message else tool_message
        if self._is_verbose_mode() and safe_message:
            self.emit_tool_message(str(safe_message))
            return ""
        self.record_tool_call(
            tool_name=tool_name,
            tool_message=str(safe_message) if safe_message else None,
            tool_kwargs=tool_kwargs,
        )
        return ""

    def tool_call_started(
        self,
        tool_name: str,
        tool_message: Optional[str] = None,
    ) -> str:
        """
        结束当前模型思考并预留工具调用生命周期入口。
        """
        del tool_name, tool_message
        self.thinking_finished()
        return ""

    def tool_call_finished(self, tool_id: str, status: str = "done") -> None:
        """
        收口工具执行；下一轮 thinking 由模型 reasoning 协议显式开启。
        """
        del tool_id, status

    async def take(self) -> str:
        """
        获取当前尚未交付的消息内容，获取后清空缓冲区及发送快照。

        用于非流式渠道：工具调用前取出 Agent 已产出的文字，
        与工具提示合并后独立发送。

        流式渠道仅在收尾回退时调用；正常工具消息直接写入缓冲区。

        :return: 待普通发送的内容，不包含已确认送达的前缀和临时思考状态
        """
        self.thinking_finished()
        self.flush_pending_tool_summary()

        with self._lock:
            if not self._buffer:
                self._live_tool_summary = None
                self._live_tool_stats = {}
                return ""
            message = self._unsent_text_locked(self._buffer[self._msg_start_offset :])
            logger.info(f"Agent消息: {message}")
            self._buffer = ""
            self._sent_text = ""
            self._sent_thinking_status = ""
            self._message_response = None
            self._msg_start_offset = 0
            self._message_boundaries.clear()
            self._live_tool_summary = None
            self._live_tool_stats = {}
            return message

    def clear(self) -> None:
        """
        清空缓冲区（不返回内容）
        """
        with self._lock:
            self._buffer = ""
            self._sent_text = ""
            self._sent_thinking_status = ""
            self._message_response = None
            self._msg_start_offset = 0
            self._message_boundaries.clear()
            self._pending_tool_stats = {}
            self._tool_summaries = set()
            self._live_tool_summary = None
            self._live_tool_stats = {}
            self._thinking_started_at = None
            self._thinking_active = False
            self._thinking_status_text = ""

    def reset(self) -> None:
        """
        重置缓冲区，清空已发送的文本从头更新，但保持消息编辑能力。

        与 clear 的区别：
        - clear：完全重置所有状态，后续会开新消息
        - reset：只清空buffer，保留消息编辑状态，后续继续编辑同一条消息
        """
        with self._lock:
            self._buffer = ""
            self._sent_text = ""
            self._sent_thinking_status = ""
            self._msg_start_offset = 0
            self._message_boundaries.clear()
            self._pending_tool_stats = {}
            self._tool_summaries = set()
            self._live_tool_summary = None
            self._live_tool_stats = {}
            self._thinking_started_at = None
            self._thinking_active = False
            self._thinking_status_text = ""

    def start_new_message(self, original_message_id: Optional[str] = None) -> None:
        """
        记录补充输入的展示边界，由原刷新任务收口旧消息，避免在途发送覆盖新消息身份。
        """
        if not self._streaming_enabled or not self._can_stream():
            return
        self.thinking_finished()
        self.flush_pending_tool_summary()
        with self._lock:
            self._message_boundaries.append((len(self._buffer), original_message_id))
            # 新回合的统计不能再原地改写边界之前的摘要，否则会移动已冻结的偏移。
            self._live_tool_summary = None
            self._live_tool_stats = {}

    async def start_streaming(
        self,
        channel: Optional[str] = None,
        source: Optional[str] = None,
        user_id: Optional[str] = None,
        username: Optional[str] = None,
        original_message_id: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        title: str = "",
        thread_id: Optional[str] = None,
    ) -> None:
        """
        串行启动流式输出，禁止新一轮覆盖尚未结束的刷新 owner。

        :param thread_id: 新的流式消息应发送到的原话题
        """
        async with self._streaming_lifecycle_lock:
            await self._start_streaming(
                channel=channel,
                source=source,
                user_id=user_id,
                username=username,
                original_message_id=original_message_id,
                original_chat_id=original_chat_id,
                title=title,
                thread_id=thread_id,
            )

    async def _start_streaming(
        self,
        channel: Optional[str] = None,
        source: Optional[str] = None,
        user_id: Optional[str] = None,
        username: Optional[str] = None,
        original_message_id: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        title: str = "",
        thread_id: Optional[str] = None,
    ) -> None:
        """
        启动流式输出。
        始终标记为流式状态（用于 buffer 收集 token），
        但只有渠道支持消息编辑时才启动定时刷新任务（实时推送给用户）。
        :param channel: 消息渠道
        :param source: 消息来源
        :param user_id: 用户ID
        :param username: 用户名
        :param title: 消息标题
        :param original_message_id: 原始消息ID（如果是回复消息）
        :param original_chat_id: 原始聊天ID（如果是回复消息）
        :param thread_id: 原会话内的回复话题
        """
        if self._flush_task is not None:
            self._streaming_enabled = False
            await self._cancel_flush_task()

        self._channel = channel
        self._source = source
        self._user_id = user_id
        self._username = username
        self._original_message_id = original_message_id
        self._original_chat_id = original_chat_id
        self._thread_id = thread_id
        self._title = title

        self._streaming_enabled = True
        self._sent_text = ""
        self._sent_thinking_status = ""
        self._message_response = None
        self._msg_start_offset = 0
        self._message_boundaries.clear()
        self._pending_tool_stats = {}
        self._tool_summaries = set()
        self._live_tool_summary = None
        self._live_tool_stats = {}
        self._thinking_started_at = None
        self._thinking_active = False
        self._thinking_status_text = ""

        # 检查渠道是否支持消息编辑，不支持则仅收集 token 到 buffer，不实时推送
        if not self._can_stream():
            logger.debug(f"渠道 {channel} 不支持消息编辑，仅启用 buffer 收集模式")
            return

        # 从渠道能力中获取单条消息最大长度
        try:
            channel_enum = NotificationChannel(self._channel)
            self._max_message_length = ChannelCapabilityManager.get_max_message_length(channel_enum)
        except (ValueError, KeyError):
            self._max_message_length = 0

        # 启动异步定时刷新任务
        self._flush_task = asyncio.create_task(self._flush_loop())
        logger.debug("流式输出已启动")

    async def stop_streaming(self) -> Tuple[bool, str]:
        """
        串行停止流式输出，并等待本轮刷新与最终消息收口。
        """
        async with self._streaming_lifecycle_lock:
            return await self._stop_streaming()

    async def _stop_streaming(self) -> Tuple[bool, str]:
        """
        停止流式输出，完成最后刷新并清理本轮发送状态。

        成功交付后清空缓冲区；未交付的当前消息片段保留给常规发送回退，已发送的前段不再重复。

        :return: 是否已完整交付及最终文本；完整交付时调用方无需再发送，未完整交付时文本为空
        """
        if not self._streaming_enabled:
            return False, ""

        self._streaming_enabled = False
        self.thinking_finished()

        # 取消定时任务
        await self._cancel_flush_task()

        # 将未落地的工具统计补入缓冲区，避免流式结束时丢失这段执行信息
        self.flush_pending_tool_summary()

        # 执行最后一次刷新；渠道若有消息级编辑间隔，应等待收尾正文落地。
        await self._flush_messages(final=True)

        await self._finalize_current_message()

        # 检查是否所有缓冲内容都已发送
        with self._lock:
            # 当前消息的文本 = buffer 中从 _msg_start_offset 开始的部分
            current_msg_text = self._buffer[self._msg_start_offset :]
            all_sent = not self._message_boundaries and bool(
                (self._message_response is not None and self._sent_text and current_msg_text == self._sent_text)
                or (self._msg_start_offset > 0 and not current_msg_text)
            )
            # 保留最终文本用于返回（返回完整 buffer 内容，包含所有分段消息）
            final_text = self._buffer if all_sent else ""
            # 已收口的前段及当前消息中成功发送的前缀都不再进入普通发送回退。
            self._buffer = self._unsent_text_locked(current_msg_text)
            # 重置状态
            self._sent_text = ""
            self._sent_thinking_status = ""
            self._message_response = None
            self._msg_start_offset = 0
            self._message_boundaries.clear()
            self._pending_tool_stats = {}
            self._tool_summaries = set()
            self._live_tool_summary = None
            self._live_tool_stats = {}
            self._thinking_started_at = None
            self._thinking_active = False
            self._thinking_status_text = ""
            if all_sent:
                # 所有内容已通过流式发送，清空缓冲区
                self._buffer = ""
            return all_sent, final_text

    def _unsent_text_locked(self, current_text: str) -> str:
        """
        从当前片段排除已确认送达的正文前缀，供收尾回退和长度分段共用。

        思考状态按成功发送时的快照移除；更新过的工具统计整行保留，
        不按旧文本长度裁剪不同内容，也不删除后续批次中相同的统计文案。

        :param current_text: 当前渠道消息对应的缓冲片段
        :return: 尚未确认送达的内容
        """
        if self._message_response is None or not self._sent_text:
            return current_text
        sent_text = self._sent_text
        if self._sent_thinking_status:
            sent_text = sent_text.removesuffix(self._sent_thinking_status)
        if current_text.startswith(sent_text):
            return current_text[len(sent_text) :]

        prefix_length = 0
        for sent_line, current_line in zip(
            sent_text.splitlines(keepends=True), current_text.splitlines(keepends=True)
        ):
            if sent_line != current_line:
                break
            prefix_length += len(current_line)
        return current_text[prefix_length:]

    def _record_sent_text(self, text: str, thinking_status: str) -> None:
        """
        仅在渠道确认成功后记录发送快照，避免在途思考状态变化污染去重依据。

        :param text: 本次请求实际发送的完整文本
        :param thinking_status: 构造本次请求时的临时思考状态
        """
        with self._lock:
            self._sent_text = text
            self._sent_thinking_status = thinking_status

    def record_tool_call(
        self,
        tool_name: str,
        tool_message: Optional[str] = None,
        tool_kwargs: Optional[dict[str, Any]] = None,
    ) -> None:
        """
        记录一次工具调用，供非啰嗦模式下延迟汇总输出。
        """
        recorded_message = sanitize_for_host(tool_message) if tool_message else tool_message
        recorded_args = sanitize_for_host(tool_kwargs or {})
        if not isinstance(recorded_args, dict):
            recorded_args = {}
        category, target = self._classify_tool_call(
            tool_name=tool_name,
            tool_message=recorded_message,
            tool_kwargs=recorded_args,
        )
        target_values = []
        if isinstance(target, (list, tuple, set)):
            target_values = [item for item in target if item]
        elif target:
            target_values = [target]

        with self._lock:
            bucket = self._pending_tool_stats.setdefault(
                category,
                {
                    "count": 0,
                    "targets": set(),
                },
            )
            if category == "subagent" and target_values:
                bucket["count"] += len(target_values)
            else:
                bucket["count"] += 1
            for target_value in target_values:
                bucket["targets"].add(str(target_value))

        self._on_tool_stats_recorded()

    def _on_tool_stats_recorded(self) -> None:
        """
        工具统计新增后，在支持编辑的流式渠道中立即刷新当前摘要块。
        """
        if not self._streaming_enabled or not self._can_stream():
            return
        with self._lock:
            self._flush_live_tool_summary_locked()

    @staticmethod
    def _extract_subagent_targets(tool_kwargs: dict[str, Any]) -> list[str]:
        """
        按实际委派条目数量生成通用子代理统计目标。
        """
        tasks = tool_kwargs.get("tasks")
        if not isinstance(tasks, list):
            return ["general-purpose"] if tool_kwargs.get("description") else []

        targets = []
        for task in tasks:
            if isinstance(task, dict):
                description = task.get("description")
            else:
                description = getattr(task, "description", None)
            if description:
                targets.append("general-purpose")
        return targets

    def flush_pending_tool_summary(self) -> str:
        """
        将待输出的工具统计摘要补入缓冲区，并返回本次新增的摘要文本。
        """
        with self._lock:
            thinking_was_active = self._thinking_active
            if thinking_was_active:
                self._remove_thinking_status_text_locked()
            if self._live_tool_summary and self._pending_tool_stats:
                summary = self._flush_live_tool_summary_locked()
                if thinking_was_active:
                    self._append_thinking_status_locked()
                return summary
            summary = self._consume_pending_tool_summary_locked()
            if summary:
                self._buffer += summary
                self._live_tool_summary = None
                self._live_tool_stats = {}
            if thinking_was_active:
                self._append_thinking_status_locked()
            return summary

    def _flush_live_tool_summary_locked(self) -> str:
        """
        在缓冲区末尾追加或原地替换当前工具批次摘要。
        """
        thinking_was_active = self._thinking_active
        if thinking_was_active:
            self._remove_thinking_status_text_locked()
        live_summary = self._live_tool_summary
        visible_buffer = self._buffer
        live_start = len(self._buffer)

        if live_summary and self._buffer[live_summary[0] :] == live_summary[1]:
            live_start, _old_block, _old_summary = live_summary
            visible_buffer = self._buffer[:live_start]

        if self._pending_tool_stats:
            self._merge_tool_stats_locked(self._live_tool_stats, self._pending_tool_stats)
            self._pending_tool_stats = {}
        pending_summary = self._build_tool_summary_locked(self._live_tool_stats, visible_buffer)
        if not pending_summary:
            if thinking_was_active:
                self._append_thinking_status_locked()
            return ""

        summary, summary_block = pending_summary
        # 保留历史摘要的样式登记。相同文案可能在不同工具批次重复出现，
        # 删除旧字符串会让前一批已写入消息在后续编辑时失去富文本样式。
        self._tool_summaries.add(summary)
        self._buffer = visible_buffer + summary_block
        self._live_tool_summary = (len(visible_buffer), summary_block, summary)
        if thinking_was_active:
            self._append_thinking_status_locked()
        return summary_block

    @staticmethod
    def _merge_tool_stats_locked(
        accumulated_stats: dict[str, dict[str, Any]],
        new_stats: dict[str, dict[str, Any]],
    ) -> None:
        """
        将新一轮工具统计并入当前实时摘要批次。
        """
        for category, bucket in new_stats.items():
            accumulated_bucket = accumulated_stats.setdefault(
                category,
                {
                    "count": 0,
                    "targets": set(),
                },
            )
            accumulated_bucket["count"] += bucket["count"]
            accumulated_bucket["targets"].update(bucket["targets"])

    @staticmethod
    def _classify_tool_call(
        tool_name: str,
        tool_message: Optional[str],
        tool_kwargs: dict[str, Any],
    ) -> tuple[str, Optional[Any]]:
        """
        把工具调用归入展示类别并提取摘要目标，保留各工具原始目标类型。
        """
        tool_name = (tool_name or "").strip().lower()
        tool_message = (tool_message or "").strip()
        tool_message_lower = tool_message.lower()

        if tool_name in {"read_skill", "skill"}:
            return "skill", tool_kwargs.get("name")
        if tool_name == "search_memory":
            return "memory", tool_kwargs.get("query") or tool_kwargs.get("category")
        if tool_name == "subagent_task":
            return "subagent", StreamingHandler._extract_subagent_targets(tool_kwargs)
        if tool_name == "task":
            return "subagent", "general-purpose" if tool_kwargs.get("description") else None
        if tool_name == "read_file":
            return "file_read", tool_kwargs.get("file_path")
        if tool_name in {"write_file", "edit_file"}:
            return "file_write", tool_kwargs.get("file_path")
        if tool_name == "apply_patch":
            return "file_write", _extract_first_patch_path(tool_kwargs.get("patch"))
        if tool_name == "browse_webpage":
            return (
                "web_browse",
                tool_kwargs.get("url") or tool_kwargs.get("target_url") or tool_kwargs.get("path"),
            )
        if tool_name == "execute_command":
            return (
                "command",
                tool_kwargs.get("command") or tool_kwargs.get("session_id"),
            )
        if tool_name == "ask_user_choice":
            return "interaction", tool_kwargs.get("message")
        if tool_name == "moviepilot_api":
            operation_id = str(tool_kwargs.get("operation_id") or "")
            if operation_id in {"storage.settings", "storage.list"}:
                body = tool_kwargs.get("body")
                target = body.get("path") if isinstance(body, dict) else None
                return "directory", target
            if operation_id in {
                "media.search",
                "media.person.search",
                "search.torrents",
                "search.results",
                "recommendation.list",
            }:
                query = tool_kwargs.get("query")
                target = query.get("title") if isinstance(query, dict) else None
                return "search", target
            if operation_id.endswith((".list", ".get", ".exists", ".history", ".detail")) or operation_id in {
                "media.episode_schedule",
                "plugin.data",
                "filter.builtin",
                "filter.custom",
                "filter.groups",
                "site.userdata",
                "search.results",
            }:
                return "data_query", None
            return "action", None
        if tool_name == "agent_task":
            return ("data_query", None) if tool_kwargs.get("action") == "list" else ("action", None)
        if tool_name == "persona":
            return ("data_query", None) if tool_kwargs.get("action") == "list" else ("action", None)
        if tool_name.startswith("search_"):
            return (
                "search",
                tool_kwargs.get("query") or tool_kwargs.get("title") or tool_kwargs.get("keyword"),
            )
        if tool_name.startswith("query_") or tool_name.startswith("list_") or tool_name.startswith("get_"):
            return "data_query", None
        if tool_name.startswith(("add_", "update_", "delete_", "modify_", "run_")):
            return "action", None
        if tool_name in {
            "send_message",
            "send_local_file",
            "send_voice_message",
        }:
            return "action", None

        if "读取文件" in tool_message or "read file" in tool_message_lower:
            return "file_read", tool_kwargs.get("file_path")
        if (
            "写入文件" in tool_message
            or "编辑文件" in tool_message
            or "write file" in tool_message_lower
            or "edit file" in tool_message_lower
        ):
            return "file_write", tool_kwargs.get("file_path")
        if "目录" in tool_message or "directory" in tool_message_lower:
            return "directory", tool_kwargs.get("path")
        if "搜索" in tool_message or "search" in tool_message_lower:
            return (
                "search",
                tool_kwargs.get("query") or tool_kwargs.get("title") or tool_kwargs.get("keyword"),
            )
        if "网页" in tool_message or "browser" in tool_message_lower or "webpage" in tool_message_lower:
            return "web_browse", tool_kwargs.get("url")
        if "命令" in tool_message or "command" in tool_message_lower:
            return "command", tool_kwargs.get("command")

        return "tool", None

    def _consume_pending_tool_summary_locked(self) -> str:
        """
        在持锁状态消费待展示统计，并登记摘要行供渠道富文本引用。
        """
        pending_summary = self._build_pending_tool_summary_locked(self._buffer)
        if not pending_summary:
            return ""
        summary, summary_block = pending_summary
        self._tool_summaries.add(summary)
        return summary_block

    def _build_pending_tool_summary_locked(
        self,
        visible_buffer: str,
    ) -> Optional[tuple[str, str]]:
        """
        消费待统计数据，并按给定可见文本计算摘要块的段落边界。
        """
        if not self._pending_tool_stats:
            return None

        pending_stats = self._pending_tool_stats
        self._pending_tool_stats = {}
        return self._build_tool_summary_locked(pending_stats, visible_buffer)

    def _build_tool_summary_locked(
        self,
        tool_stats: dict[str, dict[str, Any]],
        visible_buffer: str,
    ) -> Optional[tuple[str, str]]:
        """
        按给定工具统计和可见文本生成摘要行及其段落块。
        """
        if not tool_stats:
            return None

        parts = []
        for category, bucket in tool_stats.items():
            value = bucket["count"]
            if category in {"file_read", "file_write", "directory", "web_browse", "skill"} and bucket["targets"]:
                value = len(bucket["targets"])
            part = self._format_tool_stat(category, value)
            if part:
                parts.append(part)

        if not parts:
            return None

        summary = f"（{'，'.join(parts)}）"
        # 摘要前始终保证一个空行，让工具执行信息与正文分属不同段落，
        # 避免 Markdown 富文本把单个换行折叠成同一段落内的软换行
        visible_buffer = visible_buffer.rstrip(" \t")
        trailing_newlines = len(visible_buffer) - len(visible_buffer.rstrip("\n"))
        prefix = ""
        if visible_buffer.strip():
            prefix = "\n" * max(2 - trailing_newlines, 0)
        return summary, f"{prefix}{summary}\n\n"

    @staticmethod
    def _format_tool_stat(category: str, count: int) -> str:
        """
        按工具类别生成计数文案，非正计数不输出摘要。
        """
        if count <= 0:
            return ""

        if category == "search":
            return f"执行了 {count} 次搜索"
        if category == "file_read":
            return f"读取了 {count} 个文件"
        if category == "file_write":
            return f"修改了 {count} 个文件"
        if category == "directory":
            return f"查看了 {count} 个目录"
        if category == "web_browse":
            return f"浏览了 {count} 个网页"
        if category == "command":
            return f"执行了 {count} 条命令"
        if category == "data_query":
            return f"查询了 {count} 次数据"
        if category == "skill":
            return f"查询了 {count} 个技能说明"
        if category == "memory":
            return f"检索了 {count} 次记忆"
        if category == "action":
            return f"执行了 {count} 次操作"
        if category == "interaction":
            return f"发起了 {count} 次交互"
        if category == "subagent":
            return f"已调用 {count} 个子代理"
        return f"调用了 {count} 次工具"

    def _can_stream(self) -> bool:
        """
        检查当前渠道是否支持流式输出（消息编辑）
        """
        if not self._channel:
            return False
        try:
            channel_enum = NotificationChannel(self._channel)
            return ChannelCapabilityManager.supports_capability(channel_enum, ChannelCapability.MESSAGE_EDITING)
        except (ValueError, KeyError):
            return False

    def _get_rich_message(self, text: str) -> Optional[str]:
        """
        为 Telegram 流式消息返回 Rich Markdown，其他渠道继续使用原有格式。
        """
        if self._channel != NotificationChannel.Telegram.value:
            return None
        return self._quote_tool_summary_lines(text)

    def _quote_tool_summary_lines(self, text: str) -> str:
        """
        将缓冲区中的工具展示行转换为 Markdown 引用块。

        富文本会把普通段落间的空行折叠成紧凑排版，引用块作为独立 block 类型
        渲染，保证工具执行信息在 Telegram 上始终与正文有可辨识的视觉分隔。
        匹配与登记均按 splitlines 识别换行，同时保留原换行符，兼容 CRLF 续行参数。
        """
        if not self._tool_summaries or not text:
            return text
        return "".join(
            f"> {line}" if line.splitlines()[0] in self._tool_summaries else line
            for line in text.splitlines(keepends=True)
        )

    async def _flush_loop(self) -> None:
        """
        定时刷新循环，定期将缓冲区内容发送/编辑到用户
        """
        try:
            while self._streaming_enabled:
                await asyncio.sleep(self.FLUSH_INTERVAL)
                if self._streaming_enabled:
                    self._refresh_thinking_status()
                    await self._flush_messages()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"流式刷新异常: {e}")

    async def _cancel_flush_task(self) -> None:
        """
        停止当前的定时刷新任务。

        停止流式输出时，刷新任务可能已经在线程池里发出了首条消息。
        这里先等待该轮刷新自然完成，确保 message_id 等返回信息能落回本地状态；
        否则最终刷新会误以为尚未发送过消息，从而再次发送一条新消息。
        """
        current_task = asyncio.current_task()
        if self._flush_task and not self._flush_task.done() and self._flush_task is not current_task:
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
        self._flush_task = None

    async def _flush_messages(self, final: bool = False) -> None:
        """
        按补充输入边界依次收口旧消息，再把后续内容发送到新的渠道消息。

        :param final: 是否执行等待消息级编辑间隔的收尾刷新
        """
        while self._message_boundaries:
            boundary, original_message_id = self._message_boundaries[0]
            await self._flush(end_offset=boundary, final=final)
            with self._lock:
                current_text = self._buffer[self._msg_start_offset : boundary]
                if current_text and current_text != self._sent_text:
                    return
            await self._finalize_current_message()
            with self._lock:
                self._message_boundaries.popleft()
                self._msg_start_offset = boundary
                self._message_response = None
                self._sent_text = ""
                self._sent_thinking_status = ""
                self._original_message_id = original_message_id
        await self._flush(final=final)

    async def _finalize_current_message(self) -> None:
        """
        由现有刷新 owner 在线程池中收口当前渠道消息，供分段和最终停止共用。
        """
        if self._message_response is not None:
            await run_in_threadpool(_StreamChain().finalize_message, self._message_response)

    def _resolve_channel_enum(self) -> Optional[NotificationChannel]:
        """
        解析当前流式输出所属的通知渠道枚举，无法识别时返回 None。
        """
        if not self._channel:
            return None
        try:
            return NotificationChannel(self._channel)
        except (ValueError, KeyError):
            return None

    def _rollover_message_if_needed(
        self,
        current_text: str,
        end_offset: Optional[int],
    ) -> str:
        """
        当前消息超长时冻结旧消息并重置编辑身份，返回新消息应发送的未交付文本。
        """
        if (
            self._message_response is None
            or not self._max_message_length
            or len(current_text) <= self._max_message_length
        ):
            return current_text
        logger.debug(
            f"流式消息长度 {len(current_text)} 超过限制 {self._max_message_length}，启用新消息"
        )
        with self._lock:
            unsent_text = self._unsent_text_locked(current_text)
            self._msg_start_offset += len(current_text) - len(unsent_text)
            next_text = self._buffer[self._msg_start_offset : end_offset]
        self._message_response = None
        self._sent_text = ""
        self._sent_thinking_status = ""
        return next_text

    def _build_direct_stream_message(self, text: str) -> Message:
        """
        构造流式首条或分段直发消息体。
        """
        return Message.model_validate({
            "channel": self._channel,
            "source": self._source,
            "mtype": MessageType.Agent,
            "userid": self._user_id,
            "username": self._username,
            "original_message_id": self._original_message_id,
            "original_chat_id": self._original_chat_id,
            "thread_id": self._thread_id,
            "delivery_kind": "reply",
            "title": self._title,
            "text": text,
            "rich_message": self._get_rich_message(text),
            "save_history": False,
        })

    def _should_clear_thinking_placeholder_locked(self, current_text: str, final: bool) -> bool:
        """
        判断收尾时是否需要删除仅含思考占位且无后续正文的渠道消息。
        """
        return (
            final
            and not current_text
            and self._message_response is not None
            and bool(self._sent_thinking_status)
            and self._sent_text == self._sent_thinking_status
        )

    async def _flush(
        self,
        end_offset: Optional[int] = None,
        final: bool = False,
    ) -> None:
        """
        将当前缓冲区内容刷新到用户消息
        - 如果还没有发送过消息，先发送一条新消息并记录message_id
        - 如果已经发送过消息，编辑该消息为最新的完整内容
        - 如果当前消息内容超过长度限制，冻结当前消息并发送新消息继续输出

        :param end_offset: 当前消息允许读取的缓冲区结束位置
        :param final: 是否执行等待消息级编辑间隔的最终编辑
        """
        with self._lock:
            # 当前消息的文本 = buffer 中从 _msg_start_offset 开始的部分
            current_text = self._buffer[self._msg_start_offset : end_offset]
            thinking_status = self._thinking_status_text
            should_clear_placeholder = self._should_clear_thinking_placeholder_locked(
                current_text, final
            )
            if (not current_text or current_text == self._sent_text) and not should_clear_placeholder:
                # 没有新内容需要刷新
                return
            if (not self._channel or not self._source) and not self._allow_dispatch_without_context:
                logger.debug("流式输出缺少渠道上下文，当前模式禁止外发消息")
                return

        chain = _StreamChain()

        try:
            if should_clear_placeholder:
                channel_enum = self._resolve_channel_enum()
                response = self._message_response
                if channel_enum is not None and response is not None and response.message_id:
                    deleted = await run_in_threadpool(
                        chain.delete_message,
                        channel=channel_enum,
                        source=response.source or self._source or "",
                        message_id=response.message_id,
                        chat_id=response.chat_id,
                    )
                    if deleted:
                        with self._lock:
                            self._message_response = None
                            self._sent_text = ""
                            self._sent_thinking_status = ""
                return

            current_text = self._rollover_message_if_needed(current_text, end_offset)
            if self._message_response is None:
                if not current_text:
                    return
                # 首次发送或超长分段：发送新消息并获取 message_id
                response = await run_in_threadpool(
                    chain.send_direct_message,
                    self._build_direct_stream_message(current_text),
                )
                if response and response.success and response.message_id:
                    self._message_response = response
                    self._record_sent_text(current_text, thinking_status)
                    logger.debug(f"流式输出消息已发送: message_id={response.message_id}")
                else:
                    logger.debug("流式输出消息发送失败或未返回message_id，降级为非流式输出")
                    self._streaming_enabled = False
                return

            # 后续更新：编辑已有消息
            channel_enum = self._resolve_channel_enum()
            if channel_enum is None:
                return
            metadata = dict(self._message_response.metadata or {})
            rich_message = self._get_rich_message(current_text)
            if rich_message:
                # 通用编辑接口不增加渠道专属参数，通过元数据交给 Telegram 模块消费。
                metadata["telegram_rich_message"] = rich_message
                metadata["telegram_wait_for_edit_interval"] = final
            success = await run_in_threadpool(
                chain.edit_message,
                channel=channel_enum,
                source=self._message_response.source,
                message_id=self._message_response.message_id,
                chat_id=self._message_response.chat_id,
                text=current_text,
                title=self._title,
                metadata=metadata,
            )
            if success:
                self._record_sent_text(current_text, thinking_status)
            else:
                logger.debug("流式输出消息编辑失败")
        except Exception as e:
            logger.error(f"流式输出刷新失败: {e}")

    @property
    def is_streaming(self) -> bool:
        """
        是否正在流式输出
        """
        return self._streaming_enabled

    @property
    def is_auto_flushing(self) -> bool:
        """
        是否正在定时刷新（渠道支持消息编辑时自动推送 buffer 内容）
        """
        return self._flush_task is not None

    @property
    def has_sent_message(self) -> bool:
        """
        是否已经通过流式输出发送过消息（当前轮次）
        """
        return self._message_response is not None

    @property
    def last_buffer_char(self) -> str:
        """
        返回当前缓冲区最后一个字符；缓冲区为空时返回空字符串。
        """
        with self._lock:
            return self._buffer[-1:] if self._buffer else ""
