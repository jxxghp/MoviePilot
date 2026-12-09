"""
音乐业务及独立站点访问开关对站点刷新和网络 SDK 的访问约束。
"""

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.site.access import site_access_allowed, site_resource_access_allowed, site_url_access_allowed
from app.chain.site import SiteChain
from app.chain.torrents import TorrentsChain
from app.domain.site import is_music_only_site
from app.runtime.config import settings
from app.runtime.features import media_enabled


@pytest.fixture
def site_catalog(monkeypatch):
    """
    提供纯音乐及混合站点的本地索引，避免读取运行环境的站点资源。

    :return: 可断言读取情况的站点资源替身
    """
    sites = importlib.import_module("app.application.site.sites")
    helper = Mock()
    helper.get_indexsites.return_value = {"music.example": {"name": "音乐站"}, "mixed.example": {}}
    helper.get_indexer.side_effect = lambda domain: (
        {"media_type": "music"} if domain == "music.example" else {"category": {"movie": [1], "music": [2]}}
    )
    monkeypatch.setattr(sites, "SitesHelper", lambda: helper)
    monkeypatch.setattr("app.chain.torrents.SitesHelper", lambda: helper)
    return helper


@pytest.mark.parametrize(("enabled", "keep_access"), [(False, False), (False, True), (True, False), (True, True)])
@pytest.mark.parametrize(("site", "expected"), [
    ({"media_type": "music"}, True),
    ({"media_type": "音乐"}, True),
    ({"category": {"music": [1]}}, True),
    ({"category": {"music": [1], "movie": [2]}}, False),
    ({"category": {"music": [1], "tv": [3]}}, False),
    ({}, False),
])
def test_music_site_policy_preserves_mixed_sites(monkeypatch, site, expected, enabled, keep_access):
    """
    站点访问可在音乐业务关闭时保留，混合站点始终可用且业务门禁不受影响。
    """
    assert is_music_only_site(site) is expected
    monkeypatch.setattr(settings, "MUSIC_ENABLE", enabled)
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", keep_access)
    assert site_access_allowed(site) is (enabled or keep_access or not expected)
    assert site_resource_access_allowed(site) is (enabled or not expected)
    assert media_enabled("music") is enabled


@pytest.mark.parametrize(("enabled", "keep_access"), [(False, False), (False, True), (True, False), (True, True)])
@pytest.mark.parametrize(("url", "expected"), [
    ("https://music.example/torrents.php", False),
    ("https://api.music.example/browse", False),
    ("https://mixed.example/browse", True),
    ("https://music.example.evil.test/browse", True),
    ("https://unrelated.example/path/music.example", True),
])
def test_url_policy_reads_full_index_after_directory_match(monkeypatch, site_catalog, url, expected, enabled, keep_access):
    """
    展示目录不含媒体类型时仍能从完整本地索引阻断音乐站及子域，避免误伤其他域名。
    """
    monkeypatch.setattr(settings, "MUSIC_ENABLE", enabled)
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", keep_access)
    assert site_url_access_allowed(url) is (enabled or keep_access or expected)
    if enabled or keep_access:
        site_catalog.get_indexsites.assert_not_called()


@pytest.mark.asyncio
async def test_network_sdk_checks_policy_before_creating_transport(monkeypatch, site_catalog):
    """
    宿主与签到插件共用的网络 SDK 即时响应站点访问开关，拒绝时不创建请求。
    """
    from app.adapters.network import http

    response = Mock(status_code=200)
    sync_transport = Mock(return_value=response)
    async_transport = AsyncMock(return_value=response)
    monkeypatch.setattr(http.requests, "request", sync_transport)
    client = http.AsyncRequestUtils()
    monkeypatch.setattr(client, "_dispatch_request", async_transport)
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", False)
    monkeypatch.setattr("app.runtime.network._site_access_policy", site_url_access_allowed)
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    assert http.RequestUtils().request("GET", "https://music.example") is None
    assert await client.request("GET", "https://music.example") is None
    sync_transport.assert_not_called()
    async_transport.assert_not_awaited()
    site_catalog.get_indexer.assert_called_with("music.example")
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", True)
    assert http.RequestUtils().request("GET", "https://music.example") is response
    assert await client.request("GET", "https://music.example") is response
    sync_transport.assert_called_once()
    async_transport.assert_awaited_once()
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", False)
    assert http.RequestUtils().request("GET", "https://music.example") is None
    assert await client.request("GET", "https://music.example") is None
    assert sync_transport.call_count == 1
    assert async_transport.await_count == 1


