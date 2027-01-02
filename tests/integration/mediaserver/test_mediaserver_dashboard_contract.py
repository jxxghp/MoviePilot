"""
验证媒体服务器仪表盘区分成功空结果与查询失败。
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app.api.endpoints.mediaserver import bind_account, latest, library, playing
from app.chain.mediaserver import MediaServerChain
from app.modules._base.mediaserver import emby_bound_user_id
from app.modules.emby.emby import Emby
from app.modules.jellyfin.jellyfin import Jellyfin
from app.modules.plex.plex import Plex
from app.runtime.extensions.module.contracts import compatible_module_kwargs
from app.schemas.event import AuthCredentials
from app.schemas.mediaserver import (
    MediaServerAccountBindRequest,
    MediaServerField,
    MediaServerPlayItem,
    MediaServerQueryOptions,
)
from app.schemas.system import MediaServerConf


@pytest.mark.parametrize(
    ("endpoint", "chain_method", "kwargs"),
    [
        (latest, "latest", {"server": "home", "count": 20}),
        (playing, "playing", {"server": "home", "count": 12}),
        (library, "librarys", {"server": "home", "hidden": True}),
    ],
)
def test_dashboard_media_endpoints_preserve_successful_empty_results(
    endpoint,
    chain_method,
    kwargs,
):
    """
    媒体服务器成功返回空列表时，Dashboard 接口应保留真实空结果。
    """
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls:
        getattr(chain_cls.return_value, chain_method).return_value = []

        result = endpoint(
            **kwargs,
            userinfo=SimpleNamespace(username="alice"),
        )

    assert result == []


@pytest.mark.parametrize(
    ("endpoint", "chain_method", "kwargs"),
    [
        (latest, "latest", {"server": "home", "count": 20}),
        (playing, "playing", {"server": "home", "count": 12}),
        (library, "librarys", {"server": "home", "hidden": True}),
    ],
)
def test_dashboard_media_endpoints_report_upstream_failures(
    endpoint,
    chain_method,
    kwargs,
):
    """
    媒体服务器请求失败时，Dashboard 接口不得把 None 折叠为空列表。
    """
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls:
        getattr(chain_cls.return_value, chain_method).return_value = None

        with pytest.raises(HTTPException) as exc_info:
            endpoint(
                **kwargs,
                userinfo=SimpleNamespace(username="alice"),
            )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "媒体服务器请求失败"


@pytest.mark.parametrize(
    ("method_name", "run_method"),
    [
        ("latest", "mediaserver_latest"),
        ("playing", "mediaserver_playing"),
        ("librarys", "mediaserver_librarys"),
    ],
)
def test_media_server_chain_preserves_none_from_provider(method_name, run_method):
    """
    媒体服务器处理链应保留提供方失败状态，交由接口层转换为明确错误。
    """
    chain = MediaServerChain.__new__(MediaServerChain)
    chain.run_module = lambda method, **kwargs: None

    result = getattr(chain, method_name)(server="home")

    assert result is None


@pytest.mark.parametrize("page", [None, 1])
def test_latest_preserves_bound_user_counts_and_requests_user_state(page):
    """
    当前账号的绑定令牌和观看状态投影沿分页、非分页请求传递，缺失值不补零。

    :param page: 无分页或第一页查询
    """
    rows = [
        MediaServerPlayItem(id="series", item_type="Series", played=False, unplayed_count=8),
        MediaServerPlayItem(id="unknown", item_type="Series"),
    ]
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls, patch(
        "app.api.endpoints.mediaserver.get_user_mediaserver_credential",
        return_value=SimpleNamespace(token="bound-token", remote_username="remote-alice"),
    ) as credential:
        chain_cls.return_value.latest.return_value = rows
        result = latest(server="home", count=20, page=page, userinfo=SimpleNamespace(username="alice"))

    credential.assert_called_once_with("alice", "home")
    options = chain_cls.return_value.latest.call_args.kwargs
    assert options["user_token"] == "bound-token"
    assert options["query"].includes(MediaServerField.USER_STATE)
    assert options["username"] == "remote-alice"
    assert result[0].unplayed_count == 8
    assert result[1].unplayed_count is None
    assert result[1].played is None


@pytest.mark.parametrize(
    ("endpoint", "chain_method", "kwargs"),
    [
        (playing, "playing", {"server": "home", "count": 12}),
        (library, "librarys", {"server": "home", "hidden": True}),
    ],
)
def test_playing_and_library_use_bound_token_strictly(endpoint, chain_method, kwargs):
    """
    用户已绑定媒体服务器账号时，正在观看和媒体库列表必须使用绑定令牌和远端用户名。
    """
    binding = SimpleNamespace(invalid=False, token="bound-token", remote_username="remote-alice")
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls, patch(
        "app.api.endpoints.mediaserver.get_user_mediaserver_credential",
        return_value=binding,
    ) as lookup:
        getattr(chain_cls.return_value, chain_method).return_value = []
        result = endpoint(**kwargs, userinfo=SimpleNamespace(username="alice"))

    assert result == []
    lookup.assert_called_once_with("alice", "home", include_invalid=True)
    options = getattr(chain_cls.return_value, chain_method).call_args.kwargs
    assert options["username"] == "remote-alice"
    assert options["user_token"] == "bound-token"


@pytest.mark.parametrize(
    ("endpoint", "chain_method", "kwargs"),
    [
        (playing, "playing", {"server": "home", "count": 12}),
        (library, "librarys", {"server": "home", "hidden": True}),
    ],
)
def test_playing_and_library_reject_invalid_binding_without_admin_fallback(endpoint, chain_method, kwargs):
    """
    已绑定凭据失效时，正在观看和媒体库列表直接返回 403，不得回退到配置账号或管理员。
    """
    binding = SimpleNamespace(invalid=True, token="expired-token", remote_username="remote-alice")
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls, patch(
        "app.api.endpoints.mediaserver.get_user_mediaserver_credential",
        return_value=binding,
    ):
        with pytest.raises(HTTPException) as exc_info:
            endpoint(**kwargs, userinfo=SimpleNamespace(username="alice"))

    assert exc_info.value.status_code == 403
    getattr(chain_cls.return_value, chain_method).assert_not_called()


@pytest.mark.parametrize(
    ("endpoint", "chain_method", "kwargs"),
    [
        (playing, "playing", {"server": "home", "count": 12}),
        (library, "librarys", {"server": "home", "hidden": True}),
    ],
)
def test_playing_and_library_fallback_to_username_when_unbound(endpoint, chain_method, kwargs):
    """
    用户未绑定个人账号时，正在观看和媒体库列表沿用 MoviePilot 用户名且不附带空令牌。
    """
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls, patch(
        "app.api.endpoints.mediaserver.get_user_mediaserver_credential",
        return_value=None,
    ):
        getattr(chain_cls.return_value, chain_method).return_value = []
        result = endpoint(**kwargs, userinfo=SimpleNamespace(username="alice"))

    assert result == []
    options = getattr(chain_cls.return_value, chain_method).call_args.kwargs
    assert options["username"] == "alice"
    assert "user_token" not in options


@pytest.mark.parametrize("user_token", [None, "bound-token"])
@pytest.mark.parametrize(
    ("method_name", "operation"),
    [("playing", "mediaserver_playing"), ("librarys", "mediaserver_librarys")],
)
def test_chain_playing_and_librarys_forward_user_token_only_when_present(method_name, operation, user_token):
    """
    处理链仅在显式提供个人令牌时透传 user_token，未绑定时保留旧调用参数。
    """
    chain = MediaServerChain.__new__(MediaServerChain)
    dispatch = Mock(return_value=[])
    chain.run_module = dispatch

    assert getattr(chain, method_name)(server="home", username="alice", user_token=user_token) == []
    assert dispatch.call_args.args == (operation,)
    if user_token:
        assert dispatch.call_args.kwargs["user_token"] == user_token
    else:
        assert "user_token" not in dispatch.call_args.kwargs


def test_playing_and_librarys_optional_user_token_keeps_legacy_providers_compatible():
    """
    未声明 user_token 的旧媒体服务器模块在调度时应自动省略该可选参数。
    """
    def legacy_playing(server, count, username):
        """
        模拟旧版 playing 提供方。
        """
        return server, count, username

    def legacy_librarys(server, username, hidden):
        """
        模拟旧版 librarys 提供方。
        """
        return server, username, hidden

    assert legacy_playing(
        **compatible_module_kwargs(
            "mediaserver_playing",
            legacy_playing,
            {"server": "home", "count": 12, "username": "alice", "user_token": "bound"},
        )
    ) == ("home", 12, "alice")
    assert legacy_librarys(
        **compatible_module_kwargs(
            "mediaserver_librarys",
            legacy_librarys,
            {"server": "home", "username": "alice", "hidden": True, "user_token": "bound"},
        )
    ) == ("home", "alice", True)


def _fake_http_response(payload, status_code: int = 200):
    """
    构造满足 requests 布尔语义与关闭协议的轻量响应替身。
    """
    response = SimpleNamespace(
        status_code=status_code,
        json=Mock(return_value=payload),
        close=Mock(),
    )
    return response if status_code < 400 else type(
        "_ErrorResponse",
        (),
        {
            "status_code": status_code,
            "json": Mock(return_value=payload),
            "close": Mock(),
            "__bool__": lambda _self: False,
        },
    )()


@pytest.mark.parametrize("client_type", ["emby", "jellyfin"])
@pytest.mark.parametrize("identity_status", [200, 401])
def test_emby_family_resume_and_librarys_strictly_use_bound_token(monkeypatch, client_type, identity_status):
    """
    Emby 与 Jellyfin 在提供绑定令牌时严格使用绑定用户与个人令牌；鉴权失败禁止回退管理员。
    """
    module_path = f"app.modules.{client_type}.{client_type}"
    client_cls = Emby if client_type == "emby" else Jellyfin
    client = client_cls.__new__(client_cls)
    client._host = "http://media.test/"
    client._apikey = "admin-key"
    client._playhost = None
    client._sync_libraries = []
    client.user = "admin-id"
    client.serverid = "srv-1"
    client.get_user = Mock(side_effect=AssertionError("绑定模式下禁止回退 get_user"))
    client.get_user_library_folders = Mock(return_value=[])

    calls: list[tuple[str, dict]] = []

    def fake_get_res(url: str, params=None):
        calls.append((url, dict(params or {})))
        if url.endswith("Users/Me"):
            return _fake_http_response({"Id": "bound-uid"}, status_code=identity_status)
        if url.endswith("/Views"):
            return _fake_http_response({"Items": [{"Id": "lib-1", "Name": "私人电影", "CollectionType": "movies"}]})
        if url.endswith("/Items"):
            return _fake_http_response({"TotalRecordCount": 7})
        if url.endswith("/Items/Resume"):
            return _fake_http_response(
                {
                    "Items": [
                        {
                            "Id": "m-1",
                            "Name": "测试电影",
                            "Type": "Movie",
                            "ProductionYear": 2025,
                            "UserData": {"PlayedPercentage": 42.5},
                        }
                    ]
                }
            )
        return _fake_http_response({})

    http = Mock()
    http.get_res.side_effect = fake_get_res
    factory = Mock(return_value=http)
    monkeypatch.setattr(f"{module_path}.RequestUtils", factory)

    query_no_images = MediaServerQueryOptions(fields={MediaServerField.COUNTS})
    libraries = client.get_librarys(username="remote-alice", query=query_no_images, user_token="bound-token")
    resumes = client.get_resume(
        num=5,
        username="remote-alice",
        query=MediaServerQueryOptions(fields={MediaServerField.USER_STATE}),
        user_token="bound-token",
    )

    client.get_user.assert_not_called()
    if identity_status == 200:
        assert libraries is not None and len(libraries) == 1
        assert libraries[0].name == "私人电影"
        assert libraries[0].item_count == 7
        assert resumes is not None and len(resumes) == 1
        assert resumes[0].title == "测试电影"
        assert all(params.get("api_key") == "bound-token" for _, params in calls)
        assert any("Users/bound-uid/Views" in url for url, _ in calls)
        assert any("Users/bound-uid/Items/Resume" in url for url, _ in calls)
        assert any(url.endswith("Users/bound-uid/Items") for url, _ in calls)
    else:
        assert libraries is None
        assert resumes is None
        assert all(url.endswith("Users/Me") for url, _ in calls)


@pytest.mark.parametrize("client_type", ["emby", "jellyfin"])
def test_emby_family_unbound_resume_and_librarys_match_username_then_admin(monkeypatch, client_type):
    """
    未绑定个人令牌时，Emby 与 Jellyfin 保持原有用户名匹配逻辑（匹配不上由 get_user 回退管理员）。
    """
    module_path = f"app.modules.{client_type}.{client_type}"
    client_cls = Emby if client_type == "emby" else Jellyfin
    client = client_cls.__new__(client_cls)
    client._host = "http://media.test/"
    client._apikey = "admin-key"
    client._playhost = None
    client._sync_libraries = []
    client.user = "admin-id"
    client.serverid = "srv-1"
    client.get_user = Mock(return_value="matched-or-admin-id")
    client.get_user_library_folders = Mock(return_value=[])

    calls: list[tuple[str, dict]] = []

    def fake_get_res(url: str, params=None):
        calls.append((url, dict(params or {})))
        if url.endswith("/Views"):
            return _fake_http_response({"Items": [{"Id": "lib-a", "Name": "电影", "CollectionType": "movies"}]})
        if url.endswith("/Items/Resume"):
            return _fake_http_response({"Items": []})
        return _fake_http_response({})

    http = Mock()
    http.get_res.side_effect = fake_get_res
    monkeypatch.setattr(f"{module_path}.RequestUtils", Mock(return_value=http))

    libraries = client.get_librarys(username="alice", query=MediaServerQueryOptions(fields=frozenset()))
    resumes = client.get_resume(num=5, username="alice", query=MediaServerQueryOptions(fields=frozenset()))

    assert libraries is not None and len(libraries) == 1
    assert resumes == []
    assert client.get_user.call_count == 2
    assert all(params.get("api_key") == "admin-key" for _, params in calls)
    assert any("Users/matched-or-admin-id/Views" in url for url, _ in calls)
    assert any("Users/matched-or-admin-id/Items/Resume" in url for url, _ in calls)


def test_plex_bound_librarys_and_resume_use_isolated_client_without_leaking_admin_token():
    """
    Plex 绑定个人令牌查询媒体库和继续观看时，使用独立客户端且不覆盖共享库缓存或泄露管理员令牌。
    """
    client = Plex.__new__(Plex)
    admin_plex = Mock()
    admin_plex.machineIdentifier = "admin-machine"
    client._plex = admin_plex
    client._libraries = ["admin-cached-section"]
    client._host = "https://plex.invalid/"
    client._playhost = None
    client._token = "admin-token"
    client._timeout = 10
    client._sync_libraries = []

    section = SimpleNamespace(key="10", title="私人影库", type="movie", locations=["/movies"], totalSize=3)
    resume_item = SimpleNamespace(
        TYPE="movie",
        key="/library/metadata/99",
        title="星际穿越",
        year=2014,
        viewOffset=60000,
        duration=120000,
        artUrl="https://plex.invalid/art/99?X-Plex-Token=bound-token",
    )
    bound_plex = Mock()
    bound_plex.machineIdentifier = "bound-machine"
    bound_plex.library.sections.return_value = [section]
    bound_plex.library.sectionByID.return_value = section
    bound_plex.fetchItems.side_effect = [
        [SimpleNamespace(type="movie", thumb="/thumb/1")],
        [resume_item],
    ]

    with patch("app.modules.plex.plex.PlexServer", return_value=bound_plex) as server_cls:
        libraries = client.get_librarys(user_token="bound-token")
        resumes = client.get_resume(num=5, user_token="bound-token")

    assert server_cls.call_count == 2
    assert all(call.args == ("https://plex.invalid/", "bound-token") for call in server_cls.call_args_list)
    assert client._plex is admin_plex
    assert client._libraries == ["admin-cached-section"]
    admin_plex.library.sections.assert_not_called()
    admin_plex.fetchItems.assert_not_called()

    assert libraries is not None and len(libraries) == 1
    assert libraries[0].name == "私人影库"
    assert libraries[0].item_count == 3
    assert libraries[0].link is not None and "bound-token" in libraries[0].link
    assert "admin-token" not in libraries[0].link
    assert libraries[0].image_list == ["https://plex.invalid/thumb/1?X-Plex-Token=bound-token"]

    assert resumes is not None and len(resumes) == 1
    assert resumes[0].title == "星际穿越"
    assert resumes[0].link is not None and "bound-token" in resumes[0].link
    assert "admin-token" not in resumes[0].link


def test_plex_bound_failure_never_falls_back_to_admin_and_unbound_falls_back():
    """
    Plex 绑定令牌连接失败时不得回退管理员客户端；未绑定且无同名托管用户时回退默认管理员客户端。
    """
    client = Plex.__new__(Plex)
    admin_plex = Mock()
    admin_plex.machineIdentifier = "admin-machine"
    admin_section = SimpleNamespace(key="1", title="公共电影", type="movie", locations=["/movies"], totalSize=5)
    admin_plex.library.sections.return_value = [admin_section]
    admin_plex.fetchItems.return_value = []
    client._plex = admin_plex
    client._host = "https://plex.invalid/"
    client._playhost = None
    client._token = "admin-token"
    client._timeout = 10
    client._sync_libraries = []
    client._fetch_managed_user_token = Mock(return_value=None)

    with patch("app.modules.plex.plex.PlexServer", side_effect=RuntimeError("401 unauthorized")):
        assert client.get_librarys(user_token="bad-token") is None
        assert client.get_resume(num=5, user_token="bad-token") is None
    admin_plex.library.sections.assert_not_called()
    admin_plex.fetchItems.assert_not_called()

    unbound_libs = client.get_librarys(username="alice", query=MediaServerQueryOptions(fields=frozenset()))
    unbound_resume = client.get_resume(num=5, username="alice", query=MediaServerQueryOptions(fields=frozenset()))
    assert unbound_libs is not None and len(unbound_libs) == 1
    assert unbound_libs[0].name == "公共电影"
    assert unbound_resume == []
    client._fetch_managed_user_token.assert_called()


@pytest.mark.parametrize("server_type", ["emby", "jellyfin"])
def test_bind_account_allows_empty_password_and_persists_remote_user_id(server_type):
    """
    Emby 与 Jellyfin 允许无密码账号绑定，并将认证返回的 remote_user_id 持久化保存。
    """
    conf = MediaServerConf(name="Home", type=server_type, enabled=True, config={})
    auth_result = AuthCredentials(
        grant_type="password",
        username="guest",
        password="",
        token="personal-token",
        remote_user_id="uid-guest-1",
    )
    updated = SimpleNamespace(server="Home", bound=True, remote_username="guest")
    with patch("app.api.endpoints.mediaserver.get_mediaserver_configs", return_value=[conf]), patch(
        "app.api.endpoints.mediaserver.MediaServerChain"
    ) as chain_cls, patch(
        "app.api.endpoints.mediaserver.save_user_mediaserver_credential"
    ) as saver, patch(
        "app.api.endpoints.mediaserver.list_user_mediaserver_bindings",
        return_value=[updated],
    ):
        chain_cls.return_value.authenticate_user.return_value = auth_result
        response = bind_account(
            MediaServerAccountBindRequest(server="Home", username="guest", password=None),
            userinfo=SimpleNamespace(username="local-guest"),
        )

    assert response.success is True
    chain_cls.return_value.authenticate_user.assert_called_once_with(
        server="Home", username="guest", password="",
    )
    saver.assert_called_once_with(
        username="local-guest",
        server="Home",
        token="personal-token",
        remote_username="guest",
        remote_user_id="uid-guest-1",
        source="manual",
    )


def test_bind_account_still_requires_username_and_plex_password():
    """
    未提供用户名一律返回 422；Plex 账号密码模式仍要求填写密码。
    """
    emby_conf = MediaServerConf(name="Emby", type="emby", enabled=True, config={})
    plex_conf = MediaServerConf(name="Plex", type="plex", enabled=True, config={})
    with patch("app.api.endpoints.mediaserver.get_mediaserver_configs", return_value=[emby_conf, plex_conf]):
        with pytest.raises(HTTPException) as missing_user:
            bind_account(
                MediaServerAccountBindRequest(server="Emby", username="  ", password=""),
                userinfo=SimpleNamespace(username="alice"),
            )
        with pytest.raises(HTTPException) as missing_plex_pwd:
            bind_account(
                MediaServerAccountBindRequest(server="Plex", username="alice", password=""),
                userinfo=SimpleNamespace(username="alice"),
            )

    assert missing_user.value.status_code == 422
    assert missing_user.value.detail == "请填写媒体服务器用户名"
    assert missing_plex_pwd.value.status_code == 422
    assert missing_plex_pwd.value.detail == "请填写媒体服务器用户名和密码"


@pytest.mark.parametrize("client_type", ["emby", "jellyfin"])
def test_emby_family_authenticate_with_identity_supports_empty_password(monkeypatch, client_type):
    """
    Emby 与 Jellyfin 支持空密码登录认证，并直接从响应 User.Id 提取远端用户标识。
    """
    module_path = f"app.modules.{client_type}.{client_type}"
    client_cls = Emby if client_type == "emby" else Jellyfin
    client = client_cls.__new__(client_cls)
    client._host = "http://media.test/"
    client._apikey = "admin-key"

    http = Mock()
    http.post_res.return_value = _fake_http_response(
        {"AccessToken": "tok-nopwd", "User": {"Id": "uid-nopwd", "Name": "kid"}}
    )
    monkeypatch.setattr(f"{module_path}.RequestUtils", Mock(return_value=http))

    assert client.authenticate_with_identity("kid", "") == ("tok-nopwd", "uid-nopwd")
    assert client.authenticate("kid", "") == "tok-nopwd"
    sent_body = http.post_res.call_args.kwargs["data"]
    assert '"Username": "kid"' in sent_body
    assert '"Pw": ""' in sent_body


@pytest.mark.parametrize("client_type", ["emby", "jellyfin"])
def test_emby_family_reuses_persisted_remote_user_id_without_users_me_call(monkeypatch, client_type):
    """
    绑定记录已保存 remote_user_id 时，媒体库和继续观看直接复用该 ID，不再调用 Users/Me。
    """
    module_path = f"app.modules.{client_type}.{client_type}"
    client_cls = Emby if client_type == "emby" else Jellyfin
    client = client_cls.__new__(client_cls)
    client._host = "http://media.test/"
    client._apikey = "admin-key"
    client._playhost = None
    client._sync_libraries = []
    client.user = "admin-id"
    client.serverid = "srv-1"
    client.get_user = Mock(side_effect=AssertionError("不能回退 get_user"))
    client.get_user_library_folders = Mock(return_value=[])

    urls: list[str] = []

    def fake_get_res(url: str, params=None):
        _ = params
        urls.append(url)
        if url.endswith("Users/Me"):
            raise AssertionError("已有 remote_user_id 时不应请求 Users/Me")
        if url.endswith("/Views"):
            return _fake_http_response({"Items": [{"Id": "lib-1", "Name": "家庭影库", "CollectionType": "movies"}]})
        if url.endswith("/Items/Resume"):
            return _fake_http_response({"Items": []})
        return _fake_http_response({})

    http = Mock()
    http.get_res.side_effect = fake_get_res
    monkeypatch.setattr(f"{module_path}.RequestUtils", Mock(return_value=http))

    libraries = client.get_librarys(
        username="alice",
        query=MediaServerQueryOptions(fields=frozenset()),
        user_token="bound-token",
        remote_user_id="persisted-uid",
    )
    resumes = client.get_resume(
        num=5,
        username="alice",
        query=MediaServerQueryOptions(fields=frozenset()),
        user_token="bound-token",
        remote_user_id="persisted-uid",
    )

    assert libraries is not None and len(libraries) == 1
    assert resumes == []
    assert any("Users/persisted-uid/Views" in url for url in urls)
    assert any("Users/persisted-uid/Items/Resume" in url for url in urls)


def test_emby_bound_user_id_handles_400_me_and_403_users_via_public_list():
    """
    历史绑定缺少 remote_user_id 时，Users/Me 返回 400 且 Users 返回 403 时回退 Users/Public 精确匹配。
    """
    http = Mock()
    http.get_res.side_effect = [
        _fake_http_response({}, status_code=400),  # Users/Me -> Emby invalid GUID 400
        _fake_http_response({}, status_code=403),  # Users -> 非管理员 403
        _fake_http_response([{"Id": "uid-alice", "Name": "alice"}, {"Id": "uid-bob", "Name": "bob"}]),
    ]

    resolved = emby_bound_user_id(http, "http://emby.test/", "bound-token", username="alice")
    assert resolved == "uid-alice"
    assert http.get_res.call_args_list[0].args == ("http://emby.test/Users/Me",)
    assert http.get_res.call_args_list[1].args == ("http://emby.test/Users",)
    assert http.get_res.call_args_list[2].args == ("http://emby.test/Users/Public",)
    assert all(call.kwargs == {"params": {"api_key": "bound-token"}} for call in http.get_res.call_args_list)

    # 已有 persisted user_id 时直接返回，不发起任何 HTTP 请求
    direct_http = Mock()
    assert emby_bound_user_id(direct_http, "http://emby.test/", "bound-token", user_id="saved-uid") == "saved-uid"
    direct_http.get_res.assert_not_called()


def test_playing_endpoint_excludes_music_items():
    """
    继续观看接口必须统一排除音乐、音频及 Navidrome 播放条目，只保留影视续播记录。
    """
    mixed = [
        MediaServerPlayItem(id="movie-1", item_id="movie-1", title="电影一", type="电影", item_type="Movie"),
        MediaServerPlayItem(id="song-1", item_id="song-1", title="晴天", type="音乐", item_type="Audio"),
        MediaServerPlayItem(id="album-1", item_id="album-1", title="叶惠美", item_type="MusicAlbum"),
        MediaServerPlayItem(id="track-1", item_id="track-1", title="七里香", item_type="song"),
        MediaServerPlayItem(id="navi-1", item_id="navi-1", title="稻香", server_type="navidrome"),
        MediaServerPlayItem(id="ep-1", item_id="ep-1", title="剧集一", type="电视剧", item_type="Episode"),
    ]
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls, patch(
        "app.api.endpoints.mediaserver.get_user_mediaserver_credential",
        return_value=None,
    ):
        chain_cls.return_value.playing.return_value = mixed
        result = playing(
            server="home",
            count=12,
            userinfo=SimpleNamespace(sub=1, username="alice"),
            favorite_service=None,
        )

    assert [item.item_id for item in result] == ["movie-1", "ep-1"]
