"""
通过真实路由、应用服务和数据库事务验证规则联合草稿的检查与保存契约。
"""

import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.context import get_host_runtime
from app.api.dependencies.auth import get_current_active_superuser_async
from app.api.endpoints import rule
from app.application import filtering
from app.application.configuration import SystemConfigService
from app.db.models.subscribe import Subscribe
from app.db.models.subscribeactivity import SubscribeActivity
from app.db.models.systemconfig import SystemConfig
from app.db.oper.systemconfig import SystemConfigOper
from app.factory import localized_http_exception_handler
from app.runtime.cache import CacheProxy, MemoryBackend
from app.schemas.types import MediaType, SystemConfigKey
from app.startup.composition.subscription import async_rule_group_mutation_scope

_DRAFT = "/api/v1/rule/draft"


@pytest.mark.parametrize(
    "payload",
    [
        {"revision": "snapshot"},
        {"revision": "snapshot", "custom_rules": [], "rule_groups": []},
        {"revision": "snapshot", "custom_rules": [], "check_groups": []},
        {"revision": "snapshot", "custom_rules": None},
        {"revision": "snapshot", "custom_rules": [], "rule_groups": None},
    ],
)
def test_save_requires_exactly_one_collection(draft_api, payload: dict) -> None:
    """
    保存请求不接受缺少、双重或检查专属的集合字段。

    :param draft_api: 使用真实草稿接口的测试客户端
    :param payload: 缺少集合、同时提交两类集合或混入检查字段的请求
    """
    client, events, _ = draft_api
    response = client.post(f"{_DRAFT}/save", json=payload)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][0] == "body"
    events.assert_not_awaited()


@pytest.fixture
def draft_api(db, monkeypatch):
    """
    装配包含两条互斥规则及交叉引用的隔离应用，使用真实提交后配置快照发布器。

    :param db: 在用例结束时回收规则、配置引用、订阅及其活动记录的临时数据库
    :param monkeypatch: 恢复应用层配置提供方及配置单例注册表的夹具
    :yields: 草稿接口客户端、事件记录器和被引用的订阅主键
    """
    # 保存草稿重写订阅引用时，订阅仓储会在同一事务内记录变更活动。
    db.watermark(SubscribeActivity)
    subscription = Subscribe(
        name="草稿引用测试",
        type=MediaType.TV.value,
        media_source="themoviedb",
        media_id="draft-reference",
        filter_groups=["乙", "甲"],
    )
    db.add(
        SystemConfig(
            key=SystemConfigKey.CustomFilterRules.value,
            value=[{"id": key, "name": f"规则{key}", "conflict_groups": ["edition"]} for key in ("A", "B")],
        ),
        SystemConfig(
            key=SystemConfigKey.UserFilterRuleGroups.value,
            value=[{"name": "甲", "rule_string": "A"}, {"name": "乙", "rule_string": "B"}],
        ),
        SystemConfig(key=SystemConfigKey.SearchFilterRuleGroups.value, value=["甲"]),
        SystemConfig(key=SystemConfigKey.DefaultMovieSubscribeConfig.value, value={"filter_groups": ["乙"]}),
        subscription,
    )
    # 配置快照只发布到本用例独享的实例，避免改变其他用例读取的进程单例。
    monkeypatch.setattr(SystemConfigOper, "_instances", {})
    config = SystemConfigOper()
    config.load_snapshot(db.session)
    service = SystemConfigService(config, async_executor=SimpleNamespace(run=asyncio.to_thread))
    monkeypatch.setattr(filtering, "get_configured_system_config", lambda: service)
    monkeypatch.setattr(MemoryBackend, "_region_caches", {})
    analyzer = filtering.RuleAnalysisService(CacheProxy(MemoryBackend(cache_type="lru", maxsize=16), "rule-draft-http"))
    events = AsyncMock()
    runtime = SimpleNamespace(
        agent=SimpleNamespace(
            subscriptions=None,
            async_rule_group_mutation_scope=partial(async_rule_group_mutation_scope, config.publish_many, analyzer),
        ),
        subscription=SimpleNamespace(rule_analysis=analyzer),
        system=SimpleNamespace(publish_config_changed=events),
    )
    app = FastAPI()
    app.include_router(rule.router, prefix="/api/v1/rule")
    app.add_exception_handler(HTTPException, localized_http_exception_handler)
    app.dependency_overrides[get_current_active_superuser_async] = lambda: SimpleNamespace(is_superuser=True)
    app.dependency_overrides[get_host_runtime] = lambda: runtime
    with TestClient(app) as client:
        yield client, events, subscription.id


