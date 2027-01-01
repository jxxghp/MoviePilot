"""
验证飞牛混合库的 App 播放链路，使用真实登录令牌校验、代理路由和离线上游。
"""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters import mediastream
from app.adapters.web.security import access
from app.api.dependencies.auth import get_auth_service
from app.api.endpoints import mediaserver
from app.application.playback import PlaybackSessionRegistry
from app.application.security.token import create_access_token, decode_access_token
from app.modules.trimemedia import api as fnapi
from app.modules.trimemedia.module import TrimeMediaModule
from app.modules.trimemedia.trimemedia import TrimeMedia
from app.schemas.mediaserver import MediaServerItem
from app.schemas.system import MediaServerConf
from app.schemas.token import TokenPayload

_PREFIX = "/api/v1/mediaserver"
_QUERY = {"itemid": "movie", "server": "飞牛"}


@pytest.fixture
def playback(monkeypatch: pytest.MonkeyPatch):
    """
    模拟不可本地读取的 NAS。清单、会话登记、GET 和 HEAD 均通过实际 FastAPI 依赖。

    :param monkeypatch: 替换测试账号身份、飞牛控制接口和 HTTP 传输
    :yield: 测试客户端、令牌和请求记录
    """
    api = Mock(host="https://nas.test:5666/v", token="nas-auth-fixture", cookies={"access": "nas-cookie"})
    client = TrimeMedia.__new__(TrimeMedia)
    client._api = api
    client._host = "https://nas.test:5666"
    client._access_code = "fixture"
    client._userinfo = fnapi.User(guid="member", username="member")
    client._username = "member"
    client._password = "fixture"
    conf = MediaServerConf(name="飞牛", type="trimemedia", enabled=True, config={"host": client._host})
    module = SimpleNamespace(get_instance=lambda name: client)
    chain = Mock()
    chain.find_item.return_value = ("飞牛", MediaServerItem(item_id="movie", item_type="Movie", title="电影"))
    chain.item_detail.return_value = None
    chain.prepare_playback_session.side_effect = lambda **kwargs: TrimeMediaModule.mediaserver_playback_session(
        module, **kwargs)
    api.request.side_effect = [
        SimpleNamespace(success=True, data={"files": [{"guid": "x", "can_play": False},
                                                     {"guid": "cut", "can_play": True}]}),
        SimpleNamespace(success=True, data={}),
    ]
    upstream = Mock()
    upstream.get_stream.side_effect = lambda *args, **kwargs: nullcontext(SimpleNamespace(
        status_code=206,
        headers={"Content-Type": "video/x-matroska", "Content-Range": "bytes 0-1023/40147452305",
                 "Content-Length": "1024", "Accept-Ranges": "bytes"},
        iter_content=lambda chunk_size=0: iter([b"x" * 1024]),
    ))
    registry = PlaybackSessionRegistry()
    monkeypatch.setattr(mediastream, "RequestUtils", lambda **_: upstream)
    monkeypatch.setattr(mediaserver, "MediaServerChain", lambda: chain)
    monkeypatch.setattr(mediaserver, "_configured_stream_hosts", lambda *_args, **_kwargs: {"nas.test"})
    monkeypatch.setattr(mediaserver, "get_mediaserver_configs", lambda: [conf])
    monkeypatch.setattr(mediaserver, "get_user_mediaserver_credential", lambda *_, **_kwargs: None)
    monkeypatch.setattr(mediaserver, "get_playback_session_registry", lambda: registry)
    monkeypatch.setattr(mediaserver, "is_danmaku_enabled", lambda: False)
    validator = Mock()
    monkeypatch.setattr(access, "_token_identity_validator", validator)
    monkeypatch.setattr(access, "_token_decoder", decode_access_token)
    app = FastAPI()
    app.include_router(mediaserver.router, prefix=_PREFIX)
    member = SimpleNamespace(is_superuser=False, permissions={"library": True}, is_active=True)
    app.dependency_overrides[get_auth_service] = lambda: SimpleNamespace(get_user_by_id=lambda _: member)
    app.dependency_overrides[mediaserver.require_library] = lambda: TokenPayload(sub=1, username="viewer")
    with TestClient(app) as http:
        yield SimpleNamespace(http=http, api=api, chain=chain, validator=validator, upstream=upstream,
                              auth={"Authorization": "Bearer " + create_access_token(1, "viewer")}, conf=conf)


