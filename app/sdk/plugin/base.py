"""
插件继承的契约基类与插件处理链。
"""

from abc import ABCMeta, abstractmethod
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple, Type, Union

from app.application.messaging.message import MessageHelper
from app.application.messaging.template.plugin import validate_plugin_template_vars
from app.chain.base import ChainBase
from app.db.oper.plugindata import PluginDataOper
from app.db.oper.plugininstance import PluginInstanceOper
from app.db.oper.systemconfig import SystemConfigOper
from app.db.plugin.container import PluginDatabaseHandle
from app.db.plugin.registry import get_database as get_plugin_database
from app.domain.context import MediaInfo, MusicInfo
from app.domain.meta.metabase import MetaBase
from app.domain.plugin import plugin_notification_icon_reference
from app.runtime.events import EventManager
from app.runtime.extensions.plugin.datadir import resolve_plugin_data_directory
from app.schemas.message import (
    Message,
    NotificationContent,
    PluginNoticeRef,
    PluginNotificationType,
    validate_notice_type,
)
from app.schemas.types import ContentType, MessageType, NotificationChannel
from app.sdk.config import settings

type PluginAgentChannelScope = Literal[
    "search", "subscribe", "download", "schedule", "agent_chat", "library",
]

# 插件工具声明可使用的宿主渠道能力目录。实际成员权限仍由宿主实时复核。
PLUGIN_AGENT_CHANNEL_SCOPES: tuple[PluginAgentChannelScope, ...] = (
    "search", "subscribe", "download", "schedule", "agent_chat", "library",
)

__all__ = [
    "PluginChain",
    "_PluginBase",
    "PluginAgentChannelScope",
    "PLUGIN_AGENT_CHANNEL_SCOPES",
]


class PluginChain(ChainBase):
    """
    插件处理链
    """
    pass