def _read_payload(client: TestClient) -> dict:
    """
    从真实读取响应构建带原身份和内容版本的编辑请求。

    :param client: 挂载规则路由的测试客户端
    :return: 保留两类对象当前顺序的完整请求体
    """
    response = client.get(_DRAFT)
    assert response.status_code == 200
    snapshot = response.json()["data"]
    assert snapshot["revision"]
    return {
        "revision": snapshot["revision"],
        "custom_rules": [dict(item, original_id=item["id"]) for item in snapshot["custom_rules"]],
        "rule_groups": [dict(item, original_name=item["name"]) for item in snapshot["rule_groups"]],
    }


def _save(client: TestClient, draft: dict, collection: str):
    """
    使用读取时的版本发起一次单侧保存。

    :param client: 挂载规则路由的测试客户端
    :param draft: 完整的页面草稿
    :param collection: 本次保存的集合字段
    :return: 本次写入的 HTTP 响应
    """
    return client.post(f"{_DRAFT}/save", json={"revision": draft["revision"], collection: draft[collection]})


def _stored(db, key: SystemConfigKey):
    """
    重新从数据库读取配置，避免断言命中会话或运行快照缓存。

    :param db: 临时数据库载具
    :param key: 需要检查的配置项
    :return: 数据库实际持久化的配置值
    """
    db.session.expire_all()
    return db.session.query(SystemConfig).filter_by(key=key.value).one().value


@pytest.mark.parametrize("collection", ["custom_rules", "rule_groups"])
def test_draft_collection_limit_applies_to_check_and_save(draft_api, collection: str) -> None:
    """
    任一集合超过一千项时，检查和保存均在请求校验阶段返回对应字段的错误。
    """
    client, events, _ = draft_api
    draft = _read_payload(client)
    draft[collection] = [draft[collection][0]] * 1001
    for action in ("check", "save"):
        response = client.post(f"{_DRAFT}/check", json=draft) if action == "check" else _save(client, draft, collection)
        assert response.status_code == 422
        (error,) = response.json()["detail"]
        assert error["loc"] == ["body", collection]
        assert error["type"] == "too_long" and error["ctx"]["max_length"] == 1000
    events.assert_not_awaited()


@pytest.mark.parametrize(
    ("collection", "changes", "message"),
    [
        ("custom_rules", {"original_id": "B"}, "original_id"),
        ("custom_rules", {"id": ""}, "缺少 id"),
        ("custom_rules", {"id": "123"}, "至少含一个英文字母"),
        ("custom_rules", {"id": "4K"}, "与内置规则冲突"),
        ("custom_rules", {"name": " "}, "有效 ID 和名称"),
        ("custom_rules", {"name": "规则B"}, "名称重复"),
        ("custom_rules", {"name": "长" * 257}, "规则名称最多"),
        ("custom_rules", {"conflict_groups": [" "]}, "互斥组名不能为空"),
        ("custom_rules", {"include": "["}, "include 正则语法无效"),
        ("custom_rules", {"exclude": "("}, "exclude 正则语法无效"),
        ("custom_rules", {"size_range": "> 500", "seeders": "-1"}, "seeders"),
        ("rule_groups", {"original_name": "不存在"}, "original_name"),
        ("rule_groups", {"name": "乙"}, "复用或交换"),
        ("rule_groups", {"name": "长" * 257}, "规则组名称最多"),
        ("rule_groups", {"category": "电影"}, "media_type"),
        ("rule_groups", {"media_type": "tv", "rule_string": "A>>B"}, "语法错误"),
        ("rule_groups", {"rule_string": "A" * 65537}, "不能超过 65536"),
    ],
)
def test_invalid_draft_fields_are_rejected_before_publishing(
    draft_api, collection: str, changes: dict[str, object], message: str,
) -> None:
    """
    验证条目原身份、最终字段与规则串约束在检查和事务保存时一致，失败保留原快照。
    """
    client, events, _ = draft_api
    draft = _read_payload(client)
    draft[collection][0].update(changes)
    for action in ("check", "save"):
        response = client.post(f"{_DRAFT}/check", json=draft) if action == "check" else _save(client, draft, collection)
        assert response.status_code == 422
        assert response.json()["data"]["code"] == "invalid_draft"
        assert message in response.json()["message"]
    assert _read_payload(client)["revision"] == draft["revision"]
    events.assert_not_awaited()


