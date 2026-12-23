"""
站点访问 Application Port 的装配与兼容回归。
"""

from types import SimpleNamespace

import pytest

import app.application.torrent.download as torrent_module
from app.application import rss as rss_module
from app.application.rss import RssHelper, configure_rss_ports
from app.application.site.protocol import get_site_protocol_port
from app.application.torrent.download import (
    TorrentHelper,
    configure_torrent_port,
)
from app.chain import site as site_module
from app.startup.composition import site as site_composition
from app.startup.initializers import site as site_initializer


class _UnusedPort:
    """
    拒绝测试用例未声明的端口调用。
    """

    def __getattr__(self, _name):
        """
        让意外边界调用立即暴露。
        """
        raise AssertionError("不应调用该测试端口")


class _EmptyCache:
    """
    隔离种子下载测试的文件缓存。
    """

    def __init__(self, **kwargs):
        """
        种子是二进制载荷，必须按本地文件系统路由构造缓存。
        """
        assert kwargs == {"local_only": True}

    @staticmethod
    def get(*_args, **_kwargs):
        """
        固定返回未命中。
        """
        return None

    @staticmethod
    def set(*_args, **_kwargs):
        """
        拒绝失败响应写入缓存。
        """
        raise AssertionError("失败响应不应写入缓存")


@pytest.fixture(autouse=True)
def reset_ports():
    """
    保证每个用例前后均无跨测试端口状态。
    """
    site_initializer.reset_site_access_ports()
    site_composition.configure_site_protocol_composition()
    yield
    site_initializer.reset_site_access_ports()


def test_rss_fake_ports_preserve_http_failure_tristate() -> None:
    """
    RSS HTTP 非 200 仍返回 False，不把技术边迁移变成异常。
    """

    class HttpPort:
        """
        返回站点限流响应的 RSS HTTP 假端口。
        """

        @staticmethod
        def get(**_kwargs):
            """
            返回非成功响应。
            """
            return SimpleNamespace(status_code=429, content=b"", text="", reason="rate")

    configure_rss_ports(http=HttpPort(), parser=_UnusedPort())

    assert RssHelper().parse("https://example.test/rss") is False


@pytest.mark.parametrize("manual", [False, True])
def test_rss_discovery_skips_requests_for_manual_sites(manual: bool) -> None:
    """
    普通站点通过 HTTP 获取地址，需要手工填写的站点不应发送表单。
    """
    calls: list[str] = []

    class HttpPort:
        """
        返回包含 RSS 地址的配置页面。
        """

        @staticmethod
        def post(**_kwargs):
            """
            记录 HTTP 表单请求并返回页面。
            """
            calls.append("http")
            return SimpleNamespace(
                status_code=200,
                content=b"",
                text='<a class="faqlink" href="https://feed.test/rss">rss</a>',
                reason="",
            )

    configure_rss_ports(
        http=HttpPort(), parser=_UnusedPort()
    )
    url = "https://zhuque.in/" if manual else "https://example.test/"

    link, message = RssHelper().get_rss_link(url, "cookie", "ua")

    if manual:
        assert not calls and not link and "手工填写" in message
        return
    assert link == "https://feed.test/rss"
    assert message == ""
    assert calls == ["http"]


def test_torrent_fake_port_preserves_rate_limit_message(monkeypatch) -> None:
    """
    种子下载限流分支继续保留旧五元组与中文错误。
    """

    class HttpPort:
        """
        返回 429 的种子 HTTP 假端口。
        """

        @staticmethod
        def request(**_kwargs):
            """
            返回站点限流响应。
            """
            return SimpleNamespace(
                status_code=429, headers={}, content=b"", text="", reason="rate"
            )

    monkeypatch.setattr(torrent_module, "FileCache", _EmptyCache)
    configure_torrent_port(HttpPort())

    result = TorrentHelper().download_torrent("https://example.test/download/1")

    assert result[1:] == (None, "", [], "触发站点流控，请稍后重试")


