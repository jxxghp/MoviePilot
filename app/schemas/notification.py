"""
通知渠道能力与 API 输出模型。
"""

from dataclasses import dataclass
from enum import Enum
from typing import Annotated as _Annotated
from typing import Dict, Literal, Optional, Set
from typing import Union as _Union

from pydantic import AfterValidator as _AfterValidator
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator
from pydantic import model_validator as _model_validator
from pydantic.json_schema import SkipJsonSchema as _SkipJsonSchema

from app.schemas.common import JsonData
from app.schemas.plugin import validate_plugin_id as _validate_plugin_id
from app.schemas.types import ContentType, NotificationChannel

# 插件覆盖键的前缀，键的其余部分是源插件 ID。
PLUGIN_TEMPLATE_KEY_PREFIX = f"{ContentType.PluginMessage.value}:"


def parse_notification_template_key(value: str) -> tuple[ContentType, Optional[str]]:
    """
    拆分通知模板键，插件覆盖键只接受合法的源插件 ID。

    :param value: 既有场景值、``pluginMessage`` 或 ``pluginMessage:<插件ID>``
    :return: 通知场景及插件覆盖对应的源插件 ID；非插件覆盖时 ID 为空
    :raises ValueError: 场景未知或插件 ID 不合法
    """
    if value.startswith(PLUGIN_TEMPLATE_KEY_PREFIX):
        return ContentType.PluginMessage, _validate_plugin_id(value[len(PLUGIN_TEMPLATE_KEY_PREFIX):])
    try:
        return ContentType(value), None
    except ValueError as error:
        raise ValueError("通知模板键必须是既有通知场景、pluginMessage 或 pluginMessage:<插件ID>") from error


def _validate_notification_template_key(value: str) -> str:
    """
    供请求模型校验模板键，原样返回合法值。
    """
    parse_notification_template_key(value)
    return value


NotificationTemplateKey = _Annotated[str, _AfterValidator(_validate_notification_template_key)]


class NotificationTemplate(BaseModel):
    """
    场景文字定制；缺省字段继承系统来源，空字符串显式清空。

    显式自定义富文本固定为 HTML，继承的业务富文本继续使用内部记录的格式。
    """

    model_config = ConfigDict(extra="forbid")

    title: _Union[StrictStr, _SkipJsonSchema[None]] = Field(default=None, max_length=32768, description="标题模板；缺省继承默认")
    text: _Union[StrictStr, _SkipJsonSchema[None]] = Field(default=None, max_length=32768, description="普通正文模板；缺省继承默认")
    rich_message: _Union[StrictStr, _SkipJsonSchema[None]] = Field(
        default=None, max_length=32768,
        description="HTML 富文本模板；缺省遵循正文选择规则，空字符串清空继承富文本",
    )

    @field_validator("title", "text", "rich_message", mode="before")
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        """
        拒绝显式 null，避免与缺省和空字符串混淆。

        :param value: 调用方显式提交的字段值
        :return: 未改写的原值，交给字符串约束继续校验
        :raises ValueError: 显式提交 null
        """
        if value is None:
            raise ValueError("模板字段不能为 null；使用默认请省略字段")
        return value


class NotificationTemplateDefaults(BaseModel):
    """
    代码维护的默认文字源码；富文本来源格式仅在内部选择和渲染时处理。
    """

    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(default=None, description="代码维护的默认标题模板；无来源时为空")
    text: Optional[str] = Field(default=None, description="代码维护的默认普通正文模板；无来源时为空")
    rich_message: Optional[str] = Field(default=None, description="代码维护的默认富文本模板；无来源时为空")


class TemplateContextSelection(BaseModel):
    """
    当前预览会话的上下文选择，不写入模板配置。
    """

    model_config = ConfigDict(extra="forbid")

    record_id: Optional[str | int] = Field(default=None, description="当前通知场景对应来源中的业务记录主键；插件通知为示例标识")
    overrides: dict[str, JsonData] = Field(default_factory=dict, description="预览和试发的顶层展示变量，支持自定义名称，不改变投递身份")


