"""
验证媒体图片来源选择、格式识别、WebP 转换和无效内容拒绝。
"""

from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from app.domain.artwork import artwork_paths, normalize_artwork, preferred_artwork_candidates, select_artwork


@pytest.mark.parametrize("target", ["movie", "tv"])
def test_select_artwork_by_kind_preserves_extras_and_fallback(target) -> None:
    """
    海报、普通背景与标志分别择优，忽略扩展名差异并保留独立的 4K 和装饰图。
    """
    fanart = {
        "poster.png": "fa-poster", "fanart.jpg": "fa-backdrop", "background.jpg": "fa-4k",
        "logo.png": "fa-logo", "banner.jpg": "fa-banner", "disc.png": "fa-disc",
        "thumb.jpg": "fa-thumb", "clearart.png": "fa-art",
    }
    tmdb = {"poster.jpg": "zh", "backdrop.webp": "wide", "clearlogo.svg": "logo"}
    sources = {f"{target}_poster": "themoviedb", f"{target}_backdrop": "themoviedb", f"{target}_logo": "fanart"}
    providers = [("fanart", fanart), ("themoviedb", tmdb)]
    expected = {name: url for name, url in fanart.items() if name not in {"poster.png", "fanart.jpg"}}
    expected.update({"poster.jpg": "zh", "backdrop.webp": "wide"})
    assert select_artwork(providers, sources, target, None) == expected
    assert select_artwork(reversed(providers), sources, target, None) == expected
    assert select_artwork(providers, {}, target, None) == {**tmdb, **fanart}
    assert select_artwork(providers[:1], sources, target, None) == fanart
    assert select_artwork(providers[1:], sources, target, None) == tmdb


def test_select_artwork_isolates_seasons_and_skips_empty_urls() -> None:
    """
    整剧与不同季各自保留候选，首选模块同一季只取第一张有效海报。
    """
    providers = [
        ("fanart", {"poster.jpg": "show", "season01-poster.jpg": "one", "season-specials-poster.jpg": "special"}),
        ("themoviedb", {"poster.jpg": "tv", "season01-poster.jpg": " ", "season00-poster.png": "zero",
                        "season-specials-poster.jpg": "other"}),
    ]
    assert select_artwork(providers, {"season_poster": "themoviedb"}, "tv", None) == {
        "poster.jpg": "show", "season01-poster.jpg": "one", "season00-poster.png": "zero",
    }


def test_explicit_source_uses_one_name_per_slot() -> None:
    """
    跟随来源时只取一个名称，首选来源、默认顺序与独立的 4K 图片可并存。
    """
    providers = [
        ("fanart", {"fanart.jpg": "fa", "background.jpg": "4k", "thumb.jpg": "thumb", "cdart.png": "cd"}),
        ("themoviedb", {"backdrop.png": "tmdb", "landscape.png": "wide", "disc.png": "disc"}),
    ]
    slots = frozenset({"movie_backdrop", "movie_thumb", "movie_disc"})
    assert select_artwork(providers, {}, "movie", None, slots) == providers[0][1]
    assert select_artwork(providers, {"movie_backdrop": "themoviedb"}, "movie", None, slots) == {
        "backdrop.png": "tmdb", "background.jpg": "4k", "thumb.jpg": "thumb", "cdart.png": "cd",
    }


def test_artwork_paths_reject_unsafe_components() -> None:
    """
    媒体文件名和配置名称都不能改变写入目录。
    """
    path = Path("/movie/poster.jpg")
    stems = ("../outside", r"..\outside", "C:outside", "bad\x00name", "Film.2025")
    assert artwork_paths(path, ["../folder", "video", "video-poster"], stems) == [
        Path("/movie/Film.2025.jpg"), Path("/movie/Film.2025-poster.jpg"),
    ]


def test_resolution_and_language_preference_fallbacks() -> None:
    """
    无效尺寸和未知语言不命中偏好，无匹配时交由来源使用默认结果。
    """
    unknown = [{"height": 1080}, {"width": "bad", "height": "2160"}, {"width": -1, "height": -1}]
    wide = {"width": "1920", "height": "1080", "iso_639_1": None}
    large = {"width": 3840, "height": 2160, "iso_639_1": "en"}
    images = [*unknown, wide, large]
    assert not preferred_artwork_candidates("poster", unknown, {"poster_resolution": "high"})
    assert not preferred_artwork_candidates("backdrop", unknown, {"textless_backdrop": True})
    assert not preferred_artwork_candidates("backdrop", [wide], {"backdrop_resolution": "4k"})
    assert preferred_artwork_candidates("backdrop", images, {"backdrop_resolution": "1080p"}) == [wide]
    assert preferred_artwork_candidates("backdrop", images, {"backdrop_resolution": "4k"}) == [large]
    assert preferred_artwork_candidates("backdrop", images, {"textless_backdrop": True}) == [wide]


@pytest.mark.parametrize("image_format,expected_suffix", [("JPEG", ".jpg"), ("PNG", ".png"), ("WEBP", ".png")])
def test_normalize_artwork_uses_actual_format(image_format, expected_suffix) -> None:
    """
    扩展名由实际图片内容决定；JPEG 和 PNG 不重编码，WebP 转成可读取的 PNG。
    """
    source = BytesIO()
    Image.new("RGB", (2, 2), color="blue").save(source, format=image_format)
    normalized, suffix = normalize_artwork(source.getvalue())

    assert suffix == expected_suffix
    if image_format != "WEBP":
        assert normalized == source.getvalue()
    with Image.open(BytesIO(normalized)) as image:
        assert image.format == ("JPEG" if suffix == ".jpg" else "PNG")
        assert image.size == (2, 2)


def test_webp_conversion_preserves_transparency() -> None:
    """
    透明 WebP 转成 PNG 后保留透明度，避免 Logo 出现不透明底色。
    """
    source = BytesIO()
    Image.new("RGBA", (2, 2), color=(10, 20, 30, 0)).save(source, format="WEBP", lossless=True)
    normalized, suffix = normalize_artwork(source.getvalue())

    assert suffix == ".png"
    with Image.open(BytesIO(normalized)) as image:
        assert image.convert("RGBA").getpixel((0, 0))[3] == 0


def test_normalize_artwork_preserves_valid_svg() -> None:
    """
    有效 SVG 保留来源字节，供支持 SVG 的媒体服务器读取矢量图。
    """
    source = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1">'
        b"<path d=\"M0 0h1v1z\"/></svg>"
    )

    normalized, suffix = normalize_artwork(source)

    assert normalized == source
    assert suffix == ".svg"


@pytest.mark.parametrize(
    "content",
    [
        b'<!DOCTYPE svg [<!ENTITY x "expanded">]><svg>&x;</svg>',
        b'<svg xmlns="urn:not-svg"/>',
    ],
)
def test_normalize_artwork_rejects_unsupported_svg_xml(content: bytes) -> None:
    """
    拒绝带实体声明或伪造 SVG 命名空间的 XML 内容。
    """
    with pytest.raises(ValueError):
        normalize_artwork(content)


@pytest.mark.parametrize("content", [b"", b"<html>not artwork</html>", b"RIFF0000WEBPbroken"])
def test_normalize_artwork_rejects_invalid_content(content) -> None:
    """
    无效响应不能以图片扩展名写入媒体目录。
    """
    with pytest.raises(ValueError):
        normalize_artwork(content)
