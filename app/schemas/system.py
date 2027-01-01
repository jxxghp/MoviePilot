"""
系统配置、模块目录、网络测试和更新状态的数据结构。
"""

from dataclasses import dataclass
from datetime import datetime as _DateTime
from typing import Annotated as _Annotated
from typing import Any, Literal, Optional
from typing import TypeVar as _TypeVar
from uuid import uuid4 as _uuid4

from pydantic import AfterValidator as _AfterValidator
from pydantic import BaseModel, Field, field_validator
from pydantic import ConfigDict as _ConfigDict
from pydantic import with_config as _with_config
from typing_extensions import TypedDict as _TypedDict

from app.schemas.channel import InteractionPolicy as _InteractionPolicy
from app.schemas.channel import NotificationRule as _NotificationRule
from app.schemas.context import MediaInfo, MetaInfo, TorrentInfo
from app.schemas.rule import FilterRuleGroup


@dataclass
class ServiceInfo:
    """
    封装已配置服务的实例、所属模块与原始配置。

    :param name: 服务配置中的名称
    :param instance: 服务实例，尚未创建时为空
    :param module: 提供该服务的模块实例
    :param type: 服务类型标识
    :param config: 该服务对应的配置对象
    """

    name: Optional[str] = None
    instance: Optional[Any] = None
    module: Optional[Any] = None
    type: Optional[str] = None
    config: Optional[Any] = None


class MediaServerConf(BaseModel):
    """
    媒体服务器配置。
    """

    name: Optional[str] = Field(default=None, description="名称")
    type: Optional[str] = Field(default=None, description="类型 emby/zspace/jellyfin/plex/trimemedia/ugreen/navidrome")
    config: Optional[dict[str, Any]] = Field(default_factory=dict, description="配置")
    enabled: Optional[bool] = Field(default=False, description="是否启用")
    sync_libraries: Optional[list[str]] = Field(default_factory=list, description="同步媒体体库列表")
    sync_interval: Optional[int] = Field(default=None, description="自动同步间隔（小时），未设置时使用旧全局配置")

    @field_validator("sync_interval", mode="before")
    @classmethod
    def validate_sync_interval(cls, value: Any) -> Optional[int]:
        """
        兼容前端清空输入框后残留的空字符串等非法值，避免历史配置导致模块初始化失败。

        :param value: 原始配置值
        :return: 合法的间隔小时数，无法解析时返回 None
        """
        if value is None:
            return None
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


class DownloaderConf(BaseModel):
    """
    下载器配置。
    """

    name: Optional[str] = Field(default=None, description="名称")
    type: Optional[str] = Field(default=None, description="类型 qbittorrent/transmission/rtorrent")
    default: Optional[bool] = Field(default=False, description="是否默认")
    config: Optional[dict[str, Any]] = Field(default_factory=dict, description="配置")
    enabled: Optional[bool] = Field(default=False, description="是否启用")
    path_mapping: Optional[list[tuple[str, str]]] = Field(default_factory=list, description="路径映射")


class NotificationConf(BaseModel):
    """
    通知配置。
    """

    id: str = Field(default_factory=lambda: str(_uuid4()), description="稳定渠道身份；名称变化时保持不变，用于运行态凭据和跨页面引用")
    name: Optional[str] = Field(default=None, description="名称")
    type: Optional[str] = Field(
        default=None,
        description="既有模块目录声明的 provider 标识，不代表传输类型或入口信任",
    )
    config: Optional[dict[str, Any]] = Field(default_factory=dict, description="配置")
    switchs: Optional[list[str]] = Field(
        default_factory=list,
        description="场景开关名称列表；NotificationSwitchConf 属于全局通知范围配置，不是渠道字段",
    )
    enabled: Optional[bool] = Field(default=False, description="是否启用")
    notification_enabled: Optional[bool] = Field(default=None, description="运行时事件通知开关，旧配置使用总开关")
    interaction_enabled: Optional[bool] = Field(default=None, description="运行时机器人交互开关，旧配置使用总开关")
    notification_rules: tuple[_NotificationRule, ...] | None = Field(default=None, exclude_if=lambda value: value is None, description="宿主按连接检查的事件规则")
    interaction_policy: Optional[_InteractionPolicy] = Field(default=None, description="宿主用于核对凭据范围的交互策略")
    identity_namespace: Optional[str] = Field(default=None, description="宿主已确认的渠道连接身份空间")


