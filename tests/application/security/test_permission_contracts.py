"""
统一权限契约、渠道 operation 注册表和网页权限投影的离线回归。
"""

from types import SimpleNamespace

import pytest

from app.application.security.permission import (
    IdentityKind,
    PermissionCenter,
    PermissionIdentity,
    PermissionRequest,
    is_system_admin_principal,
    permission_identity_from_user,
)
from app.domain import authorization as auth
from app.domain import operation


def test_identity_guards_and_permission_decision_helpers() -> None:
    """
    身份来源、管理员位和临时主体属性必须保持隔离。
    """
    web_admin = PermissionIdentity(IdentityKind.WEB, "web-admin", system_admin=True)
    internal_admin = PermissionIdentity(IdentityKind.INTERNAL, "internal", system_admin=True)
    channel_admin = PermissionIdentity(
        IdentityKind.CHANNEL,
        "channel-admin",
        system_admin=True,
        channel_admin=True,
        authorization_id="auth-1",
    )
    inactive = PermissionIdentity(IdentityKind.WEB, "inactive", active=False, system_admin=True)
    assert web_admin.system_admin and internal_admin.system_admin
    assert not channel_admin.system_admin and not inactive.system_admin
    assert not web_admin.is_channel and not web_admin.is_temporary
    assert PermissionIdentity(IdentityKind.CHANNEL, "member").is_channel
    assert PermissionIdentity(IdentityKind.CHANNEL_RULE, "rule").is_channel
    assert PermissionIdentity(IdentityKind.OPEN_PUBLIC, "open").is_temporary
    assert PermissionIdentity(IdentityKind.CHANNEL_RULE, "rule").is_temporary


def test_permission_center_handles_public_rule_admin_and_unknown_operations() -> None:
    """
    公共主体、规则主体、系统管理员和未知 operation 走各自的保守分支。
    """
    public = PermissionIdentity(IdentityKind.OPEN_PUBLIC, "open")
    assert PermissionCenter.allows(public, "media.search")
    denied = PermissionCenter.evaluate(public, PermissionRequest("library.exists"))
    assert not denied.allowed and "公共主体" in denied.reason

    rule = PermissionIdentity(
        IdentityKind.CHANNEL_RULE,
        "rule",
        channel_scopes=frozenset({"library"}),
        operation_limits=frozenset({"library.exists"}),
    )
    assert PermissionCenter.allows(rule, "media.search")
    assert PermissionCenter.allows(rule, "library.exists")
    assert not PermissionCenter.allows(
        PermissionIdentity(IdentityKind.CHANNEL_RULE, "rule", channel_scopes=frozenset({"library"})),
        "library.exists",
    )

    admin = PermissionIdentity(IdentityKind.WEB, "admin", system_admin=True)
    assert PermissionCenter.allows(admin, "library.exists")
    unknown = PermissionCenter.evaluate(admin, PermissionRequest("does.not.exist"))
    assert not unknown.allowed and unknown.reason == "未知 operation"

    inactive = PermissionCenter.evaluate(
        PermissionIdentity(IdentityKind.WEB, "inactive", active=False),
        PermissionRequest("media.search"),
    )
    assert not inactive.allowed and inactive.reason == "身份已停用"


def test_permission_center_channel_web_and_agent_boundaries() -> None:
    """
    渠道能力和网页登录权限均按共享 operation 合同判断，Agent 入口单独收敛。
    """
    channel = PermissionIdentity(
        IdentityKind.CHANNEL,
        "member",
        permissions={"search": True},
        channel_scopes=frozenset({"search"}),
    )
    assert PermissionCenter.allows(channel, "search.torrents")
    assert not PermissionCenter.allows(channel, "download.add")
    assert PermissionCenter.agent_chat_allowed(channel) is False
    channel_chat = PermissionIdentity(
        IdentityKind.CHANNEL,
        "member-chat",
        channel_scopes=frozenset({"agent_chat"}),
    )
    assert PermissionCenter.agent_chat_allowed(channel_chat)

    web = PermissionIdentity(
        IdentityKind.WEB,
        "web",
        permissions={"search": True, "agent": True},
    )
    assert PermissionCenter.allows(web, "search.torrents")
    assert PermissionCenter.agent_chat_allowed(web)
    assert not PermissionCenter.agent_chat_allowed(PermissionIdentity(IdentityKind.WEB, "no-agent"))
    with pytest.raises(PermissionError):
        PermissionCenter.require(web, "site.add")


