"""
平台投递冻结计划、确认进度与断点恢复。
"""





from html.parser import HTMLParser
from unittest.mock import Mock

import pytest

from app.adapters.external.telegram import telegram_bot_api_html_plain_text
from app.application.messaging.delivery import (
    NotificationParts,
    claim_notification_part,
    freeze_notification_parts,
    merge_notification_progress,
    observe_notification_progress,
    uses_legacy_attachment_layout,
)
from app.modules.telegram.botapi import TelegramApiError, TelegramNetworkError
from app.modules.telegram.module import TelegramModule
from app.modules.telegram.telegram import Telegram
from app.schemas.message import Message, NotificationBlock, NotificationContent, NotificationField, NotificationLink
from app.schemas.system import NotificationConf
from app.schemas.types import MessageType, NotificationChannel


def _assert_valid_bot_api_html(fragment: str, *, max_utf16_len: int) -> None:
    """
    校验分片仅含 Bot API 标准 HTML 标签、标签闭合平衡且可见 UTF-16 长度不超限。
    """
    allowed = {
        "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
        "code", "pre", "a", "blockquote", "tg-spoiler",
    }
    stack: list[str] = []
    visible: list[str] = []

    class _Checker(HTMLParser):
        """
        检查分片标签合法性与嵌套平衡。
        """

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            """
            验证标签在 Bot API 允许集合内，且不出现嵌套 blockquote。
            """
            assert tag in allowed, f"Bot API HTML 不支持标签 <{tag}>"
            if tag == "blockquote":
                assert "blockquote" not in stack, "Bot API HTML 不支持嵌套 blockquote"
            stack.append(tag)

        def handle_endtag(self, tag: str) -> None:
            """
            验证闭合标签与栈顶严格匹配。
            """
            assert stack and stack[-1] == tag, f"HTML 标签闭合不匹配：期望 {stack[-1] if stack else None}，实际 {tag}"
            stack.pop()

        def handle_data(self, data: str) -> None:
            """
            收集解码后的可见文本用于长度统计。
            """
            visible.append(data)

    checker = _Checker(convert_charrefs=True)
    checker.feed(fragment)
    checker.close()
    assert not stack, f"存在未闭合 HTML 标签：{stack}"
    utf16_len = len("".join(visible).encode("utf-16-le")) // 2
    assert 0 < utf16_len <= max_utf16_len
    assert "<b></b>" not in fragment
    assert "<blockquote expandable></blockquote>" not in fragment
    assert "<blockquote></blockquote>" not in fragment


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



