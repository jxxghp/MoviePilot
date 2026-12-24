"""
验证 Agent 消息路由、会话清理和渠道交互优先级。
"""

import asyncio
from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.agent.orchestrator import MoviePilotAgent
from app.agent.session import AgentManagerQueueFullError
from app.agent.tools.impl.ask_user_choice import (
    AskUserChoiceTool,
    UserChoiceOptionInput,
)
from app.agent.tools.impl.send_message import SendMessageTool
from app.application.messaging.interaction import InteractionContext, interaction_key
from app.application.messaging.interaction.agent import (
    AgentInteractionManager,
    AgentInteractionOption,
    agent_interaction_manager,
)
from app.application.messaging.media import media_interaction_manager
from app.chain.message import MessageChain
from app.db.models.message import Message
from app.db.oper.message import MessageOper
from app.db.session import SessionFactory
from app.runtime.config import settings
from app.runtime.loop import main_loop_registry
from app.runtime.tasks import TaskRegistry
from app.schemas.message import IncomingMessage
from app.schemas.types import EventType, MessageType, NotificationChannel


def _clear_messages() -> None:
    """
    清空消息表，隔离 Agent 消息路由测试数据。
    """
    with SessionFactory() as db:
        db.query(Message).delete()
        db.commit()


def _running_loop_stub() -> Mock:
    """
    提供满足主程序生命周期合同的事件循环替身。
    """
    return Mock(
        **{"is_running.return_value": True, "is_closed.return_value": False}
    )


def test_agent_session_clear_uses_owned_threadsafe_submission():
    """
    Agent 会话清理应登记稳定 owner，纳入宿主关停收口。
    """
    loop = _running_loop_stub()
    manager = Mock(clear_session=AsyncMock())

    def submit(coroutine, **_kwargs):
        """
        关闭测试协程，避免替身提交留下未等待警告。
        """
        coroutine.close()
        return Future()

    with patch.object(main_loop_registry, "require", return_value=loop), patch(
        "app.chain.message.get_running_agent_manager", return_value=manager
    ), patch("app.chain.message.get_task_registry") as get_registry:
        get_registry.return_value.submit_threadsafe.side_effect = submit
        MessageChain._schedule_agent_session_clear("session-1", "10001")

    manager.clear_session.assert_called_once_with(
        session_id="session-1", user_id="10001"
    )
    get_registry.return_value.submit_threadsafe.assert_called_once()
    assert get_registry.return_value.submit_threadsafe.call_args.kwargs == {
        "loop": loop,
        "owner": "chain.message.agent_session_clear",
    }


def test_agent_session_clear_handles_closed_task_registry():
    """
    宿主已停止接收任务时，同步消息清理链应记录拒绝而不是泄漏协程。
    """
    registry = TaskRegistry()
    asyncio.run(registry.shutdown(timeout_seconds=0.01))
    manager = Mock(clear_session=AsyncMock())

    with patch.object(
        main_loop_registry, "require", return_value=_running_loop_stub()
    ), patch(
        "app.chain.message.get_running_agent_manager", return_value=manager
    ), patch("app.chain.message.get_task_registry", return_value=registry), patch(
        "app.chain.message.logger"
    ) as logger:
        MessageChain._schedule_agent_session_clear("session-1", "10001")

    logger.warning.assert_called_once()
    assert "正在关闭" in logger.warning.call_args.args[0]


def test_remote_session_clear_reuses_owned_clear_scheduler():
    """
    远程清理命令应复用唯一 Agent 会话清理入口。
    """
    chain = MessageChain()
    session_service = Mock()
    session_service.clear.return_value = "session-1"

    with patch.object(
        chain, "_message_session_service", return_value=session_service
    ), patch.object(
        chain, "_schedule_agent_session_clear"
    ) as schedule_clear, patch.object(chain, "post_message") as post_message:
        chain.remote_clear_session(
            channel=NotificationChannel.Telegram,
            userid="10001",
            source="telegram-test",
        )

    schedule_clear.assert_called_once_with("session-1", "10001")
    notification = post_message.call_args.args[0]
    assert notification.title == "智能体会话已清除，下次将创建新的会话"
    assert notification.save_history is False


