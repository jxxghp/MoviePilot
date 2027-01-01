"""
验证 API 的普通用户、管理员及敏感操作权限边界。
"""

import asyncio
import inspect
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import Response

from app.adapters.web.security.access import verify_resource_token, verify_token
from app.api.dependencies import auth
from app.api.deps import (
    get_current_active_manage_user_async,
    get_current_active_superuser,
    get_current_active_superuser_async,
    get_current_active_user,
    get_current_active_user_async,
)
from app.api.endpoints import dashboard as dashboard_endpoint
from app.api.endpoints import download as download_endpoint
from app.api.endpoints import github as github_endpoint
from app.api.endpoints import history as history_endpoint
from app.api.endpoints import login as login_endpoint
from app.api.endpoints import media as media_endpoint
from app.api.endpoints import mediaserver as mediaserver_endpoint
from app.api.endpoints import message as message_endpoint
from app.api.endpoints import plugin as plugin_endpoint
from app.api.endpoints import recommend as recommend_endpoint
from app.api.endpoints import rule as rule_endpoint
from app.api.endpoints import search as search_endpoint
from app.api.endpoints import site as site_endpoint
from app.api.endpoints import storage as storage_endpoint
from app.api.endpoints import subscribe as subscribe_endpoint
from app.api.endpoints import system as system_endpoint
from app.api.endpoints import transfer as transfer_endpoint
from app.api.endpoints import user as user_endpoint
from app.application.security.token import decode_access_token
from app.domain.authorization import authorize_web_operation
from app.schemas.site import Site
from app.schemas.token import TokenPayload
from app.schemas.transfer import ManualTransferItem
from app.schemas.types import SystemConfigKey


def _dependency_of(func, parameter_name: str):
    """
    读取 FastAPI 函数参数上声明的依赖函数。
    """
    return inspect.signature(func).parameters[parameter_name].default.dependency


def _build_request() -> Request:
    """
    构造最小测试请求。
    """
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/login/access-token",
            "headers": [(b"host", b"testserver")],
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 123),
        }
    )


def test_system_sensitive_read_endpoints_require_superuser():
    """
    系统敏感读取接口必须只允许管理员访问。
    """
    assert _dependency_of(system_endpoint.get_env_setting, "_") is get_current_active_superuser_async
    assert _dependency_of(system_endpoint.get_setting, "_") is get_current_active_superuser_async
    assert _dependency_of(system_endpoint.query_settings, "_") is get_current_active_superuser_async
    assert _dependency_of(system_endpoint.update_settings, "_") is get_current_active_superuser_async
    assert _dependency_of(system_endpoint.list_database_backups, "_") is get_current_active_superuser_async
    assert _dependency_of(system_endpoint.create_database_backup, "_") is get_current_active_superuser_async
    assert _dependency_of(system_endpoint.verify_database_backup, "_") is get_current_active_superuser_async
    assert _dependency_of(system_endpoint.delete_database_backup, "_") is get_current_active_superuser_async


def test_github_token_endpoints_require_superuser():
    """
    GitHub Token 状态和写入接口必须只允许管理员调用。
    """
    endpoints = [
        github_endpoint.get_community_profile,
        github_endpoint.get_auth_status,
        github_endpoint.start_auth,
        github_endpoint.poll_auth,
        github_endpoint.save_manual_token,
        github_endpoint.clear_token,
    ]
    for endpoint in endpoints:
        assert _dependency_of(endpoint, "_") is get_current_active_superuser_async


def test_system_public_read_endpoints_require_active_user():
    """
    公开读取接口只要求登录且启用的用户。
    """
    assert _dependency_of(system_endpoint.ping, "_") is get_current_active_user_async
    assert _dependency_of(system_endpoint.get_public_setting, "_") is get_current_active_user_async
    assert _dependency_of(storage_endpoint.storage_options, "_") is get_current_active_user


def test_rule_query_and_mutation_endpoints_keep_separate_permissions():
    """
    规则查询按过滤规则操作权限放行，规则定义修改仍只允许管理员。
    """
    read_endpoints = {
        rule_endpoint.query_builtin_rules: "filter.builtin",
        rule_endpoint.query_custom_rules: "filter.custom",
        rule_endpoint.query_rule_groups: "filter.groups",
    }
    mutation_endpoints = [
        rule_endpoint.add_custom_rule,
        rule_endpoint.reorder_custom_rules,
        rule_endpoint.update_custom_rule,
        rule_endpoint.delete_custom_rule,
        rule_endpoint.add_rule_group,
        rule_endpoint.reorder_rule_groups,
        rule_endpoint.update_rule_group,
        rule_endpoint.delete_rule_group,
    ]

    for endpoint, operation_id in read_endpoints.items():
        dependency = _dependency_of(endpoint, "_")
        assert operation_id in {
            cell.cell_contents for cell in dependency.__closure__ or () if isinstance(cell.cell_contents, str)
        }
    for endpoint in mutation_endpoints:
        assert _dependency_of(endpoint, "_") is get_current_active_superuser_async


