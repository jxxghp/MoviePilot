"""
站点资源代理地址、有限网络重试及暂存文件完整性的离线回归。
"""

import errno
import hashlib
import json
import time
from contextlib import closing
from unittest.mock import Mock

import pytest
from requests import Response
from requests.exceptions import ChunkedEncodingError, ConnectionError, ReadTimeout

from app.adapters.system import resource as resource_module


@pytest.fixture
def resource_settings(monkeypatch):
    """
    隔离部署配置及退避等待，禁止用例访问实际代理或运行目录。
    """
    values = {"GITHUB_PROXY": "", "PROXY": None, "GITHUB_HEADERS": {}, "AUTO_UPDATE_RESOURCE": True}
    monkeypatch.setattr(resource_module, "get_runtime_setting", values.get)
    monkeypatch.setattr(resource_module.SystemUtils, "is_frozen", lambda: False)
    monkeypatch.setattr(time, "sleep", Mock())
    return values


def _response(status=200, content=b"{}"):
    """
    构造可关闭且不访问网络的真实 HTTP 响应。
    """
    response = Response()
    response.status_code = status
    response._content = content
    response._content_consumed = True
    response.url = "https://raw.githubusercontent.com/test"
    response.close = Mock()
    return response


@pytest.mark.parametrize("proxy", ["https://proxy.example", "https://proxy.example/", " https://proxy.example/path "])
def test_manifest_uses_current_normalized_proxy(monkeypatch, resource_settings, proxy):
    """
    导入后改变代理也必须生效，带路径及缺少尾斜杠的前缀均保留目标完整地址。
    """
    request = Mock(return_value=_response())
    monkeypatch.setattr(resource_module.RequestUtils, "get_res", request)
    helper = resource_module.ResourceHelper()
    resource_settings["GITHUB_PROXY"] = proxy

    helper._load_resource_info()

    assert request.call_args.args[0] == f"{proxy.strip().rstrip('/')}/{helper._repo}"
    assert request.call_args.kwargs["raise_exception"] is True


@pytest.mark.parametrize("failure", [ConnectionError("DNS lookup failed"), ReadTimeout("read timed out"), 503])
def test_manifest_retries_transient_failures(monkeypatch, resource_settings, failure):
    """
    清单遭遇 DNS、超时或服务端暂时故障时最多请求三次，成功后停止重试。
    """
    first = _response(failure) if isinstance(failure, int) else failure
    request = Mock(side_effect=[first, ConnectionError("connection reset"), _response()])
    monkeypatch.setattr(resource_module.RequestUtils, "get_res", request)

    assert resource_module.ResourceHelper()._load_resource_info().status_code == 200
    assert request.call_count == 3
    assert [item.args for item in time.sleep.call_args_list] == [(1,), (2,)]
    if isinstance(first, Response):
        first.close.assert_called_once()


@pytest.mark.parametrize("status, attempts", [(404, 1), (503, 3)])
def test_manifest_reports_http_status_with_bounded_attempts(monkeypatch, resource_settings, status, attempts):
    """
    永久 HTTP 错误直接失败，重试耗尽时仍保留阶段及真实状态码。
    """
    request = Mock(side_effect=lambda *args, **kwargs: _response(status))
    monkeypatch.setattr(resource_module.RequestUtils, "get_res", request)

    with pytest.raises(RuntimeError, match=f"清单.*HTTP {status}"):
        resource_module.ResourceHelper().get_update_info(auth_version="1", indexer_version="1")
    assert request.call_count == attempts


def test_manifest_reports_sanitized_connection_reason(monkeypatch, resource_settings):
    """
    连接异常保留 DNS 等诊断线索，同时遮盖异常地址里的凭据。
    """
    request = Mock(side_effect=ConnectionError("DNS failed: https://user:password@proxy.example/?token=private"))
    monkeypatch.setattr(resource_module.RequestUtils, "get_res", request)

    with pytest.raises(RuntimeError, match="ConnectionError.*DNS failed") as caught:
        resource_module.ResourceHelper()._load_resource_info()
    assert "password" not in str(caught.value)
    assert "private" not in str(caught.value)
    assert request.call_count == 3


