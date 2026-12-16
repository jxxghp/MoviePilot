"""
站点连通性的协议路由、认证响应与统计持久化回归测试。
"""

from typing import Optional
from unittest.mock import ANY, MagicMock, Mock

import pytest

import app.modules.indexer as indexer_module
from app.application.site.contract import SiteSnapshot
from app.chain.site import SiteChain
from app.db.models.site import Site
from app.db.models.sitestatistic import SiteStatistic
from app.schemas.site import SiteUserData


def _open_probe_response(**_kwargs):
    """
    拒绝用例未声明的适配器 HTTP 请求。
    """
    raise AssertionError("未配置连接检测响应")


@pytest.fixture(autouse=True)
def adapter_http_boundary(monkeypatch):
    """
    在各适配器 RequestUtils 出口回放响应，保留真实 Module 分发和认证构造。
    """
    class ProbeRequest:
        """
        记录适配器选择的凭据和接口，不使用站点链的旧协议实现。
        """

        def __init__(self, **kwargs):
            """
            保存当前请求构造参数，不建立网络连接。
            """
            self.options = kwargs

        def response_manager(self, *, method, url, **kwargs):
            """
            将认证请求交给用例响应，并确认不会跟随认证接口重定向。
            """
            assert kwargs.pop("allow_redirects") is False
            request = {"method": method, "url": url, "proxies": self.options["proxies"],
                       "timeout": self.options["timeout"]}
            if self.options.get("headers"):
                request["headers"] = self.options["headers"]
            if self.options.get("cookies"):
                request["cookie"] = self.options["cookies"]
            if "json" in kwargs:
                request["json_body"] = kwargs["json"]
            return _open_probe_response(**request)

    for name in ("mtorrent", "hddolby", "rousi", "sunnypt", "yema", "milkie", "tnode"):
        monkeypatch.setattr(f"app.modules.indexer.spider.{name}.RequestUtils", ProbeRequest)


@pytest.mark.parametrize("render", [0, 1])
@pytest.mark.parametrize(
    ("status_code", "payload", "expected"),
    [
        (200, {"code": "0", "data": {"id": "42"}}, (True, "连接成功")),
        (200, {"code": "401", "message": "API Key 无效"}, (False, "API Key 无效")),
        (200, {}, (False, "鉴权已过期或无效")),
        (401, {}, (False, "错误：401 Unauthorized")),
        (None, {}, (False, "无法打开网站！")),
    ],
)
def test_mtorrent_schema_uses_profile_api(
    monkeypatch, render, status_code, payload, expected,
):
    """
    MTorrent 兼容站只请求认证 API，并记录真实结果、关闭响应上下文。
    """
    site = SiteSnapshot(
        id=1,
        name="MTorrent 兼容站",
        domain="colapt.com",
        url="https://www.colapt.com/",
        apikey="test-api-key",
        cookie="unusable-cookie",
        ua="Connectivity-Test",
        proxy=1,
        timeout=25,
        render=render,
    )
    chain = SiteChain()
    repository = Mock()
    repository.get_by_domain.return_value = site
    chain.site_repository = repository
    indexer = Mock(return_value={"schema": "MTorrent", "login_path": "login"})
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(get_indexer=indexer)))
    generic_test = Mock(side_effect=AssertionError("MTorrent 不应检查首页 HTML"))
    monkeypatch.setattr(SiteChain, "_SiteChain__test", generic_test)
    response = None if status_code is None else Mock(status_code=status_code, reason="Unauthorized")
    if response is not None:
        response.json.return_value = payload
    response_context = MagicMock()
    response_context.__enter__.return_value = response
    open_response = Mock(return_value=response_context)
    monkeypatch.setattr(f"{__name__}._open_probe_response", open_response)

    assert chain.test(site.url) == expected

    indexer.assert_called_with("colapt.com")
    open_response.assert_called_once_with(
        method="POST",
        url="https://api.colapt.com/api/member/profile",
        headers={
            "User-Agent": "Connectivity-Test",
            "Accept": "application/json, text/plain, */*",
            "x-api-key": "test-api-key",
        },
        proxies=chain.runtime_config.proxy or {},
        timeout=25,
    )
    response_context.__exit__.assert_called_once_with(None, None, None)
    generic_test.assert_not_called()
    if expected[0]:
        repository.success.assert_called_once_with(domain="colapt.com", seconds=ANY)
        repository.fail.assert_not_called()
    else:
        repository.fail.assert_called_once_with("colapt.com")
        repository.success.assert_not_called()


