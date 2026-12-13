"""
群晖 Chat 通知图片中转、凭证生命周期与发送降级契约。
"""

import json
import os
import time
from functools import partial
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import unquote

import pytest

import app.application.messaging.image as image_module
import app.modules.synologychat.synologychat as client_module
from app.application.messaging.delivery import (
    NotificationParts,
    claim_notification_part,
    collect_notification_preflight,
    merge_notification_progress,
    observe_notification_progress,
    seal_notification_plan,
)
from app.modules.synologychat.synologychat import SynologyChat
from app.schemas.message import Message
from app.schemas.types import NotificationChannel

EMBY_BACKDROP = "https://emby.invalid/Items/343053/Images/Backdrop?api_key=fixture-secret"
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


def _relay_directory(relay_settings):
    """
    返回测试配置目录下的图片凭证目录。
    """
    return Path(relay_settings["CONFIG_PATH"]) / image_module.SYNOLOGYCHAT_IMAGE_DIR_NAME


def _relay_image_id(image_url):
    """
    生成中转地址并取出路径中的凭证标识。
    """
    relay_url = image_module.build_synologychat_image_url(image_url)
    assert relay_url is not None and relay_url.startswith(RELAY_PREFIX)
    return relay_url.rsplit("/", 1)[1].removesuffix(".jpg")


