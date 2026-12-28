"""
验证旧规则 ID 的完整定位、规则配置诊断与过滤器的延迟解析合同。
"""

from collections import Counter
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Optional
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.system import rust as rust_accel
from app.api.dependencies import auth as auth_dependencies
from app.api.endpoints import system
from app.application import rules
from app.chain.search.facade import SearchChain
from app.chain.search.manual import _ManualPage
from app.domain.context import MediaInfo, TorrentInfo
from app.domain.filtering import FilterLevel
from app.modules.filter import FilterModule
from app.runtime.extensions.module.dispatcher import ModuleInvocationDispatcher
from app.runtime.localization import LocaleHelper
from app.schemas.rule import CustomRule, FilterRuleGroup
from app.schemas.types import MediaType


@pytest.fixture(params=[False, True], ids=["python", "rust"])
def supports_filter_levels(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    """
    分别执行 Python 与当前环境的原生过滤器，并根据扩展声明检查逐档输出。

    :return: 当前引擎是否能提供逐档原因
    """
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: request.param)
    return not request.param or bool(getattr(rust_accel._moviepilot_rust, "SUPPORTS_FILTER_LEVELS", False))


@pytest.fixture
def rule_test_providers(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """
    隔离过滤器与插件目录，记录已保存规则组的读取和模块调度。
    """
    module = FilterModule()
    module.rule_set = {**rules.BUILTIN_RULE_SET, "Bad": {"include": "("}, "Cn": {"include": "简中"}}
    read_groups = Mock(return_value=[])
    monkeypatch.setattr(rules.RuleHelper, "get_rule_groups", staticmethod(read_groups))
    return SimpleNamespace(
        module=module, get_running_modules=Mock(return_value=[module]), plugins={}, read_groups=read_groups,
    )


@pytest.fixture
def rule_test_chain(rule_test_providers: SimpleNamespace) -> SearchChain:
    """
    复用真实模块调度顺序，让规则测试和嵌套插件通过同一个筛选入口。
    """
    chain = object.__new__(SearchChain)
    chain._module_dispatcher = ModuleInvocationDispatcher(
        module_catalog=rule_test_providers,
        plugin_catalog=SimpleNamespace(get_plugin_modules=lambda: rule_test_providers.plugins),
        system_error_handler=Mock(), plugin_error_handler=Mock(), rate_limit_handler=Mock(),
    )
    return chain


@pytest.fixture
def rule_test_api(
    monkeypatch: pytest.MonkeyPatch, rule_test_chain: SearchChain, rule_test_providers: SimpleNamespace,
) -> Iterator[tuple[TestClient, FilterRuleGroup, Mock]]:
    """
    使用真实路由、调度器和过滤器，仅替换媒体来源与已保存规则的配置读取。

    :yields: 隔离客户端、可调整的规则组和媒体识别替身
    """
    group = FilterRuleGroup(name="电影", media_type="电影", rule_string="4K & HDR > 1080P & !HDR > 720P")
    rule_test_providers.read_groups.return_value = [group]
    recognize = Mock(return_value=MediaInfo(
        type=MediaType.MOVIE, title="The Film", year="2026", media_source="themoviedb", media_id="300146",
    ))
    monkeypatch.setattr(system, "MediaChain", lambda: SimpleNamespace(recognize_by_meta=recognize))
    monkeypatch.setattr(system, "SearchChain", lambda: rule_test_chain)
    app = FastAPI()
    app.include_router(system.router, prefix="/api/v1/system")
    app.dependency_overrides[auth_dependencies.get_current_active_user] = lambda: SimpleNamespace(
        is_active=True, is_superuser=False, permissions={"search": True},
    )
    with TestClient(app) as client:
        client.params = {"title": "The.Film.2026.1080p.WEB-DL", "subtitle": "简中", "rulegroup_name": group.name}
        yield client, group, recognize


def test_rule_test_returns_first_match_and_only_executed_rules(rule_test_api, supports_filter_levels: bool) -> None:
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
    recognize.assert_called_once()
    if not supports_filter_levels:
        assert data["levels"] == []
        return
    assert data["levels"] == [
        {"priority": 1, "expression": "4K & HDR", "status": "failed",
         "reason": "4K 未命中包含条件", "rule_ids": ["4K"]},
        {"priority": 2, "expression": "1080P & !HDR", "status": "matched",
         "reason": "1080P 命中，HDR 未命中包含条件", "rule_ids": ["1080P", "HDR"]},
        {"priority": 3, "expression": "720P", "status": "skipped", "reason": "P2 已命中", "rule_ids": []},
    ]
    # 请求语言只影响解释文本，条件 ID 和档位表达式仍按用户原文展示。
    locale_token = LocaleHelper.set_current_locale("en-US")
    try:
        levels = client.get("/api/v1/system/ruletest", params={"trace": True}).json()["data"]["levels"]
        assert levels[1]["reason"] == "1080P matched, HDR did not match any inclusion pattern"
        assert levels[2]["reason"] == "P2 already matched"
    finally:
        LocaleHelper.reset_current_locale(locale_token)


@pytest.mark.parametrize("trace", [False, True], ids=["legacy", "trace"])
def test_rule_test_preserves_short_circuit_and_original_response(
    rule_test_api: tuple[TestClient, FilterRuleGroup, Mock],
    rule_test_providers: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    trace: bool,
) -> None:
    """
    两种请求均只读一次配置，通过普通筛选的组选择和求值路径，跳过损坏正则和低档语法。
    """
    client, group, _ = rule_test_api
    group.rule_string = "(Cn | Bad) & Cn > ("
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: False)
    module = rule_test_providers.module
    select = Mock(wraps=module.rulehelper.get_rule_group_by_media)
    monkeypatch.setattr(module.rulehelper, "get_rule_group_by_media", select)
    evaluate = Mock(wraps=module._FilterModule__filter_torrents_with_python)
    monkeypatch.setattr(module, "_FilterModule__filter_torrents_with_python", evaluate)
    payload = client.get("/api/v1/system/ruletest", params={"trace": True} if trace else {}).json()
    rule_test_providers.read_groups.assert_called_once()
    rule_test_providers.get_running_modules.assert_called_once_with("filter_torrents")
    select.assert_called_once()
    evaluate.assert_called_once()
    assert (evaluate.call_args.kwargs.get("levels") is not None) is trace
    data = payload["data"]
    assert payload["success"] and data["priority"] == 1
    assert data["rulegroup"]["rule_string"] == group.rule_string
    if trace:
        assert data["levels"][0]["rule_ids"] == ["Cn"]
        assert data["levels"][1]["status"] == "skipped"
    else:
        assert "levels" not in data


