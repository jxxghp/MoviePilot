"""
外部消息接入、会话管理、交互路由与智能体调用编排。
"""

import asyncio
import base64
import json
import mimetypes
import re
import threading
import time
import unicodedata
import uuid
from collections.abc import Mapping
from concurrent.futures import CancelledError as FutureCancelledError
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Protocol, Tuple, Union
from urllib.parse import unquote, urlparse

import app.application.messaging.channel as channel_platform
from app.application.agent import (
    get_running_agent_manager,
    is_audio_input_available,
    supports_image_input,
    transcribe_audio,
)
from app.application.messaging import router as interaction_router
from app.application.messaging.ingress import claim_verified_event
from app.application.messaging.interaction import (
    InteractionContext,
    InteractionDispatch,
    interaction_key,
    scoped_interaction,
)
from app.application.messaging.interaction.agent import (
    agent_interaction_manager,
    is_agent_learning_command,
    parse_agent_choice_callback,
)
from app.application.messaging.media import media_interaction_manager
from app.application.messaging.message import scoped_message_reply
from app.application.messaging.plugin import PluginInputInteractionHandler
from app.application.messaging.session import MessageSessionService
from app.application.messaging.site import site_interaction_manager
from app.application.messaging.skill import SkillInteractionHandler, skill_interaction_manager
from app.application.messaging.subscribe import subscribe_interaction_manager
from app.application.notification import channel_interaction_is_enabled, get_notification_configs
from app.application.security.authorization import (
    ChannelAuthorizationService,
    get_channel_authorization,
    scoped_admission,
)
from app.chain.base import ChainBase
from app.chain.interaction import MediaInteractionChain as _MediaInteractionChain
from app.chain.site import SiteChain
from app.chain.subscribe.facade import SubscribeChain
from app.chain.system import SystemChain
from app.chain.transfer.facade import TransferChain
from app.domain.admission import AdmissionProof
from app.domain.authorization import has_web_agent_permission
from app.runtime.log import logger
from app.runtime.loop import main_loop_registry
from app.runtime.tasks import get_task_registry
from app.schemas.message import IncomingMessage, Message, MessageAttachmentRead
from app.schemas.notification import ChannelCapabilityManager
from app.schemas.types import EventType, MessageType, NotificationChannel

if TYPE_CHECKING:
    from app.application.security.user import UserSnapshot
    from app.schemas.system import NotificationConf


def _agent_interaction_parameters(
        userid: Union[str, int], channel: NotificationChannel, source: str, chat_id: Optional[str],
) -> dict[str, Any]:
    """
    将有明确会话的交互地址传给 Agent 队列，兼容没有会话地址的老入口。
    """
    address = interaction_key(userid, channel, source, chat_id)
    return {"interaction_address": address} if address.conversation or address.thread else {}

class MessageResponsePort(Protocol):
    """
    消息链读取附件所需的最小同步 HTTP 响应契约。

    :ivar content: 远程附件的原始字节内容
    :ivar headers: 附件响应头，用于判断媒体类型及编码
    """

    content: bytes
    headers: Mapping[str, str]

    def close(self) -> None:
        """
        释放响应与连接资源。
        """
        ...


class MessageHttpPort(Protocol):
    """
    消息链读取远程附件所需的同步 GET 端口。
    """

    def get(self, url: str, *, timeout: int) -> Optional[MessageResponsePort]:
        """
        读取附件响应，并保留无响应与有响应两态。

        :param url: 远程图片或音频附件的完整地址
        :param timeout: 请求超时秒数
        :return: 原始附件响应，未取得响应时为 None；调用方读取后负责关闭
        """
        ...


_message_http_lock = threading.RLock()
_message_http_port: Optional[MessageHttpPort] = None


def configure_message_http_port(http: MessageHttpPort) -> Optional[MessageHttpPort]:
    """
    由启动组合根装配消息附件 HTTP 端口，并返回旧实现。
    """
    global _message_http_port
    with _message_http_lock:
        previous = _message_http_port
        _message_http_port = http
        return previous


def reset_message_http_port(http: Optional[MessageHttpPort] = None) -> None:
    """
    恢复指定消息 HTTP 端口；省略参数时回到未装配状态。
    """
    global _message_http_port
    with _message_http_lock:
        _message_http_port = http


def _message_http_snapshot() -> MessageHttpPort:
    """
    读取消息 HTTP 端口快照，未装配时稳定失败。
    """
    with _message_http_lock:
        http = _message_http_port
    if http is None:
        raise RuntimeError("消息附件 HTTP 端口尚未由启动组合根装配")
    return http


def _read_message_http(
    url: str,
    *,
    timeout: int = 30,
) -> tuple[Optional[bytes], Mapping[str, str]]:
    """
    读取远程消息附件并在复制所需字段后立即释放响应。
    """
    response = _message_http_snapshot().get(url, timeout=timeout)
    if response is None:
        return None, {}
    try:
        return response.content or None, dict(response.headers)
    finally:
        try:
            response.close()
        except Exception as err:
            logger.debug(f"释放消息附件响应失败：{str(err)}")


