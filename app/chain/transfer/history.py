"""
手动和远程整理历史入口及结果消息。
"""

import re
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any, List, Literal, Optional, Tuple, Union, cast

from app.application.audio import use_music_cue
from app.application.messaging.template.context import NotificationFacts, check_episode_range
from app.application.transfer.models import TransferTask
from app.application.transfer.notifications import (
    TransferSuccessNotification,
    build_transfer_success_group_key,
)
from app.chain.media import MediaChain
from app.chain.transfer.contract import _TransferOwnerBase
from app.domain.context import MediaInfo, MusicAlbumInfo, MusicInfo
from app.domain.meta.metabase import MetaBase
from app.foundation import size as size_tools
from app.runtime.log import logger
from app.runtime.loop import main_loop_registry
from app.schemas.file import FileItem, FileURI
from app.schemas.message import Message
from app.schemas.tmdb import TmdbEpisode
from app.schemas.transfer import EpisodeFormat, TransferInfo
from app.schemas.types import (
    MUSIC_ENTITY_ALBUM,
    ContentType,
    MediaSource,
    MediaType,
    MessageType,
    NotificationChannel,
)


def _manual_music_options_error(
        files: list[FileItem], *, mtype: Optional[MediaType], music_type: Optional[str], media_id: Optional[str],
        preview: Optional[bool], track_match: str, target_path: Optional[Path],
) -> Optional[str]:
    """
    校验旧链调用方的音乐选项，避免绕过 HTTP Schema 后静默使用无效选择。
    """
    if track_match == "strict" and target_path is None:
        return None
    if mtype not in (None, MediaType.MUSIC):
        return "音乐手动整理选项不能用于影视整理"
    if target_path is not None and (not target_path.is_absolute() or ".." in target_path.parts):
        return "音乐最终目录必须为不含上级跳转的绝对路径"
    if track_match not in {"strict", "ignore_duration", "sequential"}:
        return "不支持的音乐曲目对齐方式"
    if track_match != "strict":
        if music_type != MUSIC_ENTITY_ALBUM or (not preview and not media_id):
            return "请先选择音乐专辑，再调整曲目对齐方式"
        if any(item.storage != "local" for item in files):
            return "调整曲目对齐方式需要读取本地音频，请先将所选音乐下载到本地"
    return None


def _recognize_manual_media(
    *,
    media_source: MediaSource,
    media_id: str,
    mtype: Optional[MediaType],
    music_type: Optional[str],
    episode_group: Optional[str],
    music_release_regions: Optional[list[str]],
    music_release_scripts: Optional[list[str]],
    musicbrainz_release_id: Optional[str] = None,
) -> Optional[Union[MediaInfo, MusicInfo, MusicAlbumInfo]]:
    """
    识别手动指定的媒体，并为音乐专辑保留完整曲目表。
    """
    if mtype == MediaType.MUSIC and music_type == MUSIC_ENTITY_ALBUM:
        album = MediaChain().get_music_album(
            media_source=media_source,
            media_id=media_id,
            music_release_regions=music_release_regions,
            music_release_scripts=music_release_scripts,
            **({"musicbrainz_release_id": musicbrainz_release_id} if musicbrainz_release_id is not None else {}),
        )
        return album
    return MediaChain().recognize_media(
        media_source=media_source,
        media_id=media_id,
        music_type=music_type,
        mtype=mtype,
        episode_group=episode_group,
    )


def _content_file_locations(content_path: Path, name: str) -> List[Path]:
    """
    推算下载器任务里一个文件在 MP 侧的位置，供移动整理后判断任务里还有没有未整理的文件。

    多文件任务的文件都在内容路径（MP 侧映射后的路径）之下，下载器文件名有两种相对基准：rTorrent 和 qBittorrent
    不建子目录的任务相对内容路径本身；qBittorrent、Transmission 相对保存目录，多出一级顶层目录。这级目录名是下载器
    侧的名字，路径映射整体替换了内容路径（例如映射成另一个目录名）时与 MP 侧的目录名不同，按保存目录拼就会找错位置，
    把还没整理的文件（例如整理期间追加并下完的新集）当成不存在，连同任务一起删掉。前缀映射只会替换内容路径本身或它的
    上级目录，所以按"内容路径 + 文件名"与"内容路径 + 去掉顶层目录的文件名"两处查即可，不按目录名猜是哪一种。
    多出的位置只会让任务被保留，不会多删。单文件任务的内容路径就是文件本身，由调用方另行检查。

    :param content_path: 任务内容路径（MP 侧）
    :param name: 下载器返回的文件名（相对路径）
    :return: 可能的位置
    """
    parts = PurePosixPath(name.replace("\\", "/")).parts
    locations = [content_path.joinpath(*parts)]
    if len(parts) > 1:
        locations.append(content_path.joinpath(*parts[1:]))
    return locations


