"""
通知模板管理的只读上下文、完整草稿预览和显式试发用例。
"""

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from copy import copy
from datetime import datetime
from typing import Any, Optional, Union, cast

from app.application.classification.reference import (
    EffectiveClassificationSnapshot,
    persisted_classification_snapshot,
    subscription_classification_override,
)
from app.application.configuration import get_chain_runtime_config_snapshot, get_configured_system_config
from app.application.history import HistoryQueryService
from app.application.messaging.message import TemplateContextBuilder, TemplateHelper
from app.application.messaging.template.context import (
    MAX_CONTEXT_ITEMS,
    NotificationFacts,
    TemplateSnapshot,
    check_episode_range,
    format_notification_time,
    media_display_ids,
)
from app.application.messaging.template.contract import TemplateChannelFormatPort
from app.application.messaging.template.defaults import DEFAULT_TEMPLATES
from app.application.messaging.template.plugin import plugin_notice_variables, validate_plugin_template_vars
from app.application.messaging.template.render import TemplateRenderError, render_content, select_template
from app.application.messaging.template.sandbox import is_template_variable
from app.application.subscription.contract import (
    SubscriptionSnapshot,
    build_subscribe_meta,
    resolve_subscribe_media_type,
)
from app.application.subscription.query import SubscriptionQueryService
from app.domain.context import MediaInfo, MusicInfo, TorrentInfo
from app.domain.html import TelegramRichHtmlError
from app.domain.meta.metabase import MetaBase
from app.domain.meta.metamusic import MetaMusic
from app.domain.meta.metavideo import MetaVideo
from app.domain.plugin import plugin_notification_icon_reference
from app.runtime.log import logger
from app.schemas.file import FileItem
from app.schemas.history import DownloadHistory, TransferHistory
from app.schemas.message import Message, PluginNoticeRef, PluginNotificationCatalogEntry, PluginNotificationType
from app.schemas.notification import (
    PLUGIN_TEMPLATE_KEY_PREFIX,
    NotificationTemplate,
    NotificationTemplateDefaults,
    PluginNotificationTypeInfo,
    PluginNotificationTypes,
    PluginNotificationTypesItem,
    TemplateContextDescription,
    TemplateContextOption,
    TemplateContextOptions,
    TemplateContextSelection,
    TemplateDiagnostic,
    TemplatePreviewRequest,
    TemplatePreviewResponse,
    TemplateRenderedMessage,
    TemplateTestRequest,
    TemplateTestResponse,
    parse_notification_template_key,
)
from app.schemas.subscribe import Subscribe
from app.schemas.tmdb import TmdbEpisode
from app.schemas.transfer import TransferInfo
from app.schemas.types import ContentType, MediaType, MessageType, SystemConfigKey

# 来源由通知场景固定决定，客户端只展示来源名称。
_SOURCE_LABELS = {
    ContentType.SubscribeAdded: "当前订阅",
    ContentType.SubscribeComplete: "已完成订阅",
    ContentType.DownloadAdded: "下载历史",
    ContentType.OrganizeSuccess: "成功整理历史",
    ContentType.PluginMessage: "插件通知示例",
}
_MESSAGE_TYPES = {
    ContentType.SubscribeAdded: MessageType.Subscribe,
    ContentType.SubscribeComplete: MessageType.Subscribe,
    ContentType.DownloadAdded: MessageType.Download,
    ContentType.OrganizeSuccess: MessageType.Organize,
}
_Record = Union[Subscribe, DownloadHistory, TransferHistory]
_RecognizeMedia = Callable[[MetaVideo | MetaMusic], Awaitable[MediaInfo | MusicInfo | None]]
_PluginCatalog = Callable[[], Sequence[PluginNotificationCatalogEntry]]
_EPISODE_INTERVAL = re.compile(r"E(\d+)(?:-E(\d+))?")


def _object_variables(value: dict[Union[str, int], Any], path: str) -> list[str]:
    """
    只从已安全投影的记录快照生成属性路径，不遍历业务对象或方法。

    :param value: 已剔除私有与敏感数据的字典
    :param path: 当前对象展示路径
    :return: 可用于编辑器提示的公开属性目录
    """
    result = []
    for name, item in value.items():
        if item is None:
            continue
        # 点号优先读取字典方法，特殊键和整数键必须按原始类型索引。
        if isinstance(name, str) and name.isidentifier() and name not in vars(dict):
            child = f"{path}.{name}"
        else:
            child = f"{path}[{json.dumps(name, ensure_ascii=False)}]"
        if isinstance(item, dict):
            result.extend(_object_variables(item, child))
        else:
            result.append(child)
    return result


# 只把当前已投影上下文中的路径用于编辑器自动补全；空上下文目录即为空。
def _variables(context: Optional[dict[str, Any]] = None) -> list[str]:
    """
    返回当前实际投影的数据和对象字段路径，不维护静态模板变量名单。

    :param context: 当前独立投影后的展示上下文
    :return: 有界标量根路径及已安全化的嵌套属性路径
    """
    if not context:
        return []
    roots: list[str] = []
    paths: list[str] = []
    for name, value in context.items():
        if value is None or not is_template_variable(name):
            continue
        if isinstance(value, dict):
            paths.extend(_object_variables(value, name))
        else:
            roots.append(name)
    roots.sort()
    paths.sort()
    roots.extend(paths)
    return roots


