"""
验证季集范围判断对字符串列表的归一化。
"""

from app.domain.meta.metabase import MetaBase


def test_is_in_season_accepts_string_list():
    """
    is_in_season 对字符串季列表也正确归一化判断，不因类型不匹配误判。
    """
    meta = MetaBase(title="测试")
    meta.begin_season = 1
    meta.end_season = 3
    assert meta.is_in_season([1, 2]) is True
    assert meta.is_in_season(["1", "2"]) is True
    assert meta.is_in_season(["1", "4"]) is False


def test_is_in_episode_accepts_string_list():
    """
    is_in_episode 对字符串集列表同样正确归一化判断。
    """
    meta = MetaBase(title="测试")
    meta.begin_episode = 1
    meta.end_episode = 3
    assert meta.is_in_episode([1, 2]) is True
    assert meta.is_in_episode(["1", "2"]) is True
    assert meta.is_in_episode(["1", "4"]) is False
