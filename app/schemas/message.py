"""
通知、交互消息和推送订阅的数据结构。
"""

import re as _re
from dataclasses import asdict as _asdict
from dataclasses import dataclass as _dataclass
from dataclasses import field as _field
from enum import Enum
from typing import Any, Dict, List, Optional, Union
from typing import Literal as _Literal

from pydantic import BaseModel, Field, field_validator
from pydantic import ConfigDict as _ConfigDict
from pydantic import PrivateAttr as _PrivateAttr

from app.foundation.url import is_safe_http_url as _is_safe_http_url
from app.schemas.common import JsonData
from app.schemas.delivery import DeliveryResult as _DeliveryResult
from app.schemas.notification import ChannelCapabilityManager as _ChannelCapabilityManager
from app.schemas.notification import NotificationTextFormat as _NotificationTextFormat
from app.schemas.types import ContentType, MessageType, NotificationChannel


class MessageClearScope(str, Enum):
    """
    通知中心清理范围。
    """

    # 全部消息
    All = "all"
    # 系统消息
    System = "system"
    # 媒体消息
    Media = "media"


class MessageClearBefore(BaseModel):
    """
    通知中心按范围记录的清理时间。
    """

    all: int = Field(default=0, description="全部消息清理时间")
    system: int = Field(default=0, description="系统消息清理时间")
    media: int = Field(default=0, description="媒体消息清理时间")


class MessageResponse(BaseModel):
    """
    消息发送响应，包含消息ID等信息用于后续编辑。
    """

    message_id: Optional[Union[str, int]] = Field(default=None, description="消息ID")
    chat_id: Optional[Union[str, int]] = Field(default=None, description="聊天ID")
    channel: Optional[NotificationChannel] = Field(default=None, description="消息渠道")
    source: Optional[str] = Field(default=None, description="消息来源")
    metadata: Optional[Dict[str, JsonData]] = Field(
        default=None,
        description="由所属平台解释的发送上下文，公共用例不解释协议字段",
    )
    success: bool = Field(default=False, description="是否发送成功")


class MessageHistoryItem(BaseModel):
    """
    消息历史记录，覆盖各渠道接收的用户消息与系统发送的通知消息。
    """

    id: Optional[int] = Field(default=None, description="消息ID")
    channel: Optional[str] = Field(default=None, description="消息渠道")
    source: Optional[str] = Field(default=None, description="消息来源")
    mtype: Optional[str] = Field(default=None, description="消息类型")
    title: Optional[str] = Field(default=None, description="标题")
    text: Optional[str] = Field(default=None, description="文本内容")
    image: Optional[str] = Field(default=None, description="图片")
    poster: Optional[str] = Field(default=None, description="独立媒体海报，不使用背景图回退")
    link: Optional[str] = Field(default=None, description="链接")
    userid: Optional[str] = Field(default=None, description="用户ID")
    reg_time: Optional[str] = Field(default=None, description="登记时间")
    action: Optional[int] = Field(default=None, description="消息方向：0-接收消息，1-发送消息")
    note: Optional[JsonData] = Field(default=None, description="附件json")


class MessageClearData(BaseModel):
    """
    消息中心各范围的清理时间。
    """

    clear_before: MessageClearBefore = Field(description="各范围清理时间")


