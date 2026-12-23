"""
通过真实网关回调、附件密码协议及交互入口验证消息修复，隔离所有外部发送。
"""

import base64
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote

import pytest
from lxml import etree

from app.application.messaging.media import media_interaction_manager
from app.chain.interaction import MediaInteractionChain
from app.domain.context import Context, MediaInfo, TorrentInfo
from app.modules import qqbot
from app.modules.discord import DiscordModule
from app.modules.qqbot import gateway
from app.modules.slack import SlackModule
from app.modules.synologychat import SynologyChatModule
from app.modules.telegram import TelegramModule  # pylint: disable=no-name-in-module
from app.modules.telegram.botapi import TelegramBotApi
from app.modules.telegram.telegram import Telegram
from app.modules.vocechat import VoceChatModule
from app.modules.wechat.wechatbot import WeChatBot
from app.modules.wechatclawbot.wechatclawbot import ILinkClient, WechatClawBot
from app.schemas.types import NotificationChannel


@pytest.mark.parametrize("event", ["C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"])
@pytest.mark.parametrize("text", ["", "Attached review"])
def test_qq_gateway_preserves_attachments(monkeypatch, event, text):
    """
    网关保留获准分发的消息字段，普通群消息始终忽略。
    """
    stop = threading.Event()
    attachments = [{"url": "https://files.invalid/review.pdf", "content_type": "application/pdf"}]
    received = []
    message = {"op": 0, "t": event, "d": {"id": "M1", "content": text,
        "author": {"user_openid": "U1", "member_openid": "U1"}, "group_openid": "G1",
        "attachments": attachments}}

    def websocket(_url, **callbacks):
        """
        仅把固定事件交回真实网关处理函数，不创建网络连接。
        """
        def receive(**_kwargs):
            """
            将固定附件事件交给网关回调并结束隔离的接收循环。
            """
            callbacks["on_message"](None, json.dumps(message))
            stop.set()
        return SimpleNamespace(run_forever=receive)

    monkeypatch.setattr(gateway.websocket, "WebSocketApp", websocket)
    gateway.run_gateway("id", "secret", "review", lambda *_args: "token",
                        lambda _token: "wss://gateway.invalid", received.append, stop, [])
    if event == "GROUP_MESSAGE_CREATE":
        assert received == []
        return
    assert received[0]["attachments"] == attachments
    assert received[0]["content"] == text


def test_wechat_bot_gateway_forwards_supported_file(monkeypatch):
    """
    企业微信支持的文件报文经过真实网关过滤仍能进入统一入口。
    """
    client = object.__new__(WeChatBot)
    client._config_name = "review"
    client._admins = []
    forwarded = Mock()
    monkeypatch.setattr(client, "_remember_target", Mock())
    monkeypatch.setattr(client, "_forward_to_message_chain", forwarded)
    payload = {"body": {"from": {"userid": "U1"}, "msgtype": "file", "chattype": "single",
        "file": {"download_url": "https://files.invalid/review.pdf", "name": "review.pdf"}}}
    client._handle_callback_message(payload)
    forwarded.assert_called_once_with(payload)


@pytest.mark.parametrize("content,mime", [(b"%PDF-1.7 review", "application/pdf"),
    (b"plain review text", "text/plain"), (b"\x89PNG\r\n\x1a\nreview", "image/png")])
def test_clawbot_roundtrips_protocol_cipher_without_file_header_guess(content, mime):
    """
    真实发送端协议生成的密文，接收端必须完整解密并去填充，未知文件头也支持。
    """
    key = bytes(range(16))
    ciphertext = ILinkClient._encrypt_aes_ecb(content, key)
    assert WechatClawBot._decrypt_if_needed(ciphertext, ILinkClient._encode_media_aes_key(key), mime) == content


def test_clawbot_invalid_cipher_is_not_returned_as_plaintext():
    """
    已声明密钥但长度无效的密文必须拒绝，不能当作合法附件返回。
    """
    with pytest.raises(ValueError):
        WechatClawBot._decrypt_if_needed(b"broken", bytes(range(16)).hex(), "application/pdf")


