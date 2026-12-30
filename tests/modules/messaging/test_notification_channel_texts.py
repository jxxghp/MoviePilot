"""
渠道专用正文应独立渲染，同时保留普通渠道和历史的纯文本。
"""

import html as html_lib
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.adapters.external.telegram import telegram_notification_rich_payload
from app.application.messaging.channel import platform_for_channel
from app.modules.dingtalk import DingTalkModule
from app.modules.discord import DiscordModule
from app.modules.feishu.feishu import Feishu
from app.modules.qqbot.api import QQRequestRejected
from app.modules.qqbot.module import QQBotModule
from app.modules.qqbot.qqbot import QQBot
from app.modules.slack import SlackModule
from app.modules.slack.slack import Slack
from app.modules.synologychat import SynologyChatModule
from app.modules.telegram.module import TelegramModule
from app.modules.vocechat import VoceChatModule
from app.modules.wechat import WechatModule
from app.modules.wechat.wechat import WeChat
from app.modules.wechat.wechatbot import WeChatBot
from app.schemas.message import Message, NotificationBlock, NotificationContent
from app.schemas.system import NotificationConf
from app.schemas.types import ContentType, NotificationChannel


def _configuration(module):
    """
    使用真实模块声明的 provider，文本渲染回归仍通过同一连接/平台边界。
    """
    channel = module.get_subtype()
    return SimpleNamespace(name="test", type=platform_for_channel(channel.value).provider, enabled=True)


def _message() -> Message:
    """
    构造一份统一的语义内容，三个渠道由宿主分别渲染。
    """
    return Message(title="站点自动签到", text="原有完整正文", userid="target",
                   rich_content=NotificationContent(title="签到", blocks=[NotificationBlock(title="完成")]))


