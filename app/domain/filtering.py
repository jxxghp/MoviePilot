"""
过滤规则的执行明细、人数区间解析及草稿的有界静态冲突分析。
"""

import json
import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Literal, Optional

# 两个引擎共用的逐档事实：原资源下标、适用组下标、从 1 开始的档位、是否命中、按执行顺序记录的规则 ID 和原因。
type FilterLevel = tuple[int, int, int, bool, list[tuple[str, str]]]

# Python 3.14 的内部 AST 入口仅用于读取结构；不存在时分析器保守返回未知。
_regex_parser: Any = getattr(re, "_parser", None)

# 分支及节点上限既限制开销，也防止截断后的不完整证据被当成证明。
ANALYSIS_VERSION = "11"
MAX_PATTERN_LENGTH = 4096
MAX_NODES = 512
MAX_DEPTH = 32
MAX_BRANCHES = 64
MAX_WORDS = 16
MAX_OPERATIONS = 100000
# 每份快照保留最后一个位置说明未完成部分，避免成对证据挤满缓存或响应。
MAX_DIAGNOSTICS = 128
MAX_DIAGNOSTIC_CHARS = 1024
MAX_REPEAT_COUNT = 8
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def parse_seeders(value: str) -> tuple[int, Optional[int]]:
    """
    解析做种人数下限或闭区间。

    单个非负整数表示最小做种人数，两个非负整数之间用连字符表示含边界区间。

    :param value: 非空整数或形如 ``1-10`` 的人数范围
    :return: 最小人数及可选的最大人数
    :raises ValueError: 输入不是非负整数范围，缺少端点或范围倒序
    """
    match = re.fullmatch(r"([0-9]+)(?:\s*-\s*([0-9]+))?", value.strip())
    if not match:
        raise ValueError("做种人数须为非负整数下限或闭区间")
    try:
        lower = int(match[1])
        upper = int(match[2]) if match[2] is not None else None
    except ValueError as error:
        raise ValueError("做种人数范围超出可解析长度") from error
    if upper is not None and lower > upper:
        raise ValueError("做种人数范围起点不能大于终点")
    return lower, upper


def _has_unicode_casefold_alias(character: str) -> bool:
    """
    判断 ASCII I、S、K 字母是否可能匹配 Python Unicode IGNORECASE 的额外字符。

    :param character: 单个正则字面量字符
    :return: 大小写折叠可能引入非 ASCII 等价字符时为 True
    """
    return character.lower() in {"i", "s", "k"}


@dataclass(frozen=True, slots=True)
class RuleConflictDiagnostic:
    """
    一条确定冲突或未完成分析的位置与稳定证据。

    :param code: 不依赖展示文案的诊断代码
    :param status: conflict 表示确定冲突，warning 表示条件性提示，unknown 表示证据不足
    :param group_name: 所属规则组名称
    :param priority: 从 1 开始的优先级位置
    :param rule_ids: 涉及的规则 ID，按字典序去重
    :param message: 中文诊断说明
    :param evidence: 不依赖展示文案的静态证据，覆盖提示可列出参与推导的前档
    """

    code: str
    status: Literal["conflict", "warning", "unknown"]
    group_name: str
    priority: int
    rule_ids: tuple[str, ...]
    message: str
    evidence: str


