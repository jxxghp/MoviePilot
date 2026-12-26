"""
验证站点统计接口接受带 scheme 的完整站点地址。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies.auth import get_current_active_user_async
from app.api.endpoints import site
from app.schemas.site import SiteStatistic


def test_site_statistic_accepts_full_site_url_path(monkeypatch):
    """
    完整站点地址经路径编码后仍应命中统计接口，并完整传入域名解析。
    """
    query = SimpleNamespace(
        statistic=AsyncMock(return_value=SiteStatistic(domain="site.example")),
    )
    received = []

    def fake_site_domain(url):
        """记录路由解出的原始站点地址并返回匹配域名。"""
        received.append(url)
        return "site.example"

    monkeypatch.setattr(site, "site_domain", fake_site_domain)
    app = FastAPI()
    app.include_router(site.router, prefix="/api/v1/site")
    app.dependency_overrides[site.get_site_query_service] = lambda: query
    app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(
        is_superuser=True,
        is_active=True,
        permissions=None,
    )

    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/site/statistic/{quote('https://site.example/', safe='')}",
        )

    assert response.status_code == 200
    assert received == ["https://site.example/"]
    assert response.json()["data"]["domain"] == "site.example"
    query.statistic.assert_awaited_once_with("site.example")
