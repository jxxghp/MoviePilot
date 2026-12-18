"""
MoviePilot Uvicorn factory、reload 与生产服务器入口测试。
"""

import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image
from uvicorn import Config
from uvicorn.supervisors.watchfilesreload import FileFilter

from app import factory, main
from app.runtime.topology import UnsupportedProcessTopologyError
from app.startup import lifecycle

PROJECT_ROOT = Path(__file__).parents[3]


def test_create_app_does_not_start_plugin_manager_or_threads(monkeypatch):
    """
    ASGI factory 只构建应用结构，不得在创建阶段物化插件运行时。
    """
    plugin_manager = MagicMock(side_effect=AssertionError("plugin runtime started"))
    monkeypatch.setattr(factory, "get_plugin_manager", plugin_manager)
    threads_before = threading.active_count()

    created = factory.create_app()

    assert created is not factory.app
    assert threading.active_count() == threads_before
    plugin_manager.assert_not_called()


def test_production_entry_uses_custom_single_process_server(monkeypatch):
    """
    生产单 worker 保留发布协作停止标志的自定义 Server。
    """
    server = MagicMock()
    monkeypatch.setattr(main.settings, "DEV", False)
    monkeypatch.setattr(main.settings, "API_WORKERS", 1)
    monkeypatch.setattr(main, "create_server", MagicMock(return_value=server))
    uvicorn_run = MagicMock()
    monkeypatch.setattr(main.uvicorn, "run", uvicorn_run)

    main.run_api_server()

    assert main.Server is server
    server.run.assert_called_once_with()
    uvicorn_run.assert_not_called()


def test_development_reload_uses_import_string_factory(monkeypatch):
    """
    开发 reload 必须让 Uvicorn 重新导入 factory，而不是序列化 app 实例。
    """
    monkeypatch.setattr(main.settings, "DEV", True)
    monkeypatch.setattr(main.settings, "API_WORKERS", 1)
    uvicorn_run = MagicMock()
    monkeypatch.setattr(main.uvicorn, "run", uvicorn_run)
    monkeypatch.setattr(main, "Server", MagicMock())

    main.run_api_server()

    assert main.Server is None
    uvicorn_run.assert_called_once_with(
        main.APP_FACTORY,
        factory=True,
        host=main.settings.HOST,
        port=main.settings.PORT,
        reload=True,
        reload_excludes=[
            str(main.settings.ROOT_PATH / "app" / "plugins"),
            str(main.settings.CONFIG_PATH),
        ],
        workers=1,
        timeout_graceful_shutdown=60,
    )


def test_development_reload_ignores_plugin_runtime_state(monkeypatch):
    """
    插件载荷与恢复快照由热加载管理，仅宿主源码变更触发进程重载。
    """
    root_path = main.settings.ROOT_PATH
    plugin_path = root_path / "app" / "plugins"
    config_path = main.settings.CONFIG_PATH
    assert plugin_path.is_dir()
    assert config_path.is_dir()
    monkeypatch.setattr(main.settings, "DEV", True)
    monkeypatch.setattr(main.settings, "API_WORKERS", 1)
    uvicorn_run = MagicMock()
    monkeypatch.setattr(main.uvicorn, "run", uvicorn_run)

    main.run_api_server()

    reload_excludes = uvicorn_run.call_args.kwargs["reload_excludes"]
    reload_filter = FileFilter(
        Config(main.APP_FACTORY, reload=True, reload_excludes=reload_excludes)
    )

    assert reload_filter(plugin_path / "autosignin" / "__init__.py") is False
    assert reload_filter(
        config_path
        / "plugins_backup"
        / ".autosignin.staging-transaction"
        / "__init__.py"
    ) is False
    assert reload_filter(
        config_path / "plugin_transactions" / "transaction" / "package" / "__init__.py"
    ) is False
    assert reload_filter(root_path / "app" / "main.py") is True