def _safe_value(value: object) -> bool:
    """
    限制预览覆盖值的标量与列表规模，不接受任意对象或嵌套映射。
    """
    if value is None or isinstance(value, (bool, int, float)):
        return True
    if isinstance(value, str):
        return len(value) <= 8192
    return isinstance(value, list) and len(value) <= 100 and all(
        item is None or isinstance(item, (bool, int, float)) or isinstance(item, str) and len(item) <= 1024
        for item in value
    )


def _record_media(record: _Record, season: Optional[int] = None) -> MediaInfo | MusicInfo:
    """
    从记录构造本地媒体摘要，用于候选标签和识别失败时的展示。

    :param record: 订阅、下载或整理记录
    :param season: 记录中的首季，特别篇保留零值
    :return: 不含订阅筛选条件的媒体摘要
    """
    title = _record_title(record)
    poster = record.image if isinstance(record, TransferHistory) else record.poster
    backdrop = record.backdrop if isinstance(record, Subscribe) else record.image
    if record.type == MediaType.MUSIC.value:
        media = MusicInfo(
            title=title, year=int(record.year) if record.year and record.year.isdecimal() else None,
            media_source=record.media_source, media_id=record.media_id,
            cover_url=poster or backdrop, total_tracks=getattr(record, "total_tracks", None),
        )
        if record.music_type:
            media.music_type = record.music_type
        if isinstance(record, TransferHistory):
            media.audio_format = record.audio_format
            media.audio_lossless = record.audio_lossless
            media.bit_depth = record.bit_depth
            media.sample_rate = record.sample_rate
            media.bitrate = record.bitrate
        return media
    return MediaInfo(
        title=title, year=record.year, season=season, type=next((item for item in MediaType if item.value == record.type), None),
        media_source=record.media_source, media_id=record.media_id,
        vote_average=(record.vote or 0) if isinstance(record, Subscribe) else 0,
        overview=record.description if isinstance(record, Subscribe) else None,
        poster_path=poster, backdrop_path=backdrop,
    )


def _record_music(
    record: Union[Subscribe, DownloadHistory, TransferHistory],
) -> Optional[tuple[MusicInfo, Optional[MetaMusic]]]:
    """
    只恢复下载历史中受支持的音乐快照，旧记录或损坏快照继续使用摘要。

    :param record: 已由查询服务提供的公开记录
    :return: 独立音乐值对象与解析结果；快照不可用时为 None，不请求外部元数据
    """
    if not isinstance(record, DownloadHistory) or record.type != MediaType.MUSIC.value:
        return None
    note = record.note if isinstance(record.note, dict) else {}
    snapshot = note.get("music")
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        return None
    media_payload = snapshot.get("media")
    meta_payload = snapshot.get("meta")
    if not isinstance(media_payload, dict):
        return None
    try:
        media = MusicInfo.from_dict(media_payload)
        meta = MetaMusic.from_dict(meta_payload) if isinstance(meta_payload, dict) else None
        return media, meta
    except (ValueError, TypeError, AttributeError):
        return None


def _record_title(record: Union[Subscribe, DownloadHistory, TransferHistory]) -> str:
    """
    读取 DTO 声明的媒体名称，统一选择器和详细上下文的标题来源。

    :param record: 订阅、下载或整理的公开记录
    :return: 保存的媒体标题；旧记录缺失时为空字符串
    """
    return (record.name if isinstance(record, Subscribe) else record.title) or ""


def _record_source_name(record: Union[Subscribe, DownloadHistory, TransferHistory]) -> Optional[str]:
    """
    读取历史摘要的源文件名，供详情及缺少标题的旧历史使用。

    :param record: 查询服务返回的公开记录
    :return: 可用于识别的种子名或文件名
    """
    if isinstance(record, DownloadHistory):
        return record.torrent_name
    if isinstance(record, TransferHistory) and isinstance(record.src_fileitem, dict):
        name = record.src_fileitem.get("name")
        return name if isinstance(name, str) else None
    return None


def _record_option(record: Union[Subscribe, DownloadHistory, TransferHistory]) -> TemplateContextOption:
    """
    仅计算选择器实际展示的字段，兼容缺少媒体标题的旧历史。

    :param record: 数据库分页的公开记录
    :return: 标识、媒体类型及展示标签
    """
    music = _record_music(record)
    media = music[0] if music else _record_media(record)
    label = (
        TemplateContextBuilder().build(mediainfo=media, meta=music[1], aggregate_music_album=True)["title_year"]
        if music else TemplateContextBuilder.media_label(media)
    )
    if not label and isinstance(media, MediaInfo) and (name := _record_source_name(record)):
        meta = MetaVideo(name)
        label = MediaInfo(title=meta.name, year=str(meta.year) if meta.year else None).title_year
    return TemplateContextOption(id=str(record.id), label=label, media_type=record.type)