def test_permission_identity_from_user_is_conservative() -> None:
    """
    用户快照只在明确的渠道或公共事实存在时改变身份来源。
    """
    web = SimpleNamespace(id=1, is_active=True, is_superuser=True, permissions={"agent": True})
    assert permission_identity_from_user(web).kind is IdentityKind.WEB
    assert is_system_admin_principal(web)

    channel = SimpleNamespace(
        id=2,
        account_type="channel",
        authorization_id="auth-2",
        channel_admin=True,
        is_active=True,
        is_superuser=True,
        permissions={"search": True, "library": True},
        channel_operation_limits=frozenset({"library.exists"}),
    )
    identity = permission_identity_from_user(channel)
    assert identity.kind is IdentityKind.CHANNEL
    assert not identity.system_admin and identity.channel_admin
    assert identity.channel_scopes == frozenset({"search", "library"})

    public = SimpleNamespace(id="public", account_type="public", public_read_only=True)
    assert permission_identity_from_user(public).kind is IdentityKind.OPEN_PUBLIC


def test_authorization_scope_and_actor_normalization() -> None:
    """
    渠道能力、主体别名和 operation grant 只接受规范值。
    """
    assert auth.granted_channel_scopes({"search": True, "library": True, "unknown": True}) == (
        "search",
        "library",
    )
    assert auth.granted_channel_scopes(None) == ()
    assert auth.normalize_authorization_scopes(("library", "search", "search", "unknown")) == (
        "library",
        "search",
    )
    assert auth.channel_actor_ids(auth.ChannelActor(" alice ", aliases=("alice", "alice "))) == ("alice",)
    with pytest.raises(ValueError):
        auth.channel_actor_ids(auth.ChannelActor("room", kind="group"))
    with pytest.raises(ValueError):
        auth.channel_actor_ids(auth.ChannelActor("", aliases=("",)))
    assert auth.channel_operation_grant("library.exists").scope == "library"
    assert auth.channel_operation_grant("missing") is None
    with pytest.raises(ValueError):
        auth.ChannelOperationGrant(scope="search", public=True)
    with pytest.raises(ValueError):
        auth.ChannelOperationGrant(scope="invalid")
    assert auth.ChannelOperationGrant(public=True).public


def test_operation_path_contracts_reject_traversal_and_wrong_routes() -> None:
    """
    公共、规则和持久渠道路由都拒绝错误方法、跨段参数与路径穿越。
    """
    assert auth.match_operation_path("/api/{source}/person/{person_id}", "/api/tmdb/person/42") == \
        "/api/tmdb/person/{person_id}"
    assert auth.match_operation_path("/api/{source}/person/{person_id}", "/api/evil/person/42") is None
    assert auth.match_operation_path("/api/{source}/person/{person_id}", "/api/tmdb/person/../x") is None
    assert auth.match_operation_path("/api/{source}/person/{person_id}", "/api/tmdb/person/a%5Cb") is None
    assert auth.public_operation_route_template("media.search", "GET", "/api/v1/media/search") == \
        "/api/v1/media/search"
    assert auth.public_operation_route_template("media.search", "POST", "/api/v1/media/search") is None
    assert auth.temporary_operation_route_template(
        "media.search", "GET", "/api/v1/media/search", public=True,
    ) == "/api/v1/media/search"
    assert auth.temporary_operation_route_template(
        "library.exists", "GET", "/api/v1/mediaserver/exists", public=False,
    ) == "/api/v1/mediaserver/exists"
    assert auth.temporary_operation_route_template(
        "library.exists", "POST", "/api/v1/mediaserver/exists", public=False,
    ) is None


def test_web_permission_projection_and_operation_authorization() -> None:
    """
    网页权限的功能开关、订阅媒体类型和拒绝提示保持稳定。
    """
    permissions = {
        "search": True,
        "subscribe": True,
        "features": {
            "search.resource": False,
            "subscribe.movie": True,
            "subscribe.tv": False,
            "ignored": "yes",
        },
    }
    normalized = auth.normalize_web_permissions(permissions)
    assert normalized["search"] and normalized["subscribe"]
    assert normalized["features"] == {
        "search.resource": False,
        "subscribe.movie": True,
        "subscribe.tv": False,
    }
    assert auth.web_permissions_signature(False, permissions, is_active=True) != auth.web_permissions_signature(
        False, permissions, is_active=False,
    )
    assert auth.has_web_permission(True, None, "unknown")
    assert not auth.has_web_permission(False, permissions, "unknown")
    assert not auth.has_web_permission(False, permissions, "search", "search.resource")
    assert auth.has_web_agent_permission({"agent": True})

    allowed, reason = auth.authorize_web_operation(False, permissions, "subscription.add", media_type="movie")
    assert allowed and not reason
    denied, reason = auth.authorize_web_operation(False, permissions, "subscription.add", media_type="tv")
    assert not denied and "电视剧订阅" in reason
    denied, reason = auth.authorize_web_operation(False, {}, "unknown.operation")
    assert not denied and "系统管理员" in reason
    assert auth.authorize_web_operation(True, {}, "unknown.operation") == (True, "")
    assert auth.authorize_web_operation(False, {}, "config.user.get") == (True, "")
    denied, _ = auth.authorize_web_operation(False, {}, "subscription.add", final_media_type=True)
    assert not denied


