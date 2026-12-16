"""
验证 QQ Gateway 重连与 HTTP 主动通知的独立生命周期。
"""

import json
import threading
from unittest.mock import Mock

import pytest

from app.modules.qqbot import gateway, qqbot
from app.modules.qqbot.module import QQBotModule
from app.schemas.system import NotificationConf


@pytest.mark.parametrize("opcode", [7, 9])
@pytest.mark.parametrize("ready_event", ["READY", "RESUMED"])
def test_gateway_reconnect_restores_dispatch_and_resets_backoff(
    monkeypatch: pytest.MonkeyPatch, opcode: int, ready_event: str,
) -> None:
    """
    服务端重连指令必须退出旧连接，成功鉴权后恢复短退避及入站派发。
    """
    stop_event = threading.Event()
    sockets = []
    sleeps = []
    received = Mock()
    token = Mock(return_value="token")
    heartbeat_sequences = []

    def build_websocket(_url, **callbacks):
        """
        用四轮连接覆盖成功、鉴权前失败和再次成功后的重连。
        """
        ws = Mock()
        sockets.append(ws)
        index = len(sockets)
        heartbeat_received = threading.Event()

        def send(message):
            """
            记录新连接的首个心跳，检查旧会话序号不会泄漏。
            """
            payload = json.loads(message)
            if payload["op"] == 1:
                if not heartbeat_received.is_set():
                    heartbeat_sequences.append(payload["d"])
                heartbeat_received.set()

        ws.send.side_effect = send

        def run_forever(**_kwargs):
            """
            模拟完整协议回调，不连接真实 QQ 服务。
            """
            callbacks["on_message"](ws, json.dumps({
                "op": 10, "d": {"heartbeat_interval": 1},
            }))
            assert heartbeat_received.wait(1)
            if index != 2:
                callbacks["on_message"](ws, json.dumps({
                    "op": 0, "t": ready_event, "s": 42,
                    "d": {"session_id": "session"},
                }))
            if index < 4:
                callbacks["on_message"](ws, json.dumps({"op": opcode}))
                ws.close.assert_called_once()
                callbacks["on_close"](ws, 1000, "reconnect")
            else:
                callbacks["on_message"](ws, json.dumps({
                    "op": 0, "t": "C2C_MESSAGE_CREATE", "s": 43,
                    "d": {"id": "message", "content": "hello",
                          "author": {"user_openid": "user"}},
                }))
                stop_event.set()

        ws.run_forever.side_effect = run_forever
        return ws

    monkeypatch.setattr(gateway.websocket, "WebSocketApp", build_websocket)
    monkeypatch.setattr(gateway.time, "sleep", sleeps.append)
    gateway.run_gateway(
        "app", "secret", "test", token,
        lambda _token: "wss://gateway.test", received, stop_event, [],
    )

    assert len(sockets) == token.call_count == 4
    # 第一轮成功后 1 秒，鉴权前失败后 2 秒，第三轮成功后恢复为 1 秒。
    assert sleeps == [0.1] * 40
    assert heartbeat_sequences == [None] * 4
    received.assert_called_once_with({
        "type": "C2C_MESSAGE_CREATE", "content": "hello",
        "author": {"user_openid": "user"}, "id": "message", "timestamp": "",
    })
    for ws in sockets:
        assert json.loads(ws.send.call_args_list[0].args[0])["op"] == 2