class NotificationSwitchConf(BaseModel):
    """
    通知场景开关配置。
    """

    type: Optional[str] = Field(default=None, description="场景名称")
    action: Optional[str] = Field(default="all", description="通知范围 all/user/admin 或 user,admin")
    missing_user: Literal["admin", "skip"] = Field(
        default="admin", description="无法确定操作用户时回退管理员或跳过个人通知；不取消显式管理员通知",
    )


class PluginMarketSyncRequest(BaseModel):
    """
    插件市场仓库同步请求。
    """

    wiki_url: Optional[str] = Field(
        default="https://raw.githubusercontent.com/jxxghp/MoviePilot-Wiki/main/plugin.md",
        description="Wiki 插件文档 Markdown 原始文件地址",
    )


class StorageConf(BaseModel):
    """
    保存独立存储实例的稳定身份、提供方类型和连接配置。

    旧配置可缺少 id，由存储应用服务补充确定性身份；保留插件扩展字段，避免保存时丢失。
    """

    model_config = _ConfigDict(extra="allow")

    id: Optional[str] = Field(default=None, description="不可变存储实例 ID；旧配置允许缺省，本地固定为 local")
    type: Optional[str] = Field(default=None, description="存储提供方类型，如 local/alipan/u115/rclone/alist/alistgo/smb 或插件类型")
    name: Optional[str] = Field(default=None, description="名称")
    config: Optional[dict[str, Any]] = Field(default_factory=dict, description="配置")


class SystemEnvironmentUpdateData(BaseModel):
    """
    环境配置更新的成功项和失败项。
    """

    success_updates: dict[str, tuple[Optional[bool], str]] = Field(default_factory=dict, description="更新成功的环境项")
    failed_updates: dict[str, tuple[Optional[bool], str]] = Field(default_factory=dict, description="更新失败的环境项")


_Option = _TypeVar("_Option", bound=str)


def _unique_artwork_options(options: list[_Option]) -> list[_Option]:
    """
    按选择顺序去重，文件名跟随来源时只保留一个选项。

    :param options: 已通过当前图片类型白名单校验的名称或位置
    :return: 按首次出现顺序排列的选项
    :raises ValueError: 跟随来源与指定文件名同时出现
    """
    unique = list(dict.fromkeys(options))
    if "source" in unique and len(unique) > 1:
        raise ValueError("跟随来源不能与其他文件名同时使用")
    return unique


_OptionList = _Annotated[list[_Option], Field(min_length=1), _AfterValidator(_unique_artwork_options)]
_PosterNames = _OptionList[Literal["poster", "folder", "cover"]]
_LocationList = _OptionList[Literal["season", "root"]]


