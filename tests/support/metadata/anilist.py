"""
同步和异步 AniList 下载共用的分块响应替身，禁止真实网络访问。
"""

import json
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import Mock


def stream(payload: object, asynchronous: bool) -> Mock:
    """
    多次请求可独立读取相同数据，故意拆分 UTF-8 字符。
    """
    content = json.dumps(payload, ensure_ascii=False).encode()

    def chunks(chunk_size: int):
        """
        限制测试分块长度以验证跨块拼接。
        """
        size = min(chunk_size, 13)
        for start in range(0, len(content), size):
            yield content[start:start + size]

    async def async_chunks(chunk_size: int):
        """
        模拟异步 HTTP 客户端的响应流。
        """
        for chunk in chunks(chunk_size):
            yield chunk

    @contextmanager
    def sync_response(_url):
        """
        返回同步流式响应。
        """
        yield Mock(status_code=200, iter_content=chunks)

    @asynccontextmanager
    async def async_response(_url):
        """
        返回异步流式响应。
        """
        yield Mock(status_code=200, aiter_bytes=async_chunks)

    return Mock(side_effect=async_response if asynchronous else sync_response)
