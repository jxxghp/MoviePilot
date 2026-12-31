"""
保留 PlaybackTime 1.0.0 已发布的管理员依赖入口，按需加载 Web 身份校验。
"""

from importlib import import_module
from typing import Any

_EXPORTS = {
    "PlaybackAdmin": "app.sdk.playback_admin.access",
    "require_playback_admin": "app.sdk.playback_admin.access",
}

__all__ = ["PlaybackAdmin", "require_playback_admin"]


def __getattr__(name: str) -> Any:
    """
    只解析明确公开的身份类型和 FastAPI 依赖。

    :param name: 插件请求的公开名称
    :return: 与实际依赖声明相同的对象
    :raises AttributeError: 访问非公开名称
    """
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module(_EXPORTS[name]), name)
    globals()[name] = value
    return value