@dataclass(frozen=True, slots=True)
class RuleConflictAnalysis:
    """
    同一规则快照的静态检查结果。

    :param diagnostics: 确定冲突、非阻断提示和未完成分析的诊断集合
    :param complete: 未遇到不支持语义或预算上限时为 True，不代表证明兼容
    :param overflowed_declared_groups: 诊断截断位置已证明存在的互斥组成员，用于旧冲突兼容判断
    """

    diagnostics: tuple[RuleConflictDiagnostic, ...]
    complete: bool
    overflowed_declared_groups: tuple[tuple[str, int, str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True, slots=True)
class _Expression:
    """
    由现有表达式解析结果构造的不可变布尔节点。

    :param operator: atom、not、and 或 or
    :param rule_id: atom 节点的规则 ID
    :param children: 复合节点的子表达式
    """

    operator: str
    rule_id: str = ""
    children: tuple["_Expression", ...] = ()


@dataclass(slots=True)
class _Budget:
    """
    单次检查共用的确定性操作预算。

    :param remaining: 剩余静态操作数
    :ivar nodes: 当前优先级已转换的布尔节点数
    :ivar pattern_limited: 当前优先级或组合中是否有单条正则展开超限
    """

    remaining: int = MAX_OPERATIONS
    nodes: int = field(default=0, init=False)
    pattern_limited: bool = field(default=False, init=False)

    def spend(self, count: int = 1) -> None:
        """
        消耗操作数，超限时终止尚未完成的推导。
        """
        self.remaining -= count
        if self.remaining < 0:
            raise _AnalysisLimit


class _AnalysisLimit(Exception):
    """
    当前推导触及固定分析预算，调用方必须保留未知路径。
    """


@dataclass(frozen=True, slots=True)
class _Pattern:
    """
    正则每个可能分支的必要片段及可用于排除的完整有限字面量。

    :param branches: 每个候选分支必然包含的字面片段；None 为未知字符屏障
    :param exact: 全式是否可完整表示为无上下文字面量分支
    :param valid: 是否通过 Python 正则的语法编译检查
    """

    branches: tuple[tuple[Optional[str], ...], ...]
    exact: bool
    valid: bool = True


# 单条正则达到局部上限时缓存占位，不重复展开，也不能用作覆盖证明。
_LIMITED_PATTERN = _Pattern(((None,),), False, False)


@dataclass(frozen=True, slots=True)
class _Reason:
    """
    一个 AND 分支不可能成立的证据。

    :param code: 冲突代码
    :param rule_ids: 参与证明的规则 ID
    :param detail: 不包含 ID 的稳定业务证据
    """

    code: str
    rule_ids: tuple[str, ...]
    detail: str


def _evidence(value: object, budget: _Budget) -> str:
    """
    生成与字典顺序无关的稳定证据文本。
    """
    detail = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    budget.spend(len(detail))
    if len(detail) > MAX_DIAGNOSTIC_CHARS:
        raise _AnalysisLimit
    return detail


def _ascii_lower(value: str) -> str:
    """
    仅折叠 ASCII 大小写，避免 Unicode casefold 扩展产生错误证明。
    """
    return value.translate(_ASCII_LOWER)


def _operands(raw: Sequence[object], operator: str, budget: _Budget) -> Iterator[object]:
    """
    Rust 把连续同一运算符解析成左结合二叉树，Python 返回平铺列表。
    先按原顺序展开相同运算符，再计算逻辑嵌套深度，保留不同运算符和否定的边界。
    """
    pending = list(reversed(raw[::2]))
    while pending:
        item = pending.pop()
        if isinstance(item, (list, tuple)) and len(item) == 3 and item[1] == operator:
            budget.spend()
            pending.extend((item[2], item[0]))
            if len(pending) > MAX_NODES:
                raise _AnalysisLimit
        else:
            yield item


def _expression(raw: object, budget: _Budget, depth: int = 0) -> _Expression:
    """
    接收 RuleParser.asList 的结果，保留运算符优先级与分组。
    """
    budget.spend()
    budget.nodes += 1
    if budget.nodes > MAX_NODES:
        raise _AnalysisLimit
    if depth > MAX_DEPTH:
        raise _AnalysisLimit
    if isinstance(raw, str):
        budget.spend(len(raw))
        return _Expression("atom", raw)
    if not isinstance(raw, (list, tuple)) or not raw or len(raw) > MAX_NODES:
        raise _AnalysisLimit
    if len(raw) == 1:
        return _expression(raw[0], budget, depth + 1)
    if len(raw) == 2 and raw[0] == "not":
        return _Expression("not", children=(_expression(raw[1], budget, depth + 1),))
    operators = raw[1::2]
    if len(raw) % 2 == 0 or any(item != operators[0] for item in operators):
        raise _AnalysisLimit
    if operators[0] not in {"and", "or"}:
        raise _AnalysisLimit
    children = tuple(_expression(item, budget, depth + 1) for item in _operands(raw, operators[0], budget))
    flattened = tuple(
        grandchild
        for child in children
        for grandchild in (child.children if child.operator == operators[0] else (child,))
    )
    return _Expression(str(operators[0]), children=flattened)


def _branches(
    node: _Expression,
    budget: _Budget,
    positive: bool = True,
) -> list[frozenset[tuple[str, bool]]]:
    """
    在严格分支上限内按德摩根规则展开布尔约束；任何超限都不截断分支。
    """
    budget.spend()
    if node.operator == "atom":
        return [frozenset({(node.rule_id, positive)})]
    if node.operator == "not":
        return _branches(node.children[0], budget, not positive)
    conjunction = (node.operator == "and") == positive
    result: list[frozenset[tuple[str, bool]]] = [frozenset()] if conjunction else []
    for child in node.children:
        additions = _branches(child, budget, positive)
        if conjunction:
            if len(result) * len(additions) > MAX_BRANCHES:
                raise _AnalysisLimit
            budget.spend(len(result) * len(additions))
            result = [left | right for left in result for right in additions]
        else:
            result.extend(additions)
            if len(result) > MAX_BRANCHES:
                raise _AnalysisLimit
    return result


def _join_patterns(left: _Pattern, right: _Pattern, budget: _Budget) -> _Pattern:
    """
    拼接有限分支，只合并相邻字面量，未知字符屏障不能被跨越。
    """
    if len(left.branches) * len(right.branches) > MAX_BRANCHES:
        raise _AnalysisLimit
    branches = []
    for first in left.branches:
        for second in right.branches:
            budget.spend()
            combined: list[Optional[str]] = []
            literal_parts: list[str] = []
            for piece in (*first, *second):
                if piece is not None:
                    budget.spend(len(piece))
                    literal_parts.append(piece)
                    continue
                if literal_parts:
                    combined.append("".join(literal_parts))
                    literal_parts.clear()
                combined.append(None)
            if literal_parts:
                combined.append("".join(literal_parts))
            if len(combined) > MAX_WORDS:
                raise _AnalysisLimit
            branches.append(tuple(combined))
    return _Pattern(tuple(branches), left.exact and right.exact)


@dataclass(slots=True)
class _PatternParser:
    """
    仅从 CPython 正则语法树抽取受限字面量结构，未知语法不会被执行。

    :param budget: 整次检查共用的操作预算
    :param nodes: 已解析节点数
    :param unicode_sensitive: 是否遇到需要完整 Unicode 忽略大小写语义的节点
    """

    budget: _Budget
    nodes: int = 0
    unicode_sensitive: bool = False

    def parse(self, tokens: Any, depth: int = 0) -> _Pattern:
        """
        解析一串受限正则语法树节点，并组合其必要字面量。
        """
        if depth > MAX_DEPTH:
            raise _AnalysisLimit
        result = _Pattern((("",),), True)
        for operator, argument in tokens:
            self.budget.spend()
            self.nodes += 1
            if self.nodes > MAX_NODES:
                raise _AnalysisLimit
            atom = self._atom(operator, argument, depth)
            result = _join_patterns(result, atom, self.budget)
        return result

    def _literal(self, value: int) -> str:
        """
        转换正则字面量，孤立的 UTF-16 代理码点不能写入 UTF-8 诊断。
        """
        if 0xD800 <= value <= 0xDFFF:
            raise ValueError("正则含代理码点")
        character = chr(value)
        if _has_unicode_casefold_alias(character) or (
            not character.isascii() and character.lower() != character.upper()
        ):
            self.unicode_sensitive = True
        return character

    def _atom(self, operator: Any, argument: Any, depth: int) -> _Pattern:
        """
        转换一个正则语法节点，未支持的语义保留未知屏障。
        """
        if _regex_parser is None:
            return _Pattern(((None,),), False)
        if operator is _regex_parser.LITERAL:
            return _Pattern(((self._literal(argument),),), True)
        if operator is _regex_parser.IN:
            return self._character_class(argument)
        if operator is _regex_parser.BRANCH:
            return self._alternatives(argument[1], depth)
        if operator is _regex_parser.SUBPATTERN:
            return self._subpattern(argument, depth)
        if operator in {_regex_parser.MAX_REPEAT, _regex_parser.MIN_REPEAT}:
            minimum, maximum, contents = argument
            return self._repeat(minimum, maximum, self.parse(contents, depth + 1))
        # 占有量词、断言、反向引用、否定字符类和原子组均不能用于完整语言推导。
        return _Pattern(((None,),), False)

    def _alternatives(self, branches: Any, depth: int) -> _Pattern:
        """
        合并分支上限内的正则分支并保留任一分支的不完整标记。
        """
        alternatives: list[tuple[Optional[str], ...]] = []
        exact = True
        for branch in branches:
            parsed = self.parse(branch, depth + 1)
            alternatives.extend(parsed.branches)
            exact = exact and parsed.exact
            if len(alternatives) > MAX_BRANCHES:
                raise _AnalysisLimit
        return _Pattern(tuple(alternatives), exact)

    def _subpattern(self, argument: Any, depth: int) -> _Pattern:
        """
        展开捕获组和非捕获组；局部 flags 的语义保守标为未知。
        """
        _, added_flags, removed_flags, contents = argument
        if added_flags or removed_flags:
            return _Pattern(((None,),), False)
        return self.parse(contents, depth + 1)

    def _repeat(self, minimum: int, maximum: int, value: _Pattern) -> _Pattern:
        """
        精确展开小型有界重复；其他重复只保留一个必要出现的前缀。
        """
        if maximum <= MAX_REPEAT_COUNT:
            repeated = _Pattern((("",),), True)
            possibilities: list[tuple[Optional[str], ...]] = []
            for count in range(maximum + 1):
                if count >= minimum:
                    possibilities.extend(repeated.branches)
                if len(possibilities) > MAX_BRANCHES:
                    raise _AnalysisLimit
                if count < maximum:
                    repeated = _join_patterns(repeated, value, self.budget)
            return _Pattern(tuple(possibilities), value.exact)
        prefix = _Pattern((("",),), True)
        for _ in range(min(minimum, MAX_REPEAT_COUNT)):
            prefix = _join_patterns(prefix, value, self.budget)
        return _join_patterns(prefix, _Pattern(((None,),), False), self.budget)

    def _character_class(self, tokens: Any) -> _Pattern:
        """
        展开不含否定或类别语义的小型字符类，非 ASCII 范围不参与证明。
        """
        self.nodes += len(tokens)
        self.budget.spend(len(tokens))
        if self.nodes > MAX_NODES:
            raise _AnalysisLimit
        if not tokens or any(operator not in {_regex_parser.LITERAL, _regex_parser.RANGE} for operator, _ in tokens):
            return _Pattern(((None,),), False)
        characters: list[str] = []
        for operator, argument in tokens:
            if operator is _regex_parser.RANGE:
                start, stop = argument
                if not 0 <= start <= stop < 128 or stop - start > MAX_BRANCHES:
                    if stop > 127:
                        self.unicode_sensitive = True
                    return _Pattern(((None,),), False)
                if any(start <= ord(letter) <= stop for letter in "IiSsKk"):
                    self.unicode_sensitive = True
                characters.extend(chr(value) for value in range(start, stop + 1))
            else:
                characters.append(self._literal(argument))
            if len(characters) > MAX_BRANCHES:
                raise _AnalysisLimit
        return _Pattern(tuple((character,) for character in characters), True)


def _pattern_depth(source: str, budget: _Budget) -> None:
    """
    检查正则分组嵌套并计入固定字符预算。
    """
    depth = 0
    in_character_class = False
    escaped = False
    for character in source:
        budget.spend()
        if character == "[" and not escaped:
            in_character_class = True
        elif character == "]" and not escaped and in_character_class:
            in_character_class = False
        elif character == "(" and not escaped and not in_character_class:
            depth += 1
            if depth > MAX_DEPTH:
                raise _AnalysisLimit
        elif character == ")" and not escaped and not in_character_class:
            depth -= 1
        escaped = character == "\\" and not escaped


def _pattern(source: str, budget: _Budget) -> _Pattern:
    """
    按长度和嵌套上限解析 Python 正则语法树，不执行用户正则。
    """
    if len(source) > MAX_PATTERN_LENGTH:
        raise _AnalysisLimit
    _pattern_depth(source, budget)
    invalid = _Pattern(((None,),), False, False)
    if _regex_parser is None:
        return invalid
    try:
        tree = _regex_parser.parse(source, re.IGNORECASE)
        # 全局 ASCII 标志改变忽略大小写的等价类，例如默认 i 能命中 İ，(?a)i 不能。
        if tree.state.flags != re.IGNORECASE | re.UNICODE:
            return invalid
        # 变长后行断言只在编译阶段报错。仅验证语法，不能以采样匹配代替证明。
        if "(?<" in source:
            re.compile(source, re.IGNORECASE)
        parser = _PatternParser(budget)
        parsed = parser.parse(tree)
        if parser.unicode_sensitive:
            return _Pattern(parsed.branches, False, parsed.valid)
        return parsed
    except re.error, ValueError, OverflowError, RecursionError, AttributeError:
        return invalid


def _strings(value: object) -> tuple[str, ...]:
    """
    沿用运行时单字符串或列表形式，空条件表示不限制。
    """
    if not value:
        return ()
    return tuple(str(item) for item in value) if isinstance(value, (list, tuple)) else (str(value),)


def _interval(value: object, field_name: str, budget: _Budget) -> Optional[tuple[float, float]]:
    """
    按运行时闭区间语义解析做种人数、MiB 大小和发布分钟数，未知格式不参与证明。
    """
    text = str(value).strip()
    budget.spend(len(text))
    try:
        if field_name == "seeders":
            minimum, maximum = parse_seeders(text)
            return minimum, maximum if maximum is not None else math.inf
        elif field_name == "size_range" and text.startswith(">"):
            lower = float(text[1:])
            return (lower, math.inf) if math.isfinite(lower) else None
        elif field_name == "size_range" and text.startswith("<"):
            upper = float(text[1:])
            return (0.0, upper) if math.isfinite(upper) else None
        elif "-" in text:
            lower, upper = (float(part.strip()) for part in text.split("-"))
        elif field_name in {"publish_time", "size_range"}:
            lower = float(text)
            return (lower, math.inf) if math.isfinite(lower) else None
        else:
            return None
    except ValueError, TypeError:
        return None
    return (lower, upper) if math.isfinite(lower) and math.isfinite(upper) else None


def _interval_reasons(
    rules: Mapping[str, Mapping[str, object]],
    field_name: str,
    unknown: set[str],
    budget: _Budget,
) -> list[_Reason]:
    """
    列出同一数值字段内每组互不相交的闭区间。
    """
    intervals: dict[str, tuple[float, float]] = {}
    for rule_id, rule in rules.items():
        value = rule.get(field_name)
        if value:
            bounds = _interval(value, field_name, budget)
            if bounds is None:
                unknown.add(rule_id)
            else:
                intervals[rule_id] = bounds
    reasons = []
    ids = sorted(intervals)
    for index, first_id in enumerate(ids):
        first_lower, first_upper = intervals[first_id]
        if first_lower > first_upper:
            reasons.append(
                _Reason(
                    "rule_numeric_conflict",
                    (first_id,),
                    _evidence(
                        {
                            "field": field_name,
                            "lower_bound": first_lower,
                            "upper_bound": first_upper,
                        },
                        budget,
                    ),
                )
            )
        for second_id in ids[index + 1 :]:
            budget.spend()
            second_lower, second_upper = intervals[second_id]
            if first_lower > second_upper:
                lower_id, upper_id = first_id, second_id
            elif second_lower > first_upper:
                lower_id, upper_id = second_id, first_id
            else:
                continue
            reasons.append(
                _Reason(
                    "rule_numeric_conflict",
                    tuple(sorted((lower_id, upper_id))),
                    _evidence(
                        {
                            "field": field_name,
                            "lower_bound": intervals[lower_id][0],
                            "upper_bound": intervals[upper_id][1],
                        },
                        budget,
                    ),
                )
            )
    return reasons


def _factor_reasons(rules: Mapping[str, Mapping[str, object]], unknown: set[str], budget: _Budget) -> list[_Reason]:
    """
    列出所有已知且数值不同的下载计费倍率组合。
    """
    factors = {
        rule_id: rule["downloadvolumefactor"]
        for rule_id, rule in rules.items()
        if rule.get("downloadvolumefactor") is not None
    }
    numeric_factors: dict[str, float] = {}
    for rule_id, value in factors.items():
        budget.spend(len(str(value)))
        try:
            numeric_factors[rule_id] = float(str(value))
        except TypeError, ValueError, OverflowError:
            unknown.add(rule_id)
    finite_factors = {rule_id: value for rule_id, value in numeric_factors.items() if math.isfinite(value)}
    ids = sorted(finite_factors)
    reasons: list[_Reason] = []
    for index, first_id in enumerate(ids):
        for second_id in ids[index + 1 :]:
            budget.spend()
            first_value, second_value = finite_factors[first_id], finite_factors[second_id]
            if first_value == second_value:
                continue
            reasons.append(
                _Reason(
                    "rule_numeric_conflict",
                    tuple(sorted((first_id, second_id))),
                    _evidence({"field": "downloadvolumefactor", "values": sorted((first_value, second_value))}, budget),
                )
            )
    unknown.update(rule_id for rule_id, value in numeric_factors.items() if not math.isfinite(value))
    return reasons


def _numeric_reasons(
    rules: Mapping[str, Mapping[str, object]],
    unknown: set[str],
    budget: _Budget,
) -> list[_Reason]:
    """
    分别检查大小、做种人数、发布时间和下载计费倍率的所有独立矛盾。
    """
    reasons = []
    for field_name in ("size_range", "seeders", "publish_time"):
        reasons.extend(_interval_reasons(rules, field_name, unknown, budget))
    reasons.extend(_factor_reasons(rules, unknown, budget))
    return reasons


def _cached_pattern(source: str, cache: dict[str, _Pattern], budget: _Budget) -> _Pattern:
    """
    解析并复用单个正则的受限静态抽象。
    """
    budget.spend()
    if source not in cache:
        try:
            cache[source] = _pattern(source, budget)
        except _AnalysisLimit:
            if budget.remaining < 0:
                raise
            cache[source] = _LIMITED_PATTERN
    if cache[source] is _LIMITED_PATTERN:
        budget.pattern_limited = True
    return cache[source]


def _required_literal(
    branch: tuple[Optional[str], ...],
    excluded: _Pattern,
    budget: _Budget,
) -> Optional[str]:
    """
    排除正则为有限字面量集合时，寻找本包含分支必然命中的排除项。
    """
    for alternative in excluded.branches:
        budget.spend()
        forbidden = _ascii_lower("".join(piece or "" for piece in alternative))
        for word in branch:
            if word:
                budget.spend(len(word) + len(forbidden))
                if forbidden in _ascii_lower(word):
                    return forbidden
    return None


def _coverage_reasons(
    rule_id: str,
    source: str,
    pattern: _Pattern,
    excludes: Sequence[tuple[str, str, _Pattern]],
    budget: _Budget,
) -> list[_Reason]:
    """
    只在所有包含分支都被排除时返回证据；相同正则与其他覆盖关系分别保留。
    """
    budget.spend(len(excludes))
    identical = [
        _Reason(
            "rule_pattern_conflict",
            tuple(sorted({rule_id, owner})),
            _evidence({"exclude": excluded, "pattern": source, "relation": "same_pattern"}, budget),
        )
        for owner, excluded, parsed in excludes
        if parsed.valid and source == excluded
    ]
    candidates = [item for item in excludes if item[1] != source and item[2].exact]
    reasons: list[_Reason] = []
    for branch in pattern.branches:
        covered = False
        for owner, excluded, parsed in candidates:
            literal = _required_literal(branch, parsed, budget)
            if literal is None:
                continue
            covered = True
            reasons.append(
                _Reason(
                    "rule_pattern_conflict",
                    tuple(sorted({rule_id, owner})),
                    _evidence({"exclude": excluded, "pattern": source, "required_literal": literal}, budget),
                )
            )
        if not covered:
            return identical
    return identical + reasons


def _text_reasons_for_rule(
    rule_id: str,
    rule: Mapping[str, object],
    excludes: Sequence[tuple[str, str, _Pattern]],
    cache: dict[str, _Pattern],
    budget: _Budget,
    unknown: set[str],
) -> list[_Reason]:
    """
    包含候选之间是 OR；即使首项无法证明也要检查后续项是否存在未知语义。
    """
    includes = [(source, _cached_pattern(source, cache, budget)) for source in _strings(rule.get("include"))]
    if any(not pattern.exact for _, pattern in includes):
        unknown.add(rule_id)
    reasons: list[_Reason] = []
    for source, pattern in includes:
        coverage = _coverage_reasons(rule_id, source, pattern, excludes, budget)
        if not coverage:
            return []
        reasons.extend(coverage)
    return reasons


def _text_reasons(
    rules: Mapping[str, Mapping[str, object]],
    cache: dict[str, _Pattern],
    budget: _Budget,
    unknown: set[str],
) -> list[_Reason]:
    """
    仅同域共享排除条件；无上下文即可匹配空串的排除项本身已经排除所有资源。
    """
    domains: dict[tuple[str, ...], dict[str, Mapping[str, object]]] = {}
    for rule_id, rule in rules.items():
        match_fields = _strings(rule.get("match"))
        budget.spend(sum(len(field) for field in match_fields))
        domains.setdefault(match_fields, {})[rule_id] = rule
    if len(domains) > 1:
        unknown.update(rules)
    reasons: list[_Reason] = []
    for matching_rules in domains.values():
        excludes = []
        for rule_id, rule in matching_rules.items():
            for source in _strings(rule.get("exclude")):
                pattern = _cached_pattern(source, cache, budget)
                if not pattern.exact:
                    unknown.add(rule_id)
                if pattern.exact and ("",) in pattern.branches:
                    reasons.append(
                        _Reason(
                            "rule_pattern_conflict",
                            (rule_id,),
                            _evidence({"exclude": source, "excludes_all_text": True}, budget),
                        )
                    )
                else:
                    excludes.append((rule_id, source, pattern))
        for rule_id, rule in matching_rules.items():
            reasons.extend(_text_reasons_for_rule(rule_id, rule, excludes, cache, budget, unknown))
    return reasons


def _reason_message(reason: _Reason) -> str:
    """
    将稳定分析证据格式化为可直接解释的中文冲突依据。
    """
    if reason.code == "rule_boolean_conflict":
        return f"规则 {', '.join(reason.rule_ids)} 同时被要求成立与不成立"
    try:
        detail = json.loads(reason.detail)
    except TypeError, json.JSONDecodeError:
        return "当前 AND 分支存在确定矛盾"
    if reason.code == "rule_declared_conflict":
        return f"同一互斥组「{detail.get('conflict_group', '')}」不能同时选择多条规则"
    if reason.code == "rule_numeric_conflict":
        if detail.get("field") == "downloadvolumefactor":
            values = " 与 ".join(str(value) for value in detail.get("values", []))
            return f"下载计费倍率必须相等，当前条件 {values} 没有交集"
        lower = detail.get("lower_bound")
        upper = detail.get("upper_bound")
        field_name = "做种人数" if detail.get("field") == "seeders" else detail.get("field", "数值")
        if lower > upper:
            return f"{field_name} 可取范围下界 {lower} 高于上界 {upper}"
        return f"{field_name} 条件的范围下界 {lower} 高于另一规则的上界 {upper}"
    if reason.code == "rule_pattern_conflict":
        if detail.get("relation") == "negated_include":
            return f"命中包含正则「{detail['pattern']}」时也会命中被否定的规则「{detail['negated']}」"
        if detail.get("relation") == "same_pattern":
            return f"正则「{detail.get('pattern', '')}」同时作为包含与排除条件，命中结果必被排除"
        if detail.get("excludes_all_text"):
            return f"排除正则「{detail.get('exclude', '')}」可匹配空文本，规则没有可用资源"
        required = detail.get("required_literal", "")
        excluded = detail.get("exclude", "")
        return (
            f"包含条件要求文本「{required}」，排除正则「{excluded}」必然命中"
            if required
            else "包含与排除正则无法同时满足"
        )
    return "当前 AND 分支存在确定矛盾"


def _branch_reason(
    branch: frozenset[tuple[str, bool]],
    definitions: Mapping[str, Mapping[str, object]],
    cache: dict[str, _Pattern],
    budget: _Budget,
    unknown: set[str],
) -> list[_Reason]:
    """
    独立检查一个完整 AND 分支；TMDB 旁路规则不能贡献强制文本或数值约束。
    """
    budget.spend(len(branch))
    positives = {rule_id for rule_id, positive in branch if positive}
    negatives = {rule_id for rule_id, positive in branch if not positive}
    opposite = positives & negatives
    reasons: list[_Reason] = []
    reasons.extend(_Reason("rule_boolean_conflict", (rule_id,), "opposite_literals") for rule_id in sorted(opposite))
    negatives -= opposite
    unknown.update(negatives)
    rules = {}
    for rule_id in sorted(positives):
        rule = definitions.get(rule_id)
        if rule is None or rule.get("tmdb"):
            unknown.add(rule_id)
        else:
            rules[rule_id] = rule
    reasons.extend(_numeric_reasons(rules, unknown, budget))
    reasons.extend(_text_reasons(rules, cache, budget, unknown))
    if negatives:
        candidates = [name for name, rule in rules.items() if rule.get("include")]
        for target in sorted(negatives):
            source = _pattern_source(target, candidates, definitions, cache, budget)
            if source is None:
                continue
            evidence = _evidence({
                "relation": "negated_include",
                "pattern": rules[source]["include"],
                "negated": definitions[target]["include"],
            }, budget)
            reasons.append(_Reason("rule_pattern_conflict", tuple(sorted((target, source))), evidence))
    return reasons


def _declared_conflicts(
    node: _Expression,
    definitions: Mapping[str, Mapping[str, object]],
    budget: _Budget,
    memberships: list[tuple[str, tuple[str, ...]]],
) -> Iterator[_Reason]:
    """
    声明组只约束同一正向 AND 块，不作为 OR 或 NOT 的逻辑公理。
    """
    budget.spend()
    if node.operator == "not":
        return
    if node.operator == "and":
        members: dict[str, set[str]] = {}
        for child in node.children:
            if child.operator == "atom":
                for name in _strings(definitions.get(child.rule_id, {}).get("conflict_groups")):
                    budget.spend(len(name))
                    members.setdefault(name, set()).add(child.rule_id)
        for name, ids in sorted(members.items()):
            if len(ids) > 1:
                memberships.append((name, tuple(sorted(ids))))
            for pair in combinations(sorted(ids), 2):
                budget.spend()
                yield _Reason("rule_declared_conflict", pair, _evidence({"conflict_group": name}, budget))
    for child in node.children:
        yield from _declared_conflicts(child, definitions, budget, memberships)


type _RuleBranch = frozenset[tuple[str, bool]]


def _cross_membership(
    previous: _RuleBranch, current: _RuleBranch, definitions: Mapping[str, Mapping[str, object]], budget: _Budget,
) -> Optional[_Reason]:
    """
    只比较来自不同组的正向成员。声明表达选择偏好，不能从匹配路径中删去这些分支。
    """
    members: dict[str, set[str]] = {}
    for rule_id, positive in previous:
        if positive:
            for name in _strings(definitions.get(rule_id, {}).get("conflict_groups")):
                budget.spend(len(name) + 1)
                members.setdefault(name, set()).add(rule_id)
    for rule_id, positive in sorted(current):
        if not positive:
            continue
        for name in _strings(definitions.get(rule_id, {}).get("conflict_groups")):
            budget.spend(len(name) + 1)
            others = members.get(name, set()) - {rule_id}
            if others:
                ids = tuple(sorted((rule_id, min(others))))
                return _Reason("rule_declared_conflict", ids, _evidence({"conflict_group": name}, budget))
    return None


class _RuleChain:
    """
    对一个媒体范围内按顺序执行的规则组求交。组内任一档通过即可，后组继承全部可行分支。
    """

    def __init__(
        self, definitions: Mapping[str, Mapping[str, object]], budget: _Budget, cache: dict[str, _Pattern],
    ) -> None:
        """
        同一次模拟的不同媒体范围共享正则缓存及预算，组合路径各自独立。
        """
        self.definitions = definitions
        self.budget = budget
        self.cache = cache
        self.paths: set[_RuleBranch] = {frozenset()}
        self.previous: list[str] = []
        self.limited = False

    def _reason(self, branch: _RuleBranch) -> Optional[_Reason]:
        """
        先判断 ID 正反冲突。内置正则局部展开超限时保留该路径，继续检查其他已知约束。
        """
        self.budget.spend(len(branch))
        opposite = [rule_id for rule_id, positive in branch if positive and (rule_id, False) in branch]
        if opposite:
            return _Reason("rule_boolean_conflict", (min(opposite),), "opposite_literals")
        try:
            reasons = _branch_reason(branch, self.definitions, self.cache, self.budget, set())
        except _AnalysisLimit:
            if self.budget.remaining < 0:
                raise
            self.limited = True
            return None
        return reasons[0] if reasons else None

    def _coverage(self, branch: _RuleBranch, earlier: Mapping[_RuleBranch, int]) -> set[int]:
        """
        补齐前档涉及的必然条件后再检查覆盖。若 B 能推出 A，则 !A 也能推出 !B。
        仅用于判断当前档是否有机会优先命中，推导条件不参与跨组互斥偏好检查。
        """
        sources = _covering_priorities(branch, earlier, self.budget)
        if sources or not earlier or not self.previous:
            return sources
        targets = {term for level in earlier for term in level} - branch
        positives = sorted(name for name, value in branch if value)
        negatives = sorted(name for name, value in branch if not value)
        implied = set()
        for name, positive in sorted(targets):
            if positive:
                if _pattern_source(name, positives, self.definitions, self.cache, self.budget):
                    implied.add((name, True))
            elif any(
                _pattern_source(target, [name], self.definitions, self.cache, self.budget) for target in negatives
            ):
                implied.add((name, False))
        return _covering_priorities(branch | implied, earlier, self.budget) if implied else set()

    def _merge_level(
        self, branches: list[_RuleBranch], earlier: Mapping[_RuleBranch, int],
    ) -> tuple[set[_RuleBranch], Optional[_Reason]]:
        """
        任一路径仍能优先命中就保留这一档。所有组合均受限时给出一条可定位的证据。

        :param branches: 当前档全部逻辑分支
        :param earlier: 同组更早档的条件，用于判断前置过滤是否使后档必然先命中前档
        :return: 供下一组使用的可行路径，以及当前档的组合限制
        """
        merged: set[_RuleBranch] = set()
        conflict = preference = None
        reachable = allowed = False
        covered: set[int] = set()
        paths = sorted(self.paths, key=sorted)
        for branch in branches:
            if self._coverage(branch, earlier) or self._reason(branch):
                continue
            for path in paths:
                combined = path | branch
                reason = self._reason(combined)
                if reason:
                    conflict = reason
                    continue
                merged.add(combined)
                if len(merged) > MAX_BRANCHES:
                    raise _AnalysisLimit
                sources = self._coverage(combined, earlier)
                if sources:
                    covered.update(sources)
                    continue
                reachable = True
                membership = _cross_membership(path, branch, self.definitions, self.budget)
                if membership:
                    preference = membership
                else:
                    allowed = True
        if not merged:
            return merged, conflict
        if not reachable:
            evidence = _evidence({"priorities": sorted(covered)}, self.budget)
            return merged, _Reason("rule_chain_shadowed", (), evidence)
        return merged, None if allowed else preference

    def advance(self, levels: Sequence[object]) -> Iterator[tuple[int, _Reason]]:
        """
        逐档合并前序可行路径，组内只取并集。整组处理完成后才能交给下一组使用。
        """
        self.budget.pattern_limited = False
        earlier: dict[_RuleBranch, int] = {}
        paths: set[_RuleBranch] = set()
        for priority, raw in enumerate(levels, 1):
            self.budget.nodes = 0
            branches = _branches(_expression(raw, self.budget), self.budget)
            merged, reason = self._merge_level(branches, earlier)
            if reason and self.previous:
                yield priority, reason
            paths.update(merged)
            for branch in branches:
                earlier.setdefault(branch, priority)
            if len(paths) > MAX_BRANCHES:
                raise _AnalysisLimit
        self.limited |= self.budget.pattern_limited
        self.paths = paths


def _chain_warning(
    group_name: str, priority: int, previous: Sequence[str], scope: tuple[str, str], reason: _Reason, budget: _Budget,
) -> RuleConflictDiagnostic:
    """
    说明实际参与叠加的组和适用范围，区分选择偏好、前档覆盖与无法同时成立。
    """
    area = " / ".join(filter(None, scope)) or "全部媒体"
    names = " → ".join(previous)
    code = "rule_chain_conflict"
    detail = "各条路径都存在冲突，例如" + _reason_message(reason)
    if reason.code == "rule_declared_conflict":
        code = "rule_chain_exclusive"
        detail = "可行路径均涉及跨组互斥偏好，例如" + _reason_message(reason)
    elif reason.code == "rule_chain_shadowed":
        code = reason.code
        priorities = "、".join(f"P{index}" for index in json.loads(reason.detail)["priorities"])
        detail = f"能通过本档的资源都会先命中本组的 {priorities}"
    message = f"{area} · 经过「{names}」后，{detail}"
    budget.spend(len(message) + len(group_name))
    if len(message) > MAX_DIAGNOSTIC_CHARS:
        raise _AnalysisLimit
    return RuleConflictDiagnostic(code, "warning", group_name, priority, reason.rule_ids, message, reason.detail)


def analyze_rule_chain(
    *, parsed_groups: Mapping[str, Sequence[object]], scopes: Mapping[str, tuple[str, str]],
    definitions: Mapping[str, Mapping[str, object]],
) -> tuple[RuleConflictDiagnostic, ...]:
    """
    在各组声明的媒体范围内模拟选中的过滤顺序，分类按同类型、同名比较。

    :param parsed_groups: 选中组的解析结果，按用户指定的执行顺序排列
    :param scopes: 组名到媒体类型和分类的映射，空值表示不限制
    :param definitions: 实际生效的规则，自定义规则已覆盖同 ID 内置规则
    :return: 只影响本次组合的提示，超出分析上限时保留已证明的结果并说明未完成
    """
    budget = _Budget()
    cache: dict[str, _Pattern] = {}
    diagnostics: list[RuleConflictDiagnostic] = []
    checked: set[tuple[str, ...]] = set()
    # 先分析更广的范围，避免把已覆盖的同一前缀重复报告给每个分类。
    for scope in sorted(set(scopes.values())):
        chain = _RuleChain(definitions, budget, cache)
        for name, levels in parsed_groups.items():
            try:
                budget.spend(len(chain.previous) + 1)
                media_type, category = scopes[name]
                if media_type and (media_type != scope[0] or (category and category != scope[1])):
                    continue
                prefix = (*chain.previous, name)
                for priority, reason in chain.advance(levels):
                    if prefix in checked:
                        continue
                    if len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                        raise _AnalysisLimit
                    diagnostics.append(_chain_warning(name, priority, chain.previous, scope, reason, budget))
                if chain.limited and prefix not in checked:
                    if len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                        raise _AnalysisLimit
                    diagnostics.append(RuleConflictDiagnostic(
                        "rule_chain_limit", "unknown", name, 0, (), "部分条件达到分析上限，已保留可能通过的路径", "budget",
                    ))
                chain.limited = False
                checked.add(prefix)
                chain.previous.append(name)
                if not chain.paths:
                    break
            except _AnalysisLimit:
                diagnostics.append(RuleConflictDiagnostic(
                    "rule_chain_limit", "unknown", name, 0, (), "组合过滤分析达到上限，剩余路径无法判断", "budget",
                ))
                if budget.remaining < 0 or len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                    return tuple(diagnostics)
                # 本范围的一组无法完整求交，不再向下推导。独立的媒体范围仍可继续检查。
                break
    return tuple(diagnostics)


def _level_reasons(
    node: _Expression,
    definitions: Mapping[str, Mapping[str, object]],
    cache: dict[str, _Pattern],
    budget: _Budget,
    unknown: set[str],
    declared_memberships: list[tuple[str, tuple[str, ...]]],
) -> Iterator[_Reason]:
    """
    选择约束可直接报告，逻辑矛盾必须先完成整层所有分支的证明。
    """
    yield from _declared_conflicts(node, definitions, budget, declared_memberships)
    budget.pattern_limited = False
    branches = [_branch_reason(branch, definitions, cache, budget, unknown) for branch in _branches(node, budget)]
    if branches and all(branches):
        yield from sorted(
            {item for group in branches for item in group},
            key=lambda item: (item.code, item.rule_ids, item.detail),
        )
    if budget.pattern_limited:
        # 先保留由 ID、数值或其他正则独立证明的冲突，再报告本档未完成的部分。
        raise _AnalysisLimit


def analyze_rule_conflicts(
    *,
    parsed_groups: Mapping[str, Sequence[object]],
    custom_rules: Sequence[Mapping[str, object]],
    builtin_rules: Mapping[str, Mapping[str, object]],
) -> RuleConflictAnalysis:
    """
    分析完整草稿快照，仅输出可证明的冲突并显式记录未覆盖部分。

    :param parsed_groups: 组名到各优先级 RuleParser.asList 结果的映射
    :param custom_rules: 自定义规则完整定义；同 ID 定义覆盖内置，与运行时一致
    :param builtin_rules: 调用方注入的实际内置定义及声明组
    :return: 结构化冲突、覆盖提示与未知信息；不修改输入、不访问配置、不执行正则匹配
    """
    definitions = dict(builtin_rules)
    definitions.update({str(rule["id"]): rule for rule in custom_rules if rule.get("id")})
    budget = _Budget()
    cache: dict[str, _Pattern] = {}
    diagnostics: list[RuleConflictDiagnostic] = []
    overflowed_declared_groups: list[tuple[str, int, str, tuple[str, ...]]] = []
    for group_name, levels in parsed_groups.items():
        for priority, raw in enumerate(levels, 1):
            unknown: set[str] = set()
            declared_memberships: list[tuple[str, tuple[str, ...]]] = []
            try:
                if raw is None:
                    raise _AnalysisLimit
                budget.nodes = 0
                budget.spend(len(group_name))
                node = _expression(raw, budget)
                for reason in _level_reasons(node, definitions, cache, budget, unknown, declared_memberships):
                    if len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                        overflowed_declared_groups.extend(
                            (group_name, priority, name, ids) for name, ids in declared_memberships
                        )
                        raise _AnalysisLimit
                    diagnostics.append(
                        RuleConflictDiagnostic(
                            reason.code,
                            "conflict",
                            group_name,
                            priority,
                            reason.rule_ids,
                            _reason_message(reason),
                            reason.detail,
                        )
                    )
                if unknown and len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                    overflowed_declared_groups.extend(
                        (group_name, priority, name, ids) for name, ids in declared_memberships
                    )
                    raise _AnalysisLimit
            except _AnalysisLimit:
                diagnostics.append(
                    RuleConflictDiagnostic(
                        "rule_analysis_limit",
                        "unknown",
                        group_name,
                        priority,
                        (),
                        "达到静态分析预算，尚未分析的部分无法判断",
                        "budget",
                    )
                )
                if budget.remaining < 0 or len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                    return RuleConflictAnalysis(
                        tuple(dict.fromkeys(diagnostics)), False, tuple(overflowed_declared_groups)
                    )
                continue
            if unknown:
                diagnostics.append(
                    RuleConflictDiagnostic(
                        "rule_analysis_unknown",
                        "unknown",
                        group_name,
                        priority,
                        tuple(sorted(unknown)),
                        "部分正则、否定条件或匹配路径超出当前分析能力，无法判断",
                        "unsupported_semantics",
                    )
                )
    logic = _logic_priorities(parsed_groups)
    patterns = analyze_pattern_priorities(parsed_groups=parsed_groups, custom_rules=custom_rules)
    unique = _append_priority_diagnostics(tuple(dict.fromkeys(diagnostics)), logic + patterns)
    return RuleConflictAnalysis(
        unique, not any(item.status == "unknown" for item in unique), tuple(overflowed_declared_groups)
    )


def _append_priority_diagnostics(
    diagnostics: tuple[RuleConflictDiagnostic, ...], suggestions: tuple[RuleConflictDiagnostic, ...],
) -> tuple[RuleConflictDiagnostic, ...]:
    """
    优先保留完整的冲突证据。对已确定冲突的档位略过覆盖提示，提示截断时保留未完成位置。

    :param diagnostics: 参与保存判定的诊断
    :param suggestions: 独立预算完成的非阻断分析
    :return: 受响应数量上限约束的诊断
    """
    blocked = {(item.group_name, item.priority) for item in diagnostics if item.status == "conflict"}
    extra = []
    for suggestion in suggestions:
        location = (suggestion.group_name, suggestion.priority)
        if location in blocked:
            continue
        extra.append(suggestion)
        # 逻辑已经证明覆盖时，同一档无需再报告正则覆盖。
        if suggestion.status == "warning":
            blocked.add(location)
    available = MAX_DIAGNOSTICS - len(diagnostics)
    if len(extra) <= available:
        return diagnostics + tuple(extra)
    item = extra[available - 1]
    return diagnostics + tuple(extra[:available - 1]) + (RuleConflictDiagnostic(
        "rule_priority_limit", "unknown", item.group_name, item.priority, (), "优先级提示达到数量上限", "budget",
    ),)


def _covering_priorities(
    branch: _RuleBranch, earlier: Mapping[_RuleBranch, int], budget: _Budget, depth: int = 0,
) -> set[int]:
    """
    判断当前与分支的所有取值能否被前面各档的并集覆盖。

    前档未定的条件只有一种极性时，可以同时将它们置为假。否则选择一个两种极性均出现的
    规则分别尝试成立和不成立，只有两边都被覆盖才能合并证据。互斥声明不参与布尔推导。

    :param branch: 当前已知成立的条件及取值
    :param earlier: 前档的可行与分支及首次出现的档号
    :param budget: 跨档推导的独立操作预算
    :param depth: 已尝试的额外规则数量
    :return: 足以覆盖当前分支的档号集合，仍有未覆盖的可能时返回空集
    """
    remaining: set[tuple[str, bool]] = set()
    for previous, priority in earlier.items():
        budget.spend(len(previous) + 1)
        if previous <= branch:
            return {priority}
        if not any((name, not value) in branch for name, value in previous):
            remaining.update(previous - branch)
    split = min((name for name, value in remaining if value and (name, False) in remaining), default=None)
    if split is None:
        return set()
    if depth >= MAX_DEPTH:
        raise _AnalysisLimit
    positive = _covering_priorities(branch | {(split, True)}, earlier, budget, depth + 1)
    if not positive:
        return set()
    negative = _covering_priorities(branch | {(split, False)}, earlier, budget, depth + 1)
    return positive | negative if negative else set()


def _logic_warning(
    group_name: str, priority: int, branches: list[_RuleBranch], earlier: Mapping[_RuleBranch, int], budget: _Budget,
) -> Optional[RuleConflictDiagnostic]:
    """
    同一档的或分支分别求证，全部成立后才给出覆盖它们的前档位置。无解档留给冲突检查。
    """
    sources: set[int] = set()
    for branch in branches:
        covered = _covering_priorities(branch, earlier, budget)
        if not covered:
            return None
        sources.update(covered)
    if not sources:
        return None
    priorities = sorted(sources)
    names = "、".join(f"P{index}" for index in priorities)
    message = f"本档所有可行分支都被 {names} 覆盖，无法优先命中。"
    ids = tuple(sorted({name for branch in branches for name, _ in branch}))
    budget.spend(len(message) + len(group_name) + sum(map(len, ids)))
    if len(message) > MAX_DIAGNOSTIC_CHARS:
        raise _AnalysisLimit
    evidence = _evidence({"priorities": priorities}, budget)
    return RuleConflictDiagnostic("rule_logic_shadowed", "warning", group_name, priority, ids, message, evidence)


def _logic_priorities(parsed_groups: Mapping[str, Sequence[object]]) -> tuple[RuleConflictDiagnostic, ...]:
    """
    逐档使用完整的布尔分支，历史坏档及局部超限的档位保留位置，不用部分结果推导后档。
    """
    budget = _Budget()
    diagnostics: list[RuleConflictDiagnostic] = []
    for group_name, levels in parsed_groups.items():
        if len(levels) < 2:
            continue
        earlier: dict[_RuleBranch, int] = {}
        for priority, raw in enumerate(levels, 1):
            if raw is None:
                continue
            try:
                budget.nodes = 0
                branches = _branches(_expression(raw, budget), budget)
                viable = [
                    branch for branch in branches if not any((name, not value) in branch for name, value in branch)
                ]
                warning = _logic_warning(group_name, priority, viable, earlier, budget)
                if warning:
                    if len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                        raise _AnalysisLimit
                    diagnostics.append(warning)
                else:
                    for branch in viable:
                        earlier.setdefault(branch, priority)
            except _AnalysisLimit:
                diagnostics.append(RuleConflictDiagnostic(
                    "rule_logic_limit", "unknown", group_name, priority, (),
                    "逻辑覆盖分析达到上限，部分优先级无法判断", "budget",
                ))
                if budget.remaining < 0 or len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                    return tuple(diagnostics)
    return tuple(diagnostics)


def _pattern_source(
    target_id: str, candidates: Sequence[str], rules: Mapping[str, Mapping[str, object]],
    cache: dict[str, _Pattern], budget: _Budget,
) -> Optional[str]:
    """
    寻找一条能推出目标规则的包含正则。匹配域要相同，目标的其他限制只能原样保留。

    :param target_id: 需要证明的目标规则
    :param candidates: 候选规则 ID，按稳定顺序传入
    :param rules: 实际生效的规则定义
    :param cache: 本次推导已解析的正则
    :param budget: 当前分析的操作预算
    :return: 首条充分条件的 ID，缺少证据时返回 None
    """
    target = rules.get(target_id)
    if not target or not target.get("include") or target.get("tmdb"):
        return None
    fields = ("exclude", "size_range", "seeders", "publish_time", "downloadvolumefactor")
    patterns: list[tuple[str, str, _Pattern]] = []
    for candidate_id in candidates:
        budget.spend()
        candidate = rules.get(candidate_id)
        if not candidate or not candidate.get("include") or candidate.get("tmdb"):
            continue
        if _strings(candidate.get("match")) != _strings(target.get("match")):
            continue
        # 候选可以增加限制，目标已有的计费倍率 0 也是有效限制。
        if any(target.get(key) not in (None, "") and target[key] != candidate.get(key) for key in fields):
            continue
        if not patterns:
            patterns = [(target_id, text, _cached_pattern(text, cache, budget)) for text in _strings(target["include"])]
            if not all(parsed.valid for _, _, parsed in patterns):
                return None
        # 与包含被排除的证明方向相同，候选的每个包含分支都必须命中目标的包含正则。
        if _text_reasons_for_rule(candidate_id, candidate, patterns, cache, budget, set()):
            return candidate_id
    return None


def _pattern_warning(
    group_name: str, priority: int, earlier: Mapping[frozenset[str], int], current: frozenset[str],
    rules: Mapping[str, Mapping[str, object]], cache: dict[str, _Pattern], budget: _Budget,
) -> Optional[RuleConflictDiagnostic]:
    """
    略过纯 ID 重复或子集，仅提示第一个已证明覆盖本档的正则组合。
    """
    candidates = sorted(rule_id for rule_id in current if rule_id in rules)
    if not candidates:
        return None
    # 在本档入列前解析，确保超限定位在来源档，后续档仍能独立比较。
    for rule_id in candidates:
        for source in _strings(rules[rule_id]["include"]):
            if _cached_pattern(source, cache, budget) is _LIMITED_PATTERN:
                raise _AnalysisLimit
    budget.spend(sum(map(len, earlier)))
    if any(level <= current for level in earlier):
        return None
    for level, index in earlier.items():
        missing = level - current
        pairs = []
        for first in sorted(missing):
            second = _pattern_source(first, candidates, rules, cache, budget)
            if second is None:
                break
            pairs.append((first, second))
        if len(pairs) < len(missing):
            continue
        evidence = _evidence([
            {"earlier_include": rules[first]["include"], "current_include": rules[second]["include"]}
            for first, second in pairs
        ], budget)
        details = "；".join(
            f"匹配 {second} 的包含正则「{rules[second]['include']}」时必然满足 {first} 的「{rules[first]['include']}」"
            for first, second in pairs
        )
        message = f"本档资源也符合第 {index} 档，会优先命中前档。{details}"
        budget.spend(len(group_name) + len(message))
        if len(message) > MAX_DIAGNOSTIC_CHARS:
            raise _AnalysisLimit
        ids = tuple(sorted({rule_id for pair in pairs for rule_id in pair}))
        return RuleConflictDiagnostic("rule_pattern_shadowed", "warning", group_name, priority, ids, message, evidence)
    return None


def analyze_pattern_priorities(
    *, parsed_groups: Mapping[str, Sequence[object]], custom_rules: Sequence[Mapping[str, object]],
) -> tuple[RuleConflictDiagnostic, ...]:
    """
    静态检查同组内正向单项和 AND 档之间的自定义正则覆盖关系。

    :param parsed_groups: 各组按优先级排列的解析结果，历史解析失败的占位保留原档号
    :param custom_rules: 完整自定义规则，同 ID 最后一条生效
    :return: 已证明的覆盖提示和预算超限说明，均不阻断保存
    """
    definitions = {str(rule["id"]): rule for rule in custom_rules if rule.get("id")}
    rules = {key: rule for key, rule in definitions.items() if rule.get("include") and not rule.get("tmdb")}
    if len(rules) < 2:
        return ()
    budget = _Budget()
    cache: dict[str, _Pattern] = {}
    diagnostics: list[RuleConflictDiagnostic] = []
    for group_name, levels in parsed_groups.items():
        if len(levels) < 2:
            continue
        earlier: dict[frozenset[str], int] = {}
        for priority, raw in enumerate(levels, 1):
            if raw is None:
                continue
            try:
                budget.nodes = 0
                node = _expression(raw, budget)
                terms = node.children if node.operator == "and" else (node,)
                if any(term.operator != "atom" for term in terms):
                    continue
                current = frozenset(term.rule_id for term in terms)
                warning = _pattern_warning(group_name, priority, earlier, current, rules, cache, budget)
                earlier.setdefault(current, priority)
                if warning:
                    if len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                        raise _AnalysisLimit
                    diagnostics.append(warning)
            except _AnalysisLimit:
                diagnostics.append(RuleConflictDiagnostic(
                    "rule_pattern_limit", "unknown", group_name, priority, (),
                    "正则覆盖分析达到上限，部分优先级无法判断", "budget",
                ))
                if budget.remaining < 0 or len(diagnostics) >= MAX_DIAGNOSTICS - 1:
                    return tuple(diagnostics)
    return tuple(diagnostics)
