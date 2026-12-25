"""
验证 Jellyfin 与 Plex 的用户查询回退顺序：绑定令牌 > 登录用户名 > 媒体服务器指定用户名 > 管理员。
"""

from unittest.mock import Mock, patch

from app.modules.jellyfin.jellyfin import Jellyfin
from app.modules.plex.plex import Plex


def _resolve_jellyfin_user(users: list[dict], requested_username: str, configured_username: str):
    client = Jellyfin.__new__(Jellyfin)
    client._host = "http://jellyfin.local/"
    client._apikey = "test-api-key"
    client._username = configured_username

    response = Mock()
    response.json.return_value = users
    fake_request = Mock()
    fake_request.get_res.return_value = response
    with patch.object(client, "_request", return_value=fake_request):
        return client.get_user(requested_username)


def test_jellyfin_get_user_prefers_requested_then_configured_then_admin():
    users = [
        {"Id": "req-id", "Name": "mp-user", "Policy": {}},
        {"Id": "cfg-id", "Name": "configured-user", "Policy": {}},
        {"Id": "admin-id", "Name": "admin", "Policy": {"IsAdministrator": True, "EnableAllFolders": True}},
    ]
    assert _resolve_jellyfin_user(users, "mp-user", "configured-user") == "req-id"
    assert _resolve_jellyfin_user(users, "missing-user", "configured-user") == "cfg-id"
    assert _resolve_jellyfin_user(users, "missing-user", "missing-cfg") == "admin-id"


def test_plex_resolve_query_client_prefers_bound_then_requested_then_configured_then_admin():
    client = Plex.__new__(Plex)
    client._host = "http://plex.local/"
    client._token = "admin-token"
    client._username = "configured-user"
    client._plex = object()

    bound_sdk = object()
    requested_sdk = object()
    configured_sdk = object()

    def fake_browse_client(token: str):
        return {
            "bound-token": bound_sdk,
            "requested-token": requested_sdk,
            "configured-token": configured_sdk,
        }.get(token)

    def fake_resolve_token(username: str):
        mapping = {
            "mp-user": ("requested-token", False),
            "configured-user": ("configured-token", False),
        }
        return mapping.get(username, ("admin-token", False))

    client._browse_client = fake_browse_client
    client._resolve_user_token = fake_resolve_token

    # Tier 1: 绑定令牌优先
    assert client._resolve_query_client(username="mp-user", user_token="bound-token") == (
        bound_sdk,
        "bound-token",
    )
    # Tier 2: 登录用户名匹配
    assert client._resolve_query_client(username="mp-user") == (
        requested_sdk,
        "requested-token",
    )
    # Tier 3: 媒体服务器配置用户名
    assert client._resolve_query_client(username="missing-user") == (
        configured_sdk,
        "configured-token",
    )
    # Tier 4: 回退管理员实例
    client._username = "missing-configured-user"
    assert client._resolve_query_client(username="missing-user") == (
        client._plex,
        "admin-token",
    )