@pytest.mark.parametrize("domain", ["m-team.cc", "milkie.cc", "sunnypt.top"])
def test_domain_binding_precedes_conflicting_resource_protocol(monkeypatch, domain):
    """
    Module 的域名绑定优先于冲突资源协议，公共站点链不保留域名路由表。
    """
    chain = SiteChain()
    handler = Mock(return_value=(True, "连接成功"))
    parser = indexer_module._DOMAIN_CONNECTION_PARSERS[domain]
    monkeypatch.setattr(indexer_module.SPIDER_PARSER_CLASSES[parser], "test_connection", handler)
    site = SiteSnapshot(id=1, name="专用站点", domain=domain, url=f"https://{domain}/")
    chain.site_repository = Mock()
    chain.site_repository.get_by_domain.return_value = site
    helper = Mock(return_value=Mock(get_indexer=Mock(return_value={"schema": "ConflictingProtocol"})))
    monkeypatch.setattr("app.chain.site.SitesHelper", helper)

    assert chain.test(site.url) == (True, "连接成功")

    handler.assert_called_once_with()
    helper.return_value.get_indexer.assert_called_once_with(domain)


@pytest.mark.parametrize("schema", [None, "NexusPhp"])
@pytest.mark.parametrize("render", [0, 1])
def test_other_schemas_keep_generic_connectivity_path(monkeypatch, schema, render):
    """
    普通站点仍使用 Cookie 或浏览器检测，并保留资源声明的登录页。
    """
    chain = SiteChain()
    site = SiteSnapshot(
        id=1, name="普通站点", domain="generic.test", url="https://generic.test/",
        cookie="test-cookie", apikey="unrelated-key", render=render,
    )
    chain.site_repository = Mock()
    chain.site_repository.get_by_domain.return_value = site
    indexer = Mock(return_value={"schema": schema, "login_path": "login.php"})
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(get_indexer=indexer)))
    generic_test = Mock(return_value=(False, "Cookie已失效！"))
    monkeypatch.setattr(SiteChain, "_SiteChain__test", generic_test)
    api_test = Mock(side_effect=AssertionError("普通站点不应请求 MTorrent API"))
    monkeypatch.setattr(indexer_module.MTorrentSpider, "test_connection", api_test)

    assert chain.test(site.url) == (False, "Cookie已失效！")

    tested_site = generic_test.call_args.args[0]
    assert tested_site.url == "https://generic.test/login.php"
    assert tested_site.cookie == site.cookie
    assert tested_site.render == render
    assert site.url == "https://generic.test/"
    api_test.assert_not_called()


