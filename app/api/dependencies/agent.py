"""
Agent 与消息查询依赖。
"""

import email.message
from typing import Optional, Union, cast

from fastapi import Body, Depends, Header, HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.context import (
    get_agent_chat_repository,
    get_agent_chat_runtime,
    get_agent_chat_transaction,
    get_async_session,
    get_host_runtime,
)
from app.application.messaging.chat import (
    AgentChatPersistenceService,
    AgentChatService,
    AsyncAgentChatRepository,
    AsyncUnitOfWork,
)
from app.application.messaging.message import (
    AsyncMessageQueryRepository,
    MessageQueryService,
)
from app.schemas.agent import (
    AgentChatDisplaySaveRequest,
    AgentHistoryCapabilities,
    AgentHistoryDisplaySaveRequest,
)
from app.schemas.common import JsonData
from app.startup.composition.context import AgentChatRuntime, HostRuntime

AGENT_HISTORY_HEADER = "X-MoviePilot-Agent-History"


def is_agent_history_json_content_type(value: Optional[str]) -> bool:
    """
    对齐 FastAPI 的 application/json 和 application/*+json 媒体类型识别。

    :param value: 原始 Content-Type 请求头，缺失时保留既有正文检查
    :return: 该正文应按 JSON 检查是否包含未协商的历史字段
    """
    if not value:
        return True
    message = email.message.Message()
    message["content-type"] = value
    subtype = message.get_content_subtype()
    return message.get_content_maintype() == "application" and (subtype == "json" or subtype.endswith("+json"))


def get_agent_history_capabilities() -> AgentHistoryCapabilities:
    """
    宣告可显式协商的历史版本，未携带版本头的请求仍使用旧版。

    :return: 只读静态能力，不初始化服务或创建会话
    """
    return AgentHistoryCapabilities(history_versions=[2])


def get_agent_history_version(
    history_header: Optional[str] = Header(None, alias=AGENT_HISTORY_HEADER),
    capabilities: AgentHistoryCapabilities = Depends(get_agent_history_capabilities),
) -> int:
    """
    显式解析请求版本并验证完整部署能力，不从正文猜测协议版本。

    :param history_header: 原始历史协商请求头；缺省保持旧版
    :param capabilities: 当前部署能力，可由隔离测试显式注入
    :return: 旧版 1 或明确请求并已启用的 2
    :raises HTTPException: 未知版本或当前部署尚未完整支持版本 2
    """
    if history_header is None:
        return 1
    if history_header != "2":
        raise HTTPException(status_code=400, detail="不支持的 Agent 历史协议版本")
    if 2 not in capabilities.history_versions:
        raise HTTPException(status_code=501, detail="Agent 历史协议版本 2 尚未启用")
    return 2


def get_agent_history_display_request(
    payload: dict[str, JsonData] = Body(...),
    history_version: int = Depends(get_agent_history_version),
) -> Union[AgentChatDisplaySaveRequest, AgentHistoryDisplaySaveRequest]:
    """
    按协商版本选择唯一输入模型，禁止非法 v2 回退到宽松的旧版模型。

    :param payload: FastAPI 已解码的对象正文
    :param history_version: 经过能力校验的明确协议版本
    :return: 对应版本的类型化保存请求
    :raises RequestValidationError: 正文不满足所选协议的严格合同
    """
    model = AgentHistoryDisplaySaveRequest if history_version == 2 else AgentChatDisplaySaveRequest
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        issues = [{**issue, "loc": ("body", *issue["loc"])} for issue in error.errors()]
        raise RequestValidationError(issues) from error


def get_agent_chat_service(
    chat_repository: AsyncAgentChatRepository = Depends(get_agent_chat_repository),
    unit_of_work: AsyncUnitOfWork = Depends(get_agent_chat_transaction),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> AgentChatService:
    """
    组装类型化 Agent 会话历史查询和删除服务。
    """
    return AgentChatService(chat_repository, unit_of_work, recall=runtime.agent.recall)


def get_agent_chat_persistence(
    runtime: AgentChatRuntime = Depends(get_agent_chat_runtime),
) -> AgentChatPersistenceService:
    """
    从类型化 Agent 运行时获取有界会话写入端口。
    """
    return runtime.persistence


def get_message_query_service(
    db: AsyncSession = Depends(get_async_session),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> MessageQueryService:
    """
    组装消息历史异步查询服务。
    """
    return MessageQueryService(
        repository=cast(AsyncMessageQueryRepository, runtime.messaging.repository(db)),
    )
