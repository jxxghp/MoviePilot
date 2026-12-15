"""
验证工作流运行和修改的授权边界。
"""

import asyncio
import inspect
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from pydantic import ValidationError

from app.api.deps import (
    get_current_active_manage_user,
    get_current_active_manage_user_async,
    get_current_active_user,
    get_current_active_user_async,
)
from app.api.endpoints import workflow as workflow_endpoint
from app.application.workflow import WorkflowMutationResult
from app.schemas.workflow import Workflow, WorkflowUpdate


def _declared_dependencies(func):
    """
    读取接口函数签名中直接声明的 FastAPI 依赖函数。
    """
    dependencies = []
    for parameter in inspect.signature(func).parameters.values():
        default = parameter.default
        dependency = getattr(default, "dependency", None)
        if dependency:
            dependencies.append(dependency)
    return dependencies


def _workflow_routes():
    """
    返回 Workflow API 当前注册的所有路由。
    """
    return [
        route
        for route in workflow_endpoint.router.routes
        if isinstance(route, APIRoute)
    ]


@pytest.mark.parametrize(
    "user",
    [
        SimpleNamespace(is_superuser=True, permissions={}),
        SimpleNamespace(is_superuser=False, permissions={"manage": True}),
    ],
)
def test_workflow_manage_dependency_allows_superuser_or_manage_user(user):
    """
    Workflow 管理边界允许超级管理员或拥有 manage 权限的用户。
    """
    assert get_current_active_manage_user(current_user=user) is user
    assert asyncio.run(get_current_active_manage_user_async(current_user=user)) is user


@pytest.mark.parametrize("permissions", [None, {}, {"manage": False}])
def test_workflow_manage_dependency_rejects_regular_user(permissions):
    """
    Workflow 管理边界拒绝不具备 manage 权限的普通用户。
    """
    user = SimpleNamespace(is_superuser=False, permissions=permissions)

    with pytest.raises(HTTPException) as sync_exc_info:
        get_current_active_manage_user(current_user=user)
    assert sync_exc_info.value.status_code == 403
    assert sync_exc_info.value.detail == "用户权限不足"

    with pytest.raises(HTTPException) as async_exc_info:
        asyncio.run(get_current_active_manage_user_async(current_user=user))
    assert async_exc_info.value.status_code == 403
    assert async_exc_info.value.detail == "用户权限不足"


def test_workflow_manage_dependencies_reuse_active_user_resolution():
    """
    Workflow 管理依赖复用激活用户解析，保留未激活用户拒绝策略。
    """
    assert _declared_dependencies(get_current_active_manage_user) == [
        get_current_active_user
    ]
    assert _declared_dependencies(get_current_active_manage_user_async) == [
        get_current_active_user_async
    ]


@pytest.mark.asyncio
async def test_all_workflow_routes_enforce_live_feature_permission():
    """
    逐条验证同步和异步工作流路由，兼容历史权限并拒绝显式关闭的开关。
    """
    routes = _workflow_routes()
    assert routes
    for route in routes:
        check = inspect.signature(route.endpoint).parameters["_"].default.dependency
        asynchronous = inspect.iscoroutinefunction(route.endpoint)
        active = get_current_active_user_async if asynchronous else get_current_active_user
        assert _declared_dependencies(check) == [active], route.path
        user = SimpleNamespace(is_superuser=False, permissions={"manage": True})
        result = await check(current_user=user) if asynchronous else check(current_user=user)
        assert result is user
        user.permissions["features"] = {"manage.workflow": False}
        with pytest.raises(HTTPException) as denied:
            if asynchronous:
                await check(current_user=user)
            else:
                check(current_user=user)
        assert denied.value.status_code == 403, route.path


def test_workflow_update_requires_definition_revision_and_maps_conflict():
    """
    工作流 PUT 缺少版本时返回 428，CAS 过期时返回 409。
    """
    command = SimpleNamespace(
        update=lambda _payload: WorkflowMutationResult(
            False,
            "工作流已被其他操作修改，请重新读取后再保存",
            conflict=True,
        )
    )
    without_revision = WorkflowUpdate(name="draft")
    with pytest.raises(HTTPException) as missing:
        workflow_endpoint.update_workflow(7, without_revision, command)
    assert missing.value.status_code == 428

    with_revision = WorkflowUpdate(
        name="draft",
        expected_definition_revision=3,
    )
    with pytest.raises(HTTPException) as stale:
        workflow_endpoint.update_workflow(7, with_revision, command)
    assert stale.value.status_code == 409


def test_workflow_update_openapi_marks_definition_revision_required():
    """
    工作流更新请求的 OpenAPI 合同标明版本字段必填，同时运行时缺失仍由端点返回 428。
    """
    schema = WorkflowUpdate.model_json_schema()

    assert "expected_definition_revision" in schema["required"]

    route = next(
        route for route in _workflow_routes()
        if route.path == "/{workflow_id}" and "PUT" in route.methods
    )
    assert 428 in route.responses


@pytest.mark.parametrize("revision", [True, False, "0", 1.5, -1, None])
def test_workflow_update_rejects_non_integer_definition_revision(revision):
    """
    条件写版本必须是非负 JSON 整数，不能由布尔值、字符串或浮点数隐式转换。
    """
    with pytest.raises(ValidationError):
        WorkflowUpdate(name="draft", expected_definition_revision=revision)


def test_workflow_definition_extensions_survive_response_and_partial_update():
    """
    详情响应和更新请求必须保留节点、坐标、重试、连线及执行配置中的未知定义。
    """
    action = {
        "id": "first", "type": "SendMessageAction",
        "data": {"content": "fixture"}, "inputs": ["context"],
        "position": {"x": 12, "y": 24, "future_position": {"locked": True}},
        "retry": {"max_attempts": 3, "future_retry": [1, 2]},
        "future_node": {"preserve": True},
    }
    flow = {
        "id": "edge", "source": "first", "target": "second",
        "future_edge": {"preserve": True},
    }
    config = {"max_workers": 2, "future_policy": {"preserve": True}}
    detail = Workflow.model_validate({
        "id": 7, "name": "original", "definition_revision": 4,
        "actions": [action], "flows": [flow], "execution_config": config,
    }).model_dump(exclude_unset=True)
    captured = []
    command = SimpleNamespace(
        update=lambda payload: (captured.append(payload) or WorkflowMutationResult(True))
    )
    request = WorkflowUpdate.model_validate({
        "actions": detail["actions"], "flows": detail["flows"],
        "execution_config": detail["execution_config"], "expected_definition_revision": 4,
        "state": "running", "run_count": 100,
    })

    assert workflow_endpoint.update_workflow(7, request, command).success
    assert captured == [{
        "id": 7, "actions": [action], "flows": [flow],
        "execution_config": config, "expected_definition_revision": 4,
    }]
