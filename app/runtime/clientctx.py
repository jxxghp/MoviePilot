"""
请求客户端上下文：由入站 HTTP 请求绑定来源 IP 与客户端设备身份，
供需要向外部服务声明客户端信息的出站调用读取。
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Iterator

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_MAX_CLIENT_IP_LENGTH = 64
_MAX_CLIENT_FIELD_LENGTH = 64
_MAX_APP_VERSION_LENGTH = 32

_CURRENT_CLIENT_IP: ContextVar[str | None] = ContextVar(
    "moviepilot_client_ip",
    default=None,
)
_CURRENT_CLIENT_IDENTITY: ContextVar[ClientIdentity | None] = ContextVar(
    "moviepilot_client_identity",
    default=None,
)


@dataclass(frozen=True)
class ClientIdentity:
    """
    MP 客户端在请求头中声明的设备身份。

    :ivar client_id: 客户端匿名安装标识（x-mp-client-id）
    :ivar device_name: 客户端设备展示名（x-mp-device-name）
    :ivar platform: 客户端平台标识（x-mp-platform）
    :ivar app_version: 客户端版本号（x-mp-app-version）
    """

    client_id: str | None = None
    device_name: str | None = None
    platform: str | None = None
    app_version: str | None = None


def _normalize_client_text(raw: str | None, max_length: int) -> str | None:
    """
    清洗客户端文本：去除控制字符、折叠空白并限制长度。

    :param raw: 原始客户端文本
    :param max_length: 允许保留的最大字符数
    :return: 清洗后的单行文本；无效或空值返回 None
    """
    if not isinstance(raw, str):
        return None
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return None
    return cleaned[:max_length]


def normalize_client_ip(raw: str | None) -> str | None:
    """
    清洗客户端 IP 文本。

    :param raw: 原始客户端地址文本
    :return: 清洗后的单行文本；空值返回 None
    """
    return _normalize_client_text(raw, _MAX_CLIENT_IP_LENGTH)


def build_client_identity(
    *,
    client_id: str | None = None,
    device_name: str | None = None,
    platform: str | None = None,
    app_version: str | None = None,
) -> ClientIdentity | None:
    """
    归一化客户端声明的设备身份，全部字段为空时返回 None。

    :param client_id: 客户端匿名安装标识
    :param device_name: 客户端设备展示名
    :param platform: 客户端平台标识
    :param app_version: 客户端版本号
    :return: 归一化后的设备身份；无有效字段时返回 None
    """
    identity = ClientIdentity(
        client_id=_normalize_client_text(client_id, _MAX_CLIENT_FIELD_LENGTH),
        device_name=_normalize_client_text(device_name, _MAX_CLIENT_FIELD_LENGTH),
        platform=_normalize_client_text(platform, _MAX_CLIENT_FIELD_LENGTH),
        app_version=_normalize_client_text(app_version, _MAX_APP_VERSION_LENGTH),
    )
    if not (identity.client_id or identity.device_name or identity.platform or identity.app_version):
        return None
    return identity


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


def get_client_identity() -> ClientIdentity | None:
    """
    返回当前请求上下文绑定的客户端设备身份；未声明时返回 None。
    """
    return _CURRENT_CLIENT_IDENTITY.get()


def set_client_identity(identity: ClientIdentity) -> Token[ClientIdentity | None]:
    """
    绑定当前请求的客户端设备身份，并返回供调用方精确恢复的 token。
    """
    return _CURRENT_CLIENT_IDENTITY.set(identity)


def reset_client_identity(token: Token[ClientIdentity | None]) -> None:
    """
    恢复绑定客户端设备身份之前的上下文。
    """
    _CURRENT_CLIENT_IDENTITY.reset(token)


@contextmanager
def client_identity_scope(identity: ClientIdentity | None) -> Iterator[ClientIdentity | None]:
    """
    在当前异步或同步任务作用域内绑定客户端设备身份，并在退出时恢复。
    """
    if not identity:
        yield None
        return
    token = set_client_identity(identity)
    try:
        yield identity
    finally:
        reset_client_identity(token)