@pytest.mark.parametrize(
    "image_url,expected",
    [
        (TMDB_POSTER, True),
        (TMDB_POSTER + "?v=1", True),
        (TMDB_POSTER + "?v=%201", False),
        ("https://emby.invalid/Items/343053/Images/Backdrop", False),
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
    已合规地址不中转；Emby 这类无扩展名地址改写为不含原图地址的中转地址。
    """
    assert image_module.build_synologychat_image_url(TMDB_POSTER) == TMDB_POSTER
    relay_url = image_module.build_synologychat_image_url(EMBY_BACKDROP)
    image_id = relay_url.rsplit("/", 1)[1].removesuffix(".jpg")
    assert relay_url == f"{RELAY_PREFIX}/{image_id}.jpg"
    assert "emby.invalid" not in relay_url
    assert "fixture-secret" not in relay_url


def test_each_registration_issues_an_unpredictable_credential(relay_settings):
    """
    凭证由随机标识签发，同一原图不会复用可推导的摘要标识。
    """
    first = _relay_image_id(EMBY_BACKDROP)
    second = _relay_image_id(EMBY_BACKDROP)
    assert first != second
    assert len(first) == image_module._SYNOLOGYCHAT_IMAGE_TOKEN_LENGTH
    assert all(character in "0123456789abcdef" for character in first)


def test_missing_app_domain_preserves_original_image(relay_settings):
    """
    未配置 APP_DOMAIN 时保留原地址，不改变现有通知行为。
    """
    relay_settings["APP_DOMAIN"] = ""
    assert image_module.build_synologychat_image_url(EMBY_BACKDROP) == EMBY_BACKDROP


def test_credential_roundtrip_and_rejects_unknown_or_malformed_ids(relay_settings):
    """
    有效凭证可还原原图地址，非法、未登记和越界标识一律拒绝。
    """
    image_id = _relay_image_id(EMBY_BACKDROP)
    assert image_module.verify_synologychat_image_url(image_id) == EMBY_BACKDROP
    assert image_module.verify_synologychat_image_url(image_id.upper()) == EMBY_BACKDROP
    for candidate in ("abc", "z" * 32, "0" * 32, "../config", "0" * 31 + "/", None):
        assert image_module.verify_synologychat_image_url(candidate) is None


def test_expired_credential_is_rejected_and_removed(relay_settings):
    """
    过期凭证不再可匿名取图，并在校验时清理掉映射文件。
    """
    image_id = _relay_image_id(EMBY_BACKDROP)
    path = _relay_directory(relay_settings) / f"{image_id}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["expires_at"] = 1
    path.write_text(json.dumps(record), encoding="utf-8")

    assert image_module.verify_synologychat_image_url(image_id) is None
    assert not path.exists()


def test_revoked_credential_stops_resolving(relay_settings):
    """
    删除凭证即可撤销访问，撤销后同一中转地址失效。
    """
    image_id = _relay_image_id(EMBY_BACKDROP)
    assert image_module.revoke_synologychat_image(image_id) is True
    assert image_module.verify_synologychat_image_url(image_id) is None
    assert image_module.revoke_synologychat_image(image_id) is False


def test_revocation_reports_file_deletion_failure(relay_settings, monkeypatch):
    """
    删除凭证失败时不得报告撤销成功。
    """
    image_id = _relay_image_id(EMBY_BACKDROP)
    path = _relay_directory(relay_settings) / f"{image_id}.json"
    monkeypatch.setattr(Path, "unlink", Mock(side_effect=PermissionError("unlink denied")))

    assert image_module.revoke_synologychat_image(image_id) is False
    assert path.exists()


def test_registration_prunes_entries_beyond_capacity(relay_settings, monkeypatch):
    """
    凭证数量受上限约束，超出时移除最旧记录，避免映射目录无限增长。
    """
    monkeypatch.setattr(image_module, "_SYNOLOGYCHAT_IMAGE_MAX_ENTRIES", 3)
    issued = [image_module.register_synologychat_image(f"{EMBY_BACKDROP}&v={index}") for index in range(6)]
    directory = _relay_directory(relay_settings)
    assert len(list(directory.glob("*.json"))) <= image_module._SYNOLOGYCHAT_IMAGE_MAX_ENTRIES
    assert image_module.verify_synologychat_image_url(issued[-1]) is not None


def test_failed_registration_removes_temporary_credential(relay_settings, monkeypatch):
    """
    原子替换失败时清理临时凭证，避免配置目录残留含媒体服务器密钥的文件。
    """
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("replace failed")))

    assert image_module.register_synologychat_image(EMBY_BACKDROP) is None
    assert not list(_relay_directory(relay_settings).glob("*.tmp"))


def test_credential_files_are_private_to_the_service_account(relay_settings):
    """
    凭证文件保存含媒体服务器凭据的地址，只允许服务账号自身读取。
    """
    image_id = _relay_image_id(EMBY_BACKDROP)
    path = _relay_directory(relay_settings) / f"{image_id}.json"
    assert path.stat().st_mode & 0o077 == 0
    assert path.parent.stat().st_mode & 0o077 == 0


def test_registration_returns_none_when_credential_directory_is_unusable(relay_settings, tmp_path):
    """
    凭证目录不可创建时登记失败，调用方保留原地址并走纯文本降级。
    """
    blocking_file = tmp_path / "not-a-directory"
    blocking_file.write_text("x", encoding="utf-8")
    relay_settings["CONFIG_PATH"] = str(blocking_file)

    assert image_module.register_synologychat_image(EMBY_BACKDROP) is None


def test_credentials_are_pruned_after_ttl(relay_settings):
    """
    超过有效期的凭证在清理时被删除，历史地址不再可匿名取图。
    """
    directory = _relay_directory(relay_settings)
    directory.mkdir(parents=True, exist_ok=True)
    credential = directory / f"{'0' * image_module._SYNOLOGYCHAT_IMAGE_TOKEN_LENGTH}.json"
    credential.write_text("{}", encoding="utf-8")
    expired_at = time.time() - image_module.SYNOLOGYCHAT_IMAGE_TTL_SECONDS - 10
    os.utime(credential, (expired_at, expired_at))

    image_module._prune_synologychat_images(directory, int(time.time()))

    assert not credential.exists()


def test_prune_tolerates_unreadable_directory_and_entry_metadata():
    """
    目录不可列举或单条凭证元数据不可读时跳过，不让清理失败中断通知发送。
    """
    directory = Mock()
    directory.glob.side_effect = OSError("listing failed")

    image_module._prune_synologychat_images(directory, 0)

    unreadable = Mock()
    unreadable.stat.side_effect = OSError("stat failed")
    directory.glob.side_effect = None
    directory.glob.return_value = [unreadable]

    image_module._prune_synologychat_images(directory, 0)

    unreadable.unlink.assert_not_called()


def test_malformed_credential_record_is_rejected_and_removed(relay_settings):
    """
    凭证内容字段类型非法时拒绝回源并删除，避免用损坏映射继续提供图片。
    """
    directory = _relay_directory(relay_settings)
    directory.mkdir(parents=True, exist_ok=True)
    image_id = "c" * image_module._SYNOLOGYCHAT_IMAGE_TOKEN_LENGTH
    path = directory / f"{image_id}.json"
    path.write_text(json.dumps({"url": 123, "expires_at": "soon"}), encoding="utf-8")

    assert image_module.verify_synologychat_image_url(image_id) is None
    assert not path.exists()


def test_credential_pointing_outside_http_is_rejected(relay_settings):
    """
    凭证指向非 http(s) 地址时拒绝回源，避免中转被改成读取本地文件。
    """
    directory = _relay_directory(relay_settings)
    directory.mkdir(parents=True, exist_ok=True)
    image_id = "d" * image_module._SYNOLOGYCHAT_IMAGE_TOKEN_LENGTH
    path = directory / f"{image_id}.json"
    record = {"url": "file:///etc/passwd", "expires_at": int(time.time()) + 60}
    path.write_text(json.dumps(record), encoding="utf-8")

    assert image_module.verify_synologychat_image_url(image_id) is None


def test_build_keeps_original_for_unsupported_or_unregisterable_image(relay_settings, monkeypatch):
    """
    非 http(s) 地址或登记失败时不生成无法解析的中转地址，保留原值交给降级兜底。
    """
    assert image_module.build_synologychat_image_url("file:///tmp/a.jpg") == "file:///tmp/a.jpg"

    monkeypatch.setattr(image_module, "register_synologychat_image", lambda _url: None)

    assert image_module.build_synologychat_image_url(EMBY_BACKDROP) == EMBY_BACKDROP


def test_settings_lookup_failure_degrades_to_original_behaviour(monkeypatch):
    """
    运行配置读取失败时回退到默认凭证目录并保留原图地址，不抛出异常。
    """

    def _unavailable(*_args, **_kwargs):
        raise AttributeError("settings unavailable")

    monkeypatch.setattr(image_module, "get_runtime_setting", _unavailable)
    default_directory = Path("/config") / image_module.SYNOLOGYCHAT_IMAGE_DIR_NAME

    assert image_module._synologychat_image_directory() == default_directory
    assert image_module.build_synologychat_image_url(EMBY_BACKDROP) == EMBY_BACKDROP


@pytest.fixture
def configured_client(monkeypatch):
    """
    使用本地响应替身建立已配置客户端，禁止真实网络请求。
    """
    transport = Mock()
    transport.post_res.return_value = _accepted_response()
    monkeypatch.setattr(client_module, "RequestUtils", Mock(return_value=transport))
    client = SynologyChat(
        SYNOLOGYCHAT_WEBHOOK="https://chat.invalid/hook", SYNOLOGYCHAT_TOKEN="secret",
    )
    return client, transport


def _rejected_image_response():
    """
    构造群晖对不合规 file_url 的 error 117 响应。
    """
    response = Mock(status_code=200)
    response.json.return_value = {"error": {"code": 117}}
    return response


def _accepted_response():
    """
    构造群晖成功响应。
    """
    response = Mock(status_code=200)
    response.json.return_value = {"success": True}
    return response


def _sent_payloads(transport):
    """
    解出全部已提交的群晖请求体。
    """
    return [json.loads(call.kwargs["data"].removeprefix("payload=")) for call in transport.post_res.call_args_list]


def test_payload_uses_synologychat_link_syntax(relay_settings):
    """
    机器人消息不渲染 Markdown 链接，正文改用与列表消息一致的 Slack 语法。
    """
    payload = SynologyChat._message_payload("head", "body", None, "https://mp.invalid/detail")
    assert unquote(payload["text"]) == "*head*\nbody\n<https://mp.invalid/detail|查看详情>"


def test_detail_link_switch_parsing_keeps_legacy_default():
    """
    连接配置中的开关兼容布尔与字符串，缺省保持附带链接。
    """
    assert client_module._detail_link_enabled(None) is True
    assert client_module._detail_link_enabled("") is True
    assert client_module._detail_link_enabled("true") is True
    assert client_module._detail_link_enabled(True) is True
    assert client_module._detail_link_enabled(False) is False
    assert client_module._detail_link_enabled("false") is False
    assert client_module._detail_link_enabled(0) is False


def test_payload_omits_detail_link_when_connection_disables_it(relay_settings):
    """
    关闭连接上的快捷跳转开关后正文不再附带链接，避免通知渠道抓取链接预览。
    """
    payload = SynologyChat._message_payload(
        "head", "body", None, "https://mp.invalid/detail", detail_link=False,
    )

    assert unquote(payload["text"]) == "*head*\nbody"


def test_payload_replaces_noncompliant_image_with_relay(relay_settings):
    """
    通知载荷只携带群晖可拉取的中转地址，不暴露原图地址。
    """
    payload = SynologyChat._message_payload("head", "body", EMBY_BACKDROP, None)
    file_url = unquote(payload["file_url"])
    assert file_url.startswith(RELAY_PREFIX)
    assert EMBY_BACKDROP not in file_url
    assert "fixture-secret" not in file_url


def test_image_send_failure_falls_back_to_text_without_source_url(relay_settings, configured_client):
    """
    带图发送被群晖拒绝时只重发正文，正文与载荷都不再携带含凭据的原图地址。
    """
    client, transport = configured_client
    transport.post_res.side_effect = [_rejected_image_response(), _accepted_response()]

    assert client.send_msg("head", "body", image=EMBY_BACKDROP, userid="7") is True
    first, second = _sent_payloads(transport)
    assert "file_url" in first
    assert "file_url" not in second
    assert unquote(second["text"]) == "*head*\nbody"
    assert "emby.invalid" not in unquote(second["text"])
    assert "fixture-secret" not in unquote(second["text"])
    assert second["user_ids"] == [7]


def test_unconfirmed_image_send_is_not_retried_as_text(relay_settings, configured_client):
    """
    图片请求结果不确定时不追加纯文本，避免原通知已送达但响应丢失造成重复。
    """
    client, transport = configured_client
    transport.post_res.return_value = None

    assert client.send_msg("head", "body", image=EMBY_BACKDROP, userid="7") is False
    assert transport.post_res.call_count == 1


def test_tracked_chunk_falls_back_to_text_without_source_url(relay_settings, configured_client):
    """
    主程序实际使用的分段投递路径同样在带图被拒后只重发正文。
    """
    client, transport = configured_client
    payload = SynologyChat._message_payload("head", "body", EMBY_BACKDROP, None)
    transport.post_res.side_effect = [_rejected_image_response(), _accepted_response()]

    assert client._post_tracked_chunk(payload, allow_text_fallback=True) == ("confirmed", "image_text_fallback")
    first, second = _sent_payloads(transport)
    assert "file_url" in first
    assert "file_url" not in second
    assert "fixture-secret" not in unquote(second["text"])


def test_tracked_chunks_reports_confirmed_after_image_fallback(relay_settings, configured_client):
    """
    分段通知在图片被拒后仍以纯文本送达，且回执标记为已确认。
    """
    client, transport = configured_client
    transport.post_res.side_effect = [_rejected_image_response(), _accepted_response()]
    receipts, planned = [], []

    def part_sender(_target, _index, _content, _confirmed, sender):
        """
        直接执行客户端分段发送，模拟投递器的确认流程。
        """
        return sender()

    assert client.send_tracked_chunks(
        "head", ["body"], EMBY_BACKDROP, None, "7",
        broadcast=False,
        receipt=lambda target, index, status, code: receipts.append((target, index, status, code)),
        part_sender=part_sender,
        plan=lambda parts: planned.extend(parts),
    ) is True
    assert planned
    assert receipts[-1][:3] == ("user:7", 0, "confirmed")
    first, second = _sent_payloads(transport)
    assert "file_url" in first
    assert "file_url" not in second
    assert unquote(second["text"]) == "*head*\nbody"


def _rate_limited_response():
    """
    构造群晖 429 限流响应。
    """
    response = Mock(status_code=429)
    return response


def _run_outbox_delivery_pass(
    client: SynologyChat,
    snapshot: dict,
    *,
    texts: list[str | None],
    image: str | None,
    userid: str | None,
    broadcast: bool,
    initial_attempt: bool,
    preflight: bool = False,
) -> tuple[bool, Message, dict]:
    """
    以与 Outbox 投递器一致的进度栅栏执行一次预检或实际发送轮次。
    """
    state = {"snapshot": snapshot}

    def observe(results):
        """
        将提交结果合入进度快照。
        """
        state["snapshot"] = merge_notification_progress(state["snapshot"], results)

    def reserve(part, should_submit):
        """
        按真实分段摘要规则校验并认领当前分段。
        """
        recorded, updated = claim_notification_part(
            state["snapshot"], part, initial_attempt=initial_attempt, should_submit=should_submit,
            planned_only=True,
        )
        state["snapshot"] = updated
        return recorded

    def freeze(parts):
        """
        在预检阶段冻结完整分段计划。
        """
        state["snapshot"] = seal_notification_plan(state["snapshot"], parts)

    message = Message(title="head", text=texts[0], image=image, userid=userid)
    message.collect_delivery_results()
    parts = NotificationParts(NotificationChannel.SynologyChat, "syno-conn", "ns-chat")
    with observe_notification_progress(observe, reserve=reserve, freeze=freeze if preflight else None):
        if preflight:
            with collect_notification_preflight():
                delivered = client.send_tracked_chunks(
                    "head", texts, image, None, userid,
                    broadcast=broadcast,
                    receipt=partial(parts.record, message),
                    part_sender=parts.send,
                    plan=parts.plan,
                )
        else:
            delivered = client.send_tracked_chunks(
                "head", texts, image, None, userid,
                broadcast=broadcast,
                receipt=partial(parts.record, message),
                part_sender=parts.send,
                plan=parts.plan,
            )
    return delivered, message, state["snapshot"]


def test_tracked_chunks_keeps_stable_digest_and_single_token_across_outbox_preflight(relay_settings, configured_client):
    """
    Outbox 预检与正式发送两轮执行时，中转图片的随机凭证不得破坏摘要校验，
    且预检零落盘、同轮多分段仅签发一枚凭证。
    """
    client, transport = configured_client
    directory = _relay_directory(relay_settings)

    delivered, _, snapshot = _run_outbox_delivery_pass(
        client, {}, texts=["part-1", "part-2"], image=EMBY_BACKDROP, userid="7",
        broadcast=False, initial_attempt=True, preflight=True,
    )
    assert delivered is True
    assert transport.post_res.call_count == 0
    assert not directory.exists()

    delivered, message, snapshot = _run_outbox_delivery_pass(
        client, snapshot, texts=["part-1", "part-2"], image=EMBY_BACKDROP, userid="7",
        broadcast=False, initial_attempt=True,
    )
    assert delivered is True
    results = message.collect_delivery_results()
    assert [(item.part, item.status, item.code) for item in results] == [
        (0, "confirmed", None),
        (1, "confirmed", None),
    ]
    token_files = list(directory.glob("*.json"))
    assert len(token_files) == 1
    sent = _sent_payloads(transport)
    assert len(sent) == 2
    first_url = unquote(sent[0]["file_url"])
    second_url = unquote(sent[1]["file_url"])
    assert first_url == second_url
    assert first_url.startswith(RELAY_PREFIX)
    assert "fixture-secret" not in first_url


def test_tracked_chunks_retry_after_rate_limit_preserves_content_digest(relay_settings, configured_client):
    """
    首轮带非直连图片触发可重试失败后，次轮重试仍通过摘要校验并成功送达。
    """
    client, transport = configured_client
    transport.post_res.side_effect = [_rate_limited_response(), _accepted_response()]

    _, _, snapshot = _run_outbox_delivery_pass(
        client, {}, texts=["body"], image=EMBY_BACKDROP, userid="7",
        broadcast=False, initial_attempt=True, preflight=True,
    )
    delivered, first_msg, snapshot = _run_outbox_delivery_pass(
        client, snapshot, texts=["body"], image=EMBY_BACKDROP, userid="7",
        broadcast=False, initial_attempt=True,
    )
    assert delivered is False
    assert [(item.status, item.code) for item in first_msg.collect_delivery_results()] == [
        ("retryable_failure", "rate_limited"),
    ]

    delivered, retry_msg, _ = _run_outbox_delivery_pass(
        client, snapshot, texts=["body"], image=EMBY_BACKDROP, userid="7",
        broadcast=False, initial_attempt=False,
    )
    assert delivered is True
    assert [(item.status, item.code) for item in retry_msg.collect_delivery_results()] == [
        ("confirmed", None),
    ]
    sent = _sent_payloads(transport)
    assert len(sent) == 2
    assert all(unquote(item["file_url"]).startswith(RELAY_PREFIX) for item in sent)


def test_tracked_chunks_without_image_sends_plain_payload_in_outbox(relay_settings, configured_client):
    """
    无图片通知走 Outbox 预检与正式发送时不携带 file_url，也不创建图片凭证目录。
    """
    client, transport = configured_client
    directory = _relay_directory(relay_settings)

    _, _, snapshot = _run_outbox_delivery_pass(
        client, {}, texts=["plain"], image=None, userid="7",
        broadcast=False, initial_attempt=True, preflight=True,
    )
    delivered, message, _ = _run_outbox_delivery_pass(
        client, snapshot, texts=["plain"], image=None, userid="7",
        broadcast=False, initial_attempt=True,
    )
    assert delivered is True
    assert [(item.status, item.code) for item in message.collect_delivery_results()] == [
        ("confirmed", None),
    ]
    assert not directory.exists()
    sent = _sent_payloads(transport)
    assert len(sent) == 1
    assert "file_url" not in sent[0]
