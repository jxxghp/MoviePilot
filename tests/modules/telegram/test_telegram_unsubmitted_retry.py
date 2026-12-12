"""
Telegram 持久通知的未提交请求重试：只重放确定没有到达平台的请求。
"""

from unittest.mock import Mock

import pytest
import requests
from urllib3 import HTTPConnectionPool
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from app.modules.telegram.botapi import TelegramApiError, TelegramBotApi, TelegramNetworkError
from app.modules.telegram.telegram import Telegram
from app.schemas.message import Message

PROXY = {"https": "http://127.0.0.1:7890"}


def _connection_error(reason):
    """
    构造 requests 适配器抛出的连接异常，保留 urllib3 的底层失败原因。
    """
    pool = HTTPConnectionPool("api.telegram.org")
    return requests.exceptions.ConnectionError(MaxRetryError(pool, "/bot<token>/getMe", reason))


@pytest.mark.parametrize(
    ("error", "submitted"),
    [
        (requests.exceptions.ProxyError("Unable to connect to proxy"), False),
        (requests.exceptions.ConnectTimeout("connect timeout"), False),
        (_connection_error(NewConnectionError(None, "failed to establish")), False),
        (_connection_error(ProtocolError("Connection aborted.")), True),
        (requests.exceptions.ConnectionError(), True),
        (requests.exceptions.ReadTimeout("read timeout"), True),
        (ValueError("unexpected"), True),
    ],
)
def test_network_error_reports_whether_request_was_submitted(monkeypatch, error, submitted):
    """
    连接建立阶段失败可以安全重放；响应阶段失败可能已送达，必须保守处理。
    """
    monkeypatch.setattr(
        "app.modules.telegram.botapi.RequestUtils.post_res", Mock(side_effect=error)
    )
    client = TelegramBotApi("1:abc", proxy=PROXY)

    with pytest.raises(TelegramNetworkError) as captured:
        client.get_me()

    assert captured.value.submitted is submitted


def test_socks_proxy_failure_is_not_treated_as_unsubmitted(monkeypatch):
    """
    socks 代理可能在传输过程中断开，不能据此断言请求没有提交。
    """
    monkeypatch.setattr(
        "app.modules.telegram.botapi.RequestUtils.post_res",
        Mock(side_effect=requests.exceptions.ProxyError("tunnel aborted")),
    )
    client = TelegramBotApi("1:abc", proxy={"https": "socks5://127.0.0.1:1080"})

    with pytest.raises(TelegramNetworkError) as captured:
        client.get_me()

    assert captured.value.submitted is True


@pytest.fixture
def sleeping(monkeypatch):
    """
    记录未提交重试的退避秒数，避免用例真实等待。
    """
    sleep = Mock()
    monkeypatch.setattr("app.modules.telegram.telegram.time.sleep", sleep)
    return sleep


@pytest.fixture
def client(monkeypatch):
    """
    建立禁用轮询的客户端，并跳过真实 429 冷却判断。
    """
    api = Mock()
    monkeypatch.setattr("app.modules.telegram.telegram.TelegramBotApi", Mock(return_value=api))
    telegram = Telegram(TELEGRAM_TOKEN="fixture", TELEGRAM_CHAT_ID="-100", auto_start_polling=False)
    monkeypatch.setattr(telegram, "_is_chat_rate_limited", lambda *_args, **_kwargs: False)
    return telegram


def test_unsubmitted_request_is_retried_before_success(client, sleeping):
    """
    代理瞬断导致请求未提交时按退避重放，成功的那次直接确认送达。
    """
    error = TelegramNetworkError("sendMessage", "ProxyError: unable to connect", submitted=False)
    submit = Mock(side_effect=[error, error, {"message_id": 42}])

    assert client._confirm_tracked_request("-100", submit) == ("confirmed", None, "42")
    assert submit.call_count == 3
    assert [call.args[0] for call in sleeping.call_args_list] == [3, 6]


def test_persistent_unsubmitted_failure_stays_retryable(client, sleeping):
    """
    连接阶段持续失败时标记为未提交，交给投递进度在恢复后重放。
    """
    submit = Mock(
        side_effect=TelegramNetworkError("sendMessage", "ProxyError", submitted=False)
    )

    assert client._confirm_tracked_request("-100", submit) == (
        "retryable_failure", "request_not_submitted",
    )
    assert submit.call_count == 3
    assert [call.args[0] for call in sleeping.call_args_list] == [3, 6]