class IncomingMessage(BaseModel):
    """
    外来消息。
    """

    class MessageImage(BaseModel):
        """
        外来消息图片。
        """

        ref: str = Field(description="附件的访问地址或渠道文件引用")
        name: Optional[str] = Field(default=None, description="附件文件名")
        mime_type: Optional[str] = Field(default=None, description="附件的 MIME 类型")
        size: Optional[int] = Field(default=None, description="附件大小，单位为字节")

        @classmethod
        def from_value(cls, value: Any) -> Optional["IncomingMessage.MessageImage"]:
            """
            将字符串或字典图片数据归一化为图片模型。

            :param value: 图片引用字符串、图片字典或现有图片对象
            :return: 规范图片对象；没有有效引用或输入类型不支持时返回 None
            """
            if value is None:
                return None
            if isinstance(value, cls):
                return value
            if isinstance(value, str):
                return cls(ref=value)
            if isinstance(value, dict):
                ref = (
                    value.get("ref")
                    or value.get("url")
                    or value.get("image_url")
                    or value.get("file_url")
                )
                if not ref:
                    return None
                size = value.get("size")
                try:
                    size = int(size) if size is not None else None
                except (TypeError, ValueError):
                    size = None
                return cls(
                    ref=ref,
                    name=value.get("name") or value.get("filename"),
                    mime_type=value.get("mime_type") or value.get("content_type"),
                    size=size,
                )
            return None

        @classmethod
        def normalize_list(
                cls, values: Optional[Any]
        ) -> Optional[List["IncomingMessage.MessageImage"]]:
            """
            归一化单项或列表图片输入，忽略无有效引用的条目。

            :param values: 单个图片输入或图片输入列表
            :return: 有效图片列表；输入为空或没有有效条目时返回 None
            """
            if not values:
                return None
            if not isinstance(values, list):
                values = [values]
            normalized = []
            for value in values:
                item = cls.from_value(value)
                if item:
                    normalized.append(item)
            return normalized or None

    class MessageAttachment(BaseModel):
        """
        外来消息附件（非图片/非语音）。
        """

        ref: str = Field(description="附件的访问地址或渠道文件引用")
        name: Optional[str] = Field(default=None, description="附件文件名")
        mime_type: Optional[str] = Field(default=None, description="附件的 MIME 类型")
        size: Optional[int] = Field(default=None, description="附件大小，单位为字节")

    userid: Optional[Union[str, int]] = Field(default=None, description="平台实际发送者ID，不得填入群或回复目标")
    username: Optional[Union[str, int]] = Field(default=None, description="用户名称")
    is_channel_admin: Optional[bool] = Field(default=None, description="渠道适配器依据稳定用户 ID、管理员名单及渠道主用户 ID 生成的授权事实")
    channel: Optional[NotificationChannel] = Field(default=None, description="消息渠道")
    source: Optional[str] = Field(default=None, description="来源（渠道名称）")
    text: Optional[str] = Field(default=None, description="消息体")
    date: Optional[str] = Field(default=None, description="时间")
    action: Optional[int] = Field(default=0, description="消息方向")
    is_callback: Optional[bool] = Field(default=False, description="是否为回调消息")
    message_id: Optional[Union[str, int]] = Field(default=None, description="消息ID（用于回调时定位原消息）")
    chat_id: Optional[str] = Field(default=None, description="聊天ID（用于回调时定位聊天）")
    thread_id: Optional[str] = Field(default=None, description="由平台解析的话题或线程 ID，缺失表示当前消息没有已知线程")
    conversation_type: _Literal["private", "group", "unknown"] = Field(
        default="unknown", description="受信渠道解析的会话类型；未知时不能证明私聊身份"
    )
    reply_to_message_id: Optional[Union[str, int]] = Field(default=None, description="回复目标消息ID（用于 ForceReply 等回复场景）")
    callback_query: Optional[Dict[str, Any]] = Field(default=None, description="完整的回调查询信息（原始数据）")
    images: Optional[List[MessageImage]] = Field(default=None, description="图片列表（图片URL或file_id）")
    audio_refs: Optional[List[str]] = Field(default=None, description="语音/音频引用列表")
    files: Optional[List[MessageAttachment]] = Field(default=None, description="文件附件列表")
    callback_data: Optional[str] = Field(default=None, description="结构化按钮回调数据（优先于 CALLBACK: 文本前缀）")

    _admission_proof: object = _PrivateAttr(default=None)
    # 仅受信入站解析器登记本轮的会话参考，模型序列化不携带群聊原文。
    _conversation_context: tuple[str, ...] = _PrivateAttr(default=())

    @field_validator("images", mode="before")
    @classmethod
    def _normalize_images(
            cls, value: Any
    ) -> Optional[List["IncomingMessage.MessageImage"]]:
        """
        在模型校验前归一化外来消息的图片字段。
        """
        return cls.MessageImage.normalize_list(value)

    def to_dict(self) -> dict[str, Any]:
        """
        转换为字典。
        """
        items = self.model_dump()
        for k, v in items.items():
            if isinstance(v, NotificationChannel):
                items[k] = v.value
        return items


