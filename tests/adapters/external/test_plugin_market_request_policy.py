"""
插件市场同步与异步 GitHub 请求降级策略测试。
"""

from types import SimpleNamespace

import pytest

from app.adapters.external.plugin import client
from app.adapters.external.plugin.client import (
    PluginMarketTransport,
    PluginPackageSourceClient,
)


@pytest.mark.asyncio
async def test_sync_and_async_github_requests_share_fallback_policy(
    monkeypatch,
) -> None:
    """
    同步与异步请求必须使用相同镜像与代理回退顺序及参数。
    """
    proxy = {"all": "http://proxy.example:7890"}
    runtime_settings = SimpleNamespace(
        GITHUB_PROXY="https://mirror.example",
        PROXY_HOST="http://proxy.example:7890",
        PROXY=proxy,
    )
    monkeypatch.setattr(
        client,
        "get_runtime_setting",
        lambda key, default=None: getattr(runtime_settings, key, default),
    )
    sync_requests: list[tuple[dict, str]] = []
    async_requests: list[tuple[dict, str]] = []
    response = object()

    class SyncRequest:
        """
        记录同步请求，并让镜像策略失败以验证代理接管。
        """

        def __init__(self, **kwargs) -> None:
            self._kwargs = kwargs

        def get_res(self, *, url: str, raise_exception: bool):
            """
            记录请求目标，第二次返回固定响应。
            """
            assert raise_exception is True
            sync_requests.append((self._kwargs, url))
            if len(sync_requests) < 2:
                raise RuntimeError("next strategy")
            return response

    class AsyncRequest:
        """
        记录异步请求，并采用与同步客户端相同的结果序列。
        """

        def __init__(self, **kwargs) -> None:
            self._kwargs = kwargs

        async def get_res(self, *, url: str, raise_exception: bool):
            """
            记录请求目标，第二次返回固定响应。
            """
            assert raise_exception is True
            async_requests.append((self._kwargs, url))
            if len(async_requests) < 2:
                raise RuntimeError("next strategy")
            return response

    monkeypatch.setattr(client, "RequestUtils", SyncRequest)
    monkeypatch.setattr(client, "AsyncRequestUtils", AsyncRequest)

    sync_response = PluginMarketTransport._PluginMarketTransport__request_with_fallback(
        "https://api.example/resource",
        headers={"X-Test": "1"},
        timeout=12,
    )
    async_response = await PluginMarketTransport._PluginMarketTransport__async_request_with_fallback(
        "https://api.example/resource",
        headers={"X-Test": "1"},
        timeout=12,
    )

    assert sync_response is async_response is response
    assert sync_requests == async_requests == [
        (
            {"headers": {"X-Test": "1"}, "timeout": 12, "verify": True},
            "https://mirror.example/https://api.example/resource",
        ),
        (
            {"headers": {"X-Test": "1"}, "proxies": proxy, "timeout": 12, "verify": True},
            "https://api.example/resource",
        ),
    ]


def test_github_api_request_policy_skips_content_mirror(monkeypatch) -> None:
    """
    GitHub API 请求必须跳过只用于 raw 内容的镜像站。
    """
    runtime_settings = SimpleNamespace(
        GITHUB_PROXY="https://mirror.example",
        PROXY_HOST=None,
        PROXY=None,
    )
    monkeypatch.setattr(
        client,
        "get_runtime_setting",
        lambda key, default=None: getattr(runtime_settings, key, default),
    )

    strategies = PluginMarketTransport._build_github_request_strategies(
        url="https://api.github.com/repos/example/plugins/releases",
        is_api=True,
    )

    assert strategies == [
        (
            "直连",
            "https://api.github.com/repos/example/plugins/releases",
            {"headers": None, "timeout": 60, "verify": True},
        )
    ]


