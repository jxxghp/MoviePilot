"""
提供 Agent 会话、消息和执行控制接口，按当前用户隔离会话访问。
"""

import json
from collections.abc import Callable, Coroutine
from typing import Annotated, Any, AsyncIterator, Optional, Union
from urllib.parse import unquote

from fastapi import (
    Body,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import ValidationError
from starlette.responses import Response as HttpResponse

from app.adapters.web.security.access import verify_token
from app.agent.mcp import agent_mcp_manager
from app.api.dependencies.agent import (
    AGENT_HISTORY_HEADER,
    get_agent_chat_persistence,
    get_agent_chat_service,
    get_agent_history_capabilities,
    get_agent_history_display_request,
    get_agent_history_version,
    is_agent_history_json_content_type,
)
from app.api.dependencies.auth import require_agent_access, require_agent_resource_access
from app.api.presentation.sse import build_sse_response
from app.api.principal import ApiPrincipal
from app.api.response import (
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRoute,
    ResponseAPIRouter,
)
from app.application import agent as agent_application
from app.application.messaging import agent as web_agent_application
from app.application.messaging.chat import (
    AgentChatPersistenceService,
    AgentChatService,
    AgentHistoryAdmission,
    AgentHistoryConflictError,
    AgentHistoryPreconditionRequiredError,
    AgentHistorySessionMetadata,
    AgentHistorySnapshot,
    AgentHistoryVersion,
    WebAgentHistoryTurnContext,
    agent_history_request_digest,
    get_configured_agent_chat_persistence,
    get_configured_agent_chat_service,
)
from app.application.messaging.interaction.agent import parse_agent_choice_callback
from app.domain.chat import normalize_display_timestamps
from app.runtime.events import eventmanager
from app.runtime.localization import LocaleHelper
from app.runtime.log import logger
from app.schemas.agent import AgentChatDisplaySaveRequest as _SchemaAgentChatDisplaySaveRequest
from app.schemas.agent import AgentChatSessionDetail as _SchemaAgentChatSessionDetail
from app.schemas.agent import AgentChatSessionSummary as _SchemaAgentChatSessionSummary
from app.schemas.agent import AgentChatUploadAttachment as _SchemaAgentChatUploadAttachment
from app.schemas.agent import AgentCommandRunData as _SchemaAgentCommandRunData
from app.schemas.agent import AgentCommandRunRequest as _SchemaAgentCommandRunRequest
from app.schemas.agent import (
    AgentChannelHistorySource,
    AgentHistoryAcceptedReceipt,
    AgentHistoryCallbackRequest,
    AgentHistoryCapabilities,
    AgentHistoryChoiceFeedback,
    AgentHistoryCommittedReceipt,
    AgentHistoryDisplaySaveRequest,
    AgentHistoryMessage,
    AgentHistoryMetadata,
    AgentHistoryModernCallbackData,
    AgentHistoryPrepareRequest,
    AgentHistoryReadQuery,
    AgentHistorySelection,
    AgentHistorySessionDetail,
    AgentHistoryStreamRequest,
    AgentHistoryTraditionalCallbackData,
    AgentHistoryTurnReceipt,
    AgentHistoryUnknownReceipt,
)
from app.schemas.agent import AgentMcpServerListData as _SchemaAgentMcpServerListData
from app.schemas.agent import AgentMcpServersSaveRequest as _SchemaAgentMcpServersSaveRequest
from app.schemas.agent import AgentMcpServerTestRequest as _SchemaAgentMcpServerTestRequest
from app.schemas.agent import AgentMcpServerTestResult as _SchemaAgentMcpServerTestResult
from app.schemas.agent import AgentSessionStopData as _SchemaAgentSessionStopData
from app.schemas.agent import AgentWebCallbackData as _SchemaAgentWebCallbackData
from app.schemas.agent import AgentWebCommandInfo as _SchemaAgentWebCommandInfo
from app.schemas.message import AgentWebChatRequest as _SchemaAgentWebChatRequest
from app.schemas.message import AgentWebChoiceRequest as _SchemaAgentWebChoiceRequest
from app.schemas.response import Response as _SchemaResponse
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.schemas.types import NotificationChannel


class _AgentHistoryAPIRoute(ResponseAPIRoute):
    """
    在校验、认证及业务响应外围统一执行显式历史协商和缓存边界。
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, HttpResponse]]:
        """
        包装真实 FastAPI handler，保留响应模型和应用已登记的异常处理器。

        :return: 会在响应及业务失败上补充版本确认的异步 handler
        """
        handler = super().get_route_handler()
        history_paths = ("/history-capabilities", "/sessions/prepare", "/stream", "/callback", "/sessions/{session_id}/display")
        if not (self.path.endswith(history_paths)
                or (self.path.endswith("/sessions/{session_id}") and "GET" in (self.methods or set()))):
            return handler

        async def history_handler(request: Request) -> HttpResponse:
            """
            拒绝未知版本和未协商新字段，再交给认证与正式请求模型。

            :param request: 当前真实 HTTP 请求
            :return: 受原响应模型约束的成功响应或应用的标准错误响应
            """
            values = request.headers.getlist(AGENT_HISTORY_HEADER)
            selected = values == ["2"]
            try:
                if values and not selected:
                    raise HTTPException(status_code=400, detail="不支持的 Agent 历史协议版本")
                if (not values and request.method in {"POST", "PUT"}
                        and is_agent_history_json_content_type(request.headers.get("Content-Type"))):
                    try:
                        body = await request.json()
                    except (ValueError, UnicodeDecodeError):
                        body = None
                    if isinstance(body, dict) and {
                        "client_turn_id", "expected_display_epoch", "expected_display_revision",
                    }.intersection(body):
                        raise HTTPException(status_code=400, detail="新增历史字段必须显式协商版本 2")
                response = await handler(request)
            except Exception as error:
                # 继续使用主应用的本地化与错误信封；不在此绕开成功响应模型。
                for error_type in type(error).__mro__:
                    exception_handler = request.app.exception_handlers.get(error_type)
                    if exception_handler is not None:
                        response = await exception_handler(request, error)
                        break
                else:
                    raise
            if selected:
                response.headers[AGENT_HISTORY_HEADER] = "2"
            vary = response.headers.get("Vary", "")
            if AGENT_HISTORY_HEADER.lower() not in {value.strip().lower() for value in vary.split(",")}:
                response.headers["Vary"] = ", ".join(filter(None, (vary, AGENT_HISTORY_HEADER)))
            response.headers["Cache-Control"] = "no-store"
            return response

        return history_handler


router = ResponseAPIRouter(route_class=_AgentHistoryAPIRoute)


def _ensure_superuser(user: ApiPrincipal) -> None:
    """
    校验当前用户是否为超级管理员。
    """
    if not getattr(user, "is_superuser", False):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")


def _parse_agent_channel_header(value: Optional[str]) -> Optional[NotificationChannel]:
    """
    解析 Agent API 的 ASCII 渠道名，并兼容旧版本直接传递的枚举值。
    """
    if not value:
        return None
    try:
        return NotificationChannel[value]
    except KeyError:
        try:
            return NotificationChannel(value)
        except ValueError:
            try:
                return NotificationChannel(unquote(value))
            except ValueError:
                return None


def _command_user_id(
    channel: Optional[NotificationChannel],
    token_data: _SchemaTokenPayload,
    current_user_id: object,
) -> Optional[str]:
    """
    确定命令执行与回执所属的用户标识。

    Web 与 WebAgent 以 MoviePilot 用户 ID 标识会话。无渠道时不携带收件人，避免插件将
    内部主键发往其他渠道；通知路由可按已有管理员目标回退。Telegram 等通知渠道按渠道用户
    执行会话操作并投递回执，该标识只取宿主签发令牌的签名声明，不信任请求头。

    :param channel: 宿主透传的消息渠道；直接 API 调用为 None
    :param token_data: 已验证签名的当前请求令牌载荷
    :param current_user_id: 当前认证用户的 MoviePilot 用户 ID
    :return: 命令事件使用的用户标识；无渠道时为 None
    :raises ValueError: 通知渠道调用缺少与该渠道一致的签名渠道用户声明
    """
    if channel is None:
        return None
    if channel in (NotificationChannel.Web, NotificationChannel.WebAgent):
        return str(current_user_id)
    if token_data.agent_channel == channel.value and token_data.agent_channel_user:
        return token_data.agent_channel_user
    raise ValueError("无法确认命令发起人在该渠道的身份，请在对应渠道的 Agent 会话中执行命令")


@router.get(
    "/mcp/servers",
    summary="查询 Agent MCP 服务器配置",
    response_model=_SchemaResponse[_SchemaAgentMcpServerListData],
)
async def list_agent_mcp_servers(
    current_user: ApiPrincipal = Depends(require_agent_access),
) -> _SchemaResponse[dict[str, object]]:
    """
    查询 Agent 外部 MCP 服务器配置。
    """
    _ensure_superuser(current_user)
    servers = agent_mcp_manager.get_servers()
    enabled_count = len([server for server in servers if server.enabled])
    return _SchemaResponse(
        success=True,
        data={
            "servers": [server.model_dump() for server in servers],
            "enabled_count": enabled_count,
            "total_count": len(servers),
        },
    )


@router.post(
    "/mcp/servers",
    summary="保存 Agent MCP 服务器配置",
    response_model=_SchemaResponse[None],
)
async def save_agent_mcp_servers(
    request: _SchemaAgentMcpServersSaveRequest,
    current_user: ApiPrincipal = Depends(require_agent_access),
) -> _SchemaResponse[None]:
    """
    保存 Agent 外部 MCP 服务器配置。
    """
    _ensure_superuser(current_user)
    success = await agent_mcp_manager.save_servers(request.servers)
    return _SchemaResponse(
        success=bool(success),
        message="保存MCP配置成功" if success else "保存MCP配置失败",
    )


@router.post(
    "/mcp/servers/test",
    summary="测试 Agent MCP 服务器",
    response_model=_SchemaResponse[_SchemaAgentMcpServerTestResult],
)
async def test_agent_mcp_server(
    request: _SchemaAgentMcpServerTestRequest,
    current_user: ApiPrincipal = Depends(require_agent_access),
) -> _SchemaResponse[dict[str, object]]:
    """
    测试 Agent 外部 MCP 服务器连接并读取工具列表。
    """
    _ensure_superuser(current_user)
    try:
        result = await agent_mcp_manager.test_server(request.server)
        return _SchemaResponse(
            success=result.success,
            message=result.message,
            data=result.model_dump(),
        )
    except Exception as err:
        logger.warning(f"测试 Agent MCP 服务器失败: {err}", exc_info=True)
        return _SchemaResponse(
            success=False,
            message="MCP 服务测试失败，请检查服务配置后重试",
            data={
                "success": False,
                "message": "MCP 服务测试失败，请检查服务配置后重试",
                "tools": [],
                "tool_count": 0,
            },
        )


def _build_web_agent_sse(
    event_type: str,
    data: Optional[dict[str, Any]] = None,
    locale: Optional[str] = None,
) -> str:
    """
    构建 Web Agent SSE 消息。

    :param event_type: 前端事件类型
    :param data: 事件数据
    :param locale: 当前请求语言
    :return: 符合 SSE 格式的字符串
    """
    if event_type == "interaction-protected":
        return f"event: interaction-protected\ndata: {json.dumps(data or {}, ensure_ascii=False)}\n\n"
    payload = {"type": event_type, **(data or {})}
    message = payload.get("message")
    if event_type == "error" and isinstance(message, str):
        payload["message_i18n"] = LocaleHelper.translate_text(message, locale=locale)
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get(
    "/file/{file_id}",
    summary="下载 Web 智能助手附件",
    response_model=None,
    response_class=FileResponse,
    responses={
        200: {
            "description": "Agent 附件文件",
            "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def download_web_agent_file(
    file_id: str,
    token_payload: _SchemaTokenPayload = Depends(require_agent_resource_access),
) -> FileResponse:
    """
    下载当前用户仍在有效期内的智能助手附件。

    :param file_id: 附件随机标识
    :param token_payload: 当前资源令牌中的登录用户身份
    :return: 附件文件响应
    """
    owner_id = str(token_payload.sub) if token_payload.sub is not None else ""
    file_info = await web_agent_application.get_web_agent_registered_file(
        f"message/agent/file/{file_id}",
        owner_id=owner_id,
    )
    if not file_info:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件不存在或已过期")

    file_path = file_info["path"]
    return FileResponse(
        path=file_path,
        media_type=file_info.get("mime_type") or "application/octet-stream",
        filename=file_info.get("name") or file_path.name,
    )


@router.post(
    "/upload",
    summary="上传 Web 智能助手附件",
    response_model=_SchemaResponse[_SchemaAgentChatUploadAttachment],
)
async def upload_web_agent_file(
    file: UploadFile = File(...),
    session_id: Optional[str] = Form(None),
    current_user: ApiPrincipal = Depends(require_agent_access),
    service: AgentChatService = Depends(get_agent_chat_service),
) -> _SchemaResponse[dict[str, object]]:
    """
    上传 Web 智能助手对话附件。

    :param file: 浏览器选择的文件
    :param session_id: 前端会话标识
    :param current_user: 当前登录用户
    :param service: 会话归属校验服务
    :return: Agent 可消费的附件描述
    """
    try:
        upload_dir = await web_agent_application.get_web_agent_upload_dir(current_user, session_id, service)
    except PermissionError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="会话不存在或无权访问",
        ) from err
    try:
        attachment = await web_agent_application.store_web_agent_upload(
            file, file.filename, file.content_type, upload_dir, owner_id=str(current_user.id),
        )
    except web_agent_application.WebAgentUploadTooLargeError as err:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=str(err),
        ) from err
    if not attachment:
        return _SchemaResponse(success=False, message="附件保存失败")
    return _SchemaResponse(success=True, data=attachment)


def _get_agent_history_callback_request(
    payload: dict[str, Any] = Body(...),
    history_version: int = Depends(get_agent_history_version),
) -> Union[_SchemaAgentWebChoiceRequest, AgentHistoryCallbackRequest]:
    """
    按协商版本选择按钮回调请求模型，确保版本 2 强制绑定轮次和实例。

    :param payload: FastAPI 已解码的对象正文
    :param history_version: 经过能力校验的明确协议版本
    :return: 对应版本的类型化回调请求
    :raises RequestValidationError: 正文不满足所选协议的严格合同
    """
    model = AgentHistoryCallbackRequest if history_version == 2 else _SchemaAgentWebChoiceRequest
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        issues = [{**issue, "loc": ("body", *issue["loc"])} for issue in error.errors()]
        raise RequestValidationError(issues) from error


def _get_agent_history_stream_request(
    payload: dict[str, Any] = Body(...),
    history_version: int = Depends(get_agent_history_version),
) -> Union[_SchemaAgentWebChatRequest, AgentHistoryStreamRequest]:
    """
    按协商版本选择对话流请求模型，避免版本 2 回退到宽松旧版校验。

    :param payload: FastAPI 已解码的对象正文
    :param history_version: 经过能力校验的明确协议版本
    :return: 对应版本的类型化流式请求
    :raises RequestValidationError: 正文不满足所选协议的严格合同
    """
    model = AgentHistoryStreamRequest if history_version == 2 else _SchemaAgentWebChatRequest
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        issues = [{**issue, "loc": ("body", *issue["loc"])} for issue in error.errors()]
        raise RequestValidationError(issues) from error


@router.post(
    "/callback",
    summary="Web 智能助手按钮回调",
    response_model=_SchemaResponse[
        Union[
            AgentHistoryModernCallbackData,
            AgentHistoryTraditionalCallbackData,
            _SchemaAgentWebCallbackData,
        ]
    ],
)
async def web_agent_callback(
    payload: Annotated[
        Union[_SchemaAgentWebChoiceRequest, AgentHistoryCallbackRequest],
        Depends(_get_agent_history_callback_request),
    ],
    current_user: ApiPrincipal = Depends(require_agent_access),
    persistence: AgentChatPersistenceService = Depends(get_agent_chat_persistence),
    history_version: int = Depends(get_agent_history_version),
) -> _SchemaResponse[Any]:
    """
    接收 Web 智能助手选择卡片回调。

    :param payload: 按钮选择请求
    :param current_user: 当前登录用户
    :param persistence: 共享版本历史持久化服务
    :param history_version: 显式历史协议版本
    :return: 下一条需要发送给 Agent 的用户消息与卡片反馈
    """
    if history_version == 2:
        if not isinstance(payload, AgentHistoryCallbackRequest):
            raise HTTPException(status_code=422, detail="版本 2 需要严格按钮回调参数")
        return await _handle_web_agent_callback_v2(
            payload=payload,
            current_user=current_user,
            persistence=persistence,
        )
    if not parse_agent_choice_callback(payload.callback_data):
        denied_message = web_agent_application.ensure_web_agent_command_allowed(current_user)
        if denied_message:
            return _SchemaResponse(success=False, message=denied_message)
        return _SchemaResponse(
            success=True,
            # 明确绑定旧版模型，避免联合响应把传统按钮匹配为缺少 already_selected 的 v2 精简结构。
            data=_SchemaAgentWebCallbackData.model_validate(
                web_agent_application.build_web_agent_traditional_callback_payload(
                    payload.callback_data,
                    original_message_id=payload.original_message_id,
                    original_chat_id=payload.original_chat_id,
                ),
            ),
        )

    result = await web_agent_application.resolve_and_save_web_agent_choice(
        callback_data=payload.callback_data,
        current_user=current_user,
    )
    if not result:
        return _SchemaResponse(success=False, message="该选择已失效，请重新发起选择")
    return _SchemaResponse(success=True, data=result)


async def _handle_web_agent_callback_v2(
    *,
    payload: AgentHistoryCallbackRequest,
    current_user: ApiPrincipal,
    persistence: AgentChatPersistenceService,
) -> _SchemaResponse[Any]:
    """
    处理版本 2 按钮回调：校验实例边界，区分传统转换与现代原子提交反馈。

    :param payload: 经严格模型校验的版本 2 按钮回调请求
    :param current_user: 当前登录用户
    :param persistence: 共享版本历史持久化服务
    :return: 符合版本 2 合同的现代或传统回调响应
    :raises HTTPException: 会话不存在返回 404，实例或轮次冲突返回 409
    """
    service = get_configured_agent_chat_service()
    if not parse_agent_choice_callback(payload.callback_data):
        try:
            canonical = await web_agent_application.build_web_agent_session_id_async(
                current_user, payload.session_id, service,
            )
        except PermissionError as err:
            raise HTTPException(status_code=404, detail="会话不存在或无权访问") from err
        snapshot = await persistence.async_read_history_session(
            session_id=canonical, user_id=str(current_user.id),
        )
        if snapshot is None:
            raise HTTPException(status_code=404, detail="会话不存在或无权访问")
        if snapshot.version.epoch != payload.expected_display_epoch:
            raise HTTPException(status_code=409, detail="会话实例已变化，请重新读取")
        denied_message = web_agent_application.ensure_web_agent_command_allowed(current_user)
        if denied_message:
            return _SchemaResponse(success=False, message=denied_message, data=None)
        traditional = web_agent_application.build_web_agent_traditional_callback_payload(
            payload.callback_data,
            original_message_id=payload.original_message_id,
            original_chat_id=payload.original_chat_id,
        )
        return _SchemaResponse(
            success=True,
            data=AgentHistoryTraditionalCallbackData(
                message=str(traditional["message"]),
                display_message=traditional.get("display_message"),
                traditional=True,
                original_message_id=traditional.get("original_message_id"),
                original_chat_id=traditional.get("original_chat_id"),
            ),
        )
    try:
        resolved = await web_agent_application.resolve_and_save_web_agent_choice_v2(
            callback_data=payload.callback_data,
            session_id=payload.session_id,
            expected_display_epoch=payload.expected_display_epoch,
            client_turn_id=payload.client_turn_id,
            original_message_id=payload.original_message_id,
            original_chat_id=payload.original_chat_id,
            current_user=current_user,
            service=service,
            persistence=persistence,
        )
    except LookupError as err:
        raise HTTPException(status_code=404, detail=str(err)) from err
    except AgentHistoryConflictError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    if resolved is None:
        return _SchemaResponse(success=False, message="该选择已失效，请重新发起选择", data=None)
    result, selection_message_id, snapshot = resolved
    return _SchemaResponse(
        success=True,
        data=AgentHistoryModernCallbackData(
            message=str(result["message"]),
            already_selected=bool(result["already_selected"]),
            display_message=str(result.get("display_message") or ""),
            session_id=str(result["session_id"]),
            traditional=False,
            original_message_id=result.get("original_message_id"),
            original_chat_id=result.get("original_chat_id"),
            choice_selection=AgentHistorySelection.model_validate(result["choice_selection"]),
            feedback=AgentHistoryChoiceFeedback.model_validate(result["feedback"]),
            selection_message_id=selection_message_id,
            history_meta=_history_meta(snapshot, (payload.client_turn_id,)),
        ),
    )


@router.get(
    "/commands",
    summary="获取 Web 智能助手可用命令",
    response_model=_SchemaResponse[list[_SchemaAgentWebCommandInfo]],
)
async def list_web_agent_commands(
    current_user: ApiPrincipal = Depends(require_agent_access),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[list[dict[str, object]]]:
    """
    获取当前 Web 智能助手可补全的斜杠命令。

    :param current_user: 当前登录用户
    :return: 可用命令列表
    """
    denied_message = web_agent_application.ensure_web_agent_command_allowed(current_user)
    if denied_message:
        return _SchemaResponse(success=False, message=denied_message)
    return _SchemaResponse(
        success=True,
        data=web_agent_application.build_web_agent_command_items(),
    )


@router.post(
    "/commands/run",
    summary="执行 Agent 斜杠命令",
    response_model=_SchemaResponse[_SchemaAgentCommandRunData],
)
async def run_agent_command(
    payload: _SchemaAgentCommandRunRequest,
    current_user: ApiPrincipal = Depends(require_agent_access),
    token_data: _SchemaTokenPayload = Depends(verify_token),
    agent_channel: Optional[str] = Header(None, alias="X-MoviePilot-Agent-Channel"),
    agent_source: Optional[str] = Header(None, alias="X-MoviePilot-Agent-Source"),
) -> _SchemaResponse[Any]:
    """
    以当前认证用户和宿主透传渠道触发已注册命令。

    通知渠道的命令按令牌签名声明中的渠道用户执行和回执；没有渠道时不指定收件人。

    :param payload: 包含命令及参数的请求正文
    :param current_user: 已认证的当前用户，必须为超级管理员
    :param token_data: 认证后验证过签名的令牌声明
    :param agent_channel: 宿主透传的渠道名称，可为 URL 编码的枚举值
    :param agent_source: 宿主透传的渠道实例名称，可为 URL 编码的文本
    :return: 命令触发结果；命令无效或渠道身份不可验证时返回失败信息
    """
    _ensure_superuser(current_user)
    channel = _parse_agent_channel_header(agent_channel)
    agent_source = unquote(agent_source) if agent_source else None
    try:
        data = web_agent_application.dispatch_command(
            payload.command,
            user_id=_command_user_id(channel, token_data, current_user.id),
            channel=channel,
            source=agent_source,
            publish_event=eventmanager.send_event,
        )
    except ValueError as error:
        return _SchemaResponse(success=False, message=str(error))
    return _SchemaResponse(success=True, message=data.get("message") or "", data=data)


@router.get(
    "/sessions",
    summary="获取 Agent 历史会话",
    response_model=_SchemaResponse[list[_SchemaAgentChatSessionSummary]],
)
async def list_agent_chat_sessions(
    current_user: ApiPrincipal = Depends(require_agent_access),
    service: AgentChatService = Depends(get_agent_chat_service),
    page: Annotated[int, Query(ge=1, description="从 1 开始的结果页码。")] = 1,
    count: Annotated[int, Query(ge=1, description="当前页最多返回的记录数。")] = 30,
) -> _SchemaResponse[list[_SchemaAgentChatSessionSummary]]:
    """
    获取当前用户可访问的 Agent 历史会话列表。

    :param current_user: 当前登录用户
    :param service: Agent 会话应用服务
    :param page: 页码，从 1 开始，默认第 1 页
    :param count: 每页最多返回的会话数，最小为 1，默认 30 条
    :return: 会话摘要列表
    """
    chats = await service.list(
        current_user,
        page=page,
        count=count,
    )
    return _SchemaResponse(success=True, data=chats)


@router.get(
    "/history-capabilities",
    summary="查询完整 Agent 历史协议能力",
    response_model=_SchemaResponse[AgentHistoryCapabilities],
)
async def get_agent_chat_history_capabilities(
    current_user: ApiPrincipal = Depends(require_agent_access),
    capabilities: AgentHistoryCapabilities = Depends(get_agent_history_capabilities),
) -> _SchemaResponse[AgentHistoryCapabilities]:
    """
    认证后只读查询部署能力，不创建历史或取得执行资格。

    :param current_user: 已认证的当前用户
    :param capabilities: 当前部署允许客户端显式协商的历史版本
    :return: 标准信封中的能力列表
    """
    return _SchemaResponse(success=True, data=capabilities)


def _history_meta(
    snapshot: AgentHistorySnapshot,
    client_turn_ids: tuple[str, ...] = (),
) -> AgentHistoryMetadata:
    """
    从同一冻结快照投影版本与指定轮次回执，缺失回执明确映射 unknown。

    :param snapshot: 仓库在同一行投影的冻结历史快照
    :param client_turn_ids: 需要按序投影的客户端轮次 UUID
    :return: 类型化协议 2 历史元数据
    :raises ValueError: 仓库返回了自相矛盾或未知的回执状态
    """
    version = snapshot.version
    receipts = {receipt.client_turn_id: receipt for receipt in snapshot.receipts}
    projected: list[AgentHistoryTurnReceipt] = []
    for client_id in client_turn_ids:
        receipt = receipts.get(client_id)
        if receipt is None:
            projected.append(AgentHistoryUnknownReceipt(client_turn_id=client_id, display_state="unknown"))
        elif receipt.state == "accepted":
            if receipt.message_ids or receipt.commit_revision is not None:
                raise ValueError("尚未提交的历史回执包含提交事实")
            projected.append(AgentHistoryAcceptedReceipt(
                client_turn_id=client_id, display_state="accepted", server_turn_id=receipt.turn_id,
                message_ids=list(receipt.message_ids), commit_revision=receipt.commit_revision,
            ))
        elif receipt.state == "committed":
            projected.append(AgentHistoryCommittedReceipt(
                client_turn_id=client_id, display_state="committed", server_turn_id=receipt.turn_id,
                message_ids=list(receipt.message_ids), commit_revision=str(receipt.commit_revision),
            ))
        else:
            raise ValueError("历史仓库返回不支持的回执状态")
    return AgentHistoryMetadata(
        version=2,
        display_epoch=version.epoch,
        display_revision=str(version.revision),
        turn_receipts=projected,
    )


def _history_processing(
    session_id: str, user_id: str, before: frozenset[tuple[str, Optional[str]]], epoch: Optional[str] = None,
) -> bool:
    """
    查询前后的任务均需考虑，防止读到旧展示后写入恰好结束，客户端便停止轮询。

    :param session_id: 已核对访问权限的规范会话
    :param user_id: 当前主体标识
    :param before: 读取历史前仍在执行或保存的会话实例
    :param epoch: 版本 2 记录的实际实例，避免删除重建后继承旧写入状态
    :return: 是否仍需轮询以确认展示更新
    """
    manager = agent_application.get_running_agent_manager()
    if manager and manager.is_session_busy(session_id):
        return True
    active = before | web_agent_application.active_web_agent_displays(user_id)
    return any(key == session_id and (epoch is None or instance is None or instance == epoch)
               for key, instance in active)


def _history_detail(
    snapshot: AgentHistorySnapshot,
    client_turn_ids: tuple[str, ...] = (),
    before: frozenset[tuple[str, Optional[str]]] = frozenset(),
) -> AgentHistorySessionDetail:
    """
    仅从一个冻结同行快照构造严格历史，缺失回执明确映射 unknown。

    :param snapshot: 仓库在同一行投影的消息、版本、摘要和指定输入回执
    :param client_turn_ids: 本次请求顺序，不额外返回未请求输入
    :param before: 读取开始前仍由后台任务负责的展示
    :return: 完整类型化协议 2 详情；运行忙碌状态仅是独立提示
    """
    version = snapshot.version
    summary = snapshot.summary
    return AgentHistorySessionDetail(
        id=version.chat_id, session_id=version.session_id, user_id=version.user_id,
        client_session_id=summary.client_session_id, title=summary.title,
        channel=summary.channel, source=summary.source, username=summary.username,
        original_chat_id=summary.original_chat_id, message_count=summary.message_count,
        created_at=summary.created_at, updated_at=summary.updated_at,
        messages=[AgentHistoryMessage.model_validate(message)
                  for message in normalize_display_timestamps(json.loads(snapshot.messages_json))],
        is_processing=_history_processing(version.session_id, version.user_id or "", before, version.epoch),
        history_meta=_history_meta(snapshot, client_turn_ids),
    )


def _history_requested_ids(values: Optional[list[str]]) -> tuple[str, ...]:
    """
    对真实重复查询参数执行规范 UUID、唯一性和批量上限校验。

    :param values: HTTP 查询参数的原始有序列表
    :return: 原顺序的完整输入身份，不截断或静默去重
    :raises RequestValidationError: 任意输入不符合严格查询合同
    """
    try:
        return tuple(AgentHistoryReadQuery(client_turn_id=values or []).client_turn_id)
    except ValidationError as error:
        issues = [{**issue, "loc": ("query", *issue["loc"])} for issue in error.errors()]
        raise RequestValidationError(issues) from error


def _is_channel_history(channel: Optional[str]) -> bool:
    """
    识别消息渠道和扩展平台，排除 Web 对话和只有推送能力的目标。

    :param channel: 已授权快照的渠道值
    :return: 是否可以作为接续来源
    """
    try:
        return NotificationChannel(channel) not in {
            NotificationChannel.WebAgent, NotificationChannel.WebPush, NotificationChannel.AppPush,
        }
    except ValueError:
        return False


async def _channel_history_version(
    source: AgentChannelHistorySource, current_user: ApiPrincipal, persistence: AgentChatPersistenceService,
) -> AgentHistoryVersion:
    """
    只允许能跨主体查看历史的管理员接续渠道对话，外部发送者编号与登录账号编号不互认。

    :param source: 用户看到的原渠道快照定位信息
    :param current_user: 登录主体验证结果
    :param persistence: 只读渠道快照端口
    :return: 由服务端确定行身份与归属的精确版本
    :raises PermissionError: 来源不存在、不是消息渠道或当前用户无权接续
    :raises AgentHistoryConflictError: 读取之后来源已更新或仍在执行
    """
    if not current_user.is_superuser:
        raise PermissionError("会话不存在或无权操作")
    snapshot = await persistence.async_view_history_session(session_id=source.session_id)
    if snapshot is None or not _is_channel_history(snapshot.summary.channel):
        raise PermissionError("会话不存在或无权操作")
    version = snapshot.version
    if (source.display_epoch != version.epoch or source.display_revision != str(version.revision)
            or _history_processing(version.session_id, version.user_id or "", frozenset(), version.epoch)):
        raise AgentHistoryConflictError("渠道历史已变化或正在处理")
    return version


@router.post(
    "/sessions/prepare",
    summary="显式准备版本化 Agent 会话",
    response_model=_SchemaResponse[AgentHistorySessionDetail],
)
async def prepare_agent_chat_history(
    payload: AgentHistoryPrepareRequest,
    current_user: ApiPrincipal = Depends(require_agent_access),
    service: AgentChatService = Depends(get_agent_chat_service),
    persistence: AgentChatPersistenceService = Depends(get_agent_chat_persistence),
    history_version: int = Depends(get_agent_history_version),
) -> _SchemaResponse[AgentHistorySessionDetail]:
    """
    显式准备规范会话，metadata 与保护实例在同一事务写入。

    :param payload: 原始种子或规范会话身份，可选接续的渠道快照版本
    :param current_user: 可信账号主体，管理员读取权不提供认领资格
    :param service: 仅用于规范身份和已有归属检查的查询服务
    :param persistence: 共享 worker 上的原子历史端口
    :param history_version: 显式协商并通过部署能力验证的版本
    :return: 提交后的权威同行快照，不接纳任何业务输入
    """
    if history_version != 2:
        raise HTTPException(status_code=400, detail="准备历史必须显式协商版本 2")
    try:
        session_id = await web_agent_application.build_web_agent_session_id_async(
            current_user, payload.session_id, service,
        )
        existing = await service.get(session_id)
        if existing is not None and (existing.user_id != str(current_user.id) or
                                     (existing.channel and existing.channel != NotificationChannel.WebAgent.value)):
            raise PermissionError("会话不存在或无权操作")
        source_version = None
        if payload.continue_from is not None:
            source_version = await _channel_history_version(payload.continue_from, current_user, persistence)
        snapshot = await persistence.async_prepare_history(
            session_id=session_id, user_id=str(current_user.id), continue_from=source_version,
            metadata=AgentHistorySessionMetadata(
                client_session_id=payload.session_id, username=current_user.name,
                channel=NotificationChannel.WebAgent.value, source=web_agent_application.WEB_AGENT_SOURCE,
                original_chat_id=None,
            ),
        )
    except PermissionError as error:
        raise HTTPException(status_code=404, detail="会话不存在或无权操作") from error
    except AgentHistoryConflictError as error:
        raise HTTPException(status_code=409, detail="会话历史已变化，请重新读取") from error
    return _SchemaResponse(success=True, data=_history_detail(snapshot))


@router.get(
    "/sessions/{session_id}",
    summary="获取 Agent 历史会话详情",
    response_model=_SchemaResponse[Union[AgentHistorySessionDetail, _SchemaAgentChatSessionDetail]],
)
async def get_agent_chat_session(
    session_id: str,
    response: HttpResponse,
    current_user: ApiPrincipal = Depends(require_agent_access),
    service: AgentChatService = Depends(get_agent_chat_service),
    persistence: AgentChatPersistenceService = Depends(get_agent_chat_persistence),
    history_version: int = Depends(get_agent_history_version),
    client_turn_id: Annotated[Optional[list[str]], Query(description="最多一百个不同的规范客户端输入 UUID")] = None,
) -> _SchemaResponse[Union[AgentHistorySessionDetail, dict[str, object]]]:
    """
    获取一条 Agent 历史会话详情。

    版本 2 下超级管理员可查看其他主体的展示快照，回执仅对会话所有者可见。

    :param session_id: Agent 会话 ID
    :param current_user: 当前登录用户
    :param service: Agent 会话应用服务
    :param response: 用独立响应头声明当前快照允许接续，兼容严格解析旧详情的客户端
    :param persistence: 在共享 worker 上读取同行版本、消息和回执的端口
    :param history_version: 经显式协商及部署能力校验的协议版本
    :param client_turn_id: 原始有序查询参数；版本 2 只接受最多一百个不同规范 UUID
    :return: 会话详情
    """
    user_id = str(current_user.id)
    before = web_agent_application.active_web_agent_displays(user_id)
    if history_version == 2:
        requested = _history_requested_ids(client_turn_id)
        try:
            snapshot = await persistence.async_read_history_session(
                session_id=session_id, user_id=user_id, client_turn_ids=requested,
            )
            if snapshot is None and current_user.is_superuser:
                snapshot = await persistence.async_view_history_session(session_id=session_id)
                # 其他会话的忙碌状态按实际所有者判断。
                before = frozenset()
        except AgentHistoryConflictError as error:
            raise HTTPException(status_code=409, detail="会话历史已变化，请重新读取") from error
        if snapshot is None:
            raise HTTPException(status_code=404, detail="会话不存在或无权访问")
        detail = _history_detail(snapshot, requested, before)
        if (current_user.is_superuser and not detail.is_processing and _is_channel_history(detail.channel)
                and any(row.role in ("user", "assistant") and row.content.strip() for row in detail.messages)):
            response.headers["X-MoviePilot-Agent-Continue"] = "1"
        return _SchemaResponse(success=True, data=detail)
    if isinstance(client_turn_id, list) and client_turn_id:
        raise HTTPException(status_code=400, detail="输入回执查询必须显式协商版本 2")
    chat = await web_agent_application.get_accessible_agent_chat(service, session_id, current_user)
    server_session_id = session_id
    if not chat:
        try:
            server_session_id = await web_agent_application.build_web_agent_session_id_async(
                current_user,
                session_id,
                service,
            )
        except PermissionError:
            return _SchemaResponse(success=False, message="会话不存在或无权访问")
        if server_session_id != session_id:
            chat = await web_agent_application.get_accessible_agent_chat(
                service,
                server_session_id,
                current_user,
            )
    if not chat:
        if _history_processing(server_session_id, user_id, before):
            return _SchemaResponse(
                success=True,
                data={
                    "session_id": server_session_id,
                    "client_session_id": session_id,
                    "messages": [],
                    "is_processing": True,
                },
            )
        return _SchemaResponse(success=False, message="会话不存在或无权访问")
    data = service.to_detail(chat).model_dump()
    data["is_processing"] = _history_processing(chat.session_id, user_id, before)
    return _SchemaResponse(success=True, data=data)


@router.put(
    "/sessions/{session_id}/display",
    summary="保存 Agent 展示会话",
    response_model=_SchemaResponse[Union[AgentHistorySessionDetail, _SchemaAgentChatSessionSummary]],
)
async def save_agent_chat_display(
    session_id: str,
    payload: Union[_SchemaAgentChatDisplaySaveRequest, AgentHistoryDisplaySaveRequest] = Depends(get_agent_history_display_request),
    current_user: ApiPrincipal = Depends(require_agent_access),
    service: AgentChatService = Depends(get_agent_chat_service),
    persistence: AgentChatPersistenceService = Depends(get_agent_chat_persistence),
    history_version: int = Depends(get_agent_history_version),
) -> _SchemaResponse[_SchemaAgentChatSessionSummary]:
    """
    保存前端聚合后的 Agent 展示消息。

    :param session_id: Agent 会话 ID
    :param payload: 展示消息保存请求
    :param current_user: 当前登录用户
    :param service: Agent 会话应用服务
    :param persistence: 共享 worker 上的原子 CAS 及遗留保存端口
    :param history_version: 经显式协商及部署能力校验的协议版本
    :return: 保存后的会话摘要
    """
    if history_version == 2:
        if not isinstance(payload, AgentHistoryDisplaySaveRequest):
            raise HTTPException(status_code=422, detail="版本 2 需要精确展示版本前置条件")
        try:
            snapshot = await persistence.async_read_history_session(
                session_id=session_id, user_id=str(current_user.id),
            )
            if snapshot is None:
                raise HTTPException(status_code=404, detail="会话不存在或无权访问")
            if snapshot.version.epoch != payload.expected_display_epoch:
                raise HTTPException(status_code=409, detail="会话实例已变化，请重新读取")
            if str(snapshot.version.revision) != payload.expected_display_revision:
                raise HTTPException(status_code=409, detail="展示版本已变化，请重新读取")
            snapshot = await persistence.async_replace_history(
                version=snapshot.version, title=payload.title,
                messages=[message.model_dump(exclude_unset=True) for message in payload.messages],
            )
        except AgentHistoryConflictError as error:
            raise HTTPException(status_code=409, detail="会话历史已变化，请重新读取") from error
        return _SchemaResponse(success=True, data=_history_detail(snapshot))
    existing_chat = await service.get_accessible(session_id, current_user)
    if existing_chat is None:
        unrestricted_chat = await service.get(session_id)
    else:
        unrestricted_chat = existing_chat
    if unrestricted_chat and existing_chat is None:
        return _SchemaResponse(success=False, message="会话不存在或无权访问")

    messages = [message.model_dump(exclude_none=True) for message in payload.messages]
    try:
        await web_agent_application.save_web_agent_display_snapshot(
            session_id=session_id,
            current_user=current_user,
            messages=messages,
            client_session_id=existing_chat.client_session_id if existing_chat else session_id,
            service=service,
            persistence=persistence,
        )
    except AgentHistoryPreconditionRequiredError as error:
        raise HTTPException(status_code=428, detail="保存此会话需要实例及展示版本前置条件") from error
    except AgentHistoryConflictError as error:
        raise HTTPException(status_code=409, detail="会话历史已变化，请重新读取") from error
    # 写入由独立 worker 事务完成，使用组合根登记的短会话服务复读，避免请求会话
    # 的 identity map 返回写入前的 ORM 快照。
    chat_service = get_configured_agent_chat_service()
    chat = await chat_service.get_accessible(session_id, current_user)
    if not chat:
        return _SchemaResponse(success=False, message="会话保存失败")
    return _SchemaResponse(success=True, data=chat_service.to_summary(chat))


@router.delete(
    "/sessions/{session_id}",
    summary="删除 Agent 历史会话",
    response_model=_SchemaResponse[None],
)
async def delete_agent_chat_session(
    session_id: str,
    current_user: ApiPrincipal = Depends(require_agent_access),
    service: AgentChatService = Depends(get_agent_chat_service),
) -> _SchemaResponse[None]:
    """
    删除一条 Agent 历史会话。

    :param session_id: Agent 会话 ID
    :param current_user: 当前登录用户
    :param service: Agent 会话应用服务
    :return: 删除结果
    """
    chat = await web_agent_application.get_accessible_agent_chat(service, session_id, current_user)
    if not chat:
        return _SchemaResponse(success=False, message="会话不存在或无权访问")
    deleted = await service.delete(session_id, current_user)
    return _SchemaResponse(success=deleted, message="删除成功" if deleted else "删除失败")


@router.post(
    "/sessions/{session_id}/stop",
    summary="停止 Web 智能助手当前任务",
    response_model=_SchemaResponse[_SchemaAgentSessionStopData],
)
async def stop_web_agent_session_task(
    session_id: str,
    current_user: ApiPrincipal = Depends(require_agent_access),
    service: AgentChatService = Depends(get_agent_chat_service),
) -> _SchemaResponse[dict[str, bool]]:
    """
    停止当前 Web 智能助手会话正在执行的任务。

    :param session_id: Agent 会话 ID
    :param current_user: 当前登录用户
    :param service: Agent 会话应用服务
    :return: 停止结果
    """
    try:
        server_session_id = await web_agent_application.build_web_agent_session_id_async(
            current_user,
            session_id,
            service,
        )
    except PermissionError:
        return _SchemaResponse(success=False, message="会话不存在或无权访问")
    chat = await web_agent_application.get_accessible_agent_chat(
        service,
        server_session_id,
        current_user,
    )
    if not chat and server_session_id != session_id:
        chat = await web_agent_application.get_accessible_agent_chat(service, session_id, current_user)
    if chat and not web_agent_application.can_access_agent_chat(chat, current_user):
        return _SchemaResponse(success=False, message="会话不存在或无权访问")

    manager = agent_application.get_running_agent_manager()
    stopped = await manager.stop_current_task(server_session_id) if manager else False
    return _SchemaResponse(
        success=True,
        data={"stopped": stopped},
        message="已停止" if stopped else "当前没有正在执行的任务",
    )


def _build_turn_event_payload(admission: AgentHistoryAdmission) -> dict[str, Any]:
    """
    从已提交的准入结果构造协议 2 公共 turn 事件对象，不包含内部请求摘要。

    :param admission: 持久化准入返回值
    :return: 符合 AcceptedTurn 或 CommittedTurn 合同的字典
    """
    version = admission.snapshot.version
    receipt = admission.receipt
    replayed = not admission.admitted
    if replayed and receipt.state == "committed":
        return {
            "client_turn_id": receipt.client_turn_id,
            "display_state": "committed",
            "server_turn_id": receipt.turn_id,
            "message_ids": list(receipt.message_ids),
            "commit_revision": str(receipt.commit_revision),
            "display_epoch": version.epoch,
            "display_revision": str(version.revision),
            "replayed": True,
        }
    return {
        "client_turn_id": receipt.client_turn_id,
        "display_state": "accepted",
        "server_turn_id": receipt.turn_id,
        "message_ids": [],
        "commit_revision": None,
        "display_epoch": version.epoch,
        "display_revision": str(version.revision),
        "replayed": replayed,
    }


def _stream_history_digest(
    session_id: str,
    payload: AgentHistoryStreamRequest,
) -> str:
    """
    对版本 2 流式请求的全部执行参数（不含 client_turn_id）计算稳定摘要。

    :param session_id: 已解析的规范服务端会话标识
    :param payload: 严格校验后的版本 2 流式请求
    :return: 小写十六进制 SHA-256 摘要
    """
    return agent_history_request_digest({
        "kind": "stream",
        "session_id": session_id,
        "text": payload.text,
        "display_text": payload.display_text,
        "images": list(payload.images) if payload.images is not None else None,
        "audio_refs": list(payload.audio_refs) if payload.audio_refs is not None else None,
        "files": (
            [item.model_dump(exclude_unset=True) for item in payload.files]
            if payload.files is not None
            else None
        ),
        "choice_selection": (
            payload.choice_selection.model_dump(exclude_unset=True)
            if payload.choice_selection is not None
            else None
        ),
        "original_message_id": payload.original_message_id,
        "original_chat_id": payload.original_chat_id,
        "echo_user": payload.echo_user,
    })


def _build_replayed_turn_sse(
    *,
    session_id: str,
    turn_event: dict[str, Any],
    locale: Optional[str],
) -> StreamingResponse:
    """
    为重复提交的同一版本 2 轮次仅回放原回执，绝不再次执行业务或修改状态。

    :param session_id: 规范服务端会话标识
    :param turn_event: 标记 replayed=True 的轮次回执事件对象
    :param locale: 当前请求语言环境
    :return: 仅包含 start 与 done 帧的 SSE 响应
    """

    async def replay_events() -> AsyncIterator[str]:
        """
        输出重放起始帧与结束帧。

        :yields: 已持久化的 start 回执和终止 done 事件
        """
        yield _build_web_agent_sse(
            "start", {"session_id": session_id, "turn": turn_event}, locale=locale,
        )
        yield _build_web_agent_sse("done", {}, locale=locale)

    return build_sse_response(replay_events())


async def _web_agent_stream_impl(
    payload: Union[_SchemaAgentWebChatRequest, AgentHistoryStreamRequest],
    request: Request,
    current_user: ApiPrincipal = Depends(require_agent_access),
    service: Optional[AgentChatService] = None,
    persistence: Optional[AgentChatPersistenceService] = None,
    history_turn: Optional[WebAgentHistoryTurnContext] = None,
    admit_history_turn: Optional[
        Callable[[], Coroutine[Any, Any, tuple[Optional[WebAgentHistoryTurnContext], Optional[dict[str, Any]]]]]
    ] = None,
) -> StreamingResponse:
    """
    把 FastAPI 对话请求映射为 Application 事件流并完成 SSE framing。

    版本 2 准入回执附加到 Application 的起始事件；旧版请求不携带轮次上下文。

    :param payload: 旧版或严格校验后的版本 2 对话请求
    :param request: 当前 HTTP 请求，用于断线检测和响应语言
    :param current_user: 当前可信登录用户
    :param service: Agent 会话查询服务；未注入时从组合根读取
    :param persistence: Agent 历史持久化服务；未注入时从组合根读取
    :param history_turn: 已提交准入的版本 2 轮次上下文；旧版请求为 None
    :param admit_history_turn: 版本 2 延迟准入回调，在校验与音频准备后由用例触发
    :return: 浏览器可消费的 SSE 响应
    """
    if not isinstance(service, AgentChatService):
        service = get_configured_agent_chat_service()
    if not isinstance(persistence, AgentChatPersistenceService):
        persistence = get_configured_agent_chat_persistence()

    async def is_disconnected() -> bool:
        """
        读取当前 HTTP 连接状态；直接函数调用时按未断线处理。
        """
        callback = getattr(request, "is_disconnected", None)
        return bool(await callback()) if callable(callback) else False

    choice_selection: Optional[dict[str, Any]] = (
        payload.choice_selection.model_dump(exclude_unset=True)
        if isinstance(payload.choice_selection, AgentHistorySelection)
        else payload.choice_selection
    )
    result = await web_agent_application.build_web_agent_stream(
        web_agent_application.WebAgentStreamCommand(
            text=payload.text,
            display_text=payload.display_text,
            session_id=payload.session_id,
            images=list(payload.images or []),
            audio_refs=list(payload.audio_refs or []),
            files=[file.model_dump(exclude_none=True) for file in (payload.files or [])],
            choice_selection=choice_selection,
            original_message_id=payload.original_message_id,
            original_chat_id=payload.original_chat_id,
            echo_user=payload.echo_user,
            history_turn=history_turn,
        ),
        current_user=current_user,
        is_disconnected=is_disconnected,
        protected_transport_supported=(getattr(request, "headers", {}).get("X-MoviePilot-Agent-Interaction") == "1"),
        service=service,
        persistence=persistence,
        admit_history_turn=admit_history_turn,
    )
    locale = LocaleHelper.get_locale_from_request(request)

    async def sse_events() -> AsyncIterator[str]:
        """
        把 Application 事件编码为浏览器可消费的 SSE 帧。
        """
        try:
            async for event in result.events:
                event_payload = dict(event)
                event_type = str(event_payload.pop("type", ""))
                if event_type == "heartbeat":
                    yield ": heartbeat\n\n"
                    continue
                yield _build_web_agent_sse(
                    event_type,
                    event_payload,
                    locale=locale,
                )
        finally:
            aclose = getattr(result.events, "aclose", None)
            if callable(aclose):
                await aclose()

    return build_sse_response(
        sse_events(),
        headers=({"X-MoviePilot-Agent-Control": result.control} if result.control else None),
    )


async def _handle_web_agent_stream_v2(
    *,
    payload: AgentHistoryStreamRequest,
    request: Request,
    current_user: ApiPrincipal,
    persistence: AgentChatPersistenceService,
) -> StreamingResponse:
    """
    在版本 2 流式对话执行前核对会话实例并执行持久化轮次准入，重复请求仅回放回执。

    :param payload: 严格校验后的版本 2 流式请求
    :param request: 当前 HTTP 请求
    :param current_user: 当前可信登录用户
    :param persistence: 共享版本历史持久化服务
    :return: 绑定轮次或仅回放回执的 SSE 响应
    :raises HTTPException: 会话不存在返回 404，实例或轮次摘要冲突返回 409
    """
    service = get_configured_agent_chat_service()
    try:
        session_id = await web_agent_application.build_web_agent_session_id_async(
            current_user, payload.session_id, service,
        )
    except PermissionError as err:
        raise HTTPException(status_code=404, detail="会话不存在或无权访问") from err
    snapshot = await persistence.async_read_history_session(
        session_id=session_id,
        user_id=str(current_user.id),
        client_turn_ids=(payload.client_turn_id,),
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="会话不存在或无权访问")
    if snapshot.version.epoch != payload.expected_display_epoch:
        raise HTTPException(status_code=409, detail="会话实例已变化，请重新读取")

    prompt = payload.text.strip()
    manager = agent_application.get_running_agent_manager()
    is_secret_control = (
        prompt in {"确认", "取消"}
        and not payload.images
        and not payload.audio_refs
        and not payload.files
        and manager is not None
        and manager.matches_secret_confirmation(
            session_id,
            str(current_user.id),
            channel=NotificationChannel.WebAgent.value,
            source=web_agent_application.WEB_AGENT_SOURCE,
        )
    )
    if is_secret_control:
        # 敏感确认控制帧不进入普通历史快照，避免伪造轮次准入。
        return await _web_agent_stream_impl(
            payload, request, current_user, service=service, persistence=persistence,
        )

    request_digest = _stream_history_digest(session_id, payload)
    if snapshot.receipts:
        existing = snapshot.receipts[0]
        if existing.request_digest != request_digest:
            raise HTTPException(status_code=409, detail="输入身份已绑定另一组执行参数")
        turn_event = _build_turn_event_payload(
            AgentHistoryAdmission(snapshot=snapshot, receipt=existing, admitted=False)
        )
        return _build_replayed_turn_sse(
            session_id=session_id,
            turn_event=turn_event,
            locale=LocaleHelper.get_locale_from_request(request),
        )

    async def admit_history_turn() -> tuple[Optional[WebAgentHistoryTurnContext], Optional[dict[str, Any]]]:
        """
        在输入校验、就绪检查与音频准备全部完成后再落库轮次准入。
        """
        admission = await persistence.async_admit_history(
            version=snapshot.version,
            client_turn_id=payload.client_turn_id,
            request_digest=request_digest,
        )
        turn_event = _build_turn_event_payload(admission)
        if not admission.admitted:
            return None, turn_event
        return WebAgentHistoryTurnContext(
            version=admission.snapshot.version,
            client_turn_id=payload.client_turn_id,
            request_digest=request_digest,
            turn_event=turn_event,
            existing_messages_json=admission.snapshot.messages_json,
        ), None

    try:
        return await _web_agent_stream_impl(
            payload,
            request,
            current_user,
            service=service,
            persistence=persistence,
            admit_history_turn=admit_history_turn,
        )
    except AgentHistoryConflictError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err


@router.post(
    "/stream",
    summary="Web智能助手流式对话",
    response_model=None,
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "Agent SSE 事件流",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
)
async def web_agent_stream(
    payload: Annotated[
        Union[_SchemaAgentWebChatRequest, AgentHistoryStreamRequest],
        Depends(_get_agent_history_stream_request),
    ],
    request: Request,
    current_user: ApiPrincipal = Depends(require_agent_access),
    persistence: AgentChatPersistenceService = Depends(get_agent_chat_persistence),
    history_version: int = Depends(get_agent_history_version),
) -> StreamingResponse:
    """
    Web 智能助手流式对话的稳定公开路由入口。

    :param payload: 旧版或经协商的严格版本 2 业务输入
    :param request: 当前 HTTP 请求，用于连接状态和受保护交互协商
    :param current_user: 可信登录用户
    :param persistence: 共享有界历史持久化端口
    :param history_version: 经能力与协商校验的协议版本
    :return: 旧版或携带轮次绑定的版本 2 SSE 流
    """
    if history_version == 2:
        if not isinstance(payload, AgentHistoryStreamRequest):
            raise HTTPException(status_code=422, detail="版本 2 需要严格轮次与实例参数")
        return await _handle_web_agent_stream_v2(
            payload=payload,
            request=request,
            current_user=current_user,
            persistence=persistence,
        )
    return await _web_agent_stream_impl(
        payload,
        request,
        current_user,
        persistence=persistence,
    )