@_with_config(extra="forbid")
class _ArtworkNames(_TypedDict, total=False):
    """
    各层级允许的图片文件名主体，省略的类型沿用来源命名。

    :ivar movie_poster: 电影海报，支持视频同名和视频名加后缀
    :ivar movie_backdrop: 电影普通背景图，不含独立的 4K 背景
    :ivar movie_logo: 电影标志
    :ivar movie_banner: 电影横幅
    :ivar movie_thumb: 电影缩略图
    :ivar movie_clearart: 电影透明艺术图
    :ivar movie_disc: 电影光盘图
    :ivar tv_poster: 整剧海报
    :ivar tv_backdrop: 整剧普通背景图，不含独立的 4K 背景
    :ivar tv_logo: 整剧标志
    :ivar tv_thumb: 整剧缩略图
    :ivar season_poster: 季目录海报
    :ivar season_banner: 季横幅
    :ivar season_thumb: 季缩略图
    :ivar season_backdrop: 季背景图
    :ivar episode_thumb: 单集缩略图，支持视频同名和视频名加缩略图后缀
    """

    movie_poster: _OptionList[Literal["poster", "folder", "cover", "movie", "video", "video-poster"]]
    movie_backdrop: _OptionList[
        Literal["source", "backdrop", "fanart", "video-backdrop", "video-fanart"]
    ]
    movie_logo: _OptionList[
        Literal["source", "logo", "clearlogo", "video-logo", "video-clearlogo"]
    ]
    movie_banner: _OptionList[Literal["banner", "video-banner"]]
    movie_thumb: _OptionList[
        Literal["source", "thumb", "landscape", "video-thumb", "video-landscape"]
    ]
    movie_clearart: _OptionList[Literal["clearart", "video-clearart"]]
    movie_disc: _OptionList[Literal["source", "disc", "cdart", "video-disc", "video-cdart"]]
    tv_poster: _PosterNames
    tv_backdrop: _OptionList[Literal["source", "backdrop", "fanart"]]
    tv_logo: _OptionList[Literal["source", "logo", "clearlogo"]]
    tv_thumb: _OptionList[Literal["source", "thumb", "landscape"]]
    season_poster: _PosterNames
    season_banner: _OptionList[Literal["banner"]]
    season_thumb: _OptionList[Literal["thumb", "landscape"]]
    season_backdrop: _OptionList[Literal["backdrop", "fanart"]]
    episode_thumb: _OptionList[Literal["video", "video-thumb"]]


@_with_config(extra="forbid")
class _SeasonLocations(_TypedDict, total=False):
    """
    各类季图片的保存位置，省略的类型按全局开关决定是否另存到剧集根目录。

    :ivar season_poster: 季海报，根目录固定使用 poster
    :ivar season_banner: 季横幅
    :ivar season_thumb: 季缩略图，包含 landscape
    :ivar season_backdrop: 季背景图，包含 fanart
    """

    season_poster: _LocationList
    season_banner: _LocationList
    season_thumb: _LocationList
    season_backdrop: _LocationList


class _ArtworkPreferences(BaseModel):
    """
    仅在电影和整剧的现有图片候选中筛选，无匹配时保留来源默认图片。
    """

    model_config = _ConfigDict(extra="forbid")

    poster_resolution: Literal["default", "high"] = Field(default="default", description="海报按默认规则或优先最大像素面积")
    backdrop_resolution: Literal["default", "1080p", "4k"] = Field(default="default", description="普通背景图的首选分辨率")
    textless_backdrop: bool = Field(default=False, strict=True, description="优先选择语言标记为无文字的普通背景图")


class ScrapingArtwork(BaseModel):
    """
    影视图片刮削偏好。首选模块缺图时依次使用其余可用模块，写入策略独立配置。
    """

    model_config = _ConfigDict(extra="forbid")

    sources: dict[
        Literal["movie_poster", "movie_backdrop", "movie_logo", "tv_poster", "tv_backdrop", "tv_logo", "season_poster"],
        Literal["themoviedb", "fanart"],
    ] = Field(default_factory=dict, description="按层级和图片类型指定首选模块，省略时跟随模块优先级")
    names: _ArtworkNames = Field(
        default_factory=_ArtworkNames,
        description="非空数组指定全部文件名，source 只能单选。省略的类型沿用兼容别名设置。扩展名由图片内容决定",
    )
    season_locations: _SeasonLocations = Field(
        default_factory=_SeasonLocations,
        description="按季图片类型选择季目录 season、剧集根目录 root 或两者，根目录自动加季前缀，海报固定为 poster",
    )
    preferences: _ArtworkPreferences = Field(default_factory=_ArtworkPreferences, description="电影和整剧的图片筛选偏好")