def test_safe_mode_multi_worker_uses_import_string_factory(monkeypatch):
    """
    安全模式多 worker 由 Uvicorn supervisor 创建独立 ASGI factory 实例。
    """
    monkeypatch.setattr(main.settings, "DEV", False)
    monkeypatch.setattr(main.settings, "MOVIEPILOT_SAFE_MODE", True)
    monkeypatch.setattr(main.settings, "API_WORKERS", 2)
    uvicorn_run = MagicMock()
    monkeypatch.setattr(main.uvicorn, "run", uvicorn_run)

    main.run_api_server()

    assert uvicorn_run.call_args.kwargs["factory"] is True
    assert uvicorn_run.call_args.kwargs["reload"] is False
    assert uvicorn_run.call_args.kwargs["workers"] == 2


def test_reload_and_multiple_workers_are_rejected_together(monkeypatch):
    """
    Uvicorn 不支持的 reload + workers 组合必须给出明确错误。
    """
    monkeypatch.setattr(main.settings, "DEV", True)
    monkeypatch.setattr(main.settings, "MOVIEPILOT_SAFE_MODE", True)
    monkeypatch.setattr(main.settings, "API_WORKERS", 2)
    uvicorn_run = MagicMock()
    monkeypatch.setattr(main.uvicorn, "run", uvicorn_run)

    with pytest.raises(UnsupportedProcessTopologyError, match="不能同时启用"):
        main.run_api_server()

    uvicorn_run.assert_not_called()


def test_request_shutdown_is_safe_before_server_creation(monkeypatch):
    """
    数据库准备或 reload supervisor 阶段收到退出请求时不依赖 Server 已创建。
    """
    stop_system = MagicMock()
    monkeypatch.setattr(main.runtime_stop_state, "stop_system", stop_system)
    monkeypatch.setattr(main, "Server", None)

    main.request_shutdown()

    stop_system.assert_called_once_with()


def test_production_server_preserves_shutdown_requested_before_creation(
    monkeypatch,
):
    """
    数据库准备期间收到的停止请求必须传递给随后创建的生产 Server。
    """
    monkeypatch.setattr(type(main.runtime_stop_state), "is_system_stopped", True)

    server = main.create_server()

    assert server.should_exit is True


def test_windows_tray_loads_packaged_icon_when_started(monkeypatch, tmp_path):
    """
    模拟打包的 Windows 入口，验证托盘实际读取 ICO 并启动图标线程。
    """
    with Image.new("RGBA", (32, 32), "blue") as image:
        image.save(tmp_path / "app.ico")
    monkeypatch.setattr(main.SystemUtils, "is_frozen", lambda: True)
    monkeypatch.setattr(main.SystemUtils, "is_windows", lambda: True)
    monkeypatch.setattr(main, "get_runtime_setting", {"ROOT_PATH": tmp_path, "PROJECT_NAME": "MoviePilot"}.__getitem__)
    pystray = SimpleNamespace(Icon=MagicMock(), Menu=MagicMock(), MenuItem=MagicMock())
    monkeypatch.setitem(sys.modules, "pystray", pystray)
    thread = MagicMock()
    monkeypatch.setattr(main, "threading", SimpleNamespace(Thread=thread))

    main.start_tray()

    assert pystray.Icon.call_args.args == ("MoviePilot",)
    with pystray.Icon.call_args.kwargs["icon"] as icon:
        assert icon.format == "ICO"
        assert icon.size == (32, 32)
    thread.assert_called_once_with(target=pystray.Icon.return_value.run, daemon=True)
    thread.return_value.start.assert_called_once_with()


def test_local_launcher_keeps_module_entrypoint():
    """
    本地开发脚本继续通过 app.main 进入统一启动准备流程。
    """
    script = (PROJECT_ROOT / "scripts" / "start-local.sh").read_text(
        encoding="utf-8"
    )

    assert 'exec "$VENV_PYTHON" -m app.main' in script


def test_supported_asgi_entries_share_database_lifecycle() -> None:
    """
    主程序、factory 与 TestClient 应通过同一 lifespan 准备数据库。
    """
    created = factory.create_app()

    assert factory.app.router.lifespan_context is lifecycle.lifespan
    assert main.app.router.lifespan_context is lifecycle.lifespan
    assert created.router.lifespan_context is lifecycle.lifespan
    assert "prepare_database" not in main.run_application.__code__.co_names
