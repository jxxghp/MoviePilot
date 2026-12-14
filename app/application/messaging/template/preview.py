"""
通知模板管理的只读上下文、完整草稿预览和显式试发用例。
"""

import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Optional, Union

from app.application.configuration import get_chain_runtime_config_snapshot
from app.application.history import HistoryQueryService
from app.application.messaging.message import TemplateContextBuilder
from app.application.messaging.template.context import TemplateSnapshot
from app.application.messaging.template.contract import TemplateChannelFormatPort
from app.application.messaging.template.defaults import DEFAULT_TEMPLATES
from app.application.messaging.template.render import TemplateRenderError, render_content
from app.application.subscription.query import SubscriptionQueryService
from app.domain.context import MediaInfo, MusicInfo
from app.domain.html import TelegramRichHtmlError
from app.domain.meta.metamusic import MetaMusic
from app.domain.meta.metavideo import MetaVideo
from app.foundation.size import format_compact_size
from app.schemas.file import FileItem
from app.schemas.history import DownloadHistory, TransferHistory
from app.schemas.message import Message
from app.schemas.notification import (
    NotificationTemplateDefaults,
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
)
from app.schemas.subscribe import Subscribe
from app.schemas.types import ContentType, MediaType, MessageType

# 来源由通知场景固定决定，客户端只展示来源名称。
_SOURCE_LABELS = {
    ContentType.SubscribeAdded: "当前订阅",
    ContentType.SubscribeComplete: "已完成订阅",
    ContentType.DownloadAdded: "下载历史",
    ContentType.OrganizeSuccess: "成功整理历史",
}
_MESSAGE_TYPES = {
    ContentType.SubscribeAdded: MessageType.Subscribe,
    ContentType.SubscribeComplete: MessageType.Subscribe,
    ContentType.DownloadAdded: MessageType.Download,
    ContentType.OrganizeSuccess: MessageType.Organize,
}
# 仅复制语义相同的历史字段，订阅的特效等筛选条件不能覆盖正式构建器的解析结果。
_RECORD_FIELDS = frozenset({
    "title", "name", "year", "type", "season", "description", "category", "poster", "backdrop", "total_tracks",
    "audio_format", "audio_lossless", "bit_depth", "sample_rate", "bitrate",
})


def _object_variables(value: dict[str, Any], path: str) -> list[str]:
    """
    只从已安全投影的记录快照生成属性路径，不遍历业务对象或方法。

    :param value: 已剔除私有与敏感数据的字典
    :param path: 当前对象展示路径
    :return: 可用于编辑器提示的公开属性目录
    """
    result = []
    for name, item in value.items():
        child = f"{path}.{name}"
        if isinstance(item, dict):
            result.extend(_object_variables(item, child))
        elif item is not None:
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
    return sorted(name for name, value in context.items() if value is not None and not isinstance(value, dict)) + sorted(
        path for root, value in context.items() if isinstance(value, dict)
        for path in _object_variables(value, root)
    )


def _safe_value(value: object) -> bool:
    """
    限制预览覆盖值和历史摘要的标量与列表规模，不接受任意对象或嵌套映射。
    """
    if value is None or isinstance(value, (bool, int, float)):
        return True
    if isinstance(value, str):
        return len(value) <= 8192
    return isinstance(value, list) and len(value) <= 100 and all(
        item is None or isinstance(item, (bool, int, float)) or isinstance(item, str) and len(item) <= 1024
        for item in value
    )


