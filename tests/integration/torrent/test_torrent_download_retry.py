"""
种子 GET 的有界重试、缓存与冷却策略离线回归。
"""

import asyncio
import copy
import hashlib
import json
from datetime import datetime
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from requests import PreparedRequest, Response
from requests.adapters import HTTPAdapter
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ProxyError, RequestException, SSLError, Timeout

import app.api.endpoints.torrent as torrent_api
import app.application.torrent.download as download
import app.chain.download.failure as failure_owner
import app.chain.download.submission as submission
from app.application.download.failures import DownloadFailureWrite
from app.chain.download import DownloadChain
from app.chain.download.batch import _BatchDownloadRun
from app.chain.download.failure import (
    DOWNLOAD_FAILURE_DUPLICATE_MESSAGE,
    DOWNLOAD_FAILURE_DUPLICATE_TTL_SECONDS,
    DownloadFailureOwner,
)
from app.db.adapters.download import TransactionalDownloadFailureRepository
from app.db.models.downloadfailure import DownloadFailure
from app.db.session import SessionFactory, async_session_scope
from app.domain.context import Context, MediaInfo, TorrentInfo
from app.domain.metainfo import MetaInfo
from app.schemas.media import build_media_key, resolve_media_identity
from app.schemas.types import MediaSource, MediaType

URL = "https://tracker.example/download.php?id=39"
CONTENT = b"d4:infod4:name10:Series.mkv6:lengthi1eee"


def _response(status=200, content=CONTENT):
    """
    使用真实 Response 保证错误状态的布尔值不会掩盖状态码。
    """
    response = Response()
    response.status_code = status
    response._content = content
    response.encoding = "utf-8"
    return response


@pytest.fixture
def boundary(monkeypatch):
    """
    隔离 HTTP、缓存和等待，保留真实种子解析与用例编排。
    """
    port = Mock()
    monkeypatch.setattr(download, "_torrent_http_port", port)
    cache = Mock()
    cache.get.return_value = None
    monkeypatch.setattr(download, "FileCache", Mock(return_value=cache))
    sleep = Mock()
    monkeypatch.setattr(download.time, "sleep", sleep)
    invalid = {}
    monkeypatch.setattr(download, "TTLCache", Mock(return_value=invalid))
    monkeypatch.setattr(download, "AsyncTTLCache", Mock(return_value=SimpleNamespace(
        pop=AsyncMock(side_effect=lambda key, default: invalid.pop(key, default)),
    )))
    helper = download.TorrentHelper()
    helper.add_invalid = Mock(wraps=helper.add_invalid)
    return helper, port, cache, sleep


@pytest.mark.parametrize("failure", [None, 403, 500, 502, 503, 525, b"", b"d4:info", b"<html>CF</html>"])
def test_transient_failure_recovers_without_invalid_cache(boundary, failure):
    """
    网络异常的 None、代理错误和截断响应均可恢复，保持访问参数。
    """
    helper, port, cache, sleep = boundary
    failed = _response(failure) if isinstance(failure, int) else (
        _response(content=failure) if failure is not None else None
    )
    port.request.side_effect = [failed, _response()]

    result = helper.download_torrent(URL, cookie="session=test", ua="TestAgent", referer="https://tracker.example/")

    assert result[1:5] == (CONTENT, "", ["Series.mkv"], "")
    assert port.request.call_count == 2
    assert port.request.call_args_list[0] == port.request.call_args_list[1]
    sleep.assert_called_once_with(1)
    helper.add_invalid.assert_not_called()
    cache.set.assert_called_once()


@pytest.mark.parametrize("status", [None, 403, 525])
def test_exhausted_retry_is_bounded_and_does_not_poison_url(boundary, status):
    """
    失败耗尽后保留最终原因，总共三次请求且不写 24 小时缓存。
    """
    helper, port, cache, sleep = boundary
    port.request.return_value = None if status is None else _response(status)

    result = helper.download_torrent(URL)

    assert result[1] is None
    assert result[4] == ("无法打开链接" if status is None else f"下载种子出错，状态码：{status}")
    assert port.request.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2]
    helper.add_invalid.assert_not_called()
    cache.set.assert_not_called()


@pytest.mark.parametrize("error,reason", [(ProxyError, "代理连接失败"), (Timeout, "请求超时"),
                                         (SSLError, "TLS 连接失败"),
                                         (RequestsConnectionError, "网络连接失败"), (RequestException, "网络请求失败")])
@pytest.mark.parametrize("cache_invalid,attempts", [(True, 3), (False, 1)])
def test_torrent_network_failures_preserve_safe_diagnostics(boundary, monkeypatch, error, reason,
                                                           cache_invalid, attempts):
    """
    真实传输适配器把最终网络故障类别传到下载层，保留重试预算且不把地址或代理凭据暴露给用户。
    """
    from app.startup.composition import site as site_composition

    helper, _, cache, sleep = boundary
    transport = Mock()
    transport.get_res.side_effect = error("https://user:password@site.example/download?passkey=private-key")
    monkeypatch.setattr(site_composition, "RequestUtils", Mock(return_value=transport))
    monkeypatch.setattr(download, "_require_torrent_port", lambda: site_composition._TorrentHttpAdapter())

    result = helper.download_torrent(URL, cache_invalid=cache_invalid)

    assert reason in result[4]
    assert "passkey" not in result[4]
    assert "password" not in result[4]
    assert "private-key" not in result[4]
    assert transport.get_res.call_count == attempts
    assert transport.get_res.call_args.kwargs["raise_exception"] is True
    assert sleep.call_count == attempts - 1
    helper.add_invalid.assert_not_called()
    cache.set.assert_not_called()


