"""
过滤规则静态冲突分析的保守性、表达式语义与预算边界。
"""

from collections.abc import Mapping

import pytest

import app.domain.filtering as filtering
from app.domain.filtering import MAX_PATTERN_LENGTH, RuleConflictAnalysis, analyze_rule_conflicts, parse_seeders


def _analyze(expression: object, **rules: Mapping[str, object]) -> RuleConflictAnalysis:
    """
    使用已解析的单优先级表达式运行纯领域检查。
    """
    return analyze_rule_conflicts(
        parsed_groups={"测试组": [expression]},
        custom_rules=[{"id": rule_id, **values} for rule_id, values in rules.items()],
        builtin_rules={},
    )


def _codes(result: RuleConflictAnalysis) -> set[str]:
    """
    仅提取有完整证据的冲突代码，未知结果不算冲突。
    """
    return {item.code for item in result.diagnostics if item.status == "conflict"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [("0", (0, None)), ("5", (5, None)), ("1-10", (1, 10)), ("10-10", (10, 10)), (" 1 - 10 ", (1, 10))],
)
def test_parse_seeders_returns_minimum_and_optional_inclusive_maximum(value: str, expected: tuple[int, int | None]) -> None:
    """
    做种人数允许单一下限及含边界的非负整数区间。
    """
    assert parse_seeders(value) == expected


@pytest.mark.parametrize("value", ["", "-1", "+1", "1.5", "1-", "-10", "1-10-20", "10-1"])
def test_parse_seeders_rejects_invalid_ranges(value: str) -> None:
    """
    做种人数范围缺失端点、包含非整数或倒序时提供中文校验错误。
    """
    with pytest.raises(ValueError, match="做种人数"):
        parse_seeders(value)


@pytest.mark.parametrize(
    ("expression", "conflict"),
    [
        (["A", "and", ["not", "A"]], True),
        ([["A", "and", ["not", "A"]], "or", "B"], False),
        (["not", ["A", "or", ["not", "A"]]], True),
        (["not", ["A", "and", ["not", "A"]]], False),
    ],
)
def test_boolean_conflicts_respect_all_or_branches(expression: object, conflict: bool) -> None:
    """
    验证布尔矛盾只有覆盖全部候选分支才使整个优先级无解。
    """
    result = _analyze(expression, A={}, B={})
    assert bool(_codes(result)) is conflict


@pytest.mark.parametrize(
    ("levels", "sources"),
    [
        ([["A", "or", "B"], ["A", "and", "C"]], [1]),
        (["A", None, "B", ["A", "or", "B"]], [1, 3]),
        ([["not", ["A", "or", "B"]], [["not", "A"], "and", ["not", "B"], "and", "C"]], [1]),
        ([["A", "and", "B"], ["A", "and", ["not", "B"]], "A"], [1, 2]),
        ([["A", "and", "B"], ["C", "and", ["not", "B"]], "A"], []),
        (["A", ["A", "or", "B"]], []),
        (["A", [["B", "and", ["not", "B"]], "or", "A"]], [1]),
        (["A", ["A", "and", ["not", "A"]]], []),
    ],
)
def test_logic_priorities_require_full_coverage_by_earlier_levels(levels, sources) -> None:
    """
    验证否定、析取、多档共同覆盖和历史占位；单个仍可优先命中的分支就能排除整个提示。
    """
    result = analyze_rule_conflicts(
        parsed_groups={"同组": levels, "其他组": ["A"]}, custom_rules=[], builtin_rules={"A": {}, "B": {}, "C": {}},
    )
    warnings = [item for item in result.diagnostics if item.status == "warning"]
    if sources:
        warning, = warnings
        assert (warning.code, warning.group_name, warning.priority) == ("rule_logic_shadowed", "同组", len(levels))
        assert "、".join(f"P{index}" for index in sources) in warning.message
    else:
        assert not warnings


def test_logic_priorities_skip_incomplete_disjunction_without_losing_other_evidence() -> None:
    """
    超限前档保留未知，不能把未完成的或分支用于推断。其他档位仍能相互比较。
    """
    large = " or ".join(f"A{i}" for i in range(filtering.MAX_BRANCHES + 1)).split()
    result = analyze_rule_conflicts(
        parsed_groups={"通用": [large, "A0", ["A0", "and", "B"]]}, custom_rules=[], builtin_rules={"A0": {}, "B": {}},
    )
    assert not result.complete
    assert [(item.priority, item.code) for item in result.diagnostics if item.status == "warning"] == [
        (3, "rule_logic_shadowed"),
    ]


