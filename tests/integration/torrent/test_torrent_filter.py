"""
验证种子过滤规则解析与候选筛选。
"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.adapters.system import rust as rust_accel
from app.application.rules import BUILTIN_RULE_SET, capture_filter_diagnostics
from app.application.torrent.download import TorrentHelper
from app.domain.context import MediaInfo, TorrentInfo
from app.modules.filter import FilterModule
from app.runtime.localization import LocaleHelper


class _RuleHelper:
    """
    过滤模块测试用的轻量规则仓库，避免依赖真实系统配置。
    """

    def __init__(self, groups):
        """
        保存测试规则组。
        """
        self._groups = groups

    # 保留被替换接口的参数签名，当前替身只返回预设规则。
    def get_rule_group_by_media(self, media=None, group_names=None):  # noqa: ARG002
        """
        按名称返回测试规则组。
        """
        if not group_names:
            return self._groups
        return [group for group in self._groups if group.name in group_names]


def _build_filter_module(rule_string: str, rule_set: dict) -> FilterModule:
    """
    构造绑定轻量规则仓库的过滤模块。
    """
    module = FilterModule()
    module.rulehelper = _RuleHelper(
        [SimpleNamespace(name="test", rule_string=rule_string)]
    )
    module.rule_set = rule_set
    return module


def test_filter_torrents_keeps_priority_and_boolean_rule_semantics():
    """
    过滤规则应保持优先级和布尔表达式语义。
    """
    module = _build_filter_module(
        rule_string="HDR & !BLU > DV",
        rule_set={
            "HDR": {"include": "HDR"},
            "DV": {"include": "DOVI"},
            "BLU": {"include": "BluRay"},
        },
    )
    torrents = [
        TorrentInfo(title="Movie HDR WEB-DL", description=""),
        TorrentInfo(title="Movie DOVI", description=""),
        TorrentInfo(title="Movie HDR BluRay", description=""),
    ]

    filtered = module.filter_torrents(rule_groups=["test"], torrent_list=torrents)

    assert torrents[:2] == filtered
    assert filtered[0].pri_order == 100
    assert filtered[1].pri_order == 99


def test_builtin_hdr_rule_matches_hdr_vivid_release():
    """
    内置 HDR 规则应覆盖 HDR Vivid 合并写法，保证订阅优先级规则可命中。
    """
    module = _build_filter_module(
        rule_string="HDR",
        rule_set=BUILTIN_RULE_SET,
    )
    torrent = TorrentInfo(title="Movie 2026 2160p WEB-DL HDRVivid H265", description="")

    filtered = module.filter_torrents(rule_groups=["test"], torrent_list=[torrent])

    assert [torrent] == filtered
    assert torrent.pri_order == 100


def test_builtin_cnsub_rule_ignores_trailing_file_size_unit():
    """
    内置 CNSUB 规则不应把标题末尾文件大小单位 GB 当成字幕标记。
    """
    module = _build_filter_module(
        rule_string="CNSUB",
        rule_set=BUILTIN_RULE_SET,
    )
    file_size_only = TorrentInfo(
        title="Movie 2026 1080p WEB-DL H264 AAC 39.23 GB",
        description="",
    )
    explicit_gb_subtitle = TorrentInfo(
        title="Movie 2026 1080p WEB-DL H264 AAC [GB]",
        description="",
    )

    with patch("app.modules.filter.rust_accel.is_enabled", return_value=False):
        filtered = module.filter_torrents(
            rule_groups=["test"],
            torrent_list=[file_size_only, explicit_gb_subtitle],
        )

    assert [explicit_gb_subtitle] == filtered
    assert explicit_gb_subtitle.pri_order == 100


def test_builtin_music_rules_assign_format_and_bitrate_priority():
    """
    内置音乐规则应允许格式和码率共同参与订阅洗版优先级。
    """
    module = _build_filter_module(
        rule_string="FLAC > BITRATE320",
        rule_set=BUILTIN_RULE_SET,
    )
    lossless = TorrentInfo(
        title="Artist Album FLAC 24bit 96kHz",
        description="",
    )
    lossy = TorrentInfo(
        title="Artist Album MP3 320kbps",
        description="",
    )

    filtered = module.filter_torrents(
        rule_groups=["test"],
        torrent_list=[lossless, lossy],
    )

    assert filtered == [lossless, lossy]
    assert lossless.pri_order == 100
    assert lossy.pri_order == 99


def test_filter_torrents_keeps_lazy_priority_level_parsing():
    """
    命中高优先级规则后不应解析低优先级坏规则。
    """
    module = _build_filter_module(
        rule_string="KEEP > (",
        rule_set={"KEEP": {"include": "Movie"}},
    )
    torrent = TorrentInfo(title="Movie", description="")

    filtered = module.filter_torrents(rule_groups=["test"], torrent_list=[torrent])

    assert [torrent] == filtered
    assert torrent.pri_order == 100


def test_unknown_rule_operator_has_no_match():
    """
    未识别的布尔运算符不应被当成命中的过滤规则。
    """
    module = _build_filter_module("KEEP", {"KEEP": {"include": "Movie"}})
    torrent = TorrentInfo(title="Movie", description="")

    result = module._FilterModule__match_group(
        torrent, ["KEEP", "xor", "KEEP"], None
    )

    assert result is None


def test_filter_torrents_keeps_sequential_rule_group_semantics():
    """
    多个规则组应按顺序逐轮过滤。
    """
    module = FilterModule()
    module.rulehelper = _RuleHelper(
        [
            SimpleNamespace(name="first", rule_string="HDR"),
            SimpleNamespace(name="second", rule_string="FREE"),
        ]
    )
    module.rule_set = {
        "HDR": {"include": "HDR"},
        "FREE": {"downloadvolumefactor": 0},
    }
    keep = TorrentInfo(title="Movie HDR WEB-DL", description="", downloadvolumefactor=0)
    drop = TorrentInfo(title="Movie HDR WEB-DL", description="", downloadvolumefactor=1)

    filtered = module.filter_torrents(rule_groups=["first", "second"], torrent_list=[keep, drop])

    assert [keep] == filtered
    assert keep.pri_order == 100


def test_filter_torrents_supports_full_rule_fields_in_rust_entry():
    """
    Rust 过滤入口应支持完整规则字段。
    """
    module = _build_filter_module(
        rule_string="TMDB & LABEL & SIZE & SEED & PUB & SITE",
        rule_set={
            "TMDB": {"tmdb": {"original_language": "zh,cn"}},
            "LABEL": {"include": "官方", "match": ["labels"]},
            "SIZE": {"size_range": "100-400"},
            "SEED": {"seeders": "5"},
            "PUB": {"publish_time": "0-120"},
            "SITE": {"include": "Alpha", "match": ["site_name"]},
        },
    )
    torrent = TorrentInfo(
        site_name="Alpha",
        title="Show S01E01-E02 1080p",
        description="",
        labels=["官方"],
        size=600 * 1024 * 1024,
        seeders=8,
        pubdate=(datetime.now() - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S"),
    )
    mediainfo = MediaInfo()
    mediainfo.original_language = "zh"

    filtered = module.filter_torrents(rule_groups=["test"], torrent_list=[torrent], mediainfo=mediainfo)

    assert [torrent] == filtered
    assert torrent.pri_order == 100


@pytest.mark.parametrize("accelerated", [False, True])
@pytest.mark.parametrize(
    ("field", "value", "numbers", "expected"),
    [
        ("seeders", "1-10", [0, 1, 5, 10, 11], [1, 5, 10]),
        ("seeders", "0-0", [0, 1, 5], [0]),
        ("size_range", "500", [499, 500, 501], [500, 501]),
    ],
)
def test_numeric_ranges_match_the_same_boundaries_with_rust_enabled_or_disabled(
    monkeypatch,
    accelerated,
    field,
    value,
    numbers,
    expected,
):
    """
    做种人数区间和体积单值下限在 Rust 开关两种状态下使用相同闭边界。
    """
    module = _build_filter_module("A", {"A": {field: value}})
    torrents = [
        TorrentInfo(title="Movie", description="", seeders=number, size=number * 1024 * 1024) for number in numbers
    ]
    monkeypatch.setattr("app.modules.filter.rust_accel.is_enabled", lambda: accelerated)
    with patch("app.modules.filter.rust_accel.filter_torrents", wraps=rust_accel.filter_torrents) as rust_filter:
        filtered = module.filter_torrents(rule_groups=["test"], torrent_list=torrents)

    assert [
        torrent.seeders if field == "seeders" else torrent.size // (1024 * 1024) for torrent in filtered
    ] == expected
    rust_filter.assert_called_once()


def test_single_size_keeps_native_filter_with_unused_seeder_range(monkeypatch):
    """
    未选中的人数区间不影响原生过滤，单值大小兼容转换也不改写共享规则。
    """
    rules = {"4K": {"size_range": " 1.5 "}, "B": {"seeders": "1-10"}}
    module = _build_filter_module("4K", rules)
    torrents = [TorrentInfo(title="Movie", size=size) for size in (1572863, 1572864)]
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: True)
    with patch.object(module, "_FilterModule__filter_torrents_with_python") as fallback:
        filtered = module.filter_torrents(rule_groups=["test"], torrent_list=torrents)
    fallback.assert_not_called()
    assert filtered == torrents[1:]
    assert rules["4K"]["size_range"] == " 1.5 "


def test_legacy_rust_preserves_priorities_for_negated_seeder_range(monkeypatch):
    """
    旧扩展无法识别区间时，整条表达式按 Python 的取反和优先级语义求值。
    """
    module = _build_filter_module("!A > A", {"A": {"seeders": "1 - 10"}})
    torrents = [TorrentInfo(title="Movie", seeders=count) for count in (0, 1, 10, 11)]
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: True)
    monkeypatch.setattr(rust_accel, "_supports_seeder_ranges", lambda: False)
    filtered = module.filter_torrents(rule_groups=["test"], torrent_list=torrents)
    assert [torrent.pri_order for torrent in filtered] == [100, 99, 99, 100]


def test_integer_seeders_keeps_rust_fast_path_when_enabled(monkeypatch):
    """
    Rust 支持的做种人数下限仍走原生加速路径。
    """
    assert rust_accel.is_available()
    module = _build_filter_module("A", {"A": {"seeders": "5"}})
    torrents = [
        TorrentInfo(title="Movie", description="", seeders=4),
        TorrentInfo(title="Movie", description="", seeders=5),
        TorrentInfo(title="Movie", description="", seeders=10),
    ]
    monkeypatch.setattr("app.modules.filter.rust_accel.is_enabled", lambda: True)
    with patch("app.modules.filter.rust_accel.filter_torrents", wraps=rust_accel.filter_torrents) as rust_filter:
        filtered = module.filter_torrents(rule_groups=["test"], torrent_list=torrents)

    assert [torrent.seeders for torrent in filtered] == [5, 10]
    rust_filter.assert_called_once()


@pytest.mark.parametrize("accelerated", [False, True], ids=["python", "rust"])
def test_numeric_rule_trace_reports_seeders_range_boundaries(
    monkeypatch: pytest.MonkeyPatch, accelerated: bool,
) -> None:
    """
    逐档测试按含边界人数范围给出与实际过滤一致的状态和原因。

    :param monkeypatch: 限定本次测试使用的加速开关
    :param accelerated: 是否优先使用原生引擎
    """
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: accelerated)
    module = _build_filter_module("A", {"A": {"seeders": "1-10"}})
    torrents = [TorrentInfo(title="Movie", description="", seeders=count) for count in (0, 1, 10, 11)]
    with capture_filter_diagnostics() as diagnostics:
        matched = module.filter_torrents(["test"], torrents, MediaInfo())
    assert [(torrent.seeders, torrent.pri_order) for torrent in matched] == [(1, 100), (10, 100)]
    assert diagnostics is not None and diagnostics.completed
    # 只支持人数区间的旧扩展仍以原生结果为准。更早的扩展不支持区间，由 Python 回退并提供原因。
    native_ranges = accelerated and rust_accel._supports_seeder_ranges()
    if native_ranges and not getattr(rust_accel._moviepilot_rust, "SUPPORTS_FILTER_LEVELS", False):
        assert diagnostics.levels == []
        return
    below, above = "做种人数不足", "做种人数超过上限"
    assert diagnostics.levels == [
        (0, 0, 1, False, [("A", below)]),
        (1, 0, 1, True, [("A", "命中")]),
        (2, 0, 1, True, [("A", "命中")]),
        (3, 0, 1, False, [("A", above)]),
    ]
    assert LocaleHelper.translate_text(below, locale="en-US") == "has too few seeders"
    assert LocaleHelper.translate_text(above, locale="en-US") == "exceeds the maximum seeder count"


def test_filter_torrents_uses_rust_entry_without_python_match_fallback():
    """
    Rust 返回旧格式结果时应保持兼容，并且不进入 Python 过滤兜底。
    """
    module = _build_filter_module(
        rule_string="KEEP",
        rule_set={"KEEP": {"include": "Movie"}},
    )

    def fail_python_fallback(*_args, **_kwargs):
        """
        如果入口仍调用旧 Python 私有匹配逻辑，测试应立即失败。
        """
        raise AssertionError("Python fallback should not be called")

    module._FilterModule__filter_torrents = fail_python_fallback

    with patch("app.modules.filter.rust_accel.is_enabled", return_value=True), \
            patch("app.modules.filter.rust_accel.filter_torrents", return_value=[(0, 100)]):
        filtered = module.filter_torrents(
            rule_groups=["test"],
            torrent_list=[TorrentInfo(title="Movie", description="")],
        )

    assert len(filtered) == 1


def test_filter_torrents_logs_rust_trace_details():
    """
    Rust trace 返回的规则明细应写入过滤模块 debug 日志。
    """
    module = _build_filter_module(
        rule_string="KEEP",
        rule_set={"KEEP": {"include": "Movie"}},
    )

    with patch("app.modules.filter.rust_accel.filter_torrents",
               return_value=([(0, 100)], ["种子 Alpha - Movie 优先级为 1"])) as rust_filter, \
            patch("app.modules.filter.logger.debug") as log_debug:
        filtered = module.filter_torrents(
            rule_groups=["test"],
            torrent_list=[TorrentInfo(site_name="Alpha", title="Movie", description="")],
        )

    assert len(filtered) == 1
    rust_filter.assert_called_once()
    log_debug.assert_called_with("种子 Alpha - Movie 优先级为 1")


def test_rust_accel_filter_torrents_uses_trace_entry_when_debug_enabled():
    """
    debug 日志启用时 Rust 包装层应调用 trace 入口并返回规则明细。
    """

    class FakeRustExtension:
        """
        提供过滤入口的测试 Rust 扩展替身。
        """

        def is_available(self):
            """
            声明扩展可用。
            """
            return True

        def filter_torrents_with_trace_fast(self, *_args):
            """
            返回带调试日志的过滤结果。
            """
            return [(0, 100)], ["trace"]

        def filter_torrents_fast(self, *_args):
            """
            普通入口不应在本用例中被调用。
            """
            raise AssertionError("trace entry should be used")

    with patch.object(rust_accel, "_moviepilot_rust", FakeRustExtension()), \
            patch.object(rust_accel, "is_debug_log_enabled", return_value=True):
        result = rust_accel.filter_torrents([], [], {})

    assert result == ([(0, 100)], ["trace"])


def test_rust_accel_filter_torrents_keeps_fast_entry_without_debug():
    """
    debug 日志关闭时 Rust 包装层应继续调用原高速入口。
    """

    class FakeRustExtension:
        """
        提供过滤入口的测试 Rust 扩展替身。
        """

        def is_available(self):
            """
            声明扩展可用。
            """
            return True

        def filter_torrents_with_trace_fast(self, *_args):
            """
            trace 入口不应在本用例中被调用。
            """
            raise AssertionError("fast entry should be used")

        def filter_torrents_fast(self, *_args):
            """
            返回普通过滤结果。
            """
            return [(0, 100)]

    with patch.object(rust_accel, "_moviepilot_rust", FakeRustExtension()), \
            patch.object(rust_accel, "is_debug_log_enabled", return_value=False):
        result = rust_accel.filter_torrents([], [], {})

    assert result == ([(0, 100)], [])


def test_filter_torrents_uses_python_fallback_when_rust_disabled():
    """
    Rust 加速关闭时应使用 Python 过滤路径，并保留规则优先级语义。
    """
    module = _build_filter_module(
        rule_string="HDR & !BLU > DV",
        rule_set={
            "HDR": {"include": "HDR"},
            "DV": {"include": "DOVI"},
            "BLU": {"include": "BluRay"},
        },
    )
    torrents = [
        TorrentInfo(title="Movie HDR WEB-DL", description=""),
        TorrentInfo(title="Movie DOVI", description=""),
        TorrentInfo(title="Movie HDR BluRay", description=""),
    ]

    with patch("app.modules.filter.rust_accel.is_enabled", return_value=False):
        filtered = module.filter_torrents(rule_groups=["test"], torrent_list=torrents)

    assert torrents[:2] == filtered
    assert filtered[0].pri_order == 100
    assert filtered[1].pri_order == 99


def test_filter_torrent_keeps_extra_filter_semantics():
    """
    普通过滤参数应保持包含、排除和大小规则语义。
    """
    torrent = TorrentInfo(
        title="Movie 1080p HDR",
        description="中字",
        labels=["free"],
        size=3 * 1024 * 1024 * 1024,
        uploadvolumefactor=1,
        downloadvolumefactor=0,
    )

    assert TorrentHelper.filter_torrent(
        torrent_info=torrent,
        filter_params={
            "include": "中字|free",
            "exclude": "BluRay",
            "resolution": "1080p",
            "effect": "HDR",
            "size": "1000-4000",
        },
    )
    assert not TorrentHelper.filter_torrent(
        torrent_info=torrent,
        filter_params={"exclude": "HDR"},
    )
    assert not TorrentHelper.filter_torrent(
        torrent_info=torrent,
        filter_params={"size": "<1000"},
    )


@pytest.mark.parametrize("accelerated", [False, True])
@pytest.mark.parametrize(
    ("rule_id", "title", "description", "labels", "expected"),
    [
        # HDR: hyphenated release groups, trailing labels, HLG, and CJK/HDRip boundary guards
        (
            "HDR",
            "Babylon 2022 UHD BluRay 2160p TrueHD Atmos 7.1 x265 10bit HDR-BeiTai",
            "",
            [],
            True,
        ),
        (
            "HDR",
            "The Long Watch S01E25-E26 2026 2160p WEB-DL AAC H265 HDR-HDSWEB",
            "",
            [],
            True,
        ),
        (
            "HDR",
            "Loki S01 UHD BluRay 2160p TrueHD Atmos 7.1 DV HEVC HYBRID REMUX-FraMeSToR",
            "",
            ["HDR"],
            True,
        ),
        (
            "HDR",
            "Blue Planet III S01 2026 2160p iP WEB-DL HLG H.265 AAC2.0-COLAWEB",
            "",
            [],
            True,
        ),
        (
            "HDR",
            "Age of Awakening S01 2021 HLG 2160p WEB-DL AAC 5.1 H.265-HDCTV",
            "",
            [],
            True,
        ),
        (
            "HDR",
            "How Dare You S01 2026 2160p WEB-DL H265 DV DDP5.1-ADWeb",
            "第22/27集为HDR版",
            [],
            False,
        ),
        ("HDR", "Movie 2026 1080p HDRip x264-Group", "", [], False),
        ("HDR", "Movie 2026 2160p WEB-DL x265-SHLGroup", "", [], False),
        # DOLBY: hyphenated release groups, trailing labels, and DVD/CJK boundary guards
        (
            "DOLBY",
            "Dune: Part Two 2024 UHD BluRay REMUX HEVC 2160p TrueHD Atmos 7.1 DV-FraMeSToR",
            "",
            [],
            True,
        ),
        ("DOLBY", "Movie 2026 2160p WEB-DL H265-Group", "", ["DV"], True),
        ("DOLBY", "Movie 2026 1080p DVDRip x264-Group", "", [], False),
        ("DOLBY", "Movie 2026 2160p WEB-DL H265-Group", "非DV版本", [], False),
        # 3D: keep stereoscopic 3D releases, exclude 3D animation/donghua and group substrings
        ("3D", "Avatar 2009 1080p 3D BluRay MVC-Group", "", [], True),
        (
            "3D",
            "Gu An 2026 S01E24 2160p WEB-DL H265 10bit AAC-UBWEB",
            "一斩苍穹3D动画版",
            [],
            False,
        ),
        (
            "3D",
            "The Immortal Doctor S01E235 2024 2160p WEB-DL H265 AAC-ADWeb",
            "都市古仙医 3D动画版",
            [],
            False,
        ),
        ("3D", "Show S01 2160p WEB-DL H265", "国产3D国漫", [], False),
        ("3D", "Movie 2024 1080p WEB-DL x264-Group3D", "", [], False),
        # 4K: exclude 1080p/720p remasters and UHD downscales without 2160p
        (
            "4K",
            "The Mask 1994 BluRay 1080p x265 10bit LPCM 2.0-UBits",
            "变相怪杰 美版4K修复原盘 BD压制",
            [],
            False,
        ),
        (
            "4K",
            "Once a Thief 1991 HKG 4K Remastered BluRay 1080p x264 DDP 5.1 2Audios-CMCT",
            "4K修复版",
            [],
            False,
        ),
        (
            "4K",
            "Moneyball 2011 1080p UHD BluRay x265 DDP 5.1 2Audios-MNHD-FRDS",
            "4kSDR版本压制",
            [],
            False,
        ),
        (
            "4K",
            "Leon 1994 4K Remastered 2160p UHD BluRay x265-Group",
            "美版4K修复",
            [],
            True,
        ),
        ("4K", "Movie 2024 4K WEB-DL H265", "", [], True),
        ("4K", "Movie 2024 2160p WEB-DL H265", "画质对比\n优于1080p版本", [], True),
        # UHD: word boundary for -BluHD and exclude 1080p/720p downscales without 2160p
        (
            "UHD",
            "National Treasure 2004 1080p UHD BluRay DoVi HDR10 x265 DDP 7.1 Atmos-PTer",
            "",
            [],
            False,
        ),
        (
            "UHD",
            "Breaking Bad S01 1080p BluRay DTS-HD MA5.1 H264-BluHD",
            "",
            [],
            False,
        ),
        ("UHD", "Dune 2024 2160p UHD BluRay REMUX HEVC", "", [], True),
        ("UHD", "Dune 2024 UHD BluRay REMUX HEVC", "", [], True),
    ],
)
def test_builtin_video_rule_boundaries(
    monkeypatch,
    accelerated: bool,
    rule_id: str,
    title: str,
    description: str,
    labels: list[str],
    expected: bool,
):
    """
    内置 HDR/DOLBY/3D/4K/UHD 规则应正确处理词边界、末尾标签、HLG、3D 动画与 1080p 压制排除。
    """
    monkeypatch.setattr("app.modules.filter.rust_accel.is_enabled", lambda: accelerated)
    module = _build_filter_module(rule_string=rule_id, rule_set=BUILTIN_RULE_SET)
    torrent = TorrentInfo(title=title, description=description, labels=labels)

    filtered = module.filter_torrents(rule_groups=["test"], torrent_list=[torrent])

    assert bool(filtered) is expected
