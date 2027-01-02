"""
媒体服务器播放、媒体条目和回调事件的数据结构。
"""

from enum import Enum
from math import isfinite as _isfinite
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Union
from typing import TypedDict as _TypedDict

from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

from app.schemas.common import JsonData
from app.schemas.file import FileItem as _SchemaFileItem
from app.schemas.media import OptionalMediaIdentityMixin
from app.schemas.types import MediaSource, MediaType


class MediaServerField(str, Enum):
    """
    各媒体服务器共用的可选查询内容组。

    :cvar LIBRARY: 条目所属媒体库或父目录
    :cvar ORIGINAL_TITLE: 原始语言标题
    :cvar YEAR: 年份及展示所需的日期
    :cvar IDENTITY: 成对的媒体来源和来源标识
    :cvar PATH: 媒体文件、目录及版本路径
    :cvar MUSIC: 音乐艺术家、专辑及匹配所需的附加信息
    :cvar USER_STATE: 播放状态、进度、次数及时间
    :cvar IMAGES: 图片元数据、链接及附加图片查询
    :cvar COUNTS: 媒体库数量及非业务必需的总量查询
    :cvar LINK: 播放页或媒体库跳转链接
    """

    LIBRARY = "library"
    ORIGINAL_TITLE = "original_title"
    YEAR = "year"
    IDENTITY = "identity"
    PATH = "path"
    MUSIC = "music"
    USER_STATE = "user_state"
    IMAGES = "images"
    COUNTS = "counts"
    LINK = "link"


class MediaServerQueryOptions(BaseModel):
    """
    不依赖服务端协议的媒体查询投影，未指定内容组时保留原行为。

    基础标识、类型、名称和完成当前操作所必需的字段始终保留；
    服务适配器只对有协议证据的能力实施远端裁剪。
    """

    fields: Optional[frozenset[MediaServerField]] = Field(
        default=None,
        description="所需内容组；None 保留原有内容，空集合仅取操作必需的基础信息",
    )

    model_config = ConfigDict(frozen=True, extra="forbid")

    @staticmethod
    def as_kwargs(query: Optional["MediaServerQueryOptions"]) -> "_MediaServerQueryKwargs":
        """
        仅在指定投影时转发 query，保持旧客户端和插件未传该参数的调用约定。

        :param query: 可选的媒体查询投影
        :return: 有类型约束的可选关键字参数
        """
        return {"query": query} if query is not None else {}

    def includes(self, field: MediaServerField) -> bool:
        """
        判断调用方是否需要某个内容组。

        :param field: 待检查的统一内容组
        :return: 未指定投影或显式选中该组时为 True
        """
        return self.fields is None or field in self.fields

    def with_fields(self, *fields: MediaServerField) -> "MediaServerQueryOptions":
        """
        为当前操作补充完成身份校验等所必需的内容，不修改原选项。

        :param fields: 需要补充的内容组
        :return: 保留原默认行为或包含补充内容的新选项
        """
        if self.fields is None:
            return self
        return MediaServerQueryOptions(fields=self.fields.union(fields))


class _MediaServerQueryKwargs(_TypedDict, total=False):
    """
    媒体客户端调用中可省略的投影参数。

    :param query: 仅在调用方明确指定时传入的查询投影
    """

    query: MediaServerQueryOptions


class ExistMediaInfo(BaseModel):
    """
    媒体服务器存在媒体信息。
    """
    type: Optional[MediaType] = Field(default=None, description="类型 电影、电视剧、音乐")
    seasons: Optional[Dict[int, List[int]]] = Field(default_factory=dict, description="季")
    server_type: Optional[str] = Field(
        default=None,
        description="媒体服务器类型：plex、jellyfin、emby、zspace、trimemedia、ugreen、navidrome",
    )
    server: Optional[str] = Field(default=None, description="媒体服务器名称")
    itemid: Optional[Union[str, int]] = Field(default=None, description="媒体ID")


class MediaServerPlayData(BaseModel):
    """
    媒体服务器在线播放地址。
    """

    url: str = Field(description="播放地址")
    item_id: Optional[str] = Field(default=None, description="媒体项目 ID")
    server_id: Optional[str] = Field(default=None, description="媒体服务器 ID")
    server_type: Optional[str] = Field(default=None, description="媒体服务器类型，本地库为 local")


class MediaServerExistsData(BaseModel):
    """
    本地媒体存在性查询结果。
    """

    item: Dict[str, str] = Field(
        default_factory=dict,
        description="命中的媒体项目：id 为条目标识，server 为其所属媒体服务器配置名称（旧缓存缺失时省略）；未命中时为空",
    )


class MediaServerExistingEpisodes(RootModel[Dict[int, List[int]]]):
    """
    媒体服务器中按季号归组的已存在集号。
    """


class NotExistMediaInfo(BaseModel):
    """
    媒体服务器不存在媒体信息。
    """
    season: Optional[int] = Field(default=None, description="季")
    episodes: Optional[List[int]] = Field(default_factory=list, description="剧集列表")
    total_episode: Optional[int] = Field(default=0, description="总集数")
    start_episode: Optional[int] = Field(default=0, description="开始集")
    require_complete_coverage: Optional[bool] = Field(default=False, description="候选资源须完整覆盖目标范围")


class LocalScanStatus(BaseModel):
    """
    仅供管理员查看的进程内扫描进度，不携带物理路径和成员信息。
    """

    state: Literal["idle", "queued", "running", "complete", "failed", "stopped"] = Field(
        default="idle", description="最近任务状态"
    )
    library_id: Optional[str] = Field(default=None, description="单库任务目标，空表示全库")
    progress: int = Field(default=0, ge=0, le=100, description="完成百分比")
    updated_at: int = Field(default=0, description="状态更新时间，Unix 秒")
    changed: int = Field(default=0, description="本轮新增或更新的作品数")
    removed: int = Field(default=0, description="本轮清理的过期条目数")
    message: str = Field(default="", description="不含目录路径的扫描结果或异常提示")