def test_explicit_ai_message_bypasses_pending_media_interaction():
    """
    显式 /ai 消息应绕过误触发的媒体交互状态并回到 Agent 会话。
    """
    chain = MessageChain()
    media_interaction_manager.clear()
    media_interaction_manager.create_or_replace(
        user_id="10001",
        channel=NotificationChannel.Wechat,
        source="wechat-test",
        username="tester",
        action="Search",
        keyword="确认",
        title="确认",
    )

    try:
        with patch.object(chain, "_record_user_message"), patch(
            "app.chain.interaction.MediaInteractionChain.handle_text_interaction",
            return_value=True,
        ) as handle_media_interaction, patch.object(
            chain, "_handle_ai_message", return_value=True
        ) as handle_ai_message:
            chain.handle_message(
                channel=NotificationChannel.Wechat,
                source="wechat-test",
                userid="10001",
                username="tester",
                text="/ai 确认",
            )
    finally:
        media_interaction_manager.clear()

    handle_ai_message.assert_called_once()
    handle_media_interaction.assert_not_called()


def test_explicit_ai_message_is_not_recorded_to_message_history():
    """
    显式 /ai 消息不登记到数据库或实时消息队列。
    """
    chain = MessageChain()
    chain.runtime_config = replace(chain.runtime_config, ai_agent_enable=True)
    manager = Mock(process_message=AsyncMock())

    with patch.object(
        main_loop_registry, "require", return_value=_running_loop_stub()
    ), patch.object(settings, "AI_AGENT_ENABLE", True), patch.object(
        chain, "_record_user_message"
    ) as record_user_message, patch(
        "app.chain.message.get_running_agent_manager", return_value=manager
    ), patch(
        "app.chain.message.asyncio.run_coroutine_threadsafe",
        side_effect=lambda coro, _loop: (coro.close(), Mock())[1],
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            is_channel_admin=True,
            text="/ai 帮我检查订阅",
        )

    record_user_message.assert_not_called()
    manager.process_message.assert_called_once()


def test_agent_queue_full_is_reported_to_the_originating_channel():
    """
    消息队列满时应消费 Future 异常并向原渠道返回可重试提示。
    """
    chain = MessageChain()
    chain.runtime_config = replace(chain.runtime_config, ai_agent_enable=True)
    manager = Mock(process_message=AsyncMock())
    failed = Future()
    failed.set_exception(AgentManagerQueueFullError("session-1", 8))

    def submit(coro, _loop):
        coro.close()
        return failed

    with patch.object(
        main_loop_registry, "require", return_value=_running_loop_stub()
    ), patch.object(
        settings, "AI_AGENT_ENABLE", True
    ), patch(
        "app.chain.message.get_running_agent_manager", return_value=manager
    ), patch(
        "app.chain.message.asyncio.run_coroutine_threadsafe",
        side_effect=submit,
    ), patch.object(chain, "post_message") as post_message:
        assert chain._handle_ai_message(
            text="/ai 检查状态",
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="tester",
            is_channel_admin=True,
        ) is True

    notification = post_message.call_args.args[0]
    assert notification.title == "智能助手当前排队已满，请稍后重试"
    assert notification.userid == "10001"
    assert notification.save_history is False


def test_message_chain_passes_stable_channel_admin_principal_to_agent():
    """
    消息链应将渠道适配器生成的管理员事实传给 Agent。
    """
    chain = MessageChain()
    chain.runtime_config = replace(chain.runtime_config, ai_agent_enable=True)
    manager = Mock(process_message=AsyncMock())

    with patch.object(
        main_loop_registry, "require", return_value=_running_loop_stub()
    ), patch.object(settings, "AI_AGENT_ENABLE", True), patch(
        "app.chain.message.get_running_agent_manager", return_value=manager
    ), patch(
        "app.chain.message.asyncio.run_coroutine_threadsafe",
        side_effect=lambda coro, _loop: (coro.close(), Mock())[1],
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10001",
            username="renamed-user",
            is_channel_admin=True,
            text="/ai 检查系统状态",
        )

    assert manager.process_message.call_args.kwargs["is_channel_admin"] is True