class MessageChain(ChainBase):
    """
    外来消息处理链
    """

    _ai_prefix = "/ai"
    _no_ai_prefix = "/noai"
    _agent_access_denied = "当前账号未授权使用 AI 助手，请联系管理员。"
    # 用户会话信息按渠道、接入源与用户组合键隔离，旧直接调用保留原始键。
    _user_sessions: Dict[Union[str, int], tuple[str, datetime]] = {}
    # 会话超时时间（分钟）
    _session_timeout_minutes: int = 24 * 60

    @staticmethod
    def _schedule_agent_session_clear(session_id: str, userid: Union[str, int]) -> None:
        """
        异步调度 Agent 会话清理，避免同步消息链阻塞在模型资源释放上。
        """
        if not session_id:
            return
        manager = get_running_agent_manager()
        if manager is None:
            return
        clear_task = None
        try:
            clear_task = manager.clear_session(
                session_id=session_id, user_id=str(userid)
            )
            get_task_registry().submit_threadsafe(
                clear_task,
                loop=main_loop_registry.require(),
                owner="chain.message.agent_session_clear",
            )
        except Exception as e:
            if clear_task:
                clear_task.close()
            logger.warning(f"调度清理智能体会话失败: {e}")

    def _cleanup_expired_user_sessions(self, current_time: datetime) -> None:
        """
        清理超过复用窗口的用户会话映射，并同步释放旧 Agent 实例。
        """
        self._message_session_service().cleanup(current_time)

    def _message_session_service(self) -> MessageSessionService:
        """
        用类级兼容映射构建可测试的用户会话服务。
        """
        def expired(session_id: str, user_key: Union[str, int]) -> None:
            """
            映射键只隔离入口，会话回收仍使用真正的渠道用户身份。
            """
            user_id = user_key
            if isinstance(user_key, str) and user_key.startswith("message:"):
                try:
                    identity = json.loads(user_key.removeprefix("message:"))
                    if isinstance(identity, list) and len(identity) == 3 and isinstance(identity[2], str):
                        user_id = identity[2]
                except ValueError:
                    pass
            self._schedule_agent_session_clear(session_id, user_id)

        return MessageSessionService(
            sessions=self._user_sessions,
            timeout_minutes=self._session_timeout_minutes,
            expired_handler=expired,
        )

    def _plugin_input_interaction_handler(self) -> PluginInputInteractionHandler:
        """
        构造使用当前 Chain 消息与事件端口的插件输入处理器。
        """
        return PluginInputInteractionHandler(
            messenger=self,
            event_publisher=self.eventmanager,
        )

    @dataclass
    class _ProcessingStatus:
        """
        保存回复处理中状态所需的渠道、消息和会话定位信息。

        :param channel: 需要显示处理状态的通知渠道
        :param source: 渠道接入来源标识
        :param userid: 接收状态反馈的用户标识，None 表示未提供
        :param message_id: 用于关联或更新的原消息标识，None 表示未提供
        :param chat_id: 会话或群聊标识，None 表示使用渠道默认定位
        :param metadata: 渠道扩展上下文，None 在序列化时转换为空字典
        """

        channel: NotificationChannel
        source: str
        userid: Optional[Union[str, int]] = None
        message_id: Optional[Union[str, int]] = None
        chat_id: Optional[Union[str, int]] = None
        metadata: Optional[Dict[str, Any]] = None

        def to_dict(self) -> Dict[str, Any]:
            """
            转换为模块接口可安全传递的普通字典。
            """
            return {
                "channel": self.channel.value,
                "source": self.source,
                "userid": self.userid,
                "message_id": self.message_id,
                "chat_id": self.chat_id,
                "metadata": self.metadata or {},
            }

    def process(self, body: Any, form: Any, args: Any) -> None:
        """
        保留公开 HTTP 回调，并按当前配置固定宿主解析 owner；旧插件结果不产生可信证明。
        """
        if get_channel_authorization() is None or self.stop_state.is_system_stopped:
            logger.warning("HTTP 渠道入口未就绪或已停机，消息未处理")
            return
        args = dict(args or {})
        args.pop("_authenticated_sdk", None)
        source = args.get("source")
        info = self._parse_http_message(source, body, form, args)
        if not info or info.channel in {NotificationChannel.Web, NotificationChannel.WebAgent}:
            logger.info(f"HTTP 渠道未产生有效外部消息：source={source}")
            return
        self.process_incoming(info, source)

    def _parse_http_message(self, source: str | None, body: Any, form: Any, args: Any) -> IncomingMessage | None:
        """
        从注册表选择规范宿主解析器；省略来源的旧回调只接受唯一解析结果。
        """
        current = [config for config in get_notification_configs() if source is None or config.name == source]
        configs = [config for config in current if config.interaction_enabled is not False]
        if source is not None and current and not configs:
            logger.warning(f"HTTP 渠道入口拒绝：reason=interaction_disabled, source={source}")
            return None
        owners = {platform.module_id: platform for config in configs
                  if (platform := channel_platform.platform_catalog().get(config.type or "")) is not None}
        if not owners:
            info = self.run_module("message_parser", source=source, body=body, form=form, args=args)
            if isinstance(info, IncomingMessage):
                info._admission_proof = None
                return info
            return None
        candidates = []
        for owner, platform in owners.items():
            info = self.run_module("message_parser", _host_module=owner, source=source, body=body, form=form, args=args)
            if isinstance(info, IncomingMessage) and info.channel and info.channel.value == platform.channel:
                matches = [config for config in configs if config.name == info.source and config.type == platform.provider]
                if len(matches) == 1:
                    candidates.append(info)
        if len(candidates) > 1:
            logger.warning(f"HTTP 渠道入口拒绝：reason=ambiguous_connection, source={source}")
        return candidates[0] if len(candidates) == 1 else None

    def process_platform_payload(
        self, body: bytes, source: str, channel: NotificationChannel, connection_id: str,
        provider: str | None = None, identity_namespace: str | None = None,
        parser_owner: str | None = None, policy_revision: int | None = None,
    ) -> None:
        """
        复核宿主 SDK 的冻结身份及明确解析 owner，再独立执行通用授权。
        """
        if self.stop_state.is_system_stopped:
            logger.warning(f"SDK 入站未处理：reason=stopping, source={source}")
            return
        try:
            config = ChannelAuthorizationService.notification(channel.value, source, connection_id=connection_id)
            platform = channel_platform.platform_for_channel(channel.value, provider=config.type)
            if (
                get_channel_authorization() is None or provider != config.type
                or identity_namespace != (config.identity_namespace or config.id)
                or parser_owner != platform.module_id
                or policy_revision != (config.interaction_policy.revision if config.interaction_policy else 0)
            ):
                raise PermissionError("SDK 连接身份、解析 owner 或策略版本已改变")
        except (PermissionError, ValueError):
            logger.warning(f"SDK 入站拒绝：reason=identity_or_revision_changed, source={source}")
            return
        info = self.run_module(
            "message_parser", _host_module=platform.module_id, source=source, body=body, form=None,
            args={"_authenticated_sdk": True},
        )
        if not isinstance(info, IncomingMessage) or info.channel != channel or info.source != source:
            logger.warning(f"SDK 入站未处理：reason=parser_rejected, source={source}")
            return
        policy = config.interaction_policy
        if info.userid is None:
            logger.warning(f"SDK 入站未处理：reason=actor_missing, source={source}")
            return
        try:
            channel_platform.resolve_actor_ids(channel.value, str(info.userid), provider=config.type)
        except ValueError:
            logger.warning(f"SDK 入站未处理：reason=invalid_actor, source={source}")
            return
        group = platform.conversation(str(info.chat_id)) if info.chat_id and info.conversation_type == "group" else None
        proof = AdmissionProof(
            config.id, policy.revision if policy else 0, str(info.userid), group, time.time() + 60,
            private=info.conversation_type == "private", provider=config.type,
            identity_namespace=config.identity_namespace or config.id, ingress_source="authenticated_sdk",
        )
        info._admission_proof = proof
        if policy and (policy.admission_rules or policy.auto_download_rules) and not claim_verified_event(proof, sha256(body).hexdigest()):
            return
        self.process_incoming(info, verified_event_claimed=True)

    def process_incoming(
        self, info: IncomingMessage, fallback_source: Optional[str] = None, *, verified_event_claimed: bool = False,
    ) -> None:
        """
        处理适配器解析结果，仅受验证的 SDK 入口传递当前会话的参考文本。
        """
        source = str(info.source or fallback_source or "")
        channel = info.channel
        if channel is None:
            logger.warning("消息缺少有效通知渠道：source=%s", source)
            return
        userid = info.userid
        # 用户名（当渠道未提供公开用户名时，回退为 userid 的字符串，避免后续类型校验异常）
        username = (
            str(info.username) if info.username not in (None, "") else str(userid)
        )
        if userid is None or userid == "":
            logger.debug(f"未识别到用户ID：{source}")
            return

        text = str(info.text).strip() if info.text else ""
        images = info.images
        audio_refs = info.audio_refs
        files = info.files
        # 结构化按钮回调数据，优先于 CALLBACK: 文本前缀
        callback_data = (
            str(info.callback_data).strip()
            if info.callback_data
            else None
        )
        if not text and not callback_data and not images and not audio_refs and not files:
            logger.debug(f"未识别到消息内容：：{source}")
            return

        original_message_id = info.message_id
        original_chat_id = info.chat_id
        reply_to_message_id = info.reply_to_message_id

        proof = getattr(info, "_admission_proof", None)
        if isinstance(proof, AdmissionProof) and not verified_event_claimed and not claim_verified_event(proof, original_message_id):
            return
        conversation_context = info._conversation_context if verified_event_claimed else ()
        with scoped_admission(proof if isinstance(proof, AdmissionProof) else None):
            self.handle_message(
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                is_channel_admin=info.is_channel_admin,
                text=text,
                original_message_id=original_message_id,
                original_chat_id=original_chat_id,
                reply_to_message_id=reply_to_message_id,
                images=images,
                audio_refs=audio_refs,
                files=files,
                callback_data=callback_data,
                conversation_type=getattr(info, "conversation_type", "unknown"),
                conversation_context=conversation_context,
                **({"thread_id": info.thread_id} if getattr(info, "thread_id", None) else {}),
            )

    @scoped_message_reply
    @scoped_interaction
    def handle_message(
            self,
            channel: NotificationChannel,
            source: str,
            userid: Union[str, int],
            username: str,
            text: Optional[str],
            original_message_id: Optional[Union[str, int]] = None,
            original_chat_id: Optional[str] = None,
            images: Optional[List[IncomingMessage.MessageImage]] = None,
            audio_refs: Optional[List[str]] = None,
            files: Optional[List[IncomingMessage.MessageAttachment]] = None,
            reply_to_message_id: Optional[Union[str, int]] = None,
            is_channel_admin: Optional[bool] = None,
            callback_data: Optional[str] = None,
            conversation_type: str = "unknown",
            thread_id: Optional[str] = None,
            conversation_context: tuple[str, ...] = (),
    ) -> None:
        """
        识别消息内容并执行对应操作。

        外部渠道中以 ASCII 标点或符号开头的纯文本优先交给插件，避免验证码等插件输入被
        智能体拦截或写入普通消息历史；斜杠命令和 Web 聊天仍按原路由处理。

        :param conversation_context: 认证 SDK 消息的会话前文，只传给 Agent 路由
        """
        if not channel_interaction_is_enabled(channel, source):
            return
        text = text or ""
        images = IncomingMessage.MessageImage.normalize_list(images)
        is_special_plugin_text = (
            channel not in {NotificationChannel.Web, NotificationChannel.WebAgent}
            and not any((images, audio_refs, files, callback_data))
            and self._is_special_plugin_text(text)
        )
        if self._handle_channel_authorization(
                channel, source, userid, username, text, callback_data,
                allow_plugin_input=is_special_plugin_text,
                has_agent_input=bool(images or audio_refs or files),
                original_chat_id=original_chat_id, conversation_type=conversation_type,
        ) or (
            audio_refs and not self._ensure_agent_chat_available(
                channel, source, userid, username, original_chat_id,
            )
        ):
            return

        normalized_callback = self._normalize_callback_data(text, callback_data)

        processing_status = None
        processing_finish_deferred = False
        try:
            authorization = get_channel_authorization()
            channel_managed = authorization is not None and channel not in {NotificationChannel.Web, NotificationChannel.WebAgent}
            if channel_managed and authorization is not None:
                is_channel_admin = authorization.is_admin(channel.value, source, str(userid))

            # 语音输入只用于转写为文本，不默认改变回复形式。
            has_audio_input = bool(audio_refs)
            if audio_refs:
                transcript = self._transcribe_audio_refs(audio_refs, channel, source)
                merged_parts = []
                seen_parts = set()
                for item in [text.strip() if text else "", transcript or ""]:
                    normalized = item.strip()
                    if not normalized or normalized in seen_parts:
                        continue
                    seen_parts.add(normalized)
                    merged_parts.append(normalized)
                text = "\n".join(merged_parts).strip()
                if not text:
                    self.post_message(
                        Message(
                            channel=channel,
                            source=source,
                            userid=userid,
                            username=username,
                            title="语音识别失败，请稍后重试",
                            save_history=False, original_chat_id=original_chat_id,
                        )
                    )
                    return

            if self._handle_secret_confirmation_control(
                    channel=channel,
                    source=source,
                    userid=userid,
                    username=username,
                    is_channel_admin=is_channel_admin,
                    text=text,
                    original_message_id=original_message_id,
                    original_chat_id=original_chat_id,
                    images=images,
                    audio_refs=audio_refs,
                    files=files,
                    has_audio_input=has_audio_input,
            ):
                return

            interaction_context = InteractionContext(
                channel=channel,
                source=source,
                user_id=userid,
                username=username,
                original_message_id=original_message_id,
                original_chat_id=original_chat_id,
                is_channel_admin=is_channel_admin,
                conversation_context=conversation_context,
            )

            is_non_admin_web = (
                channel in {NotificationChannel.Web, NotificationChannel.WebAgent}
                and is_channel_admin is False
            )

            if is_special_plugin_text and not is_non_admin_web:
                # 插件验证码等专用输入不进入 Agent、普通历史或传统命令路由。
                self._dispatch_plugin_text(interaction_context, text, reply_to_message_id)
                return

            member_result = self._handle_channel_member_message(
                interaction_context, text, normalized_callback, images, files, has_audio_input,
            ) if channel_managed else None
            if member_result is not None:
                processing_finish_deferred = member_result
                return

            if (not channel_managed or is_channel_admin) and not is_non_admin_web and self._plugin_input_interaction_handler().handle_text(
                    context=interaction_context,
                    text=text,
                    reply_to_message_id=reply_to_message_id,
                    images=images,
                    audio_refs=audio_refs,
                    files=files,
                    has_audio_input=has_audio_input,
            ):
                return

            is_agent_message = self._is_agent_message(
                context=interaction_context,
                text=text,
                callback_data=normalized_callback,
                images=images,
                files=files,
                has_audio_input=has_audio_input,
            )

            # 回调消息不写入普通用户消息历史
            if normalized_callback is None and not is_agent_message:
                self._record_user_message(
                    channel=channel,
                    source=source,
                    userid=userid,
                    username=username,
                    text=text,
                )

            if not is_agent_message:
                processing_status = self._mark_message_processing_started(
                    channel=channel,
                    source=source,
                    userid=userid,
                    original_message_id=original_message_id,
                    original_chat_id=original_chat_id,
                    text=text,
                )

            processing_finish_deferred = self._handle_message_core(
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                is_channel_admin=is_channel_admin,
                text=text,
                original_message_id=original_message_id,
                original_chat_id=original_chat_id,
                reply_to_message_id=reply_to_message_id,
                images=images,
                audio_refs=audio_refs,
                files=files,
                has_audio_input=has_audio_input,
                processing_status=processing_status,
                callback_data=normalized_callback,
                conversation_context=conversation_context,
                **({"thread_id": thread_id} if thread_id else {}),
            ) is True
        finally:
            if not processing_finish_deferred:
                self._mark_message_processing_finished(
                    channel=channel,
                    source=source,
                    userid=userid,
                    status=processing_status,
                    original_message_id=original_message_id,
                    original_chat_id=original_chat_id,
                )

    def _dispatch_plugin_text(
        self, context: InteractionContext, text: str, reply_to_message_id: Optional[Union[str, int]],
    ) -> None:
        """
        将插件专用文本优先投递给活动输入会话，无会话时广播原有用户消息事件。

        :param context: 本次消息的渠道、发送者及会话信息
        :param text: 已确认以 ASCII 标点或符号开头的原始纯文本
        :param reply_to_message_id: 回复目标，用于匹配插件输入会话
        """
        if self._plugin_input_interaction_handler().handle_text(
                context=context, text=text, reply_to_message_id=reply_to_message_id,
        ):
            return
        self._publish_user_message(context, text, reply_to_message_id)

    def _publish_user_message(
        self, context: InteractionContext, text: str, reply_to_message_id: Optional[Union[str, int]],
    ) -> None:
        """
        按原有事件契约向插件发布用户文本，供普通路由和专用输入共用。

        :param context: 本次消息的渠道、发送者及会话信息
        :param text: 发给插件处理的原始用户文本
        :param reply_to_message_id: 保留的回复目标消息标识
        """
        self.eventmanager.send_event(
            EventType.UserMessage,
            {
                "text": text,
                "userid": context.user_id,
                "channel": context.channel,
                "source": context.source,
                "chat_id": context.original_chat_id,
                "reply_to_message_id": reply_to_message_id,
            },
        )

    def _resolve_approved_channel_member(
        self, context: InteractionContext,
    ) -> Tuple[bool, Optional["UserSnapshot"]]:
        """
        实时解析已批准普通成员的能力与归属，区分未批准成员和失效授权。

        :param context: 本次渠道消息上下文
        :return: (是否允许继续, 已批准成员快照)；未申请或待审批返回 (True, None)，授权失效已回复错误时返回 (False, None)
        """
        authorization = get_channel_authorization()
        if authorization is None:
            return False, None
        try:
            member = authorization.find(context.channel.value, context.source or "", str(context.user_id))
            if member is None or member.status == "pending":
                return True, None
            return True, authorization.principal(member.id)
        except (PermissionError, ValueError) as error:
            self.post_message(Message(
                channel=context.channel, source=context.source, userid=context.user_id,
                title=str(error), save_history=False,
            ))
            return False, None

    def _agent_chat_allowed(
        self,
        channel: NotificationChannel,
        source: Optional[str],
        userid: Union[str, int],
        is_channel_admin: Optional[bool] = None,
        principal: Optional["UserSnapshot"] = None,
    ) -> bool:
        """
        判断当前说话人是否允许使用 AI 助手。

        渠道管理员与具备 agent_chat 的成员可用；普通网页用户需具备独立的智能助手权限。

        :param channel: 消息渠道
        :param source: 渠道连接名称
        :param userid: 当前发送者标识
        :param is_channel_admin: 已复核的管理员标记
        :param principal: 已复核的渠道成员权限快照
        :return: 当前是否允许进入智能助手
        """
        if is_channel_admin is True:
            return True
        if channel in {NotificationChannel.Web, NotificationChannel.WebAgent}:
            try:
                user = self.user_repository.get_by_id(int(userid))
            except (TypeError, ValueError):
                return False
            return bool(
                user and user.is_active
                and (user.is_superuser or has_web_agent_permission(getattr(user, "permissions", None)))
            )
        if principal is not None:
            return bool(principal.is_superuser or principal.permissions.get("agent_chat") is True)
        authorization = get_channel_authorization()
        if authorization is None:
            return False
        try:
            source = source or ""
            member = authorization.find(channel.value, source, str(userid))
            if member is not None and member.status != "pending":
                if member.status != "approved":
                    return False
                user = authorization.principal(member.id)
                return bool(user.is_superuser or user.permissions.get("agent_chat") is True)
            config = authorization.notification(channel.value, source)
            return "agent_chat" in authorization.context_scopes(config, str(userid))
        except (PermissionError, ValueError):
            return False

    def _ensure_agent_chat_available(
        self,
        channel: NotificationChannel,
        source: str,
        userid: Union[str, int],
        username: str,
        original_chat_id: Optional[str],
        is_channel_admin: Optional[bool] = None,
    ) -> bool:
        """
        校验助手总开关与当前说话人访问权限，不可用时直接回复原因。

        :param channel: 消息渠道
        :param source: 渠道连接名称
        :param userid: 当前发送者标识
        :param username: 当前发送者显示名
        :param original_chat_id: 回复目标会话
        :param is_channel_admin: 已复核的管理员标记
        :return: 是否允许继续处理助手输入
        """
        if not self.runtime_config.ai_agent_enable:
            self.post_message(
                Message(
                    channel=channel,
                    source=source,
                    userid=userid,
                    username=username,
                    title="MoviePilot智能助手未启用，请在系统设置中启用",
                    save_history=False, original_chat_id=original_chat_id,
                )
            )
            return False
        if not self._agent_chat_allowed(channel, source, userid, is_channel_admin):
            self.post_message(
                Message(
                    channel=channel,
                    source=source,
                    userid=userid,
                    username=username,
                    title=self._agent_access_denied,
                    save_history=False, original_chat_id=original_chat_id,
                )
            )
            return False
        return True

    def _dispatch_member_media_text(
        self, context: InteractionContext, text: str, principal: "UserSnapshot",
    ) -> bool:
        """
        仅在传统媒体交互范围内处理已批准普通成员的文本输入，不进入旧管理会话。

        :param context: 本次渠道消息上下文
        :param text: 去除 /noai 等控制前缀后的交互文本
        :param principal: 实时复核后的普通成员权限与归属快照
        :return: 已被传统媒体交互消费时返回 True
        """
        if not text:
            return False
        status = self._mark_message_processing_started(
            channel=context.channel, source=context.source or "", userid=context.user_id,
            original_message_id=context.original_message_id, original_chat_id=context.original_chat_id, text=text,
        )
        try:
            return _MediaInteractionChain().handle_text_interaction(
                channel=context.channel,
                source=context.source or "",
                userid=context.user_id,
                username=context.username or str(context.user_id),
                text=text,
                allowed_scopes=principal.permissions,
                owner_username=principal.name,
                original_chat_id=context.original_chat_id,
            )
        finally:
            self._mark_message_processing_finished(
                channel=context.channel, source=context.source or "", userid=context.user_id, status=status,
                original_message_id=context.original_message_id, original_chat_id=context.original_chat_id,
            )

    def _dispatch_member_media_callback(
        self, context: InteractionContext, callback_data: str, principal: "UserSnapshot",
    ) -> bool:
        """
        在成员实时能力范围内处理传统媒体交互按钮回调。

        :param context: 本次渠道消息上下文
        :param callback_data: 已归一化的媒体交互回调载荷
        :param principal: 实时复核后的普通成员权限与归属快照
        :return: 回调不延后结束状态，固定返回 False
        """
        if not ChannelCapabilityManager.supports_callbacks(context.channel):
            logger.warning("渠道 %s 不支持回调，但收到了回调消息：%s", context.channel.value, callback_data)
            return False
        status = self._mark_message_processing_started(
            channel=context.channel, source=context.source or "", userid=context.user_id,
            original_message_id=context.original_message_id, original_chat_id=context.original_chat_id,
            text=callback_data,
        )
        try:
            _MediaInteractionChain().handle_callback_interaction(
                callback_data=callback_data,
                channel=context.channel,
                source=context.source or "",
                userid=context.user_id,
                username=context.username or str(context.user_id),
                original_message_id=context.original_message_id,
                original_chat_id=context.original_chat_id,
                allowed_scopes=principal.permissions,
                owner_username=principal.name,
            )
        finally:
            self._mark_message_processing_finished(
                channel=context.channel, source=context.source or "", userid=context.user_id, status=status,
                original_message_id=context.original_message_id, original_chat_id=context.original_chat_id,
            )
        return False

    def _handle_approved_channel_member_text(
        self, context: InteractionContext, text: str, principal: "UserSnapshot",
        images: Optional[List[IncomingMessage.MessageImage]], files: Optional[List[IncomingMessage.MessageAttachment]],
        has_audio_input: bool,
    ) -> bool:
        """
        路由已批准普通成员的文本消息：优先按配置分流受控 Agent 与受控传统媒体交互。

        :param context: 平台消息上下文
        :param text: 转写后的用户输入文本
        :param principal: 实时复核后的普通成员权限与归属快照
        :param images: 归一化图片附件
        :param files: 文件附件
        :param has_audio_input: 是否已有语音输入
        :return: 是否延后结束处理中状态
        """
        agent_chat_allowed = self._agent_chat_allowed(
            context.channel, context.source, context.user_id, False, principal,
        )
        no_ai_requested, no_ai_text = self._strip_no_ai_prefix(text)
        if no_ai_requested:
            if not no_ai_text:
                self.post_message(Message(
                    channel=context.channel, source=context.source, userid=context.user_id,
                    title="请输入要使用传统交互处理的内容", save_history=False,
                ))
                return False
            self._dispatch_member_media_text(context, no_ai_text, principal)
            return False

        if self._has_ai_prefix(text) or is_agent_learning_command(text):
            if not self.runtime_config.ai_agent_enable:
                self.post_message(Message(
                    channel=context.channel, source=context.source, userid=context.user_id,
                    title="AI Agent 未启用，请联系管理员。", save_history=False,
                ))
                return False
            if not agent_chat_allowed:
                self.post_message(Message(
                    channel=context.channel, source=context.source, userid=context.user_id,
                    title=self._agent_access_denied, save_history=False,
                ))
                return False
            return self._handle_ai_message(
                text=text, channel=context.channel, source=context.source or "", userid=context.user_id,
                username=context.username or "", is_channel_admin=False,
                original_message_id=context.original_message_id, original_chat_id=context.original_chat_id,
                images=images, files=files, has_audio_input=has_audio_input,
                conversation_context=context.conversation_context,
            )

        media_attempted = False
        if media_interaction_manager.get_by_user(
            context.user_id, context.channel, context.source, context.original_chat_id,
        ) is not None:
            media_attempted = True
            if self._dispatch_member_media_text(context, text, principal):
                return False

        if self.runtime_config.ai_agent_enable and agent_chat_allowed and (
            self.runtime_config.ai_agent_global or images or files or has_audio_input
        ):
            return self._handle_ai_message(
                text=text, channel=context.channel, source=context.source or "", userid=context.user_id,
                username=context.username or "", is_channel_admin=False,
                original_message_id=context.original_message_id, original_chat_id=context.original_chat_id,
                images=images, files=files, has_audio_input=has_audio_input,
                conversation_context=context.conversation_context,
            )

        if (
            self.runtime_config.ai_agent_enable
            and not agent_chat_allowed
            and (images or files or has_audio_input)
        ):
            self.post_message(Message(
                channel=context.channel, source=context.source, userid=context.user_id,
                title=self._agent_access_denied, save_history=False,
            ))
            return False

        if text and not media_attempted and self._dispatch_member_media_text(context, text, principal):
            return False

        if self.runtime_config.ai_agent_enable:
            self.post_message(Message(
                channel=context.channel, source=context.source, userid=context.user_id,
                title="请使用 /ai 加上要执行的操作。" if agent_chat_allowed else self._agent_access_denied,
                save_history=False,
            ))
        elif images or files or has_audio_input:
            self.post_message(Message(
                channel=context.channel, source=context.source, userid=context.user_id,
                title="AI Agent 未启用，请联系管理员。", save_history=False,
            ))
        return False

    def _handle_channel_member_message(
        self, context: InteractionContext, text: str, callback_data: Optional[str],
        images: Optional[List[IncomingMessage.MessageImage]], files: Optional[List[IncomingMessage.MessageAttachment]],
        has_audio_input: bool,
    ) -> Optional[bool]:
        """
        受控处理普通及待审批成员消息，隔离旧管理会话并按配置分流 Agent 与传统媒体交互。

        :param context: 平台消息上下文及刚复核的管理员标记
        :param text: 转写后的本次输入
        :param callback_data: 仅批准的 Agent 选项回调交给后续路由，媒体回调按成员能力执行
        :param images: 归一化图片附件
        :param files: 文件附件
        :param has_audio_input: 是否已有语音输入
        :return: None 表示继续原路由；布尔值表示本次已处理及是否延后结束状态
        """
        if context.is_channel_admin:
            return None
        if callback_data is not None:
            if parse_agent_choice_callback(callback_data) is not None:
                if not self._agent_chat_allowed(
                    context.channel, context.source, context.user_id, context.is_channel_admin,
                ):
                    self.post_message(Message(
                        channel=context.channel, source=context.source, userid=context.user_id,
                        original_chat_id=context.original_chat_id, title=self._agent_access_denied, save_history=False,
                    ))
                    return False
                return None
            if _MediaInteractionChain.parse_callback(callback_data) is None:
                self.post_message(Message(
                    channel=context.channel, source=context.source, userid=context.user_id,
                    title="此命令需要管理员授权。", save_history=False,
                ))
                return False
            ok, principal = self._resolve_approved_channel_member(context)
            if not ok or principal is None:
                return False
            return self._dispatch_member_media_callback(context, callback_data, principal)

        ok, principal = self._resolve_approved_channel_member(context)
        if not ok:
            return False
        if principal is not None:
            return self._handle_approved_channel_member_text(
                context, text, principal, images, files, has_audio_input,
            )

        if not self.runtime_config.ai_agent_enable:
            self.post_message(Message(channel=context.channel, source=context.source, userid=context.user_id,
                                      title="AI Agent 未启用，请联系管理员。", save_history=False, original_chat_id=context.original_chat_id))
            return False
        if not (self.runtime_config.ai_agent_global or self._has_ai_prefix(text)
                or is_agent_learning_command(text) or images or files or has_audio_input):
            self.post_message(Message(channel=context.channel, source=context.source, userid=context.user_id,
                                      title="请使用 /ai 加上要执行的操作。", save_history=False, original_chat_id=context.original_chat_id))
            return False
        return self._handle_ai_message(
            text=text, channel=context.channel, source=context.source or "", userid=context.user_id,
            username=context.username or "", is_channel_admin=False, original_message_id=context.original_message_id,
            original_chat_id=context.original_chat_id, images=images, files=files, has_audio_input=has_audio_input,
            conversation_context=context.conversation_context,
        )

    def _handle_channel_authorization(
        self, channel: NotificationChannel, source: str, userid: Union[str, int],
        username: str, text: str, callback_data: Optional[str],
        *, original_chat_id: Optional[str] = None,
        conversation_type: str = "unknown",
        allow_plugin_input: bool = False,
        has_agent_input: bool = False,
    ) -> bool:
        """
        在语音、传统交互和 Agent 执行前处理申请并统一检查渠道成员状态。

        缺失或待审批成员的 ASCII 标点/符号开头纯文本可继续交给插件消息入口；其它未授权消息
        仍只收到申请入口。已授权普通成员不能执行传统管理命令。

        :param allow_plugin_input: 调用方已排除回调、附件及 Web 聊天的插件专用纯文本标记
        :param has_agent_input: 是否携带图片、语音或文件
        :return: 已处理授权控制或拒绝本次消息时返回 True
        """
        service = get_channel_authorization()
        if service is None or channel in {NotificationChannel.Web, NotificationChannel.WebAgent}:
            return False
        value = (callback_data or text).strip()
        if value.startswith("CALLBACK:"):
            value = value[9:].strip()
        try:
            member = service.find(channel.value, source, str(userid))
            config = service.notification(channel.value, source)
            policy = config.interaction_policy
            if self._handle_account_binding(
                service, channel, source, userid, username, value, conversation_type, original_chat_id,
            ):
                return True
            if value.casefold() in {"申请使用", "/申请使用", "/apply", "authorization:apply"}:
                first_request = member is None
                member = service.request(channel.value, source, str(userid), username)
                labels = {"approved": "你已获得授权，请重新发送要执行的操作。", "pending": "申请已提交，请等待管理员审批。",
                          "disabled": "当前授权已停用，请联系管理员。", "rejected": "申请未通过，请联系管理员。"}
                self.post_message(Message(channel=channel, source=source, userid=userid,
                                          title=labels[member.status], original_chat_id=original_chat_id, save_history=False))
                if member.status == "pending" and first_request:
                    self.post_message(Message(mtype=MessageType.Agent,
                                              title="有新的渠道授权申请", text=f"{username} · {source}\n请打开用户管理右下角的渠道授权处理。", save_history=False))
                return True
            if policy and policy.admission in {"rules", "open"} and not (member and member.status == "approved"):
                return self._handle_rule_admission(
                    service, channel, source, userid, username, text, value, callback_data, original_chat_id,
                    pending=member is None or member.status == "pending", admission=policy.admission,
                    has_agent_input=has_agent_input,
                )
            if (
                member is None or member.status == "pending"
            ) and allow_plugin_input:
                return False
            if member is None or member.status != "approved":
                pending = member is None or member.status == "pending"
                can_use_agent = pending and self._rule_agent_allowed(
                    service, config, str(userid), text, value, callback_data, has_agent_input,
                )
                if pending and self._handle_contextual_media(
                    service, channel, source, userid, username, text, value, bool(callback_data), original_chat_id,
                    allow_implicit_search=not can_use_agent,
                ):
                    return True
                if can_use_agent:
                    # 公共资料继续允许查询，业务 API 仍在执行边界要求已批准授权。
                    return False
                self.post_message(Message(
                    channel=channel, source=source, userid=userid, original_chat_id=original_chat_id, title="此操作需要管理员授权",
                    text="点击申请使用，或发送“申请使用”。批准后重新发送要执行的操作。",
                    buttons=[[{"text": "申请使用", "callback_data": "authorization:apply"}, {"text": "绑定已有账号", "callback_data": "authorization:bind"}]], save_history=False,
                ))
                return True
            principal = service.principal(member.id)
            no_ai_requested, _ = self._strip_no_ai_prefix(value)
            traditional_command = (
                value.startswith("/")
                and not self._has_ai_prefix(value)
                and not is_agent_learning_command(value)
                and not no_ai_requested
            )
            traditional_callback = (
                bool(callback_data or text.startswith("CALLBACK:"))
                and parse_agent_choice_callback(value) is None
                and _MediaInteractionChain.parse_callback(value) is None
            )
            if (traditional_command or traditional_callback) and not principal.is_superuser:
                self.post_message(Message(channel=channel, source=source, userid=userid, original_chat_id=original_chat_id, title="此命令需要管理员授权。", save_history=False))
                return True
            return False
        except (PermissionError, ValueError) as error:
            self.post_message(Message(channel=channel, source=source, userid=userid, original_chat_id=original_chat_id, title=str(error), save_history=False))
            return True

    def _handle_account_binding(
        self, service: ChannelAuthorizationService, channel: NotificationChannel, source: str,
        userid: Union[str, int], username: str, value: str, conversation_type: str,
        original_chat_id: Optional[str],
    ) -> bool:
        """
        处理私聊账号关联及关联说明，未知或群组会话不得消费关联码。
        """
        if value.startswith("绑定账号 "):
            if conversation_type != "private":
                self.post_message(Message(
                    channel=channel, source=source, userid=userid, original_chat_id=original_chat_id,
                    title="请在机器人私聊中关联账号；当前消息未消费关联码。", save_history=False,
                ))
                return True
            member = service.bind(channel.value, source, str(userid), username, value[5:].strip())
            self.post_message(Message(channel=channel, source=source, userid=userid,
                                      title="账号已关联。" + ("请重新发送要执行的操作。" if member.status == "approved" else "渠道权限仍需管理员批准。"), save_history=False, private_delivery=True))
            return True
        if value in {"绑定账号", "authorization:bind"}:
            self.post_message(Message(channel=channel, source=source, userid=userid,
                                      title="请登录 MoviePilot，打开个人信息 → 账号绑定 → 生成关联码，在此私聊发送“绑定账号 关联码”。", save_history=False, private_delivery=True))
            return True
        return False

    def _handle_rule_admission(
        self, service: ChannelAuthorizationService, channel: NotificationChannel, source: str,
        userid: Union[str, int], username: str, text: str, value: str, callback_data: Optional[str],
        original_chat_id: Optional[str], *, pending: bool, admission: str, has_agent_input: bool = False,
    ) -> bool:
        """
        为尚未批准的成员执行规则或开放准入。

        开放准入默认开放公共搜索、订阅和下载；公共助手对话由连接开关或规则授予。

        :param has_agent_input: 是否携带图片、语音或文件
        """
        config = service.notification(channel.value, source)
        if pending:
            can_use_agent = self._rule_agent_allowed(
                service, config, str(userid), text, value, callback_data, has_agent_input,
            )
            if self._handle_contextual_media(
                service, channel, source, userid, username, text, value, bool(callback_data), original_chat_id,
                allow_implicit_search=not can_use_agent,
            ):
                return True
            if can_use_agent:
                return False
        self.post_message(Message(
            channel=channel, source=source, userid=userid, original_chat_id=original_chat_id,
            title=("此操作需要符合当前连接的审批规则。" if admission == "rules"
                   else "此连接开放公共搜索、订阅和下载，其他操作或 AI 助手需要相应授权。"),
            save_history=False,
        ))
        return True

    def _rule_agent_allowed(
        self,
        service: ChannelAuthorizationService,
        config: "NotificationConf",
        userid: str,
        text: str,
        value: str,
        callback_data: Optional[str],
        has_agent_input: bool = False,
    ) -> bool:
        """
        判断本次已获得助手准入的消息是否需要交给 Agent。

        :param service: 当前渠道授权服务
        :param config: 当前连接配置
        :param userid: 当前发送者标识
        :param text: 消息文本
        :param value: 去掉回调前缀后的内容
        :param callback_data: 平台结构化回调
        :param has_agent_input: 是否携带图片、语音或文件
        :return: 是否继续进入受控助手路由
        """
        if "agent_chat" not in service.context_scopes(config, userid):
            return False
        if callback_data or text.startswith("CALLBACK:"):
            return parse_agent_choice_callback(value) is not None
        return self._can_offer_public_agent_reply(text, callback_data, has_agent_input)

    def _can_offer_public_agent_reply(self, text: str, callback_data: str | None, has_agent_input: bool = False) -> bool:
        """
        保留待审批成员可用的公共 Agent 查询入口，业务能力由 Agent 权限层检查。

        :param text: 当前用户输入
        :param callback_data: 平台结构化回调
        :param has_agent_input: 是否携带图片、语音或文件
        :return: 当前输入是否可交给受控 Agent 路由
        """
        if not self.runtime_config.ai_agent_enable or callback_data or text.startswith("CALLBACK:"):
            return False
        return (
            self._has_ai_prefix(text)
            or is_agent_learning_command(text)
            or (not text.startswith("/") and (has_agent_input or self.runtime_config.ai_agent_global))
        )

    def _handle_contextual_media(
        self, service: ChannelAuthorizationService, channel: NotificationChannel, source: str,
        userid: Union[str, int], username: str, text: str, value: str, is_callback: bool,
        chat_id: Optional[str], *, allow_implicit_search: bool = True,
    ) -> bool:
        """
        按当前连接的准入范围处理传统媒体交互。

        :param allow_implicit_search: 是否将普通文本交给媒体标题搜索，Agent 接管时关闭
        """
        config = service.notification(channel.value, source)
        if not service.context_scopes(config, str(userid)):
            return False
        media = _MediaInteractionChain()
        if is_callback or text.startswith("CALLBACK:"):
            return media.handle_callback_interaction(
                value, channel, source, userid, username, original_chat_id=chat_id,
            ) if media.parse_callback(value) else False
        _, plain = self._strip_no_ai_prefix(text)
        if plain.startswith("/"):
            return False
        return media.handle_text_interaction(
            channel, source, userid, username, plain, original_chat_id=chat_id,
            allow_implicit_search=allow_implicit_search,
        )

    def _handle_secret_confirmation_control(
            self,
            channel: NotificationChannel,
            source: str,
            userid: Union[str, int],
            username: str,
            text: Optional[str],
            original_message_id: Optional[Union[str, int]] = None,
            original_chat_id: Optional[str] = None,
            images: Optional[List[IncomingMessage.MessageImage]] = None,
            audio_refs: Optional[List[str]] = None,
            files: Optional[List[IncomingMessage.MessageAttachment]] = None,
            has_audio_input: bool = False,
            is_channel_admin: Optional[bool] = None,
    ) -> bool:
        """
        将模块支持的确认控制文本交回所属 Agent 会话。
        """
        try:
            config = ChannelAuthorizationService.notification(channel.value, source)
            supports_confirmation = channel_platform.platform_for_channel(channel.value, provider=config.type).text_confirmation
        except (ValueError, PermissionError):
            supports_confirmation = False
        if not supports_confirmation:
            return False
        if str(text or "").strip() not in {"确认", "取消"}:
            return False
        if images or audio_refs or files or has_audio_input:
            return False

        session_info = self._user_sessions.get(self._session_user_key(userid, channel, source, original_chat_id))
        if not session_info:
            return False
        session_id, _ = session_info
        manager = get_running_agent_manager()
        if manager is None or not manager.matches_secret_confirmation(
            session_id,
            str(userid),
            channel=channel.value,
            source=source,
        ):
            return False
        return self._handle_ai_message(
            text=str(text).strip(),
            channel=channel,
            source=source,
            userid=userid,
            username=username,
            is_channel_admin=is_channel_admin,
            original_message_id=original_message_id,
            original_chat_id=original_chat_id,
            images=images,
            files=files,
            session_id=session_id,
            has_audio_input=has_audio_input,
        )

    def _handle_message_core(
            self,
            channel: NotificationChannel,
            source: str,
            userid: Union[str, int],
            username: str,
            text: Optional[str],
            original_message_id: Optional[Union[str, int]] = None,
            original_chat_id: Optional[str] = None,
            images: Optional[List[IncomingMessage.MessageImage]] = None,
            audio_refs: Optional[List[str]] = None,
            files: Optional[List[IncomingMessage.MessageAttachment]] = None,
            has_audio_input: bool = False,
            processing_status: Optional[_ProcessingStatus] = None,
            reply_to_message_id: Optional[Union[str, int]] = None,
            is_channel_admin: Optional[bool] = None,
            callback_data: Optional[str] = None,
            thread_id: Optional[str] = None,
            conversation_context: tuple[str, ...] = (),
    ) -> bool:
        """
        执行实际消息路由，群前文随自然语言 Agent 请求传递。
        """
        text = text or ""

        context = InteractionContext(
            channel=channel,
            source=source,
            user_id=userid,
            username=username,
            original_message_id=original_message_id,
            original_chat_id=original_chat_id,
            is_channel_admin=is_channel_admin,
        )

        if callback_data:
            if ChannelCapabilityManager.supports_callbacks(channel):
                return self._handle_callback(
                    callback_data=callback_data,
                    context=context,
                )
            else:
                logger.warning(
                    "渠道 %s 不支持回调，但收到了回调消息：%s",
                    channel.value,
                    callback_data,
                )
            return False

        is_non_admin_web = (
            channel in {NotificationChannel.Web, NotificationChannel.WebAgent}
            and is_channel_admin is False
        )

        if not is_non_admin_web and self._plugin_input_interaction_handler().handle_text(
                context=context,
                text=text,
                reply_to_message_id=reply_to_message_id,
                images=images,
                audio_refs=audio_refs,
                files=files,
                has_audio_input=has_audio_input,
        ):
            return False

        no_ai_requested, no_ai_text = self._strip_no_ai_prefix(text)
        if no_ai_requested:
            text = no_ai_text
            if not text:
                self.post_message(
                    Message(
                        channel=channel,
                        source=source,
                        userid=userid,
                        username=username,
                        title="请输入要使用传统交互处理的内容",
                        save_history=False, original_chat_id=original_chat_id,
                    )
                )
                return False

        if text.startswith("/") and not self._has_ai_prefix(text) and not is_agent_learning_command(text):
            if is_non_admin_web:
                self.post_message(
                    Message(
                        channel=channel,
                        source=source,
                        userid=userid,
                        username=username,
                        title="只有管理员才有权限执行此命令",
                        save_history=False,
                    )
                )
                return False
            self.eventmanager.send_event(
                EventType.CommandExcute,
                {
                    "cmd": text,
                    "user": userid,
                    "channel": channel,
                    "source": source,
                    "original_chat_id": original_chat_id,
                    **({"thread_id": thread_id} if thread_id else {}),
                    "processing_status": processing_status.to_dict()
                    if processing_status
                    else None,
                },
            )
            return bool(processing_status)

        if not no_ai_requested and (self._has_ai_prefix(text) or is_agent_learning_command(text)):
            return self._handle_ai_message(
                text=text,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                is_channel_admin=is_channel_admin,
                original_message_id=original_message_id,
                original_chat_id=original_chat_id,
                images=images,
                files=files,
                has_audio_input=has_audio_input,
                conversation_context=conversation_context,
            )

        # 最近活动的传统交互会话（按创建时间选择，避免旧会话抢占新输入）
        if self._interaction_router().dispatch_active_text(context, text):
            return False

        if (
                not no_ai_requested
                and
                self.runtime_config.ai_agent_enable
                and (
                    self.runtime_config.ai_agent_global
                    or images
                    or files
                    or has_audio_input
                )
        ):
            return self._handle_ai_message(
                text=text,
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                is_channel_admin=is_channel_admin,
                original_message_id=original_message_id,
                original_chat_id=original_chat_id,
                images=images,
                files=files,
                has_audio_input=has_audio_input,
                conversation_context=conversation_context,
            )

        if _MediaInteractionChain().handle_text_interaction(
                channel=channel,
                source=source,
                userid=userid,
                username=username,
                text=text,
                original_chat_id=original_chat_id,
        ):
            return False

        self._publish_user_message(context, text, reply_to_message_id)
        return False

    @classmethod
    def _strip_no_ai_prefix(cls, text: str) -> Tuple[bool, str]:
        """
        解析 /noai 前缀，显式要求本条消息绕过全局智能体。
        """
        normalized = (text or "").strip()
        pattern = rf"^{re.escape(cls._no_ai_prefix)}(?:\s+|[:：]\s*|$)(.*)$"
        match = re.match(pattern, normalized, re.IGNORECASE | re.DOTALL)
        if not match:
            return False, text
        return True, match.group(1).strip()

    @classmethod
    def _has_ai_prefix(cls, text: str) -> bool:
        """
        判断消息是否使用显式 AI 前缀。
        """
        return (text or "").lower().startswith(cls._ai_prefix)

    @staticmethod
    def _normalize_callback_data(text: str, callback_data: str | None) -> str | None:
        """
        优先读取结构化回调，兼容旧插件的 CALLBACK: 文本。
        """
        callback = str(callback_data or "").strip()
        if not callback and text.startswith("CALLBACK:"):
            callback = text[9:].strip()
        return callback or None

    @staticmethod
    def _is_special_plugin_text(text: Optional[str]) -> bool:
        """
        判断纯文本是否以 ASCII 标点或符号开头，可作为插件消息输入。

        插件输入前缀约定为 ASCII 标点/符号。CJK 标点、全角符号和 emoji 在自然语言
        起句中很常见，若按 Unicode 类别一并拦截，提问会在插件事件后静默丢失。

        斜杠命令保留宿主路由；调用方负责排除回调、附件及 Web 聊天。

        :param text: 渠道收到的原始文本
        :return: 首个非空白字符为 ASCII 标点或符号且不是斜杠时返回 True
        """
        normalized = (text or "").lstrip()
        if not normalized or normalized.startswith("/"):
            return False
        # 先限制为 ASCII，避免中文书名号、引号、省略号及 emoji 被误判为插件前缀。
        if not normalized[0].isascii():
            return False
        return unicodedata.category(normalized[0])[0] in {"P", "S"}

    def _is_agent_message(
            self,
            text: str,
            callback_data: Optional[str] = None,
            images: Optional[List[IncomingMessage.MessageImage]] = None,
            files: Optional[List[IncomingMessage.MessageAttachment]] = None,
            has_audio_input: bool = False,
            context: Optional[InteractionContext] = None,
    ) -> bool:
        """
        判断本条消息是否会进入 Agent worker，由 Agent worker 管理 typing 生命周期。
        """
        if callback_data:
            return parse_agent_choice_callback(callback_data) is not None
        if self._has_ai_prefix(text) or is_agent_learning_command(text):
            return True
        if text.startswith("/"):
            return False
        if not (
                self.runtime_config.ai_agent_enable
                and (
                    self.runtime_config.ai_agent_global
                    or images
                    or files
                    or has_audio_input
                )
        ):
            return False
        if context is not None and self._interaction_router().has_pending(context):
            return False
        return True

    def _mark_message_processing_started(
            self,
            channel: NotificationChannel,
            source: str,
            userid: Union[str, int],
            original_message_id: Optional[Union[str, int]],
            original_chat_id: Optional[Union[str, int]],
            text: str,
    ) -> Optional[_ProcessingStatus]:
        """
        为支持的渠道标记“消息正在处理”。
        """
        status = self.start_message_processing_status(
            channel=channel,
            source=source,
            userid=userid,
            message_id=original_message_id,
            chat_id=original_chat_id,
            text=text,
        )
        if not status:
            return None

        metadata = status.get("metadata")
        return self._ProcessingStatus(
            channel=channel,
            source=source,
            userid=status.get("userid", userid),
            message_id=status.get("message_id", original_message_id),
            chat_id=status.get("chat_id", original_chat_id),
            metadata=metadata if isinstance(metadata, dict) else {},
        )

    def _mark_message_processing_finished(
            self,
            channel: NotificationChannel,
            source: str,
            userid: Union[str, int],
            status: Optional[_ProcessingStatus] = None,
            original_message_id: Optional[Union[str, int]] = None,
            original_chat_id: Optional[Union[str, int]] = None,
    ) -> None:
        """
        结束渠道侧“消息正在处理”状态。
        不同渠道的表现可能是 reaction、typing 等，消息链只负责调用通用模块接口。
        """
        if not status:
            return
        self.finish_message_processing_status(
            status=status.to_dict(),
            channel=channel,
            source=source,
            userid=userid,
            message_id=status.message_id or original_message_id,
            chat_id=status.chat_id or original_chat_id,
        )

    def _interaction_router(self) -> interaction_router.InteractionRouter:
        """
        构造交互路由器，文本会话按创建时间选择，回调路由注册顺序即优先级。
        """
        from app.application.messaging.update import update_interaction_manager

        session_routes = [
            interaction_router.SessionRoute(
                name="sites",
                get_pending=lambda context: site_interaction_manager.get_by_user(
                    context.user_id, context.channel, context.source, context.original_chat_id,
                ),
                handle_text=interaction_router.adapt_session_text_handler(
                    lambda **kw: SiteChain().handle_text_interaction(**kw)
                ),
            ),
            interaction_router.SessionRoute(
                name="subscribes",
                get_pending=lambda context: subscribe_interaction_manager.get_by_user(
                    context.user_id, context.channel, context.source, context.original_chat_id,
                ),
                handle_text=interaction_router.adapt_session_text_handler(
                    lambda **kw: SubscribeChain().handle_text_interaction(**kw)
                ),
            ),
            interaction_router.SessionRoute(
                name="skills",
                get_pending=lambda context: skill_interaction_manager.get_by_user(
                    context.user_id, context.channel, context.source, context.original_chat_id,
                ),
                handle_text=interaction_router.adapt_session_text_handler(
                    lambda **kw: SkillInteractionHandler(messenger=self).handle_text_interaction(**kw)
                ),
            ),
            interaction_router.SessionRoute(
                name="media",
                get_pending=lambda context: media_interaction_manager.get_by_user(
                    context.user_id, context.channel, context.source, context.original_chat_id,
                ),
                handle_text=interaction_router.adapt_session_text_handler(
                    lambda **kw: _MediaInteractionChain().handle_text_interaction(**kw),
                    include_reply_context=True,
                ),
            ),
            interaction_router.SessionRoute(
                name="update",
                get_pending=lambda context: update_interaction_manager.get_by_user(
                    context.user_id, context.channel, context.source, context.original_chat_id,
                ),
                handle_text=interaction_router.adapt_session_text_handler(lambda **kw: SystemChain().handle_update_text_interaction(**kw)),
            ),
        ]

        def _dispatch_agent_choice(callback_data: str, context: InteractionContext) -> InteractionDispatch:
            """
            消费已匹配的选择回调，仅在 Agent 成功接续时延迟结束处理状态。
            """
            defer_processing_finish = self._handle_agent_choice_callback(
                callback_data=callback_data,
                context=context,
            )
            return InteractionDispatch(handled=True, defer_processing_finish=defer_processing_finish)

        def _dispatch_plugin_callback(callback_data: str, context: InteractionContext) -> InteractionDispatch:
            """
            校验插件回调格式后派发交互，不接收无法识别的载荷。
            """
            parsed = PluginInputInteractionHandler.parse_callback(callback_data)
            if not parsed:
                return InteractionDispatch(handled=False)
            plugin_id, content = parsed
            self.eventmanager.send_event(
                EventType.MessageAction,
                {
                    "plugin_id": plugin_id,
                    "text": content,
                    "userid": context.user_id,
                    "channel": context.channel,
                    "source": context.source,
                    "original_message_id": context.original_message_id,
                    "original_chat_id": context.original_chat_id,
                },
            )
            return InteractionDispatch(handled=True)

        callback_routes = [
            interaction_router.CallbackRoute(
                name="transfer",
                matches=lambda data: TransferChain.parse_failed_transfer_callback(data) is not None,
                dispatch=lambda data, context: InteractionDispatch(
                    handled=TransferChain().handle_failed_transfer_callback(
                        callback_data=data,
                        channel=context.channel,
                        source=context.source,
                        userid=context.user_id,
                        username=context.username,
                    )
                ),
            ),
            interaction_router.CallbackRoute(
                name="skill",
                matches=lambda data: data.startswith("skills:"),
                dispatch=interaction_router.adapt_callback_handler(
                    lambda **kw: SkillInteractionHandler(messenger=self).handle_callback_interaction(**kw)
                ),
            ),
            interaction_router.CallbackRoute(
                name="site",
                matches=lambda data: data.startswith("sites:"),
                dispatch=interaction_router.adapt_callback_handler(
                    lambda **kw: SiteChain().handle_callback_interaction(**kw)
                ),
            ),
            interaction_router.CallbackRoute(
                name="subscribe",
                matches=lambda data: data.startswith("subscribes:"),
                dispatch=interaction_router.adapt_callback_handler(
                    lambda **kw: SubscribeChain().handle_callback_interaction(**kw)
                ),
            ),
            interaction_router.CallbackRoute(
                name="media",
                matches=lambda data: _MediaInteractionChain.parse_callback(data) is not None,
                dispatch=interaction_router.adapt_callback_handler(
                    lambda **kw: _MediaInteractionChain().handle_callback_interaction(**kw)
                ),
            ),
            interaction_router.CallbackRoute(
                name="update",
                matches=lambda data: data.startswith("update:"),
                dispatch=interaction_router.adapt_callback_handler(lambda **kw: SystemChain().handle_update_callback_interaction(**kw)),
            ),
            interaction_router.CallbackRoute(
                name="agent_choice",
                matches=lambda data: parse_agent_choice_callback(data) is not None,
                dispatch=_dispatch_agent_choice,
            ),
            interaction_router.CallbackRoute(
                name="plugin",
                matches=lambda data: data.startswith("[PLUGIN]"),
                dispatch=_dispatch_plugin_callback,
            ),
        ]
        return interaction_router.InteractionRouter(
            session_routes=session_routes,
            callback_routes=callback_routes,
        )

    def _handle_callback(
            self,
            callback_data: str,
            context: InteractionContext,
    ) -> bool:
        """
        处理按钮回调。

        :return: 是否延迟结束处理中状态（Agent 选择回调会等待会话接续）
        """
        logger.info(f"处理按钮回调：{callback_data}")
        result = self._interaction_router().dispatch_callback(context, callback_data)
        if result.handled:
            return result.defer_processing_finish

        logger.error(f"回调数据格式错误：{callback_data}")
        self.post_message(
            Message(
                channel=context.channel,
                source=context.source,
                userid=context.user_id,
                username=context.username,
                title="回调数据格式错误，请检查！",
                save_history=False, original_chat_id=context.original_chat_id,
            )
        )
        return False

    def _handle_agent_choice_callback(
            self,
            *,
            callback_data: str,
            context: InteractionContext,
    ) -> bool:
        """
        将 Agent 按钮选择回传为同一会话中的下一条用户消息。

        :return: 是否成功接续 Agent 会话；失效、撤权或服务不可用时不延迟结束处理状态
        """
        callback = parse_agent_choice_callback(callback_data)
        if not callback:
            return False

        if not self._ensure_agent_chat_available(
            context.channel, context.source or "", context.user_id, context.username or "",
            context.original_chat_id, context.is_channel_admin,
        ):
            return False

        request_id, option_index = callback
        resolved = agent_interaction_manager.resolve(
            request_id=request_id,
            option_index=option_index,
            user_id=str(context.user_id),
            address=interaction_key(context.user_id, context.channel, context.source, context.original_chat_id),
        )
        if not resolved:
            self.post_message(
                Message(
                    channel=context.channel,
                    source=context.source,
                    userid=context.user_id,
                    username=context.username,
                    title="该选择已失效，请重新发起选择",
                    save_history=False, original_chat_id=context.original_chat_id,
                )
            )
            return False

        request, option = resolved
        selected_text = option.value
        self._update_interaction_message_feedback(
            channel=context.channel,
            source=context.source or "",
            original_message_id=context.original_message_id,
            original_chat_id=context.original_chat_id,
            title=request.title,
            prompt=request.prompt,
            selected_label=option.label,
        )
        self._bind_session_id(self._session_user_key(
            context.user_id, context.channel, context.source, context.original_chat_id,
        ), request.session_id)
        return self._handle_ai_message(
            text=selected_text,
            channel=context.channel,
            source=context.source or "",
            userid=context.user_id,
            username=context.username or str(context.user_id),
            is_channel_admin=context.is_channel_admin,
            session_id=request.session_id,
            original_chat_id=context.original_chat_id,
        )

    def _update_interaction_message_feedback(
            self,
            channel: NotificationChannel,
            source: str,
            original_message_id: Optional[Union[str, int]],
            original_chat_id: Optional[str],
            prompt: str,
            selected_label: str,
            title: Optional[str] = None,
    ) -> None:
        """
        在用户点击交互按钮后，立即更新原消息，明确显示已选择的内容。
        """
        if not original_message_id or not original_chat_id:
            return

        lines = [prompt.strip()]
        if selected_label:
            lines.append(f"已选择：{selected_label}")
        feedback_text = "\n\n".join(line for line in lines if line)
        self.edit_message(
            channel=channel,
            source=source,
            message_id=original_message_id,
            chat_id=original_chat_id,
            title=title,
            text=feedback_text,
        )

    @staticmethod
    def _session_user_key(
            userid: Union[str, int], channel: NotificationChannel, source: Optional[str],
            original_chat_id: Optional[str] = None,
    ) -> str:
        """
        以无歧义序列化生成渠道和接入源隔离的会话键，不回退读取旧裸用户绑定。

        :param userid: 渠道内原始用户标识
        :param channel: 接收消息的渠道
        :param source: 该渠道的配置实例，未提供时使用空标识
        :param original_chat_id: 显式原会话，消息入口的作用域同时提供线程
        :return: 内部会话映射键，不作为发送消息的用户ID
        """
        if channel in {NotificationChannel.Web, NotificationChannel.WebAgent}:
            parts = [channel.value, source or "", str(userid)]
        else:
            address = interaction_key(userid, channel, source, original_chat_id)
            parts = [channel.value, address.instance, address.actor, address.conversation, address.thread]
        return "message:" + json.dumps(parts, ensure_ascii=False, separators=(",", ":"))

    def _get_or_create_session_id(self, userid: Union[str, int]) -> str:
        """
        获取或创建会话ID
        如果用户上次会话在15分钟内，则复用相同的会话ID；否则创建新的会话ID
        """
        resolution = self._message_session_service().resolve(userid)
        if resolution.reused:
            logger.info(
                f"复用会话ID: {resolution.session_id}, 用户: {userid}, "
                f"距离上次会话: {resolution.inactive_minutes:.1f}分钟"
            )
        else:
            logger.info(f"创建新会话ID: {resolution.session_id}, 用户: {userid}")
        return resolution.session_id

    def _bind_session_id(self, userid: Union[str, int], session_id: str) -> None:
        """
        将用户会话绑定到指定的 session_id，并刷新最后活动时间。
        """
        self._message_session_service().bind(userid, session_id)

    def bind_user_session(self, userid: Union[str, int], session_id: str) -> None:
        """
        绑定用户与指定智能体会话，供非传统入口复用远程命令状态查询。

        :param userid: 用户 ID
        :param session_id: 智能体会话 ID
        """
        self._bind_session_id(self._session_user_key(userid, NotificationChannel.WebAgent, "web-agent"), session_id)

    def _record_user_message(
            self,
            channel: NotificationChannel,
            source: str,
            userid: Union[str, int],
            username: str,
            text: str,
    ) -> None:
        """
        保存一条用户消息到消息历史与数据库。
        """
        self.messagehelper.put(
            IncomingMessage(
                userid=userid,
                username=username,
                channel=channel,
                source=source,
                text=text,
            ),
            role="user",
        )
        self.messageoper.add(
            channel=channel,
            source=source,
            userid=username or userid,
            text=text,
            action=0,
        )

    def clear_user_session(self, userid: Union[str, int]) -> bool:
        """
        清除指定用户的会话信息
        返回是否成功清除
        """
        session_id = self._message_session_service().clear(userid)
        if session_id:
            logger.info(f"已清除用户 {userid} 的会话: {session_id}")
            return True
        return False

    def remote_clear_session(
            self,
            channel: NotificationChannel,
            userid: Union[str, int],
            source: Optional[str] = None,
    ) -> None:
        """
        清除用户会话（远程命令接口）
        """
        session_id = self._message_session_service().clear(self._session_user_key(userid, channel, source))
        if session_id:
            logger.info(f"已清除用户 {userid} 的会话: {session_id}")

        # 如果有会话ID，同时清除智能体的会话记忆
        if session_id:
            self._schedule_agent_session_clear(session_id, userid)

            self.post_message(
                Message(
                    channel=channel,
                    source=source,
                    title="智能体会话已清除，下次将创建新的会话",
                    userid=userid,
                    save_history=False,
                )
            )
        else:
            self.post_message(
                Message(
                    channel=channel,
                    source=source,
                    title="您当前没有活跃的智能体会话",
                    userid=userid,
                    save_history=False,
                )
            )

    def remote_stop_agent(
            self,
            channel: NotificationChannel,
            userid: Union[str, int],
            source: Optional[str] = None,
    ) -> None:
        """
        应急停止当前正在执行的Agent推理（远程命令接口）。
        与 /clear_session 不同，此命令不会清除会话和记忆，
        停止后用户仍可继续对话。
        """
        # 查找用户的会话ID（不弹出，保留会话）
        session_info = self._message_session_service().get(self._session_user_key(userid, channel, source))
        if session_info:
            session_id, _ = session_info
            manager = get_running_agent_manager()
            try:
                if manager is None:
                    stopped = False
                else:
                    future = asyncio.run_coroutine_threadsafe(
                        manager.stop_current_task(session_id=session_id),
                        main_loop_registry.require(),
                    )
                    stopped = future.result(timeout=10)
            except Exception as e:
                logger.warning(f"停止Agent推理失败: {e}")
                stopped = False

            if stopped:
                self.post_message(
                    Message(
                        channel=channel,
                        source=source,
                        title="智能体推理已应急停止，会话记忆已保留，您可以继续对话",
                        userid=userid,
                        save_history=False,
                    )
                )
            else:
                self.post_message(
                    Message(
                        channel=channel,
                        source=source,
                        title="当前没有正在执行的智能体任务",
                        userid=userid,
                        save_history=False,
                    )
                )
        else:
            self.post_message(
                Message(
                    channel=channel,
                    source=source,
                    title="您当前没有活跃的智能体会话",
                    userid=userid,
                    save_history=False,
                )
            )

    @staticmethod
    def _format_token_count(value: Optional[int]) -> str:
        """
        格式化 token 数量，未报告的用量显示为未知。
        """
        return f"{value:,}" if value is not None else "未知"

    @classmethod
    def _format_session_status_text(cls, status: Dict[str, Any]) -> str:
        """
        把会话上下文、模型调用和用量统计转换为用户可读状态。
        """
        context_window_tokens = status.get("context_window_tokens")
        last_input_tokens = status.get("last_input_tokens")
        if context_window_tokens and status.get("model_call_count"):
            context_ratio = status.get("last_context_usage_ratio")
            if (
                context_ratio is None
                and status.get("last_input_usage_available") is True
                and last_input_tokens is not None
            ):
                context_ratio = last_input_tokens / context_window_tokens
            context_usage_text = (
                f"{cls._format_token_count(last_input_tokens)} / "
                f"{cls._format_token_count(context_window_tokens)} "
                f"({context_ratio * 100:.2f}%)"
                if context_ratio is not None
                else f"{cls._format_token_count(last_input_tokens)} / "
                f"{cls._format_token_count(context_window_tokens)}"
            )
        else:
            context_usage_text = "暂无模型调用数据"

        lines = [
            f"会话ID: {status.get('session_id') or '未知'}",
            f"执行状态: {'运行中' if status.get('is_processing') else '空闲'}",
            f"当前模型: {status.get('model') or '未知'}",
            f"上下文窗口: {cls._format_token_count(context_window_tokens)} tokens",
            f"最近一次上下文占用: {context_usage_text}",
        ]
        if status.get("last_request_estimate_available"):
            estimated_tokens = status.get("last_estimated_input_tokens")
            estimated_ratio = status.get("last_estimated_input_ratio")
            estimate_text = (
                f"{cls._format_token_count(estimated_tokens)} / "
                f"{cls._format_token_count(context_window_tokens)}"
            )
            if estimated_ratio is not None:
                estimate_text += f" ({estimated_ratio * 100:.2f}%)"
            if status.get("last_estimated_over_input_limit"):
                estimate_text += "，估算已超输入上限"
            lines.extend(
                [
                    f"最终请求估算: {estimate_text}",
                    "估算组成: "
                    f"消息 {cls._format_token_count(status.get('last_estimated_message_tokens'))} / "
                    f"系统 {cls._format_token_count(status.get('last_estimated_system_tokens'))} / "
                    f"工具 {cls._format_token_count(status.get('last_estimated_tool_tokens'))} / "
                    f"其中图片固定成本 {cls._format_token_count(status.get('last_estimated_multimodal_tokens'))}",
                ]
            )
            actual_input_tokens = status.get("last_actual_input_tokens")
            estimate_error_tokens = status.get("last_estimate_error_tokens")
            if actual_input_tokens is not None and estimate_error_tokens is not None:
                estimate_error_ratio = status.get("last_estimate_error_ratio")
                error_text = (
                    f"实际 {cls._format_token_count(actual_input_tokens)} / "
                    f"误差 {estimate_error_tokens:+,}"
                )
                if estimate_error_ratio is not None:
                    error_text += f" ({estimate_error_ratio:+.2%})"
                lines.append(f"估算校准: {error_text}")
        lines.append(
            f"最近一次 tokens: 输入 {cls._format_token_count(status.get('last_input_tokens'))} / 输出 {cls._format_token_count(status.get('last_output_tokens'))} / 总计 {cls._format_token_count(status.get('last_total_tokens'))}"
        )
        if status.get("last_cache_usage_available"):
            last_cache_ratio = status.get("last_cache_hit_ratio")
            lines.append(
                "最近一次缓存: "
                f"命中 {cls._format_token_count(status.get('last_cache_read_input_tokens'))} / "
                f"写入 {cls._format_token_count(status.get('last_cache_write_input_tokens'))} / "
                f"未命中 {cls._format_token_count(status.get('last_uncached_input_tokens'))}"
                + (
                    f" ({last_cache_ratio * 100:.2f}%)"
                    if last_cache_ratio is not None
                    else ""
                ),
            )
        if status.get("cache_usage_available"):
            total_cache_ratio = status.get("total_cache_hit_ratio")
            lines.append(
                "当前会话累计缓存: "
                f"命中 {cls._format_token_count(status.get('total_cache_read_input_tokens'))} / "
                f"写入 {cls._format_token_count(status.get('total_cache_write_input_tokens'))} / "
                f"未命中 {cls._format_token_count(status.get('total_uncached_input_tokens'))}"
                + (
                    f" ({total_cache_ratio * 100:.2f}%)"
                    if total_cache_ratio is not None
                    else ""
                ),
            )
        pending_messages = status.get("pending_messages", 0)
        queue_capacity = status.get("queue_capacity")
        pending_text = (
            f"{pending_messages} / {queue_capacity}"
            if queue_capacity
            else str(pending_messages)
        )
        lines.extend(
            [
                f"当前会话累计 tokens: 输入 {cls._format_token_count(status.get('total_input_tokens'))} / 输出 {cls._format_token_count(status.get('total_output_tokens'))} / 总计 {cls._format_token_count(status.get('total_tokens'))}",
                f"模型调用次数: {status.get('model_call_count', 0)}",
                f"排队消息数: {pending_text}",
                f"最后更新: {status.get('last_updated_at') or '暂无'}",
            ]
        )
        if status.get("queue_rejections"):
            lines.append(f"排队拒绝次数: {status['queue_rejections']}")
        if status.get("shutdown_pending"):
            lines.append("会话状态: 正在停止")
        return "\n".join(lines)

    def remote_session_status(
            self,
            channel: NotificationChannel,
            userid: Union[str, int],
            source: Optional[str] = None,
    ) -> None:
        """
        查询当前用户的智能体会话状态。
        """
        session_info = self._message_session_service().get(self._session_user_key(userid, channel, source))
        if not session_info:
            self.post_message(
                Message(
                    channel=channel,
                    source=source,
                    title="您当前没有活跃的智能体会话",
                    userid=userid,
                    save_history=False,
                )
            )
            return

        session_id, _ = session_info
        manager = get_running_agent_manager()
        if manager is None:
            self.post_message(
                Message(
                    channel=channel,
                    source=source,
                    title="您当前没有活跃的智能体会话",
                    userid=userid,
                    save_history=False,
                )
            )
            return
        status = manager.get_session_status(session_id=session_id)
        self.post_message(
            Message(
                channel=channel,
                source=source,
                title="当前智能体会话状态",
                text=self._format_session_status_text(status),
                userid=userid,
                save_history=False,
            )
        )

    def _handle_ai_message(
            self,
            text: str,
            channel: NotificationChannel,
            source: str,
            userid: Union[str, int],
            username: str,
            original_message_id: Optional[Union[str, int]] = None,
            original_chat_id: Optional[str] = None,
            images: Optional[List[IncomingMessage.MessageImage]] = None,
            files: Optional[List[IncomingMessage.MessageAttachment]] = None,
            session_id: Optional[str] = None,
            has_audio_input: bool = False,
            is_channel_admin: Optional[bool] = None,
            conversation_context: tuple[str, ...] = (),
    ) -> bool:
        """
        提交智能体任务，保留当前说话人的原始指令与会话参考文本。

        :param conversation_context: 同一来源和群组的临时参考文本
        """
        try:
            if not self._ensure_agent_chat_available(
                channel, source, userid, username, original_chat_id, is_channel_admin,
            ):
                return False

            manager = get_running_agent_manager()
            if manager is None:
                self.post_message(
                    Message(
                        channel=channel,
                        source=source,
                        userid=userid,
                        username=username,
                        title="MoviePilot智能助手服务尚未就绪，请稍后重试",
                        save_history=False, original_chat_id=original_chat_id,
                    )
                )
                return False

            images = IncomingMessage.MessageImage.normalize_list(images)

            if self._has_ai_prefix(text):
                # 前缀匹配不区分大小写，但保留原始正文避免改变用户输入内容。
                user_message = text[len(self._ai_prefix):].strip()
            else:
                user_message = text.strip()

            if not user_message and not images and not files:
                self.post_message(
                    Message(
                        channel=channel,
                        source=source,
                        userid=userid,
                        username=username,
                        title="请输入您的问题或需求",
                        save_history=False, original_chat_id=original_chat_id,
                    )
                )
                return False

            session_key = self._session_user_key(userid, channel, source, original_chat_id)
            session_id = session_id or self._get_or_create_session_id(session_key)
            self._bind_session_id(session_key, session_id)

            # 将可直接输入给 LLM 的附件统一转换为 data URL
            original_images = images
            image_data_urls: Optional[list[str]] = None
            all_files = list(files or [])
            if images and supports_image_input(
                    provider=self.runtime_config.llm_provider,
                    model=self.runtime_config.llm_model,
            ):
                image_data_urls = self._download_attachments_to_data_urls(
                    images, channel, source
                )
                if original_images and not image_data_urls and not user_message and not files:
                    self.post_message(
                        Message(
                            channel=channel,
                            source=source,
                            userid=userid,
                            username=username,
                            title="附件读取失败，请稍后重试",
                            save_history=False, original_chat_id=original_chat_id,
                        )
                    )
                    return False
            elif images:
                image_attachments = self._build_image_attachments(images)
                if original_images and not image_attachments and not user_message and not files:
                    self.post_message(
                        Message(
                            channel=channel,
                            source=source,
                            userid=userid,
                            username=username,
                            title="附件读取失败，请稍后重试",
                            save_history=False, original_chat_id=original_chat_id,
                        )
                    )
                    return False
                all_files.extend(image_attachments)
                images = None

            prepared_files = self._prepare_agent_files(
                session_id=session_id,
                files=all_files,
                channel=channel,
                source=source,
            )
            if all_files and not prepared_files and not user_message and not image_data_urls:
                self.post_message(
                    Message(
                        channel=channel,
                        source=source,
                        userid=userid,
                        username=username,
                        title="文件读取失败，请稍后重试",
                        save_history=False, original_chat_id=original_chat_id,
                    )
                )
                return False

            process_kwargs: dict[str, Any] = {
                "session_id": session_id,
                "user_id": str(userid),
                "message": user_message,
                "images": image_data_urls,
                "files": prepared_files,
                "channel": channel.value if channel else None,
                "source": source,
                "username": username,
                "is_channel_admin": is_channel_admin,
                "conversation_context": conversation_context,
                "original_message_id": str(original_message_id)
                if original_message_id
                else None,
                "original_chat_id": original_chat_id,
            }
            if has_audio_input:
                process_kwargs["has_audio_input"] = True
            process_kwargs.update(_agent_interaction_parameters(userid, channel, source, original_chat_id))
            authorization = get_channel_authorization()
            if authorization is not None and channel not in {NotificationChannel.Web, NotificationChannel.WebAgent}:
                task_user = authorization.rule_task_principal(channel.value, source, str(userid))
                if task_user is not None:
                    process_kwargs.update(
                        authorization_id=task_user.authorization_id, execution_user_id=task_user.id,
                        execution_user_identity=task_user.notification_identity, is_channel_admin=False,
                    )
            # 在事件循环中处理，并消费跨线程 Future 的失败，避免队列满时静默丢消息。
            submission_future = asyncio.run_coroutine_threadsafe(
                manager.process_message(**process_kwargs),
                main_loop_registry.require(),
            )

            if submission_future is not None:
                submission_future.add_done_callback(partial(
                    self._report_agent_submission_failure, channel=channel, source=source,
                    userid=userid, username=username, original_message_id=original_message_id,
                    original_chat_id=original_chat_id,
                ))
            return True

        except Exception as e:
            logger.error(f"处理AI智能体消息失败: {e}", exc_info=True)
            self.messagehelper.put("智能助手执行失败，请稍后重试", role="system", title="MoviePilot助手", level="error")
            return False

    def _report_agent_submission_failure(
        self, completed: Future[Any], *, channel: NotificationChannel, source: str,
        userid: Union[str, int], username: str, original_message_id: Optional[Union[str, int]],
        original_chat_id: Optional[str],
    ) -> None:
        """
        消费跨线程消息提交结果并反馈排队或服务错误。
        """
        try:
            completed.result()
        except BaseException as error:
            if isinstance(
                    error,
                    (asyncio.CancelledError, FutureCancelledError),
            ):
                return
            error_code = getattr(error, "code", None)
            if error_code == "agent_manager_queue_full":
                title = "智能助手当前排队已满，请稍后重试"
            elif error_code == "agent_manager_unavailable":
                title = "智能助手服务暂不可用，请稍后重试"
            else:
                title = "智能助手处理失败，请查看日志"
            logger.warning(f"Agent 消息提交失败: {error}")
            try:
                self.post_message(
                    Message(
                        channel=channel,
                        source=source,
                        userid=userid,
                        username=username,
                        title=title,
                        original_message_id=original_message_id,
                        original_chat_id=original_chat_id,
                        save_history=False,
                    )
                )
            except Exception as report_error:
                logger.error(f"发送 Agent 提交失败提示失败: {report_error}")

    def _transcribe_audio_refs(
            self, audio_refs: List[str], channel: NotificationChannel, source: str
    ) -> Optional[str]:
        """
        下载并识别语音消息，仅处理当前已接入的渠道。
        """
        if not audio_refs:
            return None
        if not is_audio_input_available():
            logger.warning("音频输入能力未配置或未启用，跳过语音识别")
            return None

        transcripts = []
        for audio_ref in audio_refs:
            try:
                plan = self._attachment_read_plan("audio", audio_ref, channel, source=source)
                content = self._execute_attachment_read(plan, source) if plan else None
                filename = (plan.audio_filename if plan.exact_filename else self._guess_audio_filename(audio_ref, default=plan.audio_filename)) if plan else "input.ogg"
                if not plan and audio_ref.startswith("http"):
                    content, _ = _read_message_http(audio_ref)
                    filename = self._guess_audio_filename(audio_ref)

                if not isinstance(content, bytes) or not content:
                    logger.warning(
                        "语音下载失败，跳过识别: channel=%s, source=%s, ref=%s",
                        channel.value if channel else None,
                        source,
                        audio_ref,
                    )
                    continue

                transcript = transcribe_audio(
                    content=content, filename=filename
                )
                if transcript:
                    transcripts.append(transcript)
                    logger.info(
                        "语音识别成功: channel=%s, source=%s, ref=%s, text_len=%s",
                        channel.value if channel else None,
                        source,
                        audio_ref,
                        len(transcript),
                    )
            except Exception as err:
                logger.error(f"语音识别失败: {err}")

        return "\n".join(transcripts).strip() if transcripts else None

    @staticmethod
    def _guess_audio_filename(audio_ref: str, default: str = "input.ogg") -> str:
        """
        根据引用中的扩展名推测音频文件名，便于 STT 服务识别格式。
        """
        if not audio_ref:
            return default
        raw_ref = unquote(audio_ref).split("?", 1)[0].split("#", 1)[0]
        match = re.search(
            r"([^/]+\.(mp3|m4a|wav|ogg|oga|opus|aac|amr|flac|mpga|mpeg|webm))$",
            raw_ref,
            flags=re.IGNORECASE,
        )
        if match:
            return match.group(1)
        return default

    def _download_attachments_to_data_urls(
            self,
            attachments: List[IncomingMessage.MessageImage],
            channel: NotificationChannel,
            source: str,
    ) -> Optional[List[str]]:
        """
        下载可直接提供给 LLM 的附件内容，并统一转换为 data URL。
        """
        normalized_attachments = IncomingMessage.MessageImage.normalize_list(attachments) or []
        if not normalized_attachments:
            return None
        data_urls: list[str] = []
        for attachment in normalized_attachments:
            attachment_ref = attachment.ref
            try:
                before_count = len(data_urls)
                if attachment_ref.startswith("data:"):
                    data_urls.append(attachment_ref)
                else:
                    plan = self._attachment_read_plan("image", attachment_ref, channel, source=source)
                    value = self._execute_attachment_read(plan, source) if plan else None
                    if isinstance(value, str) and value:
                        data_urls.append(value)
                    elif not plan and attachment_ref.startswith("http"):
                        content, headers = _read_message_http(attachment_ref)
                        if content:
                            encoded = base64.b64encode(content).decode()
                            data_urls.append(f"data:{headers.get('Content-Type', 'image/jpeg')};base64,{encoded}")

                if len(data_urls) > before_count:
                    logger.info(
                        "附件读取成功并已转换为 data URL: channel=%s, source=%s, ref=%s, mime_type=%s",
                        channel.value if channel else None,
                        source,
                        attachment_ref,
                        attachment.mime_type,
                    )
            except Exception as err:
                logger.error(
                    "附件读取失败，无法转换为 data URL: channel=%s, source=%s, ref=%s, error=%s",
                    channel.value if channel else None,
                    source,
                    attachment_ref,
                    err,
                )
        return data_urls if data_urls else None

    def _build_image_attachments(
            self, images: List[IncomingMessage.MessageImage]
    ) -> List[IncomingMessage.MessageAttachment]:
        """
        将图片引用转换为附件描述，以便按文件方式交给 Agent 处理。
        """
        images = IncomingMessage.MessageImage.normalize_list(images) or []
        if not images:
            return []

        attachments = []
        for index, image in enumerate(images, start=1):
            image_ref = image.ref
            if not image_ref:
                continue
            name = image.name or self._guess_image_attachment_name(image_ref, index)
            mime_type = image.mime_type or self._guess_image_mime_type(image_ref, name)
            attachments.append(
                IncomingMessage.MessageAttachment(
                    ref=image_ref,
                    name=name,
                    mime_type=mime_type,
                    size=image.size,
                )
            )
        return attachments

    def _prepare_agent_files(
            self,
            session_id: str,
            files: Optional[List[IncomingMessage.MessageAttachment]],
            channel: NotificationChannel,
            source: str,
    ) -> Optional[List[dict[str, Any]]]:
        """
        下载用户上传的附件，落盘到临时目录，并生成 Agent 可消费的文件描述。
        """
        if not files:
            return None

        prepared_files = []
        for attachment in files:
            payload = {
                "name": attachment.name,
                "mime_type": attachment.mime_type,
                "size": attachment.size,
                "ref": attachment.ref,
                "status": "download_failed",
            }
            try:
                content = self._download_message_file_bytes(
                    file_ref=attachment.ref,
                    channel=channel,
                    source=source,
                )
                if not content:
                    prepared_files.append(payload)
                    continue

                local_path = self._save_agent_attachment(
                    session_id=session_id,
                    filename=attachment.name,
                    content=content,
                    mime_type=attachment.mime_type,
                )
                payload.update(
                    {
                        "local_path": str(local_path),
                        "status": "ready",
                    }
                )
            except Exception as err:
                logger.error(f"准备附件上下文失败: {attachment.ref}, error: {err}", exc_info=True)
                payload["error"] = "附件读取失败，请稍后重试"
            prepared_files.append(payload)

        return prepared_files or None

    def _download_message_file_bytes(
            self, file_ref: str, channel: NotificationChannel, source: str
    ) -> Optional[bytes]:
        """
        下载消息附件的原始字节内容。
        """
        if not file_ref:
            return None
        if file_ref.startswith("data:"):
            return self._decode_data_url_bytes(file_ref)
        plan = self._attachment_read_plan("file", file_ref, channel, source=source)
        if plan is not None:
            value = self._execute_attachment_read(plan, source)
            return self._decode_data_url_bytes(value) if isinstance(value, str) else value
        if file_ref.startswith("http"):
            content, _ = _read_message_http(file_ref)
            return content
        return None

    @staticmethod
    def _attachment_read_plan(kind: str, reference: str, channel: NotificationChannel, *, source: str | None = None) -> MessageAttachmentRead | None:
        """
        让当前平台解释附件协议，未知平台只保留通用 HTTP/data 路径。
        """
        # 显式 URI 由唯一声明该 scheme 的模块解释，保留旧混合附件/插件协议。
        scheme = reference.partition(":")[0]
        owners = [entry for entry in channel_platform.platform_catalog().providers() if scheme in entry.attachment_schemes]
        if owners:
            return owners[0].attachment_reference(kind, reference) if len(owners) == 1 else None
        provider = None
        if source:
            try:
                provider = ChannelAuthorizationService.notification(channel.value, source).type
            except PermissionError:
                pass
        try:
            platform = channel_platform.platform_for_channel(channel.value, provider=provider)
        except ValueError:
            return None
        return platform.attachment_reference(kind, reference)

    def _execute_attachment_read(self, plan: MessageAttachmentRead, source: str) -> bytes | str | None:
        """
        沿既有模块调度执行下载，不解释平台 URI 或读取其他连接凭据。
        """
        if plan.url is not None:
            content, _ = _read_message_http(plan.url)
            return content
        if plan.method is None:
            return None
        value = self.run_module(plan.method, source=source, **plan.parameters)
        if plan.encoding == "base64_jpeg" and isinstance(value, str) and value:
            return f"data:image/jpeg;base64,{value}"
        if isinstance(value, (bytes, str)):
            return value
        return None

    def _save_agent_attachment(
            self,
            session_id: str,
            filename: Optional[str],
            content: bytes,
            mime_type: Optional[str] = None,
    ) -> Path:
        """
        将用户上传文件写入临时目录，并返回本地路径。
        """
        safe_name = self._sanitize_attachment_name(filename, mime_type)
        base_dir = self.runtime_config.temporary_path / "agent_uploads" / session_id
        base_dir.mkdir(parents=True, exist_ok=True)

        file_id = uuid.uuid4().hex[:8]
        local_path = base_dir / f"{file_id}_{safe_name}"
        local_path.write_bytes(content or b"")
        return local_path

    @staticmethod
    def _sanitize_attachment_name(
            filename: Optional[str], mime_type: Optional[str] = None
    ) -> str:
        """
        规范化附件文件名，避免路径穿越和非法字符。
        """
        name = Path(filename or "attachment").name
        name = re.sub(r"[^\w.\-]+", "_", name, flags=re.ASCII).strip("._")
        if not name:
            name = "attachment"
        if "." not in name:
            mime = (mime_type or "").split(";", 1)[0].strip().lower()
            default_ext = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/gif": ".gif",
                "image/webp": ".webp",
                "image/bmp": ".bmp",
                "application/json": ".json",
                "text/plain": ".txt",
                "text/markdown": ".md",
                "text/csv": ".csv",
            }.get(mime)
            if default_ext:
                name = f"{name}{default_ext}"
        return name

    @staticmethod
    def _guess_image_attachment_name(image_ref: str, index: int) -> str:
        """
        根据图片引用推测附件名。
        """
        if not image_ref:
            return f"image_{index}.jpg"
        if image_ref.startswith("data:"):
            mime_part = image_ref[5:].split(";", 1)[0].strip().lower()
            ext = mimetypes.guess_extension(mime_part) or ".jpg"
            return f"image_{index}{ext}"

        parsed = urlparse(unquote(image_ref))
        name = Path(parsed.path).name if parsed.path else ""
        if name and "." in name:
            return name
        return f"image_{index}.jpg"

    @staticmethod
    def _guess_image_mime_type(image_ref: str, filename: Optional[str]) -> str:
        """
        根据图片引用或文件名推测 MIME 类型。
        """
        if image_ref and image_ref.startswith("data:"):
            mime = image_ref[5:].split(";", 1)[0].strip().lower()
            return mime or "image/jpeg"
        guessed, _ = mimetypes.guess_type(filename or "")
        if guessed and guessed.startswith("image/"):
            return guessed
        return "image/jpeg"

    @staticmethod
    def _decode_data_url_bytes(data_url: Optional[str]) -> Optional[bytes]:
        """
        将 data URL 解码为原始字节。
        """
        if not data_url or not data_url.startswith("data:"):
            return None
        try:
            _, payload = data_url.split(",", 1)
        except ValueError:
            return None
        try:
            return base64.b64decode(payload)
        except Exception as e:
            logger.error(e)
            return None
