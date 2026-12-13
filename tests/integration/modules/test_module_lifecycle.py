"""
验证模块代次的串行重载、初始化及旧资源停止。
"""

import asyncio
import json
import threading
import time
from unittest.mock import Mock, patch

import pytest

from app.modules import _MessageBase
from app.modules.discord import DiscordModule
from app.modules.discord.discord import Discord
from app.modules.feishu.feishu import Feishu
from app.modules.feishu.module import FeishuModule
from app.modules.filter import FilterModule
from app.modules.plex import PlexModule
from app.modules.qqbot import gateway as qq_gateway
from app.modules.qqbot.module import QQBotModule
from app.modules.qqbot.qqbot import QQBot
from app.modules.slack import SlackModule
from app.modules.slack.slack import Slack
from app.modules.telegram.botapi import TelegramBotApi
from app.modules.telegram.module import TelegramModule
from app.modules.telegram.telegram import Telegram
from app.modules.themoviedb import TheMovieDbModule
from app.modules.trimemedia.module import TrimeMediaModule
from app.modules.ugreen.module import UgreenModule
from app.modules.wechat import WechatModule
from app.modules.wechat.wechatbot import WeChatBot
from app.modules.wechatclawbot import WechatClawBotModule
from app.modules.wechatclawbot.wechatclawbot import WechatClawBot
from app.runtime.execution import run_in_threadpool_to_completion


def test_config_reload_stops_before_initializing_latest_generation():
    """
    同一模块的重载必须串行，并依次停止和初始化 generation。
    """
    module = TelegramModule()
    call_order = []
    reload_started = threading.Event()
    reload_finished = threading.Event()

    def reload_module():
        reload_started.set()
        module.on_config_changed()
        reload_finished.set()

    with patch.object(
        module, "stop", side_effect=lambda: call_order.append("stop")
    ), patch.object(
        _MessageBase,
        "init_service",
        side_effect=lambda **_kwargs: call_order.append("init"),
    ):
        module._reload_lock.acquire()
        try:
            reload_thread = threading.Thread(target=reload_module)
            reload_thread.start()
            assert reload_started.wait(1)
            assert not reload_finished.wait(0.1)
        finally:
            module._reload_lock.release()

        assert reload_finished.wait(1)
        reload_thread.join()

    assert call_order == ["stop", "init"]


def test_initialization_does_not_stop_a_fresh_module_generation():
    """
    首次初始化只创建资源，停止旧 generation 由重载入口负责。
    """
    module = TelegramModule()

    with patch.object(module, "stop") as stop, patch.object(
        _MessageBase, "init_service"
    ) as init_service:
        module.init_module()

    stop.assert_not_called()
    init_service.assert_called_once()


def test_config_reload_initializes_latest_generation_after_stop_failure():
    """
    旧资源停止异常只记录错误，不阻止最新配置完成初始化。
    """
    module = TelegramModule()
    call_order = []

    def stop_with_failure():
        call_order.append("stop")
        raise RuntimeError("stop failed")

    with patch.object(
        module,
        "stop",
        side_effect=stop_with_failure,
    ), patch.object(
        _MessageBase,
        "init_service",
        side_effect=lambda **_kwargs: call_order.append("init"),
    ):
        module.on_config_changed()

    assert call_order == ["stop", "init"]


def test_tmdb_reload_closes_old_client_when_cache_save_fails():
    """
    TMDB 缓存保存失败时仍须关闭旧客户端并初始化最新配置。
    """
    module = TheMovieDbModule()
    module.cache = Mock()
    module.cache.save.side_effect = OSError("cache write failed")
    module.tmdb = Mock()

    with patch.object(module, "init_module") as init_module:
        module.on_config_changed()

    module.tmdb.close.assert_called_once_with()
    init_module.assert_called_once_with()


