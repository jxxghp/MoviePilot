"""
验证内容变体识别（ContentVariantMatcher）、MetaInfo 透传与模板变量契约。
"""

from pathlib import Path

import pytest

from app.application.messaging.message import TemplateHelper
from app.domain.context import MediaInfo
from app.domain.meta import variant as variant_module
from app.domain.meta.metabase import MetaInfoSnapshot
from app.domain.meta.metavideo import MetaVideo
from app.domain.meta.variant import ContentVariantMatcher, normalize_content_variant_key
from app.domain.metainfo import MetaInfo, MetaInfoPath, _meta_from_rust, clear_rust_parse_options_cache
from app.schemas.types import MediaType


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("奔跑吧.Keep.Running.S10E01.2026.2160p.WEB-DL.H265.DDP2.0-ADWeb.mkv", ""),
        ("奔跑吧.加更.Keep.Running.S10E01.Plus.2026.2160p.WEB-DL.H265.DDP2.0-ADWeb.mkv", "Plus"),
        ("奔跑吧.纯享.Keep.Running.S10E01.Pure.2026.2160p.WEB-DL.H265.DDP2.0-ADWeb.mkv", "Pure"),
        ("奔跑吧.跑男的料.Keep.Running.S10E01.Extra.2026.2160p.WEB-DL.H265.DDP2.0-ADWeb.mkv", "Extra"),
        ("后会友期抢鲜.I.Miss.You.S01E04Preview.2026.1080p.MGTV.WEB-DL.H265.AAC-ADWeb.mkv", "Preview"),
        ("后会友期.抢鲜.I.Miss.You.S01E03.Preview.2026.1080p.MGTV.WEB-DL.H265.AAC-ADWeb.mkv", "Preview"),
        ("[20261023][后会友期 加更版 第01期].I.Miss.You.Extra.Version.2026.S01E01.2160p.WEB-DL.H264.AAC-UBWEB.mp4", "Plus"),
        ("[20261023][后会友期 抢鲜版 第01期].I.Miss.You.Advanced.Bonus.Scene.2026.S01E01.2160p.WEB-DL.H264.AAC-UBWEB.mp4", "Preview"),
        ("音乐缘计划.歌手集结.Melody.Journey.S03E03.Gathering.2026.2160p.iQIYI.WEB-DL.H265.DDP2.0-ADWeb.mkv", "Gathering"),
        ("Call Me By Fire S06E06 Viewing Room 2026 2160p WEB-DL H.265 AAC 2.0-ADWeb", "ViewingRoom"),
        ("Call Me By Fire 2026 S06E14 Warm-Up 2160p WEB-DL H.265 AAC 2.0-ADWeb", "WarmUp"),
        ("Wow The World S02E01 Benefit 2026 2160p WEB-DL H.265 AAC 2.0-ADWeb", "Benefit"),
        ("Who Is The Murderer S11E02 Vlog 2026 2160p WEB-DL H.264 AAC-ADWeb", "Vlog"),
        ("Back To Field S03 Plus 1080p WEB-DL H264-OurTV", "Plus"),
        ("再见爱人.沉浸版.See.You.Again.S04E01.Immersive.2024.2160p.WEB-DL.H265-ADWeb.mkv", "Immersive"),
        ("[哈哈哈哈哈 第四季 村超特辑].Ha.Ha.Ha.Ha.Ha.Special.2024.S04E01.WEB-DL.4K.EDR.HEVC.AAC-CMCTV.mp4", "Special"),
        ("奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0.Plus-ADWeb.mkv", "Plus"),
        ("奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0.Extra-ADWeb.mkv", "Extra"),
        ("奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0.彩蛋-ADWeb.mkv", "Bonus"),
        ("奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0.先导-ADWeb.mkv", "Preview"),
        ("奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0-ADWeb.mkv", ""),
    ],
)
def test_content_variant_matcher_real_variety_samples(title: str, expected: str) -> None:
    """
    常见中文 PT 综艺发布组（ADWeb/UBWEB/OurTV）的正片与衍生样本应稳定归一为规范变体标签。
    """
    assert ContentVariantMatcher().match(title, rules=()) == expected


@pytest.mark.parametrize(
    "title",
    [
        "Special.Ops.Lioness.S01E01.2160p.PMTP.WEB-DL.DDP5.1.Atmos.H.265-NTb.mkv",
        "Pure.2019.S01E01.1080p.WEB-DL.H264-GROUP.mkv",
        "The.Gathering.S01E01.2024.1080p.WEB-DL.H264-GROUP.mkv",
        "Extraordinary.Attorney.Woo.S01E01.2160p.NF.WEB-DL.H265-GROUP.mkv",
        "River.of.No.Return.S01E01.2026.2160p.IQ.WEB-DL.H.265.AAC.2.0-Pure@UBWEB.mkv",
        "Lanterns.S01E04.2160p.HBOMax.WEB-DL.DDP5.1.Atmos.HDR10Plus.H.265-CHDWEB.mkv",
        "Reacher.S04E05.2160p.AMZN.WEB-DL.DDP5.1.Atmos.HDR10+.H.265-CHDWEB.mkv",
        "Andor.S02E01.2160p.Disney.Plus.WEB-DL.DDP5.1.H.265-FLUX.mkv",
        "Severance.S02E01.2160p.Apple.TV.Plus.WEB-DL.DDP5.1.H.265-FLUX.mkv",
        "Dolby.Digital.Plus.S01E01.2160p.WEB-DL.H265-GROUP.mkv",
        "我与超人的冒险 S03E03 1080p.WOW Presents Plus.WEB-DL.H264.AAC 2.0.mkv",
        "What a Wonderful World S01E07 2025 2160p WEB-DL DDP5.1 H265-Pure@HDSWEB [在人间 第07集 | 【去头尾广告纯享版】]",
        "The.Lincoln.Lawyer.S03E02.Special.Circumstances.2160p.NF.WEB-DL.H.265-CHDWEB.mkv",
    ],
)
def test_content_variant_matcher_avoids_false_positives(title: str) -> None:
    """
    普通剧名、流媒体平台名（Disney Plus/Apple TV Plus）、HDR10Plus 与 Pure@组名 不应误判为内容变体。
    """
    assert ContentVariantMatcher().match(title, rules=()) == ""


