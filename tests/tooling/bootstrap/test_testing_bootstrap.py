"""
共享测试引导工具的回归用例。
"""
from __future__ import annotations

import builtins
import os
import sys
import types
from pathlib import Path

import pytest

from app.testing import bootstrap


def test_ensure_sites_stub_replaces_loaded_dynamic_resource(monkeypatch):
    """
    隔离探针必须覆盖本机资源模块，保证 source-only CI 与开发机前提一致。
    """
    real_module = types.ModuleType("app.application.site.sites")
    real_module.SitesHelper = object
    monkeypatch.setitem(sys.modules, "app.application.site.sites", real_module)

    bootstrap.ensure_sites_stub()

    installed = sys.modules["app.application.site.sites"]
    assert installed is not real_module
    assert installed.SitesHelper is bootstrap._SitesHelperStub


def test_prepare_backend_replaces_loaded_dynamic_resource(monkeypatch):
    """
    普通测试引导必须隔离源码目录中已存在的站点原生制品。
    """
    real_module = types.ModuleType("app.application.site.sites")
    real_module.SitesHelper = object
    monkeypatch.setitem(sys.modules, "app.application.site.sites", real_module)

    bootstrap.prepare_backend()

    installed = sys.modules["app.application.site.sites"]
    assert installed is not real_module
    assert installed.SitesHelper is bootstrap._SitesHelperStub


def test_isolate_config_cleanup_uses_loaded_db_module_without_late_import(monkeypatch):
    """
    清理回调只读取已加载模块，避免解释器关停期触发二次导入。
    """
    captured = {}
    import_calls = []

    def fake_import(name, *args, **kwargs):
        """
        记录清理回调是否试图重新导入数据库模块。
        """
        if name == "app.db":
            import_calls.append(name)
        return original_import(name, *args, **kwargs)

    def fake_register(func):
        """
        截获 atexit 回调，便于直接验证清理行为。
        """
        captured["cleanup"] = func

    monkeypatch.setattr(bootstrap, "_isolated_config_dir", None)
    monkeypatch.delenv("CONFIG_DIR", raising=False)
    monkeypatch.setattr(bootstrap.tempfile, "mkdtemp", lambda prefix: "/tmp/mp-test-config-demo")
    monkeypatch.setattr(bootstrap.shutil, "rmtree", lambda *args, **kwargs: None)
    monkeypatch.setattr(bootstrap.atexit, "register", fake_register)

    original_import = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", fake_import)

    bootstrap.isolate_config_dir()
    captured["cleanup"]()

    assert import_calls == []


def test_mark_plugin_generation_prefers_pathlib_item_path():
    """
    pytest 新版 item.path 可独立驱动 v1/v2 marker 标记。
    """

    class FakeItem:
        """
        只暴露 pytest 7+ 的 path 属性，模拟新版收集对象。
        """

        def __init__(self, value: str):
            self.path = Path(value)
            self.markers = []

        def add_marker(self, marker):
            """
            记录被添加的 marker。
            """
            self.markers.append(marker)

    pytest_module = types.SimpleNamespace(mark=types.SimpleNamespace(v1="v1", v2="v2"))
    v2_item = FakeItem("/repo/tests/v2/test_demo.py")
    v1_item = FakeItem("/repo/tests/v1/test_demo.py")

    bootstrap.mark_plugin_generation([v2_item, v1_item], pytest_module)

    assert v2_item.markers == ["v2"]
    assert v1_item.markers == ["v1"]