@pytest.mark.parametrize(
    ("groups", "expected"),
    [
        ({"前置": [["not", "A"]], "电影": ["A", "C"]}, [("电影", 1, "rule_chain_conflict")]),
        ({"前置": [["not", "A"], "C"], "电影": ["A"]}, []),
        ({"前置": ["A"], "电影": [[["not", "A"], "or", "C"]]}, []),
        ({"前置": ["A"], "电影": ["B"]}, [("电影", 1, "rule_chain_exclusive")]),
        ({"前置": ["A"], "电影": [["B", "or", "C"]]}, []),
        ({"前置": ["A"], "电影": [["A", "and", "C"], "C"]}, [("电影", 2, "rule_chain_shadowed")]),
        ({"前置": ["A"], "电影": ["C", ["A", "and", "C"]]}, []),
        ({"前置": ["A"], "电影": ["A", ["C", "and", ["not", "C"]]]}, []),
        ({"前置": ["A", "C"], "筛选": [["not", "C"]], "电影": [["not", "A"]]},
         [("电影", 1, "rule_chain_conflict")]),
        ({"前置": ["A"], "电影": [None], "下一组": ["B"]}, [("电影", 0, "rule_chain_limit")]),
        ({"前置": ["A"], "电影": [["not", "A"]], "下一组": ["C"]}, [("电影", 1, "rule_chain_conflict")]),
    ],
)
def test_selected_rule_chain_keeps_alternative_paths_and_only_reports_new_restrictions(groups, expected) -> None:
    """
    任一档、任一 OR 路径仍可行就保留；无法解析时禁止用半条过滤链推断后续优先级。
    """
    diagnostics = filtering.analyze_rule_chain(
        parsed_groups=groups, scopes={name: ("", "") for name in groups},
        definitions={"A": {"conflict_groups": ["格式"]}, "B": {"conflict_groups": ["格式"]}, "C": {}},
    )
    assert [(item.group_name, item.priority, item.code) for item in diagnostics] == expected
    assert all(item.status in {"warning", "unknown"} for item in diagnostics)


@pytest.mark.parametrize(
    ("before", "after", "shadowed"),
    [
        (["B"], ["A", "C"], True),
        ([["not", "A"]], [["not", "B"], "C"], True),
        (["A"], ["B", "C"], False),
        (["B", "C"], ["A", "C"], False),
        (["B"], [["A", "and", "D"], "C"], False),
        (["C"], ["A", "B"], False),
    ],
)
def test_chain_pattern_coverage_checks_all_paths_and_ignores_standalone_shadowing(before, after, shadowed) -> None:
    """
    前置通过 HDR10 就一定命中后组的 HDR。反向或另有可行路径时仍能优先命中后档。
    """
    result = filtering.analyze_rule_chain(
        parsed_groups={"前置": before, "电影": after}, scopes={"前置": ("", ""), "电影": ("电影", "")},
        definitions={"A": {"include": "HDR"}, "B": {"include": "HDR10"}, "C": {"include": "WEB"}, "D": {}},
    )
    assert [(item.code, item.priority) for item in result] == ([("rule_chain_shadowed", 2)] if shadowed else [])


def test_chain_media_scopes_limit_intersections_and_preserve_general_groups() -> None:
    """
    全局、主类型与分类条件按实际顺序参与，互不相干的同名分类不得叠加。
    """
    scopes = {
        "通用": ("", ""), "电影": ("电影", ""), "动画": ("电影", "动画"),
        "外语": ("电影", "外语"), "剧集": ("电视剧", "动画"), "后置": ("", ""),
    }
    result = filtering.analyze_rule_chain(
        parsed_groups={
            "通用": ["A"], "电影": [["not", "A"], "B"], "动画": ["C"],
            "外语": [["not", "C"]], "剧集": [["not", "B"]], "后置": [["not", "C"]],
        },
        scopes=scopes, definitions={"A": {}, "B": {}, "C": {}},
    )
    assert [(item.group_name, item.priority, item.rule_ids) for item in result] == [
        ("电影", 1, ("A",)), ("后置", 1, ("C",)),
    ]
    assert "电影 / 动画" in result[-1].message


