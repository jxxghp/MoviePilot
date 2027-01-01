"""
Host Module Adapter 对 Capability Runtime 的兼容合同测试。
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import Mock

import pytest

from app.db.oper.systemconfig import SystemConfigOper
from app.foundation.singleton import Singleton
from app.runtime.capabilities.errors import CapabilityRuntimeClosedError
from app.runtime.capabilities.model import (
    ActivationPolicy,
    CapabilityLifecycleState,
    CapabilitySpec,
    SelectorSchema,
)
from app.runtime.capabilities.registry import CapabilityRegistry
from app.runtime.events import Event, EventHandlerBinding, eventmanager
from app.runtime.extensions.module import adapter as module_adapter
from app.runtime.extensions.module import manager as module_manager_extension
from app.runtime.extensions.module.adapter import HostModuleConfigSnapshot, should_run_host_module
from app.runtime.extensions.module.manager import ModuleManager
from app.runtime.extensions.service import configure_service_config_reader
from app.schemas.event import ConfigChangeEventData
from app.schemas.types import EventType

_SAMPLE_MANIFEST = """
schema_version = 1
id = "SampleModule"
kind = "host_module"
entrypoint = "fixture_sample_module:SampleModule"
depends_on = []

[metadata]
name = "Sample"
type = "notification"
subtype = "Telegram"
priority = 10

[activation]
policy = "when_configured"
watch = ["Notifications"]

[activation.selector]
kind = "system_config_item"
key = "Notifications"
match_field = "type"
match_value = "sample"
enabled_field = "enabled"
"""

_OTHER_MANIFEST = """
schema_version = 1
id = "OtherModule"
kind = "host_module"
entrypoint = "fixture_other_module:OtherModule"
depends_on = []

[metadata]
name = "Other"
type = "notification"
subtype = "Telegram"
priority = 20

[activation]
policy = "when_configured"
watch = ["Notifications"]

[activation.selector]
kind = "system_config_item"
key = "Notifications"
match_field = "type"
match_value = "other"
enabled_field = "enabled"
"""

_MODULE_SOURCE = """
class {class_name}:
    instances = []

    def __init__(self):
        self.events = ["create"]
        type(self).instances.append(self)

    def init_module(self):
        self.events.append("start")

    def stop(self):
        self.events.append("stop")

    def test(self):
        return True, "ok"

    def capability_method(self):
        return "handled"

    @staticmethod
    def get_name():
        return "{name}"

    @staticmethod
    def get_type():
        return "notification"

    @staticmethod
    def get_subtype():
        return "Telegram"

    @staticmethod
    def get_priority():
        return {priority}
"""


def _write_capability(root: Path, directory: str, manifest: str) -> None:
    """
    写入一个合成 Host Module 声明。
    """
    capability_dir = root / directory
    capability_dir.mkdir(parents=True)
    (capability_dir / "capability.toml").write_text(
        manifest.strip() + "\n",
        encoding="utf-8",
    )


def _build_registry(root: Path) -> CapabilityRegistry:
    """
    用生产 schema 构造只包含两个合成模块的 Registry。
    """
    _write_capability(root, "sample", _SAMPLE_MANIFEST)
    _write_capability(root, "other", _OTHER_MANIFEST)
    return CapabilityRegistry.discover(
        roots=[root],
        kinds={"host_module"},
        selector_schemas={
            "system_config_item": SelectorSchema(
                required_fields=frozenset({
                    "key",
                    "match_field",
                    "match_value",
                    "enabled_field",
                }),
            ),
            "setting_truthy": SelectorSchema(
                required_fields=frozenset({"key"}),
            ),
        },
    )


def _config_changed_listeners() -> dict:
    """
    读取 ConfigChanged 监听快照，用于验证全局测试状态完整恢复。
    """
    subscribers = getattr(eventmanager, "_EventManager__broadcast_subscribers")
    return dict(subscribers.get(EventType.ConfigChanged, {}))


def _run_real_host_module_check(tmp_path: Path, body: str) -> None:
    """
    在隔离后端和进程内网络守卫下执行真实 Host Module 合同检查。
    """
    project_root = Path(__file__).parents[3]
    prelude = r"""
import ipaddress
import socket
import sys

network_attempts = []
allowed_hosts = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::", ""}
real_getaddrinfo = socket.getaddrinfo
real_connect = socket.socket.connect

def is_allowed_host(host):
    normalized = host.decode() if isinstance(host, (bytes, bytearray)) else host
    if normalized is None or normalized in allowed_hosts:
        return True
    try:
        address = ipaddress.ip_address(str(normalized).split("%", 1)[0])
        return address.is_loopback or address.is_unspecified
    except ValueError:
        return False

def block_network(operation, host):
    network_attempts.append((operation, host))
    raise AssertionError(f"Host Module 合同测试禁止真实出站：{operation} {host!r}")

def guarded_getaddrinfo(host, *args, **kwargs):
    if not is_allowed_host(host):
        block_network("DNS", host)
    return real_getaddrinfo(host, *args, **kwargs)

def guarded_connect(sock, address):
    if isinstance(address, tuple) and address and not is_allowed_host(address[0]):
        block_network("socket", address[0])
    return real_connect(sock, address)

socket.getaddrinfo = guarded_getaddrinfo
socket.socket.connect = guarded_connect