def test_manage_accounts_can_read_metadata_and_workflow_rule_groups():
    """
    受托管理入口需要读取媒体元数据目录，工作流需要读取过滤规则组。
    """
    manage_permissions = {"manage": True, "features": {}}
    for operation_id in (
        "media.search",
        "media.sources",
        "media.episode_groups",
        "media.episode_group.seasons",
        "media.seasons",
        "music.album.get",
    ):
        allowed, _ = authorize_web_operation(False, manage_permissions, operation_id)
        assert allowed, operation_id
    assert authorize_web_operation(False, manage_permissions, "filter.groups")[0]
    assert not authorize_web_operation(
        False, {"manage": True, "features": {"manage.workflow": False}}, "filter.groups"
    )[0]


def test_rule_group_mutation_routes_accept_slashes_in_group_names():
    """
    规则组名称允许包含斜杠时，更新和删除路由必须接收完整名称。
    """
    routes = {
        (route.endpoint, frozenset(route.methods)): route.path
        for route in rule_endpoint.router.routes
        if hasattr(route, "endpoint")
    }

    assert routes[(rule_endpoint.update_rule_group, frozenset({"PUT"}))] == "/groups/{name:path}"
    assert routes[(rule_endpoint.delete_rule_group, frozenset({"DELETE"}))] == "/groups/{name:path}"


@pytest.mark.parametrize(("endpoint", "category", "feature"), [
    (dashboard_endpoint.statistic, "library", None),
    (dashboard_endpoint.transfer, "manage", "manage.history"),
    (dashboard_endpoint.downloader, "manage", "manage.downloading"),
])
def test_dashboard_member_permissions(endpoint, category, feature):
    """
    成员统计分别跟随媒体库、整理历史和下载权限，不能跨分类查看。
    """
    check = _dependency_of(endpoint, "_")
    user = SimpleNamespace(is_superuser=False, permissions={"discovery": True})
    with pytest.raises(HTTPException) as denied:
        check(user)
    assert denied.value.status_code == 403
    user.permissions = {category: True}
    assert check(user) is user
    if feature:
        user.permissions["features"] = {feature: False}
        with pytest.raises(HTTPException) as revoked:
            check(user)
        assert revoked.value.status_code == 403


def test_dashboard_endpoints_require_superuser():
    """
    系统遥测、存储与后台服务仍只允许管理员访问。
    """
    assert _dependency_of(dashboard_endpoint.storage, "_") is get_current_active_superuser
    assert _dependency_of(dashboard_endpoint.processes, "_") is get_current_active_superuser
    assert _dependency_of(dashboard_endpoint.system_info, "_") is get_current_active_superuser
    assert _dependency_of(dashboard_endpoint.schedule, "_") is get_current_active_superuser
    assert _dependency_of(dashboard_endpoint.cpu, "_") is get_current_active_superuser
    assert _dependency_of(dashboard_endpoint.memory, "_") is get_current_active_superuser
    assert _dependency_of(dashboard_endpoint.network, "_") is get_current_active_superuser


def test_plugin_dashboard_endpoints_require_superuser():
    """
    插件仪表板接口必须只允许管理员访问。
    """
    assert _dependency_of(plugin_endpoint.plugin_dashboard_meta, "_") is get_current_active_superuser
    assert _dependency_of(plugin_endpoint.plugin_dashboard_by_key, "_") is get_current_active_superuser
    assert _dependency_of(plugin_endpoint.plugin_dashboard, "_") is get_current_active_superuser
    assert _dependency_of(plugin_endpoint.plugin_capabilities, "_") is get_current_active_superuser_async
    assert _dependency_of(plugin_endpoint.plugin_data_summary, "_") is get_current_active_superuser_async
    assert _dependency_of(plugin_endpoint.reload_plugin, "_") is get_current_active_superuser


def test_site_system_operations_require_superuser():
    """
    系统站点认证、CookieCloud 同步和站点重置必须保持超级管理员边界。
    """
    assert _dependency_of(site_endpoint.read_auth_sites, "_") is get_current_active_superuser_async
    assert _dependency_of(site_endpoint.auth_site, "_") is get_current_active_superuser
    assert _dependency_of(site_endpoint.cookie_cloud_sync, "_") is get_current_active_superuser_async
    assert _dependency_of(site_endpoint.reset, "_") is get_current_active_superuser_async


def test_transfer_history_clear_requires_superuser():
    """
    清空全部旧整理历史必须保持超级管理员边界。
    """
    assert _dependency_of(history_endpoint.clear_transfer_history, "_") is get_current_active_superuser
    assert _dependency_of(history_endpoint.empty_transfer_history, "_") is get_current_active_superuser


def test_webpush_send_requires_superuser_and_subscribe_accepts_login_user():
    """
    主动推送到全部浏览器订阅只允许管理员，订阅与读取公钥保持登录用户可用。
    """
    assert _dependency_of(message_endpoint.send_notification, "_") is get_current_active_superuser
    assert _dependency_of(message_endpoint.subscribe, "user") is get_current_active_user
    assert _dependency_of(message_endpoint.unsubscribe, "user") is get_current_active_user
    assert _dependency_of(message_endpoint.get_webpush_public_key, "_") is verify_token


def test_global_mutations_keep_privilege_boundaries():
    """
    全局状态修改不能退化为普通登录或匿名访问。
    """
    assert _dependency_of(subscribe_endpoint.subscribe_share_delete, "_") is get_current_active_manage_user_async
    assert _dependency_of(subscribe_endpoint.followed_subscribers, "_") is get_current_active_manage_user_async
    assert _dependency_of(subscribe_endpoint.follow_subscriber, "_") is get_current_active_manage_user_async
    assert _dependency_of(subscribe_endpoint.unfollow_subscriber, "_") is get_current_active_manage_user_async
    assert _dependency_of(message_endpoint.clear_notification_message, "_") is get_current_active_superuser


