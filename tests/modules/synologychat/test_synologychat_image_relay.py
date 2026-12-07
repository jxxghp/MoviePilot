"""
群晖 Chat 通知图片中转与发送降级契约。
"""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import unquote

import pytest

import app.application.messaging.image as image_module
import app.modules.synologychat.synologychat as client_module
from app.modules.synologychat.synologychat import SynologyChat

EMBY_BACKDROP = "https://emby.invalid/Items/343053/Images/Backdrop"
TMDB_POSTER = "https://image.tmdb.org/t/p/w500/poster.jpg"
RELAY_PREFIX = "https://mp.invalid/api/v1/system/img/true"


@pytest.fixture
def relay_settings(monkeypatch, tmp_path):
    """
    把配置目录指向临时路径并声明对外地址，避免读写真实配置。
    """
    settings = {
        "CONFIG_PATH": str(tmp_path),
        "APP_DOMAIN": "https://mp.invalid",
        "API_V1_STR": "/api/v1",
    }
    monkeypatch.setattr(
        image_module, "get_runtime_setting",
        lambda key, default=None: settings.get(key, default),
    )
    return settings


@pytest.mark.parametrize(
    "image_url,expected",
    [
        (TMDB_POSTER, True),
        (TMDB_POSTER + "?v=1", True),
        (TMDB_POSTER + "?v=%201", False),
        (EMBY_BACKDROP, False),
        ("file:///tmp/a.jpg", False),
        ("", False),
    ],
)
def test_synologychat_fetchable_image_matrix(relay_settings, image_url, expected):
    """
    群晖只接受路径以图片扩展名结尾、查询串无百分号编码的 http(s) 地址。
    """
    assert image_module.is_synologychat_fetchable_image(image_url) is expected


def test_compliant_image_is_kept_and_invalid_one_becomes_relay(relay_settings):
    """
    已合规地址不中转；Emby 这类无扩展名地址改写为短 id 中转地址。
    """
    assert image_module.build_synologychat_image_url(TMDB_POSTER) == TMDB_POSTER
    relay_url = image_module.build_synologychat_image_url(EMBY_BACKDROP)
    expected_id = hashlib.sha256(EMBY_BACKDROP.encode()).hexdigest()[:16]
    assert relay_url == f"{RELAY_PREFIX}/{expected_id}.jpg"
    assert image_module.build_synologychat_image_url(EMBY_BACKDROP) == relay_url


def test_missing_app_domain_preserves_original_image(relay_settings):
    """
    未配置 APP_DOMAIN 时保留原地址，不改变现有通知行为。
    """
    relay_settings["APP_DOMAIN"] = ""
    assert image_module.build_synologychat_image_url(EMBY_BACKDROP) == EMBY_BACKDROP


def test_relay_id_roundtrip_and_rejects_unregistered(relay_settings):
    """
    短 id 可还原原图地址，非法或未登记 id 一律拒绝。
    """
    relay_url = image_module.build_synologychat_image_url(EMBY_BACKDROP)
    image_id = relay_url.rsplit("/", 1)[1].removesuffix(".jpg")
    assert image_module.verify_synologychat_image_url(image_id) == EMBY_BACKDROP
    assert image_module.verify_synologychat_image_url(image_id.upper()) == EMBY_BACKDROP
    assert image_module.verify_synologychat_image_url("abc") is None
    assert image_module.verify_synologychat_image_url("z" * 16) is None
    assert image_module.verify_synologychat_image_url("0" * 16) is None


@pytest.fixture
def configured_client(monkeypatch):
    """
    使用本地响应替身建立已配置客户端，禁止真实网络请求。
    """
    transport = Mock()
    transport.post_res.return_value = SimpleNamespace(
        status_code=200, json=lambda: {"success": True}, text="", reason="OK",
    )
    monkeypatch.setattr(client_module, "RequestUtils", Mock(return_value=transport))
    client = SynologyChat(
        SYNOLOGYCHAT_WEBHOOK="https://chat.invalid/hook", SYNOLOGYCHAT_TOKEN="secret",
    )
    return client, transport


def test_payload_uses_synologychat_link_syntax(relay_settings):
    """
    机器人消息不渲染 Markdown 链接，正文改用与列表消息一致的 Slack 语法。
    """
    payload = SynologyChat._message_payload("head", "body", None, "https://mp.invalid/detail")
    assert unquote(payload["text"]) == "*head*\nbody\n<https://mp.invalid/detail|查看详情>"


def test_payload_replaces_noncompliant_image_with_relay(relay_settings):
    """
    通知载荷只携带群晖可拉取的中转地址，不暴露原图地址。
    """
    payload = SynologyChat._message_payload("head", "body", EMBY_BACKDROP, None)
    file_url = unquote(payload["file_url"])
    assert file_url.startswith(RELAY_PREFIX)
    assert EMBY_BACKDROP not in file_url


def test_image_send_failure_falls_back_to_text(relay_settings, configured_client):
    """
    带图发送被群晖拒绝时去掉 file_url 重发，通知正文不再整条丢失。
    """
    client, transport = configured_client
    transport.post_res.side_effect = [
        SimpleNamespace(status_code=200, json=lambda: {"error": {"code": 117}}, text="", reason="OK"),
        SimpleNamespace(status_code=200, json=lambda: {"success": True}, text="", reason="OK"),
    ]
    assert client.send_msg("head", "body", image=EMBY_BACKDROP, userid="7") is True
    first, second = [
        json.loads(call.kwargs["data"].removeprefix("payload="))
        for call in transport.post_res.call_args_list
    ]
    assert "file_url" in first
    assert "file_url" not in second
    assert unquote(second["text"]).endswith(f"<{EMBY_BACKDROP}|图片>")
    assert second["user_ids"] == [7]
