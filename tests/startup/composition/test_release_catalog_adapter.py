"""
GitHub Release 目录适配器的重试与缓存测试。
"""

from types import SimpleNamespace

import pytest

from app.startup.composition import system as system_composition


class _FakeResponse:
    """
    最小响应替身：只带状态码、响应头与 json 解析。
    """

    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


class _FakeClock:
    """
    可手动推进的单调时钟。
    """

    def __init__(self):
        self.now = 0.0


def _install_request_utils(monkeypatch, responses):
    """
    把 AsyncRequestUtils 换成按序返回预设结果的替身，并记录 get_res 调用。
    """
    queue = list(responses)
    calls = []

    class _Client:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def get_res(self, url):
            calls.append({"url": url, "kwargs": self.kwargs})
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

    monkeypatch.setattr(system_composition, "AsyncRequestUtils", _Client)
    return calls


def _install_sleep(monkeypatch):
    """
    收集退避等待时间，但不真的 sleep。
    """
    delays = []

    async def _sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(system_composition.asyncio, "sleep", _sleep)
    return delays


def _install_clock(monkeypatch):
    """
    用可推进的时钟替换 time.monotonic。
    """
    clock = _FakeClock()
    monkeypatch.setattr(system_composition.time, "monotonic", lambda: clock.now)
    return clock


def _adapter():
    return system_composition._ReleaseCatalogAdapter(
        settings=SimpleNamespace(get=lambda _key: None)
    )


@pytest.mark.asyncio
async def test_release_catalog_retries_transient_failures_then_succeeds(monkeypatch):
    """
    网络失败/5xx 会退避重试，成功即返回列表。
    """
    sleeps = _install_sleep(monkeypatch)
    calls = _install_request_utils(
        monkeypatch,
        [None, _FakeResponse(500), _FakeResponse(200, [{"tag_name": "v3.9.0"}, {"tag_name": "lite-v3.0.1"}])],
    )

    assert await _adapter().list() == [{"tag_name": "v3.0.1"}]
    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]


@pytest.mark.asyncio
async def test_release_catalog_does_not_retry_404(monkeypatch):
    """
    404 属于确定失败，不重试。
    """
    sleeps = _install_sleep(monkeypatch)
    calls = _install_request_utils(monkeypatch, [_FakeResponse(404)])

    assert await _adapter().list() is None
    assert len(calls) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_release_catalog_returns_none_after_three_failed_attempts(monkeypatch):
    """
    连续三次失败后返回空值。
    """
    sleeps = _install_sleep(monkeypatch)
    calls = _install_request_utils(monkeypatch, [None, None, None])

    assert await _adapter().list() is None
    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]


@pytest.mark.asyncio
async def test_release_catalog_caches_success_for_ttl(monkeypatch):
    """
    成功结果在 300 秒内复用，不再请求 GitHub。
    """
    _install_sleep(monkeypatch)
    clock = _install_clock(monkeypatch)
    calls = _install_request_utils(
        monkeypatch,
        [
            _FakeResponse(200, [{"tag_name": "lite-v3.0.1"}]),
            _FakeResponse(200, [{"tag_name": "lite-v3.0.2"}]),
        ],
    )
    adapter = _adapter()

    assert await adapter.list() == [{"tag_name": "v3.0.1"}]
    clock.now = 299.0
    assert await adapter.list() == [{"tag_name": "v3.0.1"}]
    assert len(calls) == 1

    clock.now = 301.0
    assert await adapter.list() == [{"tag_name": "v3.0.2"}]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_release_catalog_returns_stale_cache_within_an_hour(monkeypatch):
    """
    TTL 过期后请求失败，仍返回一小时内的旧缓存。
    """
    sleeps = _install_sleep(monkeypatch)
    clock = _install_clock(monkeypatch)
    _install_request_utils(
        monkeypatch,
        [_FakeResponse(200, [{"tag_name": "v3.9.0"}, {"tag_name": "lite-v3.0.1"}])] + [None, None, None],
    )
    adapter = _adapter()

    assert await adapter.list() == [{"tag_name": "v3.0.1"}]
    clock.now = 301.0
    assert await adapter.list() == [{"tag_name": "v3.0.1"}]
    assert len(sleeps) == 2

    clock.now = 3601.0
    assert await adapter.list() is None


@pytest.mark.asyncio
async def test_release_catalog_returns_none_for_non_list_payload(monkeypatch):
    """
    200 且 JSON 不是列表时直接判失败，不重试。
    """
    sleeps = _install_sleep(monkeypatch)
    calls = _install_request_utils(monkeypatch, [_FakeResponse(200, {"message": "bad"})])

    assert await _adapter().list() is None
    assert len(calls) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_release_catalog_honours_retry_after_on_429(monkeypatch):
    """
    429 时按 Retry-After 放大等待时间后再重试。
    """
    sleeps = _install_sleep(monkeypatch)
    _install_request_utils(
        monkeypatch,
        [_FakeResponse(429, headers={"Retry-After": "7"}), _FakeResponse(200, [])],
    )

    assert await _adapter().list() == []
    assert sleeps == [7.0]


@pytest.mark.asyncio
async def test_versions_endpoint_reports_failure_message():
    """
    Release 列表读取失败时，/versions 返回带提示文案的失败响应。
    """
    from app.api.endpoints import system as system_endpoint

    async def _no_releases():
        return None

    runtime = SimpleNamespace(system=SimpleNamespace(releases=_no_releases))
    result = await system_endpoint.latest_version(_=None, runtime=runtime)

    assert result.success is False
    assert result.message == "获取 Release 列表失败，请稍后重试"


@pytest.mark.asyncio
async def test_versions_endpoint_returns_releases():
    """
    Release 列表读取成功时，/versions 照常返回数据。
    """
    from app.api.endpoints import system as system_endpoint

    async def _releases():
        return [{"tag_name": "v3.0.1"}]

    runtime = SimpleNamespace(system=SimpleNamespace(releases=_releases))
    result = await system_endpoint.latest_version(_=None, runtime=runtime)

    assert result.success is True
    assert result.data == [{"tag_name": "v3.0.1"}]