def _record_media(data: dict[str, Any], title: str, season: int | None) -> MediaInfo | MusicInfo:
    """
    从记录已保存的媒体摘要构造独立值对象，复用正式上下文的派生规则。

    :param data: 公开记录 DTO 的 JSON 值
    :param title: 记录保存的媒体标题
    :param season: 记录保存或季号文本确定的单季
    :return: 不加载外部元数据的媒体值对象
    """
    if data.get("type") == MediaType.MUSIC.value:
        year = data.get("year")
        fields = {name: data[name] for name in (
            "music_type", "total_tracks", "audio_format", "audio_lossless", "bit_depth", "sample_rate", "bitrate",
        ) if data.get(name) is not None}
        return MusicInfo(
            title=title, year=int(year) if year and str(year).isdecimal() else None,
            media_source=data.get("media_source"), media_id=data.get("media_id"),
            cover_url=data.get("poster") or data.get("image") or data.get("backdrop"), **fields,
        )
    media_type = next((item for item in MediaType if item.value == data.get("type")), None)
    return MediaInfo(
        title=title, year=data.get("year"), season=season, type=media_type,
        media_source=data.get("media_source"), media_id=data.get("media_id"),
        vote_average=data.get("vote") or 0, overview=data.get("description"), category=data.get("category") or "",
        poster_path=data.get("poster"), backdrop_path=data.get("backdrop") or data.get("image"),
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
    media = music[0] if music else _record_media({"type": record.type, "year": record.year}, _record_title(record), None)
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
    item.setdefault("path", path)
    if storage:
        item.setdefault("storage", storage)
    return FileItem.model_validate(item)


def _transfer_context(record: TransferHistory) -> dict[str, Any]:
    """
    从整理清单和源文件项恢复有记录的统计值及公开对象字段。

    :param record: 成功整理历史
    :return: 扁平统计值、源文件清单及已保存的文件项
    """
    item = record.src_fileitem if isinstance(record.src_fileitem, dict) else {}
    facts: dict[str, Any] = {
        "success": record.status, "message": record.errmsg, "transfer_type": record.mode,
        "fileitem": _history_file_item(record.src_fileitem, record.src, record.src_storage),
        "target_item": _history_file_item(record.dest_fileitem, record.dest, record.dest_storage),
    }
    if isinstance(record.files, list) and all(isinstance(path, str) for path in record.files):
        facts["file_list"] = record.files
    if isinstance(record.files, list) and record.files:
        facts["file_count"] = len(record.files)
    elif item.get("type") == "file" or (item.get("type") is None and item.get("size") is not None):
        facts["file_count"] = 1
    context: dict[str, Any] = {}
    if record.mode:
        context["transfer_type"] = record.mode
    if "extension" in item and isinstance(item["extension"], str):
        context["fileExt"] = item["extension"]
    if "file_count" in facts:
        context["file_count"] = facts["file_count"]
    size = item.get("size")
    if type(size) is int and size >= 0:
        facts["total_size"] = size
        context["total_size"] = format_compact_size(size)
    context["__transferinfo__"] = {key: value for key, value in facts.items() if value is not None}
    return context


def _add_download_context(context: dict[str, Any], record: DownloadHistory) -> None:
    """
    从下载摘要恢复站点、种子标题和描述，未记录的种子字段保持缺失。

    :param context: 待合并覆盖值和安全投影的通知上下文
    :param record: 已加载的下载历史
    """
    torrent = {"title": record.torrent_name, "site_name": record.torrent_site}
    if record.torrent_description is not None:
        description = TemplateContextBuilder.torrent_description(record.torrent_description)
        torrent["description"] = context["description"] = description
    context["__torrentinfo__"] = {key: value for key, value in torrent.items() if value is not None}


def _record_context(record: Subscribe | DownloadHistory | TransferHistory) -> dict[str, Any]:
    """
    将记录摘要交给正式构建器派生字段，合并覆盖值后由调用方统一投影。

    :param record: 查询服务返回的公开 DTO；不遍历 ORM、身份或任意模型属性
    :return: 公开扁平变量与可用对象入口，缺失历史字段不从外部补查
    """
    data = record.model_dump(mode="json")
    if isinstance(record, Subscribe):
        # 订阅保存的是格式和音质筛选条件，不能作为媒体的实际音频参数。
        data.pop("audio_format", None)
        data.pop("audio_quality", None)
    title = _record_title(record)
    season_match = re.search(r"S(\d+)", data.get("seasons") or "")
    season = data.get("season")
    if season is None and season_match:
        season = int(season_match.group(1))
    if isinstance(record, TransferHistory):
        data["poster"] = data.get("image")
    elif isinstance(record, DownloadHistory):
        data["category"] = record.media_category
    music = _record_music(record)
    media = music[0] if music else _record_media(data, title, season)
    context = {key: value for key, value in data.items() if key in _RECORD_FIELDS and _safe_value(value)}
    aliases = {
        "site_name": "torrent_site", "torrent_title": "torrent_name",
        "overview": "description", "vote_average": "vote", "download_episodes": "episodes", "err_msg": "errmsg",
    }
    for key, source in aliases.items():
        if data.get(source) is not None and _safe_value(data[source]):
            context[key] = data[source]
    seasons = data.get("seasons") or (f"S{season:02d}" if season is not None else "")
    if seasons:
        context["season_fmt"] = seasons
    if isinstance(record, Subscribe):
        context["msgstr"] = "洗版" if record.best_version else "订阅"
    source_name = _record_source_name(record)
    meta = music[1] if music else (
        MetaVideo(source_name) if source_name and data.get("type") != MediaType.MUSIC.value else None
    )
    if seasons or data.get("episodes"):
        season_prefix = seasons or (meta.season if isinstance(meta, MetaVideo) else "")
        context["season_episode"] = f"{season_prefix}{data.get('episodes') or ''}"
    if music:
        # 快照有完整媒体字段时交给正式构建器派生，避免顶层摘要覆盖专辑标题和简体转换。
        for key in ("title", "name", "year", "type", "poster", "backdrop"):
            context.pop(key, None)
    built = TemplateContextBuilder().build(
        mediainfo=media, meta=meta,
        aggregate_music_album=True, **context,
    )
    if isinstance(record, TransferHistory):
        built.update(_transfer_context(record))
    elif isinstance(record, DownloadHistory):
        _add_download_context(built, record)
    return built


class NotificationTemplatePreviewService:
    """
    通过既有查询服务构造上下文，并共用正式内容生成和渠道格式规则。
    """

    def __init__(
        self,
        *,
        subscriptions: SubscriptionQueryService,
        history: HistoryQueryService,
        send: Callable[[Message], Awaitable[None]],
        formatter: TemplateChannelFormatPort,
    ) -> None:
        """
        注入只读业务查询和由宿主拥有的正式发送入口。

        :param subscriptions: 当前订阅与订阅历史公开查询服务
        :param history: 下载与整理历史公开查询服务
        :param send: 显式测试才调用的实际通知入口
        :param formatter: 正式渠道的无发送正文选择与编码接口
        """
        self._subscriptions = subscriptions
        self._history = history
        self._send = send
        self._formatter = formatter

    @staticmethod
    def describe(scene: ContentType) -> TemplateContextDescription:
        """
        描述代码默认来源，不读取业务记录或执行模板。

        :param scene: 四个既有通知场景之一
        :return: 默认模板、来源和公开变量目录
        """
        return TemplateContextDescription(
            template_type=scene, defaults=NotificationTemplateDefaults.model_validate({
                key: value for key, value in DEFAULT_TEMPLATES[scene.value].items()
                if key in {"title", "text", "rich_message"}
            }),
            source_label=_SOURCE_LABELS[scene], variables=[],
        )

    async def describe_with_default(self, scene: ContentType) -> TemplateContextDescription:
        """
        返回场景描述，并用有界查询选择最近可用记录的列表投影。

        沿用选择器的时间、主键倒序直接取首条，成功整理仅接受成功记录。
        无记录时省略默认选择，不构造样例、不执行渲染或发送。

        :param scene: 四个既有通知场景之一
        :return: 默认模板、固定来源名称、变量目录及可选的真实记录选项
        """
        description = self.describe(scene)
        records, _total = await self._records(scene, page=1, count=1, latest_only=True)
        if records:
            description.default_record = _record_option(records[0])
        return description

    async def options(
        self, scene: ContentType, *, page: int = 1, count: int = 20, media_type: str | None = None,
        query: str | None = None,
    ) -> TemplateContextOptions:
        """
        在数据库端按媒体身份保留最新记录后分页，成功整理只查询成功记录。

        :param scene: 选择器所属通知场景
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

    async def _context(
        self, scene: ContentType, selection: TemplateContextSelection,
    ) -> tuple[TemplateSnapshot, Subscribe | DownloadHistory | TransferHistory | None]:
        """
        校验覆盖值后，从当前场景的固定来源按主键加载记录；不复制投递身份。

        合并覆盖值后复用正式展示投影，来源字段按剩余预算逐项裁剪。

        :param scene: 当前通知场景
        :param selection: 真实记录引用和允许的公开覆盖值
        :return: 合并投影后的展示上下文，以及用于系统图片和详情入口的记录
        :raises ValueError: 记录或覆盖值无效，或合并上下文超过安全限制
        """
        overrides = selection.overrides
        if len(overrides) > 1000 or any(not _safe_value(value) for value in overrides.values()):
            raise ValueError("上下文覆盖值类型不受支持或超过允许规模")
        context: dict[str, Any] = {}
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
            context = _record_context(record)
        if not context and not overrides:
            raise ValueError("请选择真实记录或输入公开上下文覆盖值")
        context.update(overrides)
        return TemplateSnapshot(context, overrides), record

    @staticmethod
    def _system_message(
        scene: ContentType, record: Subscribe | DownloadHistory | TransferHistory | None,
    ) -> Message:
        """
        系统图片和详情入口独立于可编辑变量，不继承所选记录的投递身份。
        """
        config = get_chain_runtime_config_snapshot()
        data = record.model_dump(mode="json") if record is not None else {}
        if scene == ContentType.DownloadAdded:
            link = config.downloading_url
        elif scene == ContentType.OrganizeSuccess:
            link = config.history_url
        elif data.get("type") == "电视剧":
            link = config.television_subscribe_url
        elif data.get("type") == "音乐":
            link = config.music_subscribe_url
        else:
            link = config.movie_subscribe_url
        return Message(
            ctype=scene, mtype=_MESSAGE_TYPES[scene], link=link,
            image=data.get("backdrop") or data.get("image") or data.get("poster"), poster=data.get("poster"),
        )

    async def _render(self, request: TemplatePreviewRequest) -> tuple[TemplatePreviewResponse, Message | None]:
        """
        完整草稿一次渲染；错误不以正式发送回退路径掩盖。

        HTML 富文本及其拒绝后的纯文本回退均不消费普通系统图片。
        最终预览格式为普通图文时，仍展示该分支使用的系统单图。
        """
        snapshot, record = await self._context(request.template_type, request.context)
        context = snapshot.values
        base = self._system_message(request.template_type, record)
        try:
            rendered = render_content(base, request.template, snapshot, validate_draft=True)
            source, rich_message_format, fallback_text = self._formatter.rich_payload(rendered)
            # 无论当前编辑视图如何，完整草稿的富文本编码都必须可用。
            chunks = self._formatter.encode(source, rich_message_format) if source else []
            if source and not chunks:
                raise ValueError("富文本编码后没有可发送分段")
        except TemplateRenderError as error:
            return TemplatePreviewResponse(
                valid=False, empty=True, errors=[error.diagnostic], variables=_variables(context),
                variable_values=context,
            ), None
        except (TelegramRichHtmlError, ValueError, TypeError) as error:
            return TemplatePreviewResponse(
                valid=False, empty=True,
                errors=[TemplateDiagnostic(
                    field="rich_message",
                    message=str(error) if isinstance(error, TelegramRichHtmlError) else "富文本转换失败",
                )],
                variables=_variables(context), variable_values=context,
            ), None
        rich = request.format == "rich" and bool(source)
        response = TemplatePreviewResponse(
            valid=True, empty=False, variables=_variables(context), variable_values=context, encoded_chunks=chunks,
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