@_dataclass
class NotificationBlock:
    """
    通知段落，内容均为普通文本。

    单独标题开启分节，节中的标题和正文对表示一个条目。

    :param title: 段落或分节标题，省略时只显示正文
    :param text: 段落正文，省略时只显示标题
    :param collapsed: 支持折叠的渠道是否折叠显示正文；其他渠道按普通段落显示
    """

    title: Optional[str] = None
    text: Optional[str] = None
    collapsed: bool = False


@_dataclass
class NotificationField:
    """
    通知字段行，名称和值均为普通文本。

    :param label: 字段名称
    :param value: 字段值
    :param full_width: 是否独占一行；默认与相邻字段两两并排
    """

    label: str
    value: str
    full_width: bool = False


@_dataclass
class NotificationLink:
    """
    通知链接，只接受不含凭据的 http(s) 地址。

    :param label: 链接文字
    :param url: 链接地址
    :raises ValueError: 地址不是安全的 http(s) 地址
    """

    label: str
    url: str

    def __post_init__(self) -> None:
        """
        在构造时拒绝渠道会解析出不同目标的地址。
        """
        if not _is_safe_http_url(self.url):
            raise ValueError("通知链接只支持不含凭据的 http(s) 地址")


@_dataclass
class NotificationContent:
    """
    通用结构化通知，由宿主按渠道能力渲染。

    版式固定为标题、字段、链接、段落和页脚，不包含签到等业务规则。

    :param title: 整条通知的标题
    :param blocks: 按展示顺序排列的通知段落，默认空列表
    :param fields: 字段行，默认空列表
    :param links: 链接，默认空列表
    :param footer: 通知页脚，例如来源说明，默认为空
    """

    title: Optional[str] = None
    blocks: List[NotificationBlock] = _field(default_factory=list)
    fields: List[NotificationField] = _field(default_factory=list)
    links: List[NotificationLink] = _field(default_factory=list)
    footer: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """
        返回普通的标题、字段、链接、段落和页脚数据，不包含渠道配置或格式标记。

        仅输出非默认扩展字段（段落省略默认的 ``collapsed=False``，主体省略空 ``fields``、
        ``links`` 与 ``footer``），保持仅使用标题和段落的既有调用方键集合兼容。

        :return: 递归转换后的字典
        """
        serialized_blocks: List[Dict[str, Any]] = []
        for block in self.blocks:
            item: Dict[str, Any] = {"title": block.title, "text": block.text}
            if block.collapsed:
                item["collapsed"] = True
            serialized_blocks.append(item)
        payload: Dict[str, Any] = {
            "title": self.title,
            "blocks": serialized_blocks,
        }
        if self.fields:
            payload["fields"] = [_asdict(field) for field in self.fields]
        if self.links:
            payload["links"] = [_asdict(link) for link in self.links]
        if self.footer is not None:
            payload["footer"] = self.footer
        return payload

    def render(self, text_format: _NotificationTextFormat) -> str:
        """
        按声明的语法生成正文，渠道标题、卡片和按钮仍由各适配器添加。

        :param text_format: 渠道声明支持的正文语法
        :return: 已按目标语法转义并排版的通知正文
        """
        return self._render(text_format.value)

    def plain_text(self) -> str:
        """
        生成不含标记和标题的纯文本，供插件作为 text 回退。

        :return: 字段、链接、段落和页脚按行拼接的纯文本
        """
        return self._render("plain")

    def _render(self, text_format: str) -> str:
        """
        把数据交给无状态文本转换。
        """
        # 按需加载文本转换，保持普通消息模型导入轻量。
        from app.foundation.text import render_notification as _render_notification

        return _render_notification(
            self.title,
            [_asdict(block) for block in self.blocks],
            text_format,
            fields=[_asdict(field) for field in self.fields],
            links=[_asdict(link) for link in self.links],
            footer=self.footer,
        )


_NOTICE_TYPE_PATTERN = _re.compile(r"[a-z][a-z0-9_]{0,31}")
# 插件样本可借用的真实媒体场景，插件通知自身不能作为来源。
_SAMPLE_MEDIA_SCENES = frozenset({
    ContentType.SubscribeAdded, ContentType.SubscribeComplete, ContentType.OrganizeSuccess, ContentType.DownloadAdded,
})


