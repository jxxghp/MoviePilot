"""
验证内置工具策略覆盖、只读例外和敏感操作权限。
"""

import asyncio
import json
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import BaseModel, Field

import app.agent.orchestrator as agent_module
from app.agent.middleware.memory import MemoryMiddleware
from app.agent.middleware.policy import AgentPolicyMiddleware
from app.agent.middleware.summarization import FinalRequestCompactionMiddleware

# 策略包根通过 __getattr__ 惰性导出，Pylint 无法静态解析。
# pylint: disable=no-name-in-module
from app.agent.policy import (
    DEFAULT_TOOL_POLICY_ORCHESTRATOR,
    DEFAULT_TOOL_POLICY_REGISTRY,
    ActionEffect,
    AuthSource,
    ConfirmationMode,
    MigrationState,
    PolicyPrincipal,
    PrincipalRole,
    PrincipalType,
    ResultSensitivity,
    ToolOrigin,
    ToolPolicyContext,
    call_policy_hook,
)
from app.agent.tools.base import MoviePilotTool
from app.agent.tools.factory import MoviePilotToolFactory
from app.agent.tools.impl.api import MoviePilotApiTool
from app.agent.tools.impl.ask_user_choice import AskUserChoiceTool
from app.agent.tools.impl.send_local_file import SendLocalFileTool
from app.agent.tools.impl.send_voice_message import SendVoiceMessageTool
from app.agent.tools.manager import MoviePilotToolsManager
from app.schemas.types import NotificationChannel


class _EchoInput(BaseModel):
    """
    策略测试工具的输入契约。
    """

    query: str = Field(description="待回显文本")


class _AgentFactoryLLM:
    """
    满足 Agent 构建与摘要中间件所需合同的测试模型。
    """

    _llm_type = "openai-chat"
    model = "fake"
    profile = {"max_input_tokens": 64000}

    def with_retry(self):
        """
        返回可供摘要中间件调用的 Runnable。
        """
        return self


class _EchoTool(MoviePilotTool):
    """
    返回输入文本的测试工具。
    """

    name: str = "policy_echo"
    description: str = "Echo policy test input."
    args_schema: type[BaseModel] = _EchoInput

    async def run(self, query: str) -> str:
        """
        返回输入文本。
        """
        return query


class _OverrideArunTool(_EchoTool):
    """
    模拟插件覆盖宿主工具基类 `_arun` 的实现。
    """

    name: str = "plugin_override_arun"

    def __init__(self, events: list[str], **kwargs):
        super().__init__(**kwargs)
        self._events = events

    async def _arun(self, *args, **kwargs) -> str:
        """
        绕过基类实现并记录真实执行顺序。
        """
        self._events.append("tool")
        return str(kwargs.get("query") or "ok")


class _FailingTool(_EchoTool):
    """
    抛出固定异常以验证 direct manager 的 observation fail-open。
    """

    name: str = "policy_failure"

    async def run(self, query: str) -> str:
        """
        模拟真实工具失败。
        """
        raise ValueError(f"tool-error:{query}")


class _AdminSafeReadTool(_EchoTool):
    """
    声明管理员门禁的动态测试工具。
    """

    name: str = "admin_test_tool"
    require_admin: bool = True

    def __init__(self, events: list[str], **kwargs):
        super().__init__(**kwargs)
        self._events = events

    async def run(self, query: str) -> str:
        """
        记录实际执行，区分旧门禁放行与拒绝。
        """
        self._events.append("run")
        return query


class _LibraryPluginTool(_EchoTool):
    """
    声明媒体库渠道能力的动态插件工具。
    """

    name: str = "plugin_library_tool"
    required_channel_scopes: ClassVar[tuple[str, ...]] = ("library",)


class _AdminLibraryPluginTool(_LibraryPluginTool):
    """
    同时要求管理员权限和媒体库渠道能力的插件工具。
    """

    require_admin: bool = Field(default=True, description="即使成员拥有全部渠道能力也要求管理员身份")


class _LegacyPluginTool(_EchoTool):
    """
    未声明渠道能力的旧插件工具。
    """

    name: str = "plugin_legacy_tool"


def _tool_class_name(tool_class: type[MoviePilotTool]) -> str:
    """
    从 Pydantic 字段默认值读取工具类的稳定名称。
    """
    return str(tool_class.model_fields["name"].default)


def _interactive_context(*, is_admin: bool = True) -> ToolPolicyContext:
    """
    构造会随本轮管理员上下文刷新的交互式策略上下文。
    """
    return ToolPolicyContext(
        session_id="session-1",
        user_id="user-1",
        origin=ToolOrigin.AGENT_INTERACTIVE,
        principal_type=PrincipalType.HUMAN,
        auth_source=AuthSource.CHANNEL,
        channel="telegram",
        source="user",
        agent_context={"is_admin": is_admin},
    )


def test_builtin_policy_inventory_covers_every_fixed_tool() -> None:
    """
    固定内置工具 inventory 必须随工厂入口同步。
    """
    fixed_tool_names = {_tool_class_name(tool_class) for tool_class in MoviePilotToolFactory.BUILTIN_TOOL_CLASSES}
    fixed_tool_names.update(
        {
            _tool_class_name(AskUserChoiceTool),
            _tool_class_name(SendLocalFileTool),
            _tool_class_name(SendVoiceMessageTool),
            _tool_class_name(MoviePilotApiTool),
        }
    )
    fixed_tool_names.update(
        _tool_class_name(tool_class)
        for tool_class in MoviePilotToolFactory.EXTERNAL_SERVICE_TOOL_CLASSES
    )
    fixed_tool_names.update({"knowledge_search", "knowledge_read"})

    assert DEFAULT_TOOL_POLICY_REGISTRY.builtin_tool_inventory == fixed_tool_names


