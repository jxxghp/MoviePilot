"""
Agent 会话历史的查询、授权与删除应用服务。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, List, Optional, Protocol, TypeVar
from weakref import WeakValueDictionary

from app.application.database import (
    AsyncDatabaseExecutor,
)
from app.application.messaging.recall import RecallService
from app.runtime.observability import record_metric
from app.runtime.priority import INTERACTIVE_DATABASE_CAPACITY, is_interactive
from app.schemas.agent import AgentChatSessionDetail, AgentChatSessionSummary
from app.schemas.exception import AgentChatPersistenceUnavailableError

DEFAULT_AGENT_CHAT_WRITE_CAPACITY = 32
DEFAULT_AGENT_CHAT_SESSION_CAPACITY = 4
ResultT = TypeVar("ResultT")


def has_custom_agent_chat_title(value: Optional[str]) -> bool:
    """
    判断会话标题是否已经脱离默认占位标题。
    """
    return bool(value and value.strip() and value.strip() != "未命名会话")


def agent_history_request_digest(payload: dict[str, object]) -> str:
    """
    对完整已验证执行请求计算摘要，保留 null、空集合和 Unicode 字符差异。

    调用方传入排除 client_turn_id 后的全部执行参数，必须包含规范会话、
    普通输入、附件身份及 choice/steering 模式；不能只传正文或展示字段。
    JSON 使用排序键、UTF-8、紧凑分隔，不接受 NaN 或非 JSON 对象。

    :param payload: 已验证且不包含认证秘密的完整执行请求
    :return: 小写十六进制 SHA-256，重复请求必须使用同一投影规则
    :raises ValueError: 输入包含非有限数值
    :raises TypeError: 输入包含不能由 JSON 表达的对象
    """
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                         allow_nan=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class AgentHistoryConflictError(ValueError):
    """
    会话实例、展示版本或轮次内容冲突，调用方必须重新读取而不能盲重放业务。
    """


class AgentHistoryWriteConflictError(AgentHistoryConflictError):
    """
    数据库写版本或规范身份竞争，仅允许新事务重读纯准入或追加操作。
    """


class AgentHistoryPreconditionRequiredError(AgentHistoryConflictError):
    """
    已保护的会话拒绝缺少版本条件的完整替换，调用方必须先读取版本。
    """


@dataclass(frozen=True, slots=True)
class AgentHistoryVersion:
    """
    已绑定实际数据库行的展示版本，不能仅凭会话字符串重建。

    :param chat_id: 准入时绑定的持久化行主键
    :param session_id: 规范服务端会话标识
    :param user_id: 精确用户身份，None 与空串均不等同于真实账号
    :param epoch: 会话本次实例的随机身份
    :param revision: 同实例内单调递增的展示提交版本
    """

    chat_id: int
    session_id: str
    user_id: Optional[str]
    epoch: str
    revision: int


@dataclass(frozen=True, slots=True)
class AgentHistoryReceipt:
    """
    单个输入的持久化准入或提交事实，不代表副作用可安全重新执行。

    :param client_turn_id: 客户端生成并在原请求中提交的规范 UUID
    :param turn_id: 服务器准入时生成的轮次 UUID
    :param request_digest: 规范输入的 SHA-256，必须涵盖全部执行参数
    :param state: accepted 表示结果尚未知；committed 表示展示与回执已原子提交
    :param message_ids: 已提交输入及回复的有序 wire 身份，未提交时为空
    :param commit_revision: 展示提交版本，未提交时为 None
    """

    client_turn_id: str
    turn_id: str
    request_digest: str
    state: str
    message_ids: tuple[str, ...]
    commit_revision: Optional[int]


@dataclass(frozen=True, slots=True)
class AgentHistorySessionMetadata:
    """
    组合层确认的会话来源，仅在显式准备时补齐原本缺失的元数据。

    :param client_session_id: 原始客户端种子，已有别名不被规范 ID 覆盖
    :param username: 当前可信主体的显示名称，不参与身份归属判断
    :param channel: 实际消息渠道，不覆盖现存渠道
    :param source: 渠道内的来源标识
    :param original_chat_id: 外部聊天标识，不用于接管其他主体
    """

    client_session_id: Optional[str] = None
    username: Optional[str] = None
    channel: Optional[str] = None
    source: Optional[str] = None
    original_chat_id: Optional[str] = None


@dataclass(frozen=True, slots=True)
class AgentHistorySessionSummary:
    """
    与展示及回执从同一实际行读取的脱离会话摘要，不另查易变化的 ORM。

    :param client_session_id: 首次建立的客户端别名
    :param title: 当前保存的会话标题
    :param channel: 当前消息渠道
    :param source: 当前渠道来源
    :param username: 会话用户显示名称，不构成归属凭据
    :param original_chat_id: 外部渠道的原聊天标识
    :param message_count: 本次规范展示快照的消息数量
    :param created_at: 数据库保存的创建时间文本，旧行可能为空
    :param updated_at: 数据库保存的更新时间文本，旧行可能为空
    """

    client_session_id: Optional[str]
    title: Optional[str]
    channel: Optional[str]
    source: Optional[str]
    username: Optional[str]
    original_chat_id: Optional[str]
    message_count: int
    created_at: Optional[str]
    updated_at: Optional[str]


@dataclass(frozen=True, slots=True)
class AgentHistorySnapshot:
    """
    从单行一致读取的不可变消息快照与指定输入回执。

    :param version: 本次快照的实际数据库实例及版本
    :param messages_json: 完整消息的规范 JSON，避免可变列表越过事务边界
    :param receipts: 查询指定输入所得回执，缺失代表未知而非可重新执行
    :param summary: 同一行投影的会话摘要，与展示版本一起离开事务
    """

    version: AgentHistoryVersion
    messages_json: str
    receipts: tuple[AgentHistoryReceipt, ...]
    summary: AgentHistorySessionSummary


@dataclass(frozen=True, slots=True)
class AgentHistoryTurnCommit:
    """
    一次主运行中某个普通或 steering 输入的提交映射。

    :param client_turn_id: 已准入的原输入 UUID
    :param request_digest: 原执行请求的规范摘要
    :param message_ids: 仅属于本输入的有序 wire ID，不可盲记主运行的全部消息
    """

    client_turn_id: str
    request_digest: str
    message_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AgentHistoryMessageReplacement:
    """
    基于同一会话实例和已读取版本完整替换既有消息，不通过追加制造重复身份。

    :param message_id: 必须已存在且被本批输入映射引用的目标 wire ID
    :param expected_message_json: 执行前捕获的完整目标消息 JSON，不能在冲突后换成新值
    :param replacement_message_json: 完整新消息 JSON，空正文及空集合按原值生效
    """

    message_id: str
    expected_message_json: str
    replacement_message_json: str


@dataclass(frozen=True, slots=True)
class AgentHistoryAdmission:
    """
    持久化准入返回值，只能在事务成功提交后交给业务执行方。

    :param snapshot: 准入事务所见的展示快照
    :param receipt: 已接纳输入的稳定身份，accepted 不等于已执行或已保存结果
    :param admitted: 仅首次成功接纳为 True；重复请求必须查询原结果，不能再次执行
    """

    snapshot: AgentHistorySnapshot
    receipt: AgentHistoryReceipt
    admitted: bool


@dataclass(frozen=True, slots=True)
class WebAgentHistoryTurnContext:
    """
    版本 2 对话流与运行中补充消息共用的已准入轮次上下文。

    :param version: 准入绑定的实际会话实例与快照版本
    :param client_turn_id: 客户端提交的规范轮次 UUID
    :param request_digest: 完整执行参数的规范 SHA-256 摘要
    :param turn_event: 用于 start/steering 事件的公共 turn 载荷，不含内部摘要
    :param existing_messages_json: 准入事务读取到的当前展示 JSON，用于构造目标替换
    """

    version: AgentHistoryVersion
    client_turn_id: str
    request_digest: str
    turn_event: dict[str, Any]
    existing_messages_json: str = "[]"


class AgentHistoryRepository(Protocol):
    """
    版本历史的短事务端口；所有值必须在成功提交或一致读取后返回。
    """

    def prepare(self, session_id: str, user_id: str,
                metadata: Optional[AgentHistorySessionMetadata] = None,
                *, continue_from: Optional[AgentHistoryVersion] = None) -> AgentHistorySnapshot:
        """
        显式准备规范会话并返回服务器 epoch，不接受输入或发放业务执行资格。

        :param session_id: 本次显式创建或打开的规范会话标识
        :param user_id: 当前可信认证主体，不按用户名认领旧行
        :param metadata: 已验证来源信息，仅补齐缺失字段；None 保留已有元数据
        :param continue_from: 已授权的渠道版本，仅允许在同一事务中初始化全新会话
        :return: 准备成功后的实际行与 epoch；同一现存会话重复准备不清空历史
        """
        ...

    def admit(self, version: AgentHistoryVersion, client_turn_id: str,
              request_digest: str) -> AgentHistoryAdmission:
        """
        在已准备的精确实例准入输入；不 ensure 或重建不存在的行。

        :param version: 服务器此前准备的行、主体及 epoch，revision 不作准入前置条件
        :param client_turn_id: 本次实际输入的规范 UUID
        :param request_digest: 包含所有执行参数的规范输入 SHA-256
        :return: 提交后的准入事实；admitted 为 False 时禁止再次执行
        :raises AgentHistoryConflictError: 实例被删除或重建、主体不符或输入身份已绑定其他参数
        """
        ...

    def read(self, version: AgentHistoryVersion,
             client_turn_ids: tuple[str, ...]) -> AgentHistorySnapshot:
        """
        从同一行读取展示与指定轮次回执，不把不存在回执解释为未执行。

        :param version: 原准入绑定的行和实例，revision 不作为读取前置条件
        :param client_turn_ids: 待读取的输入身份，最多 100 项，不静默截断
        :return: 单一快照；回执缺失代表未知
        :raises AgentHistoryConflictError: 行已删除、实例变化或身份不符
        """
        ...

    def read_session(self, session_id: str, user_id: str,
                     client_turn_ids: tuple[str, ...]) -> Optional[AgentHistorySnapshot]:
        """
        按可信规范身份开启 v2 保护并读取，不建立不存在的会话或猜旧账号归属。

        :param session_id: 规范服务端会话标识
        :param user_id: 可信认证主体，不按显示名认领匿名旧行
        :param client_turn_ids: 需要读取的输入身份，最多 100 项且不重复
        :return: 同行快照；不存在精确归属会话时为 None
        :raises AgentHistoryConflictError: 遗留消息身份冲突或绑定竞争无法收口
        """
        ...

    def view_session(self, session_id: str) -> Optional[AgentHistorySnapshot]:
        """
        为已授权的超级管理员只读投影会话展示，保留原行的历史保护状态。

        :param session_id: 规范服务端会话标识
        :return: 不含轮次回执的同行快照，缺失时为 None
        """
        ...

    def commit_turn(self, version: AgentHistoryVersion, client_turn_id: str,
                    request_digest: str, messages: list[dict[str, object]]) -> AgentHistorySnapshot:
        """
        原子追加本轮展示并提交回执；同轮次重入只能核对原内容。

        :param version: 准入绑定的实际实例；追加可基于较新版本重放纯追加操作
        :param client_turn_id: 已持久化准入的输入身份
        :param request_digest: 原规范输入摘要
        :param messages: 本轮最终展示，wire ID 必须唯一且不得覆盖已存在的不同内容
        :return: 消息及 committed 回执均成功提交后的同一快照
        :raises AgentHistoryConflictError: 轮次未知、内容冲突或实例已变化
        """
        ...

    def commit_turns(self, version: AgentHistoryVersion,
                     commits: tuple[AgentHistoryTurnCommit, ...],
                     messages: list[dict[str, object]], *,
                     replacements: tuple[AgentHistoryMessageReplacement, ...] = ()) -> AgentHistorySnapshot:
        """
        在一次展示 CAS 中原子提交主运行内多个输入各自的有序映射。

        :param version: 主运行准入绑定的实际行实例
        :param commits: 普通及 steering 输入的独立映射，最多 100 项且不得重复
        :param messages: 全部待提交输入涉及的展示行，必须覆盖映射且没有无归属行
        :param replacements: 同事务完整替换的既有目标；非空时必须匹配捕获版本且不重试
        :return: 成功提交后同一版本的展示及指定输入回执
        :raises AgentHistoryConflictError: 准入、映射、历史实例或已有提交内容冲突
        """
        ...

    def replace(self, version: AgentHistoryVersion,
                messages: list[dict[str, object]], *, title: Optional[str] = None) -> AgentHistorySnapshot:
        """
        按精确版本完整替换展示，冲突时不重放旧快照。

        :param version: 用户编辑所依据的实际实例与展示版本
        :param messages: 完整新展示，显式空列表清空
        :param title: 显式新标题；None 保留原标题，空白按新展示生成默认标题
        :return: 提交后的权威快照，原轮次提交回执继续保留
        :raises AgentHistoryConflictError: 版本过期、身份冲突或重复 wire ID 内容冲突
        """
        ...


class AgentChatPrincipal(Protocol):
    """
    会话访问控制所需的最小用户身份。
    """

    @property
    def id(self) -> Any:
        """
        返回稳定用户标识。

        :return: 用于会话归属校验的稳定用户标识
        """
        ...

    @property
    def name(self) -> Optional[str]:
        """
        返回可选用户显示名。

        :return: 用于展示及旧会话兼容查询的用户名称，未提供时为 None
        """
        ...

    @property
    def is_superuser(self) -> bool:
        """
        返回是否具备超级管理员权限。

        :return: 用户具备全局会话管理权限时为 True
        """
        ...


class AsyncAgentChatRepository(Protocol):
    """
    Agent 会话用例需要的最小异步持久化端口。
    """

    async def async_list_by_page(
        self,
        page: int = 1,
        count: int = 30,
        user_id: Optional[str] = None,
        username: Optional[str] = None,
    ) -> list[Any]:
        """
        分页读取用户可见的会话。

        :param page: 页码，从 1 开始
        :param count: 每页最多返回的会话数，默认 30
        :param user_id: 按用户身份过滤；与 username 同时提供时还兼容同名且未绑定身份的旧记录
        :param username: 旧记录兼容名称；单独提供时按名称筛选，两项均为 None 时不限定用户
        :return: 按最近更新时间降序排列的会话记录
        """
        ...

    async def async_get(
        self,
        session_id: str,
        user_id: Optional[str] = None,
    ) -> Optional[Any]:
        """
        按服务端会话 ID 读取记录。

        :param session_id: 服务端会话标识
        :param user_id: 限定记录归属的用户标识；None 表示不按用户过滤，授权由上层完成
        :return: 匹配的持久化记录，不存在时为 None
        """
        ...

    async def async_delete(
        self,
        session_id: str,
        user_id: Optional[str] = None,
    ) -> bool:
        """
        删除指定服务端会话。

        :param session_id: 服务端会话标识
        :param user_id: 限定记录归属的用户标识；None 表示不按用户过滤，授权由上层完成
        :return: 找到并删除记录时为 True，不存在时为 False
        """
        ...

    async def async_stage_delete(
        self,
        session_id: str,
        user_id: Optional[str] = None,
    ) -> bool:
        """
        暂存删除指定服务端会话，不提交调用方事务。

        :param session_id: 服务端会话标识
        :param user_id: 限定记录归属的用户标识；None 表示不按用户过滤，授权由上层完成
        :return: 找到并删除记录时为 True，不存在时为 False
        """
        ...

    def get(self, session_id: str, user_id: Optional[str] = None) -> Optional[Any]:
        """
        同步读取服务端会话。

        :param session_id: 服务端会话标识
        :param user_id: 限定记录归属的用户标识；None 表示不按用户过滤，授权由上层完成
        :return: 匹配的持久化记录，不存在时为 None
        """
        ...


class SyncAgentChatRepository(Protocol):
    """
    仅包含 Agent 编排所需同步持久化方法的适配器端口。
    """

    def append_display_messages(
        self,
        session_id: str,
        user_id: Optional[str] = None,
        messages: Optional[list[dict[str, object]]] = None,
        username: Optional[str] = None,
        channel: Optional[Any] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
    ) -> Optional[Any]:
        """
        追加用户可见消息。

        暂存展示消息及会话元数据，事务由调用方提交。

        :param session_id: 服务端会话标识
        :param user_id: 会话归属的可信用户标识，None 表示不更新已有归属
        :param messages: 本批追加的展示消息，None 或空列表不增加消息
        :param username: 会话用户显示名称，None 表示不更新已有名称
        :param channel: 会话通知渠道，None 表示不更新已有渠道
        :param source: 渠道实例标识，None 表示不更新已有来源
        :param original_chat_id: 外部渠道聊天标识，None 表示不更新已有标识
        :param client_session_id: 客户端会话标识，None 表示不更新已有标识
        :return: 更新后的会话记录，无法建立会话时为 None
        """
        ...

    def save_display_messages(
        self,
        session_id: str,
        user_id: Optional[str] = None,
        messages: Optional[list[dict[str, object]]] = None,
        username: Optional[str] = None,
        channel: Optional[Any] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
    ) -> Optional[Any]:
        """
        保存用户可见消息快照。

        暂存展示消息及会话元数据，事务由调用方提交。

        :param session_id: 服务端会话标识
        :param user_id: 会话归属的可信用户标识，None 表示不更新已有归属
        :param messages: 替换当前快照的全部展示消息，None 表示清空快照
        :param username: 会话用户显示名称，None 表示不更新已有名称
        :param channel: 会话通知渠道，None 表示不更新已有渠道
        :param source: 渠道实例标识，None 表示不更新已有来源
        :param original_chat_id: 外部渠道聊天标识，None 表示不更新已有标识
        :param client_session_id: 客户端会话标识，None 表示不更新已有标识
        :return: 更新后的会话记录，无法建立会话时为 None
        """
        ...

    def save_agent_messages(
        self,
        session_id: str,
        user_id: Optional[str],
        messages: list[dict[str, object]],
    ) -> None:
        """
        保存可恢复的原始 Agent 消息。

        暂存原始消息快照，事务由调用方提交；不替代用户展示消息。

        :param session_id: 服务端会话标识
        :param user_id: 会话所属用户标识，None 表示未提供身份
        :param messages: 用于恢复 Agent 上下文的完整原始消息快照，空列表清空快照
        """
        ...

    def update_title_if_empty(
        self,
        session_id: str,
        user_id: Optional[str],
        title: Optional[str],
        username: Optional[str] = None,
        channel: Optional[Any] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
    ) -> None:
        """
        在会话尚无标题时写入标题。

        仅更新未设置自定义标题的会话；修改暂存于调用方事务。

        :param session_id: 服务端会话标识
        :param user_id: 会话归属的可信用户标识，None 表示不更新已有归属
        :param title: 候选标题；空值或默认占位标题不覆盖现有标题
        :param username: 会话用户显示名称，None 表示不更新已有名称
        :param channel: 会话通知渠道，None 表示不更新已有渠道
        :param source: 渠道实例标识，None 表示不更新已有来源
        :param original_chat_id: 外部渠道聊天标识，None 表示不更新已有标识
        :param client_session_id: 客户端会话标识，None 表示不更新已有标识
        """
        ...


SyncAgentChatRepositoryFactory = Callable[[object], SyncAgentChatRepository]
SyncAgentChatTransaction = Callable[[Callable[[object], object]], object]


@dataclass(frozen=True, slots=True)
class AgentChatRecord:
    """
    脱离 ORM 会话的 Agent 会话持久化投影。

    :param id: 业务数据库记录主键，尚无主键时为 None
    :param session_id: 宿主分配的服务端会话标识
    :param client_session_id: 客户端持有的会话标识，旧记录可能为 None
    :param title: 会话展示标题，尚未生成时可为 None
    :param channel: 会话所属通知渠道，未记录时为 None
    :param source: 会话所属渠道实例，未记录时为 None
    :param user_id: 持久化的用户身份标识，旧记录可能缺失
    :param username: 用户显示名称，用于展示及兼容未绑定身份的旧会话
    :param original_chat_id: 外部消息平台的原始聊天标识，无渠道上下文时为 None
    :param message_count: 用户可见消息的条数
    :param created_at: 存储层提供的会话创建时间
    :param updated_at: 存储层提供的会话最近更新时间
    :param messages: 供界面展示的消息快照
    :param agent_messages: 供 Agent 恢复上下文的原始消息快照
    """

    id: Optional[int]
    session_id: str
    client_session_id: Optional[str]
    title: Optional[str]
    channel: Optional[str]
    source: Optional[str]
    user_id: Optional[str]
    username: Optional[str]
    original_chat_id: Optional[str]
    message_count: int
    created_at: Any
    updated_at: Any
    messages: list[dict[str, object]]
    agent_messages: list[dict[str, object]]


class AsyncUnitOfWork(Protocol):
    """
    Agent 会话异步写用例所需的最小事务端口。
    """

    async def commit(self) -> None:
        """
        提交当前请求事务。
        """
        ...

    async def rollback(self) -> None:
        """
        回滚当前请求事务。
        """
        ...


class AgentChatService:
    """
    统一执行 Agent 会话查询、访问控制和删除。
    """

    def __init__(
        self,
        repository: AsyncAgentChatRepository,
        unit_of_work: Optional[AsyncUnitOfWork] = None,
        recall: RecallService | None = None,
    ) -> None:
        """
        保存会话持久化端口和可选请求级事务。
        """
        self._repository = repository
        self._unit_of_work = unit_of_work
        self._recall = recall

    async def list(
        self,
        principal: AgentChatPrincipal,
        *,
        page: int = 1,
        count: int = 30,
    ) -> list[AgentChatSessionSummary]:
        """
        分页返回当前用户可见的会话摘要。
        """
        user_id = None if principal.is_superuser else str(principal.id)
        username = None if principal.is_superuser else principal.name
        records = await self._repository.async_list_by_page(
            page=page,
            count=count,
            user_id=user_id,
            username=username,
        )
        return [self.to_summary(self._project(record)) for record in records]

    async def get_accessible(
        self,
        session_id: str,
        principal: AgentChatPrincipal,
    ) -> Optional[AgentChatRecord]:
        """
        读取会话并在应用边界执行访问控制。
        """
        projected = await self.get(session_id)
        if projected is None:
            return None
        if not self.can_access(projected, principal):
            return None
        return projected

    async def get(
        self,
        session_id: str,
        user_id: Optional[str] = None,
    ) -> Optional[AgentChatRecord]:
        """
        读取不附带授权判断的会话投影。
        """
        record = await self._repository.async_get(
            session_id=session_id,
            user_id=user_id,
        )
        if record is None:
            return None
        return self._project(record)

    async def delete(
        self,
        session_id: str,
        principal: AgentChatPrincipal,
    ) -> bool:
        """
        仅在当前用户可访问时删除会话。
        """
        record = await self.get_accessible(session_id, principal)
        if record is None:
            return False
        # 两个数据库没有共享事务：先收回证据并落删除墓碑，主库失败可安全重试。
        if self._recall is not None and record.user_id:
            await self._recall.delete(record.user_id, session_id)
        if self._unit_of_work is None:
            return await self._repository.async_delete(session_id=session_id)
        try:
            deleted = await self._repository.async_stage_delete(
                session_id=session_id
            )
            if deleted:
                await self._unit_of_work.commit()
            return deleted
        except Exception:
            await self._unit_of_work.rollback()
            raise

    def get_sync(
        self,
        session_id: str,
        user_id: Optional[str] = None,
    ) -> Optional[AgentChatRecord]:
        """
        同步读取会话投影，供同步 Agent 编排路径使用。
        """
        record = self._repository.get(session_id=session_id, user_id=user_id)
        return self._project(record) if record is not None else None

    def save_agent_messages(
        self,
        session_id: str,
        user_id: str,
        messages: List[dict[str, Any]],
    ) -> None:
        """
        同步保存可恢复消息，兼容非协程 Agent 调用路径。
        """
        sync_repository = self._repository
        save = getattr(sync_repository, "save_agent_messages", None)
        if not callable(save):
            raise RuntimeError("Agent 会话仓储不支持同步消息保存")
        save(session_id=session_id, user_id=user_id, messages=messages)

    @staticmethod
    def can_access(
        record: AgentChatRecord,
        principal: AgentChatPrincipal,
    ) -> bool:
        """
        优先按稳定用户 ID 授权，仅无 ID 旧记录回退到用户名。
        """
        if getattr(principal, "is_superuser", False):
            return True
        user_id = str(principal.id)
        username = str(principal.name or "")
        if record.user_id:
            return str(record.user_id) == user_id
        return bool(username) and record.username == username

    @staticmethod
    def to_summary(record: AgentChatRecord) -> AgentChatSessionSummary:
        """
        把持久化投影转换为会话摘要 DTO。
        """
        return AgentChatSessionSummary(
            id=record.id,
            session_id=record.session_id,
            client_session_id=record.client_session_id,
            title=record.title,
            channel=record.channel,
            source=record.source,
            user_id=record.user_id,
            username=record.username,
            original_chat_id=record.original_chat_id,
            message_count=record.message_count,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )

    @classmethod
    def to_detail(cls, record: AgentChatRecord) -> AgentChatSessionDetail:
        """
        把持久化投影转换为会话详情 DTO，兼容旧消息缺失时间戳。

        只修正响应副本，避免读取接口改写数据库或运行中的内存快照。

        :param record: 已完成授权检查的会话持久化投影
        :return: 所有展示消息都包含时间戳的会话详情
        """
        # 仅历史详情需要兼容旧消息，避免在 API 冷启动时加载展示合并规则。
        from app.domain.chat import normalize_display_timestamps

        return AgentChatSessionDetail.model_validate({
                **cls.to_summary(record).model_dump(),
                "messages": normalize_display_timestamps(record.messages),
            })

    @staticmethod
    def _project(record: Any) -> AgentChatRecord:
        """
        立即复制 ORM 字段，避免对象越过请求级会话边界。
        """
        return AgentChatRecord(
            id=record.id,
            session_id=record.session_id,
            client_session_id=record.client_session_id,
            title=record.title,
            channel=record.channel,
            source=record.source,
            user_id=record.user_id,
            username=record.username,
            original_chat_id=record.original_chat_id,
            message_count=record.message_count or 0,
            created_at=record.created_at,
            updated_at=record.updated_at,
            messages=list(record.display_messages or []),
            agent_messages=list(record.agent_messages or []),
        )


class AgentChatPersistenceService:
    """
    把 Agent 编排所需的同步持久化操作委托给有界数据库 worker。

    遗留写入与版本历史共用容量、会话串行锁和停机等待；版本历史返回冻结投影，
    其短事务完全由注入仓库管理，不再包裹遗留事务执行器。
    """

    def __init__(
        self,
        repository: SyncAgentChatRepositoryFactory,
        async_executor: AsyncDatabaseExecutor,
        sync_transaction: SyncAgentChatTransaction,
        capacity: int = DEFAULT_AGENT_CHAT_WRITE_CAPACITY,
        session_capacity: int = DEFAULT_AGENT_CHAT_SESSION_CAPACITY,
        *,
        history_repository: Optional[AgentHistoryRepository] = None,
    ) -> None:
        """
        保存同步仓储工厂、事务端口和两级操作容量。

        :param repository: 遗留写入使用的会话绑定仓储工厂
        :param async_executor: 等待同步事务终态的有界数据库执行器
        :param sync_transaction: 遗留写入的独占事务端口
        :param capacity: 非交互执行组最多接收的在途操作数
        :param session_capacity: 同一会话最多接收的在途操作数
        :param history_repository: 自行管理短事务并返回冻结投影的版本历史仓库；None 保留旧构造
        """
        if capacity < 1:
            raise ValueError("AgentChat 写入容量必须大于 0")
        if session_capacity < 1:
            raise ValueError("AgentChat 单会话写入容量必须大于 0")
        self._repository = repository
        self._async_executor = async_executor
        self._sync_transaction = sync_transaction
        self._history_repository = history_repository
        self._capacity = capacity
        self._session_capacity = session_capacity
        self._pending_writes = 0
        self._pending_interactive_writes = 0
        self._pending_by_session: dict[str, int] = {}
        self._active_tasks: set[asyncio.Task[object]] = set()
        self._closing = False
        # append_display_messages 属于读取旧快照后整列写回的复合操作；按会话串行化，
        # 才能在 worker 并发下保持首次建行和既有会话追加的完整性。弱引用避免长期运行
        # 中为一次性会话永久保留锁对象，不限制不同会话之间的 worker 并行度。
        self._session_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        """
        返回当前进程内指定会话的写锁。
        """
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def begin_shutdown(self) -> None:
        """
        停止接受新的 AgentChat 持久化任务。
        """
        self._closing = True

    async def _run_operation(
        self,
        session_id: str,
        operation: Callable[[], ResultT],
    ) -> ResultT:
        """
        通过共享准入与会话锁执行同步短事务，终态后返回其投影。

        :param session_id: 操作绑定的规范会话，用于串行化及容量核算
        :param operation: 自行完成提交或一致读取的同步操作，不得返回活动 ORM 对象
        :return: worker 收口后取得的操作结果；取消等待也必须先让在途事务结束
        """
        # 同时限制全局和单会话等待量，避免一个热点会话占满总 admission 后饿死其他会话。
        if self._closing:
            raise AgentChatPersistenceUnavailableError(
                "AgentChat 持久化服务当前不可接收任务"
            )
        session_pending = self._pending_by_session.get(session_id, 0)
        interactive = is_interactive()
        pending = self._pending_interactive_writes if interactive else self._pending_writes - self._pending_interactive_writes
        capacity = INTERACTIVE_DATABASE_CAPACITY if interactive else self._capacity
        if (
            pending >= capacity
            or session_pending >= self._session_capacity
        ):
            record_metric("agent.chat.persistence.rejected")
            raise AgentChatPersistenceUnavailableError(
                f"AgentChat 写入容量已用尽（当前执行组上限 {capacity}，"
                f"单会话上限 {self._session_capacity}）"
            )
        self._pending_writes += 1
        if interactive:
            self._pending_interactive_writes += 1
        self._pending_by_session[session_id] = session_pending + 1
        current = asyncio.current_task()
        if current is not None:
            self._active_tasks.add(current)
        record_metric("agent.chat.persistence.pending", 1)
        try:
            async with self._session_lock(session_id):
                return await self._async_executor.run(operation)
        finally:
            self._pending_writes -= 1
            if interactive:
                self._pending_interactive_writes -= 1
            remaining = self._pending_by_session.get(session_id, 1) - 1
            if remaining:
                self._pending_by_session[session_id] = remaining
            else:
                self._pending_by_session.pop(session_id, None)
            if current is not None:
                self._active_tasks.discard(current)
            record_metric("agent.chat.persistence.pending", -1)

    async def _run_write(
        self,
        session_id: str,
        operation: Callable[[SyncAgentChatRepository], object],
    ) -> None:
        """
        在遗留同步事务内完成写入，继续丢弃 ORM 返回值。

        :param session_id: 本次写入绑定的规范会话
        :param operation: 接收调用方事务仓储的暂存操作
        """
        def execute() -> None:
            """
            在 worker 内提交遗留事务，不让仓储返回值越过线程边界。
            """
            self._sync_transaction(lambda session: operation(self._repository(session)))

        await self._run_operation(session_id, execute)

    def _require_history_repository(self) -> AgentHistoryRepository:
        """
        返回组合根注入的版本仓库，旧构造调用新合同则明确拒绝。

        :return: 自行管理短事务的版本历史仓库
        :raises AgentChatPersistenceUnavailableError: 当前服务没有装配版本历史仓库
        """
        if self._history_repository is None:
            raise AgentChatPersistenceUnavailableError("Agent 历史版本仓库尚未配置")
        return self._history_repository

    async def async_prepare_history(
        self, *, session_id: str, user_id: str, metadata: Optional[AgentHistorySessionMetadata] = None,
        continue_from: Optional[AgentHistoryVersion] = None,
    ) -> AgentHistorySnapshot:
        """
        经共享 worker 显式准备会话，提交后返回服务器实例。

        :param session_id: 本次创建或打开的规范会话标识
        :param user_id: 当前可信认证主体
        :param metadata: 组合层确认的来源，仅补齐原本缺失字段，保留既有别名
        :param continue_from: 经过读取授权和版本检查的来源，渠道与目标不共享运行状态
        :return: 成功提交后的冻结历史快照，不授予业务执行资格
        """
        repository = self._require_history_repository()
        return await self._run_operation(
            session_id, lambda: repository.prepare(session_id, user_id, metadata, continue_from=continue_from),
        )

    async def async_admit_history(
        self, *, version: AgentHistoryVersion, client_turn_id: str, request_digest: str,
    ) -> AgentHistoryAdmission:
        """
        在精确会话实例接纳输入，准入事务提交后才返回资格。

        :param version: 服务器准备的实际行、主体与 epoch
        :param client_turn_id: 原执行请求中的规范输入 UUID
        :param request_digest: 涵盖全部执行参数的规范摘要
        :return: 冻结准入事实，重复请求的 admitted 为 False
        """
        repository = self._require_history_repository()
        return await self._run_operation(
            version.session_id, lambda: repository.admit(version, client_turn_id, request_digest),
        )

    async def async_read_history(
        self, *, version: AgentHistoryVersion, client_turn_ids: tuple[str, ...] = (),
    ) -> AgentHistorySnapshot:
        """
        经共享 worker 读取同一行的展示和指定输入回执。

        :param version: 已绑定的实际行与会话实例，不以 revision 限制读取
        :param client_turn_ids: 需要核对的输入身份，缺失回执仍代表未知
        :return: 一致读取后脱离数据库会话的冻结快照
        """
        repository = self._require_history_repository()
        return await self._run_operation(version.session_id, lambda: repository.read(version, client_turn_ids))

    async def async_read_history_session(
        self, *, session_id: str, user_id: str, client_turn_ids: tuple[str, ...] = (),
    ) -> Optional[AgentHistorySnapshot]:
        """
        按可信身份打开已有历史保护并读取，不创建缺失会话。

        :param session_id: 已认证请求的规范会话标识
        :param user_id: 当前可信认证主体，不按显示名认领旧行
        :param client_turn_ids: 需要读取的输入身份
        :return: 保护提交后的冻结快照；没有精确归属会话时为 None
        """
        repository = self._require_history_repository()
        return await self._run_operation(
            session_id, lambda: repository.read_session(session_id, user_id, client_turn_ids),
        )

    async def async_view_history_session(self, *, session_id: str) -> Optional[AgentHistorySnapshot]:
        """
        经共享 worker 读取超级管理员可查看的展示快照。

        :param session_id: 调用方已校验超级管理员权限的规范会话标识
        :return: 不含轮次回执的冻结快照，缺失时为 None
        """
        repository = self._require_history_repository()
        return await self._run_operation(session_id, lambda: repository.view_session(session_id))

    async def async_commit_history_turn(
        self, *, version: AgentHistoryVersion, client_turn_id: str,
        request_digest: str, messages: list[dict[str, object]],
    ) -> AgentHistorySnapshot:
        """
        在单次短事务原子追加本输入展示并保存提交回执。

        :param version: 准入绑定的实际会话实例
        :param client_turn_id: 已准入输入的原 UUID
        :param request_digest: 准入所用的完整执行摘要
        :param messages: 带有唯一 wire ID 的本轮最终展示
        :return: 展示和 committed 回执均提交成功后的冻结快照
        """
        repository = self._require_history_repository()
        return await self._run_operation(
            version.session_id, lambda: repository.commit_turn(version, client_turn_id, request_digest, messages),
        )

    async def async_commit_history_turns(
        self, *, version: AgentHistoryVersion, commits: tuple[AgentHistoryTurnCommit, ...],
        messages: list[dict[str, object]],
        replacements: tuple[AgentHistoryMessageReplacement, ...] = (),
    ) -> AgentHistorySnapshot:
        """
        在一次展示提交中保存主运行内各输入的独立回执映射。

        :param version: 主运行准入绑定的实际会话实例
        :param commits: 普通及 steering 输入各自的有序 wire 身份映射
        :param messages: 覆盖所有映射且不存在无归属行的最终展示
        :param replacements: 捕获版本下既有消息的完整替换，与追加及回执一次提交
        :return: 整批展示及回执成功提交后的冻结快照
        """
        repository = self._require_history_repository()
        return await self._run_operation(
            version.session_id, lambda: repository.commit_turns(version, commits, messages, replacements=replacements),
        )

    async def async_replace_history(
        self, *, version: AgentHistoryVersion, messages: list[dict[str, object]],
        title: Optional[str] = None,
    ) -> AgentHistorySnapshot:
        """
        按精确展示版本替换完整快照，冲突时不重放旧内容。

        :param version: 用户编辑所依据的实际实例和展示版本
        :param messages: 完整新展示，空列表表示明确清空
        :param title: 显式新标题；None 保留原标题，空白按新展示生成默认标题
        :return: 替换成功提交后的权威冻结快照，原提交回执保留
        """
        repository = self._require_history_repository()
        return await self._run_operation(version.session_id, lambda: repository.replace(version, messages, title=title))

    async def shutdown(self) -> None:
        """
        拒绝新写入并等待当前会话锁和 worker 操作取得终态。
        """
        self.begin_shutdown()
        current = asyncio.current_task()
        tasks = tuple(task for task in self._active_tasks if task is not current)
        if tasks:
            # wait 不会在生命周期超时时取消实际写入；外层可及时返回并保留
            # 数据库 worker owner，已开始的事务继续由 worker 收口。
            await asyncio.wait(tasks)

    async def async_append_display_messages(
        self,
        *,
        session_id: str,
        user_id: Optional[str] = None,
        messages: Optional[list[dict[str, object]]] = None,
        username: Optional[str] = None,
        channel: Optional[Any] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
    ) -> None:
        """
        异步追加展示消息，等待同步事务取得确定终态。
        """
        for attempt in range(4):
            try:
                await self._run_write(
                    session_id,
                    lambda repository: repository.append_display_messages(
                        session_id=session_id,
                        user_id=user_id,
                        messages=messages,
                        username=username,
                        channel=channel,
                        source=source,
                        original_chat_id=original_chat_id,
                        client_session_id=client_session_id,
                    )
                )
                break
            except AgentHistoryWriteConflictError:
                if attempt == 3:
                    raise
        return None

    async def async_save_display_messages(
        self,
        *,
        session_id: str,
        user_id: Optional[str] = None,
        messages: Optional[list[dict[str, object]]] = None,
        username: Optional[str] = None,
        channel: Optional[Any] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
    ) -> None:
        """
        异步保存展示消息快照，实际写入由有界 worker 承接。
        """
        await self._run_write(
            session_id,
            lambda repository: repository.save_display_messages(
                session_id=session_id,
                user_id=user_id,
                messages=messages,
                username=username,
                channel=channel,
                source=source,
                original_chat_id=original_chat_id,
                client_session_id=client_session_id,
            )
        )
        return None

    async def async_save_agent_messages(
        self,
        *,
        session_id: str,
        user_id: str,
        messages: list[dict[str, object]],
    ) -> None:
        """
        异步保存可恢复的原始消息。
        """
        await self._run_write(
            session_id,
            lambda repository: repository.save_agent_messages(
                session_id=session_id,
                user_id=user_id,
                messages=messages,
            )
        )

    async def async_update_title_if_empty(
        self,
        *,
        session_id: str,
        user_id: Optional[str],
        title: Optional[str],
        username: Optional[str] = None,
        channel: Optional[Any] = None,
        source: Optional[str] = None,
        original_chat_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
    ) -> None:
        """
        异步写入首次生成的会话标题。
        """
        await self._run_write(
            session_id,
            lambda repository: repository.update_title_if_empty(
                session_id=session_id,
                user_id=user_id,
                title=title,
                username=username,
                channel=channel,
                source=source,
                original_chat_id=original_chat_id,
                client_session_id=client_session_id,
            )
        )


_configured_agent_chat_service: AgentChatService | None = None
_configured_agent_chat_persistence: AgentChatPersistenceService | None = None


def configure_agent_chat_service(service: AgentChatService) -> None:
    """
    由启动组合根登记同步 Agent 会话服务。
    """
    global _configured_agent_chat_service
    _configured_agent_chat_service = service


def get_configured_agent_chat_service() -> AgentChatService:
    """
    返回启动阶段登记的 Agent 会话服务。
    """
    if _configured_agent_chat_service is None:
        raise RuntimeError("Agent 会话服务尚未配置")
    return _configured_agent_chat_service


def configure_agent_chat_persistence(
    service: AgentChatPersistenceService,
) -> None:
    """
    由启动组合根登记 Agent 编排所需的同步持久化端口。
    """
    global _configured_agent_chat_persistence
    _configured_agent_chat_persistence = service


def reset_agent_chat_service() -> None:
    """
    清除当前 lifespan 的 Agent 会话查询服务。
    """
    global _configured_agent_chat_service
    _configured_agent_chat_service = None


def reset_agent_chat_persistence() -> None:
    """
    清除当前 lifespan 的 Agent 会话持久化服务。
    """
    global _configured_agent_chat_persistence
    _configured_agent_chat_persistence = None


def get_configured_agent_chat_persistence() -> AgentChatPersistenceService:
    """
    返回由启动组合根登记的 AgentChat worker 端口。
    """
    if _configured_agent_chat_persistence is None:
        raise RuntimeError("Agent 会话持久化服务尚未配置")
    return _configured_agent_chat_persistence