class TemplatePreviewRequest(BaseModel):
    """
    完整三字段草稿的预览输入。
    """

    model_config = ConfigDict(extra="forbid")

    template_type: NotificationTemplateKey = Field(description="通知场景或 pluginMessage:<插件ID> 插件覆盖")
    template: NotificationTemplate = Field(description="尚未保存的三字段定制")
    format: Literal["plain", "rich"] = Field(description="当前预览格式")
    channel: Literal["telegram"] = Field(default="telegram", description="本期预览渠道")
    context: TemplateContextSelection = Field(default_factory=TemplateContextSelection, description="临时上下文选择")


class TemplateTestRequest(TemplatePreviewRequest):
    """
    显式发送当前草稿；目标仍受宿主授权和规则约束。
    """

    target: Literal["all"] = Field(description="全部符合既有规则的已配置渠道")


class TemplateDiagnostic(BaseModel):
    """
    指向单个文字字段的模板诊断。
    """

    field: Literal["title", "text", "rich_message"] = Field(description="错误所属文字字段")
    message: str = Field(description="可展示的错误原因")
    line: Optional[int] = Field(default=None, ge=1, description="原始模板的行号，从 1 开始。仅有渲染或转换后位置时为空")
    column: Optional[int] = Field(default=None, ge=1, description="原始模板的 Unicode 字符列号，从 1 开始")


class TemplateRenderedMessage(BaseModel):
    """
    渠道选择后的展示内容；不携带身份和投递字段。
    """

    format: Literal["plain", "rich"] = Field(description="实际采用的内容格式")
    title: Optional[str] = Field(default=None, description="普通标题")
    text: Optional[str] = Field(default=None, description="普通正文")
    html: Optional[str] = Field(default=None, description="经过后端受限校验的 Telegram Rich HTML；不作为通用浏览器 HTML 信任源")
    fallback_text: Optional[str] = Field(default=None, description="从富文本生成的可读纯文本回退，不包含标签源码")
    image: Optional[str] = Field(default=None, description="系统提供的图片")

    @_model_validator(mode="after")
    def validate_source(self) -> "TemplateRenderedMessage":
        """
        富文本视图包含实际 HTML 源文，普通视图只使用标题和正文。

        :return: 已满足展示格式合同的响应
        :raises ValueError: 展示格式与 HTML 源文不一致
        """
        if (self.format == "rich") != bool(self.html and self.html.strip()):
            raise ValueError("仅富文本预览包含非空 HTML 源文")
        return self


class TemplatePreviewResponse(BaseModel):
    """
    当前完整草稿的权威校验与预览结果。
    """

    valid: bool = Field(description="完整草稿是否通过校验")
    empty: bool = Field(description="实际输出是否没有可发送内容")
    errors: list[TemplateDiagnostic] = Field(default_factory=list, description="逐字段诊断")
    message: Optional[TemplateRenderedMessage] = Field(default=None, description="当前格式的实际内容；校验失败时为空，不返回未通过校验的草稿")
    variables: list[str] = Field(default_factory=list, description="根据本次安全上下文生成的实际变量路径目录，值为 null 时不列出；当前值由 variable_values 提供")
    variable_values: dict[str, JsonData] = Field(
        default_factory=dict,
        description="合并覆盖值后的展示快照，保留实际 Jinja 根变量名和嵌套结构。目录可省略超限根变量并裁剪媒体来源数据，渲染按字段独立校验",
    )
    fallback_reason: Optional[str] = Field(default=None, description="请求富文本但实际采用普通正文的原因")
    encoded_chunks: list[dict[str, str | bool]] = Field(default_factory=list, description="正式 Telegram 编码和分段结果")


class TemplateContextOption(BaseModel):
    """
    默认记录与记录选择器共用的最小公开投影。
    """

    id: str = Field(description="业务记录主键；插件通知为 <插件ID>:<通知类型> 示例标识")
    label: str = Field(description="标题与年份组成的显示名称；插件通知为插件名与类型名称")
    media_type: Optional[str] = Field(default=None, description="记录的真实媒体类型；未知时省略或保留原值")