def validate_notice_type(value: str) -> str:
    """
    校验插件通知类型，类型用于模板中的 ``notice.type`` 分支。

    :param value: 插件声明或发送时传入的通知类型
    :return: 原样返回的合法类型
    :raises ValueError: 不是小写字母开头、只含小写字母、数字和下划线的 1 至 32 个字符
    """
    if not isinstance(value, str) or not _NOTICE_TYPE_PATTERN.fullmatch(value):
        raise ValueError("插件通知类型必须以小写字母开头，只含小写字母、数字和下划线，最长 32 个字符")
    return value


@_dataclass
class PluginNotificationSample:
    """
    插件通知类型的预览样本，供通知模板设置页渲染和试发。

    :param title: 样本标题
    :param text: 样本纯文本正文
    :param image: 样本图片的 http(s) 地址
    :param content: 样本结构化内容
    :param variables: 样本的插件模板变量，规则与发送时的 ``template_vars`` 相同
    :param media_scene: 借用该既有场景最近一条真实记录生成媒体变量；省略时只用样本数据
    :raises ValueError: 媒体场景不是四个既有场景之一
    """

    title: str
    text: Optional[str] = None
    image: Optional[str] = None
    content: Optional[NotificationContent] = None
    variables: Dict[str, Any] = _field(default_factory=dict)
    media_scene: Optional[ContentType] = None

    def __post_init__(self) -> None:
        """
        在声明时拒绝字段类型错误和不能提供真实媒体记录的场景，使错误留在插件钩子内被隔离。
        """
        if not isinstance(self.title, str) or not all(
            value is None or isinstance(value, str) for value in (self.text, self.image)
        ):
            raise ValueError("样本标题必须是字符串，正文和图片为字符串或空")
        if self.content is not None and not isinstance(self.content, NotificationContent):
            raise ValueError("样本结构化内容必须是 NotificationContent")
        if not isinstance(self.variables, dict):
            raise ValueError("样本变量必须是字典")
        if self.media_scene is not None and self.media_scene not in _SAMPLE_MEDIA_SCENES:
            raise ValueError("样本媒体场景只能是订阅添加、订阅完成、下载开始或入库成功")


@_dataclass
class PluginNotificationType:
    """
    插件声明的一类通知，由 ``get_notification_types`` 返回。

    :param type: 发送时传入的 ``notice_type``
    :param name: 设置页展示的类型名称
    :param description: 类型说明，提示该类型何时发送
    :param sample: 预览样本；省略时用名称和说明生成
    :raises ValueError: 类型不符合 :func:`validate_notice_type`
    """

    type: str
    name: str
    description: Optional[str] = None
    sample: Optional[PluginNotificationSample] = None

    def __post_init__(self) -> None:
        """
        在声明时拒绝发送时无法使用的类型和字段类型错误。
        """
        validate_notice_type(self.type)
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("插件通知类型名称必须是非空字符串")
        if self.description is not None and not isinstance(self.description, str):
            raise ValueError("插件通知类型说明必须是字符串或空")
        if self.sample is not None and not isinstance(self.sample, PluginNotificationSample):
            raise ValueError("插件通知类型样本必须是 PluginNotificationSample")


@_dataclass(frozen=True)
class PluginNotificationCatalogEntry:
    """
    一个源插件声明的通知类型，由插件运行时投影，供通知模板设置和预览读取。

    :param plugin_id: 源插件 ID，与 ``pluginMessage:<插件ID>`` 覆盖键一致
    :param plugin_name: 源插件展示名
    :param plugin_icon: 插件图标引用，原样交给前端展示
    :param types: 去重后的通知类型声明，保持插件声明顺序
    """

    plugin_id: str
    plugin_name: str
    plugin_icon: Optional[str]
    types: tuple[PluginNotificationType, ...]


