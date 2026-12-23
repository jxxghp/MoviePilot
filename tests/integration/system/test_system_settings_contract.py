"""
Agent 系统设置完整合同、Schema、写入边界和并发语义测试。
"""

from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.application.settings as settings_module
from app.agent.policy.api import API_OPERATION_ROUTES
from app.agent.tools.impl.api import MoviePilotApiTool
from app.application.settings.contract import (
    ALL_SETTING_SPECS,
    CORE_SETTING_SPECS,
    SETTING_GROUPS,
    SYSTEMCONFIG_SETTING_SPECS,
    build_value_schema,
    validate_setting_value,
)
from app.runtime.config import Settings
from app.schemas.types import SystemConfigKey
from scripts import generate_system_settings_catalog as catalog_generator


def test_scraping_policy_contract_matches_runtime() -> None:
    """
    合同推荐现行覆盖策略，兼容旧值，并拒绝未知操作。
    """
    from pydantic import ValidationError

    spec = ALL_SETTING_SPECS[SystemConfigKey.ScrapingSwitchs.value]
    schema = build_value_schema(spec)["anyOf"][0]["additionalProperties"]
    assert schema["anyOf"][1]["enum"] == ["skip", "missingOnly", "overwrite", "upgrade"]
    for value in (True, False, "skip", "missingOnly", "overwrite", "upgrade"):
        assert validate_setting_value(spec, {"music_lyrics": value}) == {"music_lyrics": value}
    assert validate_setting_value(spec, {"movie_nfo": "always"}) == {"movie_nfo": "overwrite"}
    with pytest.raises(ValidationError):
        validate_setting_value(spec, {"movie_poster": "unknown"})


def test_subscription_search_strategy_contract_declares_three_choices() -> None:
    """
    订阅搜索策略 Schema 明确声明智能、完整和单页三种选项。
    """
    from pydantic import ValidationError

    spec = ALL_SETTING_SPECS[SystemConfigKey.SubscribeSearchStrategy.value]
    schema = build_value_schema(spec)
    assert schema["anyOf"][0]["enum"] == ["smart", "full", "single_page"]
    for value in (None, "smart", "full", "single_page"):
        validate_setting_value(spec, value)
    for value in (True, "unknown", {"mode": "full"}):
        with pytest.raises(ValidationError):
            validate_setting_value(spec, value)


def test_settings_contract_covers_every_declared_source() -> None:
    """
    合同必须覆盖全部 Settings 字段和全部 SystemConfigKey，且每项有来源说明。
    """
    assert set(CORE_SETTING_SPECS) == set(Settings.model_fields)
    assert set(SYSTEMCONFIG_SETTING_SPECS) == {item.value for item in SystemConfigKey}
    assert len(ALL_SETTING_SPECS) == len(Settings.model_fields) + len(SystemConfigKey)
    assert SETTING_GROUPS

    for spec in ALL_SETTING_SPECS.values():
        assert spec.description
        assert spec.group
        assert spec.source_file
        schema = build_value_schema(spec)
        assert schema.get("description") == spec.description
        assert isinstance(schema, dict)


def test_settings_contract_exposes_machine_readable_boundaries() -> None:
    """
    合同应公开单位、示例、依赖和复杂设置的专用 operation 边界。
    """
    runtime_spec = ALL_SETTING_SPECS["ACCESS_TOKEN_EXPIRE_MINUTES"]
    assert runtime_spec.unit == "minutes"
    assert runtime_spec.examples
    runtime_schema = build_value_schema(runtime_spec)
    assert runtime_schema["x-unit"] == "minutes"
    assert runtime_schema["examples"] == list(runtime_spec.examples)
    assert build_value_schema(ALL_SETTING_SPECS["API_WORKERS"])["minimum"] == 1

    managed = ALL_SETTING_SPECS[SystemConfigKey.CustomFilterRules.value]
    assert managed.generic_write_allowed is False
    assert managed.update_operations == ()
    assert managed.preferred_operation_ids
    assert managed.apply_mode == "dedicated_operation"

    dependent = ALL_SETTING_SPECS[SystemConfigKey.SearchFilterRuleGroups.value]
    assert SystemConfigKey.UserFilterRuleGroups.value in dependent.dependencies