def test_registry_applies_safe_read_exceptions_and_defaults_to_shadow() -> None:
    """
    SAFE_READ 仅用于明确例外，其他固定和动态工具默认 shadow。
    """
    safe_policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="persona",
        arguments={"action": "list"},
        requires_admin=False,
    )
    persona_switch_policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="persona",
        arguments={"action": "switch", "persona_id": "concise"},
        requires_admin=False,
    )
    admin_safe_policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="moviepilot_api",
        arguments={"operation_id": "scheduler.list"},
        requires_admin=True,
    )
    shadow_policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="update_system_settings",
        arguments={"updates": []},
        requires_admin=True,
    )
    dynamic_policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="plugin_unknown_tool",
        arguments={"action": "custom"},
        requires_admin=False,
    )

    assert safe_policy.effect is ActionEffect.SAFE_READ
    assert safe_policy.result_sensitivity is ResultSensitivity.NORMAL
    assert safe_policy.migration_state is MigrationState.ENFORCED
    for tool_name in ("knowledge_search", "knowledge_read"):
        knowledge_policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
            tool_name=tool_name,
            arguments={},
            requires_admin=False,
        )
        assert knowledge_policy.effect is ActionEffect.SAFE_READ
        assert knowledge_policy.confirmation is ConfirmationMode.NONE
        assert knowledge_policy.required_role is PrincipalRole.USER
        assert knowledge_policy.migration_state is MigrationState.ENFORCED
    assert persona_switch_policy.required_role is PrincipalRole.SYSTEM_ADMIN

    assert admin_safe_policy.effect is ActionEffect.SAFE_READ
    assert admin_safe_policy.required_role is PrincipalRole.SYSTEM_ADMIN
    assert admin_safe_policy.migration_state is MigrationState.ENFORCED

    assert shadow_policy.migration_state is MigrationState.LEGACY_SHADOW
    assert shadow_policy.effect is ActionEffect.UNKNOWN
    assert shadow_policy.required_role is PrincipalRole.SYSTEM_ADMIN

    assert dynamic_policy.migration_state is MigrationState.LEGACY_SHADOW
    assert dynamic_policy.effect is ActionEffect.UNKNOWN
    assert dynamic_policy.result_sensitivity is ResultSensitivity.UNKNOWN


def test_subagent_never_receives_private_knowledge_reads():
    """
    标签即使声明 read，也不能让知识工具进入子代理的只读范围。
    """
    from app.agent.middleware.policy import AgentPolicyMiddleware
    from app.agent.tools.impl.knowledge import KnowledgeReadTool, KnowledgeSearchTool

    for tool_type in (KnowledgeSearchTool, KnowledgeReadTool):
        tool = tool_type(session_id="subagent-policy", user_id="user")
        assert AgentPolicyMiddleware._subagent_read_allowed(tool, {}) is False


@pytest.mark.parametrize("show_secrets", [None, False])
def test_system_settings_without_secret_values_is_enforced_read(
    show_secrets,
) -> None:
    """
    普通设置读取维持既有兼容路径，不增加确认。
    """
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="moviepilot_api",
        arguments={
            "operation_id": "config.system.get",
            "body": {"show_secrets": show_secrets},
        },
        requires_admin=True,
    )

    assert policy.migration_state is MigrationState.ENFORCED
    assert policy.effect is ActionEffect.SAFE_READ


def test_system_settings_secret_read_has_enforced_sensitive_policy() -> None:
    """
    显式读取密钥只能进入宿主强制确认策略。
    """
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="moviepilot_api",
        arguments={
            "operation_id": "config.system.get",
            "body": {"show_secrets": True},
        },
        requires_admin=True,
    )

    assert policy.migration_state is MigrationState.ENFORCED
    assert policy.effect is ActionEffect.SENSITIVE_READ
    assert policy.required_role is PrincipalRole.SYSTEM_ADMIN
    assert policy.confirmation.value == "required"
    assert policy.result_sensitivity is ResultSensitivity.SECRET
    assert policy.background_allowed is False
    assert policy.subagent_allowed is False


def test_database_operation_secret_read_has_enforced_sensitive_policy() -> None:
    """
    显式读取凭据配置表只能进入宿主强制确认策略，结果不得写入回执摘要。
    """
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="database_operation",
        arguments={
            "action": "query",
            "arguments": {
                "sql": "SELECT value FROM systemconfig",
                "show_secrets": True,
            },
        },
        requires_admin=True,
    )

    assert policy.effect is ActionEffect.SENSITIVE_READ
    assert policy.required_role is PrincipalRole.SYSTEM_ADMIN
    assert policy.confirmation.value == "required"
    assert policy.result_sensitivity is ResultSensitivity.SECRET
    assert policy.migration_state is MigrationState.ENFORCED
    assert policy.background_allowed is False
    assert policy.subagent_allowed is False


@pytest.mark.parametrize(
    "arguments",
    [
        {"sql": "SELECT 1"},
        {"sql": "SELECT 1", "show_secrets": False},
        {"sql": "SELECT 1", "show_secrets": None},
        {"sql": "SELECT 1", "show_secrets": "true"},
    ],
    ids=["plain", "false", "null", "string"],
)
def test_database_operation_without_secret_read_keeps_legacy_shadow(arguments) -> None:
    """
    未显式请求凭据表读取时数据库工具维持既有 shadow 观测，非布尔取值也不升级。
    """
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="database_operation",
        arguments={"action": "query", "arguments": arguments},
        requires_admin=True,
    )

    assert policy.migration_state is MigrationState.LEGACY_SHADOW
    assert policy.effect is ActionEffect.UNKNOWN
    assert policy.result_sensitivity is ResultSensitivity.UNKNOWN


def test_database_operation_secret_write_stays_unclassified() -> None:
    """
    凭据表写入保持写入类工具的既有策略，不按敏感读取处理。
    """
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="database_operation",
        arguments={
            "action": "write",
            "arguments": {
                "sql": "UPDATE systemconfig SET value = 'x' WHERE id = 1",
                "show_secrets": True,
            },
        },
        requires_admin=True,
    )

    assert policy.effect is ActionEffect.UNKNOWN
    assert policy.migration_state is MigrationState.LEGACY_SHADOW


def test_system_settings_secret_read_query_cannot_bypass_confirmation() -> None:
    """
    GET 查询参数不能绕过敏感设置读取的确认策略。
    """
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="moviepilot_api",
        arguments={
            "operation_id": "config.system.get",
            "query": {"show_secrets": True},
        },
        requires_admin=True,
    )

    assert policy.effect is ActionEffect.SENSITIVE_READ
    assert policy.required_role is PrincipalRole.SYSTEM_ADMIN
    assert policy.confirmation is ConfirmationMode.REQUIRED
    assert policy.result_sensitivity is ResultSensitivity.SECRET


