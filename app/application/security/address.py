"""
原生通行密钥跨平台实例入口的确定性规范化，不读取配置或访问网络。
"""

import ipaddress
import re
from urllib.parse import quote, urlsplit

import idna


def _normalize_host(host: str) -> str:
    """
    使用非过渡 UTS46 和压缩 IPv6，与原生 URL 解析器保持同一主机身份。

    :param host: 不包含端口和 IPv6 方括号的主机名
    :return: 小写 ASCII 主机；IPv6 保留所需方括号
    :raises ValueError: 主机不是可用于固定实例入口的地址
    """
    if ":" in host:
        return f"[{ipaddress.IPv6Address(host).compressed}]"
    try:
        encoded: bytes = idna.encode(host, uts46=True)
        return encoded.decode("ascii").lower()
    except idna.IDNAError as error:
        raise ValueError("无效实例主机") from error


def _normalize_path(path: str) -> str:
    """
    编码 Unicode 并统一转义十六进制大小写，保留编码斜杠和路径边界。

    :param path: URI 原始路径
    :return: 按 URL 点段规则规范化、无尾斜线的 ASCII 路径
    :raises ValueError: 百分号转义不完整或含反斜线
    """
    if "\\" in path or re.search(r"%(?![0-9A-Fa-f]{2})", path):
        raise ValueError("无效实例路径")
    encoded = quote(path, safe="/!$&'()*+,;=:@-._~%")
    encoded = re.sub(r"%[0-9a-fA-F]{2}", lambda match: match.group().upper(), encoded)
    segments: list[str] = []
    for segment in encoded.split("/"):
        dots = segment.replace("%2E", ".")
        if dots == "..":
            if len(segments) > 1:
                segments.pop()
        elif dots != ".":
            segments.append(segment)
    return "/".join(segments).rstrip("/")


def normalize_native_instance_url(value: str) -> str:
    """
    生成后台、Swift 与 Rust 共同用于白名单和 MPN1 摘要的完整入口。

    :param value: 不含用户信息、查询串或片段的 HTTP(S) 实例地址
    :return: ASCII 主机与路径、非默认端口和部署子路径组成的规范地址
    :raises ValueError: 地址无法安全规范化
    """
    if not value or any(ord(character) < 33 or character.isspace() for character in value):
        raise ValueError("无效实例地址")
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or "?" in value or "#" in value or "\\" in value or "%" in parsed.hostname):
        raise ValueError("无效实例地址")
    host = _normalize_host(parsed.hostname)
    port = parsed.port
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("无效实例端口")
    default_port = 443 if parsed.scheme == "https" else 80
    authority = host if port in (None, default_port) else f"{host}:{port}"
    return f"{parsed.scheme}://{authority}{_normalize_path(parsed.path)}"