def test_manifest_parse_error_closes_response_without_retry(monkeypatch, resource_settings):
    """
    镜像返回无法解析的数据时保留解析错误，不把内容错误当作连接抖动。
    """
    response = _response(content=b"<html>proxy error</html>")
    request = Mock(return_value=response)
    monkeypatch.setattr(resource_module.RequestUtils, "get_res", request)

    with pytest.raises(RuntimeError, match="解析失败"):
        resource_module.ResourceHelper().get_update_info(auth_version="1", indexer_version="1")
    request.assert_called_once()
    response.close.assert_called_once()


@pytest.mark.parametrize("proxy", ["", "  "])
def test_empty_mirror_preserves_global_proxy(monkeypatch, resource_settings, proxy):
    """
    未配置镜像前缀时清单保持原地址，并继续使用全局代理。
    """
    resource_settings.update(GITHUB_PROXY=proxy, PROXY={"https": "http://global.example"})
    request = Mock(return_value=_response())
    factory = Mock(return_value=Mock(get_res=request))
    monkeypatch.setattr(resource_module, "RequestUtils", factory)

    helper = resource_module.ResourceHelper()
    helper._load_resource_info()

    assert request.call_args.args[0] == helper._repo
    assert factory.call_args.kwargs["proxies"] == resource_settings["PROXY"]


def test_directory_request_retries_without_mirror_prefix(monkeypatch, resource_settings):
    """
    目录 API 沿用全局代理并支持重试，不把 GitHub API 改成镜像地址。
    """
    resource_settings.update(GITHUB_PROXY="https://proxy.example", PROXY={"https": "http://global.example"})
    response = _response(content=json.dumps([{"name": "sites.bin", "download_url": "https://raw.example/sites.bin", "size": 6}]).encode())
    request = Mock(side_effect=[ReadTimeout("read timed out"), response])
    factory = Mock(return_value=Mock(get_res=request))
    monkeypatch.setattr(resource_module, "RequestUtils", factory)

    files = resource_module.ResourceHelper().get_download_files({"files": [{"name": "sites.bin"}]})

    assert files[0]["size"] == 6
    assert request.call_args.args[0].startswith("https://api.github.com/")
    assert factory.call_args.kwargs["proxies"] == resource_settings["PROXY"]
    response.close.assert_called_once()


@pytest.mark.parametrize("failure", [ChunkedEncodingError("reset during body"), None])
def test_file_retry_discards_partial_content_and_rolls_back_progress(monkeypatch, tmp_path, resource_settings, failure):
    """
    传输中断及长度不足均从头下载，失败字节不累计到进度或最终摘要。
    """
    resource_settings["GITHUB_PROXY"] = "https://proxy.example"
    first = _response()
    first.iter_content = Mock(return_value=iter([b"bad"]))
    if failure:
        def interrupted_body(**_kwargs):
            """
            在写入部分内容后模拟网络中断。
            """
            yield b"bad"
            raise failure

        first.iter_content.side_effect = interrupted_body
    second = _response(content=b"abcdef")
    request = Mock(side_effect=[closing(first), closing(second)])
    monkeypatch.setattr(resource_module.RequestUtils, "get_stream", request)
    progress = Mock()

    files = resource_module.ResourceHelper().download_files(
        [{"name": "sites.bin", "download_url": "https://raw.example/sites.bin", "size": 6}], tmp_path, progress,
    )

    assert (tmp_path / "sites.bin").read_bytes() == b"abcdef"
    assert not (tmp_path / "sites.bin.part").exists()
    assert files[0]["sha256"] == hashlib.sha256(b"abcdef").hexdigest()
    assert [item.args[0] for item in progress.call_args_list] == [3, -3, 6]
    assert request.call_count == 2
    assert request.call_args.args[0] == "https://proxy.example/https://raw.example/sites.bin"
    first.close.assert_called_once()
    second.close.assert_called_once()


def test_failed_file_download_preserves_previous_file(monkeypatch, tmp_path, resource_settings):
    """
    重试耗尽不替换旧文件，也不留下可被误当作完整资源的临时文件。
    """
    (tmp_path / "sites.bin").write_bytes(b"old")
    request = Mock(side_effect=ConnectionError("connection reset"))
    monkeypatch.setattr(resource_module.RequestUtils, "get_stream", request)

    with pytest.raises(RuntimeError, match="sites.bin.*ConnectionError"):
        resource_module.ResourceHelper().download_files(
            [{"name": "sites.bin", "download_url": "https://raw.example/sites.bin", "size": 6}], tmp_path,
        )
    assert (tmp_path / "sites.bin").read_bytes() == b"old"
    assert not (tmp_path / "sites.bin.part").exists()
    assert request.call_count == 3


