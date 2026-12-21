"""
辅助认证同名提权回归：外部媒体服务器账号不得继承本地超级管理员身份。
"""

from types import SimpleNamespace
from unittest.mock import Mock

from app.chain.user import UserChain
from app.schemas.event import AuthCredentials


def _chain(user, *, remote_user_id=None, credential=None):
    """
    构造只替换必要协作者的辅助认证链。

    :param user: get_auth_by_name 命中的本地用户认证快照
    :param remote_user_id: 媒体服务器返回的远端用户标识
    :param credential: 已持久化的媒体服务器凭据，用于校验显式绑定
    :return: 可直接调用 auxiliary_authenticate 的用户链
    """
    chain = object.__new__(UserChain)

    repository = Mock()
    repository.get_auth_by_name.return_value = user
    chain.user_repository = repository

    # 跳过模块与事件认证，直接以媒体服务器返回的用户名进入命中分支
    resolved = AuthCredentials(
        grant_type="password",
        username="admin",
        password="secret",
        token="media-token",
        channel="Emby",
        service="客厅 Emby",
        remote_user_id=remote_user_id,
    )
    chain.run_module = Mock(return_value=resolved)
    chain._process_auth_success = Mock(return_value=True)

    return chain, repository, credential


def _superuser():
    """
    返回一个启用的本地超级管理员认证快照替身。
    """
    return SimpleNamespace(
        id=1,
        name="admin",
        is_active=True,
        is_superuser=True,
        is_otp=False,
        otp_secret=None,
    )


def test_auxiliary_auth_rejects_same_name_superuser_without_remote_binding(monkeypatch):
    """
    媒体服务器账号与本地超管同名但缺少显式 remote_user_id 绑定时，不得返回超管身份。
    """
    import app.chain.user as user_chain_mod

    monkeypatch.setattr(
        user_chain_mod,
        "get_user_mediaserver_credential",
        lambda username, server: None,
    )

    chain, repository, _ = _chain(
        _superuser(),
        remote_user_id="media-user-42",
    )

    success, result = chain.auxiliary_authenticate(
        credentials=AuthCredentials(
            grant_type="password",
            username="admin",
            password="secret",
        )
    )

    assert success is False
    assert result == "用户名、密码或验证码错误"
    repository.get_auth_by_name.assert_called_with("admin")


def test_auxiliary_auth_rejects_same_name_superuser_without_remote_user_id(monkeypatch):
    """
    媒体服务器未返回远端用户标识时，即使存在同名本地超管也不得继承其权限。
    """
    import app.chain.user as user_chain_mod

    monkeypatch.setattr(
        user_chain_mod,
        "get_user_mediaserver_credential",
        lambda username, server: None,
    )

    chain, repository, _ = _chain(
        _superuser(),
        remote_user_id=None,
    )

    success, result = chain.auxiliary_authenticate(
        credentials=AuthCredentials(
            grant_type="password",
            username="admin",
            password="secret",
        )
    )

    assert success is False
    assert result == "用户名、密码或验证码错误"


def test_auxiliary_auth_allows_superuser_with_matching_remote_binding(monkeypatch):
    """
    显式 remote_user_id 绑定与媒体服务器返回的远端用户标识一致时，允许正常返回超管。
    """
    import app.chain.user as user_chain_mod

    credential = SimpleNamespace(remote_user_id="media-user-42")
    monkeypatch.setattr(
        user_chain_mod,
        "get_user_mediaserver_credential",
        lambda username, server: credential,
    )

    chain, repository, _ = _chain(
        _superuser(),
        remote_user_id="media-user-42",
    )

    success, result = chain.auxiliary_authenticate(
        credentials=AuthCredentials(
            grant_type="password",
            username="admin",
            password="secret",
        )
    )

    assert success is True
    assert result.name == "admin"
    assert result.is_superuser is True


def test_auxiliary_auth_allows_ordinary_user_without_binding(monkeypatch):
    """
    非超级管理员账号不受限制，仍按用户名正常返回。
    """
    import app.chain.user as user_chain_mod

    monkeypatch.setattr(
        user_chain_mod,
        "get_user_mediaserver_credential",
        lambda username, server: None,
    )

    ordinary = SimpleNamespace(
        id=2,
        name="admin",
        is_active=True,
        is_superuser=False,
        is_otp=False,
        otp_secret=None,
    )
    chain, repository, _ = _chain(
        ordinary,
        remote_user_id="media-user-42",
    )

    success, result = chain.auxiliary_authenticate(
        credentials=AuthCredentials(
            grant_type="password",
            username="admin",
            password="secret",
        )
    )

    assert success is True
    assert result.name == "admin"
    assert result.is_superuser is False