@pytest.mark.parametrize(
    ("supported", "interrupted"), [(False, False), (True, False), (True, True)], ids=["legacy", "levels", "fallback"],
)
def test_rule_test_falls_back_only_when_native_evaluation_fails(
    rule_test_api: tuple[TestClient, FilterRuleGroup, Mock],
    rule_test_providers: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    supported: bool,
    interrupted: bool,
) -> None:
    """
    原生引擎拒绝后保留空结果；执行异常才回退，且丢弃原生引擎的部分记录。
    """
    client, group, _ = rule_test_api
    group.rule_string = "1080P"

    def reject(*_args, levels: Optional[list[FilterLevel]] = None) -> list[tuple[int, int]]:
        """
        模拟与 Python 重新匹配会得出相反结论的原生结果。
        """
        if levels is not None:
            levels.append((0, 0, 1, False, [("1080P", "未命中包含条件")]))
        if interrupted:
            raise ValueError("原生过滤中断")
        return []

    native = Mock(side_effect=reject)
    extension = SimpleNamespace(SUPPORTS_FILTER_LEVELS=supported, filter_torrents_fast=native)
    monkeypatch.setattr(rust_accel, "_moviepilot_rust", extension)
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: True)
    module = rule_test_providers.module
    fallback = Mock(wraps=module._FilterModule__filter_torrents_with_python)
    monkeypatch.setattr(module, "_FilterModule__filter_torrents_with_python", fallback)
    payload = client.get("/api/v1/system/ruletest", params={"trace": True}).json()
    native.assert_called_once()
    assert len(native.call_args.args) == 5
    assert set(native.call_args.kwargs) == ({"levels"} if supported else set())
    if interrupted:
        fallback.assert_called_once()
        assert payload["success"] and payload["data"]["priority"] == 1
        assert [level["reason"] for level in payload["data"]["levels"]] == ["1080P 命中"]
        return
    fallback.assert_not_called()
    assert payload["success"] and not payload["data"]["matched"]
    assert payload["data"]["priority"] is None
    reasons = [level["reason"] for level in payload["data"]["levels"]]
    assert reasons == (["1080P 未命中包含条件"] if supported else [])
    assert not client.get("/api/v1/system/ruletest").json()["success"]
    assert native.call_count == 2 and not native.call_args.kwargs
    fallback.assert_not_called()