def test_submitted_failure_is_never_replayed(client, sleeping):
    """
    请求可能已到达平台时只提交一次，保留未知状态避免重复推送。
    """
    submit = Mock(side_effect=TelegramNetworkError("sendMessage", "ReadTimeout"))

    assert client._confirm_tracked_request("-100", submit) == ("unknown", "response_unconfirmed")
    assert submit.call_count == 1
    sleeping.assert_not_called()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TelegramApiError("sendMessage", "invalid", 400), ("permanent_failure", "platform_rejected")),
        (TelegramApiError("sendMessage", "server error", 500), ("unknown", "platform_unconfirmed")),
    ],
)
def test_api_rejection_keeps_existing_classification(client, error, expected):
    """
    平台明确拒绝或服务端错误不进入未提交重试。
    """
    submit = Mock(side_effect=error)

    assert client._confirm_tracked_request("-100", submit) == expected
    assert submit.call_count == 1


def test_rate_limit_keeps_platform_retry_after(client):
    """
    429 仍按平台给出的等待时间冷却，不占用未提交重试预算。
    """
    error = TelegramApiError("sendMessage", "Too Many Requests", 429, {"retry_after": 12})
    submit = Mock(side_effect=error)

    outcome = client._confirm_tracked_request("-100", submit)

    assert outcome[0] == "retryable_failure"
    assert outcome[1] == "rate_limited"
    assert outcome[3] == 12


def test_response_without_message_id_is_unconfirmed(client):
    """
    平台没有返回消息标识时不能宣称已确认。
    """
    assert client._confirm_tracked_request("-100", lambda: {"ok": True}) == (
        "unknown", "response_unconfirmed",
    )


def test_tracked_payload_recovers_from_proxy_drop(client, sleeping):
    """
    原生发送请求在代理瞬断后自动重放，最终返回平台确认。
    """
    client._api.send_message.side_effect = [
        TelegramNetworkError("sendMessage", "ProxyError: unable to connect", submitted=False),
        {"message_id": 88},
    ]

    outcome = client._send_tracked_payload("send_message", {"chat_id": "-100", "text": "正文"})

    assert outcome[0] == "confirmed"
    assert outcome[2] == "88"
    assert client._api.send_message.call_count == 2
    sleeping.assert_called_once_with(3)


@pytest.mark.parametrize(
    ("filename", "field", "payload_bytes", "is_voice"),
    [
        ("report.txt", "document", b"full-document-content", False),
        ("poster.png", "photo", b"\x89PNG\r\n\x1a\nfull-image-content", False),
        ("reply.ogg", "voice", b"OggS-full-voice-content", True),
    ],
)
def test_tracked_attachment_rewinds_stream_before_unsubmitted_retry(
    client, sleeping, tmp_path, filename, field, payload_bytes, is_voice,
):
    """
    附件首轮构造请求体读尽文件流后若在连接阶段失败，未提交重试必须重置流位置并上传完整内容。
    """
    attachment = tmp_path / filename
    attachment.write_bytes(payload_bytes)
    observed_uploads: list[bytes] = []

    def send_media(**kwargs):
        """
        模拟 requests 在连接前读尽流，首轮抛未提交连接异常，次轮校验完整字节。
        """
        media = kwargs[field]
        stream = media[1] if field == "document" else media
        data = stream.read()
        observed_uploads.append(data)
        if len(observed_uploads) == 1:
            raise TelegramNetworkError(f"send_{field}", "ProxyError: unable to connect", submitted=False)
        return {"message_id": 99}

    getattr(client._api, f"send_{field}").side_effect = send_media
    receipt = Mock()
    planned = Mock()

    def part_sender(_target, _part, _content, _should_submit, send):
        """
        在独立平台测试中直接执行提交回调。
        """
        outcome = send()
        return outcome[0], outcome[1]

    message = (
        Message(voice_path=str(attachment), voice_caption="语音说明")
        if is_voice
        else Message(file_path=str(attachment), title="附件标题", text="附件说明")
    )

    assert client.send_tracked_attachment(
        message,
        None,
        receipt=receipt,
        part_sender=part_sender,
        plan=planned,
        discard_voice=is_voice,
    ) is True
    assert observed_uploads == [payload_bytes, payload_bytes]
    receipt.assert_called_once_with("chat:-100", 0, "confirmed", None)
    sleeping.assert_called_once_with(3)
    if is_voice:
        assert not attachment.exists()
    else:
        assert attachment.exists()