@pytest.mark.parametrize("resource_key", ["schema", "parser"])
@pytest.mark.parametrize("successful", [True, False])
@pytest.mark.parametrize(
    ("protocol", "method", "endpoint", "auth_header", "success_payload", "failure_payload"),
    [
        (
            "MTorrent", "POST", "https://api.protocol.test/api/member/profile", "x-api-key",
            {"code": "0", "data": {"id": "1"}}, {"code": "401", "data": {"id": "1"}},
        ),
        (
            "HDDolby", "GET", "https://api.protocol.test/api/v1/user/data", "x-api-key",
            {"status": 0, "data": [{"id": "1"}]}, {"status": 1},
        ),
        (
            "RousiPro", "GET", "https://protocol.test/api/v1/profile", "Authorization",
            {"code": 0, "data": {"id": "1"}}, {"code": 401},
        ),
        (
            "SunnyPT", "GET", "https://api.protocol.test/api/v1/mp/profile", "X-API-Key",
            {"code": 0, "data": {"download_allowed": True}}, {"code": 401},
        ),
        (
            "Yema", "POST", "https://www.protocol.test/openApi/user/fetchBasicInfo.json", "Authorization",
            {"success": True, "data": {"id": "1"}}, {"success": False, "errorMessage": "AuthKey 无效"},
        ),
        (
            "Milkie", "GET", "https://www.protocol.test/api/v1/torrents?ps=1", "x-milkie-auth",
            {"torrents": []}, {"error": "API Key 无效"},
        ),
    ],
)
def test_api_protocols_use_their_own_authentication(
    monkeypatch, resource_key, successful, protocol, method, endpoint,
    auth_header, success_payload, failure_payload,
):
    """
    所有已适配的 API Key 协议按资源声明选择接口，并验证协议自己的成功判据。
    """
    chain = SiteChain()
    site = SiteSnapshot(
        id=1, name="协议兼容站", domain="protocol.test", url="https://www.protocol.test/",
        apikey="test-key", cookie="unused-cookie", render=1,
    )
    chain.site_repository = Mock()
    chain.site_repository.get_by_domain.return_value = site
    # mTorrent 是搜索适配器的历史大小写，与资料 schema 不同。
    resource_value = "mTorrent" if resource_key == "parser" and protocol == "MTorrent" else protocol
    indexer = Mock(return_value={resource_key: resource_value})
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(get_indexer=indexer)))
    response = Mock(status_code=200)
    response.json.return_value = success_payload if successful else failure_payload
    context = MagicMock()
    context.__enter__.return_value = response
    open_response = Mock(return_value=context)
    monkeypatch.setattr(f"{__name__}._open_probe_response", open_response)
    generic_test = Mock(side_effect=AssertionError("API 协议不应检查首页 HTML"))
    monkeypatch.setattr(SiteChain, "_SiteChain__test", generic_test)

    state, _message = chain.test(site.url)

    assert state is successful
    open_response.assert_called_once()
    request = open_response.call_args.kwargs
    assert request["method"] == method
    assert request["url"] == endpoint
    expected_key = "Bearer test-key" if protocol == "RousiPro" else "test-key"
    assert request["headers"][auth_header] == expected_key
    assert "cookie" not in request
    if protocol == "Yema":
        assert request["json_body"] == {}
    generic_test.assert_not_called()
    context.__exit__.assert_called_once_with(None, None, None)


@pytest.mark.parametrize(
    ("protocol", "status_code", "payload", "expected"),
    [
        ("Milkie", None, None, "无法打开网站！"),
        ("Milkie", 401, None, "API Key 无效或已过期"),
        ("Milkie", 403, None, "API Key 无效或已过期"),
        ("Milkie", 500, None, "错误：500 Server Error"),
        ("RousiPro", None, None, "无法打开网站！"),
        ("RousiPro", 401, None, "个人 API Key 已失效或权限不足"),
        ("RousiPro", 403, None, "个人 API Key 已失效或权限不足"),
        ("RousiPro", 500, None, "错误：500 Server Error"),
        ("RousiPro", 200, ValueError("invalid JSON"), "站点返回了无效的用户数据"),
        ("RousiPro", 200, TypeError("invalid JSON"), "站点返回了无效的用户数据"),
        ("RousiPro", 200, ["invalid profile"], "个人 API Key 已失效或权限不足"),
        ("SunnyPT", None, None, "无法连接 SunnyPT API 服务"),
        ("SunnyPT", 401, None, "错误：401 Server Error"),
        ("SunnyPT", 403, None, "错误：403 Server Error"),
        ("SunnyPT", 500, None, "错误：500 Server Error"),
        ("SunnyPT", 200, ValueError("invalid JSON"), "SunnyPT API 响应不是有效 JSON"),
        ("SunnyPT", 200, TypeError("invalid JSON"), "SunnyPT API 响应不是有效 JSON"),
        ("SunnyPT", 200, ["invalid profile"], "SunnyPT API 响应不是有效 JSON"),
        ("SunnyPT", 200, {"code": 0, "data": {"download_allowed": False}}, "当前账号没有下载权限"),
        ("Yema", None, None, "无法打开网站！"),
        ("Yema", 401, None, "错误：401 Server Error"),
        ("Yema", 403, None, "错误：403 Server Error"),
        ("Yema", 500, None, "错误：500 Server Error"),
    ],
)
def test_api_probe_failures_do_not_fall_back_to_page_or_cookie(
    monkeypatch: pytest.MonkeyPatch, protocol: str, status_code: Optional[int],
    payload: object, expected: str,
) -> None:
    """
    适配器保留连接、认证、解码和下载权限失败，网页成功不能掩盖真实失败。

    Yema 使用已配置 AuthKey 的主站，验证认证失败后不会改用仍然存在的旧 Cookie。

    :param monkeypatch: 隔离站点目录、HTTP 出口和通用网页检测
    :param protocol: 待验证的已注册认证协议
    :param status_code: 回放的 HTTP 状态；None 表示未建立连接
    :param payload: JSON 正文或解码时抛出的异常
    :param expected: 必须保留到连接回执的用户可见失败原因
    """
    domain = "yemapt.org" if protocol == "Yema" else "protocol.test"
    site = SiteSnapshot(
        id=1, name="协议失败测试", domain=domain, url=f"https://www.{domain}/",
        apikey="synthetic-key", cookie="session=still-present", render=1,
    )
    chain = SiteChain()
    chain.site_repository = Mock(get_by_domain=Mock(return_value=site))
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(
        get_indexer=Mock(return_value={"schema": protocol}),
    )))
    response = None if status_code is None else Mock(status_code=status_code, reason="Server Error")
    if response is not None:
        if isinstance(payload, Exception):
            response.json.side_effect = payload
        else:
            response.json.return_value = payload
    context = MagicMock()
    context.__enter__.return_value = response
    open_response = Mock(return_value=context)
    monkeypatch.setattr(f"{__name__}._open_probe_response", open_response)
    generic_test = Mock(return_value=(True, "网页连接成功"))
    monkeypatch.setattr(SiteChain, "_SiteChain__test", generic_test)

    assert chain.test(site.url) == (False, expected)

    open_response.assert_called_once()
    assert "cookie" not in open_response.call_args.kwargs
    if response is not None:
        if status_code == 200:
            response.json.assert_called_once_with()
        else:
            response.json.assert_not_called()
    context.__exit__.assert_called_once_with(None, None, None)
    generic_test.assert_not_called()
    chain.site_repository.fail.assert_called_once_with(domain)
    chain.site_repository.success.assert_not_called()


