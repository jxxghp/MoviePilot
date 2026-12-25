"""
通知与渠道授权扩展事件的安全边界测试。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.security.authorization import (
    ChannelAuthorizationIntercepted,
    ChannelAuthorizationService,
)
from app.chain._messaging import NotificationMixin
from app.schemas.message import Message
from app.schemas.types import ChainEventType, EventType


class _NotificationOwner(NotificationMixin):
    """只提供通知拦截测试所需的事件端口。"""


def test_notification_intercept_can_change_content_and_cancel() -> None:
    """
    通知链事件只回写展示字段，取消标志可以阻止投递。
    """
    seen: list[object] = []

    def send_event(*, etype, data):
        seen.append((etype, data))
        if etype is ChainEventType.NotificationIntercept:
            data.title = "改写标题"
            data.text = "改写正文"

    owner = _NotificationOwner()
    owner.eventmanager = SimpleNamespace(check=lambda _event_type: True, send_event=send_event)
    message = Message(title="原标题", text="原正文", targets={"telegram": "42"})

    assert owner._intercept_notification(message)
    assert message.title == "改写标题"
    assert message.text == "改写正文"
    assert message.targets == {"telegram": "42"}
    assert seen[0][0] is ChainEventType.NotificationIntercept

    def cancel_event(*, etype, data):
        if etype is ChainEventType.NotificationIntercept:
            data.cancel = True

    owner.eventmanager.send_event = cancel_event
    assert not owner._intercept_notification(message)


@pytest.mark.asyncio
async def test_async_notification_intercept_uses_the_same_safe_fields() -> None:
    """
    异步通知入口使用同一组展示字段和取消边界。
    """
    async def send_event(*, etype, data):
        if etype is ChainEventType.NotificationIntercept:
            data.text = "异步改写"

    owner = _NotificationOwner()
    owner.eventmanager = SimpleNamespace(check=lambda _event_type: True, async_send_event=AsyncMock(side_effect=send_event))
    message = Message(title="标题", text="正文", targets={"telegram": "42"})

    assert await owner._async_intercept_notification(message)
    assert message.text == "异步改写"
    owner.eventmanager.async_send_event.assert_awaited_once()


def test_authorization_intercept_only_narrows_requested_scopes() -> None:
    """
    插件不能通过事件修改审批状态或角色，也不能增加未在请求中的能力。
    """
    captured: list[object] = []

    def send_event(*, etype, data):
        captured.append((etype, data))
        if etype is ChainEventType.ChannelAuthorizationIntercept:
            data.requested_status = "rejected"
            data.requested_role = "admin"
            data.scopes = ["library", "schedule"]

    events = SimpleNamespace(check=lambda _event_type: True, send_event=send_event)
    service = ChannelAuthorizationService(lambda: None, events=events)
    scopes = service._authorization_intercept(
            action="approve",
            member_id="member-1",
            notification_id="telegram-a",
            channel="Telegram",
            sender_id="42",
            current_status="pending",
            current_role="member",
            current_scopes=(),
            requested_status="approved",
            requested_role="member",
            requested_scopes=("search", "library"),
        )

    assert scopes == ("library",)
    assert captured[0][0] is ChainEventType.ChannelAuthorizationIntercept


def test_authorization_intercept_can_veto() -> None:
    """
    插件否决会返回应用层错误，调用方事务不会被隐式放行。
    """
    def send_event(*, etype, data):
        if etype is ChainEventType.ChannelAuthorizationIntercept:
            data.cancel = True
            data.reason = "命中外部审核策略"

    events = SimpleNamespace(check=lambda _event_type: True, send_event=send_event)
    service = ChannelAuthorizationService(lambda: None, events=events)
    with pytest.raises(ChannelAuthorizationIntercepted, match="外部审核策略"):
        service._authorization_intercept(
                action="delete",
                member_id="member-1",
                notification_id="telegram-a",
                channel="Telegram",
                sender_id="42",
                current_status="approved",
                current_role="member",
                current_scopes=("search",),
                requested_status="deleted",
                requested_role="member",
                requested_scopes=(),
        )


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