class TemplateContextDescription(BaseModel):
    """
    场景默认模板、固定来源名称与公开变量目录。
    """

    template_type: NotificationTemplateKey = Field(description="通知场景或 pluginMessage:<插件ID> 插件覆盖")
    defaults: NotificationTemplateDefaults = Field(description="代码维护的默认内容模板，与自定义 HTML 模板独立")
    source_label: str = Field(description="当前通知场景固定使用的业务来源名称")
    variables: list[str] = Field(description="初始化时为空的变量路径目录，选择记录或手填变量后由预览响应生成")
    configuration: dict[str, JsonData] = Field(
        default_factory=dict,
        description="编辑初始化配置，包含全部通知模板配置 value（未配置时为空）及由同次读取计算的 revision",
    )
    default_record: Optional[TemplateContextOption] = Field(
        default=None, description="最近可用真实记录的主键、标签及媒体类型；无记录时省略，与列表选项共用结构",
    )


class PluginNotificationTypeInfo(BaseModel):
    """
    插件声明的一类通知，供设置页提示模板分支。
    """

    type: str = Field(description="模板中 notice.type 的取值")
    name: str = Field(description="类型名称")
    description: Optional[str] = Field(default=None, description="类型说明")


class PluginNotificationTypesItem(BaseModel):
    """
    声明了通知类型的源插件。
    """

    plugin_id: str = Field(description="源插件 ID，覆盖键为 pluginMessage:<插件ID>")
    plugin_name: str = Field(description="源插件展示名")
    plugin_icon: Optional[str] = Field(default=None, description="插件图标引用")
    types: list[PluginNotificationTypeInfo] = Field(description="插件声明的通知类型")
    configured: bool = Field(description="是否已保存该插件的模板覆盖")


class PluginNotificationTypes(BaseModel):
    """
    插件通知模板设置所需的插件目录。
    """

    plugins: list[PluginNotificationTypesItem] = Field(description="已加载且声明了通知类型的源插件，按插件 ID 排序")
    orphans: list[str] = Field(description="已保存覆盖、但对应插件未加载或未声明通知类型的插件 ID")


class TemplateContextOptions(BaseModel):
    """
    从一开始的有界分页；四种来源共用媒体类型筛选和字面检索。
    """

    items: list[TemplateContextOption] = Field(description="当前通知场景对应来源中的本页可选记录")
    page: int = Field(description="页码，从一开始")
    count: int = Field(description="每页上限")
    total: int = Field(description="同一筛选范围内的记录总数")


class TemplateTestResponse(BaseModel):
    """
    显式测试已交给正式通知入口，不声称所有渠道已送达。
    """

    accepted: bool = Field(description="是否已受理实际试发")
    preview: TemplatePreviewResponse = Field(description="试发草稿的完整校验结果")


class WechatClawBotKnownTarget(BaseModel):
    """
    微信 ClawBot 已知消息目标。
    """

    userid: str = Field(description="用户 ID")
    username: str = Field(description="微信消息目标的显示名称")
    last_active: Optional[int | float] = Field(default=None, description="消息目标最近活跃时间")


class WechatClawBotData(BaseModel):
    """
    微信 ClawBot 登录状态或操作结果。
    """

    success: bool = Field(description="本次微信渠道操作是否成功")
    message: Optional[str] = Field(default=None, description="面向调用方的结果说明")
    connected: Optional[bool] = Field(default=None, description="是否已建立有效授权或连接")
    account_id: Optional[str] = Field(default=None, description="微信机器人账号标识")
    qrcode: Optional[str] = Field(default=None, description="登录二维码内容")
    qrcode_url: Optional[str] = Field(default=None, description="登录二维码图片地址")
    qrcode_status: Optional[str] = Field(default=None, description="登录二维码当前状态")
    qrcode_updated_at: Optional[int | float] = Field(default=None, description="登录二维码更新时间")
    known_targets: list[WechatClawBotKnownTarget] = Field(default_factory=list, description="已知的消息发送目标")
    default_target: Optional[str] = Field(default=None, description="默认消息发送目标")
    base_url: Optional[str] = Field(default=None, description="服务接口的基础地址")


