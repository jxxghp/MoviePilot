"""
Rousi Pro 站内通知解析回归：会话 Cookie 读取新通知接口，API Key 模式不误报请求头。
"""

from unittest.mock import Mock

import pytest

import app.modules.indexer.parser.rousi as rousi


def _notification_page(items, *, total=None, unread_count=None, offset=0, limit=50):
    """
    构造 Rousi Pro 未读通知分页响应。
    """
    total = len(items) if total is None else total
    unread_count = total if unread_count is None else unread_count
    return {
        "items": items,
        "limit": limit,
        "offset": offset,
        "total": total,
        "unread_count": unread_count,
    }


def _response(payload, status=200):
    """
    构造仅提供状态码和 JSON 结果的响应替身。
    """
    response = Mock()
    response.status_code = status
    response.json.return_value = payload
    return response


@pytest.fixture
def parser():
    """
    使用合成凭据构造 Rousi Pro 解析器，不访问真实站点。
    """
    return rousi.RousiSiteUserInfo(
        site_name="Rousi Pro",
        url="https://rousi.pro/",
        site_cookie="__Host-peergo_session=synthetic-session",
        apikey="pgk_synthetic",
        token="",
        ua="Rousi-Test",
    )


def test_api_key_without_cookie_skips_notifications_without_request(monkeypatch):
    """
    API Key 模式未配置 Cookie 时跳过消息解析，不得误报 Authorization 请求头或发起通知请求。
    """
    parser = rousi.RousiSiteUserInfo(
        site_name="Rousi Pro",
        url="https://rousi.pro/",
        site_cookie="",
        apikey="pgk_synthetic",
        token="",
        ua="Rousi-Test",
    )
    factory = Mock(side_effect=AssertionError("未配置 Cookie 不应请求通知接口"))
    monkeypatch.setattr(rousi, "RequestUtils", factory)

    parser._pase_unread_msgs()

    factory.assert_not_called()
    assert parser.message_unread == 0
    assert parser.message_unread_contents == []


def test_notification_pages_use_session_cookie_and_build_readable_messages(parser, monkeypatch):
    """
    使用会话 Cookie 分页读取未读通知，并生成带去重来源的可读标题和正文。
    """
    items = [
        {
            "id": "n-1",
            "kind": "torrent_reseed_requested",
            "torrent_title": "示例电影",
            "created_at": "2026-12-18T12:00:00Z",
            "read_at": None,
        },
        {
            "id": "n-2",
            "kind": "content_tip",
            "content_tip_sender_display_name": "小明",
            "content_tip_net_amount": 100,
            "content_tip_target_title": "帖子A",
            "created_at": "2026-12-18T11:00:00Z",
            "read_at": None,
        },
        {
            "id": "n-3",
            "kind": "ratio_watch",
            "ratio_watch_status": "warning",
            "created_at": "2026-12-18T10:00:00Z",
            "read_at": None,
        },
    ]
    client = Mock()
    client.get_res.side_effect = [
        _response(_notification_page(items[:2], total=3, unread_count=3)),
        _response(_notification_page(items[2:], total=3, unread_count=3, offset=2)),
    ]
    factory = Mock(return_value=client)
    monkeypatch.setattr(rousi, "RequestUtils", factory)

    parser._pase_unread_msgs()

    assert factory.call_count == 2
    assert factory.call_args.kwargs == {
        "headers": {"Accept": "application/json, text/plain, */*", "User-Agent": "Rousi-Test"},
        "timeout": 60,
        "proxies": None,
    }
    assert client.get_res.call_count == 2
    first_call, second_call = client.get_res.call_args_list
    assert first_call.kwargs == {
        "url": "https://rousi.pro/api/v1/me/notifications",
        "params": {"limit": 50, "offset": 0, "unread_only": "true"},
        "cookies": "__Host-peergo_session=synthetic-session",
    }
    assert second_call.kwargs["params"] == {"limit": 50, "offset": 2, "unread_only": "true"}

    assert parser.message_unread == 3
    assert len(parser.message_unread_contents) == 3
    head, date, content, source = parser.message_unread_contents[0]
    assert head == "有人请求补种「示例电影」"
    assert date.startswith("2026-12-18")
    assert "请求补种" in content
    assert source == "rousi-notification:n-1"
    assert parser.message_unread_contents[1][0] == "收到 小明 打赏的 100 魔力值"
    assert "帖子A" in parser.message_unread_contents[1][2]
    assert parser.message_unread_contents[2][0] == "分享率预警"


def test_notification_request_failure_does_not_raise(parser, monkeypatch):
    """
    通知接口失败时保留空消息列表，不中断已通过 API Key 解析的用户资料。
    """
    client = Mock()
    client.get_res.return_value = _response(
        {"code": "session_required", "detail": "请重新登录后查看消息。"}, status=401
    )
    monkeypatch.setattr(rousi, "RequestUtils", Mock(return_value=client))

    parser._pase_unread_msgs()

    assert parser.message_unread == 0
    assert parser.message_unread_contents == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (3, 3),
        (0, 0),
        (True, 1),
        (5.0, 5),
        ("5", 5),
        (" 7 ", 7),
        ("3.0", 3),
        ("", None),
        (None, None),
        ("abc", None),
        ({}, None),
        ([1], None),
        (-1, None),
        (-2, None),
    ],
)
def test_coerce_notification_count(value, expected):
    """
    计数字段安全转换：整数/数字字符串可用，畸形值降级为 None 而非抛异常。
    """
    assert rousi._coerce_notification_count(value) == expected


def test_malformed_counts_do_not_raise_and_fallback_to_items(parser, monkeypatch):
    """
    unread_count/total 为畸形值时不得击穿通知解析，未读数按实际条目数降级。
    """
    item = {
        "id": "n-bad-count",
        "kind": "torrent_reseed_requested",
        "torrent_title": "示例电影",
        "created_at": "2026-12-18T12:00:00Z",
        "read_at": None,
    }
    client = Mock()
    client.get_res.return_value = _response({
        "items": [item],
        "total": "abc",
        "unread_count": {"unexpected": True},
    })
    monkeypatch.setattr(rousi, "RequestUtils", Mock(return_value=client))

    parser._pase_unread_msgs()

    assert parser.message_unread == 1
    assert len(parser.message_unread_contents) == 1
    assert parser.message_unread_contents[0][3] == "rousi-notification:n-bad-count"


def test_missing_total_paginates_until_short_page(parser, monkeypatch):
    """
    total 缺失时按页大小判断末页，超过一页的未读通知不得只取首页。
    """
    def _items(start, count):
        return [
            {
                "id": f"n-{start + index}",
                "kind": "ratio_watch",
                "ratio_watch_status": "warning",
                "created_at": "2026-12-18T10:00:00Z",
                "read_at": None,
            }
            for index in range(count)
        ]

    client = Mock()
    client.get_res.side_effect = [
        _response({"items": _items(0, 50)}),
        _response({"items": _items(50, 2)}),
    ]
    monkeypatch.setattr(rousi, "RequestUtils", Mock(return_value=client))

    parser._pase_unread_msgs()

    assert client.get_res.call_count == 2
    assert parser.message_unread == 52
    assert len(parser.message_unread_contents) == 52