@pytest.mark.parametrize("limit", [1024, 4096])
def test_telegram_long_html_remains_valid_and_complete(limit):
    """
    跨长文本边界的嵌套标签与实体必须合法配平且不丢失换行。
    """
    client = object.__new__(Telegram)
    client._bot = Mock()
    body = "😀&amp;正文\n" * 1000
    html = '<b><a href="https://example.invalid/?a=1&amp;b=2">' + body + '</a></b>'
    client._Telegram__send_long_plain_message(image=None, caption=html, caption_limit=limit,
                                             chat_id="U1", parse_mode="HTML")
    texts = []
    for call in client._api.send_message.call_args_list:
        root = etree.fromstring(("<root>" + call.kwargs["text"] + "</root>").encode())
        text = "".join(root.itertext())
        assert len(text.encode("utf-16-le")) // 2 <= limit
        texts.append(text)
    assert "".join(texts) == ("😀&正文\n" * 1000)


def test_stale_media_button_cannot_select_torrent_as_media(monkeypatch):
    """
    已进入资源阶段的旧媒体按钮不得读取新列表或覆盖已选媒体身份。
    """
    request = media_interaction_manager.create_or_replace("U1", NotificationChannel.Telegram, "review", "user",
        action="Search", keyword="Review", items=[])
    request.phase = "torrent"
    selected = MediaInfo(title="Selected")
    request.current_media = selected
    request.items = [Context(torrent_info=TorrentInfo(title="Resource"))]
    chain = object.__new__(MediaInteractionChain)
    monkeypatch.setattr(chain, "post_message", Mock())
    search = Mock()
    monkeypatch.setattr(chain, "_search_media_resources", search)
    try:
        assert chain.handle_callback_interaction(f"media:{request.request_id}:select:1",
            NotificationChannel.Telegram, "review", "U1", "user")
        assert request.current_media is selected
        search.assert_not_called()
    finally:
        media_interaction_manager.clear()


@pytest.mark.parametrize("encrypt_type,key", [(1, None), (2, bytes(range(16)).hex())])
def test_clawbot_declared_encryption_requires_supported_protocol(monkeypatch, encrypt_type, key):
    """
    已声明加密但缺密钥或模式不支持时，真实附件下载入口必须拒绝返回内容。
    """
    client = object.__new__(WechatClawBot)
    payload = {"url": "https://files.invalid/encrypted", "aeskey": key, "encrypt_type": encrypt_type}
    monkeypatch.setattr(client, "_decode_ref_payload", lambda **_kw: payload)
    ciphertext = ILinkClient._encrypt_aes_ecb(b"%PDF review", bytes(range(16)))
    monkeypatch.setattr("app.modules.wechatclawbot.wechatclawbot.RequestUtils", lambda **_kw: SimpleNamespace(
        get_res=lambda _url: SimpleNamespace(content=ciphertext, headers={})))
    assert client._download_ref_bytes("wxclaw://file/review", "file") is None


def test_telegram_extract_audio_refs_returns_prefixed_file_ids():
    """
    Telegram 音频引用带渠道前缀，便于后续选择下载器。
    """
    audio_refs = TelegramModule._extract_audio_refs(
        {
            "voice": {"file_id": "voice-1"},
            "audio": {"file_id": "audio-1"},
        }
    )

    assert audio_refs == ["tg://voice_file_id/voice-1", "tg://audio_file_id/audio-1"]


def test_telegram_extract_images_returns_prefixed_file_ids():
    """
    Telegram 图片引用带渠道前缀，便于后续选择下载器。
    """
    images = TelegramModule._extract_images(
        {
            "photo": [{"file_id": "small"}, {"file_id": "large"}],
            "document": {
                "file_id": "doc-image",
                "mime_type": "image/png",
                "file_name": "poster.png",
            },
        }
    )

    assert [image.ref for image in images] == ["tg://file_id/large", "tg://file_id/doc-image"]
    assert images[0].mime_type == "image/jpeg"
    assert images[1].mime_type == "image/png"
    assert images[1].name == "poster.png"