class ChannelCapability(Enum):
    """
    渠道能力枚举。
    """

    # 支持内联按钮
    INLINE_BUTTONS = "inline_buttons"
    # 支持菜单命令
    MENU_COMMANDS = "menu_commands"
    # 支持消息编辑
    MESSAGE_EDITING = "message_editing"
    # 支持消息删除
    MESSAGE_DELETION = "message_deletion"
    # 支持回调查询
    CALLBACK_QUERIES = "callback_queries"
    # 支持富文本
    RICH_TEXT = "rich_text"
    # 支持 Markdown
    MARKDOWN = "markdown"
    # 支持图片
    IMAGES = "images"
    # 支持将完整原图上传为图片消息，独立于图文封面能力。
    NATIVE_IMAGES = "native_images"
    # 支持链接
    LINKS = "links"
    # 支持原生语音输出
    AUDIO_OUTPUT = "audio_output"
    # 支持文件发送
    FILE_SENDING = "file_sending"
    # 支持可收口的消息处理状态提示，如 reaction 或 typing
    PROCESSING_STATUS = "processing_status"


class NotificationTextFormat(Enum):
    """
    通知投递链路实际支持的正文语法，独立于平台其他交互能力。
    """

    # 基础 Markdown 正文
    MARKDOWN = "markdown"
    # Telegram Rich Message 受限 HTML 正文
    RICH_HTML = "rich_html"
    # 卡片内部使用的 Markdown 正文
    CARD_MARKDOWN = "card_markdown"
    # Slack 风格的 mrkdwn 正文
    MRKDWN = "mrkdwn"


@dataclass
class ChannelCapabilities:
    """
    通知渠道的交互能力与消息长度限制。

    :param channel: 适用的通知渠道
    :param capabilities: 渠道支持的交互能力集合
    :param max_buttons_per_row: 每行允许的最大按钮数，默认 5
    :param max_button_rows: 允许的最大按钮行数，默认 10
    :param max_button_text_length: 单个按钮允许的最大字符数，默认 30
    :param max_message_length: 单条消息最大字符数；为 0 时不限制，用于流式输出分段
    :param fallback_enabled: 不支持所需能力时是否允许降级，默认允许
    :param notification_text_format: 普通通知使用的富文本语法；为空表示不支持专用富文本
    :param notification_text_bytes: 通知正文的 UTF-8 字节预算；为 0 时由渠道自身控制分段
    :param notification_mode_key: 限制富文本能力的配置键；为空表示不按配置模式限制
    :param notification_mode_value: 配置键必须匹配的值；调用方未传配置时只返回声明的潜在能力
    """

    channel: NotificationChannel
    capabilities: Set[ChannelCapability]
    max_buttons_per_row: int = 5
    max_button_rows: int = 10
    max_button_text_length: int = 30
    max_message_length: int = 0
    fallback_enabled: bool = True
    notification_text_format: Optional[NotificationTextFormat] = None
    notification_text_bytes: int = 0
    notification_mode_key: Optional[str] = None
    notification_mode_value: Optional[str] = None


