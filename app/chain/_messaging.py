"""
消息处理与通知发送 混入类。

从 ChainBase 拆出的消息域：渠道输入状态机、通知派发规范化、消息渲染、
隔离路由与队列发送。方法经 MRO 解析，依赖 ChainBase 实例的 run_module、
eventmanager、messageoper、messagequeue 等协作对象。
"""
import copy
from collections.abc import Generator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, ClassVar, Dict, List, Optional, Union, cast

from app.application.messaging.delivery import (
    collect_notification_preflight,
    managed_notification_dispatch,
    notification_preflight_required,
    prepare_notification_messages,
    publish_notification_progress,
)
from app.application.messaging.message import MessageTemplateHelper, apply_message_reply
from app.application.messaging.template.context import NotificationFacts, format_notification_time
from app.application.notification import get_notification_missing_user_policy, get_notification_switch
from app.application.security.user import ChainUserRepository, OwnerNotificationSettings
from app.chain._contracts import ChainRuntimeMixinHost
from app.domain.context import Context, MediaInfo, MusicInfo, TorrentInfo
from app.domain.meta.metabase import MetaBase
from app.foundation.identity import normalize_internal_user_id
from app.runtime.correlation import correlation_scope
from app.runtime.log import logger
from app.schemas.event import NotificationEventData, NotificationInterceptEventData
from app.schemas.message import Message, MessageResponse
from app.schemas.notification import ChannelCapability, ChannelCapabilityManager
from app.schemas.transfer import TransferInfo
from app.schemas.types import ChainEventType, EventType, NotificationChannel


class _IncompleteNotificationDelivery(RuntimeError):
    """
    本路由仍有未确认的投递分段。
    """


@dataclass(frozen=True, slots=True)
class _NotificationRouteLookup:
    """
    通知路由状态机请求读取指定用户的渠道设置。

    :param username: 需要查询个人通知设置的 MoviePilot 用户名；None 表示查询所有启用账号
    :param log_message: 执行本次路由查询前记录的中文诊断说明
    :param owner_identity: 已确认的稳定业务归属，为空时使用用户名兼容读取
    """

    username: Optional[str]
    log_message: str
    owner_identity: str | None = None


_NotificationLookupResult = Union[Mapping[str, object], OwnerNotificationSettings, None]


@dataclass(frozen=True, slots=True)
class _NotificationRouteDelivery:
    """
    通知路由状态机产出的单次投递决策。

    :param message: 已确定目标和用户范围的待投递消息
    :param immediately: 是否立即发送，False 时进入消息队列
    """

    message: Message
    immediately: bool


@dataclass(frozen=True, slots=True)
class _NotificationRouteLog:
    """
    通知路由状态机产出的无投递日志决策。

    :param message: 本次不投递或回退决策需要记录的中文说明
    """

    message: str


_NotificationRouteStep = Union[
    _NotificationRouteLookup,
    _NotificationRouteDelivery,
    _NotificationRouteLog,
]


def _notification_broadcast_message(
    message: Message,
    broadcast_targets: Mapping[str, tuple[str, ...]],
    delivered_targets: list[Mapping[str, object]],
) -> Message:
    """
    为所有用户消息补充逐账号渠道目标，保留原目标并排除已投递账号。

    :param message: 尚未修改的原通知，不在本方法中原地变更
    :param broadcast_targets: 仓储确认的启用账号身份，其他渠道继续使用自身默认投递规则
    :param delivered_targets: 本次路由已发送的用户目标，避免组合范围重复投递
    :return: 携带明确目标及所有用户范围的独立消息
    """
    routed = copy.deepcopy(message)
    targets = dict(routed.targets or {})
    for channel, owners in broadcast_targets.items():
        if owners and not targets.get(channel):
            targets[channel] = tuple(
                owner for owner in owners
                if all(previous.get(channel) != owner for previous in delivered_targets)
            )
    routed.targets = targets or None
    routed.set_notification_route_scope("all")
    return routed


def _notification_lookup_targets(result: _NotificationLookupResult) -> Optional[Mapping[str, object]]:
    """
    取出按用户名或按所有用户查询的通知地址。

    :param result: 通知地址、归属快照或空查询结果
    :return: 路由查询直接返回的通知目标；其他结果为空
    """
    return result if isinstance(result, Mapping) else None


