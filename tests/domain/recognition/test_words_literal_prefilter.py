"""
验证自定义识别词必需字面量预检：只在 regex 必然不命中时跳过，结果与逐条执行完全一致。
"""

import itertools

import pytest

from app.domain.meta import words as words_module
from app.domain.meta.words import (
    WordsMatcher,
    _compile_single_word_rule,
    _required_literals_for_pattern,
)


@pytest.fixture(autouse=True)
def _clear_words_cache():
    """
    隔离规则束与预检缓存，避免跨用例复用。
    """
    words_module.clear_custom_words_cache()
    yield
    words_module.clear_custom_words_cache()


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("宇宙世紀余話\\s*#?0?(\\d{1,2})", (("宇宙世紀余話",), False)),
        ("(?i)(Gundam)[.\\s_]+00(?=[.\\s_]+S\\d{1,2}E\\d{1,3})", (("gundam",), True)),
        ("(?i)(?:药屋少女的呢喃|The[ ._-]*Apothecary[ ._-]*Diaries)", (("药屋少女的呢喃", "apothecary"), True)),
        ("(?i)(CHS|GB|SC)(&|_)(CHT|BIG5|TC)", (("chs", "gb", "sc"), True)),
    ],
)
def test_required_literals_are_extracted_from_sequences_and_branches(pattern, expected):
    """
    连续字面量取最长必需片段，整体分支取各分支必需片段的并集。
    """
    assert _required_literals_for_pattern(pattern) == expected


@pytest.mark.parametrize(
    "pattern",
    [
        "(abc){e<=1}",  # regex 模糊匹配，标准库会当作字面量
        "(abc){1<=e<=2}",
        "[[:digit:]]abc",  # POSIX 字符类，标准库会解析成集合加字面量 ]
        "\\p{Han}+abc",  # 标准库不支持
        "(?x) a b c",  # 详细模式下空白语义存在差异
        "a(b|)c",  # 存在空分支时没有可用的必需字面量
        "(?i)ß",  # 非 ASCII 且有大小写映射的字符不参与忽略大小写预检
    ],
)
def test_prefilter_is_disabled_when_semantics_may_differ(pattern):
    """
    标准库与 regex 语义可能不一致或无足够长字面量时，放弃预检并始终执行正则。
    """
    assert _required_literals_for_pattern(pattern) == (None, False)


def test_rules_with_errors_keep_running_to_preserve_warnings():
    """
    非法替换正则不附加预检，执行期仍按原语义记录告警。
    """
    rule = _compile_single_word_rule("Foo(bar => baz")
    assert rule is not None
    assert rule.required_literals is None


@pytest.mark.parametrize(
    "title",
    [
        "Gundam 00 S01E05 1080p",
        "GUNDAM.00.S02E01",
        "gundam_00_S01E01",
        "ſtraight Kelvin ıd test",  # regex 忽略大小写可把 ſ/K/ı 匹配到 ASCII 字母
        "药屋少女的呢喃 第二季 第05集",
        "The.Apothecary.Diaries.S02E05",
        "CHS&CHT 1080p",
        "Nothing to match here",
    ],
)
def test_prefilter_produces_identical_results_to_unfiltered_execution(title):
    """
    带预检的规则束与剥离预检后的逐条执行结果完全一致，包括 Unicode 特殊大小写折叠。
    """
    words = [
        "(?i)(Gundam)[.\\s_]+00(?=[.\\s_]+S\\d{1,2}E\\d{1,3}) => \\1 OO",
        "(?i)straight => STRAIGHT",
        "(?i)kelvin => KELVIN",
        "(?i)id test => ID-TEST",
        "(?i)(?:药屋少女的呢喃|The[ ._-]*Apothecary[ ._-]*Diaries) => 药屋少女的呢喃",
        "(?i)(CHS|GB|SC)(&|_)(CHT|BIG5|TC) => 简繁",
        "1080p",
    ]
    rules = tuple(rule for word in words if (rule := _compile_single_word_rule(word)) is not None)
    assert any(rule.required_literals for rule in rules)
    plain = tuple(
        words_module.dataclass_replace(rule, required_literals=None, required_ignorecase=False) for rule in rules
    )

    filtered = WordsMatcher._apply_compiled_rules(title, None, rules)  # pylint: disable=protected-access
    unfiltered = WordsMatcher._apply_compiled_rules(title, None, plain)  # pylint: disable=protected-access

    assert filtered == unfiltered


def test_prefilter_rechecks_literals_after_an_earlier_rule_rewrites_the_title():
    """
    前序规则改写标题后，后续规则基于改写后的标题重新预检，可命中新出现的字面量。
    """
    words = ["(?i)foo => BarBaz", "(?i)barbaz => 命中"]
    rules = tuple(rule for word in words if (rule := _compile_single_word_rule(word)) is not None)
    for title in ("foo", "FOO 2026", "xfoox"):
        result = WordsMatcher._apply_compiled_rules(title, None, rules)  # pylint: disable=protected-access
        assert "命中" in result[0]
        assert result[2] == words


def test_prefilter_matches_regex_on_random_case_variants():
    """
    对字面量的全部大小写组合与 Unicode 等价字符，预检放行结果与 regex 实际命中保持一致。
    """
    rule = _compile_single_word_rule("(?i)kis => X")
    assert rule is not None and rule.required_literals == ("kis",)
    variants = ["".join(chars) for chars in itertools.product("kKK", "iIıİ", "sSſ")]
    for text in variants:
        expected = bool(rule.replace_re.search(text))
        result = WordsMatcher._apply_compiled_rules(text, None, (rule,))  # pylint: disable=protected-access
        assert bool(result[2]) == expected, text