def test_gateway_heartbeat_watchdog_reconnects_without_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    心跳持续收不到 ACK 时必须关闭半开连接，重连收到 ACK 后保持连接。
    """
    # 缩短宽限期，使测试覆盖真实的线程等待逻辑而不依赖数秒级超时。
    monkeypatch.setattr(gateway, "HEARTBEAT_ACK_TIMEOUT_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(gateway.time, "sleep", lambda _seconds: None)
    stop_event = threading.Event()
    sockets = []
    acked_sequences = []

    def build_websocket(_url, **callbacks):
        """
        第一轮连接只握手不应答，第二轮逐个心跳回复 op=11。
        """
        ws = Mock()
        sockets.append(ws)
        index = len(sockets)
        closed = threading.Event()
        ws.close.side_effect = closed.set

        def send(message):
            """
            模拟服务端 ACK；第一轮不回复以触发看门狗。
            """
            payload = json.loads(message)
            if payload["op"] != 1 or index == 1:
                return
            acked_sequences.append(payload["d"])
            callbacks["on_message"](ws, json.dumps({"op": 11}))
            if len(acked_sequences) >= 2:
                stop_event.set()

        ws.send.side_effect = send

        def run_forever(**_kwargs):
            """
            只模拟协议回调；关闭后的退出由心跳线程触发。
            """
            callbacks["on_message"](ws, json.dumps({
                "op": 10, "d": {"heartbeat_interval": 50},
            }))
            if index == 1:
                assert closed.wait(5)
                callbacks["on_close"](ws, None, None)
            else:
                assert stop_event.wait(5)

        ws.run_forever.side_effect = run_forever
        return ws

    monkeypatch.setattr(gateway.websocket, "WebSocketApp", build_websocket)
    gateway.run_gateway(
        "app", "secret", "test", Mock(return_value="token"),
        lambda _token: "wss://gateway.test", Mock(), stop_event, [],
    )

    assert len(sockets) == 2
    assert sockets[0].close.call_count == 1
    assert sockets[1].close.call_count == 0
    assert len(acked_sequences) == 2


def test_gateway_heartbeat_send_failure_reconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    心跳发送异常必须关闭连接并进入重连，而不是只记录调试日志。
    """
    monkeypatch.setattr(gateway.time, "sleep", lambda _seconds: None)
    stop_event = threading.Event()
    sockets = []

    def build_websocket(_url, **callbacks):
        """
        第一轮心跳发送失败，第二轮正常发送后结束网关。
        """
        ws = Mock()
        sockets.append(ws)
        index = len(sockets)
        closed = threading.Event()
        ws.close.side_effect = closed.set

        def send(message):
            """
            第一轮连接模拟写失败，第二轮收到心跳后停止。
            """
            payload = json.loads(message)
            if payload["op"] != 1:
                return
            if index == 1:
                raise OSError("socket closed")
            stop_event.set()

        ws.send.side_effect = send

        def run_forever(**_kwargs):
            """
            按协议先握手，再由心跳线程推进连接生命周期。
            """
            callbacks["on_message"](ws, json.dumps({
                "op": 10, "d": {"heartbeat_interval": 50},
            }))
            if index == 1:
                assert closed.wait(5)
                callbacks["on_close"](ws, None, None)
            else:
                assert stop_event.wait(5)

        ws.run_forever.side_effect = run_forever
        return ws

    monkeypatch.setattr(gateway.websocket, "WebSocketApp", build_websocket)
    gateway.run_gateway(
        "app", "secret", "test", Mock(return_value="token"),
        lambda _token: "wss://gateway.test", Mock(), stop_event, [],
    )

    assert len(sockets) == 2
    assert sockets[0].close.call_count == 1


@pytest.mark.parametrize("is_group", [False, True])
@pytest.mark.parametrize("interaction_enabled", [False, True])
def test_proactive_notification_does_not_depend_on_gateway(
    monkeypatch: pytest.MonkeyPatch, is_group: bool, interaction_enabled: bool,
) -> None:
    """
    通过模块配置控制网关启动，两个模式均能通过 HTTP 向用户或群主动通知。
    """
    start_gateway = Mock()
    monkeypatch.setattr(qqbot.QQBot, "_start_gateway", start_gateway)
    monkeypatch.setattr(qqbot.QQBot, "_load_known_targets", Mock())
    conf = NotificationConf(name="qq", type="qqbot", interaction_enabled=interaction_enabled, config={
        "QQ_APP_ID": "app", "QQ_APP_SECRET": "secret",
        "QQ_OPENID": None if is_group else "user", "QQ_GROUP_OPENID": "group" if is_group else None,
    })
    module = QQBotModule()
    monkeypatch.setattr(module, "get_configs", lambda: {conf.name: conf})
    module.init_module()
    client = module.get_instance(conf.name)
    assert client is not None
    send = Mock(return_value={"id": "sent"})
    monkeypatch.setattr(qqbot, "get_access_token", Mock(return_value="token"))
    monkeypatch.setattr(
        qqbot,
        "send_proactive_group_message" if is_group else "send_proactive_c2c_message",
        send,
    )

    assert client.send_msg(title="入库通知", text="整理完成") is True
    assert send.call_args.args[:2] == ("token", "group" if is_group else "user")
    assert start_gateway.call_count == int(interaction_enabled)
    assert module.stop() is True


