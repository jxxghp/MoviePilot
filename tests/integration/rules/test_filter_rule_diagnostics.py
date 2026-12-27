"""
验证旧规则 ID 的完整定位、规则配置诊断与过滤器的延迟解析合同。
"""

from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import auth as auth_dependencies
from app.api.endpoints import system
from app.application import rules
from app.chain.search.facade import SearchChain
from app.chain.search.manual import _ManualPage
from app.domain.context import MediaInfo, TorrentInfo
from app.modules.filter import FilterModule
from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
from app.runtime.localization import LocaleHelper
from app.schemas.rule import CustomRule, FilterRuleGroup
from app.schemas.types import MediaType


@pytest.fixture
def rule_test_api(monkeypatch):
    """
    使用真实路由、调度器和过滤器，仅替换媒体来源与已保存规则的配置读取。

    :yields: 隔离客户端、可调整的规则组和媒体识别替身
    """
    group = FilterRuleGroup(name="电影", media_type="电影", rule_string="4K & HDR > 1080P & !HDR > 720P")
    monkeypatch.setattr(rules.RuleHelper, "get_rule_groups", staticmethod(lambda: [group]))
    module = FilterModule()
    module.rule_set = {**rules.BUILTIN_RULE_SET, "Bad": {"include": "("}, "Cn": {"include": "简中"}}
    chain = object.__new__(SearchChain)
    chain._module_dispatcher = ModuleInvocationDispatcher(
        module_catalog=SimpleNamespace(get_running_modules=lambda _method: [module]),
        plugin_catalog=SimpleNamespace(get_plugin_modules=lambda: {}),
        system_error_handler=Mock(), plugin_error_handler=Mock(), rate_limit_handler=Mock(),
    )
    recognize = Mock(return_value=MediaInfo(
        type=MediaType.MOVIE, title="The Film", year="2026", media_source="themoviedb", media_id="300146",
    ))
    monkeypatch.setattr(system, "MediaChain", lambda: SimpleNamespace(recognize_by_meta=recognize))
    monkeypatch.setattr(system, "SearchChain", lambda: chain)
    app = FastAPI()
    app.include_router(system.router, prefix="/api/v1/system")
    app.dependency_overrides[auth_dependencies.get_current_active_user] = lambda: SimpleNamespace(
        is_active=True, is_superuser=False, permissions={"search": True},
    )
    with TestClient(app) as client:
        client.params = {"title": "The.Film.2026.1080p.WEB-DL", "subtitle": "简中", "rulegroup_name": group.name}
        yield client, group, recognize


def test_rule_test_returns_first_match_and_only_executed_rules(rule_test_api) -> None:
    """
    命中第二档时，仅返回第一档实际执行的条件，保留否定项并跳过后续档位。
    """
    client, _, recognize = rule_test_api
    response = client.get("/api/v1/system/ruletest", params={"trace": True})
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    data = payload["data"]
    assert data["matched"] and data["priority"] == 2
    assert data["torrent_info"]["pri_order"] == 99
    assert data["levels"] == [
        {"priority": 1, "expression": "4K & HDR", "status": "failed",
         "reason": "4K 未命中包含条件", "rule_ids": ["4K"]},
        {"priority": 2, "expression": "1080P & !HDR", "status": "matched",
         "reason": "1080P 命中，HDR 未命中包含条件", "rule_ids": ["1080P", "HDR"]},
        {"priority": 3, "expression": "720P", "status": "skipped", "reason": "P2 已命中", "rule_ids": []},
    ]
    recognize.assert_called_once()

    # 请求语言只影响解释文本，条件 ID 和档位表达式仍按用户原文展示。
    locale_token = LocaleHelper.set_current_locale("en-US")
    try:
        levels = client.get("/api/v1/system/ruletest", params={"trace": True}).json()["data"]["levels"]
        assert levels[1]["reason"] == "1080P matched, HDR did not match any inclusion pattern"
        assert levels[2]["reason"] == "P2 already matched"
    finally:
        LocaleHelper.reset_current_locale(locale_token)