class RefreshMediaItem(BaseModel):
    """
    媒体库刷新信息。
    """
    title: Optional[str] = Field(default=None, description="标题")
    year: Optional[Union[str, int]] = Field(default=None, description="年份")
    type: Optional[MediaType] = Field(default=None, description="类型")
    category: Optional[str] = Field(default=None, description="类别")
    season: Optional[int] = Field(default=None, description="季编号")
    episode: Optional[int] = Field(default=None, description="集编号")
    target_path: Optional[Path] = Field(default=None, description="目录")
    target_storage: Optional[str] = Field(default=None, description="目标存储实例，省略时为本地")


class MediaServerPlayedRequest(BaseModel):
    """
    显式修改当前绑定媒体账号的已播放状态；不接受客户端指定远端用户或令牌。
    """

    server: str = Field(..., min_length=1, description="目标媒体服务器配置名")
    item_id: str = Field(..., pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$", description="Emby/Jellyfin/Plex 媒体条目标识，只接受字母、数字、下划线和连字符")
    played: bool = Field(..., strict=True, description="True 标记已播放，False 取消已播放")

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class MediaServerDeleteRequest(BaseModel):
    """
    删除媒体服务器中的指定媒体条目；不接受客户端指定远端用户或令牌。
    """

    server: str = Field(..., min_length=1, max_length=120, description="目标媒体服务器配置名")
    item_id: str = Field(
        ...,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
        max_length=200,
        description="媒体服务器条目标识，只接受字母、数字、下划线和连字符",
    )

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class MediaServerFavoriteRequest(BaseModel):
    """
    设置当前 MoviePilot 用户对媒体服务器条目的收藏状态（存储于独立收藏表）。
    """

    server: str = Field(..., min_length=1, max_length=120, description="目标媒体服务器配置名")
    item_id: str = Field(..., min_length=1, max_length=200, description="媒体服务器条目标识")
    favorite: bool = Field(..., strict=True, description="True 标记收藏，False 取消收藏")
    server_type: Optional[str] = Field(default=None, max_length=40, description="媒体服务器类型标识")
    item_type: Optional[str] = Field(default=None, max_length=40, description="条目维度：Movie、Series、Season、Episode 等")
    media_type: Optional[str] = Field(default=None, max_length=40, description="统一业务媒体类型：电影、电视剧、音乐")
    title: Optional[str] = Field(default=None, max_length=500, description="条目标题快照")
    year: Optional[str] = Field(default=None, max_length=16, description="发行或首播年份快照")
    link: Optional[str] = Field(default=None, max_length=1024, description="可选外部跳转地址快照")
    use_cookies: Optional[bool] = Field(default=None, description="图片代理访问是否需要携带服务端 Cookie")

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class MediaServerLibrary(BaseModel):
    """
    媒体服务器媒体库信息。
    """
    server: Optional[str] = Field(default=None, description="服务器")
    id: Optional[Union[str, int]] = Field(default=None, description="记录标识")
    item_id: Optional[Union[str, int]] = Field(default=None, description="媒体服务器项目ID")
    server_id: Optional[str] = Field(default=None, description="媒体服务器ID")
    server_type: Optional[str] = Field(default=None, description="媒体服务器类型")
    name: Optional[str] = Field(default=None, description="名称")
    path: Optional[Union[str, List[str]]] = Field(default=None, description="路径")
    type: Optional[str] = Field(default=None, description="类型")
    item_count: Optional[int] = Field(default=None, description="媒体库内媒体数量")
    index_state: Optional[Literal["indexing", "offline"]] = Field(default=None, description="仅在首次建库或目录不可用时返回")
    image: Optional[str] = Field(default=None, description="封面图")
    image_list: Optional[List[str]] = Field(default=None, description="封面图列表")
    link: Optional[str] = Field(default=None, description="跳转链接")
    use_cookies: Optional[bool] = Field(default=None, description="飞牛的图片需要Cookies")


class MediaServerItemUserState(BaseModel):
    """
    媒体服务器条目的用户播放状态。
    """

    played: Optional[bool] = Field(default=None, description="已播放")
    resume: Optional[bool] = Field(default=None, description="继续播放")
    last_played_date: Optional[str] = Field(default=None, description="上次播放时间 10位时间戳")
    play_count: Optional[int] = Field(default=None, description="播放次数(不等于完播次数，理解为浏览次数)")
    percentage: Optional[float] = Field(default=None, description="播放进度百分比，通常为 0 至 100；未提供时为 None")


class MediaServerItem(OptionalMediaIdentityMixin, BaseModel):
    """
    媒体服务器媒体信息。
    """
    id: Optional[Union[str, int]] = Field(default=None, description="记录标识")
    server: Optional[str] = Field(default=None, description="服务器")
    library: Optional[Union[str, int]] = Field(default=None, description="媒体库ID")
    server_id: Optional[str] = Field(default=None, description="媒体服务器ID")
    server_type: Optional[str] = Field(default=None, description="媒体服务器类型")
    item_id: Optional[str] = Field(default=None, description="媒体项目 ID")
    item_type: Optional[str] = Field(default=None, description="类型")
    title: Optional[str] = Field(default=None, description="标题")
    original_title: Optional[str] = Field(default=None, description="原标题")
    year: Optional[Union[str, int]] = Field(default=None, description="年份")
    media_source: Optional[MediaSource] = Field(default=None, description="媒体数据源与原生ID")
    media_id: Optional[str] = Field(default=None, description="数据源原生 ID")
    path: Optional[str] = Field(default=None, description="路径")
    seasoninfo: Optional[Dict[int, List[int]]] = Field(default=None, description="季集")
    note: Optional[JsonData] = Field(default=None, description="备注")
    lst_mod_date: Optional[str] = Field(default=None, description="同步时间")
    user_state: Optional[MediaServerItemUserState] = Field(default=None, description="当前用户在媒体服务器中的条目状态")

    model_config = ConfigDict(from_attributes=True)


class MediaServerSeasonInfo(BaseModel):
    """
    媒体服务器媒体剧集信息。
    """
    season: Optional[int] = Field(default=None, description="季号")
    episodes: Optional[List[int]] = Field(default_factory=list, description="剧集信息")


class MediaServerSubtitleTrack(BaseModel):
    """
    声明可通过本服务流式读取的同名外挂字幕。
    """

    subtitle_id: str = Field(description="字幕文件名标识，不包含服务端目录路径")
    title: str = Field(description="播放器显示名称")
    language: Optional[str] = Field(default=None, description="从文件名识别的语言标识")
    url: str = Field(description="当前 MoviePilot 实例的字幕流地址")


MediaServerSyncMode = Literal["session", "userdata", "scrobble", "none"]
MediaServerProgressReportMode = Literal["session", "userdata", "scrobble", "unsupported"]
MediaServerBindingStatus = Literal["bound", "invalid", "unbound", "builtin", "unsupported"]
MediaServerPlaybackRouteKind = Literal["strm_direct", "server_lan", "server_wan", "mp_proxy"]
MediaServerProgressEventName = Literal[
    "Start",
    "TimeUpdate",
    "Pause",
    "Unpause",
    "Seek",
    "AudioTrackChange",
    "SubtitleTrackChange",
    "Stop",
]


class MediaServerPlaybackRoute(BaseModel):
    """
    客户端可按优先级探测与降级的单条媒体播放路由候选。
    """

    kind: MediaServerPlaybackRouteKind = Field(
        description="路由类型：strm_direct、server_lan、server_wan 或 mp_proxy"
    )
    url: str = Field(description="该路由对应的媒体流地址（不含内嵌凭据查询参数）")
    probe_url: Optional[str] = Field(
        default=None,
        description="客户端用于快速连通性探测的无鉴权轻量端点地址",
    )
    headers: Dict[str, str] = Field(
        default_factory=dict,
        description="仅在严格同源请求时附加的媒体服务器用户级请求头，跨源重定向必须剥离",
    )
    priority: int = Field(default=100, description="路由优先级数值，越小越优先尝试")
    requires_same_origin_auth: bool = Field(
        default=False,
        description="是否为 MoviePilot 实例同源代理流（需要附带 MoviePilot 令牌与资源 Cookie）",
    )


class MediaServerChapter(BaseModel):
    """
    播放时间轴上的章节起点，不携带媒体服务器凭据或本地路径。
    """

    start_ms: int = Field(ge=0, description="章节起点，单位为毫秒，从零开始")
    title: str = Field(default="", description="原始章节标题；为空时由客户端显示章节序号")
    image_url: Optional[str] = Field(default=None, description="可选的安全章节缩略图地址；当前未提供时为 None")
    preview_only: Optional[bool] = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="仅用于拖动预览的采样点，不参与章节跳转或片段识别。未标识时不输出。",
    )
    image_index: Optional[int] = Field(
        default=None,
        exclude=True,
        description="上游章节图片索引，仅用于服务端构造代理地址，不对外输出",
    )

    @classmethod
    def from_entries(
        cls,
        entries: list[tuple[Any, ...]],
        *,
        units_per_ms: int = 1,
        duration_ms: Optional[int] = None,
    ) -> list["MediaServerChapter"]:
        """
        规范化上游章节，丢弃无效时间和片尾之外的记录，排序并合并相同起点。

        :param entries: 上游章节时间和原始标题对，可附加第三个元素表示章节图片索引
        :param units_per_ms: 每毫秒对应的上游时间单位数，Emby ticks 使用 10000
        :param duration_ms: 当前版本时长；未知时不裁剪结束边界
        :return: 起点严格递增的章节列表，不凭空生成片头章节
        """
        chapters: dict[int, MediaServerChapter] = {}
        for entry in entries:
            raw_start, raw_title = entry[0], entry[1]
            raw_image_index = entry[2] if len(entry) > 2 else None
            if isinstance(raw_start, bool) or not isinstance(raw_start, (int, float)):
                continue
            if (isinstance(raw_start, float) and not _isfinite(raw_start)) or raw_start < 0:
                continue
            start_ms = int(raw_start // units_per_ms)
            if duration_ms and start_ms >= duration_ms:
                continue
            title = raw_title if isinstance(raw_title, str) else ""
            image_index = (
                int(raw_image_index)
                if isinstance(raw_image_index, int) and not isinstance(raw_image_index, bool) and raw_image_index >= 0
                else None
            )
            if start_ms not in chapters or (title and not chapters[start_ms].title):
                chapters[start_ms] = cls(start_ms=start_ms, title=title, image_index=image_index)
        return [chapters[start] for start in sorted(chapters)]


class MediaServerPlaybackLease(BaseModel):
    """
    播放器控制回执，剩余时间应以发起请求时的单调时钟为锚。
    """

    state: Literal["ready", "playing", "paused", "stopped"] = Field(description="会话状态")
    remaining_ms: int = Field(ge=0, description="服务端租约剩余毫秒")
    reason: Optional[str] = Field(default=None, description="可向当前成员展示的停止原因")


class MediaServerPlaybackCommand(BaseModel):
    """
    在线控制操作，与可离线补报的观看进度分开。
    """

    sequence: int = Field(ge=1, description="单调递增控制序号")
    position_ms: int = Field(default=0, ge=0, description="当前播放位置")
    action: Literal["renew", "pause", "resume", "stop"] = Field(description="本次控制操作")


class MediaServerStreamInfo(BaseModel):
    """
    声明原生播放器使用的当前实例媒体流地址和外挂字幕。
    """

    item_id: str = Field(description="已解析的媒体服务器条目标识")
    server: Optional[str] = Field(default=None, description="媒体服务器配置名称；单文件票据省略")
    server_type: Optional[str] = Field(default=None, description="媒体服务器类型标识，例如 emby、jellyfin、plex")
    title: str = Field(description="媒体标题")
    content_url: str = Field(description="当前 MoviePilot 实例的媒体流地址")
    compatible_url: Optional[str] = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Web 播放可选的同源自适应 HLS 地址，绑定本次播放会话和原始版本",
    )
    strm_url: Optional[str] = Field(
        default=None,
        description="STRM 条目解析出的无内嵌凭据 HTTP(S) 客户端直链地址；普通文件或需代理鉴权流时为 None",
    )
    playback_routes: List[MediaServerPlaybackRoute] = Field(
        default_factory=list,
        description="按优先级排序的可选播放路由列表（STRM 直链、局域网/外网直连及 MoviePilot 后台中转兜底）",
    )
    media_type: Literal["video", "audio"] = Field(default="video", description="播放器使用的媒体类型")
    artist: Optional[str] = Field(default=None, description="音乐表演者")
    album: Optional[str] = Field(default=None, description="音乐专辑")
    subtitles: List[MediaServerSubtitleTrack] = Field(default_factory=list, description="同目录或媒体服务器提供的外挂字幕")
    chapters: List[MediaServerChapter] = Field(default_factory=list, description="当前播放版本的章节起点，按毫秒升序；无章节时为空列表")
    lyrics_url: Optional[str] = Field(default=None, description="当前实例的同名 LRC 歌词流地址")
    media_source_id: Optional[str] = Field(default=None, description="本次播放绑定的媒体源标识")
    play_session_id: Optional[str] = Field(default=None, description="本次播放会话唯一标识，用于关联流请求与心跳上报")
    playback_lease: Optional[MediaServerPlaybackLease] = Field(default=None, description="受控播放租约")
    progress_sync_mode: Optional[MediaServerSyncMode] = Field(
        default=None,
        description="当前媒体服务器对该用户的有效进度同步模式：session、userdata、scrobble 或 none",
    )
    resume_position_ms: Optional[int] = Field(default=None, description="服务端记录的断点续播位置（毫秒）")
    completion_position_ms: Optional[int] = Field(
        default=None, exclude_if=lambda value: value is None,
        description="本地视频首次达到此位置时应及时上报进度，单位为毫秒，未知时省略",
    )
    duration_ms: Optional[int] = Field(default=None, description="媒体总时长（毫秒）")
    danmaku_enabled: bool = Field(default=False, description="当前实例是否已启用弹幕代理服务")
    series_name: Optional[str] = Field(default=None, description="所属剧集标题（电视剧/动漫单集）")
    season_number: Optional[int] = Field(default=None, description="季号")
    episode_number: Optional[int] = Field(default=None, description="集号")
    year: Optional[int] = Field(default=None, description="发行或首播年份")
    tmdb_id: Optional[str] = Field(default=None, description="TMDB 标识")
    file_name: Optional[str] = Field(default=None, description="原始文件名（不含敏感目录路径）")
    file_size: Optional[int] = Field(default=None, description="媒体文件字节大小（可选）")