def test_content_variant_custom_rules_and_invalid_regex_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    用户自定义内容变体规则支持映射语法、热更新生效，并安全忽略畸形正则。
    """
    rules_box = [["[unclosed(", "万事屋 => House", r"(?i)\bSpinOff\b"]]
    monkeypatch.setattr(variant_module, "_content_variant_provider", lambda: rules_box[0])
    clear_rust_parse_options_cache()

    matcher = ContentVariantMatcher()
    assert matcher.match("开始推理吧.万事屋.The.Truth.S03E03.2025.2160p.mkv") == "House"
    assert matcher.match("Show.S01E01.SpinOff.2026.mkv") == "SpinOff"

    rules_box[0] = ["坞里都知道 => Inside"]
    assert matcher.match("五十公里桃花坞.坞里都知道.S05E01.mkv") == "Inside"


def test_content_variant_lru_cache_hits_and_clears() -> None:
    """
    内容变体识别应通过有界 LRU 缓存复用重复标题结果，且清理缓存后恢复计数。
    """
    variant_module.clear_content_variant_cache()
    matcher = ContentVariantMatcher()
    sample = "奔跑吧.加更.Keep.Running.S10E01.Plus.2026.2160p.WEB-DL-ADWeb.mkv"

    assert matcher.match(sample, rules=()) == "Plus"
    assert matcher.match(sample, rules=()) == "Plus"
    info = variant_module._match_variant_cached.cache_info()  # noqa: SLF001
    assert info.maxsize == 4096
    assert info.hits >= 1
    assert info.misses == 1

    clear_rust_parse_options_cache()
    assert variant_module._match_variant_cached.cache_info().currsize == 0  # noqa: SLF001


def test_content_variant_multi_rule_prefilter_bundle() -> None:
    """
    多条标准库自定义规则应合并生成预检正则，未命中时直接短路，命中时按顺序返回。
    """
    variant_module.clear_content_variant_cache()
    rules = tuple(f"栏目{idx} => Var{idx}" for idx in range(10))
    bundle = variant_module._compile_custom_rules_cached(rules)  # noqa: SLF001
    assert bundle.prefilter is not None

    matcher = ContentVariantMatcher()
    assert matcher.match("Reacher.S04E05.2160p.WEB-DL-CHDWEB.mkv", rules=rules) == ""
    assert matcher.match("综艺.栏目7.Show.S01E01.2026.mkv", rules=rules) == "Var7"


def test_metainfo_rust_native_and_fallback_parity() -> None:
    """
    Rust 原生返回 content_variant 与旧版回退补全两种路径均能稳定写入 MetaBase、Snapshot 与模板变量。
    """
    native = _meta_from_rust(
        {
            "kind": "video",
            "title": "Keep.Running.S10E01.Plus.2026.mkv",
            "org_string": "Keep.Running.S10E01.Plus.2026",
            "type": MediaType.TV.value,
            "begin_season": 10,
            "begin_episode": 1,
            "content_variant": "Plus",
        }
    )
    assert native is not None
    assert native.content_variant == "Plus"

    fallback = _meta_from_rust(
        {
            "kind": "video",
            "title": "Keep.Running.S10E01.Plus.2026.mkv",
            "org_string": "Keep.Running.S10E01.Plus.2026",
            "type": MediaType.TV.value,
            "begin_season": 10,
            "begin_episode": 1,
        }
    )
    assert fallback is not None
    assert fallback.content_variant == "Plus"

    py_meta = MetaVideo("Keep.Running.S10E01.Plus.2026", isfile=True)
    assert py_meta.content_variant == "Plus"
    assert MetaInfoSnapshot.from_meta(py_meta).content_variant == "Plus"

    meta = MetaInfo("奔跑吧.加更.Keep.Running.S10E01.Plus.2026.2160p.WEB-DL.H265-ADWeb.mkv")
    assert meta.content_variant == "Plus"
    naming = TemplateHelper().builder.build(
        meta=meta,
        mediainfo=MediaInfo(title="奔跑吧", type=MediaType.TV),
        file_extension=".mkv",
    )
    assert naming["variant"] == "Plus"

    path_meta = MetaInfoPath(Path("/data/Season 14/奔跑吧 S14E01 2160p.WEB-DL.x265.DDP 2.0.Pure-ADWeb.mkv"))
    assert path_meta.content_variant == "Pure"
    assert normalize_content_variant_key(path_meta.content_variant) == "pure"