class TransferHistoryOwner(_TransferOwnerBase):
    """
    唯一持有手动历史、重整命令和通知公开入口。
    """

    def _run_manual_transfer_request(
            self,
            transfer_kwargs: dict[str, Any],
            selected_fileitems: Optional[list[FileItem]],
            report_results: bool = False,
            skip_success: bool = False,
            music_cue_enable: Optional[bool] = None,
    ) -> Tuple[bool, Union[str, dict[str, Any]]]:
        """
        隔离本次 CUE 策略，批次与普通请求均保持既有整理入口兼容。
        """
        with use_music_cue(music_cue_enable):
            if (selected_fileitems is not None or report_results or skip_success
                    or "music_track_match" in transfer_kwargs or "music_target_path" in transfer_kwargs):
                return cast(
                    Tuple[bool, Union[str, dict[str, Any]]],
                    self._execute_transfer(
                        **transfer_kwargs,
                        selected_fileitems=selected_fileitems,
                        report_results=report_results,
                        skip_success=skip_success,
                    ),
                )
            return cast(
                Tuple[bool, Union[str, dict[str, Any]]],
                self.do_transfer(**transfer_kwargs),
            )

    def remote_transfer(
            self,
            arg_str: str,
            channel: NotificationChannel,
            userid: Optional[Union[str, int]] = None,
            source: Optional[str] = None,
    ) -> None:
        """
        远程重新整理，参数为历史记录 ID，或媒体来源、原生 ID 与类型。
        """
        from app.runtime.errors import public_error_message

        def args_error() -> None:
            """
            向原交互入口提示整理历史参数无效，不发起新的整理操作。
            """
            self.post_message(
                Message(
                    channel=channel,
                    source=source,
                    title="请输入正确的命令格式：/redo [id] 或 "
                          "/redo [id] [media_source]|[media_id]|[类型]，"
                          "[id] 为整理记录编号",
                    userid=userid,
                    save_history=False,
                )
            )

        if not arg_str:
            args_error()
            return
        arg_strs = str(arg_str).split()
        if len(arg_strs) not in (1, 2):
            args_error()
            return
        logid = arg_strs[0]
        if not logid.isdigit():
            args_error()
            return
        if len(arg_strs) == 1:
            state, errmsg = self.redo_transfer_history(int(logid))
            if not state:
                self.post_message(
                    Message(
                        channel=channel,
                        title="手动整理失败",
                        source=source,
                        text=public_error_message(errmsg, context="transfer"),
                        userid=userid,
                        link=self.runtime_config.history_url,
                        save_history=False,
                    )
                )
            return
        # 显式媒体身份固定为来源、原生 ID 和媒体类型三个字段。
        id_strs = arg_strs[1].split("|")
        if len(id_strs) != 3:
            args_error()
            return
        media_source, media_id, type_str = id_strs
        try:
            normalized_source = MediaSource(media_source)
        except ValueError:
            args_error()
            return
        if not type_str or type_str not in [
            MediaType.MOVIE.value,
            MediaType.TV.value,
            MediaType.MUSIC.value,
        ]:
            args_error()
            return
        state, errmsg = self._re_transfer(
            logid=int(logid),
            mtype=MediaType(type_str),
            media_source=normalized_source,
            media_id=media_id,
        )
        if not state:
            self.post_message(
                Message(
                    channel=channel,
                    title="手动整理失败",
                    source=source,
                    text=public_error_message(errmsg, context="transfer"),
                    userid=userid,
                    link=self.runtime_config.history_url,
                    save_history=False,
                )
            )
            return

    def manual_transfer(
            self,
            fileitem: FileItem,
            target_storage: Optional[str] = None,
            target_path: Optional[Path] = None,
            media_source: Optional[MediaSource] = None,
            media_id: Optional[str] = None,
            mtype: Optional[MediaType] = None,
            season: Optional[int] = None,
            episode_group: Optional[str] = None,
            transfer_type: Optional[str] = None,
            epformat: Optional[EpisodeFormat] = None,
            min_filesize: Optional[int] = 0,
            scrape: Optional[bool] = None,
            library_type_folder: Optional[bool] = None,
            library_category_folder: Optional[bool] = None,
            force: Optional[bool] = False,
            background: Optional[bool] = False,
            downloader: Optional[str] = None,
            download_hash: Optional[str] = None,
            preview: Optional[bool] = False,
            sync_extra_files: Optional[bool] = True,
            cleanup_dest_fileitem: Optional[FileItem] = None,
            reorganize: Optional[bool] = False,
            music_type: Optional[str] = None,
            music_release_regions: Optional[list[str]] = None,
            music_release_scripts: Optional[list[str]] = None,
            selected_fileitems: Optional[list[FileItem]] = None,
            report_results: bool = False,
            skip_success: bool = False,
            musicbrainz_release_id: Optional[str] = None,
            music_cue_enable: Optional[bool] = None,
            music_track_match: Literal["strict", "ignore_duration", "sequential"] = "strict",
            music_target_path: Optional[Path] = None,
    ) -> Tuple[bool, Union[str, dict[str, Any]]]:
        """
        手动整理，支持复杂条件，带进度显示

        :param fileitem: 文件项
        :param target_storage: 目标存储
        :param target_path: 目标路径
        :param media_source: 媒体数据源
        :param media_id: 数据源原生 ID，必须与 media_source 成对提供
        :param mtype: 媒体类型
        :param season: 季度
        :param episode_group: 剧集组
        :param transfer_type: 整理类型
        :param epformat: 剧集格式
        :param min_filesize: 最小文件大小(MB)
        :param scrape: 是否刮削元数据
        :param library_type_folder: 是否按类型建立目录
        :param library_category_folder: 是否按类别建立目录
        :param force: 是否强制整理
        :param background: 是否后台运行
        :param downloader: 下载器名称
        :param download_hash: 下载任务哈希
        :param preview: 是否仅预览
        :param reorganize: 是否清理已有成功记录后重新整理
        :param sync_extra_files: 是否同步整理同媒体附加文件
        :param cleanup_dest_fileitem: 确认存在待整理任务后需要清理的旧目标文件
        :param music_type: 音乐实体类型；为保持位置参数兼容，必须追加在签名末尾
        :param music_release_regions: 本次音乐整理的发行地区优先级，空值继承系统设置
        :param music_release_scripts: 本次音乐整理的文字字形优先级，空值继承系统设置
        :param selected_fileitems: 前端显式选中的批量文件
        :param report_results: 返回实际阶段回执，后台接收不表示入库完成
        :param skip_success: 预览和执行均跳过成功记录，优先于强制整理和重整
        :param musicbrainz_release_id: 指定属于 media_id 发行组的具体 MusicBrainz 发行版
        :param music_cue_enable: 本次是否识别 CUE，空值继承系统设置，不修改全局开关
        :param music_track_match: 本次手选专辑的曲目对齐方式，默认严格校验
        :param music_target_path: 本次音乐最终目录，仅应用文件名模板
        """
        logger.info(f"手动整理：{fileitem.path} ...")
        options_error = _manual_music_options_error(
            selected_fileitems or [fileitem], mtype=mtype, music_type=music_type, media_id=media_id,
            preview=preview, track_match=music_track_match, target_path=music_target_path,
        )
        if options_error:
            return False, options_error
        if music_track_match != "strict" or music_target_path is not None:
            mtype = MediaType.MUSIC
        explicit_identity = media_source is not None or media_id is not None
        if explicit_identity and (not media_source or not media_id):
            return False, "手动整理需要同时提供 media_source 和 media_id"
        if musicbrainz_release_id is not None:
            if (media_source != MediaSource.MusicBrainz or not media_id or music_type != MUSIC_ENTITY_ALBUM
                    or mtype not in (None, MediaType.MUSIC)):
                return False, "指定音乐发行版需要 MusicBrainz 专辑身份"
            if any(item.storage != "local" for item in selected_fileitems or [fileitem]):
                return False, "指定发行版需要读取本地音频并对齐曲目，请先将所选音乐下载到本地"
            mtype = MediaType.MUSIC
        transfer_kwargs: dict[str, Any] = dict(
            fileitem=fileitem,
            target_storage=target_storage,
            target_path=target_path,
            media_source=media_source,
            mtype=mtype,
            transfer_type=transfer_type,
            season=season,
            epformat=epformat,
            min_filesize=min_filesize,
            scrape=scrape,
            library_type_folder=library_type_folder,
            library_category_folder=library_category_folder,
            force=force,
            background=background,
            manual=True,
            downloader=downloader,
            download_hash=download_hash,
            preview=preview,
            reorganize=reorganize,
            sync_extra_files=sync_extra_files,
            cleanup_dest_fileitem=cleanup_dest_fileitem,
            music_release_regions=music_release_regions,
            music_release_scripts=music_release_scripts,
        )
        if music_track_match != "strict":
            transfer_kwargs["music_track_match"] = music_track_match
        if music_target_path is not None:
            transfer_kwargs["music_target_path"] = music_target_path
        if media_source and media_id:
            # 有输入媒体ID时预先识别，音乐与影视统一走 recognize_media 按类型分发
            mediainfo = _recognize_manual_media(
                media_source=media_source,
                media_id=media_id,
                mtype=mtype,
                music_type=music_type,
                episode_group=episode_group,
                music_release_regions=music_release_regions,
                music_release_scripts=music_release_scripts,
                musicbrainz_release_id=musicbrainz_release_id,
            )
            if not mediainfo:
                return (
                    False,
                    "未能读取所选发行版的曲目，或该版不属于所选专辑，请核对发行 ID 后重试"
                    if musicbrainz_release_id is not None else "未识别到媒体信息，请检查媒体来源和媒体 ID 后重试",
                )
            if media_source and not isinstance(mediainfo, (MusicInfo, MusicAlbumInfo)):
                mediainfo.scrape_source = media_source
            if not isinstance(mediainfo, (MusicInfo, MusicAlbumInfo)):
                self.obtain_images(mediainfo=mediainfo)

            transfer_kwargs.update(mediainfo=mediainfo, media_id=media_id)

        state, errmsg = self._run_manual_transfer_request(
            transfer_kwargs, selected_fileitems, report_results, skip_success, music_cue_enable,
        )
        if explicit_identity and state:
            logger.info(f"{fileitem.path} 整理请求处理完成")
            return True, errmsg if preview or report_results else ""
        return state, errmsg

    def send_transfer_message(
            self,
            meta: MetaBase,
            mediainfo: Union[MediaInfo, MusicInfo],
            transferinfo: TransferInfo,
            season_episode: Optional[str] = None,
            episodes_info: Optional[List[TmdbEpisode]] = None,
            username: Optional[str] = None,
            buttons: Optional[list[list[dict[str, Any]]]] = None,
            *,
            organized_episodes: list[int] | None = None,
            version_details: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        """
        通过入库通知模板发送单文件或聚合后的成功结果，不预填标题和正文。

        :param meta: 文件元数据
        :param mediainfo: 识别的媒体信息
        :param transferinfo: 文件整理信息
        :param season_episode: 已入库季集文本
        :param episodes_info: 当前季的全部集信息
        :param username: 用户名
        :param buttons: 批次通知使用的历史入口
        :param organized_episodes: 单次作业或批次实际入库的集号，显式季集文本优先
        :param version_details: 聚合批次内按质量版本汇总的文件数与大小，仅多版本聚合时提供
        """
        message = Message(
            mtype=MessageType.Organize,
            ctype=ContentType.OrganizeSuccess,
            image=mediainfo.get_message_image(),
            username=username,
            link=self.runtime_config.history_url,
            buttons=buttons,
        )
        episode_data: dict[str, Any]
        if season_episode is None and organized_episodes is not None:
            episode_data = {"_notification_facts": NotificationFacts(organized_episodes=organized_episodes)}
        else:
            episode_data = {"season_episode": season_episode}
        if version_details:
            episode_data["version_details"] = version_details
        self.post_message(
            message,
            meta=meta,
            mediainfo=mediainfo,
            transferinfo=transferinfo,
            episodes_info=episodes_info,
            username=username,
            **episode_data,
        )

    def notify_successful_transfer(self, task: TransferTask, transferinfo: TransferInfo) -> None:
        """
        全局开启时聚合成功结果，目录关闭通知和前台手动整理仍保持静默。
        """
        if not transferinfo.target_item or not transferinfo.need_notify or (task.manual and not task.background):
            return
        assert task.meta is not None and task.mediainfo is not None
        if self.runtime_config.transfer_success_notification_aggregation:
            self.queue_successful_transfer_notification(task, transferinfo)

    def queue_successful_transfer_notification(self, task: TransferTask, transferinfo: TransferInfo) -> None:
        """
        仅缓冲成功展示快照，历史、完成事件和种子状态仍逐任务结算。
        """
        assert task.meta is not None and task.mediainfo is not None
        notification = TransferSuccessNotification(
            meta=deepcopy(task.meta),
            mediainfo=deepcopy(task.mediainfo),
            transferinfo=transferinfo.model_copy(deep=True),
            episodes_info=deepcopy(task.episodes_info),
            username=task.username,
        )
        try:
            self.success_notification_aggregator.schedule(
                group_key=build_transfer_success_group_key(task, transferinfo),
                notification=notification,
                callback=self._send_transfer_success_notifications,
                loop=None if task.transfer_batch_id else main_loop_registry.require(),
                defer_until=task.transfer_batch_id,
            )
        except Exception as err:
            logger.error(f"加入整理成功通知聚合缓冲失败，将立即发送：{err}")
            self._send_transfer_success_notifications([notification])

    def _send_transfer_success_notifications(self, notifications: list[TransferSuccessNotification]) -> None:
        """
        合并真实目标文件及大小，并以专辑、电影或季为模板主体发送批次通知。

        多个质量版本分别保留文件数与大小，供通知模板按版本展示。
        未配置访问域名时不附带整理记录按钮，避免通知渠道收到空链接。
        """
        if not notifications:
            return
        first = notifications[0]
        files: dict[str, int] = {}
        versions: dict[str, dict[str, Any]] = {}
        for notice in notifications:
            result = notice.transferinfo
            paths = result.file_list_new or ([result.target_item.path] if result.target_item and result.target_item.path else [])
            size, remainder = divmod(result.total_size or 0, len(paths) or 1)
            for index, path in enumerate(paths):
                files[path] = size + (1 if index < remainder else 0)
            term = notice.meta.resource_term if notice.meta else ""
            version = versions.setdefault(term, {"term": term, "file_count": 0, "size": 0})
            version["file_count"] += len(paths)
            version["size"] += result.total_size or 0
        version_details = [
            {"term": term, "file_count": version["file_count"],
             "size": size_tools.format_compact_size(version["size"])}
            for term, version in versions.items()
        ]
        merged = first.transferinfo.model_copy(update={
            "file_list_new": list(files), "file_count": len(files), "total_size": sum(files.values()),
        })
        media = first.mediainfo
        if isinstance(media, MusicInfo) and media.album:
            media = deepcopy(media)
            media.music_type = MUSIC_ENTITY_ALBUM
        episodes: set[int] = set()
        if media.type == MediaType.TV:
            for notice in notifications:
                check_episode_range(notice.meta)
                episodes.update(notice.meta.episode_list)
        # 仅当确实存在多个可展示质量的版本时提供明细，单版本沿用原有模板文案。
        multi_version = len(version_details) > 1 and all(item["term"] for item in version_details)
        self.send_transfer_message(
            meta=first.meta, mediainfo=media, transferinfo=merged,
            organized_episodes=list(episodes), episodes_info=first.episodes_info, username=first.username,
            buttons=[[{"text": "查看整理记录", "url": self.runtime_config.history_url}]]
            if len(files) > 1 and self.runtime_config.history_url else None,
            version_details=version_details if multi_version else None,
        )

    @staticmethod
    def _is_blocked_by_exclude_words(
            file_path: str,
            exclude_words: list[str],
    ) -> bool:
        """
        检查文件是否被整理屏蔽词阻止处理

        :param file_path: 文件路径
        :param exclude_words: 整理屏蔽词列表
        :return: 如果被屏蔽返回True，否则返回False
        """
        if not exclude_words:
            return False

        for keyword in exclude_words:
            if keyword and re.search(r"%s" % keyword, file_path, re.IGNORECASE):
                logger.warn(f"{file_path} 命中屏蔽词 {keyword}")
                return True
        return False

    def _untransferred_media_remains(
            self, content_path: Path, names: List[str], transfer_exclude_words: list[str]
    ) -> bool:
        """
        判断任务内容路径下是否还有未被屏蔽的媒体文件，即移动整理后没被移走、尚未整理的文件。

        文件位置按内容路径推算，见 ``_content_file_locations``。本地路径直接检查文件系统；远程存储（如 SMB）的路径在
        本地文件系统上永远不存在，按整理入口相同的存储查询确认，否则文件还在远程存储里也会被当成已移走，连同任务删掉。
        查询失败时抛出 ``StorageQueryError``，由调用方按"无法核实"保留任务。

        :param content_path: 任务内容路径（MP 侧，远程存储带存储前缀）
        :param names: 下载器返回的文件名（相对路径）
        :param transfer_exclude_words: 整理屏蔽词
        :return: 还有未被屏蔽的媒体文件时返回 True
        """
        file_uri = FileURI.from_uri(content_path.as_posix())
        if file_uri.storage == "local":
            base = content_path

            def file_type(path: Path) -> Optional[str]:
                """
                读取本地路径的类型，不存在时为 None。
                """
                return "file" if path.is_file() else ("dir" if path.exists() else None)
        else:
            base = Path(file_uri.path or "/")
            storage_chain = self._transfer_storage_chain()

            def file_type(path: Path) -> Optional[str]:
                """
                按存储查询远程路径的类型，确认不存在时为 None，查询失败时抛出异常。
                """
                item = storage_chain.get_file_item_strict(storage=file_uri.storage, path=path)
                return (item.type or "file") if item else None

        locations = [base] if file_type(base) == "file" else []
        for name in names:
            locations.extend(_content_file_locations(base, name))
        # 扩展名不区分大小写，与整理收集候选时一致：E02.MKV 会被整理，也必须被认作未整理的媒体文件。
        return any(
            file_path.suffix.lower() in self._allowed_exts
            and not self._is_blocked_by_exclude_words(file_path.as_posix(), transfer_exclude_words)
            and file_type(file_path) is not None
            for file_path in locations
        )

    def _can_delete_torrent(
            self, download_hash: str, downloader: str, transfer_exclude_words: list[str]
    ) -> bool:
        """
        检查是否可以删除种子文件

        :param download_hash: 种子Hash
        :param downloader: 下载器名称
        :param transfer_exclude_words: 整理屏蔽词
        :return: 如果可以删除返回True，否则返回False
        """
        try:
            torrents = self.list_torrents(hashs=download_hash, downloader=downloader)
            if not torrents:
                return False

            if torrents[0].progress < 100:
                return False

            torrent_files = self.torrent_files(download_hash, downloader)
            if not torrent_files:
                return False

            if not isinstance(torrent_files, list):
                torrent_files = torrent_files.data

            # 如果存在未被屏蔽的媒体文件，则不删除种子；所有媒体文件都被屏蔽或不存在，可以删除种子
            return not self._untransferred_media_remains(
                torrents[0].path, [file.name for file in torrent_files], transfer_exclude_words
            )

        except Exception as e:
            logger.error(f"检查种子 {download_hash} 是否需要删除失败：{e}")
            return False