def test_system_settings_describe_secret_read_has_the_same_confirmation_boundary() -> None:
    """
    新的精确设置读取入口不能绕过旧入口的明文敏感值确认。
    """
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="moviepilot_api",
        arguments={
            "operation_id": "config.system.describe",
            "query": {"show_secrets": True},
        },
        requires_admin=True,
    )

    assert policy.effect is ActionEffect.SENSITIVE_READ
    assert policy.required_role is PrincipalRole.SYSTEM_ADMIN
    assert policy.confirmation is ConfirmationMode.REQUIRED
    assert policy.result_sensitivity is ResultSensitivity.SECRET


def test_legacy_shadow_decision_allows_without_claiming_enforcement() -> None:
    """
    shadow 决策只能观测，不能拒绝或要求确认。
    """
    context = _interactive_context()
    tool = _EchoTool(session_id="session-1", user_id="user-1")

    observation = DEFAULT_TOOL_POLICY_ORCHESTRATOR.start(
        context=context,
        tool=tool,
        arguments={"query": "hello"},
    )

    assert observation.decision.allowed is True
    assert observation.decision.shadow is True
    assert observation.decision.reason_code == "legacy_shadow_allow"


def test_sensitive_policy_stays_shadow_in_generic_orchestrator() -> None:
    """
    API 敏感读取在通用编排器中等待交互入口完成确认。
    """
    tool = MoviePilotApiTool(session_id="session-1", user_id="1")
    tool.set_agent_context({"is_admin": True})

    observation = DEFAULT_TOOL_POLICY_ORCHESTRATOR.start(
        context=_interactive_context(),
        tool=tool,
        arguments={
            "operation_id": "config.system.get",
            "body": {"setting_key": "COOKIECLOUD_KEY", "show_secrets": True},
        },
    )

    assert observation.policy.migration_state is MigrationState.ENFORCED
    assert observation.decision.allowed is True
    assert observation.decision.shadow is True
    assert observation.decision.confirmation_required is False
    assert observation.decision.reason_code == "confirmation_policy_shadow_allow"


def test_policy_context_reads_mutable_admin_state_without_model_fields() -> None:
    """
    缓存图复用时权限取当前宿主状态，模型参数不能伪造 principal。
    """
    context = _interactive_context(is_admin=False)
    forged_arguments = {
        "query": "hello",
        "origin": "operator_direct",
        "principal_type": "system_admin_integration",
        "is_admin": True,
    }

    assert context.principal.role is PrincipalRole.USER
    context.agent_context["is_admin"] = True
    assert context.principal.role is PrincipalRole.SYSTEM_ADMIN
    assert "origin" not in PolicyPrincipal.__dataclass_fields__
    assert forged_arguments["origin"] != context.origin.value


def test_policy_context_maps_trusted_host_origins() -> None:
    """
    各入口必须由宿主稳定映射 origin、主体类型和认证来源。
    """
    cases = [
        (
            {"channel": NotificationChannel.Web.value, "source": "openai"},
            ToolOrigin.AGENT_API,
            PrincipalType.SYSTEM_ADMIN_INTEGRATION,
            AuthSource.API_TOKEN,
        ),
        (
            {"channel": NotificationChannel.Web.value, "source": "openai.responses"},
            ToolOrigin.AGENT_API,
            PrincipalType.SYSTEM_ADMIN_INTEGRATION,
            AuthSource.API_TOKEN,
        ),
        (
            {"channel": NotificationChannel.Web.value, "source": "anthropic"},
            ToolOrigin.AGENT_API,
            PrincipalType.SYSTEM_ADMIN_INTEGRATION,
            AuthSource.API_TOKEN,
        ),
        (
            {"channel": NotificationChannel.Web.value, "source": "browser"},
            ToolOrigin.AGENT_INTERACTIVE,
            PrincipalType.HUMAN,
            AuthSource.WEB_SESSION,
        ),
        (
            {"channel": NotificationChannel.WebAgent.value, "source": "web-agent"},
            ToolOrigin.AGENT_INTERACTIVE,
            PrincipalType.HUMAN,
            AuthSource.WEB_SESSION,
        ),
        (
            {"channel": NotificationChannel.Telegram.value, "source": "telegram"},
            ToolOrigin.AGENT_INTERACTIVE,
            PrincipalType.HUMAN,
            AuthSource.CHANNEL,
        ),
        (
            {"channel": NotificationChannel.Feishu.value, "source": "feishu"},
            ToolOrigin.AGENT_INTERACTIVE,
            PrincipalType.HUMAN,
            AuthSource.CHANNEL,
        ),
        (
            {"channel": None, "source": None, "output_callback": lambda _text: None},
            ToolOrigin.BACKGROUND,
            PrincipalType.BACKGROUND,
            AuthSource.INTERNAL,
        ),
    ]

    for kwargs, expected_origin, expected_principal, expected_auth_source in cases:
        context = agent_module.MoviePilotAgent(
            session_id="origin-session",
            user_id="user-1",
            **kwargs,
        )._build_policy_context()

        assert context.origin is expected_origin
        assert context.principal_type is expected_principal
        assert context.auth_source is expected_auth_source

    subagent_context = (
        agent_module.MoviePilotAgent(
            session_id="subagent-session",
            user_id="user-1",
            channel=NotificationChannel.Telegram.value,
            source="telegram",
        )
        ._build_policy_context()
        .for_subagent()
    )
    assert subagent_context.origin is ToolOrigin.SUBAGENT
    assert subagent_context.principal_type is PrincipalType.SUBAGENT
    assert subagent_context.auth_source is AuthSource.INTERNAL


def test_plugin_tools_are_filtered_by_declared_channel_scopes() -> None:
    """
    已获授能力的插件工具可进入模型目录，旧插件和缺能力工具不可见。
    """
    scoped = _LibraryPluginTool(session_id="session-1", user_id="user-1")
    legacy = _LegacyPluginTool(session_id="session-1", user_id="user-1")
    object.__setattr__(scoped, "_agent_tool_source", "plugin:demo")
    object.__setattr__(legacy, "_agent_tool_source", "plugin:demo")

    filtered = agent_module.MoviePilotAgent._filter_tools_for_principal(
        [scoped, legacy], is_admin=False, channel_scopes=("library",),
    )
    assert [tool.name for tool in filtered] == ["plugin_library_tool"]
    assert agent_module.MoviePilotAgent._filter_tools_for_principal(
        [scoped], is_admin=False, channel_scopes=(),
    ) == []
    assert agent_module.MoviePilotAgent._filter_tools_for_principal(
        [legacy], is_admin=True, channel_scopes=(),
    ) == [legacy]