def test_file_disk_error_is_not_retried(monkeypatch, tmp_path, resource_settings):
    """
    磁盘写入故障直接反馈，不追加网络请求且仍释放响应、清理临时文件。
    """
    response = _response(content=b"abcdef")
    request = Mock(return_value=closing(response))
    monkeypatch.setattr(resource_module.RequestUtils, "get_stream", request)
    monkeypatch.setattr(type(tmp_path), "open", Mock(side_effect=OSError(errno.ENOSPC, "disk full")))

    with pytest.raises(OSError, match="disk full"):
        resource_module.ResourceHelper().download_files(
            [{"name": "sites.bin", "download_url": "https://raw.example/sites.bin", "size": 6}], tmp_path,
        )
    request.assert_called_once()
    response.close.assert_called_once()
    assert not (tmp_path / "sites.bin.part").exists()


@pytest.mark.parametrize("github_proxy", ["", "https://proxy.example"])
def test_public_resource_requests_omit_github_token_headers(monkeypatch, tmp_path, resource_settings, github_proxy):
    """
    公开清单与文件下载（含第三方镜像）不得发送 GitHub 认证头，仅目录 API 保留令牌。
    """
    token_headers = {"Authorization": "Bearer secret-token", "User-Agent": "MoviePilot-Test"}
    resource_settings.update(
        GITHUB_PROXY=github_proxy,
        PROXY={"https": "http://global.example"},
        GITHUB_HEADERS=token_headers,
    )
    get_res_calls = []
    get_stream_calls = []

    class _FakeRequestUtils:
        """
        记录每次请求初始化时的代理与请求头，隔离真实网络调用。
        """

        def __init__(self, **kwargs):
            """
            保存构造参数供请求方法记录。
            """
            self.kwargs = kwargs

        def get_res(self, url, **_kwargs):
            """
            按请求地址区分目录 API 与清单响应。
            """
            get_res_calls.append((url, self.kwargs))
            if url.startswith("https://api.github.com/"):
                return _response(
                    content=json.dumps([
                        {
                            "name": "sites.bin",
                            "download_url": "https://raw.githubusercontent.com/jxxghp/MoviePilot-Resources/main/resources.v3/sites.bin",
                            "size": 6,
                        }
                    ]).encode()
                )
            return _response(content=b"{}")

        def get_stream(self, url, **_kwargs):
            """
            记录流式下载请求参数并返回固定字节内容。
            """
            get_stream_calls.append((url, self.kwargs))
            return closing(_response(content=b"abcdef"))

    monkeypatch.setattr(resource_module, "RequestUtils", _FakeRequestUtils)
    helper = resource_module.ResourceHelper()

    manifest = helper._load_resource_info()
    assert manifest is not None
    files = helper.get_download_files({"files": [{"name": "sites.bin"}]})
    prepared = helper.download_files(files, tmp_path)

    assert len(get_res_calls) == 2
    assert get_res_calls[0][1]["headers"] is None
    assert get_res_calls[1][0].startswith("https://api.github.com/")
    assert get_res_calls[1][1]["headers"] == token_headers
    assert get_res_calls[1][1]["proxies"] == resource_settings["PROXY"]

    assert len(get_stream_calls) == 1
    assert get_stream_calls[0][1]["headers"] is None
    assert prepared[0]["sha256"] == hashlib.sha256(b"abcdef").hexdigest()


