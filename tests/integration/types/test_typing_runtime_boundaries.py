"""
覆盖类型收敛过程中明确化的外部响应、可选资源及动态模块边界。
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from app.adapters.network import doh
from app.adapters.system.fsproxy import FileSystemProxy
from app.chain.anilist import AniListChain
from app.modules.bangumi import BangumiModule


@pytest.mark.parametrize(("answer", "expected"), [
    (None, None), ([], None), ([None], None), ([{"type": 1, "data": 123}], None),
    ([{"data": "203.0.113.7"}], None),
    ([{"type": 1, "data": "203.0.113.7"}], "203.0.113.7"),
])
def test_doh_json_only_accepts_text_address(answer, expected, monkeypatch):
    """
    DNS JSON 缺少答案、没有 A 记录或返回错误类型时视为未解析，合法 A 记录地址原样返回。
    """
    response = MagicMock(status=200)
    response.read.return_value = json.dumps({"Answer": answer}).encode()
    response.__enter__.return_value = response
    request = Mock(return_value=response)
    monkeypatch.setattr(doh.urllib.request, "urlopen", request)
    assert doh.doh_query_json("resolver.test", "example.test") == expected
    assert request.call_count == 1


@pytest.mark.parametrize("operation", ["request", "stream", "read"])
def test_fsproxy_without_worker_fails_before_pipe_access(operation, monkeypatch):
    """
    代理没有进程或标准管道时报告通信错误，不能把缺失资源当作成功结果。
    """
    proxy = FileSystemProxy()
    monkeypatch.setattr(proxy, "_ensure_worker", Mock())
    with pytest.raises(BrokenPipeError, match="进程未启动"):
        if operation == "request":
            proxy._request("stat", {"path": "/unused"})
        elif operation == "stream":
            proxy._request_stream({}, None, None)
        else:
            proxy._read_line()
    proxy.close()


def test_fsproxy_worker_without_pipe_is_closed(monkeypatch):
    """
    子进程创建成功但管道缺失时立即收尾，不留下不可用的代理进程。
    """
    process = Mock(stdin=None, stdout=None)
    proxy = FileSystemProxy()
    shutdown = Mock()
    monkeypatch.setattr(proxy, "_shutdown", shutdown)
    monkeypatch.setattr("app.adapters.system.fsproxy.subprocess.Popen", Mock(return_value=process))
    with pytest.raises(BrokenPipeError, match="管道创建失败"):
        proxy._ensure_worker()
    assert shutdown.call_count == 2


@pytest.mark.parametrize("result", [None, [], {"id": 1}])
def test_anilist_detail_requires_object_response(result, monkeypatch):
    """
    动态模块详情只接受字典，错误列表与空响应不会被投影成媒体详情。
    """
    chain = AniListChain()
    monkeypatch.setattr(chain, "run_module", Mock(return_value=result))
    monkeypatch.setattr(chain, "async_run_module", AsyncMock(return_value=result))
    expected = result if isinstance(result, dict) else None
    assert chain.info(1) == expected
    assert asyncio.run(chain.async_info(1)) == expected


def test_bangumi_uninitialized_dependencies_report_lifecycle_error(monkeypatch):
    """
    未激活的 Bangumi 客户端与刮削器返回生命周期错误，不触发外部调用。
    """
    module = object.__new__(BangumiModule)
    monkeypatch.setattr(module, "bangumiapi", None)
    monkeypatch.setattr(module, "scraper", None)
    with pytest.raises(RuntimeError, match="尚未初始化"):
        module._require_api()
    with pytest.raises(RuntimeError, match="尚未初始化"):
        module._require_scraper()
