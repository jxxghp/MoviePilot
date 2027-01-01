"""
请求客户端 IP 上下文：由入站 HTTP 请求绑定，供需要向外部服务声明来源地址的出站调用读取。
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_MAX_CLIENT_IP_LENGTH = 64

_CURRENT_CLIENT_IP: ContextVar[str | None] = ContextVar(
    "moviepilot_client_ip",
    default=None,
)


def normalize_client_ip(raw: str | None) -> str | None:
    """
    清洗客户端 IP 文本：去除控制字符、折叠空白并限制长度。

    :param raw: 原始客户端地址文本
    :return: 清洗后的单行文本；空值返回 None
    """
    if not isinstance(raw, str):
        return None
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return None
    return cleaned[:_MAX_CLIENT_IP_LENGTH]


def get_client_ip(default: str | None = None) -> str | None:
    """
    返回当前请求上下文绑定的客户端 IP。

    :param default: 上下文没有绑定客户端 IP 时返回的默认值
    :return: 客户端 IP 或默认值
    """
    return _CURRENT_CLIENT_IP.get() or default


def set_client_ip(client_ip: str) -> Token[str | None]:
    """
    绑定当前请求的客户端 IP，并返回供调用方精确恢复的 token。
    """
    return _CURRENT_CLIENT_IP.set(client_ip)


def reset_client_ip(token: Token[str | None]) -> None:
    """
    恢复绑定客户端 IP 之前的上下文。
    """
    _CURRENT_CLIENT_IP.reset(token)


@contextmanager
def client_ip_scope(client_ip: str | None) -> Iterator[str | None]:
    """
    在当前异步或同步任务作用域内绑定客户端 IP，并在退出时恢复。
    """
    if not client_ip:
        yield None
        return
    token = set_client_ip(client_ip)
    try:
        yield client_ip
    finally:
        reset_client_ip(token)