def test_filter_reload_uses_shared_module_lifecycle_lock():
    """
    过滤规则重载必须经过模块基类的串行 stop 和 init。
    """
    module = FilterModule()
    reload_started = threading.Event()
    reload_finished = threading.Event()
    call_order = []

    def reload_module():
        reload_started.set()
        module.on_config_changed()
        reload_finished.set()

    with patch(
        "app.modules.filter.clear_rust_parse_options_cache",
        side_effect=lambda: call_order.append("stop"),
    ), patch.object(
        module, "init_module", side_effect=lambda: call_order.append("init")
    ):
        module._reload_lock.acquire()
        try:
            reload_thread = threading.Thread(target=reload_module)
            reload_thread.start()
            assert reload_started.wait(1)
            assert not reload_finished.wait(0.1)
        finally:
            module._reload_lock.release()

        assert reload_finished.wait(1)
        reload_thread.join()

    assert call_order == ["stop", "init"]


@pytest.mark.parametrize(
    ("module_type", "stop_method", "requires_authentication"),
    [
        (DiscordModule, "stop", False),
        (FeishuModule, "stop", False),
        (QQBotModule, "stop", False),
        (SlackModule, "stop", False),
        (TelegramModule, "stop", False),
        (WechatModule, "stop", False),
        (WechatClawBotModule, "stop", False),
        (PlexModule, "close", False),
        (TrimeMediaModule, "disconnect", True),
        (UgreenModule, "disconnect", True),
    ],
)
def test_module_stop_isolates_each_service_instance(
    module_type, stop_method, requires_authentication
):
    """
    单个服务停止失败时必须继续关闭同模块的其余实例。
    """
    module = module_type()
    failed_client = Mock()
    healthy_client = Mock()
    getattr(failed_client, stop_method).side_effect = RuntimeError("stop failed")
    if requires_authentication:
        failed_client.is_authenticated.return_value = True
        healthy_client.is_authenticated.return_value = True
    module._instances = {"failed": failed_client, "healthy": healthy_client}

    module.stop()

    getattr(failed_client, stop_method).assert_called_once_with()
    getattr(healthy_client, stop_method).assert_called_once_with()


def _polling_telegram_client(bot, handler=None):
    """
    构造只含停止路径所需状态的 Telegram 客户端，并启动真实轮询线程。
    """
    client = Telegram.__new__(Telegram)
    client._bot = bot
    client._typing_tasks = {}
    client._typing_stop_flags = {}
    client._typing_lock = threading.RLock()
    client._typing_lifecycle_lock = threading.RLock()
    client._typing_accepting = True
    client._long_polling_timeout_seconds = 1
    if handler is not None:
        client._handle_update = handler
    client._polling_thread = threading.Thread(target=client._run_polling, daemon=True)
    client._polling_thread.start()
    return client


@pytest.mark.asyncio
async def test_telegram_stop_does_not_wait_for_in_flight_long_poll():
    """
    长轮询请求进行中时 stop 应立即收敛，请求返回的更新不得再分发。
    """
    bot = TelegramBotApi("123:test")
    entered = threading.Event()
    release = threading.Event()
    handled = []

    def blocking_get_updates(offset, timeout):
        entered.set()
        release.wait(timeout=2.0)
        return [{"update_id": 1, "message": {"text": "late"}}]

    with patch.object(bot, "get_updates", side_effect=blocking_get_updates), \
            patch.object(bot, "close", wraps=bot.close) as close:
        client = _polling_telegram_client(bot, handler=handled.append)
        polling_thread = client._polling_thread
        assert await asyncio.to_thread(entered.wait, 0.5)

        started_at = time.monotonic()
        assert await run_in_threadpool_to_completion(client.stop) is True
        assert time.monotonic() - started_at < 0.5
        assert client._bot is None
        assert client._polling_thread is None
        close.assert_called_once_with()

        release.set()
        await asyncio.to_thread(polling_thread.join, 1.0)
    assert not polling_thread.is_alive()
    assert handled == []