@pytest.mark.parametrize("error", [ProxyError, Timeout])
def test_confirmation_post_keeps_network_diagnostic_without_replaying_side_effect(boundary, monkeypatch, error):
    """
    首次下载确认 POST 遇到代理或超时异常只提交一次，并把安全诊断交还调用方。
    """
    from app.startup.composition import site as site_composition

    helper, _, _, sleep = boundary
    transport = Mock()
    transport.get_res.return_value = _response(content=(
        '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    ))
    transport.post_res.side_effect = error("fictional connection failure")
    monkeypatch.setattr(site_composition, "RequestUtils", Mock(return_value=transport))
    monkeypatch.setattr(download, "_require_torrent_port", lambda: site_composition._TorrentHttpAdapter())

    result = helper.download_torrent(URL)

    assert "代理连接失败" in result[4] if error is ProxyError else "请求超时" in result[4]
    transport.get_res.assert_called_once()
    transport.post_res.assert_called_once()
    sleep.assert_not_called()
    helper.add_invalid.assert_not_called()


@pytest.mark.parametrize("status", [401, 404, 410, 429])
def test_permanent_errors_and_rate_limit_are_not_retried(boundary, status):
    """
    确定失效地址保留无效缓存，429 保留站点流控语义且不短退避。
    """
    helper, port, _, sleep = boundary
    port.request.return_value = _response(status)

    assert helper.download_torrent(URL)[1] is None

    port.request.assert_called_once()
    sleep.assert_not_called()
    assert helper.add_invalid.call_count == (0 if status == 429 else 1)


@pytest.mark.parametrize("signed,cache_invalid", [(True, True), (False, False)])
def test_signed_and_indirect_links_keep_single_attempt(boundary, signed, cache_invalid):
    """
    签名刷新和换票继续由上层持有重试预算。
    """
    helper, port, _, sleep = boundary
    port.request.return_value = _response(403)
    url = URL + "&t=1&sign=old" if signed else URL

    assert helper.download_torrent(url, cache_invalid=cache_invalid)[1] is None

    port.request.assert_called_once()
    sleep.assert_not_called()
    helper.add_invalid.assert_not_called()


@pytest.fixture
def cookie_transport(boundary, monkeypatch):
    """
    使用真实端口和请求准备流程，只在发送前截获请求，按顺序回放原始响应头。
    """
    from app.startup.composition import site as site_composition

    helper, _, _, _ = boundary
    download.configure_torrent_port(site_composition._TorrentHttpAdapter)
    replies = []
    sent = []

    def send(_adapter, request: PreparedRequest, **_kwargs) -> Response:
        """
        保留重复的 Set-Cookie，模拟底层传输向会话提供的响应。
        """
        sent.append(request)
        status, body, location, cookies = replies.pop(0)
        response = _response(status, body)
        response.request = request
        response.url = request.url
        headers = Message()
        for cookie in cookies:
            headers.add_header("Set-Cookie", cookie)
        response.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=headers), release_conn=Mock())
        if location:
            response.headers["Location"] = location
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    return helper, replies, sent


@pytest.mark.parametrize("domain", ["", "; Domain=tracker.example"])
def test_confirmation_cookies_follow_same_origin_only_within_one_download(cookie_transport, domain):
    """
    跳转和确认页下发的 Cookie 随表单提交，同名值可替换或删除，下一次下载独立。
    """
    helper, replies, sent = cookie_transport
    page = '下载种子文件<form method="post"><input type="hidden" name="csrf" value="token"></form>'.encode()
    replies.extend([
        (302, b"", "/confirm", ["hop=one; Path=/; Secure"]),
        (200, page, None, [
            f"csrf=new; Path=/; HttpOnly{domain}", f"expired=; Max-Age=0; Path=/{domain}",
            "private=value; Path=/private", "foreign=value; Domain=other.example",
        ]),
        (303, b"", "/file", ["hop=two; Path=/"]),
        (200, CONTENT, None, []),
        (200, CONTENT, None, []),
    ])

    assert helper.download_torrent(URL, cookie="login=a%2Bb=; csrf=old; expired=old")[1] == CONTENT
    assert helper.download_torrent(URL, cookie="login=next")[1] == CONTENT

    assert [req.method for req in sent] == ["GET", "GET", "POST", "GET", "GET"]
    assert sent[2].body == "csrf=token"
    assert sorted(sent[2].headers["Cookie"].split("; ")) == ["csrf=new", "hop=one", "login=a%2Bb="]
    assert sorted(sent[3].headers["Cookie"].split("; ")) == ["csrf=new", "hop=two", "login=a%2Bb="]
    assert sent[4].headers["Cookie"] == "login=next"


@pytest.mark.parametrize("target", ["https://cdn.tracker.example/file", "https://tracker.example:8443/file"])
def test_redirect_discards_response_cookies_even_on_return(cookie_transport, target):
    """
    切换主机或端口后，即使返回原来源也不能再发送站点凭据和临时 Cookie。
    """
    helper, replies, sent = cookie_transport
    replies.extend([
        (302, b"", target, ["proof=one; Domain=tracker.example; Path=/"]),
        (302, b"", "https://tracker.example/final", ["proof=two; Domain=tracker.example; Path=/"]),
        (200, CONTENT, None, []),
    ])

    assert helper.download_torrent(URL, cookie="login=initial", referer=URL)[1] == CONTENT
    assert [req.headers.get("Cookie") for req in sent] == ["login=initial", None, None]
    assert sent[0].headers["Referer"] == URL
    assert all(not req.headers.get("Referer") for req in sent[1:])


def test_first_download_confirmation_post_is_not_retried(boundary):
    """
    识别首次下载确认页后只提交一次 POST，不重复有副作用的操作。
    """
    helper, port, _, sleep = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    port.request.side_effect = [_response(content=page), _response(503)]

    result = helper.download_torrent(URL)
    assert result[1] is None
    assert result[4] == "下载种子出错，状态码：503"

    assert [call.kwargs["method"] for call in port.request.call_args_list] == ["GET", "POST"]
    sleep.assert_not_called()
    helper.add_invalid.assert_not_called()


def test_first_download_confirmation_preserves_quota_error(boundary):
    """
    确认 POST 遇到站点限流时保留原因，不把限流页当作失效种子。
    """
    helper, port, _, _ = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    message = "相同種子當天最多下載10次"
    port.request.side_effect = [_response(content=page), _response(content=json.dumps({"message": message}).encode())]

    assert helper.download_torrent(URL)[4] == f"站点限流：{message}"
    assert port.request.call_count == 2
    helper.add_invalid.assert_not_called()


def test_first_download_confirmation_empty_response_is_transient(boundary):
    """
    确认请求的空响应不证明种子无效，不能污染资源黑名单。
    """
    helper, port, _, _ = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    port.request.side_effect = [_response(content=page), _response(content=b"")]

    assert helper.download_torrent(URL)[4] == "未下载到种子数据"
    assert port.request.call_count == 2
    helper.add_invalid.assert_not_called()