def test_single_collection_save_does_not_persist_the_other_pending_collection(db, draft_api) -> None:
    """
    两侧均有本地目标修改时，自定义规则保存只持久化自定义规则。

    :param db: 检查两类配置各自提交结果的临时数据库
    :param draft_api: 使用真实规则服务和事务作用域的草稿接口
    """
    client, _, _ = draft_api
    draft = _read_payload(client)
    assert [item["id"] for item in draft["custom_rules"]] == ["A", "B"]
    assert [item["name"] for item in draft["rule_groups"]] == ["甲", "乙"]
    assert all(item["conflict_groups"] == ["edition"] for item in draft["custom_rules"])
    draft["custom_rules"][0]["name"] = "只保存规则"
    draft["rule_groups"][0]["rule_string"] = "B"

    saved = _save(client, draft, "custom_rules")

    assert saved.status_code == 200, saved.json()
    state = saved.json()["data"]
    assert state["custom_rules"][0]["name"] == "只保存规则"
    assert state["rule_groups"][0]["rule_string"] == "A"
    assert _stored(db, SystemConfigKey.CustomFilterRules)[0]["name"] == "只保存规则"
    assert _stored(db, SystemConfigKey.UserFilterRuleGroups)[0]["rule_string"] == "A"

    group_draft = _read_payload(client)
    group_draft["rule_groups"][0]["rule_string"] = "B"
    groups_saved = _save(client, group_draft, "rule_groups")
    assert groups_saved.status_code == 200, groups_saved.json()
    assert groups_saved.json()["data"]["custom_rules"][0]["name"] == "只保存规则"
    assert _stored(db, SystemConfigKey.UserFilterRuleGroups)[0]["rule_string"] == "B"


def test_custom_rule_save_preserves_dangling_group_references_until_group_deletion(db, draft_api) -> None:
    """
    自定义规则保存不清理历史悬空组引用，实际删除规则组时再清理所有引用。
    """
    client, _, subscription_id = draft_api
    config = SystemConfigOper()
    db.session.query(SystemConfig).filter_by(key=SystemConfigKey.SearchFilterRuleGroups.value).one().value = [
        "甲", "外部组"
    ]
    db.session.query(SystemConfig).filter_by(
        key=SystemConfigKey.DefaultMovieSubscribeConfig.value
    ).one().value = {"filter_groups": ["乙", "外部组"]}
    db.session.get(Subscribe, subscription_id).filter_groups = ["乙", "外部组"]
    db.session.commit()
    config.load_snapshot(db.session)

    draft = _read_payload(client)
    draft["custom_rules"][0]["name"] = "仅改自定义规则"
    saved = _save(client, draft, "custom_rules")
    assert saved.status_code == 200, saved.json()
    assert _stored(db, SystemConfigKey.SearchFilterRuleGroups) == ["甲", "外部组"]
    assert _stored(db, SystemConfigKey.DefaultMovieSubscribeConfig) == {
        "filter_groups": ["乙", "外部组"]
    }
    assert db.session.get(Subscribe, subscription_id).filter_groups == ["乙", "外部组"]

    draft = _read_payload(client)
    draft["rule_groups"] = []
    deleted = _save(client, draft, "rule_groups")
    assert deleted.status_code == 200, deleted.json()
    assert _stored(db, SystemConfigKey.SearchFilterRuleGroups) == []
    assert _stored(db, SystemConfigKey.DefaultMovieSubscribeConfig) == {"filter_groups": []}
    assert db.session.get(Subscribe, subscription_id).filter_groups == []


