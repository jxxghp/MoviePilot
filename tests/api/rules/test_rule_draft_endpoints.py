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
    events = AsyncMock()
    runtime = SimpleNamespace(
        agent=SimpleNamespace(
            subscriptions=None,
            async_rule_group_mutation_scope=partial(async_rule_group_mutation_scope, config.publish_many),
        ),
        system=SimpleNamespace(publish_config_changed=events),
    )
    app = FastAPI()
    app.include_router(rule.router, prefix="/api/v1/rule")
    app.add_exception_handler(HTTPException, localized_http_exception_handler)
    app.dependency_overrides[get_current_active_superuser_async] = lambda: SimpleNamespace(is_superuser=True)
    app.dependency_overrides[get_host_runtime] = lambda: runtime
    with TestClient(app) as client:
        yield client, events


def test_read_draft_returns_versioned_rule_collections(draft_api) -> None:
    """
    联合读取两类配置的版本、顺序和互斥组，不发布配置变更。

    :param draft_api: 草稿接口客户端和事件记录器
    """
    client, events = draft_api
    response = client.get(_DRAFT)
    assert response.status_code == 200
    snapshot = response.json()["data"]
    assert snapshot["revision"]
    assert [item["id"] for item in snapshot["custom_rules"]] == ["A", "B"]
    assert [item["name"] for item in snapshot["rule_groups"]] == ["甲", "乙"]
    assert all(item["conflict_groups"] == ["edition"] for item in snapshot["custom_rules"])
    events.assert_not_awaited()