@pytest.mark.parametrize("long_caption", [False, True])
def test_telegram_combined_image_and_file_retry_preserves_original_topic(monkeypatch, tmp_path, long_caption):
    """
    同一业务通知的原图和文件拥有不同分段，限流恢复只再次上传文件。
    """
    api = Mock()
    api.send_photo.return_value = {"message_id": 100}
    api.send_message.return_value = {"message_id": 103}
    detail = "文" * 1300 if long_caption else None
    api.send_document.side_effect = [TelegramApiError("sendDocument", "limited", error_code=429), {"message_id": 101}]
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", auto_start_polling=False)
    monkeypatch.setattr(client, "_is_chat_rate_limited", lambda *_a, **_kw: False)
    config = NotificationConf(id="telegram", name="telegram", type="telegram", enabled=True, identity_namespace="binding")
    module = TelegramModule()
    module._channel = NotificationChannel.Telegram
    monkeypatch.setattr(module, "get_configs", lambda: {"telegram": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)
    path = tmp_path / "report.txt"
    path.write_text("file content")
    image = tmp_path / "original.png"
    content = b"\x89PNG\r\n\x1a\noriginal"
    image.write_bytes(content)
    snapshot = {}
    first = True

    def plan(parts):
        """
        首次保存两组不同分段。
        """
        nonlocal snapshot
        if first:
            snapshot = freeze_notification_parts(snapshot, parts)

    def record(results):
        """
        记录已经获得的真实确认结果。
        """
        nonlocal snapshot
        snapshot = merge_notification_progress(snapshot, results)

    def reserve(part, should_submit):
        """
        恢复沿用同一目标的已保存发送记录。
        """
        nonlocal snapshot
        result, snapshot = claim_notification_part(snapshot, part, initial_attempt=first, should_submit=should_submit)
        return result

    def run():
        """
        由真实的模块拆分并发给同一话题。
        """
        message = Message(
            channel=NotificationChannel.Telegram, source="telegram", userid="123", original_chat_id="-789", thread_id="17",
            title="说明", text=detail, native_image=True, image=str(image), file_path=str(path), parse_mode="plain",
        )
        results = message.collect_delivery_results()
        with observe_notification_progress(record, reserve=reserve, plan=plan):
            module.post_message(message)
        expected_parts = [0, 1, 4096] if long_caption else [0, 4096]
        assert [item.part for item in results] == expected_parts
        assert {item.target_id for item in results} == {"chat:-789:topic:17"}
        return [item.status for item in results]

    confirmed = ["confirmed"] * (2 if long_caption else 1)
    assert run() == [*confirmed, "retryable_failure"]
    first = False
    assert run() == [*confirmed, "confirmed"]
    api.send_photo.assert_called_once()
    assert api.send_photo.call_args.kwargs["photo"] == content
    assert api.send_photo.call_args.kwargs["caption"] == (None if long_caption else "说明")
    if long_caption:
        api.send_message.assert_called_once()
        assert api.send_message.call_args.kwargs["text"] == f"说明\n{detail}"
    else:
        api.send_message.assert_not_called()
    assert api.send_document.call_count == 2
    assert all(call.kwargs["chat_id"] == "-789" and call.kwargs["message_thread_id"] == 17
               and not call.kwargs["caption"] for call in api.send_document.call_args_list)
    assert path.read_text() == "file content"



def test_telegram_resumes_frozen_legacy_file_without_new_image_part(monkeypatch, tmp_path):
    """
    旧组合消息只冻结了文件时，升级后按原受众、编号和摘要恢复该分段。
    """
    api = Mock()
    api.send_document.side_effect = [TelegramApiError("sendDocument", "limited", error_code=429), {"message_id": 102}]
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", auto_start_polling=False)
    monkeypatch.setattr(client, "_is_chat_rate_limited", lambda *_a, **_kw: False)
    config = NotificationConf(id="telegram", name="telegram", type="telegram", enabled=True, identity_namespace="binding")
    module = TelegramModule()
    module._channel = NotificationChannel.Telegram
    monkeypatch.setattr(module, "get_configs", lambda: {"telegram": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)
    path = tmp_path / "report.txt"
    path.write_text("file content")
    snapshot = {}
    first = True

    def reserve(part, should_submit):
        """
        按原认领与分段记录校验提交。
        """
        nonlocal snapshot
        result, snapshot = claim_notification_part(snapshot, part, initial_attempt=first, should_submit=should_submit)
        return result

    def record(results):
        """
        存下原接口的结果供升级后恢复。
        """
        nonlocal snapshot
        snapshot = merge_notification_progress(snapshot, results)

    message = Message(
        channel=NotificationChannel.Telegram, source="telegram", userid="123", title="说明",
        image="https://fixture.example/cover.png", file_path=str(path), parse_mode="plain",
    )
    old_parts = NotificationParts(NotificationChannel.Telegram, config.id, config.identity_namespace)
    with observe_notification_progress(record, reserve=reserve):
        assert not client.send_tracked_attachment(
            message, "123", receipt=lambda *_: None, part_sender=old_parts.send, plan=old_parts.plan,
        )
    assert uses_legacy_attachment_layout(snapshot)
    first = False
    results = message.collect_delivery_results()
    with observe_notification_progress(record, reserve=reserve, legacy_attachment_layout=True):
        module.post_message(message)
    assert [(result.part, result.status) for result in results] == [(0, "confirmed")]
    assert api.send_document.call_count == 2
    api.send_photo.assert_not_called()



@pytest.mark.parametrize("rich_html", [False, True])
def test_telegram_managed_text_does_not_repeat_confirmed_or_unknown_parts(monkeypatch, rich_html):
    """
    普通文本与 HTML 恢复均保留话题和确认状态，HTML 的系统图片不进入冻结计划。
    """
    api = Mock()
    sender = api.send_rich_message if rich_html else api.send_message
    sender.side_effect = [
        {"message_id": 123}, TelegramNetworkError("sendMessage", "timeout"),
    ]
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", TELEGRAM_TOPIC_ID="7", auto_start_polling=False)
    config = NotificationConf(id="telegram", name="telegram", type="telegram", enabled=True, identity_namespace="binding")
    module = TelegramModule()
    module._channel = NotificationChannel.Telegram
    monkeypatch.setattr(module, "get_configs", lambda: {"telegram": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)
    snapshot = {}
    first = True

    def plan(parts):
        """
        首次调用时保存连接内的完整发送清单。
        """
        nonlocal snapshot
        if first:
            snapshot = freeze_notification_parts(snapshot, parts)

    def record(results):
        """
        保存当前认领获得的新发送状态。
        """
        nonlocal snapshot
        snapshot = merge_notification_progress(snapshot, results)

    def reserve(part, should_submit):
        """
        根据当前认领和保存的地址决定是否可以发送。
        """
        nonlocal snapshot
        result, snapshot = claim_notification_part(snapshot, part, initial_attempt=first, should_submit=should_submit)
        return result

    def run():
        """
        从通知模块发送需要两段的纯文本。
        """
        message = Message(
            channel=NotificationChannel.Telegram, mtype=MessageType.Subscribe, parse_mode="plain", text="文" * 4200,
            rich_message="<p>" + "界" * 12000 + "</p>" if rich_html else None,
            rich_message_format="html" if rich_html else "markdown",
            image="https://fixture.example/system-cover.jpg" if rich_html else None,
        )
        results = message.collect_delivery_results()
        with observe_notification_progress(record, reserve=reserve, plan=plan):
            module.post_message(message)
        return [(item.target_id, item.status) for item in results]

    monkeypatch.setattr(config, "switchs", [MessageType.Subscribe.value])
    expected = [("chat:-100:topic:7", "confirmed"), ("chat:-100:topic:7", "unknown")]
    assert run() == expected
    first = False
    assert run() == expected
    assert sender.call_count == 2
    if rich_html:
        api.send_message.assert_not_called()
        api.send_photo.assert_not_called()
        assert "system-cover.jpg" not in str(snapshot)
        assert len(snapshot) == 2
    assert {item["message_id"] for item in snapshot.values() if item["status"] == "confirmed"} == {"123"}
    assert all(call.kwargs["chat_id"] == "-100" and call.kwargs["message_thread_id"] == 7
               for call in sender.call_args_list)



@pytest.mark.parametrize("rich_html", [False, True])
@pytest.mark.parametrize("received_reply", [True, False])
@pytest.mark.parametrize("force_reply", [True, False])
def test_telegram_rich_fallback_requires_confirmed_rejection(monkeypatch, received_reply, force_reply, rich_html):
    """
    富文本降级只发生在平台明确拒绝后，并保留原话题。
    """
    api = Mock()
    api.send_rich_message.side_effect = (
        TelegramApiError("sendRichMessage", "method unavailable", 404)
        if received_reply else TelegramNetworkError("sendRichMessage", "timeout")
    )
    api.send_message.return_value = {"message_id": 31}
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", TELEGRAM_TOPIC_ID="7", auto_start_polling=False)
    planned = Mock()
    delivered = Mock()

    def submit(_target, _part, _content, _should_submit, send):
        """
        在独立平台测试中立即调用已组装的计划提交操作。
        """
        result = send()
        return result[0], result[1]

    message = Message(text="标题", force_reply=force_reply, original_chat_id="-100" if force_reply else None,
                      original_message_id=81 if force_reply else None, thread_id="7" if force_reply else None)
    assert client.send_tracked_message(
        message, None, rich_message="<b>标题</b>" if rich_html else "**标题**",
        rich_message_format="html" if rich_html else "markdown",
        receipt=delivered, part_sender=submit, plan=planned,
    ) is received_reply
    api.send_rich_message.assert_called_once()
    if force_reply:
        assert api.send_rich_message.call_args.kwargs["reply_parameters"] == {"message_id": 81}
        assert api.send_rich_message.call_args.kwargs["reply_markup"]["force_reply"]
    if received_reply:
        context = {"reply_markup": api.send_rich_message.call_args.kwargs["reply_markup"], "reply_to_message_id": 81} if force_reply else {}
        api.send_message.assert_called_once_with(
            chat_id="-100", text="标题" if rich_html else "**标题**", parse_mode="", message_thread_id=7, **context,
        )
        delivered.assert_called_once_with("chat:-100:topic:7", 0, "confirmed", None)
    else:
        api.send_message.assert_not_called()
        delivered.assert_called_once_with("chat:-100:topic:7", 0, "unknown", "response_unconfirmed")



def test_telegram_managed_edit_preserves_original_message_after_restart(monkeypatch):
    """
    确认原群消息已经编辑，恢复时跳过确认，旧连接或新目标不能替代原消息。
    """
    api = Mock()
    api.edit_message_text.side_effect = TelegramApiError("editMessageText", "message is not modified", 400)
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", auto_start_polling=False)
    config = NotificationConf(id="telegram", name="telegram", type="telegram", enabled=True, identity_namespace="binding")
    module = TelegramModule()
    module._channel = NotificationChannel.Telegram
    monkeypatch.setattr(module, "get_configs", lambda: {"telegram": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)
    message = Message(
        channel=NotificationChannel.Telegram, userid="111", original_chat_id="-200", original_message_id=41,
        thread_id="7", text="选项", parse_mode="plain", buttons=[[{"text": "确认", "callback_data": "fixture"}]],
    )
    results = message.collect_delivery_results()
    progress = {}
    for initial in (True, False):
        results.clear()
        with _observe_recovery(progress, initial=initial):
            module.post_message(message)
        assert [(item.target_id, item.status) for item in results] == [("chat:-200:topic:7", "confirmed")]
    api.edit_message_text.assert_called_once()
    assert api.edit_message_text.call_args.kwargs["message_id"] == 41
    assert api.edit_message_text.call_args.kwargs["chat_id"] == "-200"
    assert api.edit_message_text.call_args.kwargs["reply_markup"]["inline_keyboard"]
    api.send_message.assert_not_called()



def test_telegram_tracked_voice_preserves_source_after_unknown_result(monkeypatch, tmp_path):
    """
    语音读取后提交一次，超时状态和源文件都可供后台恢复核对。
    """
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"fixture-audio")
    api = Mock()
    api.send_voice.side_effect = TelegramNetworkError("sendVoice", "timeout")
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", auto_start_polling=False)
    receipt = Mock()
    plan = Mock()

    def submit(_target, _part, _content, _should_submit, send):
        """
        调用真实附件发送并返回平台分类。
        """
        result = send()
        return result[0], result[1]

    assert not client.send_tracked_attachment(
        Message(voice_path=str(audio)), "42", receipt=receipt, part_sender=submit, plan=plan,
    )
    assert audio.read_bytes() == b"fixture-audio"
    api.send_voice.assert_called_once()
    assert api.send_voice.call_args.kwargs["chat_id"] == "42"
    receipt.assert_called_once_with("chat:42", 0, "unknown", "response_unconfirmed")


def test_telegram_tracked_native_image_renders_rich_content_html_caption(monkeypatch, tmp_path):
    """
    本地原图携带结构化通知时，Telegram sendPhoto 使用 HTML 图注而非纯文本，且忽略默认详情链接。
    """
    api = Mock()
    api.send_photo.return_value = {"message_id": 201}
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", auto_start_polling=False)
    monkeypatch.setattr(client, "_is_chat_rate_limited", lambda *_a, **_kw: False)
    config = NotificationConf(id="telegram", name="telegram", type="telegram", enabled=True, identity_namespace="binding")
    module = TelegramModule()
    module._channel = NotificationChannel.Telegram
    monkeypatch.setattr(module, "get_configs", lambda: {"telegram": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)

    image = tmp_path / "cirvel-notify-1.jpg"
    raw_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF"
    image.write_bytes(raw_bytes)
    rich_content = NotificationContent(
        title="星际穿越 <2014>",
        fields=[
            NotificationField(label="画质", value="4K · 杜比视界 & HEVC", full_width=True),
            NotificationField(label="音轨", value="国语 · 英语 Atmos", full_width=True),
        ],
        links=[NotificationLink(label="TMDB", url="https://www.themoviedb.org/movie/157336")],
        blocks=[
            NotificationBlock(title=None, text="新增科幻电影 · 评分 8.5"),
            NotificationBlock(title="剧情简介", text="穿过虫洞寻找新家园 @all", collapsed=True),
        ],
        footer="客厅 Plex",
    )
    message = Message(
        channel=NotificationChannel.Telegram,
        source="telegram",
        userid="123",
        original_chat_id="-789",
        thread_id="17",
        title="星际穿越 <2014>",
        text=rich_content.plain_text(),
        image=str(image),
        native_image=True,
        link="https://moviepilot.example/#/plugins?id=Cirvel",
        buttons=[[{"text": "打开", "url": "https://example.com"}]],
        rich_content=rich_content,
    )
    progress = {}
    results = message.collect_delivery_results()
    with _observe_recovery(progress, initial=True):
        module.post_message(message)

    assert [(item.part, item.status) for item in results] == [(0, "confirmed")]
    api.send_photo.assert_called_once()
    api.send_message.assert_not_called()
    kwargs = api.send_photo.call_args.kwargs
    assert kwargs["chat_id"] == "-789"
    assert kwargs["message_thread_id"] == 17
    assert kwargs["photo"] == raw_bytes
    assert kwargs["parse_mode"] == "HTML"
    assert kwargs["reply_markup"]["inline_keyboard"][0][0]["text"] == "打开"
    assert "fallback_text" not in kwargs
    assert "fallback_parse_mode" not in kwargs
    caption = kwargs["caption"]
    _assert_valid_bot_api_html(caption, max_utf16_len=1024)
    assert "<b>星际穿越 &lt;2014&gt;</b>" in caption
    assert "<b>画质</b>：4K · 杜比视界 &amp; HEVC" in caption
    assert '<a href="https://www.themoviedb.org/movie/157336">TMDB</a>' in caption
    assert "<blockquote expandable><b>剧情简介</b>\n穿过虫洞寻找新家园 @\u200ball</blockquote>" in caption
    assert caption.endswith("<i>客厅 Plex</i>")
    assert "moviepilot.example" not in caption


def test_telegram_tracked_native_image_splits_long_rich_caption_and_recovers(monkeypatch, tmp_path):
    """
    富文本图注超过 1024 可见 UTF-16 字符时按标签边界拆分到后续消息，限流重试只补发未确认分段。
    """
    api = Mock()
    api.send_photo.return_value = {"message_id": 301}
    api.send_message.side_effect = [TelegramApiError("sendMessage", "limited", error_code=429), {"message_id": 302}]
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", auto_start_polling=False)
    monkeypatch.setattr(client, "_is_chat_rate_limited", lambda *_a, **_kw: False)
    config = NotificationConf(id="telegram", name="telegram", type="telegram", enabled=True, identity_namespace="binding")
    module = TelegramModule()
    module._channel = NotificationChannel.Telegram
    monkeypatch.setattr(module, "get_configs", lambda: {"telegram": config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    monkeypatch.setattr(module, "get_instance", lambda _: client)

    image = tmp_path / "long-rich.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nlongrich")
    long_plot = ("电影简介🎬&测试" * 160) + "结尾标记"
    rich_content = NotificationContent(
        title="超长剧集入库",
        fields=[NotificationField(label="画质", value="4K HDR", full_width=True)],
        blocks=[NotificationBlock(title="分集详情", text=long_plot, collapsed=True)],
        footer="书房 Plex",
    )
    progress = {}

    def deliver(*, initial: bool) -> list[tuple[int, str]]:
        """
        使用同一消息内容执行首投或恢复投递。
        """
        message = Message(
            channel=NotificationChannel.Telegram,
            source="telegram",
            userid="123",
            original_chat_id="-789",
            thread_id="9",
            title="超长剧集入库",
            text=rich_content.plain_text(),
            image=str(image),
            native_image=True,
            buttons=[[{"text": "确认", "callback_data": "ok"}]],
            rich_content=rich_content,
        )
        results = message.collect_delivery_results()
        with _observe_recovery(progress, initial=initial):
            module.post_message(message)
        return [(item.part, item.status) for item in results]

    assert deliver(initial=True) == [(0, "confirmed"), (1, "retryable_failure")]
    assert deliver(initial=False) == [(0, "confirmed"), (1, "confirmed")]

    api.send_photo.assert_called_once()
    assert api.send_message.call_count == 2
    photo_kwargs = api.send_photo.call_args.kwargs
    follow_kwargs = api.send_message.call_args.kwargs
    assert photo_kwargs["parse_mode"] == "HTML"
    assert follow_kwargs["parse_mode"] == "HTML"
    assert photo_kwargs["reply_markup"] is not None
    assert "reply_markup" not in follow_kwargs
    assert photo_kwargs["message_thread_id"] == 9
    assert follow_kwargs["message_thread_id"] == 9
    _assert_valid_bot_api_html(photo_kwargs["caption"], max_utf16_len=1024)
    _assert_valid_bot_api_html(follow_kwargs["text"], max_utf16_len=4096)
    combined_plain = (
        telegram_bot_api_html_plain_text(photo_kwargs["caption"])
        + telegram_bot_api_html_plain_text(follow_kwargs["text"])
    )
    assert "超长剧集入库" in combined_plain
    assert "结尾标记" in combined_plain
    assert "书房 Plex" in combined_plain


def test_telegram_tracked_native_image_rich_fallback_on_platform_rejection(monkeypatch, tmp_path):
    """
    原图 HTML 图注被平台明确以 400 拒绝时，降级发送无标签源码的纯文本并保留话题和按钮。
    """
    api = Mock()
    api.send_photo.side_effect = TelegramApiError("sendPhoto", "Bad Request: wrong file", 400)
    api.send_message.return_value = {"message_id": 401}
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", TELEGRAM_TOPIC_ID="7", auto_start_polling=False)
    image = tmp_path / "fallback.jpg"
    image.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF")
    receipt = Mock()
    plan = Mock()

    def submit(_target, _part, _content, _should_submit, send):
        """
        直接执行单个分段的提交回调。
        """
        result = send()
        return result[0], result[1]

    message = Message(
        title="入库提醒",
        text="纯文本回退",
        image=str(image),
        native_image=True,
        buttons=[[{"text": "查看", "url": "https://example.com"}]],
        rich_content=NotificationContent(
            title="入库提醒",
            fields=[NotificationField(label="画质", value="4K")],
            footer="客厅 Plex",
        ),
    )
    assert client.send_tracked_image(message, None, receipt=receipt, part_sender=submit, plan=plan) is True
    api.send_photo.assert_called_once()
    api.send_message.assert_called_once()
    fallback_kwargs = api.send_message.call_args.kwargs
    assert fallback_kwargs["chat_id"] == "-100"
    assert fallback_kwargs["message_thread_id"] == 7
    assert fallback_kwargs["parse_mode"] == ""
    assert fallback_kwargs["reply_markup"] is not None
    assert "<b>" not in fallback_kwargs["text"]
    assert "入库提醒" in fallback_kwargs["text"]
    assert "画质：4K" in fallback_kwargs["text"]
    receipt.assert_called_once_with("chat:-100:topic:7", 0, "confirmed", None)


@pytest.mark.parametrize("rich_message,rich_format,expected_mode,expected_snippet", [
    (
        "<h3>标题</h3><table bordered><tbody><tr><td>画质</td><td>4K</td></tr></tbody></table>"
        "<blockquote><blockquote><p>引用 &mdash; 正文</p></blockquote></blockquote><footer>来源</footer>",
        "html",
        "HTML",
        "<b>标题</b>",
    ),
    (
        "# Markdown 标题\n\n**加粗** *斜体* `code` [链接](https://example.com)\n\n> 引用正文",
        "markdown",
        "HTML",
        "<b>Markdown 标题</b>",
    ),
    (
        "<script>alert(1)</script>",
        "html",
        "MarkdownV2",
        "普通回退正文",
    ),
])
def test_telegram_tracked_native_image_supports_rich_message_and_rejects_invalid_html(
    monkeypatch, tmp_path, rich_message, rich_format, expected_mode, expected_snippet,
):
    """
    原图支持 HTML 与 Markdown 富文本消息转换，非法 HTML 富文本安全退回普通图注路径。
    """
    api = Mock()
    api.send_photo.return_value = {"message_id": 501}
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", auto_start_polling=False)
    image = tmp_path / "rich-msg.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nrichmsg")
    receipt = Mock()
    plan = Mock()

    def submit(_target, _part, _content, _should_submit, send):
        """
        直接执行单个分段的提交回调。
        """
        result = send()
        return result[0], result[1]

    message = Message(
        title="普通标题",
        text="普通回退正文",
        image=str(image),
        native_image=True,
        rich_message=rich_message,
        rich_message_format=rich_format,
    )
    assert client.send_tracked_image(message, None, receipt=receipt, part_sender=submit, plan=plan) is True
    kwargs = api.send_photo.call_args.kwargs
    assert kwargs["parse_mode"] == expected_mode
    assert expected_snippet in kwargs["caption"]
    if expected_mode == "HTML":
        _assert_valid_bot_api_html(kwargs["caption"], max_utf16_len=1024)
        assert "&mdash;" not in kwargs["caption"]


def test_telegram_tracked_native_image_without_rich_keeps_plain_behavior(monkeypatch, tmp_path):
    """
    不带 rich_content 与 rich_message 的普通原图保持既有 MarkdownV2 默认行为与长文分片策略。
    """
    api = Mock()
    api.send_photo.return_value = {"message_id": 601}
    api.send_message.return_value = {"message_id": 602}
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    client = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", auto_start_polling=False)
    image = tmp_path / "plain.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nplain")
    receipt = Mock()
    plan = Mock()

    def submit(_target, _part, _content, _should_submit, send):
        """
        直接执行单个分段的提交回调。
        """
        result = send()
        return result[0], result[1]

    short_message = Message(title="扫码登录", text="请扫码", image=str(image), native_image=True)
    assert client.send_tracked_image(short_message, None, receipt=receipt, part_sender=submit, plan=plan) is True
    assert api.send_photo.call_args.kwargs["parse_mode"] == "MarkdownV2"
    assert "<b>" not in api.send_photo.call_args.kwargs["caption"]
    api.send_message.assert_not_called()
