"""
外部消息接入、授权与普通命令和媒体交互路由。
"""

import time
import unicodedata
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

import app.application.messaging.channel as channel_platform
from app.application.messaging import router as interaction_router
from app.application.messaging.ingress import claim_verified_event
from app.application.messaging.interaction import (
    InteractionContext,
    InteractionDispatch,
    scoped_interaction,
)
from app.application.messaging.media import media_interaction_manager
from app.application.messaging.message import scoped_message_reply
from app.application.messaging.plugin import PluginInputInteractionHandler
from app.application.messaging.site import site_interaction_manager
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
from app.runtime.log import logger
from app.schemas.message import IncomingMessage, Message
from app.schemas.notification import ChannelCapabilityManager
from app.schemas.types import EventType, MessageType, NotificationChannel

if TYPE_CHECKING:
    from app.application.security.user import UserSnapshot


class MessageChain(ChainBase):
    """
    外来消息处理链
    """

    # 用户会话信息按渠道、接入源与用户组合键隔离，旧直接调用保留原始键。
    # 会话超时时间（分钟）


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
        if not info or info.channel in {NotificationChannel.Web}:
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
    ) -> None:
        """
        识别消息内容并执行对应操作。

        外部渠道中以 ASCII 标点或符号开头的纯文本优先交给插件，避免验证码等插件输入被
        普通命令抢占或写入普通消息历史；斜杠命令和 Web 聊天仍按原路由处理。

        """
        if not channel_interaction_is_enabled(channel, source):
            return
        text = text or ""
        images = IncomingMessage.MessageImage.normalize_list(images)
        is_special_plugin_text = (
            channel not in {NotificationChannel.Web}
            and not any((images, audio_refs, files, callback_data))
            and self._is_special_plugin_text(text)
        )
        if self._handle_channel_authorization(
                channel, source, userid, username, text, callback_data,
                allow_plugin_input=is_special_plugin_text,
                original_chat_id=original_chat_id, conversation_type=conversation_type,
        ):
            return

        normalized_callback = self._normalize_callback_data(text, callback_data)

        processing_status = None
        processing_finish_deferred = False
        try:
            # 保留附件存在标记，普通文本控制不消费附件消息。
            has_audio_input = bool(audio_refs)


            authorization = get_channel_authorization()
            channel_managed = authorization is not None and channel not in {NotificationChannel.Web}
            if channel_managed and authorization is not None:
                is_channel_admin = authorization.is_admin(channel.value, source, str(userid))

            interaction_context = InteractionContext(
                channel=channel,
                source=source,
                user_id=userid,
                username=username,
                original_message_id=original_message_id,
                original_chat_id=original_chat_id,
                is_channel_admin=is_channel_admin,
            )

            is_non_admin_web = (
                channel in {NotificationChannel.Web}
                and is_channel_admin is False
            )

            if is_special_plugin_text and not is_non_admin_web:
                # 插件验证码等专用输入不进入普通历史或传统命令路由。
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


            # 回调消息不写入普通用户消息历史
            if normalized_callback is None:
                self._record_user_message(
                    channel=channel,
                    source=source,
                    userid=userid,
                    username=username,
                    text=text,
                )

            processing_status = self._mark_message_processing_started(
                channel=channel, source=source, userid=userid,
                original_message_id=original_message_id, original_chat_id=original_chat_id, text=text,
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

    def _dispatch_member_media_text(
        self, context: InteractionContext, text: str, principal: "UserSnapshot",
    ) -> bool:
        """
        仅在传统媒体交互范围内处理已批准普通成员的文本输入，不进入旧管理会话。

        :param context: 本次渠道消息上下文
        :param text: 当前文本消息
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


    def _handle_channel_member_message(
        self, context: InteractionContext, text: str, callback_data: Optional[str],
        images: Optional[List[IncomingMessage.MessageImage]], files: Optional[List[IncomingMessage.MessageAttachment]],
        has_audio_input: bool,
    ) -> Optional[bool]:
        """
        受控处理普通及待审批成员消息，媒体回调始终按成员实时权限执行。

        :param context: 平台消息上下文及刚复核的管理员标记
        :param text: 转写后的本次输入
        :param callback_data: 媒体交互的结构化回调载荷
        :param images: 归一化图片附件
        :param files: 文件附件
        :param has_audio_input: 是否已有语音输入
        :return: None 表示继续原路由；布尔值表示本次已处理及是否延后结束状态
        """
        if context.is_channel_admin:
            return None
        if callback_data is not None:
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
            self._dispatch_member_media_text(context, text, principal)
        return False

    def _handle_channel_authorization(
        self, channel: NotificationChannel, source: str, userid: Union[str, int],
        username: str, text: str, callback_data: Optional[str],
        *, original_chat_id: Optional[str] = None,
        conversation_type: str = "unknown",
        allow_plugin_input: bool = False,
    ) -> bool:
        """
        在命令和媒体交互前处理申请并统一检查渠道成员状态。

        缺失或待审批成员的 ASCII 标点/符号开头纯文本可继续交给插件消息入口；其它未授权消息
        仍只收到申请入口。已授权普通成员不能执行传统管理命令。

        :param allow_plugin_input: 调用方已排除回调、附件及 Web 聊天的插件专用纯文本标记
        :return: 已处理授权控制或拒绝本次消息时返回 True
        """
        service = get_channel_authorization()
        if service is None or channel in {NotificationChannel.Web}:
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
                    self.post_message(Message(mtype=MessageType.Manual,
                                              title="有新的渠道授权申请", text=f"{username} · {source}\n请打开用户管理右下角的渠道授权处理。", save_history=False))
                return True
            if policy and policy.admission in {"rules", "open"} and not (member and member.status == "approved"):
                return self._handle_rule_admission(
                    service, channel, source, userid, username, text, value, callback_data, original_chat_id,
                    pending=member is None or member.status == "pending", admission=policy.admission,
                )
            if (
                member is None or member.status == "pending"
            ) and allow_plugin_input:
                return False
            if member is None or member.status != "approved":
                if (member is None or member.status == "pending") and self._handle_contextual_media(
                    service, channel, source, userid, username, text, value, bool(callback_data), original_chat_id,
                ):
                    return True
                self.post_message(Message(
                    channel=channel, source=source, userid=userid, original_chat_id=original_chat_id, title="此操作需要管理员授权",
                    text="点击申请使用，或发送“申请使用”。批准后重新发送要执行的操作。",
                    buttons=[[{"text": "申请使用", "callback_data": "authorization:apply"}, {"text": "绑定已有账号", "callback_data": "authorization:bind"}]], save_history=False,
                ))
                return True
            principal = service.principal(member.id)
            traditional_command = value.startswith("/")
            traditional_callback = (
                bool(callback_data or text.startswith("CALLBACK:"))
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
        original_chat_id: Optional[str], *, pending: bool, admission: str,
    ) -> bool:
        """
        为尚未批准的成员执行规则或开放准入。

        开放准入和规则准入继续使用各自的媒体能力范围。
        """
        service.notification(channel.value, source)
        if pending:
            if self._handle_contextual_media(
                service, channel, source, userid, username, text, value, bool(callback_data), original_chat_id,
            ):
                return True
        self.post_message(Message(
            channel=channel, source=source, userid=userid, original_chat_id=original_chat_id,
            title=("此操作需要符合当前连接的审批规则。" if admission == "rules"
                   else "此连接开放搜索、订阅和下载，其他操作需要相应授权。"),
            save_history=False,
        ))
        return True


    def _handle_contextual_media(
        self, service: ChannelAuthorizationService, channel: NotificationChannel, source: str,
        userid: Union[str, int], username: str, text: str, value: str, is_callback: bool,
        chat_id: Optional[str], *, allow_implicit_search: bool = True,
    ) -> bool:
        """
        按当前连接的准入范围处理传统媒体交互。

        :param allow_implicit_search: 是否将普通文本交给媒体标题搜索，未启用时只消费现有媒体会话
        """
        config = service.notification(channel.value, source)
        if not service.context_scopes(config, str(userid)):
            return False
        media = _MediaInteractionChain()
        if is_callback or text.startswith("CALLBACK:"):
            return media.handle_callback_interaction(
                value, channel, source, userid, username, original_chat_id=chat_id,
            ) if media.parse_callback(value) else False
        plain = text
        if plain.startswith("/"):
            return False
        return media.handle_text_interaction(
            channel, source, userid, username, plain, original_chat_id=chat_id,
            allow_implicit_search=allow_implicit_search,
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
    ) -> bool:
        """
        执行普通命令、媒体会话与插件消息路由。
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
            channel in {NotificationChannel.Web}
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

        if text.startswith("/"):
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


        # 最近活动的传统交互会话（按创建时间选择，避免旧会话抢占新输入）
        if self._interaction_router().dispatch_active_text(context, text):
            return False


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

        :return: 是否延迟结束处理中状态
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
