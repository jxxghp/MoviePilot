"""
验证动态插件认证、路由卸载与文件夹JSON持久化边界。
"""

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Optional
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app.adapters.web.plugin.routes import FastAPIDynamicRouteRegistry
from app.api.endpoints import pluginfolder
from app.application.plugin.folders import PluginFolderService
from app.runtime.extensions.plugin.manager import PluginManager
from app.runtime.extensions.plugin.projection import PluginProjection
from app.runtime.log import current_plugin_instance_id
from app.schemas.plugin import PluginFoldersData


@pytest.mark.parametrize("plugin_id", [None, "Demo"])
def test_legacy_plugin_apis_can_be_forwarded_to_fastapi(plugin_id: Optional[str]) -> None:
    """
    旧插件直接展开管理器返回的路由参数时可注册并调用，重复读取不污染原声明。

    :param plugin_id: 分别覆盖聚合全部插件和指定单个插件的公开入口
    """
    def endpoint() -> dict[str, Optional[str]]:
        """
        返回宿主绑定的插件实例标识，确认端点包装仍然生效。
        """
        return {"instance": current_plugin_instance_id()}

    api = {"path": "/status", "endpoint": endpoint, "methods": ["GET"]}
    plugin = SimpleNamespace(get_api=lambda: [api])
    manager = object.__new__(PluginManager)
    manager._plugin_runtime = SimpleNamespace(projection=PluginProjection({"Demo": plugin}))

    for _ in range(2):
        app = FastAPI()
        router = APIRouter()
        for projected_api in manager.get_plugin_apis(plugin_id):
            router.add_api_route(**projected_api)
        app.include_router(router)
        with TestClient(app) as client:
            response = client.get("/Demo/status")
        assert response.status_code == 200
        assert response.json() == {"instance": "Demo"}

    assert api == {"path": "/status", "endpoint": endpoint, "methods": ["GET"]}
    assert current_plugin_instance_id() is None


@pytest.mark.parametrize(
    ("authentication", "expected_status"),
    [
        ({}, (403, 403, 200)),
        ({"auth": "apikey"}, (403, 403, 200)),
        ({"auth": None}, (403, 403, 200)),
        ({"auth": ""}, (403, 403, 200)),
        ({"auth": "bear"}, (401, 200, 401)),
        ({"allow_anonymous": False}, (403, 403, 200)),
        ({"allow_anonymous": True}, (200, 200, 200)),
        ({"auth": "bear", "allow_anonymous": True}, (200, 200, 200)),
    ],
)
def test_projected_plugin_routes_preserve_host_authentication(
    authentication: dict[str, object], expected_status: tuple[int, int, int],
) -> None:
    """
    真实管理器投影经宿主重复注册后，默认密钥、显式 Bearer 和匿名声明仍按原规则认证。

    :param authentication: 插件显式声明的认证扩展字段；空映射使用宿主默认值
    :param expected_status: 无凭据、仅 Bearer、仅 API 密钥三种请求的预期状态码
    """
    def bearer(authorization: str = Header("")) -> None:
        """
        只接受测试构造的 Bearer 令牌。
        """
        if authorization != "Bearer synthetic":
            raise HTTPException(401)

    def apikey(x_api_key: str = Header("")) -> None:
        """
        只接受测试构造的 API 密钥。
        """
        if x_api_key != "synthetic-key":
            raise HTTPException(403)

    def endpoint() -> dict[str, bool]:
        """
        提供成功响应，验证通过认证后可执行插件端点。
        """
        return {"ok": True}

    api = {"path": "/status", "endpoint": endpoint, "methods": ["GET"], **authentication}
    plugin = SimpleNamespace(get_api=lambda: [api])
    manager = object.__new__(PluginManager)
    manager._plugin_runtime = SimpleNamespace(projection=PluginProjection({"Demo": plugin}))
    app = FastAPI()
    log = Mock()
    registry = FastAPIDynamicRouteRegistry(
        app=app, plugin_ids=lambda: ["Demo"], plugin_apis=manager.get_plugin_apis,
        verify_token=bearer, verify_apikey=apikey, prefix="/plugin", log=log,
    )

    registry.update("Demo", "add")
    registry.update("Demo", "add")

    with TestClient(app) as client:
        for headers, status in zip(
            ({}, {"Authorization": "Bearer synthetic"}, {"X-API-KEY": "synthetic-key"}),
            expected_status,
        ):
            response = client.get("/plugin/Demo/status", headers=headers)
            assert response.status_code == status
            if status == 200:
                assert response.json() == {"ok": True}

    log.error.assert_not_called()
    projected_api = manager.get_plugin_apis("Demo")[0]
    assert set(projected_api) == {"path", "endpoint", "methods"} | set(authentication)
    assert {key: projected_api[key] for key in authentication} == authentication
    assert api == {"path": "/status", "endpoint": endpoint, "methods": ["GET"], **authentication}
    assert sum(getattr(route, "path", None) == "/plugin/Demo/status" for route in app.routes) == 1