@pytest.mark.parametrize("status", [301, 302, 303])
@pytest.mark.parametrize("location", ["/file.torrent", "?id=39&confirmed=1", URL])
def test_confirmation_redirect_switches_to_get_and_caches_original_url(boundary, status, location):
    """
    首次确认后的跳转改用 GET，兼容相对地址及原地址并保留原始缓存键。
    """
    helper, port, cache, sleep = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    redirect = _response(status)
    redirect.headers["Location"] = location
    redirect.close = Mock()
    port.request.side_effect = [_response(content=page), redirect, _response()]

    result = helper.download_torrent(URL, cookie="session=test", ua="TestAgent")

    assert result[1:5] == (CONTENT, "", ["Series.mkv"], "")
    calls = [call.kwargs for call in port.request.call_args_list]
    assert [call["method"] for call in calls] == ["GET", "POST", "GET"]
    assert calls[1]["data"] == {"confirm": "yes"}
    assert calls[2]["url"] == download.urljoin(URL, location)
    assert calls[2].get("data") is None
    assert [call["cookie"] for call in calls] == ["session=test"] * 3
    assert calls[2]["referer"] == URL
    assert all(call["ua"] == "TestAgent" and call["allow_redirects"] is False for call in calls)
    cache.set.assert_called_once_with(result[0].as_posix(), CONTENT, region="torrents")
    assert result[0] == Path(download.HashUtils.md5(URL)).with_suffix(".torrent")
    redirect.close.assert_called_once()
    helper.add_invalid.assert_not_called()
    sleep.assert_not_called()


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("final_status", [200, 503])
def test_confirmation_redirect_preserves_post_without_retry(boundary, status, final_status):
    """
    307/308 在同来源保留确认表单，目标瞬时失败也不能重试 POST。
    """
    helper, port, cache, sleep = boundary
    page = '下载种子文件<form action="?"><input name="token" value="secret"></form>'.encode()
    redirect = _response(status)
    redirect.headers["Location"] = "/confirmed.php?id=39"
    redirect.close = Mock()
    port.request.side_effect = [_response(content=page), redirect, _response(final_status)]

    result = helper.download_torrent(URL, cookie="session=test")

    assert result[1] == (CONTENT if final_status == 200 else None)
    assert result[4] == ("" if final_status == 200 else "下载种子出错，状态码：503")
    calls = [call.kwargs for call in port.request.call_args_list]
    assert [call["method"] for call in calls] == ["GET", "POST", "POST"]
    assert calls[2]["url"] == "https://tracker.example/confirmed.php?id=39"
    assert calls[1]["data"] == calls[2]["data"] == {"token": "secret"}
    assert calls[2]["cookie"] == "session=test"
    assert calls[2]["allow_redirects"] is False
    assert cache.set.call_count == (1 if final_status == 200 else 0)
    redirect.close.assert_called_once()
    helper.add_invalid.assert_not_called()
    sleep.assert_not_called()


@pytest.mark.parametrize("status", [307, 308])
def test_confirmation_redirect_refuses_cross_origin_post(boundary, status):
    """
    需要保留 POST 的跨来源跳转必须终止，不能外发 Cookie 或隐藏表单凭据。
    """
    helper, port, cache, sleep = boundary
    page = '下载种子文件<form action="?"><input name="token" value="secret"></form>'.encode()
    redirect = _response(status)
    redirect.headers["Location"] = "https://other.example/file.torrent"
    redirect.close = Mock()
    port.request.side_effect = [_response(content=page), redirect]

    result = helper.download_torrent(URL, cookie="session=test")

    assert result[1] is None
    assert result[4] == "首次下载确认重定向不能向其他来源提交表单"
    assert port.request.call_count == 2
    redirect.close.assert_called_once()
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()
    sleep.assert_not_called()


def test_confirmation_redirect_drops_credentials_permanently_after_cross_origin(boundary):
    """
    确认后跨站改用 GET，再回原站也不恢复 Cookie、Referer 和表单字段。
    """
    helper, port, _, _ = boundary
    page = '下载种子文件<form action="?"><input name="token" value="secret"></form>'.encode()
    redirects = [_response(302), _response(307)]
    redirects[0].headers["Location"] = "https://cdn.example/file.torrent"
    redirects[1].headers["Location"] = "https://tracker.example/final.torrent"
    for response in redirects:
        response.close = Mock()
    port.request.side_effect = [_response(content=page), *redirects, _response()]

    assert helper.download_torrent(URL, cookie="session=test", referer="https://tracker.example/private")[1] == CONTENT

    calls = [call.kwargs for call in port.request.call_args_list]
    assert [call["method"] for call in calls] == ["GET", "POST", "GET", "GET"]
    assert [call["cookie"] for call in calls] == ["session=test", "session=test", None, None]
    assert [call["referer"] for call in calls] == ["https://tracker.example/private", URL, None, None]
    assert all(call.get("data") is None for call in calls[2:])
    for response in redirects:
        response.close.assert_called_once()


@pytest.mark.parametrize("location, error", [
    (None, "种子下载重定向缺少目标地址"),
    ("file:///tmp/private.torrent", "种子下载重定向目标无效"),
    ("https://user:secret@other.example/file.torrent", "种子下载重定向目标无效"),
])
def test_confirmation_redirect_rejects_invalid_target(boundary, location, error):
    """
    确认后缺失或非法跳转目标时返回明确错误，不能发起额外请求或缓存无效地址。
    """
    helper, port, cache, _ = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    redirect = _response(302)
    if location is not None:
        redirect.headers["Location"] = location
    redirect.close = Mock()
    port.request.side_effect = [_response(content=page), redirect]

    assert helper.download_torrent(URL)[4] == error
    assert port.request.call_count == 2
    redirect.close.assert_called_once()
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()


@pytest.mark.parametrize("status", [302, 307])
def test_confirmation_redirect_loop_is_bounded(boundary, status):
    """
    按方法与地址识别确认跳转环路，允许 POST 转 GET，但不循环重发确认。
    """
    helper, port, cache, _ = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    redirect = _response(status)
    redirect.headers["Location"] = URL
    redirect.close = Mock()
    port.request.side_effect = [_response(content=page), redirect, redirect]

    assert helper.download_torrent(URL)[4] == "种子下载重定向出现环路"
    assert port.request.call_count == (3 if status == 302 else 2)
    assert [call.kwargs["method"] for call in port.request.call_args_list].count("POST") == 1
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()


def test_confirmation_redirect_hop_limit_is_shared_by_post_and_get(boundary):
    """
    确认 POST 和后续 GET 共用有限跳转预算，不能无限追逐不同地址。
    """
    helper, port, cache, _ = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    redirects = [_response(302) for _ in range(9)]
    for index, response in enumerate(redirects):
        response.headers["Location"] = f"/file.torrent?hop={index}"
        response.close = Mock()
    port.request.side_effect = [_response(content=page), *redirects]

    assert helper.download_torrent(URL)[4] == "种子下载重定向次数超过上限"
    assert port.request.call_count == 10
    for response in redirects:
        response.close.assert_called_once()
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()


@pytest.mark.parametrize("in_body", [False, True])
def test_confirmation_redirect_can_return_magnet(boundary, in_body):
    """
    确认后跳转或落地正文给出磁力链接时直接返回，不缓存为损坏种子。
    """
    helper, port, cache, _ = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    magnet = "magnet:?xt=urn:btih:abc"
    redirect = _response(302)
    redirect.headers["Location"] = "/file.torrent" if in_body else magnet
    redirect.close = Mock()
    responses = [_response(content=page), redirect]
    if in_body:
        responses.append(_response(content=magnet.encode()))
    port.request.side_effect = responses

    assert helper.download_torrent(URL)[1] == magnet
    assert port.request.call_count == (3 if in_body else 2)
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()


