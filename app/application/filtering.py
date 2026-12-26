"""
过滤规则查询、校验、序列化和引用处理应用服务。
"""

import copy
import hashlib
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, Iterable, Optional, Protocol

from pydantic import BaseModel
from pyparsing import ParseBaseException

from app.application.configuration import get_configured_system_config
from app.application.rules import (
    BUILTIN_RULE_SET,
    AsyncRuleGroupMutationService,
    RuleAnalysisPort,
    RuleHelper,
    RuleParser,
)
from app.application.subscription.contract import SubscriptionRepository
from app.domain.filtering import (
    ANALYSIS_VERSION,
    MAX_DIAGNOSTICS,
    MAX_NODES,
    MAX_OPERATIONS,
    RuleConflictAnalysis,
    analyze_rule_chain,
    analyze_rule_conflicts,
    parse_seeders,
)
from app.schemas.common import JsonData
from app.schemas.rule import (
    CustomRule,
    CustomRuleDraft,
    FilterRuleGroup,
    FilterRuleGroupDraft,
    RuleConflictDiagnostic,
    RuleDraftAnalysis,
    RuleDraftRequest,
    RuleDraftSaveRequest,
    RuleDraftState,
)
from app.schemas.types import SystemConfigKey

RULE_ID_PATTERN = re.compile(r"[0-9]*[A-Za-z][A-Za-z0-9]*")
RULE_TOKEN_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9]*|[0-9][A-Za-z0-9]+")
NUMERIC_RANGE_PATTERN = re.compile(r"^\d+(?:\.\d+)?(?:\s*-\s*\d+(?:\.\d+)?)?$")
SIZE_COMPARISON_PATTERN = re.compile(r"^[<>]\s*\d+(?:\.\d+)?$")
MAX_RULE_EXPRESSION_LENGTH = 65536
_MIN_PARSE_COST = 96
RuleConfigPublisher = Callable[[SystemConfigKey, Any], Awaitable[None]]


class RuleAnalysisCache(Protocol):
    """
    规则分析结果的进程级有界缓存端口。
    """

    def get(self, key: str) -> object:
        """
        读取缓存；未命中返回 None。

        :param key: 完整规则快照及分析语义的 SHA-256 指纹
        :return: 缓存中的不可变领域结果；未命中返回 None
        """
        ...

    def set(self, key: str, value: object) -> None:
        """
        写入一个不可变分析结果。

        :param key: 完整规则快照及分析语义的 SHA-256 指纹
        :param value: 需要在有界 LRU 内保留的领域结果
        """
        ...


class RuleConflictValidationError(ValueError):
    """
    规则草稿包含相对旧快照新增的确定冲突。

    :ivar analysis: 包含冲突、未知和内容指纹的结构化分析结果
    :ivar code: 供接口层映射 HTTP 响应的稳定错误代码
    """

    def __init__(self, analysis: RuleDraftAnalysis) -> None:
        """
        保存完整诊断，并提供适合日志和现有调用方的文本错误。

        :param analysis: 失败草稿的分析结果
        """
        self.analysis = analysis
        self.code = "rule_conflicts"
        findings = [
            f"{item.group_name} 第 {item.priority} 优先级涉及 {', '.join(item.rule_ids)}：{item.message}"
            for item in analysis.conflicts
            if not item.legacy
        ][:3]
        detail = "；".join(findings)
        remaining = sum(not item.legacy for item in analysis.conflicts) - len(findings)
        if remaining:
            detail = f"{detail}；另有 {remaining} 项新增冲突"
        super().__init__(f"规则草稿包含新的确定冲突，请修正后重试。{detail}" if detail else "规则草稿包含新的确定冲突，请修正后重试")


class RuleDraftRevisionConflictError(ValueError):
    """
    联合规则草稿基于过期的完整双配置版本。

    :ivar expected_revision: 请求携带的旧版本
    :ivar actual_revision: 当前配置计算出的版本
    """

    def __init__(self, expected_revision: str, actual_revision: str) -> None:
        """
        保存前后版本，供 endpoint 返回可重试的冲突信息。

        :param expected_revision: 客户端读取时保存的版本
        :param actual_revision: 服务端当前版本
        """
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        self.code = "revision_conflict"
        super().__init__("规则配置已被其他请求修改，请重新读取后再试")


def _fingerprint(value: object) -> str:
    """
    使用字典键顺序无关、数组顺序敏感的规范 JSON 计算指纹。
    """
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _definitions(values: Iterable[object]) -> list[dict[str, JsonData]]:
    """
    提取模型或持久化字典中的定义，拒绝损坏项以免静默删除。
    """
    result: list[dict[str, JsonData]] = []
    for value in values:
        if isinstance(value, BaseModel):
            result.append(value.model_dump(exclude_none=True))
        elif isinstance(value, Mapping):
            result.append(dict(value))
        else:
            raise ValueError("规则定义必须是对象")
    return result


def rule_snapshot_fingerprint(custom_rules: Iterable[object], rule_groups: Iterable[object]) -> str:
    """
    计算完整双配置版本，不受分析器或内置规则升级影响。

    :param custom_rules: 按保存顺序排列的自定义规则
    :param rule_groups: 按保存顺序排列的规则组
    :return: 当前存储内容的 SHA-256 十六进制指纹
    """
    return _fingerprint([_definitions(custom_rules), _definitions(rule_groups)])


def _freeze(value: object) -> object:
    """
    将解析结果和定义递归冻结，领域分析不能修改共享内置规则或草稿。
    """
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _level_cost(expression: str) -> int:
    """
    线性预检操作数及括号，估算 pyparsing 回溯开销，超出上限时只验证结构。

    :return: 本层解析成本；超出节点、嵌套或回溯上限时返回超过总预算的值
    :raises ValueError: 操作数、运算符、括号或优先级分隔符无效
    """
    cost = count = negations = 0
    parents: list[int] = []
    operand = True
    for token in re.finditer(r"[A-Za-z0-9]+|[^ \t\r\n]", expression):
        part = token[0]
        count += 1
        if operand and part == "(":
            parents.append(negations)
        elif operand and part == "!":
            negations += 1
        elif operand and RULE_ID_PATTERN.fullmatch(part):
            operand = False
        elif not operand and part == ")" and parents:
            parents.pop()
        elif not operand and part in {"&", "|"}:
            operand = True
            negations = parents[-1] if parents else 0
        else:
            raise ValueError("规则串语法错误，请检查括号、运算符和优先级")
        if len(parents) > 3 or count > MAX_NODES or negations > 5:
            cost = MAX_OPERATIONS + 1
        else:
            # Python 回退解析器会重复尝试括号和一元否定前缀，成本随嵌套乘积增长。
            cost += _MIN_PARSE_COST * 5 ** len(parents) * 2 ** negations
    if operand or parents:
        raise ValueError("规则串语法错误，请检查括号、运算符和优先级")
    return cost


def _analysis_semantic_value(value: object) -> object:
    """
    删除对规则分析无语义差异的空字段，统一旧模型与完整配置缓存身份。

    :param value: 规则定义、规则组或内置定义中的 JSON 值
    :return: 字典顺序稳定且将 null/空互斥组视为缺省的分析投影
    """
    if isinstance(value, Mapping):
        return {
            str(key): _analysis_semantic_value(item)
            for key, item in value.items()
            if item is not None and not (key == "conflict_groups" and item == [])
        }
    if isinstance(value, (list, tuple)):
        return [_analysis_semantic_value(item) for item in value]
    return value