@pytest.mark.parametrize("github_proxy", ["", "https://proxy.example"])
def test_manifest_falls_back_to_github_contents_api_after_503_exhaustion(monkeypatch, resource_settings, github_proxy):
    """
    公开清单遭遇连续 503 且已配置 GitHub 令牌时，应通过官方 Contents API 兜底成功。
    """
    token_headers = {"Authorization": "Bearer secret-token", "User-Agent": "MoviePilot-Test"}
    resource_settings.update(
        GITHUB_PROXY=github_proxy,
        PROXY={"https": "http://global.example"},
        GITHUB_HEADERS=token_headers,
    )
    calls = []
    responses = [_response(503), _response(503), _response(503), _response(content=b'{"version": "57"}')]

    class _FakeRequestUtils:
        """
        按顺序返回预设响应并记录代理与请求头。
        """

        def __init__(self, **kwargs):
            """
            保存本次客户端构造参数。
            """
            self.kwargs = kwargs

        def get_res(self, url, **_kwargs):
            """
            记录实际目标地址并返回下一条预设响应。
            """
            calls.append((url, self.kwargs))
            return responses.pop(0)

    monkeypatch.setattr(resource_module, "RequestUtils", _FakeRequestUtils)
    helper = resource_module.ResourceHelper()

    result = helper._load_resource_info()

    assert result is not None
    assert result.json() == {"version": "57"}
    assert len(calls) == 4
    assert all(call[1]["headers"] is None for call in calls[:3])
    fallback_url, fallback_kwargs = calls[3]
    assert fallback_url == (
        "https://api.github.com/repos/jxxghp/MoviePilot-Resources/contents/package.v3.json?ref=main"
    )
    assert fallback_kwargs["proxies"] == resource_settings["PROXY"]
    assert fallback_kwargs["headers"] == {**token_headers, "Accept": "application/vnd.github.raw"}
    # 原始配置字典不能被兜底请求就地修改。
    assert "Accept" not in token_headers


def test_manifest_permanent_error_does_not_fallback_even_with_token(monkeypatch, resource_settings):
    """
    公开清单返回 404 等不可重试错误时直接失败，不触发 Contents API 兜底。
    """
    resource_settings.update(GITHUB_HEADERS={"Authorization": "Bearer secret-token"})
    request = Mock(return_value=_response(404))
    monkeypatch.setattr(resource_module.RequestUtils, "get_res", request)

    with pytest.raises(RuntimeError, match="清单.*HTTP 404"):
        resource_module.ResourceHelper()._load_resource_info()
    request.assert_called_once()


@pytest.mark.parametrize("github_proxy", ["", "https://proxy.example"])
def test_file_download_falls_back_to_github_contents_api_after_503_exhaustion(
    monkeypatch, tmp_path, resource_settings, github_proxy,
):
    """
    公开资源文件连续 503 且已配置令牌时，应回退到官方 Contents API 原文通道完成下载。
    """
    token_headers = {"Authorization": "Bearer secret-token", "User-Agent": "MoviePilot-Test"}
    resource_settings.update(
        GITHUB_PROXY=github_proxy,
        PROXY={"https": "http://global.example"},
        GITHUB_HEADERS=token_headers,
    )
    raw_url = (
        "https://raw.githubusercontent.com/jxxghp/MoviePilot-Resources/main/"
        "resources.v3/sites.cpython-314-x86_64-linux-gnu.so"
    )
    calls = []
    responses = [_response(503), _response(503), _response(503), _response(content=b"abcdef")]

    class _FakeRequestUtils:
        """
        记录流式请求的代理、请求头与目标地址。
        """

        def __init__(self, **kwargs):
            """
            保存客户端构造参数。
            """
            self.kwargs = kwargs

        def get_stream(self, url, **_kwargs):
            """
            记录请求参数并按序返回预设响应流。
            """
            calls.append((url, self.kwargs))
            return closing(responses.pop(0))

    monkeypatch.setattr(resource_module, "RequestUtils", _FakeRequestUtils)
    progress = Mock()

    files = resource_module.ResourceHelper().download_files(
        [{"name": "sites.cpython-314-x86_64-linux-gnu.so", "download_url": raw_url, "size": 6}],
        tmp_path,
        progress,
    )

    assert len(calls) == 4
    assert all(call[1]["headers"] is None for call in calls[:3])
    fallback_url, fallback_kwargs = calls[3]
    assert fallback_url == (
        "https://api.github.com/repos/jxxghp/MoviePilot-Resources/contents/"
        "resources.v3/sites.cpython-314-x86_64-linux-gnu.so?ref=main"
    )
    assert fallback_kwargs["proxies"] == resource_settings["PROXY"]
    assert fallback_kwargs["headers"] == {**token_headers, "Accept": "application/vnd.github.raw"}
    assert (tmp_path / "sites.cpython-314-x86_64-linux-gnu.so").read_bytes() == b"abcdef"
    assert not (tmp_path / "sites.cpython-314-x86_64-linux-gnu.so.part").exists()
    assert files[0]["sha256"] == hashlib.sha256(b"abcdef").hexdigest()
    assert [item.args for item in progress.call_args_list] == [(6, 6)]