def test_subscription_share_endpoints_require_share_feature():
    """
    订阅分享链路按 subscribe.share 操作权限校验，不能只凭登录令牌访问。
    """
    for endpoint, parameter, operation in (
        (subscribe_endpoint.popular_subscribes, "_", "subscription.popular"),
        (subscribe_endpoint.subscribe_shares, "_", "subscription.shares"),
        (subscribe_endpoint.subscribe_share_statistics, "_", "subscription.share.statistics"),
        (subscribe_endpoint.subscribe_share, "current_user", "subscription.share"),
        (subscribe_endpoint.subscribe_fork, "current_user", "subscription.fork"),
    ):
        dependency = _dependency_of(endpoint, parameter)
        captured = set()
        for cell in dependency.__closure__ or ():
            content = cell.cell_contents
            if isinstance(content, str):
                captured.add(content)
            elif isinstance(content, (list, tuple, set)):
                captured.update(item for item in content if isinstance(item, str))
        assert operation in captured, endpoint.__name__


@pytest.mark.parametrize(("feature", "endpoints"), [
    ("manage.filemanager", [
        storage_endpoint.directory_settings, storage_endpoint.list_files,
        storage_endpoint.mkdir, storage_endpoint.delete, storage_endpoint.download, storage_endpoint.image,
        storage_endpoint.rename, media_endpoint.scrape, mediaserver_endpoint.create_file_stream_ticket,
    ]),
    ("manage.site", [
        site_endpoint.read_sites, site_endpoint.read_sites_by_media_type, site_endpoint.read_site,
        site_endpoint.read_site_by_domain, site_endpoint.add_site, site_endpoint.update_site,
        site_endpoint.delete_site, site_endpoint.update_sites_priority,
        site_endpoint.set_cookie_by_body, site_endpoint.refresh_userdata,
        site_endpoint.read_userdata_latest, site_endpoint.read_userdata, site_endpoint.site_resource,
        site_endpoint.test_site, site_endpoint.site_category, site_endpoint.read_statistics,
        site_endpoint.read_statistic_by_domain,
    ]),
    ("manage.downloading", [
        download_endpoint.start, download_endpoint.stop, download_endpoint.update_task,
        download_endpoint.classify_source, download_endpoint.delete, history_endpoint.delete_download_history,
    ]),
    ("manage.history", [
        history_endpoint.transfer_history, history_endpoint.delete_transfer_history,
        history_endpoint.resolve_transfer_cleanup, history_endpoint.discard_corrupt_transfer_history,
        transfer_endpoint.query_queue, transfer_endpoint.query_queue_page,
        transfer_endpoint.clear_queue, transfer_endpoint.remove_queue, transfer_endpoint.recommend_episode_format,
        transfer_endpoint.query_name, transfer_endpoint.preview_name,
    ]),
])
@pytest.mark.asyncio
async def test_manage_routes_check_category_and_feature(feature, endpoints):
    """
    旧账号继承大类，单独关闭本项立即失效，只有功能开关不能替代大类授权。
    """
    for endpoint in endpoints:
        parameter = "current_user" if "current_user" in inspect.signature(endpoint).parameters else "_"
        check = _dependency_of(endpoint, parameter)
        for permissions, expected in [
            ({"manage": True}, True),
            ({"manage": True, "features": {feature: False}}, False),
            ({"manage": False, "features": {feature: True}}, False),
        ]:
            user = SimpleNamespace(is_superuser=False, permissions=permissions)
            try:
                result = await check(user) if inspect.iscoroutinefunction(check) else check(user)
            except HTTPException as error:
                assert not expected and error.status_code == 403, endpoint.__name__
            else:
                assert expected and result is user, endpoint.__name__


@pytest.fixture
def permission_api(monkeypatch):
    """
    挂载真实路由，保留激活、权限与响应序列化，仅替换身份来源和业务端口。
    """
    app = FastAPI()
    for module in (site_endpoint, search_endpoint, history_endpoint, transfer_endpoint, download_endpoint, storage_endpoint):
        app.include_router(module.router, prefix="/" + module.__name__.split(".")[-1])
    user = SimpleNamespace(id=7, name="reader", is_active=True, is_superuser=False, permissions={})
    site = Site(id=1, name="示例", domain="example.test", url="https://example.test/", cookie="fixture-cookie",
                apikey="fixture-key", token="fixture-token", rss="https://example.test/rss?key=private")
    query = SimpleNamespace(
        get=AsyncMock(return_value=site), list_ordered=AsyncMock(return_value=[site]),
        count_ordered=AsyncMock(return_value=1), list_transfer=AsyncMock(return_value={"list": [], "total": 0}),
        update=AsyncMock(return_value=SimpleNamespace(success=True, message="")),
    )
    app.dependency_overrides[auth.get_current_user] = lambda: user
    app.dependency_overrides[auth.get_current_user_async] = lambda: user
    app.dependency_overrides[auth.get_auth_service] = lambda: SimpleNamespace(get_user_by_id=lambda _id: user)
    app.dependency_overrides[site_endpoint.get_site_query_service] = lambda: query
    app.dependency_overrides[site_endpoint.get_site_mutation_command] = lambda: query
    app.dependency_overrides[history_endpoint.get_history_query_service] = lambda: query
    app.dependency_overrides[transfer_endpoint.get_transfer_history_lookup_service] = lambda: query
    monkeypatch.setattr(site_endpoint, "get_configured_system_config", lambda: {})
    indexers = AsyncMock(return_value=[{"id": 1, "media_type": "music"}])
    monkeypatch.setattr(site_endpoint, "SitesHelper", lambda: SimpleNamespace(async_get_indexers=indexers))
    monkeypatch.setattr(transfer_endpoint, "TransferChain", Mock(return_value=SimpleNamespace(get_queue_tasks=Mock(return_value=[]))))
    monkeypatch.setattr(search_endpoint, "SearchChain", Mock(return_value=SimpleNamespace(
        async_search_by_title=AsyncMock(return_value=[]), async_save_search_context=AsyncMock(),
    )))
    monkeypatch.setattr(download_endpoint, "_resolve_add_media", Mock(return_value=(None, None, None)))
    with TestClient(app) as client:
        yield client, user, query