class MediaServerMediaStream(BaseModel):
    """
    媒体服务器单个媒体源中的视频、音频或字幕轨道信息。
    """

    index: Optional[int] = Field(default=None, description="服务端轨道序号")
    type: Literal["video", "audio", "subtitle", "unknown"] = Field(default="unknown", description="轨道类型")
    codec: Optional[str] = Field(default=None, description="轨道编解码格式")
    language: Optional[str] = Field(default=None, description="轨道语言标识")
    title: Optional[str] = Field(default=None, description="原始轨道标题")
    display_title: Optional[str] = Field(default=None, description="适合界面展示的轨道名称")
    is_default: bool = Field(default=False, description="是否为默认轨道")
    is_forced: bool = Field(default=False, description="是否为强制字幕轨道")
    is_external: bool = Field(default=False, description="是否为独立外挂字幕轨道")
    subtitle_id: Optional[str] = Field(default=None, description="可通过本实例字幕代理下载的字幕标识")
    channels: Optional[int] = Field(default=None, description="音频声道数")
    channel_layout: Optional[str] = Field(default=None, description="音频声道布局")
    bitrate: Optional[int] = Field(default=None, description="轨道码率（bps）")
    width: Optional[int] = Field(default=None, description="视频宽度（像素）")
    height: Optional[int] = Field(default=None, description="视频高度（像素）")
    video_range: Optional[str] = Field(default=None, description="视频动态范围，例如 SDR、HDR")
    profile: Optional[str] = Field(default=None, description="轨道编码档位，例如 Main 10、High")
    bit_depth: Optional[int] = Field(default=None, description="视频像素位深，例如 8、10、12")
    frame_rate: Optional[float] = Field(default=None, description="视频平均帧率（fps）")