def _notification_personal_route(
    message: Message, superuser: str, admin_sent: bool, missing_user: str, owner: OwnerNotificationSettings | None,
) -> Generator[_NotificationRouteStep, _NotificationLookupResult, bool | None]:
    """
    处理个人路由。已确认的订阅归属失效时直接跳过个人通知。

    :param message: 本次路由专用的消息副本，在此设置通知目标
    :param superuser: 配置中的管理员用户名
    :param admin_sent: 之前的路由是否已安排管理员投递
    :param missing_user: 旧操作用户缺失时的通知策略
    :param owner: 按稳定订阅归属读取的当前账号快照
    :return: 更新后的管理员投递状态；跳过本路由时为 None
    """
    if message.subscription_owner_identity is not None:
        if owner is None or not owner.targets:
            return None
        message.targets = dict(owner.targets)
        message.set_notification_route_scope("user")
        return admin_sent

    username = cast(Optional[str], message.username)
    if username:
        settings = _notification_lookup_targets((yield _NotificationRouteLookup(
            username=username, log_message=f"{message.mtype} 的消息已设置发送给用户 {username}",
        )))
        if settings is not None:
            if not any(str(value or "").strip() for value in settings.values()):
                yield _NotificationRouteLog(message=f"用户 {username} 未绑定通知渠道，消息不会发送")
                return None
            message.targets = dict(settings)
            identity = settings.get("webpush")
            if isinstance(identity, str) and identity:
                message.set_notification_owner_identity(identity)
            message.set_notification_route_scope("user")
            return admin_sent or username == superuser

    if missing_user == "skip":
        yield _NotificationRouteLog(message="通知没有可用的操作用户，已按策略跳过个人通知")
        return None
    if admin_sent:
        detail = f"用户 {username} 不存在，消息无法发送到对应用户" if username else "消息未关联用户，且管理员已收到消息"
        yield _NotificationRouteLog(message=detail)
        return None
    detail = f"用户 {username} 不存在，消息将发送给管理员" if username else "消息未关联用户，消息将发送给管理员"
    settings = _notification_lookup_targets((yield _NotificationRouteLookup(username=superuser, log_message=detail)))
    message.targets = dict(settings) if settings is not None else None
    message.set_notification_route_scope("admin")
    return True


def _notification_route_steps(
    message: Message,
    *,
    action: Optional[str],
    superuser: str,
    missing_user: str = "admin",
) -> Generator[
    _NotificationRouteStep,
    _NotificationLookupResult,
    None,
]:
    """
    生成同步和异步通知共用的路由状态转换。

    生成器只表达用户设置查询、日志和投递决策，调用方分别执行真实同步或
    异步 I/O，避免两套外壳各自维护管理员回退和原消息投递规则。
    用户范围必须携带用户个人渠道目标；管理员范围允许在个人设置为空时由
    各渠道使用自身配置的默认目标。所有用户范围为逐账号渠道补充启用账号身份，
    其他渠道保持原有默认投递，不把缺少目标当作无条件广播。

    :param message: 路由前的原始通知
    :param action: 配置中的投递范围，None 表示直接投递
    :param superuser: 配置中的管理员用户名
    :param missing_user: 旧操作用户缺失时的通知策略
    :yields: 查询、日志或投递决策
    """
    admin_sent = False
    delivered_targets: list[Mapping[str, object]] = []
    send_original = action is None
    route_actions: tuple[str, ...] = ()
    if action is not None:
        route_actions = tuple(
            route_action.strip() or "admin"
            for route_action in action.split(",")
        )
        if "all" in route_actions:
            route_actions = route_actions[:route_actions.index("all") + 1]
    owner = None
    if message.subscription_owner_identity and "user" in route_actions:
        resolved = yield _NotificationRouteLookup(
            username=None, log_message="按订阅归属读取用户通知地址", owner_identity=message.subscription_owner_identity,
        )
        if isinstance(resolved, OwnerNotificationSettings):
            owner = resolved
    # 同一账号同时命中两个范围时，使用一次管理员投递保留渠道的默认目标。
    admin_owner = owner if owner is not None and owner.username == superuser and "admin" in route_actions else None
    settings: Mapping[str, object] | None
    for route_action in route_actions:
        if admin_owner is not None and route_action == "user":
            route_action = "admin"
        if route_action == "admin" and admin_sent:
            continue
        routed_message = copy.deepcopy(message)
        if route_action == "admin":
            if admin_owner is not None:
                settings = admin_owner.targets
            else:
                settings = _notification_lookup_targets((yield _NotificationRouteLookup(
                    username=superuser,
                    log_message=f"{routed_message.mtype} 的消息已设置发送给管理员",
                )))
            admin_sent = True
            routed_message.targets = dict(settings) if settings is not None else None
            routed_message.set_notification_route_scope("admin", include_user=admin_owner is not None)
        elif route_action == "user":
            resolved_admin = yield from _notification_personal_route(
                routed_message, superuser, admin_sent, missing_user, owner,
            )
            if resolved_admin is None:
                continue
            admin_sent = resolved_admin
        elif route_action == "all":
            broadcast_targets = _notification_lookup_targets((yield _NotificationRouteLookup(
                username=None,
                log_message=f"{routed_message.mtype} 的消息已设置发送给所有用户",
            )))
            message = _notification_broadcast_message(
                message,
                cast(Mapping[str, tuple[str, ...]], broadcast_targets or {}),
                delivered_targets,
            )
            send_original = not admin_sent
            break
        else:
            yield _NotificationRouteLog(
                message=f"未知通知路由 {route_action}，消息将按管理员范围发送"
            )
            if admin_sent:
                continue
            settings = _notification_lookup_targets((yield _NotificationRouteLookup(
                username=superuser,
                log_message="通知路由无效，消息将发送给管理员",
            )))
            admin_sent = True
            routed_message.targets = dict(settings) if settings is not None else None
            routed_message.set_notification_route_scope("admin")
        delivered_targets.append(routed_message.targets or {})
        yield _NotificationRouteDelivery(
            message=routed_message,
            immediately=False,
        )

    if send_original:
        yield _NotificationRouteDelivery(
            message=message,
            immediately=bool(message.userid),
        )