@pytest.mark.parametrize("authenticated_sdk", [True, False])
def test_group_context_is_reference_for_authenticated_agent_input(authenticated_sdk):
    """
    认证入站前文交给 Agent 单独参考，当前消息及发言人的授权事实独立传递。
    """
    chain = MessageChain()
    chain.runtime_config = replace(chain.runtime_config, ai_agent_enable=True)
    manager = Mock(process_message=AsyncMock())
    incoming = IncomingMessage(
        channel=NotificationChannel.QQ, source="qq-test", userid="speaker", chat_id="group:example",
        conversation_type="group", text="/ai 刚才聊的是哪部剧？", is_channel_admin=False,
    )
    incoming._conversation_context = ("昨晚看了漫长的季节",)
    with (
        patch.object(main_loop_registry, "require", return_value=_running_loop_stub()),
        patch("app.chain.message.get_running_agent_manager", return_value=manager),
        patch("app.chain.message.asyncio.run_coroutine_threadsafe", side_effect=lambda coro, _loop: (coro.close(), Mock())[1]),
        patch.object(chain, "_agent_chat_allowed", return_value=True),
        patch.object(chain, "_mark_message_processing_finished"),
    ):
        chain.process_incoming(incoming, verified_event_claimed=authenticated_sdk)

    submitted = manager.process_message.call_args.kwargs
    assert submitted["message"] == "刚才聊的是哪部剧？"
    assert submitted["user_id"] == "speaker"
    assert submitted["is_channel_admin"] is False
    assert submitted["original_chat_id"] == "group:example"
    assert submitted["conversation_context"] == (("昨晚看了漫长的季节",) if authenticated_sdk else ())


def test_message_chain_does_not_trust_channel_display_username():
    """
    消息链应保留适配器给出的明确非管理员结论。
    """
    chain = MessageChain()
    chain.runtime_config = replace(chain.runtime_config, ai_agent_enable=True)
    manager = Mock(process_message=AsyncMock())

    with patch.object(
        main_loop_registry, "require", return_value=_running_loop_stub()
    ), patch.object(settings, "AI_AGENT_ENABLE", True), patch(
        "app.chain.message.get_running_agent_manager", return_value=manager
    ), patch(
        "app.chain.message.asyncio.run_coroutine_threadsafe",
        side_effect=lambda coro, _loop: (coro.close(), Mock())[1],
    ), patch.object(
        chain, "_agent_chat_allowed", return_value=True
    ):
        chain.handle_message(
            channel=NotificationChannel.Telegram,
            source="telegram-test",
            userid="10002",
            username="admin",
            is_channel_admin=False,
            text="/ai 检查系统状态",
        )

    assert manager.process_message.call_args.kwargs["is_channel_admin"] is False


def test_message_chain_uses_same_admin_contract_for_slack():
    """
    管理员事实透传应复用于其他消息渠道，而不是 Telegram 特判。
    """
    chain = MessageChain()
    chain.runtime_config = replace(chain.runtime_config, ai_agent_enable=True)
    manager = Mock(process_message=AsyncMock())

    with patch.object(
        main_loop_registry, "require", return_value=_running_loop_stub()
    ), patch.object(settings, "AI_AGENT_ENABLE", True), patch(
        "app.chain.message.get_running_agent_manager", return_value=manager
    ), patch(
        "app.chain.message.asyncio.run_coroutine_threadsafe",
        side_effect=lambda coro, _loop: (coro.close(), Mock())[1],
    ):
        chain.handle_message(
            channel=NotificationChannel.Slack,
            source="slack-test",
            userid="UADMIN",
            username="renamed-user",
            is_channel_admin=True,
            text="/ai 检查系统状态",
        )

    assert manager.process_message.call_args.kwargs["is_channel_admin"] is True


def test_ask_user_choice_message_is_not_recorded_to_message_history():
    """
    Agent 询问用户意图工具发送的按钮消息不登记到消息表。
    """
    _clear_messages()
    tool = AskUserChoiceTool(session_id="session-choice", user_id="10001")
    tool.set_message_attr(
        channel=NotificationChannel.Telegram.value,
        source="telegram-test",
        username="tester",
    )
    tool.set_agent_context(agent_context={})

    try:
        with patch(
            "app.runtime.events.EventManager.async_send_event",
            new_callable=AsyncMock,
        ) as async_send_event, patch(
            "app.application.messaging.message.MessageQueueClient.async_send_message",
            new_callable=AsyncMock,
        ) as async_send_message:
            result = asyncio.run(
                tool.run(
                    message="请选择要执行的操作",
                    options=[
                        UserChoiceOptionInput(label="继续下载", value="继续下载"),
                        UserChoiceOptionInput(label="先看详情", value="先看详情"),
                    ],
                    title="需要你的选择",
                )
            )
    finally:
        agent_interaction_manager.clear()

    assert "等待用户选择" in result
    assert tool._agent_context.get("user_reply_sent") is True
    assert MessageOper().list_by_page(page=1, count=10) == []
    async_send_event.assert_awaited_once()
    async_send_message.assert_awaited_once()