def test_telegram_message_parser_accepts_double_encoded_body():
    """
    Telegram 消息解析兼容被重复 JSON 编码的请求正文。
    """
    module = TelegramModule()
    body = json.dumps(
        json.dumps(
            {
                "message": {
                    "from": {"id": 10001, "username": "tester"},
                    "chat": {"id": 10001, "type": "private"},
                    "photo": [{"file_id": "small"}, {"file_id": "large"}],
                }
            }
        )
    )

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(name="telegram-test", config={}),
    ), patch.object(
        module,
        "get_instance",
        return_value=SimpleNamespace(bot_username=None),
    ):
        message = module.message_parser(
            source="telegram-test", body=body, form={}, args={}
        )

    assert message is not None
    assert [image.ref for image in message.images] == ["tg://file_id/large"]


def test_telegram_download_file_uses_configured_file_url():
    """
    Telegram 文件下载使用配置的文件服务地址。
    """
    telegram = Telegram.__new__(Telegram)
    # 自建 Bot API 地址：下载地址跟随该地址，且不走全局代理。
    bot = TelegramBotApi("token-123", api_url="https://tg-proxy.example")
    telegram._bot = bot

    with patch.object(
        bot, "get_file", return_value={"file_path": "photos/a.jpg"}
    ), patch(
        "app.modules.telegram.telegram.RequestUtils.get_res",
        return_value=SimpleNamespace(content=b"image-bytes"),
    ) as get_res:
        content = telegram.download_file("file-id-1")

    assert content == b"image-bytes"
    assert bot.proxy is None
    get_res.assert_called_once_with(
        "https://tg-proxy.example/file/bottoken-123/photos/a.jpg"
    )


def test_telegram_download_file_uses_default_file_url_with_proxy():
    """
    Telegram 默认文件服务地址保留代理配置。
    """
    telegram = Telegram.__new__(Telegram)
    proxy = {"https": "http://127.0.0.1:7890"}
    # 官方 Bot API 地址：下载请求沿用客户端的代理配置。
    bot = TelegramBotApi("token-123", proxy=proxy)
    telegram._bot = bot

    with patch.object(
        bot, "get_file", return_value={"file_path": "photos/a.jpg"}
    ), patch("app.modules.telegram.telegram.RequestUtils") as request_utils:
        request_utils.return_value.get_res.return_value = SimpleNamespace(
            content=b"image-bytes"
        )
        content = telegram.download_file("file-id-1")

    assert content == b"image-bytes"
    request_utils.assert_called_once_with(proxies=proxy, timeout=30)
    request_utils.return_value.get_res.assert_called_once_with(
        "https://api.telegram.org/file/bottoken-123/photos/a.jpg"
    )


def test_slack_module_download_file_to_data_url():
    """
    Slack 模块将下载文件内容转换为数据 URL。
    """
    module = SlackModule()
    client = Mock()
    client.download_file.return_value = (b"png-binary", "image/png")

    with patch.object(
        module, "get_config", return_value=SimpleNamespace(name="slack-test", type="slack")
    ), patch.object(module, "get_instance", return_value=client):
        data_url = module.download_slack_file_to_data_url(
            "https://files.slack.com/files-pri/T1-F1/test.png",
            "slack-test",
        )

    assert data_url == f"data:image/png;base64,{base64.b64encode(b'png-binary').decode()}"


def test_slack_extract_audio_refs_returns_private_file_refs():
    """
    Slack 音频解析保留私有文件引用。
    """
    audio_refs = SlackModule._extract_audio_refs(
        {
            "files": [
                {
                    "type": "audio",
                    "filetype": "mp3",
                    "mimetype": "audio/mpeg",
                    "url_private": "https://files.slack.com/files-pri/T1-F1/test.mp3",
                }
            ]
        }
    )

    assert audio_refs == [
            "slack://file/"
            + quote("https://files.slack.com/files-pri/T1-F1/test.mp3", safe="")
        ]