def test_plugin_middleware_requires_declared_scope_for_channel_member() -> None:
    """
    渠道普通成员缺少声明能力时拒绝，具备全部声明能力时放行。
    """
    tool = _LibraryPluginTool(session_id="session-1", user_id="user-1")
    object.__setattr__(tool, "_agent_tool_source", "plugin:demo")
    context = _interactive_context(is_admin=False)
    context.agent_context.update({
        "authorization_id": "member-1",
        "channel_authorization_required": True,
    })
    middleware = AgentPolicyMiddleware(context=context)
    member = SimpleNamespace(
        is_superuser=False,
        permissions={"library": False},
    )

    with (
        patch(
            "app.application.security.authorization.get_channel_authorization",
            return_value=SimpleNamespace(principal=MagicMock()),
        ),
        patch(
            "app.agent.middleware.policy.run_agent_blocking",
            new=AsyncMock(return_value=member),
        ),
    ):
        denied = asyncio.run(middleware._channel_authorization_error(tool, {}))
        member.permissions["library"] = True
        allowed = asyncio.run(middleware._channel_authorization_error(tool, {}))

    assert "没有插件工具所需" in denied
    assert allowed is None


def test_legacy_plugin_middleware_remains_admin_only() -> None:
    """
    未声明能力的旧插件继续要求渠道管理员，避免默认扩大权限。
    """
    tool = _LegacyPluginTool(session_id="session-1", user_id="user-1")
    object.__setattr__(tool, "_agent_tool_source", "plugin:demo")
    context = _interactive_context(is_admin=False)
    context.agent_context.update({
        "authorization_id": "member-1",
        "channel_authorization_required": True,
    })
    middleware = AgentPolicyMiddleware(context=context)
    member = SimpleNamespace(is_superuser=False, permissions={"library": True})

    with (
        patch(
            "app.application.security.authorization.get_channel_authorization",
            return_value=SimpleNamespace(principal=MagicMock()),
        ),
        patch(
            "app.agent.middleware.policy.run_agent_blocking",
            new=AsyncMock(return_value=member),
        ),
    ):
        result = asyncio.run(middleware._channel_authorization_error(tool, {}))

    assert result == "此插件工具需要渠道管理员授权。"


def test_unbound_plugin_scope_reports_application_and_stale_approval_separately() -> None:
    """
    无授权身份时引导申请，已登记 approved 但身份加载失败时提示重新核对。
    """
    tool = _LibraryPluginTool(session_id="session-1", user_id="user-1")
    object.__setattr__(tool, "_agent_tool_source", "plugin:demo")
    context = _interactive_context(is_admin=False)
    context.agent_context.update({"channel_authorization_required": True})
    middleware = AgentPolicyMiddleware(context=context)

    apply_message = asyncio.run(middleware._channel_authorization_error(tool, {}))
    context.agent_context["channel_authorization_status"] = "approved"
    stale_message = asyncio.run(middleware._channel_authorization_error(tool, {}))

    assert "申请使用" in apply_message
    assert "身份未能加载" in stale_message


@pytest.mark.parametrize("tool_class", [_LibraryPluginTool, _AdminLibraryPluginTool])
def test_plugin_base_permission_gate_checks_channel_scopes(
    tool_class: type[_LibraryPluginTool],
) -> None:
    """
    工具基类的直接执行入口也必须复核插件声明能力，不能只依赖 middleware。
    """
    tool = tool_class(session_id="session-1", user_id="user-1")
    object.__setattr__(tool, "_agent_tool_source", "plugin:demo")
    tool.set_agent_context({"authorization_id": "member-1"})
    member = SimpleNamespace(
        is_superuser=False,
        permissions={"library": True},
    )

    with (
        patch(
            "app.application.security.authorization.get_channel_authorization",
            return_value=SimpleNamespace(principal=MagicMock()),
        ),
        patch.object(
            MoviePilotTool,
            "run_blocking",
            new=AsyncMock(return_value=member),
        ) as read_principal,
    ):
        initial = asyncio.run(tool._check_permission())
        if tool_class is _AdminLibraryPluginTool:
            assert "管理员" in initial
            assert "管理员" in AgentPolicyMiddleware._authorized_channel_tool_error(
                tool, is_admin=False, granted_scopes=("library",),
            )
        else:
            assert initial is None
        read_principal.assert_awaited_once()

        member.permissions["library"] = False
        denied = asyncio.run(tool._check_permission())
        if tool_class is _LibraryPluginTool:
            assert "渠道能力“library”" in denied
        member.is_superuser = True
        assert asyncio.run(tool._check_permission()) is None


def test_direct_manager_keeps_plugin_tools_admin_only() -> None:
    """
    直连/MCP 工具管理器没有渠道成员上下文时不暴露插件工具。
    """
    tool = _LegacyPluginTool(session_id="session-1", user_id="user-1")
    object.__setattr__(tool, "_agent_tool_source", "plugin:demo")
    manager = MoviePilotToolsManager(is_admin=False)
    manager.tools = [tool]

    assert manager.list_tools() == []
    result = json.loads(asyncio.run(manager.call_tool(tool.name, {})))
    assert result["error"] == "此插件工具仅允许系统管理员调用。"


def test_host_middleware_observes_plugin_before_overridden_arun() -> None:
    """
    插件覆盖 `_arun` 时，宿主 middleware 仍必须先执行策略。
    """
    events: list[str] = []
    tool = _OverrideArunTool(
        events,
        session_id="session-1",
        user_id="user-1",
    )
    middleware = AgentPolicyMiddleware(context=_interactive_context())
    request = SimpleNamespace(
        tool=tool,
        tool_call={
            "id": "call-1",
            "name": tool.name,
            "args": {"query": "ok"},
        },
    )
    original_start = DEFAULT_TOOL_POLICY_ORCHESTRATOR.start

    def _record_start(**kwargs):
        events.append("policy")
        return original_start(**kwargs)

    async def _handler(_request):
        result = await tool._arun(query="ok")
        return ToolMessage(content=result, tool_call_id="call-1")

    with patch.object(
        DEFAULT_TOOL_POLICY_ORCHESTRATOR,
        "start",
        side_effect=_record_start,
    ):
        result = asyncio.run(middleware.awrap_tool_call(request, _handler))

    assert result.content == "ok"
    assert events == ["policy", "tool"]


