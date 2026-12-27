"""
代码下载与携带 GitHub Token 的请求必须校验证书，使用本机回环 HTTPS 服务离线验证真实握手。
"""

import asyncio
import datetime
import importlib.util
import ipaddress
import select
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.adapters.external import server as server_module
from app.adapters.external.plugin import client as plugin_client
from app.adapters.network import http as http_module
from app.adapters.network.http import RequestUtils, aclose_shared_async_transports
from app.adapters.system import resource as resource_module
from app.adapters.system import update as update_module
from app.agent.skills import registry as registry_module
from app.startup.composition import network as network_module
from app.startup.composition import system as system_module

_TOKEN_HEADERS = {"Authorization": "Bearer private-token"}
_BODY = b'[{"tag_name": "v1"}]'
_SKILLS_ROOT = Path(__file__).resolve().parents[3] / "skills"
_SETTINGS: dict[str, Any] = {
    "GITHUB_PROXY": "", "PROXY_HOST": None, "PROXY": None, "GITHUB_HEADERS": _TOKEN_HEADERS,
    "REPO_GITHUB_HEADERS": lambda repo=None: _TOKEN_HEADERS, "USER_AGENT": "MoviePilot-Test",
}
_SETTINGS_MODULES = (plugin_client, resource_module, update_module, registry_module, server_module)


@dataclass
class _TlsServer:
    """
    记录实际到达服务端的请求，握手失败时不会产生记录。

    :ivar url: 回环服务的 HTTPS 地址
    :ivar certificate: 自签名证书文件，可作为受信任 CA 使用
    :ivar authorizations: 每个已接收请求的 Authorization 请求头
    """

    url: str
    certificate: Path
    authorizations: list[Optional[str]] = field(default_factory=list)


def _write_self_signed_certificate(directory: Path) -> tuple[Path, Path]:
    """
    生成仅对 127.0.0.1 有效的临时自签名证书。

    :param directory: 用例独占的临时目录
    :return: 证书与私钥文件
    """
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    certificate_path, key_path = directory / "server.pem", directory / "server.key"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    return certificate_path, key_path


@pytest.fixture
def tls_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_TlsServer]:
    """
    启动自签名回环服务，并隔离宿主机的自定义 CA、环境代理和系统代理。
    """
    # macOS 清空环境变量后仍会读取系统代理，因此同时声明回环地址直连。
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1")
    for name in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(time, "sleep", Mock())
    certificate, key = _write_self_signed_certificate(tmp_path)
    state = _TlsServer(url="", certificate=certificate)

    class Handler(BaseHTTPRequestHandler):
        """
        对 GET 和 POST 返回同一份列表，并记录收到的认证头。
        """

        def _reply(self) -> None:
            """
            读完请求体后记录认证头并返回固定 JSON。
            """
            self.rfile.read(int(self.headers.get("content-length") or 0))
            state.authorizations.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", str(len(_BODY)))
            self.end_headers()
            self.wfile.write(_BODY)

        do_GET = do_POST = _reply

        def log_message(self, format: str, *args: Any) -> None:  # pylint: disable=redefined-builtin
            """
            测试服务不输出访问日志。
            """

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = Mock()  # type: ignore[method-assign]
    server.socket = context.wrap_socket(server.socket, server_side=True)
    state.url = f"https://127.0.0.1:{server.server_port}/demo"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(autouse=True)