def test_discord_extract_images_supports_attachment_content_type():
    """
    Discord 根据附件内容类型提取图片。
    """
    images = DiscordModule._extract_images(
        {
            "attachments": [
                {
                    "content_type": "image/png",
                    "url": "https://cdn.discordapp.com/test.png",
                }
            ]
        }
    )

    assert [image.ref for image in images] == ["https://cdn.discordapp.com/test.png"]
    assert images[0].mime_type == "image/png"


def test_discord_extract_audio_refs_supports_attachment_content_type():
    """
    Discord 根据附件内容类型提取音频引用。
    """
    audio_refs = DiscordModule._extract_audio_refs(
        {
            "attachments": [
                {
                    "content_type": "audio/ogg",
                    "filename": "voice.ogg",
                    "url": "https://cdn.discordapp.com/voice.ogg",
                }
            ]
        }
    )

    assert audio_refs == [
            "discord://file/"
            + quote("https://cdn.discordapp.com/voice.ogg", safe="")
        ]


def test_discord_extract_files_supports_non_media_attachment():
    """
    Discord 将非媒体附件保留为通用文件。
    """
    files = DiscordModule._extract_files(
        {
            "attachments": [
                {
                    "content_type": "application/pdf",
                    "filename": "guide.pdf",
                    "url": "https://cdn.discordapp.com/guide.pdf",
                    "size": 1024,
                }
            ]
        }
    )

    assert files[0].name == "guide.pdf"
    assert files[0].ref == ("discord://file/" + quote("https://cdn.discordapp.com/guide.pdf", safe=""))


def test_vocechat_message_parser_extracts_image_file_payload():
    """
    VoceChat 消息解析保留图片文件载荷。
    """
    module = VoceChatModule()
    body = json.dumps(
        {
            "detail": {
                "type": "normal",
                "content_type": "vocechat/file",
                "content": "/uploads/poster.png",
                "properties": {"content_type": "image/png"},
            },
            "from_uid": 7910,
            "target": {"gid": 2},
        }
    )

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(
            name="vocechat-test", config={"channel_id": "2"}
        ),
    ):
        message = module.message_parser(
            source="vocechat-test",
            body=body,
            form={},
            args={},
        )

    assert message is not None
    assert [image.ref for image in message.images] == ["vocechat://file/%2Fuploads%2Fposter.png"]
    assert message.images[0].mime_type == "image/png"


def test_vocechat_message_parser_extracts_audio_file_payload():
    """
    VoceChat 消息解析保留音频文件载荷。
    """
    module = VoceChatModule()
    body = json.dumps(
        {
            "detail": {
                "type": "normal",
                "content_type": "vocechat/file",
                "content": "/uploads/voice.ogg",
                "properties": {"content_type": "audio/ogg"},
            },
            "from_uid": 7910,
            "target": {"gid": 2},
        }
    )

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(
            name="vocechat-test", config={"channel_id": "2"}
        ),
    ):
        message = module.message_parser(
            source="vocechat-test",
            body=body,
            form={},
            args={},
        )

    assert message is not None
    assert message.audio_refs == ["vocechat://file/%2Fuploads%2Fvoice.ogg"]


def test_vocechat_message_parser_extracts_generic_file_payload():
    """
    VoceChat 消息解析保留通用文件载荷。
    """
    module = VoceChatModule()
    body = json.dumps(
        {
            "detail": {
                "type": "normal",
                "content_type": "vocechat/file",
                "content": "/uploads/manual.pdf",
                "properties": {"content_type": "application/pdf"},
            },
            "from_uid": 7910,
            "target": {"gid": 2},
        }
    )

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(
            name="vocechat-test", config={"channel_id": "2"}
        ),
    ):
        message = module.message_parser(
            source="vocechat-test",
            body=body,
            form={},
            args={},
        )

    assert message is not None
    assert message.files[0].ref == "vocechat://file/%2Fuploads%2Fmanual.pdf"


