"""
整理文件筛选、音乐上下文与源目录清理判定。
"""
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, Literal, Optional, Protocol, Union, cast

from app.application.configuration import (
    get_chain_runtime_config_snapshot,
)
from app.application.directory import DirectoryHelper
from app.application.history import (
    DownloadHistorySnapshot,
    TransferHistoryRepository,
    TransferHistorySnapshot,
)
from app.application.history.retry import resolve_history
from app.application.music.observation import BLOCKING_MUSIC_RECOGNITION_STATES
from app.application.transfer.workflow import TransferTask
from app.chain._contracts import TransferMixinHost
from app.chain.media import MediaChain
from app.chain.storage import StorageChain
from app.chain.transfer.contract import _TransferOwnerBase
from app.chain.transfer.music import (
    MusicReleaseGroup,
    prepare_music_batch_context,
    resolve_music_batch_file_context,
    restore_music_resource_meta,
)
from app.domain.context import MediaInfo, MusicAlbumInfo, MusicInfo
from app.domain.media import normalize_music_type
from app.domain.meta.metamusic import MetaMusic
from app.domain.music import (
    MusicDirectoryMatch,
    music_album_matches,
    music_album_year_matches,
    music_artist_matches,
    music_cover_priority,
    music_title_matches,
    music_track_title_is_weak,
    music_version_matches,
)
from app.runtime.features import media_enabled, music_enabled
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.schemas.file import FileItem
from app.schemas.transfer import TransferInfo
from app.schemas.types import (
    MUSIC_ENTITY_ALBUM,
    MUSIC_ENTITY_RECORDING,
    MediaType,
)


class NetworkFilesystemPort(Protocol):
    """
    整理链判断本地路径文件系统类型所需的最小端口。
    """

    def is_network_filesystem(
            self,
            path: Path,
            *,
            include_local_fuse: bool = False,
    ) -> bool:
        """
        判断路径是否位于网络或指定的本地 FUSE 文件系统。

        :param path: 需要判断挂载类型的本地文件或目录路径
        :param include_local_fuse: 是否也把本地 FUSE 挂载视为需保护的挂载文件系统，默认不包含
        :return: 路径属于网络文件系统或启用的本地 FUSE 类型时为 True，否则为 False
        """
        ...


_network_filesystem_lock = threading.RLock()
_network_filesystem_port: Optional[NetworkFilesystemPort] = None

# 影视与音乐目录中可直接随主媒体迁移的标准封面文件名。
_MEDIA_COVER_STEMS = frozenset({
    "art",
    "back",
    "backdrop",
    "background",
    "banner",
    "clearart",
    "cover",
    "fanart",
    "folder",
    "front",
    "landscape",
    "logo",
    "poster",
    "season",
    "thumb",
    "thumbnail",
})
_MEDIA_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})


def configure_network_filesystem_port(
        port: NetworkFilesystemPort,
) -> Optional[NetworkFilesystemPort]:
    """
    装配文件系统判定端口，并返回旧实现供隔离环境恢复。
    """
    global _network_filesystem_port
    with _network_filesystem_lock:
        previous = _network_filesystem_port
        _network_filesystem_port = port
    return previous


def reset_network_filesystem_port(
        port: Optional[NetworkFilesystemPort] = None,
) -> None:
    """
    恢复指定文件系统判定端口；省略参数时回到未装配状态。
    """
    global _network_filesystem_port
    with _network_filesystem_lock:
        _network_filesystem_port = port


def _network_filesystem_snapshot() -> NetworkFilesystemPort:
    """
    获取当前文件系统判定端口，未装配时稳定失败。
    """
    with _network_filesystem_lock:
        port = _network_filesystem_port
    if port is None:
        raise RuntimeError("整理文件系统端口尚未由启动组合根装配")
    return port