class PluginNoticeRef(BaseModel):
    """
    插件通知的模板身份，由插件 SDK 填写，不写入消息历史表。

    分身使用源插件 ID 选择模板覆盖，实例 ID 和展示名只供模板区分来源。
    """

    model_config = _ConfigDict(frozen=True)

    plugin_id: str = Field(description="源插件 ID，选择 pluginMessage:<插件ID> 覆盖")
    instance_id: str = Field(description="发送通知的插件运行实例 ID，分身与源插件不同")
    plugin_name: str = Field(default="", description="发送通知的插件实例展示名")
    type: str = Field(description="插件声明的通知类型")

    @field_validator("type")
    @classmethod
    def check_type(cls, value: str) -> str:
        """
        与插件声明共用通知类型规则。
        """
        return validate_notice_type(value)


class Message(BaseModel):
    """
    消息。

    :ivar _notification_route_scope: 仅在运行时使用的通知隔离路由范围，不写入消息数据
    :ivar _notification_includes_user: 合并后的管理员路由是否同时匹配订阅账号的个人通知规则
    :ivar _task_group_chat_id: 由任务投递授权绑定的群地址，不写入消息数据
    """

    channel: Optional[NotificationChannel] = Field(default=None, description="消息渠道")
    source: Optional[str] = Field(default=None, description="消息来源")
    mtype: Optional[MessageType] = Field(default=None, description="消息类型")
    ctype: Optional[ContentType] = Field(default=None, description="内容类型")
    title: Optional[str] = Field(default=None, description="标题")
    text: Optional[str] = Field(default=None, description="文本内容")
    image: Optional[str] = Field(default=None, description="图片")
    native_image: bool = Field(default=False, description="将 image 作为完整原图发送；由宿主适配渠道，不支持上传时明确降级，默认保留封面语义")
    poster: Optional[str] = Field(default=None, description="独立媒体海报，不使用背景图回退")
    icon: Optional[str] = Field(default=None, description="通知来源图标引用：HTTP(S) 地址、site:<站点ID> 或 plugin:<图标文件名>；仅由支持来源图标的渠道使用，不替代 image 和 poster")
    voice_path: Optional[str] = Field(default=None, description="语音文件路径")
    file_path: Optional[str] = Field(default=None, description="本地附件路径；宿主按渠道上传，不支持时明确提示，发送后保留源文件")
    file_name: Optional[str] = Field(default=None, description="发送时展示的文件名")
    voice_caption: Optional[str] = Field(default=None, description="语音消息附带说明文字")
    link: Optional[str] = Field(default=None, description="链接")
    userid: Optional[Union[str, int]] = Field(default=None, description="用户ID")
    username: Optional[Union[str, int]] = Field(default=None, description="用户名称")
    subscription_owner_identity: Optional[str] = Field(
        default=None, description="订阅或下载通知的稳定账号身份，空字符串表示旧记录待查证",
    )
    date: Optional[str] = Field(default=None, description="时间")
    action: Optional[int] = Field(default=1, description="消息方向")
    targets: Optional[dict[str, Any]] = Field(default=None, description="消息目标用户ID字典，未指定用户ID时使用")
    buttons: Optional[List[List[dict[str, Any]]]] = Field(
        default=None,
        description="按钮列表，格式：[[{\"text\": \"按钮文本\", \"callback_data\": \"回调数据\", \"url\": \"链接\"}]]",
    )
    force_reply: bool = Field(default=False, description="平台原生回复请求标记，由所属模块解释")
    original_message_id: Optional[Union[str, int]] = Field(default=None, description="原消息ID，用于编辑消息")
    original_chat_id: Optional[str] = Field(default=None, description="原消息的聊天ID，用于编辑消息")
    thread_id: Optional[str] = Field(default=None, description="原会话内的回复话题或线程 ID")
    delivery_kind: Optional[_Literal["event_notification", "reply", "task_result", "authorization_receipt"]] = Field(
        default=None, description="宿主的投递语义，决定使用通知开关还是交互开关",
    )
    private_delivery: bool = Field(default=False, description="是否必须按用户身份投递到私聊，禁止回退原会话或最近会话映射")
    disable_web_page_preview: Optional[bool] = Field(default=None, description="链接预览偏好，实际支持与校验由所属平台决定")
    parse_mode: Optional[str] = Field(default=None, description="平台文本格式提示，由所属模块校验和编码")
    rich_message: Optional[str] = Field(
        default=None,
        description="平台富文本兼容正文，按 rich_message_format 编码，公共文本回退使用 text",
    )
    rich_message_format: _Literal["markdown", "html"] = Field(
        default="markdown", description="平台富文本格式；缺省为 Markdown，HTML 仅由 Telegram Rich Message 使用",
    )
    rich_content: Optional[NotificationContent] = Field(default=None, description="渠道无关的结构化通知，宿主按能力渲染；text 始终保留为纯文本回退")
    plugin_notice: Optional[PluginNoticeRef] = Field(
        default=None, description="插件通知的模板身份；存在时 ctype 为 pluginMessage，由宿主按插件通知模板生成文字",
    )
    save_history: bool = Field(default=True, description="是否写入消息历史")
    content_generated: bool = Field(
        default=False,
        description="宿主已生成并冻结场景文字；持久投递与重试不再套用配置模板，用户模板不可赋值",
    )

    # 通知隔离路由范围，仅在运行时传递给通知模块，不写入消息数据
    _notification_route_scope: Optional[str] = _PrivateAttr(default=None)
    _notification_includes_user: bool = _PrivateAttr(default=False)
    _delivery_connection: tuple[str, str] | None = _PrivateAttr(default=None)
    _delivery_connections: frozenset[tuple[str, str]] | None = _PrivateAttr(default=None)
    _delivery_results: Optional[list[_DeliveryResult]] = _PrivateAttr(default=None)
    _attachment_part: int = _PrivateAttr(default=0)
    _attachment_part_final: bool = _PrivateAttr(default=True)
    _task_recipient: tuple[str, int, str] | None = _PrivateAttr(default=None)
    _task_group_chat_id: str | None = _PrivateAttr(default=None)

    _notification_owner_identity: str | None = _PrivateAttr(default=None)

    @property
    def notification_owner_identity(self) -> str | None:
        """
        返回不随改名或重建账号复用的消息归属。
        """
        return self.subscription_owner_identity or self._notification_owner_identity

    def set_notification_owner_identity(self, identity: str) -> None:
        """
        记录通知路由已经按仓储核对的账号身份。
        """
        self._notification_owner_identity = identity

    def bind_task_recipient(
        self, authorization_id: str, user_id: int, identity: str, *, group_chat_id: str | None = None,
    ) -> None:
        """
        保留宿主签发的任务接收人供出队检查，序列化时不携带该授权。

        :param authorization_id: 任务冻结的渠道成员 ID
        :param user_id: 执行账号的主键
        :param identity: 执行账号的不可变身份
        :param group_chat_id: 已授权的原群地址；默认向个人投递
        """
        self._task_recipient = (authorization_id, user_id, identity)
        self._task_group_chat_id = group_chat_id

    @property
    def task_recipient(self) -> tuple[str, int, str] | None:
        """
        返回当前进程内任务投递的授权和账号绑定。
        """
        return self._task_recipient

    @property
    def task_group_chat_id(self) -> str | None:
        """
        返回入队时已授权的原群地址，供派发前复核。
        """
        return self._task_group_chat_id

    def bind_delivery_connection(self, connection_id: str, identity_namespace: str) -> None:
        """
        将已验证的宿主投递绑定到连接与身份空间。

        :param connection_id: 当前连接不可变 ID
        :param identity_namespace: 当前连接的身份空间
        """
        self._delivery_connection = (connection_id, identity_namespace)

    @property
    def delivery_connection(self) -> tuple[str, str] | None:
        """
        返回运行时连接限制，该限制不写入外部消息协议。
        """
        return self._delivery_connection

    def limit_delivery_connections(self, connections: frozenset[tuple[str, str]]) -> None:
        """
        为持久化派发应用首次认领时的连接及身份范围。

        :param connections: 已保存且允许使用的连接 ID 和身份空间
        """
        self._delivery_connections = connections

    def accepts_delivery_connection(self, connection_id: str | None, identity_namespace: str | None) -> bool:
        """
        检查当前连接是否仍属于这次持久投递的范围。

        :param connection_id: 渠道实例的稳定 ID
        :param identity_namespace: 当前目标身份空间
        :return: 普通通知或首次计划允许的连接返回 True
        """
        if self._delivery_connections is None:
            return True
        return bool(connection_id and identity_namespace and (connection_id, identity_namespace) in self._delivery_connections)

    def set_attachment_part(self, index: int, *, final: bool) -> None:
        """
        标记本次派发里的组合附件位置。原始消息和存储协议不携带此位置。
        """
        self._attachment_part = index
        self._attachment_part_final = final

    @property
    def attachment_part_offset(self) -> int:
        """
        给组合附件预留独立分段范围，保持单条通知既有分段编号。
        """
        return self._attachment_part * 4096

    @property
    def attachment_part_final(self) -> bool:
        """
        标记已处理的部分是否结束本次组合投递。
        """
        return self._attachment_part_final

    def collect_delivery_results(self) -> list[_DeliveryResult]:
        """
        为一次发送创建独立结果记录，序列化消息时不保存回执。

        :return: 本次发送的可追加结果列表
        """
        if self._delivery_results is None:
            self._delivery_results = []
        return self._delivery_results

    def record_delivery_result(self, result: _DeliveryResult) -> None:
        """
        向本次派发已登记的回执列表追加一项。

        :param result: 来自匹配实例的单项结果
        """
        if self._delivery_results is not None:
            self._delivery_results.append(result)

    def channel_text(self, channel: NotificationChannel, config: Optional[dict[str, object]] = None) -> Optional[str]:
        """
        仅返回能力声明和实例模式允许的专用正文；缺少能力时保留原始通知。
        """
        text_format = _ChannelCapabilityManager.get_notification_text_format(channel, config)
        if text_format is None or self.rich_content is None:
            return None
        return self.rich_content.render(text_format)

    def channel_text_chunks(self, channel: NotificationChannel, max_bytes: Optional[int] = None) -> List[str]:
        """
        按段落读取有界渠道正文；缺失或单段超限时由渠道继续使用原 text。
        """
        text = self.channel_text(channel)
        if not text:
            return []
        if max_bytes is None:
            capability = _ChannelCapabilityManager.get_capabilities(channel)
            max_bytes = capability.notification_text_bytes if capability else 0
        if max_bytes <= 0:
            return [text]
        paragraphs = text.split("\n\n")
        if any(len(part.encode("utf-8")) > max_bytes for part in paragraphs):
            return []
        chunks = []
        current: List[str] = []
        for part in paragraphs:
            candidate = "\n\n".join(current + [part])
            if current and len(candidate.encode("utf-8")) > max_bytes:
                chunks.append("\n\n".join(current))
                current = []
            current.append(part)
        chunks.append("\n\n".join(current))
        return chunks

    def set_notification_route_scope(self, scope: Optional[str], *, include_user: bool = False) -> None:
        """
        设置运行时通知路由范围，支持管理员默认目标和用户个人目标的区分。

        :param scope: 渠道使用的通知路由范围
        :param include_user: 管理员同时为订阅归属人时，允许该路由匹配个人通知规则
        """
        self._notification_route_scope = scope
        self._notification_includes_user = scope == "admin" and include_user

    @property
    def notification_route_scope(self) -> Optional[str]:
        """
        返回运行时通知路由范围，不影响消息序列化和历史记录。
        """
        return self._notification_route_scope

    @property
    def notification_includes_user(self) -> bool:
        """
        表示合并后的管理员路由是否也应匹配个人通知规则。
        """
        return self._notification_includes_user

    def to_dict(self) -> dict[str, Any]:
        """
        转换为字典。
        """
        items = self.model_dump()
        for k, v in items.items():
            if isinstance(v, NotificationChannel) or isinstance(v, MessageType):
                items[k] = v.value
        return items