class _PluginBase(metaclass=ABCMeta):
    """
    插件模块基类，通过继续该类实现插件功能
    除内置属性外，还有以下方法可以扩展或调用：
    - stop_service() 停止插件服务
    - get_config() 获取配置信息
    - update_config() 更新配置信息
    - init_plugin() 生效配置信息
    - get_data_path() 获取插件数据保存目录
    """
    # 插件名称
    plugin_name: Optional[str] = ""
    # 插件描述
    plugin_desc: Optional[str] = ""
    # 插件顺序
    plugin_order: Optional[int] = 9999
    # 是否为插件分身
    is_clone: bool = False
    # 分身的源插件 ID，由宿主加载分身时设置；源插件本身为空
    plugin_source_id: Optional[str] = None

    def __init__(self) -> None:
        """
        创建插件链入口并初始化插件数据访问对象。
        """
        # 插件数据
        self.plugindata = PluginDataOper()
        # 处理链
        self.chain = PluginChain()
        # 系统配置
        self.systemconfig = SystemConfigOper()
        # 插件实例配置，仅供 get_config()/update_config() 使用，不属于插件公开面
        self._plugininstance = PluginInstanceOper()
        # 系统消息
        self.systemmessage = MessageHelper()
        # 事件管理器
        self.eventmanager = EventManager()

    @abstractmethod
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """
        生效配置信息
        :param config: 配置信息字典
        """
        pass

    def get_name(self) -> Optional[str]:
        """
        获取插件名称
        :return: 插件名称
        """
        return self.plugin_name

    @abstractmethod
    def get_state(self) -> bool:
        """
        获取插件运行状态
        """
        pass

    @staticmethod
    def get_command() -> Optional[List[Dict[str, Any]]]:
        """
        注册插件远程命令
        [{
            "cmd": "/xx",
            "event": EventType.xx,
            "desc": "名称",
            "category": "分类，需要注册到Wechat时必须有分类",
            "data": {}
        }]
        """
        pass

    @staticmethod
    def get_render_mode() -> Tuple[str, Optional[str]]:
        """
        获取插件渲染模式
        :return: 1、渲染模式，支持：vue/vuetify，默认vuetify；2、vue模式下编译后文件的相对路径，默认为`dist/asserts`，vuetify模式下为None
        """
        return "vuetify", None

    @abstractmethod
    def get_api(self) -> List[Dict[str, Any]]:
        """
        声明由宿主统一注册的插件 API。

        auth 可省略，宿主默认使用 apikey；bear 使用登录令牌。allow_anonymous=True
        可显式声明匿名接口。这两个扩展字段仅由宿主消费，不是 FastAPI 路由参数。
        插件安装、重载后宿主会刷新路由，插件无需自行创建 APIRouter 重复注册。

        [{
            "path": "/xx",
            "endpoint": self.xxx,
            "methods": ["GET", "POST"],
            "auth": "apikey",
            "summary": "API名称",
            "description": "API说明"
        }]

        :return: 插件接口声明列表；没有接口时返回空列表
        """
        pass

    @abstractmethod
    def get_form(self) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]:
        """
        拼装插件配置页面，插件配置页面使用Vuetify组件拼装，参考：https://vuetifyjs.com/
        :return: 1、页面配置（vuetify模式）或 None（vue模式）；2、默认数据结构
        """
        pass

    @abstractmethod
    def get_page(self) -> Optional[List[Dict[str, Any]]]:
        """
        拼装插件详情页面，需要返回页面配置，同时附带数据
        插件详情页面使用Vuetify组件拼装，参考：https://vuetifyjs.com/
        :return: 页面配置（vuetify模式）或 None（vue模式）
        """
        pass

    def get_service(self) -> Optional[List[Dict[str, Any]]]:
        """
        注册插件公共服务
        [{
            "id": "服务ID",
            "name": "服务名称",
            "trigger": "触发器：cron/interval/date/CronTrigger.from_crontab()",
            "func": self.xxx,
            "kwargs": {} # 定时器参数
        }]
        """
        pass

    def get_dashboard(
        self, key: str, **kwargs: Any
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], Optional[List[Dict[str, Any]]]]]:
        """
        获取插件仪表盘页面，需要返回：1、仪表板col配置字典；2、全局配置（布局、自动刷新等）；3、仪表板页面元素配置含数据json（vuetify）或 None（vue模式）
        1、col配置参考：
        {
            "cols": 12, "md": 6
        }
        2、全局配置参考：
        {
            "refresh": 10, // 自动刷新时间，单位秒
            "border": True, // 是否显示边框，默认True，为False时取消组件边框和边距，由插件自行控制
            "title": "组件标题", // 组件标题，如有将显示该标题，否则显示插件名称
            "subtitle": "组件子标题", // 组件子标题，缺省时不展示子标题
        }
        3、vuetify模式页面配置使用Vuetify组件拼装，参考：https://vuetifyjs.com/；vue模式为None

        kwargs参数可获取的值：1、user_agent：浏览器UA

        :param key: 仪表盘key，根据指定的key返回相应的仪表盘数据，缺省时返回一个固定的仪表盘数据（兼容旧版）
        """
        pass

    def get_dashboard_meta(self) -> Optional[List[Dict[str, str]]]:
        """
        获取插件仪表盘元信息
        返回示例：
            [{
                "key": "dashboard1", // 仪表盘的key，在当前插件范围唯一
                "name": "仪表盘1" // 仪表盘的名称
            }, {
                "key": "dashboard2",
                "name": "仪表盘2"
            }]
        """
        pass

    def get_widgets(self) -> Optional[List[Dict[str, Any]]]:
        """
        声明插件提供的移动端桌面小组件元信息。

        每项至少包含插件内唯一的 ``key`` 与展示名称 ``name``，可选提供 ``description``、
        ``kind``（``metrics``、``list``、``poster``、``nowPlaying`` 或 ``custom``）和建议刷新秒数 ``refresh``。

        :return: 小组件声明字典列表；未提供专属声明时返回 None
        """
        pass

    def get_widget_data(self, key: str = "") -> Optional[Dict[str, Any]]:
        """
        返回指定桌面小组件的只读展示数据或声明式布局节点树。

        返回字典可包含 ``title``、``subtitle``、``kind``、``metrics``、``items``、
        ``layout`` 或按尺寸区分的 ``layouts``；宿主会对体积、层级深度和链接执行有界清洗。

        :param key: 插件内声明的小组件标识，缺省为空字符串以兼容单卡片实现
        :return: 小组件快照字典；当前无可展示数据时返回 None
        """
        pass

    def get_auth_providers(self) -> Optional[List[Dict[str, Any]]]:
        """
        声明插件提供的登录认证入口。

        返回示例：
        [{
            "id": "oidc",
            "name": "OIDC 登录",
            "icon": "mdi-openid",
            "component": "AuthPage",
            "enabled": True
        }]
        """
        pass

    def get_agent_pets(self) -> Optional[List[Dict[str, Any]]]:
        """
        声明插件提供的 Agent 助手形象，仅对已启用的 Vue 联邦插件生效。

        每项字段：
        - key：插件内唯一，匹配 ``[a-z0-9_-]{1,32}``（必填）
        - name：展示名（必填）
        - description：一句话说明
        - mode：``stage``（插件拥有角色和整个视口图层）或 ``renderer``
          （宿主负责入口行为，插件只负责绘制），默认 ``renderer``
        - component：联邦暴露名，默认 ``AgentPet``（即 ``./AgentPet``）
        - api_version：形象契约版本，默认 1；前端忽略不认识的版本
        - preview：预览图，相对插件联邦产物目录的路径，或 ``http(s)://``、``data:`` URL
        - avatar：方形头像，用于 Agent 面板头部与消息头像，路径规则同 preview
        - bubbles：仅 stage 模式，``host``（插件上报锚点、宿主画气泡，默认）或 ``self``
        - random_actions：仅 renderer 模式，宿主随机动作的候选名单

        任一字段非法的项会被宿主丢弃并记录警告，同一插件内重复的 key 只保留第一项。

        返回示例：
        [{
            "key": "chibi",
            "name": "Q 版看板娘",
            "mode": "stage",
            "preview": "preview.png",
            "avatar": "avatar.png"
        }]
        """
        pass

    def get_module(self) -> Optional[Dict[str, Any]]:
        """
        获取插件模块声明，用于胁持系统模块实现（方法名：方法实现）
        {
            "id1": self.xxx1,
            "id2": self.xxx2,
        }
        """
        pass

    def get_media_source(self) -> Optional[List[Dict[str, Any]]]:
        """
        注册插件提供的媒体数据源。

        返回的每项至少包含 ``name``、``media_source`` 和 ``media_types``；实际的
        搜索、识别、图片和 NFO 刮削实现通过 ``get_module`` 暴露对应方法。
        """
        pass

    def get_actions(self) -> Optional[List[Dict[str, Any]]]:
        """
        获取插件工作流动作
        [{
            "id": "动作ID",
            "name": "动作名称",
            "func": self.xxx,
            "kwargs": {} # 需要附加传递的参数
        }]

        对实现函数的要求：
        1、函数的第一个参数固定为 ActionContent 实例，如需要传递额外参数，在kwargs中定义
        2、函数的返回：执行状态 True / False，更新后的 ActionContent 实例
        """
        pass

    def get_agent_tools(self) -> Optional[List[Type[Any]]]:
        """
        获取插件智能体工具
        返回工具类列表，每个工具类必须继承自 MoviePilotTool
        [ToolClass1, ToolClass2, ...]

        对工具类的要求：
        1、工具类必须继承自 app.agent.tools.base.MoviePilotTool
        2、工具类需要实现 run 方法（异步方法）
        3、工具类需要定义 name 和 description 属性
        4、工具类可以定义 args_schema 来指定输入参数模型
        5、工具类可以定义 required_channel_scopes，使用
           PluginAgentChannelScope 标注需要的宿主渠道能力；未声明时继续按管理员专用处理
        """
        pass

    def get_database_models(self) -> Optional[List[Type[Any]]]:
        """
        声明插件自有数据库中的模型
        [ModelClass1, ModelClass2, ...]

        对模型类的要求：
        1、模型类必须继承 app.sdk.database.plugin_declarative_base() 产出的基类
        2、同一插件的模型应继承同一个基类，它们的表在插件启动时一并建立
        3、同时声明了迁移目录时本声明被忽略，改由 alembic 建表
        """
        pass

    def get_database_migrations(self) -> Optional[Union[str, Path]]:
        """
        声明插件自有数据库的 Alembic 迁移脚本目录
        目录须符合 Alembic script_location 布局，且必须是绝对路径，否则插件启动时报错
        （相对路径按宿主进程的当前工作目录解析，插件无法预期它指向哪里，
        建议用 Path(__file__).parent / "migrations" 之类的写法取得）

        声明后插件启动时执行 alembic upgrade head，不再按 get_database_models() 建表。
        PostgreSQL 下迁移脚本的 env.py 必须从 context.config.attributes["connection"]
        取用宿主传入的连接，否则迁移会落在 public schema 而不是本插件的 schema。
        """
        pass

    @abstractmethod
    def stop_service(self) -> None:
        """
        停止插件
        """
        pass

    def update_config(self, config: Dict[str, Any], plugin_id: Optional[str] = None) -> Optional[bool]:
        """
        更新配置信息
        :param config: 配置信息字典
        :param plugin_id: 插件ID
        """
        if not plugin_id:
            plugin_id = self.__class__.__name__
        return self._plugininstance.save_config_data(
            instance_id=plugin_id,
            source_plugin_id=plugin_id,
            config_data=config,
        )

    def get_config(self, plugin_id: Optional[str] = None) -> Any:
        """
        获取配置信息
        :param plugin_id: 插件ID
        """
        if not plugin_id:
            plugin_id = self.__class__.__name__
        return self._plugininstance.get_config_data(plugin_id)

    def get_data_path(self, plugin_id: Optional[str] = None) -> Path:
        """
        按宿主的插件标识规则获取数据目录，目录不存在时自动创建。

        :param plugin_id: 插件标识，省略或传入空字符串时使用当前插件类名
        :return: 插件的数据保存目录
        :raises ValueError: 插件标识不是合法的单层目录名
        """
        if not plugin_id:
            plugin_id = self.__class__.__name__
        data_path: Path = resolve_plugin_data_directory(plugin_id)
        data_path.mkdir(parents=True, exist_ok=True)
        return data_path

    def get_database(self, plugin_id: Optional[str] = None) -> PluginDatabaseHandle:
        """
        获取插件自有数据库句柄，用于取会话读写插件自有表
        句柄不存在时按需建立，不要求先声明模型
        PostgreSQL 下句柄的会话与连接在每个事务开始时把 search_path 限定到本插件 schema，
        未限定的原生 SQL 因此同样解析到插件自己的表，找不到的表名直接报错而非落到宿主表
        :param plugin_id: 插件ID
        """
        if not plugin_id:
            plugin_id = self.__class__.__name__
        return get_plugin_database(plugin_id)

    def save_data(self, key: str, value: Any, plugin_id: Optional[str] = None) -> None:
        """
        保存插件数据
        :param key: 数据key
        :param value: 数据值
        :param plugin_id: 插件ID
        """
        if not plugin_id:
            plugin_id = self.__class__.__name__
        self.plugindata.save(plugin_id, key, value)

    async def async_save_data(
        self, key: str, value: Any, plugin_id: Optional[str] = None
    ) -> None:
        """
        异步保存插件数据

        :param key: 数据键
        :param value: 数据值
        :param plugin_id: 插件ID
        """
        if not plugin_id:
            plugin_id = self.__class__.__name__
        await self.plugindata.async_save(plugin_id, key, value)

    def get_data(self, key: Optional[str] = None, plugin_id: Optional[str] = None) -> Any:
        """
        获取插件数据
        :param key: 数据key
        :param plugin_id: 数据所属插件标识；为空时使用当前插件类名
        """
        if not plugin_id:
            plugin_id = self.__class__.__name__
        return self.plugindata.get_data(plugin_id, key)

    async def async_get_data(
        self, key: Optional[str] = None, plugin_id: Optional[str] = None
    ) -> Any:
        """
        异步获取插件数据

        :param key: 数据键
        :param plugin_id: 插件ID
        :return: 指定键的数据值或插件的全部数据
        """
        if not plugin_id:
            plugin_id = self.__class__.__name__
        return await self.plugindata.async_get_data(plugin_id, key)

    def del_data(self, key: str, plugin_id: Optional[str] = None) -> Any:
        """
        删除插件数据
        :param key: 数据key
        :param plugin_id: 数据所属插件标识；为空时使用当前插件类名
        """
        if not plugin_id:
            plugin_id = self.__class__.__name__
        return self.plugindata.del_data(plugin_id, key)

    def post_message(self, channel: Optional[NotificationChannel] = None,
                     mtype: Optional[MessageType] = None,
                     title: Optional[str] = None,
                     text: Optional[str] = None, image: Optional[Union[str, Path]] = None, link: Optional[str] = None,
                     userid: Optional[str] = None, username: Optional[str] = None,
                     *, native_image: bool = False, file_path: Optional[Union[str, Path]] = None, file_name: Optional[str] = None,
                     rich_content: Optional[NotificationContent] = None,
                     notice_type: Optional[str] = None,
                     mediainfo: Optional[Union[MediaInfo, MusicInfo]] = None,
                     meta: Optional[MetaBase] = None,
                     template_vars: Optional[Mapping[str, Any]] = None,
                     **kwargs: Any) -> None:
        """
        发送消息，沿用宿主通知开关和收件人路由。

        传入 ``notice_type`` 的通知按用户配置的插件通知模板生成文字，未配置模板时原样发送。

        :param native_image: 将 image 作为完整 JPG/PNG 原图发送；支持 HTTP(S)、Base64 或本地路径，无需判断渠道
        :param file_path: 本地附件路径；宿主负责渠道上传，发送后保留源文件
        :param file_name: 可选的附件展示名；为空时使用源文件名
        :param rich_content: 通用结构化通知；宿主按渠道能力排版，text 作为纯文本回退，省略 text 时由结构化内容生成
        :param notice_type: 插件在 ``get_notification_types`` 中声明的通知类型，模板用 ``notice.type`` 区分
        :param mediainfo: 可选媒体信息，补充独立海报并为模板提供媒体变量
        :param meta: 可选元数据，为模板提供季集等变量
        :param template_vars: 模板顶层变量，名称不能以下划线开头或使用保留名，取值只能是 JSON 数据；需要同时传入 notice_type
        :param kwargs: 其余消息字段，可传 icon 覆盖来源图标引用，缺省使用插件自身图标
        :raises ValueError: 通知类型或模板变量不合法，或传入模板变量时未指定通知类型
        """
        if template_vars is not None and notice_type is None:
            raise ValueError("传入 template_vars 时需要同时指定 notice_type")
        # 结构化内容缺少纯文本回退时由宿主生成，保证不支持富文本的渠道和消息历史有正文。
        if text is None and rich_content is not None:
            text = rich_content.plain_text() or None
        plugin_notice = None
        if notice_type is not None:
            instance_id = self.__class__.__name__
            plugin_notice = PluginNoticeRef(
                plugin_id=self.plugin_source_id or instance_id, instance_id=instance_id,
                plugin_name=self.plugin_name or "", type=validate_notice_type(notice_type),
            )
        variables = validate_plugin_template_vars(template_vars) if template_vars else None
        if not link:
            link = settings.MP_DOMAIN(f"#/plugins?tab=installed&id={self.__class__.__name__}")
        if not kwargs.get("icon"):
            kwargs["icon"] = plugin_notification_icon_reference(getattr(self, "plugin_icon", None))
        if plugin_notice is not None:
            kwargs.update(ctype=ContentType.PluginMessage, plugin_notice=plugin_notice)
        # 模板上下文只在提供时传给处理链，未使用模板的插件调用保持原有参数。
        context: dict[str, Any] = {
            name: value
            for name, value in (("meta", meta), ("mediainfo", mediainfo), ("_plugin_template_vars", variables))
            if value is not None
        }
        self.chain.post_message(
            Message(
                channel=channel, mtype=mtype, title=title, text=text,
                image=str(image) if image is not None else None, native_image=native_image,
                file_path=str(file_path) if file_path is not None else None, file_name=file_name,
                link=link, userid=userid, username=username, rich_content=rich_content, **kwargs
            ),
            **context,
        )

    def get_notification_types(self) -> Optional[List[PluginNotificationType]]:
        """
        声明插件会发送的通知类型，供通知模板设置页列出类型说明和预览样本。

        只返回固定声明，不读取外部服务或插件数据；插件未启用时也会被调用。

        :return: 插件通知类型列表，默认不声明
        """
        pass

    def close(self) -> None:
        """
        保留插件资源释放钩子，具体插件可覆盖实现。
        """
        pass