class _MusicFileFilterBase(_TransferOwnerBase):
    """
    提供通用文件识别及 MusicBrainz 专辑、曲目匹配能力。
    """

    __mixin_host_protocol__ = TransferMixinHost

    @classmethod
    def _transfer_validation_error(cls, task: TransferTask) -> Optional[str]:
        """
        在产生文件副作用前拒绝损坏音乐结构或未满足的分类要求。

        音乐分类子目录与目录规划使用同一解析逻辑，允许策略中配置的默认分类。

        :param task: 已准备媒体信息和目标目录的整理任务
        :return: 阻止本次整理的原因，通过校验时返回 None
        """
        if isinstance(task.meta, MetaMusic) and task.meta.organization_error:
            return task.meta.organization_error
        media = task.mediainfo
        if isinstance(media, MusicInfo):
            recognition = media.raw_data.get("recognition")
            if isinstance(recognition, dict) and recognition.get("status") in BLOCKING_MUSIC_RECOGNITION_STATES:
                return str(recognition.get("message") or "音乐识别尚需确认，请重新预览或手动选择专辑")
        if not (cls._requires_automatic_category(task) and media and not media.category):
            return None
        if media.type == MediaType.MUSIC and DirectoryHelper().resolve_media_category(media).usable:
            return None
        return (
            "TMDB 信息未匹配到媒体分类，无法按媒体类别整理" if media.tmdb_id
            else "媒体识别结果未匹配到媒体分类，无法按媒体类别整理"
        )

    @staticmethod
    def _requires_automatic_category(task: TransferTask) -> bool:
        """
        判断当前整理任务是否需要根据媒体识别结果自动创建类别目录。

        :param task: 整理任务
        :return: 是否必须具备自动分类结果
        """
        if (isinstance(task.mediainfo, MusicInfo) and task.planning_input
                and task.planning_input.options.get("music_target_path")):
            return False
        target_directory = task.target_directory
        if target_directory and DirectoryHelper.has_fixed_category(target_directory):
            return False
        if task.library_category_folder is not None:
            return bool(task.library_category_folder)
        return bool(
            target_directory and target_directory.library_category_folder
        )

    def _is_subtitle_file(self, fileitem: FileItem) -> bool:
        """
        判断是否为字幕或配置中声明的歌词文件。

        歌词与字幕一样按同名主媒体继承识别结果，避免旁挂文件单独进入媒体识别。

        :param fileitem: 待判断的文件项
        :return: 文件后缀属于字幕或歌词配置时返回 True
        """
        if not fileitem.extension:
            return False
        return (
            f".{fileitem.extension.lower()}" in self._subtitle_exts
            or self._is_configured_lyrics_file(fileitem)
        )

    def _is_configured_lyrics_file(self, fileitem: FileItem) -> bool:
        """
        按运行时歌词后缀配置判断文件是否为歌词旁挂文件。

        :param fileitem: 待判断的文件项
        :return: 文件名以配置的歌词后缀结尾时返回 True
        """
        path = str(fileitem.path or fileitem.name or "").casefold()
        return any(
            path.endswith(str(extension).casefold())
            for extension in getattr(self, "_lyrics_exts", ())
        )
    def _is_audio_file(self, fileitem: FileItem) -> bool:
        """
        判断是否为音频文件
        """
        if not fileitem.extension:
            return False
        return True if f".{fileitem.extension.lower()}" in self._audio_exts else False

    def _is_music_lyrics_file(self, fileitem: FileItem) -> bool:
        """
        判断文件是否为可随同名音乐音轨迁移的歌词旁挂文件。

        配置中的歌词后缀供所有媒体类型使用；TXT 和 Lyricsfile YAML 保留为
        音乐专用的历史兼容格式，避免改变既有音乐目录整理行为。

        :param fileitem: 待判断的文件项
        :return: 文件属于配置歌词后缀或音乐历史歌词格式时返回 True
        """
        path = str(fileitem.path or fileitem.name or "").casefold()
        return self._is_configured_lyrics_file(fileitem) or path.endswith((".txt", ".lyricsfile.yaml"))

    @staticmethod
    def _is_music_cover_file(fileitem: FileItem) -> bool:
        """
        全局开关开启时接纳匹配的音乐封面，实际归属由音轨批次确认。
        """
        return get_runtime_setting("MUSIC_LOCAL_COVER_ENABLE") and fileitem.type == "file" and music_cover_priority(
            str(fileitem.path or fileitem.name or ""), get_runtime_setting("MUSIC_COVER_FILE_PATTERNS")
        ) is not None

    @staticmethod
    def _is_media_cover_file(fileitem: FileItem) -> bool:
        """
        判断是否为影视或音乐目录中的标准封面图片。

        :param fileitem: 待判断的文件项
        :return: 文件是标准封面名且使用受支持图片格式时返回 True
        """
        if fileitem.type != "file" or not fileitem.path:
            return False
        path = Path(fileitem.path)
        return path.suffix.casefold() in _MEDIA_IMAGE_SUFFIXES and path.stem.casefold() in _MEDIA_COVER_STEMS

    def _is_media_file(
            self,
            fileitem: FileItem,
            mtype: Optional[MediaType] = None,
    ) -> bool:
        """
        判断是否为主要媒体文件
        """
        if not media_enabled(mtype) or (not music_enabled() and self._is_audio_file(fileitem)):
            return False
        if mtype == MediaType.MUSIC:
            if fileitem.type != "file" or not fileitem.extension:
                return False
            return f".{fileitem.extension.lower()}" in self._audio_exts
        if fileitem.type == "dir":
            return StorageChain().is_bluray_folder(fileitem)
        if not fileitem.extension:
            return False
        extension = f".{fileitem.extension.lower()}"
        return extension in self._media_exts

    def _is_primary_media_file(
            self,
            fileitem: FileItem,
            mediainfo: Optional[MediaInfo | MusicInfo],
    ) -> bool:
        """
        判断文件在当前媒体上下文中是否属于主要媒体文件。
        """
        return self._is_media_file(
            fileitem,
            getattr(mediainfo, "type", None),
        )

    @staticmethod
    def _music_info_from_meta(meta: MetaMusic) -> MusicInfo:
        """
        将音频文件标签解析结果转换为可整理的最小音乐信息。
        """
        return MusicInfo.from_meta(meta)

    @classmethod
    def _match_music_album_context(
            cls,
            file_item: FileItem,
            file_path: Path,
            file_meta: MetaMusic,
            music_release_regions: Optional[list[str]] = None,
            music_release_scripts: Optional[list[str]] = None,
            release_group: Optional[MusicReleaseGroup] = None,
    ) -> tuple[MetaMusic, Optional[MusicInfo]]:
        """
        为缺少远端身份的本地音频尝试目录级专辑匹配，命中后回填文件元数据。

        WAV 等无标签文件只能依靠目录结构和曲目特征识别；匹配结果由 MediaChain
        按目录缓存，同一专辑目录内的后续文件不会重复请求远端。
        """
        # 目录级匹配需要读取本地音频时长，远端存储文件无法参与
        if (file_meta.media_id and not file_meta.musicbrainz_release_id) or getattr(file_item, "storage", "local") != "local":
            return file_meta, None
        try:
            matched = MediaChain().recognize_music_album_directory(
                release_group.directory if release_group else file_path.parent,
                music_release_regions=music_release_regions,
                music_release_scripts=music_release_scripts,
                contextual_meta=file_meta,
                **({"file_paths": release_group.paths} if release_group else {}),
            )
        except Exception as err:
            logger.debug(f"音乐专辑目录匹配失败：{file_path} - {err}")
            return file_meta, None
        if isinstance(matched, MusicDirectoryMatch) and matched.recognition.get("status") in BLOCKING_MUSIC_RECOGNITION_STATES:
            pending_info = MusicInfo.from_meta(file_meta)
            pending_info.raw_data["recognition"] = deepcopy(matched.recognition)
            return file_meta, pending_info
        info = matched.get(str(file_path.resolve()))
        if not info or not info.media_id:
            return file_meta, None
        weak_title = music_track_title_is_weak(file_meta)
        evidence_matches = (
            (not file_meta.artists or file_meta.field_sources.get("artists") in {"directory", "torrent", "album_tags"}
             or music_artist_matches(info, file_meta.artists))
            and (weak_title or music_title_matches(info, file_meta.title))
            and (not file_meta.album or not info.album or music_album_matches(info, file_meta.album))
            and ((weak_title and not file_meta.version) or music_version_matches(info, file_meta))
            and music_album_year_matches(info, file_meta)
        )
        if not evidence_matches:
            logger.warning(
                f"音乐专辑目录候选与文件标签证据冲突，已忽略：{file_path.name} -> "
                f"{info.artist} - {info.album or info.title} ({info.year or '-'})"
            )
            return file_meta, None
        logger.info(f"{file_path.name} 通过专辑目录匹配识别为：{info.artist} - {info.title}")
        return cls._merge_music_track_context(file_meta, info)

    @classmethod
    def _match_music_recording_context(
            cls,
            file_item: FileItem,
            file_path: Path,
            file_meta: MetaMusic,
    ) -> tuple[MetaMusic, Optional[MusicInfo]]:
        """
        专辑目录未命中时，以音频自身证据继续识别 MusicBrainz 曲目。
        """
        if getattr(file_item, "storage", "local") != "local":
            return file_meta, None
        try:
            _recognized_meta, info = MediaChain().recognize_music_by_path(
                file_path,
                contextual_meta=file_meta,
            )
        except Exception as err:
            logger.debug(f"音乐曲目兜底识别失败：{file_path} - {err}")
            return file_meta, None
        if info and (info.raw_data.get("recognition") or {}).get("status") in BLOCKING_MUSIC_RECOGNITION_STATES:
            return file_meta, info
        if not info or not info.media_id:
            return file_meta, None
        logger.info(f"{file_path.name} 通过曲目证据识别为：{info.artist} - {info.title}")
        return cls._merge_music_track_context(file_meta, info)

    @classmethod
    def _merge_music_track_context(
            cls,
            file_meta: MetaMusic,
            info: MusicInfo,
            *,
            selected_release: bool = False,
    ) -> tuple[MetaMusic, MusicInfo]:
        """
        合并曲目身份与实际音频；用户显式选发行时替换旧发行标识，自动识别只补缺。
        """
        merged_meta = deepcopy(file_meta)
        # 保留本地音频的实际技术参数，仅回填身份和名称字段
        if info.title:
            merged_meta.title = info.title
        if info.artists:
            merged_meta.artists = list(info.artists)
        if info.album:
            merged_meta.album = info.album
        if info.album_artist:
            merged_meta.album_artist = info.album_artist
        if info.year:
            merged_meta.year = cast(Any, info.year)
        merged_meta.field_sources.update({
            key: "manual" if selected_release else info.field_sources.get(key, "remote")
            for key in ("title", "artists", "album", "album_artist", "year")
            if getattr(info, key)
        })
        for key in ("musicbrainz_release_id", "musicbrainz_release_group_id", "musicbrainz_release_track_id",
                    "original_year", "release_year"):
            value = getattr(info, key)
            if selected_release or (not getattr(merged_meta, key) and value):
                setattr(merged_meta, key, value)
                if value:
                    merged_meta.field_sources[key] = "manual" if selected_release else info.field_sources.get(key, "remote")
                else:
                    merged_meta.field_sources.pop(key, None)
        # 曲序和碟号描述的是当前物理文件在本地发行目录中的位置。MusicBrainz
        # Recording 可能同时属于多个发行版，候选 release 的曲序并不一定对应
        # 用户手里的这一版；只有本地没有这些字段时才用远端值补齐，避免同一
        # 专辑的多首歌被错误写到相同目标文件名并相互覆盖。
        # 用户显式选定发行版时除外：曲目已逐一对齐到该发行版，线上碟数与曲序
        # 就是该发行版的结构，本地错标（如单碟专辑 total_discs=2）不能再盖过
        # 线上值，否则会多出 Disc 层或写错曲序。
        for key in ("disc_number", "track_number", "total_tracks", "total_discs"):
            value = getattr(info, key)
            if not value:
                continue
            if selected_release or not getattr(merged_meta, key):
                setattr(merged_meta, key, value)
                merged_meta.field_sources[key] = (
                    "manual" if selected_release else info.field_sources.get(key, "remote")
                )
        merged_meta.media_source = info.media_source
        merged_meta.media_id = info.media_id
        merged_meta.music_type = info.music_type
        if info.media_id:
            source = "manual" if selected_release else info.field_sources.get("media_id", "remote")
            merged_meta.field_sources.update(media_id=source, media_source=source)
        merged_info = cls._music_info_from_meta(merged_meta)
        # 补齐曲目级远端信息，供后续刮削和展示使用
        merged_info.music_type = info.music_type
        merged_info.artist_ids = list(info.artist_ids)
        merged_info.album_id = info.album_id
        merged_info.album_type = info.album_type
        merged_info.secondary_types = list(info.secondary_types)
        merged_info.release_date = info.release_date
        merged_info.release_status = info.release_status
        merged_info.cover_url = info.cover_url
        merged_info.set_library_category(info.library_category)
        merged_info.metadata_category = info.metadata_category
        merged_info.classification = deepcopy(info.classification)
        merged_info.classification_facts = dict(info.classification_facts)
        merged_info.genres = list(info.genres)
        merged_info.tags = list(info.tags)
        merged_info.artist_country = info.artist_country
        merged_info.names = list(info.names)
        merged_info.detail_link = info.detail_link
        merged_info.listen_count = info.listen_count
        merged_info.raw_data = deepcopy(info.raw_data)
        return merged_meta, merged_info