@pytest.mark.parametrize("permissions", [
    {},
    {"manage": True, "features": {"manage.site": False, "manage.history": False,
                                  "manage.filemanager": False, "manage.downloading": True}},
    {"manage": True, "features": {"manage.site": False, "manage.history": False,
                                  "manage.filemanager": False, "manage.downloading": False}},
])
def test_denied_rest_requests_stop_before_business_calls(permission_api, permissions):
    """
    未授权请求应在读取站点和历史、执行搜索、识别媒体或修改状态之前返回 403。
    """
    client, user, query = permission_api
    user.permissions = permissions
    client.app.dependency_overrides[verify_token] = lambda: TokenPayload(sub=user.id)
    client.app.dependency_overrides[verify_resource_token] = lambda: TokenPayload(sub=user.id, purpose="resource")
    for path in ("/site/", "/site/1", "/site/media/music", "/history/transfer", "/transfer/queue",
                 "/transfer/queue/page", "/search/title", "/search/title/stream", "/search/last/context",
                 "/search/subtitle/title", "/search/media/1?media_source=themoviedb"):
        assert client.get(path).status_code == 403, path
    assert client.put("/site/", json={"id": 1, "note": "修改"}).status_code == 403
    assert client.post("/download/add", json={"torrent_in": {"title": "示例"}}).status_code == 403
    assert client.post("/storage/delete", json={"type": "file", "path": "/example"}).status_code == 403
    assert client.post("/transfer/manual", json={"logid": 1}).status_code == 403
    for operation in vars(query).values():
        operation.assert_not_awaited()
    search_endpoint.SearchChain.assert_not_called()
    transfer_endpoint.TransferChain.assert_not_called()
    download_endpoint._resolve_add_media.assert_not_called()


def test_site_permission_and_projection_follow_live_account(permission_api):
    """
    受托管理用户可以更新站点，凭据不随查询或空表单回传，超级管理员仍可读取和清空。
    """
    client, user, query = permission_api
    user.permissions = {"manage": True, "features": {"manage.site": True}}
    secrets = {"cookie", "apikey", "token", "rss"}
    response = client.get("/site/")
    assert response.status_code == 200
    assert response.headers[site_endpoint.COLLECTION_TOTAL_HEADER] == "1"
    assert secrets.isdisjoint(response.json()["data"][0])
    site = client.get("/site/1").json()["data"]
    assert site["id"] == 1 and secrets.isdisjoint(site)
    assert client.put("/site/", json={**site, "note": "新备注", "cookie": "", "token": None}).status_code == 200
    update = query.update.await_args
    assert update.args[0]["note"] == "新备注" and secrets.isdisjoint(update.args[0])
    assert update.kwargs["allow_origin_change"] is False
    user.permissions["features"]["manage.site"] = False
    assert client.get("/site/1").status_code == 403
    user.is_superuser = True
    full = client.get("/site/1").json()["data"]
    assert all(full.get(key) for key in secrets)
    assert client.put("/site/", json={**full, "cookie": None}).status_code == 200
    assert query.update.await_args.args[0]["cookie"] is None
    assert query.update.await_args.kwargs["allow_origin_change"] is True