class MediaServerMediaSource(BaseModel):
    """
    媒体服务器可播放条目的单个文件版本或媒体源信息。
    """

    id: str = Field(description="媒体源标识")
    name: Optional[str] = Field(default=None, description="版本展示名称")
    container: Optional[str] = Field(default=None, description="封装容器格式")
    size: Optional[int] = Field(default=None, description="文件字节大小")
    bitrate: Optional[int] = Field(default=None, description="整体码率（bps）")
    duration_ms: Optional[int] = Field(default=None, description="媒体源时长（毫秒）")
    compatible_source_id: Optional[str] = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="当前原画对应的自适应兼容版本标识，仅在可用时返回",
    )
    direct_stream_source_id: Optional[str] = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="当前原画对应的 fMP4 视频直通版本标识，保留原始视频流以供客户端硬件解码",
    )
    direct_url: Optional[str] = Field(
        default=None,
        description="媒体源为远端 HTTP(S) STRM 时的无凭据直链地址；本地文件源为 None",
    )
    streams: List[MediaServerMediaStream] = Field(default_factory=list, description="包含的视频、音频与字幕轨道")
    chapters: List[MediaServerChapter] = Field(default_factory=list, description="该播放版本单独提供的章节；未提供时为空列表")


class MediaServerPartItem(BaseModel):
    """
    分卷作品中可独立播放的一段，使用自己的条目标识读取流、轨道和播放进度。
    """

    item_id: str = Field(description="该分段自身的媒体服务器条目标识")
    index: int = Field(ge=1, description="从 1 开始的播放顺序，首段为 1")
    name: Optional[str] = Field(default=None, description="服务端提供的分段名称")
    duration_ms: Optional[int] = Field(default=None, description="该分段时长（毫秒）；未提供时为 None")
    path: Optional[str] = Field(default=None, description="服务端提供的分段文件路径；含服务端密钥或内嵌账号密码的远端地址不返回")
    media_source_id: Optional[str] = Field(default=None, description="该分段自身的默认媒体源标识；未提供时由播放接口选择")