def _history_file_item(data: object, path: Optional[str], storage: Optional[str]) -> Optional[FileItem]:
    """
    从整理记录还原文件项，让历史和实时文件共用同一套字段排除规则。

    :param data: 历史文件项快照
    :param path: 旧记录单独保存的路径
    :param storage: 历史存储实例标识
    :return: 已保存的文件项，未记录时返回 None
    """
    if not isinstance(data, dict) and not path:
        return None
    item = dict(data) if isinstance(data, dict) else {}
    if not item.get("path"):
        item["path"] = path
    if storage and not item.get("storage"):
        item["storage"] = storage
    return FileItem.model_validate(item)


def _record_transfer(record: TransferHistory) -> TransferInfo:
    """
    用整理清单和文件项补充正式整理结果，缺少统计值时沿用模型默认值。

    :param record: 成功整理历史
    :return: 用于模板预览和试发的整理结果
    """
    transfer = TransferInfo(
        success=record.status, message=record.errmsg, transfer_type=record.mode,
        fileitem=_history_file_item(record.src_fileitem, record.src, record.src_storage),
        target_item=_history_file_item(record.dest_fileitem, record.dest, record.dest_storage),
    )
    item = record.src_fileitem if isinstance(record.src_fileitem, dict) else {}
    size = item.get("size")
    if type(size) is int and size >= 0:
        transfer.total_size = size
    files = record.files
    if isinstance(files, list) and files:
        transfer.file_count = len(files)
        if all(isinstance(path, str) for path in files):
            transfer.file_list = cast(list[str], files)
    elif item.get("type") == "file" or (item.get("type") is None and size is not None):
        transfer.file_count = 1
    return transfer


def _recognition_meta(record: _Record, media: MediaInfo | MusicInfo) -> MetaVideo | MetaMusic | None:
    """
    从明确的媒体身份生成独立的缓存查询参数，识别模块对参数的修改不影响资源解析结果。

    :param record: 提供剧集组或音乐实体类型的记录
    :param media: 本地媒体摘要
    :return: 可按 ID 识别的参数，身份不完整时不进行名称搜索
    """
    if not media.media_source or not media.media_id:
        return None
    if isinstance(media, MusicInfo):
        if record.music_type not in ("recording", "album"):
            return None
        return MetaMusic(title=media.title, year=media.year, media_source=media.media_source,
                         media_id=media.media_id, music_type=record.music_type)
    if media.type not in (MediaType.MOVIE, MediaType.TV):
        return None
    meta = MetaVideo(media.title or "")
    meta.type = media.type
    meta.year = media.year
    meta.begin_season = media.season
    meta.media_source = media.media_source
    meta.media_id = media.media_id
    meta.episode_group = record.episode_group
    return meta


def _merge_media(summary: MediaInfo | MusicInfo, result: MediaInfo | MusicInfo | None) -> MediaInfo | MusicInfo:
    """
    优先使用同一媒体的识别结果，保留记录的季号、实测音频参数和来源缺少的展示值。

    :param summary: 本地记录摘要
    :param result: 按来源和 ID 查询到的媒体，可能由识别缓存共享
    :return: 不修改缓存的本次预览媒体对象
    """
    if not result or result.type != summary.type or (result.media_source, result.media_id) != (
        summary.media_source, summary.media_id,
    ):
        return summary
    media = copy(result)
    media.title = media.title or summary.title
    media.year = media.year or summary.year
    if isinstance(media, MediaInfo) and isinstance(summary, MediaInfo):
        if summary.season is not None:
            media.season = summary.season
        media.overview = media.overview or summary.overview
        media.vote_average = media.vote_average or summary.vote_average
        media.backdrop_path = media.backdrop_path or summary.backdrop_path
        media.poster_path = media.poster_path or summary.poster_path
    elif isinstance(media, MusicInfo) and isinstance(summary, MusicInfo):
        if media.music_type != summary.music_type:
            return summary
        media.cover_url = media.cover_url or summary.cover_url
        media.total_tracks = media.total_tracks or summary.total_tracks
        for name in ("audio_format", "audio_lossless", "bit_depth", "sample_rate", "bitrate"):
            if (value := getattr(summary, name)) is not None:
                setattr(media, name, value)
    return media


def _record_classification(scene: ContentType, record: _Record, media: MediaInfo | MusicInfo) -> None:
    """
    活动订阅按稳定标识解析人工覆盖，已完成业务按记录恢复当时的生效分类。

    :param scene: 区分当前订阅和已完成订阅
    :param record: 带分类标识和兼容路径的公开记录
    :param media: 本次预览独占的媒体副本，缺少分类事实时保留识别推荐
    """
    path = record.category if isinstance(record, TransferHistory) else record.media_category
    if scene == ContentType.SubscribeAdded:
        override = subscription_classification_override(
            category_id=record.media_category_id, path_snapshot=path, media_type=media.type,
        )
        if not override:
            return
        snapshot = EffectiveClassificationSnapshot(
            category_id=override.category_id, category_path=tuple(override.category_path), source=override.source,
        )
    else:
        snapshot = persisted_classification_snapshot(
            category_id=record.media_category_id, category_path=path, rule_id=record.classification_rule_id,
            policy_revision=record.classification_policy_revision, source=record.classification_source,
        )
    snapshot.apply_to(media)