def test_file_download_fallback_failure_preserves_primary_error_and_rolls_back_progress(
    monkeypatch, tmp_path, resource_settings,
):
    """
    Contents API 兜底同样传输失败时，必须回滚进度、保留旧文件并抛出主路径原因。
    """
    resource_settings.update(GITHUB_HEADERS={"Authorization": "Bearer secret-token"})
    (tmp_path / "sites.bin").write_bytes(b"old")
    raw_url = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Resources/main/resources.v3/sites.bin"
    truncated = _response(content=b"ab")
    responses = [_response(503), _response(503), _response(503), truncated]
    monkeypatch.setattr(
        resource_module.RequestUtils,
        "get_stream",
        Mock(side_effect=lambda *_args, **_kwargs: closing(responses.pop(0))),
    )
    progress = Mock()

    with pytest.raises(RuntimeError, match="sites.bin.*HTTP 503"):
        resource_module.ResourceHelper().download_files(
            [{"name": "sites.bin", "download_url": raw_url, "size": 6}],
            tmp_path,
            progress,
        )

    assert (tmp_path / "sites.bin").read_bytes() == b"old"
    assert not (tmp_path / "sites.bin.part").exists()
    assert [item.args for item in progress.call_args_list] == [(2, 6), (-2, 6)]
    truncated.close.assert_called_once()


def test_non_raw_github_download_url_never_sends_token_on_fallback(monkeypatch, tmp_path, resource_settings):
    """
    非 raw.githubusercontent.com 下载地址重试耗尽后不得派生认证兜底请求。
    """
    resource_settings.update(GITHUB_HEADERS={"Authorization": "Bearer secret-token"})
    calls = []

    class _FakeRequestUtils:
        """
        记录所有流式下载请求并始终返回 503。
        """

        def __init__(self, **kwargs):
            """
            保存请求构造参数。
            """
            self.kwargs = kwargs

        def get_stream(self, url, **_kwargs):
            """
            记录请求地址与头部，并返回 503。
            """
            calls.append((url, self.kwargs))
            return closing(_response(503))

    monkeypatch.setattr(resource_module, "RequestUtils", _FakeRequestUtils)

    with pytest.raises(RuntimeError, match="sites.bin.*HTTP 503"):
        resource_module.ResourceHelper().download_files(
            [{"name": "sites.bin", "download_url": "https://third-party.example/resources.v3/sites.bin", "size": 6}],
            tmp_path,
        )

    assert len(calls) == 3
    assert all(call[1]["headers"] is None for call in calls)


def test_manifest_fallback_failure_preserves_primary_error(monkeypatch, resource_settings):
    """
    公开清单与 Contents API 兜底均失败时，保留主路径错误原因并关闭失败响应。
    """
    resource_settings.update(GITHUB_HEADERS={"Authorization": "Bearer secret-token"})
    fallback_response = _response(502)
    responses = [_response(503), _response(503), _response(503), fallback_response]
    monkeypatch.setattr(
        resource_module.RequestUtils,
        "get_res",
        Mock(side_effect=lambda *_args, **_kwargs: responses.pop(0)),
    )

    with pytest.raises(RuntimeError, match="清单.*HTTP 503"):
        resource_module.ResourceHelper()._load_resource_info()

    fallback_response.close.assert_called_once()


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        (
            "https://raw.githubusercontent.com/jxxghp/MoviePilot-Resources/main/package.v3.json",
            "https://api.github.com/repos/jxxghp/MoviePilot-Resources/contents/package.v3.json?ref=main",
        ),
        (
            "http://raw.githubusercontent.com/jxxghp/MoviePilot-Resources/main/package.v3.json",
            None,
        ),
        ("https://raw.githubusercontent.com/jxxghp/MoviePilot-Resources/main", None),
        ("https://mirror.example/https://raw.githubusercontent.com/jxxghp/MoviePilot-Resources/main/package.v3.json", None),
    ],
)
def test_github_contents_api_url_only_accepts_https_raw_github(raw_url, expected):
    """
    仅允许将 HTTPS 的 raw.githubusercontent.com 文件地址映射为官方 Contents API 地址。
    """
    assert resource_module.ResourceHelper._github_contents_api_url(raw_url) == expected