def test_torrent_binary_is_parsed_before_first_download_html_detection(monkeypatch) -> None:
    """
    合法二进制种子包含首次下载提示文本时仍应按 torrent 解析。
    """
    marker = "下载种子文件".encode("utf-8")
    torrent_content = (
        b"d4:infod7:comment"
        + str(len(marker)).encode("ascii")
        + b":"
        + marker
        + b"4:name7:foo.mkv6:lengthi1eee"
    )
    cached: list[bytes] = []

    class Cache:
        """
        记录合法种子缓存写入，不接触真实缓存后端。
        """

        def __init__(self, **kwargs):
            """
            种子是二进制载荷，必须按本地文件系统路由构造缓存。
            """
            assert kwargs == {"local_only": True}

        @staticmethod
        def get(*_args, **_kwargs):
            """
            固定返回缓存未命中。
            """
            return None

        @staticmethod
        def set(_key, value, **_kwargs):
            """
            记录原始二进制种子内容。
            """
            cached.append(value)

    class HttpPort:
        """
        返回包含提示文本的合法二进制种子响应。
        """

        @staticmethod
        def request(**_kwargs):
            """
            返回固定 torrent 响应。
            """
            return SimpleNamespace(
                status_code=200,
                headers={"Content-Type": "application/x-bittorrent"},
                content=torrent_content,
                text=torrent_content.decode("utf-8"),
                reason="",
            )

    monkeypatch.setattr(torrent_module, "FileCache", Cache)
    configure_torrent_port(HttpPort())

    result = TorrentHelper().download_torrent("https://example.test/download/1")

    assert result[1:] == (torrent_content, "", ["foo.mkv"], "")
    assert cached == [torrent_content]


def test_torrent_invalid_http_200_body_is_rejected_before_downloader(monkeypatch) -> None:
    """
    HTTP 200 返回非种子内容时应在下载层终止并避免缓存。
    """

    class HttpPort:
        """
        返回登录页面的种子 HTTP 假端口。
        """

        @staticmethod
        def request(**_kwargs):
            """
            返回固定 HTML 响应。
            """
            return SimpleNamespace(
                status_code=200,
                headers={"Content-Type": "text/html"},
                content=b"<html>login</html>",
                text="<html>login</html>",
                reason="",
            )

    monkeypatch.setattr(torrent_module, "FileCache", _EmptyCache)
    configure_torrent_port(HttpPort())

    result = TorrentHelper().download_torrent("https://example.test/download/2")

    assert result[1:] == (None, "", [], "种子数据有误，请确认链接是否正确")


def test_reset_ports_make_real_access_fail_explicitly(monkeypatch) -> None:
    """
    reset 后真实访问必须明确失败，不得在 Application 隐式回建 Adapter。
    """
    monkeypatch.setattr(torrent_module, "FileCache", _EmptyCache)

    with pytest.raises(RuntimeError, match="RSS 访问端口"):
        RssHelper().parse("https://example.test/rss")
    with pytest.raises(RuntimeError, match="种子下载端口"):
        TorrentHelper().download_torrent("https://example.test/download/2")


def test_initializer_rolls_back_partial_ports_on_failure(monkeypatch) -> None:
    """
    中途装配失败时必须清除先前成功的 RSS Port。
    """

    def fail_torrent_configuration(_port) -> None:
        """
        模拟第二组端口装配失败。
        """
        raise RuntimeError("injected failure")

    monkeypatch.setattr(
        site_composition, "configure_torrent_port", fail_torrent_configuration
    )

    with pytest.raises(RuntimeError, match="injected failure"):
        site_initializer.init_site_access_ports()

    with pytest.raises(RuntimeError, match="RSS 访问端口"):
        rss_module._require_rss_ports()
    with pytest.raises(RuntimeError, match="站点协议端口"):
        get_site_protocol_port()


def test_initializer_configures_and_reset_releases_all_ports() -> None:
    """
    统一 initializer 应一次装配并一次释放全部站点访问 Port。
    """
    site_initializer.init_site_access_ports()

    assert rss_module._require_rss_ports()
    assert torrent_module._require_torrent_port()
    assert site_module._site_ports_snapshot()
    assert get_site_protocol_port()
    assert rss_module._require_rss_site_port()

    site_initializer.reset_site_access_ports()

    with pytest.raises(RuntimeError):
        rss_module._require_rss_ports()
    with pytest.raises(RuntimeError):
        torrent_module._require_torrent_port()
    with pytest.raises(RuntimeError):
        site_module._site_ports_snapshot()
    with pytest.raises(RuntimeError, match="站点协议端口"):
        get_site_protocol_port()
    with pytest.raises(RuntimeError, match="RSS 站点协议端口"):
        rss_module._require_rss_site_port()