class MediaServerPerson(BaseModel):
    """
    媒体服务器条目关联的演职员信息。
    """

    id: Optional[str] = Field(default=None, description="演职员在媒体服务器中的标识")
    name: str = Field(description="演职员姓名")
    role: Optional[str] = Field(default=None, description="饰演角色或职务说明")
    type: Optional[str] = Field(default=None, description="人员类型，例如 Actor、Director")
    image: Optional[str] = Field(default=None, description="已签名的头像图片地址")


MediaServerRatingSource = Literal["imdb", "tmdb", "douban", "bangumi", "rottentomatoes", "community"]


class MediaServerRatingItem(BaseModel):
    """
    媒体服务器返回的单个外部来源评分项。
    """

    source: MediaServerRatingSource = Field(description="评分来源标识")
    value: float = Field(description="评分数值（十分制或百分制）")
    scale: Literal["ten", "percent"] = Field(
        default="ten",
        description="评分量纲：ten 表示十分制（如 7.8），percent 表示百分制（如烂番茄 86%）",
    )


class MediaServerBrowseItem(BaseModel):
    """
    媒体服务器浏览列表、季列表与分集列表共用的轻量媒体卡片模型。
    """

    item_id: str = Field(description="媒体服务器条目标识")
    server: Optional[str] = Field(default=None, description="所属媒体服务器配置名称")
    server_type: Optional[str] = Field(default=None, description="媒体服务器类型")
    item_type: str = Field(default="Movie", description="条目维度：Movie、Series、Season、Episode、MusicAlbum、Audio、Folder")
    media_type: Optional[str] = Field(default=None, description="统一业务媒体类型：电影、电视剧、音乐")
    title: str = Field(description="展示标题")
    original_title: Optional[str] = Field(default=None, description="原始语言标题")
    subtitle: Optional[str] = Field(default=None, description="副标题或补充信息")
    overview: Optional[str] = Field(default=None, description="剧情或条目简介")
    year: Optional[Union[str, int]] = Field(default=None, description="发行或首播年份")
    premiere_date: Optional[str] = Field(default=None, description="首映或首播日期")
    rating: Optional[float] = Field(default=None, description="社区评分（0 至 10）")
    critic_rating: Optional[float] = Field(default=None, description="影评人或烂番茄评分百分比（0 至 100）")
    duration_ms: Optional[int] = Field(default=None, description="时长（毫秒）")
    poster: Optional[str] = Field(default=None, description="已签名的海报主图地址")
    backdrop: Optional[str] = Field(default=None, description="已签名的背景横图地址")
    thumb: Optional[str] = Field(default=None, description="已签名的剧照或缩略图地址")
    series_id: Optional[str] = Field(default=None, description="所属剧集条目标识")
    series_name: Optional[str] = Field(default=None, description="所属剧集标题")
    season_id: Optional[str] = Field(default=None, description="所属季条目标识")
    season_number: Optional[int] = Field(default=None, description="季号")
    episode_number: Optional[int] = Field(default=None, description="集号")
    child_count: Optional[int] = Field(default=None, description="子条目数量，例如季数或集数")
    played: Optional[bool] = Field(default=None, description="当前用户是否已观看完成")
    unplayed_count: Optional[int] = Field(
        default=None, ge=0, description="当前查询用户在该剧集或季内已有且未看的集数；未知时为 None，不表示缺集数"
    )
    played_percentage: Optional[float] = Field(default=None, description="观看进度百分比（0 至 100）")
    resume_position_ms: Optional[int] = Field(default=None, description="续播位置（毫秒）")
    use_cookies: Optional[bool] = Field(default=None, description="图片代理访问是否需要携带服务端 Cookie")
    favorite: Optional[bool] = Field(default=None, description="当前 MoviePilot 用户是否已收藏该条目")


class MediaServerBrowsePage(BaseModel):
    """
    媒体服务器媒体库分页浏览结果。
    """

    items: List[MediaServerBrowseItem] = Field(default_factory=list, description="当前页媒体条目")
    total_count: int = Field(default=0, description="符合筛选条件的总条目数")
    start_index: int = Field(default=0, description="当前页零基起始偏移")
    limit: int = Field(default=30, description="当前页请求上限")
    has_more: bool = Field(default=False, description="是否存在下一页数据")
    next_start_index: Optional[int] = Field(default=None, description="下一页原始偏移")