def test_rule_test_preserves_short_circuit_and_original_response(rule_test_api) -> None:
    """
    未执行的损坏正则和低档语法不影响命中，关闭逐档解释时保留原有返回结果。
    """
    client, group, _ = rule_test_api
    group.rule_string = "(Cn | Bad) & Cn > ("
    traced = client.get("/api/v1/system/ruletest", params={"trace": True}).json()["data"]
    assert traced["levels"][0]["rule_ids"] == ["Cn"]
    assert traced["levels"][1]["status"] == "skipped"
    original = client.get("/api/v1/system/ruletest").json()
    assert original["success"] is True
    assert original["data"]["priority"] == traced["priority"] == 1
    assert "levels" not in original["data"]


def test_rule_test_distinguishes_no_match_from_execution_failure(rule_test_api) -> None:
    """
    全部未命中提供失败明细，旧模式保持业务失败，识别或求值异常仍为失败结果。
    """
    client, group, recognize = rule_test_api
    group.rule_string = "Missing > !1080P"
    payload = client.get("/api/v1/system/ruletest", params={"trace": True}).json()
    assert payload["success"] is True
    assert not payload["data"]["matched"] and payload["data"]["priority"] is None
    assert [level["status"] for level in payload["data"]["levels"]] == ["failed", "failed"]
    assert payload["data"]["levels"][0]["reason"] == "Missing 规则不存在"
    assert not client.get("/api/v1/system/ruletest").json()["success"]
    group.rule_string = "Bad"
    assert not client.get("/api/v1/system/ruletest", params={"trace": True}).json()["success"]
    recognize.return_value = None
    assert not client.get("/api/v1/system/ruletest", params={"trace": True}).json()["success"]


def test_rule_test_skips_inapplicable_group_before_parsing(rule_test_api) -> None:
    """
    媒体范围不符时跳过全组，即使内容无效也不解析，更不能将透传资源算作命中。
    """
    client, group, _ = rule_test_api
    group.media_type = "电视剧"
    group.rule_string = "Bad > ("
    payload = client.get("/api/v1/system/ruletest", params={"trace": True}).json()
    assert payload["success"] is True
    data = payload["data"]
    assert not data["matched"] and data["priority"] is None
    assert [level["status"] for level in data["levels"]] == ["skipped", "skipped"]
    assert all(level["reason"] == "媒体类型或分类不适用" and not level["rule_ids"] for level in data["levels"])


def test_rule_test_explains_resource_conditions_and_tmdb_early_match() -> None:
    """
    测试资源的实际字段决定判定原因，媒体条件命中即通过，不再调用该规则的正则。
    """
    module = FilterModule()
    module.rule_set = {
        "Codec": {"exclude": "AVC"},
        "Size": {"size_range": ">500"},
        "Seeds": {"seeders": "2"},
        "Free": {"downloadvolumefactor": 0},
        "Age": {"publish_time": "60"},
        "Range": {"publish_time": "60-90"},
        "Year": {"tmdb": {"year": "2026"}, "include": "("},
    }
    levels = module.trace_filter_rule(
        FilterRuleGroup(name="资源", rule_string=" > ".join(module.rule_set)),
        TorrentInfo(title="Film.2026.AVC", description=""),
        MediaInfo(type=MediaType.MOVIE, year="2026"),
    )
    assert [level.status for level in levels] == ["failed"] * 6 + ["matched"]
    assert [level.reason for level in levels] == [
        "Codec 命中排除条件", "Size 单集大小不在允许范围内", "Seeds 做种人数不足", "Free 下载计费倍率不符",
        "Age 发布时长不足", "Range 发布时长不在允许范围内", "Year 命中 TMDB 条件",
    ]


@pytest.mark.parametrize("accelerated", [False, True])
def test_runtime_reports_full_legacy_id_and_rule_group(monkeypatch, accelerated) -> None:
    """
    Python 解析及 Rust 失败后的回退都应定位完整旧 ID，而不是只报告 Candidate。
    """
    group = FilterRuleGroup(name="国产剧", rule_string="1080P &  Pre Candidate")
    module = FilterModule()
    module.rulehelper = SimpleNamespace(get_rule_group_by_media=lambda **_kwargs: [group])
    module.rule_set = {**rules.BUILTIN_RULE_SET, " Pre Candidate": {"include": "QHstudIo"}}
    monkeypatch.setattr("app.modules.filter.rust_accel.is_enabled", lambda: accelerated)
    with pytest.raises(Exception) as caught:
        module.filter_torrents(
            rule_groups=["国产剧"],
            torrent_list=[TorrentInfo(title="Show S01E01 1080p QHstudIo", description="")],
        )
    message = str(caught.value)
    assert "国产剧" in message
    assert "' Pre Candidate'" in message
    assert "无效的规则 ID" in message
    assert "found 'Candidate'" not in message