def _render_notification_message(
    *,
    message: Optional[Message],
    meta: Optional[MetaBase],
    mediainfo: Optional[Union[MediaInfo, MusicInfo]],
    torrentinfo: Optional[TorrentInfo],
    transferinfo: Optional[TransferInfo],
    kwargs: dict[str, Any],
    season_actors: Optional[list[dict[str, Any]]] = None,
) -> Optional[Message]:
    """
    使用同步和异步入口共用的上下文规范化并渲染通知。
    """
    if message is None:
        return None
    if "current_time" not in kwargs:
        kwargs["current_time"] = format_notification_time(datetime.now())
    # 只有宿主的类型化参数离开投递字典，插件同名展示变量仍原样传递。
    facts = kwargs.pop("_notification_facts") if isinstance(kwargs.get("_notification_facts"), NotificationFacts) else None
    # SDK 校验过的插件模板变量只参与渲染，不随消息进入发送队列。
    template_vars = kwargs.pop("_plugin_template_vars", None) or {}
    if season_actors:
        facts = (
            replace(facts, season_actors=season_actors)
            if facts is not None
            else NotificationFacts(season_actors=season_actors)
        )
    return MessageTemplateHelper.render(
        message, facts,
        meta=meta,
        mediainfo=mediainfo,
        torrentinfo=torrentinfo,
        transferinfo=transferinfo,
        **{**kwargs, **template_vars},
    )


def _notification_route_action(message: Message) -> Optional[str]:
    """
    为未绑定真实用户的通知确定隔离路由，缺少类型时默认仅管理员。
    """
    if message.userid:
        return None
    if not message.mtype:
        return "admin"
    return get_notification_switch(message.mtype) or "admin"


