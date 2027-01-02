"""
存储下载响应的客户端断连处理测试。
"""

import asyncio

import pytest
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect

from app.api.endpoints.storage import DisconnectAwareFileResponse


@pytest.mark.parametrize("headers", [[], [(b"range", b"bytes=0-131071")]])
def test_disconnect_aware_file_response_stops_sending_after_disconnect(tmp_path, headers):
    """
    客户端在响应头后断开时，响应不应继续读取并发送整个文件。
    """
    file_path = tmp_path / "large.bin"
    file_path.write_bytes(b"x" * (256 * 1024))
    cleaned = []
    response = DisconnectAwareFileResponse(path=file_path, background=BackgroundTask(cleaned.append, True))
    response_started = asyncio.Event()
    messages = []

    async def receive():
        """
        响应头发出后通知文件响应客户端已经断连。
        """
        await response_started.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        """
        记录已发送分块并允许断连监听器继续。
        """
        messages.append(message)
        if message["type"] == "http.response.start":
            response_started.set()

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/storage/download",
        "headers": headers,
    }

    with pytest.raises(ClientDisconnect):
        asyncio.run(response(scope, receive, send))

    sent_bytes = sum(len(message.get("body", b"")) for message in messages)
    assert messages[0]["type"] == "http.response.start"
    assert sent_bytes < file_path.stat().st_size
    assert not any(message.get("more_body") is False for message in messages)

    assert cleaned == [True]


@pytest.mark.parametrize("send_error", [False, True])
def test_disconnect_aware_file_response_always_runs_cleanup(tmp_path, send_error):
    """
    完整传输和发送异常都执行一次清理，并撤销本次响应的断连监听任务。
    """
    file_path = tmp_path / "file.bin"
    file_path.write_bytes(b"response")
    cleaned = []
    response = DisconnectAwareFileResponse(path=file_path, background=BackgroundTask(cleaned.append, True))
    watcher_stopped = asyncio.Event()

    async def receive():
        """
        持续等待断连，并在监听任务被取消时记录资源已释放。
        """
        try:
            await asyncio.Event().wait()
        finally:
            watcher_stopped.set()

    async def send(_message):
        """
        模拟一次调度后成功发送或连接写入失败。
        """
        await asyncio.sleep(0)
        if send_error:
            raise OSError("connection closed")

    async def exercise_response():
        """
        在响应调用结束后让取消请求完成，并核对监听器没有遗留。
        """
        scope = {"type": "http", "method": "GET", "path": "/download", "headers": []}
        if send_error:
            with pytest.raises(OSError, match="connection closed"):
                await response(scope, receive, send)
        else:
            await response(scope, receive, send)
        await asyncio.sleep(0)
        assert watcher_stopped.is_set()

    asyncio.run(exercise_response())
    assert cleaned == [True]