def test_existing_bearer_dependency_does_not_also_require_apikey():
    """
    插件已声明同一bearer依赖时，认证去重不能意外增加API密钥要求。
    """
    app = FastAPI()

    def bearer(authorization: str = Header("")):
        """
        只接受本测试的合成Bearer凭据。
        """
        if authorization != "Bearer synthetic":
            raise HTTPException(401)

    def apikey(x_api_key: str = Header("")):
        """
        API密钥入口保持独立，缺失时拒绝。
        """
        if x_api_key != "synthetic-key":
            raise HTTPException(403)

    def endpoint():
        """
        返回可观察的插件业务响应。
        """
        return {"ok": True}

    api = {"path": "/Demo", "endpoint": endpoint, "methods": ["GET"],
           "auth": "bear", "dependencies": [Depends(bearer)]}
    registry = FastAPIDynamicRouteRegistry(
        app=app, plugin_ids=lambda: ["Demo"], plugin_apis=lambda _: [api],
        verify_token=bearer, verify_apikey=apikey, prefix="/plugin", log=Mock(),
    )
    registry.update("Demo", "add")
    with TestClient(app) as client:
        assert client.get("/plugin/Demo", headers={"Authorization": "Bearer synthetic"}).status_code == 200
        assert client.get("/plugin/Demo").status_code == 401
    assert len(api["dependencies"]) == 1


def test_unloading_root_and_children_preserves_other_plugin_prefix():
    """
    卸载同时删除插件根与子路由，不误删共享文本前缀的其他插件。
    """
    app = FastAPI()

    def endpoint():
        """
        提供内存路由的成功响应。
        """
        return {"ok": True}

    registry = FastAPIDynamicRouteRegistry(
        app=app, plugin_ids=lambda: ["Demo"],
        plugin_apis=lambda _: [
            {"path": path, "endpoint": endpoint, "methods": ["GET"], "allow_anonymous": True}
            for path in ("/Demo", "/Demo/child", "/DemoOther")
        ],
        verify_token=lambda: None, verify_apikey=lambda: None,
        prefix="/plugin", log=Mock(),
    )
    registry.update("Demo", "add")
    registry.update("Demo", "remove")
    with TestClient(app) as client:
        assert client.get("/plugin/Demo").status_code == 404
        assert client.get("/plugin/Demo/child").status_code == 404
        assert client.get("/plugin/DemoOther").status_code == 200


@pytest.mark.asyncio
async def test_folder_endpoint_persists_objects_and_legacy_lists_as_json(tmp_path, monkeypatch):
    """
    实际JSON列必须接收可序列化对象，保存后保留showIcon别名与旧列表格式。
    """
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'folders.db'}")
    table = sa.Table("folder_config", sa.MetaData(), sa.Column("value", sa.JSON))
    table.metadata.create_all(engine)

    async def write(folders):
        """
        在真实临时SQLite事务中触发JSON序列化和持久化。
        """
        with engine.begin() as connection:
            connection.execute(table.insert().values(value=folders))

    service = PluginFolderService(
        read=dict, write=write, write_sync=lambda _: None,
        mutation=lambda *_: nullcontext(),
    )
    monkeypatch.setattr(pluginfolder, "get_plugin_folder_service", lambda: service)
    payload = PluginFoldersData.model_validate({
        "object": {"plugins": ["Demo"], "showIcon": True, "color": "red"},
        "legacy": ["Other"],
    })
    try:
        result = await pluginfolder.save_plugin_folders(payload, None)
        assert result.success
        with engine.connect() as connection:
            saved = connection.execute(sa.select(table.c.value)).scalar_one()
        assert saved["object"]["showIcon"] is True
        assert "show_icon" not in saved["object"]
        assert saved["object"]["plugins"] == ["Demo"]
        assert saved["legacy"] == ["Other"]
    finally:
        engine.dispose()