from app.testing.bootstrap import prepare_backend
prepare_backend()
"""
    code = f"{prelude}\n{body}\nassert network_attempts == [], network_attempts\n"
    env = os.environ.copy()
    env["CONFIG_DIR"] = str(tmp_path / "config")
    env["PYTHONPATH"] = str(project_root)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert result.returncode == 0, (
        f"真实 Host Module 合同检查失败：\nstdout:\n{result.stdout[-4000:]}\n"
        f"stderr:\n{result.stderr[-8000:]}"
    )


@pytest.fixture
def module_manager_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[SimpleNamespace]:
    """
    用合成声明和内存配置隔离 ModuleManager 单例。
    """
    source_root = tmp_path / "source"
    source_root.mkdir()
    (source_root / "fixture_sample_module.py").write_text(
        _MODULE_SOURCE.format(class_name="SampleModule", name="Sample", priority=10),
        encoding="utf-8",
    )
    (source_root / "fixture_other_module.py").write_text(
        _MODULE_SOURCE.format(class_name="OtherModule", name="Other", priority=20),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(source_root))

    registry = _build_registry(tmp_path / "capabilities")
    monkeypatch.setattr(
        module_manager_extension,
        "build_host_module_registry",
        lambda: registry,
    )

    config_values = {"Notifications": []}

    def get_config(_self, key=None):
        """
        从隔离的配置映射中读取指定键或完整快照。
        """
        key_value = getattr(key, "value", key)
        if key_value is None:
            return dict(config_values)
        return config_values.get(key_value)

    monkeypatch.setattr(SystemConfigOper, "get", get_config)
    previous_config_reader = configure_service_config_reader(
        lambda key: SystemConfigOper().get(key)
    )

    singleton_key = (ModuleManager, (), frozenset())
    previous_manager = Singleton._instances.pop(singleton_key, None)
    resolver_attr = "_EventManager__handler_instance_resolvers"
    previous_resolvers = dict(getattr(eventmanager, resolver_attr))
    previous_config_changed_listeners = _config_changed_listeners()
    for module_name in ("fixture_sample_module", "fixture_other_module"):
        sys.modules.pop(module_name, None)

    manager = ModuleManager()
    restored = False

    def restore() -> None:
        """
        撤销 Manager 构造写入的单例、resolver 和事件监听器。
        """
        nonlocal restored
        if restored:
            return
        try:
            manager.shutdown()
        except (AttributeError, CapabilityRuntimeClosedError):
            pass
        Singleton._instances.pop(singleton_key, None)
        if previous_manager is not None:
            Singleton._instances[singleton_key] = previous_manager
        setattr(eventmanager, resolver_attr, previous_resolvers)
        subscribers = getattr(eventmanager, "_EventManager__broadcast_subscribers")
        if previous_config_changed_listeners:
            subscribers[EventType.ConfigChanged] = dict(
                previous_config_changed_listeners
            )
        else:
            subscribers.pop(EventType.ConfigChanged, None)
        for module_name in ("fixture_sample_module", "fixture_other_module"):
            sys.modules.pop(module_name, None)
        configure_service_config_reader(previous_config_reader)
        restored = True

    try:
        yield SimpleNamespace(
            manager=manager,
            config_values=config_values,
            previous_config_changed_listeners=previous_config_changed_listeners,
            restore=restore,
        )
    finally:
        restore()


def _enable_sample(config_values: dict) -> None:
    """
    写入可通过 sample selector 的最小合法通知配置。
    """
    config_values["Notifications"] = [
        {
            "name": "sample",
            "type": "sample",
            "config": {},
            "switchs": [],
            "enabled": True,
        }
    ]


def test_harness_restores_module_manager_config_listener(
    module_manager_harness,
) -> None:
    """
    Fixture teardown 不能把临时 Manager 的 bound listener 留在全局事件总线。
    """
    manager = module_manager_harness.manager
    current_listeners = _config_changed_listeners()

    assert current_listeners != (
        module_manager_harness.previous_config_changed_listeners
    )
    assert any(
        getattr(listener, "__self__", None) is manager
        for listener in current_listeners.values()
    )

    module_manager_harness.restore()

    assert _config_changed_listeners() == (
        module_manager_harness.previous_config_changed_listeners
    )


def test_specs_are_lightweight_and_do_not_materialize_modules(
    module_manager_harness,
) -> None:
    """
    ModuleManager 的声明视图不能解析任何 Host Module 实现。
    """
    manager = module_manager_harness.manager

    specs = manager.list_specs()

    assert manager.get_specs() == specs
    assert [spec.id for spec in specs] == ["OtherModule", "SampleModule"]
    assert [spec.metadata["name"] for spec in specs] == ["Other", "Sample"]
    assert "fixture_sample_module" not in sys.modules
    assert "fixture_other_module" not in sys.modules
    assert manager.get_running_module("SampleModule") is None


def test_list_enabled_specs_only_exposes_selector_enabled_modules(
    module_manager_harness,
) -> None:
    """
    健康检查模块目录只应包含当前 selector 判定为启用的声明。
    """
    manager = module_manager_harness.manager

    assert manager.list_enabled_specs() == ()

    _enable_sample(module_manager_harness.config_values)

    assert [spec.id for spec in manager.list_enabled_specs()] == ["SampleModule"]


def test_bootstrap_module_switch_defaults_on_and_honors_explicit_disable() -> None:
    """
    统一模块开关默认开启，显式 false 才会停止 Bootstrap 模块。
    """
    spec = SimpleNamespace(id="BootstrapModule", activation=ActivationPolicy.BOOTSTRAP)
    enabled_snapshot = HostModuleConfigSnapshot(settings={}, services={})
    disabled_snapshot = HostModuleConfigSnapshot(
        settings={"MODULE_ENABLE": {"BootstrapModule": False}},
        services={},
    )

    assert should_run_host_module(spec, enabled_snapshot) is True
    assert should_run_host_module(spec, disabled_snapshot) is False

    for module_id in ("FileManagerModule", "MusicBrainzModule", "SubtitleModule"):
        protected_spec = SimpleNamespace(id=module_id, activation=ActivationPolicy.BOOTSTRAP)
        assert should_run_host_module(protected_spec, disabled_snapshot) is True


def test_when_configured_manifest_without_selector_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    when_configured 声明缺少 selector 时必须在宿主清单校验阶段失败。
    """
    module_root = tmp_path / "modules"
    (module_root / "dingtalk").mkdir(parents=True)
    (module_root / "dingtalk" / "__init__.py").touch()
    monkeypatch.setattr(module_adapter, "_MODULE_ROOT", module_root)
    spec = CapabilitySpec(
        schema_version=1,
        id="DingTalkModule",
        kind="host_module",
        entrypoint="app.modules.dingtalk:DingTalkModule",
        activation=ActivationPolicy.WHEN_CONFIGURED,
        metadata={
            "name": "DingTalk",
            "type": "notification",
            "subtype": "DingTalk",
            "priority": 11,
        },
        selector=None,
        watch=("Notifications",),
        depends_on=(),
        source=module_root / "dingtalk" / "capability.toml",
    )

    with pytest.raises(ValueError, match="必须声明 selector"):
        module_adapter._validate_manifest_inventory(
            SimpleNamespace(list_specs=lambda: (spec,))
        )


