"""
WebAgent 主运行流和运行中补充消息的展示桥接。
"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from typing import Any, AsyncIterator, Awaitable, Callable, Coroutine, Optional, cast

from app.agent.steering import SteeringMessage
from app.application import agent as agent_application
from app.application.messaging.interaction.agent import agent_interaction_manager
from app.runtime.log import logger
from app.runtime.stop import runtime_stop_state
from app.runtime.thread import ThreadHelper
from app.schemas.message import Message
from app.schemas.types import NotificationChannel, ReplyMode


@dataclass(frozen=True, slots=True)
class WebAgentStreamDependencies:
    """
    注入 WebAgent 流所需的展示、事件和后台任务能力，避免模块相互导入。

    :param event_publisher_factory: 创建当前事件流使用的发布器
    :param bind_user_session: 接收用户标识和会话标识，维护用户的活动会话绑定
    :param apply_display_event: 把一个流事件合并到可持久化的展示消息对象
    :param build_display_message: 按角色、正文和附件创建展示消息
    :param build_input_attachments: 把图片、音频和文件引用转换为展示附件
    :param build_message_events_async: 把渠道消息异步转换为 WebAgent 展示事件列表
    :param save_display_snapshot: 异步保存当前用户会话的展示消息快照
    :param split_output: 把助手输出文本拆为按序展示的消息片段
    :param create_background_task: 将协程交给宿主管理并返回后台任务
    :param source: 本次会话使用的 WebAgent 来源标识
    :param heartbeat_seconds: 事件流空闲时发送心跳的间隔，单位为秒
    :param commit_history_turns: 版本 2 多轮次原子提交回调，旧版调用可省略
    """

    event_publisher_factory: Callable[[], Any]
    bind_user_session: Callable[[str, str], None]
    apply_display_event: Callable[[dict[str, Any], dict[str, Any]], None]
    build_display_message: Callable[..., dict[str, Any]]
    build_input_attachments: Callable[..., list[dict[str, Any]]]
    build_message_events_async: Callable[[Message], Awaitable[list[dict[str, Any]]]]
    save_display_snapshot: Callable[..., Awaitable[None]]
    split_output: Callable[[str], list[dict[str, Any]]]
    create_background_task: Callable[
        [Coroutine[Any, Any, object]], asyncio.Task[object]
    ]
    source: str
    heartbeat_seconds: float
    commit_history_turns: Optional[Callable[..., Awaitable[Any]]] = None


async def submit_web_agent_steering(
    *,
    manager: Any,
    session_id: str,
    user_id: str,
    prompt: str,
    images: list[str],
    files: list[dict[str, Any]],
    audio_refs: list[str],
    history_turn: Any = None,
) -> Optional[SteeringMessage]:
    """
    把活动 WebAgent 的补充输入提交到会话队列；无活动运行时返回 None。

    轮次上下文随队列消息传给原运行，只有实际应用的补充输入才进入最终提交。

    :param manager: 当前 Agent 会话管理器
    :param session_id: 规范服务端会话标识
    :param user_id: 当前认证用户标识
    :param prompt: 补充输入正文
    :param images: 图片引用列表
    :param files: 普通文件元数据列表
    :param audio_refs: 音频附件引用列表
    :param history_turn: 版本 2 轮次上下文；旧版调用为 None
    :return: 成功排队的消息；管理器不支持补充输入或当前没有活动运行时为 None
    """
    steering_files = [file for file in files if str(file.get("ref") or "") not in set(audio_refs)]
    steering_files.extend({"ref": audio_ref, "mime_type": "audio/*"} for audio_ref in audio_refs)
    submit = getattr(manager, "submit_steering_message", None)
    if not callable(submit):
        return None
    extra: dict[str, Any] = {}
    if history_turn is not None:
        extra["history_turn"] = {
            "client_turn_id": history_turn.client_turn_id,
            "request_digest": history_turn.request_digest,
            "turn_event": dict(history_turn.turn_event),
        }
    return cast(
        Optional[SteeringMessage],
        await submit(
            session_id=session_id,
            user_id=user_id,
            message=prompt,
            images=images,
            files=steering_files or None,
            **extra,
        ),
    )


def _build_steering_ack_stream(
    *,
    session_id: str,
    message: SteeringMessage,
    history_turn: Any = None,
) -> AsyncIterator[dict[str, Any]]:
    """
    为运行中补充消息返回短 ACK 流，不创建第二个助手展示气泡。

    版本 2 回执与补充消息身份一同返回；ACK 只确认排队，不表示消息已应用。

    :param session_id: 规范服务端会话标识
    :param message: 已成功排队的补充消息
    :param history_turn: 版本 2 轮次上下文；旧版调用为 None
    :return: 按序产出 start、steering 与 done 事件的异步迭代器
    """

    async def event_generator() -> AsyncIterator[dict[str, Any]]:
        """
        按统一 WebAgent SSE 协议报告已排队的消息 ID。
        """
        start_event: dict[str, Any] = {"type": "start", "session_id": session_id}
        steering_event: dict[str, Any] = {
            "type": "steering",
            "status": "queued",
            "message_id": message.message_id,
            "content": message.text,
        }
        if history_turn is not None:
            start_event["turn"] = dict(history_turn.turn_event)
            steering_event["turn"] = dict(history_turn.turn_event)
        yield start_event
        yield steering_event
        yield {"type": "done"}

    return event_generator()


def _publish_web_agent_protected_output(
    event_publisher: Any,
    content: str,
) -> bool:
    """
    发布不进入普通展示快照的敏感交互结果。
    """
    return bool(event_publisher.publish({"type": "interaction-protected", "content": content}))


def _attach_assistant_message_id(
    event: dict[str, Any],
    assistant_message_ref: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """
    为主流展示事件附加产生它的助手消息身份。
    """
    if event.get("assistant_message_id"):
        return event
    assistant_message_id = assistant_message_ref["message"].get("id")
    if not assistant_message_id:
        return event
    return {**event, "assistant_message_id": assistant_message_id}


def _build_web_agent_steering_callback(
    *,
    display_messages: list[dict[str, Any]],
    assistant_message_ref: dict[str, dict[str, Any]],
    event_publisher: Any,
    build_display_message: Callable[..., dict[str, Any]],
    build_input_attachments: Callable[..., list[dict[str, Any]]],
    turn_groups: Optional[list[tuple[str, str, list[dict[str, Any]]]]] = None,
) -> Callable[[SteeringMessage, str], None]:
    """
    构造运行中补充消息的应用回调，并同步展示快照与 SSE 时间线。

    应用事件按消息身份插入实际助手边界；版本 2 分组只包含本次输入及其续答段。

    :param display_messages: 当前运行的有序展示消息列表
    :param assistant_message_ref: 当前助手消息的可替换引用
    :param event_publisher: 向原运行事件流发布应用事件的发布器
    :param build_display_message: 创建用户或助手展示消息的工厂
    :param build_input_attachments: 规范化输入附件的工厂
    :param turn_groups: 版本 2 提交映射分组；旧版调用为 None
    :return: 接受 SteeringMessage 和应用状态并更新展示的同步回调
    """

    def steering_status_callback(message: SteeringMessage, status: str) -> None:
        """
        把补充消息应用状态投影到当前助手流的真实边界。
        """
        if status != "applied":
            return
        assistant_message = assistant_message_ref["message"]
        assistant_message["status"] = "done"
        display_message = build_display_message(
            role="user",
            content=message.text,
            attachments=build_input_attachments(
                images=list(message.images),
                files=list(message.files),
                audio_refs=[],
            ),
        )
        display_message["steering_message_id"] = message.message_id
        # 应用点是消息流中的真实边界：先收口前一段助手输出，再插入用户消息，
        # 最后创建承接后续工具和文本的新助手气泡。
        # 用对象身份定位当前助手段；字典内容可能暂时相同，不能用值相等误选历史段。
        assistant_index = next(
            (index for index, item in enumerate(display_messages) if item is assistant_message),
            -1,
        )
        if assistant_index < 0:
            logger.warning("WebAgent steering 应用时未找到当前助手展示段: %s", message.message_id)
            return
        display_messages.insert(assistant_index + 1, display_message)
        continuation = build_display_message(role="assistant", status="streaming")
        display_messages.insert(assistant_index + 2, continuation)
        assistant_message_ref["message"] = continuation
        steering_event: dict[str, Any] = {
            "type": "steering",
            "status": "applied",
            "message_id": message.message_id,
            "content": message.text,
            "display_message": display_message,
            "assistant_message_id": assistant_message.get("id"),
            "continuation_message_id": continuation.get("id"),
        }
        steering_turn = getattr(message, "history_turn", None)
        if isinstance(steering_turn, dict):
            if turn_groups is not None:
                turn_groups.append((
                    str(steering_turn["client_turn_id"]),
                    str(steering_turn["request_digest"]),
                    [display_message, continuation],
                ))
            turn_payload = dict(steering_turn["turn_event"])
            if display_message.get("id"):
                turn_payload["input_message_id"] = str(display_message["id"])
            steering_event["turn"] = turn_payload
        elif turn_groups:
            # 无独立 v2 轮次的旧版补充输入仍归属主运行展示集合。
            turn_groups[0][2].extend((display_message, continuation))
        event_publisher.publish(steering_event)

    return steering_status_callback


def _build_web_agent_message_callback(
    *,
    assistant_message_ref: dict[str, dict[str, Any]],
    event_publisher: Any,
    build_message_events_async: Callable[[Message], Awaitable[list[dict[str, Any]]]],
    apply_display_event: Callable[[dict[str, Any], dict[str, Any]], None],
) -> Callable[[Message], Awaitable[None]]:
    """
    构造 Agent 主动消息的 Web 展示回调。
    """

    async def message_callback(message: Message) -> None:
        """
        接收 Agent 工具主动发送的 Web 通知。
        """
        for item in await build_message_events_async(message):
            display_event = _attach_assistant_message_id(item, assistant_message_ref)
            apply_display_event(display_event, assistant_message_ref["message"])
            event_publisher.publish(display_event)

    return message_callback


def _build_web_agent_output_callback(
    *,
    assistant_message_ref: dict[str, dict[str, Any]],
    event_publisher: Any,
    split_output: Callable[[str], list[dict[str, Any]]],
    apply_display_event: Callable[[dict[str, Any], dict[str, Any]], None],
) -> Callable[[str], None]:
    """
    构造 Agent 文本增量的 Web 展示回调。
    """

    def output_callback(delta: str) -> None:
        """
        接收 Agent 文本增量并投影为展示事件。
        """
        for item in split_output(delta):
            display_event = _attach_assistant_message_id(item, assistant_message_ref)
            apply_display_event(display_event, assistant_message_ref["message"])
            event_publisher.publish(display_event)

    return output_callback


def _build_web_agent_tool_event_callback(
    *,
    assistant_message_ref: dict[str, dict[str, Any]],
    event_publisher: Any,
    apply_display_event: Callable[[dict[str, Any], dict[str, Any]], None],
) -> Callable[[dict[str, Any]], None]:
    """
    构造结构化工具生命周期回调，确保快照与 SSE 使用同一事件顺序。
    """
    tool_messages: dict[str, dict[str, Any]] = {}

    def tool_event_callback(event: dict[str, Any]) -> None:
        """
        投影工具开始、完成和失败事件。
        """
        tool_id = str(event.get("tool_id") or event.get("tool_call_id") or "")
        target = tool_messages.setdefault(tool_id, assistant_message_ref["message"]) if tool_id else assistant_message_ref["message"]
        display_event = _attach_assistant_message_id(event, {"message": target})
        if tool_id and target.get("id"):
            display_event = {**display_event, "assistant_message_id": target["id"]}
        apply_display_event(display_event, target)
        event_publisher.publish(display_event)

    return tool_event_callback


def _build_web_agent_files(command: Any) -> list[dict[str, Any]]:
    """
    把 WebAgent 命令中的普通文件和音频引用整理成 Agent 输入。
    """
    audio_refs = {str(audio_ref) for audio_ref in command.audio_refs}
    files = [file for file in command.files if str(file.get("ref") or "") not in audio_refs]
    files.extend({"ref": audio_ref, "mime_type": "audio/*"} for audio_ref in command.audio_refs)
    return files


def _finish_web_agent_display_messages(
    messages: list[dict[str, Any]],
    apply_display_event: Callable[[dict[str, Any], dict[str, Any]], None],
) -> None:
    """
    主运行终止时收口本轮所有助手段，保留工具已报告的终态。
    """
    for message in messages:
        if message.get("role") == "assistant":
            apply_display_event({"type": "done"}, message)


async def _prepare_web_agent_run(command: Any, current_user: Any, session_id: str) -> tuple[Any, Any, bool]:
    """
    确认执行服务和 Agent 工厂就绪后，才领取本次选择。
    """
    manager = agent_application.get_running_agent_manager()
    if manager is None:
        raise RuntimeError("智能助手服务尚未就绪，请稍后重试。")
    agent_factory = await ThreadHelper().run(agent_application.get_web_agent_type)
    if agent_application.get_running_agent_manager() is not manager:
        raise RuntimeError("智能助手服务尚未就绪，请稍后重试。")
    choice_id = str((command.choice_selection or {}).get("choice_id") or "")
    if choice_id and agent_interaction_manager.claim_web_choice(choice_id, str(current_user.id), session_id) is None:
        raise RuntimeError("该选择已领取执行")
    return manager, agent_factory, bool(choice_id)


def _build_main_start_event(
    *,
    session_id: str,
    assistant_message_id: Any,
    history_turn: Any,
    is_secret_confirmation_control: bool,
    input_message_id: Optional[str],
) -> dict[str, Any]:
    """
    构造主流 start 事件，并在版本 2 普通轮次上附加准入回执与输入消息绑定。

    :param session_id: 规范服务端会话标识
    :param assistant_message_id: 当前助手展示段 ID
    :param history_turn: 版本 2 轮次准入上下文
    :param is_secret_confirmation_control: 是否为敏感确认控制帧
    :param input_message_id: 本轮用户展示消息 ID
    :return: 完整 start 事件字典
    """
    start_event: dict[str, Any] = {
        "type": "start",
        "session_id": session_id,
        # 让前端把本地占位助手段绑定到服务端展示段，后续 steering
        # 应用事件即可按稳定 ID 定位真实消息边界。
        "assistant_message_id": assistant_message_id,
    }
    if history_turn is not None and not is_secret_confirmation_control:
        turn_payload = dict(history_turn.turn_event)
        if input_message_id:
            turn_payload["input_message_id"] = input_message_id
        start_event["turn"] = turn_payload
    return start_event


async def _persist_agent_run_messages(
    *,
    session_id: str,
    current_user: Any,
    command: Any,
    display_messages: list[dict[str, Any]],
    service: Any,
    persistence: Any,
    dependencies: WebAgentStreamDependencies,
    history_turn: Any,
    turn_groups: Optional[list[tuple[str, str, list[dict[str, Any]]]]],
) -> None:
    """
    根据协议版本选择单事务多轮次原子提交或旧版追加快照保存。

    :param session_id: 规范服务端会话标识
    :param current_user: 当前可信登录用户
    :param command: 本次流式命令对象
    :param display_messages: 本次运行产生的有序展示消息
    :param service: 会话查询服务
    :param persistence: 共享持久化服务
    :param dependencies: 流式展示依赖集合
    :param history_turn: 版本 2 主轮次准入上下文
    :param turn_groups: 主轮次及已应用补充消息对应的提交分组
    """
    if history_turn is not None and turn_groups and dependencies.commit_history_turns is not None:
        await dependencies.commit_history_turns(
            persistence=persistence,
            version=history_turn.version,
            turn_groups=turn_groups,
            messages=display_messages,
        )
        return
    await dependencies.save_display_snapshot(
        session_id=session_id,
        current_user=current_user,
        messages=display_messages,
        client_session_id=command.session_id or session_id,
        service=service,
        persistence=persistence,
        append=True,
    )


def _build_web_agent_event_generator(
    *,
    command: Any,
    current_user: Any,
    session_id: str,
    prompt: str,
    display_messages: list[dict[str, Any]],
    assistant_message_ref: dict[str, dict[str, Any]],
    has_audio_input: bool,
    is_secret_confirmation_control: bool,
    protected_transport_supported: bool,
    service: Any,
    persistence: Any,
    is_disconnected: Callable[[], Awaitable[bool]],
    dependencies: WebAgentStreamDependencies,
    event_publisher: Any,
    output_callback: Callable[[str], None],
    tool_event_callback: Callable[[dict[str, Any]], None],
    message_callback: Callable[[Message], Awaitable[None]],
    protected_output_callback: Callable[[str], bool],
    steering_status_callback: Callable[[SteeringMessage, str], None],
    history_turn: Any = None,
    turn_groups: Optional[list[tuple[str, str, list[dict[str, Any]]]]] = None,
    input_message_id: Optional[str] = None,
) -> AsyncIterator[dict[str, Any]]:
    """
    构造后台 Agent 任务并按断线与终态语义消费展示事件。

    客户端断线时保留后台执行；最终展示与各输入回执在同一版本提交。

    :param history_turn: 主轮次准入上下文；敏感控制帧和旧版请求为 None
    :param turn_groups: 主轮次及已应用补充输入的消息归属映射
    :param input_message_id: 本轮用户展示身份；未展示输入时为 None
    :return: 依序产出 Agent 展示事件的异步迭代器
    """
    files = _build_web_agent_files(command)

    async def run_agent() -> None:
        """
        后台执行 Agent，并在完成后持久化展示快照。
        """
        choice_id = str((command.choice_selection or {}).get("choice_id") or "")
        choice_claimed = False
        try:
            runtime_manager, agent_factory, choice_claimed = await _prepare_web_agent_run(command, current_user, session_id)
            await runtime_manager.process_message(
                session_id=session_id,
                user_id=str(current_user.id),
                message=prompt,
                images=command.images,
                files=files or None,
                has_audio_input=has_audio_input,
                channel=NotificationChannel.WebAgent.value,
                source=dependencies.source,
                username=current_user.name,
                reply_mode=ReplyMode.CAPTURE_ONLY,
                allow_message_tools=True,
                output_callback=output_callback,
                tool_event_callback=tool_event_callback,
                protected_output_callback=(protected_output_callback if protected_transport_supported else None),
                message_callback=message_callback,
                steering_status_callback=steering_status_callback,
                agent_factory=agent_factory,
                wait_for_completion=True,
            )
        except asyncio.CancelledError:
            # 显式停止会话沿用正常终止语义；服务关闭由 manager 的稳定异常分支处理。
            pass
        except Exception as err:
            if choice_claimed and getattr(err, "task_accepted", True) is False:
                agent_interaction_manager.release_web_choice(choice_id, str(current_user.id), session_id)
                choice_claimed = False
            logger.error(f"Web智能助手执行失败: {str(err)}")
            error_event = _attach_assistant_message_id({
                "type": "error",
                "message": "智能助手执行失败，请稍后重试",
            }, assistant_message_ref)
            dependencies.apply_display_event(error_event, assistant_message_ref["message"])
            event_publisher.publish(error_event)
        finally:
            done_event = _attach_assistant_message_id({"type": "done"}, assistant_message_ref)
            _finish_web_agent_display_messages(display_messages, dependencies.apply_display_event)
            # 终态先进入事件队列，避免展示快照落库延迟前端结束动画。
            event_publisher.publish(done_event)
            if not is_secret_confirmation_control and (not choice_id or choice_claimed):
                try:
                    await _persist_agent_run_messages(
                        session_id=session_id,
                        current_user=current_user,
                        command=command,
                        display_messages=display_messages,
                        service=service,
                        persistence=persistence,
                        dependencies=dependencies,
                        history_turn=history_turn,
                        turn_groups=turn_groups,
                    )
                except Exception as err:
                    logger.error(f"保存WebAgent展示历史失败：{err}")

    async def event_generator() -> AsyncIterator[dict[str, Any]]:
        """
        执行后台 Agent 并在客户端断线时保留运行任务。
        """
        task = dependencies.create_background_task(run_agent())
        disconnected = False
        terminal_sent = False
        try:
            yield _build_main_start_event(
                session_id=session_id,
                assistant_message_id=assistant_message_ref["message"].get("id"),
                history_turn=history_turn,
                is_secret_confirmation_control=is_secret_confirmation_control,
                input_message_id=input_message_id,
            )
            while not runtime_stop_state.is_system_stopped:
                if await is_disconnected():
                    disconnected = True
                    break
                try:
                    event = await asyncio.wait_for(
                        event_publisher.get(),
                        timeout=dependencies.heartbeat_seconds,
                    )
                except asyncio.TimeoutError:
                    yield {"type": "heartbeat"}
                    continue
                if event.get("type") == "done":
                    terminal_sent = True
                yield event
                if event.get("type") == "done":
                    break
        except (asyncio.CancelledError, GeneratorExit):
            disconnected = True
            return
        finally:
            if not task.done() and not disconnected and not terminal_sent:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await event_publisher.aclose()
            # 客户端断线后保留 Agent 继续执行；发布器关闭后拒绝受保护结果。

    return event_generator()


def _find_persisted_history_message(
    existing_messages_json: str,
    message_id: str,
) -> Optional[dict[str, Any]]:
    """
    从版本 2 准入快照中查找指定 wire ID 的既有展示消息副本。

    :param existing_messages_json: 准入事务读取到的当前展示 JSON
    :param message_id: 待复用的稳定消息 wire ID
    :return: 命中既有消息时返回深拷贝，未命中或快照非法时返回 None
    """
    try:
        previous = json.loads(existing_messages_json)
    except ValueError:
        return None
    if not isinstance(previous, list):
        return None
    for item in previous:
        if isinstance(item, dict) and str(item.get("id") or "") == message_id:
            return deepcopy(item)
    return None


def _build_main_user_display_message(
    *,
    command: Any,
    prompt: str,
    display_prompt: str,
    user_attachments: list[dict[str, Any]],
    is_secret_confirmation_control: bool,
    history_turn: Any,
    build_display_message: Callable[..., dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """
    生成主轮次对应的用户展示消息；版本 2 选择续流复用回调已落库的稳定回执。

    版本 2 回调已持久化 ``choice-selection-{choice_id}`` 回执，续流直接复用该快照可保持
    wire ID 与内容严格一致；若回执在续流前已被用户显式删除，则不再以旧 ID 复活该消息。
    """
    if is_secret_confirmation_control or not (command.echo_user or command.choice_selection):
        return None
    if command.choice_selection and history_turn is not None:
        choice_message_id = f"choice-selection-{command.choice_selection['choice_id']}"
        return _find_persisted_history_message(
            getattr(history_turn, "existing_messages_json", "[]"),
            choice_message_id,
        )
    user_display_message = build_display_message(
        role="user",
        content=(display_prompt or prompt) if command.echo_user else "",
        attachments=user_attachments,
    )
    if command.choice_selection:
        user_display_message["choice_selection"] = command.choice_selection
        user_display_message["id"] = f"choice-selection-{command.choice_selection['choice_id']}"
    return user_display_message


def build_agent_web_agent_stream(
    *,
    command: Any,
    current_user: Any,
    session_id: str,
    prompt: str,
    display_prompt: str,
    has_audio_input: bool,
    is_secret_confirmation_control: bool,
    protected_transport_supported: bool,
    service: Any,
    persistence: Any,
    is_disconnected: Callable[[], Awaitable[bool]],
    dependencies: WebAgentStreamDependencies,
    history_turn: Any = None,
) -> AsyncIterator[dict[str, Any]]:
    """
    构造标准 Agent 执行链路的 WebAgent 事件流。

    版本 2 上下文将输入身份与展示消息绑定；旧版调用继续使用原有追加保存路径。

    :param history_turn: 已提交准入的版本 2 轮次上下文；旧版请求为 None
    :return: 按 Agent 运行生命周期产出展示事件的异步迭代器
    """
    dependencies.bind_user_session(str(current_user.id), session_id)
    event_publisher = dependencies.event_publisher_factory()
    user_attachments = dependencies.build_input_attachments(
        images=command.images,
        files=command.files,
        audio_refs=command.audio_refs,
    )
    display_messages = []
    input_message_id: Optional[str] = None
    user_display_message = _build_main_user_display_message(
        command=command,
        prompt=prompt,
        display_prompt=display_prompt,
        user_attachments=user_attachments,
        is_secret_confirmation_control=is_secret_confirmation_control,
        history_turn=history_turn,
        build_display_message=dependencies.build_display_message,
    )
    if user_display_message is not None:
        input_message_id = str(user_display_message["id"])
        display_messages.append(user_display_message)
    assistant_display_message = dependencies.build_display_message(
        role="assistant",
        status="streaming",
    )
    display_messages.append(assistant_display_message)
    assistant_message_ref = {"message": assistant_display_message}
    turn_groups: Optional[list[tuple[str, str, list[dict[str, Any]]]]] = (
        [(history_turn.client_turn_id, history_turn.request_digest, list(display_messages))]
        if history_turn is not None and not is_secret_confirmation_control
        else None
    )
    output_callback = _build_web_agent_output_callback(
        assistant_message_ref=assistant_message_ref,
        event_publisher=event_publisher,
        split_output=dependencies.split_output,
        apply_display_event=dependencies.apply_display_event,
    )
    message_callback = _build_web_agent_message_callback(
        assistant_message_ref=assistant_message_ref,
        event_publisher=event_publisher,
        build_message_events_async=dependencies.build_message_events_async,
        apply_display_event=dependencies.apply_display_event,
    )
    tool_event_callback = _build_web_agent_tool_event_callback(
        assistant_message_ref=assistant_message_ref,
        event_publisher=event_publisher,
        apply_display_event=dependencies.apply_display_event,
    )
    protected_output_callback = partial(_publish_web_agent_protected_output, event_publisher)
    steering_status_callback = _build_web_agent_steering_callback(
        display_messages=display_messages,
        assistant_message_ref=assistant_message_ref,
        event_publisher=event_publisher,
        build_display_message=dependencies.build_display_message,
        build_input_attachments=dependencies.build_input_attachments,
        turn_groups=turn_groups,
    )

    return _build_web_agent_event_generator(
        command=command,
        current_user=current_user,
        session_id=session_id,
        prompt=prompt,
        display_messages=display_messages,
        assistant_message_ref=assistant_message_ref,
        has_audio_input=has_audio_input,
        is_secret_confirmation_control=is_secret_confirmation_control,
        protected_transport_supported=protected_transport_supported,
        service=service,
        persistence=persistence,
        is_disconnected=is_disconnected,
        dependencies=dependencies,
        event_publisher=event_publisher,
        output_callback=output_callback,
        tool_event_callback=tool_event_callback,
        message_callback=message_callback,
        protected_output_callback=protected_output_callback,
        steering_status_callback=steering_status_callback,
        history_turn=history_turn,
        turn_groups=turn_groups,
        input_message_id=input_message_id,
    )


__all__ = [
    "WebAgentStreamDependencies",
    "_build_steering_ack_stream",
    "build_agent_web_agent_stream",
    "submit_web_agent_steering",
]