class SystemSettingsUpdateRequest(BaseModel):
    """
    统一系统设置更新请求。
    """

    setting_key: str = Field(
        description=(
            "精确的设置键，可使用 Settings 字段名、SystemConfigKey 值或枚举名，以及能唯一解析的别名；未知时先调用 config.system.get 按组或关键词查询"
        )
    )
    value: Any = Field(
        default=None,
        description=(
            "新值或列表项；replace 提交完整值，merge_dict 提交待合并的对象片段，列表增删操作提交单个对象或标量"
        ),
    )
    operation: Literal[
        "replace",
        "merge_dict",
        "upsert_list_item",
        "remove_list_item",
    ] = Field(
        default="replace",
        description=(
            "replace 整体替换；merge_dict 浅层合并对象；upsert_list_item 插入或替换匹配项；remove_list_item 删除匹配项"
        ),
    )
    remove_keys: list[str] = Field(
        default_factory=list,
        description="完成 merge_dict 合并后需要删除的对象键",
    )
    match_field: Optional[str] = Field(
        default=None,
        description=(
            "列表项匹配字段；下载器、媒体服务器、通知、目录和存储默认用 name，通知场景开关默认用 type，其他对象列表需显式指定"
        ),
    )
    match_value: Any = Field(
        default=None,
        description="与匹配字段比较的值；省略时使用 value 中对应字段，标量列表直接使用 value",
    )
    expected_revision: Optional[str] = Field(
        description=(
            "此设置最近读取的版本；提供时若期间有其他写入则拒绝更新，新 Agent 客户端应始终提供"
        ),
        default=None,
        min_length=1,
        max_length=128,
    )


class CustomIdentifiersUpdateRequest(BaseModel):
    """
    完整替换自定义识别词的请求。
    """

    identifiers: list[str] = Field(
        default_factory=list,
        description="按顺序排列的完整自定义识别词规则列表",
    )
    expected_identifiers: Optional[list[str]] = Field(
        default=None,
        description=(
            "最近读取的完整有序列表；提供时若现有列表已变化则拒绝替换"
        ),
    )


SystemUpdateType = Literal["application", "resources"]
SystemUpdateTarget = Literal["application", "resources", "all"]


class SystemUpdateItemStatus(BaseModel):
    """
    单类升级的可恢复状态快照。
    """

    type: SystemUpdateType = Field(description="类型标识")
    state: Literal[
        "idle",
        "available",
        "downloading",
        "ready",
        "installing",
        "failed",
    ] = Field(default="idle", description="当前业务状态")
    current_version: Optional[str] = Field(default=None, description="当前已安装版本")
    version: Optional[str] = Field(default=None, description="待安装的目标版本")
    frontend_version: Optional[str] = Field(default=None, description="发布包中的前端版本")
    current_auth_version: Optional[str] = Field(default=None, description="当前已安装的认证资源版本")
    auth_version: Optional[str] = Field(default=None, description="发布包中的站点认证资源版本")
    current_indexer_version: Optional[str] = Field(default=None, description="当前已安装的索引资源版本")
    indexer_version: Optional[str] = Field(default=None, description="发布包中的站点索引资源版本")
    release_name: Optional[str] = Field(default=None, description="版本发布名称")
    release_notes: Optional[str] = Field(default=None, description="版本更新说明")
    published_at: Optional[str] = Field(default=None, description="版本发布时间")
    checked_at: Optional[str] = Field(default=None, description="最近检查此类更新的时间")
    downloaded_bytes: int = Field(default=0, description="已下载的更新包字节数")
    total_bytes: int = Field(default=0, description="更新包总字节数")
    progress: int = Field(default=0, description="当前完成百分比")
    error: Optional[str] = Field(default=None, description="错误摘要")
    can_update: bool = Field(default=False, description="是否允许下载或重试更新；失败阶段以 state 和 error 为准")
    can_install: bool = Field(default=False, description="当前版本是否可以安装")


class SystemUpdateRequest(BaseModel):
    """
    单类或合并升级动作的请求体，all 在一次重启中安装全部已准备更新。
    """

    target: SystemUpdateTarget = Field(
        default="application",
        description="升级目标：application 为后端及配套前端，resources 为站点资源，all 为合并升级",
    )