@pytest.mark.parametrize("keep_access", [False, True])
def test_music_site_userdata_refresh_follows_access_switch(monkeypatch, keep_access):
    """
    关闭音乐业务后，已接入的音乐站点仍可按独立选项进入账号状态刷新模块。
    """
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", keep_access)
    chain = object.__new__(SiteChain)
    chain.run_module = Mock(return_value=None)
    site = {"media_type": "music", "url": "https://music.example"}

    assert chain.refresh_userdata(site) is None

    if keep_access:
        chain.run_module.assert_called_once_with("refresh_userdata", site=site)
    else:
        chain.run_module.assert_not_called()


@pytest.mark.parametrize("stype", ["spider", "rss"])
def test_disabled_music_never_refreshes_resources_when_site_access_is_retained(monkeypatch, site_catalog, stype):
    """
    保留站点维护访问后，订阅刷新和直接 RSS 抓取仍不请求纯音乐资源。
    """
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", True)
    chain = object.__new__(TorrentsChain)
    forbidden = Mock(side_effect=AssertionError("不得抓取已关闭的音乐资源"))
    chain._fetch_refresh_resources = forbidden
    chain._rss_items = forbidden
    site = {"id": 1, "domain": "https://music.example", "media_type": "music"}

    assert chain.refresh_site(site, stype) == ("music.example", [], {"status": "skipped"})
    assert chain.rss("music.example") == []

    site_catalog.get_indexer.assert_called_with("music.example")
    forbidden.assert_not_called()


@pytest.mark.parametrize("keep_access", [False, True])
def test_cookiecloud_refreshes_existing_active_music_sites_when_allowed(monkeypatch, keep_access):
    """
    保留访问时 CookieCloud 可检查已接入的活跃音乐站点，关闭访问时不探测。
    """
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", keep_access)
    chain = object.__new__(SiteChain)
    chain.test = Mock(return_value=(True, ""))
    repository = Mock()

    result = chain._sync_cookiecloud_domain(
        domain="music.example", cookie="fixture", indexer={"media_type": "music"},
        site_info=SimpleNamespace(is_active=True, public=True, name="音乐站"),
        repository=repository, rsshelper=Mock(),
    )

    assert result == (0, 0, 0, False)
    assert not repository.mock_calls
    if keep_access:
        chain.test.assert_called_once_with("music.example")
    else:
        chain.test.assert_not_called()


@pytest.mark.parametrize("keep_access", [False, True])
@pytest.mark.parametrize(("enabled", "existing"), [(False, True), (True, False), (True, True)])
def test_cookiecloud_does_not_probe_disabled_or_automatically_add_music_sites(monkeypatch, enabled, existing, keep_access):
    """
    CookieCloud 不探测自动发现的音乐站点，也不重建用户已停用的站点。
    """
    monkeypatch.setattr(settings, "MUSIC_ENABLE", enabled)
    monkeypatch.setattr(settings, "MUSIC_SITE_ACCESS_ENABLE", keep_access)
    chain = object.__new__(SiteChain)
    chain.test = Mock(side_effect=AssertionError("不应探测站点"))
    repository = Mock()
    site = SimpleNamespace(is_active=False) if existing else None
    result = chain._sync_cookiecloud_domain(
        domain="music.example", cookie="fixture", indexer={"media_type": "music"},
        site_info=site, repository=repository, rsshelper=Mock(),
    )
    assert result == (0, 0, 0, False)
    assert not repository.mock_calls
    chain.test.assert_not_called()