class NotificationSwitch(BaseModel):
    """
    消息开关。
    """

    mtype: Optional[str] = Field(default=None, description="消息类型")
    wechat: Optional[bool] = Field(default=False, description="微信开关")
    feishu: Optional[bool] = Field(default=False, description="飞书开关")
    telegram: Optional[bool] = Field(default=False, description="TG开关")
    slack: Optional[bool] = Field(default=False, description="Slack开关")
    synologychat: Optional[bool] = Field(default=False, description="SynologyChat开关")
    vocechat: Optional[bool] = Field(default=False, description="VoceChat开关")
    webpush: Optional[bool] = Field(default=False, description="WebPush开关")
    qq: Optional[bool] = Field(default=False, description="QQ开关")


class Subscription(BaseModel):
    """
    客户端消息订阅。
    """

    endpoint: Optional[str] = Field(default=None, description="请求端点地址")
    keys: Optional[dict[str, str]] = Field(default_factory=dict, description="推送订阅的加密公钥与认证密钥")


class WebPushPublicKeyData(BaseModel):
    """
    浏览器 Web Push 订阅使用的 VAPID 公钥响应数据。
    """

    public_key: str = Field(description="base64url 编码的未压缩 P-256 VAPID 公钥")


class SubscriptionMessage(BaseModel):
    """
    客户端订阅消息体。
    """

    title: Optional[str] = Field(default=None, description="标题")
    body: Optional[str] = Field(default=None, description="正文内容")
    icon: Optional[str] = Field(default=None, description="Vuetify 存储图标")
    url: Optional[str] = Field(default=None, description="访问地址")
    data: Optional[dict[str, JsonData]] = Field(default_factory=dict, description="返回的结构化数据")