def test_channel_operation_limits_and_linked_account_scope() -> None:
    """
    渠道成员能力必须叠加 operation 和关联网页账号的媒体类型收窄。
    """
    assert auth.channel_operation_allowed({}, "media.search", None)
    assert auth.channel_operation_allowed({"search": True}, "search.torrents", None)
    assert not auth.channel_operation_allowed({}, "search.torrents", None)
    assert not auth.channel_operation_allowed({"search": True}, "search.torrents", frozenset())
    limits = frozenset({("subscription.add", "movie")})
    assert auth.channel_operation_allowed(
        {"subscribe": True}, "subscription.add", None,
        media_type="movie", operation_media_limits=limits,
    )
    assert not auth.channel_operation_allowed(
        {"subscribe": True}, "subscription.add", None,
        media_type="tv", operation_media_limits=limits,
    )
    assert not auth.channel_operation_allowed(
        {"subscribe": True}, "subscription.add", None,
        final_media_type=True, operation_media_limits=limits,
    )
    assert auth.linked_account_allows_scope({"agent": False}, "agent_chat")
    assert auth.linked_account_allows_scope({"library": True}, "library")
    assert auth.linked_account_allows_scope({"manage": True}, "download")
    assert not auth.linked_account_allows_scope({}, "search")


def test_permission_descriptions_and_operation_registry_contract() -> None:
    """
    权限摘要不把管理员边界注入模型，operation 注册表保持一致。
    """
    assert auth.describe_web_permissions(True, None) == ""
    description = auth.describe_web_permissions(False, {"search": True, "features": {"search.resource": False}})
    assert "普通网页登录用户" in description and "搜索" in description
    assert "宿主机命令" in description

    operation.validate_api_operation_registry()
    ids = operation.list_api_operation_ids()
    assert ids and ids == tuple(operation.API_OPERATION_BY_ID)
    assert operation.resolve_api_operation("library.exists").is_normal_read
    assert operation.resolve_api_operation("media.search").is_normal_read
    assert operation.resolve_api_operation("missing") is None
    route = operation.resolve_api_route("media.search")
    assert route.method == "GET"
    assert operation.resolve_api_route("missing") is None
    assert operation.channel_operation_route_template(
        "media.search", "GET", "/api/v1/media/search",
    ) == "/api/v1/media/search"
    assert operation.channel_operation_route_template("media.search", "POST", "/api/v1/media/search") is None


def test_operation_spec_guards_and_helper_constructors() -> None:
    """
    公共身份、成员能力和写入操作的元数据约束不能被调用方绕过。
    """
    with pytest.raises(ValueError):
        operation.ApiOperationSpec(
            "public.write", operation.ActionEffect.REVERSIBLE_WRITE,
            operation.PrincipalRole.USER, operation.ConfirmationMode.NONE,
            operation.RecoveryMode.NONE, operation.ResultSensitivity.NORMAL,
            identity_scope=operation.ApiIdentityScope.PUBLIC,
        )
    with pytest.raises(ValueError):
        operation.ApiOperationSpec(
            "media.search", operation.ActionEffect.SAFE_READ,
            operation.PrincipalRole.USER, operation.ConfirmationMode.NONE,
            operation.RecoveryMode.NONE, operation.ResultSensitivity.NORMAL,
            channel_capability="download",
        )
    with pytest.raises(ValueError):
        operation.ApiOperationSpec(
            "unknown.channel", operation.ActionEffect.SAFE_READ,
            operation.PrincipalRole.USER, operation.ConfirmationMode.NONE,
            operation.RecoveryMode.NONE, operation.ResultSensitivity.NORMAL,
            channel_capability="search",
        )
    assert operation._public_read("media.search").identity_scope is operation.ApiIdentityScope.PUBLIC
    assert operation._write("site.update").required_role is operation.PrincipalRole.SYSTEM_ADMIN
    assert operation._admin_read(
        "site.userdata", sensitivity=operation.ResultSensitivity.PRIVATE,
    ).result_sensitivity is operation.ResultSensitivity.PRIVATE
    assert operation._user_write("subscription.add").confirmation is operation.ConfirmationMode.REQUIRED