def test_chain_limit_does_not_skip_other_media_types() -> None:
    """
    电影层级超限不能阻断电视剧与通用前置条件的比较。
    """
    result = filtering.analyze_rule_chain(
        parsed_groups={"通用": ["A"], "电影": [None], "剧集": [["not", "A"]]},
        scopes={"通用": ("", ""), "电影": ("电影", ""), "剧集": ("电视剧", "")}, definitions={"A": {}},
    )
    assert [(item.group_name, item.code) for item in result] == [
        ("电影", "rule_chain_limit"), ("剧集", "rule_chain_conflict"),
    ]


def test_local_pattern_limit_preserves_independent_conflicts_without_dropping_or_paths() -> None:
    """
    复杂条件 X 既不能掩盖同层和前置组的独立证据，也不能让仍可行的 OR 分支被丢弃。
    """
    rules = {
        "X": {"include": "(a|b){7}"}, "A": {"exclude": "HDR", "size_range": ">100"},
        "B": {"include": "HDR10"}, "C": {"size_range": "<50"},
    }
    conjunction = ["X", "and", "A", "and", "B", "and", "C"]
    result = _analyze(conjunction, **rules)
    assert _codes(result) == _codes(_analyze(conjunction[2:], **rules))
    assert len(_codes(result)) == 2 and not result.complete
    assert not _codes(_analyze([conjunction, "or", "X"], **rules))
    chain = filtering.analyze_rule_chain(
        parsed_groups={"前置": [["X", "and", "A"]], "后续": ["B", "C"]},
        scopes={"前置": ("", ""), "后续": ("", "")}, definitions=rules,
    )
    assert [(item.priority, item.rule_ids) for item in chain if item.status == "warning"] == [
        (1, ("A", "B")), (2, ("A", "C")),
    ]


def test_chain_pattern_and_size_constraints_ignore_tmdb_bypasses_and_unknowns() -> None:
    """
    前序正则和区间都能独立限制后序档，含 TMDB 旁路的规则不能据此排除。
    """
    result = filtering.analyze_rule_chain(
        parsed_groups={"前置": ["A"], "后续": ["B", "C", "D"]},
        scopes={"前置": ("", ""), "后续": ("", "")},
        definitions={
            "A": {"exclude": "HDR", "size_range": "<50"}, "B": {"include": "HDR10"},
            "C": {"size_range": ">51"}, "D": {"tmdb": "Animation", "include": "HDR10"},
        },
    )
    assert [(item.priority, item.rule_ids) for item in result] == [(1, ("A", "B")), (2, ("A", "C"))]


def test_unparsed_historical_level_reports_unknown_without_shifted_priority() -> None:
    """
    旧表达式解析失败占据其原位置，后续层级仍保持实际优先级。
    """
    result = analyze_rule_conflicts(
        parsed_groups={"legacy": [None, ["A", "and", "B"]]},
        custom_rules=[
            {"id": "A", "conflict_groups": ["edition"]},
            {"id": "B", "conflict_groups": ["edition"]},
        ],
        builtin_rules={},
    )
    assert [(item.status, item.priority) for item in result.diagnostics] == [
        ("unknown", 1),
        ("conflict", 2),
    ]


@pytest.mark.parametrize(
    ("expression", "conflict"),
    [
        (["A", "and", "B"], True),
        (["A", "and", ["B", "and", "C"]], True),
        (["A", "or", "B"], False),
        (["A", "and", ["B", "or", "C"]], False),
        (["not", ["A", "and", "B"]], False),
        (["A", "and", ["not", "B"]], False),
    ],
)
def test_declared_groups_are_positive_local_selection_constraints(expression: object, conflict: bool) -> None:
    """
    验证手工声明仅约束直接正向 AND 块，相邻 AND 可以展平。
    """
    result = _analyze(
        expression, A={"conflict_groups": ["resolution"]}, B={"conflict_groups": ["resolution", "custom"]}, C={}
    )
    assert ("rule_declared_conflict" in _codes(result)) is conflict


def test_declared_group_reports_each_independent_rule_pair() -> None:
    """
    验证互斥组三项选择分别保留每一对稳定证据。
    """
    result = _analyze(
        ["A", "and", "B", "and", "C"],
        A={"conflict_groups": ["resolution"]},
        B={"conflict_groups": ["resolution"]},
        C={"conflict_groups": ["resolution"]},
    )
    conflicts = [item for item in result.diagnostics if item.code == "rule_declared_conflict"]
    assert {item.rule_ids for item in conflicts} == {("A", "B"), ("A", "C"), ("B", "C")}