def test_confirmation_redirect_preserves_rate_limit(boundary):
    """
    确认后的落地频控保留站点原因，不触发普通 GET 重试或失效缓存。
    """
    helper, port, cache, sleep = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    redirect = _response(302)
    redirect.headers["Location"] = "/file.torrent"
    redirect.close = Mock()
    message = "Request frequency limit, please try in 600 seconds."
    port.request.side_effect = [_response(content=page), redirect, _response(403, f"<html>{message}</html>".encode())]

    assert helper.download_torrent(URL)[4] == f"站点限流：{message}"
    assert port.request.call_count == 3
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()
    sleep.assert_not_called()


@pytest.mark.parametrize("link_type, attempts", [("ordinary", 3), ("signed", 1), ("indirect", 1), ("signed-target", 1)])
def test_confirmation_redirect_get_keeps_original_retry_policy(boundary, link_type, attempts):
    """
    确认后的普通 GET 可退避，签名和换票链路仍只尝试一次且从不重放确认。
    """
    helper, port, cache, sleep = boundary
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    url = URL + "&t=1&sign=old" if link_type == "signed" else URL
    redirect = _response(302)
    redirect.headers["Location"] = "/file.torrent?t=1&sign=new" if link_type == "signed-target" else "/file.torrent"
    redirect.close = Mock()
    port.request.side_effect = [_response(content=page), redirect, *[_response(503) for _ in range(attempts)]]

    assert helper.download_torrent(url, cache_invalid=link_type != "indirect")[4] == "下载种子出错，状态码：503"
    assert [call.kwargs["method"] for call in port.request.call_args_list] == ["GET", "POST", *["GET"] * attempts]
    assert sleep.call_count == attempts - 1
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()


def test_magnet_body_on_error_does_not_bypass_status_check(boundary):
    """
    非成功响应即使正文看似磁力链接也必须保留 HTTP 错误。
    """
    helper, port, cache, _ = boundary
    port.request.return_value = _response(401, b"magnet:?xt=urn:btih:abc")

    assert helper.download_torrent(URL)[4] == "下载种子出错，状态码：401"
    port.request.assert_called_once()
    cache.set.assert_not_called()


@pytest.mark.parametrize("marker", ["下载种子文件", "下載種子檔案"])
@pytest.mark.parametrize("form", [
    '<form action="?"><input value="yes" name="confirm"></form>',
    "<form method='POST' action='?'><input value='a&amp;b' name='token'></form>",
    '<form method="post"><input name="confirm" value="yes"></form>',
    '<form action="download.php?id=39" method="post"><input name="confirm" value="yes"></form>',
    '<form action="?"><input name="token" value="a&amp;b"><button name="confirm" value="yes">下载</button></form>',
])
def test_first_download_form_variants_are_confirmed(boundary, form, marker):
    """
    按 HTML 表单语义提交确认，兼容属性顺序、引号、实体和提交按钮。
    """
    helper, port, cache, sleep = boundary
    page = (marker + form).encode()
    port.request.side_effect = [_response(content=page), _response()]

    assert helper.download_torrent(URL, cookie="session=test")[1] == CONTENT

    assert [call.kwargs["method"] for call in port.request.call_args_list] == ["GET", "POST"]
    posted = port.request.call_args.kwargs
    assert posted["url"] == URL
    assert posted["cookie"] == "session=test"
    assert posted["referer"] == URL
    assert posted["data"] == ({"token": "a&b", "confirm": "yes"} if "button" in form else
                              {"token": "a&b"} if "token" in form else {"confirm": "yes"})
    cache.set.assert_called_once()
    helper.add_invalid.assert_not_called()
    sleep.assert_not_called()


def test_first_download_form_never_posts_credentials_to_other_origin(boundary):
    """
    确认表单不能把站点 Cookie 和隐藏凭据发送到其他来源。
    """
    helper, port, _, _ = boundary
    page = '下载种子文件<form action="https://other.example/download.php"><input name="token" value="secret"></form>'
    port.request.return_value = _response(content=page.encode())

    assert helper.download_torrent(URL, cookie="session=test")[1] is None
    port.request.assert_called_once()
    helper.add_invalid.assert_called_once_with(URL)


def test_failed_confirmation_blacklists_original_url_after_redirect(boundary):
    """
    确认后仍返回 HTML 时屏蔽原资源地址，刷新候选使用同一个黑名单键。
    """
    helper, port, _, _ = boundary
    redirect = _response(302)
    redirect.headers["Location"] = "https://tracker.example/download.php?id=39&confirm=1"
    page = '下载种子文件<form action="?"><input name="confirm" value="yes"></form>'.encode()
    port.request.side_effect = [redirect, _response(content=page), _response(content=page)]

    assert helper.download_torrent(URL)[1] is None
    helper.add_invalid.assert_called_once_with(URL)
    assert helper.is_invalid(URL)


def test_chain_blacklist_suppresses_repeated_requests_and_notifications(boundary):
    """
    多轮下载同一失败资源只提醒首次，并阻止后续请求和错误通知。
    """
    _, port, _, _ = boundary
    port.request.return_value = _response(content=b"<html>invalid torrent</html>")
    chain = object.__new__(DownloadChain)
    chain.post_message = Mock()
    torrent = TorrentInfo(site=1, site_name="test", title="Series S01E39", enclosure=URL)

    for _ in range(5):
        assert chain.download_torrent(torrent)[0] is None

    assert port.request.call_count == 3
    chain.post_message.assert_called_once()


@pytest.mark.parametrize("error", ["种子数据有误，请确认链接是否正确",
                                   "种子数据有误，请确认链接是否正确，如为PT站点则需手工在站点下载一次种子"])
def test_invalid_torrent_data_has_resource_cooldown(error):
    """
    无效种子及确认失败使用资源级冷却，重启也不会退回每小时通知。
    """
    assert DownloadFailureOwner._download_failure_ttl(error) == 86400


@pytest.mark.parametrize("partial", [False, True])
def test_episode_probe_invalid_content_allows_recovered_download(boundary, monkeypatch, partial):
    """
    核对集数遇到站点维护页时本批去重，记录短冷却，站点恢复后可立即正式下载。

    :param boundary: 隔离种子请求、缓存和等待的边界夹具
    :param monkeypatch: 恢复共享种子助手替身的测试夹具
    :param partial: 是否走拆包核对集数路径
    """
    helper, port, _, sleep = boundary
    monkeypatch.setattr(submission, "TorrentHelper", Mock(return_value=helper))
    port.request.side_effect = [_response(content=b"<html>Site maintenance</html>"), _response()]
    chain = object.__new__(DownloadChain)
    chain.post_message = Mock()
    chain.download_failure_repository = Mock()
    torrent = TorrentInfo(site=1, site_name="test", title="Series S01", enclosure=URL, site_cookie="session=test")
    context = Context(
        torrent_info=torrent, media_info=MediaInfo(title="Series", type=MediaType.TV),
        meta_info=MetaInfo("Series S01"),
    )
    options = dict(save_path=None, channel=None, source="Subscribe|39", userid=None,
                   username=None, downloader=None, custom_words=None, governance=None)
    batch = _BatchDownloadRun(chain, [], {}, options, None)

    assert batch._read_torrent(context, partial=partial) is None
    assert batch._in_failure_cooldown(context)
    port.request.assert_called_once()
    sleep.assert_not_called()
    chain.post_message.assert_not_called()

    assert chain.download_torrent(torrent) == (CONTENT, "", ["Series.mkv"])
    assert port.request.call_count == 2
    helper.add_invalid.assert_not_called()
    chain.download_failure_repository.record_failure.assert_called_once()
    failure = chain.download_failure_repository.record_failure.call_args.args[0]
    assert failure.error_message == "种子数据有误，请确认链接是否正确"
    assert (datetime.fromisoformat(failure.next_retry_at)
            - datetime.fromisoformat(failure.failed_at)).total_seconds() == 3600