def test_agent_final_reply_disables_notification_history():
    """
    Agent 最终回复发往渠道时不保存通知历史。
    """
    agent = MoviePilotAgent(
        session_id="session-agent-reply",
        user_id="10001",
        channel=NotificationChannel.Telegram.value,
        source="telegram-test",
        username="tester",
    )

    with patch(
        "app.agent.orchestrator.AgentChain.async_post_message",
        new_callable=AsyncMock,
    ) as async_post_message:
        asyncio.run(agent.send_agent_message("已完成处理"))

    notification = async_post_message.await_args.args[0]
    assert notification.mtype == MessageType.Agent
    assert notification.save_history is False


def test_send_message_tool_disables_notification_history():
    """
    Agent 主动发消息工具发送的通知不保存通知历史。
    """
    tool = SendMessageTool(session_id="session-send-message", user_id="10001")
    tool.set_message_attr(
        channel=NotificationChannel.Telegram.value,
        source="telegram-test",
        username="tester",
    )
    tool.set_agent_context(agent_context={})

    with patch(
        "app.agent.tools.base.ToolChain.async_post_message",
        new_callable=AsyncMock,
    ) as async_post_message:
        result = asyncio.run(tool.run(message="处理结果", title="MoviePilot助手"))

    notification = async_post_message.await_args.args[0]
    assert result == "消息已发送"
    assert notification.text == "处理结果"
    assert notification.save_history is False


def test_agent_choice_callback_is_not_recorded_to_message_history():
    """
    Agent 按钮选择回传不登记到数据库或实时消息队列。
    """
    chain = MessageChain()
    chain.runtime_config = replace(chain.runtime_config, ai_agent_enable=True)
    request = agent_interaction_manager.create_request(
        session_id="session-choice",
        user_id="10001",
        channel=NotificationChannel.Telegram.value,
        source="telegram-test",
        username="tester",
        title="需要你的选择",
        prompt="请选择",
        address=interaction_key("10001", NotificationChannel.Telegram, "telegram-test", "456"),
        options=[
            AgentInteractionOption(label="电影", value="我选择电影"),
            AgentInteractionOption(label="电视剧", value="我选择电视剧"),
        ],
    )
    manager = Mock(process_message=AsyncMock())

    try:
        with patch.object(
            main_loop_registry, "require", return_value=_running_loop_stub()
        ), patch.object(settings, "AI_AGENT_ENABLE", True), patch.object(
            chain, "_record_user_message"
        ) as record_user_message, patch.object(
            chain, "edit_message", return_value=True
        ), patch(
            "app.chain.message.get_running_agent_manager", return_value=manager
        ), patch(
            "app.chain.message.asyncio.run_coroutine_threadsafe",
            side_effect=lambda coro, _loop: (coro.close(), Mock())[1],
        ), patch.object(
            chain, "_agent_chat_allowed", return_value=True
        ):
            chain._handle_callback(
                callback_data=f"agent_interaction:choice:{request.request_id}:1",
                context=InteractionContext(
                    channel=NotificationChannel.Telegram,
                    source="telegram-test",
                    user_id="10001",
                    username="tester",
                    original_message_id=123,
                    original_chat_id="456",
                    is_channel_admin=False,
                ),
            )
    finally:
        agent_interaction_manager.clear()

    record_user_message.assert_not_called()
    manager.process_message.assert_called_once()
    assert manager.process_message.call_args.kwargs["is_channel_admin"] is False