def _analysis_diagnostics(
    analysis: RuleConflictAnalysis,
    *,
    revision: str,
    fingerprint: str,
    legacy_evidence: Counter[tuple[str, str, tuple[str, ...], str]],
    legacy_declared_memberships: set[tuple[str, int, str, frozenset[str]]],
) -> RuleDraftAnalysis:
    """
    把纯领域诊断转换为 REST 和前端共用的 Pydantic 结构。
    """
    by_status: dict[str, list[RuleConflictDiagnostic]] = {"conflict": [], "warning": [], "unknown": []}
    for item in analysis.diagnostics:
        ids = tuple(sorted(item.rule_ids))
        identity = (item.code, item.group_name, ids, item.evidence)
        legacy = item.status == "conflict" and legacy_evidence[identity] > 0
        if legacy:
            legacy_evidence[identity] -= 1
        elif item.status == "conflict" and item.code == "rule_declared_conflict":
            try:
                detail = json.loads(item.evidence)
            except (TypeError, json.JSONDecodeError):
                detail = {}
            conflict_group = detail.get("conflict_group")
            legacy = any(
                group_name == item.group_name
                and priority == item.priority
                and declared_group == conflict_group
                and set(ids).issubset(members)
                for group_name, priority, declared_group, members in legacy_declared_memberships
            )
        by_status[item.status].append(RuleConflictDiagnostic(
            code=item.code,
            message=item.message,
            group_name=item.group_name,
            priority=item.priority,
            rule_ids=list(item.rule_ids),
            evidence=item.evidence,
            legacy=legacy,
        ))
    return RuleDraftAnalysis(
        revision=revision,
        fingerprint=fingerprint,
        conflicts=by_status["conflict"],
        warnings=by_status["warning"],
        unknowns=by_status["unknown"],
        complete=analysis.complete,
    )


class RuleAnalysisService:
    """
    负责把规则组表达式转换为纯领域分析输入，并比较新旧冲突集合。

    本服务只做 CPU 受限的静态推导，不读取配置、不执行用户正则；调用方负责快照和事务。
    """

    def __init__(self, cache: Optional["RuleAnalysisCache"] = None) -> None:
        """
        注入进程级有界缓存；未提供缓存时保留纯计算行为，便于隔离测试。

        :param cache: 使用分析内容指纹作键的本地有界缓存端口
        """
        self._cache = cache

    def _builtin_rules(self) -> dict[str, dict[str, Any]]:
        """
        返回唯一内置规则事实源及其中声明的互斥组。
        """
        return get_builtin_rules()

    @staticmethod
    def _parse_groups(rule_groups: list[dict[str, JsonData]]) -> dict[str, tuple[object, ...]]:
        """
        按优先级复用 RuleParser；历史坏层级和过深表达式保留位置并标为未知。

        :param rule_groups: 按配置顺序排列、共享解析预算的规则组
        :return: 各组的解析结果，未解析的层级以 None 占位，最多保留到诊断上限
        """
        parser = RuleParser()
        remaining = MAX_OPERATIONS
        parsed: dict[str, tuple[object, ...]] = {}
        for group in rule_groups:
            name = str(group.get("name") or "")
            expression = str(group.get("rule_string") or "")
            if len(expression) > MAX_RULE_EXPRESSION_LENGTH or len(expression) > remaining:
                # 整组跳过时每层都会产生一条未知诊断，超出响应上限的占位无需分配。
                parsed[name] = (None,) * min(expression.count(">") + 1, MAX_DIAGNOSTICS)
                continue
            remaining -= len(expression)
            levels: list[object] = []
            for level in expression.split(">"):
                try:
                    if remaining < _MIN_PARSE_COST:
                        levels.append(None)
                        continue
                    cost = _level_cost(level)
                    if cost > remaining:
                        levels.append(None)
                        continue
                    remaining -= cost
                    levels.append(_freeze(parser.parse(level.strip()).as_list()))
                except (ValueError, ParseBaseException, RecursionError):
                    levels.append(None)
            parsed[name] = tuple(levels)
        return parsed

    def _analyze_snapshot(
        self,
        rule_groups: Iterable[object],
        custom_rules: Iterable[object],
        builtin_rules: Mapping[str, Mapping[str, object]],
    ) -> tuple[str, RuleConflictAnalysis]:
        """
        以实际生效的配置、内置定义及分析版本为键，缓存不带历史标记的不可变证据。
        """
        groups = _definitions(rule_groups)
        # 过滤模块只加载模型字段；原始配置中多余的 match/tmdb 等键不能改变分析结论。
        rules = [CustomRule.model_validate(item).model_dump(exclude_none=True) for item in custom_rules]
        key = _fingerprint([ANALYSIS_VERSION, rules, _analysis_semantic_value(groups), builtin_rules])
        if self._cache is not None:
            cached = self._cache.get(key)
            if isinstance(cached, RuleConflictAnalysis):
                return key, cached
        result = analyze_rule_conflicts(
            parsed_groups=MappingProxyType(self._parse_groups(groups)),
            custom_rules=tuple(MappingProxyType({k: _freeze(v) for k, v in item.items()}) for item in rules),
            builtin_rules=MappingProxyType({
                name: MappingProxyType({k: _freeze(v) for k, v in item.items()}) for name, item in builtin_rules.items()
            }),
        )
        if self._cache is not None:
            self._cache.set(key, result)
        return key, result

    @staticmethod
    def _previous_by_identity(
        items: list[dict[str, JsonData]], field: str, mapping: Optional[Mapping[str, Optional[str]]],
    ) -> dict[str, dict[str, JsonData]]:
        """
        用最终身份索引原对象，删除项不继承历史许可，交换名称时仅映射一次。
        """
        result = {}
        for item in items:
            original = item.get(field)
            if isinstance(original, str):
                target = (mapping or {}).get(original, original)
                if target is not None:
                    result[target] = item
        return result

    @staticmethod
    def _validate_custom_fields(item: dict[str, JsonData], previous: dict[str, JsonData]) -> None:
        """
        旧设置入口也校验字段类型、互斥组和数字区间，不重新解释既有数值格式。
        """
        rule = CustomRule.model_validate(item)
        if any(not group.strip() or group.strip() != group or len(group) > 128 for group in rule.conflict_groups):
            raise ValueError("互斥组名不能为空、包含首尾空白或超过 128 个字符")
        for field_name in ("include", "exclude"):
            pattern = getattr(rule, field_name)
            if pattern != previous.get(field_name) and pattern:
                try:
                    re.compile(pattern, re.IGNORECASE)
                except (re.error, OverflowError, RecursionError) as error:
                    raise ValueError(
                        f"自定义规则 '{rule.id}' 的 {field_name} 正则语法无效: {error}"
                    ) from error
        for field_name in ("size_range", "publish_time"):
            if item.get(field_name) != previous.get(field_name):
                validate_numeric_range(field_name, getattr(rule, field_name))
        if rule.seeders != previous.get("seeders"):
            validate_seeders(rule.seeders)

    def _validate_custom_changes(
        self,
        previous_custom_rules: list[dict[str, JsonData]],
        custom_rules: list[dict[str, JsonData]],
        rule_id_mapping: Optional[Mapping[str, Optional[str]]],
        builtin_ids: set[str],
    ) -> None:
        """
        旧内置同名覆盖可以保留；新 ID 必须能被运行时解析，且不得覆盖内置项。
        """
        previous = self._previous_by_identity(previous_custom_rules, "id", rule_id_mapping)
        seen_ids: set[str] = set()
        seen_names: set[str] = set()
        for item in custom_rules:
            rule_id, name = item.get("id"), item.get("name")
            if not isinstance(rule_id, str) or not rule_id or not isinstance(name, str) or not name.strip():
                raise ValueError("自定义规则必须包含有效 ID 和名称")
            if rule_id in seen_ids or name.strip() in seen_names:
                raise ValueError(f"自定义规则 ID 或名称重复: {rule_id} / {name}")
            seen_ids.add(rule_id)
            seen_names.add(name.strip())
            old = previous.get(rule_id, {})
            if rule_id != old.get("id"):
                if not RULE_ID_PATTERN.fullmatch(rule_id) or len(rule_id) > 64:
                    raise ValueError("规则 ID 须为 64 个字符以内的字母和数字，至少含一个英文字母")
                if rule_id in builtin_ids:
                    raise ValueError(f"自定义规则 ID '{rule_id}' 与内置规则冲突")
            if name != old.get("name") and len(name) > 256:
                raise ValueError("规则名称最多 256 个字符")
            if _analysis_semantic_value(item) != _analysis_semantic_value(old):
                self._validate_custom_fields(item, old)

    def _validate_group_changes(
        self,
        previous_groups: list[dict[str, JsonData]],
        rule_groups: list[dict[str, JsonData]],
        previous_ids: set[str],
        available: set[str],
        group_name_mapping: Optional[Mapping[str, Optional[str]]],
        rule_id_mapping: Optional[Mapping[str, Optional[str]]],
    ) -> None:
        """
        新表达式须满足语法和引用约束；未编辑的旧表达式只拒绝新增悬空引用。
        """
        previous = self._previous_by_identity(previous_groups, "name", group_name_mapping)
        seen: set[str] = set()
        for item in rule_groups:
            group = FilterRuleGroup.model_validate(item)
            name = group.name
            if not name or not name.strip():
                raise ValueError("规则组名称不能为空")
            if name.strip() in seen:
                raise ValueError(f"规则组名称 '{name}' 重复")
            seen.add(name.strip())
            old = previous.get(name, {})
            if name != old.get("name") and len(name) > 256:
                raise ValueError("规则组名称最多 256 个字符")
            if group.media_type != old.get("media_type") or group.category != old.get("category"):
                if not normalize_media_type(group.media_type) and group.category:
                    raise ValueError("设置 category 时必须同时设置 media_type")
            expression = group.rule_string or ""
            missing = set(extract_rule_tokens(expression)) - available
            original = old.get("rule_string")
            if rule_id_mapping and isinstance(original, str):
                original = _rewrite_rule_ids(original, rule_id_mapping)
            if old and group.rule_string == original:
                missing.intersection_update(previous_ids)
            else:
                if len(expression) > MAX_RULE_EXPRESSION_LENGTH:
                    raise ValueError("规则表达式不能超过 65536 个字符")
                # 结构与引用检查须覆盖所有层；回溯解析仅在分析缓存未命中时进行。
                for level in expression.split(">"):
                    _level_cost(level)
            if missing:
                raise ValueError(f"规则组 '{name}' 引用了不存在的规则: {', '.join(sorted(missing))}")

    def analyze(
        self,
        *,
        rule_groups: Iterable[object],
        custom_rules: Iterable[object],
        revision: str,
        previous_groups: Optional[Iterable[object]] = None,
        previous_custom_rules: Optional[Iterable[object]] = None,
        rule_id_mapping: Optional[Mapping[str, Optional[str]]] = None,
        group_name_mapping: Optional[Mapping[str, Optional[str]]] = None,
    ) -> RuleDraftAnalysis:
        """
        分析候选双配置，并将旧快照中仍存在的冲突标注为兼容历史问题。

        :param rule_groups: 候选规则组
        :param custom_rules: 候选自定义规则
        :param revision: 调用方取得的服务端版本
        :param previous_groups: 可选旧规则组，用于区分新增冲突
        :param previous_custom_rules: 可选旧自定义规则
        :param rule_id_mapping: 原规则 ID 到最终 ID 的身份映射；None 表示删除
        :param group_name_mapping: 原组名到最终组名的身份映射；None 表示删除
        :return: 结构化确定冲突、优先级提示和未知结果
        """
        builtin_rules = self._builtin_rules()
        fingerprint, candidate = self._analyze_snapshot(rule_groups, custom_rules, builtin_rules)
        old = None
        if previous_groups is not None and previous_custom_rules is not None:
            _, old = self._analyze_snapshot(previous_groups, previous_custom_rules, builtin_rules)
        old_evidence: Counter[tuple[str, str, tuple[str, ...], str]] = Counter()
        legacy_declared_memberships: set[tuple[str, int, str, frozenset[str]]] = set()
        for item in old.diagnostics if old else ():
            if item.status != "conflict":
                continue
            group_name = (group_name_mapping or {}).get(item.group_name, item.group_name)
            mapped_values = [
                (rule_id_mapping or {}).get(rule_id, rule_id)
                for rule_id in item.rule_ids
            ]
            mapped_ids = tuple(sorted(mapped for mapped in mapped_values if mapped is not None))
            if group_name is not None and len(mapped_ids) == len(item.rule_ids):
                old_evidence[(item.code, group_name, mapped_ids, item.evidence)] += 1
        if old is not None:
            for group_name, priority, declared_group, member_ids in old.overflowed_declared_groups:
                mapped_group = (group_name_mapping or {}).get(group_name, group_name)
                mapped_member_values = [
                    mapped
                    for rule_id in member_ids
                    if (mapped := (rule_id_mapping or {}).get(rule_id, rule_id)) is not None
                ]
                mapped_members = set(mapped_member_values)
                if mapped_group is not None and len(mapped_members) == len(mapped_member_values):
                    legacy_declared_memberships.add(
                        (mapped_group, priority, declared_group, frozenset(mapped_members))
                    )
        return _analysis_diagnostics(
            candidate,
            revision=revision,
            fingerprint=fingerprint,
            legacy_evidence=old_evidence,
            legacy_declared_memberships=legacy_declared_memberships,
        )

    def validate_changes(
        self,
        *,
        previous_groups: list[dict[str, JsonData]],
        previous_custom_rules: list[dict[str, JsonData]],
        rule_groups: list[dict[str, JsonData]],
        custom_rules: list[dict[str, JsonData]],
        revision: str = "",
        check_only: bool = False,
        rule_id_mapping: Optional[Mapping[str, Optional[str]]] = None,
        group_name_mapping: Optional[Mapping[str, Optional[str]]] = None,
    ) -> RuleDraftAnalysis:
        """
        分析目标双快照，仅在新增确定冲突时抛出领域错误。

        :param check_only: 手动检查时回传全部诊断，保存时拒绝新增冲突
        :raises RuleConflictValidationError: 目标快照引入新确定冲突
        """
        current_revision = rule_snapshot_fingerprint(previous_custom_rules, previous_groups)
        if revision and revision != current_revision:
            raise RuleDraftRevisionConflictError(revision, current_revision)
        builtin_ids = set(BUILTIN_RULE_SET)
        self._validate_custom_changes(previous_custom_rules, custom_rules, rule_id_mapping, builtin_ids)
        self._validate_group_changes(
            previous_groups, rule_groups,
            builtin_ids | {str(rule["id"]) for rule in previous_custom_rules if rule.get("id")},
            builtin_ids | {str(rule["id"]) for rule in custom_rules},
            group_name_mapping,
            rule_id_mapping,
        )
        result = self.analyze(
            rule_groups=rule_groups,
            custom_rules=custom_rules,
            revision=current_revision,
            previous_groups=previous_groups,
            previous_custom_rules=previous_custom_rules,
            rule_id_mapping=rule_id_mapping,
            group_name_mapping=group_name_mapping,
        )
        if not check_only and any(not item.legacy for item in result.conflicts):
            raise RuleConflictValidationError(result)
        return result