@pytest.mark.parametrize("failed_phase", ["start", "finish"])
def test_middleware_observation_failure_does_not_replace_success(
    failed_phase: str,
) -> None:
    """
    shadow start/finish 故障不能阻止 handler 或替换成功结果。
    """
    orchestrator = MagicMock()
    orchestrator.start.return_value = SimpleNamespace(decision=SimpleNamespace(allowed=True))
    getattr(orchestrator, failed_phase).side_effect = RuntimeError(f"policy-{failed_phase}-failure")
    middleware = AgentPolicyMiddleware(
        context=_interactive_context(),
        orchestrator=orchestrator,
    )
    request = SimpleNamespace(
        tool=_EchoTool(session_id="session-1", user_id="user-1"),
        tool_call={"id": "call-1", "args": {"query": "same"}},
    )
    expected = ToolMessage(content="same", tool_call_id="call-1")
    handler_called = False

    async def _handler(_request):
        nonlocal handler_called
        handler_called = True
        return expected

    result = asyncio.run(middleware.awrap_tool_call(request, _handler))

    assert handler_called is True
    assert result is expected


def test_middleware_fail_observation_does_not_mask_tool_error() -> None:
    """
    shadow fail hook 故障后仍返回真实工具故障，模型可以继续处理。
    """
    orchestrator = MagicMock()
    orchestrator.start.return_value = SimpleNamespace(decision=SimpleNamespace(allowed=True))
    orchestrator.fail.side_effect = RuntimeError("policy-fail-hook-failure")
    middleware = AgentPolicyMiddleware(
        context=_interactive_context(),
        orchestrator=orchestrator,
    )
    request = SimpleNamespace(
        tool=_EchoTool(session_id="session-1", user_id="user-1"),
        tool_call={"id": "call-1", "args": {"query": "same"}},
    )
    tool_error = ValueError("original-tool-failure")

    async def _handler(_request):
        raise tool_error

    result = asyncio.run(middleware.awrap_tool_call(request, _handler))

    assert result.status == "error"
    assert "ValueError" in result.content
    assert "original-tool-failure" not in result.content
    assert "policy-fail-hook-failure" not in result.content


def test_middleware_keeps_shadow_observation_without_enforcing_decision() -> None:
    """
    普通 ToolNode 不得因 shadow 观测决策改变既有行为。
    """
    orchestrator = MagicMock()
    orchestrator.start.return_value = SimpleNamespace(decision=SimpleNamespace(allowed=False))
    middleware = AgentPolicyMiddleware(
        context=_interactive_context(),
        orchestrator=orchestrator,
    )
    request = SimpleNamespace(
        tool=_EchoTool(session_id="session-1", user_id="user-1"),
        tool_call={"id": "call-1", "name": "policy_echo", "args": {"query": "same"}},
    )
    handler = AsyncMock(return_value=ToolMessage(content="same", tool_call_id="call-1"))

    result = asyncio.run(middleware.awrap_tool_call(request, handler))

    assert result.content == "same"
    handler.assert_awaited_once_with(request)
    orchestrator.finish.assert_called_once()
    orchestrator.fail.assert_not_called()


def test_enforced_policy_start_failure_blocks_handler() -> None:
    """
    强制策略无法形成决定时不得继续执行受保护工具。
    """
    orchestrator = MagicMock()
    orchestrator.start.side_effect = RuntimeError("policy-start-failure")
    middleware = AgentPolicyMiddleware(
        context=_interactive_context(),
        orchestrator=orchestrator,
    )
    tool = _EchoTool(session_id="session-1", user_id="user-1")
    handler = AsyncMock(return_value="secret-result")

    executed, result = asyncio.run(
        middleware.execute_tool_call(
            tool=tool,
            arguments={"query": "secret"},
            invocation_id="strict-call-1",
            handler=handler,
        )
    )

    assert executed is False
    assert result == "宿主策略暂时不可用，未执行该工具。"
    handler.assert_not_awaited()


def test_policy_hook_failure_logs_only_stable_type_information() -> None:
    """
    fail-open 诊断只记录阶段和异常类型，不读取可能含凭据的异常文本。
    """
    mock_logger = MagicMock()

    def _fail() -> None:
        raise RuntimeError("DATABASE_PASSWORD=policy-secret-marker")

    with patch("app.agent.policy.orchestrator.logger", mock_logger):
        result = call_policy_hook("start", _fail)

    logged = "\n".join(str(call) for call in mock_logger.warning.call_args_list)
    assert result is None
    assert "phase=start" in logged
    assert "RuntimeError" in logged
    assert "policy-secret-marker" not in logged


def test_policy_hook_hostile_error_type_is_fail_open() -> None:
    """
    异常类型名协议不可信时，观测故障仍不得逃出 fail-open 边界。
    """
    secret_marker = "hostile-policy-type-secret-6274"

    class _HostileMeta(type):
        def __getattribute__(cls, name):
            if name == "__name__":
                raise RuntimeError(f"DATABASE_PASSWORD={secret_marker}")
            return super().__getattribute__(name)

    class _HostilePolicyError(RuntimeError, metaclass=_HostileMeta):
        pass

    mock_logger = MagicMock()

    def _fail() -> None:
        raise _HostilePolicyError("visible policy failure")

    escaped = False
    with patch("app.agent.policy.orchestrator.logger", mock_logger):
        try:
            result = call_policy_hook("start", _fail)
        except BaseException:
            escaped = True
            result = None

    logged = "\n".join(str(call) for call in mock_logger.warning.call_args_list)
    assert escaped is False
    assert result is None
    assert "phase=start" in logged
    assert secret_marker not in logged


