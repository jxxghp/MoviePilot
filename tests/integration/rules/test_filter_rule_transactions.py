"""
通过真实配置仓储和事务作用域验证自定义过滤规则并发保存。
"""

import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.endpoints import rule as rule_endpoint
from app.application import filtering, rules
from app.application.configuration import SystemConfigService
from app.application.rules import AsyncRuleGroupMutationService, RuleGroupMutationConflictError
from app.db.adapters.configuration import SessionSystemConfigurationRepository
from app.db.adapters.subscription import SessionSubscriptionRepository
from app.db.models.subscribe import Subscribe
from app.db.models.systemconfig import SystemConfig
from app.db.oper.systemconfig import SystemConfigOper
from app.db.uow import SqlAlchemyAsyncUnitOfWork
from app.schemas.rule import (
    CustomFilterRuleCreateRequest,
    CustomFilterRuleUpdateRequest,
    CustomRuleDraft,
    FilterRuleGroupDraft,
    RuleDraftRequest,
)
from app.schemas.types import SystemConfigKey
from app.startup.composition import subscription as composition


def test_legacy_oversized_regex_survives_rule_rename_as_unknown() -> None:
    """
    旧身份改名后保留规则定义；静态分析无法覆盖的正则明确返回未知。
    """
    expression = "x" * 4097
    previous = [{"id": "OLD", "name": "旧名", "include": expression}]
    renamed = [{"id": "NEW", "name": "新名", "include": expression}]
    groups = [{"name": "默认", "rule_string": "OLD"}]
    renamed_groups = [{"name": "默认", "rule_string": "NEW"}]

    result = filtering.RuleAnalysisService().validate_changes(
        previous_groups=groups,
        previous_custom_rules=previous,
        rule_groups=renamed_groups,
        custom_rules=renamed,
        rule_id_mapping={"OLD": "NEW"},
        group_name_mapping={},
    )

    assert result.complete is False
    assert result.unknowns


def test_truncated_legacy_declared_conflicts_do_not_block_removing_a_member() -> None:
    """
    删除大型历史互斥组的一项时，诊断截断隐藏的剩余旧冲突仍须识别为历史问题。
    """
    service = filtering.RuleAnalysisService()
    ids = [f"R{index}" for index in range(17)]
    previous_rules = [
        {"id": rule_id, "name": rule_id, "conflict_groups": ["edition"]}
        for rule_id in ids
    ]
    previous_group = [{"name": "历史组", "rule_string": " & ".join(ids)}]
    remaining_ids = ids[1:]
    result = service.validate_changes(
        previous_groups=previous_group,
        previous_custom_rules=previous_rules,
        rule_groups=[{"name": "历史组", "rule_string": " & ".join(remaining_ids)}],
        custom_rules=previous_rules[1:],
        rule_id_mapping={ids[0]: None},
        group_name_mapping={},
    )

    assert len(result.conflicts) == len(remaining_ids) * (len(remaining_ids) - 1) // 2
    assert all(item.legacy for item in result.conflicts)


def test_legacy_reference_and_raw_fields_survive_unrelated_edit(monkeypatch) -> None:
    """
    修改显示名不清理历史未知字段、空值、正则空白或旧悬空引用，删除新引用仍失败。
    """
    custom = {"id": "A", "name": "旧名", "include": " A ", "exclude": None, "extra": 1}
    groups = [{"name": "旧组", "rule_string": "  A & MISSING  ", "category": None}]
    original = {SystemConfigKey.CustomFilterRules.value: [custom], SystemConfigKey.UserFilterRuleGroups.value: groups}
    monkeypatch.setattr(filtering, "get_configured_system_config", lambda: SimpleNamespace(get=lambda: original))
    service = filtering.FilterRuleService(None, None, AsyncMock())
    state = service.get_draft_state()
    draft = RuleDraftRequest(
        revision=state.revision,
        custom_rules=[CustomRuleDraft(original_id="A", id="A", name="新名", include=" A ")],
        rule_groups=[FilterRuleGroupDraft(original_name="旧组", **groups[0])],
    )
    assert service.check_draft(draft).unknowns
    prepared = service._prepare_draft(draft)
    assert prepared.custom == [dict(custom, name="新名")]
    assert prepared.groups == groups
    draft.custom_rules.clear()
    with pytest.raises(ValueError, match="不存在的规则: A"):
        service.check_draft(draft)


