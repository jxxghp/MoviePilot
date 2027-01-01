"""
媒体图片来源选择、内容校验与落盘格式的纯转换规则。
"""

import re
from collections.abc import Callable, Iterable, Mapping
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, Optional
from xml.etree import ElementTree


def split_season_artwork(stem: str) -> tuple[Optional[int], str]:
    """
    拆分来源文件名中的季号和图片类型，特别篇对应第零季。

    :param stem: 不含扩展名的小写文件名
    :return: 季号和去除季前缀的名称，无前缀时季号为 None
    """
    match = re.fullmatch(r"season([0-9]+|-specials)-(.+)", stem)
    if not match:
        return None, stem
    number, kind = match.groups()
    return (0 if number == "-specials" else int(number)), kind


def season_artwork_prefix(season: int) -> str:
    """
    生成剧集根目录的季图片前缀，普通季号至少两位。

    :param season: 当前季号，特别篇为 0
    :return: 包含末尾连字符的季前缀
    """
    return "season-specials-" if season == 0 else f"season{season:02d}-"


def _artwork_slot(filename: str, target: str, season: Optional[int]) -> tuple[str, Optional[int]]:
    """
    识别可指定来源的逻辑图片类型，并按季号隔离候选图。

    :param filename: 模块返回的原始文件名
    :param target: 当前刮削层级
    :param season: 当前季号，特别篇为 0
    :return: 设置键与季号，独立的 4K 背景不参与普通背景图选择
    """
    number, stem = split_season_artwork(Path(filename).stem.lower())
    if number is not None:
        target, season = "season", number
    kind = {"fanart": "backdrop", "clearlogo": "logo", "landscape": "thumb", "cdart": "disc"}.get(stem, stem)
    return f"{target}_{kind}", season