def test_security_image_domains_default_includes_github_avatars() -> None:
    """
    默认安全图片白名单允许 GitHub 头像域名。
    """
    assert "avatars.githubusercontent.com" in Settings.model_fields["SECURITY_IMAGE_DOMAINS"].default


def test_settings_catalog_is_lightweight_and_value_free() -> None:
    """
    list 阶段只返回合同索引，不应读取当前配置值。
    """
    runtime = MagicMock()
    system = MagicMock()
    service = settings_module.SystemSettingsService(runtime, system, AsyncMock())

    result = service.catalog(group="ai_agent", limit=2)

    assert result["returned_count"] <= 2
    assert result["settings"]
    assert all("value" not in item for item in result["settings"])
    assert all("value_schema" not in item for item in result["settings"])
    assert all("update_operations" in item for item in result["settings"])
    runtime.get.assert_not_called()
    system.get.assert_not_called()


def test_settings_describe_returns_schema_value_and_revision() -> None:
    """
    describe 阶段应返回单项完整 schema、当前值和稳定 revision。
    """
    runtime = MagicMock()
    runtime.get.return_value = "gpt-test"
    system = MagicMock()
    service = settings_module.SystemSettingsService(runtime, system, AsyncMock())

    result = service.describe(setting_key="LLM_MODEL")

    assert result["setting_key"] == "LLM_MODEL"
    assert result["value"] == "gpt-test"
    assert result["revision"].startswith("sha256:")
    assert result["definition"]["value_schema"]["type"] == "string"
    assert result["definition"]["persistence"] == "app.env"


def test_structured_sensitive_settings_preserve_non_secret_match_fields() -> None:
    """
    复杂敏感配置只隐藏凭据字段，保留名称和类型供 Agent 定位条目。
    """
    spec = ALL_SETTING_SPECS[SystemConfigKey.Notifications.value]
    redacted = settings_module.redact_setting_value(
        spec,
        [{"name": "telegram-main", "type": "telegram", "config": {"token": "secret"}}],
    )
    assert redacted[0]["name"] == "telegram-main"
    assert redacted[0]["type"] == "telegram"
    assert redacted[0]["config"]["token"] == "***"


@pytest.mark.parametrize("key,mode", [
    (SystemConfigKey.Notifications, "dedicated_operation"),
    (SystemConfigKey.ChannelSettings, "internal_state"),
    (SystemConfigKey.MediaServerUserCredentials, "internal_state"),
])
def test_channel_and_media_credentials_keep_dedicated_write_boundaries(key, mode) -> None:
    """
    同步上游媒体凭据合同后，旧通知和新渠道资源仍不能通过通用设置入口改写。
    """
    spec = ALL_SETTING_SPECS[key.value]
    assert spec.apply_mode == mode
    assert spec.generic_write_allowed is False
    assert spec.update_operations == ()
    assert spec.sensitive is True


