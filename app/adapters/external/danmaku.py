"""
基于宿主 RequestUtils 的自定义弹弹play 兼容上游 HTTP 传输适配器。
"""

from __future__ import annotations

from tempfile import TemporaryFile
from typing import Any, Optional
from urllib.parse import urlsplit

from app.adapters.network.http import RequestUtils
from app.schemas.danmaku import DanmakuHttpResponse


class RequestUtilsDanmakuTransport:
    """
    通过宿主统一网络栈 ``RequestUtils`` 访问管理员配置的自定义弹幕服务。
    """

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: Optional[dict[str, Any]] = None,
        timeout: int = 10,
        proxies: Any = None,
        verify_tls: bool = True,
    ) -> DanmakuHttpResponse:
        """
        向上游弹幕 API 发送无 Cookie 隔离 HTTP 请求。

        :param method: HTTP 请求方法（GET 或 POST）
        :param url: 完整目标地址
        :param headers: 弹幕服务专用请求头
        :param json_body: 可选 JSON 请求体
        :param timeout: 请求超时时间（秒）
        :param proxies: 可选代理配置
        :param verify_tls: 是否校验 HTTPS 证书
        :return: 统一响应对象
        :raises RuntimeError: 上游无响应或连接失败时
        """
        client = RequestUtils(
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            accept_type=headers.get("Accept"),
            content_type="application/json" if json_body is not None else None,
        )
        if method.upper() == "GET" and "/api/v2/comment/" in urlsplit(url).path:
            return self._comments(client, url, verify_tls)
        if method.upper() == "POST":
            res = client.post_res(url=url, json=json_body, verify=verify_tls)
        else:
            res = client.get_res(url=url, verify=verify_tls)
        if res is None:
            raise RuntimeError("上游弹幕服务无响应")
        return DanmakuHttpResponse(
            status_code=int(res.status_code),
            content=bytes(res.content or b""),
            content_type=str(res.headers.get("Content-Type") or ""),
        )

    @staticmethod
    def _comments(client: RequestUtils, url: str, verify: bool) -> DanmakuHttpResponse:
        """
        按解压后实际字节计费，超限、网络中断和非成功状态都及时关闭上游连接。
        """
        with client.get_stream(url=url, verify=verify) as response:
            if response is None:
                raise RuntimeError("上游弹幕服务无响应")
            if response.status_code != 200:
                return DanmakuHttpResponse(response.status_code, b"")
            stream = TemporaryFile()
            try:
                for chunk in response.iter_content(chunk_size=65536):
                    if stream.tell() + len(chunk) > 32 * 1024 * 1024:
                        raise ValueError("上游弹幕响应体积超出安全上限")
                    stream.write(chunk)
                stream.seek(0)
                return DanmakuHttpResponse(200, b"", response.headers.get("Content-Type") or "", stream)
            except BaseException:
                stream.close()
                raise
