"""
规则域：用户规则组配置访问、内置规则定义与规则解析器，
过滤模块与 Agent 工具共享同一事实来源。
"""

import copy
import re
import threading
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Protocol
from typing import Literal as TypingLiteral

from pyparsing import (
    Combine,
    Forward,
    Literal,
    ParseBaseException,
    ParseResults,
    Word,
    alphanums,
    alphas,
    infix_notation,
    nums,
    opAssoc,
)

from app.application.classification.reference import classification_category_resolver_snapshot
from app.application.configuration import (
    SystemConfigStagingPort,
    get_configured_system_config,
)
from app.application.outbox import SyncUnitOfWork
from app.application.subscription.contract import (
    SubscriptionPatch,
    SubscriptionReferenceStagingPort,
    SubscriptionSnapshot,
)
from app.domain.context import MediaInfo
from app.runtime.thread import ThreadHelper
from app.schemas.common import JsonData
from app.schemas.rule import CustomRule, FilterRuleGroup, RuleDraftAnalysis
from app.schemas.types import SystemConfigKey

if TYPE_CHECKING:
    from app.domain.filtering import FilterLevel
    from app.schemas.search import SearchDiagnosticRuleGroup, SearchDiagnosticWarning

_RULE_GROUP_LIST_CONFIG_KEYS = (
    SystemConfigKey.SearchFilterRuleGroups,
    SystemConfigKey.SubscribeFilterRuleGroups,
    SystemConfigKey.BestVersionFilterRuleGroups,
)
_RULE_GROUP_DEFAULT_CONFIG_KEYS = (
    SystemConfigKey.DefaultMovieSubscribeConfig,
    SystemConfigKey.DefaultTvSubscribeConfig,
    SystemConfigKey.DefaultMusicSubscribeConfig,
)


class FilterRuleParser(Protocol):
    """
    描述可选的过滤规则加速解析能力。
    """

    def parse_filter_rule(self, expression: str) -> Optional[list[Any]]:
        """
        返回加速解析结构；不可用时返回 None。

        :param expression: 由规则标识、逻辑运算和优先级组成的过滤表达式
        :return: 解析后的规则结构，原生能力不可用时为 None，由调用方回退到 Python 解析
        """
        ...


_filter_rule_parser: Optional[FilterRuleParser] = None


def configure_filter_rule_parser(parser: Optional[FilterRuleParser]) -> None:
    """
    由启动组合根注入或清除可选规则解析加速器。
    """
    global _filter_rule_parser
    _filter_rule_parser = parser


class AsyncRuleGroupUnitOfWork(Protocol):
    """
    异步规则组修改事务的最小提交与回滚端口。
    """

    async def commit(self) -> None:
        """
        提交规则定义及全部引用更新。
        """

    async def rollback(self) -> None:
        """
        回滚规则定义及全部引用更新。
        """


class RuleGroupMutationConflictError(RuntimeError):
    """
    规则定义已被并发修改，拒绝用过期快照覆盖新值。
    """


class RuleAnalysisPort(Protocol):
    """
    比较当前事务的两组规则快照，不在分析中修改配置或读取数据库。
    """

    def validate_changes(
        self,
        *,
        previous_groups: list[dict[str, JsonData]],
        previous_custom_rules: list[dict[str, JsonData]],
        rule_groups: list[dict[str, JsonData]],
        custom_rules: list[dict[str, JsonData]],
        rule_id_mapping: Optional[Mapping[str, Optional[str]]],
        group_name_mapping: Mapping[str, Optional[str]],
        revision: str = "",
        check_only: bool = False,
    ) -> RuleDraftAnalysis:
        """
        同步校验最终快照；调用方仅在校验通过后暂存变更。

        :param previous_groups: 锁定后读取的旧规则组
        :param previous_custom_rules: 同一事务读取的旧自定义规则
        :param rule_groups: 目标规则组，表达式使用最终 ID
        :param custom_rules: 目标自定义规则
        :param revision: 完整配置版本；留空时由旧快照计算
        :param check_only: 手动检查返回冲突，不拒绝新增冲突
        :param rule_id_mapping: 原 ID 到最终 ID 的映射，删除项映射到 None
        :param group_name_mapping: 原组名到最终组名的映射，删除项映射到 None
        :return: 与提交内容对应的完整分析结果
        :raises ValueError: 新增确定冲突或提交了无效定义
        """
        ...


class RuleStringValidationError(ValueError):
    """
    不包含解析器输入摘要的规则配置定位信息。

    :ivar code: 区分无效 ID、悬空引用和表达式语法错误的稳定代码
    :ivar rule_ids: 完整的相关 ID，保留旧 ID 中的空白，语法错误时为空
    """

    def __init__(self, code: str, rule_ids: Iterable[str] = ()) -> None:
        """
        构造可写入日志的中文说明，完整 ID 不依赖解析器截断的异常文本。
        """
        self.code = code
        self.rule_ids = tuple(dict.fromkeys(rule_ids))
        labels = ", ".join(repr(rule_id) for rule_id in self.rule_ids)
        messages = {
            "rule_id_invalid": f"引用了无效的规则 ID：{labels}；ID 仅支持英文字母和数字，且至少包含一个字母",
            "rule_id_missing": f"引用了不存在的规则 ID：{labels}",
            "rule_syntax_invalid": "规则表达式语法错误，请检查运算符、括号和优先级层级",
        }
        super().__init__(messages[code])


@dataclass(frozen=True, slots=True)
class RuleGroupSubscriptionChange:
    """
    一条已提交的订阅规则组引用变更。

    :param subscribe_id: 受本次规则组变更影响的订阅主键
    :param name: 订阅展示名称
    :param season: 订阅季号，非剧集订阅可为 None
    :param filter_groups: 引用更新后订阅实际使用的规则组名称
    """

    subscribe_id: int
    name: str
    season: Optional[int]
    filter_groups: tuple[str, ...]

    def to_dict(self) -> dict[str, JsonData]:
        """
        返回 Agent 响应可直接序列化的兼容字典。
        """
        return {
            "subscribe_id": self.subscribe_id,
            "name": self.name,
            "season": self.season,
            "filter_groups": list(self.filter_groups),
        }