@pytest.mark.asyncio
async def test_settings_update_rejects_managed_and_internal_generic_writes(monkeypatch) -> None:
    """
    通用写入口必须拒绝专用 operation 和内部状态设置。
    """
    runtime = MagicMock()
    system = MagicMock()
    publish = AsyncMock()
    monkeypatch.setattr(settings_module, "plugin_system_config_mutation", lambda _key: nullcontext())
    service = settings_module.SystemSettingsService(runtime, system, publish)

    with pytest.raises(ValueError, match="禁止通用写入"):
        await service.update(
            setting_key=SystemConfigKey.CustomFilterRules.value,
            value=[],
        )
    with pytest.raises(ValueError, match="内部状态"):
        await service.update(
            setting_key=SystemConfigKey.AIAgentConfig.value,
            value={},
        )
    with pytest.raises(ValueError, match="系统设置项 .*不存在"):
        await service.update(setting_key="UnregisteredChannelSetting", value=True)
    with pytest.raises(ValueError, match="内部状态"):
        await service.update(
            setting_key=SystemConfigKey.NativePasskeyInstanceUrls.value,
            value=["https://unconfirmed.example"],
        )
    runtime.update.assert_not_called()
    system.async_set_with_normalized_value.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_settings_revision_is_optional_but_protects_conditional_writes(monkeypatch) -> None:
    """
    旧调用可省略 revision，新调用提供旧 revision 时必须拒绝并发覆盖。
    """
    runtime = MagicMock()
    state = {"value": "old"}
    runtime.get.side_effect = lambda _key: state["value"]

    def update(_key, value):
        """
        更新测试中的运行时设置快照。
        """
        state["value"] = value
        return True, "updated"

    runtime.update.side_effect = update
    system = MagicMock()
    publish = AsyncMock()
    monkeypatch.setattr(settings_module, "plugin_system_config_mutation", lambda _key: nullcontext())
    service = settings_module.SystemSettingsService(runtime, system, publish)

    legacy = await service.update(setting_key="LLM_MODEL", value="legacy")
    assert legacy["changed"] is True
    revision = legacy["revision"]

    success = await service.update(
        setting_key="LLM_MODEL",
        value="next",
        expected_revision=revision,
    )
    assert success["saved_value"] == "next"

    with pytest.raises(settings_module.SystemSettingConflictError, match="expected_revision"):
        await service.update(
            setting_key="LLM_MODEL",
            value="stale",
            expected_revision=revision,
        )
    assert state["value"] == "next"


@pytest.mark.asyncio
async def test_settings_update_recovers_unhealthy_modules_when_system_config_unchanged(
    monkeypatch,
) -> None:
    """
    新设置写入接口在系统配置值未变化时应调用定向模块恢复，不触发全量配置变更广播。
    """
    from app.application.configuration import SystemConfigWriteResult

    runtime = MagicMock()
    system = MagicMock()
    current_value = [{"name": "qb", "type": "qbittorrent", "enabled": True, "config": {}}]
    system.get.return_value = current_value
    system.async_set_with_normalized_value = AsyncMock(
        return_value=SystemConfigWriteResult(changed=None, normalized_value=current_value)
    )
    publish = AsyncMock()
    recover = AsyncMock()
    monkeypatch.setattr(settings_module, "plugin_system_config_mutation", lambda _key: nullcontext())
    service = settings_module.SystemSettingsService(
        runtime,
        system,
        publish,
        recover_unhealthy_modules=recover,
    )

    result = await service.update(
        setting_key=SystemConfigKey.Downloaders.value,
        value=current_value,
    )

    assert result["changed"] is False
    publish.assert_not_awaited()
    recover.assert_awaited_once_with(SystemConfigKey.Downloaders.value)


def test_setting_key_resolution_accepts_enum_names_and_values() -> None:
    """
    设置解析应同时支持 SystemConfigKey 的枚举名和值。
    """
    by_name = settings_module.resolve_setting_spec(SystemConfigKey.Downloaders.name)
    by_value = settings_module.resolve_setting_spec(SystemConfigKey.Downloaders.value)
    assert by_name is not None
    assert by_name == by_value
    assert by_name.systemconfig_key is SystemConfigKey.Downloaders