def test_invalid_content_preparation_preserves_persisted_resource_cooldown(boundary, monkeypatch):
    """
    单任务准备保留无效种子原因，持久化冷却不能再被统一空内容错误覆盖。
    """
    _, port, _, _ = boundary
    port.request.return_value = _response(content=b"<html>invalid torrent</html>")
    chain = object.__new__(DownloadChain)
    chain.post_message = Mock()
    chain.download_failure_repository = Mock()
    chain._apply_resource_download_event = Mock(return_value=(None, None))
    context = Context(
        torrent_info=TorrentInfo(site=1, site_name="test", title="Series S01E39", enclosure=URL),
        media_info=MediaInfo(title="Series", type=MediaType.TV), meta_info=MetaInfo("Series S01E39"),
    )
    media = Mock()
    media.supplement_tmdb_info.return_value = context.media_info
    monkeypatch.setattr(submission, "MediaChain", Mock(return_value=media))

    prepared, error = chain._prepare_download_single(
        context=context, torrent_file=None, torrent_content=None, episodes=None,
        channel=None, source="Subscribe|1", downloader=None, save_path=None, userid=None, username=None,
    )

    assert prepared is None
    failure = chain.download_failure_repository.record_failure.call_args.args[0]
    assert failure.error_message == error == "种子数据有误，请确认链接是否正确"
    assert (datetime.fromisoformat(failure.next_retry_at)
            - datetime.fromisoformat(failure.failed_at)).total_seconds() == 86400


def _duplicate_backoff_context():
    """
    构造可生成稳定资源指纹的重复提交上下文。
    """
    return Context(
        torrent_info=TorrentInfo(site=1, site_name="test", title="Series S01", enclosure=URL),
        media_info=MediaInfo(title="Series", type=MediaType.TV),
        meta_info=MetaInfo("Series S01"),
    )


@pytest.fixture
def manual_reidentify(boundary, db, monkeypatch):
    """
    保留真实下载失败仓储、无效地址缓存和重新识别接口，仅隔离媒体与种子快照端口。
    """
    db.watermark(DownloadFailure)
    helper = boundary[0]
    chain = object.__new__(DownloadChain)
    chain.download_failure_repository = TransactionalDownloadFailureRepository(SessionFactory, async_session_scope)
    target = _duplicate_backoff_context()
    target.media_info = MediaInfo(type=MediaType.TV, title="Series", media_source=MediaSource.TMDB, media_id="1")
    target.candidate_recognized = False
    target.media_info_is_target = True
    target.media_recognize_fail_count = 3
    original = chain._record_download_failure(target, "无法打开链接", source="Subscribe|1")
    duplicate = chain._record_duplicate_download_backoff(target, source="Subscribe|1")
    other = copy.deepcopy(target)
    other.torrent_info.enclosure = URL.replace("39", "40")
    unrelated = chain._record_download_failure(other, "无法打开链接", source="Subscribe|1")
    helper.add_invalid(target.torrent_info.enclosure)
    helper.add_invalid(other.torrent_info.enclosure)
    cache_chain = Mock()
    cache_chain.async_get_torrents = AsyncMock(return_value={"tracker.example": [target]})
    cache_chain.split_cache_contexts.return_value = ({"tracker.example": [target]}, {})
    cache_chain.cache_files.return_value = ("video", "music")
    cache_chain.async_save_cache = AsyncMock()
    media_chain = SimpleNamespace(async_recognize_media=AsyncMock(return_value=copy.deepcopy(target.media_info)))
    monkeypatch.setattr(torrent_api, "TorrentsChain", lambda: cache_chain)
    monkeypatch.setattr(torrent_api, "MediaChain", lambda: media_chain)
    monkeypatch.setattr(torrent_api, "DownloadChain", lambda: chain)
    return SimpleNamespace(chain=chain, target=target, other=other, cache=cache_chain, media=media_chain,
                           helper=helper, original=original, duplicate=duplicate, unrelated=unrelated)


def _reidentify_retry_target(scope, media_id="1"):
    """
    通过现有管理员重识别入口处理目标缓存，不主动调用下载器。
    """
    torrent = scope.target.torrent_info
    return asyncio.run(torrent_api.reidentify_cache(
        domain="tracker.example", torrent_hash=torrent_api.HashUtils.md5(f"{torrent.title}{torrent.description}"),
        media_source=MediaSource.TMDB, media_id=media_id, _=Mock(),
    ))


@pytest.mark.parametrize("identity_changed", [False, True])
def test_manual_reidentify_releases_only_that_resources_failure(manual_reidentify, identity_changed):
    """
    手工重识别同一身份或修正身份后，清除前后失败指纹和原地址标记，保留其他资源及重复提交保护。
    """
    scope = manual_reidentify
    failures = [scope.original]
    if identity_changed:
        corrected = copy.deepcopy(scope.target)
        corrected.media_info.media_id = "2"
        failures.append(scope.chain._record_download_failure(corrected, "无法打开链接", source="Subscribe|1"))
        scope.media.async_recognize_media.return_value = corrected.media_info

    response = _reidentify_retry_target(scope, media_id="2" if identity_changed else "1")

    assert response.success
    active = scope.chain.download_failure_repository.get_active_by_fingerprints(
        failures + [scope.unrelated, scope.duplicate], "0000",
    )
    assert set(active) == {scope.unrelated, scope.duplicate}
    assert not scope.helper.is_invalid(scope.target.torrent_info.enclosure)
    assert scope.helper.is_invalid(scope.other.torrent_info.enclosure)
    assert scope.target.candidate_recognized
    assert not scope.target.media_info_is_target
    assert scope.target.media_recognize_fail_count == 0
    assert scope.target.match_source == str(MediaSource.TMDB)
    scope.cache.async_save_cache.assert_awaited_once()