def download_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    所有下载入口使用直连和同一份 Token，不读取真实部署配置。
    """
    for module in _SETTINGS_MODULES:
        monkeypatch.setattr(module, "get_runtime_setting", _SETTINGS.get)
    monkeypatch.setattr(server_module.MoviePilotServerHelper, "_github_user", None)


@dataclass
class _ConnectProxy:
    """
    回环 CONNECT 代理的可观察状态。

    :ivar targets: 依次收到的隧道目标
    """

    targets: list[str] = field(default_factory=list)


@pytest.fixture
def connect_proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[_ConnectProxy]:
    """
    启动只转发 CONNECT 隧道的回环代理，并让所有下载入口经由代理访问。
    """
    proxy = _ConnectProxy()

    class Handler(BaseHTTPRequestHandler):
        """
        建立到回环 HTTPS 服务的透明隧道，不解密内容。
        """

        def do_CONNECT(self) -> None:
            """
            双向转发字节，直到任意一端关闭。
            """
            proxy.targets.append(self.path)
            host, port = self.path.split(":")
            with socket.create_connection((host, int(port)), timeout=5) as upstream:
                self.send_response(200)
                self.end_headers()
                peers = {self.connection: upstream, upstream: self.connection}
                while True:
                    ready, _, _ = select.select(list(peers), [], [], 5)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        peers[source].sendall(data)

        def log_message(self, format: str, *args: Any) -> None:  # pylint: disable=redefined-builtin
            """
            测试代理不输出访问日志。
            """

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.handle_error = Mock()  # type: ignore[method-assign]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    address = f"http://127.0.0.1:{server.server_port}"
    values = {**_SETTINGS, "PROXY_HOST": address, "PROXY": {"http": address, "https": address}}
    for module in _SETTINGS_MODULES:
        monkeypatch.setattr(module, "get_runtime_setting", values.get)
    try:
        yield proxy
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_async(action: Callable[[], Any]) -> Any:
    """
    在独立事件循环执行异步入口，并回收该循环的共享连接池。
    """
    async def run() -> Any:
        """
        请求结束后立即关闭共享连接池，避免后续用例复用旧信任配置。
        """
        try:
            return await action()
        finally:
            await aclose_shared_async_transports()

    return asyncio.run(run())


def _update_manager() -> Any:
    """
    仅构造更新管理器的请求边界，不初始化更新目录。
    """
    return object.__new__(update_module.SystemUpdateManager)


def _stream_update(url: str) -> Any:
    """
    通过更新包下载客户端读取流式响应。
    """
    with _update_manager()._download_request().get_stream(url) as response:
        return response.content if response is not None else None


def _download_resource(url: str, directory: Path) -> str:
    """
    通过公开下载路径下载单个站点资源文件并返回摘要。
    """
    return resource_module.ResourceHelper()._download_resource(
        {"download_url": url, "size": len(_BODY)}, directory / "sites.bin", None,
    )


def _resource_manifest(url: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    通过公开清单入口读取站点资源清单，验证匿名下载校验证书且不发送 Token。
    """
    helper = resource_module.ResourceHelper()
    monkeypatch.setattr(helper, "_repo", url)
    return helper._load_resource_info()