def test_rule_and_group_identities_stay_reserved_until_the_rename_is_saved(monkeypatch) -> None:
    """
    同名条目须带原身份，改名腾出的名称在本批次中仍由原条目保留。
    """
    original = {
        SystemConfigKey.CustomFilterRules.value: [{"id": "A", "name": "旧规则"}],
        SystemConfigKey.UserFilterRuleGroups.value: [{"name": "旧组", "rule_string": "A"}],
    }
    monkeypatch.setattr(filtering, "get_configured_system_config", lambda: SimpleNamespace(get=lambda: original))
    service = filtering.FilterRuleService(None, None, AsyncMock())
    state = service.get_draft_state()
    draft = RuleDraftRequest(
        revision=state.revision,
        custom_rules=[CustomRuleDraft(id="A", name="重建规则")],
        rule_groups=[FilterRuleGroupDraft(name="旧组", rule_string="A")],
    )

    with pytest.raises(ValueError, match="original_id"):
        service.check_draft(draft)
    draft.custom_rules.append(CustomRuleDraft(original_id="A", id="B", name="旧规则"))
    with pytest.raises(ValueError, match="复用或交换"):
        service.check_draft(draft)
    draft.custom_rules.pop(0)
    with pytest.raises(ValueError, match="original_name"):
        service.check_draft(draft)
    draft.rule_groups.append(FilterRuleGroupDraft(original_name="旧组", name="新组", rule_string="B"))
    with pytest.raises(ValueError, match="复用或交换"):
        service.check_draft(draft)
    draft.rule_groups.pop(0)
    assert service.check_draft(draft).conflicts == []


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        (SystemConfigKey.CustomFilterRules.value, {}, "不是完整对象列表"),
        (SystemConfigKey.UserFilterRuleGroups.value, {}, "不是完整对象列表"),
        (SystemConfigKey.CustomFilterRules.value, [None], "规则定义必须是对象"),
        (SystemConfigKey.CustomFilterRules.value, [{"name": "规则"}], "缺少有效 ID"),
        (SystemConfigKey.UserFilterRuleGroups.value, [{"name": "  "}], "缺少有效名称"),
        (SystemConfigKey.CustomFilterRules.value, [{"id": "A", "name": "A"}, {"id": "A", "name": "B"}], "重复 ID"),
        (SystemConfigKey.UserFilterRuleGroups.value, [{"name": "组"}, {"name": "组"}], "重复名称"),
    ],
)
def test_draft_refuses_malformed_existing_identities(monkeypatch, key, value, message) -> None:
    """
    缺失或重复的旧身份不能在联合保存时被当作删除后静默丢弃。
    """
    snapshot = {
        SystemConfigKey.CustomFilterRules.value: [{"id": "A", "name": "规则 A"}],
        SystemConfigKey.UserFilterRuleGroups.value: [{"name": "默认", "rule_string": "A"}],
    }
    snapshot[key] = value
    monkeypatch.setattr(filtering, "get_configured_system_config", lambda: SimpleNamespace(get=lambda: snapshot))
    service = filtering.FilterRuleService(None, None, AsyncMock())
    with pytest.raises(ValueError, match=message):
        service.get_draft_state()


@pytest.mark.parametrize("expression", ["!" * 32 + "4K", "(" * 10 + "4K" + ")" * 10])
def test_expensive_prefixes_do_not_reach_backtracking_parser(monkeypatch, expression) -> None:
    """
    深嵌套或长否定链通过线性结构验证后返回未知，不进入高回溯解析器。
    """
    monkeypatch.setattr(rules.RuleParser, "parse", lambda *_: pytest.fail("不应进入回溯解析"))
    result = filtering.RuleAnalysisService().validate_changes(
        previous_groups=[], previous_custom_rules=[], custom_rules=[],
        rule_groups=[{"name": "默认", "rule_string": expression}],
    )
    assert not result.complete and result.unknowns[0].code == "rule_analysis_limit"