def test_system_setting_operations_expose_the_three_stage_contract() -> None:
    """
    Agent 网关必须公开 list、describe、get 和 update 的固定路由与参数分支。
    """
    assert API_OPERATION_ROUTES["config.system.list"].method == "GET"
    assert API_OPERATION_ROUTES["config.system.list"].path == "/api/v1/system/settings/catalog"
    assert API_OPERATION_ROUTES["config.system.describe"].method == "GET"
    assert API_OPERATION_ROUTES["config.system.describe"].path == "/api/v1/system/settings/describe/{setting_key}"

    schema = MoviePilotApiTool(session_id="contract", user_id="1").get_mcp_input_schema()
    branches = {
        item["properties"]["operation_id"]["const"]: item
        for item in schema["oneOf"]
    }
    assert branches["config.system.list"]["properties"]["query"]["properties"]["limit"]["maximum"] == 500
    assert branches["config.system.describe"]["properties"]["path_params"]["required"] == ["setting_key"]
    update_body_ref = branches["config.system.update"]["properties"]["body"]["$ref"]
    update_body = schema["$defs"][update_body_ref.rsplit("/", 1)[-1]]
    assert "expected_revision" in update_body["properties"]


def test_system_settings_catalog_matches_source_declarations() -> None:
    """
    来源目录必须由生成脚本从源码注释产出；手工修改目录或改注释后未重新生成都会在这里失败。
    """
    assert catalog_generator.OUTPUT_PATH.read_text(encoding="utf-8") == catalog_generator.render_catalog(), (
        "请运行 python scripts/generate_system_settings_catalog.py 重新生成系统设置来源目录"
    )


def test_missing_notification_user_policy_contract_and_legacy_default(monkeypatch):
    """
    系统设置合同保存独立回退策略，旧配置默认管理员，不接受未知策略。
    """
    from pydantic import ValidationError

    from app.application import notification
    from app.schemas.system import NotificationSwitchConf
    from app.schemas.types import MessageType

    spec = ALL_SETTING_SPECS[SystemConfigKey.NotificationSwitchs.value]
    assert validate_setting_value(spec, [{"type": "订阅", "action": "user"}])[0].missing_user == "admin"
    assert validate_setting_value(spec, [{"type": "订阅", "action": "user", "missing_user": "skip"}])[0].missing_user == "skip"
    with pytest.raises((ValueError, ValidationError)):
        validate_setting_value(spec, [{"type": "订阅", "action": "user", "missing_user": "broadcast"}])
    monkeypatch.setattr(notification, "get_service_configs", lambda *_: [NotificationSwitchConf(type="订阅", action="user", missing_user="skip")])
    assert notification.get_notification_missing_user_policy(MessageType.Subscribe) == "skip"
    assert notification.get_notification_switch(MessageType.Subscribe) == "user"
    assert notification.get_notification_missing_user_policy(None) == "admin"
    assert notification.get_notification_missing_user_policy(MessageType.Download) == "admin"


def test_generic_setting_read_hides_channel_credentials_before_storage_access():
    """
    通用配置读取不触达渠道凭据存储，避免专用资源建立后仍有第二个泄露入口。
    """
    runtime, system = MagicMock(), MagicMock()
    system.get.side_effect = AssertionError("不得读取渠道凭据")
    service = settings_module.SystemSettingsService(runtime, system, AsyncMock())
    spec = ALL_SETTING_SPECS[SystemConfigKey.ChannelSettings.value]
    assert service._load(spec) is None
    system.get.assert_not_called()