@dataclass(frozen=True, slots=True)
class RuleGroupMutation:
    """
    规则定义和全部引用在同一事务提交后的稳定结果。

    :param configurations: 本次事务提交后的规则定义与相关系统配置值
    :param subscriptions: 本次事务中已更新规则组引用的订阅记录
    :param diagnostics: 事务内与最终快照一并校验得到的冲突诊断
    """

    configurations: Mapping[SystemConfigKey, JsonData]
    subscriptions: tuple[RuleGroupSubscriptionChange, ...]
    diagnostics: RuleDraftAnalysis

    def to_dict(self) -> dict[str, JsonData]:
        """
        返回现有 Agent 工具使用的引用更新响应结构。
        """
        return {
            "global_settings": {
                key.value: copy.deepcopy(value)
                for key, value in self.configurations.items()
                if key != SystemConfigKey.UserFilterRuleGroups
            },
            "subscribes": [change.to_dict() for change in self.subscriptions],
        }


def _map_rule_group_names(
    values: object,
    name_mapping: Mapping[str, Optional[str]],
    valid_names: set[str],
) -> list[str]:
    """
    按删除或改名意图映射引用，并按最终定义清理悬空名称。
    """
    result: list[str] = []
    for raw_name in values if isinstance(values, list) else []:
        original_name = str(raw_name)
        name = name_mapping.get(original_name, original_name)
        if name is not None and name in valid_names and name not in result:
            result.append(name)
    return result


def _rewrite_default_config(
    value: object,
    name_mapping: Mapping[str, Optional[str]],
    valid_names: set[str],
) -> dict[str, JsonData]:
    """
    复制默认订阅配置并只重写其中的规则组引用。
    """
    original = copy.deepcopy(value) if isinstance(value, dict) else {}
    original_groups = original.get("filter_groups")
    updated_groups = _map_rule_group_names(
        original_groups, name_mapping, valid_names
    )
    if updated_groups == (original_groups or []):
        return original
    original["filter_groups"] = updated_groups
    return original