@pytest.mark.asyncio
async def test_telegram_stop_keeps_owner_until_running_handler_finishes():
    """
    handler 超过关闭预算时返回未收敛并保留 owner，handler 结束后重试可收敛。
    """
    bot = TelegramBotApi("123:test")
    entered = threading.Event()
    release = threading.Event()
    batches = [[{"update_id": 1}]]

    def get_updates(offset, timeout):
        if batches:
            return batches.pop(0)
        release.wait(timeout=2.0)
        return []

    def blocking_handler(update):
        entered.set()
        release.wait(timeout=2.0)

    with patch.object(bot, "get_updates", side_effect=get_updates):
        client = _polling_telegram_client(bot, handler=blocking_handler)
        client._shutdown_timeout_seconds = 0.02
        polling_thread = client._polling_thread
        assert await asyncio.to_thread(entered.wait, 0.5)

        heartbeat = asyncio.create_task(asyncio.sleep(0.005))
        try:
            assert await run_in_threadpool_to_completion(client.stop) is False
            assert heartbeat.done()
            assert client._bot is bot
            assert client._polling_thread is polling_thread

            release.set()
            await asyncio.to_thread(polling_thread.join, 1.0)
            assert await run_in_threadpool_to_completion(client.stop) is True
            assert client._bot is None
        finally:
            release.set()
            bot.stop_polling(0)
            await asyncio.to_thread(polling_thread.join, 1.0)


def test_telegram_stop_from_handler_does_not_wait_for_itself():
    """
    handler 内触发的 stop（例如配置重载）不能等待自身持有的分发锁。
    """
    bot = TelegramBotApi("123:test")
    results = []
    holder = {}
    ready = threading.Event()
    done = threading.Event()

    def handler(update):
        ready.wait(1.0)
        results.append(holder["client"].stop())
        done.set()

    with patch.object(bot, "get_updates", side_effect=[[{"update_id": 1}], []]):
        holder["client"] = _polling_telegram_client(bot, handler=handler)
        holder["client"]._shutdown_timeout_seconds = 5
        ready.set()
        assert done.wait(1.0)
    assert results == [True]
    assert holder["client"]._bot is None


@pytest.mark.parametrize(
    "module_type",
    [
        DiscordModule,
        FeishuModule,
        QQBotModule,
        SlackModule,
        TelegramModule,
        WechatModule,
        WechatClawBotModule,
    ],
)
def test_message_channel_module_reports_nonconverging_instance_after_peers(
    module_type,
):
    """
    渠道单实例未收敛时必须继续停止其余实例并返回 False。
    """
    module = module_type()
    blocked_client = Mock()
    blocked_client.stop.return_value = False
    healthy_client = Mock()
    healthy_client.stop.return_value = True
    module._instances = {
        "blocked": blocked_client,
        "healthy": healthy_client,
    }

    assert module.stop() is False
    blocked_client.stop.assert_called_once_with()
    healthy_client.stop.assert_called_once_with()


def test_qqbot_stop_retains_gateway_thread_until_retry() -> None:
    """
    QQ Gateway 超时后不得把活线程伪装成已收敛。
    """
    client = QQBot.__new__(QQBot)
    client._gateway_stop = threading.Event()
    client._gateway_ws_holder = []
    gateway_thread = Mock()
    gateway_thread.is_alive.return_value = True
    client._gateway_thread = gateway_thread
    client._gateway_join_timeout_seconds = 0.01

    assert client.stop() is False
    assert client._gateway_thread is gateway_thread

    gateway_thread.is_alive.return_value = False
    assert client.stop() is True