def test_search_site_choices_do_not_grant_configuration_access(permission_api):
    """
    搜索框只能看到启用选项，列表分页总数使用相同筛选，读取详情与修改仍需站点管理权限。
    """
    client, user, query = permission_api
    user.permissions = {"search": True, "manage": True, "features": {"manage.site": False}}
    for path in ("/site/", "/site/media/music"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.json()["data"] == [{"id": 1, "name": "示例", "is_active": True}]
        assert query.list_ordered.await_args.kwargs["is_active"] is True
        assert query.count_ordered.await_args.kwargs["is_active"] is True
    assert client.get("/site/1").status_code == 403
    assert client.put("/site/", json={"id": 1, "note": "修改"}).status_code == 403
    query.get.assert_not_awaited()
    query.update.assert_not_awaited()


def test_search_and_download_permissions_are_independent(permission_api):
    """
    搜索开关同时控制普通和流式搜索，独立订阅权限可添加下载，不能读取整理历史。
    """
    client, user, query = permission_api
    assert client.get("/search/title").status_code == 401
    client.app.dependency_overrides[verify_token] = lambda: TokenPayload(sub=user.id)
    user.permissions = {"search": True, "features": {"search.resource": False}}
    assert client.get("/search/title").status_code == 403
    payload = {"torrent_in": {"title": "示例"}}
    assert client.post("/download/add", json=payload).status_code == 403
    user.permissions["subscribe"] = True
    assert client.post("/download/add", json=payload).status_code == 200
    assert client.get("/search/title").status_code == 403
    assert client.get("/history/transfer").status_code == 403
    choices = client.get("/site/rss").json()["data"]
    assert choices == [{"id": 1, "name": "示例", "is_active": True}]
    user.permissions = {"search": True}
    assert client.get("/search/title").status_code == 200
    assert search_endpoint.SearchChain.return_value.async_save_search_context.await_args.args[0] == user.id
    assert client.post("/download/add", json=payload).status_code == 200
    assert download_endpoint._resolve_add_media.call_count == 2
    user.permissions = {"manage": True, "features": {"manage.history": True}}
    assert client.get("/history/transfer").status_code == 200
    assert client.get("/transfer/queue").status_code == 200
    query.list_transfer.assert_awaited_once()
    user.is_active = False
    assert client.get("/history/transfer").status_code == 401
    assert client.get("/search/title").status_code == 401


@pytest.mark.parametrize("source", [{"logid": 1}, {"logids": [2]}, {"fileitem": {"path": "/example"}}])
def test_manual_transfer_uses_source_permission(source):
    """
    文件整理和历史重整使用相同路由，按实际请求来源分别校验。
    """
    item = ManualTransferItem(**source)
    check = _dependency_of(transfer_endpoint.manual_transfer, "_")
    features = {"manage.history": "fileitem" not in source, "manage.filemanager": "fileitem" in source}
    user = SimpleNamespace(is_superuser=False, permissions={"manage": True, "features": features})
    assert check(item, current_user=user) is user
    user.permissions["features"] = {key: not value for key, value in features.items()}
    with pytest.raises(HTTPException) as denied:
        check(item, current_user=user)
    assert denied.value.status_code == 403


def test_channel_download_scope_is_independent_of_web_categories():
    """
    渠道下载能力不依赖网页登录开关，也不能借用搜索能力获取下载授权。
    """
    check = _dependency_of(download_endpoint.add, "current_user")
    user = SimpleNamespace(is_superuser=False, authorization_id="member", permissions={"download": True})
    assert check(user) is user
    user.permissions = {"search": True}
    with pytest.raises(HTTPException) as denied:
        check(user)
    assert denied.value.status_code == 403


def test_system_public_setting_allows_only_non_sensitive_keys(monkeypatch):
    """
    公开系统设置接口只能读取明确列入白名单的非敏感配置。
    """
    calls = []

    class FakeSystemConfigOper:
        """
        返回测试配置值的系统配置桩。
        """

        def get(self, key):
            """
            返回测试配置值。
            """
            calls.append(key)
            return [{"path": "/downloads"}]

    monkeypatch.setattr(
        system_endpoint,
        "get_configured_system_config",
        lambda: FakeSystemConfigOper(),
    )

    response = asyncio.run(system_endpoint.get_public_setting(SystemConfigKey.Directories.value))

    assert response.success is True
    assert response.data == {"value": [{"path": "/downloads"}]}
    assert calls == [SystemConfigKey.Directories]

    response = asyncio.run(system_endpoint.get_public_setting("PLUGIN_MARKET"))

    assert response.success is True
    assert response.data == {"value": system_endpoint.get_runtime_settings().get("PLUGIN_MARKET")}
    assert calls == [SystemConfigKey.Directories]

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(system_endpoint.get_public_setting("API_TOKEN"))

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "配置项不存在"


def test_system_public_setting_storages_returns_safe_instance_metadata(monkeypatch):
    """
    公开设置读取存储时只返回实例身份、名称和类型，与选项接口一致，不含连接配置。
    """
    storages = [
        {"type": "local", "name": "本地存储", "config": {}},
        {
            "type": "smb",
            "name": "NAS",
            "config": {"host": "192.168.1.2", "username": "smb-user", "password": "smb-password"},
        },
        {"type": "u115", "config": {"refresh_token": "u115-refresh", "access_token": "u115-access"}},
        {"name": "缺少类型", "config": {"token": "untyped-token"}},
    ]
    fake_config = SimpleNamespace(get=lambda key: storages if key == SystemConfigKey.Storages else None)
    monkeypatch.setattr(system_endpoint, "get_configured_system_config", lambda: fake_config)
    monkeypatch.setattr("app.application.storage.get_configured_system_config", lambda: fake_config)

    response = asyncio.run(system_endpoint.get_public_setting(SystemConfigKey.Storages.value))

    assert response.success is True
    assert response.data == {
        "value": [
            {"id": "local", "name": "本地存储", "type": "local"},
            {"id": storage_endpoint.StorageHelper().get_storage_id("smb"), "name": "NAS", "type": "smb"},
            {"id": storage_endpoint.StorageHelper().get_storage_id("u115"), "name": "u115", "type": "u115"},
        ]
    }
    assert response.data["value"] == [option.model_dump() for option in storage_endpoint.storage_options()]
    serialized = response.model_dump_json()
    for value in ("smb-user", "smb-password", "192.168.1.2", "u115-refresh", "u115-access", "untyped-token"):
        assert value not in serialized


@pytest.mark.parametrize(
    "config_key",
    [
        SystemConfigKey.Directories,
        SystemConfigKey.IndexerSites,
        SystemConfigKey.MusicIndexerSites,
        SystemConfigKey.EpisodeFormatRuleTable,
        SystemConfigKey.DefaultMovieSubscribeConfig,
        SystemConfigKey.DefaultTvSubscribeConfig,
        SystemConfigKey.DefaultMusicSubscribeConfig,
        SystemConfigKey.FollowSubscribers,
    ],
)
def test_system_public_setting_returns_other_keys_as_stored(monkeypatch, config_key):
    """
    存储以外的公开配置仍按原值返回。
    """
    stored = [{"name": "配置项", "config": {"nested": True}}]
    monkeypatch.setattr(
        system_endpoint,
        "get_configured_system_config",
        lambda: SimpleNamespace(get=lambda key: stored if key == config_key else None),
    )

    response = asyncio.run(system_endpoint.get_public_setting(config_key.value))

    assert response.success is True
    assert response.data == {"value": stored}


def test_system_ping_returns_success():
    """
    服务存活检测接口返回标准成功响应。
    """
    response = asyncio.run(system_endpoint.ping())

    assert response.success is True


def test_login_sets_resource_token_cookie(monkeypatch):
    """
    登录成功时应立即写入资源 Cookie，避免插件静态文件抢先加载失败。
    """

    class FakeUserChain:
        """
        返回登录成功用户的用户链桩。
        """

        def user_authenticate(self, username, password, mfa_code=None):
            """
            返回认证成功结果。
            """
            return True, SimpleNamespace(
                id=1,
                name=username,
                is_superuser=False,
                avatar="",
                permissions={"discovery": True, "features": {}},
            )

    form_data = SimpleNamespace(username="user", password="password")
    request = _build_request()
    response = Response()

    monkeypatch.setattr(login_endpoint, "UserChain", FakeUserChain)
    token = login_endpoint.login_access_token(
        request=request,
        response=response,
        form_data=form_data,
    )

    assert token.user_id == 1
    assert token.permissions == {"discovery": True, "features": {}}
    assert "set-cookie" in response.headers

    resource_cookie = response.headers["set-cookie"].split("=", 1)[1].split(";", 1)[0]
    payload = decode_access_token(resource_cookie, "resource")
    assert payload.sub == 1
    assert payload.username == "user"
    assert payload.purpose == "resource"


def test_plugin_static_file_requires_resource_token_by_default(monkeypatch):
    """
    普通插件静态资源必须校验资源令牌。
    """
    calls = []

    class FakePluginManager:
        """
        返回空认证提供方的插件管理器桩。
        """

        def get_plugin_auth_providers(self):
            """
            返回插件认证入口列表。
            """
            return []

    monkeypatch.setattr(plugin_endpoint, "get_plugin_manager", FakePluginManager)
    monkeypatch.setattr(plugin_endpoint, "verify_resource_token", lambda token: calls.append(token))

    plugin_endpoint._verify_plugin_static_file_access(
        plugin_id="DemoPlugin",
        filepath="dist/remoteEntry.js",
        resource_token="resource-token",
    )

    assert calls == ["resource-token"]


def test_plugin_auth_remote_accepts_versioned_entry_url(monkeypatch):
    """
    认证远程入口带缓存版本参数时仍允许匿名读取。
    """
    calls = []

    class FakePluginManager:
        """
        返回带版本参数的认证远程入口桩。
        """

        def get_plugin_auth_providers(self):
            """
            返回认证远程入口列表。
            """
            return [{
                "remote": {
                    "id": "AuthPlugin",
                    "url": "/plugin/file/AuthPlugin/dist/remoteEntry.js?v=1.2.3",
                }
            }]

    monkeypatch.setattr(plugin_endpoint, "get_plugin_manager", lambda: FakePluginManager())
    monkeypatch.setattr(plugin_endpoint, "verify_resource_token", lambda token: calls.append(token))

    plugin_endpoint._verify_plugin_static_file_access(
        plugin_id="AuthPlugin",
        filepath="dist/remoteEntry.js",
        resource_token=None,
    )

    assert calls == []


def test_plugin_auth_remote_files_allow_anonymous_bootstrap(monkeypatch):
    """
    插件登录认证远程组件需要允许登录前匿名加载。
    """
    calls = []

    class FakePluginManager:
        """
        返回认证插件 remote 信息的插件管理器桩。
        """

        def get_plugin_auth_providers(self):
            """
            返回插件认证入口列表。
            """
            return [
                {
                    "remote": {
                        "id": "AuthPlugin",
                        "url": "/plugin/file/AuthPlugin/dist/remoteEntry.js",
                    }
                }
            ]

    monkeypatch.setattr(plugin_endpoint, "get_plugin_manager", FakePluginManager)
    monkeypatch.setattr(plugin_endpoint, "verify_resource_token", lambda token: calls.append(token))

    plugin_endpoint._verify_plugin_static_file_access(
        plugin_id="AuthPlugin",
        filepath="dist/remoteEntry.js",
    )
    plugin_endpoint._verify_plugin_static_file_access(
        plugin_id="AuthPlugin",
        filepath="dist/assets/chunk.js",
    )
    plugin_endpoint._verify_plugin_static_file_access(
        plugin_id="authplugin",
        filepath="dist/assets/chunk.js",
    )

    assert calls == []


def test_upload_avatar_rejects_other_user_for_non_superuser():
    """
    普通用户不能通过 user_id 参数修改其他用户头像。
    """
    current_user = SimpleNamespace(id=1, is_superuser=False)
    upload_file = UploadFile(file=io.BytesIO(b"avatar"), filename="avatar.png")

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            user_endpoint.upload_avatar(
                user_id=2,
                service=SimpleNamespace(),
                file=upload_file,
                current_user=current_user,
            )
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "用户权限不足"


def test_upload_avatar_returns_filename_in_data(monkeypatch):
    """
    头像上传成功时应通过 data 返回文件名，message 只保留消息文本。
    """

    fake_user = SimpleNamespace()
    current_user = SimpleNamespace(id=1, is_superuser=False)
    upload_file = UploadFile(file=io.BytesIO(b"avatar"), filename="avatar.png")

    class FakeService:
        """
        记录头像查询和更新的用户服务桩。
        """

        async def get_by_id(self, user_id: int):
            """
            按 ID 返回测试用户。
            """
            assert user_id == 1
            return fake_user

        async def update(self, user_id: int, values: dict[str, str]):
            """
            记录用户头像更新。
            """
            assert user_id == 1
            fake_user.values = values
            return fake_user

    fake_service = FakeService()
    response = asyncio.run(
        user_endpoint.upload_avatar(
            user_id=1,
            service=fake_service,
            file=upload_file,
            current_user=current_user,
        )
    )

    assert response.success is True
    assert response.data == {"filename": "avatar.png"}
    assert response.message == ""
    assert not hasattr(response, "message_i18n")
    assert fake_user.values == {"avatar": "data:image/ico;base64,YXZhdGFy"}


def test_web_permission_rules_enforce_categories_and_features() -> None:
    """
    网页用户权限规则应严格区分分类、功能开关与超级管理员专属能力。
    """
    from app.domain.authorization import authorize_web_operation, has_web_permission

    assert has_web_permission(False, {"admin": True}, "manage") is False
    assert has_web_permission(True, {}, "manage", "manage.site") is True

    # 仅开通发现但关闭推荐子功能
    discovery_only = {"discovery": True, "features": {"discovery.recommend": False}}
    assert authorize_web_operation(False, discovery_only, "music.explore")[0] is True
    assert authorize_web_operation(False, discovery_only, "recommendation.list")[0] is False
    assert authorize_web_operation(False, discovery_only, "search.torrents")[0] is False
    assert authorize_web_operation(False, discovery_only, "config.system.get")[0] is False

    # 订阅功能级细粒度控制
    tv_only_sub = {"subscribe": True, "features": {"subscribe.movie": False, "subscribe.tv": True}}
    assert authorize_web_operation(False, tv_only_sub, "subscription.add", media_type="电视剧")[0] is True
    assert authorize_web_operation(False, tv_only_sub, "subscription.add", media_type="电影")[0] is False

    # 受托管理权限按子功能开放，同时禁止超级管理员专属操作
    site_manager = {
        "manage": True,
        "features": {"manage.site": True, "manage.filemanager": False},
    }
    assert authorize_web_operation(False, site_manager, "site.update")[0] is True
    assert authorize_web_operation(False, site_manager, "storage.mkdir")[0] is False
    assert authorize_web_operation(False, site_manager, "plugin.install")[0] is False
    assert authorize_web_operation(False, site_manager, "config.system.update")[0] is False
    assert authorize_web_operation(False, site_manager, "site.reset")[0] is False

    # 零权限用户仍可读取基础用户/公开配置，但不能访问发现或业务操作
    assert authorize_web_operation(False, {}, "config.user.get")[0] is True
    assert authorize_web_operation(False, {}, "media.search")[0] is False


@pytest.mark.parametrize("route", recommend_endpoint.router.routes, ids=lambda route: route.path)
def test_recommend_endpoints_use_web_operation_permission(route):
    """
    推荐与探索共用榜单，工作流只读来源目录，统一列表入口仍仅接受推荐权限。
    """
    check = _dependency_of(route.endpoint, "_")
    assert check is not verify_token
    token = TokenPayload(sub=7)
    user = SimpleNamespace(is_active=True, is_superuser=False, permissions={})
    service = SimpleNamespace(get_user_by_id=lambda user_id: user)

    for permissions, allowed in (
        ({"discovery": True, "features": {"discovery.explore": False}}, True),
        ({"discovery": True, "features": {"discovery.recommend": False}}, route.path != "/list"),
        ({"manage": True, "features": {"manage.workflow": True}}, route.path == "/source"),
        ({"search": True}, False),
        ({"discovery": True, "features": {"discovery.recommend": False, "discovery.explore": False}}, False),
        ({"manage": True, "features": {"manage.workflow": False}}, False),
    ):
        user.permissions = permissions
        if allowed:
            assert check(token, service) is token
        else:
            with pytest.raises(HTTPException) as denied:
                check(token, service)
            assert denied.value.status_code == 403

    user.is_superuser = True
    assert check(token, service) is token


def _build_json_request(body: bytes) -> Request:
    """
    构造带 JSON 请求体的最小测试请求。
    """
    delivered = False

    async def receive():
        """
        首次返回请求体，之后模拟连接断开。
        """
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/subscribe/",
            "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 123),
        },
        receive,
    )