MEDIA_TYPE_ALIASES = {
    "movie": "电影",
    "film": "电影",
    "tv": "电视剧",
    "series": "电视剧",
    "show": "电视剧",
    "music": "音乐",
    "电影": "电影",
    "电视剧": "电视剧",
    "音乐": "音乐",
}

RULE_STRING_SYNTAX = {
    "level_separator": ">",
    "and_operator": "&",
    "or_operator": "|",
    "not_operator": "!",
    "supported_grouping": "Parentheses are supported inside a single level.",
    "spacing_note": "Prefer spaces around '&', and '>' for readability; use '!RULE' for negation.",
    "match_order": "Levels are evaluated from left to right. The first matched level wins and stops further matching.",
    "match_result": "If no level matches, the torrent is filtered out. If a level matches, the torrent is kept.",
    "writing_workflow": [
        "First query built-in rules and custom rules to learn valid rule IDs.",
        "Compose one priority level with '&', '|', '!' and optional parentheses.",
        "Join multiple priority levels with '>' from highest priority to lowest priority.",
        "Use spaces around '&', and '>' for readability.",
    ],
    "examples": [
        {
            "description": "Prefer torrents with special subtitles and Chinese dubbing at 4K, otherwise fall back to Chinese subtitles and Chinese dubbing at 4K.",
            "rule_string": "SPECSUB & CNVOI & 4K & !BLU & !REMUX & !WEBDL > CNSUB & CNVOI & 4K & !BLU & !REMUX & !WEBDL",
        },
        {
            "description": "Inside one level, require 4K and reject Blu-ray source.",
            "rule_string": "4K & !BLU",
        },
        {
            "description": "Inside one level, accept either special subtitles or Chinese subtitles, then also require 1080P.",
            "rule_string": "(SPECSUB | CNSUB) & 1080P",
        },
    ],
}