def test_budget_skips_only_over_budget_priority_and_keeps_later_location() -> None:
    """
    预算超限的前置层级变为未知，后续低成本优先级仍保留原始位置。
    """
    prefix = " & ".join(["A"] * 260)
    result = filtering.RuleAnalysisService().validate_changes(
        previous_groups=[], previous_custom_rules=[],
        custom_rules=[{"id": "A", "name": "A", "include": "A"}],
        rule_groups=[{"name": "默认", "rule_string": f"{prefix} > 4K"}],
    )
    assert [(item.code, item.priority) for item in result.unknowns] == [
        ("rule_analysis_limit", 1),
        ("rule_analysis_unknown", 2),
    ]


def test_exhausted_parse_budget_preserves_priorities_across_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    预算恰好够解析首层时，本组剩余层级和后续整组都按原优先级报告未知。
    """
    expression = "A>B>C"
    monkeypatch.setattr(filtering, "MAX_OPERATIONS", len(expression) + filtering._MIN_PARSE_COST)
    result = filtering.RuleAnalysisService().analyze(
        rule_groups=[{"name": name, "rule_string": expression} for name in ("甲", "乙")],
        custom_rules=[{"id": "A", "name": "规则 A", "include": "HDR"}],
        revision="test",
    )
    assert not result.complete
    assert not result.conflicts
    assert [(item.group_name, item.priority, item.code) for item in result.unknowns] == [
        ("甲", 2, "rule_analysis_limit"),
        ("甲", 3, "rule_analysis_limit"),
        ("乙", 1, "rule_analysis_limit"),
        ("乙", 2, "rule_analysis_limit"),
        ("乙", 3, "rule_analysis_limit"),
    ]


def test_legacy_oversized_group_keeps_priorities_without_spending_parse_budget() -> None:
    """
    历史超长规则串逐层标为未知，后续组中可判定的冲突仍能定位。
    """
    groups = [
        {"name": "旧组", "rule_string": "A" * filtering.MAX_RULE_EXPRESSION_LENGTH + ">B>C"},
        {"name": "正常组", "rule_string": "4K & 1080P"},
    ]
    result = filtering.RuleAnalysisService().analyze(rule_groups=groups, custom_rules=[], revision="test")
    assert [item.priority for item in result.unknowns if item.group_name == "旧组"] == [1, 2, 3]
    assert any(item.group_name == "正常组" and item.code == "rule_declared_conflict" for item in result.conflicts)


@pytest.mark.parametrize("operation", ["add", "update", "delete"])
def test_custom_rule_mutations_reject_stale_snapshots(db, monkeypatch, operation) -> None:
    """
    两个请求都读取旧快照后，冲突请求明确失败，不覆盖另一已确认成功的规则。
    """
    monkeypatch.setattr(SystemConfigOper, "_instances", {})
    db.watermark(SystemConfig, Subscribe)
    original = [{"id": "A", "name": "Rule A"}, {"id": "B", "name": "Rule B"}]
    config = SystemConfigOper()
    db.add(SystemConfig(key=SystemConfigKey.CustomFilterRules.value, value=original),
           SystemConfig(key=SystemConfigKey.UserFilterRuleGroups.value, value=[]))
    config.load_snapshot(db.session)
    system_service = SystemConfigService(config, async_executor=SimpleNamespace(run=asyncio.to_thread))
    monkeypatch.setattr(filtering, "get_configured_system_config", lambda: system_service)
    monkeypatch.setattr(rules, "get_configured_system_config", lambda: system_service)
    scope = partial(composition.async_rule_group_mutation_scope, config.publish_many)
    service = filtering.FilterRuleService(None, scope, AsyncMock())

    async def execute():
        """
        在首次持久化边界暂停，确保两个异步用例都基于相同旧配置构造意图。
        """
        arrived = 0
        ready = asyncio.Event()
        original_scope = service._mutation_scope
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def synchronized_scope():
            """
            让两个修改同时到达持久化边界，验证旧快照只能提交一次。
            """
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), 5)
            async with original_scope() as mutation:
                yield mutation

        service._mutation_scope = synchronized_scope
        if operation == "add":
            tasks = [service.add_custom(rule_id=key, name=f"Rule {key}", include=None, exclude=None,
                                       size_range=None, seeders=None, publish_time=None) for key in ("C", "D")]
        elif operation == "update":
            tasks = [service.update_custom(current_rule_id=key, name=f"Updated {key}") for key in ("A", "B")]
        else:
            tasks = [service.delete_custom(key) for key in ("A", "B")]
        return await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)

    outcomes = asyncio.run(execute())
    conflicts = [value for value in outcomes if isinstance(value, RuleGroupMutationConflictError)]
    assert len(conflicts) == 1, outcomes
    assert sum(isinstance(value, dict) for value in outcomes) == 1, outcomes
    db.session.expire_all()
    stored = db.session.query(SystemConfig).filter_by(key=SystemConfigKey.CustomFilterRules.value).one().value
    if operation == "add":
        assert {item["id"] for item in stored} in ({"A", "B", "C"}, {"A", "B", "D"})
    elif operation == "update":
        assert sum(item["name"].startswith("Updated") for item in stored) == 1
    else:
        assert len(stored) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["add", "update", "delete"])
async def test_custom_rule_api_returns_explicit_conflict(monkeypatch, operation) -> None:
    """
    过期快照作为可重读后重试的业务失败返回，不能退化为未处理的服务器异常。
    """
    service = SimpleNamespace(**{f"{operation}_custom": AsyncMock(
        side_effect=RuleGroupMutationConflictError("规则已更新，请重新读取"))})
    monkeypatch.setattr(rule_endpoint, "_service", lambda _runtime: service)
    if operation == "add":
        result = await rule_endpoint.add_custom_rule(CustomFilterRuleCreateRequest(rule_id="R", name="Rule"), runtime=None)
    elif operation == "update":
        result = await rule_endpoint.update_custom_rule("R", CustomFilterRuleUpdateRequest(name="Updated"), runtime=None)
    else:
        result = await rule_endpoint.delete_custom_rule("R", runtime=None)
    assert result.success is False
    assert result.message == "规则已更新，请重新读取"


@pytest.mark.asyncio
async def test_independent_sqlite_scopes_reject_rule_snapshot_conflict(tmp_path) -> None:
    """
    不共享进程锁的两个真实会话也不能同时提交基于旧规则集合的不同变更。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rules.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SystemConfig.__table__.create)
            await connection.run_sync(Subscribe.__table__.create)
        async with AsyncSession(engine) as session:
            session.add_all([SystemConfig(key=key.value, value=[]) for key in (
                SystemConfigKey.UserFilterRuleGroups, SystemConfigKey.CustomFilterRules)])
            await session.commit()
        ready = asyncio.Event()
        arrived = 0

        async def mutate(rule_id):
            """
            每个命令拥有独占会话和事务，只通过数据库竞争协调。
            """
            nonlocal arrived
            async with AsyncSession(engine) as session:
                service = AsyncRuleGroupMutationService(
                    SessionSystemConfigurationRepository(session), SessionSubscriptionRepository(session),
                    SqlAlchemyAsyncUnitOfWork(session), AsyncMock())
                arrived += 1
                if arrived == 2:
                    ready.set()
                await ready.wait()
                try:
                    return await service.apply([], expected_rule_groups=[],
                                               custom_rules=[{"id": rule_id, "name": rule_id}], expected_custom_rules=[])
                except RuleGroupMutationConflictError as error:
                    return error

        outcomes = await asyncio.wait_for(asyncio.gather(mutate("A"), mutate("B")), 10)
        assert sum(isinstance(value, RuleGroupMutationConflictError) for value in outcomes) == 1
        async with AsyncSession(engine) as session:
            row = (await session.execute(select(SystemConfig).where(
                SystemConfig.key == SystemConfigKey.CustomFilterRules.value))).scalar_one()
            assert len(row.value) == 1
    finally:
        await engine.dispose()
