"""
提供业务能力的即时运行配置门禁，不修改用户已保存的数据。
"""

from app.runtime.settings import get_runtime_setting


def music_enabled() -> bool:
    """
    读取全局音乐开关，兼容尚未声明该配置的旧宿主。
    """
    return get_runtime_setting("MUSIC_ENABLE", True) is not False


def music_site_access_enabled() -> bool:
    """
    音乐开启或显式保留站点访问时放行，旧配置仍沿用音乐总开关。

    :return: 当前配置是否允许访问纯音乐站点，不影响音乐业务门禁
    """
    return music_enabled() or get_runtime_setting("MUSIC_SITE_ACCESS_ENABLE", False) is True


def media_enabled(media_type: object) -> bool:
    """
    判断媒体类型是否可运行，关闭音乐时影视及未指定类型仍保持可用。

    :param media_type: 媒体类型枚举或其公开字符串
    :return: 当前配置是否允许该媒体类型
    """
    return getattr(media_type, "value", media_type) not in ("music", "音乐") or music_enabled()