def _rule_definition_snapshot(
    value: JsonData,
    expected: Optional[list[dict[str, JsonData]]],
    label: str,
) -> list[dict[str, JsonData]]:
    """
    核对加锁后的快照；未配置时按空集合处理，拒绝覆盖并发修改。

    :param value: 事务锁内读取的规则定义配置
    :param expected: 提交依据的快照，纯规则组修改可不指定旧自定义规则
    :param label: 发生冲突时供用户定位的配置项名称
    :return: 不共享可变值的字典定义集合
    :raises RuleGroupMutationConflictError: 提交的预期快照与事务中读取的值不同
    """
    if value is None:
        value = []
    if expected is not None and _canonical_rule_definition_snapshot(value) != _canonical_rule_definition_snapshot(expected):
        raise RuleGroupMutationConflictError(f"{label}已被其他请求修改，请重新读取后再试")
    if not isinstance(value, list):
        raise ValueError(f"{label}应为列表")
    definitions: list[dict[str, JsonData]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError(f"{label}包含无效配置项")
        definitions.append(copy.deepcopy(item))
    return definitions


def _canonical_rule_definition_snapshot(value: object) -> object:
    """
    只折叠可选字段的 JSON 空值差异，维持旧模型与草稿的 CAS 兼容。

    :param value: 原配置或模型投影中的完整规则定义
    :return: 缺失字段与显式空值等价的稳定比较投影
    """
    if not isinstance(value, list):
        return value
    normalized = []
    for item in value:
        if not isinstance(item, dict):
            return value
        normalized.append({
            key: nested
            for key, nested in item.items()
            if nested is not None and not (key == "conflict_groups" and nested == [])
        })
    return normalized


def _rule_group_name_mapping(
    previous_name: Optional[str],
    current_name: Optional[str],
    name_mapping: Optional[Mapping[str, Optional[str]]],
) -> dict[str, Optional[str]]:
    """
    合并历史单项改名参数与基于原身份的批量引用映射。

    :param previous_name: 历史调用方传入的原规则组名称
    :param current_name: 历史调用方传入的目标名称，None 表示删除
    :param name_mapping: 联合草稿声明的原名称到最终名称映射
    :return: 仅对原引用应用一次的最终名称映射
    """
    result = dict(name_mapping or {})
    if previous_name is not None and previous_name != current_name:
        result[previous_name] = current_name
    return result


def _subscription_change(
    subscription: SubscriptionSnapshot,
    filter_groups: list[str],
) -> RuleGroupSubscriptionChange:
    """
    把事务内订阅快照投影为提交结果。
    """
    return RuleGroupSubscriptionChange(
        subscribe_id=subscription.id,
        name=subscription.name,
        season=subscription.season,
        filter_groups=tuple(filter_groups),
    )


class SyncRuleGroupMutationService:
    """
    在一个同步 UoW 内原子提交规则定义、配置引用和订阅引用。
    """

    def __init__(
        self,
        configuration: SystemConfigStagingPort,
        subscriptions: SubscriptionReferenceStagingPort,
        unit_of_work: SyncUnitOfWork,
        publish: Callable[[Mapping[SystemConfigKey, JsonData]], None],
        analysis: RuleAnalysisPort,
    ) -> None:
        """
        注入共享 Session 的端口、UoW、提交后发布器和进程级分析服务。

        :param analysis: 同步和异步写入共用的有界规则分析服务
        """
        self._configuration = configuration
        self._subscriptions = subscriptions
        self._unit_of_work = unit_of_work
        self._publish = publish
        self._analysis = analysis

    def apply(
        self,
        rule_groups: list[dict[str, JsonData]],
        *,
        expected_rule_groups: list[dict[str, JsonData]],
        custom_rules: Optional[list[dict[str, JsonData]]] = None,
        expected_custom_rules: Optional[list[dict[str, JsonData]]] = None,
        previous_name: Optional[str] = None,
        current_name: Optional[str] = None,
        rule_id_mapping: Optional[Mapping[str, Optional[str]]] = None,
        group_name_mapping: Optional[Mapping[str, Optional[str]]] = None,
        expected_revision: str = "",
    ) -> RuleGroupMutation:
        """
        原子保存规则组及可选自定义规则，并重写全部规则组引用。

        :param rule_groups: 按最终顺序排列的规则组
        :param expected_rule_groups: 本次更新依据的完整旧组快照
        :param custom_rules: 可选的完整目标自定义规则
        :param expected_custom_rules: 同一事务应匹配的旧自定义规则快照
        :param previous_name: 兼容单组改名调用的原组名
        :param current_name: 兼容单组改名调用的最终组名，None 表示删除
        :param rule_id_mapping: 原规则 ID 到最终 ID 的映射；None 表示删除
        :param group_name_mapping: 原组名到最终组名的映射；None 表示删除
        :param expected_revision: 完整草稿的原始内容版本，旧单项接口仅核对模型快照
        :return: 已原子提交的配置和订阅引用变更
        :raises RuleGroupMutationConflictError: 当前配置不再匹配旧快照
        :raises ValueError: 新快照包含无效定义或新增的确定冲突
        """
        if (custom_rules is None) != (expected_custom_rules is None):
            raise ValueError("自定义规则写入必须同时提供当前快照和目标值")
        try:
            result = self._stage(
                rule_groups,
                expected_rule_groups,
                custom_rules,
                expected_custom_rules,
                rule_id_mapping,
                _rule_group_name_mapping(previous_name, current_name, group_name_mapping),
                expected_revision,
            )
            self._unit_of_work.commit()
        except Exception:
            self._unit_of_work.rollback()
            raise
        self._publish(copy.deepcopy(dict(result.configurations)))
        return result

    def _stage(
        self,
        rule_groups: list[dict[str, JsonData]],
        expected_rule_groups: list[dict[str, JsonData]],
        custom_rules: Optional[list[dict[str, JsonData]]],
        expected_custom_rules: Optional[list[dict[str, JsonData]]],
        rule_id_mapping: Optional[Mapping[str, Optional[str]]],
        group_name_mapping: Mapping[str, Optional[str]],
        expected_revision: str,
    ) -> RuleGroupMutation:
        """
        在同步 Session 中锁定事实源并暂存全部变化。
        """
        changes: dict[SystemConfigKey, JsonData] = {}
        definitions = copy.deepcopy(rule_groups)
        valid_names = {
            str(group["name"])
            for group in definitions
            if isinstance(group.get("name"), str) and group["name"]
        }
        original_definitions = self._configuration.get_for_update(
            SystemConfigKey.UserFilterRuleGroups
        )
        original_custom_rules = self._configuration.get_for_update(
            SystemConfigKey.CustomFilterRules
        )
        previous_groups = _rule_definition_snapshot(original_definitions, expected_rule_groups, "规则组")
        previous_custom = _rule_definition_snapshot(
            original_custom_rules, expected_custom_rules, "自定义规则"
        )
        custom_definitions = copy.deepcopy(custom_rules) if custom_rules is not None else previous_custom
        diagnostics = self._analysis.validate_changes(
            previous_groups=previous_groups,
            previous_custom_rules=previous_custom,
            rule_groups=definitions,
            custom_rules=custom_definitions,
            rule_id_mapping=rule_id_mapping,
            group_name_mapping=group_name_mapping,
            revision=expected_revision,
        )
        if previous_groups != definitions:
            definition_payload = list[JsonData](definitions)
            self._configuration.stage_set(
                SystemConfigKey.UserFilterRuleGroups, definition_payload
            )
            changes[SystemConfigKey.UserFilterRuleGroups] = definition_payload

        if previous_custom != custom_definitions:
            custom_payload = list[JsonData](custom_definitions)
            self._configuration.stage_set(
                SystemConfigKey.CustomFilterRules,
                custom_payload,
            )
            changes[SystemConfigKey.CustomFilterRules] = custom_payload

        # 旧设置入口整批替换时可能没有改名映射，仍需按实际删除的组清理引用。
        if not group_name_mapping and all(group.get("name") in valid_names for group in previous_groups):
            return RuleGroupMutation(changes, (), diagnostics)

        for key in _RULE_GROUP_LIST_CONFIG_KEYS:
            original = self._configuration.get_for_update(key)
            list_updated = _map_rule_group_names(
                original, group_name_mapping, valid_names
            )
            if list_updated != (original or []):
                list_payload = list[JsonData](list_updated)
                self._configuration.stage_set(key, list_payload)
                changes[key] = list_payload

        for key in _RULE_GROUP_DEFAULT_CONFIG_KEYS:
            original = self._configuration.get_for_update(key)
            default_updated = _rewrite_default_config(
                original, group_name_mapping, valid_names
            )
            if default_updated != (original or {}):
                self._configuration.stage_set(key, default_updated)
                changes[key] = default_updated

        subscription_changes = []
        for subscription in self._subscriptions.list_for_reference_rewrite():
            original = list(subscription.filter_groups or [])
            updated = _map_rule_group_names(
                original, group_name_mapping, valid_names
            )
            if updated == original:
                continue
            self._subscriptions.stage_update(
                subscription.id,
                SubscriptionPatch({"filter_groups": list[JsonData](updated)}),
            )
            subscription_changes.append(_subscription_change(subscription, updated))
        return RuleGroupMutation(changes, tuple(subscription_changes), diagnostics)


class AsyncRuleGroupMutationService:
    """
    在一个异步 UoW 内原子提交规则定义、配置引用和订阅引用。
    """

    def __init__(
        self,
        configuration: SystemConfigStagingPort,
        subscriptions: SubscriptionReferenceStagingPort,
        unit_of_work: AsyncRuleGroupUnitOfWork,
        publish: Callable[[Mapping[SystemConfigKey, JsonData]], Awaitable[None]],
        analysis: RuleAnalysisPort,
    ) -> None:
        """
        注入共享 AsyncSession 的端口、UoW、提交后发布器和进程级分析服务。

        :param analysis: 全部宿主规则写入入口共用的有界规则分析服务
        """
        self._configuration = configuration
        self._subscriptions = subscriptions
        self._unit_of_work = unit_of_work
        self._publish = publish
        self._analysis = analysis

    async def apply(
        self,
        rule_groups: list[dict[str, JsonData]],
        *,
        expected_rule_groups: list[dict[str, JsonData]],
        custom_rules: Optional[list[dict[str, JsonData]]] = None,
        expected_custom_rules: Optional[list[dict[str, JsonData]]] = None,
        previous_name: Optional[str] = None,
        current_name: Optional[str] = None,
        rule_id_mapping: Optional[Mapping[str, Optional[str]]] = None,
        group_name_mapping: Optional[Mapping[str, Optional[str]]] = None,
        expected_revision: str = "",
    ) -> RuleGroupMutation:
        """
        异步原子保存规则组及可选自定义规则，并重写全部引用。

        :param rule_groups: 按最终顺序排列的规则组
        :param expected_rule_groups: 本次更新依据的完整旧组快照
        :param custom_rules: 可选的完整目标自定义规则
        :param expected_custom_rules: 同一事务应匹配的旧自定义规则快照
        :param previous_name: 兼容单组改名调用的原组名
        :param current_name: 兼容单组改名调用的最终组名，None 表示删除
        :param rule_id_mapping: 原规则 ID 到最终 ID 的映射；None 表示删除
        :param group_name_mapping: 原组名到最终组名的映射；None 表示删除
        :param expected_revision: 完整草稿的原始内容版本，旧单项接口仅核对模型快照
        :return: 已原子提交的配置和订阅引用变更
        :raises RuleGroupMutationConflictError: 当前配置不再匹配旧快照
        :raises ValueError: 新快照包含无效定义或新增的确定冲突
        """
        if (custom_rules is None) != (expected_custom_rules is None):
            raise ValueError("自定义规则写入必须同时提供当前快照和目标值")
        try:
            result = await self._stage(
                rule_groups,
                expected_rule_groups,
                custom_rules,
                expected_custom_rules,
                rule_id_mapping,
                _rule_group_name_mapping(previous_name, current_name, group_name_mapping),
                expected_revision,
            )
            await self._unit_of_work.commit()
        except Exception:
            await self._unit_of_work.rollback()
            raise
        await self._publish(copy.deepcopy(dict(result.configurations)))
        return result

    async def _stage(
        self,
        rule_groups: list[dict[str, JsonData]],
        expected_rule_groups: list[dict[str, JsonData]],
        custom_rules: Optional[list[dict[str, JsonData]]],
        expected_custom_rules: Optional[list[dict[str, JsonData]]],
        rule_id_mapping: Optional[Mapping[str, Optional[str]]],
        group_name_mapping: Mapping[str, Optional[str]],
        expected_revision: str,
    ) -> RuleGroupMutation:
        """
        在 AsyncSession 中锁定事实源并暂存全部变化。
        """
        changes: dict[SystemConfigKey, JsonData] = {}
        definitions = copy.deepcopy(rule_groups)
        valid_names = {
            str(group["name"])
            for group in definitions
            if isinstance(group.get("name"), str) and group["name"]
        }
        original_definitions = await self._configuration.async_get_for_update(
            SystemConfigKey.UserFilterRuleGroups
        )
        original_custom_rules = await self._configuration.async_get_for_update(
            SystemConfigKey.CustomFilterRules
        )
        previous_groups = _rule_definition_snapshot(original_definitions, expected_rule_groups, "规则组")
        previous_custom = _rule_definition_snapshot(
            original_custom_rules, expected_custom_rules, "自定义规则"
        )
        custom_definitions = copy.deepcopy(custom_rules) if custom_rules is not None else previous_custom
        diagnostics = await ThreadHelper().run(
            self._analysis.validate_changes,
            previous_groups=previous_groups,
            previous_custom_rules=previous_custom,
            rule_groups=definitions,
            custom_rules=custom_definitions,
            rule_id_mapping=rule_id_mapping,
            group_name_mapping=group_name_mapping,
            revision=expected_revision,
        )
        if previous_groups != definitions:
            definition_payload = list[JsonData](definitions)
            await self._configuration.async_stage_set(
                SystemConfigKey.UserFilterRuleGroups, definition_payload
            )
            changes[SystemConfigKey.UserFilterRuleGroups] = definition_payload

        if previous_custom != custom_definitions:
            custom_payload = list[JsonData](custom_definitions)
            await self._configuration.async_stage_set(
                SystemConfigKey.CustomFilterRules,
                custom_payload,
            )
            changes[SystemConfigKey.CustomFilterRules] = custom_payload

        # 旧设置入口整批替换时可能没有改名映射，仍需按实际删除的组清理引用。
        if not group_name_mapping and all(group.get("name") in valid_names for group in previous_groups):
            return RuleGroupMutation(changes, (), diagnostics)

        for key in _RULE_GROUP_LIST_CONFIG_KEYS:
            original = await self._configuration.async_get_for_update(key)
            list_updated = _map_rule_group_names(
                original, group_name_mapping, valid_names
            )
            if list_updated != (original or []):
                list_payload = list[JsonData](list_updated)
                await self._configuration.async_stage_set(key, list_payload)
                changes[key] = list_payload

        for key in _RULE_GROUP_DEFAULT_CONFIG_KEYS:
            original = await self._configuration.async_get_for_update(key)
            default_updated = _rewrite_default_config(
                original, group_name_mapping, valid_names
            )
            if default_updated != (original or {}):
                await self._configuration.async_stage_set(key, default_updated)
                changes[key] = default_updated

        subscription_changes = []
        subscriptions = await self._subscriptions.async_list_for_reference_rewrite()
        for subscription in subscriptions:
            original = list(subscription.filter_groups or [])
            updated = _map_rule_group_names(
                original, group_name_mapping, valid_names
            )
            if updated == original:
                continue
            await self._subscriptions.async_stage_update(
                subscription.id,
                SubscriptionPatch({"filter_groups": list[JsonData](updated)}),
            )
            subscription_changes.append(_subscription_change(subscription, updated))
        return RuleGroupMutation(changes, tuple(subscription_changes), diagnostics)


@dataclass(slots=True)
class FilterDiagnostics:
    """
    一次过滤的实际执行记录，资源下标始终指向调用方传入的列表。

    :param groups: 按执行顺序选择的适用组，供明细中的组下标定位
    :param levels: 宿主引擎实际执行的档位和条件，旧扩展不提供时为空
    :param has_candidates: 宿主是否返回了候选，None 表示宿主尚未执行成功
    :ivar _dispatched: 此作用域是否已进入过一次链调度，防止插件的嵌套调用串写
    """

    groups: list[FilterRuleGroup] = field(default_factory=list)
    levels: list["FilterLevel"] = field(default_factory=list)
    has_candidates: Optional[bool] = None
    _dispatched: bool = field(default=False, init=False, repr=False)

    @property
    def completed(self) -> bool:
        """
        宿主正常结束即算完成，包含过滤后候选为空和无适用组的情形。
        """
        return self.has_candidates is not None


_filter_diagnostics: ContextVar[Optional[FilterDiagnostics]] = ContextVar("filter_diagnostics", default=None)
_rule_group_snapshot: ContextVar[Optional[FilterRuleGroup]] = ContextVar("rule_group_snapshot", default=None)


@contextmanager
def capture_filter_diagnostics(*, enabled: bool = True) -> Iterator[Optional[FilterDiagnostics]]:
    """
    为一次过滤创建明细容器，显式嵌套或异常退出时自动恢复外层记录。

    :param enabled: 关闭时屏蔽外层收集器，省去本次明细分配
    :yields: 过滤完成后可读取的诊断信息，关闭时为 None
    """
    diagnostics = FilterDiagnostics() if enabled else None
    with _filter_diagnostics.set(diagnostics):
        try:
            yield diagnostics
        finally:
            # 调度器可能隔离了宿主异常，失败前已检查的部分档位不能当成完整结论。
            if diagnostics is not None and not diagnostics.completed:
                diagnostics.levels.clear()


@contextmanager
def filter_dispatch_scope() -> Iterator[None]:
    """
    由首个过滤调度使用当前收集器，插件重入需显式开启自己的诊断作用域。
    """
    diagnostics = _filter_diagnostics.get()
    if diagnostics is not None and diagnostics._dispatched:
        with _filter_diagnostics.set(None):
            yield
        return
    if diagnostics is not None:
        diagnostics._dispatched = True
    yield


def current_filter_levels() -> Optional[list["FilterLevel"]]:
    """
    返回当前调用的明细列表；普通调用和已完成的调用无需继续写入。
    """
    diagnostics = _filter_diagnostics.get()
    return diagnostics.levels if diagnostics is not None and not diagnostics.completed else None


def report_filter_result(groups: list[FilterRuleGroup], *, has_candidates: bool) -> None:
    """
    宿主成功返回时发布本次使用的组，供调用方区分正常透传、未命中和执行失败。

    :param groups: 实际传给过滤引擎的规则组，顺序与明细中的组下标一致
    :param has_candidates: 宿主过滤后是否有候选，独立于插件聚合结果和引擎的逐档记录能力
    """
    diagnostics = _filter_diagnostics.get()
    if diagnostics is not None and not diagnostics.completed:
        diagnostics.groups = groups
        diagnostics.has_candidates = has_candidates


class RuleHelper:
    """
    读取用户过滤规则配置，并按媒体上下文选择适用规则组。
    """

    @staticmethod
    @contextmanager
    def use_rule_group_snapshot(group: FilterRuleGroup) -> Iterator[None]:
        """
        复用调用方已经读取的单组配置，保证响应与实际过滤使用同一版本。

        :param group: 本次按名称查询的规则组，仅在请求同一单组时使用
        """
        with _rule_group_snapshot.set(group):
            yield

    @staticmethod
    def get_rule_groups() -> List[FilterRuleGroup]:
        """
        返回用户配置的全部过滤规则组。
        """
        rule_groups: List[dict[str, Any]] = get_configured_system_config().get(
            SystemConfigKey.UserFilterRuleGroups
        )
        if not rule_groups:
            return []
        return [FilterRuleGroup(**group) for group in rule_groups]

    def get_rule_group(self, group_name: str) -> Optional[FilterRuleGroup]:
        """
        按名称返回过滤规则组。
        """
        return next(
            (group for group in self.get_rule_groups() if group.name == group_name),
            None,
        )

    def get_rule_group_by_media(
        self,
        media: Optional[MediaInfo] = None,
        group_names: Optional[list[str]] = None,
    ) -> List[FilterRuleGroup]:
        """
        按媒体类型、生效分类和候选名称筛选适用规则组。

        规则组的分类名称通过活动分类策略关联媒体，兼容已有目录路径条件。

        :param media: 已识别并应用最终分类的媒体；未提供时仅匹配无类型限制的规则组
        :param group_names: 限定规则组名称；为空时检查全部配置规则组
        :return: 按传入 group_names 顺序（未传时按配置顺序）返回的适用规则组，分类不跨主媒体类型匹配
        """
        snapshot = _rule_group_snapshot.get()
        rule_groups = [snapshot] if snapshot and group_names == [snapshot.name] else self.get_rule_groups()
        if group_names:
            groups_by_name = {group.name: group for group in rule_groups}
            rule_groups = [
                groups_by_name[name]
                for name in dict.fromkeys(group_names)
                if name in groups_by_name
            ]
        return self.applicable_groups(media, rule_groups)

    @staticmethod
    def applicable_groups(
        media: Optional[MediaInfo], rule_groups: Iterable[FilterRuleGroup],
    ) -> list[FilterRuleGroup]:
        """
        对调用方已读取的规则组快照应用同一份分类策略，保留原有顺序。

        :param media: 已识别的媒体；为空时只保留无限制的组
        :param rule_groups: 正在过滤或测试的规则组
        :return: 满足媒体类型及分类条件的规则组
        """
        category_resolver = classification_category_resolver_snapshot()
        return [
            group
            for group in rule_groups
            if not group.media_type
            or (
                media
                and media.type
                and group.media_type == media.type.value
                and (not group.category or category_resolver.matches_media_category(media, group.category))
            )
        ]

    def explain_rule_groups(
        self, *, media: Optional[MediaInfo], group_names: list[str],
    ) -> list["SearchDiagnosticRuleGroup"]:
        """
        用现有规则选择策略说明所选规则的适用范围，不执行资源过滤。

        :param media: 实际交给过滤器的媒体上下文；标题搜索传 None
        :param group_names: 本次选择的规则组名称；空列表不诊断其它规则
        :return: 按选择顺序返回适用、作用范围不符或配置已删除的说明
        """
        if not group_names:
            return []
        # 搜索诊断在首次调用时加载，规则服务导入不扩大启动模块集合。
        from app.schemas.search import SearchDiagnosticRuleGroup

        configured = {group.name: group for group in self.get_rule_groups()}
        effective = {group.name for group in self.get_rule_group_by_media(media=media, group_names=group_names)}
        result = []
        for name in dict.fromkeys(group_names):
            group = configured.get(name)
            reason: Optional[TypingLiteral["rule_group_not_applicable", "rule_group_missing"]] = None
            if group is None:
                reason = "rule_group_missing"
            elif name not in effective:
                reason = "rule_group_not_applicable"
            result.append(SearchDiagnosticRuleGroup(
                name=name, status="skipped" if reason else "effective", reason=reason,
                media_type=group.media_type if group else None,
                categories=[group.category] if group and group.category else [],
            ))
        return result

    def diagnose_rule_groups(
        self, *, media: Optional[MediaInfo], group_names: list[str],
    ) -> list["SearchDiagnosticWarning"]:
        """
        检查本次所选且适用的规则组配置，不将配置告警推测为资源拒绝。

        :param media: 本次过滤使用的媒体上下文，标题搜索传 None
        :param group_names: 本次选择的规则组名称；空列表不检查其它组
        :return: 完整 ID 与规则组定位组成的安全告警，不含原始解析异常
        """
        if not group_names:
            return []
        from app.schemas.search import SearchDiagnosticWarning

        available_ids = [*BUILTIN_RULE_SET, *(rule.id for rule in self.get_custom_rules() if rule.id is not None)]
        warnings = []
        for group in self.get_rule_group_by_media(media=media, group_names=group_names):
            issue = describe_rule_string_error(group.rule_string or "", available_ids)
            if issue is not None:
                warnings.append(SearchDiagnosticWarning(code=issue.code, rule_group=group.name,
                                                        rule_ids=list(issue.rule_ids)))
        return warnings

    @staticmethod
    def get_custom_rules() -> List[CustomRule]:
        """
        返回用户配置的全部自定义过滤规则。
        """
        rules: List[dict[str, Any]] = get_configured_system_config().get(
            SystemConfigKey.CustomFilterRules
        )
        if not rules:
            return []
        return [CustomRule(**rule) for rule in rules]

    def get_custom_rule(self, rule_id: str) -> Optional[CustomRule]:
        """
        按 ID 返回一条自定义过滤规则。
        """
        return next(
            (rule for rule in self.get_custom_rules() if rule.id == rule_id),
            None,
        )


def replace_group_name_in_list(
    values: Optional[Iterable[str]],
    old_name: str,
    new_name: str,
) -> list[str]:
    """
    更新配置里的规则组名引用，并顺手去重。
    """
    result = []
    for value in values or []:
        mapped = new_name if value == old_name else value
        if mapped not in result:
            result.append(mapped)
    return result


# 成品分辨率以主标题和站点标签为准，副标题可能介绍母盘、花絮或其他版本。
_4K_RESOLUTION_MARKERS = r"2160[pi]|x2160|(?:3840|4096)\s*[x×*]\s*2160"
# 先判断是否存在超高清分辨率或原盘标记，再排除低分辨率压制。
# 使用 [\s\S] 兼容冲突分析器，扫描部分使用非环视边界以保留 Rust 快速路径。
_NON_4K_RESOLUTION_EXCLUDE = (
    rf"\A(?![\s\S]*(?:{_4K_RESOLUTION_MARKERS}|(?:^|[^A-Za-z0-9])BD(?:66|100)(?:[^A-Za-z0-9]|$)))"
    r"[\s\S]*(?:^|[^A-Za-z0-9])(?:1080[pi]|x1080|720[pi]|x720|576[pi]|480[pi])(?:[^A-Za-z0-9]|$)"
)

# 内置规则只在这里维护一份，便于过滤模块和 Agent 工具共享同一套事实来源。
BUILTIN_RULE_SET: Dict[str, dict[str, Any]] = {
    # 蓝光原盘
    "BLU": {
        "include": [
            r"(?i)(\bBlu-?Ray\b.*\b(?:VC-?1|AVC|MPEG-?2)\b|\b(?:UHD|4K|2160p)\b(?:.*Blu-?Ray)?.*\b(?:HEVC|H\.?265)\b|\bBlu-?Ray\b.*\b(?:UHD|4K|2160p)\b.*\b(?:HEVC|H\.?265)\b|\b(?:COMPLETE|FULL)\b.*\b(?:(?:UHD|4K|2160p)\b.*)?Blu-?Ray\b|\b(BD25|BD50|BD66|BD100|BDMV|MiniBD)\b)"
        ],
        "exclude": [
            r"(?i)(\b[XH]\.?264\b|\b[XH]\.?265\b|\bWEB-?DL\b|\bWEB-?RIP\b|\bHDTV(?:RIP)?\b|\bREMUX\b|\bBDRip\b|\bBRRip\b|\bHDRip\b|\bENCODE\b|\b(?<!WEB-|HDTV)RIP\b)"
        ],
    },
    # 4K 超高清分辨率
    "4K": {
        "include": [_4K_RESOLUTION_MARKERS, r"4k(?<![0-9]4k)(?!bps|hz)"],
        "exclude": [_NON_4K_RESOLUTION_EXCLUDE],
        "match": ["title", "labels"],
        "conflict_groups": ["resolution"],
    },
    # 1080P 全高清分辨率
    "1080P": {
        "include": [r"1080[pi]|x1080"],
        "exclude": [],
        "conflict_groups": ["resolution"],
    },
    # 720P 高清分辨率
    "720P": {
        "include": [r"720[pi]|x720"],
        "exclude": [],
        "conflict_groups": ["resolution"],
    },
    # 中字
    "CNSUB": {
        "include": [
            r"[中国國繁简](/|\s|\\|\|)?[繁简英粤]|[英简繁](/|\s|\\|\|)?[中繁简]"
            r"|繁體|简体|[中国國][字配]|国语|國語|中文|中字|简日|繁日|简繁|繁体"
            r"|([\s,.-\[])(chs|cht)(|[\s,.-\]])"
            r"|(?<![a-z0-9])(?<!\d\s)(gb|big5)(?![a-z0-9])"
        ],
        "exclude": [],
        "tmdb": {
            "original_language": "zh,cn",
        },
    },
    # 官种
    "GZ": {
        "include": [r"官方", r"官种", r"官组"],
        "match": ["labels"],
    },
    # 特效字幕
    "SPECSUB": {
        "include": [r"特效"],
        "exclude": [],
    },
    # 蓝光来源
    "BLURAY": {
        "include": [r"Blu-?Ray"],
        "exclude": [],
    },
    # 超高清蓝光来源
    "UHD": {
        "include": [
            r"(?:^|[^A-Za-z0-9])(?:(?:4K)?UHD(?:BD|TV|Blu-?Ray|Remux|Rip)?|Ultra[\s.-]?HD)(?:[^A-Za-z0-9]|$)"
        ],
        "exclude": [_NON_4K_RESOLUTION_EXCLUDE],
        "match": ["title", "labels"],
    },
    # H.265 视频编码
    "H265": {
        "include": [r"[Hx].?265|HEVC"],
        "exclude": [],
    },
    # H.264 视频编码
    "H264": {
        "include": [r"[Hx].?264|AVC"],
        "exclude": [],
    },
    # 杜比视界
    "DOLBY": {
        "include": [
            r"Dolby[\s._-]+Vision|DOVI|(?:^|[^A-Za-z0-9\u4e00-\u9fff])DV(?:[^A-Za-z0-9\u4e00-\u9fff]|$)|杜比[视視]界"
        ],
        "exclude": [],
    },
    # 杜比全景声
    "ATMOS": {
        "include": [r"Dolby[\s.+]+Atmos|Atmos|杜比全景[声聲]"],
        "exclude": [],
    },
    # 高动态范围图像
    "HDR": {
        "include": [
            r"(?:^|[^A-Za-z0-9\u4e00-\u9fff])(?:HDR|HLG)(?:[^A-Za-z0-9\u4e00-\u9fff]|$)|HDR10|HDRVivid"
        ],
        "exclude": [],
    },
    # 标准动态范围图像
    "SDR": {
        "include": [r"[\s.]+SDR[\s.]+"],
        "exclude": [],
    },
    # 重编码
    "REMUX": {
        "include": [r"REMUX"],
        "exclude": [],
    },
    # 流媒体下载来源
    "WEBDL": {
        "include": [r"WEB-?DL|WEB-?RIP"],
        "exclude": [],
    },
    # 免费
    "FREE": {
        "downloadvolumefactor": 0,
    },
    # 国语配音
    "CNVOI": {
        "include": [r"[国國][语語]配音|[国國]配|[国國][语語]"],
        "exclude": [],
        "tmdb": {
            "original_language": "zh",
        },
    },
    # 粤语配音
    "HKVOI": {
        "include": [r"粤语配音|粤语"],
        "exclude": [],
    },
    # 每秒 60 帧视频
    "60FPS": {
        "include": [r"60fps|60帧"],
        "exclude": [],
    },
    # 立体视频（复合立体封装词走无环视线性匹配；独立 3D 字面量打头并局部排除“动画/动漫/国漫”）
    "3D": {
        "include": [
            r"(?:^|[^A-Za-z0-9])(?:BD3D|3DBD|Blu-?Ray3D|3DBlu-?Ray)(?:[^A-Za-z0-9]|$)",
            r"(?:^|[^A-Za-z0-9])(?:[HF](?:SBS|OU)|(?:Half|Full)[\s.-]?(?:SBS|OU))(?:[^A-Za-z0-9]|$)",
            r"(?:^|[^A-Za-z0-9])(?:3D(?:SBS|HSBS|FSBS|OU|HOU|FOU|TAB|MVC)"
            r"|(?:SBS|HSBS|FSBS|OU|HOU|FOU|TAB|MVC)3D)(?:[^A-Za-z0-9]|$)",
            r"3D(?<![A-Za-z0-9]3D)(?!\s*(?:[动動][画畫漫]|[国國]漫))(?![A-Za-z0-9])",
        ],
        "exclude": [],
    },
    # Hi-Res 无损音频
    "HIRES": {
        "include": [r"(?i)\b(?:Hi[ ._-]?Res(?:olution)?|DSD(?:64|128|256|512)?)\b|高解析|(?:24|32)\s*(?:-?bit|位)"],
        "exclude": [],
    },
    # 无损音频
    "LOSSLESS": {
        "include": [r"(?i)\b(?:Lossless|FLAC|ALAC|APE|WAV|WAVE|AIFF?|PCM|DSD|DSF|DFF)\b|无损"],
        "exclude": [],
    },
    "FLAC": {"include": [r"(?i)(?<![A-Z0-9])FLAC(?![A-Z0-9])"], "exclude": []},
    "ALAC": {"include": [r"(?i)(?<![A-Z0-9])ALAC(?![A-Z0-9])"], "exclude": []},
    "APE": {"include": [r"(?i)(?<![A-Z0-9])APE(?![A-Z0-9])"], "exclude": []},
    "WAV": {"include": [r"(?i)(?<![A-Z0-9])WAV(?:E)?(?![A-Z0-9])"], "exclude": []},
    "DSD": {"include": [r"(?i)(?<![A-Z0-9])(?:DSD(?:64|128|256|512)?|DSF|DFF)(?![A-Z0-9])"], "exclude": []},
    "MP3": {"include": [r"(?i)(?<![A-Z0-9])MP3(?![A-Z0-9])"], "exclude": []},
    "AAC": {"include": [r"(?i)(?<![A-Z0-9])(?:AAC|M4A)(?![A-Z0-9])"], "exclude": []},
    "OPUS": {"include": [r"(?i)(?<![A-Z0-9])OPUS(?![A-Z0-9])"], "exclude": []},
    "BITRATE320": {"include": [r"(?i)(?<!\d)320\s*k(?:bps?|b(?:it)?/?s?)?(?![a-z])"], "exclude": []},
    "BITRATE256": {"include": [r"(?i)(?<!\d)256\s*k(?:bps?|b(?:it)?/?s?)?(?![a-z])"], "exclude": []},
    "BITRATE192": {"include": [r"(?i)(?<!\d)192\s*k(?:bps?|b(?:it)?/?s?)?(?![a-z])"], "exclude": []},
}


class RuleParser:
    """
    按线程隔离解析器状态，解析用户规则表达式。
    """

    _lock = threading.Lock()
    _thread_local = threading.local()

    def __init__(self) -> None:
        """
        定义语法规则
        """
        with self._lock:
            if not hasattr(self._thread_local, 'initialized'):
                # 表达式
                expr: Forward = Forward()
                # 原子
                atom: Combine = Combine(Word(alphas, alphanums) | (Word(nums) + Word(alphas, alphanums)))
                # 逻辑非操作符
                operator_not: Literal = Literal('!').set_parse_action(lambda t: 'not')
                # 逻辑或操作符
                operator_or: Literal = Literal('|').set_parse_action(lambda t: 'or')
                # 逻辑与操作符
                operator_and: Literal = Literal('&').set_parse_action(lambda t: 'and')
                # 定义表达式的语法规则
                expr <<= (operator_not + expr) | atom | ('(' + expr + ')')

                # 运算符优先级
                self.expr = infix_notation(expr,
                                           [(operator_not, 1, opAssoc.RIGHT),
                                            (operator_and, 2, opAssoc.LEFT),
                                            (operator_or, 2, opAssoc.LEFT)])

                self._thread_local.expr = self.expr
                self._thread_local.initialized = True
            else:
                self.expr = self._thread_local.expr

    def parse(self, expression: str) -> ParseResults:
        """
        解析给定的表达式。

        :param expression: 待解析的完整规则表达式
        :return: 逻辑表达式解析结果
        :raises ParseException: 包含不合法语法或无法消费的尾部内容
        """
        if _filter_rule_parser is not None:
            try:
                accelerated = _filter_rule_parser.parse_filter_rule(expression)
            except Exception:
                accelerated = None
            if accelerated is not None:
                return _RustParseResults(accelerated)
        return self.expr.parse_string(expression, parse_all=True)


class _RustParseResults(list[Any]):
    """
    包装 Rust 解析结果，提供本模块调用方使用的 as_list/asList 接口。
    """

    def as_list(self) -> list[Any]:
        """
        返回兼容 pyparsing.ParseResults.as_list 的列表结构。
        """
        return list(self)

    # 保留 pyparsing 的历史驼峰方法名，兼容既有调用方。
    def asList(self) -> list[Any]:  # noqa: N802
        """
        返回兼容 pyparsing.ParseResults.asList 的列表结构。
        """
        return self.as_list()


def describe_rule_string_error(
    rule_string: str, available_rule_ids: Iterable[str],
) -> Optional[RuleStringValidationError]:
    """
    按完整操作数诊断规则表达式，避免将含空格的旧 ID 拆成多个错误片段。

    本检查只诊断配置；运行时仍按实际需要延迟解析层级，不能因未执行的坏层级
    改变高优先级命中或后续规则组的短路语义。

    :param rule_string: 需要检查的完整规则表达式
    :param available_rule_ids: 当前内置和自定义 ID，旧 ID 保留原始空白
    :return: 首类配置错误；全部语法和引用有效时返回 None
    """
    available = set(available_rule_ids)
    aliases: dict[str, list[str]] = {}
    for rule_id in sorted(available):
        aliases.setdefault(rule_id.strip(), []).append(rule_id)
    operands = [span.strip() for span in re.findall(r"[^!&|()>]+", rule_string) if span.strip()]
    invalid_ids = []
    missing_ids = []
    for operand in operands:
        originals = [operand] if operand in available else aliases.get(operand, [operand])
        invalid = [rule_id for rule_id in originals if not re.fullmatch(r"[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*", rule_id)]
        if invalid:
            invalid_ids.extend(invalid)
        elif operand not in available:
            missing_ids.append(operand)
    if invalid_ids:
        return RuleStringValidationError("rule_id_invalid", invalid_ids)
    if missing_ids:
        return RuleStringValidationError("rule_id_missing", missing_ids)
    parser = RuleParser()
    for level in rule_string.split(">"):
        if not level.strip():
            return RuleStringValidationError("rule_syntax_invalid")
        try:
            parser.parse(level.strip())
        except ParseBaseException:
            return RuleStringValidationError("rule_syntax_invalid")
    return None


if __name__ == '__main__':
    expression_str = """
     SPECSUB & CNVOI & 4K & !BLU & !REMUX & !WEBDL & 60FPS & !DOLBY & !SDR & !3D > CNSUB & CNVOI & 4K & !BLU & !REMUX & !WEBDL & 60FPS & !DOLBY & !SDR & !3D > SPECSUB & 4K & !BLU & !REMUX & !WEBDL & 60FPS & !DOLBY & !SDR & !3D > CNSUB & 4K & !BLU & !REMUX & !WEBDL & 60FPS & !DOLBY & !SDR & !3D > SPECSUB & CNVOI & 4K & !BLU & !REMUX & !WEBDL & !DOLBY & HDR & !3D > CNSUB & CNVOI & 4K & !BLU & !REMUX & !WEBDL & !DOLBY & HDR & !3D > SPECSUB & CNVOI & 4K & !BLU & !REMUX & !WEBDL & !DOLBY & !3D > CNSUB & CNVOI & 4K & !BLU & !REMUX & !WEBDL & !DOLBY & !3D > SPECSUB & 4K & !BLU & !REMUX & !WEBDL & !DOLBY & HDR & !3D > CNSUB & 4K & !BLU & !REMUX & !WEBDL & !DOLBY & HDR & !3D > SPECSUB & 4K & !BLU & !REMUX & !WEBDL & !DOLBY & !3D > CNSUB & 4K & !BLU & !REMUX & !WEBDL & !DOLBY & !3D > SPECSUB & CNVOI & 4K & WEBDL & 60FPS & !DOLBY & !SDR & !3D > CNSUB & CNVOI & 4K & WEBDL & 60FPS & !DOLBY & !SDR & !3D > SPECSUB & 4K & WEBDL & 60FPS & !DOLBY & !SDR & !3D > CNSUB & 4K & WEBDL & 60FPS & !DOLBY & !SDR & !3D > SPECSUB & CNVOI & 4K & WEBDL & !DOLBY & HDR & !3D > CNSUB & CNVOI & 4K & WEBDL & !DOLBY & HDR & !3D > SPECSUB & CNVOI & 4K & WEBDL & !DOLBY & !3D > CNSUB & CNVOI & 4K & WEBDL & !DOLBY & !3D > SPECSUB & 4K & WEBDL & !DOLBY & HDR & !3D > CNSUB & 4K & WEBDL & !DOLBY & HDR & !3D > SPECSUB & 4K & WEBDL & !DOLBY & !3D > CNSUB & 4K & WEBDL & !DOLBY & !3D > SPECSUB & CNVOI & 4K & !BLU & !WEBDL & !DOLBY & HDR & !3D > CNSUB & CNVOI & 4K & !BLU & !WEBDL & !DOLBY & HDR & !3D > SPECSUB & CNVOI & 4K & !BLU & !WEBDL & !DOLBY & !3D > CNSUB & CNVOI & 4K & !BLU & !WEBDL & !DOLBY & !3D > SPECSUB & 4K & !BLU & !WEBDL & !DOLBY & HDR & !3D > CNSUB & 4K & !BLU & !WEBDL & !DOLBY & HDR & !3D > SPECSUB & 4K & !BLU & !WEBDL & !DOLBY & !SDR & !3D > CNSUB & 4K & !BLU & !WEBDL & !DOLBY & !SDR & !3D > 4K & !BLU & !REMUX & !DOLBY & HDR & !3D > 4K & !BLURAY & !REMUX & !DOLBY & !3D > SPECSUB & 1080P & !BLU & !REMUX & !WEBDL & !DOLBY & HDR & !3D > CNSUB & 1080P & !BLU & !REMUX & !WEBDL & !DOLBY & HDR & !3D > SPECSUB & 1080P & !BLU & !REMUX & !WEBDL & !DOLBY & !3D > CNSUB & 1080P & !BLU & !REMUX & !WEBDL & !DOLBY & !3D > SPECSUB & 1080P & !BLU & !WEBDL & !DOLBY & HDR & !3D > CNSUB & 1080P & !BLU & !WEBDL & !DOLBY & HDR & !3D > SPECSUB & 1080P & !BLU & !WEBDL & !DOLBY & !3D > CNSUB & 1080P & !BLU & !WEBDL & !DOLBY & !3D > SPECSUB & 1080P & WEBDL & !DOLBY & HDR & !3D > CNSUB & 1080P & WEBDL & !DOLBY & HDR & !3D > SPECSUB & 1080P & WEBDL & !DOLBY & !3D > CNSUB & 1080P & WEBDL & !DOLBY & !3D > 1080P & !BLU & !REMUX & !DOLBY & HDR & !3D > 1080P & !BLU & !REMUX & !DOLBY & !3D
    """
    for exp in expression_str.split('>'):
        parsed_expr = RuleParser().parse(exp.strip())
        print(parsed_expr.asList())