def _resource_directory(url: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    通过目录 API 入口读取站点资源目录，验证携带 GitHub Token 路径校验证书。
    """
    helper = resource_module.ResourceHelper()
    monkeypatch.setattr(helper, "_files_api", url)
    return helper.get_download_files({"files": []})


def _resource_file_api_fallback(url: str, directory: Path) -> str:
    """
    通过官方 Contents API 兜底流式下载入口读取资源文件，验证带 Token 兜底校验证书。
    """
    helper = resource_module.ResourceHelper()
    headers = helper._github_api_raw_headers()
    assert headers is not None
    return helper._stream_resource_file(
        url,
        directory / "sites.bin",
        len(_BODY),
        proxies=None,
        headers=headers,
        on_progress=None,
    )


def _release_catalog(url: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    通过主程序版本列表入口读取 Release。
    """
    monkeypatch.setattr(system_module._ReleaseCatalogAdapter, "_RELEASES_URL", url)
    monkeypatch.setattr(system_module.asyncio, "sleep", AsyncMock())
    settings = SimpleNamespace(get={"PROXY": None, "GITHUB_HEADERS": _TOKEN_HEADERS}.get)
    return _run_async(system_module._ReleaseCatalogAdapter(settings)._fetch_releases)


def _wiki_market(url: str, headers: dict[str, str]) -> Any:
    """
    通过插件市场清单客户端读取地址，空请求头对应镜像站与匿名原始地址。
    """
    settings = SimpleNamespace(get={"USER_AGENT": "MoviePilot-Test"}.get)
    request = system_module._PluginMarketAdapter(settings)._wiki_request(
        headers=headers, proxies=None, bypass_proxy=False,
    )
    return _run_async(lambda: request.get_res(url))


def _github_user(url: str) -> Any:
    """
    使用查询 GitHub 用户的真实请求参数访问回环服务。
    """
    plan = server_module.MoviePilotServerHelper._build_github_user_request()
    assert plan is not None
    return RequestUtils(**plan).get_res(url)


def _load_skill_script(relative: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """
    按独立模块加载内置技能脚本，用例结束后恢复导入路径。
    """
    path = _SKILLS_ROOT / relative
    monkeypatch.syspath_prepend(str(path.parent))
    name = f"_tls_{path.stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _submit_pull_request(url: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    通过提交 PR 技能的 GitHub 客户端发起请求。
    """
    module = _load_skill_script("submit-pull-request/scripts/pr_common.py", monkeypatch)
    monkeypatch.setattr(module, "GITHUB_API_BASE", url)
    return module.GitHubClient(headers=_TOKEN_HEADERS).request("GET", "/pulls")


def _submit_feedback(url: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    通过反馈 Issue 技能发起请求。
    """
    module = _load_skill_script("feedback-issue/scripts/submit_feedback_issue.py", monkeypatch)
    monkeypatch.setattr(module, "issue_api_url", lambda _repo: url)
    monkeypatch.setattr(module, "settings", SimpleNamespace(PROXY=None))
    return module.post_github_issue(
        payload={"title": "demo", "issue_type": "bug", "target_repo": "demo/repo"}, body="demo",
        auth_headers=_TOKEN_HEADERS,
    )


def _publish_plugin(url: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    通过发布插件技能的 GitHub 客户端发起请求。
    """
    module = _load_skill_script("publish-moviepilot-plugin/scripts/publish_plugin.py", monkeypatch)
    return module.GitHubClient("demo/repo", token="private-token", api_base=url, timeout=5).request("GET", "/contents")


_ENTRIES: dict[str, tuple[Callable[[str, Path, pytest.MonkeyPatch], Any], bool]] = {
    "plugin-sync": (lambda url, _dir, _mp: plugin_client.PluginMarketTransport.request_with_fallback(
        url, headers=_TOKEN_HEADERS, timeout=5), True),
    "plugin-async": (lambda url, _dir, _mp: _run_async(
        lambda: plugin_client.PluginMarketTransport.async_request_with_fallback(
            url, headers=_TOKEN_HEADERS, timeout=5)), True),
    "resource-manifest": (lambda url, _dir, mp: _resource_manifest(url, mp), False),
    "resource-directory": (lambda url, _dir, mp: _resource_directory(url, mp), True),
    "resource-file": (lambda url, directory, _mp: _download_resource(url, directory), False),
    "resource-file-api-fallback": (lambda url, directory, _mp: _resource_file_api_fallback(url, directory), True),
    "update-release": (lambda url, _dir, _mp: _update_manager()._request().get_res(url), True),
    "update-archive": (lambda url, _dir, _mp: _stream_update(url), False),
    "skill-github": (lambda url, _dir, _mp: registry_module.SkillHelper._request_github(url, "demo/repo", timeout=5), True),
    "skill-registry": (lambda url, _dir, _mp: registry_module.SkillHelper._request_registry(url, timeout=5), False),
    "skill-convex": (lambda url, _dir, _mp: registry_module.SkillHelper._request_convex_query(
        url, "skills:list", {}, timeout=5), False),
    "release-catalog": (lambda url, _dir, mp: _release_catalog(url, mp), True),
    "plugin-market-wiki": (lambda url, _dir, _mp: _wiki_market(url, _TOKEN_HEADERS), True),
    "plugin-market-wiki-anonymous": (lambda url, _dir, _mp: _wiki_market(url, {}), False),
    "github-user": (lambda url, _dir, _mp: _github_user(url), True),
    "system-version": (lambda url, _dir, _mp: network_module._SystemHttpAdapter().get(
        url, proxies=None, headers=_TOKEN_HEADERS), True),
    "skill-submit-pr": (lambda url, _dir, mp: _submit_pull_request(url, mp), True),
    "skill-feedback": (lambda url, _dir, mp: _submit_feedback(url, mp), True),
    "skill-publish-plugin": (lambda url, _dir, mp: _publish_plugin(url, mp), True),
}


@pytest.mark.parametrize("entry", _ENTRIES)
def test_untrusted_certificate_never_receives_request(entry, tls_server, tmp_path, monkeypatch) -> None:
    """
    证书不受信任时在握手阶段失败，服务端不得收到请求，更不得收到 GitHub Token。
    """
    action, _authenticated = _ENTRIES[entry]
    result = None
    # 各入口对传输失败分别选择抛出或返回空值；同一入口在受信任时成功由下一用例保证。
    with suppress(Exception):
        result = action(tls_server.url, tmp_path, monkeypatch)

    assert tls_server.authorizations == []
    assert result is None
    assert not (tmp_path / "sites.bin").exists()


@pytest.mark.parametrize("entry", _ENTRIES)
def test_custom_ca_from_environment_is_trusted(entry, tls_server, tmp_path, monkeypatch) -> None:
    """
    私有镜像或解密代理可通过标准环境变量声明 CA，无需关闭证书校验。
    """
    action, authenticated = _ENTRIES[entry]
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tls_server.certificate))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls_server.certificate))

    assert action(tls_server.url, tmp_path, monkeypatch) is not None
    assert tls_server.authorizations == [_TOKEN_HEADERS["Authorization"] if authenticated else None]


@pytest.mark.parametrize("entry", ["plugin-sync", "plugin-async", "update-release", "update-archive"])
def test_proxy_tls_fallback_keeps_certificate_verification(
    entry, tls_server, connect_proxy, tmp_path, monkeypatch,
) -> None:
    """
    代理出口握手失败后会降级到 TLS 1.2 重试，重试同样不得接受不受信任的证书。

    所选入口自身不重试，因此可以确认第二次连接确实由传输层回退发起。
    """
    fallback = Mock(wraps=http_module._build_tls12_context)
    monkeypatch.setattr(http_module, "_build_tls12_context", fallback)
    action, _authenticated = _ENTRIES[entry]
    with suppress(Exception):
        action(tls_server.url, tmp_path, monkeypatch)

    assert fallback.call_count == 1
    assert len(connect_proxy.targets) >= 2
    assert set(connect_proxy.targets) == {urlsplit(tls_server.url).netloc}
    assert tls_server.authorizations == []