def normalize_optional_text(value: Optional[str]) -> Optional[str]:
    """
    把空白字符串折叠为 None，避免保存无意义的空值。
    """
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def normalize_media_type(value: Optional[str]) -> Optional[str]:
    """
    兼容英中文媒体类型输入，最终统一为后端实际使用的中文值。
    """
    value = normalize_optional_text(value)
    if not value:
        return None
    normalized = MEDIA_TYPE_ALIASES.get(value.lower(), value)
    if normalized not in {"电影", "电视剧", "音乐"}:
        raise ValueError("media_type 仅支持 '电影'、'电视剧'、'音乐'、'movie'、'tv' 或 'music'")
    return normalized


def validate_numeric_range(field_name: str, value: Optional[str]) -> Optional[str]:
    """
    校验 size_range / publish_time 这类单值或区间值。
    """
    value = normalize_optional_text(value)
    if not value:
        return None
    is_size_comparison = field_name == "size_range" and SIZE_COMPARISON_PATTERN.fullmatch(value)
    if not is_size_comparison and not NUMERIC_RANGE_PATTERN.fullmatch(value):
        supported = "'1000'、'1000-5000'、'>1000' 或 '<1000'" if field_name == "size_range" else "'1000' 或 '1000-5000'"
        raise ValueError(f"{field_name} 格式无效，支持 {supported} 这类数字范围格式")

    if is_size_comparison:
        return re.sub(r"\s+", "", value)

    parts = [float(item.strip()) for item in value.split("-")]
    if len(parts) == 2 and parts[0] > parts[1]:
        raise ValueError(f"{field_name} 区间起始值不能大于结束值")
    return value


def validate_seeders(value: Optional[str]) -> Optional[str]:
    """
    复用领域人数区间解析器，提前拦住非法输入。
    """
    value = normalize_optional_text(value)
    if not value:
        return None
    try:
        parse_seeders(value)
    except ValueError as error:
        raise ValueError(f"seeders 格式无效: {error}") from error
    return value


def get_builtin_rules() -> Dict[str, dict[str, Any]]:
    """
    返回内置规则的深拷贝，避免调用方误改共享常量。
    """
    return copy.deepcopy(BUILTIN_RULE_SET)


def get_custom_rules() -> list[CustomRule]:
    """
    读取当前配置中的自定义规则。
    """
    return RuleHelper().get_custom_rules()


def get_rule_groups() -> list[FilterRuleGroup]:
    """
    读取当前配置中的过滤规则组。
    """
    return RuleHelper().get_rule_groups()


def build_custom_rule_map(rules: Optional[Iterable[CustomRule]] = None) -> Dict[str, CustomRule]:
    """
    按非空规则标识构建自定义规则索引，未提供有效列表时读取当前配置。
    """
    return {rule.id: rule for rule in (rules or get_custom_rules()) if rule.id}


def build_rule_group_map(
    groups: Optional[Iterable[FilterRuleGroup]] = None,
) -> Dict[str, FilterRuleGroup]:
    """
    按非空组名构建规则组索引，未提供有效列表时读取当前配置。
    """
    return {group.name: group for group in (groups or get_rule_groups()) if group.name}


def extract_rule_tokens(rule_string: Optional[str]) -> list[str]:
    """
    从规则串里提取规则 ID，用于引用分析和未知规则校验。
    """
    if not rule_string:
        return []
    # dict.fromkeys 用来在保留顺序的同时去重，便于展示和报错。
    return list(dict.fromkeys(RULE_TOKEN_PATTERN.findall(rule_string)))


def parse_rule_string(rule_string: str) -> dict[str, Any]:
    """
    使用后端同款 RuleParser 解析规则串，并拆出每一层的元数据。
    """
    normalized = normalize_optional_text(rule_string)
    if not normalized:
        raise ValueError("rule_string 不能为空")
    if len(normalized) > MAX_RULE_EXPRESSION_LENGTH:
        raise ValueError(f"rule_string 不能超过 {MAX_RULE_EXPRESSION_LENGTH} 个字符")

    parser = RuleParser()
    levels = [level.strip() for level in normalized.split(">")]
    if any(not level for level in levels):
        raise ValueError("rule_string 不能包含空层级，请检查 '>' 两侧内容")

    parsed_levels: list[dict[str, Any]] = []
    remaining = MAX_OPERATIONS
    analysis_complete = True
    for index, level in enumerate(levels, start=1):
        try:
            cost = _level_cost(level)
            if cost <= remaining:
                remaining -= cost
                parser.parse(level)
            else:
                analysis_complete = False
        except (ValueError, ParseBaseException, RecursionError) as exc:
            raise ValueError(f"规则串第 {index} 层语法错误: {exc}") from exc

        parsed_levels.append(
            {
                "priority": index,
                "expression": level,
                "referenced_rules": extract_rule_tokens(level),
            }
        )

    return {
        "rule_string": " > ".join(levels),
        "levels": parsed_levels,
        "referenced_rules": extract_rule_tokens(normalized),
        "analysis_complete": analysis_complete,
    }


def validate_rule_string(rule_string: str, available_rule_ids: Iterable[str]) -> dict[str, Any]:
    """
    校验规则串语法和引用规则是否都存在。
    """
    parsed = parse_rule_string(rule_string)
    available_ids = set(available_rule_ids)
    unknown_rules = sorted({rule_id for rule_id in parsed["referenced_rules"] if rule_id not in available_ids})
    if unknown_rules:
        raise ValueError(f"rule_string 引用了不存在的规则: {', '.join(unknown_rules)}")
    return parsed