@pytest.mark.parametrize(("params", "default_priority"), [({"trace": True}, None), ({}, 101)], ids=["trace", "legacy"])
@pytest.mark.parametrize(
    ("reuse_input", "ranked"),
    [(False, True), (True, True), (False, False)],
    ids=["independent", "original", "unranked"],
)
def test_rule_test_respects_legacy_plugin_match(
    rule_test_api: tuple[TestClient, FilterRuleGroup, Mock],
    rule_test_providers: SimpleNamespace,
    params: dict[str, bool],
    default_priority: Optional[int],
    reuse_input: bool,
    ranked: bool,
) -> None:
    """
    以旧签名插件的候选为准。插件未指定优先级时，逐档测试返回空档位，普通模式沿用旧换算。
    """
    client, group, recognize = rule_test_api
    group.rule_string = "4K > 720P"
    calls = []

    def legacy_filter(
        rule_groups: list[str], torrent_list: list[TorrentInfo], mediainfo: MediaInfo,
    ) -> list[TorrentInfo]:
        """
        只接收原有三个参数，模拟插件复用原资源或返回独立候选。
        """
        calls.append((rule_groups, torrent_list[0].title, mediainfo))
        candidate = torrent_list[0] if reuse_input else TorrentInfo(title="Plugin.720p")
        if ranked:
            candidate.pri_order = 99
        return [candidate]

    rule_test_providers.plugins[("legacy", "旧过滤器")] = {"filter_torrents": legacy_filter}
    payload = client.get("/api/v1/system/ruletest", params=params).json()
    assert calls == [([group.name], client.params["title"], recognize.return_value)]
    assert payload["success"] is True
    data = payload["data"]
    assert data["matched"] and data["priority"] == (2 if ranked else default_priority)
    assert data["torrent_info"]["title"] == (client.params["title"] if reuse_input else "Plugin.720p")
    assert not data.get("levels")


@pytest.mark.parametrize(("add_group", "priority"), [(True, 2), (False, 1)], ids=["group", "torrent"])
def test_rule_test_omits_levels_when_plugin_extends_filter_inputs(
    rule_test_api: tuple[TestClient, FilterRuleGroup, Mock],
    rule_test_providers: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    add_group: bool,
    priority: int,
) -> None:
    """
    插件扩充过滤入参后保留最终候选，避免把其他组的 P2 或其他资源的明细套到原组上。
    """
    client, group, _ = rule_test_api
    group.rule_string = "1080P"
    rule_test_providers.read_groups.return_value.append(FilterRuleGroup(name="补充", rule_string="4K > 1080P"))
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: False)

    def extend_inputs(
        rule_groups: list[str], torrent_list: list[TorrentInfo], mediainfo: MediaInfo,
    ) -> list[TorrentInfo]:
        """
        原地追加规则组或资源，交给宿主过滤器统一求值。
        """
        if add_group:
            rule_groups.append("补充")
        else:
            torrent_list.append(TorrentInfo(title=f"{mediainfo.title}.720p"))
        return []

    rule_test_providers.plugins[("extend", "扩充候选")] = {"filter_torrents": extend_inputs}
    payload = client.get("/api/v1/system/ruletest", params={"trace": True}).json()
    data = payload["data"]
    assert payload["success"] and data["matched"] and data["priority"] == priority
    assert data["torrent_info"]["title"] == client.params["title"]
    assert not data.get("levels")


