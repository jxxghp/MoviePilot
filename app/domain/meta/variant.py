"""
识别并规范化影视/综艺标题中的内容变体标识（如加更、纯享、抢鲜、花絮等）。

内容变体表示独立内容体（而非同一正片的不同画质或字幕洗版），用于：
1. 在 ``latest`` 覆盖模式下按 ``(season, episode, part, content_variant)`` 隔离版本清理；
2. 向重命名模板暴露 ``{{variant}}`` 变量；
3. 防止衍生单期入库时污染正片订阅的已入库集号与缺集统计。
"""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Optional

import regex as regex_lib

from app.foundation.singleton import Singleton

# 匹配形如 Pure@HDSWEB、Nest@ADWeb 的子制作组标记，避免把组名前缀误判为内容变体。
_AT_GROUP_RE = re.compile(r"[^\s.\-\[\]()【】（）/\\]+@[^\s.\-\[\]()【】（）/\\]+")

# 快速预检正则：95%+ 普通影视标题不含任何英文变体关键词，单次扫描即可直接短路。
_EN_VARIANT_HINT_RE = re.compile(
    r"plus|preview|pure|extra|immersive|gathering|viewing|warm|vlog|benefit|bonus|uncut",
    re.IGNORECASE,
)

# 定位首个季集标记（S01E01 / S10 / EP04 等），英文单词级变体仅在其后匹配以防误伤片名。
_SE_ANCHOR_RE = re.compile(
    r"(?:^|[\s.\-_\[【(（])(?:S\d{1,3}(?:[\s._\-]?EP?\d{1,4})?|EP?\d{1,4})(?=$|[\s.\-_\]】)）A-Za-z])",
    re.IGNORECASE,
)

# 匹配紧随季集之后的英文内容变体词（兼容 S01E04Preview 无分隔点紧贴写法）。
_POST_SE_EN_VARIANT_RE = re.compile(
    r"(?:^|[\s.\-_\[【(（])"
    r"(?P<token>"
    r"Extra[\s._\-]+Version|"
    r"Plus[\s._\-]+Version|"
    r"Pure[\s._\-]+Version|"
    r"Advanced[\s._\-]+Bonus[\s._\-]+Scene|"
    r"Viewing[\s._\-]+Room|"
    r"Warm[\s._\-]?Up|"
    r"Immersive|"
    r"Gathering|"
    r"Preview|"
    r"Benefit|"
    r"Bonus|"
    r"Extra|"
    r"Uncut|"
    r"Plus|"
    r"Pure|"
    r"Vlog"
    r")(?=$|[\s.\-_\]】)）])",
    re.IGNORECASE,
)

# 位于季集之前的明确多词英文衍生短语（如 UBWEB 的 Extra.Version / Advanced.Bonus.Scene）。
_PHRASE_EN_VARIANT_RE = re.compile(
    r"(?:^|[\s.\-_\[【(（])"
    r"(?P<token>"
    r"Extra[\s._\-]+Version|"
    r"Plus[\s._\-]+Version|"
    r"Pure[\s._\-]+Version|"
    r"Advanced[\s._\-]+Bonus[\s._\-]+Scene|"
    r"Viewing[\s._\-]+Room"
    r")(?=$|[\s.\-_\]】)）])",
    re.IGNORECASE,
)

# 高确定性中文衍生词，在标题任意位置安全识别。
_ZH_VARIANT_RE = re.compile(
    r"(?P<token>"
    r"特别加更|会员\s*Plus\s*版?|加更版?|"
    r"抢[鲜先]版?|超前营业|超前彩蛋|"
    r"舞台纯享版?|纯享版?|"
    r"沉浸版?|"
    r"歌手集结|"
    r"预热直播|"
    r"观演区|陪看|"
    r"福利篇|"
    r"特辑|"
    r"花絮|番外|未播"
    r")",
    re.IGNORECASE,
)

# 避免把 HDR10 Plus、Dolby Digital Plus、Disney Plus、WOW Presents Plus 等误判为 Plus 变体。
_PLUS_FALSE_PREFIX_RE = re.compile(
    r"(?:HDR10|Digital|Disney|Apple[\s._\-]?TV|Paramount|Discovery|AMC|MGM|ESPN|MAX|"
    r"Presents|Peacock|Bet|Starz|Canal|Crunchyroll|YouTube|Google|Prime)$",
    re.IGNORECASE,
)

# 避免把 Pure@HDSWEB 等剧集说明中的「去头尾广告纯享版 / 去广告纯享版」误判为综艺纯享衍生。
_PURE_FALSE_PREFIX_RE = re.compile(
    r"(?:广告|头尾|片尾|片头|无广)$",
)

_EN_CANONICAL_MAP: dict[str, str] = {
    "plus": "Plus",
    "plusversion": "Plus",
    "extraversion": "Plus",
    "preview": "Preview",
    "advancedbonusscene": "Preview",
    "pure": "Pure",
    "pureversion": "Pure",
    "extra": "Extra",
    "immersive": "Immersive",
    "gathering": "Gathering",
    "viewingroom": "ViewingRoom",
    "warmup": "WarmUp",
    "vlog": "Vlog",
    "benefit": "Benefit",
    "bonus": "Bonus",
    "uncut": "Uncut",
}