def test_custom_override_does_not_inherit_builtin_declarations() -> None:
    """
    验证历史自定义同 ID 覆盖内置时，检查使用实际运行的整条定义。
    """
    result = analyze_rule_conflicts(
        parsed_groups={"测试组": [["4K", "and", "1080P"]]},
        custom_rules=[{"id": "4K", "include": "archive"}],
        builtin_rules={"4K": {"conflict_groups": ["resolution"]}, "1080P": {"conflict_groups": ["resolution"]}},
    )
    assert not _codes(result)


@pytest.mark.parametrize(
    ("field", "first", "second", "conflict"),
    [
        ("size_range", "0-100", "101-200", True),
        ("size_range", "0-100", "100-200", False),
        ("size_range", ">100", "<99", True),
        ("size_range", "<100", ">100", False),
        ("size_range", "500", "0-499", True),
        ("size_range", "500", "400-500", False),
        ("publish_time", "100", "0-99", True),
        ("publish_time", "100", "100-200", False),
        ("seeders", "1", "100", False),
        ("seeders", "1-10", "10-20", False),
        ("seeders", "1-10", "11-20", True),
        ("seeders", "5", "1-4", True),
        ("seeders", "5", "5-6", False),
    ],
)
def test_numeric_intersections_preserve_runtime_boundaries(
    field: str,
    first: str,
    second: str,
    conflict: bool,
) -> None:
    """
    验证大小、人数和发布时间的闭区间交集与单值下限边界。
    """
    result = _analyze(["A", "and", "B"], A={field: first}, B={field: second})
    assert ("rule_numeric_conflict" in _codes(result)) is conflict


@pytest.mark.parametrize(
    ("include", "exclude", "conflict"),
    [
        ("HDR10", "HDR", True),
        ("HDR10", r"\bHDR\b", False),
        ("4K|1080P", "4K", False),
        ("4K|1080P", "4K|1080P", True),
        ("1080[pi]", "1080", True),
        ("Blu-?Ray", "BluRay", False),
        ("Blu-?Ray", "BluRay|Blu-Ray", True),
        ("H[12]{2}", "H11|H12|H21|H22", True),
        ("a{,2}", "a|aa", False),
        ("foo.*bar", "foo", True),
        ("foobar", "foo.*bar", False),
        (r"a(?:bc)+d", "abcd", False),
        (r"^HDR$", "HDR", True),
        ("HDR10", "^HDR$", False),
        ("HDR", "H?", True),
        ("ab", "a++b", False),
        ("HDR", "(?!a)HDR", False),
        (r"\x41", "41", False),
        (r"\u0041", "0041", False),
        (r"(a)\1", "1", False),
        ("STRASSE", "straße", False),
        ("i", "(?a)i", False),
        ("(?a)i", "i", False),
        ("(?<=a+)HDR", "(?<=a+)HDR", False),
        ("hdr10", "HDR", True),
    ],
)
def test_regex_proofs_keep_include_and_exclude_abstractions_directional(
    include: str,
    exclude: str,
    conflict: bool,
) -> None:
    """
    验证必要字面量与足以排除的字面量方向不同，复杂语义不能造成误报。
    """
    result = _analyze(["A", "and", "B"], A={"include": include}, B={"exclude": exclude})
    assert ("rule_pattern_conflict" in _codes(result)) is conflict


def test_include_options_are_or_and_all_must_be_excluded() -> None:
    """
    验证列表中存在未覆盖的包含候选时不能证明整条规则矛盾。
    """
    result = _analyze(["A", "and", "B"], A={"include": ["HDR", "SDR"]}, B={"exclude": "HDR"})
    assert not _codes(result)


def test_each_excluded_include_choice_keeps_independent_evidence() -> None:
    """
    验证包含列表中的每个候选分别保留排除它的规则证据。
    """
    result = _analyze(
        ["A", "and", "B", "and", "C"],
        A={"include": ["HDR", "SDR"]},
        B={"exclude": "HDR"},
        C={"exclude": "SDR"},
    )
    conflicts = [item for item in result.diagnostics if item.code == "rule_pattern_conflict"]
    assert {item.rule_ids for item in conflicts} == {("A", "B"), ("A", "C")}
    assert {item.evidence for item in conflicts} == {
        '{"exclude":"HDR","pattern":"HDR","relation":"same_pattern"}',
        '{"exclude":"SDR","pattern":"SDR","relation":"same_pattern"}',
    }