@pytest.fixture
def agent_choice_callback(monkeypatch):
    """
    用独立选择存储和可撤销替身隔离按钮回调的派发、通知与会话接续。

    :return: 消息链、选择存储、待选择请求及原始渠道上下文
    """
    chain = MessageChain()
    monkeypatch.setattr(chain, "runtime_config", replace(chain.runtime_config, ai_agent_enable=True))
    store = AgentInteractionManager()
    context = InteractionContext(
        channel=NotificationChannel.Telegram,
        source="telegram-choice-test",
        user_id="10001",
        username="tester",
        original_message_id="123",
        original_chat_id="456",
    )
    request = store.create_request(
        session_id="session-choice-test",
        user_id=str(context.user_id),
        channel=context.channel.value,
        source=context.source,
        username=context.username,
        title="需要你的选择",
        prompt="请选择",
        options=[AgentInteractionOption(label="确认提交", value="提交")],
        address=interaction_key(context.user_id, context.channel, context.source, context.original_chat_id),
    )
    monkeypatch.setattr("app.chain.message.agent_interaction_manager", store)
    monkeypatch.setattr(chain, "post_message", Mock())
    monkeypatch.setattr(chain, "_update_interaction_message_feedback", Mock())
    monkeypatch.setattr(chain, "_bind_session_id", Mock())
    monkeypatch.setattr(chain, "_handle_ai_message", Mock(return_value=True))
    monkeypatch.setattr(chain, "_agent_chat_allowed", Mock(return_value=True))
    return chain, store, request, context


@pytest.mark.parametrize("prefix", ["agent_interaction:choice:", "agent_choice:"])
@pytest.mark.parametrize("state", ["expired", "missing", "wrong_address", "wrong_user", "invalid_option"])
def test_unavailable_agent_choice_only_reports_expiry(agent_choice_callback, prefix, state):
    """
    已识别但不可用的选择只提示一次失效，并立即结束处理状态。
    """
    chain, store, request, context = agent_choice_callback
    option_index = 1
    if state == "expired":
        request.created_at = datetime.now() - timedelta(hours=25)
    elif state == "missing":
        store.clear()
    elif state == "wrong_address":
        context = replace(context, original_chat_id="other-chat")
    elif state == "wrong_user":
        context = replace(context, user_id="other-user")
    elif state == "invalid_option":
        option_index = 2

    assert not chain._handle_callback(f"{prefix}{request.request_id}:{option_index}", context)

    chain.post_message.assert_called_once()
    notification = chain.post_message.call_args.args[0]
    assert notification.title == "该选择已失效，请重新发起选择"
    assert notification.channel == context.channel
    assert notification.source == context.source
    assert notification.userid == context.user_id
    assert notification.original_chat_id == context.original_chat_id
    assert notification.save_history is False
    chain._handle_ai_message.assert_not_called()
    chain._bind_session_id.assert_not_called()
    chain._update_interaction_message_feedback.assert_not_called()


@pytest.mark.parametrize("prefix", ["agent_interaction:choice:", "agent_choice:"])
def test_repeated_agent_choice_resumes_once_and_only_reports_expiry(agent_choice_callback, prefix):
    """
    同一按钮首次接续会话，重复点击仅提示失效且不再次接续或延迟收尾。
    """
    chain, store, request, context = agent_choice_callback
    callback_data = f"{prefix}{request.request_id}:1"

    assert chain._handle_callback(callback_data, context)
    chain.post_message.assert_not_called()
    assert not chain._handle_callback(callback_data, context)

    chain._handle_ai_message.assert_called_once_with(
        text="提交", channel=context.channel, source=context.source, userid=context.user_id,
        username=context.username, is_channel_admin=context.is_channel_admin,
        session_id=request.session_id, original_chat_id=context.original_chat_id,
    )
    chain._bind_session_id.assert_called_once()
    chain._update_interaction_message_feedback.assert_called_once()
    chain.post_message.assert_called_once()
    assert chain.post_message.call_args.args[0].title == "该选择已失效，请重新发起选择"
    assert store.get_request(request.request_id, str(context.user_id)) is None


