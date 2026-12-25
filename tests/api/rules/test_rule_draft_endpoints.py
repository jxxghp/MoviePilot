"""
通过真实路由和应用服务验证规则联合草稿的只读契约。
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
from app.db.models.systemconfig import SystemConfig
from app.db.oper.systemconfig import SystemConfigOper
from app.factory import localized_http_exception_handler
from app.runtime.cache import CacheProxy, MemoryBackend
from app.schemas.types import SystemConfigKey
from app.startup.composition.subscription import async_rule_group_mutation_scope

_DRAFT = "/api/v1/rule/draft"


@pytest.fixture
def draft_api(db, monkeypatch):
    """
    装配包含两条自定义规则及对应规则组的隔离应用。

    :param db: 在用例结束时回收两项规则配置的临时数据库
    :param monkeypatch: 恢复应用层配置提供方及配置单例注册表的夹具
    :yields: 草稿接口客户端和事件记录器
    """
    db.add(
        SystemConfig(
            key=SystemConfigKey.CustomFilterRules.value,
            value=[{"id": key, "name": f"规则{key}", "conflict_groups": ["edition"]} for key in ("A", "B")],
        ),
        SystemConfig(
            key=SystemConfigKey.UserFilterRuleGroups.value,
            value=[{"name": "甲", "rule_string": "A"}, {"name": "乙", "rule_string": "B"}],
        ),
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
            async_rule_group_mutation_scope=partial(async_rule_group_mutation_scope, config.publish_many),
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
        yield client, events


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
    assert [item["id"] for item in snapshot["custom_rules"]] == ["A", "B"]
    assert [item["name"] for item in snapshot["rule_groups"]] == ["甲", "乙"]
    assert all(item["conflict_groups"] == ["edition"] for item in snapshot["custom_rules"])
    return {
        "revision": snapshot["revision"],
        "custom_rules": [dict(item, original_id=item["id"]) for item in snapshot["custom_rules"]],
        "rule_groups": [dict(item, original_name=item["name"]) for item in snapshot["rule_groups"]],
    }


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
def test_draft_collection_limit_applies_to_check(draft_api, collection: str) -> None:
    """
    任一集合超过一千项时，检查接口在请求校验阶段返回对应字段的错误。
    """
    client, events = draft_api
    draft = _read_payload(client)
    draft[collection] = [draft[collection][0]] * 1001
    response = client.post(f"{_DRAFT}/check", json=draft)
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
    检查条目原身份、最终字段与规则串约束，失败保留原快照。
    """
    client, events = draft_api
    draft = _read_payload(client)
    draft[collection][0].update(changes)
    response = client.post(f"{_DRAFT}/check", json=draft)
    assert response.status_code == 422
    assert response.json()["data"]["code"] == "invalid_draft"
    assert message in response.json()["message"]
    assert _read_payload(client)["revision"] == draft["revision"]
    events.assert_not_awaited()


def test_check_reports_new_conflict_without_events(db, draft_api) -> None:
    """
    手动检查返回新增冲突和优先级，配置与事件均不变化。

    :param db: 读取实际配置的临时数据库
    :param draft_api: 使用真实规则服务的草稿接口
    """
    client, events = draft_api
    draft = _read_payload(client)
    draft["custom_rules"][0]["name"] = "草稿内新名称"
    draft["rule_groups"][0]["rule_string"] = "720P > A & B"
    checked = client.post(f"{_DRAFT}/check", json=draft)
    assert checked.status_code == 200
    analysis = checked.json()["data"]
    (conflict,) = analysis["conflicts"]
    assert conflict["code"] == "rule_declared_conflict"
    assert conflict["group_name"] == "甲" and conflict["priority"] == 2
    assert conflict["rule_ids"] == ["A", "B"] and not conflict["legacy"]
    assert conflict["message"] and "edition" in conflict["evidence"]
    assert client.get(_DRAFT).json()["data"]["revision"] == draft["revision"]
    assert _stored(db, SystemConfigKey.UserFilterRuleGroups)[0]["rule_string"] == "A"
    assert _stored(db, SystemConfigKey.CustomFilterRules)[0]["name"] == "规则A"
    events.assert_not_awaited()


def test_check_rejects_stale_revision(draft_api) -> None:
    """
    检查过期草稿时返回客户端与当前快照的版本，不发布配置变更。

    :param draft_api: 草稿接口客户端和事件记录器
    """
    client, events = draft_api
    draft = _read_payload(client)
    state = dict(draft)
    draft["revision"] = "stale"
    stale = client.post(f"{_DRAFT}/check", json=draft)
    assert stale.status_code == 409
    assert stale.json()["data"]["code"] == "revision_conflict"
    assert stale.json()["data"]["expected_revision"] == draft["revision"]
    assert stale.json()["data"]["actual_revision"] == state["revision"]
    events.assert_not_awaited()
