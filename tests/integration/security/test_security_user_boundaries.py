"""
下载管理与 Web Agent 会话的用户权限回归。
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.web.security.access import verify_token
from app.api.dependencies.auth import get_current_active_user, get_current_active_user_async
from app.api.endpoints import download as download_endpoint


@pytest.mark.parametrize("method,path,payload", [
    ("GET", "/", None),
    ("GET", "/start/" + "a" * 40, None),
    ("GET", "/stop/" + "a" * 40, None),
    ("PATCH", "/" + "a" * 40, {"action": "stop"}),
    ("DELETE", "/" + "a" * 40, None),
])
def test_download_management_rejects_user_without_manage(monkeypatch, method, path, payload):
    """
    没有管理权限的登录用户不能读取或控制全局下载器任务。
    """
    principal = SimpleNamespace(id=2, name="ordinary", is_superuser=False, permissions={})
    chain = Mock()
    chain.return_value.downloading.return_value = []
    chain.return_value.set_downloading.return_value = True
    chain.return_value.remove_downloading.return_value = True
    monkeypatch.setattr(download_endpoint, "DownloadChain", chain)
    app = FastAPI()
    app.include_router(download_endpoint.router, prefix="/download")
    app.dependency_overrides[get_current_active_user] = lambda: principal
    app.dependency_overrides[get_current_active_user_async] = lambda: principal
    app.dependency_overrides[verify_token] = lambda: SimpleNamespace(
        sub=principal.id, username=principal.name, super_user=False,
    )
    with TestClient(app) as client:
        response = client.request(method, f"/download{path}", json=payload)
    assert response.status_code == 403
    chain.assert_not_called()


@pytest.mark.parametrize("principal", [
    SimpleNamespace(id=2, name="manager", is_superuser=False, permissions={"manage": True}),
    SimpleNamespace(id=1, name="admin", is_superuser=True, permissions={}),
])
def test_download_management_preserves_manage_and_superuser_access(monkeypatch, principal):
    """
    管理用户和超级管理员仍可读取并删除下载任务。
    """
    chain = Mock()
    chain.downloading.return_value = []
    chain.remove_downloading.return_value = True
    monkeypatch.setattr(download_endpoint, "DownloadChain", lambda: chain)
    app = FastAPI()
    app.include_router(download_endpoint.router, prefix="/download")
    app.dependency_overrides[get_current_active_user] = lambda: principal
    with TestClient(app) as client:
        listed = client.get("/download/")
        deleted = client.delete("/download/" + "a" * 40)
    assert listed.status_code == deleted.status_code == 200
    chain.downloading.assert_called_once_with(None)
    chain.remove_downloading.assert_called_once_with("a" * 40, name=None)
