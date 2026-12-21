"""
验证剧集编号压缩的边界行为。
"""

import pytest

from app.domain.episode import compact_numbers, format_ranges


def test_compact_numbers_returns_empty_for_empty_list():
    """
    空列表返回空字符串，不越界。
    """
    assert compact_numbers([]) == ""


@pytest.mark.parametrize(
    ("numbers", "expected"),
    [
        ([1], "1"),
        ([1, 2, 3], "1-3"),
        ([1, 3], "1,3"),
        ([3, 1, 2], "1-3"),
    ],
)
def test_compact_numbers_compacts_ranges(numbers, expected):
    """
    连续编号压缩为区间，非连续编号用逗号分隔。
    """
    assert compact_numbers(numbers) == expected


def test_format_ranges_returns_empty_for_empty_list():
    """
    同类函数对空列表返回空字符串。
    """
    assert format_ranges([]) == ""