def test_get_module_materializes_one_canonical_class_without_starting_it(
    module_manager_harness,
) -> None:
    """
    兼容查询返回 canonical class，但不创建或启动资源。
    """
    manager = module_manager_harness.manager

    module_class = manager.get_module("SampleModule")
    canonical_class = importlib.import_module(
        "fixture_sample_module"
    ).SampleModule

    assert module_class is canonical_class
    assert manager.get_module("SampleModule") is canonical_class
    assert canonical_class.instances == []
    assert manager.get_running_module("SampleModule") is None
    assert "fixture_other_module" not in sys.modules


def test_get_modules_materializes_all_real_classes_without_starting_them(
    module_manager_harness,
) -> None:
    """
    旧 get_modules 合同保留真实 class 字典，不返回代理或隐式激活。
    """
    manager = module_manager_harness.manager

    modules = manager.get_modules()

    sample_module = importlib.import_module("fixture_sample_module")
    other_module = importlib.import_module("fixture_other_module")
    assert modules == {
        "OtherModule": other_module.OtherModule,
        "SampleModule": sample_module.SampleModule,
    }
    assert sample_module.SampleModule.instances == []
    assert other_module.OtherModule.instances == []
    assert manager.get_running_module("SampleModule") is None
    assert manager.get_running_module("OtherModule") is None


