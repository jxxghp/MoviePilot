"""
比较固定种子和规则下 Rust 与 Python 的完整过滤链路耗时。

基准通过规则替身隔离配置查询，重复采样前清除上轮写入的优先级。
"""
import argparse
import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.system import rust as rust_accel
from app.domain.context import MediaInfo, TorrentInfo
from app.modules.filter import FilterModule


class StaticRuleHelper:
    """
    为基准测试提供固定规则组，避免系统配置和数据库访问影响过滤链路测量。
    """

    def __init__(self, groups):
        """
        保存固定规则组，供重复采样沿用同一输入。
        """
        self._groups = groups

    # 保留真实规则查询签名，固定样本不需要根据媒体信息选择规则。
    def get_rule_group_by_media(self, media=None, group_names=None):  # noqa: ARG002
        """
        按规则名返回固定规则组。
        """
        if not group_names:
            return self._groups
        return [group for group in self._groups if group.name in group_names]


def build_module() -> FilterModule:
    """
    构造覆盖正则、标签、站点字段、促销、做种数、发布时间和 size_range 的过滤模块。
    """
    module = FilterModule()
    module.rulehelper = StaticRuleHelper(
        [
            SimpleNamespace(name="quality", rule_string="(HDR | DV) & !BLU > WEBDL & FREE"),
            SimpleNamespace(name="site", rule_string="LABEL & SITE & SIZE & SEED & PUB & TMDB"),
        ]
    )
    module.rule_set = {
        "HDR": {"include": r"[\s.]+HDR[\s.]+|HDR10|HDR10\+"},
        "DV": {"include": r"DOVI|Dolby[\s.]+Vision"},
        "BLU": {
            "include": [r"\bBlu-?Ray\b"],
            "exclude": [r"(?<!WEB-|HDTV)RIP"],
        },
        "WEBDL": {"include": r"WEB-?DL|WEB-?RIP"},
        "FREE": {"downloadvolumefactor": 0},
        "LABEL": {"include": "官方", "match": ["labels"]},
        "SITE": {"include": "Alpha|Beta", "match": ["site_name"]},
        "SIZE": {"size_range": "100-500"},
        "SEED": {"seeders": "5"},
        "PUB": {"publish_time": "0-2880"},
        "TMDB": {"tmdb": {"original_language": "zh,cn"}},
    }
    return module


def build_torrents(count: int) -> list[TorrentInfo]:
    """
    构造稳定的种子列表，让匹配和不匹配路径都进入完整过滤逻辑。
    """
    pubdate = (datetime.now() - timedelta(minutes=90)).strftime("%Y-%m-%d %H:%M:%S")
    torrents = []
    for index in range(count):
        matched = index % 3 != 0
        title = f"Example Show S01E{index % 12 + 1:02d}-E{index % 12 + 2:02d} 1080p WEB-DL HDR10"
        if not matched:
            title = f"Example Show S01E{index % 12 + 1:02d} 1080p BluRay HDR"
        torrents.append(
            TorrentInfo(
                site_name="Alpha" if index % 2 else "Beta",
                title=title,
                description="简繁中字",
                labels=["官方"] if matched else ["转载"],
                size=(700 if matched else 2400) * 1024 * 1024,
                seeders=20 if matched else 1,
                downloadvolumefactor=0 if matched else 1,
                pubdate=pubdate,
            )
        )
    return torrents


def build_mediainfo() -> MediaInfo:
    """
    构造命中 TMDB 规则的媒体信息。
    """
    mediainfo = MediaInfo()
    mediainfo.original_language = "zh"
    return mediainfo


def reset_priority(torrents: list[TorrentInfo]) -> None:
    """
    清理上一轮过滤写入的优先级，避免重复测量间互相影响。
    """
    for torrent in torrents:
        torrent.pri_order = 0


def measure(
    module: FilterModule, torrents: list[TorrentInfo], mediainfo: MediaInfo, loops: int, repeats: int,
) -> tuple[float, int]:
    """
    通过生产入口测量两组规则依次过滤的耗时，每次调用前清除上一轮优先级。

    :param loops: 每轮连续过滤的次数
    :param repeats: 独立采样轮数
    :return: 每次过滤的耗时中位数（毫秒）和最后一次保留的种子数
    """
    samples = []
    filtered_count = 0
    rule_groups = ["quality", "site"]
    for _ in range(repeats):
        start = time.perf_counter()
        for _ in range(loops):
            reset_priority(torrents)
            filtered_count = len(module.filter_torrents(
                rule_groups=rule_groups, torrent_list=torrents, mediainfo=mediainfo,
            ))
        samples.append((time.perf_counter() - start) * 1000 / loops)
    return statistics.median(samples), filtered_count


def parse_args():
    """
    解析命令行参数。
    """
    parser = argparse.ArgumentParser(description="Benchmark FilterModule.filter_torrents Rust entry")
    parser.add_argument("--items", type=int, default=2000, help="Torrent count per loop")
    parser.add_argument("--loops", type=int, default=20, help="Loops per repeat")
    parser.add_argument("--repeats", type=int, default=5, help="Repeat count")
    return parser.parse_args()


def main() -> int:
    """
    比较 Rust 与 Python 过滤链路，计时区间外切换并恢复加速开关。
    """
    args = parse_args()
    module = build_module()
    torrents = build_torrents(args.items)
    mediainfo = build_mediainfo()

    rust_ms, rust_count = measure(module, torrents, mediainfo, args.loops, args.repeats)
    with patch.object(rust_accel, "is_enabled", lambda: False):
        python_ms, python_count = measure(module, torrents, mediainfo, args.loops, args.repeats)
    speedup = python_ms / rust_ms if rust_ms else 0

    print(f"items_per_loop={len(torrents)} loops={args.loops} repeats={args.repeats}")
    print(f"rust_items={rust_count} python_items={python_count}")
    print(f"rust_chain_ms_per_loop={rust_ms:.3f}")
    print(f"python_chain_ms_per_loop={python_ms:.3f}")
    print(f"speedup={speedup:.2f}x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