def test_rule_test_distinguishes_no_match_from_execution_failure(
    rule_test_api, rule_test_providers: SimpleNamespace, supports_filter_levels: bool,
) -> None:
    """
    全部未命中提供失败明细，旧模式保持业务失败，识别或求值异常仍为失败结果。
    """
    client, group, recognize = rule_test_api
    group.rule_string = "Missing > !1080P"
    payload = client.get("/api/v1/system/ruletest", params={"trace": True}).json()
    assert payload["success"] is True
    assert not payload["data"]["matched"] and payload["data"]["priority"] is None
    if supports_filter_levels:
        assert [level["status"] for level in payload["data"]["levels"]] == ["failed", "failed"]
        assert payload["data"]["levels"][0]["reason"] == "Missing 规则不存在"
    else:
        assert payload["data"]["levels"] == []
    assert not client.get("/api/v1/system/ruletest").json()["success"]
    # 调度器会保留插件已返回的空列表，宿主异常仍须报告执行失败。
    empty_plugin = Mock(return_value=[])
    rule_test_providers.plugins[("empty", "空结果")] = {"filter_torrents": empty_plugin}
    group.rule_string = "Bad"
    assert not client.get("/api/v1/system/ruletest", params={"trace": True}).json()["success"]
    empty_plugin.assert_called_once()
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


def test_filter_diagnostics_explain_resource_conditions_and_tmdb_early_match(
    rule_test_providers: SimpleNamespace, supports_filter_levels: bool,
) -> None:
    """
    测试资源的实际字段决定判定原因，媒体条件命中即通过，不再调用该规则的正则。
    """
    module = rule_test_providers.module
    module.rule_set = {
        "Codec": {"exclude": "AVC"},
        "Size": {"size_range": ">500"},
        "Seeds": {"seeders": "2"},
        "Free": {"downloadvolumefactor": 0},
        "Age": {"publish_time": "60"},
        "Range": {"publish_time": "60-90"},
        "Year": {"tmdb": {"year": "2026"}, "include": "("},
    }
    group = FilterRuleGroup(name="资源", rule_string=" > ".join(module.rule_set))
    rule_test_providers.read_groups.return_value = [group]
    torrent = TorrentInfo(title="Film.2026.AVC", description="")
    with rules.capture_filter_diagnostics() as diagnostics:
        matched = module.filter_torrents(["资源"], [torrent], MediaInfo(type=MediaType.MOVIE, year="2026"))
    assert matched == [torrent] and torrent.pri_order == 94
    assert diagnostics is not None and diagnostics.completed and diagnostics.groups == [group]
    if not supports_filter_levels:
        assert diagnostics.levels == []
        return
    assert diagnostics.levels == [
        (0, 0, 1, False, [("Codec", "命中排除条件")]),
        (0, 0, 2, False, [("Size", "单集大小不在允许范围内")]),
        (0, 0, 3, False, [("Seeds", "做种人数不足")]),
        (0, 0, 4, False, [("Free", "下载计费倍率不符")]),
        (0, 0, 5, False, [("Age", "发布时长不足")]),
        (0, 0, 6, False, [("Range", "发布时长不在允许范围内")]),
        (0, 0, 7, True, [("Year", "命中 TMDB 条件")]),
    ]