def test_seeders_range_is_validated_and_kept_in_the_saved_rule(draft_api) -> None:
    """
    单值和含边界闭区间经同一个人数解析器校验后按原格式保存。
    """
    client, _, _ = draft_api
    draft = _read_payload(client)
    draft["custom_rules"][0]["seeders"] = "1-10"

    saved = _save(client, draft, "custom_rules")

    assert saved.status_code == 200, saved.json()
    assert saved.json()["data"]["custom_rules"][0]["seeders"] == "1-10"


def test_valid_unprovable_regex_syntax_can_be_saved(draft_api) -> None:
    """
    静态推导不支持的合法 lookahead 正则不会和语法错误混为一类。
    """
    client, _, _ = draft_api
    draft = _read_payload(client)
    draft["custom_rules"][0]["include"] = "(?=HDR)"

    saved = _save(client, draft, "custom_rules")

    assert saved.status_code == 200, saved.json()
    assert saved.json()["data"]["custom_rules"][0]["include"] == "(?=HDR)"
    assert any(item["code"] == "rule_analysis_unknown" for item in saved.json()["data"]["diagnostics"]["unknowns"])


def test_check_reports_new_conflict_but_save_rejects_without_events(db, draft_api) -> None:
    """
    手动检查正常返回新增冲突；保存以 422 拒绝同一草稿，配置与事件均不变化。

    :param db: 检查事务后实际配置的临时数据库
    :param draft_api: 使用真实规则服务和事务作用域的草稿接口
    """
    client, events, _ = draft_api
    draft = _read_payload(client)
    draft["rule_groups"][0]["rule_string"] = "720P > A & B"
    checked = client.post(f"{_DRAFT}/check", json=draft)
    assert checked.status_code == 200
    analysis = checked.json()["data"]
    (conflict,) = analysis["conflicts"]
    assert conflict["code"] == "rule_declared_conflict"
    assert conflict["group_name"] == "甲" and conflict["priority"] == 2
    assert conflict["rule_ids"] == ["A", "B"] and not conflict["legacy"]
    assert conflict["message"] and "edition" in conflict["evidence"]
    rejected = _save(client, draft, "rule_groups")
    assert rejected.status_code == 422
    assert not rejected.json()["success"]
    assert rejected.json()["data"]["code"] == "rule_conflicts"
    assert rejected.json()["data"]["diagnostics"] == analysis
    assert client.get(_DRAFT).json()["data"]["revision"] == draft["revision"]
    assert _stored(db, SystemConfigKey.UserFilterRuleGroups)[0]["rule_string"] == "A"
    assert _stored(db, SystemConfigKey.CustomFilterRules)[0]["name"] == "规则A"
    events.assert_not_awaited()


def test_check_combines_selected_groups_without_changing_the_draft_or_save(draft_api) -> None:
    """
    改名后的组按选择顺序叠加。检查结果隔离于普通检查和保存，组合提示不阻止提交。
    """
    client, events, _ = draft_api
    draft = _read_payload(client)
    draft["rule_groups"][0].update(name="影片", rule_string="A > B", media_type="movie", category="华语电影")
    draft["rule_groups"][1].update(name="前置", rule_string="!B")
    selected = ["前置", "前置", "影片"]
    check = client.post(f"{_DRAFT}/check", json=dict(draft, check_groups=selected))
    assert check.status_code == 200, check.json()
    result = check.json()["data"]
    warning, = result["warnings"]
    assert (warning["code"], warning["group_name"], warning["priority"]) == ("rule_chain_conflict", "影片", 2)
    assert warning["rule_ids"] == ["B"]
    assert "电影 / 华语电影" in warning["message"] and "前置" in warning["message"]
    assert result["conflicts"] == []
    for names in ([], ["影片"], ["影片", "前置"]):
        plain = client.post(f"{_DRAFT}/check", json=dict(draft, check_groups=names)).json()["data"]
        assert plain["warnings"] == []
        assert plain["fingerprint"] == result["fingerprint"]
    invalid = client.post(f"{_DRAFT}/check", json=dict(draft, check_groups=["甲", "影片"]))
    assert invalid.status_code == 422 and "甲" in invalid.json()["message"]
    assert _read_payload(client)["revision"] == draft["revision"]
    events.assert_not_awaited()
    saved = _save(client, draft, "rule_groups")
    assert saved.status_code == 200 and saved.json()["data"]["diagnostics"]["warnings"] == []


