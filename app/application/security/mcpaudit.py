"""
MCP 请求头归一化与运行时开关读取。

Lite 只需要在认证边界清洗调用方元数据并读取全局写权限开关，不创建 Agent 会话或
审计存储，因此本模块保持为无状态的安全辅助函数。
"""

from __future__ import annotations

import re

from app.runtime.settings import get_runtime_setting

MCP_CLIENT_ID_HEADER = "X-MCP-Client-Id"
MCP_SESSION_ID_HEADER = "Mcp-Session-Id"

_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._:@/-]{0,63}$")
_MCP_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_mcp_client_id(raw: str | None) -> str | None:
    """
    校验 MCP 客户端声明的稳定标识，拒绝控制字符和未声明的符号。

    :param raw: 请求头中的原始客户端标识
    :return: 合法标识；缺失或非法时返回 None
    """
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    return candidate if _CLIENT_ID_RE.fullmatch(candidate) else None


def sanitize_mcp_session_id(raw: str | None) -> str | None:
    """
    校验 MCP 会话标识，避免把任意文本带入响应或日志。

    :param raw: ``Mcp-Session-Id`` 请求头中的原始值
    :return: 合法会话标识；缺失或非法时返回 None
    """
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    return candidate if _MCP_SESSION_ID_RE.fullmatch(candidate) else None


def sanitize_mcp_label(raw: str | None, *, max_length: int = 64) -> str | None:
    """
    清洗日志和主体信息使用的单行标签。

    :param raw: 原始文本
    :param max_length: 清洗后的最大字符数
    :return: 去除控制字符和多余空白后的标签
    """
    if not isinstance(raw, str):
        return None
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned[:max_length] or None


def sanitize_user_agent(raw: str | None, *, max_length: int = 128) -> str | None:
    """
    清洗 HTTP User-Agent，防止换行污染日志字段。

    :param raw: User-Agent 原始值
    :param max_length: 最大保留字符数
    :return: 清洗后的 User-Agent
    """
    return sanitize_mcp_label(raw, max_length=max_length)


def sanitize_client_ip(raw: str | None) -> str | None:
    """
    清洗直连客户端地址，不信任代理转发头。

    :param raw: 直连客户端主机地址
    :return: 清洗后的地址
    """
    return sanitize_mcp_label(raw, max_length=64)


def get_api_token_label() -> str | None:
    """
    读取并清洗全局 API_TOKEN 的展示标签。

    :return: 已配置的标签；未配置时返回 None
    """
    raw = get_runtime_setting("API_TOKEN_LABEL", "")
    return sanitize_mcp_label(raw if isinstance(raw, str) else None)


def is_mcp_api_token_write_enabled() -> bool:
    """
    读取全局 API_TOKEN 的 MCP 写操作开关。

    :return: 允许写操作和敏感读取时返回 True
    """
    raw = get_runtime_setting("MCP_API_TOKEN_WRITE_ENABLE", True)
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(raw)


__all__ = [
    "MCP_CLIENT_ID_HEADER",
    "MCP_SESSION_ID_HEADER",
    "get_api_token_label",
    "is_mcp_api_token_write_enabled",
    "sanitize_client_ip",
    "sanitize_mcp_client_id",
    "sanitize_mcp_session_id",
    "sanitize_user_agent",
]