def test_config_reconcile_reload_and_stop_preserve_manager_contract(
    module_manager_harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    配置激活、全量 reload 与可重启 stop 保持同步可观察顺序。
    """
    manager = module_manager_harness.manager
    _enable_sample(module_manager_harness.config_values)

    manager.load_modules()
    first = manager.get_running_module("SampleModule")
    assert first is not None
    assert first.events == ["create", "start"]

    send_event = Mock()
    monkeypatch.setattr(eventmanager, "send_event", send_event)
    manager.reload()
    second = manager.get_running_module("SampleModule")

    assert second is not None
    assert second is not first
    assert first.events == ["create", "start", "stop"]
    assert second.events == ["create", "start"]
    send_event.assert_called_once_with(etype=EventType.ModuleReload, data={})

    manager.stop()
    assert manager.get_running_module("SampleModule") is None
    assert second.events == ["create", "start", "stop"]

    manager.load_modules()
    restarted = manager.get_running_module("SampleModule")
    assert restarted is not None
    assert restarted is not second
    assert restarted.events == ["create", "start"]

    module_manager_harness.config_values["Notifications"] = []
    manager.load_modules()
    assert manager.get_running_module("SampleModule") is None
    assert restarted.events == ["create", "start", "stop"]


def test_module_manager_lifecycle_keeps_monotonic_transition_generations(
    module_manager_harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Manager 的旧同步入口必须按共享状态机顺序提交每一代转换。
    """
    manager = module_manager_harness.manager
    _enable_sample(module_manager_harness.config_values)
    monkeypatch.setattr(eventmanager, "send_event", Mock())

    manager.load_modules()
    manager.reload()
    manager.stop()
    manager.load_modules()
    module_manager_harness.config_values["Notifications"] = []
    manager.load_modules()

    observations = manager._runtime.observations("SampleModule")
    assert [
        (item.generation, item.operation, item.outcome)
        for item in observations
    ] == [
        (1, "activate", "started"),
        (1, "activate", "succeeded"),
        (2, "stop", "started"),
        (2, "stop", "succeeded"),
        (3, "activate", "started"),
        (3, "activate", "succeeded"),
        (4, "stop", "started"),
        (4, "stop", "succeeded"),
        (5, "activate", "started"),
        (5, "activate", "succeeded"),
        (6, "stop", "started"),
        (6, "stop", "succeeded"),
    ]
    snapshot = manager._runtime.snapshot("SampleModule")
    assert snapshot.generation == 6
    assert snapshot.lifecycle is CapabilityLifecycleState.STOPPED
    assert snapshot.visible is False


def test_config_event_reloads_same_instance_and_tracks_selector_changes(
    module_manager_harness,
) -> None:
    """
    配置事件由 Host Adapter 唯一协调，并保留模块实例内的重载状态。
    """
    manager = module_manager_harness.manager
    _enable_sample(module_manager_harness.config_values)
    manager.load_modules()
    running = manager.get_running_module("SampleModule")

    manager.handle_config_changed(
        Event(
            EventType.ConfigChanged,
            ConfigChangeEventData(key="Notifications"),
        )
    )

    assert manager.get_running_module("SampleModule") is running
    assert running.events == ["create", "start", "stop", "start"]

    module_manager_harness.config_values["Notifications"] = []
    manager.handle_config_changed(
        Event(
            EventType.ConfigChanged,
            ConfigChangeEventData(key="Notifications"),
        )
    )
    assert manager.get_running_module("SampleModule") is None
    assert running.events == ["create", "start", "stop", "start", "stop"]


def test_failed_reload_surfaces_in_test_and_recovers_on_recover_event(
    module_manager_harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    模块热重载失败后应在 test() 和健康诊断中暴露原因，并在 recover 事件到来时只恢复故障模块。
    """
    from app.schemas.types import ModuleType

    manager = module_manager_harness.manager
    module_manager_harness.config_values["Notifications"] = [
        {"name": "sample", "type": "sample", "config": {}, "switchs": [], "enabled": True},
        {"name": "other", "type": "other", "config": {}, "switchs": [], "enabled": True},
    ]
    manager.load_modules()
    sample = manager.get_running_module("SampleModule")
    other = manager.get_running_module("OtherModule")
    assert sample is not None and other is not None

    should_fail = {"sample": True}
    original_init = sample.init_module

    def flaky_init() -> None:
        """
        在指定阶段抛出初始化异常，模拟热重载配置损坏。
        """
        if should_fail["sample"]:
            raise RuntimeError("连接地址无效")
        original_init()

    monkeypatch.setattr(sample, "init_module", flaky_init)
    manager.handle_config_changed(
        Event(
            EventType.ConfigChanged,
            ConfigChangeEventData(key="Notifications", change_type="update"),
        )
    )

    assert manager.get_running_module("SampleModule") is None
    assert manager.get_running_module("OtherModule") is other
    assert manager.test("SampleModule") == (False, "模块初始化或重载失败：连接地址无效")

    issues = manager.get_unhealthy_module_issues()
    assert len(issues) == 1
    assert issues[0]["id"] == "SampleModule"
    assert issues[0]["lifecycle"] == CapabilityLifecycleState.FAILED.value
    assert issues[0]["error"] == "连接地址无效"
    assert manager.get_unhealthy_module_issues(ModuleType.Notification) == issues
    assert manager.get_unhealthy_module_issues(ModuleType.Downloader) == []

    # 仅恢复故障模块，不打断已处于健康运行态的 OtherModule。
    other_events_before_recover = list(other.events)
    should_fail["sample"] = False
    manager.handle_config_changed(
        Event(
            EventType.ConfigChanged,
            ConfigChangeEventData(key="Notifications", change_type="recover"),
        )
    )

    assert manager.get_running_module("SampleModule") is not None
    assert manager.get_unhealthy_module_issues() == []
    assert other.events == other_events_before_recover


def test_degraded_module_surfaces_init_errors_and_recovers_without_reloading_healthy_siblings(
    module_manager_harness,
) -> None:
    """
    运行中模块存在部分实例初始化失败时应上报 degraded，recover 仅重载降级模块。
    """
    manager = module_manager_harness.manager
    module_manager_harness.config_values["Notifications"] = [
        {"name": "sample", "type": "sample", "config": {}, "switchs": [], "enabled": True},
        {"name": "other", "type": "other", "config": {}, "switchs": [], "enabled": True},
    ]
    manager.load_modules()
    sample = manager.get_running_module("SampleModule")
    other = manager.get_running_module("OtherModule")
    assert sample is not None and other is not None

    errors = {"bad-instance": "认证失败"}
    sample.get_init_errors = lambda: dict(errors)

    issues = manager.get_unhealthy_module_issues()
    assert len(issues) == 1
    assert issues[0]["id"] == "SampleModule"
    assert issues[0]["lifecycle"] == "degraded"
    assert issues[0]["init_errors"] == {"bad-instance": "认证失败"}
    assert "bad-instance：认证失败" in issues[0]["error"]

    sample_events_before = list(sample.events)
    other_events_before = list(other.events)
    original_init = sample.init_module

    def recovered_init() -> None:
        """
        模拟重载后部分实例错误恢复清空。
        """
        errors.clear()
        original_init()

    sample.init_module = recovered_init
    manager.handle_config_changed(
        Event(
            EventType.ConfigChanged,
            ConfigChangeEventData(key="Notifications", change_type="recover"),
        )
    )

    assert sample.events == [*sample_events_before, "stop", "start"]
    assert other.events == other_events_before
    assert manager.get_unhealthy_module_issues() == []


def test_get_existing_module_manager_does_not_materialize_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    只读查询已存在的模块管理器时不得触发懒加载 provider 构造新实例。
    """
    from app.application import module as module_app

    provider = Mock(return_value="created-manager")
    existing_value = {"manager": None}
    monkeypatch.setattr(module_app, "_runtime_provider", module_app._unconfigured_runtime)
    monkeypatch.setattr(module_app, "_existing_runtime_provider", None)

    assert module_app.get_existing_module_manager() is None

    module_app.configure_module_runtime(
        provider,
        existing=lambda: existing_value["manager"],
    )
    assert module_app.get_existing_module_manager() is None
    provider.assert_not_called()

    existing_value["manager"] = "live-manager"
    assert module_app.get_existing_module_manager() == "live-manager"
    provider.assert_not_called()


def test_registered_config_event_activates_newly_enabled_module(
    module_manager_harness,
) -> None:
    """
    事件总线必须把配置变更绑定回当前 ModuleManager 实例。
    """
    manager = module_manager_harness.manager
    handler = next(
        listener
        for listener in _config_changed_listeners().values()
        if getattr(listener, "__self__", None) is manager
    )
    _enable_sample(module_manager_harness.config_values)

    eventmanager._EventManager__invoke_handler_by_type_sync(
        handler,
        Event(
            EventType.ConfigChanged,
            ConfigChangeEventData(key="Notifications"),
        ),
    )

    running = manager.get_running_module("SampleModule")
    assert running is not None
    assert running.events == ["create", "start"]


def test_shutdown_is_irreversible(module_manager_harness, monkeypatch) -> None:
    """
    shutdown 撤销全部可见实例，并拒绝通过 load_modules 再次启动。
    """
    manager = module_manager_harness.manager
    _enable_sample(module_manager_harness.config_values)
    manager.load_modules()
    running = manager.get_running_module("SampleModule")
    assert running is not None
    remove_listener = Mock()
    unregister_resolver = Mock()
    monkeypatch.setattr(eventmanager, "remove_event_listener", remove_listener)
    monkeypatch.setattr(
        eventmanager,
        "unregister_handler_instance_resolver",
        unregister_resolver,
    )

    manager.shutdown()

    assert manager.get_running_module("SampleModule") is None
    assert running.events == ["create", "start", "stop"]
    manager.load_modules()
    assert manager.get_running_module("SampleModule") is None
    assert type(running).instances == [running]
    remove_listener.assert_called_once_with(
        EventType.ConfigChanged,
        manager.handle_config_changed,
    )
    unregister_resolver.assert_called_once_with("modules")


def test_shutdown_reports_unreleased_module_owner(module_manager_harness) -> None:
    """
    Host Module 返回 False 时 Runtime 必须保留 owner 并向组合根报告。
    """
    manager = module_manager_harness.manager
    _enable_sample(module_manager_harness.config_values)
    manager.load_modules()
    running = manager.get_running_module("SampleModule")
    running.stop = Mock(side_effect=[False, None])

    assert manager.shutdown() is False
    failed = manager._runtime.snapshot("SampleModule")
    assert failed.lifecycle is CapabilityLifecycleState.FAILED
    assert failed.visible is False

    assert manager.shutdown() is True
    assert running.stop.call_count == 2


@pytest.mark.parametrize("catalog_first", [False, True])
@pytest.mark.parametrize("provider", ["emby", "trimemedia"])
def test_disabled_music_site_policy_does_not_recreate_starting_module_manager(
    tmp_path: Path, catalog_first: bool, provider: str,
) -> None:
    """
    首次站点域名回调复用启动目录，索引模块前后的媒体服务和音乐门禁均保持有效。

    :param tmp_path: 隔离子进程配置与测试产物的临时目录
    :param catalog_first: 是否由站点资源首次加载触发模块启动
    :param provider: 验证按发现顺序位于索引模块前后的 Emby 或飞牛服务
    """
    body = r'''
from unittest.mock import Mock, patch

from app.adapters.network.http import RequestUtils
from app.application.service import configure_service_directory
from app.application.site.access import site_url_access_allowed
from app.application.site.protocol import site_domain
from app.foundation.singleton import Singleton
from app.runtime.capabilities.registry import CapabilityRegistry
from app.runtime.config import settings
from app.runtime.extensions.module import manager as manager_module
from app.runtime.extensions.module.adapter import (
    HOST_MODULE_SELECTOR_SCHEMAS,
    build_host_module_registry,
)
from app.runtime.extensions.module.manager import ModuleManager
from app.runtime.extensions.service import ServiceConfigHelper, configure_service_config_reader
from app.runtime.log import logger
from app.schemas.types import SystemConfigKey
from app.startup.composition.site import configure_site_access_composition


class Sites(metaclass=Singleton):
    """
    保留编译站点资源构造时经 SDK 解析域名的回调，不依赖本机扩展或真实账号。
    """

    def __init__(self):
        """
        读取目录前先通过真实模块调度器解析资源中的域名。
        """
        manager = ModuleManager.get_existing_instance()
        if manager is not None:
            assert manager.get_running_module("IndexerModule") is not None
            assert manager.get_running_module(module_id) is None
        self.domain = site_domain("https://music.example/")

    def get_indexsites(self):
        """
        提供只含展示信息的音乐站点目录。

        :return: 域名到展示信息的映射
        """
        return {self.domain: {"name": "音乐站"}}

    def get_indexer(self, domain):
        """
        按匹配域名提供完整媒体类型声明。

        :param domain: 目录匹配到的站点域名
        :return: 纯音乐站点配置
        """
        assert domain == self.domain
        return {"media_type": "music"}


def respond(_session, method, url, **kwargs):
    """
    在会话传输边界回放版本、登录、用户信息和媒体库响应。

    :param _session: 媒体服务器客户端复用的 HTTP 会话
    :param method: HTTP 方法
    :param url: 本次请求地址
    :param kwargs: 客户端生成的请求选项
    :return: 对应端点的成功响应
    """
    del method, kwargs
    payloads = {
        "/sys/version": {"version": "0.8.53", "mediasrvVersion": "0.8.23"},
        "/user/loginByPassword": {"token": "fixture"},
        "/user/info": {"uid": "1", "username": "fixture", "is_admin": 0},
        "/mediadb/list": [],
    }
    if PROVIDER == "emby":
        payloads = {
            "/Users": [{"Id": "fixture-user", "Name": "fixture", "Policy": {"IsAdministrator": True}}],
            "/Library/SelectableMediaFolders": [],
            "/System/Info": {"Id": "fixture-server"},
            "/Users/fixture-user/Views": {"Items": []},
        }
    payload = next(value for suffix, value in payloads.items() if url.endswith(suffix))
    response = Mock(status_code=200)
    response.json.return_value = payload if PROVIDER == "emby" else {"code": 0, "data": payload}
    return response


settings.MUSIC_ENABLE = False
settings.MUSIC_SITE_ACCESS_ENABLE = False
sys.modules["app.application.site.sites"].SitesHelper = Sites
module_id = "EmbyModule" if PROVIDER == "emby" else "TrimeMediaModule"
host = "http://127.0.0.1:8096" if PROVIDER == "emby" else "http://127.0.0.1:5666/v"
configs = [{
    "name": "fixture", "type": PROVIDER, "enabled": True,
    "config": {"host": host, "apikey": "synthetic", "username": "fixture", "password": "synthetic"},
}]
configure_service_config_reader(lambda key: configs if key is SystemConfigKey.MediaServers else [])
configure_service_directory(configs=ServiceConfigHelper.get_configs, modules=lambda _type: [])
specs = {spec.id: spec for spec in build_host_module_registry().list_specs()
         if spec.id in {"IndexerModule", module_id}}
registry = CapabilityRegistry(specs, kinds={"host_module"}, selector_schemas=HOST_MODULE_SELECTOR_SCHEMAS)
configure_site_access_composition()

with patch.object(manager_module, "build_host_module_registry", return_value=registry) as discover, \
     patch("requests.Session.request", autospec=True, side_effect=respond) as transport, \
     patch.object(logger, "error") as errors:
    if CATALOG_FIRST:
        Sites()
    manager = ModuleManager()
    try:
        discover.assert_called_once()
        assert ModuleManager.get_existing_instance() is manager
        assert [spec.id for spec in manager.list_specs()] == (
            [module_id, "IndexerModule"] if PROVIDER == "emby" else ["IndexerModule", module_id]
        )
        module = manager.get_running_module(module_id)
        assert module is not None
        assert module.get_init_errors() == {}
        server = module.get_instances()["fixture"]
        if PROVIDER == "emby":
            assert server.user == "fixture-user"
            assert server.serverid == "fixture-server"
        else:
            assert server.is_authenticated()
        assert server.get_librarys() == []
        expected_calls = 4 if PROVIDER == "emby" else 5
        assert transport.call_count == expected_calls
        assert site_url_access_allowed(host) is True
        assert RequestUtils().get_res("https://music.example/torrents.php") is None
        assert transport.call_count == expected_calls
        errors.assert_not_called()
    finally:
        manager.shutdown()
'''
    _run_real_host_module_check(
        tmp_path,
        body.replace("CATALOG_FIRST", repr(catalog_first)).replace("PROVIDER", repr(provider)),
    )


def test_all_real_host_modules_zero_arg_construct_without_starting_resources(
    tmp_path: Path,
) -> None:
    """
    每份真实 manifest 都必须能解析 canonical class 并零参数构造且不启动资源。
    """
    body = r"""
from app.runtime.extensions.module.adapter import (
    HostModuleAdapter,
    build_host_module_registry,
)

registry = build_host_module_registry()
specs = registry.list_specs()
assert len(specs) == 43
assert "LocalMediaModule" in {spec.id for spec in specs}

adapter = HostModuleAdapter()
lifecycle_events = []
instances = {}

def make_recorder(operation, capability_id):
    '''为每个模块保存独立的生命周期调用记录。'''
    def record(instance):
        '''记录生命周期操作与实际模块实例身份。'''
        lifecycle_events.append((operation, capability_id, id(instance)))
    return record

for spec in specs:
    implementation = adapter.materialize(spec)
    module_name, symbol_name = spec.entrypoint.split(":", maxsplit=1)
    assert implementation is getattr(sys.modules[module_name], symbol_name)
    implementation.init_module = make_recorder("start", spec.id)
    implementation.stop = make_recorder("stop", spec.id)

    instance = adapter.create(spec, implementation, generation=1)
    assert type(instance) is implementation
    instances[spec.id] = instance

assert set(instances) == {spec.id for spec in specs}
assert lifecycle_events == []
"""
    _run_real_host_module_check(tmp_path, body)


def test_real_manifest_inventory_drives_full_module_manager_lifecycle(
    tmp_path: Path,
) -> None:
    """
    真实声明自动驱动全量激活、原实例重载、禁用停止和不可逆关闭门禁。
    """
    body = r"""
from app.db.oper.systemconfig import SystemConfigOper
from app.runtime.capabilities.model import ActivationPolicy
from app.runtime.config import settings
from app.runtime.events import Event
from app.runtime.extensions.module.adapter import (
    HostModuleAdapter,
    build_host_module_registry,
)
from app.runtime.extensions.service import configure_service_config_reader
from app.schemas.event import ConfigChangeEventData
from app.schemas.types import EventType

registry = build_host_module_registry()
specs = registry.list_specs()
assert len(specs) == 43
assert "LocalMediaModule" in {spec.id for spec in specs}
spec_by_id = {spec.id: spec for spec in specs}

events = {spec.id: [] for spec in specs}
adapter = HostModuleAdapter()

def make_recorder(operation, capability_id):
    '''构造按模块身份分类的生命周期记录器。'''
    def record(instance):
        '''保存当前操作及实例身份以验证重载复用。'''
        events[capability_id].append((operation, id(instance)))
    return record

for spec in specs:
    implementation = adapter.materialize(spec)
    implementation.init_module = make_recorder("start", spec.id)
    implementation.stop = make_recorder("stop", spec.id)

config_values = {}
enabled_service_values = {}
selector_keys = set()
configured_ids = set()
for spec in specs:
    if spec.activation is not ActivationPolicy.WHEN_CONFIGURED:
        continue
    configured_ids.add(spec.id)
    selector = spec.selector
    assert selector is not None
    key = str(selector.config["key"])
    selector_keys.add(key)
    if selector.kind == "setting_truthy":
        setattr(settings, key, f"enabled:{spec.id}")
    elif selector.kind == "system_config_item":
        enabled_service_values.setdefault(key, []).append({
            "name": f"contract-{spec.id}",
            "type": selector.config["match_value"],
            "config": {},
            "enabled": True,
        })
    else:
        raise AssertionError(f"未覆盖的 Host Module selector：{selector.kind}")
config_values.update({key: list(value) for key, value in enabled_service_values.items()})

def get_config(_self, key=None):
    '''将真实模块配置查询限制到用例构造的内存配置。'''
    key_value = getattr(key, "value", key)
    if key_value is None:
        return dict(config_values)
    return config_values.get(key_value)

SystemConfigOper.get = get_config
configure_service_config_reader(lambda key: SystemConfigOper().get(key))

from app.runtime.extensions.module.manager import ModuleManager

manager = ModuleManager()
bootstrap_ids = {
    spec.id
    for spec in specs
    if spec.activation is ActivationPolicy.BOOTSTRAP
}
initial_ids = bootstrap_ids | configured_ids
assert bootstrap_ids
assert configured_ids
assert initial_ids == {spec.id for spec in specs}
initial_instances = {
    capability_id: manager.get_running_module(capability_id)
    for capability_id in initial_ids
}
assert all(initial_instances.values())
assert {
    capability_id: [operation for operation, _instance_id in events[capability_id]]
    for capability_id in initial_ids
} == {capability_id: ["start"] for capability_id in initial_ids}

watch_keys = {key for spec in specs for key in spec.watch}
watched_ids = {
    spec.id
    for spec in specs
    if spec.id in initial_ids and watch_keys.intersection(spec.watch)
}
manager.handle_config_changed(
    Event(
        EventType.ConfigChanged,
        ConfigChangeEventData(key=watch_keys),
    )
)

for capability_id, initial_instance in initial_instances.items():
    assert manager.get_running_module(capability_id) is initial_instance
    operations = [operation for operation, _instance_id in events[capability_id]]
    expected = ["start", "stop", "start"] if capability_id in watched_ids else ["start"]
    assert operations == expected, (capability_id, operations)
    assert {
        instance_id for _operation, instance_id in events[capability_id]
    } == {id(initial_instance)}

for spec in specs:
    if spec.id not in configured_ids:
        continue
    selector = spec.selector
    key = str(selector.config["key"])
    if selector.kind == "setting_truthy":
        setattr(settings, key, False)
for key in enabled_service_values:
    config_values[key] = []

manager.handle_config_changed(
    Event(
        EventType.ConfigChanged,
        ConfigChangeEventData(key=selector_keys),
    )
)
for capability_id in configured_ids:
    assert manager.get_running_module(capability_id) is None
    assert [operation for operation, _instance_id in events[capability_id]] == [
        "start",
        "stop",
        "start",
        "stop",
    ]
for capability_id in bootstrap_ids:
    assert manager.get_running_module(capability_id) is initial_instances[capability_id]

manager.shutdown()
assert all(manager.get_running_module(spec.id) is None for spec in specs)
events_after_shutdown = {
    capability_id: list(capability_events)
    for capability_id, capability_events in events.items()
}

for spec in specs:
    if spec.id not in configured_ids:
        continue
    selector = spec.selector
    key = str(selector.config["key"])
    if selector.kind == "setting_truthy":
        setattr(settings, key, f"re-enabled:{spec.id}")
for key, value in enabled_service_values.items():
    config_values[key] = list(value)

manager.load_modules()
manager.handle_config_changed(
    Event(
        EventType.ConfigChanged,
        ConfigChangeEventData(key=watch_keys),
    )
)
assert all(manager.get_running_module(spec.id) is None for spec in specs)
assert events == events_after_shutdown
assert set(spec_by_id) == set(events)
"""
    _run_real_host_module_check(tmp_path, body)


def test_default_config_keeps_every_manifest_configured_entrypoint_unimported(
    tmp_path: Path,
) -> None:
    """
    默认配置惰性边界由全部 when-configured manifest 自动生成。
    """
    body = r"""
from app.db.oper.systemconfig import SystemConfigOper
from app.runtime.capabilities.model import ActivationPolicy
from app.runtime.config import settings
from app.runtime.extensions.module.adapter import (
    HostModuleAdapter,
    build_host_module_registry,
)

registry = build_host_module_registry()
specs = registry.list_specs()
assert len(specs) == 43
assert "LocalMediaModule" in {spec.id for spec in specs}
configured_specs = tuple(
    spec for spec in specs
    if spec.activation is ActivationPolicy.WHEN_CONFIGURED
)
configured_modules = {
    spec.entrypoint.split(":", maxsplit=1)[0]
    for spec in configured_specs
}
assert configured_modules
assert configured_modules.isdisjoint(sys.modules)

for spec in configured_specs:
    selector = spec.selector
    assert selector is not None
    if selector.kind == "setting_truthy":
        setattr(settings, str(selector.config["key"]), False)

SystemConfigOper.get = lambda _self, key=None: {} if key is None else []

adapter = HostModuleAdapter()
for spec in specs:
    if spec.activation is not ActivationPolicy.BOOTSTRAP:
        continue
    implementation = adapter.materialize(spec)
    implementation.init_module = lambda _self: None
    implementation.stop = lambda _self: None

assert configured_modules.isdisjoint(sys.modules)

from app.runtime.extensions.module.manager import ModuleManager

manager = ModuleManager()
assert manager.get_specs() == manager.list_specs()
assert {spec.id for spec in manager.list_specs()} == {spec.id for spec in specs}
assert all(manager.get_running_module(spec.id) is None for spec in configured_specs)
assert configured_modules.isdisjoint(sys.modules)
manager.shutdown()
assert configured_modules.isdisjoint(sys.modules)
"""
    _run_real_host_module_check(tmp_path, body)


def test_event_resolver_uses_exact_class_and_blocks_stopped_owner_fallback(
    module_manager_harness, monkeypatch,
) -> None:
    """
    同名 class 不能冒充 owner；已停止 owner 必须返回 Binding(None)。
    """
    manager = module_manager_harness.manager
    _enable_sample(module_manager_harness.config_values)
    manager.load_modules()
    module_class = manager.get_module("SampleModule")
    running = manager.get_running_module("SampleModule")

    active_binding = manager.resolve_event_handler_instance(module_class)
    assert active_binding == EventHandlerBinding(
        instance=running,
        owner_name="Sample",
    )

    manager._modules.pop("SampleModule")
    snapshot = Mock()
    monkeypatch.setattr(manager._runtime, "snapshot", snapshot)
    materialized_binding = manager.resolve_event_handler_instance(module_class)
    assert materialized_binding == active_binding
    snapshot.assert_called_once_with("SampleModule")

    impostor = type("SampleModule", (), {})
    impostor.__module__ = module_class.__module__
    assert manager.resolve_event_handler_instance(impostor) is None

    manager.stop()
    stopped_binding = manager.resolve_event_handler_instance(module_class)
    assert stopped_binding == EventHandlerBinding(
        instance=None,
        owner_name="Sample",
    )


def test_default_modulelist_does_not_import_unconfigured_provider_sdks(
    tmp_path: Path,
) -> None:
    """
    默认配置下模块目录保持轻量，核心媒体模块提供只读信息并服从音乐总开关。
    """
    project_root = Path(__file__).parents[3]
    code = """
from app.testing.bootstrap import prepare_backend
prepare_backend()

from app.db.oper.systemconfig import SystemConfigOper
from app.runtime.config import settings

def empty_config(self, key=None):
    '''以空配置验证未启用模块不会加载外部服务实现。'''
    return {} if key is None else []

SystemConfigOper.get = empty_config
settings.ACOUSTID_API_KEY = None
settings.FANART_API_KEY = None
settings.FANART_ENABLE = False

from app.runtime.extensions.module.manager import ModuleManager
from app.application.module import configure_module_runtime

configure_module_runtime(lambda: ModuleManager())

manager = ModuleManager()
assert len(manager.list_specs()) == 43
assert manager.get_specs() == manager.list_specs()

from app.api.endpoints.module import module_catalog, modulelist
response = modulelist(None)
assert len(response.data["modules"]) == 18

catalog = {item["id"]: item for item in module_catalog(None).data["modules"]}
for module_id, name, subtype in (
    ("TheMovieDbModule", "TheMovieDb", "TMDB"),
    ("MusicBrainzModule", "MusicBrainz", "MusicBrainz"),
):
    item = catalog[module_id]
    assert item["name"] == name and item["subtype"] == subtype
    assert item["type"] == "mediarecognize" and item["description_i18n"]
    assert item["option_value"] is None
assert catalog["TheMovieDbModule"]["active"]
settings.MUSIC_ENABLE = False
assert not {item["id"]: item for item in module_catalog(None).data["modules"]}["MusicBrainzModule"]["active"]

switchable_ids = {spec.id for spec in manager.list_switchable_specs()}
assert {
    "FileManagerModule",
    "FilterModule",
    "IndexerModule",
    "MusicBrainzModule",
    "PostgreSQLModule",
    "RedisModule",
    "SubtitleModule",
    "TheMovieDbModule",
}.isdisjoint(switchable_ids)

heavy_prefixes = (
    "lark_oapi",
    "slack_bolt",
    "slack_sdk",
    "discord",
    "plexapi",
    "telebot",
)
loaded = sorted(
    name
    for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in heavy_prefixes)
)
assert loaded == [], loaded
manager.shutdown()
"""
    env = os.environ.copy()
    env["CONFIG_DIR"] = str(tmp_path / "config")
    env["PYTHONPATH"] = str(project_root)
    result = subprocess.run(
        [sys.executable, "-c", "import sys\n" + code],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert result.returncode == 0, (
        f"子进程模块发现失败：\nstdout:\n{result.stdout[-2000:]}\n"
        f"stderr:\n{result.stderr[-4000:]}"
    )


def test_lazy_boundary_annotations_are_reflectable_without_provider_sdks(
    tmp_path: Path,
) -> None:
    """
    宿主公共注解可被反射，且反射过程不加载可选 provider SDK。
    """
    project_root = Path(__file__).parents[3]
    code = """
from app.testing.bootstrap import prepare_backend
prepare_backend()

import sys
from typing import List, Optional, get_type_hints

provider_prefixes = ("qbittorrentapi", "transmission_rpc", "pywebpush")

def loaded_provider_modules():
    return sorted(
        name
        for name in sys.modules
        if any(
            name == prefix or name.startswith(prefix + ".")
            for prefix in provider_prefixes
        )
    )

assert loaded_provider_modules() == []

from app.chain.base import ChainBase
from app.api.endpoints.message import WebPushError, is_webpush_subscription_gone
from app.schemas.transfer import DownloaderFile

assert get_type_hints(ChainBase.torrent_files)["return"] == Optional[List[DownloaderFile]]
assert get_type_hints(is_webpush_subscription_gone)["error"] is WebPushError
assert loaded_provider_modules() == []
"""
    env = os.environ.copy()
    env["CONFIG_DIR"] = str(tmp_path / "config")
    env["PYTHONPATH"] = str(project_root)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert result.returncode == 0, (
        f"轻量注解反射失败：\nstdout:\n{result.stdout[-2000:]}\n"
        f"stderr:\n{result.stderr[-4000:]}"
    )


def test_manifest_metadata_matches_legacy_module_class_contract(tmp_path: Path) -> None:
    """
    manifest 投影必须与插件仍可调用的模块类 metadata 完全一致。
    """
    project_root = Path(__file__).parents[3]
    code = """
from app.testing.bootstrap import prepare_backend
prepare_backend()

from app.db.oper.systemconfig import SystemConfigOper

SystemConfigOper.get = lambda self, key=None: {} if key is None else []

from app.runtime.config import settings
settings.ACOUSTID_API_KEY = None
settings.FANART_API_KEY = None
settings.FANART_ENABLE = False

from app.runtime.extensions.module.manager import ModuleManager

manager = ModuleManager()
modules = manager.get_modules()
assert len(modules) == len(manager.list_specs()) == 43
for spec in manager.list_specs():
    implementation = modules[spec.id]
    assert implementation.get_name() == spec.metadata["name"]
    assert implementation.get_type().value == spec.metadata["type"]
    assert implementation.get_subtype().name == spec.metadata["subtype"]
    assert implementation.get_priority() == spec.metadata["priority"]
manager.shutdown()
"""
    env = os.environ.copy()
    env["CONFIG_DIR"] = str(tmp_path / "config")
    env["PYTHONPATH"] = str(project_root)
    result = subprocess.run(
        [sys.executable, "-c", "import sys\n" + code],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert result.returncode == 0, (
        f"模块 metadata 兼容检查失败：\nstdout:\n{result.stdout[-2000:]}\n"
        f"stderr:\n{result.stderr[-4000:]}"
    )


@pytest.mark.parametrize("enabled", [False, True])
def test_global_music_switch_controls_music_module_activation(enabled):
    """
    总开关统一控制音乐提供方的生命周期，同时保留混合豆瓣模块的影视服务。
    """
    registry = module_adapter.build_host_module_registry()
    snapshot = HostModuleConfigSnapshot(settings={"MUSIC_ENABLE": enabled}, services={})
    specs = {spec.id: spec for spec in registry.list_specs()}
    for module_id in ("MusicBrainzModule", "ListenBrainzModule", "TheAudioDbModule", "AmllModule", "LrclibModule"):
        assert should_run_host_module(specs[module_id], snapshot) is enabled
        assert "MUSIC_ENABLE" in specs[module_id].watch
    assert should_run_host_module(specs["DoubanModule"], snapshot)
