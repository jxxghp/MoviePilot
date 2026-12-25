"""
通知与渠道授权扩展事件的安全边界测试。
"""

from queue import Queue
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.messaging.message import MessageQueueClient, MessageQueueManager
from app.chain._messaging import MessageProcessingMixin, NotificationMixin
from app.schemas.delivery import DeliveryResult
from app.schemas.message import Message
from app.schemas.types import ChainEventType, EventType, NotificationChannel


class _NotificationOwner(MessageProcessingMixin, NotificationMixin):
    """
    使用真实消息路由和无后台线程的队列，仅替换外部提供方与事件端口。
    """


@pytest.fixture
def notification_route():
    """
    构造隔离的通知投递链，记录每个事件及发送调用。
    """
    owner = _NotificationOwner()
    owner.runtime_config = SimpleNamespace(superuser="admin")
    owner.user_repository = SimpleNamespace(
        get_notification_settings=Mock(return_value={}),
        async_get_notification_settings=AsyncMock(return_value={}),
    )
    events = []

    def record(*, etype, data):
        """
        只记录新广播，兼容事件仍照常调用。
        """
        if etype in (EventType.NotificationPrepared, EventType.NotificationSent):
            events.append((etype, data))

    owner.eventmanager = SimpleNamespace(
        check=lambda _event_type: True, send_event=record, async_send_event=AsyncMock(side_effect=record),
    )
    queue = object.__new__(MessageQueueManager)
    queue.queue = Queue()
    queue._is_in_scheduled_time = lambda _: False
    dispatch = Mock(return_value=None)
    owner.messagequeue = MessageQueueClient(queue, dispatch)
    owner.run_module_strict = dispatch
    return owner, events, queue, dispatch


def test_notification_intercept_can_only_change_display(notification_route):
    """
    允许改写展示文本，忽略对目标、来源和渠道的改写。
    """
    owner, _, _, dispatch = notification_route

    def rewrite(*, etype, data):
        """
        同时改写允许和禁止回写的字段。
        """
        if etype is ChainEventType.NotificationIntercept:
            data.title, data.text = "改写标题", "改写正文"
            data.userid, data.source, data.channel = "99", "其他实例", None

    owner.eventmanager.send_event = rewrite
    message = Message(
        title="原标题", text="原正文", targets={"telegram": "42"}, userid="42",
        channel=NotificationChannel.Telegram, source="机器人A",
    )
    owner._dispatch_notification_steps(message, strict_delivery=False, kwargs={})
    delivered = dispatch.call_args.kwargs["message"]
    assert (delivered.title, delivered.text) == ("改写标题", "改写正文")
    assert (delivered.userid, delivered.source, delivered.channel) == ("42", "机器人A", NotificationChannel.Telegram)
    assert delivered.targets == {"telegram": "42"}
    assert "_notification_observer" not in dispatch.call_args.kwargs


@pytest.mark.asyncio
async def test_async_notification_cancel_stops_dispatch(notification_route):
    """
    异步取消只广播取消状态，不进入队列或发送渠道。
    """
    owner, events, queue, dispatch = notification_route

    def cancel(*, etype, data):
        """
        由异步事件端口否决投递。
        """
        assert etype is ChainEventType.NotificationIntercept
        data.cancel = True

    owner.eventmanager.async_send_event.side_effect = cancel
    await owner._async_dispatch_notification_steps(Message(text="正文", userid="42"), kwargs={})
    assert [(kind, data.status, data.success) for kind, data in events] == [
        (EventType.NotificationPrepared, "cancelled", False),
    ]
    assert queue.queue.empty()
    dispatch.assert_not_called()


@pytest.mark.parametrize("fields", [
    {"private_delivery": True}, {"delivery_kind": "authorization_receipt"}, {"delivery_kind": "task_result"},
])
@pytest.mark.asyncio
async def test_protected_notification_skips_intercept(notification_route, fields):
    """
    强制私聊、审批回执与任务结果不允许插件取消或改写。
    """
    owner, events, _, _ = notification_route
    message = Message(text="正文", userid="42", link="敏感链接", **fields)
    publish = owner.eventmanager.send_event
    owner.eventmanager.send_event = Mock(wraps=publish)
    assert owner._intercept_notification(message)
    assert await owner._async_intercept_notification(message)
    owner.eventmanager.send_event.assert_not_called()
    owner.eventmanager.async_send_event.assert_not_awaited()
    owner._publish_notification_event(message, "prepared")
    assert len(events) == 1
    payload = events[0][1]
    assert payload.text is None and payload.userid is None and payload.link is None