def test_chain_priorities_report_all_covering_tiers_only_for_the_selected_order(draft_api) -> None:
    """
    先通过 HDR10 后，HDR 的正反分支组合覆盖后组第三档。换序或保存时不复用组合结论。
    """
    client, _, _ = draft_api
    draft = _read_payload(client)
    draft["custom_rules"][0].update(include="HDR", conflict_groups=[])
    draft["custom_rules"][1].update(include="HDR10", conflict_groups=[])
    saved_custom = _save(client, draft, "custom_rules")
    assert saved_custom.status_code == 200, saved_custom.json()
    draft["revision"] = saved_custom.json()["data"]["revision"]
    draft["rule_groups"][0]["rule_string"] = "B"
    draft["rule_groups"][1]["rule_string"] = "A & FREE > A & !FREE > WEBDL"
    response = client.post(f"{_DRAFT}/check", json=dict(draft, check_groups=["甲", "乙"]))
    warning, = response.json()["data"]["warnings"]
    assert (warning["code"], warning["group_name"], warning["priority"]) == ("rule_chain_shadowed", "乙", 3)
    assert "P1、P2" in warning["message"] and "甲" in warning["message"]
    reversed_order = client.post(f"{_DRAFT}/check", json=dict(draft, check_groups=["乙", "甲"]))
    assert reversed_order.json()["data"]["warnings"] == []
    saved = _save(client, draft, "rule_groups")
    assert saved.json()["data"]["diagnostics"]["warnings"] == []


def test_builtin_pattern_limit_does_not_hide_an_opposite_condition_in_another_group(draft_api) -> None:
    """
    内置 BLU 的复杂正则可能超过局部预算，仍能检查规则 ID 和其他组的可行分支。
    """
    client, _, _ = draft_api
    draft = _read_payload(client)
    draft["check_groups"] = ["甲", "乙"]
    draft["rule_groups"][0]["rule_string"] = "!BLU"
    draft["rule_groups"][1]["rule_string"] = "BLU > 4K"
    result = client.post(f"{_DRAFT}/check", json=draft).json()["data"]
    assert [(item["group_name"], item["priority"], item["rule_ids"]) for item in result["warnings"]] == [
        ("乙", 1, ["BLU"]),
    ]
    draft["rule_groups"][0]["rule_string"] = "!BLU > HDR"
    assert client.post(f"{_DRAFT}/check", json=draft).json()["data"]["warnings"] == []


def test_builtin_pattern_limit_cannot_hide_a_definite_conflict_on_save(draft_api) -> None:
    """
    BLU 自身展开超限时保留同档正反冲突；另一 OR 分支可通过时仍允许保存。
    """
    client, _, _ = draft_api
    draft = _read_payload(client)
    draft["rule_groups"][0]["rule_string"] = "BLU & !BLU"
    rejected = _save(client, draft, "rule_groups")
    assert rejected.status_code == 422
    result = rejected.json()["data"]["diagnostics"]
    assert [(item["code"], item["rule_ids"]) for item in result["conflicts"]] == [
        ("rule_boolean_conflict", ["BLU"]),
    ]
    draft["rule_groups"][0]["rule_string"] = "(BLU & !BLU) | A"
    assert _save(client, draft, "rule_groups").status_code == 200