@pytest.mark.parametrize(
    ("target", "candidate", "conflict"),
    [
        ({"include": "HDR"}, {"include": "HDR10"}, True),
        ({"include": "HDR10"}, {"include": "HDR"}, False),
        ({"include": "HDR"}, {"include": "HDR10|DV"}, False),
        ({"include": "HDR", "exclude": "DV"}, {"include": "HDR10"}, False),
        ({"include": "HDR"}, {"include": "HDR10", "tmdb": {"genre": "动画"}}, False),
    ],
)
def test_negated_pattern_conflicts_require_an_implication_on_every_path(target, candidate, conflict) -> None:
    """
    正向规则必须保证被否定规则成立；仍有可通过的分支或旁路时不阻止保存。
    """
    expression = [["not", "A"], "and", "B"]
    result = _analyze(expression, A=target, B=candidate)
    assert _codes(result) == ({"rule_pattern_conflict"} if conflict else set())
    chain = filtering.analyze_rule_chain(
        parsed_groups={"前置": [["not", "A"]], "电影": ["B"]}, scopes={"前置": ("", ""), "电影": ("电影", "")},
        definitions={"A": target, "B": candidate},
    )
    assert [(item.code, item.rule_ids) for item in chain] == ([("rule_chain_conflict", ("A", "B"))] if conflict else [])


def test_same_complex_pattern_has_direct_contradiction_proof() -> None:
    """
    验证相同有效正则的包含与排除无需理解其内部结构也能证明冲突。
    """
    source = r"(?<![A-Z0-9])FLAC(?![A-Z0-9])"
    result = _analyze(["A", "and", "B"], A={"include": source}, B={"exclude": source})
    conflicts = [item for item in result.diagnostics if item.code == "rule_pattern_conflict"]
    assert len(conflicts) == 1
    assert conflicts[0].message == f"正则「{source}」同时作为包含与排除条件，命中结果必被排除"


def test_universal_exclusion_does_not_duplicate_unconstrained_rules() -> None:
    """
    验证无包含条件的规则只报告自身可证明的全量排除。
    """
    result = _analyze(["A", "and", "B", "and", "C"], A={}, B={"exclude": "H?"}, C={})
    conflicts = [item for item in result.diagnostics if item.code == "rule_pattern_conflict"]
    assert [item.rule_ids for item in conflicts] == [("B",)]
    assert conflicts[0].message == "排除正则「H?」可匹配空文本，规则没有可用资源"


@pytest.mark.parametrize("match", [["title"], ["description", "title"]])
def test_different_matching_domains_never_share_pattern_constraints(match: list[str]) -> None:
    """
    验证不同匹配域及其运行时回退不会被当作同一文本。
    """
    result = _analyze(["A", "and", "B"], A={"include": "HDR"}, B={"exclude": "HDR", "match": match})
    assert not _codes(result)
    assert not result.complete


def test_tmdb_success_path_prevents_text_and_numeric_contradiction_proofs() -> None:
    """
    验证 TMDB 提前成功的可行路径不被后续文本和数值矛盾错误消除。
    """
    result = _analyze(
        ["A", "and", "B"],
        A={"include": "HDR", "size_range": "0-10", "tmdb": {"vote_average": "8"}},
        B={"exclude": "HDR", "size_range": "11-20"},
    )
    assert not _codes(result)
    assert not result.complete


def test_independent_numeric_and_pattern_conflicts_are_all_reported() -> None:
    """
    验证一条规则链上的不同字段和文本矛盾不会被首个发现结果遮住。
    """
    result = _analyze(
        ["A", "and", "B", "and", "C", "and", "D", "and", "E", "and", "F"],
        A={"size_range": "0-10"},
        B={"size_range": "20-30"},
        C={"publish_time": "100"},
        D={"publish_time": "0-50"},
        E={"include": "HDR"},
        F={"exclude": "HDR"},
    )
    conflicts = [item for item in result.diagnostics if item.status == "conflict"]
    assert len(conflicts) == 3
    assert {item.code for item in conflicts} == {"rule_numeric_conflict", "rule_pattern_conflict"}
    evidence = " ".join(item.evidence for item in conflicts)
    assert '"field":"size_range"' in evidence
    assert '"field":"publish_time"' in evidence
    assert '"exclude":"HDR"' in evidence
    assert '"pattern":"HDR"' in evidence


