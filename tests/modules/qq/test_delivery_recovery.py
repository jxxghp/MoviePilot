"""
平台投递冻结计划、确认进度与断点恢复。
"""

import io
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from app.application.messaging.delivery import (
    claim_notification_part,
    collect_notification_preflight,
    freeze_notification_parts,
    merge_notification_progress,
    observe_notification_progress,
    seal_notification_plan,
)
from app.modules.qqbot.module import QQBotModule
from app.modules.qqbot.qqbot import QQBot
from app.schemas.exception import NotificationDeliveryError
from app.schemas.message import Message
from app.schemas.system import NotificationConf
from app.schemas.types import NotificationChannel


def test_qq_reads_avif_dimensions_from_image_header(monkeypatch):
    """
    使用实际编码的透明 AVIF 验证 QQ Markdown 图片尺寸探测。

    :param monkeypatch: 替换远程图片请求
    """
    content = io.BytesIO()
    Image.new("RGBA", (31, 19), (40, 80, 120, 128)).save(content, format="AVIF")
    response = SimpleNamespace(content=content.getvalue())
    monkeypatch.setattr("app.modules.qqbot.qqbot.RequestUtils.get_res", Mock(return_value=response))

    assert QQBot._get_image_size("https://example.com/cover.avif") == (31, 19)


