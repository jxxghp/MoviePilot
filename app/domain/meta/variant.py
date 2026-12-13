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
from functools import lru_cache
from typing import Optional

import regex as regex_lib

from app.foundation.singleton import Singleton

# 匹配形如 Pure@HDSWEB、Nest@ADWeb 的子制作组标记，避免把组名前缀误判为内容变体。
_AT_GROUP_RE = re.compile(r"[^\s.\-\[\]()【】（）/\\]+@[^\s.\-\[\]()【】（）/\\]+")


def _has_en_variant_hint(text: str) -> bool:
    """
    使用 CPython 原生 C 子串搜索做快速预检，95%+ 普通影视标题约 1us 内直接短路。

    相比 12 分支正则交替（CPython re 无多字面量 SIMD 预检，约 6us），
    ``str.lower()`` + 内联 ``in`` 实测快约 6 倍。

    :param text: 待预检的标题文本
    :return: 是否包含任意英文内容变体候选词根
    """
    low = text.lower()
    return (
        "plus" in low
        or "preview" in low
        or "pure" in low
        or "extra" in low
        or "immersive" in low
        or "gathering" in low
        or "viewing" in low
        or "warm" in low
        or "vlog" in low
        or "benefit" in low
        or "bonus" in low
        or "uncut" in low
    )


# 定位首个季集标记（S01E01 / S10 / EP04 等），英文单词级变体仅在其后匹配以防误伤片名。
_SE_ANCHOR_RE = re.compile(
    r"(?:^|[\s.\-_\[【(（])(?:S\d{1,3}(?:[\s._\-]?EP?\d{1,4})?|EP?\d{1,4})(?=$|[\s.\-_\]】)）A-Za-z])",
    re.IGNORECASE | re.ASCII,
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
    re.IGNORECASE | re.ASCII,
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
    re.IGNORECASE | re.ASCII,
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
    r"彩蛋|"
    r"特辑|"
    r"先导(?:片)?|"
    r"花絮|番外|未播"
    r")",
    re.IGNORECASE,
)

# 避免把 HDR10 Plus、Dolby Digital Plus、Disney Plus、WOW Presents Plus 等误判为 Plus 变体。
_PLUS_FALSE_PREFIX_RE = re.compile(
    r"(?:HDR10|Digital|Disney|Apple[\s._\-]?TV|Paramount|Discovery|AMC|MGM|ESPN|MAX|"
    r"Presents|Peacock|Bet|Starz|Canal|Crunchyroll|YouTube|Google|Prime)$",
    re.IGNORECASE | re.ASCII,
)

# 避免把 Pure@HDSWEB 等剧集说明中的「去头尾广告纯享版 / 去广告纯享版」误判为综艺纯享衍生。
_PURE_FALSE_PREFIX_RE = re.compile(
    r"(?:广告|头尾|片尾|片头|无广)$",
)