def _subscription_meta(record: Subscribe) -> MetaBase | None:
    """
    按正式订阅的解析规则还原展示元数据。旧记录没有名称或类型无效时只使用媒体摘要。

    :param record: 当前或已完成订阅的公开记录
    :return: 仅由标题、年份、季号和媒体身份生成的元数据
    """
    if not record.name or record.id is None or (record.type and resolve_subscribe_media_type(record.type) is None):
        return None
    return build_subscribe_meta(SubscriptionSnapshot(
        id=record.id, name=record.name, year=record.year, type=record.type, season=record.season,
        media_source=record.media_source, media_id=record.media_id, music_type=record.music_type,
        total_tracks=record.total_tracks,
    ))


def _restore_episodes(meta: MetaVideo, text: str) -> None:
    """
    还原历史中的单集、连续区间和顿号分隔的选集。先累计所有区间的实际长度，再展开离散清单。

    :param meta: 待补充集号的资源解析结果
    :param text: 下载选集或整理集号文本，非标准历史值不覆盖解析结果
    :raises ValueError: 累计集数超出通知上下文限制
    """
    if "、" not in text:
        if match := _EPISODE_INTERVAL.fullmatch(text):
            meta.set_episode([part for part in match.groups() if part])
        return
    if text.count("、") >= MAX_CONTEXT_ITEMS:
        raise ValueError("模板季集区间超过限制")
    ranges = []
    count = 0
    for part in text.split("、"):
        match = _EPISODE_INTERVAL.fullmatch(part)
        if not match:
            return
        start = int(match[1])
        end = int(match[2] or match[1])
        if end < start:
            return
        count += end - start + 1
        if count > MAX_CONTEXT_ITEMS:
            raise ValueError("模板季集区间超过限制")
        ranges.append(range(start, end + 1))
    meta.set_episode_list([number for interval in ranges for number in interval])


def _history_meta(record: DownloadHistory | TransferHistory) -> MetaVideo | None:
    """
    保留文件名解析的资源信息，整理时优先使用实际写入历史的季集编号。

    :param record: 下载或成功整理历史
    :return: 影视资源元数据，下载选集不覆盖资源本身的集数
    """
    if record.type == MediaType.MUSIC.value:
        return None
    source = _record_source_name(record)
    if not record.seasons and not record.episodes and (
        isinstance(record, DownloadHistory) or record.type != MediaType.TV.value
    ):
        return MetaVideo(source) if source else None
    meta = MetaVideo(source or "")
    meta.type = MediaType.TV
    if seasons := re.fullmatch(r"S(\d+)(?:-S(\d+))?", record.seasons or ""):
        meta.set_season([part for part in seasons.groups() if part])
    # 下载历史合并了选集和资源集数，只有种子名无法提供集号时才用记录补齐。
    if record.episodes and (isinstance(record, TransferHistory) or meta.begin_episode is None):
        _restore_episodes(meta, record.episodes)
    return meta