class AgentWebChatRequest(BaseModel):
    """
    Web 智能助手对话请求。
    """

    class AgentWebChatFile(BaseModel):
        """
        Web 智能助手输入附件。
        """

        ref: str = Field(..., min_length=1, description="附件的访问地址或渠道文件引用")
        name: Optional[str] = Field(None, description="附件文件名")
        mime_type: Optional[str] = Field(None, description="附件的 MIME 类型")
        size: Optional[int] = Field(None, description="附件大小，单位为字节")
        local_path: Optional[str] = Field(None, description="附件在服务端的本地路径")
        status: Optional[str] = Field(None, description="附件处理状态")

    text: str = Field(default="", description="用户本轮输入")
    display_text: Optional[str] = Field(None, description="展示历史中记录的用户可读文本；为空时使用 text")
    session_id: Optional[str] = Field(None, description="前端会话标识，相同标识复用同一段 Agent 记忆")
    images: Optional[List[str]] = Field(default_factory=list, description="图片 URL 或 data URL 列表")
    audio_refs: Optional[List[str]] = Field(default_factory=list, description="语音/音频引用列表")
    files: Optional[List[AgentWebChatFile]] = Field(default_factory=list, description="文件附件列表")
    choice_selection: Optional[Dict[str, JsonData]] = Field(default=None, description="用户通过按钮选择时的完整选择快照")
    original_message_id: Optional[Union[str, int]] = Field(
        default=None,
        description="WebAgent 按钮回调关联的原消息 ID，用于传统交互原地编辑卡片",
    )
    original_chat_id: Optional[Union[str, int]] = Field(default=None, description="WebAgent 按钮回调关联的原聊天 ID，用于传统交互原地编辑卡片")
    echo_user: bool = Field(default=True, description="是否在展示历史中记录本轮用户消息")