class FileFilterMixin(_TransferOwnerBase):
    """
    提供整理文件筛选、音乐批次上下文和源目录清理判定。
    """

    __mixin_host_protocol__ = TransferMixinHost
    _transfer_validation_error = cast(Any, classmethod(cast(Any, _MusicFileFilterBase._transfer_validation_error).__func__))
    _prepare_music_batch_context = prepare_music_batch_context
    _resolve_music_batch_file_context = resolve_music_batch_file_context
    _requires_automatic_category = cast(Any, staticmethod(
        _MusicFileFilterBase._requires_automatic_category
    ))
    _is_subtitle_file = cast(Any, _MusicFileFilterBase._is_subtitle_file)
    _is_configured_lyrics_file = cast(Any, _MusicFileFilterBase._is_configured_lyrics_file)
    _is_audio_file = cast(Any, _MusicFileFilterBase._is_audio_file)
    _is_music_lyrics_file = cast(Any, _MusicFileFilterBase._is_music_lyrics_file)
    _is_music_cover_file = cast(Any, staticmethod(_MusicFileFilterBase._is_music_cover_file))
    _is_media_cover_file = cast(Any, staticmethod(_MusicFileFilterBase._is_media_cover_file))
    _is_media_file = cast(Any, _MusicFileFilterBase._is_media_file)
    _is_primary_media_file = cast(Any, _MusicFileFilterBase._is_primary_media_file)
    _music_info_from_meta = cast(
        Any, staticmethod(_MusicFileFilterBase._music_info_from_meta)
    )
    _match_music_album_context = cast(
        Any,
        classmethod(cast(Any, _MusicFileFilterBase._match_music_album_context).__func__),
    )
    _match_music_recording_context = cast(
        Any,
        classmethod(cast(Any, _MusicFileFilterBase._match_music_recording_context).__func__),
    )
    _merge_music_track_context = cast(
        Any,
        classmethod(cast(Any, _MusicFileFilterBase._merge_music_track_context).__func__),
    )

    def _selected_music_track_map(
            self,
            file_items: list[tuple[FileItem, bool]],
            album: Optional[MusicAlbumInfo],
            *,
            track_match: Literal["strict", "ignore_duration", "sequential"] = "strict",
    ) -> tuple[dict[str, MusicInfo], Optional[str]]:
        """
        按本次策略对齐手选发行版；严格与忽略时长模式均要求唯一对位。
        """
        if not album:
            return {}, None
        audio_paths = [
            Path(item.path)
            for item, _ in file_items
            if item.storage == "local" and item.path and self._is_audio_file(item)
        ]
        if not audio_paths:
            return {}, None
        aligned_tracks = MediaChain._align_selected_music_album(
            audio_paths, album, **({"track_match": track_match} if track_match != "strict" else {}),
        )
        if len(aligned_tracks) != len(audio_paths):
            reason = (
                "顺序套用要求所选音频（含 CUE 逻辑曲目）与发行版曲目数一致"
                if track_match == "sequential" else
                "存在重复版本、曲目信息冲突或无法唯一对位的曲目；请按单个发行版本选择文件并核对曲目"
            )
            return {}, (
                f"所选专辑只能对齐 {len(aligned_tracks)} / {len(audio_paths)} "
                f"个音频文件，{reason}"
            )
        selected_tracks: dict[str, MusicInfo] = {}
        for resolved_path, track in aligned_tracks.items():
            selected_track = deepcopy(track)
            selected_track.set_library_category(album.library_category)
            selected_track.classification = deepcopy(album.classification)
            selected_tracks[resolved_path] = selected_track
        return selected_tracks, None

    def _selected_music_task_context(
            self,
            file_item: FileItem,
            file_path: Path,
            file_meta: Any,
            selected_tracks: dict[str, MusicInfo],
            fallback: Optional[Union[MediaInfo, MusicInfo]],
            *,
            manual_recording: bool = False,
    ) -> tuple[Any, Optional[Union[MediaInfo, MusicInfo]]]:
        """
        为当前任务应用手选发行版曲目或手选单曲身份，未命中时返回原上下文。
        """
        selected = (
            selected_tracks.get(str(file_path.resolve()))
            if file_item.storage == "local"
            else None
        )
        if selected and isinstance(file_meta, MetaMusic):
            return cast(
                tuple[Any, Optional[Union[MediaInfo, MusicInfo]]],
                self._merge_music_track_context(file_meta, selected, selected_release=True),
            )
        if (
                manual_recording
                and isinstance(file_meta, MetaMusic)
                and isinstance(fallback, MusicInfo)
                and fallback.music_type == MUSIC_ENTITY_RECORDING
                and fallback.media_source
                and fallback.media_id
                and self._is_audio_file(file_item)
        ):
            return cast(
                tuple[Any, Optional[Union[MediaInfo, MusicInfo]]],
                self._merge_music_track_context(file_meta, fallback, selected_release=True),
            )
        return file_meta, fallback

    @staticmethod
    def _download_history_music_type(
            download_history: Optional[DownloadHistorySnapshot],
    ) -> Optional[str]:
        """
        从下载历史字段或旧版音乐备注中恢复音乐实体类型。
        """
        music_type = normalize_music_type(
            getattr(download_history, "music_type", None),
            allow_artist=False,
        )
        if music_type:
            return music_type
        note = getattr(download_history, "note", None)
        music_note = note.get("music") if isinstance(note, dict) else None
        media_payload = music_note.get("media") if isinstance(music_note, dict) else None
        if not isinstance(media_payload, dict):
            return None
        return normalize_music_type(
            media_payload.get("music_type"),
            allow_artist=False,
        )

    @classmethod
    def _restore_music_download_context(
            cls,
            download_history: Optional[DownloadHistorySnapshot],
            file_path: Path,
            discard_recording_identity: bool = False,
            discard_saved_identity: bool = False,
            *,
            storage: Optional[str] = "local",
            batch_mtype: Optional[MediaType] = None,
    ) -> tuple[Optional[MetaMusic], Optional[MusicInfo]]:
        """
        从下载历史恢复音乐上下文，并用当前音频标签覆盖曲目级字段。

        种子未提供的语义字段由历史中已选媒体补缺；实体类型和来源身份始终
        沿用已选媒体，不根据专辑名或文件曲名在单曲与专辑之间转换。
        多音轨批次误带单曲身份时保留文件标签和独立的原始种子线索，避免
        把同一 recording 身份传播到整张专辑；随后可按目录重新匹配专辑。
        手动选中多条历史且未要求复用历史身份时，专辑身份也必须丢弃，确保
        目录级识别能够重新补齐发行版、分类和规范名称。
        """
        if batch_mtype in (MediaType.MOVIE, MediaType.TV) or not MediaChain.is_audio_path(file_path):
            return None, None
        if getattr(download_history, "type", None) in (MediaType.MOVIE.value, MediaType.TV.value):
            return None, None
        root_text = getattr(download_history, "path", None)
        if root_text and Path(root_text) != file_path and not file_path.is_relative_to(Path(root_text)):
            return None, None
        note = getattr(download_history, "note", None)
        music_note = note.get("music") if isinstance(note, dict) else None
        if not isinstance(music_note, dict) or music_note.get("version") != 1:
            if not download_history or not MediaChain.is_audio_path(file_path):
                return None, None
            return restore_music_resource_meta(download_history, file_path, storage=storage), None
        try:
            saved_meta = MetaMusic.from_dict(music_note.get("meta") or {})
            saved_info = MusicInfo.from_dict(music_note.get("media") or {})
        except (TypeError, ValueError):
            resource_meta = (
                restore_music_resource_meta(download_history, file_path, storage=storage)
                if MediaChain.is_audio_path(file_path) else None
            )
            return resource_meta, None
        if not (saved_info.title or saved_meta.title or saved_meta.album):
            return restore_music_resource_meta(download_history, file_path, storage=storage), None

        file_tags = MediaChain.read_path_meta(file_path, storage=storage)
        if file_tags.music_layout == "image_cue" and saved_info.music_type == MUSIC_ENTITY_RECORDING:
            return file_tags, None
        should_discard_identity = discard_saved_identity or (
            discard_recording_identity
            and saved_info.music_type == MUSIC_ENTITY_RECORDING
        )
        if should_discard_identity:
            # 丢弃选错媒体产生的快照，原始资源标题仍可独立作为无身份的查询线索。
            file_meta = deepcopy(file_tags)
            file_meta.org_string = file_path.name
            file_meta.title = file_meta.title or file_path.stem
            return restore_music_resource_meta(download_history, file_path, file_meta, storage=storage), None

        file_meta = deepcopy(saved_meta)
        # 新旧历史都可能仅在 media 中保留已选专辑；先补缺，再沿用文件标签的
        # 覆盖规则。音质不从目标媒体补写，曲名仍取当前文件，避免混淆资源证据。
        for field_name in (
                "artists",
                "album",
                "album_artist",
                "year",
                "disc_number",
                "track_number",
                "total_tracks",
                "version",
                "isrc",
        ):
            saved_value = getattr(saved_info, field_name, None)
            if getattr(file_meta, field_name, None) in (None, "", []) and saved_value not in (None, "", []):
                setattr(file_meta, field_name, deepcopy(saved_value))
        file_meta.org_string = file_path.name
        # 曲目标题始终优先使用当前文件自身的标签（缺失时回退为文件名），
        # 防止整包目录继续沿用订阅/下载标题（单曲名、专辑名等）导致所有文件重名。
        if file_tags.title:
            file_meta.title = file_tags.title
        is_album_context = saved_info.music_type == MUSIC_ENTITY_ALBUM
        for field_name in (
                "artists",
                "disc_number",
                "track_number",
                "total_discs",
                "version",
                "isrc",
        ):
            if getattr(file_tags, field_name, None):
                setattr(file_meta, field_name, deepcopy(getattr(file_tags, field_name)))
        for field_name in ("album", "album_artist", "year", "total_tracks"):
            file_value = getattr(file_tags, field_name, None)
            # 整专下载以订阅选中的专辑字段为准，避免单个错误标签把曲目拆到其它专辑目录。
            if file_value and (not is_album_context or not getattr(file_meta, field_name, None)):
                setattr(file_meta, field_name, deepcopy(file_value))
        for field_name in (
                "audio_format",
                "bit_depth",
                "sample_rate",
                "bitrate",
                "duration",
        ):
            if getattr(file_tags, field_name, None):
                setattr(file_meta, field_name, getattr(file_tags, field_name))
        for field_name in ("musicbrainz_release_id", "musicbrainz_release_group_id", "musicbrainz_release_track_id",
                           "original_year", "release_year"):
            if getattr(file_tags, field_name):
                setattr(file_meta, field_name, getattr(file_tags, field_name))
        file_meta.field_sources.update({
            key: source for key, source in file_tags.field_sources.items()
            if getattr(file_meta, key, None) == getattr(file_tags, key, None)
        })
        for key in ("music_layout", "cue_filename", "cue_tracks", "organization_error"):
            setattr(file_meta, key, deepcopy(getattr(file_tags, key)))
        file_meta.media_source = saved_info.media_source or saved_meta.media_source
        file_meta.media_id = saved_info.media_id or saved_meta.media_id
        file_meta.music_type = saved_info.music_type
        for key in ("media_id", "media_source"):
            source = saved_info.field_sources.get(key) or saved_meta.field_sources.get(key)
            if source:
                file_meta.field_sources[key] = source
            else:
                file_meta.field_sources.pop(key, None)

        file_info = cls._music_info_from_meta(file_meta)
        file_info.media_source = saved_info.media_source
        file_info.media_id = saved_info.media_id
        file_info.music_type = saved_info.music_type
        file_info.artist_ids = list(saved_info.artist_ids)
        file_info.album_id = saved_info.album_id
        file_info.album_type = saved_info.album_type
        file_info.secondary_types = list(saved_info.secondary_types)
        file_info.release_date = saved_info.release_date
        file_info.cover_url = saved_info.cover_url
        file_info.lyrics = saved_info.lyrics
        file_info.category = saved_info.category
        file_info.genres = list(saved_info.genres)
        file_info.detail_link = saved_info.detail_link
        file_info.listen_count = saved_info.listen_count
        return file_meta, file_info

    @staticmethod
    def _is_music_retry_source(
            history: TransferHistorySnapshot,
            src_path: Path,
    ) -> bool:
        """
        判断重新整理来源是否应走音乐链路：历史类型为音乐，或源路径为音频文件。
        """
        if history.type == MediaType.MUSIC.value:
            return True
        return src_path.suffix.lower() in get_chain_runtime_config_snapshot().audio_extensions

    def _recognize_music_retry_media(
            self,
            history: TransferHistorySnapshot,
            src_path: Path,
    ) -> Optional[Union[MusicInfo, MediaInfo]]:
        """
        重新整理重试时恢复音乐信息。

        优先按历史记录中的 MusicBrainz 身份恢复；单音频文件回退按音频标签与文件名识别；
        音乐专辑目录返回 None，交由整理链按音频后缀逐文件解析识别。
        """
        if history.media_source and history.media_id:
            retry_info = MediaChain().recognize_media(
                mtype=MediaType.MUSIC,
                media_source=history.media_source,
                media_id=history.media_id,
                music_type=getattr(history, "music_type", None),
            )
            if retry_info:
                return retry_info
        if src_path.is_file():
            # 音频走统一路径识别入口，自动路由到音乐识别链
            recognize_context = MediaChain().recognize_by_path(str(src_path))
            return recognize_context.media_info if recognize_context else None
        return None

    def _is_allowed_file(self, fileitem: FileItem) -> bool:
        """
        判断文件是否使用允许的扩展名。

        配置项允许使用多段后缀时，以完整路径结尾匹配歌词文件，避免
        ``Path.suffix`` 只保留最后一段造成误判。

        :param fileitem: 待判断的文件项
        :return: 文件扩展名受支持时返回 True
        """
        if not fileitem.extension:
            return False
        return (
            self._is_configured_lyrics_file(fileitem)
            or f".{fileitem.extension.lower()}" in self._allowed_exts
        )

    @staticmethod
    def _is_allow_filesize(fileitem: FileItem, min_filesize: int) -> bool:
        """
        判断是否满足最小文件大小
        """
        return (
            True
            if not min_filesize or (fileitem.size or 0) > min_filesize * 1024 * 1024
            else False
        )

    @staticmethod
    def _is_hidden_or_recycle_path(file_path: Optional[str]) -> bool:
        """
        判断是否隐藏或回收站路径
        """
        if not file_path:
            return False
        normalized_path = file_path.replace("\\", "/")
        return (
            "/@Recycle/" in normalized_path
            or "/#recycle/" in normalized_path
            or "/." in normalized_path
            or "/@eaDir" in normalized_path
        )

    @staticmethod
    def _should_delete_empty_source_directories(
            task: TransferTask,
            delete_mounted_local_disk_empty_dirs: bool,
            mounted_filesystem_cache: Dict[Path, bool],
    ) -> bool:
        """
        判断移动整理后是否应删除源空目录。

        仅在关闭挂载盘空目录清理且源存储为本地时检测文件系统，
        避免默认流程产生额外系统调用。
        """
        if delete_mounted_local_disk_empty_dirs:
            return True
        if task.fileitem.storage != "local":
            return True
        file_path = task.fileitem.path
        if not file_path:
            return True

        source_directory = (
            Path(task.target_directory.download_path)
            if task.target_directory and task.target_directory.download_path
            else Path(file_path).parent
        )
        if source_directory not in mounted_filesystem_cache:
            mounted_filesystem_cache[source_directory] = (
                _network_filesystem_snapshot().is_network_filesystem(
                    source_directory, include_local_fuse=True
                )
            )
        return not mounted_filesystem_cache[source_directory]

    @staticmethod
    def _is_overwrite_declined(task: TransferTask, transferinfo: TransferInfo,
                               transferhis: TransferHistoryRepository) -> bool:
        """
        判断本次未入库是否为「同路径已有成功记录 + 覆盖模式裁定不覆盖」。

        只有同路径此前已成功整理过才需要保护：这类文件是查重闸放行的同路径新版本，
        媒体库中的原有版本仍然在位，不应因一次不覆盖裁决把成功记录改写成失败记录。
        没有成功记录时（如目标同名文件来自其他源路径）保持原有失败语义，
        用户仍能在历史与通知中看到裁决结果。

        :param task: 整理任务
        :param transferinfo: 整理结果
        :param transferhis: 历史操作对象
        :return: True 表示应保留原成功记录
        """
        if (
                not transferinfo.overwrite_skipped
                or not task.fileitem
                or not task.fileitem.path
        ):
            return False
        try:
            history = resolve_history(
                task.fileitem.path,
                storage=task.fileitem.storage,
                transfer_history_oper=transferhis,
                **({"storage_aliases": task.storage_aliases} if len(task.storage_aliases) > 1 else {}),
            )
        except Exception as err:
            logger.error(f"查询整理历史失败: {task.fileitem.path} - {err}")
            return False
        return bool(history and history.status)