def test_pattern_priority_warning_survives_save_and_cache_without_hiding_a_new_conflict(draft_api) -> None:
    """
    跨档包含关系只提示，保存后仍能看到。修改排除条件引入的同档冲突必须重新阻止保存。
    """
    client, _, _ = draft_api
    draft = _read_payload(client)
    draft["custom_rules"][0]["include"] = "HDR"
    draft["custom_rules"][1]["include"] = "HDR10"
    saved_custom = _save(client, draft, "custom_rules")
    assert saved_custom.status_code == 200, saved_custom.json()
    draft["revision"] = saved_custom.json()["data"]["revision"]
    draft["rule_groups"][0]["rule_string"] = "A > B"
    checked = client.post(f"{_DRAFT}/check", json=draft).json()["data"]
    assert not checked["conflicts"] and checked["complete"]
    warning, = checked["warnings"]
    assert (warning["code"], warning["group_name"], warning["priority"], warning["rule_ids"]) == (
        "rule_pattern_shadowed", "甲", 2, ["A", "B"],
    )
    saved = _save(client, draft, "rule_groups").json()["data"]
    assert saved["diagnostics"]["warnings"] == [warning]
    assert saved["rule_groups"][0]["rule_string"] == "A > B"
    draft["revision"] = saved["revision"]
    draft["custom_rules"][1]["exclude"] = "HDR"
    rejected = _save(client, draft, "custom_rules")
    assert rejected.status_code == 422
    result = rejected.json()["data"]["diagnostics"]
    assert result["warnings"] == []
    assert [(item["group_name"], item["code"]) for item in result["conflicts"]] == [
        ("甲", "rule_pattern_conflict"), ("乙", "rule_pattern_conflict"),
    ]


def test_negated_pattern_blocks_only_when_all_alternatives_conflict(draft_api) -> None:
    """
    命中 HDR10 必然满足 HDR，若同档否定 HDR 则拒绝写入，增加可行的或分支后允许保存。
    """
    client, events, _ = draft_api
    draft = _read_payload(client)
    draft["custom_rules"][0]["include"] = "HDR"
    draft["custom_rules"][1]["include"] = "HDR10"
    saved_custom = _save(client, draft, "custom_rules")
    assert saved_custom.status_code == 200, saved_custom.json()
    draft["revision"] = saved_custom.json()["data"]["revision"]
    events.reset_mock()
    draft["rule_groups"][0]["rule_string"] = "B & !A"
    rejected = _save(client, draft, "rule_groups")
    assert rejected.status_code == 422
    conflict, = rejected.json()["data"]["diagnostics"]["conflicts"]
    assert (conflict["code"], conflict["rule_ids"]) == ("rule_pattern_conflict", ["A", "B"])
    assert "HDR10" in conflict["message"] and "否定" in conflict["message"]
    events.assert_not_awaited()
    draft["rule_groups"][0]["rule_string"] = "(B & !A) | A"
    assert _save(client, draft, "rule_groups").status_code == 200


def test_complex_priority_coverage_is_advisory_and_keeps_the_original_expression(draft_api) -> None:
    """
    两个前档覆盖后档的全部分支时，检查和保存都要给出组与档号，仍按原表达式持久化。
    """
    client, _, _ = draft_api
    draft = _read_payload(client)
    draft["rule_groups"][0]["rule_string"] = "A > B > (A | B) & HDR"
    checked = client.post(f"{_DRAFT}/check", json=draft).json()["data"]
    warning, = checked["warnings"]
    assert (warning["code"], warning["group_name"], warning["priority"]) == ("rule_logic_shadowed", "甲", 3)
    assert "P1、P2" in warning["message"]
    saved = _save(client, draft, "rule_groups").json()["data"]
    assert saved["diagnostics"]["warnings"] == [warning]
    assert _read_payload(client)["rule_groups"][0]["rule_string"] == "A > B > (A | B) & HDR"


