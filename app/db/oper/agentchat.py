"""
Agent 会话索引与消息历史的数据访问入口，适配调用方会话及兼容事务执行器。
"""

import hashlib
import json
import re
import time
from copy import deepcopy
from dataclasses import asdict
from typing import Any, Optional, Union
from uuid import UUID, uuid4

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.application.messaging.chat import (
    AgentHistoryAdmission,
    AgentHistoryConflictError,
    AgentHistoryMessageReplacement,
    AgentHistoryPreconditionRequiredError,
    AgentHistoryReceipt,
    AgentHistorySessionMetadata,
    AgentHistorySessionSummary,
    AgentHistorySnapshot,
    AgentHistoryTurnCommit,
    AgentHistoryVersion,
    AgentHistoryWriteConflictError,
)
from app.db.base import DbOper, execute_dml
from app.db.models.agentchat import AgentChat
from app.db.oper.agentinvocation import AgentInvocationOper, session_receipt_lock, terminal_session_delete
from app.schemas.types import NotificationChannel

DEFAULT_AGENT_CHAT_TITLE = "未命名会话"


class AgentChatOper(DbOper):
    """
    Agent 会话历史数据管理。
    """

    def __init__(self, db: Optional[Union[Session, AsyncSession]] = None):
        """
        复用调用方会话，兼容既有插件入口的事务委托。
        """
        super().__init__(db)

    @staticmethod
    def _now() -> str:
        """
        返回数据库统一使用的当前时间字符串。
        """
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    @staticmethod
    def _channel_value(channel: Optional[Union[NotificationChannel, str]]) -> Optional[str]:
        """
        获取渠道枚举的字符串值。
        """
        if isinstance(channel, NotificationChannel):
            value: str = channel.value
            return value
        return channel

    @staticmethod
    def _normalize_messages(messages: Optional[list[dict[str, object]]]) -> list[dict[str, object]]:
        """
        规范化展示消息列表，避免 JSON 字段存入 None。
        """
        return messages if isinstance(messages, list) else []

    @staticmethod
    def _normalize_title(value: Optional[str], messages: list[dict[str, object]]) -> str:
        """
        生成会话标题。
        """
        if value and value.strip():
            return value.strip()[:120]
        for message in messages:
            if message.get("role") != "user":
                continue
            content = str(message.get("content") or "").strip()
            if content:
                return content.replace("\n", " ")[:120]
            attachments = message.get("attachments")
            if isinstance(attachments, list) and attachments:
                name = attachments[0].get("name") or "附件消息"
                return str(name)[:120]
        return DEFAULT_AGENT_CHAT_TITLE

    @staticmethod
    def has_custom_title(value: Optional[str]) -> bool:
        """
        判断会话是否已有真实标题。
        """
        return bool(value and value.strip() and value.strip() != DEFAULT_AGENT_CHAT_TITLE)

    @staticmethod
    def _normalize_preview(messages: list[dict[str, object]]) -> str:
        """
        生成会话预览文本。
        """
        for message in reversed(messages):
            content = str(message.get("content") or "").strip()
            if content:
                return content.replace("\n", " ")[:240]
            attachments = message.get("attachments")
            if isinstance(attachments, list) and attachments:
                name = attachments[0].get("name") or "附件消息"
                return str(name)[:240]
        return ""

    def get(
        self, session_id: str, user_id: Optional[str] = None
    ) -> Optional[AgentChat]:
        """
        获取 Agent 会话。
        """
        return self._execute_sync_query(
            lambda session: AgentChat.get_by_session(session, session_id, user_id)
        )

    async def async_get(
        self, session_id: str, user_id: Optional[str] = None
    ) -> Optional[AgentChat]:
        """
        异步获取 Agent 会话。
        """
        return await self._execute_async_query(
            lambda session: AgentChat.async_get_by_session(session, session_id, user_id)
        )

    def ensure_session(
        self,
        session_id: str,
        user_id: Optional[str] = None,
        username: Optional[str] = None,
        channel: Optional[Union[NotificationChannel, str]] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
    ) -> Optional[AgentChat]:
        """
        确保 Agent 会话记录存在，先锁同身份回执，再刷新基础渠道信息。
        """
        def stage(session: Session) -> AgentChat:
            """
            在唯一调用方事务建立规范行，不跨事务返回旧绑定的另一条重复行。
            """
            if user_id is not None:
                # 旧入口也可能先暂存聊天补丁；取回执行锁之前不能自动 flush 聊天写入。
                with session.no_autoflush:
                    AgentInvocationOper(session).lock_session_receipts(user_id, session_id)
            repository = AgentChatOper(session)
            chat = repository._history_session(session_id, user_id)
            now = self._now()
            payload = {
                "username": username, "channel": self._channel_value(channel),
                "source": source, "original_chat_id": original_chat_id,
                "client_session_id": client_session_id, "updated_at": now,
            }
            if chat is None:
                chat = AgentChat(session_id=session_id, user_id=user_id,
                    history_key=self._history_key(session_id, user_id),
                    title=DEFAULT_AGENT_CHAT_TITLE, preview="", agent_messages=[],
                    display_messages=[], message_count=0, created_at=now,
                )
                session.add(chat)
            repository._stage_update(chat, {key: value for key, value in payload.items() if value is not None})
            session.flush()
            return chat

        try:
            return self._execute_sync_write(stage)
        except IntegrityError as error:
            reason = str(error.orig)
            if "agentchat.history_key" not in reason and "ux_agentchat_history_key" not in reason:
                raise
            raise AgentHistoryWriteConflictError("规范会话已由另一事务建立，请重新读取") from error

    def save_agent_messages(
        self,
        session_id: str,
        user_id: Optional[str],
        messages: list[dict[str, object]],
    ) -> None:
        """
        保存可恢复 Agent 上下文的原始消息。
        """
        chat = self._history_session(session_id, user_id)
        if not chat:
            chat = self.ensure_session(session_id=session_id, user_id=user_id)
        if not chat:
            return
        self._stage_update(
            chat,
            {
                "agent_messages": messages or [],
                "updated_at": self._now(),
            },
        )

    def update_title_if_empty(
        self,
        session_id: str,
        user_id: Optional[str],
        title: Optional[str],
        username: Optional[str] = None,
        channel: Optional[Union[NotificationChannel, str]] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
    ) -> None:
        """
        在会话尚未生成标题时写入标题。
        """
        normalized_title = self._normalize_title(title, [])
        if normalized_title == DEFAULT_AGENT_CHAT_TITLE:
            return

        chat = self.ensure_session(
            session_id=session_id,
            user_id=user_id,
            username=username,
            channel=channel,
            source=source,
            original_chat_id=original_chat_id,
            client_session_id=client_session_id,
        )
        if not chat:
            return
        if self.has_custom_title(chat.title):
            return
        self._stage_update(
            chat,
            {
                "title": normalized_title,
                "updated_at": self._now(),
            },
        )

    def save_display_messages(
        self,
        session_id: str,
        user_id: Optional[str] = None,
        messages: Optional[list[dict[str, object]]] = None,
        username: Optional[str] = None,
        channel: Optional[Union[NotificationChannel, str]] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
        title: Optional[str] = None,
    ) -> Optional[AgentChat]:
        """
        保存用户可见的 Agent 会话消息。
        """
        normalized_messages = self._normalize_messages(messages)
        chat = self.ensure_session(
            session_id=session_id,
            user_id=user_id,
            username=username,
            channel=channel,
            source=source,
            original_chat_id=original_chat_id,
            client_session_id=client_session_id,
        )
        if not chat:
            return None
        from app.domain.chat import merge_choice_state

        normalized_messages = merge_choice_state(chat.display_messages or [], normalized_messages)
        normalized_title = (
            chat.title
            if self.has_custom_title(chat.title)
            else self._normalize_title(title, normalized_messages)
        )
        return self._stage_display(
            chat, normalized_messages, title=normalized_title, require_unprotected=True,
        )

    def append_display_messages(
        self,
        session_id: str,
        user_id: Optional[str] = None,
        messages: Optional[list[dict[str, object]]] = None,
        username: Optional[str] = None,
        channel: Optional[Union[NotificationChannel, str]] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
    ) -> Optional[AgentChat]:
        """
        追加一组用户可见的 Agent 会话消息。
        """
        chat = self.ensure_session(
            session_id=session_id,
            user_id=user_id,
            username=username,
            channel=channel,
            source=source,
            original_chat_id=original_chat_id,
            client_session_id=client_session_id,
        )
        if not chat:
            return None
        # JSON 列不是 MutableList；必须复制旧列表，原地 extend 会让 SQLAlchemy 误认为字段未变化。
        display_messages = list(self._normalize_messages(chat.display_messages))
        display_messages.extend(self._normalize_messages(messages))
        from app.domain.chat import merge_choice_state

        display_messages = merge_choice_state(chat.display_messages or [], display_messages)
        return self._stage_display(chat, display_messages)

    @staticmethod
    def _history_key(session_id: str, user_id: Optional[str]) -> str:
        """
        对精确会话与主体编码，None、空串及同名账号不会共享绑定。
        """
        return hashlib.sha256(json.dumps(
            [session_id, user_id], ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()

    def _history_session(self, session_id: str, user_id: Optional[str]) -> Optional[AgentChat]:
        """
        优先读取已绑定的规范行，遗留重复行不覆盖正式准入后的行身份。
        """
        key = self._history_key(session_id, user_id)

        def query(session: Session) -> Optional[AgentChat]:
            """
            在当前会话读取至多一条规范聊天行，缺失时保留空结果语义。
            """
            chat: Optional[AgentChat] = session.execute(
                select(AgentChat).where(AgentChat.session_id == session_id, AgentChat.user_id == user_id)
                .order_by(case((AgentChat.history_key == key, 1), else_=0).desc(), AgentChat.id.desc())
                .execution_options(populate_existing=True),
            ).scalars().first()
            return chat

        return self._execute_sync_query(query)

    def _stage_display(
        self, chat: AgentChat, messages: list[dict[str, object]], *,
        title: Optional[str] = None, require_unprotected: bool = False,
        turns: Optional[dict[str, object]] = None, preserve_title: bool = False,
    ) -> AgentChat:
        """
        用数据库条件更新消息与版本；只暂存，提交和冲突重试属于调用方。

        :param preserve_title: 原样保留旧标题，包括 null、空白和默认占位标题
        :raises AgentHistoryPreconditionRequiredError: 已保护会话缺少替换版本条件
        """
        if require_unprotected and chat.history_protected:
            raise AgentHistoryPreconditionRequiredError("替换版本历史需要先读取并提供版本条件")
        if chat.history_protected:
            messages = self._unique_history_messages(messages)
        epoch, revision, chat_id = chat.display_epoch, chat.display_revision, chat.id
        payload: dict[str, object] = {
            "display_messages": deepcopy(messages), "display_revision": revision + 1,
            "message_count": len(messages), "preview": self._normalize_preview(messages),
            "title": chat.title if preserve_title else (
                title or (chat.title if self.has_custom_title(chat.title)
                          else self._normalize_title(None, messages))
            ),
            "updated_at": self._now(),
        }
        if turns is not None:
            payload["history_turns"] = turns
            payload["history_pending_count"] = sum(
                1 for receipt in turns.values() if isinstance(receipt, dict) and receipt.get("state") == "accepted"
            )

        def stage(session: Session) -> AgentChat:
            """
            精确比较行实例及版本，拒绝迟到覆盖或已保护行的无条件替换。
            """
            statement = update(AgentChat).where(
                AgentChat.id == chat_id, AgentChat.display_epoch == epoch,
                AgentChat.display_revision == revision,
            )
            if require_unprotected:
                statement = statement.where(AgentChat.history_protected.is_(False))
            affected = execute_dml(session, statement.values(**payload), {"synchronize_session": False})
            if affected != 1:
                if require_unprotected:
                    current = session.get(AgentChat, chat_id, populate_existing=True)
                    if current is not None and current.display_epoch == epoch and current.history_protected:
                        raise AgentHistoryPreconditionRequiredError("替换版本历史需要先读取并提供版本条件")
                raise AgentHistoryWriteConflictError("展示已更新、会话已删除或替换缺少版本条件")
            session.flush()
            record: Optional[AgentChat] = session.get(AgentChat, chat_id, populate_existing=True)
            if record is None:
                raise AgentHistoryConflictError("展示提交目标已不存在")
            return record

        return self._execute_sync_write(stage)

    @staticmethod
    def _unique_history_messages(messages: list[dict[str, object]]) -> list[dict[str, object]]:
        """
        规范历史身份，仅归一完全相同的遗留重复，冲突内容原子拒绝。
        """
        result: list[dict[str, object]] = []
        seen: dict[str, dict[str, object]] = {}
        for message in messages:
            identity = message.get("id")
            if not isinstance(identity, str) or not identity:
                raise AgentHistoryConflictError("版本历史消息缺少稳定 wire ID")
            if identity in seen:
                if seen[identity] != message:
                    raise AgentHistoryConflictError("同一 wire ID 对应冲突内容")
                continue
            seen[identity] = message
            result.append(deepcopy(message))
        return result

    @staticmethod
    def _history_receipt(client_turn_id: str, value: dict[str, Any]) -> AgentHistoryReceipt:
        """
        把同一行内的轮次记录投影为不带可变容器的回执。
        """
        return AgentHistoryReceipt(
            client_turn_id=client_turn_id, turn_id=value["turn_id"],
            request_digest=value["request_digest"], state=value["state"],
            message_ids=tuple(value["message_ids"]), commit_revision=value["commit_revision"],
        )

    @classmethod
    def _history_snapshot(cls, chat: AgentChat, turn_ids: tuple[str, ...]) -> AgentHistorySnapshot:
        """
        从实际同一行投影消息、版本和指定回执，不另行读取可变化的 ledger。
        """
        turns = chat.history_turns or {}
        messages = cls._unique_history_messages(chat.display_messages or [])
        return AgentHistorySnapshot(
            version=AgentHistoryVersion(chat.id, chat.session_id, chat.user_id,
                                        chat.display_epoch, chat.display_revision),
            messages_json=json.dumps(messages,
                                     ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            receipts=tuple(cls._history_receipt(key, turns[key]) for key in turn_ids if key in turns),
            summary=AgentHistorySessionSummary(
                client_session_id=chat.client_session_id, title=chat.title,
                channel=chat.channel, source=chat.source, username=chat.username,
                original_chat_id=chat.original_chat_id, message_count=len(messages),
                created_at=chat.created_at, updated_at=chat.updated_at,
            ),
        )

    def stage_history_prepare(self, session_id: str, user_id: str,
                              metadata: Optional[AgentHistorySessionMetadata] = None,
                              *, continue_from: Optional[AgentHistoryVersion] = None) -> AgentHistorySnapshot:
        """
        显式创建或打开版本会话，只提供行实例，不为任何输入发放执行资格。

        在聊天行写入前先锁现有工具回执；孤立回执回收必须等准备事务结束后
        重新检查会话归属，避免存活会话丢失已执行工具的去重依据。
        来源仅补齐缺失字段；按规范 ID 再次打开不能覆盖首次客户端别名及现有渠道。

        :param continue_from: 已授权来源的行身份与版本，只可写入全新会话
        :return: 当前事务准备的历史快照，提交事实由调用方事务保证
        """
        if not session_id or not user_id:
            raise ValueError("准备历史需要规范会话与可信主体")
        if not isinstance(self._db, Session):
            raise RuntimeError("历史准备需要调用方提供同步事务")
        if continue_from is not None:
            return self._stage_channel_continuation(session_id, user_id, metadata, continue_from)
        chat = self.ensure_session(session_id, user_id)
        if chat is None:
            raise AgentHistoryConflictError("准备的会话未能持久化")
        if metadata is not None:
            additions = {key: func.coalesce(getattr(AgentChat, key), value)
                         for key, value in asdict(metadata).items() if value is not None}
            if additions:
                affected = execute_dml(self._db, update(AgentChat).where(
                    AgentChat.id == chat.id, AgentChat.display_epoch == chat.display_epoch,
                ).values(**additions), {"synchronize_session": False})
                if affected != 1:
                    raise AgentHistoryConflictError("准备的会话实例已删除或重建")
                self._db.flush()
                self._db.refresh(chat)
        snapshot = self.stage_history_session(session_id, user_id, ())
        if snapshot is None:
            raise AgentHistoryConflictError("准备的会话未能持久化")
        return snapshot

    def _stage_channel_continuation(
        self, session_id: str, user_id: str, metadata: Optional[AgentHistorySessionMetadata],
        version: AgentHistoryVersion,
    ) -> AgentHistorySnapshot:
        """
        从同一渠道快照生成新的展示与模型上下文，原行、回执和渠道回复地址均保持独立。

        :param session_id: 当前账号下全新 Web 会话标识
        :param user_id: 可信登录账号
        :param metadata: 新建 Web 会话的来源信息
        :param version: 已通过访问检查的渠道快照版本
        :return: 新实例的首个版本，事务提交后可用于下一轮输入
        :raises AgentHistoryConflictError: 来源变化、目标已存在或没有可接续的对话
        """
        if not isinstance(self._db, Session) or metadata is None:
            raise RuntimeError("渠道接续需要独立事务和 Web 会话来源")
        source = self._bound_history(version)
        if source.display_revision != version.revision or source.history_pending_count:
            raise AgentHistoryConflictError("原渠道会话已更新")
        # 与正常准备共用回执锁和唯一键，并发新建失败后不能把来源写入已存在的会话。
        AgentInvocationOper(self._db).lock_session_receipts(user_id, session_id)
        if self.get(session_id) is not None:
            raise AgentHistoryConflictError("接续目标必须是新会话")
        display, context = self._channel_dialogue(self._unique_history_messages(source.display_messages or []))
        if not display:
            raise AgentHistoryConflictError("原渠道没有可接续的正文")
        now = self._now()
        chat = AgentChat(
            session_id=session_id, user_id=user_id, **asdict(metadata),
            history_key=self._history_key(session_id, user_id), history_protected=True, display_revision=1,
            title=self._normalize_title(source.title, display), preview=self._normalize_preview(display),
            display_messages=display, agent_messages=context, message_count=len(display), created_at=now, updated_at=now,
        )
        self._db.add(chat)
        self._db.flush()
        return self._history_snapshot(chat, ())

    @staticmethod
    def _channel_dialogue(messages: list[dict[str, object]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """
        按可见正文重建 LangChain 历史，避免把工具、附件、控制消息和系统指令交给新主体。

        :param messages: 原渠道的展示行，顺序与用户查看时一致
        :return: 具有新消息身份的展示行和可反序列化的普通对话
        """
        display = []
        context = []
        for row in messages:
            role, text = row.get("role"), row.get("content")
            if role not in ("user", "assistant") or not isinstance(text, str) or not text.strip():
                continue
            identity = str(uuid4())
            display.append({"id": identity, "role": role, "content": text, "createdAt": row.get("createdAt") or 0})
            kind = "human" if role == "user" else "ai"
            context.append({"type": kind, "data": {"type": kind, "content": text, "id": identity}})
        return display, context

    def stage_history_admission(
        self, version: AgentHistoryVersion, client_turn_id: str, request_digest: str,
    ) -> AgentHistoryAdmission:
        """
        仅在捕获的原行与 epoch 接纳输入，删除重建后迟到 POST 不能重新取得资格。
        """
        if not version.user_id or str(UUID(client_turn_id)) != client_turn_id:
            raise ValueError("历史准入需要原认证主体及规范 UUID")
        if re.fullmatch(r"[0-9a-f]{64}", request_digest) is None:
            raise ValueError("历史准入需要规范 SHA-256 输入摘要")
        chat = self._bound_history(version)
        if not chat.history_protected:
            raise AgentHistoryConflictError("输入准入必须先显式准备版本会话")
        turns = deepcopy(chat.history_turns or {})
        prior = turns.get(client_turn_id)
        if prior is not None:
            if prior["request_digest"] != request_digest:
                raise AgentHistoryConflictError("输入身份已绑定另一组执行参数")
            return AgentHistoryAdmission(self._history_snapshot(chat, (client_turn_id,)),
                                         self._history_receipt(client_turn_id, prior), False)
        turns[client_turn_id] = {
            "turn_id": str(uuid4()), "request_digest": request_digest, "state": "accepted",
            "message_ids": [], "commit_revision": None, "output_digest": None,
        }
        # 准入与展示变更共用 revision，避免旧快照在保护开启的同时绕过条件写。
        chat = self._stage_display(chat, self._unique_history_messages(chat.display_messages or []), turns=turns)
        snapshot = self._history_snapshot(chat, (client_turn_id,))
        return AgentHistoryAdmission(snapshot, snapshot.receipts[0], True)

    def stage_history_session(
        self, session_id: str, user_id: str, turn_ids: tuple[str, ...],
    ) -> Optional[AgentHistorySnapshot]:
        """
        对协商 v2 的实际会话惰性开启保护，不创建缺失行或按用户名推断归属。

        首次读取只在原版本上归一重复消息并开启保护，保留列表排序、清理时间和原摘要。

        :param session_id: 规范会话标识
        :param user_id: 已认证的会话所有者标识
        :param turn_ids: 需要读取回执的客户端轮次标识
        :return: 同行历史快照，找不到对应会话时返回 None
        :raises AgentHistoryWriteConflictError: 读取后有并发更新或会话被删除重建
        """
        if not user_id or not session_id or len(turn_ids) > 100 or len(set(turn_ids)) != len(turn_ids):
            raise ValueError("历史读取需要精确主体、会话及至多 100 个独立轮次")
        if not isinstance(self._db, Session):
            raise RuntimeError("历史保护需要调用方提供同步事务")
        chat = self._history_session(session_id, user_id)
        # 渠道用户号即使与登录账号相同也不是 Web 归属，仅可经管理员只读快照查看。
        if chat is None or (chat.channel and chat.channel not in {
            NotificationChannel.Web.value, NotificationChannel.WebAgent.value,
        }):
            return None
        if not chat.history_protected:
            messages = self._unique_history_messages(chat.display_messages or [])
            affected = execute_dml(self._db, update(AgentChat).where(
                AgentChat.id == chat.id, AgentChat.display_epoch == chat.display_epoch,
                AgentChat.display_revision == chat.display_revision,
            ).values(
                history_protected=True, history_key=self._history_key(session_id, user_id),
                display_revision=chat.display_revision + 1, display_messages=messages, message_count=len(messages),
            ), {"synchronize_session": False})
            if affected != 1:
                raise AgentHistoryWriteConflictError("开启历史保护时会话已变化，请重新读取")
            self._db.refresh(chat)
        return self._history_snapshot(chat, turn_ids)

    def view_history_session(self, session_id: str) -> Optional[AgentHistorySnapshot]:
        """
        按旧版详情的会话选取顺序读取展示快照，保留渠道写入原有的版本与保护状态。

        :param session_id: 调用方已通过管理员授权的规范会话标识
        :return: 不含轮次回执的同行快照，缺失时为 None
        """
        chat = self.get(session_id)
        return self._history_snapshot(chat, ()) if chat is not None else None

    def read_history(self, version: AgentHistoryVersion, turn_ids: tuple[str, ...]) -> AgentHistorySnapshot:
        """
        精确读取原行实例；最多查询 100 个输入，不静默截断未知项。
        """
        if len(turn_ids) > 100 or len(set(turn_ids)) != len(turn_ids):
            raise ValueError("轮次查询最多 100 项且不能重复")
        chat = self._bound_history(version)
        return self._history_snapshot(chat, turn_ids)

    def _bound_history(self, version: AgentHistoryVersion) -> AgentChat:
        """
        读取捕获的行与 epoch，不按字符串 ensure，从而阻止删除后的迟到复活。
        """
        if not isinstance(self._db, Session):
            raise RuntimeError("历史操作需要调用方提供同步事务")
        chat: Optional[AgentChat] = self._db.execute(select(AgentChat).where(
            AgentChat.id == version.chat_id, AgentChat.display_epoch == version.epoch,
            AgentChat.session_id == version.session_id, AgentChat.user_id == version.user_id,
        ).execution_options(populate_existing=True)).scalar_one_or_none()
        if chat is None:
            raise AgentHistoryConflictError("历史实例已删除、重建或主体不匹配")
        return chat

    def stage_history_commit(
        self, version: AgentHistoryVersion, client_turn_id: str, request_digest: str,
        messages: list[dict[str, object]],
    ) -> AgentHistorySnapshot:
        """
        以纯追加操作提交已准入输入，回执与消息在同一条件更新中生效。
        """
        normalized = self._unique_history_messages(messages)
        commit = AgentHistoryTurnCommit(client_turn_id, request_digest,
                                        tuple(str(message["id"]) for message in normalized))
        return self.stage_history_commits(version, (commit,), normalized)

    def stage_history_commits(
        self, version: AgentHistoryVersion, commits: tuple[AgentHistoryTurnCommit, ...],
        messages: list[dict[str, object]], *,
        replacements: tuple[AgentHistoryMessageReplacement, ...] = (),
    ) -> AgentHistorySnapshot:
        """
        单条 CAS 原子提交目标完整替换、追加展示及输入回执，重入不复活用户删改。

        :param version: 原准入绑定的实例，目标替换必须仍处于捕获的展示版本
        :param commits: 一至一百个已准入输入的独立映射
        :param messages: 覆盖全部映射的最终展示，包含完整替换结果
        :param replacements: 既有目标的原对象和完整新对象，不接受重复或无归属目标
        :return: 全部操作提交后的同行快照
        :raises AgentHistoryConflictError: 目标、实例、版本、输入或提交映射发生冲突
        """
        identities = tuple(commit.client_turn_id for commit in commits)
        if not commits or len(commits) > 100 or len(set(identities)) != len(identities):
            raise ValueError("一次提交需要 1 至 100 个不重复输入")
        chat = self._bound_history(version)
        turns = deepcopy(chat.history_turns or {})
        normalized = self._unique_history_messages(messages)
        by_id = {message["id"]: message for message in normalized}
        replacement_by_id = {item.message_id: item for item in replacements}
        if len(replacement_by_id) != len(replacements):
            raise AgentHistoryConflictError("同一次提交不能重复替换目标")
        for identity, item in replacement_by_id.items():
            replacement_message = json.loads(item.replacement_message_json)
            if replacement_message != by_id.get(identity):
                raise AgentHistoryConflictError("替换描述必须与本批完整展示一致")
        referenced: set[str] = set()
        new_ids: set[str] = set()
        for commit in commits:
            referenced.update(commit.message_ids)
            if not self._stage_turn_receipt(chat, turns, commit, by_id, replacement_by_id):
                continue
            new_ids.update(commit.message_ids)
        if referenced != set(by_id):
            raise AgentHistoryConflictError("提交展示存在无归属行或映射缺失")
        if not set(replacement_by_id).issubset(referenced):
            raise AgentHistoryConflictError("替换目标没有归属本批输入")
        if not new_ids:
            return self._history_snapshot(chat, identities)
        active_replacements = {
            key: value for key, value in replacement_by_id.items() if key in new_ids
        }
        if active_replacements and chat.display_revision != version.revision:
            raise AgentHistoryConflictError("目标展示版本已变化，请重新读取")
        previous = self._unique_history_messages(chat.display_messages or [])
        previous_by_id = {str(message["id"]): message for message in previous}
        self._guard_retired_history_ids(chat.history_turns or {}, new_ids, set(previous_by_id))
        for identity, item in active_replacements.items():
            if (identity not in previous_by_id
                    or previous_by_id[identity] != json.loads(item.expected_message_json)):
                raise AgentHistoryConflictError("目标已修改或删除，不能覆盖新的展示")
        replaced = [
            deepcopy(by_id[message["id"]]) if message["id"] in active_replacements else message
            for message in previous
        ]
        appended = [message for message in normalized
                    if message["id"] in new_ids and message["id"] not in active_replacements]
        combined = self._unique_history_messages(replaced + appended)
        from app.domain.chat import merge_choice_state

        identities_to_keep = {message["id"] for message in combined}
        combined = [message for message in merge_choice_state(previous, combined)
                    if message.get("id") in identities_to_keep]
        chat = self._stage_display(chat, combined, turns=turns)
        return self._history_snapshot(chat, identities)

    @staticmethod
    def _guard_retired_history_ids(
        turns: dict[str, Any], appended_ids: set[str], existing_ids: set[str],
    ) -> None:
        """
        拒绝新输入借纯追加复活已提交但被显式删除的消息。

        仍存在的首次选择回显可由反馈和执行共同引用；完整替换的目标存在及版本条件
        另行验证。这里只限制已提交回执仍保存但展示中已经没有的旧身份，不按正文去重。

        :param turns: 暂存本批回执变更前，数据库实际保存的完整输入回执
        :param appended_ids: 本次尚未提交输入涉及的消息身份，不包含仅重入的旧输入
        :param existing_ids: 本事务实际读取到的当前展示身份
        :raises AgentHistoryConflictError: 新输入试图重新追加已经删除的旧消息身份
        """
        committed_ids = {
            identity for receipt in turns.values() if receipt["state"] == "committed"
            for identity in receipt["message_ids"]
        }
        if (appended_ids - existing_ids) & committed_ids:
            raise AgentHistoryConflictError("已删除的已提交消息不能由新输入重新追加，请使用新的消息身份")

    @staticmethod
    def _stage_turn_receipt(
        chat: AgentChat, turns: dict[str, Any], commit: AgentHistoryTurnCommit,
        by_id: dict[object, dict[str, object]],
        replacements: dict[str, AgentHistoryMessageReplacement],
    ) -> bool:
        """
        仅按原请求及原输出摘要判断重入，不以当前展示是否仍有原消息猜幂等。
        """
        receipt = turns.get(commit.client_turn_id)
        if receipt is None or receipt["request_digest"] != commit.request_digest:
            raise AgentHistoryConflictError("没有匹配的持久化输入准入")
        if (not commit.message_ids or len(set(commit.message_ids)) != len(commit.message_ids)
                or any(identity not in by_id for identity in commit.message_ids)):
            raise AgentHistoryConflictError("输入提交映射为空、重复或缺少展示行")
        output: dict[str, object] = {"message_ids": commit.message_ids, "messages": [by_id[key] for key in commit.message_ids]}
        expected_targets = {
            key: json.loads(replacements[key].expected_message_json)
            for key in commit.message_ids if key in replacements
        }
        if expected_targets:
            output["expected_targets"] = expected_targets
        output_digest = hashlib.sha256(json.dumps(
            output, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        if receipt["state"] == "committed":
            if receipt["output_digest"] != output_digest:
                raise AgentHistoryConflictError("已提交轮次不能绑定不同展示结果")
            return False
        receipt.update(state="committed", message_ids=list(commit.message_ids),
                       commit_revision=chat.display_revision + 1, output_digest=output_digest)
        return True

    def stage_history_replace(
        self, version: AgentHistoryVersion, messages: list[dict[str, object]],
        *, title: Optional[str] = None,
    ) -> AgentHistorySnapshot:
        """
        以用户实际读取的版本替换完整展示和显式标题，旧版本冲突不自动重放。

        :param title: None 保留原标题，显式空白按本次新展示生成默认标题
        """
        chat = self._bound_history(version)
        if chat.display_revision != version.revision:
            raise AgentHistoryConflictError("展示版本已变化，请重新读取")
        from app.domain.chat import merge_choice_state

        explicit = self._unique_history_messages(messages)
        identities = {message["id"] for message in explicit}
        merged = merge_choice_state(chat.display_messages or [], explicit)
        # v2 已比较用户读取版本，明确省略的行就是删除；只保护仍保留行的首次选择。
        normalized = [message for message in merged if message.get("id") in identities]
        normalized_title = self._normalize_title(title, normalized) if title is not None else None
        chat = self._stage_display(chat, normalized, title=normalized_title, preserve_title=title is None)
        return self._history_snapshot(chat, ())

    async def async_list_by_page(
        self,
        page: int = 1,
        count: int = 30,
        user_id: Optional[str] = None,
        username: Optional[str] = None,
    ) -> list[AgentChat]:
        """
        异步分页获取 Agent 会话历史。
        """
        return await self._execute_async_query(
            lambda session: AgentChat.async_list_by_page(
                session,
                page=page,
                count=count,
                user_id=user_id,
                username=username,
            )
        )

    async def async_delete(
        self, session_id: str, user_id: Optional[str] = None
    ) -> bool:
        """
        异步删除 Agent 会话历史。
        """
        async def stage(session: AsyncSession) -> bool:
            """
            在同一事务删除会话和已确认回执，保留未知写入的恢复依据。
            """
            return await AgentChatOper(session).async_stage_delete(session_id, user_id)

        return await self._execute_async_write(stage)

    def delete_by_id(self, chat_id: int) -> None:
        """
        在同一事务按主键删除一条 Agent 会话，最后一条所属聊天行才回收已确认回执。
        """
        def stage(session: Session) -> None:
            """
            先锁回执并重查其他聊天归属，再删除目标单行，不波及存活的遗留重复行。
            """
            chat = AgentChat.get(session, chat_id)
            if chat is None:
                return
            if chat.user_id is not None:
                AgentInvocationOper(session).stage_delete_session(
                    chat.user_id, chat.session_id, excluded_chat_id=chat.id,
                )
            session.delete(chat)

        self._execute_sync_write(stage)

    async def async_stage_delete(
        self,
        session_id: str,
        user_id: Optional[str] = None,
    ) -> bool:
        """
        暂存单条 Agent 会话删除并 flush，无其他所属行时回收终态回执，不提交请求事务。
        """
        if not isinstance(self._db, AsyncSession):
            raise RuntimeError("Agent 会话暂存删除需要调用方提供 AsyncSession")
        chat = await self.async_get(session_id=session_id, user_id=user_id)
        if not chat:
            return False
        if chat.user_id is not None:
            locked = await self._db.execute(session_receipt_lock(chat.user_id, chat.session_id))
            locked.scalars().all()
            await self._db.execute(
                terminal_session_delete(chat.user_id, chat.session_id, excluded_chat_id=chat.id)
            )
        await self._db.delete(chat)
        await self._db.flush()
        return True

    @staticmethod
    def to_summary(chat: AgentChat) -> dict[str, Any]:
        """
        转换为历史会话摘要。
        """
        return {
            "id": chat.id,
            "session_id": chat.session_id,
            "client_session_id": chat.client_session_id,
            "title": chat.title,
            "channel": chat.channel,
            "source": chat.source,
            "user_id": chat.user_id,
            "username": chat.username,
            "original_chat_id": chat.original_chat_id,
            "message_count": chat.message_count or 0,
            "created_at": chat.created_at,
            "updated_at": chat.updated_at,
        }

    @classmethod
    def to_detail(cls, chat: AgentChat) -> dict[str, Any]:
        """
        转换为历史会话详情。
        """
        data = cls.to_summary(chat)
        data["messages"] = chat.display_messages or []
        return data