def test_manifest_range_and_cookie(playback):
    """
    同一播放只登记一次，应用登录令牌不发往 NAS，NAS 会话凭据不进入清单。

    :param playback: 离线飞牛会话
    """
    response = playback.http.get(_PREFIX + "/stream-info", params=_QUERY)
    assert response.status_code == 200
    assert all(value not in response.text for value in ("nas.test", "nas-auth-fixture", "nas-cookie"))
    manifest = response.json()["data"]
    assert manifest["play_session_id"] and manifest["media_source_id"] == "cut"
    assert manifest["progress_sync_mode"] == "none"
    url = manifest["content_url"]
    headers = {**playback.auth, "Range": "bytes=0-1023"}
    media = playback.http.get(url, headers=headers)
    assert media.status_code == 206 and media.content == b"x" * 1024
    assert media.headers["Content-Range"] == "bytes 0-1023/40147452305"
    playback.http.cookies.set(access.resource_token_cookie.model.name, create_access_token(1, "viewer", purpose="resource"))
    probe = playback.http.head(url, headers={"Range": "bytes=0-1023"})
    assert probe.status_code == 206 and not probe.content
    assert playback.api.request.call_count == 2
    assert playback.upstream.get_stream.call_count == 2
    for call in playback.upstream.get_stream.call_args_list:
        assert call.args[0] == "https://nas.test:5666/v/api/v1/media/range/cut"
        sent = call.kwargs["headers"]
        assert sent["Authorization"] == "nas-auth-fixture" and sent["Cookie"] == "access=nas-cookie"
        assert sent["Range"] == "bytes=0-1023"
    playback.chain.get_stream_url.assert_not_called()


def test_wrong_principal_or_source_rejected(playback):
    """
    播放会话不能跨用户、跨版本或带着旧凭据访问已更换的 NAS。

    :param playback: 离线飞牛会话
    """
    url = playback.http.get(_PREFIX + "/stream-info", params=_QUERY).json()["data"]["content_url"]
    other = {"Authorization": "Bearer " + create_access_token(2, "other")}
    assert playback.http.get(url, headers=other).status_code == 403
    assert playback.http.get(url + "&media_source_id=x", headers=playback.auth).status_code == 404
    playback.conf.config["host"] = "https://nas.test:8443"
    assert playback.http.get(url, headers=playback.auth).status_code == 502
    playback.upstream.get_stream.assert_not_called()


def test_failed_playback_registration_no_phantom_manifest(playback):
    """
    飞牛拒绝登记时不能返回实际上没有凭据可用的代理清单。

    :param playback: 离线飞牛会话
    """
    playback.api.request.side_effect = [
        SimpleNamespace(success=True, data={"files": [{"guid": "cut", "can_play": True}]}),
        SimpleNamespace(success=False, data={}),
    ]
    response = playback.http.get(_PREFIX + "/stream-info", params=_QUERY)
    assert response.status_code == 502
    assert "nas-auth-fixture" not in response.text


def test_stream_authentication_is_scoped_and_fail_closed(playback):
    """
    流路由只放行资源 Cookie 或普通登录 JWT，不放行固定接口凭据、渠道身份和失效令牌。

    :param playback: 离线飞牛会话
    """
    http = playback.http
    url = http.get(_PREFIX + "/stream-info", params=_QUERY).json()["data"]["content_url"]
    assert http.get(url).status_code == 401
    assert http.get(url + "&token=invalid", headers={"X-API-KEY": "invalid"}).status_code == 401
    assert http.get(_PREFIX + "/chapter-image", params={**_QUERY, "index": 0}, headers=playback.auth).status_code == 401
    cookie = create_access_token(1, "viewer", purpose="resource")
    http.cookies.set(access.resource_token_cookie.model.name, cookie)
    for header in ("Bearer invalid", "Bearer " + cookie, "Bearer", "Basic invalid"):
        assert http.get(url, headers={"Authorization": header}).status_code == 401
    agent = create_access_token(1, "viewer", agent_channel="chat", agent_channel_user="user")
    assert http.get(url, headers={"Authorization": "Bearer " + agent}).status_code == 403
    playback.validator.side_effect = PermissionError("inactive")
    assert http.get(url, headers=playback.auth).status_code == 401
    playback.upstream.get_stream.assert_not_called()

def test_mismatched_heartbeat_cannot_rebind_range(playback):
    """
    版本不一致或上一集的迟到进度不能挤掉原来的文件授权。

    :param playback: 已登录飞牛代理
    """
    manifest = playback.http.get(_PREFIX + "/stream-info", params=_QUERY).json()["data"]
    event = dict(item_id="movie", server="飞牛", play_session_id=manifest["play_session_id"],
                 media_source_id="x", state="playing", seq=1)
    for item in ("movie", "previous"):
        response = playback.http.post(_PREFIX + "/progress", json=dict(event, item_id=item))
        assert response.status_code == 200 and response.json()["data"]["reported"]
    auth = {**playback.auth, "Range": "bytes=0-1023"}
    url = manifest["content_url"]
    assert playback.http.get(url + "&media_source_id=cut", headers=auth).status_code == 206
    assert playback.http.get(url + "&media_source_id=x", headers=auth).status_code == 404
    assert playback.upstream.get_stream.call_count == 1