class SystemUpdateStatus(BaseModel):
    """
    主程序与站点资源后台更新的聚合状态快照。
    """

    supports_batch_update: bool = Field(default=False, description="是否支持全部下载和一次重启合并安装")
    auto_update: bool = Field(default=False, description="是否启用主程序自动检查及升级提醒")
    auto_update_resource: bool = Field(default=True, description="是否启用站点资源自动检查及升级提醒")

    state: Literal[
        "idle",
        "available",
        "downloading",
        "ready",
        "installing",
        "failed",
    ] = Field(default="idle", description="当前业务状态")
    current_version: str = Field(description="当前已安装版本")
    version: Optional[str] = Field(default=None, description="待安装的目标版本")
    frontend_version: Optional[str] = Field(default=None, description="发布包中的前端版本")
    release_name: Optional[str] = Field(default=None, description="版本发布名称")
    release_notes: Optional[str] = Field(default=None, description="版本更新说明")
    published_at: Optional[str] = Field(default=None, description="版本发布时间")
    checked_at: Optional[str] = Field(default=None, description="最近检查更新的时间")
    downloaded_bytes: int = Field(default=0, description="已下载的更新包字节数")
    total_bytes: int = Field(default=0, description="更新包总字节数")
    progress: int = Field(default=0, description="当前完成百分比")
    error: Optional[str] = Field(default=None, description="错误摘要")
    can_update: bool = Field(default=False, description="是否允许下载或重试更新；失败阶段以 state 和 error 为准")
    can_install: bool = Field(default=False, description="当前版本是否可以安装")
    updates: list[SystemUpdateItemStatus] = Field(default_factory=list, description="可用的更新项列表")


class PluginMarketSyncData(BaseModel):
    """
    Wiki 插件市场仓库同步结果。
    """

    value: str = Field(description="同步后的插件市场配置值")
    repos: list[str] = Field(default_factory=list, description="插件仓库地址列表")
    wiki_repos: list[str] = Field(default_factory=list, description="维基提供的插件仓库列表")
    added_count: int = Field(default=0, description="本次新增的仓库数量")
    total_count: int = Field(default=0, description="同步后的仓库总数")
    source_url: str = Field(description="插件市场来源地址")


class RuleTestLevel(BaseModel):
    """
    规则测试时一个优先级的实际执行结果，保留短路跳过的档位。
    """

    priority: int = Field(ge=1, description="规则组中的档位，从 1 开始")
    expression: str = Field(description="本档的完整表达式")
    status: Literal["matched", "failed", "skipped"] = Field(description="命中、未命中或跳过")
    reason: str = Field(description="实际检查的规则结果或跳过本档的原因")
    rule_ids: list[str] = Field(default_factory=list, description="实际求值的规则标识，按首次执行顺序排列")


class RuleTestData(BaseModel):
    """
    过滤规则测试的输入、识别和匹配明细。
    """

    title: str = Field(description="标题")
    subtitle: Optional[str] = Field(default=None, description="副标题")
    rulegroup_name: str = Field(description="匹配的规则组名称")
    rulegroup: Optional[FilterRuleGroup] = Field(default=None, description="匹配的规则组信息")
    meta_info: MetaInfo = Field(description="识别元数据")
    media_info: Optional[MediaInfo] = Field(default=None, description="媒体信息")
    torrent_info: TorrentInfo = Field(description="种子信息")
    priority: Optional[int] = Field(default=None, description="优先级")
    matched: bool = Field(default=False, description="条件是否匹配")
    levels: Optional[list[RuleTestLevel]] = Field(
        default=None, exclude_if=lambda value: value is None, description="请求逐档测试时返回的执行明细"
    )


class NetTestTarget(BaseModel):
    """
    前端可选择的网络测试目标。
    """

    id: str = Field(description="用于执行受控网络测试的稳定标识")
    name: str = Field(description="被测功能或服务的简短名称")
    address: str = Field(
        description="脱敏后的目标源站，不包含路径、查询参数或凭据"
    )
    icon: str = Field(description="被测服务的前端图标键")


class SystemModuleInfo(BaseModel):
    """
    当前配置下已启用系统模块摘要。
    """

    id: str = Field(description="记录标识")
    name: str = Field(description="显示名称")
    name_i18n: str = Field(description="多语言名称")
    name_key: str = Field(description="显示名称的本地化键")


class SystemModuleListData(BaseModel):
    """
    当前配置下已启用系统模块列表。
    """

    modules: list[SystemModuleInfo] = Field(default_factory=list, description="模块列表")