def test_filter_diagnostics_preserve_resource_and_applicable_group_indexes(
    rule_test_providers: SimpleNamespace, supports_filter_levels: bool,
) -> None:
    """
    按实际执行组编号，上一组淘汰资源后仍使用原始下标；只记录短路前执行的条件和档位。
    """
    resolution = FilterRuleGroup(name="画质", rule_string="1080P")
    language = FilterRuleGroup(name="字幕", rule_string="Cn | HDR > 720P")
    series = FilterRuleGroup(name="剧集", media_type="电视剧", rule_string="Bad")
    rule_test_providers.read_groups.return_value = [series, language, resolution]
    torrents = [
        TorrentInfo(title="A.720p"), TorrentInfo(title="B.1080p", description="简中"), TorrentInfo(title="C.1080p"),
    ]
    with rules.capture_filter_diagnostics() as diagnostics:
        matched = rule_test_providers.module.filter_torrents(
            ["画质", "剧集", "字幕"], torrents, MediaInfo(type=MediaType.MOVIE),
        )
    assert matched == [torrents[1]]
    assert diagnostics is not None and diagnostics.completed and diagnostics.groups == [resolution, language]
    if not supports_filter_levels:
        assert diagnostics.levels == []
        return
    assert diagnostics.levels == [
        (0, 0, 1, False, [("1080P", "未命中包含条件")]),
        (1, 0, 1, True, [("1080P", "命中")]),
        (1, 1, 1, True, [("Cn", "命中")]),
        (2, 0, 1, True, [("1080P", "命中")]),
        (2, 1, 1, False, [("Cn", "未命中包含条件"), ("HDR", "未命中包含条件")]),
        (2, 1, 2, False, [("720P", "未命中包含条件")]),
    ]


def test_filter_diagnostics_capture_only_the_first_outer_call(
    rule_test_chain: SearchChain, rule_test_providers: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    插件内部的递归过滤与同一上下文的后续调用正常求值，外层只保留首轮完整记录。
    """
    group = FilterRuleGroup(name="画质", rule_string="1080P > 720P")
    rule_test_providers.read_groups.return_value = [group]
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: False)
    original = TorrentInfo(title="Outer.1080p")
    nested = TorrentInfo(title="Plugin.720p")

    def nested_filter(
        rule_groups: list[str], torrent_list: list[TorrentInfo], mediainfo: MediaInfo,
    ) -> list[TorrentInfo]:
        """
        插件在处理首条资源时自行检查另一条候选，不向外层追加结果。
        """
        if torrent_list[0] is original:
            rule_test_chain.filter_torrents(rule_groups, [nested], mediainfo)
        return []

    rule_test_providers.plugins[("nested", "嵌套过滤")] = {"filter_torrents": nested_filter}
    media = MediaInfo(type=MediaType.MOVIE)
    with rules.capture_filter_diagnostics() as diagnostics:
        assert rule_test_chain.filter_torrents(["画质"], [original], media) == [original]
        assert original.pri_order == 100 and nested.pri_order == 99
        assert rule_test_chain.filter_torrents(["画质"], [TorrentInfo(title="Other.480p")], media) == []
    assert diagnostics is not None and diagnostics.completed and diagnostics.groups == [group]
    assert diagnostics.levels == [(0, 0, 1, True, [("1080P", "命中")])]


def test_filter_diagnostics_restore_outer_scope_on_error(
    rule_test_providers: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    显式嵌套采集在异常退出后恢复上层接收器，正常退出后释放接收器。
    """
    group = FilterRuleGroup(name="画质", rule_string="720P > (")
    rule_test_providers.read_groups.return_value = [group]
    monkeypatch.setattr(rust_accel, "is_enabled", lambda: False)
    module = rule_test_providers.module
    assert rules.current_filter_levels() is None
    with rules.capture_filter_diagnostics() as outer:
        assert outer is not None and rules.current_filter_levels() is outer.levels
        with rules.capture_filter_diagnostics(enabled=False) as disabled:
            assert disabled is None and rules.current_filter_levels() is None
        assert rules.current_filter_levels() is outer.levels
        with pytest.raises(ValueError), rules.capture_filter_diagnostics() as inner:
            assert inner is not None and rules.current_filter_levels() is inner.levels
            assert inner.levels is not outer.levels
            module.filter_torrents(["画质"], [TorrentInfo(title="Invalid.1080p")])
        assert not inner.completed and not inner.levels
        assert rules.current_filter_levels() is outer.levels
        assert module.filter_torrents(["画质"], [TorrentInfo(title="Valid.720p")])
    assert rules.current_filter_levels() is None
    assert outer.completed and outer.levels == [(0, 0, 1, True, [("720P", "命中")])]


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