def test_is_web_operation_allowed_keeps_channel_and_web_boundaries():
    """
    操作判定区分超管、渠道能力范围与网页实时权限。
    """
    assert auth.is_web_operation_allowed(SimpleNamespace(is_superuser=True), "subscription.list") is True

    channel = SimpleNamespace(is_superuser=False, authorization_id="auth-1", permissions={"subscribe": True})
    assert auth.is_web_operation_allowed(channel, "subscription.list") is True
    assert auth.is_web_operation_allowed(channel, "download.add") is False
    assert auth.is_web_operation_allowed(channel, "media.search") is False
    assert (
        auth.is_web_operation_allowed(
            SimpleNamespace(is_superuser=False, authorization_id="auth-2", permissions=None),
            "subscription.list",
        )
        is False
    )

    web_user = SimpleNamespace(is_superuser=False, permissions={"subscribe": True})
    assert auth.is_web_operation_allowed(web_user, "subscription.list") is True
    assert (
        auth.is_web_operation_allowed(SimpleNamespace(is_superuser=False, permissions={}), "subscription.list")
        is False
    )


def test_require_operation_token_accepts_any_declared_operation():
    """
    同一路由声明多个受控操作时任一满足即可，未声明的操作仍拒绝。
    """
    with pytest.raises(ValueError):
        auth.require_operation_token()

    check = auth.require_operation_token("media.search", "media.person.search")
    web_token = TokenPayload(sub=5)
    user = SimpleNamespace(is_active=True, is_superuser=False, permissions={"search": True})
    assert check(web_token, SimpleNamespace(get_user_by_id=lambda user_id: user)) is web_token
    with pytest.raises(HTTPException) as unauthorized:
        check(web_token, SimpleNamespace(get_user_by_id=lambda user_id: None))
    assert unauthorized.value.status_code == 401
    forbidden_user = SimpleNamespace(is_active=True, is_superuser=False, permissions={})
    with pytest.raises(HTTPException) as forbidden:
        check(web_token, SimpleNamespace(get_user_by_id=lambda user_id: forbidden_user))
    assert forbidden.value.status_code == 403