class ChannelCapabilityManager:
    """
    渠道能力管理器。
    """

    _capabilities: Dict[NotificationChannel, ChannelCapabilities] = {
        NotificationChannel.Telegram: ChannelCapabilities(
            channel=NotificationChannel.Telegram,
            notification_text_format=NotificationTextFormat.RICH_HTML,
            capabilities={
                ChannelCapability.INLINE_BUTTONS,
                ChannelCapability.MENU_COMMANDS,
                ChannelCapability.MESSAGE_EDITING,
                ChannelCapability.MESSAGE_DELETION,
                ChannelCapability.CALLBACK_QUERIES,
                ChannelCapability.MARKDOWN,
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.NATIVE_IMAGES,
                ChannelCapability.LINKS,
                ChannelCapability.AUDIO_OUTPUT,
                ChannelCapability.FILE_SENDING,
                ChannelCapability.PROCESSING_STATUS,
            },
            max_buttons_per_row=4,
            max_button_rows=10,
            max_button_text_length=30,
            # Telegram 文本消息限制 4096 字符，预留空间给 MarkdownV2 转义和标题
            max_message_length=3500,
        ),
        NotificationChannel.Wechat: ChannelCapabilities(
            channel=NotificationChannel.Wechat,
            notification_text_format=NotificationTextFormat.MARKDOWN,
            notification_text_bytes=3000,
            notification_mode_key="WECHAT_MODE",
            notification_mode_value="bot",
            capabilities={
                ChannelCapability.IMAGES,
                ChannelCapability.NATIVE_IMAGES,
                ChannelCapability.LINKS,
                ChannelCapability.AUDIO_OUTPUT,
                ChannelCapability.MENU_COMMANDS,
                ChannelCapability.FILE_SENDING,
            },
            fallback_enabled=True,
        ),
        NotificationChannel.Feishu: ChannelCapabilities(
            channel=NotificationChannel.Feishu,
            notification_text_format=NotificationTextFormat.CARD_MARKDOWN,
            capabilities={
                ChannelCapability.INLINE_BUTTONS,
                ChannelCapability.MESSAGE_EDITING,
                ChannelCapability.CALLBACK_QUERIES,
                ChannelCapability.MARKDOWN,
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.NATIVE_IMAGES,
                ChannelCapability.LINKS,
                ChannelCapability.AUDIO_OUTPUT,
                ChannelCapability.FILE_SENDING,
                ChannelCapability.PROCESSING_STATUS,
            },
            max_buttons_per_row=3,
            max_button_rows=8,
            max_button_text_length=20,
            max_message_length=30000,
            fallback_enabled=True,
        ),
        NotificationChannel.WechatClawBot: ChannelCapabilities(
            channel=NotificationChannel.WechatClawBot,
            capabilities={
                ChannelCapability.MARKDOWN,
                ChannelCapability.IMAGES,
                ChannelCapability.NATIVE_IMAGES,
                ChannelCapability.LINKS,
                ChannelCapability.FILE_SENDING,
            },
            max_message_length=2800,
            fallback_enabled=True,
        ),
        NotificationChannel.Slack: ChannelCapabilities(
            channel=NotificationChannel.Slack,
            notification_text_format=NotificationTextFormat.MRKDWN,
            capabilities={
                ChannelCapability.INLINE_BUTTONS,
                ChannelCapability.MESSAGE_EDITING,
                ChannelCapability.MESSAGE_DELETION,
                ChannelCapability.CALLBACK_QUERIES,
                ChannelCapability.MARKDOWN,
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.NATIVE_IMAGES,
                ChannelCapability.LINKS,
                ChannelCapability.MENU_COMMANDS,
                ChannelCapability.FILE_SENDING,
                ChannelCapability.PROCESSING_STATUS,
            },
            max_buttons_per_row=3,
            max_button_rows=8,
            max_button_text_length=25,
            # Slack 消息限制 40000 字符，预留空间给格式化
            max_message_length=39000,
            fallback_enabled=True,
        ),
        NotificationChannel.Discord: ChannelCapabilities(
            channel=NotificationChannel.Discord,
            notification_text_format=NotificationTextFormat.MARKDOWN,
            notification_text_bytes=3000,
            capabilities={
                ChannelCapability.INLINE_BUTTONS,
                ChannelCapability.MESSAGE_EDITING,
                ChannelCapability.MESSAGE_DELETION,
                ChannelCapability.CALLBACK_QUERIES,
                ChannelCapability.MARKDOWN,
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.NATIVE_IMAGES,
                ChannelCapability.LINKS,
                ChannelCapability.FILE_SENDING,
                ChannelCapability.PROCESSING_STATUS,
            },
            max_buttons_per_row=5,
            max_button_rows=5,
            max_button_text_length=80,
            # Discord 消息限制 2000 字符
            max_message_length=1800,
            fallback_enabled=True,
        ),
        NotificationChannel.DingTalk: ChannelCapabilities(
            channel=NotificationChannel.DingTalk,
            notification_text_format=NotificationTextFormat.MARKDOWN,
            notification_text_bytes=12000,
            capabilities={
                ChannelCapability.MARKDOWN,
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.LINKS,
            },
            # 自定义机器人 Markdown 文本上限为 20000 字节，预留标题和图片链接空间。
            max_message_length=18000,
            fallback_enabled=True,
        ),
        NotificationChannel.SynologyChat: ChannelCapabilities(
            channel=NotificationChannel.SynologyChat,
            notification_text_format=NotificationTextFormat.MRKDWN,
            notification_text_bytes=3000,
            capabilities={
                ChannelCapability.MARKDOWN,
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.LINKS,
            },
            fallback_enabled=True,
        ),
        NotificationChannel.VoceChat: ChannelCapabilities(
            channel=NotificationChannel.VoceChat,
            notification_text_format=NotificationTextFormat.MARKDOWN,
            notification_text_bytes=6000,
            capabilities={
                ChannelCapability.MARKDOWN,
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.LINKS,
            },
            fallback_enabled=True,
        ),
        NotificationChannel.WebPush: ChannelCapabilities(
            channel=NotificationChannel.WebPush,
            capabilities={ChannelCapability.LINKS},
            fallback_enabled=True,
        ),
        NotificationChannel.Web: ChannelCapabilities(
            channel=NotificationChannel.Web,
            capabilities={
                ChannelCapability.MARKDOWN,
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.LINKS,
            },
            fallback_enabled=True,
        ),
        NotificationChannel.WebAgent: ChannelCapabilities(
            channel=NotificationChannel.WebAgent,
            capabilities={
                ChannelCapability.INLINE_BUTTONS,
                ChannelCapability.CALLBACK_QUERIES,
                ChannelCapability.MESSAGE_EDITING,
                ChannelCapability.MARKDOWN,
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.LINKS,
                ChannelCapability.AUDIO_OUTPUT,
                ChannelCapability.FILE_SENDING,
            },
            fallback_enabled=False,
        ),
        NotificationChannel.QQ: ChannelCapabilities(
            channel=NotificationChannel.QQ,
            notification_text_format=NotificationTextFormat.MARKDOWN,
            notification_text_bytes=1500,
            capabilities={
                ChannelCapability.RICH_TEXT,
                ChannelCapability.IMAGES,
                ChannelCapability.LINKS,
                ChannelCapability.INLINE_BUTTONS,
                ChannelCapability.CALLBACK_QUERIES,
            },
            max_buttons_per_row=5,
            max_button_rows=5,
            max_button_text_length=30,
            fallback_enabled=True,
        ),
    }

    @classmethod
    def get_capabilities(cls, channel: NotificationChannel) -> Optional[ChannelCapabilities]:
        """
        获取渠道能力。

        :param channel: 要查询的通知渠道
        :return: 渠道能力声明；未登记的渠道返回 None
        """
        return cls._capabilities.get(channel)

    @classmethod
    def get_notification_text_format(
        cls, channel: NotificationChannel, config: Optional[dict[str, object]] = None,
    ) -> Optional[NotificationTextFormat]:
        """
        读取通知正文能力；提供实例配置时校验模式，实际服务端权限由发送渠道确认。

        :param channel: 要查询的通知渠道
        :param config: 渠道实例配置；省略时不校验配置模式
        :return: 支持的正文语法；未知渠道或实例模式不匹配时返回 None
        """
        capability = cls.get_capabilities(channel)
        if not capability:
            return None
        if (config is not None and capability.notification_mode_key
                and config.get(capability.notification_mode_key) != capability.notification_mode_value):
            return None
        return capability.notification_text_format

    @classmethod
    def supports_capability(
        cls, channel: NotificationChannel, capability: ChannelCapability
    ) -> bool:
        """
        检查渠道是否支持某项能力。

        :param channel: 要查询的通知渠道
        :param capability: 待检查的能力
        :return: 已登记且声明支持此能力时返回 True，否则返回 False
        """
        channel_caps = cls.get_capabilities(channel)
        if not channel_caps:
            return False
        return capability in channel_caps.capabilities

    @classmethod
    def supports_buttons(cls, channel: NotificationChannel) -> bool:
        """
        检查渠道是否支持按钮。

        :param channel: 要查询的通知渠道
        :return: 渠道是否声明支持该能力，未知渠道返回 False
        """
        return cls.supports_capability(channel, ChannelCapability.INLINE_BUTTONS)

    @classmethod
    def supports_callbacks(cls, channel: NotificationChannel) -> bool:
        """
        检查渠道是否支持回调。

        :param channel: 要查询的通知渠道
        :return: 渠道是否声明支持该能力，未知渠道返回 False
        """
        return cls.supports_capability(channel, ChannelCapability.CALLBACK_QUERIES)

    @classmethod
    def supports_editing(cls, channel: NotificationChannel) -> bool:
        """
        检查渠道是否支持消息编辑。

        :param channel: 要查询的通知渠道
        :return: 渠道是否声明支持该能力，未知渠道返回 False
        """
        return cls.supports_capability(channel, ChannelCapability.MESSAGE_EDITING)

    @classmethod
    def supports_markdown(cls, channel: NotificationChannel) -> bool:
        """
        检查渠道是否支持 Markdown。

        :param channel: 要查询的通知渠道
        :return: 渠道是否声明支持该能力，未知渠道返回 False
        """
        return cls.supports_capability(channel, ChannelCapability.MARKDOWN)

    @classmethod
    def supports_deletion(cls, channel: NotificationChannel) -> bool:
        """
        检查渠道是否支持消息删除。

        :param channel: 要查询的通知渠道
        :return: 渠道是否声明支持该能力，未知渠道返回 False
        """
        return cls.supports_capability(channel, ChannelCapability.MESSAGE_DELETION)

    @classmethod
    def get_max_buttons_per_row(cls, channel: NotificationChannel) -> int:
        """
        获取每行最大按钮数。

        :param channel: 要查询的通知渠道
        :return: 每行最大按钮数；未知渠道回退为 2
        """
        channel_caps = cls.get_capabilities(channel)
        return channel_caps.max_buttons_per_row if channel_caps else 2

    @classmethod
    def get_max_button_rows(cls, channel: NotificationChannel) -> int:
        """
        获取最大按钮行数。

        :param channel: 要查询的通知渠道
        :return: 最大按钮行数；未知渠道回退为 5
        """
        channel_caps = cls.get_capabilities(channel)
        return channel_caps.max_button_rows if channel_caps else 5

    @classmethod
    def get_max_button_text_length(cls, channel: NotificationChannel) -> int:
        """
        获取按钮文本最大长度。

        :param channel: 要查询的通知渠道
        :return: 按钮文本最大字符数；未知渠道回退为 20
        """
        channel_caps = cls.get_capabilities(channel)
        return channel_caps.max_button_text_length if channel_caps else 20

    @classmethod
    def get_max_message_length(cls, channel: NotificationChannel) -> int:
        """
        获取单条消息最大长度（0 表示不限制）。

        :param channel: 要查询的通知渠道
        :return: 单条消息最大字符数；未知渠道或不限制时返回 0
        """
        channel_caps = cls.get_capabilities(channel)
        return channel_caps.max_message_length if channel_caps else 0

    @classmethod
    def should_use_fallback(cls, channel: NotificationChannel) -> bool:
        """
        是否应该使用降级策略。

        :param channel: 要查询的通知渠道
        :return: 是否允许能力降级；未知渠道默认允许
        """
        channel_caps = cls.get_capabilities(channel)
        return channel_caps.fallback_enabled if channel_caps else True