class MessageProcessingMixin:
    """
    消息输入/处理状态机与通知派发规范化。
    """

    __mixin_host_protocol__: ClassVar[Any] = ChainRuntimeMixinHost
    run_module: Callable[..., Any]

    def start_message_processing_status(
            self,
            channel: NotificationChannel,
            source: Optional[str],
            userid: Optional[Union[str, int]] = None,
            message_id: Optional[Union[str, int]] = None,
            chat_id: Optional[Union[str, int]] = None,
            text: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """
        启动渠道侧消息输入/处理状态。
        具体表现由消息模块实现，例如 typing 保活或消息 reaction。
        """
        if not channel or not ChannelCapabilityManager.supports_capability(
                channel, ChannelCapability.PROCESSING_STATUS
        ):
            return None
        try:
            status = self.run_module(
                "mark_message_processing_started",
                channel=channel,
                source=source,
                userid=userid,
                message_id=message_id,
                chat_id=chat_id,
                text=text,
            )
        except Exception as err:
            logger.debug(f"启动消息处理状态失败: {err}")
            return None
        return status if isinstance(status, dict) else None

    def finish_message_processing_status(
            self,
            status: Optional[dict[str, Any]] = None,
            channel: Optional[NotificationChannel] = None,
            source: Optional[str] = None,
            userid: Optional[Union[str, int]] = None,
            message_id: Optional[Union[str, int]] = None,
            chat_id: Optional[Union[str, int]] = None,
    ) -> None:
        """
        结束渠道侧消息输入/处理状态。
        优先使用 start 返回的 status，缺失时使用显式渠道和消息定位参数。
        """
        target_channel = channel
        if status:
            try:
                target_channel = NotificationChannel(status.get("channel"))
            except Exception:
                target_channel = channel
        if not target_channel or not ChannelCapabilityManager.supports_capability(
                target_channel, ChannelCapability.PROCESSING_STATUS
        ):
            return
        try:
            self.run_module(
                "mark_message_processing_finished",
                channel=target_channel,
                source=(status or {}).get("source") or source,
                userid=(status or {}).get("userid") or userid,
                message_id=(status or {}).get("message_id") or message_id,
                chat_id=(status or {}).get("chat_id") or chat_id,
                status=status,
            )
        except Exception as err:
            logger.debug(f"结束消息处理状态失败: {err}")

    @staticmethod
    def _normalize_notification_for_dispatch(
            message: Message
    ) -> Message:
        """
        规范化待发送的通知消息。
        后台任务会复用内部占位用户ID作为会话身份，这里在真正发送前清空，
        让消息重新走默认通知路由或基于 targets 的目标解析。
        """
        dispatch_message = copy.deepcopy(apply_message_reply(message))
        dispatch_message.userid = normalize_internal_user_id(
            dispatch_message.userid
        )
        return dispatch_message

    @staticmethod
    def _build_notice_message_data(message: Message) -> dict[str, Any]:
        """
        构造消息通知事件数据。
        """
        return {**message.model_dump(exclude={"save_history"}), "type": message.mtype}

    @staticmethod
    def _build_notification_event_data(
        message: Message, *, status: str, success: bool | None = None, error: str | None = None,
    ) -> NotificationEventData:
        """
        构造不含路由凭据和内部授权字段的通知生命周期载荷。
        """
        return NotificationEventData(
            status=status,
            type=message.mtype,
            title=message.title,
            text=message.text,
            image=message.image,
            poster=message.poster,
            link=message.link,
            parse_mode=message.parse_mode,
            userid=message.userid,
            channel=message.channel,
            source=message.source,
            success=success,
            error=error,
        )


class NotificationMixin:
    """
    通知消息发送域：渲染、隔离路由、队列发送与消息编辑。
    """

    __mixin_host_protocol__: ClassVar[Any] = ChainRuntimeMixinHost
    user_repository: ChainUserRepository
    runtime_config: Any
    eventmanager: Any
    messageoper: Any
    messagequeue: Any
    run_module: Callable[..., Any]
    run_module_strict: Callable[..., Any]
    _normalize_notification_for_dispatch: Callable[[Message], Message]
    _build_notice_message_data: Callable[[Message], dict[str, Any]]
    _build_notification_event_data: Callable[..., NotificationEventData]

    def _has_event_handler(self, event_type: EventType | ChainEventType) -> bool:
        """
        仅在存在订阅者时提交扩展事件，兼容未实现 ``check`` 的轻量测试替身。
        """
        checker = getattr(self.eventmanager, "check", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(event_type))
        except Exception:
            return False

    def _intercept_notification(self, message: Message) -> bool:
        """
        在实际投递前允许插件收窄或修改展示内容。

        事件载荷没有路由目标、授权上下文、连接绑定和历史记录标志，宿主只回写
        明确允许的展示字段。插件异常由事件总线隔离，不会跳过原有投递边界。
        """
        payload = NotificationInterceptEventData(
            status="intercepting",
            type=message.mtype,
            title=message.title,
            text=message.text,
            image=message.image,
            poster=message.poster,
            link=message.link,
            parse_mode=message.parse_mode,
            userid=message.userid,
            channel=message.channel,
            source=message.source,
        )
        if not self._has_event_handler(ChainEventType.NotificationIntercept):
            return True
        self.eventmanager.send_event(
            etype=ChainEventType.NotificationIntercept,
            data=payload,
        )
        if payload.cancel:
            return False
        message.title = payload.title
        message.text = payload.text
        message.image = payload.image
        message.poster = payload.poster
        message.link = payload.link
        message.parse_mode = payload.parse_mode
        return True

    async def _async_intercept_notification(self, message: Message) -> bool:
        """
        异步通知入口对应的发送前拦截。
        """
        payload = NotificationInterceptEventData(
            status="intercepting",
            type=message.mtype,
            title=message.title,
            text=message.text,
            image=message.image,
            poster=message.poster,
            link=message.link,
            parse_mode=message.parse_mode,
            userid=message.userid,
            channel=message.channel,
            source=message.source,
        )
        if not self._has_event_handler(ChainEventType.NotificationIntercept):
            return True
        await self.eventmanager.async_send_event(
            etype=ChainEventType.NotificationIntercept,
            data=payload,
        )
        if payload.cancel:
            return False
        message.title = payload.title
        message.text = payload.text
        message.image = payload.image
        message.poster = payload.poster
        message.link = payload.link
        message.parse_mode = payload.parse_mode
        return True

    def _publish_notification_event(
        self, message: Message, *, status: str, success: bool | None = None, error: str | None = None,
    ) -> None:
        """
        发布通知生命周期广播事件，失败摘要不带堆栈和凭据。
        """
        event_type = EventType.NotificationSent if status in {"sent", "failed"} else EventType.NotificationPrepared
        if not self._has_event_handler(event_type):
            return
        self.eventmanager.send_event(
            etype=event_type,
            data=self._build_notification_event_data(
                message, status=status, success=success, error=error,
            ),
        )

    async def _async_publish_notification_event(
        self, message: Message, *, status: str, success: bool | None = None, error: str | None = None,
    ) -> None:
        """
        异步通知入口对应的生命周期广播。
        """
        event_type = EventType.NotificationSent if status in {"sent", "failed"} else EventType.NotificationPrepared
        if not self._has_event_handler(event_type):
            return
        await self.eventmanager.async_send_event(
            etype=event_type,
            data=self._build_notification_event_data(
                message, status=status, success=success, error=error,
            ),
        )

    def post_message(
            self,
            message: Optional[Message] = None,
            meta: Optional[MetaBase] = None,
            mediainfo: Optional[Union[MediaInfo, MusicInfo]] = None,
            torrentinfo: Optional[TorrentInfo] = None,
            transferinfo: Optional[TransferInfo] = None,
            **kwargs: Any,
    ) -> None:
        """
        发送消息

        :param message: 待投递的通知消息实例
        :param meta:  元数据
        :param mediainfo:  媒体信息
        :param torrentinfo:  种子信息
        :param transferinfo:  文件整理信息
        :param kwargs:  其他参数(覆盖业务对象属性值)
        """
        strict_delivery = bool(kwargs.pop("_strict_delivery", False))
        strict_source = kwargs.pop("_strict_source", None)
        season_actors = MessageTemplateHelper.resolve_season_actors(
            self,
            message,
            meta=meta,
            mediainfo=mediainfo,
            kwargs=kwargs,
        )
        message = _render_notification_message(
            message=message,
            meta=meta,
            mediainfo=mediainfo,
            torrentinfo=torrentinfo,
            transferinfo=transferinfo,
            kwargs=kwargs,
            season_actors=season_actors,
        )
        if not message:
            logger.warning("消息为空，跳过发送")
            return
        if message.save_history:
            if not strict_source or not self.messageoper.exists_by_source(
                strict_source
            ):
                self.messageoper.add(**message.model_dump())
        dispatch_message = self._normalize_notification_for_dispatch(message)
        if strict_source and dispatch_message.source == strict_source:
            dispatch_message.source = None
        self._dispatch_notification_steps(
            dispatch_message,
            strict_delivery=strict_delivery,
            kwargs=kwargs,
        )

    def post_message_strict(self, message: Message, *, event_key: str) -> None:
        """
        同步执行真实通知 能力提供方，并通过调用上下文携带稳定事件键。
        """
        durable_message = message.model_copy(deep=True)
        strict_source = None
        if not durable_message.source:
            strict_source = f"outbox:{event_key}"
            durable_message.source = strict_source
        with correlation_scope(event_key):
            self.post_message(
                durable_message,
                _strict_delivery=True,
                _strict_source=strict_source,
            )

    def _deliver_notification(
        self,
        message: Message,
        *,
        strict_delivery: bool,
        immediately: bool,
        kwargs: dict[str, object],
        legacy_handlers: bool = True,
    ) -> None:
        """
        普通通知使用调度队列；durable 恢复同步执行并传播 能力提供方 错误。
        """
        if strict_delivery:
            host = cast(ChainRuntimeMixinHost, self)
            deliveries = message.collect_delivery_results()
            try:
                if legacy_handlers:
                    result = host.run_module_strict("post_message", message=message)
                else:
                    result = host.deliver_host_notification(message)
            finally:
                publish_notification_progress(deliveries)
            if message.private_delivery and result is not True:
                raise RuntimeError("私聊投递没有提供方确认，未回退其他目标")
            if any(item.status not in {"confirmed", "skipped"} for item in deliveries):
                raise _IncompleteNotificationDelivery("部分通知投递尚未确认")
            return
        self.messagequeue.send_message(
            "post_message",
            message=message,
            immediately=immediately,
            **kwargs,
        )

    def _dispatch_notification_steps(
        self,
        message: Message,
        *,
        strict_delivery: bool,
        kwargs: dict[str, object],
    ) -> None:
        """
        执行通知路由状态机，并在同步边界完成查询、事件和投递。
        """
        steps = _notification_route_steps(
            message,
            action=_notification_route_action(message),
            superuser=self.runtime_config.superuser,
            missing_user=get_notification_missing_user_policy(message.mtype),
        )
        lookup_result: _NotificationLookupResult = None
        planned_steps: list[_NotificationRouteDelivery] | None = (
            [] if strict_delivery and managed_notification_dispatch() else None
        )
        try:
            step = next(steps)
        except StopIteration:
            return
        while True:
            lookup_result = None
            if isinstance(step, _NotificationRouteLookup):
                logger.info(step.log_message)
                if step.owner_identity:
                    lookup_result = self.user_repository.get_owner_notification_settings(step.owner_identity)
                else:
                    lookup_result = (
                        self.user_repository.get_notification_broadcast_targets()
                        if step.username is None
                        else self.user_repository.get_notification_settings(step.username)
                    )
            elif isinstance(step, _NotificationRouteLog):
                logger.info(step.message)
            elif planned_steps is not None:
                planned_steps.append(step)
            else:
                self._deliver_notification_step(step, strict_delivery=strict_delivery, kwargs=kwargs)
            try:
                step = steps.send(lookup_result)
            except StopIteration:
                break
        if planned_steps is None:
            return
        planned_steps = self._prepare_notification_steps(message, planned_steps)
        if notification_preflight_required():
            host = cast(ChainRuntimeMixinHost, self)
            with collect_notification_preflight():
                for delivery in planned_steps:
                    host.prepare_notification_parts(delivery.message.model_copy(deep=True))
        failure = None
        for delivery in planned_steps:
            try:
                self._deliver_notification_step(delivery, strict_delivery=True, kwargs=kwargs, legacy_handlers=False)
            except _IncompleteNotificationDelivery as error:
                failure = error
        if failure is not None:
            raise failure

    def _prepare_notification_steps(
        self, original: Message, steps: list[_NotificationRouteDelivery],
    ) -> list[_NotificationRouteDelivery]:
        """
        在冻结宿主清单前执行一次通知事件及插件，重试恢复已保存的消息。
        """
        host = cast(ChainRuntimeMixinHost, self)

        def prepare(message: Message) -> bool:
            """
            沿用通知事件先于插件的顺序，并判断插件是否接管当前路由。
            """
            if not self._intercept_notification(message):
                self._publish_notification_event(message, status="cancelled", success=False)
                return False
            self.eventmanager.send_event(etype=EventType.NoticeMessage, data=self._build_notice_message_data(message))
            deliveries = message.collect_delivery_results()
            continue_host = host.prepare_notification_plugins(message)
            self._publish_notification_event(
                message, status="prepared" if continue_host else "handled", success=True,
            )
            if not continue_host and any(item.status not in {"confirmed", "skipped"} for item in deliveries):
                publish_notification_progress(deliveries)
                raise _IncompleteNotificationDelivery("部分通知投递尚未确认")
            return continue_host

        messages = prepare_notification_messages(original, tuple(step.message for step in steps), prepare)
        return [_NotificationRouteDelivery(message=message, immediately=True) for message in messages]

    def _deliver_notification_step(
        self, step: _NotificationRouteDelivery, *, strict_delivery: bool, kwargs: dict[str, object],
        legacy_handlers: bool = True,
    ) -> None:
        """
        执行一个路由的通知事件和实际投递。
        """
        if legacy_handlers:
            if not self._intercept_notification(step.message):
                self._publish_notification_event(step.message, status="cancelled", success=False)
                return
            self._publish_notification_event(step.message, status="prepared", success=True)
            self.eventmanager.send_event(
                etype=EventType.NoticeMessage,
                data=self._build_notice_message_data(step.message),
            )
        try:
            self._deliver_notification(
                step.message, strict_delivery=strict_delivery, immediately=step.immediately, kwargs=kwargs,
                legacy_handlers=legacy_handlers,
            )
        except Exception as error:
            self._publish_notification_event(
                step.message, status="failed", success=False, error=str(error),
            )
            raise
        self._publish_notification_event(step.message, status="sent", success=True)

    async def async_post_message(
            self,
            message: Optional[Message] = None,
            meta: Optional[MetaBase] = None,
            mediainfo: Optional[Union[MediaInfo, MusicInfo]] = None,
            torrentinfo: Optional[TorrentInfo] = None,
            transferinfo: Optional[TransferInfo] = None,
            **kwargs: Any,
    ) -> None:
        """
        异步发送消息

        :param message: 待投递的通知消息实例
        :param meta:  元数据
        :param mediainfo:  媒体信息
        :param torrentinfo:  种子信息
        :param transferinfo:  文件整理信息
        :param kwargs:  其他参数(覆盖业务对象属性值)
        """
        strict_delivery = bool(kwargs.pop("_strict_delivery", False))
        season_actors = await MessageTemplateHelper.async_resolve_season_actors(
            self,
            message,
            meta=meta,
            mediainfo=mediainfo,
            kwargs=kwargs,
        )
        message = _render_notification_message(
            message=message,
            meta=meta,
            mediainfo=mediainfo,
            torrentinfo=torrentinfo,
            transferinfo=transferinfo,
            kwargs=kwargs,
            season_actors=season_actors,
        )
        if not message:
            logger.warning("消息为空，跳过发送")
            return
        if message.save_history:
            await self.messageoper.async_add(**message.model_dump())
        dispatch_message = self._normalize_notification_for_dispatch(message)
        await self._async_dispatch_notification_steps(
            dispatch_message,
            strict_delivery=strict_delivery,
            kwargs=kwargs,
        )

    async def _async_dispatch_notification_steps(
        self,
        message: Message,
        *,
        strict_delivery: bool = False,
        kwargs: dict[str, object],
    ) -> None:
        """
        执行通知路由状态机，并在异步边界完成查询、事件和投递。
        """
        steps = _notification_route_steps(
            message,
            action=_notification_route_action(message),
            superuser=self.runtime_config.superuser,
            missing_user=get_notification_missing_user_policy(message.mtype),
        )
        lookup_result: _NotificationLookupResult = None
        try:
            step = next(steps)
        except StopIteration:
            return
        while True:
            lookup_result = None
            if isinstance(step, _NotificationRouteLookup):
                logger.info(step.log_message)
                if step.owner_identity:
                    lookup_result = await self.user_repository.async_get_owner_notification_settings(step.owner_identity)
                else:
                    lookup_result = (
                        await self.user_repository.async_get_notification_broadcast_targets()
                        if step.username is None
                        else await self.user_repository.async_get_notification_settings(step.username)
                    )
            elif isinstance(step, _NotificationRouteLog):
                logger.info(step.message)
            else:
                if not await self._async_intercept_notification(step.message):
                    await self._async_publish_notification_event(step.message, status="cancelled", success=False)
                    try:
                        step = steps.send(lookup_result)
                    except StopIteration:
                        return
                    continue
                await self._async_publish_notification_event(step.message, status="prepared", success=True)
                await self.eventmanager.async_send_event(
                    etype=EventType.NoticeMessage,
                    data=self._build_notice_message_data(step.message),
                )
                delivery_kwargs = dict(kwargs)
                if strict_delivery:
                    delivery_kwargs["raise_exception"] = True
                try:
                    await self.messagequeue.async_send_message(
                        "post_message",
                        message=step.message,
                        immediately=True if strict_delivery else step.immediately,
                        **delivery_kwargs,
                    )
                except Exception as error:
                    await self._async_publish_notification_event(
                        step.message, status="failed", success=False, error=str(error),
                    )
                    raise
                await self._async_publish_notification_event(step.message, status="sent", success=True)
            try:
                step = steps.send(lookup_result)
            except StopIteration:
                return

    def post_medias_message(
            self, message: Message, medias: List[MediaInfo]
    ) -> None:
        """
        发送媒体信息选择列表

        :param message:  消息体
        :param medias:  媒体列表
        """
        note_list = [media.to_dict() for media in medias]
        if message.save_history:
            self.messageoper.add(**message.model_dump(), note=note_list)
        dispatch_message = self._normalize_notification_for_dispatch(message)
        self.messagequeue.send_message(
            "post_medias_message",
            message=dispatch_message,
            medias=medias,
            immediately=True if dispatch_message.userid else False,
        )

    def post_torrents_message(
            self, message: Message, torrents: List[Context]
    ) -> None:
        """
        发送种子信息选择列表

        :param message:  消息体
        :param torrents:  种子列表
        """
        note_list = [
            torrent.torrent_info.to_dict() if torrent.torrent_info else {}
            for torrent in torrents
        ]
        if message.save_history:
            self.messageoper.add(**message.model_dump(), note=note_list)
        dispatch_message = self._normalize_notification_for_dispatch(message)
        self.messagequeue.send_message(
            "post_torrents_message",
            message=dispatch_message,
            torrents=torrents,
            immediately=True if dispatch_message.userid else False,
        )

    def delete_message(
            self,
            channel: NotificationChannel,
            source: str,
            message_id: Union[str, int],
            chat_id: Optional[Union[str, int]] = None,
    ) -> bool:
        """
        删除消息

        :param channel: 消息渠道
        :param source: 消息源（指定特定的消息模块）
        :param message_id: 消息ID
        :param chat_id: 聊天ID（如群组ID）
        :return: 删除是否成功
        """
        return bool(self.run_module(
            "delete_message",
            channel=channel,
            source=source,
            message_id=message_id,
            chat_id=chat_id,
        ))

    def edit_message(
            self,
            channel: NotificationChannel,
            source: Optional[str],
            message_id: Union[str, int],
            chat_id: Union[str, int],
            text: str,
            title: Optional[str] = None,
            buttons: Optional[List[List[dict[str, Any]]]] = None,
            metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        编辑已发送的消息

        :param channel: 消息渠道
        :param source: 消息源；None 时按渠道模块现有规则匹配
        :param message_id: 消息ID
        :param chat_id: 聊天ID
        :param text: 新的消息内容
        :param title: 消息标题
        :param buttons: 更新后的按钮列表
        :param metadata: 其他消息元数据
        :return: 编辑是否成功
        """
        if channel == NotificationChannel.WebAgent:
            try:
                from app.application.messaging.webagent.events import (
                    edit_web_agent_message,
                )

                return edit_web_agent_message(
                    user_id=str((metadata or {}).get("userid") or ""),
                    message_id=message_id,
                    title=title,
                    text=text,
                    buttons=buttons,
                )
            except Exception as err:
                logger.debug(f"编辑 WebAgent 消息失败: {err}")
                return False

        return bool(self.run_module(
            "edit_message",
            channel=channel,
            source=source,
            message_id=message_id,
            chat_id=chat_id,
            text=text,
            title=title,
            buttons=buttons,
            metadata=metadata,
        ))

    def send_direct_message(self, message: Message) -> Optional[MessageResponse]:
        """
        直接发送消息并返回消息ID等信息（用于后续编辑消息的场景）
        不经过消息队列、不保存消息历史

        :param message: 消息体
        :return: 消息响应（包含message_id, chat_id等）
        """
        return cast(Optional[MessageResponse], self.run_module(
            "send_direct_message",
            message=self._normalize_notification_for_dispatch(message),
        ))

    def finalize_message(
            self,
            response: MessageResponse,
    ) -> bool:
        """
        对已发送消息执行渠道收尾动作。
        例如关闭流式卡片状态；无特殊收尾的渠道直接返回 False。
        """
        return bool(self.run_module("finalize_message", response=response))
