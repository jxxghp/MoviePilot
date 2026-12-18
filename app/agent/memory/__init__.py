"""
对话记忆管理器
"""

from __future__ import annotations

import asyncio
import threading
from collections import OrderedDict
from datetime import datetime
from typing import TYPE_CHECKING, Any, List, Optional

from app.application.messaging.chat import (
    AgentChatPersistenceService,
    AgentChatRecord,
    AgentChatService,
    get_configured_agent_chat_persistence,
    get_configured_agent_chat_service,
)
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage

    from app.agent.memory.model import ConversationMemory

# 内存缓存最多保留的会话数，超出时按最近更新时间淘汰，被淘汰会话下次从数据库恢复
MEMORY_CACHE_MAX_SESSIONS = 128
# 内存缓存的近似总字节预算，按消息文本与内嵌图像字符数估算
MEMORY_CACHE_MAX_BYTES = 64 * 1024 * 1024
# 单个会话缓存中工具图像的近似字节上限，超出时只移除较早的工具图像
MEMORY_SESSION_MAX_TOOL_IMAGE_BYTES = 4 * 1024 * 1024
# 每条消息的固定估算开销，覆盖对象与元数据
_MESSAGE_OVERHEAD_BYTES = 256
# 递归估算载荷时的最大深度，避免异常结构导致深度遍历
_ESTIMATE_MAX_DEPTH = 8


def _estimate_payload_bytes(value: Any, depth: int = 0) -> int:
    """
    只累计字符串长度估算载荷大小，不序列化也不复制图像。

    :param value: 消息内容、artifact 或附加字段
    :param depth: 当前递归深度
    :return: 近似字节数
    """
    if isinstance(value, (str, bytes)):
        return len(value)
    if depth >= _ESTIMATE_MAX_DEPTH:
        return 0
    if isinstance(value, dict):
        return sum(_estimate_payload_bytes(item, depth + 1) for item in value.values())
    if isinstance(value, (list, tuple)):
        return sum(_estimate_payload_bytes(item, depth + 1) for item in value)
    return 0


def estimate_message_bytes(message: BaseMessage) -> int:
    """
    估算单条消息在缓存中的主要载荷，内嵌 base64 图像按字符数计入。

    :param message: LangChain 消息
    :return: 近似字节数
    """
    from langchain_core.messages import ToolMessage

    size = _MESSAGE_OVERHEAD_BYTES + _estimate_payload_bytes(message.content)
    size += _estimate_payload_bytes(message.additional_kwargs)
    if isinstance(message, ToolMessage):
        size += _estimate_payload_bytes(message.artifact)
    return size


def _tool_image_bytes(message: BaseMessage) -> int:
    """
    返回工具消息中图像块与 artifact 的近似字节数，用户附件不计入。

    :param message: LangChain 消息
    :return: 工具图像近似字节数；不含工具图像时为 0
    """
    from langchain_core.messages import ToolMessage

    from app.agent.tools.result import is_image_content_block

    if not isinstance(message, ToolMessage) or not isinstance(message.content, list):
        return 0
    images = [block for block in message.content if is_image_content_block(block)]
    if not images:
        return 0
    return _estimate_payload_bytes(images) + _estimate_payload_bytes(message.artifact)


def bound_tool_images(messages: List[BaseMessage], max_bytes: int) -> List[BaseMessage]:
    """
    从最新消息向前保留工具图像，超出单会话上限的较早图像改为持久化同款无像素副本。

    最新一条带图工具回执始终保留；真实用户附件与其他消息不变，入参列表不被修改。

    :param messages: 当前会话完整消息
    :param max_bytes: 单会话工具图像近似字节上限
    :return: 未超限时返回原列表，否则返回新列表
    """
    from app.agent.tools.result import sanitize_tool_image_message

    kept = 0
    bounded: Optional[List[BaseMessage]] = None
    for index in range(len(messages) - 1, -1, -1):
        size = _tool_image_bytes(messages[index])
        if not size:
            continue
        if kept == 0 or kept + size <= max_bytes:
            kept += size
            continue
        if bounded is None:
            bounded = list(messages)
        bounded[index] = sanitize_tool_image_message(messages[index])
    return messages if bounded is None else bounded


