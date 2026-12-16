"""
Agent 运行中消息的会话级排队、注入与状态回调。
"""

from __future__ import annotations

import asyncio
import contextvars
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Optional

STEERING_QUEUE_MAX_SIZE = 8


@dataclass(frozen=True, slots=True)
class SteeringMessage:
    """
    保存一条等待注入当前 Agent 运行的用户消息。

    :param message_id: 宿主生成的补充消息唯一标识
    :param session_id: 接收该消息的 Agent 会话标识
    :param user_id: 提交消息的可信用户标识
    :param text: 需要注入当前运行的用户文本
    :param images: 本次补充的图片引用，保存为不可变元组
    :param files: 本次补充的文件元数据，构造时复制调用方字典
    :param created_at: 消息创建时间的 UTC ISO 格式字符串
    :param original_message_id: 来源渠道消息标识，用于回复关联；没有关联时为 None
    :param history_turn: 版本 2 历史轮次准入上下文，旧版请求为 None
    :param conversation_context: 渠道认证后附带的会话参考，在消息应用时生效
    """

    message_id: str
    session_id: str
    user_id: str
    text: str
    images: tuple[str, ...] = ()
    files: tuple[dict[str, Any], ...] = ()
    created_at: str = ""
    original_message_id: Optional[str] = None
    history_turn: Optional[dict[str, Any]] = None
    conversation_context: tuple[str, ...] = field(default=(), repr=False)

    @classmethod
    def create(
        cls,
        *,
        session_id: str,
        user_id: str,
        text: str,
        images: Optional[list[str]] = None,
        files: Optional[list[dict[str, Any]]] = None,
        original_message_id: Optional[str] = None,
        history_turn: Optional[dict[str, Any]] = None,
        conversation_context: tuple[str, ...] = (),
    ) -> "SteeringMessage":
        """
        生成宿主侧消息 ID，并复制输入附件以隔离调用方可变对象。

        版本 2 上下文只携带稳定轮次身份和事件摘要，不共享调用方可变字典。

        :param session_id: 规范 Agent 会话标识
        :param user_id: 当前认证用户标识
        :param text: 补充消息正文
        :param images: 图片引用列表
        :param files: 文件元数据列表
        :param original_message_id: 来源消息标识；没有来源关联时为 None
        :param history_turn: 版本 2 轮次上下文；旧版调用为 None
        :param conversation_context: 当前渠道消息附带的不可变会话参考
        :return: 已复制附件并生成消息身份的不可变队列消息
        """
        return cls(
            message_id=uuid.uuid4().hex,
            session_id=session_id,
            user_id=user_id,
            text=str(text or ""),
            images=tuple(str(image) for image in (images or [])),
            files=tuple(dict(file) for file in (files or [])),
            created_at=datetime.now(timezone.utc).isoformat(),
            original_message_id=original_message_id,
            history_turn=dict(history_turn) if history_turn is not None else None,
            conversation_context=conversation_context,
        )


SteeringStatusCallback = Callable[[SteeringMessage, str], None]


