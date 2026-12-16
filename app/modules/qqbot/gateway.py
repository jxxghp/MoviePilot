"""
QQ 网关连接、心跳维护与消息转发。

接收单聊和群聊消息，由调用方回调转交统一消息入口。
"""

import json
import re
import threading
import time
from typing import Callable, List, Optional

import websocket

from app.runtime.log import logger

# QQ 开放平台规定第 25 位订阅群聊与单聊事件。
INTENT_GROUP_AND_C2C = 1 << 25

# 心跳 ACK 是连接存活的唯一判据；丢包或 NAT 超时后 send 仍可能成功，必须由看门狗兜底。
HEARTBEAT_ACK_TIMEOUT_MULTIPLIER = 1.5
HEARTBEAT_ACK_TIMEOUT_GRACE_SECONDS = 5.0
# 看门狗每秒检查一次；心跳间隔更短时按间隔唤醒，避免改变发送节奏。
HEARTBEAT_WATCHDOG_INTERVAL_SECONDS = 1.0
# 智能体交互选项回调前缀提取模式，单聊与群聊消息共用。
_CHOICE_CALLBACK_PATTERN = re.compile(
    r"(agent_interaction:choice:[\w\-]+:\d+|agent_choice:[\w\-]+:\d+)"
)


def _send_heartbeat_or_close(
    ws: websocket.WebSocketApp,
    config_name: str,
    sequence: Optional[int],
) -> bool:
    """
    向当前连接发送心跳帧，发送失败时主动关闭半开连接以触发外层重连。

    :param ws: 当前活动的 WebSocket 连接
    :param config_name: 配置名称，用于日志标识
    :param sequence: 最近收到的网关序号
    :return: 发送成功返回 True，发送异常并关闭连接返回 False
    """
    try:
        ws.send(json.dumps({"op": 1, "d": sequence}))
        logger.debug(f"[QQ Gateway:{config_name}] Heartbeat sent, seq={sequence}")
        return True
    except Exception as err:
        # send 失败代表链路已不可写，仅记录日志会让外层继续等待一个死连接。
        logger.warning(
            f"[QQ Gateway:{config_name}] Heartbeat send failed: {err}, "
            "closing connection"
        )
        ws.close()
        return False


def _dispatch_gateway_chat_event(
    event_type: str,
    data: dict[str, object],
    on_message_fn: Callable[[dict[str, object]], None],
    *,
    receive_group_context: bool = False,
) -> None:
    """
    将单聊或群聊网关事件规整为统一消息载荷并交给上层回调。

    群全量事件与原有交互事件共用 Intent，是否使用全量事件由当前 QQ 连接决定。

    :param event_type: QQ 单聊、群 @ 或群全量消息事件
    :param data: 网关事件正文
    :param on_message_fn: 上层消息处理回调
    :param receive_group_context: 当前 QQ 连接是否接收全量群消息
    """
    if event_type == "GROUP_MESSAGE_CREATE" and not receive_group_context:
        return
    raw_author = data.get("author")
    author = raw_author if isinstance(raw_author, dict) else {}
    raw_content = data.get("content")
    content = raw_content.strip() if isinstance(raw_content, str) else ""
    match = _CHOICE_CALLBACK_PATTERN.search(content) if event_type != "GROUP_MESSAGE_CREATE" else None
    if match:
        content = f"CALLBACK:{match.group(1)}"
    if event_type != "GROUP_MESSAGE_CREATE" and not content and not data.get("attachments"):
        return
    if event_type == "C2C_MESSAGE_CREATE":
        payload_author = {"user_openid": author.get("user_openid", "")}
        extra: dict[str, object] = {}
    else:
        payload_author = {"member_openid": author.get("member_openid", "")}
        extra = {"group_openid": data.get("group_openid", "")}
        if event_type == "GROUP_MESSAGE_CREATE":
            payload_author["bot"] = author.get("bot", False)
    on_message_fn({
        **data,
        "type": event_type,
        "content": content,
        "author": payload_author,
        "id": data.get("id", ""),
        **extra,
        "timestamp": data.get("timestamp", ""),
    })