def test_yema_compatible_site_without_authkey_does_not_use_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    仅声明 Yema 开放协议的兼容站缺少 AuthKey 时，不擅自改用主站旧 Cookie 协议。

    :param monkeypatch: 隔离兼容站资源和禁止发生的 HTTP、网页探测
    """
    site = SiteSnapshot(
        id=1, name="Yema 兼容站", domain="protocol.test", url="https://protocol.test/",
        cookie="session=still-present",
    )
    chain = SiteChain()
    chain.site_repository = Mock(get_by_domain=Mock(return_value=site))
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(
        get_indexer=Mock(return_value={"schema": "Yema"}),
    )))
    open_response = Mock(side_effect=AssertionError("缺少 AuthKey 时不能发送 Cookie"))
    monkeypatch.setattr(f"{__name__}._open_probe_response", open_response)
    generic_test = Mock(return_value=(True, "网页连接成功"))
    monkeypatch.setattr(SiteChain, "_SiteChain__test", generic_test)

    assert chain.test(site.url) == (False, "未配置 AuthKey")

    open_response.assert_not_called()
    generic_test.assert_not_called()
    chain.site_repository.fail.assert_called_once_with("protocol.test")
    chain.site_repository.success.assert_not_called()


@pytest.mark.parametrize(
    ("status_code", "payload", "expected"),
    [(None, None, "无法打开网站！"), (401, None, "错误：401 Unauthorized"),
     (200, {"success": False}, "Cookie已过期"), (200, ["invalid profile"], "Cookie已过期")],
)
def test_yema_legacy_cookie_failure_is_not_generic_success(
    monkeypatch: pytest.MonkeyPatch, status_code: Optional[int], payload: object, expected: str,
) -> None:
    """
    主站旧 Cookie 兼容检测保留连接、HTTP 和会话失效结果，并释放响应。

    :param monkeypatch: 隔离主站资源、HTTP 出口和通用网页检测
    :param status_code: 回放的 HTTP 状态；None 表示未建立连接
    :param payload: 旧用户接口的 JSON 正文
    :param expected: 旧协议应返回的用户可见失败原因
    """
    site = SiteSnapshot(
        id=1, name="YemaPT", domain="yemapt.org", url="https://www.yemapt.org/", cookie="session=expired",
    )
    chain = SiteChain()
    chain.site_repository = Mock(get_by_domain=Mock(return_value=site))
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(get_indexer=Mock(return_value={}))))
    response = None if status_code is None else Mock(
        status_code=status_code, reason="Unauthorized", json=Mock(return_value=payload),
    )
    context = MagicMock()
    context.__enter__.return_value = response
    open_response = Mock(return_value=context)
    monkeypatch.setattr(f"{__name__}._open_probe_response", open_response)
    generic_test = Mock(return_value=(True, "网页连接成功"))
    monkeypatch.setattr(SiteChain, "_SiteChain__test", generic_test)

    assert chain.test(site.url) == (False, expected)

    open_response.assert_called_once()
    request = open_response.call_args.kwargs
    assert request["method"] == "GET"
    assert request["url"] == "https://www.yemapt.org/api/consumer/fetchSelfDetail"
    assert request["cookie"] == site.cookie
    assert "Authorization" not in request["headers"]
    if response is not None and status_code != 200:
        response.json.assert_not_called()
    context.__exit__.assert_called_once_with(None, None, None)
    generic_test.assert_not_called()
    chain.site_repository.fail.assert_called_once_with("yemapt.org")
    chain.site_repository.success.assert_not_called()


@pytest.mark.parametrize(
    ("protocol", "host_key", "expected_url"),
    [
        ("MTorrent", "api_domain", "https://custom-api.test:8443/api/member/profile"),
        ("MTorrent", "api_host", "https://custom-api.test:8443/api/member/profile"),
        ("SunnyPT", "api_url", "https://custom-api.test:8443/api/profile"),
        ("HDDolby", "api_url", "https://custom-api.test:8443/api/user/data"),
    ],
)
def test_api_probe_honors_resource_endpoint(monkeypatch, protocol, host_key, expected_url):
    """
    API 协议探测与搜索使用同一资源 API 地址配置。
    """
    chain = SiteChain()
    site = SiteSnapshot(id=1, name="独立 API", domain="custom.test", url="https://www.custom.test/", apikey="key")
    chain.site_repository = Mock()
    chain.site_repository.get_by_domain.return_value = site
    indexer = Mock(return_value={"schema": protocol, host_key: "https://custom-api.test:8443/api"})
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(get_indexer=indexer)))
    context = MagicMock()
    context.__enter__.return_value = Mock(
        status_code=200, json=Mock(return_value={"code": "0", "status": 0, "data": {"id": "1"}}),
    )
    open_response = Mock(return_value=context)
    monkeypatch.setattr(f"{__name__}._open_probe_response", open_response)

    assert chain.test(site.url) == (True, "连接成功")

    assert open_response.call_args.kwargs["url"] == expected_url


@pytest.mark.parametrize("domain", ["hddolby.com", "uhddolby.com"])
@pytest.mark.parametrize("api_url", ["https://api.hddolby.com/api/v1", "https://api.hddolby.com/api/v1/"])
def test_hddolby_probe_uses_migrated_resource_for_both_domains(monkeypatch, domain, api_url):
    """
    旧域专用路由和新域协议路由均按资源访问旧域 API，并保留认证与连接参数。
    """
    chain = SiteChain()
    site = SiteSnapshot(
        id=1, name="高清杜比", domain=domain, url=f"https://www.{domain}/",
        apikey="test-key", proxy=1, timeout=25,
    )
    chain.site_repository = Mock()
    chain.site_repository.get_by_domain.return_value = site
    indexer = Mock(return_value={"schema": "HDDolby", "api_url": api_url})
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(get_indexer=indexer)))
    context = MagicMock()
    context.__enter__.return_value = Mock(status_code=200, json=Mock(return_value={"status": 0}))
    open_response = Mock(return_value=context)
    monkeypatch.setattr(f"{__name__}._open_probe_response", open_response)

    assert chain.test(site.url) == (True, "连接成功")

    indexer.assert_called_with(domain)
    request = open_response.call_args.kwargs
    assert request["method"] == "GET"
    assert request["url"] == "https://api.hddolby.com/api/v1/user/data"
    assert request["headers"]["x-api-key"] == "test-key"
    assert request["proxies"] == (chain.runtime_config.proxy or {})
    assert request["timeout"] == 25
    context.__exit__.assert_called_once_with(None, None, None)


@pytest.mark.parametrize(
    ("api_url", "host"),
    [
        (None, "api.uhddolby.com"),
        ("https://api.hddolby.com/api/v1", "api.hddolby.com"),
        ("https://user:secret@custom-api.test:8443/api?token=secret", "custom-api.test"),
    ],
)
@pytest.mark.parametrize("status_code", [None, 405])
def test_hddolby_api_failure_identifies_host_without_page_fallback(monkeypatch, api_url, host, status_code):
    """
    接口失败提示真实 API 主机且不泄露凭据，网页可用也不能掩盖 API 搜索不可用。
    """
    chain = SiteChain()
    site = SiteSnapshot(
        id=1, name="高清杜比", domain="uhddolby.com", url="https://www.uhddolby.com/", apikey="test-key",
    )
    chain.site_repository = Mock()
    chain.site_repository.get_by_domain.return_value = site
    indexer = Mock(return_value={"schema": "HDDolby", "api_url": api_url})
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(get_indexer=indexer)))
    context = MagicMock()
    context.__enter__.return_value = None if status_code is None else Mock(status_code=405, reason="Not Allowed")
    monkeypatch.setattr(f"{__name__}._open_probe_response", Mock(return_value=context))
    generic_test = Mock(return_value=(True, "连接成功"))
    monkeypatch.setattr(SiteChain, "_SiteChain__test", generic_test)

    state, message = chain.test(site.url)

    assert state is False
    if status_code is None:
        assert message == f"HDDolby API 主机 {host} 无法连接，请检查 API 地址及网络代理"
    else:
        assert message == f"HDDolby API 主机 {host} 返回 HTTP 405 Not Allowed"
    assert "secret" not in message
    assert "无法打开网站" not in message
    generic_test.assert_not_called()
    chain.site_repository.fail.assert_called_once_with("uhddolby.com")
    context.__exit__.assert_called_once_with(None, None, None)


@pytest.mark.parametrize("apikey", [None, "test-auth-key"])
def test_yema_registered_domain_prefers_authkey_and_preserves_legacy_cookie(monkeypatch, apikey):
    """
    Yema 主站已配置 AuthKey 时使用开放 API，否则兼容历史 Cookie 连接测试。
    """
    chain = SiteChain()
    site = SiteSnapshot(
        id=1, name="YemaPT", domain="yemapt.org", url="https://www.yemapt.org/",
        cookie="session=test", apikey=apikey,
    )
    chain.site_repository = Mock()
    chain.site_repository.get_by_domain.return_value = site
    context = MagicMock()
    context.__enter__.return_value = Mock(
        status_code=200, json=Mock(return_value={"success": True, "data": {"id": "1"}}),
    )
    open_response = Mock(return_value=context)
    monkeypatch.setattr(f"{__name__}._open_probe_response", open_response)

    assert chain.test(site.url) == (True, "连接成功")

    request = open_response.call_args.kwargs
    if apikey:
        assert request["method"] == "POST"
        assert request["url"] == "https://www.yemapt.org/openApi/user/fetchBasicInfo.json"
        assert request["headers"]["Authorization"] == apikey
        assert "cookie" not in request
    else:
        assert request["method"] == "GET"
        assert request["url"] == "https://www.yemapt.org/api/consumer/fetchSelfDetail"
        assert request["cookie"] == "session=test"


@pytest.mark.parametrize("resource_key, resource_value", [("schema", "TNode"), ("parser", "TNodeSpider")])
def test_tnode_probe_uses_cookie_and_csrf_api(monkeypatch, resource_key, resource_value):
    """
    Cookie 认证的 TNode SPA 通过 CSRF 和当前用户 API 验证会话。
    """
    chain = SiteChain()
    site = SiteSnapshot(id=1, name="TNode 兼容站", domain="tnode.test", url="https://tnode.test/", cookie="session=test")
    chain.site_repository = Mock()
    chain.site_repository.get_by_domain.return_value = site
    indexer = Mock(return_value={resource_key: resource_value})
    monkeypatch.setattr("app.chain.site.SitesHelper", Mock(return_value=Mock(get_indexer=indexer)))
    page = MagicMock()
    page.__enter__.return_value = Mock(status_code=200, text='<meta name="x-csrf-token" content="csrf-test">')
    api = MagicMock()
    api.__enter__.return_value = Mock(status_code=200, json=Mock(return_value={"data": {"id": "1"}}))
    open_response = Mock(side_effect=[page, api])
    monkeypatch.setattr(f"{__name__}._open_probe_response", open_response)

    assert chain.test(site.url) == (True, "连接成功")

    request = open_response.call_args.kwargs
    assert request["url"] == "https://tnode.test/api/user/getInfo"
    assert request["headers"]["X-CSRF-TOKEN"] == "csrf-test"
    assert request["cookie"] == "session=test"


def test_site_connectivity_records_result_without_injected_session(db, monkeypatch):
    """
    默认站点端口完成测试后应提交统计，而不是对空会话调用 execute。
    """
    db.watermark(Site, SiteStatistic)
    db.add(Site(
        name="连通性测试站点",
        domain="connectivity.test",
        url="https://connectivity.test/",
        is_active=True,
    ))
    monkeypatch.setattr(
        SiteChain,
        "_SiteChain__test",
        lambda _self, _site: (True, "连接成功"),
    )

    status, message = SiteChain().test("https://connectivity.test/")

    statistic = SiteStatistic.get_by_domain(db.session, "connectivity.test")
    assert (status, message) == (True, "连接成功")
    assert statistic.success == 1
    assert statistic.lst_state == 0


def test_resource_login_path_uses_generic_connectivity_test(db, monkeypatch):
    """
    站点资源声明登录页后，通用检测应访问该页且不修改站点快照。
    """
    db.watermark(Site, SiteStatistic)
    db.add(Site(
        name="资源路径站点",
        domain="resource-path.test",
        url="https://resource-path.test/",
        is_active=True,
    ))
    observed: list[SiteSnapshot] = []

    class _SitesHelper:
        """
        为资源路径测试提供最小站点索引器接口。
        """

        def get_indexer(self, domain: str) -> dict:
            """
            返回测试站点的登录页配置。
            """
            assert domain == "resource-path.test"
            return {"login_path": "index.php"}

    monkeypatch.setattr("app.chain.site.SitesHelper", _SitesHelper)
    monkeypatch.setattr(
        SiteChain,
        "_SiteChain__test",
        lambda _self, site: observed.append(site) or (True, "连接成功"),
    )

    status, message = SiteChain().test("https://resource-path.test/")

    assert (status, message) == (True, "连接成功")
    assert observed[0].url == "https://resource-path.test/index.php"


def test_failed_userdata_is_not_persisted_as_a_successful_refresh(monkeypatch):
    """
    解析器未取得用户身份时不得写入空数据或发送刷新成功事件。
    """
    chain = object.__new__(SiteChain)
    chain.site_repository = Mock()
    chain.eventmanager = Mock()
    failed_data = SiteUserData(
        domain="www.musopia.vip",
        err_msg="未检测到已登陆，请检查cookies是否过期",
    )
    monkeypatch.setattr(
        SiteChain,
        "run_module",
        lambda _self, _method, **_kwargs: failed_data,
    )

    result = chain.refresh_userdata(
        site={"id": 1, "domain": "www.musopia.vip", "name": "音乐乌托邦"}
    )

    assert result is failed_data
    chain.site_repository.update_userdata.assert_not_called()
    chain.eventmanager.send_event.assert_not_called()


def test_cookiecloud_sync_updates_api_key_site_cookie_when_changed_and_skips_verified(monkeypatch):
    """
    SunnyPT 等 API Key 站点连通性测试未校验 Cookie 时，CookieCloud 应在 Cookie 变化时更新、
    相同时跳过、空 Cookie 时不覆盖；实际校验 Cookie 的站点连通通过后保持跳过（issue #7939）。
    """
    from app.application.site.contract import SiteWriteResult
    from app.application.site.protocol import SiteConnectionResult
    from app.chain.site import _normalize_cookie_pairs

    assert _normalize_cookie_pairs("b=2; ; flag; a=1") == (("a", "1"), ("b", "2"), ("flag", ""))
    assert _normalize_cookie_pairs("") == ()

    monkeypatch.setattr(
        "app.chain.site.SitesHelper",
        Mock(return_value=Mock(get_indexer=Mock(return_value={"domain": "https://sunnypt.top/"}))),
    )
    monkeypatch.setattr("app.chain.site.ensure_site_rss", Mock())

    def _make_chain(site: SiteSnapshot, receipt: SiteConnectionResult) -> tuple[SiteChain, Mock]:
        """
        构造走真实 SiteChain.test 与指定适配器回执的同步链桩。
        """
        chain = object.__new__(SiteChain)
        repository = Mock()
        repository.get_by_domain.return_value = site
        repository.update_cookie.return_value = SiteWriteResult(success=True, message="ok")
        chain.site_repository = repository
        chain.run_module = Mock(return_value=receipt)
        return chain, repository

    sunny_site = SiteSnapshot(
        id=1,
        name="Sunny",
        domain="sunnypt.top",
        url="https://sunnypt.top/",
        cookie="token=expired; uid=100",
        apikey="valid-api-key",
        rss="https://sunnypt.top/rss",
        is_active=True,
        public=False,
    )
    api_ok = SiteConnectionResult(supported=True, success=True, message="连接成功", cookie_verified=False)

    # 1) API Key 有效但未校验 Cookie，CookieCloud 带来新 Cookie 时必须写入更新
    chain, repo = _make_chain(sunny_site, api_ok)
    assert chain._sync_cookiecloud_domain(
        domain="sunnypt.top",
        cookie="uid=100;token=fresh",
        indexer={"domain": "https://sunnypt.top/"},
        site_info=sunny_site,
        repository=repo,
        rsshelper=Mock(),
    ) == (1, 0, 0, True)
    repo.update_cookie.assert_called_once_with(domain="sunnypt.top", cookies="uid=100;token=fresh")

    # 2) Cookie 内容等价（仅空白与顺序不同）时跳过写入，避免重复触发站点更新
    chain, repo = _make_chain(sunny_site, api_ok)
    assert chain._sync_cookiecloud_domain(
        domain="sunnypt.top",
        cookie="uid=100;token=expired",
        indexer={"domain": "https://sunnypt.top/"},
        site_info=sunny_site,
        repository=repo,
        rsshelper=Mock(),
    ) == (0, 0, 0, False)
    repo.update_cookie.assert_not_called()

    # 3) CookieCloud 返回空 Cookie 时不得清空已有站点 Cookie
    chain, repo = _make_chain(sunny_site, api_ok)
    assert chain._sync_cookiecloud_domain(
        domain="sunnypt.top",
        cookie="   ",
        indexer={"domain": "https://sunnypt.top/"},
        site_info=sunny_site,
        repository=repo,
        rsshelper=Mock(),
    ) == (0, 0, 0, False)
    repo.update_cookie.assert_not_called()

    # 4) 适配器检测实际校验了 Cookie（如 TNode）且通过时，直接跳过覆盖
    cookie_ok = SiteConnectionResult(supported=True, success=True, message="连接成功", cookie_verified=True)
    chain, repo = _make_chain(sunny_site, cookie_ok)
    assert chain._sync_cookiecloud_domain(
        domain="sunnypt.top",
        cookie="uid=100;token=different",
        indexer={"domain": "https://sunnypt.top/"},
        site_info=sunny_site,
        repository=repo,
        rsshelper=Mock(),
    ) == (0, 0, 0, False)
    repo.update_cookie.assert_not_called()

    # 5) 通用网页检测（supported=False）的非公开站点通过时同样视为已校验 Cookie，保持跳过
    chain, repo = _make_chain(sunny_site, SiteConnectionResult(supported=False))
    monkeypatch.setattr(SiteChain, "_SiteChain__test", lambda _self, _site: (True, "连接成功"))
    assert chain._sync_cookiecloud_domain(
        domain="sunnypt.top",
        cookie="uid=100;token=different",
        indexer={"domain": "https://sunnypt.top/"},
        site_info=sunny_site,
        repository=repo,
        rsshelper=Mock(),
    ) == (0, 0, 0, False)
    repo.update_cookie.assert_not_called()

    # 6) 站点检测失败时仍照常使用 CookieCloud 覆盖
    api_fail = SiteConnectionResult(supported=True, success=False, message="API Key 失效", cookie_verified=False)
    chain, repo = _make_chain(sunny_site, api_fail)
    assert chain._sync_cookiecloud_domain(
        domain="sunnypt.top",
        cookie="uid=100;token=fresh",
        indexer={"domain": "https://sunnypt.top/"},
        site_info=sunny_site,
        repository=repo,
        rsshelper=Mock(),
    ) == (1, 0, 0, True)
    repo.update_cookie.assert_called_once_with(domain="sunnypt.top", cookies="uid=100;token=fresh")