@pytest.mark.parametrize("failure", ["recognition", "save", "reset", "reset_commit"])
def test_manual_reidentify_does_not_clear_backoff_before_success(manual_reidentify, monkeypatch, failure):
    """
    识别无结果、缓存保存失败或清理事务失败时，不错误放行资源，也不把未完成的清理返回为成功。
    """
    scope = manual_reidentify
    if failure == "recognition":
        scope.media.async_recognize_media.return_value = None
    elif failure == "save":
        scope.cache.async_save_cache.side_effect = OSError("fictional cache write failure")
    elif failure == "reset":
        monkeypatch.setattr(scope.chain.download_failure_repository, "async_delete_by_fingerprints",
                            AsyncMock(side_effect=OSError("fictional database failure")))
    else:
        from app.db.adapters.download import SqlAlchemyAsyncUnitOfWork

        monkeypatch.setattr(SqlAlchemyAsyncUnitOfWork, "commit", AsyncMock(side_effect=OSError("fictional commit failure")))

    response = _reidentify_retry_target(scope)

    assert response.success is (failure == "recognition")
    active = scope.chain.download_failure_repository.get_active_by_fingerprints([scope.original], "0000")
    assert scope.original in active
    assert scope.helper.is_invalid(scope.target.torrent_info.enclosure)
    if failure.startswith("reset"):
        assert "清除下载失败记录失败" in response.message


def test_empty_failure_clear_does_not_delete_other_resources(manual_reidentify):
    """
    没有明确资源指纹的清理请求幂等返回，不退化为全表或按媒体删除。
    """
    scope = manual_reidentify
    assert asyncio.run(scope.chain.download_failure_repository.async_delete_by_fingerprints([])) == 0
    assert scope.chain.download_failure_repository.get_active_by_fingerprints([scope.original], "0000")


def test_manual_retry_requires_an_async_database_boundary():
    """
    未装配异步会话时拒绝清理，不在请求事件循环中退回同步事务。
    """
    repository = TransactionalDownloadFailureRepository(SessionFactory)
    with pytest.raises(RuntimeError, match="异步会话尚未装配"):
        asyncio.run(repository.async_delete_by_fingerprints(["missing"]))


def test_invalid_marker_clear_uses_the_same_sync_and_async_cache_region():
    """
    真实缓存代理中，同步下载写入的无效地址能由人工重试的异步路径清除。
    """
    helper = download.TorrentHelper()
    url = "https://tracker.example/download.php?id=manual-retry-cache-parity"
    try:
        helper.add_invalid(url)
        assert helper.is_invalid(url)
        asyncio.run(helper.async_remove_invalid(url))
        assert not helper.is_invalid(url)
        asyncio.run(helper.async_remove_invalid(url))
        assert not helper.is_invalid(url)
    finally:
        helper._invalid_torrents.pop(url, False)


@pytest.mark.parametrize("source,recorded", [("Subscribe|1", True), ("MoviePilot|手动下载", False)])
def test_duplicate_submission_backoff_is_subscribe_only_and_long(source, recorded):
    """
    重复提交退避只为订阅来源登记台账，并使用覆盖重新选源周期的长冷却与中性成因。
    """
    chain = object.__new__(DownloadChain)
    chain.download_failure_repository = Mock()
    context = _duplicate_backoff_context()

    fingerprint = chain._record_duplicate_download_backoff(
        context=context, downloader="qb", source=source,
    )

    if not recorded:
        assert fingerprint is None
        chain.download_failure_repository.record_failure.assert_not_called()
        return
    write = chain.download_failure_repository.record_failure.call_args.args[0]
    assert write.error_message == DOWNLOAD_FAILURE_DUPLICATE_MESSAGE
    assert write.downloader == "qb"
    assert (datetime.fromisoformat(write.next_retry_at)
            - datetime.fromisoformat(write.failed_at)).total_seconds() == DOWNLOAD_FAILURE_DUPLICATE_TTL_SECONDS
    assert fingerprint == chain._build_download_failure_fingerprint(context, resource_backoff=True, source=source)


def test_duplicate_backoff_cools_only_that_resource_for_subscription_candidates(db, monkeypatch):
    """
    退避按资源指纹生效：同一媒体的其他种子仍可被候选选中。
    """
    db.watermark(DownloadFailure)
    chain = object.__new__(DownloadChain)
    chain.download_failure_repository = TransactionalDownloadFailureRepository(SessionFactory)
    cooled = _duplicate_backoff_context()
    cooled.media_info = MediaInfo(title="Series", type=MediaType.MOVIE)
    other = Context(
        torrent_info=TorrentInfo(site=1, site_name="test", title="Series S01 1080p",
                                 enclosure="https://tracker.example/download.php?id=40"),
        media_info=cooled.media_info,
        meta_info=MetaInfo("Series S01"),
    )
    fingerprint = chain._record_duplicate_download_backoff(
        context=cooled, downloader="qb", source="Subscribe|1",
    )
    chain.eventmanager = Mock()
    chain.eventmanager.send_event.return_value = None
    chain.download_single = Mock(return_value="new-hash")
    monkeypatch.setattr(download.TorrentHelper, "sort_torrents", lambda _self, contexts: contexts)

    downloads, _lefts = chain.batch_download(contexts=[cooled, other], source="Subscribe|1")

    assert fingerprint
    assert downloads == [other]
    chain.download_single.assert_called_once()
    assert chain.download_single.call_args.args[0] is other


def test_duplicate_backoff_survives_whole_season_episode_expansion(db):
    """
    整季种子解析后的退避，在下一轮尚未解析文件集数时仍须命中同一资源。
    """
    db.watermark(DownloadFailure)
    chain = object.__new__(DownloadChain)
    chain.download_failure_repository = TransactionalDownloadFailureRepository(SessionFactory)
    submitted = _duplicate_backoff_context()
    submitted.meta_info.set_episodes(begin=1, end=12)
    chain._record_duplicate_download_backoff(context=submitted, source="Subscribe|1")
    next_round = _duplicate_backoff_context()

    active = chain._active_download_failure_fingerprints(contexts=[next_round], source="Subscribe|1")

    assert chain._build_download_failure_fingerprint(next_round) in active


def _subscribe_source(subscription_id: int, name: str = "Series") -> str:
    """
    按订阅链路的格式构造订阅来源，名称字段可以被用户修改。
    """
    return "Subscribe|" + json.dumps({"id": subscription_id, "name": name}, ensure_ascii=False)


def test_duplicate_backoff_only_applies_to_the_same_subscription(db):
    """
    一个订阅对整包登记的重复退避，不能挡住另一个订阅（例如试看后新建的正式订阅）对同一季包的补集；
    同一订阅改名后仍按订阅 ID 命中。
    """
    db.watermark(DownloadFailure)
    chain = object.__new__(DownloadChain)
    chain.download_failure_repository = TransactionalDownloadFailureRepository(SessionFactory)
    chain._record_duplicate_download_backoff(context=_duplicate_backoff_context(), source=_subscribe_source(1))
    candidate = _duplicate_backoff_context()
    fingerprint = chain._build_download_failure_fingerprint(candidate)

    same = chain._active_download_failure_fingerprints(contexts=[candidate], source=_subscribe_source(1, "改名"))
    other = chain._active_download_failure_fingerprints(contexts=[candidate], source=_subscribe_source(2))

    assert fingerprint in same
    assert other == {}