def test_equal_numeric_download_factors_use_runtime_numeric_equality() -> None:
    """
    验证整数和浮点序列化形式相同的计费倍率与运行时比较一致。
    """
    result = _analyze(
        ["A", "and", "B"],
        A={"downloadvolumefactor": 0},
        B={"downloadvolumefactor": 0.0},
    )
    assert not _codes(result)


def test_invalid_historical_numeric_interval_keeps_its_own_evidence() -> None:
    """
    验证单条历史反向区间的矛盾可定位，而不会遮住别的区间问题。
    """
    result = _analyze("A", A={"size_range": "20-10"})
    conflicts = [item for item in result.diagnostics if item.status == "conflict"]
    assert len(conflicts) == 1
    assert conflicts[0].message == "size_range 可取范围下界 20.0 高于上界 10.0"


def test_tmdb_unknown_path_does_not_hide_an_independent_conflict() -> None:
    """
    验证 TMDB 旁路使本规则的其他条件未知，但不吞掉另一对规则的确定矛盾。
    """
    result = _analyze(
        ["A", "and", "B", "and", "C"],
        A={"tmdb": {"vote_average": "8"}, "include": "HDR", "exclude": "HDR"},
        B={"size_range": "0-10"},
        C={"size_range": "20-30"},
    )
    assert {item.rule_ids for item in result.diagnostics if item.status == "conflict"} == {("B", "C")}
    assert any(item.status == "unknown" for item in result.diagnostics)


@pytest.mark.parametrize("source", [
    "[", "(?i:HDR)", "x" * (MAX_PATTERN_LENGTH + 1), "(a|b){7}", "(?a)(?u)a", r"\ud83d", r"[\ud83dA]",
])
def test_unsupported_invalid_and_oversized_patterns_remain_unknown(source: str) -> None:
    """
    验证非法语法及超出分析能力的模式不能被静默报告为已完成分析。
    """
    result = _analyze("A", A={"include": source})
    assert not _codes(result)
    assert not result.complete


@pytest.mark.parametrize("source", ["(a|b){2,}", "ſ"])
def test_unbounded_and_unicode_casefold_semantics_remain_unknown(source: str) -> None:
    """
    验证未完全抽象的重复及 Unicode 忽略大小写语义不能静默结束。
    """
    result = _analyze("A", A={"include": source})
    assert not _codes(result)
    assert not result.complete


def test_possessive_quantifiers_and_unicode_ignorecase_do_not_create_proofs() -> None:
    """
    验证占有量词与 Python 正则的 Unicode 折叠不会被误作普通字面量。
    """
    possessive = _analyze(["A", "and", "B"], A={"include": "ab"}, B={"exclude": "a++b"})
    unicode_case = _analyze(["A", "and", "B"], A={"include": "ſ"}, B={"exclude": "s"})
    assert not _codes(possessive)
    assert not _codes(unicode_case)
    assert not possessive.complete
    assert not unicode_case.complete


def test_ascii_letters_under_unicode_ignorecase_do_not_create_complete_coverage() -> None:
    """
    验证 ASCII 字母类也保留 Unicode IGNORECASE 的额外等价字符，不能误报完整覆盖。
    """
    result = _analyze(
        ["A", "and", "B"],
        A={"include": "[a-z]"},
        B={"exclude": "(?:a|b|c|d|e|f|g|h|i|j|k|l|m|n|o|p|q|r|s|t|u|v|w|x|y|z)"},
    )
    assert not _codes(result)
    assert not result.complete


