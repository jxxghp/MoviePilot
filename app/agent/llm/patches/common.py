"""
模型补丁共用的名称、端点和目录数值校验。
"""

from typing import Any
from urllib.parse import urlsplit


def normalize_model_name(model_name: str | None) -> str:
    """
    统一清理模型名称，便于按模型族做能力映射。
    """
    return (model_name or "").strip().lower()


def matches_endpoint_host(base_url: str | None, expected_host: str) -> bool:
    """
    严格匹配官方 API 主机，避免向兼容端点发送供应商专属参数。
    """
    try:
        return (urlsplit(str(base_url or "")).hostname or "").lower() == expected_host
    except ValueError:
        return False


def positive_token_limit(value: Any) -> int | None:
    """
    只接受可直接作为模型窗口上限的正整数。
    """
    return value if type(value) is int and value > 0 else None