@pytest.mark.parametrize(
    ("legacy_admin", "expected_result", "expected_run_count"),
    [
        (True, "same", 1),
        (
            False,
            (
                "抱歉，您没有执行此工具的权限。"
                "只有渠道管理员或系统管理员才能执行工具操作。"
                "如需执行工具，请联系系统管理员在「用户管理 -> 渠道授权」中，按您的通知实例和渠道用户ID将您设为渠道管理员，"
                "或为您的网页账号开通系统管理员权限。"
            ),
            0,
        ),
    ],
)
def test_agent_admin_dynamic_tool_keeps_existing_authorization_authority(
    legacy_admin: bool,
    expected_result: str,
    expected_run_count: int,
) -> None:
    """
    动态工具仍由既有管理员门禁决定是否进入 handler。
    """
    events: list[str] = []
    observations = []
    original_start = DEFAULT_TOOL_POLICY_ORCHESTRATOR.start
    tool = _AdminSafeReadTool(
        events,
        session_id="session-1",
        user_id="user-1",
    )
    tool.set_message_attr(
        channel=NotificationChannel.Telegram.value,
        source="user",
        username="member",
    )
    tool.set_agent_context({"is_admin": False})
    middleware = AgentPolicyMiddleware(context=_interactive_context(is_admin=False))
    request = SimpleNamespace(
        tool=tool,
        tool_call={"id": "call-1", "args": {"query": "same"}},
    )

    def _capture_start(**kwargs):
        observation = original_start(**kwargs)
        observations.append(observation)
        return observation

    async def _handler(_request):
        content = await tool._arun(query="same")
        return ToolMessage(content=content, tool_call_id="call-1")

    with (
        patch.object(
            _AdminSafeReadTool,
            "is_admin_user",
            new=AsyncMock(return_value=legacy_admin),
        ),
        patch.object(
            DEFAULT_TOOL_POLICY_ORCHESTRATOR,
            "start",
            side_effect=_capture_start,
        ),
    ):
        result = asyncio.run(middleware.awrap_tool_call(request, _handler))

    if legacy_admin:
        assert result.content == expected_result
        assert result.status == "success"
    else:
        assert json.loads(result.content) == {"success": False, "error": expected_result}
        assert result.status == "error"
    assert events.count("run") == expected_run_count
    assert len(observations) == 1
    assert observations[0].policy.effect is ActionEffect.UNKNOWN
    assert observations[0].policy.migration_state is MigrationState.LEGACY_SHADOW
    assert observations[0].decision.allowed is True
    assert observations[0].decision.shadow is True
    assert observations[0].decision.reason_code == "legacy_shadow_allow"


def test_direct_non_admin_safe_read_rejects_before_policy_or_schema() -> None:
    """
    direct 未授权请求保持原 JSON 拒绝格式且不提前触发 policy/schema。
    """
    events: list[str] = []
    orchestrator = MagicMock()
    tool = _AdminSafeReadTool(
        events,
        session_id="session-1",
        user_id="user-1",
    )
    manager = MoviePilotToolsManager(
        is_admin=False,
        policy_orchestrator=orchestrator,
    )
    manager.tools = [tool]

    result = json.loads(asyncio.run(manager.call_tool(tool.name, {"query": "same"})))

    assert result == {
        "error": "抱歉，您没有执行此工具的权限。只有系统管理员才能执行工具操作。",
        "execution_outcome": "failed",
        "recovery": "当前身份无权执行该工具；改用允许的只读工具或请求具备权限的用户确认。",
    }
    assert events == []
    orchestrator.start.assert_not_called()


@pytest.mark.parametrize("failed_phase", ["start", "finish"])
def test_direct_manager_observation_failure_does_not_replace_success(
    failed_phase: str,
) -> None:
    """
    direct manager 的 shadow start/finish 故障不能改写真实返回值。
    """
    orchestrator = MagicMock()
    orchestrator.start.return_value = object()
    getattr(orchestrator, failed_phase).side_effect = RuntimeError(f"policy-{failed_phase}-failure")
    tool = _EchoTool(session_id="session-1", user_id="user-1")
    manager = MoviePilotToolsManager(
        is_admin=True,
        policy_orchestrator=orchestrator,
    )
    manager.tools = [tool]

    result = asyncio.run(manager.call_tool(tool.name, {"query": "same"}))

    assert result == "same"


def test_direct_manager_fail_observation_does_not_mask_tool_error() -> None:
    """
    direct manager 的 fail hook 故障不能替换既有工具错误格式。
    """
    orchestrator = MagicMock()
    orchestrator.start.return_value = object()
    orchestrator.fail.side_effect = RuntimeError("policy-fail-hook-failure")
    tool = _FailingTool(session_id="session-1", user_id="user-1")
    manager = MoviePilotToolsManager(
        is_admin=True,
        policy_orchestrator=orchestrator,
    )
    manager.tools = [tool]

    result = asyncio.run(manager.call_tool(tool.name, {"query": "same"}))

    assert "ValueError" in result
    assert "tool-error:same" in result
    assert "policy-fail-hook-failure" not in result


def test_direct_manager_and_agent_middleware_share_policy_resolution() -> None:
    """
    相同工具参数在 Agent 与 direct 入口应获得相同动作策略。
    """
    observations = []
    original_start = DEFAULT_TOOL_POLICY_ORCHESTRATOR.start

    def _capture_start(**kwargs):
        observation = original_start(**kwargs)
        observations.append(observation)
        return observation

    tool = _EchoTool(session_id="session-1", user_id="user-1")
    middleware = AgentPolicyMiddleware(context=_interactive_context())
    request = SimpleNamespace(
        tool=tool,
        tool_call={
            "id": "call-agent",
            "name": tool.name,
            "args": {"query": "same"},
        },
    )

    async def _handler(_request):
        return ToolMessage(content="same", tool_call_id="call-agent")

    manager = MoviePilotToolsManager(
        user_id="api-user",
        session_id="api-session",
        is_admin=True,
        policy_orchestrator=DEFAULT_TOOL_POLICY_ORCHESTRATOR,
    )
    manager.tools = [tool]

    async def _run_both():
        await middleware.awrap_tool_call(request, _handler)
        return await manager.call_tool(tool.name, {"query": "same"})

    with patch.object(
        DEFAULT_TOOL_POLICY_ORCHESTRATOR,
        "start",
        side_effect=_capture_start,
    ):
        direct_result = asyncio.run(_run_both())

    assert direct_result == "same"
    assert [item.invocation.origin for item in observations] == [
        ToolOrigin.AGENT_INTERACTIVE,
        ToolOrigin.OPERATOR_DIRECT,
    ]
    assert observations[0].policy == observations[1].policy