@pytest.mark.parametrize("module_class,channel", [(TelegramModule, "Telegram"), (SlackModule, "Slack")])
@pytest.mark.parametrize("method", ["post_message", "send_direct_message"])
def test_module_passes_only_own_rich_text(module_class, channel, method):
    """
    渲染依然经过既有配置、目标和开关，原 Message 不被修改。
    """
    module = module_class()
    result = {"success": True, "message_id": 1} if channel == "Telegram" else (True, {"ts": "1"})
    client = SimpleNamespace(send_msg=Mock(return_value=result))
    message = _message()
    with (patch.object(module, "get_configs", return_value={"test": _configuration(module)}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", return_value=client)):
        getattr(module, method)(message)
    kwargs = client.send_msg.call_args.kwargs
    key = "rich_message" if channel == "Telegram" else "formatted_text"
    assert kwargs[key] == message.channel_text(NotificationChannel(channel))
    assert kwargs["text"] == "原有完整正文"
    assert kwargs["userid"] == "target"
    assert message.text == "原有完整正文"
    assert Message.model_validate_json(message.model_dump_json()).rich_content == message.rich_content


@pytest.mark.parametrize("method", ["post_message", "send_direct_message"])
def test_telegram_empty_rich_notification_reaches_client_with_plain_fallback(method):
    """
    已冻结的纯富文本编码为空时，正式发送与直接发送均向客户端传递可发送提示。
    """
    from app.schemas.types import ContentType

    module = TelegramModule()
    client = SimpleNamespace(send_msg=Mock(return_value={"success": True, "message_id": 1}))
    message = Message(
        channel=NotificationChannel.Telegram, ctype=ContentType.DownloadAdded, userid="target",
        title="", text="", rich_message="[ref]: https://example.test", content_generated=True,
    )
    with (patch.object(module, "get_configs", return_value={"test": _configuration(module)}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", return_value=client)):
        getattr(module, method)(message)
    kwargs = client.send_msg.call_args.kwargs
    assert kwargs["title"] == "downloadAdded 通知"
    assert kwargs["text"] == "业务操作已完成"
    assert kwargs["rich_message"] is None
    assert kwargs["userid"] == "target"
    assert message.title == "" and message.text == ""
    assert message.rich_message == "[ref]: https://example.test"


@pytest.mark.parametrize("module_class", [TelegramModule, SlackModule])
def test_rich_text_does_not_bypass_notification_switch(module_class):
    """
    关闭渠道时，专用正文不能绕过 check_message 执行真实发送。
    """
    module = module_class()
    with (patch.object(module, "get_configs", return_value={"test": _configuration(module)}),
          patch.object(module, "check_message", return_value=False),
          patch.object(module, "get_instance") as get_client):
        module.post_message(_message())
    get_client.assert_not_called()


@pytest.mark.parametrize("rich", [True, False])
def test_feishu_uses_card_markdown_and_keeps_original(rich):
    """
    飞书交互卡片选择自身正文，未提供时与原来的发送结构一致。
    """
    client = object.__new__(Feishu)
    client._user_chat_mapping = {}
    client._default_chat_id = "chat"
    message = _message()
    if not rich:
        message.rich_content = None
    with (patch.object(client, "_upload_remote_image", return_value=None),
          patch.object(client, "_send_with_fallback_broadcast", return_value={"success": True}) as send):
        client.send_notification(message)
    assert send.call_args.args[0] == "interactive"
    elements = send.call_args.args[1]["body"]["elements"]
    assert elements[1]["content"] == ("### 完成" if rich else "原有完整正文")
    assert message.text == "原有完整正文"


def test_feishu_sends_structured_fields_as_native_table_without_date_entities():
    """
    飞书交互卡片使用原生表格展示结构化字段，日期原文与分组正文不引入数字实体。
    """
    from app.schemas.message import NotificationField

    client = object.__new__(Feishu)
    client._user_chat_mapping = {}
    client._default_chat_id = "chat"
    message = Message(
        title="站点自动签到",
        text="旧版完整正文",
        rich_content=NotificationContent(
            fields=[NotificationField("日期", "2026-12-19"), NotificationField("方式", "自动签到")],
            blocks=[NotificationBlock(title="确认签到成功 · 6", text="签到成功：示例站A", collapsed=True)],
            footer="仅登录不计入签到成功。",
        ),
    )
    with (patch.object(client, "_upload_remote_image", return_value=None),
          patch.object(client, "_send_with_fallback_broadcast", return_value={"success": True}) as send):
        client.send_notification(message)
    elements = send.call_args.args[1]["body"]["elements"]
    assert [element["tag"] for element in elements] == ["markdown", "table", "markdown"]
    table = elements[1]
    assert table["page_size"] == 1
    assert [column["display_name"] for column in table["columns"]] == ["字段", "值", "字段", "值"]
    assert all(column["data_type"] == "text" for column in table["columns"])
    assert table["rows"] == [{
        "label_1": "日期", "value_1": "2026-12-19",
        "label_2": "方式", "value_2": "自动签到",
    }]
    body = elements[2]["content"]
    assert "| 字段 |" not in body
    assert "### 确认签到成功 · 6\n签到成功：示例站A" in body
    assert body.endswith("仅登录不计入签到成功。")
    assert "&#" not in json.dumps(elements, ensure_ascii=False)
    assert message.text == "旧版完整正文"


def test_feishu_native_table_preserves_full_width_fields_links_and_cover_margin():
    """
    原生表格保留整行字段、普通标点、链接段落和封面卡片留白，单元格文本压平换行并阻断提醒。
    """
    from app.schemas.message import NotificationField, NotificationLink

    client = object.__new__(Feishu)
    message = Message(
        title="剧集 S01 已暂停",
        text="旧版正文",
        link="https://example.com/details",
        rich_content=NotificationContent(
            fields=[
                NotificationField("类型", "电视剧"),
                NotificationField("季号", "S01"),
                NotificationField("用户", "admin"),
                NotificationField("原因", "<b>注入</b>\n@all [x](https://bad.example)", full_width=True),
            ],
            links=[NotificationLink("TMDB", "https://www.themoviedb.org/tv/1?q=(a)|b>c")],
            blocks=[NotificationBlock(title="剧情简介", text="第一行\n第二行")],
            footer="来源：测试插件",
        ),
    )
    cards = client._build_notification_cards(message, "fixture-cover")

    assert len(cards) == 1
    elements = cards[0]["body"]["elements"]
    assert [element["tag"] for element in elements] == ["img", "markdown", "table", "markdown"]
    table = elements[2]
    assert table["margin"] == "4px 12px 0px 12px"
    assert table["columns"][1]["display_name"] == "值"
    assert table["rows"] == [
        {"label_1": "类型", "value_1": "电视剧", "label_2": "季号", "value_2": "S01"},
        {"label_1": "用户", "value_1": "admin", "label_2": "", "value_2": ""},
        {
            "label_1": "原因",
            "value_1": "<b>注入</b> @\u200ball [x](https://bad.example)",
            "label_2": "",
            "value_2": "",
        },
    ]
    body = elements[3]["content"]
    assert "[TMDB](https://www.themoviedb.org/tv/1?q=%28a%29|b%3Ec)" in body
    assert "### 剧情简介\n第一行\n第二行" in body
    assert body.endswith("来源：测试插件\n\n[查看详情](https://example.com/details)")


def test_feishu_native_table_uses_two_columns_for_full_width_only_fields():
    """
    只有整行字段时原生表格使用字段和值两列，不生成空的并排字段列。
    """
    from app.schemas.message import NotificationField

    client = object.__new__(Feishu)
    message = Message(
        title="缺资源",
        text="旧版正文",
        rich_content=NotificationContent(fields=[
            NotificationField("原因", "缺资源", full_width=True),
            NotificationField("日期", "2026-12-19", full_width=True),
        ]),
    )
    elements = client._build_notification_cards(message, None)[0]["body"]["elements"]
    table = elements[1]
    assert [column["name"] for column in table["columns"]] == ["label", "value"]
    assert table["rows"] == [
        {"label": "原因", "value": "缺资源"},
        {"label": "日期", "value": "2026-12-19"},
    ]
    assert len(elements) == 2


def test_feishu_native_table_chunks_rows_and_respects_card_limits():
    """
    大量结构化字段按表格行数、单卡表格数量和卡片字节预算分页，所有字段按顺序保留。
    """
    from app.schemas.message import NotificationField

    client = object.__new__(Feishu)
    fields = [NotificationField(f"字段{index}", f"值{index}") for index in range(300)]
    message = Message(
        title="批量统计",
        text="旧版正文",
        rich_content=NotificationContent(fields=fields, footer="尾注"),
    )
    cards = client._build_notification_cards(message, None)

    assert len(cards) > 1
    seen_values = []
    for index, card in enumerate(cards, start=1):
        assert len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= client._NOTIFICATION_CARD_BYTES
        elements = card["body"]["elements"]
        assert elements[0]["content"] == f"批量统计（{index}/{len(cards)}）"
        tables = [element for element in elements if element.get("tag") == "table"]
        assert 1 <= len(tables) <= client._CARD_TABLE_LIMIT
        for table in tables:
            assert 1 <= len(table["rows"]) <= client._CARD_TABLE_PAGE_SIZE
            assert table["page_size"] == len(table["rows"])
            seen_values.extend(table["rows"])
    flattened = [
        value
        for row in seen_values
        for key in ("label_1", "value_1", "label_2", "value_2")
        if (value := row[key])
    ]
    expected = [item for field in fields for item in (field.label, field.value)]
    assert flattened == expected
    assert "尾注" in cards[-1]["body"]["elements"][-1]["content"]


def test_feishu_oversized_native_table_row_falls_back_without_losing_content():
    """
    单个字段行超过卡片预算时回退到既有 Markdown 分段路径，正文完整保留且每张卡片不超限。
    """
    from app.schemas.message import NotificationField

    client = object.__new__(Feishu)
    value = "长" * 30000
    message = Message(
        title="长字段",
        text="旧版正文",
        rich_content=NotificationContent(fields=[NotificationField("原因", value)]),
    )
    cards = client._build_notification_cards(message, None)

    assert len(cards) > 1
    assert all(
        len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= client._NOTIFICATION_CARD_BYTES
        for card in cards
    )
    assert all(
        not any(element.get("tag") == "table" for element in card["body"]["elements"])
        for card in cards
    )
    bodies = [
        element["content"]
        for card in cards
        for element in card["body"]["elements"]
        if element.get("tag") == "markdown" and element.get("text_size") == "normal"
    ]
    assert "".join(bodies).count("长") == len(value)
    assert any("| 原因 |" in body for body in bodies)


def test_slack_block_kit_preserves_accessibility_fallback_and_detail_link():
    """
    Slack 使用原文摘要、原生标题及分段正文，保留查看详情按钮。
    """
    client = object.__new__(Slack)
    client._client = SimpleNamespace(chat_postMessage=Mock(return_value={"ok": True}))
    ok, _ = client.send_msg("签到结果", text="纯文本", formatted_text="*统计*\n\n站点详情",
                            userid="target", link="https://example.com/details")
    assert ok
    kwargs = client._client.chat_postMessage.call_args.kwargs
    assert kwargs["text"] == "签到结果\n纯文本"
    blocks = kwargs["blocks"]
    assert blocks[0]["type"] == "header"
    assert [block["text"]["text"] for block in blocks[1:3]] == ["*统计*", "站点详情"]
    assert blocks[-1]["type"] == "actions"


@pytest.mark.parametrize("text", ["x" * 3001])
def test_slack_oversized_rich_text_falls_back_to_existing_notification(text):
    """
    超出 Block Kit 限制时用完整旧通知路径，避免 invalid_blocks。
    """
    assert Slack._formatted_blocks(text) == []


def test_slack_long_report_sends_every_site_in_bounded_messages():
    """
    超过单条 Block Kit 容量时分段，每条保留标题和详情按钮。
    """
    client = object.__new__(Slack)
    client._client = SimpleNamespace(chat_postMessage=Mock(return_value={"ok": True}))
    paragraphs = [f"*站点{index}*\n签到成功" for index in range(130)]
    ok, _ = client.send_msg("签到结果", text="完整纯文本", formatted_text="\n\n".join(paragraphs),
                            userid="target", link="https://example.com/details")
    assert ok
    assert client._client.chat_postMessage.call_count == 3
    sent = []
    for call in client._client.chat_postMessage.call_args_list:
        assert call.kwargs["channel"] == "target"
        blocks = call.kwargs["blocks"]
        assert len(blocks) <= 50
        assert blocks[0]["type"] == "header"
        assert blocks[-1]["type"] == "actions"
        sent.extend(block["text"]["text"] for block in blocks if block["type"] == "section")
    assert sent == paragraphs


def test_slack_conversation_context_does_not_change_new_notification_target():
    """
    没有编辑消息 ID 时，历史会话上下文不能覆盖原有通知收件人。
    """
    client = object.__new__(Slack)
    client._client = SimpleNamespace(chat_postMessage=Mock(return_value={"ok": True}))
    ok, _ = client.send_msg("签到结果", text="纯文本", formatted_text="*成功*", userid="target",
                            original_chat_id="old-chat")
    assert ok
    assert client._client.chat_postMessage.call_args.kwargs["channel"] == "target"


def test_feishu_long_report_sends_every_site_in_bounded_cards():
    """
    飞书按实际卡片字节预算分段，所有站点按顺序保留且目标不变。
    """
    import json

    client = object.__new__(Feishu)
    client._user_chat_mapping = {}
    client._default_chat_id = "chat"
    message = _message()
    message.link = "https://example.com/details"
    message.rich_content = NotificationContent(blocks=[NotificationBlock(title=f"站点{index}",
        text="签到成功，奖励魔力值" * 50) for index in range(70)])
    expected = message.channel_text(NotificationChannel.Feishu)
    with (patch.object(client, "_upload_remote_image", return_value=None),
          patch.object(client, "_send_with_fallback_broadcast", return_value={"success": True}) as send):
        client.send_notification(message, userid="target")
    assert send.call_count > 1
    bodies = []
    for call in send.call_args_list:
        assert call.kwargs["userid"] == "target"
        card = call.args[1]
        assert len(json.dumps(card, ensure_ascii=False).encode()) < 25000
        bodies.append(card["body"]["elements"][1]["content"].split("\n\n[查看详情]")[0])
    assert "\n\n".join(bodies) == expected


@pytest.mark.parametrize("with_rich_text", [False, True])
def test_feishu_splits_oversized_paragraph_within_card_budget(with_rich_text):
    """
    单个中文段落也需要拆分，附件封面和链接不挤占分页预留。
    """
    import json

    client = object.__new__(Feishu)
    text = '中文正文"内容"' * 2300
    message = _message()
    message.text = text
    message.link = "https://example.com/details"
    message.rich_content = NotificationContent(blocks=[NotificationBlock(text=text)]) if with_rich_text else None
    cards = client._build_notification_cards(message, "fixture-cover")

    assert len(cards) > 1
    body = []
    for card in cards:
        assert len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= client._NOTIFICATION_CARD_BYTES
        assert card["body"]["elements"][0]["img_key"] == "fixture-cover"
        body_text = card["body"]["elements"][2]["content"]
        text_part, link = body_text.split("\n\n[查看详情]")
        assert link == "(https://example.com/details)"
        body.append(text_part)
    assert "".join(body) == text


def test_plain_message_default_is_unchanged():
    """
    无专用正文时，所有普通消费者仍获取原 text。
    """
    message = Message(text="纯文本", channel=NotificationChannel.Wechat)
    assert message.rich_content is None
    assert message.text == "纯文本"


@pytest.mark.parametrize("module_class,channel", [
    (DingTalkModule, NotificationChannel.DingTalk), (DiscordModule, NotificationChannel.Discord),
    (VoceChatModule, NotificationChannel.VoceChat), (SynologyChatModule, NotificationChannel.SynologyChat),
])
@pytest.mark.parametrize("rich", [True, False])
def test_additional_channels_select_body_and_keep_every_paragraph(module_class, channel, rich):
    """
    所有已支持格式化的渠道接入独立正文，长报告分段但不遗漏站点。
    """
    module = module_class()
    client = SimpleNamespace(send_msg=Mock(return_value=True))
    message = _message()
    message.rich_content = NotificationContent(blocks=[NotificationBlock(title=f"站点{index}",
        text="签到成功" + "奖励" * 50) for index in range(80)]) if rich else None
    expected = message.channel_text(channel) if rich else message.text
    with (patch.object(module, "get_configs", return_value={"test": _configuration(module)}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", return_value=client)):
        module.post_message(message)
    sent = "\n\n".join(call.kwargs["text"] for call in client.send_msg.call_args_list)
    assert sent == expected
    if rich:
        assert all(f"站点{index}" in sent for index in range(80))
    assert message.text == "原有完整正文"
    assert all(call.kwargs["userid"] == "target" for call in client.send_msg.call_args_list)


@pytest.mark.parametrize("module_class", [DingTalkModule, DiscordModule, VoceChatModule, SynologyChatModule])
def test_missing_notification_instance_does_not_send(module_class):
    """
    配置存在但客户端未就绪时，不运行分段循环或使用上一配置的正文。
    """
    module = module_class()
    with (patch.object(module, "get_configs", return_value={
        "test": _configuration(module)}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", return_value=None)):
        assert module.post_message(_message()) is None


def test_discord_attachment_does_not_enter_rich_text_loop():
    """
    附件通知沿用原文件发送分支，结构化正文不会产生第二条消息。
    """
    module = DiscordModule()
    client = SimpleNamespace(send_file=Mock(return_value=True), send_msg=Mock())
    message = _message()
    message.file_path = "/tmp/test-only-placeholder.txt"
    with (patch.object(module, "get_configs", return_value={
        "test": _configuration(module)}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", return_value=client)):
        module.post_message(message)
    client.send_file.assert_called_once()
    client.send_msg.assert_not_called()


def test_wechat_bot_and_application_mode_remain_independent():
    """
    同轮包含机器人和应用配置时，富文本不能流入应用纯文本或原 Message。
    """
    module = WechatModule()
    bot = object.__new__(WeChatBot)
    bot.send_msg = Mock()
    application = object.__new__(WeChat)
    application.send_tracked_message = Mock()
    message = _message()
    message.rich_content = NotificationContent(blocks=[NotificationBlock(title="富文本结果")])
    with (patch.object(module, "get_configs", return_value={
        "bot": NotificationConf(id="bot", type="wechat", name="bot", config={"WECHAT_MODE": "bot"}),
        "app": NotificationConf(id="app", type="wechat", name="app", config={"WECHAT_MODE": "app"})}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", side_effect=[bot, application])):
        module.post_message(message)
    assert bot.send_msg.call_args.kwargs["text"] == "**富文本结果**"
    assert application.send_tracked_message.call_args.kwargs["text"] == "原有完整正文"
    assert message.text == "原有完整正文"


@pytest.mark.parametrize("markdown_available", [True, False])
def test_qq_keeps_rich_text_and_falls_back_original_once(markdown_available):
    """
    QQ 有权限时发送全部分段，无权限时仅回退一次完整旧正文。
    """
    client = object.__new__(QQBot)
    client._ready = True
    client._app_id = "id"
    client._app_secret = "test"
    parts = ["**站点一**\n完成", "**站点二**\n完成"]
    with (patch.object(client, "_get_target", return_value=("target", False)),
          patch("app.modules.qqbot.qqbot.get_access_token", return_value="token"),
          patch("app.modules.qqbot.qqbot.send_proactive_c2c_message") as send):
        if not markdown_available:
            send.side_effect = [QQRequestRejected(403, 11244, "markdown 权限不足"), None]
        assert client.send_msg("签到", text="原有全部站点正文", formatted_texts=parts)
    assert send.call_count == 2
    if markdown_available:
        assert "**站点一**" in send.call_args_list[0].args[2]
        assert "**站点二**" in send.call_args_list[1].args[2]
        assert all(call.kwargs["use_markdown"] for call in send.call_args_list)
    else:
        assert send.call_args_list[1].args[2] == "【签到】\n原有全部站点正文"
        assert send.call_args_list[1].kwargs["use_markdown"] is False


def test_qq_module_supplies_chunks_and_preserves_plain_fallback():
    """
    QQ 模块为客户端提供富文本分段，同时保留原 text 用于权限回退。
    """
    module = QQBotModule()
    client = SimpleNamespace(send_msg=Mock())
    message = _message()
    message.rich_content = NotificationContent(blocks=[NotificationBlock(title="站点结果")])
    with (patch.object(module, "get_configs", return_value={"test": _configuration(module)}),
          patch.object(module, "check_message", return_value=True),
          patch.object(module, "get_instance", return_value=client)):
        module.post_message(message)
    assert client.send_msg.call_args.kwargs["formatted_texts"] == ["**站点结果**"]
    assert client.send_msg.call_args.kwargs["text"] == "原有完整正文"


def test_channel_notification_format_obeys_capabilities_and_instance_mode(monkeypatch):
    """
    能力配置决定正文选择，禁用能力以及企业微信应用模式均使用旧正文。
    """
    from dataclasses import replace

    from app.schemas.notification import ChannelCapabilityManager, NotificationTextFormat

    manager = ChannelCapabilityManager
    message = _message()
    message.rich_content = NotificationContent(blocks=[NotificationBlock(title="机器人正文")])
    assert manager.get_notification_text_format(NotificationChannel.Wechat, {}) is None
    assert message.channel_text(NotificationChannel.Wechat, {"WECHAT_MODE": "bot"}) == "**机器人正文**"
    capabilities = manager.get_capabilities(NotificationChannel.Slack)
    monkeypatch.setitem(manager._capabilities, NotificationChannel.Slack,
                        replace(capabilities, notification_text_format=None))
    assert message.channel_text(NotificationChannel.Slack) is None
    assert message.channel_text_chunks(NotificationChannel.Slack, 3000) == []
    assert manager.get_notification_text_format(NotificationChannel.WebPush) is None
    assert manager.get_notification_text_format(NotificationChannel.WechatClawBot) is None
    assert manager.get_notification_text_format(NotificationChannel.DingTalk) == NotificationTextFormat.MARKDOWN


def test_telegram_channel_summary_includes_detail_link_without_changing_legacy_rich_message():
    """
    详情链接经过真实 Markdown 转换仍是链接，原有 Rich Message 不被添加内容。
    """
    from app.modules.telegram.telegram import Telegram

    message = _message()
    message.link = 'https://example.com/?a=1&b="value"'
    rich, rich_message_format, _fallback = telegram_notification_rich_payload(message)
    converted = "".join(chunk["html"] for chunk in Telegram._build_rich_message_chunks(rich, rich_message_format))
    assert '<a href="https://example.com/?a=1&amp;b=%22value%22">查看详情</a>' in converted
    assert "&lt;a href" not in converted
    message.rich_content = None
    message.rich_message = "原有完整 Rich Message"
    assert telegram_notification_rich_payload(message)[0] == message.rich_message


def test_telegram_notification_sections_have_native_list_indentation():
    """
    真实转换产物应包含分节标题和缩进列表，而非全是同级普通段落。
    """
    from app.modules.telegram.telegram import Telegram

    message = Message(rich_content=NotificationContent(title="签到结果", blocks=[
        NotificationBlock(title="统计", text="本次 47"),
        NotificationBlock(title="失败 · 9"),
        NotificationBlock(title="Cookie已失效", text="站点一、站点二"),
        NotificationBlock(title="网络失败", text="站点三"),
        NotificationBlock(title="成功 · 28"),
        NotificationBlock(title="签到成功", text="站点四、站点五"),
    ]))
    rich, rich_message_format, _fallback = telegram_notification_rich_payload(message)
    body = "".join(chunk["html"] for chunk in Telegram._build_rich_message_chunks(rich, rich_message_format))
    assert "<h3>失败 · 9</h3>" in body
    assert "<h3>成功 · 28</h3>" in body
    assert "<h2>签到结果</h2>" in body
    assert body.count("<li>") == 3
    assert "<b>Cookie已失效</b><br>站点一、站点二" in body
    assert "<b>签到成功</b><br>站点四、站点五" in body


def test_telegram_long_section_list_splits_without_losing_items():
    """
    原因很多时由真实转换器拆分长列表，各组和对应名单仍完整保留。
    """
    from app.modules.telegram.telegram import Telegram

    blocks = [NotificationBlock(title="访问失败 · 150")]
    blocks.extend(NotificationBlock(title=f"失败原因{index}：" + "网络连接失败" * 20,
                                    text=f"完整站点{index:03d}") for index in range(150))
    message = Message(rich_content=NotificationContent(title="签到结果", blocks=blocks))
    rich, rich_message_format, _fallback = telegram_notification_rich_payload(message)
    chunks = Telegram._build_rich_message_chunks(rich, rich_message_format)
    assert len(chunks) > 1
    body = "".join(chunk["html"] for chunk in chunks)
    assert all(body.count(f"完整站点{index:03d}") == 1 for index in range(150))


def test_host_renders_raw_data_safely_for_every_declared_format():
    """
    同一份结构化数据按能力生成语法，站点文本不能注入格式、链接或提醒。
    """
    from app.schemas.notification import NotificationTextFormat

    content = NotificationContent(title="站点自动签到", blocks=[NotificationBlock(
        title="站*点_", text="<!channel> [链接](https://bad.example) **成功**")])
    for text_format in NotificationTextFormat:
        text = content.render(text_format)
        assert "<!channel>" not in text
        assert "\n# " not in text
    assert "*站＊点＿*" in content.render(NotificationTextFormat.MRKDWN)
    card_markdown = content.render(NotificationTextFormat.CARD_MARKDOWN)
    assert "### 站＊点＿" in card_markdown
    assert "＜!channel＞ ［链接］(https://bad.example) ＊＊成功＊＊" in card_markdown
    assert "&#" not in card_markdown


def test_host_telegram_html_preserves_literal_content():
    """
    宿主生成的 Telegram HTML 保留特殊字符原意，不产生注入标签、链接或提醒。
    """
    from app.schemas.notification import NotificationTextFormat

    content = NotificationContent(title="站点自动签到", blocks=[NotificationBlock(
        title="站*点_", text="<!channel> [链接](https://bad.example) <a href=\"https://bad.example\">x</a> @all")])
    converted = content.render(NotificationTextFormat.RICH_HTML)
    assert "<b>站*点_</b>" in converted
    assert "&lt;!channel&gt;" in converted
    assert '<a href="https://bad.example"' not in converted
    assert "@\u200ball" in converted
    assert "<h3>站点自动签到</h3>" in converted

def _card_content() -> NotificationContent:
    """
    构造包含并排字段、整行字段、链接和折叠段落的通知。
    """
    from app.schemas.message import NotificationField, NotificationLink

    return NotificationContent(
        title="剧集 S01 已暂停",
        fields=[NotificationField("类型", "电视剧"), NotificationField("季号", "S01"),
                NotificationField("用户", "admin"), NotificationField("原因", "<b>注入</b> [x](https://bad.example)",
                                                                       full_width=True)],
        links=[NotificationLink("TMDB", "https://www.themoviedb.org/tv/1?q=(a)|b>c")],
        blocks=[NotificationBlock(title="剧情简介", text="第一行\n第二行", collapsed=True)],
        footer="来源：测试插件",
    )


def test_structured_fields_render_as_paired_table_for_telegram():
    """
    Telegram 卡片总标题使用 h3，字段两两并排，落单和整行字段跨列，链接在表格末行，折叠段落可展开，页脚使用 footer。
    """
    from app.schemas.notification import NotificationTextFormat

    html = _card_content().render(NotificationTextFormat.RICH_HTML)
    assert html.startswith("<h3>剧集 S01 已暂停</h3>")
    assert ("<tr><td>类型</td><td><b>电视剧</b></td><td>季号</td><td><b>S01</b></td></tr>"
            "<tr><td>用户</td><td colspan=\"3\">admin</td></tr>") in html
    assert "<td colspan=\"3\">&lt;b&gt;注入&lt;/b&gt; [x](https://bad.example)</td>" in html
    assert '<tr><td>链接</td><td colspan="3"><a href="https://www.themoviedb.org/tv/1?q=(a)|b&gt;c">TMDB</a>' in html
    assert "<blockquote expandable><b>剧情简介</b><br>第一行<br>第二行</blockquote>" in html
    assert "<footer>来源：测试插件</footer>" in html
    assert html.index("<table") < html.index("<blockquote") < html.index("<footer>来源：测试插件</footer>")


def test_structured_fields_without_pairs_use_two_columns():
    """
    没有并排字段时表格只有两列，不输出跨列属性。
    """
    from app.schemas.message import NotificationField
    from app.schemas.notification import NotificationTextFormat

    html = NotificationContent(fields=[NotificationField("原因", "缺资源", full_width=True)]).render(
        NotificationTextFormat.RICH_HTML)
    assert "<tr><td>原因</td><td>缺资源</td></tr>" in html
    assert "colspan" not in html


def test_feishu_card_markdown_renders_fields_as_table_groups_and_date_without_entities():
    """
    飞书卡片将签到统计字段排成表格，分组标题与正文保留层次，日期连字符不变成数字实体。
    """
    from app.schemas.message import NotificationField
    from app.schemas.notification import NotificationTextFormat

    content = NotificationContent(
        title="站点自动签到",
        fields=[
            NotificationField("日期", "2026-12-19"),
            NotificationField("方式", "自动签到"),
            NotificationField("已选", "8 个"),
            NotificationField("本次", "8 个"),
            NotificationField("确认签到", "6 个"),
            NotificationField("仅登录", "1 个"),
            NotificationField("失败", "1 个"),
            NotificationField("下次执行", "1 个"),
        ],
        blocks=[
            NotificationBlock(title="登录或访问失败 · 1", text="Cookie / Token / 登录状态异常：示例站B"),
            NotificationBlock(title="仅确认登录 · 1", text="登录成功，签到未确认：示例站A", collapsed=True),
            NotificationBlock(title="确认签到成功 · 6", text="签到成功：示例站A、示例站B", collapsed=True),
        ],
        footer="仅登录不计入签到成功。",
    )
    text = content.render(NotificationTextFormat.CARD_MARKDOWN)
    assert "2026-12-19" in text
    assert "&#45;" not in text and "&#" not in text
    assert "**日期**：" not in text
    assert "| 字段 | 值 | 字段 | 值 |" in text
    assert "| 日期 | 2026-12-19 | 方式 | 自动签到 |" in text
    assert "| 确认签到 | 6 个 | 仅登录 | 1 个 |" in text
    assert "### 登录或访问失败 · 1\nCookie / Token / 登录状态异常：示例站B" in text
    assert "### 仅确认登录 · 1\n登录成功，签到未确认：示例站A" in text
    assert "### 确认签到成功 · 6\n签到成功：示例站A、示例站B" in text
    assert text.endswith("仅登录不计入签到成功。")
    assert "站点自动签到" not in text


def test_feishu_card_markdown_renders_full_width_fields_links_and_collapsed_text():
    """
    飞书卡片处理整行字段、链接和折叠段落原文，字段表格不输出数字实体。
    """
    from app.schemas.notification import NotificationTextFormat

    text = _card_content().render(NotificationTextFormat.CARD_MARKDOWN)
    assert text.startswith("| 字段 | 值 | 字段 | 值 |\n| --- | --- | --- | --- |")
    assert "| 类型 | 电视剧 | 季号 | S01 |" in text
    assert "| 用户 | admin |  |  |" in text
    assert "| 原因 | ＜b＞注入＜/b＞ ［x］(https://bad.example) |  |  |" in text
    assert "[TMDB](https://www.themoviedb.org/tv/1?q=%28a%29|b%3Ec)" in text
    assert "### 剧情简介\n第一行\n第二行" in text
    assert text.endswith("来源：测试插件")
    assert "&#" not in text


def test_feishu_card_markdown_full_width_only_fields_use_two_column_table():
    """
    只有整行字段时使用两列表格，不生成空的并排字段列。
    """
    from app.schemas.message import NotificationField
    from app.schemas.notification import NotificationTextFormat

    text = NotificationContent(fields=[NotificationField("原因", "缺资源", full_width=True)]).render(
        NotificationTextFormat.CARD_MARKDOWN)
    assert text == "| 字段 | 值 |\n| --- | --- |\n| 原因 | 缺资源 |"


def test_feishu_card_markdown_groups_section_entries_as_list_items():
    """
    单独标题开启分节，节内标题正文对以列表项归入对应分节。
    """
    from app.schemas.notification import NotificationTextFormat

    content = NotificationContent(blocks=[
        NotificationBlock(title="统计", text="本次 47"),
        NotificationBlock(title="失败 · 9"),
        NotificationBlock(title="Cookie已失效", text="站点一\n站点二"),
        NotificationBlock(title="网络失败", text="站点三"),
    ])
    text = content.render(NotificationTextFormat.CARD_MARKDOWN)
    assert "### 统计\n本次 47" in text
    assert "### 失败 · 9" in text
    assert "- **Cookie已失效**\n  站点一\n  站点二" in text
    assert "- **网络失败**\n  站点三" in text


def test_feishu_card_markdown_blocks_injection_without_numeric_entities():
    """
    卡片格式阻断 Markdown、HTML、表格、列表和提醒注入，同时保留普通日期与标点。
    """
    from app.schemas.message import NotificationField
    from app.schemas.notification import NotificationTextFormat

    content = NotificationContent(fields=[NotificationField("日期", "2026-12-19")], blocks=[
        NotificationBlock(title="站*点_", text=(
            "@all <at id=all></at> [x](https://bad.example) **粗体** | a | b |\n"
            "# 标题\n- 列表\n1. 编号\n---"
        )),
    ])
    text = content.render(NotificationTextFormat.CARD_MARKDOWN)
    assert "2026-12-19" in text
    assert "&#" not in text
    assert "<at" not in text and "**粗体**" not in text and "[x]" not in text
    assert "| a | b |" not in text
    assert "\n# " not in text and "\n- 列表" not in text and "\n1. 编号" not in text and "\n---" not in text
    assert "@\u200ball" in text
    assert "＃ 标题" in text and "－ 列表" in text and "1． 编号" in text


def test_feishu_card_field_tables_obey_platform_row_and_table_limits():
    """
    超过飞书单个组件表格与行数限制的字段继续以文本行保留，内容不丢失。
    """
    from app.schemas.message import NotificationField
    from app.schemas.notification import NotificationTextFormat

    fields = [NotificationField(f"字段{index}", f"值{index}") for index in range(42)]
    text = NotificationContent(fields=fields).render(NotificationTextFormat.CARD_MARKDOWN)
    tables = [paragraph for paragraph in text.split("\n\n") if paragraph.startswith("| 字段 |")]
    assert len(tables) == 4
    assert all(len(table.splitlines()) <= 7 for table in tables)
    assert "- **字段40**：值40" in text
    assert "- **字段41**：值41" in text


def test_structured_links_escape_link_syntax_for_markdown_channels():
    """
    Markdown 与 mrkdwn 链接对会截断语法的地址字符做百分号编码，标题不在正文中重复。
    """
    from app.schemas.notification import NotificationTextFormat

    content = _card_content()
    markdown = content.render(NotificationTextFormat.MARKDOWN)
    assert "[TMDB](https://www.themoviedb.org/tv/1?q=%28a%29|b%3Ec)" in markdown
    assert "**原因**：＜b＞注入＜/b＞ \\[x\\]\\(https://bad\\.example\\)" in markdown
    assert "剧集 S01 已暂停" not in markdown
    mrkdwn = content.render(NotificationTextFormat.MRKDWN)
    assert "<https://www.themoviedb.org/tv/1?q=(a)%7Cb%3Ec|TMDB>" in mrkdwn
    assert "*类型*：电视剧" in mrkdwn
    assert markdown.endswith("\n\n来源：测试插件")
    assert mrkdwn.endswith("\n\n来源：测试插件")


def test_structured_plain_text_has_no_markup_or_title():
    """
    纯文本回退保留原文，不带转义符、HTML 实体或总标题。
    """
    text = _card_content().plain_text()
    assert text.startswith("类型：电视剧\n季号：S01")
    assert "原因：<b>注入</b> [x](https://bad.example)" in text
    assert "TMDB：https://www.themoviedb.org/tv/1?q=(a)|b>c" in text
    assert "剧情简介\n第一行\n第二行" in text
    assert text.endswith("\n\n来源：测试插件")
    assert "剧集 S01 已暂停" not in text
    assert "&" not in text and "\\" not in text


def test_notification_content_to_dict_omits_empty_extensions_and_default_collapsed():
    """
    只含标题与普通段落的序列化保留旧键集合；有扩展字段或折叠标记时完整输出。
    """
    legacy = NotificationContent(title="签到结果", blocks=[NotificationBlock(title="成功", text="站点一")])
    assert legacy.to_dict() == {
        "title": "签到结果",
        "blocks": [{"title": "成功", "text": "站点一"}],
    }
    rich = _card_content().to_dict()
    assert set(rich) == {"title", "blocks", "fields", "links", "footer"}
    assert rich["blocks"] == [{"title": "剧情简介", "text": "第一行\n第二行", "collapsed": True}]
    assert rich["footer"] == "来源：测试插件"


def test_oversized_collapsed_block_degrades_to_splittable_paragraph():
    """
    超过原子块上限的折叠段落改为普通段落，避免 Telegram 无法分段。
    """
    from app.schemas.notification import NotificationTextFormat

    content = NotificationContent(blocks=[NotificationBlock(title="诊断", text="长" * 8000, collapsed=True)])
    html = content.render(NotificationTextFormat.RICH_HTML)
    assert "<blockquote" not in html
    assert html.startswith("<p><b>诊断</b><br>")


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "data:text/html,x", "https://user:pass@example.com/", "https://example.com/a b",
    " https://example.com/", "file:///etc/passwd", "https://exa\\mple.com/",
])
def test_notification_link_rejects_unsafe_urls(url):
    """
    链接只接受不含凭据、空白和反斜杠的 http(s) 地址。
    """
    from app.schemas.message import NotificationLink

    with pytest.raises(ValueError):
        NotificationLink("坏链接", url)


@pytest.mark.parametrize("image,native,expected", [
    ("https://image.tmdb.org/t/p/w500/a.jpg", False, True),
    ("https://image.tmdb.org/t/p/w500/a.jpg", True, False),
    ("/config/temp/cover.jpg", False, False),
    ("data:image/png;base64,AAAA", False, False),
    ("http://192.168.1.2:32400/photo/:/transcode?url=/library/1/thumb&X-Plex-Token=abc", False, True),
    ("https://image.tmdb.org/t/p/w500/a b.jpg", False, False),
])
def test_telegram_structured_content_prepends_safe_cover(image, native, expected):
    """
    Telegram 结构化富文本按原地址前置安全 http(s) 封面，原图模式、本地或内联图片以及不安全的地址不进入正文。
    """
    from app.modules.telegram.telegram import Telegram

    message = Message(title="标题", text="正文", image=image, native_image=native, rich_content=_card_content())
    rich, rich_message_format, fallback = telegram_notification_rich_payload(message)
    assert rich_message_format == "html"
    assert rich.startswith(f'<img src="{html_lib.escape(image, quote=True)}">') is expected
    assert "<table bordered striped compact>" in rich
    assert Telegram._build_rich_message_chunks(rich, rich_message_format)
    assert "TMDB" in fallback


@pytest.mark.parametrize("link", ["#/plugins?id=demo", "magnet:?xt=urn:btih:abc", "javascript:alert(1)"])
def test_telegram_structured_content_omits_non_http_detail_link(link):
    """
    结构化富文本只为安全 http(s) 地址附加详情入口，站内路由和其他协议不进入正文且不影响编码。
    """
    from app.modules.telegram.telegram import Telegram

    message = Message(title="标题", text="正文", link=link, rich_content=_card_content())
    rich, rich_message_format, _ = telegram_notification_rich_payload(message)
    assert "查看详情" not in rich
    assert Telegram._build_rich_message_chunks(rich, rich_message_format)


def test_telegram_structured_content_with_https_link_appends_detail_entry():
    """
    安全 http(s) 地址作为详情入口附加在结构化正文末尾。
    """
    message = Message(title="标题", text="正文", link="https://example.com/a?b=1", rich_content=_card_content())
    rich, _, _ = telegram_notification_rich_payload(message)
    assert rich.endswith('<a href="https://example.com/a?b=1">查看详情</a>')


def test_telegram_structured_content_over_protocol_limit_falls_back_to_plain_text():
    """
    宿主生成的结构化 HTML 超出 Telegram 元素上限时不使用富文本，消息改走普通标题和正文。
    """
    from app.adapters.external.telegram import prepare_telegram_notification, telegram_notification_rich_source

    message = Message(title="标题", text="正文回退", rich_content=NotificationContent(
        blocks=[NotificationBlock(text="ok\n" * 2600)]))
    assert telegram_notification_rich_source(message) == (None, "markdown")
    assert telegram_notification_rich_payload(message) == (None, "markdown", None)
    scene = Message(ctype=ContentType.OrganizeSuccess, content_generated=True, title="", text="",
                    rich_content=message.rich_content)
    hint = prepare_telegram_notification(scene)
    assert (hint.title, hint.text, hint.rich_content) == ("organizeSuccess 通知", "业务操作已完成", None)


def test_collapsed_block_size_counts_escaped_markup():
    """
    折叠段落按转义后的体积判断，原文较短但实体和换行展开后超限的段落改为普通段落。
    """
    from app.schemas.notification import NotificationTextFormat

    content = NotificationContent(blocks=[NotificationBlock(title="诊断", text="<\n" * 6000, collapsed=True)])
    assert len(("<\n" * 6000).encode("utf-8")) < 16384
    assert "<blockquote" not in content.render(NotificationTextFormat.RICH_HTML)


def test_telegram_native_image_caption_html_and_other_channels_unchanged(tmp_path):
    """
    Telegram 原图结构化图注仅在 Telegram 原图路径生效，其他通知渠道的原图降级与富文本渲染不受影响。
    """
    from app.adapters.external.telegram import telegram_native_image_caption_html
    from app.application.messaging.attachment import notification_parts

    local_img = tmp_path / "cover.jpg"
    local_img.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF")
    content = NotificationContent(
        blocks=[
            NotificationBlock(title="确认入库", text=""),
            NotificationBlock(title="星际穿越", text="4K 杜比视界"),
        ],
        footer="客厅 Plex",
    )
    message = Message(
        title="入库汇总",
        text=content.plain_text(),
        image=str(local_img),
        native_image=True,
        rich_content=content,
    )

    # 1. Telegram 原图图注：缺少 content.title 时回退到 message.title，分节条目使用标准 HTML
    caption_html = telegram_native_image_caption_html(message)
    assert caption_html is not None
    assert caption_html.startswith("<b>入库汇总</b>\n\n<b>确认入库</b>")
    assert "• <b>星际穿越</b>\n4K 杜比视界" in caption_html
    assert caption_html.endswith("<i>客厅 Plex</i>")
    assert "<h3>" not in caption_html and "<ul>" not in caption_html
    assert telegram_native_image_caption_html(Message(image=str(local_img), native_image=True, rich_content=NotificationContent())) is None

    # 2. 不支持上传原图的渠道仍按原契约降级本地图片并附加提示，不受 Telegram 改动影响
    for channel, provider in (
        (NotificationChannel.DingTalk, "dingtalk"),
        (NotificationChannel.VoceChat, "vocechat"),
        (NotificationChannel.SynologyChat, "synologychat"),
        (NotificationChannel.WebPush, "webpush"),
        (NotificationChannel.AppPush, "apppush"),
    ):
        parts = notification_parts(message, channel, provider=provider)
        assert len(parts) == 1
        assert parts[0].image is None
        assert parts[0].native_image is False
        assert parts[0].rich_content is None
        assert "[图片未发送：当前渠道不支持上传原图]" in (parts[0].text or "")

    # 3. 支持上传原图的飞书保留卡片富文本 + 独立原图两段，企业微信机器人保留 Markdown 渲染
    feishu = object.__new__(Feishu)
    feishu_parts = feishu._tracked_native_image(message, ("chat_id", "oc_1"))
    assert len(feishu_parts) == 2
    assert "### 确认入库" in feishu_parts[0][0]
    assert message.channel_text(NotificationChannel.Wechat, {"WECHAT_MODE": "bot"}) is not None
    assert "**确认入库**" in (message.channel_text(NotificationChannel.Wechat, {"WECHAT_MODE": "bot"}) or "")