@pytest.mark.parametrize("context_enabled", [None, False, True])
def test_qq_group_context_requires_opt_in_and_authenticated_mention(monkeypatch, context_enabled):
    """
    普通消息只更新启用连接的同群窗口，@ 事件保留正文和发言人并使用到达时的快照。
    """
    monkeypatch.setattr(qqbot.QQBot, "_load_known_targets", Mock())
    save_targets = Mock()
    monkeypatch.setattr(qqbot.QQBot, "_save_known_targets", save_targets)
    config = {"QQ_APP_ID": "app", "QQ_APP_SECRET": "secret"}
    if context_enabled is not None:
        config["QQ_GROUP_CONTEXT"] = context_enabled
    conf = NotificationConf(name="qq", type="qqbot", config=config)
    client = qqbot.QQBot(name=conf.name, start_gateway=False, **config)
    forwarded = Mock(return_value=True)
    monkeypatch.setattr(client, "_forward_to_message_chain", forwarded)
    module = QQBotModule()
    monkeypatch.setattr(module, "get_config", lambda _source: conf)
    monkeypatch.setattr(module, "get_instance", lambda _source: client)

    def event(msg_id, text, group="room", event_type="GROUP_MESSAGE_CREATE"):
        """
        模拟 QQ Gateway 提交根字段及与 @ 事件相同的消息 ID。
        """
        gateway._dispatch_gateway_chat_event(event_type, {
            "id": msg_id, "content": text, "group_openid": group,
            "author": {"member_openid": "speaker"},
        }, client._on_gateway_message, receive_group_context=True)

    event("earlier", "/ai agent_choice:example:1")
    event("earlier", "/ai agent_choice:example:1")
    event("other", "另一个群", group="other-room")
    event("rich", "", group="rich-room")
    event("mention", "全量事件里的当前 @ 原文")
    forwarded.assert_not_called()
    targets = set(client._get_broadcast_targets())
    assert targets == ({("room", True), ("other-room", True), ("rich-room", True)} if context_enabled else set())
    assert save_targets.call_count == (3 if context_enabled else 0)

    event("mention", "刚才聊的是什么？", event_type="GROUP_AT_MESSAGE_CREATE")
    event("mention", "刚才聊的是什么？", event_type="GROUP_AT_MESSAGE_CREATE")
    event("later", "随后才收到的消息")
    forwarded.assert_called_once()
    raw = json.dumps(forwarded.call_args.args[0]).encode()
    untrusted = module.message_parser("qq", raw, None, {})
    parsed = module.message_parser("qq", raw, None, {"_authenticated_sdk": True})
    assert untrusted is not None and untrusted._conversation_context == ()
    assert parsed is not None
    assert parsed.text == "刚才聊的是什么？"
    assert parsed.userid == "speaker"
    assert parsed.chat_id == "group:room"
    assert parsed._conversation_context == (("/ai agent_choice:example:1",) if context_enabled else ())
    assert "_conversation_context" not in parsed.model_dump()
    assert client.take_group_context("room", "mention") == ()


def test_qq_group_context_retains_only_recent_bounded_text(monkeypatch):
    """
    群窗口丢弃过期文本及机器人发言，并限制同群条数和单条字符数。
    """
    monkeypatch.setattr(qqbot.QQBot, "_load_known_targets", Mock())
    monkeypatch.setattr(qqbot.QQBot, "_save_known_targets", Mock())
    monkeypatch.setattr(qqbot, "monotonic", now := Mock(return_value=0))
    client = qqbot.QQBot("app", "secret", start_gateway=False, QQ_GROUP_CONTEXT=True)
    monkeypatch.setattr(client, "_forward_to_message_chain", Mock(return_value=True))

    passive = {"type": "GROUP_MESSAGE_CREATE", "group_openid": "room", "author": {"member_openid": "speaker"}}
    client._on_gateway_message({**passive, "id": "expired", "content": "过期"})
    now.return_value = 300
    mention = {"type": "GROUP_AT_MESSAGE_CREATE", "group_openid": "room", "id": "first-mention"}
    client._on_gateway_message(mention)
    assert client.take_group_context("room", "first-mention") == ()

    for sequence in range(12):
        client._on_gateway_message({**passive, "id": str(sequence), "content": f"群聊 {sequence}"})
    client._on_gateway_message({**passive, "id": "bot", "content": "机器人", "author": {"bot": True}})
    client._on_gateway_message({**passive, "id": "long", "content": "长" * 320})
    client._on_gateway_message({**mention, "id": "second-mention"})
    assert client.take_group_context("room", "second-mention") == (
        *(f"群聊 {sequence}" for sequence in range(3, 12)), "长" * 300,
    )
