"""
验证整理失败通知中的重试按钮与动作参数。
"""

from collections.abc import Callable
from unittest.mock import patch

import pytest

from app.application.messaging.interaction import InteractionContext
from app.chain.message import MessageChain
from app.chain.transfer.facade import TransferChain
from app.runtime.loop import main_loop_registry
from app.schemas.types import NotificationChannel


@pytest.fixture
def replace_main_loop() -> Callable[[object], None]:
    """
    临时替换主循环登记，并在用例结束后恢复原值。
    """
    original = main_loop_registry.current
    try:
        yield main_loop_registry.replace_compat
    finally:
        main_loop_registry.replace_compat(original)


def test_build_failed_transfer_buttons():
    """
    整理失败消息应提供重试、重新生成计划与智能助手接管按钮。
    """
    buttons = TransferChain.build_failed_transfer_buttons(12)

    assert buttons == [[
        {"text": "重试", "callback_data": "transfer_retry_12"},
        {"text": "重新生成计划", "callback_data": "transfer_regenerate_12"},
    ]]


def test_remote_transfer_supports_history_only_retry():
    """
    远程整理入口应支持只按历史 ID 重试。
    """
    chain = TransferChain()

    with patch.object(chain, "redo_transfer_history", return_value=(True, "")) as redo:
        with patch.object(chain, "post_message") as post_message:
            chain.remote_transfer(
                "12",
                channel=NotificationChannel.Telegram,
                userid="10001",
                source="telegram-test",
            )

    redo.assert_called_once_with(12)
    post_message.assert_not_called()


def test_message_chain_routes_transfer_callback_to_transfer_chain():
    """
    MessageChain 收到整理失败按钮回调时委托 TransferChain 处理。
    """
    chain = MessageChain()

    with patch("app.chain.message.TransferChain") as transfer_cls:
        transfer_cls.return_value.handle_failed_transfer_callback.return_value = True
        chain._handle_callback(
            callback_data="transfer_retry_12",
            context=InteractionContext(
                channel=NotificationChannel.Telegram,
                source="telegram-test",
                user_id="10001",
                username="tester",
            ),
        )

    transfer_cls.return_value.handle_failed_transfer_callback.assert_called_once_with(
        callback_data="transfer_retry_12",
        channel=NotificationChannel.Telegram,
        source="telegram-test",
        userid="10001",
        username="tester",
    )


def test_transfer_retry_callback_retries_history():
    """
    重试回调应执行历史重整并发送开始、完成消息。
    """
    chain = TransferChain()

    with patch.object(chain, "redo_transfer_history", return_value=(True, "")) as redo:
        with patch.object(chain, "post_message") as post_message:
            handled = chain.handle_failed_transfer_callback(
                callback_data="transfer_retry_12",
                channel=NotificationChannel.Telegram,
                source="telegram-test",
                userid="10001",
                username="tester",
            )

    assert handled
    redo.assert_called_once_with(12, regenerate=False)
    assert post_message.call_count == 2
    assert post_message.call_args_list[0].args[0].title == "开始重新整理记录 #12 ..."
    assert post_message.call_args_list[1].args[0].title == "整理记录 #12 已重新整理"


def test_transfer_regenerate_callback_regenerates_plan():
    """
    重新生成计划回调应以 regenerate=True 重新整理，与普通重试区分。
    """
    chain = TransferChain()

    with patch.object(chain, "redo_transfer_history", return_value=(True, "")) as redo:
        with patch.object(chain, "post_message") as post_message:
            handled = chain.handle_failed_transfer_callback(
                callback_data="transfer_regenerate_12",
                channel=NotificationChannel.Telegram,
                source="telegram-test",
                userid="10001",
                username="tester",
            )

    assert handled
    redo.assert_called_once_with(12, regenerate=True)
    assert post_message.call_count == 2
    assert post_message.call_args_list[0].args[0].title == "开始重新整理记录 #12 ..."