def serialize_builtin_rule(rule_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """
    把内置规则整理成适合 Agent 阅读的结构。
    """
    data = copy.deepcopy(payload)
    data["id"] = rule_id
    data["source"] = "builtin"
    return data


def serialize_custom_rule(
    rule: CustomRule,
    group_refs: Optional[list[str]] = None,
) -> dict[str, Any]:
    """
    导出自定义规则并附带规则组引用，省略值为 None 的模型字段。
    """
    data = rule.model_dump(exclude_none=True)
    data["source"] = "custom"
    data["referenced_by_rule_groups"] = group_refs or []
    return data


def serialize_rule_group(
    group: FilterRuleGroup,
    usage: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    查询时尽量附带解析结果，便于 Agent 理解优先级层级。
    """
    data = group.model_dump(exclude_none=True)
    if group.rule_string:
        try:
            parsed = parse_rule_string(group.rule_string)
            data["levels"] = parsed["levels"]
            data["referenced_rules"] = parsed["referenced_rules"]
            data["syntax_valid"] = parsed["analysis_complete"]
            if not parsed["analysis_complete"]:
                data["syntax_error"] = "规则表达式超过静态解析预算，语法无法确认"
        except ValueError as exc:
            data["syntax_valid"] = False
            data["syntax_error"] = str(exc)
            data["referenced_rules"] = extract_rule_tokens(group.rule_string)
    else:
        data["syntax_valid"] = False
        data["syntax_error"] = "rule_string 为空"
        data["referenced_rules"] = []
    data["usage"] = usage or default_rule_group_usage()
    return data


def default_rule_group_usage() -> dict[str, Any]:
    """
    创建尚无全局使用标记和订阅引用的独立规则组用量结构。
    """
    return {
        "used_in_global_search": False,
        "used_in_global_subscribe": False,
        "used_in_global_best_version": False,
        "subscribes": [],
    }


async def collect_rule_group_usages(
    repository: SubscriptionRepository,
    group_names: Optional[Iterable[str]] = None,
) -> Dict[str, dict[str, Any]]:
    """
    收集规则组在全局配置和订阅上的引用情况。
    """
    target_names = set(group_names or [])
    search_groups = set(get_configured_system_config().get(SystemConfigKey.SearchFilterRuleGroups) or [])
    subscribe_groups = set(get_configured_system_config().get(SystemConfigKey.SubscribeFilterRuleGroups) or [])
    best_version_groups = set(get_configured_system_config().get(SystemConfigKey.BestVersionFilterRuleGroups) or [])

    usage_map: dict[str, dict[str, Any]] = {
        name: default_rule_group_usage() for name in target_names
    }

    def ensure_usage(name: str) -> dict[str, Any]:
        """
        为规则组创建并复用本次统计中的使用量记录。
        """
        if name not in usage_map:
            usage_map[name] = default_rule_group_usage()
        return usage_map[name]

    for name in search_groups:
        if target_names and name not in target_names:
            continue
        ensure_usage(name)["used_in_global_search"] = True
    for name in subscribe_groups:
        if target_names and name not in target_names:
            continue
        ensure_usage(name)["used_in_global_subscribe"] = True
    for name in best_version_groups:
        if target_names and name not in target_names:
            continue
        ensure_usage(name)["used_in_global_best_version"] = True

    subscribes = await repository.async_list()
    for subscribe in subscribes:
        filter_groups = (
            [str(name) for name in subscribe.filter_groups] if isinstance(subscribe.filter_groups, list) else []
        )
        for name in filter_groups:
            if target_names and name not in target_names:
                continue
            ensure_usage(name)["subscribes"].append(
                {
                    "subscribe_id": subscribe.id,
                    "name": subscribe.name,
                    "season": subscribe.season,
                    "type": subscribe.type,
                    "username": subscribe.username,
                    "best_version": bool(subscribe.best_version),
                }
            )

    return usage_map


def collect_custom_rule_group_refs(
    rule_groups: Iterable[FilterRuleGroup],
    rule_ids: Optional[Iterable[str]] = None,
) -> Dict[str, list[str]]:
    """
    收集自定义规则被哪些规则组引用。
    """
    target_rule_ids = set(rule_ids or [])
    refs: Dict[str, list[str]] = {rule_id: [] for rule_id in target_rule_ids}

    for group in rule_groups:
        if not group.name or not group.rule_string:
            continue
        referenced = set(extract_rule_tokens(group.rule_string))
        for rule_id in referenced:
            if target_rule_ids and rule_id not in target_rule_ids:
                continue
            refs.setdefault(rule_id, []).append(group.name)

    for names in refs.values():
        names.sort()
    return refs


def normalize_custom_rule(
    rule_id: str,
    name: str,
    include: Optional[str],
    exclude: Optional[str],
    size_range: Optional[str],
    seeders: Optional[str],
    publish_time: Optional[str],
    existing_rules: Iterable[CustomRule],
    original_rule_id: Optional[str] = None,
    conflict_groups: Optional[list[str]] = None,
) -> CustomRule:
    """
    新增/更新自定义规则时统一走这里，避免多处散落校验逻辑。
    """
    normalized_rule_id = normalize_optional_text(rule_id)
    normalized_name = normalize_optional_text(name)
    if not normalized_rule_id:
        raise ValueError("rule_id 不能为空")
    if not normalized_name:
        raise ValueError("name 不能为空")
    if not RULE_ID_PATTERN.fullmatch(normalized_rule_id):
        raise ValueError("rule_id 仅支持英文字母和数字，且至少含一个英文字母")
    if normalized_rule_id in BUILTIN_RULE_SET and normalized_rule_id != original_rule_id:
        raise ValueError(f"rule_id '{normalized_rule_id}' 与内置规则冲突，不能覆盖内置规则")

    for existing_rule in existing_rules:
        if existing_rule.id == normalized_rule_id and existing_rule.id != original_rule_id:
            raise ValueError(f"rule_id '{normalized_rule_id}' 已存在")
        if existing_rule.name == normalized_name and existing_rule.id != original_rule_id:
            raise ValueError(f"规则名称 '{normalized_name}' 已存在")

    return CustomRule(
        id=normalized_rule_id,
        name=normalized_name,
        include=normalize_optional_text(include),
        exclude=normalize_optional_text(exclude),
        size_range=validate_numeric_range("size_range", size_range),
        seeders=validate_seeders(seeders),
        publish_time=validate_numeric_range("publish_time", publish_time),
        conflict_groups=list(dict.fromkeys(group.strip() for group in (conflict_groups or []) if group.strip())),
    )


def normalize_rule_group(
    name: str,
    rule_string: str,
    media_type: Optional[str],
    category: Optional[str],
    existing_groups: Iterable[FilterRuleGroup],
    available_rule_ids: Iterable[str],
    original_name: Optional[str] = None,
) -> tuple[FilterRuleGroup, dict[str, Any]]:
    """
    新增/更新规则组时统一校验名字、适用范围和规则串。
    """
    normalized_name = normalize_optional_text(name)
    if not normalized_name:
        raise ValueError("规则组名称不能为空")

    for group in existing_groups:
        if group.name == normalized_name and group.name != original_name:
            raise ValueError(f"规则组名称 '{normalized_name}' 已存在")

    normalized_media_type = normalize_media_type(media_type)
    normalized_category = normalize_optional_text(category)
    if normalized_category and not normalized_media_type:
        raise ValueError("设置 category 时必须同时设置 media_type")

    parsed = validate_rule_string(rule_string, available_rule_ids)
    return (
        FilterRuleGroup(
            name=normalized_name,
            rule_string=parsed["rule_string"],
            media_type=normalized_media_type,
            category=normalized_category,
        ),
        parsed,
    )


async def save_system_config(
    key: SystemConfigKey,
    value: Any,
) -> Optional[bool]:
    """
    通过统一异步配置入口保存配置并等待运行时重载。
    """
    normalized_value = value
    if isinstance(normalized_value, list):
        normalized_value = [item for item in normalized_value if item is not None and item != ""]
        normalized_value = normalized_value or None

    return await get_configured_system_config().async_set(key, normalized_value)


def _rewrite_rule_ids(expression: str, mapping: Mapping[str, Optional[str]]) -> str:
    """
    一次替换完整 ID，保留分隔符和已删除的 ID，后者由引用校验拦截。

    :param expression: 原始规则组表达式
    :param mapping: 旧 ID 到新 ID 的映射，删除时值为 None
    :return: 引用最终 ID 的表达式
    """
    return re.sub(r"[A-Za-z0-9]+", lambda match: mapping.get(match[0]) or match[0], expression)


def replace_rule_id_in_rule_string(rule_string: str, old_rule_id: str, new_rule_id: str) -> str:
    """
    只替换完整 token，避免误伤其他规则名。
    """
    pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(old_rule_id)}(?![A-Za-z0-9])")
    return pattern.sub(new_rule_id, rule_string)


@dataclass(frozen=True, slots=True)
class _PreparedDraft:
    """
    同次请求读取的原始配置及规范化后的完整草稿。

    :param original_custom: 原始自定义规则
    :param original_groups: 原始规则组
    :param custom: 按最终顺序保存的自定义规则
    :param groups: 各组使用最终 ID 的表达式
    :param ids: 原规则 ID 的改名及删除映射
    :param names: 原组名的改名及删除映射
    """

    original_custom: list[dict[str, JsonData]]
    original_groups: list[dict[str, JsonData]]
    custom: list[dict[str, JsonData]]
    groups: list[dict[str, JsonData]]
    ids: dict[str, Optional[str]]
    names: dict[str, Optional[str]]


class FilterRuleService:
    """
    提供过滤规则和规则组的查询与事务化修改用例。
    """

    def __init__(
        self,
        subscriptions: SubscriptionRepository,
        mutation_scope: Callable[[], AbstractAsyncContextManager[AsyncRuleGroupMutationService]],
        publish_config_changed: RuleConfigPublisher,
        analysis: Optional[RuleAnalysisPort] = None,
    ) -> None:
        """
        注入订阅端口、规则组事务作用域、配置事件与共享分析服务。
        """
        self._subscriptions = subscriptions
        self._mutation_scope = mutation_scope
        self._publish_config_changed = publish_config_changed
        self._analysis = analysis or RuleAnalysisService()

    @staticmethod
    def _draft_rows(
        previous: list[dict[str, JsonData]],
        rows: Iterable[CustomRuleDraft | FilterRuleGroupDraft],
        field: str,
    ) -> tuple[list[dict[str, JsonData]], dict[str, Optional[str]]]:
        """
        按原身份合并编辑后的公开字段，保留未编辑的空值和旧配置扩展字段。

        :param previous: 服务端原始定义数组
        :param rows: 使用最终 ID 或组名的草稿列表
        :param field: 自定义规则使用 id，规则组使用 name
        :return: 目标定义及原身份到新身份的单次映射，删除的身份映射为 None
        :raises ValueError: 原身份缺失、重复或不存在
        """
        original_field = f"original_{field}"
        by_identity = {str(item[field]): item for item in previous if item.get(field)}
        mapping: dict[str, Optional[str]] = dict.fromkeys(by_identity)
        claimed: set[str] = set()
        result = []
        for row in rows:
            original = getattr(row, original_field)
            if original is not None:
                if original not in by_identity or original in claimed:
                    raise ValueError(f"{original_field} 不存在或重复: {original}")
                claimed.add(original)
            old = by_identity.get(original, {})
            definition = FilterRuleService._merge_draft_row(row, old)
            identity = definition.get(field)
            if not isinstance(identity, str) or not identity:
                raise ValueError(f"规则草稿缺少 {field}")
            if identity in by_identity and identity != original:
                raise ValueError(f"{original_field} 与已有条目 '{identity}' 不符，不能在本次提交中复用或交换")
            if original is not None:
                mapping[original] = identity
            result.append(definition)
        return result, {key: value for key, value in mapping.items() if key != value}

    @staticmethod
    def _merge_draft_row(
        row: CustomRuleDraft | FilterRuleGroupDraft, old: dict[str, JsonData],
    ) -> dict[str, JsonData]:
        """
        只规范化用户编辑的元数据，正则和规则串首尾空白属于原文。

        :param row: 接口声明的完整字段，缺省可选值表示清除
        :param old: 原配置中的对应行，新增项为空字典
        :return: 排除原身份标记后的持久化内容
        """
        fields = CustomRule.model_fields if isinstance(row, CustomRuleDraft) else FilterRuleGroup.model_fields
        result = dict(old)
        for name in fields:
            value = getattr(row, name)
            if value == old.get(name):
                continue
            if name == "conflict_groups":
                value = list(dict.fromkeys(group.strip() for group in value)) or None
            elif name == "media_type":
                value = normalize_media_type(value)
            elif name in {"name", "id", "category", "size_range", "publish_time", "seeders"}:
                value = normalize_optional_text(value)
            if value is None:
                result.pop(name, None)
            else:
                result[name] = value
        return result

    @staticmethod
    def _current_draft() -> tuple[list[dict[str, JsonData]], list[dict[str, JsonData]], str]:
        """
        从同一运行快照读取完整双配置，损坏的定义不能被静默过滤。

        :return: 原始自定义规则、规则组及完整内容版本
        """
        snapshot = get_configured_system_config().get()
        custom = snapshot.get(SystemConfigKey.CustomFilterRules.value)
        groups = snapshot.get(SystemConfigKey.UserFilterRuleGroups.value)
        if custom is not None and not isinstance(custom, list):
            raise ValueError("现有自定义规则不是完整对象列表")
        if groups is not None and not isinstance(groups, list):
            raise ValueError("现有规则组不是完整对象列表")
        rules = _definitions(custom or [])
        definitions = _definitions(groups or [])
        rule_ids = [item.get("id") for item in rules]
        if any(not isinstance(value, str) or not value for value in rule_ids):
            raise ValueError("现有自定义规则缺少有效 ID，无法安全保存完整草稿")
        if len(set(rule_ids)) != len(rule_ids):
            raise ValueError("现有自定义规则包含重复 ID，无法安全保存完整草稿")
        group_names = [item.get("name") for item in definitions]
        if any(not isinstance(value, str) or not value.strip() for value in group_names):
            raise ValueError("现有规则组缺少有效名称，无法安全保存完整草稿")
        if len(set(group_names)) != len(group_names):
            raise ValueError("现有规则组包含重复名称，无法安全保存完整草稿")
        return rules, definitions, rule_snapshot_fingerprint(rules, definitions)

    def get_draft_state(self) -> RuleDraftState:
        """
        返回页面联合编辑所需的完整规则草稿和版本。

        :return: 当前自定义规则、规则组和版本指纹
        """
        rules, groups, revision = self._current_draft()
        return RuleDraftState(
            revision=revision,
            custom_rules=[CustomRule.model_validate(item) for item in rules],
            rule_groups=[FilterRuleGroup.model_validate(item) for item in groups],
        )

    def _prepare_draft(self, payload: RuleDraftRequest | RuleDraftSaveRequest) -> _PreparedDraft:
        """
        组合目标快照。只在单独保存规则时迁移已保存组的引用，手动检查使用草稿原文。

        :param payload: 联合检查或独立保存的草稿及原始版本
        :return: 检查与事务保存共用的新旧快照和身份映射
        :raises RuleDraftRevisionConflictError: 草稿版本已过期
        """
        original_custom, original_groups, revision = self._current_draft()
        if payload.revision != revision:
            raise RuleDraftRevisionConflictError(payload.revision, revision)
        custom = original_custom
        groups = original_groups
        ids: dict[str, Optional[str]] = {}
        names: dict[str, Optional[str]] = {}
        # 必须区分未提交与显式提交空数组，后者表示清空该侧。
        if "custom_rules" in payload.model_fields_set:
            custom, ids = self._draft_rows(original_custom, payload.custom_rules, "id")
        if "rule_groups" in payload.model_fields_set:
            groups, names = self._draft_rows(original_groups, payload.rule_groups, "name")
        elif ids:
            groups = [dict(group) for group in original_groups]
            for group in groups:
                expression = group.get("rule_string")
                if isinstance(expression, str):
                    group["rule_string"] = _rewrite_rule_ids(expression, ids)
        return _PreparedDraft(original_custom, original_groups, custom, groups, ids, names)

    @staticmethod
    def _check_chain(draft: _PreparedDraft, names: list[str], result: RuleDraftAnalysis) -> None:
        """
        按最终组名组装只读模拟，沿用过滤器的选中顺序、同名去重和空组跳过规则。

        :param draft: 已验证的草稿快照
        :param names: 本次模拟的组名顺序
        :param result: 当前检查的独立响应，组合结果不会写入持久化分析缓存
        """
        available = {str(item["name"]): item for item in draft.groups}
        selected = []
        for name in dict.fromkeys(names):
            if name not in available:
                raise ValueError(f"组合检查的规则组不存在：{name}")
            if available[name].get("rule_string"):
                selected.append(available[name])
        if len(selected) < 2:
            return
        scopes = {
            str(item["name"]): (
                str(item.get("media_type") or ""), str(item.get("category") or "") if item.get("media_type") else "",
            )
            for item in selected
        }
        definitions = get_builtin_rules()
        definitions.update({str(rule["id"]): CustomRule.model_validate(rule).model_dump() for rule in draft.custom})
        diagnostics = analyze_rule_chain(
            parsed_groups=RuleAnalysisService._parse_groups(selected), scopes=scopes, definitions=definitions,
        )
        for item in diagnostics:
            target = result.warnings if item.status == "warning" else result.unknowns
            target.append(RuleConflictDiagnostic(
                code=item.code, message=item.message, group_name=item.group_name, priority=item.priority,
                rule_ids=list(item.rule_ids), evidence=item.evidence,
            ))
            if item.status == "unknown":
                result.complete = False

    def check_draft(self, payload: RuleDraftRequest, *, check_groups: Optional[list[str]] = None) -> RuleDraftAnalysis:
        """
        在不写入配置的情况下分析完整规则草稿。

        :param payload: 前端提交的完整草稿和读取版本
        :param check_groups: 用于模拟的最终组名及顺序，不参与事务保存和版本判断
        :raises RuleDraftRevisionConflictError: 草稿版本已过期
        :raises ValueError: 草稿字段或规则引用无效
        :return: 结构化分析结果
        """
        draft = self._prepare_draft(payload)
        result = self._analysis.validate_changes(
            previous_groups=draft.original_groups,
            previous_custom_rules=draft.original_custom,
            rule_groups=draft.groups,
            custom_rules=draft.custom,
            check_only=True,
            rule_id_mapping=draft.ids,
            group_name_mapping=draft.names,
        )
        if check_groups:
            self._check_chain(draft, check_groups, result)
        return result

    async def save_draft(self, payload: RuleDraftSaveRequest) -> RuleDraftState:
        """
        在单个事务中独立保存一类配置并校验锁定的双配置状态。

        :param payload: 前端提交的一类草稿和完整快照版本
        :raises RuleDraftRevisionConflictError: 草稿版本已过期
        :raises RuleConflictValidationError: 草稿引入新的确定冲突
        :return: 提交后的规范化完整规则状态
        """
        draft = self._prepare_draft(payload)
        async with self._mutation_scope() as mutation:
            result = await mutation.apply(
                draft.groups,
                expected_rule_groups=draft.original_groups,
                custom_rules=draft.custom,
                expected_custom_rules=draft.original_custom,
                rule_id_mapping=draft.ids,
                group_name_mapping=draft.names,
                expected_revision=payload.revision,
            )
        for key, value in result.configurations.items():
            await self._publish_config_changed(key, value)
        revision = rule_snapshot_fingerprint(draft.custom, draft.groups)
        return RuleDraftState(
            revision=revision,
            custom_rules=[CustomRule.model_validate(item) for item in draft.custom],
            rule_groups=[FilterRuleGroup.model_validate(item) for item in draft.groups],
            diagnostics=result.diagnostics.model_copy(update={"revision": revision}),
        )

    @staticmethod
    def query_builtin(rule_ids: Optional[list[str]] = None) -> dict[str, Any]:
        """
        查询内置过滤规则及规则串语法。
        """
        rules = get_builtin_rules()
        if rule_ids:
            target_ids = set(rule_ids)
            rules = {key: value for key, value in rules.items() if key in target_ids}
        serialized = [serialize_builtin_rule(rule_id, payload) for rule_id, payload in rules.items()]
        return {
            "count": len(serialized),
            "rule_string_syntax": RULE_STRING_SYNTAX,
            "rules": serialized,
        }

    @staticmethod
    def query_custom(
        rule_ids: Optional[list[str]] = None,
        *,
        include_group_refs: bool = True,
    ) -> dict[str, Any]:
        """
        查询自定义过滤规则及规则组引用。
        """
        rules = get_custom_rules()
        if rule_ids:
            target_ids = set(rule_ids)
            rules = [rule for rule in rules if rule.id in target_ids]
        refs = (
            collect_custom_rule_group_refs(
                get_rule_groups(),
                [str(rule.id) for rule in rules if rule.id],
            )
            if include_group_refs
            else {}
        )
        serialized = [
            serialize_custom_rule(rule, refs.get(str(rule_id)))
            for rule in rules
            if (rule_id := rule.id)
        ]
        return {"count": len(serialized), "rules": serialized}

    async def query_groups(
        self,
        group_names: Optional[list[str]] = None,
        *,
        include_usage: bool = True,
    ) -> dict[str, Any]:
        """
        查询规则组、解析层级和可选引用位置。
        """
        groups = get_rule_groups()
        if group_names:
            target_names = set(group_names)
            groups = [group for group in groups if group.name in target_names]
        usage = (
            await collect_rule_group_usages(
                self._subscriptions,
                [str(group.name) for group in groups if group.name],
            )
            if include_usage
            else {}
        )
        serialized = [
            serialize_rule_group(group, usage.get(group.name or "")) for group in groups
        ]
        return {
            "count": len(serialized),
            "rule_string_syntax": RULE_STRING_SYNTAX,
            "rule_groups": serialized,
        }

    async def add_custom(self, **values: Any) -> dict[str, Any]:
        """
        校验并新增一条自定义过滤规则。
        """
        rules = get_custom_rules()
        new_rule = normalize_custom_rule(existing_rules=rules, **values)
        final_rules = [*rules, new_rule]
        await self._save_custom_rules(rules, final_rules)
        return {
            "message": f"已新增自定义过滤规则 {new_rule.id}",
            "custom_rule": serialize_custom_rule(new_rule),
            "count": len(final_rules),
        }

    async def _save_custom_rules(self, expected: list[CustomRule], final: list[CustomRule]) -> None:
        """
        通过现有原子作用域核对规则快照，拒绝并发新增、修改或删除覆盖。

        :param expected: 本次操作读取的旧规则集合
        :param final: 本次操作希望保存的完整规则集合
        :raises RuleGroupMutationConflictError: 配置已被另一请求修改，需要重新读取
        """
        groups = [group.model_dump(exclude_none=True) for group in get_rule_groups()]
        definitions = [rule.model_dump(exclude_none=True) for rule in final]
        async with self._mutation_scope() as mutation:
            await mutation.apply(groups, expected_rule_groups=groups, custom_rules=definitions,
                                 expected_custom_rules=[rule.model_dump(exclude_none=True) for rule in expected])
        await self._publish_config_changed(SystemConfigKey.CustomFilterRules, definitions)

    async def reorder_custom(
        self,
        rule_ids: list[str],
        *,
        expected_rule_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """
        按完整 ID 列表重排规则，并用事务快照拒绝并发覆盖。
        """
        rules = get_custom_rules()
        current_ids = [str(rule.id) for rule in rules if rule.id]
        if len(current_ids) != len(rules):
            raise ValueError("自定义规则存在缺少 ID 的损坏项，不能调整顺序")
        self._validate_reorder(
            "自定义规则",
            current_ids,
            rule_ids,
            expected_rule_ids,
        )
        rules_by_id = {str(rule.id): rule for rule in rules if rule.id}
        ordered_rules = [rules_by_id[rule_id] for rule_id in rule_ids]
        expected_rules = [rule.model_dump(exclude_none=True) for rule in rules]
        rule_definitions = [rule.model_dump(exclude_none=True) for rule in ordered_rules]
        groups = get_rule_groups()
        group_definitions = [group.model_dump(exclude_none=True) for group in groups]
        async with self._mutation_scope() as mutation:
            await mutation.apply(
                group_definitions,
                expected_rule_groups=group_definitions,
                custom_rules=rule_definitions,
                expected_custom_rules=expected_rules,
            )
        await self._publish_config_changed(SystemConfigKey.CustomFilterRules, rule_definitions)
        return {
            "message": "已调整自定义过滤规则顺序",
            "count": len(rule_ids),
            "rule_ids": rule_ids,
        }

    async def update_custom(
        self,
        *,
        current_rule_id: str,
        new_rule_id: Optional[str] = None,
        name: Optional[str] = None,
        include: Optional[str] = None,
        exclude: Optional[str] = None,
        size_range: Optional[str] = None,
        seeders: Optional[str] = None,
        publish_time: Optional[str] = None,
        conflict_groups: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """
        更新自定义规则，并在改名时原子重写规则组引用。
        """
        rules = get_custom_rules()
        current = next((rule for rule in rules if rule.id == current_rule_id), None)
        if current is None:
            raise ValueError(f"自定义过滤规则 '{current_rule_id}' 不存在")
        if current.id is None or current.name is None:
            raise ValueError("自定义过滤规则缺少 id 或 name")
        updated = normalize_custom_rule(
            rule_id=new_rule_id or current.id,
            name=name if name is not None else current.name,
            include=include if include is not None else current.include,
            exclude=exclude if exclude is not None else current.exclude,
            size_range=size_range if size_range is not None else current.size_range,
            seeders=seeders if seeders is not None else current.seeders,
            publish_time=(publish_time if publish_time is not None else current.publish_time),
            existing_rules=rules,
            original_rule_id=current.id,
            conflict_groups=conflict_groups if conflict_groups is not None else current.conflict_groups,
        )
        expected_rules = [rule.model_dump(exclude_none=True) for rule in rules]
        final_rules = [updated if rule.id == current.id else rule for rule in rules]
        rule_definitions = [rule.model_dump(exclude_none=True) for rule in final_rules]
        groups = get_rule_groups()
        updated_groups = groups
        renamed_refs: list[str] = []
        if updated.id != current.id:
            updated_groups = []
            for group in groups:
                new_rule_string = replace_rule_id_in_rule_string(
                    group.rule_string or "",
                    current.id or "",
                    updated.id or "",
                )
                if new_rule_string != (group.rule_string or ""):
                    renamed_refs.append(group.name or "")
                    group = group.model_copy(update={"rule_string": new_rule_string})
                updated_groups.append(group)
            expected_groups = [group.model_dump(exclude_none=True) for group in groups]
            group_definitions = [group.model_dump(exclude_none=True) for group in updated_groups]
            async with self._mutation_scope() as mutation:
                await mutation.apply(
                    group_definitions,
                    expected_rule_groups=expected_groups,
                    custom_rules=rule_definitions,
                    expected_custom_rules=expected_rules,
                    rule_id_mapping={current.id: updated.id},
                )
            await self._publish_config_changed(SystemConfigKey.CustomFilterRules, rule_definitions)
            await self._publish_config_changed(SystemConfigKey.UserFilterRuleGroups, group_definitions)
        else:
            await self._save_custom_rules(rules, final_rules)
        if updated.id is None:
            raise ValueError("更新后的自定义过滤规则缺少 id")
        refs = collect_custom_rule_group_refs(updated_groups, [updated.id]).get(updated.id, [])
        return {
            "message": f"已更新自定义过滤规则 {updated.id}",
            "custom_rule": serialize_custom_rule(updated, refs),
            "rule_groups_updated_for_rule_id_rename": renamed_refs,
        }

    async def delete_custom(self, rule_id: str) -> dict[str, Any]:
        """
        删除未被规则组引用的自定义过滤规则。
        """
        rules = get_custom_rules()
        if not any(rule.id == rule_id for rule in rules):
            raise ValueError(f"自定义过滤规则 '{rule_id}' 不存在")
        refs = collect_custom_rule_group_refs(get_rule_groups(), [rule_id]).get(rule_id, [])
        if refs:
            raise ValueError(f"自定义过滤规则 '{rule_id}' 仍被规则组引用: {', '.join(refs)}")
        remaining = [rule for rule in rules if rule.id != rule_id]
        await self._save_custom_rules(rules, remaining)
        return {
            "message": f"已删除自定义过滤规则 {rule_id}",
            "count": len(remaining),
        }

    async def add_group(
        self,
        *,
        name: str,
        rule_string: str,
        media_type: Optional[str] = None,
        category: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        校验并新增规则组。
        """
        groups = get_rule_groups()
        available_ids = set(get_builtin_rules()) | set(build_custom_rule_map())
        new_group, parsed = normalize_rule_group(
            name,
            rule_string,
            media_type,
            category,
            groups,
            available_ids,
        )
        if new_group.name is None:
            raise ValueError("新规则组缺少名称")
        expected = [group.model_dump(exclude_none=True) for group in groups]
        definitions = [*expected, new_group.model_dump(exclude_none=True)]
        async with self._mutation_scope() as mutation:
            await mutation.apply(definitions, expected_rule_groups=expected)
        await self._publish_config_changed(SystemConfigKey.UserFilterRuleGroups, definitions)
        usage = await collect_rule_group_usages(self._subscriptions, [new_group.name])
        return {
            "message": f"已新增规则组 {new_group.name}",
            "rule_group": serialize_rule_group(new_group, usage.get(new_group.name)),
            "parsed": parsed,
            "count": len(definitions),
        }

    async def reorder_groups(
        self,
        group_names: list[str],
        *,
        expected_group_names: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """
        按完整名称列表重排规则组，并复用原子修改作用域。
        """
        groups = get_rule_groups()
        current_names = [str(group.name) for group in groups if group.name]
        if len(current_names) != len(groups):
            raise ValueError("规则组存在缺少名称的损坏项，不能调整顺序")
        self._validate_reorder(
            "规则组",
            current_names,
            group_names,
            expected_group_names,
        )
        groups_by_name = {str(group.name): group for group in groups if group.name}
        ordered_groups = [groups_by_name[name] for name in group_names]
        expected = [group.model_dump(exclude_none=True) for group in groups]
        definitions = [group.model_dump(exclude_none=True) for group in ordered_groups]
        async with self._mutation_scope() as mutation:
            await mutation.apply(definitions, expected_rule_groups=expected)
        await self._publish_config_changed(SystemConfigKey.UserFilterRuleGroups, definitions)
        return {
            "message": "已调整过滤规则组顺序",
            "count": len(group_names),
            "group_names": group_names,
        }

    async def update_group(
        self,
        *,
        current_name: str,
        new_name: Optional[str] = None,
        rule_string: Optional[str] = None,
        media_type: Optional[str] = None,
        category: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        更新规则组并原子重写全局配置和订阅引用。
        """
        groups = get_rule_groups()
        current = next((group for group in groups if group.name == current_name), None)
        if current is None:
            raise ValueError(f"规则组 '{current_name}' 不存在")
        if current.name is None:
            raise ValueError("当前规则组缺少名称")
        available_ids = set(get_builtin_rules()) | set(build_custom_rule_map())
        updated, parsed = normalize_rule_group(
            new_name or current.name or "",
            rule_string if rule_string is not None else current.rule_string or "",
            media_type if media_type is not None else current.media_type,
            category if category is not None else current.category,
            groups,
            available_ids,
            original_name=current.name,
        )
        expected = [group.model_dump(exclude_none=True) for group in groups]
        final_groups = [updated if group.name == current.name else group for group in groups]
        definitions = [group.model_dump(exclude_none=True) for group in final_groups]
        async with self._mutation_scope() as mutation:
            result = await mutation.apply(
                definitions,
                expected_rule_groups=expected,
                previous_name=current.name,
                current_name=updated.name,
            )
        updated_name = updated.name
        if updated_name is None:
            raise ValueError("更新后的规则组缺少名称")
        await self._publish_config_changed(SystemConfigKey.UserFilterRuleGroups, definitions)
        usage = await collect_rule_group_usages(self._subscriptions, [updated_name])
        return {
            "message": f"已更新规则组 {updated_name}",
            "rule_group": serialize_rule_group(updated, usage.get(updated_name)),
            "parsed": parsed,
            "reference_updates": result.to_dict(),
        }

    async def delete_group(self, name: str) -> dict[str, Any]:
        """
        删除规则组并原子清理全部引用。
        """
        groups = get_rule_groups()
        if not any(group.name == name for group in groups):
            raise ValueError(f"规则组 '{name}' 不存在")
        expected = [group.model_dump(exclude_none=True) for group in groups]
        remaining = [group for group in groups if group.name != name]
        definitions = [group.model_dump(exclude_none=True) for group in remaining]
        async with self._mutation_scope() as mutation:
            result = await mutation.apply(
                definitions,
                expected_rule_groups=expected,
                previous_name=name,
            )
        await self._publish_config_changed(SystemConfigKey.UserFilterRuleGroups, definitions)
        return {
            "message": f"已删除规则组 {name}",
            "count": len(remaining),
            "reference_updates": result.to_dict(),
        }

    @staticmethod
    def _validate_reorder(
        item_label: str,
        current_names: list[str],
        requested_names: list[str],
        expected_names: Optional[list[str]],
    ) -> None:
        """
        验证重排列表完整、唯一且基于未过期的名称集合。
        """
        if any(not name.strip() for name in requested_names):
            raise ValueError(f"{item_label}顺序不能包含空名称")
        if len(set(requested_names)) != len(requested_names):
            raise ValueError(f"{item_label}顺序不能包含重复名称")
        if set(requested_names) != set(current_names):
            raise ValueError(f"{item_label}集合已变化，请重新读取后再试")
        if (
            expected_names is not None
            and current_names != expected_names
            and current_names != requested_names
        ):
            raise ValueError(f"{item_label}顺序已被其他请求修改，请重新读取后再试")
