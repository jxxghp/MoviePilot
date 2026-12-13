"""
AI智能体相关数据模型。
"""

from datetime import datetime
from typing import Annotated as _Annotated
from typing import Literal, Optional, Union
from typing import Self as _Self

from pydantic import AfterValidator as _AfterValidator
from pydantic import BaseModel, ConfigDict, Field, field_serializer
from pydantic import field_validator as _field_validator
from pydantic import model_validator as _model_validator

from app.schemas.common import JsonData

# 版本历史在传输层使用规范文本；禁止 UUID 自动转换或 JavaScript 数值精度损失。
AgentHistoryUUID = _Annotated[str, Field(
    strict=True, min_length=36, max_length=36,
    pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
)]
AgentHistoryRevision = _Annotated[str, Field(
    strict=True, pattern=r"^(?:0|[1-9][0-9]*)$",
    json_schema_extra={"not": {"pattern": "[^0-9]"}},
)]
AgentHistoryMessageID = _Annotated[str, Field(strict=True, min_length=1)]


class _AgentHistoryContract(BaseModel):
    """
    版本历史专用严格边界，拒绝未知字段和隐式类型转换，不改变旧版模型。
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class AgentHistoryUnknownReceipt(_AgentHistoryContract):
    """
    未找到输入回执时的真实未知状态，不据此发放业务重试资格。
    """

    client_turn_id: AgentHistoryUUID = Field(description="本次查询的客户端输入 UUID")
    display_state: Literal["unknown"] = Field(description="尚无可确认的持久化输入记录")


class AgentHistoryAcceptedReceipt(_AgentHistoryContract):
    """
    已提交准入但展示结果未确认的回执，不代表排队、应用或执行成功。
    """

    client_turn_id: AgentHistoryUUID = Field(description="原请求提交的客户端输入 UUID")
    display_state: Literal["accepted"] = Field(description="准入已持久化，展示提交仍未知")
    server_turn_id: AgentHistoryUUID = Field(description="首次准入产生的稳定服务端轮次 UUID")
    message_ids: list[AgentHistoryMessageID] = Field(max_length=0, description="尚未提交展示时必须为空")
    commit_revision: None = Field(description="尚未提交展示时必须为 null")


class AgentHistoryCommittedReceipt(_AgentHistoryContract):
    """
    与展示在同一事务提交的轮次事实；消息后来被明确删除也不撤销该事实。
    """

    client_turn_id: AgentHistoryUUID = Field(description="原请求提交的客户端输入 UUID")
    display_state: Literal["committed"] = Field(description="本轮展示及对应回执已原子提交")
    server_turn_id: AgentHistoryUUID = Field(description="首次准入产生的稳定服务端轮次 UUID")
    message_ids: list[AgentHistoryMessageID] = Field(min_length=1, description="本输入对应的有序、非重复展示身份")
    commit_revision: AgentHistoryRevision = Field(description="本轮展示提交时的规范十进制版本")

    @_field_validator("message_ids")
    @classmethod
    def validate_unique_messages(cls, value: list[str]) -> list[str]:
        """
        拒绝重复 wire ID，不能把多条展示静默折叠成另一份提交事实。
        """
        if len(value) != len(set(value)):
            raise ValueError("提交回执包含重复展示身份")
        return value


AgentHistoryTurnReceipt = _Annotated[
    Union[AgentHistoryUnknownReceipt, AgentHistoryAcceptedReceipt, AgentHistoryCommittedReceipt],
    Field(discriminator="display_state"),
]


class AgentHistoryMetadata(_AgentHistoryContract):
    """
    同一数据库行快照的实例、版本和指定输入回执，不暴露执行请求摘要。
    """

    version: Literal[2] = Field(description="明确协商并确认的历史协议版本")
    display_epoch: AgentHistoryUUID = Field(description="本次实际会话实例的规范 UUID")
    display_revision: AgentHistoryRevision = Field(description="当前展示快照的规范十进制版本")
    turn_receipts: list[AgentHistoryTurnReceipt] = Field(max_length=100, description="按查询顺序返回的独立输入回执")

    @_field_validator("version", mode="before")
    @classmethod
    def validate_version_type(cls, value: object) -> object:
        """
        字面量版本也必须是整数，拒绝浮点数或布尔值借相等比较通过。
        """
        if type(value) is not int:
            raise ValueError("历史协议版本必须是整数")
        return value

    @_model_validator(mode="after")
    def validate_snapshot_receipts(self) -> _Self:
        """
        每个输入与服务端轮次只返回一次，提交版本不能晚于当前同行快照。

        使用长度和字典序比较规范十进制文本，不把无界输入转换为整数。
        """
        clients: set[str] = set()
        servers: set[str] = set()
        for receipt in self.turn_receipts:
            if receipt.client_turn_id in clients:
                raise ValueError("历史快照包含重复输入回执")
            clients.add(receipt.client_turn_id)
            if isinstance(receipt, AgentHistoryUnknownReceipt):
                continue
            if receipt.server_turn_id in servers:
                raise ValueError("不同输入不能复用服务端轮次身份")
            servers.add(receipt.server_turn_id)
            if isinstance(receipt, AgentHistoryCommittedReceipt):
                committed, current = receipt.commit_revision, self.display_revision
                if (len(committed), committed) > (len(current), current):
                    raise ValueError("轮次提交版本晚于历史快照")
        return self


class AgentHistoryCapabilities(_AgentHistoryContract):
    """
    只有全部发送与写入路径接齐后才能宣告历史版本，目前默认不启用。
    """

    history_versions: list[Literal[2]] = Field(default_factory=list, max_length=1, description="当前可完整使用的协议版本；空列表表示尚未启用")

    @_field_validator("history_versions", mode="before")
    @classmethod
    def validate_version_types(cls, value: object) -> object:
        """
        能力列表保持原生 JSON 整数，拒绝浮点版本被字面量枚举接受。
        """
        if isinstance(value, list) and any(type(item) is not int for item in value):
            raise ValueError("历史能力版本必须是整数")
        return value


class AgentHistoryPrepareRequest(_AgentHistoryContract):
    """
    用户显式创建或打开会话的准备请求，不接纳业务输入或恢复旧执行资格。
    """

    session_id: str = Field(min_length=1, pattern=r"\S", description="客户端种子或已知规范会话标识，不包含账号归属且不能为纯空白")

    @_field_validator("session_id")
    @classmethod
    def validate_nonblank_session(cls, value: str) -> str:
        """
        拒绝纯空白种子，避免会话解析把每次重试替换成新随机实例。

        :param value: 已完成严格文本校验的原始客户端种子或规范身份
        :return: 原始非空白文本，归一化由现有会话身份规则处理
        :raises ValueError: 原始身份只包含可被 strip 移除的空白字符
        """
        if not value.strip():
            raise ValueError("准备会话身份不能为纯空白")
        return value


class AgentHistoryReadQuery(_AgentHistoryContract):
    """
    一次同行快照查询的输入身份集合；上限只作用于本次查询，不截断历史。
    """

    client_turn_id: list[AgentHistoryUUID] = Field(default_factory=list, max_length=100, description="按请求顺序查询的最多一百个不同输入 UUID")

    @_field_validator("client_turn_id")
    @classmethod
    def validate_unique_inputs(cls, value: list[str]) -> list[str]:
        """
        重复输入视为请求错误，不静默去重改变响应覆盖范围。
        """
        if len(value) != len(set(value)):
            raise ValueError("历史查询输入身份重复")
        return value


class AgentState(BaseModel):
    """
    AI智能体状态模型。
    """

    session_id: str = Field(description="会话ID")
    current_task: Optional[str] = Field(default=None, description="当前任务")
    is_thinking: bool = Field(default=False, description="是否正在思考")
    last_activity: datetime = Field(default_factory=datetime.now, description="最后活动时间")

    model_config = ConfigDict()

    @field_serializer("last_activity", when_used="json")
    def serialize_datetime(self, value: datetime) -> str:
        """
        将最后活动时间序列化为 ISO 8601 字符串。

        :param value: 需要写入 JSON 的最后活动时间
        :return: 包含日期和时间的 ISO 8601 文本
        """
        return value.isoformat()


class UserMessage(BaseModel):
    """
    用户消息模型。
    """

    session_id: str = Field(description="会话ID")
    content: str = Field(description="消息内容")
    user_id: Optional[str] = Field(default=None, description="用户ID")
    channel: Optional[str] = Field(default=None, description="消息渠道")
    source: Optional[str] = Field(default=None, description="消息来源")


class ToolResult(BaseModel):
    """
    工具执行结果模型。
    """

    session_id: str = Field(description="会话ID")
    call_id: str = Field(description="调用ID")
    success: bool = Field(description="是否成功")
    result: Optional[str] = Field(default=None, description="执行结果")
    error: Optional[str] = Field(default=None, description="错误信息")


class AgentMcpServerConfig(BaseModel):
    """
    Agent 外部 MCP 服务器配置。
    """

    id: str = Field(..., description="服务器唯一 ID")
    name: str = Field(..., description="服务器显示名称")
    enabled: bool = Field(default=True, description="是否启用")
    transport: Literal["stdio", "sse", "http", "streamable_http"] = Field(default="stdio", description="MCP 传输协议")
    description: Optional[str] = Field(None, description="服务器说明")
    command: Optional[str] = Field(None, description="stdio 启动命令")
    args: list[str] = Field(default_factory=list, description="stdio 启动参数")
    env: dict[str, str] = Field(default_factory=dict, description="stdio 环境变量")
    url: Optional[str] = Field(None, description="HTTP/SSE MCP 入口地址")
    headers: dict[str, str] = Field(default_factory=dict, description="HTTP 请求头")
    timeout: int = Field(default=30, description="连接和调用超时时间（秒）")
    tool_prefix: Optional[str] = Field(None, description="注入 Agent 的工具名前缀")
    require_admin: bool = Field(default=True, description="是否仅管理员可调用")


class AgentMcpServersSaveRequest(BaseModel):
    """
    Agent 外部 MCP 服务器保存请求。
    """

    servers: list[AgentMcpServerConfig] = Field(default_factory=list, description="MCP 服务器配置列表")


class AgentMcpServerTestRequest(BaseModel):
    """
    Agent 外部 MCP 服务器测试请求。
    """

    server: AgentMcpServerConfig = Field(..., description="待测试的 MCP 服务器配置")


class AgentMcpServerToolInfo(BaseModel):
    """
    Agent 外部 MCP 工具摘要。
    """

    name: str = Field(..., description="原始 MCP 工具名称")
    agent_tool_name: str = Field(..., description="注入 Agent 后的工具名称")
    description: str = Field(default="", description="工具说明")
    input_schema: dict[str, JsonData] = Field(default_factory=dict, description="工具参数 Schema")


class AgentMcpServerTestResult(BaseModel):
    """
    Agent 外部 MCP 服务器测试结果。
    """

    success: bool = Field(..., description="测试是否成功")
    message: str = Field(default="", description="测试消息")
    tools: list[AgentMcpServerToolInfo] = Field(default_factory=list, description="工具列表")
    tool_count: int = Field(default=0, description="工具数量")


class AgentChatAttachment(BaseModel):
    """
    Agent 会话展示附件。
    """

    kind: str = Field(..., description="附件类型")
    url: str = Field(..., description="附件访问地址")
    download_url: Optional[str] = Field(None, description="附件下载地址")
    name: Optional[str] = Field(None, description="附件名称")
    mime_type: Optional[str] = Field(None, description="MIME 类型")
    size: Optional[int] = Field(None, description="附件大小，单位为字节")
    sha256: Optional[str] = Field(None, description="附件完整内容的 SHA-256 摘要")
    local_path: Optional[str] = Field(None, description="服务端本地路径")


class AgentChatToolCall(BaseModel):
    """
    Agent 会话工具调用展示项。
    """

    id: str = Field(..., description="展示 ID")
    tool_name: Optional[str] = Field(None, description="工具名称")
    message: str = Field(..., description="工具提示")
    status: str = Field(default="done", description="工具状态")


class AgentChatMessageSegment(BaseModel):
    """
    Agent 会话消息中的有序展示片段。
    """

    type: str = Field(..., description="片段类型")
    content: str = Field(default="", description="文本片段内容")
    toolIndex: Optional[int] = Field(None, description="工具提示索引")


class AgentChatChoiceButton(BaseModel):
    """
    Agent 会话选择按钮。
    """

    label: str = Field(..., description="按钮文案")
    callback_data: str = Field(..., description="回调数据")
    description: Optional[str] = Field(None, description="选项描述")


class AgentChatChoiceSelection(BaseModel):
    """
    Agent 会话中用户选择的展示快照。
    """

    choice_id: str = Field(..., description="选择卡片 ID")
    title: Optional[str] = Field(None, description="标题")
    prompt: str = Field(default="", description="提示语")
    buttons: list[AgentChatChoiceButton] = Field(default_factory=list, description="按钮列表")
    button_rows: list[list[AgentChatChoiceButton]] = Field(default_factory=list, description="按钮行")
    selected_label: Optional[str] = Field(None, description="已选择文案")
    selected_value: Optional[str] = Field(None, description="已选择值")
    selected_description: Optional[str] = Field(None, description="已选择描述")


class AgentChatChoiceCard(BaseModel):
    """
    Agent 会话选择卡片。
    """

    id: str = Field(..., description="选择卡片 ID")
    title: Optional[str] = Field(None, description="标题")
    prompt: str = Field(default="", description="提示语")
    buttons: list[AgentChatChoiceButton] = Field(default_factory=list, description="按钮列表")
    button_rows: list[list[AgentChatChoiceButton]] = Field(default_factory=list, description="按钮行")
    status: str = Field(default="pending", description="选择状态")
    selected_label: Optional[str] = Field(None, description="已选择文案")
    selected_value: Optional[str] = Field(None, description="已选择值")
    selected_description: Optional[str] = Field(None, description="已选择描述")


class AgentChatMessage(BaseModel):
    """
    Agent 会话展示消息。
    """

    id: str = Field(..., description="展示消息 ID")
    role: str = Field(..., description="消息角色")
    content: str = Field(default="", description="消息文本")
    createdAt: Union[int, float] = Field(..., description="创建时间戳")
    status: str = Field(default="done", description="消息状态")
    tools: list[AgentChatToolCall] = Field(default_factory=list, description="工具提示列表")
    segments: list[AgentChatMessageSegment] = Field(default_factory=list, description="有序展示片段")
    attachments: list[AgentChatAttachment] = Field(default_factory=list, description="附件列表")
    choices: list[AgentChatChoiceCard] = Field(default_factory=list, description="选择卡片列表")
    choice_selection: Optional[AgentChatChoiceSelection] = Field(None, description="用户选择项快照")
    steering_message_id: Optional[str] = Field(None, description="运行中补充消息的稳定标识")


class AgentChatSession(BaseModel):
    """
    Agent 会话历史详情。
    """

    id: Optional[int] = Field(None, description="数据库 ID")
    session_id: str = Field(..., description="Agent 内部会话 ID")
    client_session_id: Optional[str] = Field(None, description="客户端原始会话 ID")
    title: Optional[str] = Field(None, description="会话标题")
    preview: Optional[str] = Field(None, description="会话预览")
    channel: Optional[str] = Field(None, description="消息渠道")
    source: Optional[str] = Field(None, description="渠道来源")
    user_id: Optional[str] = Field(None, description="用户 ID")
    username: Optional[str] = Field(None, description="用户名")
    original_chat_id: Optional[str] = Field(None, description="原聊天 ID")
    message_count: int = Field(default=0, description="展示消息数量")
    created_at: Optional[datetime | str] = Field(None, description="创建时间")
    updated_at: Optional[datetime | str] = Field(None, description="更新时间")
    messages: list[AgentChatMessage] = Field(default_factory=list, description="展示消息列表")


class AgentChatDisplaySaveRequest(BaseModel):
    """
    Agent 会话展示消息保存请求。
    """

    messages: list[AgentChatMessage] = Field(default_factory=list, description="展示消息列表")
    title: Optional[str] = Field(None, description="会话标题")


class AgentMcpServerListData(BaseModel):
    """
    Agent MCP 服务器列表与启用统计。
    """

    servers: list[AgentMcpServerConfig] = Field(default_factory=list, description="服务器列表")
    enabled_count: int = Field(default=0, description="已启用服务器数量")
    total_count: int = Field(default=0, description="服务器总数")


class AgentChatUploadAttachment(AgentChatAttachment):
    """
    Web Agent 上传完成后的附件描述。
    """

    ref: str = Field(description="供 Agent 消费的附件引用")
    status: str = Field(default="ready", description="附件处理状态")


class AgentWebChoiceFeedback(BaseModel):
    """
    Web Agent 选择回调的反馈快照。
    """

    request_id: str = Field(description="选择请求 ID")
    title: Optional[str] = Field(default=None, description="选择标题")
    prompt: str = Field(default="", description="选择提示")
    selected_label: str = Field(description="已选择文案")
    selected_value: str = Field(description="已选择值")
    selected_description: Optional[str] = Field(default=None, description="已选择说明")
    buttons: list[AgentChatChoiceButton] = Field(default_factory=list, description="按钮列表")
    button_rows: list[list[AgentChatChoiceButton]] = Field(default_factory=list, description="按钮行")


class AgentWebCallbackData(BaseModel):
    """
    Web Agent 按钮回调后供前端继续发送的数据。
    """

    message: str = Field(description="下一条用户消息")
    already_selected: bool = Field(default=False, description="选择是否已领取执行；为 True 时仅恢复首次反馈，不再派发消息")
    display_message: str = Field(default="", description="前端展示消息")
    session_id: Optional[str] = Field(default=None, description="Agent 会话 ID")
    traditional: bool = Field(default=False, description="是否为传统消息链回调")
    original_message_id: Optional[str | int] = Field(default=None, description="原消息 ID")
    original_chat_id: Optional[str | int] = Field(default=None, description="原聊天 ID")
    choice_selection: Optional[AgentChatChoiceSelection] = Field(default=None, description="选择结果快照")
    feedback: Optional[AgentWebChoiceFeedback] = Field(default=None, description="选择反馈")


class AgentWebCommandInfo(BaseModel):
    """
    Web Agent 可用斜杠命令摘要。
    """

    command: str = Field(description="命令")
    description: str = Field(default="", description="命令说明")
    category: str = Field(default="其他", description="命令分类")
    type: str = Field(default="", description="命令类型")
    pid: Optional[str | int] = Field(default=None, description="插件 ID")


class AgentCommandRunRequest(BaseModel):
    """
    通过 Agent API 触发斜杠命令的请求。
    """

    command: str = Field(description="要执行的完整斜杠命令")


class AgentCommandRunData(BaseModel):
    """
    斜杠命令进入事件队列后的稳定回执。
    """

    message: str = Field(description="命令触发结果")
    command: str = Field(description="规范化后的完整命令")
    command_desc: str = Field(default="", description="命令说明")
    plugin_id: Optional[str] = Field(default=None, description="命令所属插件 ID")


class AgentChatSessionSummary(BaseModel):
    """
    Agent 历史会话摘要。
    """

    id: Optional[int] = Field(default=None, description="数据库 ID")
    session_id: str = Field(description="Agent 内部会话 ID")
    client_session_id: Optional[str] = Field(default=None, description="客户端会话 ID")
    title: Optional[str] = Field(default=None, description="会话标题")
    channel: Optional[str] = Field(default=None, description="消息渠道")
    source: Optional[str] = Field(default=None, description="渠道来源")
    user_id: Optional[str] = Field(default=None, description="用户 ID")
    username: Optional[str] = Field(default=None, description="用户名")
    original_chat_id: Optional[str] = Field(default=None, description="原聊天 ID")
    message_count: int = Field(default=0, description="展示消息数量")
    created_at: Optional[datetime | str] = Field(default=None, description="创建时间")
    updated_at: Optional[datetime | str] = Field(default=None, description="更新时间")


class AgentChatSessionDetail(AgentChatSessionSummary):
    """
    Agent 历史会话详情。
    """

    messages: list[AgentChatMessage] = Field(default_factory=list, description="展示消息列表")
    is_processing: bool = Field(default=False, description="会话是否正在处理")


class AgentHistoryAttachment(AgentChatAttachment, _AgentHistoryContract):
    """
    版本历史附件完整投影，保留公共 wire 字段并拒绝未知属性。
    """

    kind: str = Field(min_length=1, description="非空附件类型")
    url: str = Field(min_length=1, description="非空访问地址")
    ref: Optional[str] = Field(None, min_length=1, description="原始附件引用")
    download_url: Optional[str] = Field(None, min_length=1, description="附件下载地址")
    mime_type: Optional[str] = Field(None, min_length=1, description="附件 MIME 类型")
    size: Optional[int] = Field(None, ge=0, description="服务端实际文件大小")
    sha256: Optional[str] = Field(None, pattern=r"^[a-fA-F0-9]{64}$", description="附件内容摘要")
    status: Optional[str] = Field(None, description="附件处理状态")


class AgentHistoryTool(AgentChatToolCall, _AgentHistoryContract):
    """
    严格保留工具提示的公共字段。
    """

    id: AgentHistoryMessageID = Field(description="稳定工具提示身份")


class AgentHistoryTextSegment(_AgentHistoryContract):
    """
    文本展示片段，不允许引用工具索引。
    """

    type: Literal["text"] = Field(description="文本片段类型")
    content: str = Field(description="完整文本内容，允许显式清空")
    toolIndex: None = Field(None, description="文本片段没有工具索引")


class AgentHistoryToolSegment(_AgentHistoryContract):
    """
    工具展示片段，必须携带非负的工具索引。
    """

    type: Literal["tool"] = Field(description="工具片段类型")
    content: str = Field("", description="可选工具展示文本")
    toolIndex: int = Field(ge=0, description="对应工具提示的数组索引")


class AgentHistoryButton(AgentChatChoiceButton, _AgentHistoryContract):
    """
    选择按钮严格边界，不接受空操作身份。
    """

    label: str = Field(min_length=1, description="非空按钮文案")
    callback_data: str = Field(min_length=1, description="非空回调数据")


class _AgentHistoryChoiceContent(_AgentHistoryContract):
    """
    选择卡片及首次选择共用的严格公共展示内容。
    """

    title: Optional[str] = Field(None, description="选择标题")
    prompt: str = Field("", description="选择提示")
    buttons: list[AgentHistoryButton] = Field(default_factory=list, description="严格按钮列表")
    button_rows: list[list[AgentHistoryButton]] = Field(default_factory=list, description="严格按钮行")
    selected_label: Optional[str] = Field(None, description="首次已选文案")
    selected_value: Optional[str] = Field(None, description="首次已选操作值")
    selected_description: Optional[str] = Field(None, description="首次已选说明")


class AgentHistorySelection(_AgentHistoryChoiceContent):
    """
    用户首次选择的完整公共展示快照。
    """

    choice_id: AgentHistoryMessageID = Field(description="选择卡片稳定身份")


class AgentHistoryChoice(_AgentHistoryChoiceContent):
    """
    选择卡片严格公共投影，允许空集合明确移除旧按钮。
    """

    id: AgentHistoryMessageID = Field(description="选择卡片稳定身份")
    status: str = Field("pending", description="选择卡片当前状态")


class AgentHistoryMessage(_AgentHistoryContract):
    """
    版本历史复用既有 Message wire 全集，所有嵌套对象均严格校验。
    """

    id: AgentHistoryMessageID = Field(description="非空展示消息身份")
    role: Literal["user", "assistant", "system"] = Field(description="合法公共消息角色")
    content: str = Field("", description="完整正文，空字符串允许明确清空")
    createdAt: Union[int, float] = Field(description="公共展示创建时间戳")
    status: str = Field("done", description="公共展示状态")
    tools: list[AgentHistoryTool] = Field(default_factory=list, description="完整工具提示")
    segments: list[Union[AgentHistoryTextSegment, AgentHistoryToolSegment]] = Field(default_factory=list, description="有序展示片段")
    attachments: list[AgentHistoryAttachment] = Field(default_factory=list, description="完整公共附件")
    choices: list[AgentHistoryChoice] = Field(default_factory=list, description="完整选择卡片")
    choice_selection: Optional[AgentHistorySelection] = Field(None, description="首次选择快照")
    steering_message_id: Optional[str] = Field(None, min_length=1, description="补充输入稳定身份")
    thinking: bool = Field(False, description="是否仍在思考")
    thinking_started_at: Optional[Union[int, float]] = Field(None, description="思考开始时间")
    thinking_elapsed_ms: Union[int, float] = Field(0, description="累计思考毫秒数")


def _validate_agent_history_messages(value: list[AgentHistoryMessage]) -> list[AgentHistoryMessage]:
    """
    完整展示快照的 wire 身份必须唯一，不允许静默折叠或覆盖重复行。

    :param value: 已完成嵌套字段校验的完整消息列表
    :return: 原始顺序的完整消息
    :raises ValueError: 同一快照复用了展示消息身份
    """
    if len(value) != len({message.id for message in value}):
        raise ValueError("历史快照包含重复展示身份")
    return value


AgentHistoryMessages = _Annotated[list[AgentHistoryMessage], _AfterValidator(_validate_agent_history_messages)]


class AgentHistorySessionDetail(AgentChatSessionSummary, _AgentHistoryContract):
    """
    明确协商后返回的完整同行历史，必须携带版本和本次请求回执。
    """

    session_id: str = Field(min_length=1, description="规范服务端会话身份")
    message_count: int = Field(0, ge=0, description="同行完整展示消息数量")
    messages: AgentHistoryMessages = Field(description="与版本和回执同一快照的唯一消息列表")
    is_processing: bool = Field(False, description="独立运行状态提示，不是提交事实")
    history_meta: AgentHistoryMetadata = Field(description="同一数据库行的展示版本及指定回执")


class AgentHistoryDisplaySaveRequest(_AgentHistoryContract):
    """
    用户明确编辑的全量替换请求，必须按原实例及展示版本 CAS。
    """

    title: Optional[str] = Field(None, description="省略或 null 保留原标题；显式空白按新展示首条用户消息重生成")
    messages: AgentHistoryMessages = Field(description="身份唯一的完整展示，空列表表示显式清空")
    expected_display_epoch: AgentHistoryUUID = Field(description="本次编辑所依据的会话实例")
    expected_display_revision: AgentHistoryRevision = Field(description="本次编辑所依据的规范十进制版本")


class AgentHistoryStreamFile(_AgentHistoryContract):
    """
    版本 2 对话流请求的严格附件描述，拒绝未知属性和布尔型大小。
    """

    ref: str = Field(min_length=1, description="非空服务端附件引用")
    name: Optional[str] = Field(None, description="附件显示名称")
    mime_type: Optional[str] = Field(None, description="附件 MIME 类型")
    size: Optional[int] = Field(None, ge=0, description="附件字节大小")
    local_path: Optional[str] = Field(None, description="服务端临时路径")
    status: Optional[str] = Field(None, description="附件上传状态")


class AgentHistoryStreamRequest(_AgentHistoryContract):
    """
    版本 2 对话流请求，所有真实输入必须绑定会话实例与客户端轮次 UUID。
    """

    session_id: str = Field(min_length=1, pattern=r"\S", description="非空白规范会话或客户端别名")
    client_turn_id: AgentHistoryUUID = Field(description="客户端生成的规范轮次 UUID")
    expected_display_epoch: AgentHistoryUUID = Field(description="请求绑定的会话实例 UUID")
    text: str = Field("", description="用户发送给智能助手的文本")
    display_text: Optional[str] = Field(None, description="前端展示文本")
    images: Optional[list[str]] = Field(None, description="图片引用列表")
    audio_refs: Optional[list[str]] = Field(None, description="音频引用列表")
    files: Optional[list[AgentHistoryStreamFile]] = Field(None, description="文件附件引用列表")
    choice_selection: Optional[AgentHistorySelection] = Field(None, description="关联的选择快照")
    original_message_id: Optional[Union[str, int]] = Field(None, description="原助手消息标识")
    original_chat_id: Optional[Union[str, int]] = Field(None, description="原聊天会话标识")
    echo_user: bool = Field(True, description="是否在展示历史中回显用户消息")

    @_field_validator("session_id")
    @classmethod
    def validate_nonblank_session(cls, value: str) -> str:
        """
        拒绝纯空白会话标识，避免跳过实例绑定。

        :param value: 请求传入的会话标识
        :return: 非空白原始会话标识
        :raises ValueError: 会话标识仅包含空白字符
        """
        if not value.strip():
            raise ValueError("会话标识不能为纯空白")
        return value


class AgentHistoryCallbackRequest(_AgentHistoryContract):
    """
    版本 2 按钮回调请求，将首次选择反馈与后续流式执行作为独立轮次管理。
    """

    session_id: str = Field(min_length=1, pattern=r"\S", description="非空白规范会话或客户端别名")
    callback_data: str = Field(min_length=1, description="按钮回调原始数据")
    original_message_id: Optional[Union[str, int]] = Field(None, description="原助手消息标识")
    original_chat_id: Optional[Union[str, int]] = Field(None, description="原聊天会话标识")
    client_turn_id: AgentHistoryUUID = Field(description="本次回调反馈的客户端轮次 UUID")
    expected_display_epoch: AgentHistoryUUID = Field(description="回调绑定的会话实例 UUID")

    @_field_validator("session_id")
    @classmethod
    def validate_nonblank_session(cls, value: str) -> str:
        """
        拒绝纯空白会话标识，确保回调归属可精确校验。

        :param value: 请求传入的会话标识
        :return: 非空白原始会话标识
        :raises ValueError: 会话标识仅包含空白字符
        """
        if not value.strip():
            raise ValueError("会话标识不能为纯空白")
        return value


class AgentHistoryChoiceFeedback(_AgentHistoryContract):
    """
    版本 2 现代选择回调的严格反馈快照。
    """

    request_id: AgentHistoryMessageID = Field(description="选择请求稳定身份")
    title: Optional[str] = Field(None, description="选择标题")
    prompt: str = Field("", description="选择提示")
    selected_label: str = Field(min_length=1, description="首次已选按钮文案")
    selected_value: str = Field(description="首次已选业务值")
    selected_description: Optional[str] = Field(None, description="首次已选说明")
    buttons: list[AgentHistoryButton] = Field(default_factory=list, description="按钮列表")
    button_rows: list[list[AgentHistoryButton]] = Field(default_factory=list, description="按钮行布局")


class AgentHistoryModernCallbackData(_AgentHistoryContract):
    """
    版本 2 现代选择回调提交后的严格回执，与后续续流执行解耦。
    """

    message: str = Field(description="后续续流使用的业务消息")
    already_selected: bool = Field(description="是否已领取执行；为 True 时仅恢复反馈")
    display_message: str = Field(description="可读展示文案")
    session_id: str = Field(min_length=1, description="规范服务端会话标识")
    traditional: Literal[False] = Field(False, description="固定为现代 Agent 选择回调")
    original_message_id: Optional[Union[str, int]] = Field(None, description="原助手消息标识")
    original_chat_id: Optional[Union[str, int]] = Field(None, description="原聊天会话标识")
    choice_selection: AgentHistorySelection = Field(description="首次选择快照")
    feedback: AgentHistoryChoiceFeedback = Field(description="选择反馈快照")
    selection_message_id: AgentHistoryMessageID = Field(description="持久化选择回显的稳定消息身份")
    history_meta: AgentHistoryMetadata = Field(description="本次回调事务提交后的同行历史元数据")


class AgentHistoryTraditionalCallbackData(_AgentHistoryContract):
    """
    版本 2 传统消息链按钮回调响应，只转换载荷不伪造展示回执。
    """

    message: str = Field(description="传统消息链回调文本")
    display_message: Optional[str] = Field(None, description="可选展示文案")
    traditional: Literal[True] = Field(True, description="固定为传统消息链回调")
    original_message_id: Optional[Union[str, int]] = Field(None, description="原助手消息标识")
    original_chat_id: Optional[Union[str, int]] = Field(None, description="原聊天会话标识")


class AgentSessionStopData(BaseModel):
    """
    Agent 会话停止结果。
    """

    stopped: bool = Field(description="是否停止了正在执行的任务")
