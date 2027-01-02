"""
存储下载响应的客户端断连处理测试。
"""

import asyncio

import pytest
from starlette.requests import ClientDisconnect

from app.api.endpoints.storage import DisconnectAwareFileResponse


def test_disconnect_aware_file_response_stops_sending_after_disconnect(tmp_path):
    """
    客户端在响应头后断开时，响应不应继续读取并发送整个文件。
    """
    file_path = tmp_path / "large.bin"
    file_path.write_bytes(b"x" * (256 * 1024))
    response = DisconnectAwareFileResponse(path=file_path)
    response_started = asyncio.Event()
    messages = []

    async def receive():
        await response_started.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.start":
            response_started.set()

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/storage/download",
        "headers": [],
    }

    with pytest.raises(ClientDisconnect):
        asyncio.run(response(scope, receive, send))

    sent_bytes = sum(len(message.get("body", b"")) for message in messages)
    assert messages[0]["type"] == "http.response.start"
    assert sent_bytes < file_path.stat().st_size
    assert not any(message.get("more_body") is False for message in messages)