class MediaServerBrowseIndexQuery(BaseModel):
    """
    名称索引与海报分页共用的媒体库查询条件。

    :ivar server: 媒体服务器配置名称
    :ivar library_id: 可选媒体库标识
    :ivar item_type: 可选条目类型过滤
    :ivar genre: 可选风格过滤
    :ivar year: 可选年份过滤
    :ivar played_filter: 可选观看状态过滤
    :ivar keyword: 可选库内搜索词
    :ivar sort_order: 名称排序方向
    :ivar refresh: 重新计算可能已过期的位置
    """

    model_config = ConfigDict(frozen=True)

    server: str = Field(description="媒体服务器配置名称")
    library_id: Optional[str] = Field(default=None, description="媒体库标识")
    item_type: Optional[str] = Field(default=None, description="条目类型过滤")
    genre: Optional[str] = Field(default=None, description="风格过滤")
    year: Optional[int] = Field(default=None, description="年份过滤")
    played_filter: Optional[str] = Field(default=None, description="已看或未看过滤")
    keyword: Optional[str] = Field(default=None, description="库内搜索词")
    sort_order: Literal["asc", "desc"] = Field(default="asc", description="名称排序方向")
    refresh: bool = Field(default=False, description="重新计算索引位置", exclude=True)


class MediaServerBrowseIndexEntry(BaseModel):
    """
    一个索引字母在名称排序结果中的首个条目。

    :ivar letter: 拼音或拉丁文字首字母，数字及其他归入 #
    :ivar offset: 与海报分页一致的零基位置
    :ivar item_id: 跳转时用于复核位置的媒体条目标识
    """

    letter: str = Field(description="拼音或拉丁文字首字母，数字及其他归入 #")
    offset: int = Field(ge=0, description="与海报分页一致的零基位置")
    item_id: str = Field(description="跳转目标的条目标识")


class MediaServerBrowseIndex(BaseModel):
    """
    当前媒体库整组查询结果中的可跳转索引。

    :ivar entries: 按 #、A–Z 排列，每个分组最多保存一个位置
    """

    entries: list[MediaServerBrowseIndexEntry] = Field(default_factory=list, description="可跳转的索引字母")


class MediaServerFilterOptions(BaseModel):
    """
    媒体服务器指定媒体库可用的筛选与排序选项。
    """

    genres: List[str] = Field(default_factory=list, description="可用风格/类型标签列表")
    years: List[int] = Field(default_factory=list, description="可用年份列表，按降序排列")
    item_types: List[str] = Field(default_factory=list, description="可用媒体维度选项")
    sort_options: List[str] = Field(default_factory=list, description="可用排序键列表")


class MediaServerItemDetail(MediaServerBrowseItem):
    """
    媒体服务器单个条目（电影、剧集、季、集、音乐）的完整详情。
    """

    artist: Optional[str] = Field(default=None, description="音乐表演者或专辑艺人")
    album: Optional[str] = Field(default=None, description="曲目所属专辑")
    disc_number: Optional[int] = Field(default=None, description="所属碟号")
    track_number: Optional[int] = Field(default=None, description="碟内曲目顺序")
    tagline: Optional[str] = Field(default=None, description="标语或副宣传语")
    official_rating: Optional[str] = Field(default=None, description="内容分级，例如 PG-13、TV-MA")
    genres: List[str] = Field(default_factory=list, description="风格与分类标签")
    studios: List[str] = Field(default_factory=list, description="制作公司或发行商")
    people: List[MediaServerPerson] = Field(default_factory=list, description="主要演职员列表")
    media_source: Optional[MediaSource] = Field(default=None, description="关联外部元数据源")
    media_id: Optional[str] = Field(default=None, description="关联外部元数据源标识")
    imdb_id: Optional[str] = Field(default=None, description="IMDb 编号")
    tmdb_id: Optional[str] = Field(default=None, description="TMDB 编号")
    tvdb_id: Optional[str] = Field(default=None, description="TVDB 编号")
    douban_id: Optional[str] = Field(default=None, description="豆瓣编号")
    parent_id: Optional[str] = Field(default=None, description="上级目录或父条目标识")
    season_name: Optional[str] = Field(default=None, description="所属季名称")
    season_count: Optional[int] = Field(default=None, description="剧集总季数")
    episode_count: Optional[int] = Field(default=None, description="剧集或当前季总集数")
    media_sources: List[MediaServerMediaSource] = Field(default_factory=list, description="可播放的多版本及音轨字幕轨道列表")
    part_count: Optional[int] = Field(default=None, ge=1, description="服务端报告的当前条目总分卷数，包含首段；未提供或无效时为 None")
    parts: List[MediaServerPartItem] = Field(
        default_factory=list,
        description="当前条目的完整分卷队列，含首段并按服务端顺序排列；单文件或分卷查询不可用时为空",
    )
    chapters: List[MediaServerChapter] = Field(default_factory=list, description="条目默认播放版本的章节，按起点升序排列")
    ratings: List[MediaServerRatingItem] = Field(default_factory=list, description="媒体服务器返回的多来源评分列表")
    play_url: Optional[str] = Field(default=None, description="媒体服务器网页跳转地址")
    can_play: bool = Field(default=False, description="当前条目是否支持直接发起播放")