class SteeringInbox:
    """
    为一个用户会话管理运行中消息，并以锁定义提交与收尾的原子边界。
    """

    def __init__(self, session_id: str, user_id: str) -> None:
        """
        创建空 inbox；消息只接受固定会话和用户身份。
        """
        self.session_id = session_id
        self.user_id = str(user_id)
        self._pending: Deque[SteeringMessage] = deque()
        self._lock = asyncio.Lock()
        self._running = False
        self._draining = False
        self._closed = False
        self._status_callback: Optional[SteeringStatusCallback] = None

    @property
    def running(self) -> bool:
        """
        返回当前运行是否仍接受 steering 消息。
        """
        return self._running and not self._closed

    async def begin_run(self, status_callback: Optional[SteeringStatusCallback] = None) -> None:
        """
        原子打开一次运行窗口，并绑定当前运行的状态发布回调。
        """
        async with self._lock:
            if self._closed:
                return
            self._running = True
            self._draining = False
            self._status_callback = status_callback

    async def finish_run(self) -> tuple[SteeringMessage, ...]:
        """
        原子关闭运行窗口并返回收尾竞态中尚未注入的消息。
        """
        async with self._lock:
            self._running = False
            self._status_callback = None
            messages = tuple(self._pending)
            self._pending.clear()
            return messages

    async def enqueue(
        self,
        *,
        user_id: str,
        text: str,
        images: Optional[list[str]] = None,
        files: Optional[list[dict[str, Any]]] = None,
        original_message_id: Optional[str] = None,
        history_turn: Optional[dict[str, Any]] = None,
        conversation_context: tuple[str, ...] = (),
    ) -> Optional[SteeringMessage]:
        """
        在运行窗口内排队消息；窗口结束时返回 None，由入口创建普通轮次。

        :param user_id: 当前认证用户标识
        :param text: 补充消息正文
        :param images: 图片引用列表
        :param files: 文件元数据列表
        :param original_message_id: 来源消息标识；没有关联时为 None
        :param history_turn: 版本 2 轮次上下文；旧版调用为 None
        :param conversation_context: 等待本条补充消息实际应用的会话参考
        :return: 成功排队的消息；队列已关闭、用户不匹配、运行结束或已满时为 None
        """
        async with self._lock:
            if self._closed or not self._running or str(user_id) != self.user_id:
                return None
            if len(self._pending) >= STEERING_QUEUE_MAX_SIZE:
                return None
            message = SteeringMessage.create(
                session_id=self.session_id,
                user_id=self.user_id,
                text=text,
                images=images,
                files=files,
                original_message_id=original_message_id,
                history_turn=history_turn,
                conversation_context=conversation_context,
            )
            self._pending.append(message)
            return message

    @staticmethod
    def _notify_applied(
        callback: Optional[SteeringStatusCallback],
        messages: tuple[SteeringMessage, ...],
    ) -> None:
        """
        逐条通知状态回调消息已应用；展示回调异常不得阻断真实模型执行。

        :param callback: 运行窗口绑定的状态发布回调；为空时不发送通知
        :param messages: 本次已从队列取出的补充消息元组
        """
        if callback is None:
            return
        for message in messages:
            try:
                callback(message, "applied")
            except Exception:
                # 状态展示失败不能阻断真实模型请求；消息已经进入图状态。
                continue

    async def consume(self) -> tuple[SteeringMessage, ...]:
        """
        在下一次模型调用前一次性取出消息，并通知原 SSE 已应用。
        """
        async with self._lock:
            if self._draining or not self._pending:
                return ()
            messages = tuple(self._pending)
            self._pending.clear()
            callback = self._status_callback
        self._notify_applied(callback, messages)
        return messages

    async def consume_one(self) -> Optional[SteeringMessage]:
        """
        按 FIFO 顺序取出单条待处理补充消息，并仅对该条触发已应用回调。

        供单轮执行结束后的顺序收尾路径使用，确保前一条补充消息真正执行并完成
        展示切分后，才会将后续排队消息标记为已应用。

        :return: 队首补充消息；队列为空时返回 None
        """
        async with self._lock:
            if not self._pending:
                return None
            # 补充轮次也会运行模型中间件。进入收尾后由会话逐条执行，避免再次批量注入。
            self._draining = True
            message = self._pending.popleft()
            callback = self._status_callback
        self._notify_applied(callback, (message,))
        return message

    def consume_nowait(self) -> tuple[SteeringMessage, ...]:
        """
        为同步 Agent 调用提供无等待消费；并发持锁时安全地等待下一轮。
        """
        if self._draining or self._lock.locked() or not self._pending:
            return ()
        messages = tuple(self._pending)
        self._pending.clear()
        self._notify_applied(self._status_callback, messages)
        return messages

    @property
    def pending_count(self) -> int:
        """
        返回当前尚未进入模型上下文的消息数量。
        """
        return len(self._pending)

    async def close(self) -> tuple[SteeringMessage, ...]:
        """
        关闭 inbox 并返回仍待处理的消息，供 owner 在停止路径决定收口策略。
        """
        async with self._lock:
            self._closed = True
            self._running = False
            self._status_callback = None
            messages = tuple(self._pending)
            self._pending.clear()
            return messages


_current_steering_inbox: contextvars.ContextVar[Optional[SteeringInbox]] = contextvars.ContextVar(
    "moviepilot_current_steering_inbox",
    default=None,
)


def bind_steering_inbox(inbox: Optional[SteeringInbox]) -> contextvars.Token[Optional[SteeringInbox]]:
    """
    把当前 Agent 图执行绑定到对应会话的 inbox。
    """
    return _current_steering_inbox.set(inbox)


def reset_steering_inbox(token: contextvars.Token[Optional[SteeringInbox]]) -> None:
    """
    恢复图执行前的 inbox 上下文。
    """
    _current_steering_inbox.reset(token)


def current_steering_inbox() -> Optional[SteeringInbox]:
    """
    读取当前模型调用所属的会话 inbox。
    """
    return _current_steering_inbox.get()


__all__ = [
    "STEERING_QUEUE_MAX_SIZE",
    "SteeringInbox",
    "SteeringMessage",
    "SteeringStatusCallback",
    "bind_steering_inbox",
    "current_steering_inbox",
    "reset_steering_inbox",
]