_ZH_CANONICAL_MAP: tuple[tuple[str, str], ...] = (
    ("加更", "Plus"),
    ("plus", "Plus"),
    ("抢鲜", "Preview"),
    ("抢先", "Preview"),
    ("超前", "Preview"),
    ("纯享", "Pure"),
    ("沉浸", "Immersive"),
    ("歌手集结", "Gathering"),
    ("预热直播", "WarmUp"),
    ("观演区", "ViewingRoom"),
    ("陪看", "ViewingRoom"),
    ("福利篇", "Benefit"),
    ("特辑", "Special"),
    ("花絮", "Extra"),
    ("番外", "Extra"),
    ("未播", "Extra"),
)


@dataclass(frozen=True, slots=True)
class _CompiledCustomVariantRule:
    """
    已编译的用户自定义内容变体规则。

    :param pattern: 编译后的正则对象（优先标准库 re，复杂语法回退 regex）
    :param label: 可选规范化标签；为空时直接使用正则命中文本
    """

    pattern: re.Pattern[str] | regex_lib.Pattern[str]
    label: Optional[str]


def _empty_content_variant_rules() -> tuple[str, ...]:
    """
    启动装配前不注入额外自定义内容变体规则，仅使用内置高确定性规则。
    """
    return ()


_content_variant_provider: Callable[[], Iterable[str] | str | None] = _empty_content_variant_rules


def configure_content_variant_provider(
    provider: Callable[[], Iterable[str] | str | None],
) -> None:
    """
    注入用户内容变体规则来源，保持纯领域匹配器与持久化配置解耦。

    :param provider: 返回用户内容变体规则配置的可调用对象
    """
    global _content_variant_provider
    _content_variant_provider = provider


def get_content_variant_rules() -> Iterable[str] | str | None:
    """
    返回当前用户内容变体原始配置。
    """
    return _content_variant_provider()


def normalize_content_variant_key(value: Optional[str]) -> str:
    """
    将内容变体标识归一化为大小写不敏感比较键，用于版本清理与覆盖隔离。

    :param value: 内容变体标识；为空时代表正片
    :return: 归一化比较键；正片返回空字符串
    """
    return (value or "").strip().casefold()


def _canonicalize_en_token(token: str) -> str:
    """
    将命中的英文衍生词或短语归一化为稳定的短标签。

    :param token: 正则捕获的英文变体文本
    :return: 规范化标签
    """
    compact = re.sub(r"[\s._\-]+", "", token).casefold()
    return _EN_CANONICAL_MAP.get(compact, token.strip())


def _canonicalize_zh_token(token: str) -> str:
    """
    将命中的中文衍生词映射为与英文变体对齐的规范化标签。

    :param token: 正则捕获的中文变体文本
    :return: 规范化标签
    """
    lowered = token.casefold()
    for needle, label in _ZH_CANONICAL_MAP:
        if needle in lowered:
            return label
    return token.strip()


def _is_false_plus_match(text: str, match_start: int, canonical: str) -> bool:
    """
    过滤紧跟在流媒体平台或 HDR10 后的 Plus 误匹配。

    :param text: 待检查文本
    :param match_start: 正则匹配起始下标
    :param canonical: 归一化后的变体标签
    :return: 是否属于已知的非变体 Plus 误匹配
    """
    if canonical != "Plus":
        return False
    prefix = text[:match_start].rstrip(" ._-[]()【】（）")
    return bool(prefix and _PLUS_FALSE_PREFIX_RE.search(prefix))


def _is_false_pure_match(text: str, match_start: int, canonical: str) -> bool:
    """
    过滤剧集压制说明中的「去头尾广告纯享版 / 去广告纯享版」误匹配。

    :param text: 待检查文本
    :param match_start: 正则匹配起始下标
    :param canonical: 归一化后的变体标签
    :return: 是否属于去广告正片说明而非综艺纯享衍生
    """
    if canonical != "Pure":
        return False
    prefix = text[:match_start].rstrip(" ._-[]()【】（）")
    return bool(prefix and _PURE_FALSE_PREFIX_RE.search(prefix))


def _compile_custom_rule(raw_rule: str) -> Optional[_CompiledCustomVariantRule]:
    """
    编译单条用户自定义内容变体规则，支持 ``pattern`` 与 ``pattern => label`` 语法。

    优先使用线性高效的标准库 ``re``，仅在用到变长回溯等扩展语法时回退 ``regex``；
    畸形正则静默忽略，确保不中断识别流程。

    :param raw_rule: 单条规则文本
    :return: 可执行的规则对象；空行、注释或无效正则返回 None
    """
    text = raw_rule.strip()
    if not text or text.startswith("#"):
        return None
    label: Optional[str] = None
    pattern_text = text
    if " => " in text:
        left, right = text.split(" => ", 1)
        pattern_text = left.strip()
        label = right.strip() or None
    if not pattern_text:
        return None
    try:
        compiled: re.Pattern[str] | regex_lib.Pattern[str] = re.compile(pattern_text, re.IGNORECASE)
    except re.error:
        try:
            compiled = regex_lib.compile(pattern_text, regex_lib.IGNORECASE)
        except regex_lib.error:
            return None
    return _CompiledCustomVariantRule(pattern=compiled, label=label)


