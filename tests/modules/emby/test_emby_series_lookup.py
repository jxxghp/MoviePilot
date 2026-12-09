"""
验证 Emby 按名称查找剧集标识时只使用当前用户可见的条目。
"""

from unittest.mock import patch

from app.modules.emby.emby import Emby

_SERIES_NAME = "你好，我是警察"
_HIDDEN_SERIES = {"Id": "114932", "Name": _SERIES_NAME, "ProductionYear": 2026}
_VISIBLE_SERIES = {"Id": "114947", "Name": _SERIES_NAME, "ProductionYear": 2026}


class _FakeResponse:
    """
    提供 Emby 条目列表接口响应的最小封装。
    """

    def __init__(self, items: list[dict]):
        """
        保存模拟接口返回的条目列表。

        :param items: 接口返回的条目
        """
        self._items = items
        self.status_code = 200

    def json(self) -> dict:
        """
        返回测试预置的响应体。

        :return: 包含条目列表的响应体
        """
        return {"Items": self._items}

    def close(self) -> None:
        """
        保留响应释放接缝，测试替身不持有网络资源。
        """


def _fake_get_res(url: str, params: dict) -> _FakeResponse:
    """
    模拟同一台 Emby 上两份同名剧集分属不同媒体库的搜索结果。

    全局搜索返回两份条目，且当前用户不可见的条目在前；按用户搜索只返回可见条目。

    :param url: 请求地址
    :param params: 请求参数
    :return: 对应接口的模拟响应
    """
    if url == "http://emby.local/emby/Users/strm-user/Items":
        return _FakeResponse([_VISIBLE_SERIES])
    if url == "http://emby.local/emby/Items":
        return _FakeResponse([_HIDDEN_SERIES, _VISIBLE_SERIES])
    raise AssertionError(f"未预期的请求地址：{url}")


def _build_emby(user: str | None) -> Emby:
    """
    构造绕过真实连接的 Emby 实例。

    :param user: 当前实例使用的 Emby 用户标识
    :return: 仅包含查询所需配置的 Emby 实例
    """
    emby = Emby.__new__(Emby)
    emby._host = "http://emby.local/"
    emby._apikey = "api-key"
    emby.user = user
    return emby


def test_series_lookup_returns_series_visible_to_user() -> None:
    """
    同名剧集分属不同媒体库时，应返回当前用户可见的条目，而不是全局搜索的首个结果。
    """
    emby = _build_emby("strm-user")

    with patch("app.modules.emby.emby.RequestUtils") as request_utils:
        request_utils.return_value.get_res.side_effect = _fake_get_res
        series_id = emby._Emby__get_emby_series_id_by_name(_SERIES_NAME, 2026)

    assert series_id == "114947"


def test_series_lookup_without_user_keeps_global_search() -> None:
    """
    未解析到 Emby 用户时，仍使用全局搜索。
    """
    emby = _build_emby(None)

    with patch("app.modules.emby.emby.RequestUtils") as request_utils:
        request_utils.return_value.get_res.side_effect = _fake_get_res
        series_id = emby._Emby__get_emby_series_id_by_name(_SERIES_NAME, 2026)

    assert series_id == "114932"
