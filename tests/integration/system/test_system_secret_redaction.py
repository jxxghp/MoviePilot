"""
系统环境快照与单项设置查询的敏感字段脱敏回归测试。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.api.endpoints import settings as settings_endpoint
from app.api.endpoints import system as system_endpoint


def _runtime_with_snapshot(snapshot: dict) -> SimpleNamespace:
    """
    构造仅承载系统环境快照的最小宿主运行时。
    """
    runtime = MagicMock()
    runtime.system.runtime_features.return_value = {}
    return runtime


def test_env_snapshot_redacts_secret_fields_and_keeps_others(monkeypatch) -> None:
    """
    `/system/env` 只对敏感字段脱敏，版本号与开关等非敏感字段原样保留。
    """
    snapshot = {
        "API_TOKEN": "super-secret-token",
        "LLM_API_KEY": "sk-live-12345",
        "DB_POSTGRESQL_PASSWORD": "db-pass",
        "COOKIECLOUD_KEY": "cookie-key",
        "API_WORKERS": 4,
        "PROXY": "http://localhost:7890",
        "DOWNLOAD_SUBTITLE": True,
    }
    settings = MagicMock()
    settings.snapshot.return_value = dict(snapshot)
    monkeypatch.setattr(system_endpoint, "get_runtime_settings", lambda: settings)

    response = asyncio.run(
        system_endpoint.get_env_setting(
            _=MagicMock(),
            runtime=_runtime_with_snapshot(snapshot),
        )
    )

    data = response.data
    assert data["API_TOKEN"] == "***"
    assert data["LLM_API_KEY"] == "***"
    assert data["DB_POSTGRESQL_PASSWORD"] == "***"
    assert data["COOKIECLOUD_KEY"] == "***"
    assert data["API_WORKERS"] == 4
    assert data["PROXY"] == "http://localhost:7890"
    assert data["DOWNLOAD_SUBTITLE"] is True


def test_env_snapshot_redacts_secret_nested_fields(monkeypatch) -> None:
    """
    非敏感字段中的嵌套敏感成员同样递归脱敏，避免凭据随复杂配置泄露。
    """
    snapshot = {
        "SOME_CONFIG": {
            "api_key": "nested-secret",
            "name": "keep-me",
        },
    }
    settings = MagicMock()
    settings.snapshot.return_value = dict(snapshot)
    monkeypatch.setattr(system_endpoint, "get_runtime_settings", lambda: settings)

    response = asyncio.run(
        system_endpoint.get_env_setting(
            _=MagicMock(),
            runtime=_runtime_with_snapshot(snapshot),
        )
    )

    assert response.data["SOME_CONFIG"]["api_key"] == "***"
    assert response.data["SOME_CONFIG"]["name"] == "keep-me"


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("API_TOKEN", "super-secret-token", "***"),
        ("LLM_API_KEY", "sk-live-12345", "***"),
        ("DB_POSTGRESQL_PASSWORD", "db-pass", "***"),
    ],
)
def test_get_setting_redacts_secret_scalar_values(monkeypatch, key, value, expected) -> None:
    """
    `/system/setting/{key}` 对敏感标量设置返回脱敏值，禁止泄露明文凭据。
    """
    settings = MagicMock()
    settings.contains.return_value = True
    settings.get.return_value = value
    monkeypatch.setattr(settings_endpoint, "get_runtime_settings", lambda: settings)

    response = asyncio.run(
        settings_endpoint.get_setting(key=key, _=MagicMock())
    )

    assert response.data["value"] == expected


def test_get_setting_keeps_non_secret_value(monkeypatch) -> None:
    """
    `/system/setting/{key}` 对非敏感设置仍返回原值。
    """
    settings = MagicMock()
    settings.contains.return_value = True
    settings.get.return_value = "gpt-4o"
    monkeypatch.setattr(settings_endpoint, "get_runtime_settings", lambda: settings)

    response = asyncio.run(
        settings_endpoint.get_setting(key="LLM_MODEL", _=MagicMock())
    )

    assert response.data["value"] == "gpt-4o"


def test_get_setting_redacts_secret_complex_value(monkeypatch) -> None:
    """
    `/system/setting/{key}` 对敏感复杂设置整体脱敏，非敏感键保留结构字段。
    """
    settings = MagicMock()
    settings.contains.return_value = False
    config = MagicMock()
    config.get.return_value = {"token": "secret", "host": "example.com"}
    monkeypatch.setattr(settings_endpoint, "get_runtime_settings", lambda: settings)
    monkeypatch.setattr(settings_endpoint, "get_configured_system_config", lambda: config)

    response = asyncio.run(
        settings_endpoint.get_setting(key="API_TOKEN", _=MagicMock())
    )

    assert response.data["value"]["token"] == "***"