@pytest.mark.parametrize("confirmed", [True, False])
def test_qq_scheduled_group_result_only_uses_bound_group(monkeypatch, confirmed):
    """
    定时任务结果使用原群的主动发送接口，平台响应未知时只报告该次投递失败。
    """
    client = QQBot.__new__(QQBot)
    client._ready = True
    client._app_id = "fixture-app"
    client._app_secret = "fixture-secret"
    client._default_group_openid = "other-group"
    response = Mock(status_code=200, **{"json.return_value": {"id": "fixture-message"}}) if confirmed else None
    post = Mock(return_value=response)
    monkeypatch.setattr("app.modules.qqbot.api.RequestUtils", Mock(**{"return_value.post_res": post}))
    monkeypatch.setattr("app.modules.qqbot.qqbot.get_access_token", lambda *_: "fixture-token")
    config = NotificationConf(id="qq", name="qq", type="qqbot", enabled=True, identity_namespace="binding")
    module = QQBotModule()
    module._channel = NotificationChannel.QQ
    monkeypatch.setattr(module, "get_configs", lambda: {"qq": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)
    message = Message(
        channel=NotificationChannel.QQ, source="qq", userid="qq-user",
        original_chat_id="group:other-group", delivery_kind="task_result", text="任务完成",
    )
    message.bind_delivery_connection(config.id, "binding")
    message.bind_task_recipient("member", 1, "identity", group_chat_id="group:origin")
    results = message.collect_delivery_results()

    with nullcontext() if confirmed else pytest.raises(NotificationDeliveryError, match="QQ 群任务结果投递未确认"):
        module.post_message(message)

    post.assert_called_once()
    assert post.call_args.args[0].endswith("/v2/groups/origin/messages")
    result, = results
    assert result.target_id == "group:origin"
    assert result.status == ("confirmed" if confirmed else "unknown")


def _observe_recovery(state, *, initial):
    """
    让真实分段算法将内存字典作为独立通知意图的进度存储。
    """
    def record(results):
        """
        合并新回执，并保留已确认的记录。
        """
        state.update(merge_notification_progress(state, results))

    def reserve(part, should_submit):
        """
        按本次派发所处阶段保护网络提交。
        """
        recorded, updated = claim_notification_part(
            state, part, initial_attempt=initial, should_submit=should_submit,
        )
        state.update(updated)
        return recorded

    def plan(parts):
        """
        仅首次派发记录目标。
        """
        if initial:
            state.update(freeze_notification_parts(state, parts))

    return observe_notification_progress(record, reserve=reserve, plan=plan)



@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("scenario", ["rate_limited", "timeout", "first_timeout", "markdown_denied"])
def test_qq_recovers_known_parts_and_only_falls_back_on_explicit_rejection(monkeypatch, scenario, managed):
    """
    QQ 恢复保留群地址和已确认分段，遇到超时不重复发送。
    """
    client = QQBot.__new__(QQBot)
    client._ready = True
    client._app_id = "fixture-app"
    client._app_secret = "fixture-secret"
    acknowledged = Mock(status_code=200, **{"json.return_value": {"id": "fixture-message"}})
    limited = Mock(status_code=429, **{"json.return_value": {"code": 1}})
    markdown_denied = Mock(status_code=403, **{"json.return_value": {"code": 11244}})
    replies = {
        "rate_limited": [acknowledged, limited, acknowledged],
        "timeout": [acknowledged, None],
        "first_timeout": [None],
        "markdown_denied": [markdown_denied, acknowledged],
    }
    post = Mock(side_effect=replies[scenario])
    monkeypatch.setattr("app.modules.qqbot.api.RequestUtils", Mock(**{"return_value.post_res": post}))
    monkeypatch.setattr("app.modules.qqbot.qqbot.get_access_token", lambda *_: "fixture-token")
    config = NotificationConf(id="qq", name="qq", type="qqbot", enabled=True, identity_namespace="binding")
    module = QQBotModule()
    module._channel = NotificationChannel.QQ
    monkeypatch.setattr(module, "get_configs", lambda: {"qq": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)
    monkeypatch.setattr(Message, "channel_text_chunks", lambda *_: ["第一段", "第二段"])
    progress = {}
    initial = True

    def observe(results):
        """
        保存当前认领取得的各分段结果。
        """
        nonlocal progress
        progress = merge_notification_progress(progress, results)

    def reserve(part, should_submit):
        """
        使用真实认领规则限制重复提交。
        """
        nonlocal progress
        result, progress = claim_notification_part(
            progress, part, initial_attempt=initial, should_submit=should_submit,
        )
        return result

    def plan(parts):
        """
        冻结首次解析出的群地址和分段。
        """
        nonlocal progress
        if initial:
            progress = freeze_notification_parts(progress, parts)

    def deliver(recipient):
        """
        从通知模块入口运行一次派发。
        """
        message = Message(channel=NotificationChannel.QQ, userid=recipient, text="完整正文")
        results = message.collect_delivery_results()
        with observe_notification_progress(observe, reserve=reserve, plan=plan) if managed else nullcontext():
            module.post_message(message)
        assert all(item.content_digest for item in results)
        if results[0].status == "confirmed":
            assert results[0].message_id == "fixture-message"
        return [item.status for item in results]

    initial_status = {
        "rate_limited": ["confirmed", "retryable_failure"],
        "timeout": ["confirmed", "unknown"],
        "first_timeout": ["unknown", "retryable_failure"],
        "markdown_denied": ["confirmed", "confirmed"],
    }[scenario]
    assert deliver("group:room") == initial_status
    if managed:
        initial = False
        assert deliver("group:room") == (["confirmed", "confirmed"] if scenario == "rate_limited" else initial_status)
        assert deliver("room") == ["permanent_failure", "permanent_failure"]
    assert all(call.args[0].endswith("/groups/room/messages") for call in post.call_args_list)
    payloads = [call.kwargs["json"] for call in post.call_args_list]
    if scenario == "markdown_denied":
        assert payloads == [{"markdown": {"content": "第一段"}, "msg_type": 2},
                            {"content": "完整正文", "msg_type": 0}]
    else:
        expected = {
            "rate_limited": ["第一段", "第二段", "第二段"] if managed else ["第一段", "第二段"],
            "timeout": ["第一段", "第二段"],
            "first_timeout": ["第一段"],
        }
        assert [item["markdown"]["content"] for item in payloads] == expected[scenario]


def test_qq_image_size_lookup_does_not_change_part_digest(monkeypatch):
    """
    预检和首次发送读取图片尺寸失败、重试时读取成功，分段摘要保持一致，重试按实际尺寸送达。
    """
    client = QQBot.__new__(QQBot)
    client._ready = True
    client._app_id = "fixture-app"
    client._app_secret = "fixture-secret"
    acknowledged = Mock(status_code=200, **{"json.return_value": {"id": "fixture-message"}})
    limited = Mock(status_code=429, **{"json.return_value": {"code": 1}})
    post = Mock(side_effect=[acknowledged, limited, acknowledged])
    monkeypatch.setattr("app.modules.qqbot.api.RequestUtils", Mock(**{"return_value.post_res": post}))
    monkeypatch.setattr("app.modules.qqbot.qqbot.get_access_token", lambda *_: "fixture-token")
    image_size = Mock(return_value=None)
    monkeypatch.setattr(QQBot, "_get_image_size", image_size)
    config = NotificationConf(id="qq", name="qq", type="qqbot", enabled=True, identity_namespace="binding")
    module = QQBotModule()
    module._channel = NotificationChannel.QQ
    monkeypatch.setattr(module, "get_configs", lambda: {"qq": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)
    monkeypatch.setattr(Message, "channel_text_chunks", lambda *_: ["第一段", "第二段"])
    progress = {}
    initial = True
    planned_only = False

    def observe(results):
        """
        保存当前认领取得的各分段结果。
        """
        nonlocal progress
        progress = merge_notification_progress(progress, results)

    def reserve(part, should_submit):
        """
        使用真实认领规则校验分段摘要。
        """
        nonlocal progress
        result, progress = claim_notification_part(
            progress, part, initial_attempt=initial, should_submit=should_submit, planned_only=planned_only,
        )
        return result

    def freeze(parts):
        """
        预检结束后冻结完整分段清单。
        """
        nonlocal progress, planned_only
        progress = seal_notification_plan(progress, parts)
        planned_only = True

    def deliver(*, preflight=False):
        """
        以 Outbox 的进度栅栏运行一次预检或实际派发。
        """
        message = Message(
            channel=NotificationChannel.QQ, userid="group:room", title="下载", text="完整正文",
            image="https://example.com/poster.jpg",
        )
        results = message.collect_delivery_results()
        with observe_notification_progress(observe, reserve=reserve, freeze=freeze):
            with collect_notification_preflight() if preflight else nullcontext():
                module.post_message(message)
        return [(item.status, item.code) for item in results]

    deliver(preflight=True)
    planned = {key: entry["content_digest"] for key, entry in progress.items() if isinstance(entry, dict)}
    assert len(planned) == 2
    assert deliver() == [("confirmed", None), ("retryable_failure", "qq_request_rejected")]
    image_size.return_value = (1000, 1500)
    initial = False
    assert deliver() == [("confirmed", None), ("confirmed", None)]
    assert {key: progress[key]["content_digest"] for key in planned} == planned
    contents = [call.kwargs["json"]["markdown"]["content"] for call in post.call_args_list]
    assert [content.split("\n\n")[1] for content in contents] == ["第一段", "第二段", "第二段"]
    assert "![image #208px #320px](https://example.com/poster.jpg)" in contents[1]
    assert "![image #341px #512px](https://example.com/poster.jpg)" in contents[2]


@pytest.mark.parametrize(
    ("priority_config", "targets", "expected_target"),
    [
        ({}, {"qq_openid": "user-1", "qq_group_openid": "grp-1"}, "user-1"),
        ({"QQ_BROADCAST_TARGET_PRIORITY": "private"}, {"qq_openid": "user-1", "qq_group_openid": "grp-1"}, "user-1"),
        ({"QQ_BROADCAST_TARGET_PRIORITY": "private"}, {"qq_group_openid": "grp-1"}, "group:grp-1"),
        ({"QQ_BROADCAST_TARGET_PRIORITY": "group"}, {"qq_openid": "user-1", "qq_group_openid": "grp-1"}, "group:grp-1"),
        ({"QQ_BROADCAST_TARGET_PRIORITY": " GROUP "}, {"qq_userid": "user-2", "qq_group": "grp-2"}, "group:grp-2"),
        ({"QQ_BROADCAST_TARGET_PRIORITY": "group"}, {"qq_openid": "user-1"}, "user-1"),
    ],
)
def test_qq_broadcast_target_priority_applies_consistently_across_three_send_entries(
    monkeypatch,
    priority_config,
    targets,
    expected_target,
):
    """
    post_message、post_medias_message、post_torrents_message 三处入口均应遵守
    QQ_BROADCAST_TARGET_PRIORITY（默认 private 优先，配置 group 时群优先且无群回退私聊）。
    """
    config = NotificationConf(
        id="qq",
        name="qq",
        type="qqbot",
        enabled=True,
        config=dict(priority_config),
        identity_namespace="binding",
    )
    client = Mock()
    client.send_msg.return_value = True
    client.send_medias_msg.return_value = True
    client.send_torrents_msg.return_value = True

    module = QQBotModule()
    module._channel = NotificationChannel.QQ
    monkeypatch.setattr(module, "get_configs", lambda: {"qq": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)

    msg = Message(channel=NotificationChannel.QQ, source="qq", title="广播", text="正文", targets=dict(targets))
    module.post_message(msg)
    assert client.send_msg.call_args.kwargs["userid"] == expected_target

    media_msg = Message(channel=NotificationChannel.QQ, source="qq", title="媒体列表", targets=dict(targets))
    module.post_medias_message(media_msg, [])
    assert client.send_medias_msg.call_args.kwargs["userid"] == expected_target

    torrent_msg = Message(channel=NotificationChannel.QQ, source="qq", title="种子列表", targets=dict(targets))
    module.post_torrents_message(torrent_msg, [])
    assert client.send_torrents_msg.call_args.kwargs["userid"] == expected_target


def test_qq_private_delivery_keeps_personal_target_even_when_group_priority_enabled(monkeypatch):
    """
    强制私聊投递即使在 QQ_BROADCAST_TARGET_PRIORITY=group 时也必须优先使用个人目标。
    """
    assert (
        QQBotModule._resolve_broadcast_target(
            {"qq_openid": "user-1", "qq_group_openid": "grp-1"},
            {"QQ_BROADCAST_TARGET_PRIORITY": "group"},
            private_delivery=True,
        )
        == "user-1"
    )
    config = NotificationConf(
        id="qq",
        name="qq",
        type="qqbot",
        enabled=True,
        config={"QQ_BROADCAST_TARGET_PRIORITY": "group"},
        identity_namespace="binding",
    )
    client = Mock()
    client.send_msg.return_value = True
    module = QQBotModule()
    module._channel = NotificationChannel.QQ
    monkeypatch.setattr(module, "get_configs", lambda: {"qq": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)

    private_msg = Message(
        channel=NotificationChannel.QQ,
        source="qq",
        userid="user-1",
        original_chat_id="group:grp-1",
        title="私聊",
        text="敏感结果",
        private_delivery=True,
        targets={"qq_openid": "user-1", "qq_group_openid": "grp-1"},
    )
    module.post_message(private_msg)
    assert client.send_msg.call_args.kwargs["userid"] == "user-1"


def test_qqbot_client_get_target_respects_broadcast_target_priority():
    """
    QQBot 客户端在无显式 userid 时应遵守显式配置的广播目标优先级，未配置时保持既有行为。
    """
    client_default = QQBot(
        QQ_APP_ID="app",
        QQ_APP_SECRET="secret",
        QQ_OPENID="user-default",
        QQ_GROUP_OPENID="group-default",
        start_gateway=False,
    )
    assert client_default._get_target() == ("group-default", True)
    assert client_default._get_target(targets={"qq_openid": "u1", "qq_group_openid": "g1"}) == ("g1", True)
    assert client_default._get_target(targets={"qq_openid": "u1"}) == ("u1", False)

    client_private = QQBot(
        QQ_APP_ID="app",
        QQ_APP_SECRET="secret",
        QQ_OPENID="user-default",
        QQ_GROUP_OPENID="group-default",
        QQ_BROADCAST_TARGET_PRIORITY="private",
        start_gateway=False,
    )
    assert client_private._get_target() == ("user-default", False)
    assert client_private._get_target(targets={"qq_openid": "u1", "qq_group_openid": "g1"}) == ("u1", False)
    assert client_private._get_target(targets={"qq_group_openid": "g1"}) == ("g1", True)

    client_private_fallback = QQBot(
        QQ_APP_ID="app",
        QQ_APP_SECRET="secret",
        QQ_OPENID=None,
        QQ_GROUP_OPENID="group-default",
        QQ_BROADCAST_TARGET_PRIORITY="private",
        start_gateway=False,
    )
    assert client_private_fallback._get_target() == ("group-default", True)

    client_group = QQBot(
        QQ_APP_ID="app",
        QQ_APP_SECRET="secret",
        QQ_OPENID="user-default",
        QQ_GROUP_OPENID=None,
        QQ_BROADCAST_TARGET_PRIORITY="group",
        start_gateway=False,
    )
    assert client_group._get_target() == ("user-default", False)

    client_empty = QQBot(
        QQ_APP_ID="app",
        QQ_APP_SECRET="secret",
        start_gateway=False,
    )
    assert client_empty._get_target() == (None, False)