def test_prepare_backend_wires_site_protocol_for_standalone_plugin_runners():
    """
    不依赖后端 tests/conftest.py 的独立插件测试进程在调用 prepare_backend 后可直接解析站点域名协议。
    """
    import subprocess

    project_root = Path(__file__).resolve().parents[3]
    code = (
        "from app.testing.bootstrap import prepare_backend; "
        "prepare_backend(); "
        "from app.runtime.extensions.module.manager import ModuleManager; "
        "assert ModuleManager.get_existing_instance() is None; "
        "from app.sdk.string import StringUtils; "
        "assert StringUtils.get_url_domain('https://u2.dmhy.org/torrents.php') == 'u2.dmhy.org'; "
        "assert StringUtils.get_url_domain('https://tracker.example.com/rss') == 'example.com'"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_isolate_config_dir_rejects_default_deployment_dirs(monkeypatch):
    """
    继承的 CONFIG_DIR 指向容器或源码默认部署目录时必须快速失败，无论 DB_TYPE 是 sqlite 还是未设置。
    """
    repo_config = Path(__file__).resolve().parents[3] / "config"
    for target in ("/config", str(repo_config)):
        monkeypatch.setattr(bootstrap, "_isolated_config_dir", None)
        monkeypatch.setenv("CONFIG_DIR", target)
        monkeypatch.delenv("DB_TYPE", raising=False)
        monkeypatch.delenv("CACHE_BACKEND_TYPE", raising=False)
        monkeypatch.delenv("MP_TEST_ALLOW_EXTERNAL_DB", raising=False)
        with pytest.raises(RuntimeError, match="CONFIG_DIR"):
            bootstrap.isolate_config_dir()


def test_isolate_config_dir_rejects_non_temp_dir_with_deployment_files(monkeypatch, tmp_path):
    """
    临时目录之外且包含 app.env 或 user.db 的目录视为真实部署配置目录，不得直接复用。
    """
    for marker in ("app.env", "user.db"):
        deploy_dir = tmp_path / f"deploy-{marker.replace('.', '-')}"
        deploy_dir.mkdir()
        (deploy_dir / marker).write_text("prod", encoding="utf-8")

        monkeypatch.setattr(bootstrap, "_isolated_config_dir", None)
        monkeypatch.setattr(bootstrap, "_temp_roots", lambda: (tmp_path / "other-temp",))
        monkeypatch.setenv("CONFIG_DIR", str(deploy_dir))
        monkeypatch.setenv("DB_TYPE", "sqlite")
        monkeypatch.delenv("CACHE_BACKEND_TYPE", raising=False)
        monkeypatch.delenv("MP_TEST_ALLOW_EXTERNAL_DB", raising=False)
        with pytest.raises(RuntimeError, match="CONFIG_DIR"):
            bootstrap.isolate_config_dir()


def test_isolate_config_dir_rejects_symlink_to_deployment_dir(monkeypatch, tmp_path):
    """
    位于临时目录下但软链到部署目录的 CONFIG_DIR 同样必须被拦截。
    """
    repo_config = Path(__file__).resolve().parents[3] / "config"
    link = tmp_path / "prod-link"
    try:
        link.symlink_to(repo_config, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"当前平台不允许创建目录符号链接：{exc}")

    monkeypatch.setattr(bootstrap, "_isolated_config_dir", None)
    monkeypatch.setenv("CONFIG_DIR", str(link))
    monkeypatch.delenv("DB_TYPE", raising=False)
    monkeypatch.delenv("CACHE_BACKEND_TYPE", raising=False)
    monkeypatch.delenv("MP_TEST_ALLOW_EXTERNAL_DB", raising=False)
    with pytest.raises(RuntimeError, match="CONFIG_DIR"):
        bootstrap.isolate_config_dir()


def test_isolate_config_dir_rejects_external_db_and_cache_env(monkeypatch, tmp_path):
    """
    即使 CONFIG_DIR 指向临时目录或未设置，继承的外部数据库或缓存环境变量也必须触发快速失败。
    """
    for env_key, env_value in (
        ("DB_TYPE", "postgresql"),
        ("DB_TYPE", "POSTGRESQL"),
        ("CACHE_BACKEND_TYPE", "redis"),
    ):
        monkeypatch.setattr(bootstrap, "_isolated_config_dir", None)
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.delenv("DB_TYPE", raising=False)
        monkeypatch.delenv("CACHE_BACKEND_TYPE", raising=False)
        monkeypatch.delenv("MP_TEST_ALLOW_EXTERNAL_DB", raising=False)
        monkeypatch.setenv(env_key, env_value)
        with pytest.raises(RuntimeError, match=env_key):
            bootstrap.isolate_config_dir()


def test_isolate_config_dir_allows_clean_temp_dir_and_explicit_opt_in(monkeypatch, tmp_path):
    """
    临时目录搭配默认 SQLite/cachetools 可正常复用；显式开启 MP_TEST_ALLOW_EXTERNAL_DB=1 时放行外部环境。
    """
    monkeypatch.setattr(bootstrap, "_isolated_config_dir", None)
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("DB_TYPE", "sqlite")
    monkeypatch.setenv("CACHE_BACKEND_TYPE", "cachetools")
    monkeypatch.delenv("MP_TEST_ALLOW_EXTERNAL_DB", raising=False)
    assert bootstrap.isolate_config_dir() == str(tmp_path)

    monkeypatch.setattr(bootstrap, "_isolated_config_dir", None)
    monkeypatch.setenv("CONFIG_DIR", "/config")
    monkeypatch.setenv("DB_TYPE", "postgresql")
    monkeypatch.setenv("CACHE_BACKEND_TYPE", "redis")
    monkeypatch.setenv("MP_TEST_ALLOW_EXTERNAL_DB", "1")
    assert bootstrap.isolate_config_dir() == "/config"


def test_isolate_config_dir_subprocess_fails_before_loading_runtime_config():
    """
    模拟容器脏环境：在导入 app.runtime.config 之前即阻断，避免触发真实数据库初始化。
    """
    import subprocess

    project_root = Path(__file__).resolve().parents[3]
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(project_root),
        "CONFIG_DIR": "/config",
        "DB_TYPE": "postgresql",
    }
    code = (
        "import sys; "
        "from app.testing.bootstrap import isolate_config_dir\n"
        "try:\n"
        "    isolate_config_dir()\n"
        "except RuntimeError as exc:\n"
        "    assert 'app.runtime.config' not in sys.modules\n"
        "    assert 'CONFIG_DIR' in str(exc) and 'DB_TYPE' in str(exc)\n"
        "    print('GUARDED')\n"
        "else:\n"
        "    raise SystemExit('expected RuntimeError')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "GUARDED" in result.stdout