def test_qq_message_parser_accepts_image_only_attachment():
    """
    QQ 消息解析支持纯图片附件。
    """
    module = qqbot.QQBotModule()

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(name="qq-test", config={}),
    ):
        message = module.message_parser(
            source="qq-test",
            body={
                "type": "C2C_MESSAGE_CREATE",
                "author": {"user_openid": "qq-user"},
                "attachments": [
                    {
                        "content_type": "image/png",
                        "url": "https://example.com/qq-image.png",
                    }
                ],
            },
            form={},
            args={},
        )

    assert message is not None
    assert [image.ref for image in message.images] == ["https://example.com/qq-image.png"]
    assert message.images[0].mime_type == "image/png"


def test_qq_message_parser_accepts_audio_only_attachment():
    """
    QQ 消息解析支持纯音频附件。
    """
    module = qqbot.QQBotModule()

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(name="qq-test", config={}),
    ):
        message = module.message_parser(
            source="qq-test",
            body={
                "type": "C2C_MESSAGE_CREATE",
                "author": {"user_openid": "qq-user"},
                "attachments": [
                    {
                        "content_type": "audio/ogg",
                        "filename": "voice.ogg",
                        "url": "https://example.com/qq-voice.ogg",
                    }
                ],
            },
            form={},
            args={},
        )

    assert message is not None
    assert message.audio_refs == ["qq://file/" + quote("https://example.com/qq-voice.ogg", safe="")]


def test_synology_message_parser_accepts_image_only_form():
    """
    群晖 Chat 消息解析接受仅图片的表单。
    """
    module = SynologyChatModule()

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(name="synology-test", config={}),
    ), patch.object(
        module,
        "get_instance",
        return_value=SimpleNamespace(check_token=lambda token: token == "token-1"),
    ):
        message = module.message_parser(
            source="synology-test",
            body={},
            form={
                "token": "token-1",
                "user_id": "42",
                "username": "tester",
                "file_url": "https://example.com/image.png",
            },
            args={},
        )

    assert message is not None
    assert [image.ref for image in message.images] == ["https://example.com/image.png"]


def test_synology_message_parser_accepts_audio_only_form():
    """
    群晖 Chat 消息解析接受仅音频的表单。
    """
    module = SynologyChatModule()

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(name="synology-test", config={}),
    ), patch.object(
        module,
        "get_instance",
        return_value=SimpleNamespace(check_token=lambda token: token == "token-1"),
    ):
        message = module.message_parser(
            source="synology-test",
            body={},
            form={
                "token": "token-1",
                "user_id": "42",
                "username": "tester",
                "attachments": json.dumps(
                    [
                        {
                            "url": "https://example.com/voice.ogg",
                            "content_type": "audio/ogg",
                        }
                    ]
                ),
            },
            args={},
        )

    assert message is not None
    assert message.audio_refs == ["synology://file/" + quote("https://example.com/voice.ogg", safe="")]


def test_synology_message_parser_accepts_generic_file_attachment():
    """
    群晖 Chat 消息解析保留通用文件附件。
    """
    module = SynologyChatModule()

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(name="synology-test", config={}),
    ), patch.object(
        module,
        "get_instance",
        return_value=SimpleNamespace(check_token=lambda token: token == "token-1"),
    ):
        message = module.message_parser(
            source="synology-test",
            body={},
            form={
                "token": "token-1",
                "user_id": "42",
                "username": "tester",
                "attachments": json.dumps(
                    [
                        {
                            "url": "https://example.com/manual.pdf",
                            "content_type": "application/pdf",
                            "filename": "manual.pdf",
                        }
                    ]
                ),
            },
            args={},
        )

    assert message is not None
    assert message.files[0].ref == ("synology://file/" + quote("https://example.com/manual.pdf", safe=""))