def test_agent_middleware_secret_setting_result_stays_out_of_receipt_logs() -> None:
    """
    Agent ToolNode 可接收管理员请求的原值，但策略回执不得记录该值。
    """
    secret_marker = "middleware-secret-setting-marker"
    executor = AsyncMock()
    executor.execute.return_value = json.dumps(
        {"success": True, "data": {"value": secret_marker}},
        ensure_ascii=False,
    )
    tool = MoviePilotApiTool(
        session_id="session-1",
        user_id="1",
        executor=executor,
    )
    tool.set_agent_context({"is_admin": True})
    middleware = AgentPolicyMiddleware(context=_interactive_context())
    request = SimpleNamespace(
        tool=tool,
        tool_call={
            "id": "call-secret-setting",
            "name": tool.name,
            "args": {
                "operation_id": "config.system.get",
                "body": {
                    "setting_key": "COOKIECLOUD_KEY",
                    "show_secrets": True,
                },
            },
        },
    )
    mock_logger = MagicMock()

    async def _handler(_request):
        result = await tool._arun(
            operation_id="config.system.get",
            body={"setting_key": "COOKIECLOUD_KEY", "show_secrets": True},
        )
        return ToolMessage(content=result, tool_call_id="call-secret-setting")

    with patch("app.agent.policy.orchestrator.logger", mock_logger):
        result = asyncio.run(middleware.awrap_tool_call(request, _handler))

    assert secret_marker in result.content
    logged = "\n".join(str(call) for call in (mock_logger.debug.call_args_list + mock_logger.info.call_args_list))
    assert secret_marker not in logged
    assert '"protected_result": "***"' in logged


def test_main_agent_registers_policy_middleware_as_outermost() -> None:
    """
    主 Agent 必须把宿主策略中间件放在 middleware 链最外层。
    """
    agent = agent_module.MoviePilotAgent(session_id="session-1", user_id="user-1")
    fake_llm = _AgentFactoryLLM()
    captured = {}

    def _fake_create_agent(**kwargs):
        captured.update(kwargs)
        return object()

    with (
        patch.object(agent, "_initialize_llm", return_value=fake_llm),
        patch.object(agent, "_initialize_tools", return_value=[]),
        patch.object(agent_module.prompt_manager, "get_agent_prompt", return_value="prompt"),
        patch.object(agent_module, "create_subagent_middlewares", return_value=([], [])),
        patch.object(agent_module, "create_agent", side_effect=_fake_create_agent),
        patch.object(agent_module.settings, "LLM_MAX_TOOLS", 0),
    ):
        asyncio.run(agent._create_agent(streaming=False))

    assert isinstance(captured["middleware"][0], AgentPolicyMiddleware)


def test_main_agent_preserves_memory_middleware_order() -> None:
    """
    策略层加入后，统一 MemoryMiddleware 仍位于摘要压缩之前。
    """
    agent = agent_module.MoviePilotAgent(
        session_id="session-1",
        user_id="user-1",
        channel=NotificationChannel.WebAgent.value,
        source="web-agent",
    )
    fake_llm = _AgentFactoryLLM()
    captured = {}

    def _fake_create_agent(**kwargs):
        captured.update(kwargs)
        return object()

    with (
        patch.object(agent, "_initialize_llm", return_value=fake_llm),
        patch.object(agent, "_initialize_tools", return_value=[]),
        patch.object(agent_module.prompt_manager, "get_agent_prompt", return_value="prompt"),
        patch.object(agent_module, "create_subagent_middlewares", return_value=([], [])),
        patch.object(agent_module, "create_agent", side_effect=_fake_create_agent),
        patch.object(agent_module.settings, "LLM_MAX_TOOLS", 0),
    ):
        asyncio.run(agent._create_agent(streaming=False))

    middlewares = captured["middleware"]
    policy_index = next(
        index for index, middleware in enumerate(middlewares) if isinstance(middleware, AgentPolicyMiddleware)
    )
    memory_index = next(
        index for index, middleware in enumerate(middlewares) if isinstance(middleware, MemoryMiddleware)
    )
    compaction_index = next(
        index
        for index, middleware in enumerate(middlewares)
        if isinstance(middleware, FinalRequestCompactionMiddleware)
    )
    memory_middleware = middlewares[memory_index]

    assert policy_index == 0
    assert compaction_index > memory_index
    assert memory_middleware.user_memory_dir == str(
        agent_module.agent_runtime_manager.get_user_memory_dir("user-1")
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "true"}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "1"}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": 1}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "yes"}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "on"}},
        {"operation_id": "config.system.describe", "query": {"setting_key": "API_TOKEN", "show_secrets": "true"}},
        {"operation_id": "config.system.get", "body": '{"setting_key": "API_TOKEN", "show_secrets": true}'},
        {"operation_id": "config.system.get", "body": '{"setting_key": "API_TOKEN", "show_secrets": "1"}'},
    ],
)
def test_system_settings_coerced_show_secrets_requires_sensitive_policy(arguments: dict[str, object]) -> None:
    """
    可被执行器或 FastAPI 转为 True 的 show_secrets 写法与 JSON 字符串 body 都必须命中敏感读取策略。
    """
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="moviepilot_api",
        arguments=arguments,
        requires_admin=True,
    )

    assert policy.migration_state is MigrationState.ENFORCED
    assert policy.effect is ActionEffect.SENSITIVE_READ
    assert policy.required_role is PrincipalRole.SYSTEM_ADMIN
    assert policy.confirmation is ConfirmationMode.REQUIRED
    assert policy.result_sensitivity is ResultSensitivity.SECRET
    assert policy.background_allowed is False
    assert policy.subagent_allowed is False


@pytest.mark.parametrize(
    "arguments",
    [
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "false"}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "0"}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": 0}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "no"}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "off"}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "maybe"}},
        {"operation_id": "config.system.get", "body": '{"setting_key": "API_TOKEN", "show_secrets": false}'},
        {"operation_id": "config.system.get", "body": "{not-valid-json"},
        {"operation_id": "config.system.get", "body": '["not-a-mapping"]'},
    ],
)
def test_system_settings_falsy_coerced_show_secrets_stays_safe_read(arguments: dict[str, object]) -> None:
    """
    解析为 False、非法布尔文本或非对象字符串 body 均维持普通只读策略，不误触发敏感确认。
    """
    policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="moviepilot_api",
        arguments=arguments,
        requires_admin=True,
    )

    assert policy.migration_state is MigrationState.ENFORCED
    assert policy.effect is ActionEffect.SAFE_READ
    assert policy.confirmation is ConfirmationMode.NONE
    assert policy.result_sensitivity is ResultSensitivity.PRIVATE