def select_artwork(
    providers: Iterable[tuple[str, Mapping[str, str]]],
    sources: Mapping[str, str],
    target: str,
    season: Optional[int],
    single_source: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """
    先按模块顺序保留可用图片，再用首选来源替换同一层级、同一类型的候选。

    :param providers: 按模块优先级排列的来源标识和图片清单
    :param sources: 用户按层级和类型指定的首选来源
    :param target: 当前刮削层级，如 movie、tv、season 或 episode
    :param season: 当前季号，整剧和电影为 None
    :param single_source: 显式跟随来源命名的类型，未指定模块时也只保留首个来源
    :return: 来源文件名与地址映射；未配置的类型按原始文件名先到先得
    """
    selected: dict[tuple[str, Optional[int]], tuple[str, str]] = {}
    preferred: set[tuple[str, Optional[int]]] = set()
    for source, images in providers:
        for filename, url in images.items():
            if not isinstance(filename, str) or not isinstance(url, str) or not url.strip():
                continue
            slot = _artwork_slot(filename, target, season)
            choice = sources.get(slot[0])
            if choice is None and slot[0] not in single_source:
                selected.setdefault((filename, None), (filename, url))
            elif choice == source and slot not in preferred:
                selected[slot] = (filename, url)
                preferred.add(slot)
            else:
                selected.setdefault(slot, (filename, url))
    return dict(selected.values())


def artwork_paths(path: Path, names: Optional[list[str]], video_stems: tuple[str, ...]) -> list[Path]:
    """
    将已校验的命名选项展开至原目标目录，视频名保留大小写和中间的点。

    :param path: 来源对应的规范图片路径
    :param names: 显式名称列表，省略时跟随来源
    :param video_stems: 当前文件或电影目录中的视频文件名主体
    :return: 按选择顺序生成的同目录图片路径，过滤跨平台不安全的文件名
    """
    if not names or names == ["source"]:
        return [path]
    stems: list[str] = []
    for name in names:
        if name == "video" or name.startswith("video-"):
            suffix = name.removeprefix("video")
            stems.extend(f"{stem}{suffix}" for stem in video_stems)
        else:
            stems.append(name)
    return [
        path.with_stem(stem) for stem in stems
        if stem not in {"", ".", ".."} and not re.search(r"[/\\:\x00]", stem)
    ]


def _image_dimensions(image: Mapping[str, Any]) -> tuple[int, int]:
    """
    读取正整数像素尺寸，兼容来源返回的数字字符串。

    :param image: 一张候选图的原始记录
    :return: 宽高像素数，任一维度无效时返回零尺寸
    """
    try:
        width, height = int(str(image.get("width"))), int(str(image.get("height")))
    except ValueError:
        return 0, 0
    return (width, height) if width > 0 and height > 0 else (0, 0)


def _is_textless(image: Mapping[str, Any]) -> bool:
    """
    依据显式语言标记识别无文字背景图，缺少字段表示未知。

    :param image: 带有 TMDB 或 Fanart 语言标记的候选图
    :return: 来源明确标记为无语言时为真
    """
    language = image.get("iso_639_1", image.get("lang", "unknown"))
    return language is None or str(language).strip().lower() in {"", "00", "null", "zxx"}


def preferred_artwork_candidates(
    kind: str, images: list[dict[str, Any]], preferences: Mapping[str, str | bool],
) -> list[dict[str, Any]]:
    """
    在同一来源内筛选海报和普通背景，匹配项仍由模块按语言和评分择优。

    :param kind: 逻辑图片类型，独立的 4K 背景不参与筛选
    :param images: 本次已获取且包含有效地址的候选图
    :param preferences: 主媒体的分辨率与无文字偏好
    :return: 匹配的候选，空列表表示沿用来源的默认结果
    """
    if kind == "poster" and preferences.get("poster_resolution") == "high":
        areas = [width * height for width, height in map(_image_dimensions, images)]
        largest = max(areas, default=0)
        return [image for image, area in zip(images, areas) if area and area == largest]
    if kind != "backdrop":
        return []
    resolution = preferences.get("backdrop_resolution")
    matches = []
    if resolution in ("1080p", "4k"):
        for image in images:
            width, height = _image_dimensions(image)
            is_4k = width >= 3840 and height >= 2160
            if width >= 1920 and height >= 1080 and is_4k == (resolution == "4k"):
                matches.append(image)
    if preferences.get("textless_backdrop"):
        textless = [image for image in matches or images if _is_textless(image)]
        return textless or matches
    return matches


def normalize_artwork(content: bytes) -> tuple[bytes, str]:
    """
    验证图片并按实际内容选择落盘格式。

    JPEG 和 PNG 保留原始字节，WebP 无损转为 PNG，以保留透明度并避免远程
    URL 后缀决定本地格式。有效 SVG 保留原始字节和矢量格式，供支持 SVG 的
    媒体服务器读取；不支持 SVG 的媒体服务器可能忽略该图片。本函数只处理内存
    数据，不访问文件或网络。

    :param content: 完整下载的图片字节
    :return: 规范图片字节与小写后缀；JPEG 统一使用 ``.jpg``
    :raises ValueError: 图片无效或格式不是 JPEG、PNG、WebP、SVG
    """
    with BytesIO(content) as source, BytesIO() as output:
        suffix = normalize_artwork_stream(source, output)
        return output.getvalue() or content, suffix


def normalize_artwork_stream(source: BinaryIO, output: BinaryIO,
                             webp: Callable[[BinaryIO, BinaryIO], bool] | None = None) -> str:
    """
    按实际内容验证源流。只有 WebP 向输出流写入 PNG，其余格式保留源文件不变。
    """
    header = source.read(64)
    source.seek(0)
    svg_probe = header.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not svg_probe or svg_probe.startswith((b"<?xml", b"<!--", b"<svg")):
        content = source.read()
        source.seek(0)
        # SVG 不需要 DTD 或实体声明，拒绝它们以免解析不可信图片时扩展实体。
        if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", content, flags=re.IGNORECASE):
            raise ValueError("不支持包含文档类型或实体声明的 SVG 图片")
        try:
            root = ElementTree.fromstring(content)
        except ElementTree.ParseError:
            pass
        else:
            namespace, separator, local_name = root.tag.rpartition("}")
            if (
                local_name == "svg"
                and (not separator or namespace == "{http://www.w3.org/2000/svg")
            ):
                return ".svg"

    from PIL import Image

    try:
        if header[:4] == b"RIFF" and header[8:12] == b"WEBP" and webp:
            if webp(source, output):
                return ".png"
            source.seek(0)
        with Image.open(source) as image:
            image_format = image.format
            if image_format in {"JPEG", "PNG"}:
                image.verify()
                return ".jpg" if image_format == "JPEG" else ".png"
            if image_format != "WEBP":
                raise ValueError(f"不支持的媒体图片格式：{image_format}")
            if image.width * image.height > 48_000_000:
                raise ValueError("图片超过像素限制")
            image.save(output, format="PNG")
            return ".png"
    except (OSError, SyntaxError) as err:
        raise ValueError("下载内容不是有效的媒体图片") from err