# 预编译英文多词变体的分隔符压缩正则，避免热路径反复调用模块级 re.sub。
_COMPACT_SEP_RE = re.compile(r"[\s._\-]+", re.ASCII)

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
    ("先导", "Preview"),
    ("纯享", "Pure"),
    ("沉浸", "Immersive"),
    ("歌手集结", "Gathering"),
    ("预热直播", "WarmUp"),
    ("观演区", "ViewingRoom"),
    ("陪看", "ViewingRoom"),
    ("福利篇", "Benefit"),
    ("彩蛋", "Bonus"),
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
    :param raw_pattern: 原始正则文本，用于合并构建快速预检正则
    """

    pattern: re.Pattern[str] | regex_lib.Pattern[str]
    label: Optional[str]
    raw_pattern: str


@dataclass(frozen=True, slots=True)
class _CompiledCustomRuleBundle:
    """
    一组已编译的用户自定义内容变体规则及其可选合并预检正则。

    :param rules: 按配置顺序排列的可执行规则元组
    :param prefilter: 当多条规则均可合并为单一标准库正则时的快速短路预检
    """

    rules: tuple[_CompiledCustomVariantRule, ...]
    prefilter: Optional[re.Pattern[str]] = None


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

    单词形式直接命中字典，避免对高频单 token 触发正则替换。

    :param token: 正则捕获的英文变体文本
    :return: 规范化标签
    """
    direct = _EN_CANONICAL_MAP.get(token.casefold())
    if direct is not None:
        return direct
    compact = _COMPACT_SEP_RE.sub("", token).casefold()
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

    仅截取匹配点前 24 字符窗口，避免对超长标题做整串切片扫描。

    :param text: 待检查文本
    :param match_start: 正则匹配起始下标
    :param canonical: 归一化后的变体标签
    :return: 是否属于已知的非变体 Plus 误匹配
    """
    if canonical != "Plus":
        return False
    window = text[max(0, match_start - 24):match_start].rstrip(" ._-[]()【】（）")
    return bool(window and _PLUS_FALSE_PREFIX_RE.search(window))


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
    window = text[max(0, match_start - 12):match_start].rstrip(" ._-[]()【】（）")
    return bool(window and _PURE_FALSE_PREFIX_RE.search(window))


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
    return _CompiledCustomVariantRule(pattern=compiled, label=label, raw_pattern=pattern_text)


@lru_cache(maxsize=64)
def _compile_custom_rules_cached(
    rules: tuple[str, ...],
) -> _CompiledCustomRuleBundle:
    """
    按规则元组做有界 LRU 缓存，并在多条标准库规则时合并生成快速短路预检正则。

    :param rules: 规范化后的用户规则元组
    :return: 可执行的规则包与可选合并预检正则
    """
    compiled = tuple(
        rule
        for raw in rules
        if (rule := _compile_custom_rule(raw)) is not None
    )
    prefilter: Optional[re.Pattern[str]] = None
    if len(compiled) > 1 and all(isinstance(rule.pattern, re.Pattern) for rule in compiled):
        try:
            combined = "|".join(f"(?:{rule.raw_pattern})" for rule in compiled)
            prefilter = re.compile(combined, re.IGNORECASE)
        except re.error:
            prefilter = None
    return _CompiledCustomRuleBundle(rules=compiled, prefilter=prefilter)


def _match_custom_bundle(cleaned: str, normalized_rules: tuple[str, ...]) -> Optional[str]:
    """
    使用合并预检快路径执行用户自定义内容变体规则，返回首个命中标签。

    :param cleaned: 剥离 ``@制作组`` 后的标题文本
    :param normalized_rules: 规范化后的用户规则元组
    :return: 命中的变体标签；未命中返回 None
    """
    bundle = _compile_custom_rules_cached(normalized_rules)
    if not bundle.rules:
        return None
    if bundle.prefilter is not None and not bundle.prefilter.search(cleaned):
        return None
    for rule in bundle.rules:
        matched = rule.pattern.search(cleaned)
        if not matched:
            continue
        if rule.label:
            return rule.label
        token = matched.group(1) if matched.lastindex else matched.group(0)
        if token and token.strip():
            return token.strip()
    return None


@lru_cache(maxsize=4096)
def _match_variant_cached(title: str, normalized_rules: tuple[str, ...]) -> str:
    """
    对 ``(title, normalized_rules)`` 做有界 LRU 缓存，加速目录扫描与 latest 版本清理重复识别。

    规则元组进入缓存键，确保用户修改 ``ContentVariantRules`` 后立即可见且不返回陈旧结果。

    :param title: 资源标题、文件名或目录名
    :param normalized_rules: 规范化后的用户规则元组
    :return: 规范化的内容变体标识；正片返回空字符串
    """
    cleaned = _AT_GROUP_RE.sub("", title) if "@" in title else title

    if normalized_rules:
        custom_hit = _match_custom_bundle(cleaned, normalized_rules)
        if custom_hit:
            return custom_hit

    # 快速预检：普通影视标题不含任何英文变体关键词时跳过全部英文边界与锚点扫描。
    if _has_en_variant_hint(cleaned):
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


def clear_content_variant_cache() -> None:
    """
    清理内容变体规则编译与标题识别的 LRU 缓存。
    """
    _match_variant_cached.cache_clear()
    _compile_custom_rules_cached.cache_clear()


class ContentVariantMatcher(metaclass=Singleton):
    """
    识别影视/综艺标题中的独立内容变体标识（正片返回空字符串）。
    """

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
        raw_rules = rules if rules is not None else get_content_variant_rules()
        normalized_rules = tuple(self.normalize_rules(raw_rules)) if raw_rules else ()
        return _match_variant_cached(title, normalized_rules)