@pytest.mark.asyncio
async def test_require_web_permission_checks_category_and_feature():
    """
    分类权限守卫放行超管与渠道主体，普通账号按分类与功能开关复核。
    """
    check = auth.require_web_permission("subscribe", "subscribe.calendar")
    channel = SimpleNamespace(authorization_id="auth-1")
    assert await check(channel) is channel
    superuser = SimpleNamespace(is_superuser=True, permissions=None)
    assert await check(superuser) is superuser
    allowed = SimpleNamespace(is_superuser=False, permissions={"subscribe": True})
    assert await check(allowed) is allowed

    for permissions in ({}, {"subscribe": True, "features": {"subscribe.calendar": False}}):
        with pytest.raises(HTTPException) as denied:
            await check(SimpleNamespace(is_superuser=False, permissions=permissions))
        assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_read_request_media_type_returns_none_for_unknown_payloads():
    """
    请求体无法解析、非对象或类型字段非字符串时返回 None。
    """
    assert await auth._read_request_media_type(_build_json_request(b'{"type": "music"}')) == "music"
    assert await auth._read_request_media_type(_build_json_request(b'{"type": 1}')) is None
    assert await auth._read_request_media_type(_build_json_request(b'{"title": "x"}')) is None
    assert await auth._read_request_media_type(_build_json_request(b'["movie"]')) is None
    assert await auth._read_request_media_type(_build_json_request(b"{broken")) is None
    assert await auth._read_request_media_type(_build_json_request(b"\xff\xfe")) is None


