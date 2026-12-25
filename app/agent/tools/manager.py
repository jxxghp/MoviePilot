"""
面向 HTTP API 管理工具目录、参数兼容转换和受策略约束的执行。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast

from app.agent.terminal.ownership import (
    TerminalScope,
    bind_terminal_scope,
    close_terminal_scope,
    current_terminal_scope,
)
from app.runtime.log import logger

if TYPE_CHECKING:
    from app.agent.policy.contracts import (
        ActionEffect,
        ExecutionOutcome,
        PolicyObservation,
        ToolPolicyContext,
    )
    from app.agent.policy.orchestrator import AgentToolPolicyOrchestrator
    from app.agent.tools.catalog import ToolCatalogSnapshot
    from app.application.agent import AgentDataContext
    from app.application.invocation import InvocationClaim, InvocationFinalStatus

_INVOCATION_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_KNOWN_READ_ONLY_TOOLS = frozenset({"read_log", "query_doctor_report", "knowledge_search", "knowledge_read"})


def _resolve_invocation_tool_name(tool_name: str, arguments: Mapping[str, Any]) -> str:
    """
    为持久化写调用回执生成满足 ``agentinvocation`` 约束的稳定工具名称。

    对 ``moviepilot_api`` 自动附加 ``operation_id``（如 ``moviepilot_api:subscription.add``），
    便于直接从 ``agentinvocation`` 区分具体业务写入操作。

    :param tool_name: 工具目录中的原始工具名
    :param arguments: 规范化后的调用参数
    :return: 满足字符集与长度上限的工具名
    """
    candidate = tool_name
    if tool_name == "moviepilot_api":
        operation_id = str(arguments.get("operation_id") or "").strip()
        if operation_id:
            detailed = f"{tool_name}:{operation_id}"
            if _INVOCATION_TOOL_NAME_RE.fullmatch(detailed):
                return detailed
    if _INVOCATION_TOOL_NAME_RE.fullmatch(candidate):
        return candidate
    cleaned = re.sub(r"[^A-Za-z0-9_.:-]+", "_", candidate).strip("_")[:128]
    return cleaned or "unknown_tool"


def _arguments_digest(arguments: Mapping[str, Any]) -> str:
    """
    计算规范化参数的稳定 SHA-256 指纹，不将原始参数明文写入持久回执表。

    :param arguments: 规范化后的调用参数
    :return: 64 位小写十六进制 SHA-256 摘要
    """
    encoded = json.dumps(dict(arguments), ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _is_write_effect(tool_name: str, effect: ActionEffect) -> bool:
    """
    判断当前工具与策略副作用是否属于需要落库回执的写操作或非只读调用。

    :param tool_name: 工具名称
    :param effect: 策略注册表解析出的操作副作用类别
    :return: 非只读调用返回 True
    """
    if tool_name in _KNOWN_READ_ONLY_TOOLS:
        return False
    return effect.value not in {"safe_read", "sensitive_read"}


def _to_invocation_final_status(outcome: Optional[ExecutionOutcome]) -> InvocationFinalStatus:
    """
    把策略执行结果枚举映射为 ``agentinvocation`` 允许的终态字面量。

    :param outcome: 策略回执计算出的执行结果枚举
    :return: ``succeeded``、``pending``、``unknown`` 或 ``failed``
    """
    if outcome is None:
        return "failed"
    if outcome.value == "succeeded":
        return "succeeded"
    if outcome.value == "pending":
        return "pending"
    if outcome.value == "unknown":
        return "unknown"
    return "failed"


class ToolDefinition:
    """
    工具定义
    """

    def __init__(self, name: str, description: str, input_schema: Dict[str, Any]):
        """
        保存严格工具目录对外展示的名称、说明和参数合同。
        """
        self.name = name
        self.description = description
        self.input_schema = input_schema


class MoviePilotToolsManager:
    """
    MoviePilot工具管理器（用于HTTP API）
    """

    def __init__(
        self,
        user_id: str = "api_user",
        session_id: Optional[str] = None,
        is_admin: bool = True,
        policy_orchestrator: Optional[AgentToolPolicyOrchestrator] = None,
        data: Optional[AgentDataContext] = None,
    ):
        """
        初始化面向 HTTP API 的工具目录和终端所有权。

        :param user_id: 可信入口解析的用户标识，默认 api_user
        :param session_id: 工具会话标识；None 时生成独立随机标识
        :param is_admin: 入口确认的管理员身份，默认 True
        :param policy_orchestrator: 工具策略编排器；None 时延迟取得运行时策略
        :param data: 组合根注入的数据上下文；未注入时为 None
        """
        self.user_id = user_id
        self.session_id = session_id if session_id is not None else uuid.uuid4().hex
        self._terminal_scope = TerminalScope(user_id=user_id, task_id=self.session_id, kind="operator")
        self.is_admin = is_admin
        self.policy_orchestrator = policy_orchestrator
        self._data = data
        self._policy_context: Optional[ToolPolicyContext] = None
        self.tools: List[Any] = []
        self.catalog: Optional[ToolCatalogSnapshot] = None
        self._tools_lock = threading.Lock()
        self._plugin_agent_tools_revision = -1
        self._catalog_materialized = False
        self._catalog_managed_by_factory = False

    def _invalidate_catalog_locked(self) -> None:
        """
        在持有工具锁时清除由旧数据上下文构造的目录快照。
        """
        self.tools = []
        self.catalog = None
        self._plugin_agent_tools_revision = -1
        self._catalog_materialized = False
        self._catalog_managed_by_factory = False

    def set_data_context(self, data: AgentDataContext) -> None:
        """
        绑定组合根上下文，并使工厂拥有的旧工具快照原子失效。
        """
        with self._tools_lock:
            if self._data is data:
                return
            if self._catalog_materialized and not self._catalog_managed_by_factory:
                raise RuntimeError("调用方工具目录已物化，不能替换数据上下文")
            self._data = data
            self._invalidate_catalog_locked()

    def reset_data_context(self) -> None:
        """
        撤销当前 lifespan 数据上下文，并清除引用旧仓储的工具快照。
        """
        with self._tools_lock:
            self._data = None
            self._invalidate_catalog_locked()

    @staticmethod
    def _summarize_error(error: Exception) -> str:
        """
        仅在错误路径加载策略脱敏器，保持默认导入轻量。
        """
        from app.agent.policy.sanitizer import summarize_error

        return summarize_error(error)

    def _load_tools_locked(self) -> None:
        """
        在 manager 锁内加载所有 MoviePilot 工具。

        工厂负责插件 revision 前后稳定窗口；manager 只发布完整快照，避免
        并发调用观察到一半刷新后的工具列表。
        """
        from app.agent.loader import get_tool_factory

        try:
            catalog = get_tool_factory().create_catalog(
                session_id=self.session_id,
                user_id=self.user_id,
                channel=None,
                source="api",
                username="API Client",
                stream_handler=None,
                agent_context={"is_admin": self.is_admin},
                include_external_service_tools=True,
                data=self._data,
            )
            self.catalog = catalog
            self.tools = catalog.tools
            self._plugin_agent_tools_revision = catalog.plugin_revision
            self._catalog_materialized = True
            self._catalog_managed_by_factory = True
            logger.info(f"成功加载 {len(self.tools)} 个工具")
        except Exception as e:
            logger.error(f"加载工具失败: {self._summarize_error(e)}")
            self.tools = []
            self.catalog = None
            self._plugin_agent_tools_revision = -1
            self._catalog_materialized = False
            self._catalog_managed_by_factory = False
            from app.agent.tools.catalog import ToolCatalogError

            if isinstance(e, ToolCatalogError):
                raise

    def _load_tools(self) -> None:
        """
        显式刷新工具目录，并保证外部调用原子发布完整快照。
        """
        with self._tools_lock:
            self._load_tools_locked()

    def _ensure_tools_current(self) -> None:
        """
        首次使用时加载目录，并在插件注册表变化后惰性刷新工具实例。
        """
        # 调用方可能显式注入工具实例；这些实例仍由调用方拥有，manager 不应
        # 在第一次查询时用全量目录覆盖它们。
        if not self._catalog_materialized and self.tools:
            self._catalog_materialized = True
            return

        if self._catalog_materialized and not self._catalog_managed_by_factory:
            return

        if not self._catalog_materialized:
            with self._tools_lock:
                if not self._catalog_materialized:
                    self._load_tools_locked()
            return

        from app.application.plugin.runtime import get_plugin_manager

        plugin_manager = get_plugin_manager()
        if self._plugin_agent_tools_revision == plugin_manager.get_plugin_agent_tools_revision():
            return
        with self._tools_lock:
            if self._plugin_agent_tools_revision == plugin_manager.get_plugin_agent_tools_revision():
                return
            self._load_tools_locked()

    def _ensure_policy_runtime(
        self,
    ) -> tuple[AgentToolPolicyOrchestrator, ToolPolicyContext]:
        """
        返回 direct 入口的策略对象，仅在真实工具调用前完成构造。
        """
        policy_orchestrator = self.policy_orchestrator
        policy_context = self._policy_context
        if policy_orchestrator is not None and policy_context is not None:
            return policy_orchestrator, policy_context

        from app.agent.policy.contracts import (
            AuthSource,
            PrincipalType,
            ToolOrigin,
            ToolPolicyContext,
        )
        from app.agent.policy.orchestrator import DEFAULT_TOOL_POLICY_ORCHESTRATOR

        if policy_orchestrator is None:
            policy_orchestrator = DEFAULT_TOOL_POLICY_ORCHESTRATOR
        if policy_context is None:
            policy_context = ToolPolicyContext(
                session_id=self.session_id,
                user_id=self.user_id,
                origin=ToolOrigin.OPERATOR_DIRECT,
                principal_type=PrincipalType.SYSTEM_ADMIN_INTEGRATION,
                auth_source=AuthSource.API_TOKEN,
                channel=None,
                source="api",
                agent_context={"is_admin": self.is_admin},
            )
        self.policy_orchestrator = policy_orchestrator
        self._policy_context = policy_context
        return policy_orchestrator, policy_context

    def list_tools(self) -> List[ToolDefinition]:
        """
        列出当前身份允许访问的工具定义。

        :return: 包含名称、说明和输入 schema 的工具列表；非管理员不包含管理员工具
        """
        self._ensure_tools_current()
        with self._tools_lock:
            catalog = self._get_strict_catalog_locked()
            tools = catalog.tools if catalog is not None else []
        tools_list = []
        for tool in tools:
            if (
                not self.is_admin
                and (
                    getattr(tool, "_require_admin", False)
                    or self._is_plugin_tool(tool)
                )
            ):
                continue
            # MCP-only 复杂工具可以保留 oneOf、嵌套对象和跨字段约束；普通工具
            # 继续沿用兼容投影，避免一次性改变已有外部合同。
            schema_factory = getattr(tool, "get_mcp_input_schema", None)
            if callable(schema_factory):
                input_schema = schema_factory()
            else:
                args_schema = getattr(tool, "args_schema", None)
                if args_schema:
                    input_schema = self._convert_to_json_schema(args_schema)
                else:
                    input_schema = {"type": "object", "properties": {}, "required": []}

            tools_list.append(
                ToolDefinition(
                    name=tool.name,
                    description=tool.description or "",
                    input_schema=input_schema,
                )
            )

        return tools_list

    def get_tool(self, tool_name: str) -> Optional[Any]:
        """
        按唯一身份获取工具；同名冲突时稳定失败。
        """
        return self.get_strict_tool(tool_name)

    def get_strict_tool(self, tool_name: str) -> Optional[Any]:
        """
        按当前目录唯一身份解析严格调用，重名时稳定失败。
        """
        self._ensure_tools_current()
        with self._tools_lock:
            catalog = self._get_strict_catalog_locked()
            if catalog is None:
                return None
            entry = catalog.resolve_unique(tool_name)
            return entry.tool if entry else None

    def _get_strict_catalog_locked(self) -> Optional[ToolCatalogSnapshot]:
        """
        在 manager 锁内建立并校验唯一、可执行的当前工具目录。
        """
        if self.catalog is None or [id(tool) for tool in self.catalog.tools] != [id(tool) for tool in self.tools]:
            from app.agent.loader import get_tool_factory
            from app.agent.tools.catalog import ToolCatalogSnapshot

            self.catalog = ToolCatalogSnapshot.from_tools(
                self.tools,
                plugin_revision=self._plugin_agent_tools_revision,
                factory_revision=get_tool_factory().catalog_factory_revision(),
            )
        return self.catalog.require_unique() if self.catalog is not None else None

    @staticmethod
    def _resolve_field_schema(field_info: Dict[str, Any]) -> Dict[str, Any]:
        """
        解析字段schema，兼容 Optional[T] 生成的 anyOf 结构
        """
        if field_info.get("type"):
            return field_info

        any_of = field_info.get("anyOf")
        if not any_of:
            return field_info

        for type_option in any_of:
            if type_option.get("type") and type_option["type"] != "null":
                merged = dict(type_option)
                if "description" not in merged and field_info.get("description"):
                    merged["description"] = field_info["description"]
                if "default" not in merged and "default" in field_info:
                    merged["default"] = field_info["default"]
                return merged

        return field_info

    @staticmethod
    def _normalize_scalar_value(field_type: Optional[str], value: Any, key: str) -> Any:
        """
        根据字段类型规范化单个值
        """
        if value is None:
            return None
        if field_type == "integer" and isinstance(value, str):
            try:
                return int(value)
            except (ValueError, TypeError):
                logger.warning(f"无法将参数 {key}='{value}' 转换为整数，返回 None")
                return None
        if field_type == "number" and isinstance(value, str):
            try:
                return float(value)
            except (ValueError, TypeError):
                logger.warning(f"无法将参数 {key}='{value}' 转换为浮点数，返回 None")
                return None
        if field_type == "boolean":
            if isinstance(value, str):
                return value.lower() in ("true", "1", "yes", "on")
            if isinstance(value, (int, float)):
                return value != 0
            if isinstance(value, bool):
                return value
            return True
        return value

    @staticmethod
    def _parse_array_string(value: str, key: str, item_type: str = "string") -> list[object]:
        """
        将逗号分隔的字符串解析为列表，并根据 item_type 转换元素类型
        """
        trimmed = value.strip()
        if not trimmed:
            return []
        return [
            MoviePilotToolsManager._normalize_scalar_value(item_type, item.strip(), key)
            for item in trimmed.split(",")
            if item.strip()
        ]

    @staticmethod
    def _normalize_arguments(tool_instance: Any, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        按工具参数 schema 转换标量和列表输入。

        :param tool_instance: 提供参数模型的工具实例
        :param arguments: 原始调用参数，未声明的键保留原值
        :return: 规范化后的新字典；无法取得 schema 时原样返回原参数
        """
        # 获取工具的参数schema
        args_schema = getattr(tool_instance, "args_schema", None)
        if not args_schema:
            return arguments

        # 获取schema中的字段定义
        try:
            schema = args_schema.model_json_schema()
            properties = schema.get("properties", {})
        except Exception as e:
            logger.warning(f"获取工具schema失败: {MoviePilotToolsManager._summarize_error(e)}")
            return arguments

        # 规范化参数
        normalized = {}
        for key, value in arguments.items():
            if key not in properties:
                # 参数不在schema中，保持原样
                normalized[key] = value
                continue

            field_info = MoviePilotToolsManager._resolve_field_schema(properties[key])
            field_type = field_info.get("type")

            # 数组类型：将字符串解析为列表
            if field_type == "array" and isinstance(value, str):
                item_type = field_info.get("items", {}).get("type", "string")
                normalized[key] = MoviePilotToolsManager._parse_array_string(value, key, item_type)
                continue

            # 根据类型进行转换
            normalized[key] = MoviePilotToolsManager._normalize_scalar_value(field_type, value, key)

        return normalized

    def _check_tool_permission(self, tool_instance: Any) -> Optional[str]:
        """
        为 HTTP/MCP/CLI 入口补齐 require_admin 门禁。
        """

        if not self.is_admin and self._is_plugin_tool(tool_instance):
            return "此插件工具仅允许系统管理员调用。"
        if getattr(tool_instance, "_require_admin", False) and not self.is_admin:
            return "抱歉，您没有执行此工具的权限。只有系统管理员才能执行工具操作。"
        return None

    @staticmethod
    def _is_plugin_tool(tool_instance: Any) -> bool:
        """
        判断工具是否来自插件，供 direct/MCP 入口保持默认管理员边界。

        :param tool_instance: 待检查的工具实例
        :return: 插件工具返回 True
        """
        from app.agent.tools.base import is_plugin_agent_tool

        return is_plugin_agent_tool(tool_instance)

    async def _claim_write_invocation(
        self,
        *,
        observation: Optional[PolicyObservation],
        policy_context: ToolPolicyContext,
        tool_name: str,
        normalized_arguments: Mapping[str, Any],
    ) -> Optional[InvocationClaim]:
        """
        为通过直连工具管理器触发的写操作持久化认领一条 ``agentinvocation`` 回执。

        落库故障按 fail-open 记录告警并返回 None，不阻断工具执行也不掩盖业务错误。

        :param observation: 当前工具调用的策略观测对象
        :param policy_context: 本次请求对应的策略上下文
        :param tool_name: 工具名称
        :param normalized_arguments: 规范化后的调用参数
        :return: 认领成功返回 ``InvocationClaim``，非写操作、未装配仓库或失败时返回 None
        """
        invocations = getattr(self._data, "invocations", None)
        if (
            observation is None
            or invocations is None
            or not _is_write_effect(tool_name, observation.policy.effect)
        ):
            return None

        from app.agent.tools.base import run_agent_blocking
        from app.application.invocation import InvocationIdentity

        identity = InvocationIdentity(
            principal_id=str(policy_context.user_id or self.user_id or "api_user")[:255],
            session_id=str(policy_context.session_id or self.session_id)[:255],
            invocation_id=str(observation.invocation.invocation_id)[:255],
        )
        recorded_tool_name = _resolve_invocation_tool_name(tool_name, normalized_arguments)
        digest = _arguments_digest(normalized_arguments)
        try:
            return cast(
                "InvocationClaim",
                await run_agent_blocking(
                    "db",
                    invocations.claim,
                    identity,
                    tool_name=recorded_tool_name,
                    arguments_digest=digest,
                ),
            )
        except Exception as error:
            logger.warning(f"MCP 写调用认领回执失败: tool={recorded_tool_name}, error={type(error).__name__}")
            return None

    async def _finish_write_invocation(
        self,
        claim: Optional[InvocationClaim],
        status: InvocationFinalStatus,
    ) -> None:
        """
        收口此前认领的 ``agentinvocation`` 写操作持久回执。

        :param claim: 此前取得的调用认领快照；为空时直接跳过
        :param status: 终态（``succeeded``、``failed``、``pending`` 或 ``unknown``）
        """
        invocations = getattr(self._data, "invocations", None)
        if claim is None or invocations is None:
            return

        from app.agent.tools.base import run_agent_blocking

        try:
            await run_agent_blocking(
                "db",
                invocations.finish,
                claim.record.identity,
                claim_token=claim.record.claim_token,
                status=status,
            )
        except Exception as error:
            logger.warning(f"MCP 写调用收口回执失败: tool={claim.record.tool_name}, error={type(error).__name__}")

    async def _run_tool_under_policy(
        self,
        *,
        tool_instance: Any,
        tool_name: str,
        arguments: Dict[str, Any],
        policy_orchestrator: AgentToolPolicyOrchestrator,
        policy_context: ToolPolicyContext,
        bind_scope: bool,
        invocation_id: Optional[str] = None,
        record_invocation: bool = False,
    ) -> str:
        """
        在宿主策略观测、超时保护、可选写回执持久化与统一结果格式化约束下执行单个工具实例。
        """
        from app.agent.policy.orchestrator import call_policy_hook
        from app.agent.tools.base import (
            ToolExecutionTimeoutError,
            format_tool_result_for_agent,
        )

        observation = None
        write_claim: Optional[InvocationClaim] = None
        try:
            normalized_arguments = self._normalize_arguments(tool_instance, arguments)
            observation = call_policy_hook(
                "start",
                policy_orchestrator.start,
                context=policy_context,
                tool=tool_instance,
                arguments=normalized_arguments,
                invocation_id=invocation_id,
            )
            if record_invocation:
                write_claim = await self._claim_write_invocation(
                    observation=observation,
                    policy_context=policy_context,
                    tool_name=tool_name,
                    normalized_arguments=normalized_arguments,
                )
            if bind_scope:
                # 嵌套宿主调用保留任务身份；独立内部入口使用该管理器的专属作用域。
                with bind_terminal_scope(current_terminal_scope() or self._terminal_scope):
                    result = await tool_instance.run_with_timeout(**normalized_arguments)
            else:
                result = await tool_instance.run_with_timeout(**normalized_arguments)
            str_result = format_tool_result_for_agent(
                result,
                tool_name=tool_name,
                max_chars=getattr(tool_instance, "result_max_chars", None),
            )
        except asyncio.CancelledError as e:
            receipt = call_policy_hook("cancel", policy_orchestrator.fail, observation, e) if observation else None
            if write_claim is not None:
                cancel_status: InvocationFinalStatus = (
                    "unknown" if receipt is not None and receipt.external_may_continue else "failed"
                )
                try:
                    await self._finish_write_invocation(write_claim, cancel_status)
                except BaseException:
                    pass
            raise
        except ToolExecutionTimeoutError as e:
            receipt = call_policy_hook("fail", policy_orchestrator.fail, observation, e) if observation else None
            timeout_status: InvocationFinalStatus = (
                "unknown" if receipt is not None and receipt.external_may_continue else "failed"
            )
            await self._finish_write_invocation(write_claim, timeout_status)
            error_summary = self._summarize_error(e)
            logger.warning(error_summary)
            return format_tool_result_for_agent(
                {
                    "error": error_summary,
                    "execution_outcome": receipt.outcome.value if receipt else "unknown",
                    "recovery": "工具结果未知时先核验实际状态，不要直接重复可能产生副作用的调用。",
                },
                tool_name=tool_name,
                max_chars=getattr(tool_instance, "result_max_chars", None),
            )
        except Exception as e:
            if observation is not None:
                call_policy_hook("fail", policy_orchestrator.fail, observation, e)
            await self._finish_write_invocation(write_claim, "failed")
            error_summary = self._summarize_error(e)
            logger.error(f"调用工具 {tool_name} 时发生错误: {error_summary}")
            return json.dumps(
                {
                    "error": f"调用工具 '{tool_name}' 时发生错误: {error_summary}",
                    "execution_outcome": "failed",
                    "recovery": "根据错误信息修正输入或改用正确工具后重试；不要重复提交未确认的写入。",
                },
                ensure_ascii=False,
            )
        receipt = call_policy_hook("finish", policy_orchestrator.finish, observation, result) if observation else None
        if write_claim is not None:
            final_status = _to_invocation_final_status(receipt.outcome if receipt is not None else None)
            await self._finish_write_invocation(write_claim, final_status)
        return str_result

    async def call_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        source: Optional[str] = None,
        invocation_id: Optional[str] = None,
        caller_metadata: Optional[Mapping[str, Any]] = None,
        record_invocation: bool = False,
    ) -> str:
        """
        在权限、策略和终端所有权约束下异步执行指定工具。

        当传入请求级 ``session_id`` / ``user_id`` / ``source`` / ``caller_metadata`` 时，
        构造请求隔离的策略上下文（及请求级 ``MoviePilotApiTool`` 实例），绝不在并发请求间
        就地改写共享单例状态。

        :param tool_name: 当前工具目录中的精确名称
        :param arguments: 待规范化和验证的调用参数
        :param session_id: 可选请求级稳定会话标识（如 ``mcp-api:<client_id>``）
        :param user_id: 可选请求级调用者标识（如 ``api_token:<label>``）
        :param source: 可选请求级来源标识；默认沿用管理器基础来源（``api``）
        :param invocation_id: 可选调用唯一标识，供策略回执与外部审计关联
        :param caller_metadata: 可选脱敏调用方元数据，注入请求级 ``agent_context``
        :param record_invocation: True 时把写操作持久记入 ``agentinvocation``
        :return: 格式化的执行结果；工具不存在或执行失败时包含可供修正调用的错误信息
        """
        tool_instance = self.get_strict_tool(tool_name)

        if not tool_instance:
            return json.dumps({
                "error": f"工具 '{tool_name}' 未找到",
                "execution_outcome": "failed",
                "recovery": "先读取当前工具目录并选择已公开的工具名称，不要重复调用不存在的工具。",
            }, ensure_ascii=False)

        permission_error = self._check_tool_permission(tool_instance)
        if permission_error:
            return json.dumps({
                "error": permission_error,
                "execution_outcome": "failed",
                "recovery": "当前身份无权执行该工具；改用允许的只读工具或请求具备权限的用户确认。",
            }, ensure_ascii=False)

        policy_orchestrator, base_context = self._ensure_policy_runtime()
        has_request_override = any(
            value is not None for value in (session_id, user_id, source, caller_metadata)
        )
        active_tool = tool_instance
        if has_request_override:
            from app.agent.policy.contracts import ToolPolicyContext
            from app.agent.tools.impl.api import MoviePilotApiTool

            request_session_id = session_id or base_context.session_id
            request_user_id = user_id or base_context.user_id
            request_source = source or base_context.source
            request_agent_context: Dict[str, Any] = {
                "is_admin": self.is_admin,
                **(dict(caller_metadata) if caller_metadata else {}),
            }
            policy_context = ToolPolicyContext(
                session_id=request_session_id,
                user_id=request_user_id,
                origin=base_context.origin,
                principal_type=base_context.principal_type,
                auth_source=base_context.auth_source,
                channel=base_context.channel,
                source=request_source,
                agent_context=request_agent_context,
            )
            if type(tool_instance) is MoviePilotApiTool:
                scoped_tool = MoviePilotApiTool(
                    session_id=request_session_id,
                    user_id=request_user_id,
                    executor=getattr(tool_instance, "_executor", None),
                    data=getattr(tool_instance, "_data", None) or self._data,
                )
                scoped_tool.set_message_attr(
                    channel=getattr(tool_instance, "_channel", None),
                    source=request_source,
                    username=getattr(tool_instance, "_username", None),
                )
                scoped_tool.set_agent_context(dict(request_agent_context))
                active_tool = scoped_tool
        else:
            base_context.agent_context["is_admin"] = self.is_admin
            policy_context = base_context

        return await self._run_tool_under_policy(
            tool_instance=active_tool,
            tool_name=tool_name,
            arguments=arguments,
            policy_orchestrator=policy_orchestrator,
            policy_context=policy_context,
            bind_scope=True,
            invocation_id=invocation_id,
            record_invocation=record_invocation,
        )

    async def call_user_api_tool(
        self,
        *,
        user_id: int,
        username: str,
        owner: str,
        is_admin: bool,
        permissions: Mapping[str, Any],
        key_id: str,
        arguments: Dict[str, Any],
        read_only: bool = False,
        scopes: tuple[str, ...] | None = None,
        invocation_id: Optional[str] = None,
        caller_metadata: Optional[Mapping[str, Any]] = None,
        record_invocation: bool = False,
    ) -> str:
        """
        使用个人 MCP API 密钥对应的真实用户身份与实时权限执行 ``moviepilot_api``。

        :param user_id: 通过个人密钥认证解析的本地用户主键
        :param username: 对应用户的账号名称
        :param owner: 对应用户的不可变身份标识
        :param is_admin: 当前密钥结合实时账号后的有效超级管理员状态
        :param permissions: 当前密钥结合实时账号后的有效网页权限映射
        :param key_id: 本次认证使用的个人密钥 UUID
        :param arguments: 待规范化和执行的 ``moviepilot_api`` 参数
        :param read_only: 该密钥是否限制为只读模式
        :param scopes: 该密钥声明的可选权限分类子集
        :param invocation_id: 可选调用唯一标识，供策略回执与审计关联
        :param caller_metadata: 可选脱敏调用方元数据
        :param record_invocation: True 时把写操作持久记入 ``agentinvocation``
        :return: 格式化后的工具执行结果文本
        """
        from app.agent.policy.contracts import (
            AuthSource,
            PrincipalType,
            ToolOrigin,
            ToolPolicyContext,
        )
        from app.agent.policy.orchestrator import DEFAULT_TOOL_POLICY_ORCHESTRATOR
        from app.agent.tools.impl.api import MoviePilotApiTool

        session_id = f"mcp-key:{key_id}"
        agent_context: Dict[str, Any] = {
            "is_admin": is_admin,
            "web_user_active": True,
            "web_user_permissions": dict(permissions),
            "execution_user_id": user_id,
            "execution_user_identity": owner,
            "mcp_key_read_only": read_only,
            "mcp_key_scopes": scopes,
            **(dict(caller_metadata) if caller_metadata else {}),
        }
        tool_instance = MoviePilotApiTool(
            session_id=session_id,
            user_id=str(user_id),
            data=self._data,
        )
        tool_instance.set_message_attr(channel=None, source="mcp_user", username=username)
        tool_instance.set_agent_context(agent_context)
        policy_orchestrator = self.policy_orchestrator or DEFAULT_TOOL_POLICY_ORCHESTRATOR
        policy_context = ToolPolicyContext(
            session_id=session_id,
            user_id=str(user_id),
            origin=ToolOrigin.OPERATOR_DIRECT,
            principal_type=PrincipalType.HUMAN,
            auth_source=AuthSource.AGENT_TOKEN,
            channel=None,
            source="mcp_user",
            agent_context=agent_context,
        )
        return await self._run_tool_under_policy(
            tool_instance=tool_instance,
            tool_name=tool_instance.name,
            arguments=arguments,
            policy_orchestrator=policy_orchestrator,
            policy_context=policy_context,
            bind_scope=False,
            invocation_id=invocation_id,
            record_invocation=record_invocation,
        )

    async def close(self) -> bool:
        """
        封闭本内部调用方的终端作用域，真实进程未收敛时允许调用方重试。
        """
        return await close_terminal_scope(self._terminal_scope)

    @staticmethod
    def _convert_to_json_schema(args_schema: Any) -> Dict[str, Any]:
        """
        生成兼容历史 HTTP 工具接口的参数 JSON Schema。

        :param args_schema: 定义工具输入字段的 Pydantic 模型类
        :return: 保留字段说明、必填项及兼容类型信息的 JSON Schema 字典
        """
        # 获取Pydantic模型的字段信息
        schema = args_schema.model_json_schema()

        # 构建JSON Schema
        properties = {}
        required = []

        if "properties" in schema:
            for field_name, field_info in schema["properties"].items():
                resolved_field_info = MoviePilotToolsManager._resolve_field_schema(field_info)
                # 转换字段类型
                field_type = resolved_field_info.get("type", "string")
                field_description = resolved_field_info.get("description", "")

                # 处理可选字段
                if field_name not in schema.get("required", []):
                    # 可选字段
                    default_value = resolved_field_info.get("default")
                    properties[field_name] = {
                        "type": field_type,
                        "description": field_description,
                    }
                    if default_value is not None:
                        properties[field_name]["default"] = default_value
                else:
                    properties[field_name] = {
                        "type": field_type,
                        "description": field_description,
                    }
                    required.append(field_name)

                # 处理枚举类型
                if "enum" in resolved_field_info:
                    properties[field_name]["enum"] = resolved_field_info["enum"]

                # 处理数组类型
                if field_type == "array" and "items" in resolved_field_info:
                    properties[field_name]["items"] = resolved_field_info["items"]

        return {"type": "object", "properties": properties, "required": required}


moviepilot_tool_manager = MoviePilotToolsManager()