@pytest.mark.parametrize(
    ("expression", "ids", "code", "invalid_ids"),
    [
        ("1080P &  Pre Candidate", [" Pre Candidate"], "rule_id_invalid", [" Pre Candidate"]),
        ("!M-Team & 1080P", ["M-Team"], "rule_id_invalid", ["M-Team"]),
        ("!Missing & 1080P", [], "rule_id_missing", ["Missing"]),
        ("1080P >", [], "rule_syntax_invalid", []),
        ("(1080P", [], "rule_syntax_invalid", []),
        ("1080P & 123", ["123"], "rule_id_invalid", ["123"]),
    ],
)
def test_rule_expression_diagnosis_keeps_complete_operands(expression, ids, code, invalid_ids) -> None:
    """
    配置诊断保留完整 ID，区分无效 ID、悬空引用和真正的表达式语法错误。
    """
    issue = rules.describe_rule_string_error(expression, [*rules.BUILTIN_RULE_SET, *ids])
    assert issue is not None
    assert issue.code == code
    assert list(issue.rule_ids) == invalid_ids


def test_valid_rule_expression_has_no_configuration_warning() -> None:
    """
    括号、否定、多层优先级和数字开头的合法 ID 都不产生配置告警。
    """
    assert rules.describe_rule_string_error("(1080P | 4K) & !BLU > 60FPS", rules.BUILTIN_RULE_SET) is None


def test_diagnostics_only_checks_selected_applicable_rule_groups(monkeypatch) -> None:
    """
    无效电影规则不污染电视剧搜索，未选择的组也不进入当前页诊断。
    """
    helper = rules.RuleHelper()
    groups = [
        FilterRuleGroup(name="国产剧", media_type="电视剧", rule_string="1080P &  Pre Candidate"),
        FilterRuleGroup(name="电影", media_type="电影", rule_string="!Missing"),
        FilterRuleGroup(name="未选择", rule_string="!OtherMissing"),
    ]
    monkeypatch.setattr(helper, "get_rule_groups", lambda: groups)
    monkeypatch.setattr(helper, "get_custom_rules", lambda: [CustomRule(id=" Pre Candidate", name="候补组")])
    warnings = helper.diagnose_rule_groups(
        media=MediaInfo(type=MediaType.TV), group_names=["国产剧", "电影", "已删除", "国产剧"],
    )
    assert [warning.model_dump() for warning in warnings] == [{
        "code": "rule_id_invalid", "rule_group": "国产剧", "rule_ids": [" Pre Candidate"],
    }]
    assert helper.diagnose_rule_groups(media=None, group_names=[]) == []


def test_terminal_page_diagnostics_contains_rule_configuration_warning(monkeypatch) -> None:
    """
    页完成事件携带可供前端显示的完整规则定位，不复制 pyparsing 的原始报错。
    """
    monkeypatch.setattr(rules.RuleHelper, "get_rule_groups", staticmethod(lambda: [
        FilterRuleGroup(name="国产剧", media_type="电视剧", rule_string="1080P &  Pre Candidate"),
    ]))
    monkeypatch.setattr(rules.RuleHelper, "get_custom_rules", staticmethod(lambda: [
        CustomRule(id=" Pre Candidate", name="候补组"),
    ]))
    page = object.__new__(_ManualPage)
    page.plan = SimpleNamespace(rule_groups=["国产剧"])
    page.raw_title = False
    page.media = MediaInfo(type=MediaType.TV)
    page.search_id = "legacy-rule-search"
    page.torrents = [TorrentInfo(title="Show S01E01 1080p")]
    page.counts = Counter()
    page.observations = []
    diagnostics = page.diagnostics([]).model_dump(mode="json")
    assert diagnostics["warnings"] == [{
        "code": "rule_id_invalid", "rule_group": "国产剧", "rule_ids": [" Pre Candidate"],
    }]
    assert diagnostics["stage_counts"] == {"candidates": 1, "retained": 0}
    assert diagnostics["rejection_reasons"] == []
    assert "Expected end of text" not in str(diagnostics)