def test_qqbot_stop_retains_gateway_until_inflight_heartbeat_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    心跳发送仍阻塞时 Gateway 必须保持存活，释放后才允许关闭成功。
    """
    heartbeat_started = threading.Event()
    release_heartbeat = threading.Event()
    connection_closed = threading.Event()
    callbacks = {}
    fake_ws = Mock()
    hello_payload = json.dumps({"op": 10, "d": {"heartbeat_interval": 1}})

    def build_websocket(_url, **kwargs):
        """
        保存 Gateway 回调并返回隔离的 WebSocket 桩。
        """
        callbacks.update(kwargs)
        return fake_ws

    def send(payload: str) -> None:
        """
        Identify 立即完成，首个心跳保持在发送中的故障状态。
        """
        if json.loads(payload).get("op") == 1:
            heartbeat_started.set()
            release_heartbeat.wait()

    def close() -> None:
        """
        同步触发 close 回调，复现 QQBot.stop() 的真实调用线程。
        """
        callbacks["on_close"](fake_ws, 1000, "test close")
        connection_closed.set()

    def run_forever(**_kwargs) -> None:
        """
        发送 Hello 后保持连接，直到 stop() 主动关闭。
        """
        callbacks["on_message"](fake_ws, hello_payload)
        connection_closed.wait()

    fake_ws.send.side_effect = send
    fake_ws.close.side_effect = close
    fake_ws.run_forever.side_effect = run_forever
    monkeypatch.setattr(qq_gateway.websocket, "WebSocketApp", build_websocket)

    client = QQBot.__new__(QQBot)
    client._gateway_stop = threading.Event()
    client._gateway_ws_holder = []
    client._gateway_join_timeout_seconds = 0.02
    gateway_thread = threading.Thread(
        target=qq_gateway.run_gateway,
        kwargs={
            "app_id": "app-id",
            "app_secret": "secret",
            "config_name": "test",
            "get_token_fn": lambda _app_id, _secret: "token",
            "get_gateway_url_fn": lambda _token: "wss://gateway.test",
            "on_message_fn": lambda _payload: None,
            "stop_event": client._gateway_stop,
            "ws_holder": client._gateway_ws_holder,
        },
        daemon=True,
    )
    client._gateway_thread = gateway_thread
    gateway_thread.start()

    try:
        assert heartbeat_started.wait(0.5)
        started_at = time.monotonic()
        assert client.stop() is False
        assert time.monotonic() - started_at < 0.2
        assert gateway_thread.is_alive()

        release_heartbeat.set()
        gateway_thread.join(timeout=1.0)
        assert client.stop() is True
        assert not gateway_thread.is_alive()
    finally:
        client._gateway_stop.set()
        release_heartbeat.set()
        connection_closed.set()
        gateway_thread.join(timeout=1.0)


def test_qq_gateway_replaces_heartbeat_generation_without_overlap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    重复 Hello 必须等待旧心跳终止，任何时刻只能有一个发送 generation。
    """
    first_heartbeat_started = threading.Event()
    release_first_heartbeat = threading.Event()
    second_heartbeat_started = threading.Event()
    release_second_heartbeat = threading.Event()
    third_heartbeat_started = threading.Event()
    second_hello_entered = threading.Event()
    third_hello_entered = threading.Event()
    connection_ready = threading.Event()
    connection_closed = threading.Event()
    counters_lock = threading.Lock()
    callbacks = {}
    fake_ws = Mock()
    hello_payload = json.dumps({"op": 10, "d": {"heartbeat_interval": 1}})
    heartbeat_count = 0
    active_heartbeats = 0
    max_active_heartbeats = 0

    def build_websocket(_url, **kwargs):
        """
        保存 Gateway 回调并返回隔离的 WebSocket 桩。
        """
        callbacks.update(kwargs)
        return fake_ws

    def send(payload: str) -> None:
        """
        阻塞第一代心跳，并记录是否出现跨 generation 并发发送。
        """
        nonlocal heartbeat_count, active_heartbeats, max_active_heartbeats
        if json.loads(payload).get("op") != 1:
            return
        with counters_lock:
            heartbeat_count += 1
            current_heartbeat = heartbeat_count
            active_heartbeats += 1
            max_active_heartbeats = max(
                max_active_heartbeats,
                active_heartbeats,
            )
        try:
            if current_heartbeat == 1:
                first_heartbeat_started.set()
                release_first_heartbeat.wait()
            elif current_heartbeat == 2:
                second_heartbeat_started.set()
                release_second_heartbeat.wait()
            elif current_heartbeat == 3:
                third_heartbeat_started.set()
        finally:
            with counters_lock:
                active_heartbeats -= 1

    def run_forever(**_kwargs) -> None:
        """
        发送首个 Hello 后保持连接，第二个 Hello 由测试线程注入。
        """
        callbacks["on_message"](fake_ws, hello_payload)
        connection_ready.set()
        connection_closed.wait()

    def send_second_hello() -> None:
        """
        从独立调用线程注入重复 Hello，以观测 generation 屏障。
        """
        second_hello_entered.set()
        callbacks["on_message"](fake_ws, hello_payload)

    def send_third_hello() -> None:
        """
        在第二代发送中再次注入 Hello，供 close 失效待发布 generation。
        """
        third_hello_entered.set()
        callbacks["on_message"](fake_ws, hello_payload)

    fake_ws.send.side_effect = send
    fake_ws.run_forever.side_effect = run_forever
    monkeypatch.setattr(qq_gateway.websocket, "WebSocketApp", build_websocket)

    stop_event = threading.Event()
    ws_holder = []
    gateway_thread = threading.Thread(
        target=qq_gateway.run_gateway,
        kwargs={
            "app_id": "app-id",
            "app_secret": "secret",
            "config_name": "generation-test",
            "get_token_fn": lambda _app_id, _secret: "token",
            "get_gateway_url_fn": lambda _token: "wss://gateway.test",
            "on_message_fn": lambda _payload: None,
            "stop_event": stop_event,
            "ws_holder": ws_holder,
        },
        daemon=True,
    )
    gateway_thread.start()
    hello_thread = threading.Thread(target=send_second_hello, daemon=True)
    hello_thread_started = False
    third_hello_thread = threading.Thread(target=send_third_hello, daemon=True)
    third_hello_thread_started = False

    try:
        assert connection_ready.wait(0.5)
        assert first_heartbeat_started.wait(0.5)
        hello_thread.start()
        hello_thread_started = True
        assert second_hello_entered.wait(0.2)
        assert not second_heartbeat_started.wait(0.03)
        assert hello_thread.is_alive()
        assert max_active_heartbeats == 1

        release_first_heartbeat.set()
        hello_thread.join(timeout=1.0)
        assert not hello_thread.is_alive()
        assert second_heartbeat_started.wait(0.5)
        assert max_active_heartbeats == 1

        third_hello_thread.start()
        third_hello_thread_started = True
        assert third_hello_entered.wait(0.2)
        assert third_hello_thread.is_alive()
        close_started_at = time.monotonic()
        callbacks["on_close"](fake_ws, 1000, "close during replacement")
        assert time.monotonic() - close_started_at < 0.2

        release_second_heartbeat.set()
        third_hello_thread.join(timeout=1.0)
        assert not third_hello_thread.is_alive()
        assert not third_heartbeat_started.wait(0.05)
        assert max_active_heartbeats == 1

        stop_event.set()
        connection_closed.set()
        gateway_thread.join(timeout=1.0)
        assert not gateway_thread.is_alive()
    finally:
        stop_event.set()
        release_first_heartbeat.set()
        release_second_heartbeat.set()
        connection_closed.set()
        if hello_thread_started:
            hello_thread.join(timeout=1.0)
        if third_hello_thread_started:
            third_hello_thread.join(timeout=1.0)
        gateway_thread.join(timeout=1.0)