def _record_context(
    scene: ContentType, record: _Record, media: MediaInfo | MusicInfo, meta: MetaBase | None,
    episodes: list[TmdbEpisode] | None = None,
    season_actors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    复用正式构建器派生媒体字段，只补充场景独有的历史事实。

    :param scene: 决定订阅完成后缀的通知场景
    :param record: 已选记录，不将其身份绑定复制到待发送消息
    :param media: 补全后的媒体或本地摘要
    :param meta: 订阅、资源或已保存的音乐元数据
    :param episodes: 整理记录对应季的剧集详情
    :param season_actors: 电视剧当前季演员名单，缺失时回退媒体整体演员
    :return: 供手填值覆盖和统一投影的通知上下文
    """
    _record_classification(scene, record, media)
    builder = TemplateHelper().notification_builder
    if isinstance(record, Subscribe):
        return builder.build(
            scene,
            NotificationFacts(best_version=record.best_version, season_actors=season_actors),
            meta=meta, mediainfo=media, username=record.username,
        )
    if isinstance(record, DownloadHistory):
        torrent = TorrentInfo(
            title=record.torrent_name, site_name=record.torrent_site, description=record.torrent_description,
        )
        facts = NotificationFacts(season_actors=season_actors) if season_actors else None
        return builder.build(
            scene, facts, meta=meta, mediainfo=media, torrentinfo=torrent, username=record.username,
            current_time=record.date, download_episodes=record.episodes,
        )
    return builder.build(
        scene, NotificationFacts(season_actors=season_actors),
        meta=meta, mediainfo=media, transferinfo=_record_transfer(record), episodes_info=episodes, current_time=record.date,
    )


def _usable_sample(plugin_id: str, item: PluginNotificationType) -> bool:
    """
    跳过变量不符合插件模板变量规则的示例，避免单个插件的错误声明影响预览接口。
    """
    if item.sample is None:
        return True
    try:
        validate_plugin_template_vars(item.sample.variables)
    except ValueError as error:
        logger.warning(f"插件 {plugin_id} 的通知类型 {item.type} 示例变量不合法，已跳过：{error}")
        return False
    return True


class NotificationTemplatePreviewService:
    """
    通过既有查询服务构造上下文，并共用正式内容生成和渠道格式规则。
    """

    def __init__(
        self,
        *,
        subscriptions: SubscriptionQueryService,
        history: HistoryQueryService,
        recognize: _RecognizeMedia,
        season_episodes: Callable[[int, int, str | None], Awaitable[list[TmdbEpisode]]],
        send: Callable[[Message], Awaitable[None]],
        formatter: TemplateChannelFormatPort,
        season_detail: Callable[[int, int], Awaitable[dict[str, Any]]] | None = None,
        plugin_catalog: _PluginCatalog | None = None,
    ) -> None:
        """
        注入只读业务查询和由宿主拥有的正式发送入口。

        :param subscriptions: 当前订阅与订阅历史公开查询服务
        :param history: 下载与整理历史公开查询服务
        :param recognize: 按选中记录的媒体身份查询详情，复用识别缓存
        :param season_episodes: 按 TMDB 标识、季号和剧集组读取整理通知的剧集详情
        :param send: 显式测试才调用的实际通知入口
        :param formatter: 正式渠道的无发送正文选择与编码接口
        :param season_detail: 可选按 TMDB 标识和季号读取当季详情字典的异步入口
        :param plugin_catalog: 读取已加载插件通知类型声明的只读入口；缺省时没有插件示例
        """
        self._subscriptions = subscriptions
        self._history = history
        self._recognize = recognize
        self._season_episodes = season_episodes
        self._send = send
        self._formatter = formatter
        self._season_detail = season_detail
        self._plugin_catalog = plugin_catalog

    @staticmethod
    def describe(template_key: str) -> TemplateContextDescription:
        """
        描述代码默认来源，不读取业务记录或执行模板。

        :param template_key: 通知场景或 ``pluginMessage:<插件ID>`` 插件覆盖
        :return: 默认模板、来源和公开变量目录
        :raises ValueError: 模板键无效
        """
        scene, _plugin_id = parse_notification_template_key(template_key)
        return TemplateContextDescription(
            template_type=template_key, defaults=NotificationTemplateDefaults.model_validate({
                key: value for key, value in DEFAULT_TEMPLATES[scene.value].items()
                if key in {"title", "text", "rich_message"}
            }),
            source_label=_SOURCE_LABELS[scene], variables=[],
        )

    async def describe_with_default(self, template_key: str) -> TemplateContextDescription:
        """
        返回场景描述，并用有界查询选择最近可用记录的列表投影。

        沿用选择器的时间、主键倒序直接取首条，成功整理仅接受成功记录；插件通知取第一个示例。
        无记录时省略默认选择，不构造样例、不执行渲染或发送。

        :param template_key: 通知场景或 ``pluginMessage:<插件ID>`` 插件覆盖
        :return: 默认模板、固定来源名称、变量目录及可选的真实记录选项
        :raises ValueError: 模板键无效
        """
        description = self.describe(template_key)
        scene, plugin_id = parse_notification_template_key(template_key)
        if scene == ContentType.PluginMessage:
            samples = self._plugin_samples(plugin_id)
            if samples:
                description.default_record = samples[0][0]
            return description
        records, _total = await self._records(scene, page=1, count=1, latest_only=True)
        if records:
            description.default_record = _record_option(records[0])
        return description

    def plugin_types(self, templates: object) -> PluginNotificationTypes:
        """
        列出声明了通知类型的源插件，并标出已保存的覆盖和找不到插件的覆盖。

        :param templates: 已保存的通知模板配置
        :return: 插件目录及孤立覆盖的插件 ID
        """
        entries = self._plugin_catalog() if self._plugin_catalog else []
        configured = {
            key[len(PLUGIN_TEMPLATE_KEY_PREFIX):] for key in templates if key.startswith(PLUGIN_TEMPLATE_KEY_PREFIX)
        } if isinstance(templates, dict) else set()
        return PluginNotificationTypes(
            plugins=[
                PluginNotificationTypesItem(
                    plugin_id=entry.plugin_id, plugin_name=entry.plugin_name, plugin_icon=entry.plugin_icon,
                    types=[
                        PluginNotificationTypeInfo(type=item.type, name=item.name, description=item.description)
                        for item in entry.types
                    ],
                    configured=entry.plugin_id in configured,
                )
                for entry in entries
            ],
            orphans=sorted(configured - {entry.plugin_id for entry in entries}),
        )

    def _plugin_samples(
        self, plugin_id: Optional[str],
    ) -> list[tuple[TemplateContextOption, PluginNotificationCatalogEntry, PluginNotificationType]]:
        """
        展开插件声明的通知类型为示例选项；指定插件时只列该插件。

        :param plugin_id: 插件覆盖的源插件 ID；为空时列出全部插件
        :return: 示例选项及其所属插件和类型声明，不含变量不合法的示例
        """
        entries = self._plugin_catalog() if self._plugin_catalog else []
        return [
            (TemplateContextOption(
                id=f"{entry.plugin_id}:{item.type}", label=f"{entry.plugin_name} · {item.name}",
            ), entry, item)
            for entry in entries if plugin_id is None or entry.plugin_id == plugin_id
            for item in entry.types
            if _usable_sample(entry.plugin_id, item)
        ]

    async def options(
        self, template_key: str, *, page: int = 1, count: int = 20, media_type: str | None = None,
        query: str | None = None,
    ) -> TemplateContextOptions:
        """
        在数据库端按媒体身份保留最新记录后分页，成功整理只查询成功记录。

        插件通知列出插件声明的示例，按名称字面检索，不使用媒体类型筛选。

        :param template_key: 选择器所属通知场景或 ``pluginMessage:<插件ID>`` 插件覆盖
        :param page: 页码，从一开始
        :param count: 每页条数，最多一百
        :param media_type: 四种来源共用的媒体类型筛选；省略表示全部
        :param query: 标题或下载种子名的字面包含检索，不解释路径及通配符
        :return: 最小公开投影及同一查询范围总数
        """
        if page < 1 or not 1 <= count <= 100 or media_type not in {None, "电影", "电视剧", "音乐"}:
            raise ValueError("上下文分页或媒体类型无效")
        keyword = (query or "").strip()
        if len(keyword) > 100:
            raise ValueError("检索关键词超过允许长度")
        scene, plugin_id = parse_notification_template_key(template_key)
        if scene == ContentType.PluginMessage:
            matched = [option for option, _entry, _item in self._plugin_samples(plugin_id) if keyword in option.label]
            return TemplateContextOptions(
                items=matched[(page - 1) * count:page * count], page=page, count=count, total=len(matched),
            )
        records, total = await self._records(
            scene, page=page, count=count, media_type=media_type, keyword=keyword or None,
        )
        return TemplateContextOptions(
            items=[_record_option(record) for record in records], page=page, count=count, total=total,
        )

    async def _records(
        self, scene: ContentType, *, page: int, count: int,
        media_type: str | None = None, keyword: str | None = None,
        latest_only: bool = False,
    ) -> tuple[Sequence[Subscribe | DownloadHistory | TransferHistory], int]:
        """
        为默认选择和分页列表读取同一来源的最新媒体记录。

        :param scene: 决定业务来源的通知场景
        :param page: 从一开始的页码
        :param count: 本页记录上限
        :param media_type: 可选媒体类型，省略表示全部
        :param keyword: 已校验的字面包含检索词
        :param latest_only: 仅查询最新一条，结果总数为零或一
        :return: 按业务时间和主键倒序的去重记录及同范围总数
        """
        if scene in {ContentType.SubscribeAdded, ContentType.SubscribeComplete}:
            return await self._subscriptions.list_template_records(
                completed=scene == ContentType.SubscribeComplete,
                page=page, count=count, media_type=media_type, keyword=keyword, latest_only=latest_only,
            )
        return await self._history.list_template_records(
            transfer=scene == ContentType.OrganizeSuccess,
            page=page, count=count, media_type=media_type, keyword=keyword, latest_only=latest_only,
        )

    async def _selected_context(self, scene: ContentType, record: _Record) -> tuple[dict[str, Any], Optional[str]]:
        """
        只对已选记录补查媒体。完整音乐快照优先，旧记录和不可识别的媒体保留本地展示。

        :param scene: 当前通知场景
        :param record: 当前场景已按主键读取的记录
        :return: 尚未应用手动覆盖值的上下文和匹配媒体的优先通知图片
        """
        if music := _record_music(record):
            return _record_context(scene, record, *music), None
        meta: MetaBase | None
        if isinstance(record, Subscribe):
            meta = _subscription_meta(record)
            season = record.season
        else:
            meta = _history_meta(record)
            season = meta.begin_season if meta else None
        if meta is not None:
            check_episode_range(meta)
        media = _record_media(record, season)
        query = _recognition_meta(record, media)
        image = None
        if query is not None:
            result = await self._recognize(query)
            merged = _merge_media(media, result)
            if merged is not media and result is not None:
                # 系统图片优先使用识别结果的海报，模板背景图仍可单独回退到记录。
                image = result.get_message_image()
            media = merged
        episodes = None
        if isinstance(record, TransferHistory) and isinstance(media, MediaInfo) and media.type == MediaType.TV:
            tmdb_id = media_display_ids(media)["tmdb_id"]
            if tmdb_id:
                # 与正式整理一致，季号未知时使用第一季，特别篇保留第零季。
                number = media.season if media.season is not None else 1
                episodes = await self._season_episodes(tmdb_id, number, record.episode_group or media.episode_group)
        season_actors = None
        if self._season_detail is not None:
            season_target = TemplateContextBuilder.resolve_tv_season_target(
                meta,
                media,
                default_season=1 if isinstance(record, TransferHistory) else None,
            )
            if season_target is not None:
                detail = await self._season_detail(*season_target)
                season_actors = TemplateContextBuilder.extract_season_cast(detail) or None
        return _record_context(scene, record, media, meta, episodes, season_actors), image

    async def _context(
        self, template_key: str, selection: TemplateContextSelection,
    ) -> tuple[TemplateSnapshot, Message]:
        """
        校验覆盖值后，从当前场景的固定来源按主键加载记录；不复制投递身份。

        合并覆盖值后生成有界变量目录，渲染按每个字段实际需要的根变量检查规模。

        :param template_key: 当前通知场景或 ``pluginMessage:<插件ID>`` 插件覆盖
        :param selection: 真实记录引用和允许的公开覆盖值
        :return: 合并投影后的展示上下文，以及不受手填值影响的系统消息
        :raises ValueError: 记录或覆盖值无效，或合并上下文超过安全限制
        """
        overrides = selection.overrides
        if len(overrides) > 1000 or any(not _safe_value(value) for value in overrides.values()):
            raise ValueError("上下文覆盖值类型不受支持或超过允许规模")
        scene, plugin_id = parse_notification_template_key(template_key)
        if scene == ContentType.PluginMessage:
            plugin_context, plugin_base = await self._plugin_context(plugin_id, selection.record_id)
            plugin_context.update(overrides)
            return TemplateSnapshot(plugin_context, overrides), plugin_base
        context: dict[str, Any] = {}
        image = None
        record: Subscribe | DownloadHistory | TransferHistory | None = None
        if selection.record_id is not None:
            try:
                record_id = int(selection.record_id)
            except (ValueError, TypeError) as error:
                raise ValueError("上下文记录主键无效") from error
            if record_id < 1:
                raise ValueError("上下文记录主键无效")
            if scene == ContentType.SubscribeAdded:
                record = await self._subscriptions.get_public(record_id)
            elif scene == ContentType.SubscribeComplete:
                record = await self._subscriptions.get_history_public(record_id)
            elif scene == ContentType.DownloadAdded:
                record = await self._history.get_download(record_id)
            else:
                record = await self._history.get_transfer(record_id)
                if isinstance(record, TransferHistory) and not record.status:
                    record = None
            if record is None:
                raise ValueError("上下文记录不存在，请重新选择")
            context, image = await self._selected_context(scene, record)
        if not context and not overrides:
            raise ValueError("请选择真实记录或输入公开上下文覆盖值")
        base = self._system_message(scene, record, context.get("__mediainfo__"), image)
        context.update(overrides)
        return TemplateSnapshot(context, overrides), base

    async def _plugin_context(
        self, plugin_id: Optional[str], record_id: Optional[str | int],
    ) -> tuple[dict[str, Any], Message]:
        """
        按插件示例构造与正式发送相同的 ``notice`` 和插件变量，声明媒体场景时叠加该场景最近一条记录。

        未选择示例时只提供空的 ``notice``，供手填覆盖值预览。

        :param plugin_id: 插件覆盖的源插件 ID；为空时可选择任意插件的示例
        :param record_id: ``<插件ID>:<通知类型>`` 示例标识
        :return: 尚未应用手填覆盖值的上下文和示例消息
        :raises ValueError: 示例不存在或示例变量不合法
        """
        builder = TemplateHelper().notification_builder
        current_time = format_notification_time(datetime.now())
        if record_id is None:
            base = Message(ctype=ContentType.PluginMessage, mtype=MessageType.Plugin)
            context = builder.build(
                ContentType.PluginMessage, None, current_time=current_time, notice=plugin_notice_variables(base),
            )
            return context, base
        matched = [(entry, item) for option, entry, item in self._plugin_samples(plugin_id) if option.id == str(record_id)]
        if not matched:
            raise ValueError("插件通知示例不存在，请重新选择")
        entry, item = matched[0]
        sample = item.sample
        media: dict[str, Any] = {}
        borrowed_image: Optional[str] = None
        borrowed_record: _Record | None = None
        if sample and sample.media_scene:
            records, _total = await self._records(sample.media_scene, page=1, count=1, latest_only=True)
            if records:
                borrowed_record = records[0]
                record_context, borrowed_image = await self._selected_context(sample.media_scene, borrowed_record)
                # 正式发送只有插件传入的元数据和媒体信息，借用场景的站点、季集等专属变量不进入预览。
                media = {"meta": record_context.get("__meta__"), "mediainfo": record_context.get("__mediainfo__")}
        mediainfo = media.get("mediainfo")
        sample_image = sample.image if sample else None
        if not sample_image and borrowed_record is not None:
            sample_image = borrowed_image or (
                mediainfo.get_message_image() if isinstance(mediainfo, (MediaInfo, MusicInfo)) else None
            )
            if isinstance(borrowed_record, DownloadHistory):
                sample_image = sample_image or borrowed_record.image or borrowed_record.poster
        base = Message(
            ctype=ContentType.PluginMessage, mtype=MessageType.Plugin,
            title=sample.title if sample else item.name,
            text=sample.text if sample else item.description,
            image=sample_image or None,
            poster=mediainfo.get_poster_image() or None if isinstance(mediainfo, (MediaInfo, MusicInfo)) else None,
            icon=plugin_notification_icon_reference(entry.plugin_icon),
            rich_content=sample.content if sample else None,
            plugin_notice=PluginNoticeRef(
                plugin_id=entry.plugin_id, instance_id=entry.plugin_id, plugin_name=entry.plugin_name, type=item.type,
            ),
        )
        variables = validate_plugin_template_vars(sample.variables) if sample else {}
        context = builder.build(
            ContentType.PluginMessage, None,
            **{**media, **variables, "current_time": current_time, "notice": plugin_notice_variables(base)},
        )
        return context, base

    @staticmethod
    def _system_message(
        scene: ContentType, record: _Record | None, media: MediaInfo | MusicInfo | None, image: Optional[str],
    ) -> Message:
        """
        系统图片和详情入口独立于可编辑变量，不继承所选记录的投递身份。
        """
        config = get_chain_runtime_config_snapshot()
        if scene == ContentType.DownloadAdded:
            link = config.downloading_url
        elif scene == ContentType.OrganizeSuccess:
            link = config.history_url
        elif record and record.type == MediaType.TV.value:
            link = config.television_subscribe_url
        elif record and record.type == MediaType.MUSIC.value:
            link = config.music_subscribe_url
        else:
            link = config.movie_subscribe_url
        image = image or (media.get_message_image() if media else None)
        poster = media.get_poster_image() if media else None
        if isinstance(record, DownloadHistory):
            # 旧音乐快照可能没有封面，仍可使用下载历史中单独保存的图片。
            image = image or record.image or record.poster
            poster = poster or record.poster
        return Message(ctype=scene, mtype=_MESSAGE_TYPES[scene], link=link, image=image or None, poster=poster or None)

    async def _render(self, request: TemplatePreviewRequest) -> tuple[TemplatePreviewResponse, Message | None]:
        """
        完整草稿一次渲染；错误不以正式发送回退路径掩盖。

        HTML 富文本及其拒绝后的纯文本回退均不消费普通系统图片。
        最终预览格式为普通图文时，仍展示该分支使用的系统单图。
        """
        snapshot, base = await self._context(request.template_type, request.context)
        context = snapshot.values
        try:
            template = self._effective_template(request.template_type, request.template)
            rendered = render_content(base, template, snapshot, validate_draft=True)
            source, rich_message_format, fallback_text = self._formatter.rich_payload(rendered)
            # 无论当前编辑视图如何，完整草稿的富文本编码都必须可用。
            chunks = self._formatter.encode(source, rich_message_format) if source else []
            if source and not chunks:
                raise ValueError("富文本编码后没有可发送分段")
        except TemplateRenderError as error:
            return TemplatePreviewResponse(
                valid=False, empty=True, errors=[error.diagnostic], variables=_variables(context),
                variable_values=snapshot.response_values(),
            ), None
        except (TelegramRichHtmlError, ValueError, TypeError) as error:
            return TemplatePreviewResponse(
                valid=False, empty=True,
                errors=[TemplateDiagnostic(
                    field="rich_message",
                    message=str(error) if isinstance(error, TelegramRichHtmlError) else "富文本转换失败",
                )],
                variables=_variables(context), variable_values=snapshot.response_values(),
            ), None
        rich = request.format == "rich" and bool(source)
        response = TemplatePreviewResponse(
            valid=True, empty=False, variables=_variables(context), variable_values=snapshot.response_values(),
            encoded_chunks=chunks,
            fallback_reason="当前内容没有富文本，采用普通标题和正文" if request.format == "rich" and not rich else None,
            message=TemplateRenderedMessage(
                format="rich" if rich else "plain", title=rendered.title, text=rendered.text,
                html=source if rich else None,
                fallback_text=fallback_text if rich else None,
                # 图片随最终普通图文分支展示，不由富文本源格式决定。
                image=rendered.image if not rich else None,
            ),
        )
        return response, rendered

    @staticmethod
    def _effective_template(template_key: str, draft: NotificationTemplate) -> NotificationTemplate:
        """
        插件覆盖草稿与已保存的通用插件模板逐字段合并，其他键直接使用草稿。

        :param template_key: 当前编辑的模板键
        :param draft: 尚未保存的三字段草稿
        :return: 与正式发送合并规则一致的定制
        :raises TemplateRenderError: 已保存的通用插件模板不符合模板模型
        """
        _scene, plugin_id = parse_notification_template_key(template_key)
        if plugin_id is None:
            return draft
        saved = get_configured_system_config().get(SystemConfigKey.NotificationTemplates)
        try:
            common = select_template(saved if isinstance(saved, dict) else {}, ContentType.PluginMessage)
        except ValueError as error:
            raise TemplateRenderError(TemplateDiagnostic(
                field="text", message="已保存的通用插件通知模板无效，请先修正",
            )) from error
        return NotificationTemplate.model_validate({
            **common.model_dump(exclude_unset=True), **draft.model_dump(exclude_unset=True),
        })

    async def preview(self, request: TemplatePreviewRequest) -> TemplatePreviewResponse:
        """
        预览完整草稿；没有保存、入队或平台发送副作用。

        :param request: 完整草稿与临时上下文
        :return: 权威校验结果和当前格式实际输出
        """
        response, _ = await self._render(request)
        return response

    async def test(self, request: TemplateTestRequest) -> TemplateTestResponse:
        """
        重新渲染当前草稿，并在有效时调用正式通知入口。

        :param request: 管理员显式提交的全部渠道测试请求
        :return: 已受理标识及校验结果；不声称渠道全部送达
        """
        response, rendered = await self._render(request)
        if rendered is None:
            return TemplateTestResponse(accepted=False, preview=response)
        await self._send(rendered)
        return TemplateTestResponse(accepted=True, preview=response)