def test_github_content_request_uses_api_after_mirror_with_auth(monkeypatch) -> None:
    """
    小文件读取在镜像站失败后先走 Contents API，再回落到单一原始出口。
    """
    proxy = {"all": "http://proxy.example:7890"}
    runtime_settings = SimpleNamespace(
        GITHUB_PROXY="https://mirror.example",
        PROXY_HOST="http://proxy.example:7890",
        PROXY=proxy,
    )
    monkeypatch.setattr(
        client,
        "get_runtime_setting",
        lambda key, default=None: getattr(runtime_settings, key, default),
    )
    headers = {"Authorization": "Bearer token", "X-Test": "1"}

    strategies = PluginMarketTransport._build_github_request_strategies(
        url="https://raw.githubusercontent.com/example/plugins/main/package.v3.json",
        headers=headers,
        timeout=15,
        api_url="https://api.github.com/repos/example/plugins/contents/package.v3.json?ref=main",
    )

    assert strategies == [
        (
            "镜像站",
            "https://mirror.example/https://raw.githubusercontent.com/example/plugins/main/package.v3.json",
            {"headers": headers, "timeout": 15, "verify": True},
        ),
        (
            "API",
            "https://api.github.com/repos/example/plugins/contents/package.v3.json?ref=main",
            {
                "headers": {
                    "Authorization": "Bearer token",
                    "X-Test": "1",
                    "Accept": "application/vnd.github.raw",
                },
                "timeout": 15,
                "verify": True,
            },
        ),
        (
            "代理",
            "https://raw.githubusercontent.com/example/plugins/main/package.v3.json",
            {"headers": headers, "proxies": proxy, "timeout": 15, "verify": True},
        ),
    ]


def test_github_content_request_skips_api_without_auth(monkeypatch) -> None:
    """
    未配置认证请求头时不得引入匿名 Contents API 出口。
    """
    runtime_settings = SimpleNamespace(
        GITHUB_PROXY="https://mirror.example",
        PROXY_HOST=None,
        PROXY=None,
    )
    monkeypatch.setattr(
        client,
        "get_runtime_setting",
        lambda key, default=None: getattr(runtime_settings, key, default),
    )

    strategies = PluginMarketTransport._build_github_request_strategies(
        url="https://raw.githubusercontent.com/example/plugins/main/package.v3.json",
        headers={"X-Test": "1"},
        api_url="https://api.github.com/repos/example/plugins/contents/package.v3.json?ref=main",
    )

    assert [name for name, _url, _params in strategies] == ["镜像站", "直连"]


def test_github_contents_api_url_preserves_query_and_rejects_other_hosts() -> None:
    """
    索引地址的刷新参数映射到 API 查询串，非 raw 地址不生成兜底地址。
    """
    assert PluginMarketTransport._github_contents_api_url(
        "https://raw.githubusercontent.com/example/plugins/main/package.v3.json?_refresh=1"
    ) == (
        "https://api.github.com/repos/example/plugins/contents/package.v3.json"
        "?ref=main&_refresh=1"
    )
    assert (
        PluginMarketTransport._github_contents_api_url(
            "https://api.github.com/repos/example/plugins/releases"
        )
        is None
    )


@pytest.mark.asyncio
async def test_package_source_client_forwards_contents_api_url() -> None:
    """
    包来源客户端应把 Contents API 兜底地址原样传给同步与异步传输。
    """

    class FakeTransport:
        """
        记录包来源客户端提交的降级请求参数。
        """

        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict]] = []

        def request_with_fallback(self, url: str, **kwargs):
            """
            记录同步请求并返回占位响应。
            """
            self.calls.append(("sync", url, kwargs))
            return "sync-response"

        async def async_request_with_fallback(self, url: str, **kwargs):
            """
            记录异步请求并返回占位响应。
            """
            self.calls.append(("async", url, kwargs))
            return "async-response"

    transport = FakeTransport()
    source = PluginPackageSourceClient(transport)
    download_url = "https://raw.githubusercontent.com/example/plugins/main/plugins.v2/demo/file.py"
    api_url = "https://api.github.com/repos/example/plugins/contents/plugins.v2/demo/file.py?ref=main"
    headers = {"Authorization": "Bearer token"}

    assert source.request(download_url, headers=headers, api_url=api_url) == "sync-response"
    assert (
        await source.async_request(download_url, headers=headers, api_url=api_url)
        == "async-response"
    )
    assert transport.calls == [
        (
            "sync",
            download_url,
            {"headers": headers, "timeout": 60, "is_api": False, "mirror_url": None, "api_url": api_url},
        ),
        (
            "async",
            download_url,
            {"headers": headers, "timeout": 60, "is_api": False, "mirror_url": None, "api_url": api_url},
        ),
    ]
