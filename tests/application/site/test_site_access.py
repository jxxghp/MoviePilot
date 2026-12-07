"""
音乐总开关对纯音乐站点、混合站点和网络 SDK 的访问约束。
"""

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.site.access import site_access_allowed, site_url_access_allowed
from app.chain.site import SiteChain
from app.domain.site import is_music_only_site
from app.runtime.config import settings
from app.runtime.network import configure_site_access_policy


@pytest.mark.parametrize(("site", "expected"), [
    ({"media_type": "music"}, True),
    ({"media_type": "音乐"}, True),
    ({"category": {"music": [1]}}, True),
    ({"category": {"music": [1], "movie": [2]}}, False),
    ({"category": {"music": [1], "tv": [3]}}, False),
    ({}, False),
])
def test_music_site_policy_preserves_mixed_sites(monkeypatch, site, expected):
    """
    关闭音乐只屏蔽明确的纯音乐站点，开启后原有站点均保持可用。
    """
    assert is_music_only_site(site) is expected
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    assert site_access_allowed(site) is not expected
    monkeypatch.setattr(settings, "MUSIC_ENABLE", True)
    assert site_access_allowed(site)


@pytest.mark.parametrize(("url", "expected"), [
    ("https://music.example/torrents.php", False),
    ("https://api.music.example/browse", False),
    ("https://mixed.example/browse", True),
    ("https://music.example.evil.test/browse", True),
    ("https://unrelated.example/path/music.example", True),
])
def test_url_policy_reads_full_index_after_directory_match(monkeypatch, url, expected):
    """
    展示目录不含媒体类型时仍能从完整本地索引阻断音乐站及子域，避免误伤其他域名。
    """
    sites = importlib.import_module("app.application.site.sites")

    helper = Mock()
    helper.get_indexsites.return_value = {"music.example": {"name": "音乐站"}, "mixed.example": {}}
    helper.get_indexer.side_effect = lambda domain: (
        {"media_type": "music"} if domain == "music.example" else {"category": {"movie": [1], "music": [2]}}
    )
    monkeypatch.setattr(sites, "SitesHelper", lambda: helper)
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    assert site_url_access_allowed(url) is expected
    monkeypatch.setattr(settings, "MUSIC_ENABLE", True)
    assert site_url_access_allowed(url)


@pytest.mark.asyncio
async def test_network_sdk_checks_policy_before_creating_transport(monkeypatch):
    """
    宿主与插件共用的同步和异步请求在创建传输资源前执行站点策略。
    """
    from app.adapters.network import http

    sync_transport = Mock(side_effect=AssertionError("不应创建真实请求"))
    async_transport = AsyncMock(side_effect=AssertionError("不应创建真实请求"))
    monkeypatch.setattr(http.requests, "request", sync_transport)
    client = http.AsyncRequestUtils()
    monkeypatch.setattr(client, "_dispatch_request", async_transport)
    configure_site_access_policy(lambda _url: settings.MUSIC_ENABLE)
    monkeypatch.setattr(settings, "MUSIC_ENABLE", False)
    try:
        assert http.RequestUtils().request("GET", "https://music.example") is None
        assert await client.request("GET", "https://music.example") is None
        sync_transport.assert_not_called()
        async_transport.assert_not_awaited()
    finally:
        configure_site_access_policy(None)


@pytest.mark.parametrize(("enabled", "existing"), [(False, True), (True, False), (True, True)])
def test_cookiecloud_does_not_probe_disabled_or_automatically_add_music_sites(monkeypatch, enabled, existing):
    """
    CookieCloud 不探测自动发现的音乐站点，也不重建用户已停用的站点。
    """
    monkeypatch.setattr(settings, "MUSIC_ENABLE", enabled)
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