def _legacy_backoff_fingerprint(context: Context) -> str:
    """
    按升级前（d57af7979）的公式计算整包退避指纹：不含订阅范围字段。
    """
    media, meta, torrent = context.media_info, context.meta_info, context.torrent_info
    media_source, media_id = resolve_media_identity(media=media)
    payload = {
        "media_type": media.type.value,
        "media_key": build_media_key(media_source, media_id) or f"{media.title}:{media.year}",
        "season": str(meta.season) if meta.season is not None else "",
        "episodes": None,
        "site": str(torrent.site),
        "resource": DownloadChain._torrent_resource_key(torrent),
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def test_legacy_resource_backoff_without_subscription_scope_is_ignored(db):
    """
    旧版本按"数据库明细已全部记录"写入、未经下载器核验的整包退避，升级后不再挡住补集。
    """
    db.watermark(DownloadFailure)
    chain = object.__new__(DownloadChain)
    chain.download_failure_repository = TransactionalDownloadFailureRepository(SessionFactory)
    context = _duplicate_backoff_context()
    chain.download_failure_repository.record_failure(DownloadFailureWrite(
        fingerprint=_legacy_backoff_fingerprint(context),
        failed_at="2026-11-19 00:00:00", next_retry_at="2099-01-01 00:00:00",
        torrent_id=DownloadChain._torrent_resource_key(context.torrent_info),
        source=_subscribe_source(1), error_message=DOWNLOAD_FAILURE_DUPLICATE_MESSAGE,
    ))

    active = chain._active_download_failure_fingerprints(contexts=[context], source=_subscribe_source(1))

    assert active == {}


def test_cooldown_log_keeps_backoff_reason_neutral(monkeypatch):
    """
    候选跳过日志转述台账成因，不把重复提交退避说成添加下载失败。
    """
    logger = Mock()
    monkeypatch.setattr(failure_owner, "logger", logger)

    DownloadFailureOwner._log_download_failure_cooldown(
        Context(torrent_info=TorrentInfo(title="Series S01")),
        SimpleNamespace(error_message=DOWNLOAD_FAILURE_DUPLICATE_MESSAGE,
                       next_retry_at="2026-10-26 12:00:00"),
    )

    text = logger.info.call_args.args[0]
    assert DOWNLOAD_FAILURE_DUPLICATE_MESSAGE in text
    assert "将于 2026-10-26 12:00:00 后重试" in text
    assert "添加下载失败" not in text

    DownloadFailureOwner._log_download_failure_cooldown(
        Context(torrent_info=TorrentInfo(title="Series S01")),
        SimpleNamespace(error_message=None, next_retry_at=None),
    )

    assert logger.info.call_args.args[0] == "Series S01 暂时跳过该资源（原因：未知原因），本次继续尝试其他资源"


def test_redirected_get_retries_at_destination(boundary):
    """
    重定向目标上的瞬时错误也重试，并保留原始 URL 的成功缓存键。
    """
    helper, port, cache, sleep = boundary
    redirect = _response(302)
    redirect.headers["Location"] = "https://tracker.example/file.torrent"
    port.request.side_effect = [redirect, _response(525), _response()]

    assert helper.download_torrent(URL)[1] == CONTENT

    assert [call.kwargs["url"] for call in port.request.call_args_list] == [URL, redirect.headers["Location"], redirect.headers["Location"]]
    sleep.assert_called_once_with(1)
    cache.set.assert_called_once()


def test_second_retry_can_recover(boundary):
    """
    第二次退避后成功时只缓存最终合法种子。
    """
    helper, port, cache, sleep = boundary
    port.request.side_effect = [None, _response(content=b"d4:info"), _response()]
    assert helper.download_torrent(URL)[1] == CONTENT
    assert port.request.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2]
    cache.set.assert_called_once()


@pytest.mark.parametrize("content", [b"", b"d4:info", b"<html>CF</html>"])
def test_invalid_content_exhaustion_never_caches_response(boundary, content):
    """
    无效内容耗尽重试后进入黑名单，空响应仍按瞬时失败处理。
    """
    helper, port, cache, _ = boundary
    port.request.return_value = _response(content=content)
    assert helper.download_torrent(URL)[1] is None
    assert port.request.call_count == 3
    cache.set.assert_not_called()
    assert helper.add_invalid.call_count == (1 if content else 0)


@pytest.mark.parametrize("content", [CONTENT, b"magnet:?xt=urn:btih:abc"])
def test_valid_response_has_no_retry(boundary, content):
    """
    合法种子和磁力响应只发起一次请求。
    """
    helper, port, _, sleep = boundary
    port.request.return_value = _response(content=content)
    assert helper.download_torrent(URL)[1]
    port.request.assert_called_once()
    sleep.assert_not_called()


def test_valid_cache_bypasses_network(boundary):
    """
    已有合法种子缓存时不发起请求或退避。
    """
    helper, port, cache, sleep = boundary
    cache.get.return_value = CONTENT
    assert helper.download_torrent(URL)[1] == CONTENT
    port.request.assert_not_called()
    sleep.assert_not_called()


@pytest.mark.parametrize("error,ttl", [
    ("下载种子内容为空", 3600),
    ("无法打开链接", 3600),
    ("下载种子出错，状态码：525", 3600),
    ("无法读取种子文件", 86400),
    ("torrent not found", 86400),
])
def test_generic_empty_download_is_transient(error, ttl):
    """
    空内容不证明资源失效；明确文件损坏或删除继续按一天冷却。
    """
    assert DownloadFailureOwner._download_failure_ttl(error) == ttl


@pytest.mark.parametrize("message,ttl", [
    ("相同種子當天最多下載10次", 86400),
    ("相同种子当天最多下载10次", 86400),
    ("当前请求太多，请10秒后重试", 3600),
    ("請求過於頻繁，請2小時後重試", 7200),
    ("Too many requests, retry after 90 minutes", 5400),
])
@pytest.mark.parametrize("status", [200, 403, 429])
@pytest.mark.parametrize("field", ["message", "msg"])
def test_rate_limit_json_preserves_reason_without_retry(boundary, message, ttl, status, field):
    """
    站点明确限流优先于 HTTP 状态，不解析为种子、不重试或污染无效地址缓存。
    """
    helper, port, cache, sleep = boundary
    port.request.return_value = _response(status, json.dumps({"code": "1", field: message}, ensure_ascii=False).encode())
    parser = Mock(wraps=helper.get_fileinfo_from_torrent_content)
    helper.get_fileinfo_from_torrent_content = parser

    result = helper.download_torrent(URL)

    assert result[1] is None
    assert result[4] == f"站点限流：{message}"
    assert DownloadFailureOwner._download_failure_ttl(result[4]) == ttl
    port.request.assert_called_once()
    sleep.assert_not_called()
    parser.assert_not_called()
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()