class SystemModuleSettingInfo(BaseModel):
    """
    可由用户统一开关的内置模块设置摘要。
    """

    id: str = Field(description="记录标识")
    name: str = Field(description="显示名称")
    name_i18n: str = Field(description="多语言名称")
    name_key: str = Field(description="显示名称的本地化键")
    description_i18n: str = Field(description="按语言组织的描述文本")
    description_key: str = Field(description="描述文本的本地化键")
    enabled: bool = Field(description="是否启用")


class SystemModuleSettingListData(BaseModel):
    """
    可由用户统一开关的内置模块设置列表。
    """

    modules: list[SystemModuleSettingInfo] = Field(default_factory=list, description="模块列表")


class SystemModuleCatalogInfo(BaseModel):
    """
    前端服务选择器可消费的宿主模块目录项。
    """

    id: str = Field(description="记录标识")
    name: str = Field(description="显示名称")
    name_i18n: str = Field(description="多语言名称")
    name_key: str = Field(description="显示名称的本地化键")
    description_i18n: str = Field(description="按语言组织的描述文本")
    description_key: str = Field(description="描述文本的本地化键")
    type: str = Field(description="类型标识")
    subtype: str = Field(description="模块能力的子类型")
    option_value: Optional[str] = Field(default=None, description="前端选项使用的实际值")
    enabled: bool = Field(default=True, description="是否启用")
    active: bool = Field(default=False, description="当前模块是否处于活动状态")


class SystemModuleCatalogListData(BaseModel):
    """
    宿主模块及其服务类型目录。
    """

    modules: list[SystemModuleCatalogInfo] = Field(default_factory=list, description="模块列表")


class DatabaseBackupArtifactData(BaseModel):
    """
    Web 管理端可见的受管数据库备份摘要。
    """

    # 受管文件名，不包含宿主目录
    name: str = Field(description="显示名称")
    # 创建制品的数据库类型
    db_type: str = Field(description="备份对应的数据库类型")
    # 从受管文件名解析出的创建时间
    created_at: _DateTime = Field(description="创建时间")
    # 备份文件字节数
    size: int = Field(description="文件大小，单位为字节")


class DatabaseBackupVerificationData(BaseModel):
    """
    受管数据库备份的脱敏校验结果。
    """

    # 是否通过当前数据库类型的内容校验
    valid: bool = Field(description="最近一次校验是否有效")
    # SQLite integrity_check 或 PostgreSQL 归档目录校验
    method: str = Field(description="处理方式")


class TransferDirectoryConf(BaseModel):
    """
    文件整理目录配置。
    """

    name: Optional[str] = Field(default=None, description="名称")
    priority: Optional[int] = Field(default=0, description="优先级")
    storage: Optional[str] = Field(default=None, description="存储")
    download_path: Optional[str] = Field(default=None, description="下载目录")
    media_type: Optional[str] = Field(default=None, description="适用媒体类型")
    media_category: Optional[str] = Field(default=None, description="适用媒体类别")
    media_category_id: Optional[str] = Field(default=None, description="适用媒体类别稳定 ID；media_category 在兼容期保存路径快照")
    download_type_folder: Optional[bool] = Field(default=False, description="下载类型子目录")
    download_category_folder: Optional[bool] = Field(default=False, description="下载类别子目录")
    monitor_type: Optional[str] = Field(default=None, description="监控方式 downloader/monitor，None为不监控")
    monitor_mode: Optional[str] = Field(default="fast", description="监控模式 fast / compatibility")
    transfer_type: Optional[str] = Field(default=None, description="整理方式 move/copy/link/softlink/reflink")
    overwrite_mode: Optional[str] = Field(default=None, description="文件覆盖模式 always/size/never/latest")
    library_path: Optional[str] = Field(default=None, description="整理到媒体库目录")
    library_storage: Optional[str] = Field(default=None, description="媒体库目录存储")
    renaming: Optional[bool] = Field(default=False, description="智能重命名")
    scraping: Optional[bool] = Field(default=False, description="刮削")
    notify: Optional[bool] = Field(default=True, description="是否发送通知")
    library_type_folder: Optional[bool] = Field(default=False, description="媒体库类型子目录")
    library_category_folder: Optional[bool] = Field(default=False, description="媒体库类别子目录")