@pytest.mark.asyncio
async def test_app_resource_search_enable_default_and_user_global_exposure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    APP 资源搜索开关默认开启、立即生效，并通过 `/system/global/user` 下发给客户端。
    """
    from app.api.endpoints.system import get_user_global_setting
    from app.runtime.config import settings

    assert Settings.model_fields["APP_RESOURCE_SEARCH_ENABLE"].default is True
    spec = CORE_SETTING_SPECS["APP_RESOURCE_SEARCH_ENABLE"]
    assert spec.group == "search"
    assert spec.apply_mode == "immediate"

    runtime = MagicMock()
    runtime.system.user_global = AsyncMock(return_value={})

    for enabled in (True, False):
        monkeypatch.setattr(settings, "APP_RESOURCE_SEARCH_ENABLE", enabled)
        response = await get_user_global_setting(current_user=MagicMock(is_superuser=True), runtime=runtime)
        assert response.success is True
        assert response.data["APP_RESOURCE_SEARCH_ENABLE"] is enabled


class _AgentRuntimeSettings:
    """
    只暴露助手相关字段的运行设置替身。
    """

    def __init__(self, admin_only: bool) -> None:
        self.admin_only = admin_only

    def snapshot(self, include):
        data = {key: False for key in include}
        data.update(
            AI_AGENT_ENABLE=True,
            AI_AGENT_ADMIN_ONLY=self.admin_only,
            AI_RECOMMEND_ENABLED=True,
            LLM_SUPPORT_AUDIO_INPUT=True,
            LLM_SUPPORT_AUDIO_OUTPUT=True,
        )
        return data

    def get(self, key, default=None):
        if key == "AI_AGENT_ENABLE":
            return True
        if key == "AI_AGENT_ADMIN_ONLY":
            return self.admin_only
        return default


@pytest.mark.asyncio
async def test_agent_admin_only_gates_user_global_agent_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    AI_AGENT_ADMIN_ONLY 开启时无权限网页用户拿不到助手，超管、管理权限中的智能助手用户和渠道 agent_chat 成员可用。
    """
    from types import SimpleNamespace

    from app.api.endpoints.system import get_user_global_setting

    runtime = MagicMock()
    runtime.system.user_global = AsyncMock(return_value={})
    monkeypatch.setattr(
        "app.api.endpoints.system.get_runtime_settings", lambda: _AgentRuntimeSettings(admin_only=True)
    )
    response = await get_user_global_setting(
        current_user=SimpleNamespace(is_superuser=False, is_active=True), runtime=runtime
    )
    assert response.data["AI_AGENT_ENABLE"] is False
    assert response.data["AI_RECOMMEND_ENABLED"] is False
    assert response.data["LLM_SUPPORT_AUDIO_INPUT"] is False

    for current_user in (
        SimpleNamespace(is_superuser=True, is_active=True),
        SimpleNamespace(
            is_superuser=False, is_active=True, authorization_id="member-1", permissions={"agent_chat": True}
        ),
        SimpleNamespace(
            is_superuser=False, is_active=True, permissions={"manage": True, "features": {"manage.agent": True}}
        ),
    ):
        response = await get_user_global_setting(current_user=current_user, runtime=runtime)
        assert response.data["AI_AGENT_ENABLE"] is True
        assert response.data["AI_RECOMMEND_ENABLED"] is True

    monkeypatch.setattr(
        "app.api.endpoints.system.get_runtime_settings", lambda: _AgentRuntimeSettings(admin_only=False)
    )
    response = await get_user_global_setting(
        current_user=SimpleNamespace(is_superuser=False, is_active=True), runtime=runtime
    )
    assert response.data["AI_AGENT_ENABLE"] is True
    assert response.data["AI_RECOMMEND_ENABLED"] is True


@pytest.mark.asyncio
async def test_app_agent_enable_setting_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    APP 智能助手开关默认开启、立即生效，并通过 `/system/global/user` 下发给三端客户端。
    """
    from app.api.endpoints.system import get_user_global_setting
    from app.runtime.config import settings

    assert Settings.model_fields["APP_AGENT_ENABLE"].default is True
    spec = CORE_SETTING_SPECS["APP_AGENT_ENABLE"]
    assert spec.group == "ai_agent"
    assert spec.apply_mode == "immediate"

    runtime = MagicMock()
    runtime.system.user_global = AsyncMock(return_value={})

    for enabled in (True, False):
        monkeypatch.setattr(settings, "APP_AGENT_ENABLE", enabled)
        response = await get_user_global_setting(current_user=MagicMock(is_superuser=True), runtime=runtime)
        assert response.success is True
        assert response.data["APP_AGENT_ENABLE"] is enabled