def test_qq_gateway_reconnect_joins_old_heartbeat_and_ignores_stale_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    重连必须先回收旧心跳，迟到的旧连接 close 不得终止新 generation。
    """
    first_callbacks = {}
    second_callbacks = {}
    first_ws = Mock()
    second_ws = Mock()
    first_heartbeat_started = threading.Event()
    release_first_heartbeat = threading.Event()
    return_first_connection = threading.Event()
    second_connection_created = threading.Event()
    second_heartbeat_started = threading.Event()
    release_second_heartbeat = threading.Event()
    second_followup_started = threading.Event()
    return_second_connection = threading.Event()
    hello_payload = json.dumps({"op": 10, "d": {"heartbeat_interval": 1}})
    websocket_count = 0
    second_heartbeat_count = 0

    def build_websocket(_url, **kwargs):
        """
        依次创建两条连接，并保留各自回调以注入迟到 close。
        """
        nonlocal websocket_count
        websocket_count += 1
        if websocket_count == 1:
            first_callbacks.update(kwargs)
            return first_ws
        if websocket_count == 2:
            second_callbacks.update(kwargs)
            second_connection_created.set()
            return second_ws
        raise AssertionError("Gateway 在停止后不应建立第三条测试连接")

    def send_first(payload: str) -> None:
        """
        阻塞第一条连接的心跳，供重连屏障检查。
        """
        if json.loads(payload).get("op") == 1:
            first_heartbeat_started.set()
            release_first_heartbeat.wait()

    def send_second(payload: str) -> None:
        """
        阻塞新连接首个心跳，并记录迟到 close 后是否继续工作。
        """
        nonlocal second_heartbeat_count
        if json.loads(payload).get("op") != 1:
            return
        second_heartbeat_count += 1
        if second_heartbeat_count == 1:
            second_heartbeat_started.set()
            release_second_heartbeat.wait()
        else:
            second_followup_started.set()

    def run_first(**_kwargs) -> None:
        """
        第一条连接握手后按测试信号返回，触发真实 reconnect 路径。
        """
        first_callbacks["on_message"](first_ws, hello_payload)
        return_first_connection.wait()

    def run_second(**_kwargs) -> None:
        """
        第二条连接保持运行，直到测试完成迟到 close 校验。
        """
        second_callbacks["on_message"](second_ws, hello_payload)
        return_second_connection.wait()

    first_ws.send.side_effect = send_first
    first_ws.run_forever.side_effect = run_first
    second_ws.send.side_effect = send_second
    second_ws.run_forever.side_effect = run_second
    monkeypatch.setattr(qq_gateway.websocket, "WebSocketApp", build_websocket)
    monkeypatch.setattr(qq_gateway.time, "sleep", lambda _seconds: None)

    stop_event = threading.Event()
    ws_holder = []
    gateway_thread = threading.Thread(
        target=qq_gateway.run_gateway,
        kwargs={
            "app_id": "app-id",
            "app_secret": "secret",
            "config_name": "reconnect-test",
            "get_token_fn": lambda _app_id, _secret: "token",
            "get_gateway_url_fn": lambda _token: "wss://gateway.test",
            "on_message_fn": lambda _payload: None,
            "stop_event": stop_event,
            "ws_holder": ws_holder,
        },
        daemon=True,
    )
    gateway_thread.start()

    try:
        assert first_heartbeat_started.wait(0.5)
        return_first_connection.set()
        assert not second_connection_created.wait(0.05)

        release_first_heartbeat.set()
        assert second_connection_created.wait(0.5)
        assert second_heartbeat_started.wait(0.5)

        first_callbacks["on_close"](first_ws, 1000, "stale close")
        release_second_heartbeat.set()
        assert second_followup_started.wait(0.5)

        stop_event.set()
        second_callbacks["on_close"](second_ws, 1000, "current close")
        return_second_connection.set()
        gateway_thread.join(timeout=1.0)
        assert not gateway_thread.is_alive()
    finally:
        stop_event.set()
        release_first_heartbeat.set()
        release_second_heartbeat.set()
        return_first_connection.set()
        return_second_connection.set()
        gateway_thread.join(timeout=1.0)


def test_wechat_bot_stop_reports_each_live_thread_until_retry() -> None:
    """
    企业微信网关或心跳任一存活时都必须返回未收敛。
    """
    client = WeChatBot.__new__(WeChatBot)
    client._stop_event = threading.Event()
    client._authenticated = threading.Event()
    client._ws_app = None
    ws_thread = Mock()
    heartbeat_thread = Mock()
    ws_thread.is_alive.return_value = True
    heartbeat_thread.is_alive.return_value = True
    client._ws_thread = ws_thread
    client._heartbeat_thread = heartbeat_thread
    client._gateway_join_timeout_seconds = 0.01
    client._heartbeat_join_timeout_seconds = 0.01

    assert client.stop() is False
    assert client._ws_thread is ws_thread
    assert client._heartbeat_thread is heartbeat_thread

    ws_thread.is_alive.return_value = False
    heartbeat_thread.is_alive.return_value = False
    assert client.stop() is True


def test_wechat_clawbot_stop_keeps_poll_owner_until_retry() -> None:
    """
    ClawBot 轮询超时后必须保留线程句柄供后续关闭重试。
    """
    client = WechatClawBot.__new__(WechatClawBot)
    client._stop_event = threading.Event()
    poll_thread = Mock()
    poll_thread.is_alive.return_value = True
    client._poll_thread = poll_thread
    client._poll_join_timeout_seconds = 0.01

    assert client.stop() is False
    assert client._poll_thread is poll_thread

    poll_thread.is_alive.return_value = False
    assert client.stop() is True
    assert client._poll_thread is None


def test_feishu_stop_reports_live_ws_thread_until_retry() -> None:
    """
    飞书长连接停止后线程仍存活时不得报告关闭完成。
    """
    client = Feishu.__new__(Feishu)
    client._ready = threading.Event()
    client._ws_client = Mock()
    client._api_client = Mock()
    ws_thread = Mock()
    ws_thread.is_alive.return_value = True
    client._ws_thread = ws_thread
    client._ws_join_timeout_seconds = 0.01

    assert client.stop() is False
    assert client._ws_thread is ws_thread
    client._ws_client.stop.assert_called_once_with()
    client._api_client.close.assert_not_called()

    ws_thread.is_alive.return_value = False
    assert client.stop() is True
    client._api_client.close.assert_called_once_with()


def test_discord_stop_reports_live_event_loop_thread_until_retry() -> None:
    """
    Discord 强制停止循环后线程仍存活时必须返回未收敛。
    """
    client = Discord.__new__(Discord)
    client._client = Mock()
    client._loop = Mock()
    client._loop.is_running.return_value = False
    event_loop_thread = Mock()
    event_loop_thread.is_alive.return_value = True
    client._thread = event_loop_thread
    client._stop_requested = threading.Event()
    client._ready_event = threading.Event()
    client._thread_join_timeout_seconds = 0.01

    assert client.stop() is False
    assert client._thread is event_loop_thread

    event_loop_thread.is_alive.return_value = False
    assert client.stop() is True


def test_slack_stop_propagates_socket_close_failure() -> None:
    """
    Slack Socket Mode close 失败必须保留给 Runtime 重试。
    """
    client = Slack.__new__(Slack)
    service = Mock()
    service.close.side_effect = RuntimeError("close failed")
    client._service = service

    assert client.stop() is False
    assert client._service is service

    service.close.side_effect = None
    assert client.stop() is True


def test_message_channel_stop_evicts_converged_and_prevents_duplicate_stop_on_reinit() -> None:
    """
    已收敛的渠道实例在 stop 后立即移出映射，重试或随后重新初始化不得重复停止。
    """
    module = TelegramModule()
    blocked_client = Mock()
    blocked_client.stop.return_value = False
    healthy_client = Mock()
    healthy_client.stop.return_value = True
    passive_client = object()
    module._instances = {
        "blocked": blocked_client,
        "healthy": healthy_client,
        "passive": passive_client,
    }

    assert module.stop() is False
    assert module.get_instances() == {"blocked": blocked_client}
    blocked_client.stop.assert_called_once_with()
    healthy_client.stop.assert_called_once_with()

    blocked_client.stop.return_value = True
    assert module.stop() is True
    assert module.get_instances() == {}
    assert blocked_client.stop.call_count == 2
    assert healthy_client.stop.call_count == 1

    replacement = Mock()
    with patch.object(module, "get_configs", return_value={"new": Mock(name="new", config={})}):
        module.init_service("telegram", lambda _conf: replacement)
    assert healthy_client.stop.call_count == 1
    assert blocked_client.stop.call_count == 2


def test_telegram_same_token_supersedes_previous_poller_without_breaking_send() -> None:
    """
    同一 Bot 令牌创建多个 Telegram 实例时，旧轮询必须被立即停止以避免 409 冲突，
    同时旧实例的出站发送能力与不同令牌/自建地址的轮询均保持独立可用。
    """
    first_entered = threading.Event()
    first_release = threading.Event()
    second_entered = threading.Event()
    second_release = threading.Event()
    other_entered = threading.Event()
    other_release = threading.Event()

    def make_bot(entered: threading.Event, release: threading.Event, token: str, api_url=None) -> TelegramBotApi:
        """
        构造使用本地长轮询阻塞替身的真实 TelegramBotApi，禁止外部网络请求。
        """
        bot = TelegramBotApi(token, api_url=api_url)
        bot.get_me = Mock(return_value={"username": "test_bot"})  # type: ignore[method-assign]
        bot.send_message = Mock(return_value={"message_id": 1})  # type: ignore[method-assign]

        def blocking_get_updates(offset, timeout):
            entered.set()
            release.wait(timeout=2.0)
            return []

        bot.get_updates = blocking_get_updates  # type: ignore[method-assign]
        return bot

    bot1 = make_bot(first_entered, first_release, "dup-token")
    bot2 = make_bot(second_entered, second_release, "dup-token")
    bot_other = make_bot(other_entered, other_release, "dup-token", api_url="https://bot.local")

    clients: list[Telegram] = []
    try:
        with patch("app.modules.telegram.telegram.TelegramBotApi", side_effect=[bot1, bot2, bot_other]):
            first = Telegram(TELEGRAM_TOKEN="dup-token", TELEGRAM_CHAT_ID="-1001", TELEGRAM_TOPIC_ID="101")
            clients.append(first)
            first_thread = first._polling_thread
            assert first_thread is not None
            assert first_entered.wait(0.5)

            second = Telegram(TELEGRAM_TOKEN="dup-token", TELEGRAM_CHAT_ID="-1001", TELEGRAM_TOPIC_ID="202")
            clients.append(second)
            second_thread = second._polling_thread
            assert second_thread is not None
            assert second_entered.wait(0.5)

            # 旧实例收到停止信号，长轮询解除阻塞后线程立即退出，不再重复调用 getUpdates。
            assert bot1._polling_stop.is_set()
            assert first._polling_thread is None
            first_release.set()
            first_thread.join(timeout=1.0)
            assert not first_thread.is_alive()

            # 旧实例仍保留发送会话，同令牌多话题配置发消息不受影响。
            assert first.send_msg(title="", text="话题1")["success"]
            bot1.send_message.assert_called_once()

            # 自建 API_URL 的同令牌实例拥有独立轮询槽位，不会顶掉官方地址实例。
            other = Telegram(
                TELEGRAM_TOKEN="dup-token",
                TELEGRAM_CHAT_ID="-1002",
                API_URL="https://bot.local",
            )
            clients.append(other)
            assert other_entered.wait(0.5)
            assert not bot2._polling_stop.is_set()
            assert second_thread.is_alive()
    finally:
        first_release.set()
        second_release.set()
        other_release.set()
        for client in clients:
            client.stop()


def test_telegram_polling_takeover_handles_stop_error_and_concurrent_supersede() -> None:
    """
    旧实例停止轮询抛错不阻断新实例启动；接管过程中被更新实例抢占时不再拉起冗余线程。
    """
    failing_old = Telegram.__new__(Telegram)
    failing_old._polling_slot_key = Telegram._polling_key(None, "race-token")
    failing_old._polling_thread = None
    failing_old._bot = Mock()
    failing_old._bot.stop_polling.side_effect = RuntimeError("stop polling boom")

    slot_key = Telegram._polling_key(None, "race-token")
    with Telegram._polling_registry_lock:
        Telegram._active_pollers[slot_key] = failing_old

    winner = Telegram.__new__(Telegram)
    winner._polling_slot_key = slot_key
    winner._polling_thread = None
    winner._bot = None

    def supersede_during_handoff() -> None:
        """
        模拟在旧实例停止期间出现更新一代实例抢占槽位。
        """
        Telegram._stop_polling_only(failing_old)
        with Telegram._polling_registry_lock:
            Telegram._active_pollers[slot_key] = winner

    middle_bot = Mock()
    middle_bot.get_me.return_value = {"username": "race_bot"}
    middle_bot.stop_polling.return_value = True

    try:
        with patch.object(failing_old, "_stop_polling_only", side_effect=supersede_during_handoff), \
                patch("app.modules.telegram.telegram.TelegramBotApi", return_value=middle_bot):
            middle = Telegram(TELEGRAM_TOKEN="race-token", TELEGRAM_CHAT_ID="1")
        assert middle._polling_thread is None
        failing_old._bot.stop_polling.assert_called_once_with(0)
        middle.stop()
    finally:
        with Telegram._polling_registry_lock:
            Telegram._active_pollers.pop(slot_key, None)