class AgentWebChoiceRequest(BaseModel):
    """
    Web 智能助手按钮选择请求。
    """

    session_id: Optional[str] = Field(None, description="前端会话标识，用于保持与原对话窗口的关联")
    callback_data: str = Field(..., min_length=1, description="Agent 工具生成的按钮回调数据")
    original_message_id: Optional[Union[str, int]] = Field(default=None, description="WebAgent 原助手消息 ID，用于传统按钮回调原地编辑")
    original_chat_id: Optional[Union[str, int]] = Field(default=None, description="WebAgent 原聊天 ID，用于传统按钮回调原地编辑")


class MessageAttachmentRead(BaseModel):
    """
    模块产生的读取事实，不包含授权或任意可执行对象。
    """

    model_config = _ConfigDict(extra="forbid", frozen=True)

    method: str | None = Field(default=None, description="既有模块下载方法；与 URL 二选一")
    parameters: dict[str, str] = Field(default_factory=dict, description="模块方法拥有的引用参数")
    url: str | None = Field(default=None, description="模块解码后的 HTTP 地址，仍经过宿主网络策略")
    encoding: _Literal["bytes", "data_url", "base64_jpeg"] = Field(default="bytes", description="既有模块方法的返回编码")
    audio_filename: str = Field(default="input.ogg", description="音频扩展名推断失败时使用的文件名")
    exact_filename: bool = Field(default=False, description="平台已确认格式，无需根据引用推断扩展名")
