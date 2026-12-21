"""
Wiki 插件市场适配器的 GitHub 出口降级测试。
"""

from types import SimpleNamespace

import pytest

from app.startup.composition import system as system_composition

WIKI_URL = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Wiki/main/plugin.md"
WIKI_API_URL = (
    "https://api.github.com/repos/jxxghp/MoviePilot-Wiki/contents/plugin.md?ref=main"
)


class _Response:
    """
    提供 Wiki 解析所需的响应状态与文本。
    """

    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


def _install_client(monkeypatch, handler):
    """
    用按 URL 返回结果的替身替换 AsyncRequestUtils，并记录每次请求。
    """
    calls: list[tuple[dict, str]] = []

    class _Client:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs

        async def get_res(self, url: str, *, raise_exception: bool = False):
            """
            记录请求出口并返回预设响应。
            """
            assert raise_exception is True
            calls.append((self.kwargs, url))
            return handler(url)

    monkeypatch.setattr(system_composition, "AsyncRequestUtils", _Client)
    return calls


def _settings(**values):
    """
    构造仅实现 get 方法的运行时设置提供器。
    """
    return SimpleNamespace(get=lambda key, default=None: values.get(key, default))


@pytest.mark.asyncio
async def test_wiki_fetch_falls_back_to_api_after_mirror_page(monkeypatch) -> None:
    """
    镜像返回错误页时改走 Contents API，并保留鉴权与原文 Accept。
    """
    calls = _install_client(
        monkeypatch,
        lambda url: (
            _Response(200, "<html>anti-bot</html>")
            if url.startswith("https://mirror.example/")
            else _Response(200, "https://github.com/example/plugins")
        ),
    )
    adapter = system_composition._PluginMarketAdapter(
        _settings(
            GITHUB_PROXY="https://mirror.example",
            GITHUB_HEADERS={
                "Authorization": "Bearer token",
                "User-Agent": "MoviePilot",
            },
            USER_AGENT="MoviePilot",
            PROXY={"https": "http://proxy.example:7890"},
        )
    )

    result = await adapter.fetch(WIKI_URL)

    assert result.status_code == 200
    assert result.repos == ["https://github.com/example/plugins"]
    assert [url for _kwargs, url in calls] == [
        f"https://mirror.example/{WIKI_URL}",
        WIKI_API_URL,
    ]
    assert calls[0][0].get("proxies") is None
    assert calls[1][0]["headers"]["Accept"] == "application/vnd.github.raw"
    assert calls[1][0]["headers"]["Authorization"] == "Bearer token"


@pytest.mark.asyncio
async def test_wiki_fetch_skips_api_without_token(monkeypatch) -> None:
    """
    未配置 GitHub Token 时保持镜像站与原始地址两个出口。
    """
    calls = _install_client(
        monkeypatch,
        lambda url: (
            _Response(503)
            if url.startswith("https://mirror.example/")
            else _Response(200, "https://github.com/example/plugins")
        ),
    )
    adapter = system_composition._PluginMarketAdapter(
        _settings(
            GITHUB_PROXY="https://mirror.example",
            GITHUB_HEADERS={},
            USER_AGENT="MoviePilot",
            PROXY=None,
        )
    )

    result = await adapter.fetch(WIKI_URL)

    assert result.status_code == 200
    assert [url for _kwargs, url in calls] == [
        f"https://mirror.example/{WIKI_URL}",
        WIKI_URL,
    ]


@pytest.mark.asyncio
async def test_wiki_fetch_reports_missing_when_all_routes_fail(monkeypatch) -> None:
    """
    所有出口均无响应时返回空状态码。
    """
    _install_client(monkeypatch, lambda _url: None)
    adapter = system_composition._PluginMarketAdapter(
        _settings(GITHUB_PROXY=None, GITHUB_HEADERS={}, PROXY=None)
    )

    result = await adapter.fetch(WIKI_URL)

    assert result.status_code is None
    assert result.repos == []


@pytest.mark.asyncio
async def test_wiki_fetch_preserves_last_empty_response(monkeypatch) -> None:
    """
    原始地址返回空清单时保留状态码供调用方报错。
    """
    _install_client(
        monkeypatch,
        lambda url: (
            _Response(503)
            if url.startswith("https://mirror.example/")
            else _Response(200, "no repositories here")
        ),
    )
    adapter = system_composition._PluginMarketAdapter(
        _settings(GITHUB_PROXY="https://mirror.example", GITHUB_HEADERS={}, PROXY=None)
    )

    result = await adapter.fetch(WIKI_URL)

    assert result.status_code == 200
    assert result.repos == []


def test_wiki_api_url_requires_raw_github_path() -> None:
    """
    无法映射到 raw GitHub 文件时不得生成 API 地址。
    """
    assert (
        system_composition._PluginMarketAdapter._wiki_api_url(
            "https://example.com/jxxghp/MoviePilot-Wiki/main/plugin.md"
        )
        is None
    )
    assert system_composition._PluginMarketAdapter._wiki_api_url(WIKI_URL) == WIKI_API_URL


@pytest.mark.asyncio
async def test_wiki_fetch_normalizes_bare_mirror_and_skips_failed_route(
    monkeypatch,
) -> None:
    """
    镜像地址缺少协议时补全为 HTTP，镜像请求异常后继续原始出口。
    """
    calls = _install_client(
        monkeypatch,
        lambda url: (
            _raise_mirror_error()
            if url.startswith("http://mirror.example/")
            else _Response(200, "https://github.com/example/plugins")
        ),
    )
    adapter = system_composition._PluginMarketAdapter(
        _settings(GITHUB_PROXY="mirror.example", GITHUB_HEADERS={}, PROXY=None)
    )

    result = await adapter.fetch(WIKI_URL)

    assert result.status_code == 200
    assert [url for _kwargs, url in calls] == [
        f"http://mirror.example/{WIKI_URL}",
        WIKI_URL,
    ]


def _raise_mirror_error():
    """
    模拟镜像出口连接异常。
    """
    raise RuntimeError("mirror unavailable")
