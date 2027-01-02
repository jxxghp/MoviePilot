"""
通知渠道授权与网页用户权限的领域规则与能力映射。

旧投递接收人只在升级时用于保留已有管理员身份，运行时不再据此授权；
网页用户实时权限由超级管理员标识与权限分类/功能开关共同决定。
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import unquote

type AuthorizationScope = Literal["search", "subscribe", "download", "schedule", "agent_chat", "library"]

# 开放准入只授予三项传统媒体能力。将来扩大新成员默认权限时不能连带扩大开放准入。
OPEN_MEDIA_SCOPES: tuple[AuthorizationScope, ...] = ("search", "subscribe", "download")
DEFAULT_MEMBER_SCOPES = OPEN_MEDIA_SCOPES
# 授权系统接受的完整能力集合，管理员拥有全部能力。
AUTHORIZATION_SCOPES: tuple[AuthorizationScope, ...] = (*DEFAULT_MEMBER_SCOPES, "schedule", "agent_chat", "library")

def granted_channel_scopes(permissions: object) -> tuple[AuthorizationScope, ...]:
    """
    按宿主目录投影渠道主体明确获授的能力，旧快照缺少权限时不授予任何能力。

    :param permissions: 实时渠道主体的权限映射
    :return: 顺序稳定的渠道能力，可用于工具过滤和缓存签名
    """
    if not isinstance(permissions, Mapping):
        return ()
    return tuple(scope for scope in AUTHORIZATION_SCOPES if permissions.get(scope) is True)


def normalize_authorization_scopes(scopes: Iterable[str]) -> tuple[AuthorizationScope, ...]:
    """
    规范化渠道能力，去重并按持久化约定排序。

    :param scopes: 输入能力集合
    :return: 授权系统接受的能力元组
    """
    normalized = set(scopes)
    return tuple(sorted(scope for scope in AUTHORIZATION_SCOPES if scope in normalized))


@dataclass(frozen=True, slots=True)
class ChannelActor:
    """
    平台已经解析的主体事实，不包含协议前缀或授权结论。

    :param id: 规范主体标识，作用域由调用方连接身份空间限定
    :param kind: 个人、群组或无法确认的主体类型
    :param aliases: 平台能够证明属于同一主体的确定性历史标识
    """

    id: str
    kind: str = "person"
    aliases: tuple[str, ...] = ()


def channel_actor_ids(actor: ChannelActor) -> tuple[str, ...]:
    """
    仅接受规范个人主体，并返回同一主体的去重查询标识。

    :param actor: 由平台产生、尚未授予任何业务权限的身份事实
    :return: 规范主体 ID 及已证明的别名
    :raises ValueError: 主体不是个人，或者标识为空
    """
    if actor.kind != "person":
        raise ValueError("群地址或未知主体不能作为个人渠道授权身份，请核对实际发送者")
    values = tuple(dict.fromkeys(value.strip() for value in (actor.id, *actor.aliases)))
    if not values or any(not value for value in values):
        raise ValueError("缺少渠道发送者 ID")
    return values


@dataclass(frozen=True, slots=True)
class ChannelOperationGrant:
    """
    一个固定 Agent operation 的渠道能力声明。

    ``public`` 表示无需渠道成员身份即可使用的已审计公共资料查询。
    ``scope`` 表示批准成员需要拥有的独立渠道能力。两者不能同时存在。

    :param scope: 已批准成员必须拥有的能力；公共查询不声明能力
    :param public: 是否允许没有渠道成员身份的调用方进行公共资料查询
    """

    scope: AuthorizationScope | None = None
    public: bool = False

    def __post_init__(self) -> None:
        """
        校验每个渠道操作只声明公共查询或一个有效成员能力。

        :raises ValueError: 同时声明两种授权方式或能力缺失、未知
        """
        if self.public and self.scope is not None:
            raise ValueError("公共渠道 operation 不能同时要求成员能力")
        if not self.public and self.scope not in AUTHORIZATION_SCOPES:
            raise ValueError("渠道 operation 必须声明有效的成员能力")


# 有效规则显式授予媒体库能力后，仅这三项可在没有持久化成员的会话执行。
CHANNEL_LIBRARY_ROUTES = MappingProxyType({
    "library.exists": ("GET", "/api/v1/mediaserver/exists"),
    "library.latest": ("GET", "/api/v1/mediaserver/latest"),
    "library.search": ("GET", "/api/v1/mediaserver/browse"),
})


# 公共读取只有这里列出的操作、方法和路径有效，签发、网关和 REST 共用同一份合同。
CHANNEL_PUBLIC_MEDIA_SOURCES = frozenset({"tmdb", "douban", "bangumi", "anilist"})
CHANNEL_PUBLIC_ROUTES = MappingProxyType({
    "media.search": ("GET", "/api/v1/media/search"),
    "media.person.search": ("GET", "/api/v1/media/search"),
    "media.person.credits": ("GET", "/api/v1/{source}/person/credits/{person_id}"),
    "media.episode_schedule": ("GET", "/api/v1/tmdb/{tmdbid}/{season}"),
    "media.detail": ("GET", "/api/v1/media/{media_id}"),
    "media.episode_groups": ("GET", "/api/v1/media/groups/{tmdbid}"),
    "media.episode_group.seasons": ("GET", "/api/v1/media/group/seasons/{episode_group}"),
    "media.seasons": ("GET", "/api/v1/media/seasons"),
    "music.recognize": ("POST", "/api/v1/music/recognize"),
    "music.explore": ("GET", "/api/v1/music/explore"),
    "music.album.get": ("GET", "/api/v1/music/album/{album_id}"),
    "music.album.related": ("GET", "/api/v1/music/album/{album_id}/related"),
    "music.artist.get": ("GET", "/api/v1/music/artist/{artist_id}"),
    "music.artist.albums": ("GET", "/api/v1/music/artist/{artist_id}/albums"),
    "music.artist.related": ("GET", "/api/v1/music/artist/{artist_id}/related"),
    "recommendation.list": ("GET", "/api/v1/recommend/agent"),
    "subscription.shares": ("GET", "/api/v1/subscribe/shares"),
    "subscription.popular": ("GET", "/api/v1/subscribe/popular"),
    "subscription.share.statistics": ("GET", "/api/v1/subscribe/share/statistics"),
    "plugin.statistics": ("GET", "/api/v1/plugin/statistic"),
})


def public_operation_route_template(
    operation_id: str | None,
    method: str | None,
    path: str | None,
) -> str | None:
    """
    校验公共操作的签名路径，并返回应命中的 REST 路由模板。

    :param operation_id: 已审计的公共操作标识
    :param method: 该操作固定的 HTTP 方法
    :param path: 网关填入路径参数后的编码路径，不含查询参数
    :return: 对应的真实路由模板，操作或路径不匹配时返回 None
    """
    route = CHANNEL_PUBLIC_ROUTES.get(operation_id or "")
    if not route or route[0] != method or not path:
        return None
    return match_operation_path(route[1], path)


def match_operation_path(template: str, path: str) -> str | None:
    """
    逐段核对固定路径，返回 REST 实际注册的模板。

    :param template: 宿主注册表中的绝对路径，允许包含单段路径参数
    :param path: 签发方填充并编码后的路径，不含查询参数
    :return: 替换数据源后的路由模板，跨段、空参数或非法来源返回 None
    """
    expected = template.split("/")
    actual = unquote(path).split("/")
    if len(expected) != len(actual):
        return None
    for segment, value in zip(expected, actual, strict=True):
        if not segment.startswith("{"):
            if value != segment:
                return None
        elif value in {"", ".", ".."} or "\\" in value:
            return None
        elif segment == "{source}":
            # 各数据源分别注册路由，只有人物 ID 是实际 REST 路径参数。
            if value not in CHANNEL_PUBLIC_MEDIA_SOURCES:
                return None
            template = template.replace(segment, value)
    return template


def temporary_operation_route_template(
    operation_id: str | None, method: str | None, path: str | None, *, public: bool,
) -> str | None:
    """
    校验临时对话令牌的固定路由。公共身份和显式规则授权使用互斥的操作集合。

    :param operation_id: 固定操作标识
    :param method: HTTP 方法
    :param path: 内部请求路径
    :param public: 是否仅签发公共查询
    :return: 预期命中的完整路由模板，不符合时返回 None
    """
    if public:
        return public_operation_route_template(operation_id, method, path)
    route = CHANNEL_LIBRARY_ROUTES.get(operation_id or "")
    return route[1] if route and route == (method, path) else None


# 渠道 Agent operation 的唯一能力事实源。
# 旧授权服务和 API 策略会从此表生成兼容投影，避免三处手工白名单继续漂移。
CHANNEL_OPERATION_GRANTS = MappingProxyType({
    "media.recognize": ChannelOperationGrant(scope="search"),
    "search.torrents": ChannelOperationGrant(scope="search"),
    "download.add": ChannelOperationGrant(scope="download"),
    "download.artist_collection": ChannelOperationGrant(scope="download"),
    "download.history.list": ChannelOperationGrant(scope="download"),
    "download.tasks.active": ChannelOperationGrant(scope="download"),
    "download.clients": ChannelOperationGrant(scope="download"),
    "download.paths": ChannelOperationGrant(scope="download"),
    "subscription.add": ChannelOperationGrant(scope="subscribe"),
    "subscription.update": ChannelOperationGrant(scope="subscribe"),
    "subscription.search": ChannelOperationGrant(scope="subscribe"),
    "subscription.list": ChannelOperationGrant(scope="subscribe"),
    "subscription.get": ChannelOperationGrant(scope="subscribe"),
    "subscription.find": ChannelOperationGrant(scope="subscribe"),
    "subscription.history": ChannelOperationGrant(scope="subscribe"),
    "subscription.delete": ChannelOperationGrant(scope="subscribe"),
    "subscription.delete_by_media": ChannelOperationGrant(scope="subscribe"),
    "subscription.status.update": ChannelOperationGrant(scope="subscribe"),
    "subscription.reset": ChannelOperationGrant(scope="subscribe"),
    "subscription.files": ChannelOperationGrant(scope="subscribe"),
    "subscription.execution.list": ChannelOperationGrant(scope="subscribe"),
    "subscription.execution.get": ChannelOperationGrant(scope="subscribe"),
    "subscription.execution.cancel": ChannelOperationGrant(scope="subscribe"),
    # 媒体库存在性是受控的只读查询，和个人播放进度/最近入库列表分开授权。
    "library.exists": ChannelOperationGrant(scope="library"),
    "library.latest": ChannelOperationGrant(scope="library"),
    "library.search": ChannelOperationGrant(scope="library"),
    "media.search": ChannelOperationGrant(public=True),
    "media.person.search": ChannelOperationGrant(public=True),
    "media.person.credits": ChannelOperationGrant(public=True),
    "media.episode_schedule": ChannelOperationGrant(public=True),
    "media.detail": ChannelOperationGrant(public=True),
    "media.episode_groups": ChannelOperationGrant(public=True),
    "media.episode_group.seasons": ChannelOperationGrant(public=True),
    "media.seasons": ChannelOperationGrant(public=True),
    "music.recognize": ChannelOperationGrant(public=True),
    "music.explore": ChannelOperationGrant(public=True),
    "music.album.get": ChannelOperationGrant(public=True),
    "music.album.related": ChannelOperationGrant(public=True),
    "music.artist.get": ChannelOperationGrant(public=True),
    "music.artist.albums": ChannelOperationGrant(public=True),
    "music.artist.related": ChannelOperationGrant(public=True),
    "recommendation.list": ChannelOperationGrant(public=True),
    "subscription.shares": ChannelOperationGrant(public=True),
    "subscription.popular": ChannelOperationGrant(public=True),
    "subscription.share.statistics": ChannelOperationGrant(public=True),
    "plugin.statistics": ChannelOperationGrant(public=True),
})


def channel_operation_grant(operation_id: str) -> ChannelOperationGrant | None:
    """
    返回固定 operation 的渠道能力声明。

    :param operation_id: 宿主注册的 Agent operation 标识
    :return: 对应声明；未向渠道注册的 operation 返回 None
    """
    return CHANNEL_OPERATION_GRANTS.get(operation_id)


# 普通渠道成员和公共资料查询均从共享注册表投影，避免 API 策略和授权服务各维护一份白名单。
CHANNEL_OPERATION_SCOPES = {
    operation_id: grant.scope
    for operation_id, grant in CHANNEL_OPERATION_GRANTS.items()
    if grant.scope is not None
}
CHANNEL_PUBLIC_OPERATIONS = frozenset(
    operation_id for operation_id, grant in CHANNEL_OPERATION_GRANTS.items() if grant.public
)

# 网页普通用户支持的顶层权限分类；admin 标记不能授予超级管理员身份。
WEB_PERMISSION_CATEGORIES = ("discovery", "search", "subscribe", "library", "manage", "agent")

# 网页权限分类的中文名称，用于向模型说明当前用户具备的真实边界。
WEB_PERMISSION_CATEGORY_LABELS = {
    "discovery": "发现（推荐/探索）",
    "search": "资源搜索",
    "subscribe": "订阅管理",
    "manage": "系统管理（站点/下载/历史/文件/工作流等受托管理项）",
    "library": "媒体库与播放",
    "agent": "智能助手",
}

# 网页功能级权限键的中文名称，与前端权限配置保持一致。
WEB_PERMISSION_FEATURE_LABELS = {
    "discovery.recommend": "推荐",
    "discovery.explore": "探索",
    "search.resource": "资源搜索",
    "subscribe.movie": "电影订阅",
    "subscribe.tv": "电视剧订阅",
    "subscribe.music": "音乐订阅",
    "subscribe.calendar": "订阅日历",
    "subscribe.share": "订阅分享",
    "manage.workflow": "工作流",
    "manage.downloading": "正在下载",
    "manage.history": "历史记录",
    "manage.filemanager": "文件管理",
    "manage.site": "站点管理",
}

# 订阅媒体类型与功能级权限键的映射。
_SUBSCRIBE_MEDIA_TYPE_FEATURES = {
    "movie": "subscribe.movie",
    "电影": "subscribe.movie",
    "tv": "subscribe.tv",
    "电视剧": "subscribe.tv",
    "music": "subscribe.music",
    "音乐": "subscribe.music",
}

# 网页登录用户调用白名单业务 API 的最小权限要求。
# 映射值为满足任一 (category, feature) 条件即放行的元组；空元组表示任意激活登录用户可调用；
# 未列入此表的操作一律仅允许超级管理员执行。
# 这些标识供旧版 REST 路由使用。显式登记网页权限例外，避免误将它们开放给 Agent 或渠道。
WEB_LEGACY_OPERATION_IDS = frozenset({"download.manage", "recommendation.browse", "site.get"})
WebPermissionRequirement = tuple[str, str | None]
WEB_OPERATION_REQUIREMENTS: dict[str, tuple[WebPermissionRequirement, ...]] = {
    # 基础登录配置
    "config.user.get": (),
    "config.public.get": (),
    "plugin.statistics": (),
    "system.usage.statistics": (),
    # 发现与探索
    "recommendation.list": (("discovery", "discovery.recommend"),),
    # 推荐页和探索页共用榜单，工作流仅需额外读取来源目录。
    "recommendation.browse": (
        ("discovery", "discovery.recommend"),
        ("discovery", "discovery.explore"),
    ),
    "music.explore": (("discovery", "discovery.explore"),),
    "library.latest": (("library", None),),
    "library.browse": (("library", None),),
    "library.search": (("library", None),),
    # 媒体资料查询（发现、搜索、订阅流程均依赖基础识别与详情）
    "media.search": (
        ("discovery", None),
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", None),
    ),
    "media.person.search": (("discovery", None), ("search", "search.resource"), ("subscribe", None)),
    "media.person.credits": (("discovery", None), ("search", "search.resource"), ("subscribe", None)),
    "media.recognize": (("discovery", None), ("search", "search.resource"), ("subscribe", None)),
    "media.recognize_file": (
        ("discovery", None),
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", "manage.filemanager"),
    ),
    "media.episode_schedule": (
        ("discovery", None),
        ("subscribe", "subscribe.calendar"),
        ("subscribe", None),
    ),
    "media.detail": (("discovery", None), ("search", "search.resource"), ("subscribe", None)),
    "media.sources": (
        ("discovery", None),
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", None),
    ),
    "media.episode_groups": (
        ("discovery", None),
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", None),
    ),
    "media.episode_group.seasons": (
        ("discovery", None),
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", None),
    ),
    "media.seasons": (
        ("discovery", None),
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", None),
    ),
    "library.exists": (("library", None),),
    "music.recognize": (("discovery", None), ("search", "search.resource"), ("subscribe", None)),
    "music.album.get": (
        ("discovery", None),
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", None),
    ),
    "music.album.related": (("discovery", None), ("search", "search.resource"), ("subscribe", None)),
    "music.artist.get": (("discovery", None), ("search", "search.resource"), ("subscribe", None)),
    "music.artist.albums": (("discovery", None), ("search", "search.resource"), ("subscribe", None)),
    "music.artist.related": (("discovery", None), ("search", "search.resource"), ("subscribe", None)),
    # 搜索、下载与规则读取
    "search.torrents": (("search", "search.resource"),),
    "search.results": (("search", "search.resource"),),
    "search.title": (("search", "search.resource"),),
    "search.recommend": (("discovery", "discovery.recommend"), ("search", "search.resource")),
    "subtitle.search.title": (("search", "search.resource"),),
    "subtitle.search.media": (("search", "search.resource"),),
    "download.add": (("search", "search.resource"), ("subscribe", None)),
    "download.artist_collection": (("search", "search.resource"), ("subscribe", "subscribe.music")),
    # 站点和工作流编辑器仅需已启用下载器的名称和类型。
    "download.clients": (
        ("manage", "manage.site"),
        ("manage", "manage.workflow"),
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", "manage.downloading"),
    ),
    "download.paths": (
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", "manage.downloading"),
    ),
    "download.tasks.active": (
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", "manage.downloading"),
    ),
    "download.history.list": (
        ("search", "search.resource"),
        ("subscribe", None),
        ("manage", "manage.downloading"),
    ),
    "filter.builtin": (("search", "search.resource"), ("subscribe", None)),
    "filter.custom": (("search", "search.resource"), ("subscribe", None)),
    "filter.groups": (("search", "search.resource"), ("subscribe", None), ("manage", "manage.workflow")),
    "site.list": (("search", "search.resource"), ("subscribe", None), ("manage", "manage.site")),
    # 订阅
    "subscription.add": (("subscribe", None),),
    "subscription.update": (("subscribe", None),),
    "subscription.search": (("subscribe", None),),
    "subscription.search_all": (("subscribe", None),),
    "subscription.list": (("subscribe", None),),
    "subscription.get": (("subscribe", None),),
    "subscription.find": (("subscribe", None),),
    "subscription.user.list": (("subscribe", None),),
    "subscription.history": (("subscribe", None),),
    "subscription.history.delete": (("subscribe", None),),
    "subscription.delete": (("subscribe", None),),
    "subscription.delete_by_media": (("subscribe", None),),
    "subscription.status.update": (("subscribe", None),),
    "subscription.reset": (("subscribe", None),),
    "subscription.files": (("subscribe", None),),
    "subscription.execution.list": (("subscribe", None),),
    "subscription.execution.get": (("subscribe", None),),
    "subscription.execution.cancel": (("subscribe", None),),
    "subscription.shares": (("subscribe", "subscribe.share"),),
    "subscription.popular": (("subscribe", "subscribe.share"),),
    "subscription.share.statistics": (("subscribe", "subscribe.share"),),
    "subscription.share": (("subscribe", "subscribe.share"),),
    "subscription.fork": (("subscribe", "subscribe.share"),),
    "subscription.share.delete": (("manage", None),),
    "subscription.follow.list": (("manage", None),),
    "subscription.follow.add": (("manage", None),),
    "subscription.follow.delete": (("manage", None),),
    # 受托管理：站点。完整配置与供搜索、订阅选择的 site.list 分开授权。
    "site.get": (("manage", "manage.site"),),
    "site.add": (("manage", "manage.site"),),
    "site.update": (("manage", "manage.site"),),
    "site.delete": (("manage", "manage.site"),),
    "site.userdata": (("manage", "manage.site"),),
    "site.userdata.refresh": (("manage", "manage.site"),),
    "site.userdata.latest": (("manage", "manage.site"),),
    "site.cookie.update": (("manage", "manage.site"),),
    "site.cookie.set": (("manage", "manage.site"),),
    "site.priorities.update": (("manage", "manage.site"),),
    "site.category": (("manage", "manage.site"),),
    "site.resource": (("manage", "manage.site"),),
    "site.searchable": (("manage", "manage.site"), ("search", "search.resource")),
    # 订阅和工作流编辑器也需要选择 RSS 站点，普通用户只接收脱敏后的选项。
    "site.rss": (("manage", "manage.site"), ("subscribe", None), ("manage", "manage.workflow")),
    "site.test": (("manage", "manage.site"),),
    "site.statistics": (("manage", "manage.site"),),
    "site.statistic": (("manage", "manage.site"),),
    # 受托管理：下载与整理历史
    "download.manage": (("manage", "manage.downloading"),),
    "download.history.delete": (("manage", "manage.downloading"),),
    "transfer.history": (("manage", "manage.history"),),
    "transfer.history.delete": (("manage", "manage.history"),),
    "transfer.history.redo": (("manage", "manage.history"),),
    "transfer.history.redo_batch": (("manage", "manage.history"),),
    "transfer.history.replan": (("manage", "manage.history"),),
    "transfer.queue": (("manage", "manage.history"),),
    "transfer.queue.delete": (("manage", "manage.history"),),
    "transfer.name": (("manage", "manage.history"),),
    "transfer.target_path": (("manage", "manage.history"),),
    "transfer.manual_history": (("manage", "manage.history"),),
    "transfer.episode_format.recommend": (("manage", "manage.history"),),
    "transfer.manual_reviews": (("manage", "manage.history"),),
    "transfer.manual_review": (("manage", "manage.history"),),
    "transfer.manual_review.resolve": (("manage", "manage.history"),),
    # 受托管理：文件管理与刮削
    "storage.list": (("manage", "manage.filemanager"),),
    "storage.settings": (("manage", "manage.filemanager"),),
    "storage.mkdir": (("manage", "manage.filemanager"),),
    "storage.rename": (("manage", "manage.filemanager"),),
    "storage.delete": (("manage", "manage.filemanager"),),
    "transfer.file": (("manage", "manage.filemanager"),),
    "media.scrape": (("manage", "manage.filemanager"),),
    # 受托管理：工作流
    "workflow.list": (("manage", "manage.workflow"),),
    "workflow.run": (("manage", "manage.workflow"),),
    "workflow.create": (("manage", "manage.workflow"),),
    "workflow.get": (("manage", "manage.workflow"),),
    "workflow.update": (("manage", "manage.workflow"),),
    "workflow.delete": (("manage", "manage.workflow"),),
    "workflow.actions": (("manage", "manage.workflow"),),
    "workflow.event_types": (("manage", "manage.workflow"),),
    "workflow.plugin.actions": (("manage", "manage.workflow"),),
    "workflow.start": (("manage", "manage.workflow"),),
    "workflow.pause": (("manage", "manage.workflow"),),
    "workflow.reset": (("manage", "manage.workflow"),),
    "workflow.shares": (("manage", "manage.workflow"),),
    "workflow.share": (("manage", "manage.workflow"),),
    "workflow.share.delete": (("manage", "manage.workflow"),),
    "workflow.fork": (("manage", "manage.workflow"),),
}


def normalize_web_permissions(permissions: Mapping[str, Any] | None) -> dict[str, Any]:
    """
    归一化网页用户权限字典，保持缺失分类按拒绝处理且忽略非布尔功能开关。

    :param permissions: 原始用户权限映射
    :return: 仅包含规范分类布尔值与 features 映射的权限字典
    """
    source = permissions if isinstance(permissions, Mapping) else {}
    raw_features = source.get("features")
    features: dict[str, bool] = {}
    if isinstance(raw_features, Mapping):
        for key, value in raw_features.items():
            if isinstance(key, str) and isinstance(value, bool):
                features[key] = value
    normalized: dict[str, Any] = {
        category: source.get(category) is True
        for category in WEB_PERMISSION_CATEGORIES
    }
    normalized["features"] = features
    return normalized


def web_permissions_signature(
    is_superuser: bool,
    permissions: Mapping[str, Any] | None,
    *,
    is_active: bool = True,
) -> tuple[Any, ...]:
    """
    构造用于 Agent 缓存键的确定性网页用户权限签名。

    :param is_superuser: 是否为超级管理员
    :param permissions: 网页用户权限字典
    :param is_active: 账号是否处于激活状态
    :return: 可哈希的权限状态元组
    """
    normalized = normalize_web_permissions(permissions)
    features = tuple(sorted(normalized["features"].items()))
    return (
        bool(is_active),
        bool(is_superuser),
        *(normalized[category] for category in WEB_PERMISSION_CATEGORIES),
        features,
    )


def has_web_permission(
    is_superuser: bool,
    permissions: Mapping[str, Any] | None,
    category: str,
    feature: str | None = None,
) -> bool:
    """
    判断网页用户是否拥有指定分类权限及可选功能级权限。

    超级管理员始终放行；普通用户必须具备对应分类权限，且指定功能键不能为 False
    （未显式配置的功能键默认继承其所属分类权限，与前端和数据库约定一致）。

    :param is_superuser: 是否为超级管理员
    :param permissions: 网页用户权限字典
    :param category: 顶层权限分类名
    :param feature: 可选功能级权限键
    :return: 是否允许访问
    """
    if is_superuser:
        return True
    if category not in WEB_PERMISSION_CATEGORIES:
        return False
    normalized = normalize_web_permissions(permissions)
    if normalized.get(category) is not True:
        return False
    if feature and normalized["features"].get(feature) is False:
        return False
    return True


def has_web_agent_permission(permissions: Mapping[str, Any] | None) -> bool:
    """
    判断网页用户是否拥有独立的智能助手访问权限。

    :param permissions: 当前网页用户权限
    :return: 是否明确授予智能助手能力
    """
    return has_web_permission(False, permissions, "agent")


def _resolve_subscribe_media_feature(media_type: str | None) -> str | None:
    """
    将订阅请求中的媒体类型映射到对应的功能级权限键。

    :param media_type: 请求中的媒体类型值
    :return: 对应的订阅功能键；无法识别时返回 None
    """
    if not isinstance(media_type, str):
        return None
    normalized = media_type.strip().lower()
    if not normalized:
        return None
    return _SUBSCRIBE_MEDIA_TYPE_FEATURES.get(normalized)


def authorize_web_operation(
    is_superuser: bool,
    permissions: Mapping[str, Any] | None,
    operation_id: str,
    *,
    media_type: str | None = None,
    final_media_type: bool = False,
) -> tuple[bool, str]:
    """
    校验网页登录用户是否允许执行指定的白名单业务 API 操作。

    :param is_superuser: 是否为超级管理员
    :param permissions: 网页用户权限字典
    :param operation_id: 白名单业务 API 操作 ID
    :param media_type: 可选媒体类型，用于细分订阅功能权限
    :param final_media_type: 到达写入边界仍无法识别类型时，必须具备全部媒体类型权限
    :return: ``(是否允许, 拒绝原因)`` 二元组
    """
    if is_superuser:
        return True, ""

    requirements = WEB_OPERATION_REQUIREMENTS.get(operation_id)
    if requirements is None:
        return False, f"权限不足：操作 {operation_id} 仅允许系统管理员执行"

    if not requirements:
        return True, ""

    if operation_id in {"subscription.add", "subscription.update"}:
        media_feature = _resolve_subscribe_media_feature(media_type)
        if media_feature is not None:
            if has_web_permission(False, permissions, "subscribe", media_feature):
                return True, ""
            label = WEB_PERMISSION_FEATURE_LABELS.get(media_feature, media_feature)
            return False, f"权限不足：当前账号未开通「{label}」权限，无法执行操作 {operation_id}"
        if (final_media_type or media_type is not None) and not all(
            has_web_permission(False, permissions, "subscribe", feature)
            for feature in set(_SUBSCRIBE_MEDIA_TYPE_FEATURES.values())
        ):
            return False, "订阅媒体类型未确定，无法核实当前账号的订阅权限"

    for category, feature in requirements:
        if has_web_permission(False, permissions, category, feature):
            return True, ""

    labels: list[str] = []
    for category, feature in requirements:
        label = (
            WEB_PERMISSION_FEATURE_LABELS.get(feature, feature)
            if feature
            else WEB_PERMISSION_CATEGORY_LABELS.get(category, category)
        )
        if label not in labels:
            labels.append(label)
    needed = "或".join(f"「{label}」" for label in labels)
    return False, f"权限不足：当前账号缺少{needed}权限，无法执行操作 {operation_id}"


def channel_operation_allowed(
    permissions: Mapping[str, Any] | None,
    operation_id: str,
    operation_limits: frozenset[str] | None,
    *,
    media_type: str | None = None,
    operation_media_limits: frozenset[tuple[str, str]] | None = None,
    final_media_type: bool = False,
) -> bool:
    """
    校验非管理员渠道主体的操作权限，公共资料独立放行。

    :param permissions: 当前有效的渠道能力
    :param operation_id: 固定业务操作标识
    :param operation_limits: 关联普通网页账号允许的成员操作，未关联或关联超管时为 None
    :param media_type: 订阅操作的最终媒体类型
    :param operation_media_limits: 关联普通网页账号按媒体类型收窄的操作集合
    :param final_media_type: 是否为最终写入校验，此时不能延后识别媒体类型
    :return: 是否允许本次操作
    """
    grant = channel_operation_grant(operation_id)
    if grant is not None and grant.public:
        return True
    scope = grant.scope if grant is not None else None
    allowed = (
        scope is not None and permissions is not None and permissions.get(scope) is True
        and (operation_limits is None or operation_id in operation_limits)
    )
    if not allowed:
        return False
    if operation_media_limits is None or operation_id not in {"subscription.add", "subscription.update"}:
        return True
    media_feature = _resolve_subscribe_media_feature(media_type)
    if media_feature is None:
        # 识别前允许暂缺类型，显式的未知类型不能绕过已收窄的媒体权限。
        return (not final_media_type and media_type is None) or all(
            (operation_id, kind) in operation_media_limits for kind in ("movie", "tv", "music")
        )
    media_name = media_feature.removeprefix("subscribe.")
    return (operation_id, media_name) in operation_media_limits


def linked_account_allows_scope(permissions: Mapping[str, Any], scope: str) -> bool:
    """
    将渠道能力限制在关联的普通网页账号可用范围内。

    渠道对话独立审批。网页权限没有单独的媒体库分类，沿用库存查询的操作权限，
    保留资源搜索等功能级限制。

    :param permissions: 关联网页账号的当前权限
    :param scope: 渠道审批或准入规则已授予的能力
    :return: 关联账号是否允许保留该能力
    """
    if scope == "agent_chat":
        return True
    if scope == "library":
        return authorize_web_operation(False, permissions, "library.exists")[0]
    category = {"schedule": "subscribe", "download": "manage"}.get(scope, scope)
    return permissions.get(category) is True


def describe_web_permissions(
    is_superuser: bool,
    permissions: Mapping[str, Any] | None,
) -> str:
    """
    生成用于注入系统提示词的当前用户权限摘要，防止模型假定自己拥有管理员能力。

    :param is_superuser: 是否为超级管理员
    :param permissions: 网页用户权限字典
    :return: 面向模型的中文权限边界描述；管理员返回空字符串
    """
    if is_superuser:
        return ""

    normalized = normalize_web_permissions(permissions)
    features = normalized["features"]
    granted_categories = [
        WEB_PERMISSION_CATEGORY_LABELS[category]
        for category in WEB_PERMISSION_CATEGORIES
        if normalized[category] is True
    ]
    denied_features = [
        WEB_PERMISSION_FEATURE_LABELS.get(key, key)
        for key, value in sorted(features.items())
        if value is False
    ]
    granted_text = "、".join(granted_categories) if granted_categories else "无业务功能权限（仅基础对话与基础配置读取）"
    lines = [
        "- 当前会话身份：普通网页登录用户（非系统管理员）。",
        f"- 当前已开通权限：{granted_text}。",
    ]
    if denied_features:
        lines.append(f"- 当前已关闭的子功能：{'、'.join(denied_features)}。")
    lines.extend(
        [
            "- 严禁越权：无权执行系统配置修改、插件安装/配置/调用、定时任务调度、宿主机命令/代码执行、后台任务或查看他人下载与管理敏感信息。",
            "- 若用户请求超出上述权限范围，请直接说明权限不足，并建议联系系统管理员调整账号权限。",
        ]
    )
    return "\n".join(lines)