class MediaServerProgressReportRequest(BaseModel):
    """
    客户端回传原生播放器播放进度与会话生命周期的请求体。
    """

    item_id: str = Field(description="正在播放的媒体服务器条目标识")
    server: str = Field(description="所属媒体服务器配置名称")
    media_source_id: Optional[str] = Field(default=None, description="当前播放使用的媒体源标识")
    position_ms: int = Field(default=0, ge=0, description="当前播放位置（毫秒）")
    duration_ms: Optional[int] = Field(default=None, ge=0, description="媒体总时长（毫秒）")
    is_paused: bool = Field(default=False, description="当前是否处于暂停状态")
    state: Literal["started", "playing", "paused", "stopped"] = Field(
        default="playing",
        description="回传事件状态：started 起播、playing 播放中、paused 暂停中、stopped 停止",
    )
    event_name: Optional[MediaServerProgressEventName] = Field(
        default=None,
        description="细分播放事件名称，用于驱动 Emby 与 Jellyfin 的实时会话更新",
    )
    play_session_id: Optional[str] = Field(default=None, description="本次播放会话唯一标识")
    client_id: Optional[str] = Field(default=None, description="客户端匿名安装设备标识，用于区分并发播放设备")
    device_name: Optional[str] = Field(default=None, description="客户端设备展示名称，例如 iPhone 16 Pro")
    platform: Optional[Literal["iOS", "Android", "HarmonyOS", "Web"]] = Field(
        default=None,
        description="客户端所属平台标识",
    )
    app_version: Optional[str] = Field(default=None, description="客户端应用版本号")
    play_method: Literal["DirectPlay", "DirectStream", "Transcode"] = Field(
        default="DirectPlay",
        description="媒体流播放方式，默认直放 DirectPlay",
    )
    playback_time_ms: Optional[int] = Field(
        default=None,
        ge=0,
        description="本次播放会话累计真实播放耗时（毫秒），供 Plex 与音乐记录使用",
    )
    audio_stream_index: Optional[int] = Field(default=None, ge=0, description="当前选中的服务端音轨序号")
    subtitle_stream_index: Optional[int] = Field(default=None, ge=-1, description="当前选中的服务端字幕序号，-1 表示关闭")
    seq: Optional[int] = Field(default=None, ge=0, description="同一播放会话内的单调递增事件序号，用于服务端防乱序")


class MediaServerProgressReportResult(BaseModel):
    """
    播放进度与会话上报的执行回执。
    """

    reported: bool = Field(default=False, description="媒体服务器是否成功接收本次进度或状态更新")
    mode: MediaServerProgressReportMode = Field(
        default="unsupported",
        description="本次实际采用的同步模式：session 实时会话、userdata 进度兜底、scrobble 音乐记录或 unsupported",
    )
    play_session_id: Optional[str] = Field(default=None, description="服务端确认的本次播放会话标识")
    needs_account_bind: bool = Field(
        default=False,
        description="是否建议用户在个人设置中绑定或重新绑定媒体服务器账号以启用实时正在播放会话",
    )
    detail: Optional[str] = Field(default=None, description="面向诊断或提示的中文说明")


class MediaServerAccountBinding(BaseModel):
    """
    当前用户与单个媒体服务器实例的账号绑定及同步能力状态，不含任何令牌或密码。
    """

    server: str = Field(description="媒体服务器配置名称")
    server_type: str = Field(description="媒体服务器类型标识，例如 emby、jellyfin、plex")
    sync_mode: MediaServerSyncMode = Field(
        description="当前生效的同步模式：session 实时会话、userdata 仅进度同步、scrobble 音乐记录或 none",
    )
    supports_binding: bool = Field(description="是否支持为当前用户单独绑定媒体服务器账号令牌")
    bound: bool = Field(description="当前用户是否已存在有效的绑定凭据")
    status: MediaServerBindingStatus = Field(
        description="绑定状态：bound 已绑定、invalid 凭据失效、unbound 未绑定、builtin 内置用户态、unsupported 暂不支持",
    )
    remote_username: Optional[str] = Field(default=None, description="已绑定的媒体服务器侧用户名")
    source: Optional[Literal["manual", "auxiliary_auth"]] = Field(
        default=None,
        description="凭据来源：manual 手动绑定，auxiliary_auth 登录辅助认证自动捕获",
    )
    updated_at: Optional[int] = Field(default=None, description="凭据最近更新的 Unix 秒级时间戳")


class MediaServerAccountBindRequest(BaseModel):
    """
    当前用户绑定媒体服务器账号令牌的请求体，密码仅用于一次性换取令牌且不落库。
    """

    server: str = Field(min_length=1, max_length=120, description="目标媒体服务器配置名称")
    username: Optional[str] = Field(default=None, max_length=200, description="媒体服务器登录用户名或邮箱")
    password: Optional[str] = Field(default=None, max_length=200, description="媒体服务器登录密码，仅用于一次性验证换取令牌")
    token: Optional[str] = Field(default=None, max_length=512, description="可选直接访问令牌（主要用于 Plex 用户令牌绑定）")


class MediaServerMusicStreamRequest(BaseModel):
    """
    用标准音乐身份和元数据查找媒体库中的单曲条目。
    """

    media_source: MediaSource = Field(description="音乐元数据来源")
    media_id: str = Field(description="单曲录音的来源 ID")
    title: str = Field(description="单曲标题")
    artists: List[str] = Field(default_factory=list, description="单曲表演者")
    artist: Optional[str] = Field(default=None, description="单曲主表演者")
    album: Optional[str] = Field(default=None, description="所属专辑名称")
    album_artist: Optional[str] = Field(default=None, description="专辑表演者")
    year: Optional[int] = Field(default=None, description="发行年份")
    track_number: Optional[int] = Field(default=None, description="专辑曲序")
    disc_number: Optional[int] = Field(default=None, description="专辑碟号")


class MediaServerFileStreamTicketRequest(BaseModel):
    """
    请求为文件管理器选中的本地媒体文件签发短期播放票据。

    文件对象仍需在端点按当前管理用户的存储范围重新核验。
    """

    file: _SchemaFileItem = Field(description="文件管理器当前选中的本地文件条目")
    media_type: Literal["video", "audio"] = Field(default="video", description="所选文件的媒体类型")


class MediaServerFileStreamTicket(BaseModel):
    """
    返回单个文件的受控播放标识与显示标题。

    标识只代表票据签发时通过权限检查的那一个文件。
    """

    item_id: str = Field(description="不包含服务器路径的短期媒体票据标识")
    title: str = Field(description="供播放器显示的文件标题")
    media_type: Literal["video", "audio"] = Field(default="video", description="所选文件的媒体类型")