@pytest.mark.parametrize("enabled", [False, True])
def test_agent_choice_unavailable_service_does_not_report_format_error(agent_choice_callback, monkeypatch, enabled):
    """
    已消费的选择在 Agent 关闭或未就绪时只保留业务提示，不延迟收尾。
    """
    chain, _, request, context = agent_choice_callback
    monkeypatch.setattr(chain, "runtime_config", replace(chain.runtime_config, ai_agent_enable=enabled))
    monkeypatch.setattr(chain, "_handle_ai_message", MessageChain._handle_ai_message.__get__(chain))
    manager = Mock(return_value=None)
    monkeypatch.setattr("app.chain.message.get_running_agent_manager", manager)

    assert not chain._handle_callback(f"agent_interaction:choice:{request.request_id}:1", context)

    chain.post_message.assert_called_once()
    expected = ("MoviePilot智能助手服务尚未就绪，请稍后重试" if enabled
                else "MoviePilot智能助手未启用，请在系统设置中启用")
    assert chain.post_message.call_args.args[0].title == expected
    assert manager.call_count == int(enabled)


@pytest.mark.parametrize("callback_data", [
    "unknown:callback", "agent_interaction:choice:missing-index",
    "agent_interaction:choice:req:invalid", "agent_choice:req:invalid",
])
def test_malformed_agent_choice_retains_format_error(agent_choice_callback, callback_data):
    """
    真正无法解析的回调仍只提示格式错误，且不会消费正常待选请求。
    """
    chain, store, request, context = agent_choice_callback

    assert not chain._handle_callback(callback_data, context)

    chain.post_message.assert_called_once()
    assert chain.post_message.call_args.args[0].title == "回调数据格式错误，请检查！"
    chain._handle_ai_message.assert_not_called()
    assert store.get_request(request.request_id, str(context.user_id)) is request


def test_learning_commands_bypass_traditional_interactions():
    """
    个人学习命令必须进入 Agent 原文入口，不能被传统管理员命令或旧交互吞掉。
    """
    chain = MessageChain()
    with patch.object(chain, '_record_user_message'), patch.object(chain, '_handle_ai_message', return_value=True) as handle, patch.object(
        chain.eventmanager, 'send_event'
    ) as event:
        chain.handle_message(channel=NotificationChannel.Wechat, source='test', userid='alice', username='Alice', text='/memory pending')
    handle.assert_called_once()
    assert handle.call_args.kwargs['text'] == '/memory pending'
    assert all(call.args[0] != EventType.CommandExcute for call in event.call_args_list)


def test_scheduled_reply_requires_live_authorization_service():
    """
    授权服务未就绪时，定时消息不能回落到原来的渠道地址。
    """
    from types import SimpleNamespace

    from app.schemas.message import Message as OutgoingMessage

    with patch("app.application.security.authorization.get_channel_authorization", return_value=None):
        agent = SimpleNamespace(authorization_id="member")
        try:
            asyncio.run(MoviePilotAgent._prepare_scheduled_reply(agent, OutgoingMessage(title="result")))
        except PermissionError as error:
            assert "渠道授权服务不可用" in str(error)
        else:
            raise AssertionError("expected unavailable channel authorization to reject delivery")


@pytest.mark.parametrize(("permissions", "allowed"), [
    (None, False),
    ({"manage": True, "features": {"manage.agent": True}}, False),
    ({"agent": False}, False),
    ({"agent": True}, True),
])
def test_web_agent_chat_requires_agent_permission(permissions, allowed):
    """
    网页渠道的助手对话需具备独立的智能助手权限，渠道管理员标记不受限制。
    """
    from types import SimpleNamespace

    chain = MessageChain()
    chain.user_repository = SimpleNamespace(
        get_by_id=lambda user_id: SimpleNamespace(is_active=True, is_superuser=False, permissions=permissions)
    )
    assert chain._agent_chat_allowed(NotificationChannel.WebAgent, "web", "10001", False) is allowed
    assert chain._agent_chat_allowed(NotificationChannel.Web, "web", "10001", True) is True


def test_channel_agent_chat_requires_live_authorization(monkeypatch):
    """
    非网页渠道在授权服务不可用时拒绝助手对话。
    """
    chain = MessageChain()
    monkeypatch.setattr("app.chain.message.get_channel_authorization", lambda: None)
    assert chain._agent_chat_allowed(NotificationChannel.Telegram, "bot", "10001", False) is False
    assert chain._agent_chat_allowed(NotificationChannel.Telegram, "bot", "10001", True) is True