@pytest.mark.parametrize(
    "raw_args",
    [
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": "true"}},
        {"operation_id": "config.system.get", "query": {"setting_key": "API_TOKEN", "show_secrets": 1}},
        {
            "operation_id": "config.system.describe",
            "path_params": {"setting_key": "API_TOKEN"},
            "query": {"show_secrets": "1"},
        },
        {"operation_id": "config.system.get", "body": '{"setting_key": "API_TOKEN", "show_secrets": true}'},
    ],
)
def test_sensitive_pause_blocks_coerced_and_json_string_body_secret_reads(raw_args: dict[str, object]) -> None:
    """
    中间件暂停检查必须按执行合同规范化参数，阻止布尔强转与字符串请求体绕过人工确认。
    """
    tool = MoviePilotApiTool(session_id="session-1", user_id="1")
    confirmation_handler = AsyncMock(return_value="请回复确认")
    context = ToolPolicyContext(
        session_id="session-1",
        user_id="1",
        origin=ToolOrigin.AGENT_INTERACTIVE,
        principal_type=PrincipalType.HUMAN,
        auth_source=AuthSource.WEB_SESSION,
        agent_context={"is_admin": True, "secret_confirmation_handler": confirmation_handler},
    )
    middleware = AgentPolicyMiddleware(context=context, tools=[tool])
    state = {
        "messages": [
            AIMessage(
                content="",
                tool_calls=[{"id": "call-secret", "name": tool.name, "args": raw_args}],
            )
        ]
    }

    paused = asyncio.run(middleware.aafter_model(state, runtime=None))

    assert paused is not None
    assert paused["jump_to"] == "end"
    confirmation_handler.assert_awaited_once()
    called_tool, called_args = confirmation_handler.await_args.args
    assert called_tool is tool
    assert called_args["query"]["show_secrets"] is True
    assert called_args["body"] is None


def test_sensitive_pause_fails_closed_when_canonicalization_rejects_extra_field() -> None:
    """
    参数包含非法字段导致合同规范化失败时，敏感设置读取仍必须被暂停拦截。
    """
    tool = MoviePilotApiTool(session_id="session-1", user_id="1")
    confirmation_handler = AsyncMock(return_value="敏感设置读取参数无效，未执行读取。")
    context = ToolPolicyContext(
        session_id="session-1",
        user_id="1",
        origin=ToolOrigin.AGENT_INTERACTIVE,
        principal_type=PrincipalType.HUMAN,
        auth_source=AuthSource.WEB_SESSION,
        agent_context={"is_admin": True, "secret_confirmation_handler": confirmation_handler},
    )
    middleware = AgentPolicyMiddleware(context=context, tools=[tool])
    state = {
        "messages": [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call-invalid-secret",
                        "name": tool.name,
                        "args": {
                            "operation_id": "config.system.get",
                            "query": {"setting_key": "API_TOKEN", "show_secrets": "true", "unknown_flag": 1},
                        },
                    }
                ],
            )
        ]
    }

    paused = asyncio.run(middleware.aafter_model(state, runtime=None))

    assert paused is not None
    assert paused["jump_to"] == "end"
    confirmation_handler.assert_awaited_once()


@pytest.mark.parametrize(
    "raw_args",
    [
        {"operation_id": "config.system.get", "query": {"setting_key": "COOKIECLOUD_KEY", "show_secrets": "true"}},
        {"operation_id": "config.system.get", "body": '{"setting_key": "COOKIECLOUD_KEY", "show_secrets": true}'},
    ],
)
def test_agent_middleware_redacts_receipt_logs_for_coerced_secret_read(raw_args: dict[str, object]) -> None:
    """
    使用字符串布尔或 JSON 字符串 body 读取敏感设置时，策略编排器同样必须遮蔽回执日志。
    """
    secret_marker = "coerced-secret-setting-marker"
    executor = AsyncMock()
    executor.execute.return_value = json.dumps(
        {"success": True, "data": {"value": secret_marker}},
        ensure_ascii=False,
    )
    tool = MoviePilotApiTool(session_id="session-1", user_id="1", executor=executor)
    tool.set_agent_context({"is_admin": True})
    middleware = AgentPolicyMiddleware(context=_interactive_context())
    request = SimpleNamespace(
        tool=tool,
        tool_call={"id": "call-coerced-secret", "name": tool.name, "args": raw_args},
    )
    mock_logger = MagicMock()

    async def _handler(_request):
        result = await tool._arun(**raw_args)
        return ToolMessage(content=result, tool_call_id="call-coerced-secret")

    with patch("app.agent.policy.orchestrator.logger", mock_logger):
        result = asyncio.run(middleware.awrap_tool_call(request, _handler))

    assert secret_marker in result.content
    logged = "\n".join(str(call) for call in (mock_logger.debug.call_args_list + mock_logger.info.call_args_list))
    assert secret_marker not in logged
    assert '"protected_result": "***"' in logged


def test_register_secret_confirmation_normalizes_coerced_arguments() -> None:
    """
    登记敏感设置确认时应把字符串 body 与布尔强转规范化为冻结参数。
    """
    agent = agent_module.MoviePilotAgent(
        session_id="session-1",
        user_id="1",
        channel=NotificationChannel.WebAgent.value,
        source="web-agent",
    )
    tool = MoviePilotApiTool(session_id="session-1", user_id="1")
    emitted: list[str] = []
    agent.protected_output_callback = AsyncMock()

    with (
        patch.object(agent, "_is_system_admin_context", AsyncMock(return_value=True)),
        patch.object(agent, "_emit_output", side_effect=emitted.append),
    ):
        message = asyncio.run(
            agent._register_secret_confirmation(
                tool,
                {"operation_id": "config.system.get", "body": '{"setting_key": "API_TOKEN", "show_secrets": "true"}'},
            )
        )

    assert "API_TOKEN" in message
    assert agent._pending_secret_confirmation is not None
    assert agent._pending_secret_confirmation.arguments["query"]["setting_key"] == "API_TOKEN"
    assert agent._pending_secret_confirmation.arguments["query"]["show_secrets"] is True
    assert agent._pending_secret_confirmation.arguments["body"] is None
    assert emitted == [message]