def test_unavailable_python_regex_parser_falls_back_to_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证内部正则语法入口不可用时保留草稿并返回未知，而非伪造完整证明。
    """
    monkeypatch.setattr(filtering, "_regex_parser", None)
    result = _analyze("A", A={"include": "HDR"})
    assert not _codes(result)
    assert not result.complete


def test_flat_and_left_associative_parsers_report_the_same_conflicts() -> None:
    """
    两种解析器对超过深度上限的长串平铺条件应报告相同的声明互斥和正反冲突。
    """
    terms: list[object] = ["A", "B", *["C"] * 60, ["not", "A"]]
    left: object = terms[0]
    flat = [left]
    for term in terms[1:]:
        left = [left, "and", term]
        flat.extend(["and", term])
    members = {"conflict_groups": ["格式"]}
    expected = _analyze([flat], A=members, B=members, C={})
    assert _codes(expected) == {"rule_declared_conflict", "rule_boolean_conflict"}
    assert _analyze([left], A=members, B=members, C={}) == expected


def test_branch_budget_does_not_turn_partial_enumeration_into_proof() -> None:
    """
    验证布尔候选超限时保留未知，不能只检查已枚举的矛盾分支。
    """
    expression = [[f"A{index}", "or", f"B{index}"] for index in range(7)]
    conjunction: list[object] = []
    for item in expression:
        if conjunction:
            conjunction.append("and")
        conjunction.append(item)
    result = _analyze(conjunction)
    assert not _codes(result)
    assert {item.code for item in result.diagnostics} == {"rule_analysis_limit"}


def test_static_operation_budget_keeps_unfinished_numeric_pairs_unknown() -> None:
    """
    验证组合数值检查触及共享预算时不会返回已遍历前缀的部分证明。
    """
    rule_ids = [f"R{index}" for index in range(256)]
    expression: list[object] = []
    for rule_id in rule_ids:
        if expression:
            expression.append("and")
        expression.append(rule_id)
    rules = {
        rule_id: {
            "size_range": "0-1",
            "publish_time": "100",
            "downloadvolumefactor": index,
            "include": f"{rule_id}{'x' * 64}",
            "exclude": f"{rule_id}{'x' * 64}",
        }
        for index, rule_id in enumerate(rule_ids)
    }
    result = _analyze(expression, **rules)
    assert not _codes(result)
    assert {item.code for item in result.diagnostics} == {"rule_analysis_limit"}


def test_conflict_evidence_does_not_depend_on_display_names_or_rule_order() -> None:
    """
    验证证据可用于旧问题比较，不受展示名称和 AND 顺序影响。
    """
    first = _analyze(["A", "and", "B"], A={"include": "HDR"}, B={"exclude": "HDR"})
    second = _analyze(["B", "and", "A"], A={"include": "HDR", "name": "已改名"}, B={"exclude": "HDR"})
    assert first == second


def test_large_declared_group_reports_bounded_pairs_and_a_limit() -> None:
    """
    超多声明互斥对不需要生成完整组合，保留最后一个位置说明分析未完成。
    """
    members = {f"R{index}": {"conflict_groups": ["edition"]} for index in range(128)}
    result = _analyze(" and ".join(members).split(), **members)
    assert len(result.diagnostics) == filtering.MAX_DIAGNOSTICS
    assert result.diagnostics[-1].code == "rule_analysis_limit"
    assert not result.complete
    assert result.overflowed_declared_groups == (("测试组", 1, "edition", tuple(sorted(members))),)


@pytest.mark.parametrize(
    ("earlier", "current", "covered"),
    [
        ("HDR", "hdr10", True),
        ("HDR10", "HDR", False),
        ("HDR|DV", "HDR10|DV[12]", True),
        (["HDR", "DV"], "HDR10|DV[12]", True),
        ("HDR", ["HDR10", "DV"], False),
        ("HDR", "HDR10|DV", False),
        ("HDR", "^HDR.+", True),
        (r"\bHDR\b", "HDR10", False),
        (r"\bHDR\b", r"\bHDR\b", True),
        ("(?-i:HDR)", "HDR10", False),
        ("(?a)i", "i", False),
        ("[", "[", False),
    ],
)
def test_pattern_priorities_require_every_include_branch(earlier: object, current: object, covered: bool) -> None:
    """
    后档的任一包含候选和正则分支都要满足前档，必要片段只能用于后档。
    """
    result = filtering.analyze_pattern_priorities(
        parsed_groups={"画质": ["A", "B"]},
        custom_rules=[{"id": "A", "include": earlier}, {"id": "B", "include": current}],
    )
    assert [(item.code, item.status) for item in result] == ([("rule_pattern_shadowed", "warning")] if covered else [])


@pytest.mark.parametrize(
    ("earlier", "current", "covered"),
    [
        ({"exclude": "DV"}, {}, False),
        ({"exclude": "DV"}, {"exclude": "WEB"}, False),
        ({"size_range": "0-10"}, {}, False),
        ({"seeders": "3"}, {}, False),
        ({"publish_time": "12"}, {}, False),
        ({"downloadvolumefactor": 0}, {}, False),
        ({"match": ["title"]}, {}, False),
        ({}, {"tmdb": {"genre": "动画"}}, False),
        ({"exclude": "DV"}, {"exclude": "DV", "size_range": "0-10"}, True),
    ],
)
def test_pattern_priorities_respect_other_constraints(
    earlier: Mapping[str, object], current: Mapping[str, object], covered: bool,
) -> None:
    """
    验证其他条件不能被包含关系掩盖，后档增加限制仍可证明覆盖。
    """
    result = filtering.analyze_pattern_priorities(
        parsed_groups={"画质": ["A", "B"]},
        custom_rules=[{"id": "A", "include": "HDR", **earlier}, {"id": "B", "include": "HDR10", **current}],
    )
    assert bool(result) is covered


def test_pattern_priorities_prove_all_positive_terms_and_keep_historical_positions() -> None:
    """
    每个前档条件都要有相同 ID 或正则覆盖证据，历史占位不改变档号，其他组独立分析。
    """
    result = filtering.analyze_pattern_priorities(
        parsed_groups={
            "画质": [None, ["A", "and", "UHD", "and", "C"], None, ["UHD", "and", ["B", "and", "D"]]],
            "缺正则": [["A", "and", "C"], "B"],
            "缺内置": [["A", "and", "UHD"], "B"],
            "其他": ["B", "A"],
        },
        custom_rules=[
            {"id": "A", "include": "HDR"}, {"id": "B", "include": "HDR10"},
            {"id": "C", "include": "WEB"}, {"id": "D", "include": "WEB-DL"},
        ],
    )
    assert [(item.group_name, item.priority, item.rule_ids) for item in result] == [("画质", 4, ("A", "B", "C", "D"))]
    assert "第 2 档" in result[0].message
    assert "HDR10" in result[0].message and "WEB-DL" in result[0].message


def test_pattern_priorities_skip_literal_subsets_negations_and_disjunctions() -> None:
    """
    纯 ID 重复或子集即使还存在正则覆盖也只提示一次，复杂表达式不拆成单项推导。
    """
    result = filtering.analyze_pattern_priorities(
        parsed_groups={
            "重复": ["A", "A", ["A", "and", "B"]],
            "子集": ["A", "UHD", ["B", "and", "UHD"]],
            "复杂": [["not", "A"], ["A", "or", "UHD"], "B"],
            "后档": ["A", ["B", "or", "UHD"], ["B", "and", ["not", "UHD"]]],
        },
        custom_rules=[{"id": "A", "include": "HDR"}, {"id": "B", "include": "HDR10"}],
    )
    assert result == ()


def test_pattern_priorities_keep_proven_warnings_and_mark_overflow() -> None:
    """
    超限只标在对应档，前后的可分析档仍能相互比较，不能凭部分展开结果证明覆盖。
    """
    result = filtering.analyze_pattern_priorities(
        parsed_groups={"画质": ["A", "X", "B", "C"]},
        custom_rules=[
            {"id": "A", "include": "HDR"}, {"id": "B", "include": "HDR10"},
            {"id": "C", "include": "HDR(a|b){7}"}, {"id": "X", "include": "x" * (MAX_PATTERN_LENGTH + 1)},
        ],
    )
    assert [(item.priority, item.code, item.status) for item in result] == [
        (2, "rule_pattern_limit", "unknown"), (3, "rule_pattern_shadowed", "warning"),
        (4, "rule_pattern_limit", "unknown"),
    ]


def test_pattern_priorities_reserve_the_last_diagnostic_for_truncation() -> None:
    """
    大量覆盖提示达到响应上限时保留最后一个位置说明检查未完成。
    """
    ids = [f"R{index}" for index in range(filtering.MAX_DIAGNOSTICS + 1)]
    result = filtering.analyze_pattern_priorities(
        parsed_groups={"画质": ids}, custom_rules=[{"id": rule_id, "include": "HDR"} for rule_id in ids],
    )
    assert len(result) == filtering.MAX_DIAGNOSTICS
    assert result[-1].code == "rule_pattern_limit" and result[-1].status == "unknown"