class ContentVariantMatcher(metaclass=Singleton):
    """
    识别影视/综艺标题中的独立内容变体标识（正片返回空字符串）。
    """

    def __init__(self) -> None:
        """
        初始化自定义规则编译缓存。
        """
        self._custom_rules_cache: dict[tuple[str, ...], tuple[_CompiledCustomVariantRule, ...]] = {}

    @staticmethod
    def normalize_rules(rules: Iterable[object] | str | None) -> list[str]:
        """
        规范化用户自定义内容变体规则，兼容历史字符串与列表格式。

        :param rules: 系统配置中的原始规则值
        :return: 清洗后的非空规则字符串列表
        """
        if rules is None:
            return []
        if isinstance(rules, str):
            raw_items: Iterable[object] = rules.replace("\n", ";").split(";")
        else:
            raw_items = rules
        result: list[str] = []
        for item in raw_items:
            text = str(item).strip()
            if text and not text.startswith("#"):
                result.append(text)
        return result

    def _get_compiled_custom_rules(
        self,
        rules: tuple[str, ...],
    ) -> tuple[_CompiledCustomVariantRule, ...]:
        """
        按规则元组缓存编译后的自定义正则，避免热路径重复编译。
        """
        cached = self._custom_rules_cache.get(rules)
        if cached is not None:
            return cached
        compiled = tuple(
            rule
            for raw in rules
            if (rule := _compile_custom_rule(raw)) is not None
        )
        # 限制缓存容量，防止动态配置测试无限增长。
        if len(self._custom_rules_cache) >= 64:
            self._custom_rules_cache.clear()
        self._custom_rules_cache[rules] = compiled
        return compiled

    def _match_custom_rules(
        self,
        title: str,
        rules: tuple[str, ...],
    ) -> Optional[str]:
        """
        按配置顺序执行用户自定义内容变体规则，返回首个命中标签。
        """
        for rule in self._get_compiled_custom_rules(rules):
            matched = rule.pattern.search(title)
            if not matched:
                continue
            if rule.label:
                return rule.label
            token = matched.group(1) if matched.lastindex else matched.group(0)
            if token and token.strip():
                return token.strip()
        return None

    def match(
        self,
        title: str | None = None,
        *,
        rules: Iterable[object] | str | None = None,
    ) -> str:
        """
        识别标题或文件名中的内容变体标识；正片返回空字符串。

        匹配顺序兼顾精度与性能：
        1. 若配置了用户自定义规则，优先按自定义规则匹配；
        2. 英文单词级变体仅在季集标记之后匹配，避免误伤片名（如 Special Ops / Pure）；
        3. 明确多词英文短语与高确定性中文衍生词在全标题匹配并归一化为标准标签。

        :param title: 资源标题、文件名或目录名
        :param rules: 可选覆盖规则；缺省时从宿主配置提供者读取
        :return: 规范化的内容变体标识；正片或空输入返回空字符串
        """
        if not title:
            return ""
        cleaned = _AT_GROUP_RE.sub("", title) if "@" in title else title

        raw_rules = rules if rules is not None else get_content_variant_rules()
        if raw_rules:
            normalized_rules = tuple(self.normalize_rules(raw_rules))
            if normalized_rules:
                custom_hit = self._match_custom_rules(cleaned, normalized_rules)
                if custom_hit:
                    return custom_hit

        # 快速预检：普通影视标题不含任何英文变体关键词时跳过全部英文边界与锚点扫描。
        if _EN_VARIANT_HINT_RE.search(cleaned):
            # 1. 季集标记之后的英文变体词（覆盖 ADWeb/OurTV/重命名结果，兼容 S01E04Preview 无点写法）。
            se_match = _SE_ANCHOR_RE.search(cleaned)
            if se_match:
                tail_start = se_match.end()
                for en_match in _POST_SE_EN_VARIANT_RE.finditer(cleaned, pos=tail_start):
                    canonical = _canonicalize_en_token(en_match.group("token"))
                    if not _is_false_plus_match(cleaned, en_match.start("token"), canonical):
                        return canonical

            # 2. 季集之前的明确多词英文变体短语（如 UBWEB 的 Extra.Version / Advanced.Bonus.Scene）。
            phrase_match = _PHRASE_EN_VARIANT_RE.search(cleaned)
            if phrase_match:
                canonical = _canonicalize_en_token(phrase_match.group("token"))
                if not _is_false_plus_match(cleaned, phrase_match.start("token"), canonical):
                    return canonical

        # 3. 纯 ASCII 标题快速短路，跳过中文衍生词扫描。
        if not cleaned.isascii():
            for zh_match in _ZH_VARIANT_RE.finditer(cleaned):
                canonical = _canonicalize_zh_token(zh_match.group("token"))
                if not _is_false_pure_match(cleaned, zh_match.start("token"), canonical):
                    return canonical

        return ""