@pytest.mark.asyncio
async def test_require_subscribe_operation_uses_request_media_type():
    """
    订阅写入按请求体媒体类型复核功能开关，渠道主体沿用固定能力范围。
    """
    check = auth.require_subscribe_operation("subscription.add")
    user = SimpleNamespace(
        is_superuser=False,
        permissions={"subscribe": True, "features": {"subscribe.movie": False, "subscribe.tv": True}},
    )
    assert await check(_build_json_request(b'{"type": "tv"}'), user) is user
    with pytest.raises(HTTPException) as denied:
        await check(_build_json_request(b'{"type": "movie"}'), user)
    assert denied.value.status_code == 403
    assert "电影订阅" in denied.value.detail

    assert await check(_build_json_request(b"not-json"), user) is user
    with pytest.raises(HTTPException) as forbidden:
        await check(_build_json_request(b'{"type": "movie"}'), SimpleNamespace(is_superuser=False, permissions={}))
    assert forbidden.value.status_code == 403

    superuser = SimpleNamespace(is_superuser=True, permissions=None)
    assert await check(_build_json_request(b'{"type": "movie"}'), superuser) is superuser

    channel = SimpleNamespace(is_superuser=False, authorization_id="auth-1", permissions={"subscribe": True})
    assert await check(_build_json_request(b'{"type": "movie"}'), channel) is channel
    with pytest.raises(HTTPException) as channel_denied:
        await check(
            _build_json_request(b'{"type": "movie"}'),
            SimpleNamespace(is_superuser=False, authorization_id="auth-2", permissions={"subscribe": False}),
        )
    assert channel_denied.value.status_code == 403