class MemoryManager:
    """
    对话记忆管理器
    """

    def __init__(
        self,
        chat: AgentChatService | None = None,
        persistence: AgentChatPersistenceService | None = None,
        *,
        max_sessions: int = MEMORY_CACHE_MAX_SESSIONS,
        max_bytes: int = MEMORY_CACHE_MAX_BYTES,
        max_session_tool_image_bytes: int = MEMORY_SESSION_MAX_TOOL_IMAGE_BYTES,
    ) -> None:
        """
        创建有界记忆缓存，并保存组合根显式注入的会话能力。

        :param chat: 会话查询与同步写入服务
        :param persistence: 会话异步写入服务
        :param max_sessions: 缓存最多保留的会话数
        :param max_bytes: 缓存近似总字节预算
        :param max_session_tool_image_bytes: 单会话缓存工具图像的近似字节上限
        """
        self._chat = chat
        self._persistence = persistence
        # 进程内会话记忆缓存，按最近更新时间排序，末尾为最新
        self.memory_cache: OrderedDict[str, ConversationMemory] = OrderedDict()
        self._entry_bytes: dict[str, int] = {}
        self._total_bytes = 0
        self._max_sessions = max(1, max_sessions)
        self._max_bytes = max(1, max_bytes)
        self._max_session_tool_image_bytes = max(0, max_session_tool_image_bytes)
        # 同步写入可能来自线程池，缓存与字节统计共用一把锁
        self._cache_lock = threading.RLock()
        # 内存缓存清理任务
        self.cleanup_task: Optional[asyncio.Task[None]] = None

    def configure(
        self,
        chat: AgentChatService,
        persistence: AgentChatPersistenceService,
    ) -> None:
        """
        在 Agent 启动前绑定唯一会话查询与写入服务。
        """
        self._chat = chat
        self._persistence = persistence

    def _chat_service(self) -> AgentChatService:
        """
        返回显式注入服务，兼容测试未装配时使用既有应用服务。
        """
        return self._chat or get_configured_agent_chat_service()

    def _chat_persistence(self) -> AgentChatPersistenceService:
        """
        返回显式注入写服务，兼容测试未装配时使用既有应用服务。
        """
        return self._persistence or get_configured_agent_chat_persistence()

    def initialize(self) -> None:
        """
        初始化记忆管理器
        """
        try:
            if self.cleanup_task and not self.cleanup_task.done():
                return
            # 启动内存缓存过期清理任务
            self.cleanup_task = asyncio.create_task(
                self._cleanup_expired_memories()
            )
            logger.info("对话记忆管理器初始化完成")

        except Exception as e:
            logger.warning(f"对话记忆清理任务启动失败: {e}")

    async def close(self) -> None:
        """
        关闭记忆管理器
        """
        if self.cleanup_task:
            self.cleanup_task.cancel()
            try:
                await self.cleanup_task
            except asyncio.CancelledError:
                pass
            self.cleanup_task = None

        logger.info("对话记忆管理器已关闭")

    @staticmethod
    def _get_memory_key(session_id: str, user_id: Optional[str]) -> str:
        """
        计算内存Key
        """
        return f"{user_id}:{session_id}" if user_id else session_id

    def get_memory(self, session_id: str, user_id: str) -> Optional[ConversationMemory]:
        """
        获取内存中的记忆
        """
        cache_key = self._get_memory_key(session_id, user_id)
        return self.memory_cache.get(cache_key)

    @staticmethod
    def _chat_lookup_params(
        session_id: str,
        user_id: str,
    ) -> tuple[dict[str, str], ...]:
        """
        返回用户专属会话优先、旧无用户会话兜底的查询顺序。
        """
        return (
            {"session_id": session_id, "user_id": user_id},
            {"session_id": session_id},
        )

    def _restore_agent_messages(
        self,
        *,
        session_id: str,
        user_id: str,
        chat: Optional[AgentChatRecord],
        allow_cross_owner: bool = False,
        legacy_username: Optional[str] = None,
    ) -> List[BaseMessage]:
        """
        仅恢复当前用户或无归属旧记录，再清理工具图像并回填缓存。
        """
        if not chat or not chat.agent_messages:
            return []
        # 无用户条件的兼容查询只用于无归属旧记录，不能扩大到其他明确归属账号。
        owner_id = getattr(chat, "user_id", None)
        owner_username = getattr(chat, "username", None)
        foreign_owner = (
            str(owner_id) != str(user_id) if owner_id
            else bool(owner_username and owner_username != legacy_username)
        )
        if foreign_owner and not allow_cross_owner:
            return []
        from langchain_core.messages import messages_from_dict

        from app.agent.history.message import legacy_identity
        from app.agent.memory.model import ConversationMemory
        from app.agent.tools.result import messages_for_persistence

        try:
            messages = messages_for_persistence(messages_from_dict(chat.agent_messages))
            for position, message in enumerate(messages):
                if not message.id:
                    message.id = legacy_identity(session_id, position, message)
        except Exception as e:
            logger.debug(f"恢复持久化Agent消息失败: {e}")
            return []
        memory = ConversationMemory(
            session_id=session_id,
            user_id=user_id,
            owner_user_id=owner_id,
            owner_username=owner_username,
            messages=messages,
        )
        self.save_memory(memory)
        return memory.messages

    def get_agent_messages(
            self, session_id: str, user_id: str, *, allow_cross_owner: bool = False,
            legacy_username: Optional[str] = None,
    ) -> List[BaseMessage]:
        """
        为Agent获取最近的消息。

        优先使用内存缓存，缓存不存在时从数据库恢复上一轮持久化的原始 messages。
        """
        memory = self.get_memory(session_id, user_id)
        if memory:
            return self._authorized_cached_messages(memory, user_id, allow_cross_owner, legacy_username)

        try:
            service = self._chat_service()
            chat = None
            for lookup_params in self._chat_lookup_params(session_id, user_id):
                chat = service.get_sync(**lookup_params)
                if chat:
                    break
        except Exception as e:
            logger.debug(f"读取持久化Agent会话失败: {e}")
            return []
        return self._restore_agent_messages(
            session_id=session_id,
            user_id=user_id,
            chat=chat,
            allow_cross_owner=allow_cross_owner,
            legacy_username=legacy_username,
        )

    @staticmethod
    def _authorized_cached_messages(
        memory: ConversationMemory, user_id: str, allow_cross_owner: bool,
        legacy_username: Optional[str],
    ) -> List[BaseMessage]:
        """
        恢复授权不会永久附着于缓存，每次跨归属读取都需要显式许可。
        """
        foreign_owner = (
            memory.owner_user_id != str(user_id) if memory.owner_user_id
            else bool(memory.owner_username and memory.owner_username != legacy_username)
        )
        if foreign_owner and not allow_cross_owner:
            return []
        return memory.messages

    async def async_get_agent_messages(
        self, session_id: str, user_id: str, *, allow_cross_owner: bool = False,
        legacy_username: Optional[str] = None,
    ) -> List[BaseMessage]:
        """
        异步恢复 Agent 消息，查询与会话应用服务保持同一异步端口。
        """
        memory = self.get_memory(session_id, user_id)
        if memory:
            return self._authorized_cached_messages(memory, user_id, allow_cross_owner, legacy_username)

        try:
            service = self._chat_service()
            chat = None
            for lookup_params in self._chat_lookup_params(session_id, user_id):
                chat = await service.get(**lookup_params)
                if chat:
                    break
        except Exception as e:
            logger.debug(f"读取持久化Agent会话失败: {e}")
            return []
        return self._restore_agent_messages(
            session_id=session_id,
            user_id=user_id,
            chat=chat,
            allow_cross_owner=allow_cross_owner,
            legacy_username=legacy_username,
        )

    def _update_agent_messages(
        self,
        *,
        session_id: str,
        user_id: str,
        messages: List[BaseMessage],
    ) -> None:
        """
        统一更新同步和异步写路径共享的内存消息状态。
        """
        memory = self.get_memory(session_id, user_id)
        if not memory:
            from app.agent.memory.model import ConversationMemory

            memory = ConversationMemory(session_id=session_id, user_id=user_id)
        memory.messages = bound_tool_images(messages, self._max_session_tool_image_bytes)
        memory.updated_at = datetime.now()
        self.save_memory(memory)

    def save_agent_messages(
            self, session_id: str, user_id: str, messages: List[BaseMessage]
    ) -> None:
        """
        缓存保留最近的工具原图，持久化副本只保存工具图片的失效说明。
        """
        from langchain_core.messages import messages_to_dict

        from app.agent.tools.result import messages_for_persistence

        self._update_agent_messages(
            session_id=session_id,
            user_id=user_id,
            messages=messages,
        )
        try:
            self._chat_service().save_agent_messages(
                session_id=session_id,
                user_id=user_id,
                messages=messages_to_dict(messages_for_persistence(messages)),
            )
        except Exception as e:
            logger.debug(f"持久化Agent消息失败: {e}")

    async def async_save_agent_messages(
        self, session_id: str, user_id: str, messages: List[BaseMessage]
    ) -> None:
        """
        缓存保留最近的工具原图，去除工具图片的副本经有界数据库 worker 持久化。
        """
        from langchain_core.messages import messages_to_dict

        from app.agent.tools.result import messages_for_persistence

        self._update_agent_messages(
            session_id=session_id,
            user_id=user_id,
            messages=messages,
        )
        try:
            persistence = self._chat_persistence()
            await persistence.async_save_agent_messages(
                session_id=session_id,
                user_id=user_id,
                messages=messages_to_dict(messages_for_persistence(messages)),
            )
        except Exception as e:
            logger.debug(f"持久化Agent消息失败: {e}")

    @property
    def cache_bytes(self) -> int:
        """
        返回缓存当前的近似总字节数。
        """
        return self._total_bytes

    def _drop_entry(self, cache_key: str) -> bool:
        """
        移除缓存条目并扣减字节统计，调用方需持有缓存锁。

        :param cache_key: 缓存键
        :return: 条目存在并已移除时为 True
        """
        if self.memory_cache.pop(cache_key, None) is None:
            return False
        self._total_bytes -= self._entry_bytes.pop(cache_key, 0)
        return True

    def save_memory(self, memory: ConversationMemory) -> None:
        """
        保存记忆到进程内缓存，超出会话数或字节预算时淘汰最久未更新的其他会话。

        被淘汰的会话下次读取时按重启后的规则从数据库恢复，不影响刚写入的会话。
        """
        cache_key = self._get_memory_key(memory.session_id, memory.user_id)
        size = sum(estimate_message_bytes(message) for message in memory.messages)
        evicted: list[str] = []
        with self._cache_lock:
            self._drop_entry(cache_key)
            self.memory_cache[cache_key] = memory
            self._entry_bytes[cache_key] = size
            self._total_bytes += size
            while len(self.memory_cache) > 1 and (
                len(self.memory_cache) > self._max_sessions
                or self._total_bytes > self._max_bytes
            ):
                oldest_key = next(iter(self.memory_cache))
                self._drop_entry(oldest_key)
                evicted.append(oldest_key)
        if evicted:
            logger.debug(f"对话记忆缓存超限，已淘汰{len(evicted)}个最久未更新的会话")

    def clear_memory(self, session_id: str, user_id: str) -> None:
        """
        清空会话记忆
        """
        cache_key = self._get_memory_key(session_id, user_id)
        with self._cache_lock:
            self._drop_entry(cache_key)

        logger.info(f"会话记忆已清空: session_id={session_id}, user_id={user_id}")

    def cleanup_expired(self, now: Optional[datetime] = None) -> int:
        """
        移除超过保留时长未更新的缓存条目。

        :param now: 判断基准时间，默认当前时间
        :return: 移除的条目数
        """
        current_time = now or datetime.now()
        retention_seconds = get_runtime_setting('LLM_MEMORY_RETENTION_DAYS') * 86400
        with self._cache_lock:
            expired = [
                cache_key
                for cache_key, memory in self.memory_cache.items()
                if (current_time - memory.updated_at).total_seconds() > retention_seconds
            ]
            for cache_key in expired:
                self._drop_entry(cache_key)
        return len(expired)

    async def _cleanup_expired_memories(self) -> None:
        """
        每小时清理进程内缓存中的过期记忆，数据库中的持久化会话不受影响。
        """
        while True:
            try:
                await asyncio.sleep(3600)
                expired_count = self.cleanup_expired()
                if expired_count:
                    logger.info(f"清理了{expired_count}个过期内存会话记忆")

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"清理记忆时发生错误: {e}")



def __getattr__(name: str) -> Any:
    """
    首次访问旧包级模型入口时，按需加载带消息类型的模型。
    """
    if name == "ConversationMemory":
        from app.agent.memory.model import ConversationMemory

        return ConversationMemory
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


memory_manager = MemoryManager()