@pytest.mark.parametrize("statuses,expected,success", [
    ((), "sent", None),
    (("confirmed", "skipped"), "confirmed", True),
    (("skipped",), "skipped", None),
    (("confirmed", "unknown"), "unknown", None),
    (("confirmed", "retryable_failure"), "failed", False),
    (("unknown", "permanent_failure"), "failed", False),
])
def test_queued_notification_settles_only_after_dispatch(notification_route, statuses, expected, success):
    """
    入队只产生准备阶段事件，出队后按真实分段回执汇总一次发送结果。
    """
    owner, events, queue, dispatch = notification_route

    def deliver(method, *, message):
        """
        模拟渠道追加分段回执，不接受队列内部参数。
        """
        assert method == "post_message"
        for part, status in enumerate(statuses):
            message.record_delivery_result(DeliveryResult(
                channel=NotificationChannel.Telegram, connection_id="a", part=part, status=status,
            ))

    dispatch.side_effect = deliver
    owner._dispatch_notification_steps(Message(text="正文"), strict_delivery=False, kwargs={})
    assert [(kind, data.status, data.success) for kind, data in events] == [
        (EventType.NotificationPrepared, "prepared", None),
        (EventType.NotificationPrepared, "queued", None),
    ]
    dispatch.assert_not_called()
    item = queue.queue.get_nowait()
    queue._send_with_callback(item["send_callback"], *item["args"], **item["kwargs"])
    dispatch.assert_called_once()
    assert len(events) == 3 and events[-1][0] is EventType.NotificationSent
    assert (events[-1][1].status, events[-1][1].success) == (expected, success)


@pytest.mark.parametrize("strict", [False, True])
def test_delivery_failure_is_sanitized_and_preserves_error_policy(notification_route, strict):
    """
    普通队列隔离异常，严格投递继续抛错，事件均只含固定错误分类。
    """
    owner, events, _, dispatch = notification_route
    dispatch.side_effect = RuntimeError("private-provider-data")
    message = Message(text="正文", userid="42")
    if strict:
        with pytest.raises(RuntimeError, match="private-provider-data"):
            owner._dispatch_notification_steps(message, strict_delivery=True, kwargs={})
    else:
        owner._dispatch_notification_steps(message, strict_delivery=False, kwargs={})
    assert [data.status for _, data in events] == ["prepared", "failed"]
    result = events[-1][1]
    assert result.success is False and result.error == "delivery_failed"
    assert "private-provider-data" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_async_immediate_delivery_honors_explicit_failure(notification_route):
    """
    异步即时发送的显式失败不能被解释成渠道确认。
    """
    owner, events, _, dispatch = notification_route
    dispatch.return_value = False
    await owner._async_dispatch_notification_steps(Message(text="正文", userid="42"), kwargs={})
    assert [data.status for _, data in events] == ["prepared", "failed"]
    dispatch.assert_called_once()


def test_observer_failure_does_not_retry_delivery(notification_route):
    """
    观察广播不可用时，严格发送仍只执行一次。
    """
    owner, _, _, dispatch = notification_route

    def unavailable(*, etype, data):
        """
        模拟新观察广播不可用。
        """
        if etype in (EventType.NotificationPrepared, EventType.NotificationSent):
            raise RuntimeError("广播不可用")

    owner.eventmanager.send_event = unavailable
    owner._dispatch_notification_steps(Message(text="正文", userid="42"), strict_delivery=True, kwargs={})
    dispatch.assert_called_once()


def test_notification_without_subscriptions_preserves_legacy_dispatch(notification_route):
    """
    未订阅新事件时只走旧通知事件，发送参数不包含观察回调。
    """
    owner, _, _, dispatch = notification_route
    owner.eventmanager.check = lambda _event_type: False
    owner.eventmanager.send_event = Mock()
    owner._dispatch_notification_steps(Message(text="正文", userid="42"), strict_delivery=False, kwargs={})
    owner.eventmanager.send_event.assert_called_once()
    assert owner.eventmanager.send_event.call_args.kwargs["etype"] is EventType.NoticeMessage
    assert set(dispatch.call_args.kwargs) == {"message"}


def test_strict_delivery_preserves_unknown_receipt_for_retry(notification_route):
    """
    严格发送时未确认分段仍需重试，观察者看到的状态保持未知。
    """
    owner, events, _, dispatch = notification_route

    def unknown(method, *, message):
        """
        渠道未取得外部确认。
        """
        message.record_delivery_result(DeliveryResult(
            channel=NotificationChannel.Telegram, connection_id="a", status="unknown",
        ))

    dispatch.side_effect = unknown
    with pytest.raises(RuntimeError, match="尚未确认"):
        owner._dispatch_notification_steps(Message(text="正文", userid="42"), strict_delivery=True, kwargs={})
    assert [data.status for _, data in events] == ["prepared", "unknown"]
    assert events[-1][1].success is None


def test_new_event_contracts_are_publicly_registered() -> None:
    """
    新事件同时具备广播/链式模型和 SDK 可发现的公开合同。
    """
    from app.runtime.event.contracts import get_event_contract
    from app.sdk.events import (
        ChannelAuthorizationEventData,
        ChannelAuthorizationInterceptEventData,
        NotificationEventData,
        NotificationInterceptEventData,
    )

    assert get_event_contract(EventType.NotificationPrepared).payload_model is NotificationEventData
    assert get_event_contract(EventType.NotificationSent).payload_model is NotificationEventData
    assert get_event_contract(EventType.ChannelAuthorizationRequested).payload_model is ChannelAuthorizationEventData
    assert get_event_contract(EventType.ChannelAuthorizationChanged).payload_model is ChannelAuthorizationEventData
    assert get_event_contract(ChainEventType.NotificationIntercept).payload_model is NotificationInterceptEventData
    assert get_event_contract(ChainEventType.ChannelAuthorizationIntercept).payload_model is ChannelAuthorizationInterceptEventData