def run_gateway(
    app_id: str,
    app_secret: str,
    config_name: str,
    get_token_fn: Callable[[str, str], str],
    get_gateway_url_fn: Callable[[str], str],
    on_message_fn: Callable[[dict[str, object]], None],
    stop_event: threading.Event,
    ws_holder: List[websocket.WebSocketApp],
    *,
    receive_group_context: bool = False,
) -> None:
    """
    在后台线程中运行 Gateway WebSocket 连接。

    :param app_id: QQ 机器人 AppID
    :param app_secret: QQ 机器人 AppSecret
    :param config_name: 配置名称，用于消息来源标识
    :param get_token_fn: 获取 access_token 的函数 (app_id, app_secret) -> token
    :param get_gateway_url_fn: 获取 gateway URL 的函数 (token) -> url
    :param on_message_fn: 收到消息时的回调 (payload_dict) -> None
    :param stop_event: 停止事件，set 时退出循环
    :param ws_holder: 调用方持有的单元素列表，存放当前 WebSocketApp，供 stop() 时 close 以打断 run_forever
    :param receive_group_context: 是否分发全量群消息，使用原有 GROUP_AND_C2C Intent
    """
    last_seq: Optional[int] = None
    last_ack_at = 0.0
    attempt = 0
    heartbeat_thread: Optional[threading.Thread] = None
    heartbeat_stop_event: Optional[threading.Event] = None
    heartbeat_epoch = 0
    heartbeat_state_lock = threading.Lock()
    heartbeat_replace_lock = threading.RLock()

    def heartbeat_loop(
        generation_epoch: int,
        generation_stop_event: threading.Event,
        interval_seconds: float,
        ws: websocket.WebSocketApp,
    ) -> None:
        """
        在当前连接代次内发送心跳，并监视 ACK 超时。

        发送节奏仍由 heartbeat_interval 决定；看门狗按秒级粒度检查最近一次
        Hello/ACK 的时间，连接处于半开状态时主动关闭以触发外层重连。

        :param generation_epoch: 心跳线程所属连接代次
        :param generation_stop_event: 当前代次的停止事件
        :param interval_seconds: 服务端下发的心跳间隔（秒）
        :param ws: 当前连接，超时或发送失败时会被关闭
        :return: 无返回值
        """
        wait_seconds = min(HEARTBEAT_WATCHDOG_INTERVAL_SECONDS, interval_seconds)
        next_heartbeat_at = time.monotonic() + interval_seconds
        while not generation_stop_event.wait(wait_seconds):
            if stop_event.is_set():
                return
            now = time.monotonic()
            with heartbeat_state_lock:
                if (
                    generation_epoch != heartbeat_epoch
                    or heartbeat_stop_event is not generation_stop_event
                ):
                    return
                sequence = last_seq
                ack_age = now - last_ack_at
            ack_timeout = (
                interval_seconds * HEARTBEAT_ACK_TIMEOUT_MULTIPLIER
                + HEARTBEAT_ACK_TIMEOUT_GRACE_SECONDS
            )
            if ack_age > ack_timeout:
                logger.warning(
                    f"[QQ Gateway:{config_name}] Heartbeat ACK timeout after "
                    f"{ack_age:.1f}s, closing connection"
                )
                ws.close()
                return
            if now < next_heartbeat_at:
                continue
            if not _send_heartbeat_or_close(ws, config_name, sequence):
                return
            next_heartbeat_at = now + interval_seconds

    def refresh_heartbeat_ack(ws: websocket.WebSocketApp) -> None:
        """
        用当前连接的 Hello 或心跳 ACK 刷新存活时间。

        只接受 ws_holder 中的当前连接，避免旧连接迟到的 ACK 延长新连接的看门狗期限。

        :param ws: 收到 Hello 或 ACK 的连接
        :return: 无返回值
        """
        nonlocal last_ack_at
        with heartbeat_state_lock:
            if ws_holder and ws_holder[0] is ws:
                last_ack_at = time.monotonic()

    def invalidate_heartbeat_generation() -> tuple[Optional[threading.Thread], int]:
        """
        锁内失效当前连接代次，并返回待等待的心跳线程与新代次编号。
        """
        nonlocal heartbeat_epoch
        with heartbeat_state_lock:
            heartbeat_epoch += 1
            current_thread = heartbeat_thread
            if heartbeat_stop_event is not None:
                heartbeat_stop_event.set()
            return current_thread, heartbeat_epoch

    def clear_heartbeat_generation(current_thread: Optional[threading.Thread]) -> None:
        """
        仅在快照仍是当前心跳线程且已经终止时清除其引用。
        """
        nonlocal heartbeat_thread, heartbeat_stop_event
        if current_thread is not None and current_thread.is_alive():
            return
        with heartbeat_state_lock:
            if heartbeat_thread is current_thread:
                heartbeat_thread = None
                heartbeat_stop_event = None

    def stop_heartbeat(*, wait: bool) -> None:
        """
        停止当前心跳；等待阶段不持有状态锁，避免阻塞 close 回调。
        """
        if wait:
            heartbeat_replace_lock.acquire()
        try:
            current_thread, _ = invalidate_heartbeat_generation()
            if (
                wait
                and current_thread is not None
                and current_thread.is_alive()
                and current_thread is not threading.current_thread()
            ):
                current_thread.join()
            clear_heartbeat_generation(current_thread)
        finally:
            if wait:
                heartbeat_replace_lock.release()

    def start_heartbeat(ws: websocket.WebSocketApp, interval_ms: int) -> None:
        """
        停止旧连接心跳后启动一个由网关线程统一回收的新心跳线程。
        """
        nonlocal heartbeat_thread, heartbeat_stop_event
        with heartbeat_replace_lock:
            current_thread, generation_epoch = invalidate_heartbeat_generation()
            if (
                current_thread is not None
                and current_thread.is_alive()
                and current_thread is not threading.current_thread()
            ):
                current_thread.join()
            clear_heartbeat_generation(current_thread)
            with heartbeat_state_lock:
                if (
                    generation_epoch != heartbeat_epoch
                    or stop_event.is_set()
                    or not ws_holder
                    or ws_holder[0] is not ws
                ):
                    return
                generation_stop_event = threading.Event()
                # 心跳是 Gateway 的常驻子线程，不占用进程共享 ThreadHelper；网关退出前统一等待其结束。
                generation_thread = threading.Thread(
                    target=heartbeat_loop,
                    args=(
                        generation_epoch,
                        generation_stop_event,
                        interval_ms / 1000.0,
                        ws,
                    ),
                    daemon=True,
                    name=f"qq-gateway-heartbeat-{config_name}",
                )
                heartbeat_stop_event = generation_stop_event
                heartbeat_thread = generation_thread
                generation_thread.start()

    def on_ws_message(ws: websocket.WebSocketApp, message: str) -> None:
        """
        处理当前 WebSocket 连接收到的 QQ Gateway 消息。

        :param ws: 当前收发消息的 WebSocket 连接
        :param message: 网关送达的 JSON 文本
        :return: 无返回值；有效消息交给上层回调
        """
        nonlocal last_seq, attempt
        try:
            payload = json.loads(message)
        except json.JSONDecodeError as err:
            logger.error(f"[QQ Gateway:{config_name}] Invalid JSON: {err}")
            return

        op = payload.get("op")
        d = payload.get("d")
        s = payload.get("s")
        t = payload.get("t")

        if s is not None:
            with heartbeat_state_lock:
                last_seq = s

        logger.debug(f"[QQ Gateway:{config_name}] op={op} t={t}")

        # 服务端握手消息包含心跳间隔，单位毫秒。
        if op == 10:
            heartbeat_interval_ms = d.get("heartbeat_interval", 30000)
            logger.info(f"[QQ Gateway:{config_name}] Hello received, heartbeat_interval={heartbeat_interval_ms}")
            # Hello 建立初始存活基准，等待首个心跳 ACK 继续续期。
            refresh_heartbeat_ack(ws)

            # 每次连接重新认证，不恢复上一次会话。
            identify = {
                "op": 2,
                "d": {
                    "token": f"QQBot {token}",
                    "intents": INTENT_GROUP_AND_C2C,
                    "shard": [0, 1],
                },
            }
            ws.send(json.dumps(identify))
            logger.info(f"[QQ Gateway:{config_name}] Identify sent")

            start_heartbeat(ws, heartbeat_interval_ms)

        elif op == 11:
            # 心跳 ACK 无业务数据，只用于续期连接存活时间。
            refresh_heartbeat_ack(ws)

        elif op == 0:
            if t == "READY":
                attempt = 0
                session_id = d.get("session_id", "")
                logger.info(f"[QQ Gateway:{config_name}] 连接成功 Ready, session_id={session_id}")
            elif t == "RESUMED":
                attempt = 0
                logger.info(f"[QQ Gateway:{config_name}] 连接成功 Session resumed")
            elif t in ("C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
                _dispatch_gateway_chat_event(t, d, on_message_fn, receive_group_context=receive_group_context)

        elif op == 7:
            logger.info(f"[QQ Gateway:{config_name}] Reconnect requested")
            # run_forever 只有退出后外层才会重连，不能仅记录服务端指令。
            ws.close()

        elif op == 9:
            logger.warning(f"[QQ Gateway:{config_name}] Invalid session")
            ws.close()

    def on_ws_error(_: websocket.WebSocketApp, error: object) -> None:
        """
        记录当前 WebSocket 连接上报的错误。

        :param _: 触发错误的 WebSocket 连接
        :param error: 客户端报告的异常或错误信息
        :return: 无返回值
        """
        logger.error(f"[QQ Gateway:{config_name}] WebSocket error: {error}")

    def on_ws_close(
        ws: websocket.WebSocketApp,
        close_status_code: int | None,
        close_msg: str | None,
    ) -> None:
        """
        失效当前连接及其心跳代次，但不在回调线程等待。

        :param ws: 已关闭的 WebSocket 连接
        :param close_status_code: 服务端关闭码；异常断开时可能缺失
        :param close_msg: 服务端关闭原因；异常断开时可能缺失
        :return: 无返回值
        """
        logger.info(f"[QQ Gateway:{config_name}] WebSocket closed: {close_status_code} {close_msg}")
        # close 回调可能由 stop() 调用线程触发，只发信号，统一由 Gateway 线程等待终态。
        with heartbeat_state_lock:
            is_current_connection = bool(ws_holder and ws_holder[0] is ws)
            if is_current_connection:
                ws_holder.clear()
        if is_current_connection:
            stop_heartbeat(wait=False)

    reconnect_delays = [1, 2, 5, 10, 30, 60]

    try:
        while not stop_event.is_set():
            try:
                token = get_token_fn(app_id, app_secret)
                gateway_url = get_gateway_url_fn(token)
                logger.info(f"[QQ Gateway:{config_name}] Connecting to {gateway_url[:60]}...")

                ws = websocket.WebSocketApp(
                    gateway_url,
                    on_message=on_ws_message,
                    on_error=on_ws_error,
                    on_close=on_ws_close,
                )
                with heartbeat_state_lock:
                    # 当前每次都重新认证，不能携带上一会话的心跳序号与确认时间。
                    last_seq = None
                    last_ack_at = 0.0
                    ws_holder.clear()
                    ws_holder.append(ws)

                # websocket-client 的 run_forever 会阻塞；QQ 协议使用自定义心跳，不启用 ping。
                try:
                    ws.run_forever(
                        ping_interval=None,
                        ping_timeout=None,
                        skip_utf8_validation=True,
                    )
                finally:
                    # 旧连接的心跳必须先终止，下一轮重连才能启动新的心跳线程。
                    stop_heartbeat(wait=True)

            except Exception as err:
                logger.error(f"[QQ Gateway:{config_name}] Connection error: {err}")

            if stop_event.is_set():
                break

            delay = reconnect_delays[min(attempt, len(reconnect_delays) - 1)]
            attempt += 1
            logger.info(
                f"[QQ Gateway:{config_name}] Reconnecting in {delay}s (attempt {attempt})"
            )
            for _ in range(delay * 10):
                if stop_event.is_set():
                    break
                time.sleep(0.1)
    finally:
        stop_heartbeat(wait=True)
        logger.info(f"[QQ Gateway:{config_name}] Gateway thread stopped")