class WebhookEventInfo(BaseModel):
    """
    Webhook事件信息。
    """
    event: Optional[str] = Field(default=None, description="媒体服务器发出的事件名称")
    channel: Optional[str] = Field(default=None, description="消息渠道标识")
    server_name: Optional[str] = Field(default=None, description="媒体服务器名称")
    item_type: Optional[str] = Field(default=None, description="类型")
    item_name: Optional[str] = Field(default=None, description="媒体服务器中的条目名称")
    item_id: Optional[str] = Field(default=None, description="媒体项目 ID")
    item_path: Optional[str] = Field(default=None, description="媒体服务器报告的文件路径")
    season_id: Optional[str] = Field(default=None, description="媒体服务器中的季标识")
    episode_id: Optional[str] = Field(default=None, description="媒体服务器中的单集标识")
    media_source: Optional[MediaSource] = Field(default=None, description="媒体数据源")
    media_id: Optional[str] = Field(default=None, description="数据源原生 ID")
    overview: Optional[str] = Field(default=None, description="简介")
    percentage: Optional[float] = Field(default=None, description="播放进度百分比，通常为 0 至 100；来源未提供或无法计算时为 None")
    ip: Optional[str] = Field(default=None, description="播放客户端的地址")
    device_name: Optional[str] = Field(default=None, description="播放设备名称")
    client: Optional[str] = Field(default=None, description="触发事件的客户端名称")
    user_name: Optional[str] = Field(default=None, description="用户名")
    image_url: Optional[str] = Field(default=None, description="展示图片地址")
    item_favorite: Optional[bool] = Field(default=None, description="媒体条目是否已被收藏")
    save_reason: Optional[str] = Field(default=None, description="媒体服务器报告的保存原因")
    item_isvirtual: Optional[bool] = Field(default=None, description="媒体条目是否为虚拟条目")
    media_type: Optional[str] = Field(default=None, description="适用媒体类型")
    json_object: Optional[dict[str, JsonData]] = Field(default_factory=dict, description="媒体服务器的原始事件内容")

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_tmdb_identity(cls, data: Any) -> Any:
        """
        在旧事件输入边界把 tmdb_id 迁移为统一媒体身份。
        """
        if not isinstance(data, dict):
            return data
        if data.get("media_source") is not None or data.get("media_id") is not None:
            migrated = dict(data)
            migrated.pop("tmdb_id", None)
            return migrated
        legacy_tmdb_id = data.get("tmdb_id")
        if legacy_tmdb_id in (None, ""):
            return data
        migrated = dict(data)
        migrated["media_source"] = MediaSource.TMDB
        migrated["media_id"] = str(legacy_tmdb_id)
        migrated.pop("tmdb_id", None)
        return migrated

    @model_validator(mode="after")
    def _validate_media_identity(self) -> "WebhookEventInfo":
        """
        确保 webhook 媒体身份始终完整成对且不接受零值。
        """
        normalized_id = str(self.media_id).strip() if self.media_id is not None else None
        if bool(self.media_source) != bool(normalized_id):
            raise ValueError("media_source 和 media_id 必须同时提供")
        if normalized_id == "0":
            raise ValueError("media_id 不能为 0")
        self.media_id = normalized_id
        return self

    @property
    def tmdb_id(self) -> Optional[str]:
        """
        兼容旧插件读取 TMDB 身份；新事件输出不再包含该字段。
        """
        if self.media_source == MediaSource.TMDB:
            return self.media_id
        return None

    @tmdb_id.setter
    def tmdb_id(self, value: Optional[Union[str, int]]) -> None:
        """
        兼容旧插件写入 TMDB 身份，并同步为统一字段。
        """
        if value in (None, ""):
            if self.media_source == MediaSource.TMDB:
                self.media_source = None
                self.media_id = None
            return
        self.media_source = MediaSource.TMDB
        self.media_id = str(value)


class MediaServerPlayItem(BaseModel):
    """
    媒体服务器可播放项目信息。
    """
    id: Optional[Union[str, int]] = Field(default=None, description="记录标识")
    item_id: Optional[Union[str, int]] = Field(default=None, description="媒体项目 ID")
    server: Optional[str] = Field(default=None, description="媒体服务器配置名称")
    server_id: Optional[str] = Field(default=None, description="媒体服务器 ID")
    title: Optional[str] = Field(default=None, description="标题")
    subtitle: Optional[str] = Field(default=None, description="副标题")
    overview: Optional[str] = Field(default=None, exclude_if=lambda value: value is None, description="剧情或条目简介")
    year: Optional[Union[str, int]] = Field(default=None, description="发行年份")
    type: Optional[str] = Field(default=None, description="类型标识")
    item_type: Optional[str] = Field(default=None, description="媒体服务器条目范围：Movie、Series、Season、Episode 等")
    played: Optional[bool] = Field(default=None, description="当前查询用户是否已看完；未提供或无法确定时为 None")
    unplayed_count: Optional[int] = Field(
        default=None, ge=0, description="当前用户在该剧集或季内已有且未看的集数；未知时为 None，不表示缺集数"
    )
    image: Optional[str] = Field(default=None, description="图片")
    backdrop: Optional[str] = Field(
        default=None, exclude_if=lambda value: value is None, description="横向背景图或剧照地址"
    )
    genres: Optional[List[str]] = Field(
        default=None, exclude_if=lambda value: value is None, description="流派分类标签"
    )
    link: Optional[str] = Field(default=None, description="链接")
    percent: Optional[float] = Field(default=None, description="播放进度百分比")
    BackdropImageTags: Optional[List[str]] = Field(default_factory=list, description="背景图的服务端图片标签")
    server_type: Optional[str] = Field(default=None, description="媒体服务器类型：emby、jellyfin、plex 等")
    use_cookies: Optional[bool] = Field(default=None, description="飞牛的图片需要Cookies")
    favorite: Optional[bool] = Field(default=None, description="当前 MoviePilot 用户是否已收藏该条目")


# 跨端持久化的本地库服务器名，不用于识别外部服务器的品牌。
LOCAL_MEDIA_SERVER = "MoviePilot Local"