@pytest.mark.parametrize("content", [
    b'{"message":"torrent not found"}', b'{"message":"SUCCESS"}',
    b'{"message":10}', b'{"message":{"error":"too many requests"}}',
    b'{"message":"too many requests"', b'["too many requests"]', b'{"message":null}',
])
def test_other_json_does_not_become_rate_limit(boundary, content):
    """
    无关错误、非文本字段和截断 JSON 保留原有恢复预算。
    """
    helper, port, _, sleep = boundary
    port.request.side_effect = [_response(content=content), _response()]
    assert helper.download_torrent(URL)[1] == CONTENT
    assert port.request.call_count == 2
    sleep.assert_called_once_with(1)


def test_rate_limit_at_redirect_destination_is_not_retried(boundary):
    """
    重定向落地返回配额错误时停止请求，不能继续消耗下载次数。
    """
    helper, port, _, sleep = boundary
    redirect = _response(302)
    redirect.headers["Location"] = "https://tracker.example/file.torrent"
    message = "相同種子當天最多下載10次"
    port.request.side_effect = [redirect, _response(content=json.dumps({"message": message}).encode())]
    assert helper.download_torrent(URL)[4] == f"站点限流：{message}"
    assert port.request.call_count == 2
    sleep.assert_not_called()


@pytest.mark.parametrize("status", [200, 403, 429])
def test_html_frequency_limit_preserves_exact_cooldown(boundary, status):
    """
    HTML 频控正文优先于状态码，按站点明确秒数冷却且不触发任何重试。
    """
    helper, port, cache, sleep = boundary
    message = "Request frequency limit, please try in 600 seconds."
    port.request.return_value = _response(status, f"<html><h1>403 Forbidden</h1><p>{message}</p></html>".encode())
    parser = Mock(wraps=helper.get_fileinfo_from_torrent_content)
    helper.get_fileinfo_from_torrent_content = parser

    result = helper.download_torrent(URL)

    assert result[4] == f"站点限流：{message}"
    assert DownloadFailureOwner._download_failure_ttl(result[4]) == 600
    port.request.assert_called_once()
    sleep.assert_not_called()
    parser.assert_not_called()
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()


@pytest.mark.parametrize("link_type", ["ordinary", "signed", "indirect"])
@pytest.mark.parametrize("message, ttl, status", [
    ("相同種子當天最多下載10次", 86400, 200),
    ("Request frequency limit, please try in 600 seconds.", 600, 403),
])
def test_daily_quota_reaches_notification_and_persisted_cooldown(boundary, monkeypatch, link_type,
                                                              message, ttl, status):
    """
    真实准备流程保留限流原因到通知和冷却记录，签名与换票也不得刷新重试。
    """
    _, port, cache, sleep = boundary
    content = (f"<html><h1>403 Forbidden</h1><p>{message}</p></html>".encode() if status == 403
               else json.dumps({"code": "1", "message": message}).encode())
    port.request.return_value = _response(status, content)
    chain = object.__new__(DownloadChain)
    chain.post_message = Mock()
    chain.search_site_torrents = Mock()
    chain.download_failure_repository = Mock()
    chain._apply_resource_download_event = Mock(return_value=(None, None))
    chain._record_music_album_track_keys = Mock()
    chain._resolve_media_download_dir = Mock(return_value=("local", Path("/downloads"), None))
    chain._resolve_indirect_download_url = Mock(return_value=URL)
    enclosure = {"ordinary": URL, "signed": URL + "&t=1&sign=old",
                 "indirect": "[encoded]https://api.m-team.cc/api/torrent/genDlToken"}[link_type]
    context = Context(
        torrent_info=TorrentInfo(site=1, site_name="馒头", title="Series S01E39",
                                 enclosure=enclosure),
        media_info=MediaInfo(title="Series", type=MediaType.TV), meta_info=MetaInfo("Series S01E39"),
    )
    media = Mock()
    media.supplement_tmdb_info.return_value = context.media_info
    monkeypatch.setattr(submission, "MediaChain", Mock(return_value=media))

    prepared, error = chain._prepare_download_single(
        context=context, torrent_file=None, torrent_content=None, episodes=None,
        channel=None, source="Subscribe|1", downloader=None, save_path=None,
        userid=None, username=None,
    )

    assert prepared is None
    assert error == f"站点限流：{message}"
    chain.download_failure_repository.record_failure.assert_called_once()
    failure = chain.download_failure_repository.record_failure.call_args.args[0]
    assert failure.error_message == error
    assert (datetime.fromisoformat(failure.next_retry_at)
            - datetime.fromisoformat(failure.failed_at)).total_seconds() == ttl
    chain.post_message.assert_called_once()
    assert error in chain.post_message.call_args.args[0].text
    chain.search_site_torrents.assert_not_called()
    port.request.assert_called_once()
    sleep.assert_not_called()
    cache.set.assert_not_called()


@pytest.mark.parametrize("status", [200, 302, 401, 429])
def test_api_key_direct_download(boundary, cookie_transport, monkeypatch, status):
    """
    在传输边界核验私有取种头、无跳转、禁缓存、失败后不污染黑名单。
    """
    helper, replies, sent = cookie_transport
    _, _, cache, _ = boundary
    site = Mock(domain="digitalcore.club", apikey="sample-key", is_active=True)
    site.model_dump.return_value = {"domain": site.domain, "id": 91}
    query = Mock(get_sync=Mock(return_value=site))
    monkeypatch.setattr(download, "get_configured_site_query_service", lambda: query)
    replies.append((status, CONTENT, "https://other.invalid/", []))
    url = "https://digitalcore.club/api/v1/torrents/download/14"
    result = helper.download_torrent(url, site_id=91, ua="test-agent", cookie="ignored", referer="ignored")
    assert result[1] == (CONTENT if status == 200 else None)
    assert bool(result[4]) == (status != 200)
    query.get_sync.assert_called_once_with(91)
    request, = sent
    assert request.headers["X-API-KEY"] == "sample-key" and request.headers["User-Agent"] == "test-agent"
    assert request.url == url and "Cookie" not in request.headers and "Referer" not in request.headers
    cache.get.assert_not_called()
    cache.set.assert_not_called()
    helper.add_invalid.assert_not_called()


@pytest.mark.parametrize("site_id,domain", [(None, "digitalcore.club"), (91, "other.invalid")])
def test_api_key_requires_matching_site(boundary, monkeypatch, site_id, domain):
    """
    缺少站点 ID 或站点不匹配时不得取种或复用缓存。
    """
    helper, port, cache, _ = boundary
    query = Mock(get_sync=Mock(return_value=Mock(domain=domain, apikey="sample-key")))
    monkeypatch.setattr(download, "get_configured_site_query_service", lambda: query)
    result = helper.download_torrent("https://digitalcore.club/api/v1/torrents/download/14", site_id=site_id)
    assert result[1] is None and result[4]
    port.request.assert_not_called()
    cache.get.assert_not_called()
