"""
验证种子过滤基准通过同一生产入口比较 Rust 和 Python 的筛选结果。
"""

import sys

import pytest

from app.adapters.system import rust as rust_accel
from app.domain.context import MediaInfo, TorrentInfo
from app.modules.filter import FilterModule
from scripts import benchmark_filter_torrents_rust as benchmark


def test_filter_benchmark_compares_both_engines(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    两轮测量按相同顺序保留原资源及其优先级，Python 对照结束后恢复加速开关。
    """
    monkeypatch.setattr(sys, "argv", [
        "benchmark_filter_torrents_rust.py", "--items", "6", "--loops", "1", "--repeats", "1",
    ])
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: True)
    original = FilterModule.filter_torrents
    runs = []

    def observe(
        module: FilterModule, rule_groups: list[str], torrent_list: list[TorrentInfo], mediainfo: MediaInfo,
    ) -> list[TorrentInfo]:
        """
        在下一轮重置优先级前记录本轮使用的引擎、资源下标和优先级。
        """
        matched = original(module, rule_groups, torrent_list, mediainfo)
        positions = {id(torrent): index for index, torrent in enumerate(torrent_list)}
        runs.append((rust_accel.is_enabled(), [(positions[id(item)], item.pri_order) for item in matched]))
        return matched

    monkeypatch.setattr(FilterModule, "filter_torrents", observe)
    assert benchmark.main() == 0
    expected = [(1, 100), (2, 100), (4, 100), (5, 100)]
    assert runs == [(True, expected), (False, expected)]
    assert rust_accel.is_enabled()