def test_swap_is_rejected_and_normal_id_rename_rewrites_saved_references(db, draft_api) -> None:
    """
    普通规则 ID 改名原子重写已保存引用；同批次 ID 交换被明确拒绝。

    :param db: 检查双配置、默认配置及订阅引用的临时数据库
    :param draft_api: 使用真实规则服务和事务作用域的草稿接口
    """
    client, events, subscription_id = draft_api
    draft = _read_payload(client)
    draft["custom_rules"][0]["id"], draft["custom_rules"][1]["id"] = "B", "A"
    checked = client.post(f"{_DRAFT}/check", json=draft)
    assert checked.status_code == 422
    events.assert_not_awaited()
    saved = _save(client, draft, "custom_rules")
    assert saved.status_code == 422, saved.json()
    assert "不能在本次提交中复用或交换" in saved.json()["message"]
    assert [item["id"] for item in _stored(db, SystemConfigKey.CustomFilterRules)] == ["A", "B"]
    events.assert_not_awaited()

    draft = _read_payload(client)
    draft["custom_rules"].append({"id": "A1", "name": "规则 A1", "conflict_groups": []})
    saved = _save(client, draft, "custom_rules")
    assert saved.status_code == 200, saved.json()

    group_draft = _read_payload(client)
    group_draft["rule_groups"][0]["rule_string"] = "  !A & A1 & !A  "
    saved = _save(client, group_draft, "rule_groups")
    assert saved.status_code == 200, saved.json()

    draft = _read_payload(client)
    draft["custom_rules"][0]["id"] = "RENAMED"
    saved = _save(client, draft, "custom_rules")
    assert saved.status_code == 200, saved.json()
    state = saved.json()["data"]
    assert state["revision"] != draft["revision"]
    assert state["diagnostics"]["revision"] == state["revision"]
    assert state["rule_groups"][0]["rule_string"] == "  !RENAMED & A1 & !RENAMED  "
    assert [item["id"] for item in _stored(db, SystemConfigKey.CustomFilterRules)] == ["RENAMED", "B", "A1"]
    assert _stored(db, SystemConfigKey.UserFilterRuleGroups)[0]["rule_string"] == "  !RENAMED & A1 & !RENAMED  "
    assert SystemConfigKey.CustomFilterRules in {call.args[0] for call in events.await_args_list}
    assert SystemConfigKey.UserFilterRuleGroups in {call.args[0] for call in events.await_args_list}

    reuse_draft = _read_payload(client)
    reuse_draft["custom_rules"].append({"id": "RENAMED", "name": "重复 ID"})
    reused = _save(client, reuse_draft, "custom_rules")
    assert reused.status_code == 422
    assert "复用或交换" in reused.json()["message"]

    group_draft = _read_payload(client)
    group_draft["rule_groups"][0]["name"] = "影片"
    group_saved = _save(client, group_draft, "rule_groups")
    assert group_saved.status_code == 200, group_saved.json()
    assert _stored(db, SystemConfigKey.SearchFilterRuleGroups) == ["影片"]
    assert _stored(db, SystemConfigKey.DefaultMovieSubscribeConfig) == {"filter_groups": ["乙"]}
    assert db.session.get(Subscribe, subscription_id).filter_groups == ["乙", "影片"]
    events.reset_mock()
    stale_check = client.post(f"{_DRAFT}/check", json=group_draft)
    assert stale_check.status_code == 409
    assert stale_check.json()["data"]["code"] == "revision_conflict"
    assert stale_check.json()["data"]["expected_revision"] == group_draft["revision"]
    assert stale_check.json()["data"]["actual_revision"] == group_saved.json()["data"]["revision"]
    stale_save = _save(client, group_draft, "custom_rules")
    assert stale_save.status_code == 409
    assert stale_save.json()["data"]["code"] == "revision_conflict"
    assert stale_save.json()["data"]["expected_revision"] == group_draft["revision"]
    assert stale_save.json()["data"]["actual_revision"] == group_saved.json()["data"]["revision"]
    events.assert_not_awaited()


@pytest.mark.parametrize("key", [SystemConfigKey.CustomFilterRules, SystemConfigKey.UserFilterRuleGroups])
def test_save_rechecks_database_after_check_even_when_process_snapshot_is_stale(db, draft_api, key) -> None:
    """
    手动检查后直接更新数据库，保存时仍需在事务内核对两项配置，拒绝覆盖并发更改。

    :param db: 模拟另一写入方的临时数据库
    :param draft_api: 使用真实规则服务和事务作用域的草稿接口
    :param key: 绕过运行快照单独修改的配置项
    """
    client, events, _ = draft_api
    draft = _read_payload(client)
    draft["rule_groups"][0]["rule_string"] = "A | B"
    assert client.post(f"{_DRAFT}/check", json=draft).status_code == 200
    row = db.session.query(SystemConfig).filter_by(key=key.value).one()
    changed = [dict(row.value[0], name="并发修改"), *row.value[1:]]
    row.value = changed
    db.session.commit()
    assert client.get(_DRAFT).json()["data"]["revision"] == draft["revision"]
    stale = _save(client, draft, "rule_groups")
    assert stale.status_code == 409
    assert stale.json()["data"]["code"] == "revision_conflict"
    assert _stored(db, key) == changed
    events.assert_not_awaited()
