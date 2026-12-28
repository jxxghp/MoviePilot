"""
音乐整理批次的本地标签准入、目录共识和曲目上下文编排。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Tuple, Union, cast

from app.application.audio import AudioMetadataHelper, capture_audio_metadata, music_cue_enabled
from app.application.history import DownloadHistorySnapshot
from app.application.history.retry import max_failed_retries
from app.application.music.artistnames import split_music_artist_credit
from app.application.music.observation import BLOCKING_MUSIC_RECOGNITION_STATES, RETRYABLE_MUSIC_RECOGNITION_STATES
from app.application.transfer.workflow import TransferPlanningInput, TransferTask
from app.chain.transfer.contract import _TransferOwnerBase
from app.domain.context import MediaInfo, MusicInfo
from app.domain.meta.metamusic import MetaMusic, music_credit_values
from app.domain.music import music_tags_are_usable, music_text_key, music_track_title_is_weak
from app.runtime.events import eventmanager
from app.runtime.log import logger
from app.schemas.event import MusicIdentityResolveEventData
from app.schemas.file import FileItem
from app.schemas.types import MUSIC_ENTITY_ALBUM, ChainEventType, MediaSource, MediaType

if TYPE_CHECKING:
    from app.application.music.artistnames import MusicArtistNameNormalizer


@dataclass(slots=True)
class MusicBatchContext:
    """
    同批音乐文件之间的歌词关联与已识别上下文。

    :param related_main_keys: 歌词、封面或 CUE 文件到主音轨的映射，键均为存储与路径二元组
    :param single_main_keys: 所在物理发行范围仅有一个主音轨的文件键集合
    :param album_main_keys: 具有专辑名称和艺人共识的多音轨发行成员键集合
    :param album_evidence_by_main_key: 按主音轨键保存的同发行标签共识，仅用于补齐缺失信息
    :param resolved_contexts: 按主音轨键缓存已经识别的音乐元数据与媒体结果
    :param tags_by_file: 本批已读取的本地音频标签，键缺失表示未读取，值为 None 表示读取失败
    :param release_by_main_key: 主音轨键到所属物理发行分组的映射
    :param cue_by_main_key: 按主音轨键保存的整轨 CUE 结构元数据
    :param artist_name_normalizer: 当前批次复用的艺人规范名解析器；尚未启用时为 None
    """

    related_main_keys: dict[Tuple[str, str], Tuple[str, str]] = field(default_factory=dict)
    single_main_keys: set[Tuple[str, str]] = field(default_factory=set)
    album_main_keys: set[Tuple[str, str]] = field(default_factory=set)
    album_evidence_by_main_key: dict[Tuple[str, str], MetaMusic] = field(default_factory=dict)
    resolved_contexts: dict[Tuple[str, str], tuple[MetaMusic, MusicInfo]] = field(default_factory=dict)
    tags_by_file: dict[Tuple[str, str], Optional[MetaMusic]] = field(default_factory=dict)
    release_by_main_key: dict[Tuple[str, str], "MusicReleaseGroup"] = field(default_factory=dict)
    cue_by_main_key: dict[Tuple[str, str], MetaMusic] = field(default_factory=dict)
    artist_name_normalizer: Optional[MusicArtistNameNormalizer] = None


@dataclass(frozen=True, slots=True)
class MusicReleaseGroup:
    """
    同一物理发行单元的文件范围和仅供专辑级补缺的标签共识。

    :param directory: 当前物理发行的根目录，多碟目录归并到同一发行范围
    :param files: 属于当前发行范围的音频文件，保留存储身份
    :param evidence: 同发行文件的专辑级标签共识，无法形成可靠共识时为 None
    :ivar preview_id: 根据排序后的存储和路径生成的稳定分组摘要，由初始化后处理计算，不接受构造参数
    """

    directory: Path
    files: tuple[FileItem, ...]
    evidence: Optional[MetaMusic]
    preview_id: str = field(init=False)

    def __post_init__(self) -> None:
        """
        按实际成员及存储生成稳定展示分组，不用同名专辑或父目录合并不同发行。
        """
        members = sorted((item.storage or "local", item.path) for item in self.files)
        object.__setattr__(self, "preview_id", hashlib.sha256(json.dumps(members).encode()).hexdigest())

    @property
    def paths(self) -> list[Path]:
        """
        返回完整音轨路径列表，路径失效时拒绝悄悄缩小识别范围。
        """
        return [_release_item_path(item) for item in self.files]


def music_planning_input(
        owner: _TransferOwnerBase, task: TransferTask, context: MusicBatchContext,
        cleanup: Optional[FileItem], regions: Optional[list[str]], scripts: Optional[list[str]],
        *, music_target_path: Optional[Path] = None,
) -> TransferPlanningInput:
    """
    冻结原发行范围与本次最终目录，重启恢复沿用准入时的选择。
    """
    planning = cast(TransferPlanningInput, owner._TransferChain__build_planning_input(task, cleanup_dest_fileitem=cleanup))
    if not isinstance(task.meta, MetaMusic):
        return planning
    if music_target_path is not None:
        planning = replace(planning, options={**planning.options, "music_target_path": music_target_path.as_posix()})
    if task.preview:
        task.bind_music_preview_context(_music_preview_context(owner, task, context))
    recognition = task.mediainfo.raw_data.get("recognition", {}) if isinstance(task.mediainfo, MusicInfo) else {}
    recognition = recognition if isinstance(recognition, dict) else {}
    if task.mediainfo and not task.meta.organization_error and recognition.get("status") not in BLOCKING_MUSIC_RECOGNITION_STATES:
        return planning
    if task.fileitem.storage != "local":
        return replace(planning, options={**planning.options, "music_recognition_scope": {
            "name_only": True, "storage": task.fileitem.storage,
        }})
    key = owner._get_file_key(task.fileitem)
    main_key = context.related_main_keys.get(key, key)
    group = context.release_by_main_key.get(main_key)
    if not group:
        return planning
    directory = group.directory.absolute()
    scope: dict[str, Any] = {
        "storage": "local", "directory": str(directory), "main": str(Path(main_key[1]).absolute().relative_to(directory)),
        "files": [str(path.absolute().relative_to(directory)) for path in group.paths],
        "regions": regions, "scripts": scripts,
    }
    return replace(planning, options={**planning.options, "music_recognition_scope": scope})


def _music_preview_context(owner: _TransferOwnerBase, task: TransferTask, context: MusicBatchContext) -> dict[str, Any]:
    """
    复用本次标签扫描和发行边界；远端及读取失败都不能冒充没有标签。
    """
    key = owner._get_file_key(task.fileitem)
    main_key = context.related_main_keys.get(key, key)
    group = context.release_by_main_key.get(main_key)
    tags = context.tags_by_file.get(key)
    if main_key != key:
        read_status = "companion"
    elif task.fileitem.storage != "local":
        read_status = "name_only"
    elif key not in context.tags_by_file:
        read_status = "unknown"
    elif tags is None:
        read_status = "unreadable"
    else:
        read_status = "tags" if "tag" in tags.field_sources.values() else "stream_only"
    result: dict[str, Any] = {"read_status": read_status, "file_role": "companion" if main_key != key else "audio"}
    if group:
        result.update(group_id=group.preview_id, group_directory=str(group.directory), group_size=len(group.files))
    return result


def _music_retry_files(task: TransferTask, scope: dict[str, Any]) -> tuple[list[FileItem], FileItem]:
    """
    恢复已选音频范围并拒绝越过当前发行目录的路径。
    """
    current = Path(str(task.fileitem.path)).absolute()
    directory = Path(str(scope.get("directory", ""))).absolute()
    expected = current.parent.parent if MetaMusic.parse_disc_dir(current.parent.name) else current.parent
    if directory != expected or task.fileitem.storage != "local":
        raise ValueError("音乐重试目录与源文件不一致，请重新选择文件")
    names = scope.get("files")
    if not isinstance(names, list) or not names:
        raise ValueError("音乐重试缺少原文件范围，请重新选择文件")
    files = []
    for name in names:
        relative = Path(str(name))
        path = directory / relative
        if (relative.is_absolute() or ".." in relative.parts or not path.is_relative_to(directory)
                or (path.parent != directory and not (
                    path.parent.parent == directory and MetaMusic.parse_disc_dir(path.parent.name)))):
            raise ValueError("音乐重试文件超出原发行范围，请重新选择文件")
        files.append(FileItem(storage="local", path=str(path), type="file", name=path.name,
                              basename=path.stem, extension=path.suffix.lstrip(".")))
    main = directory / str(scope.get("main", ""))
    item = next((item for item in files if item.path == str(main)), None)
    if item is None or (current != main and current.parent != main.parent):
        raise ValueError("音乐重试主音频与源文件不一致，请重新选择文件")
    return files, item


def _music_retry_preferences(scope: dict[str, Any], key: str) -> Optional[list[str]]:
    """
    校验冻结的发行偏好，损坏的恢复输入不能悄悄改变候选选择。
    """
    values = scope.get(key)
    if values is None:
        return None
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError("音乐发行偏好数据无效，请重新选择文件")
    return cast(list[str], list(values))


@capture_audio_metadata()
def refresh_music_retry_context(owner: _TransferOwnerBase, task: TransferTask) -> None:
    """
    仅在未规划的 accepted 重放中重新识别，已有检查点必须沿用冻结身份和路径。
    """
    planning = task.planning_input
    scope = planning.options.get("music_recognition_scope") if planning else None
    if task.plan_checkpoint is not None or not task.planning_context_restored:
        return
    if planning and planning.options.get("music_replan_classification") and isinstance(task.mediainfo, MusicInfo):
        task.mediainfo = owner._finalize_recognition_result(task.mediainfo, refresh=True)
        return
    if not isinstance(scope, dict):
        return
    try:
        if scope.get("storage") != task.fileitem.storage:
            raise ValueError("音乐重试存储与原任务不一致，请重新选择文件")
        if scope.get("name_only"):
            path = Path(str(task.fileitem.path))
            history = owner._resolve_download_history(repository=owner.download_history_repository,
                                                      file_path=path, bluray_dir=False, download_hash=task.download_hash)
            task.meta = restore_music_resource_meta(history, path, AudioMetadataHelper.read_filename(path),
                                                   storage=task.fileitem.storage)
            task.mediainfo = None
            return
        files, main = _music_retry_files(task, scope)
        main_path = Path(str(main.path))
        context = prepare_music_batch_context(owner, [(item, False) for item in files], MediaType.MUSIC)
        meta = AudioMetadataHelper.read(main_path)
        if main.path != task.fileitem.path:
            related = owner._get_related_main_file_key(task.fileitem, files)
            cue_related = meta.music_layout == "image_cue" and meta.cue_filename == task.fileitem.name
            if not cue_related and related != owner._get_file_key(main):
                raise ValueError("关联文件与音频的对应关系已改变，请重新预览")
        # 下载时的原种子线索仍有效，但不能恢复上次失败或误选的媒体身份。
        history = owner._resolve_download_history(repository=owner.download_history_repository,
                                                  file_path=main_path, bluray_dir=False, download_hash=task.download_hash)
        meta = restore_music_resource_meta(history, main_path, meta) or meta
        task.meta, task.mediainfo = resolve_music_batch_file_context(
            owner, batch_context=context, file_item=main, file_path=main_path, file_meta=meta,
            selected_tracks={}, fallback=None, discard_shared_identity=False,
            multi_track_batch=len(files) > 1, release_regions=_music_retry_preferences(scope, "regions"),
            release_scripts=_music_retry_preferences(scope, "scripts"),
        )
    except (TypeError, ValueError) as error:
        info = MusicInfo.from_meta(task.meta) if isinstance(task.meta, MetaMusic) else MusicInfo()
        info.raw_data["recognition"] = {"status": "conflict", "message": str(error)}
        task.mediainfo = info


def defer_music_recognition(owner: _TransferOwnerBase, task: TransferTask) -> Optional[tuple[bool, str]]:
    """
    临时来源故障保留未规划任务并有界退避，预算耗尽后交给普通失败结算。
    """
    if task.plan_checkpoint is not None or not isinstance(task.mediainfo, MusicInfo):
        return None
    if not task.planning_input or not task.planning_input.options.get("music_recognition_scope"):
        return None
    recognition = task.mediainfo.raw_data.get("recognition")
    if not isinstance(recognition, dict) or recognition.get("status") not in RETRYABLE_MUSIC_RECOGNITION_STATES:
        return None
    message = str(recognition.get("message") or "音乐识别暂时不可用")
    if task.preview:
        return False, message
    owner._TransferChain__claim_task_for_execution(task)
    owner._TransferChain__assert_owned_lease(task)
    if owner._transfer_admissions.defer_planning(
        task_id=task.admission_task_id, lease_token=task.lease_token, error=message,
        retry_after=30, max_retries=max_failed_retries(),
    ):
        owner._TransferChain__forget_owned_lease(task.admission_task_id, task.lease_token)
        owner._TransferChain__ensure_recovery_scheduler(immediate=False)
        return False, f"{message}；已安排自动重新识别"
    recognition["message"] = f"{message}；自动重试已达上限，请重新识别或手动选择专辑"
    return None


def _music_file_key(item: FileItem) -> Tuple[str, str]:
    """
    按存储与规范路径隔离标签快照，远端同名路径不能借用本机文件标签。
    """
    return item.storage or "local", str(Path(item.path)) if item.path else ""


def _release_item_path(item: FileItem) -> Path:
    """
    发行分组只接受已经解析的实际文件路径，不能把空路径解释成当前目录。
    """
    if not item.path:
        raise ValueError("发行分组中的音轨缺少路径")
    return Path(item.path)


def _incomplete_cue_name(directory: Path, reported_incomplete: Callable[[Optional[str]], bool]) -> Optional[str]:
    """
    找出目录中磁盘上已存在、但下载器报告尚未下载完成的 CUE。

    与音频元数据读取扫描 CUE 的范围一致：只看同目录、不以点开头的 ``.cue`` 文件。

    :param directory: 音频所在目录
    :param reported_incomplete: 判断存储路径是否是下载器报告尚未下载完成的文件
    :return: 其中一个未下载完成的 CUE 文件名；没有或目录无法读取时为 None（目录读取失败交给后续读取元数据处理）
    """
    try:
        names = sorted(
            entry.name for entry in directory.iterdir()
            if entry.suffix.casefold() == ".cue" and not entry.name.startswith(".") and entry.is_file()
        )
    except OSError:
        return None
    return next((name for name in names if reported_incomplete(str(directory / name))), None)


def append_cue_companions(
        owner: _TransferOwnerBase,
        items: list[tuple[FileItem, bool]],
        inherited: dict[Tuple[str, str], Any],
        video_source: bool,
        exclude_words: Any,
        reported_incomplete: Optional[Callable[[Optional[str]], bool]] = None,
) -> tuple[list[tuple[FileItem, bool]], dict[Tuple[str, str], Any]]:
    """
    把有效整轨 CUE 排在其音频后归档；分轨 CUE 仅供识别，避免复制失效引用。

    下载器报告音频同目录的 CUE 尚未下载完成时（只选中部分文件的下载器任务），该目录的音频本轮都不整理，CUE 也不补入：
    整轨/分轨的判断和 CUE 里的曲目信息都来自同目录的 CUE，残缺的 CUE 可能解析失败（整理报错）、解析出不全的曲目
    （整轨被当成单曲或分轨归档），或根本找不到对音频的引用（整轨被当成普通音频归档）。等 CUE 下完后的下一轮再整理；
    磁盘上不存在的 CUE（未选中且没有写入数据）不影响解析，不因此延期。被延期的音频不在返回的整理项里。

    :param owner: 整理链实例
    :param items: 已规划的整理项
    :param inherited: 已继承的文件元数据，补入的 CUE 在此登记音频元数据
    :param video_source: 本次请求是否有可靠的视频来源；有则不处理音乐 CUE
    :param exclude_words: 用户的整理过滤规则
    :param reported_incomplete: 判断存储路径是否是下载器报告尚未下载完成的文件；为 None 表示无需过滤
    :return: 补入 CUE 后的整理项（去掉本轮延期的音频）与继承元数据
    """
    if video_source:
        return items, inherited
    result = list(items)
    known = {owner._get_file_key(item) for item, _ in items}
    waiting: set[Tuple[str, str]] = set()
    incomplete_cues: dict[Path, Optional[str]] = {}
    for item, bluray in items:
        if bluray or item.storage != "local" or not item.path or not owner._is_audio_file(item):
            continue
        path = Path(item.path)
        if reported_incomplete is not None and music_cue_enabled():
            if path.parent not in incomplete_cues:
                incomplete_cues[path.parent] = _incomplete_cue_name(path.parent, reported_incomplete)
            if cue_name := incomplete_cues[path.parent]:
                logger.info(f"同目录的 {cue_name} 尚未下载完成，本轮不整理 {path.name}；如未在下载器中选中该 CUE，请选中并等待下载完成")
                waiting.add(owner._get_file_key(item))
                continue
        meta = AudioMetadataHelper.read(path)
        if meta.music_layout != "image_cue" or not meta.cue_filename or meta.organization_error:
            continue
        cue_path = path.parent / meta.cue_filename
        if owner._is_blocked_by_exclude_words(str(cue_path), exclude_words):
            logger.info(f"{cue_path.name} 被用户的整理过滤规则排除，保留源索引")
            continue
        cue_item = owner._transfer_storage_chain().get_item(FileItem(
            storage="local", path=str(cue_path), type="file", name=cue_path.name,
            basename=cue_path.stem, extension=cue_path.suffix.lstrip("."),
        ))
        if not cue_item:
            meta.organization_error = "关联 CUE 已不可读取，请重新预览"
            inherited[owner._get_file_key(item)] = meta
            continue
        key = owner._get_file_key(cue_item)
        if key not in known:
            result.append((cue_item, False))
            known.add(key)
        inherited[key] = deepcopy(meta)
    if waiting:
        result = [entry for entry in result if owner._get_file_key(entry[0]) not in waiting]
    return result, inherited


def restore_music_resource_meta(
        history: Optional[DownloadHistorySnapshot],
        path: Path,
        file_meta: Optional[MetaMusic] = None,
        *,
        storage: Optional[str] = "local",
) -> Optional[MetaMusic]:
    """
    从原始种子主副标题补足文件的发行线索，不复用已丢弃的远端身份。

    专辑字段只传到下载根及其碟片目录；全集或更深的独立专辑目录只继承
    可信艺人。文件曲名、曲序和已有标签不被整包标题覆盖。
    """
    title = str(getattr(history, "torrent_name", None) or "")
    description = str(getattr(history, "torrent_description", None) or "")
    history_type = getattr(history, "type", None)
    if history_type in (MediaType.MOVIE, MediaType.TV, MediaType.MOVIE.value, MediaType.TV.value):
        return file_meta
    if not title and not description:
        return file_meta
    root_text = getattr(history, "path", None)
    root = Path(root_text) if root_text else None
    if root and root != path and not path.is_relative_to(root):
        return file_meta
    resource = MetaMusic.parse_resource(title, description)
    meta = deepcopy(file_meta) if file_meta else (
        AudioMetadataHelper.read(path) if storage == "local" and path.is_file() else AudioMetadataHelper.read_filename(path)
    )
    parent = path.parent.parent if MetaMusic.parse_disc_dir(path.parent.name) else path.parent
    direct_release = bool(root and (root == path or root == parent))
    collection = bool(re.search(
        r"全集|专辑合集|專輯合集|\bdiscography\b|\bcomplete\s+(?:albums?|collection)\b|\d+\s*张专辑",
        f"{title} {description}", re.IGNORECASE,
    ))
    collective = {music_text_key(value) for value in ("Various Artists", "Various", "VA", "群星", "众艺人", "眾藝人")}
    artists = [artist for artist in resource.artists if music_text_key(artist) not in collective]
    if not meta.artists and artists:
        meta.artists = list(artists)
        meta.field_sources["artists"] = "torrent"
    if not meta.album_artist and len(resource.artists) == 1:
        meta.album_artist = resource.artists[0]
        meta.field_sources["album_artist"] = "torrent"
    if direct_release and not collection:
        for key, value in music_credit_values(resource).items():
            if value and not getattr(meta, key):
                setattr(meta, key, value)
                meta.field_sources[key] = "torrent"
        album = resource.album
        if root != path and not resource.track_number:
            album = album or resource.title
        if not meta.album and album:
            meta.album = album
            meta.field_sources["album"] = "torrent"
        if not meta.year and resource.year:
            meta.year = resource.year
            meta.field_sources["year"] = "torrent"
        if not meta.version and resource.version:
            meta.version = resource.version
            meta.field_sources["version"] = "torrent"
    return meta


def _music_directory_consensus(values: list[str], *, artist: bool = False) -> Optional[str]:
    """
    只在同目录至少两个标签高度一致时返回共识值。
    """
    normalized = [
        ("variousartists" if artist and _collective_artist(value) else music_text_key(value), value.strip())
        for value in values
        if value and music_text_key(value)
    ]
    if len(normalized) < 2:
        return None
    counts = Counter(key for key, _value in normalized)
    key, count = counts.most_common(1)[0]
    if count < 2 or count / len(normalized) < 0.8:
        return None
    return next(value for current_key, value in normalized if current_key == key)


def _music_directory_evidence(
        items: list[FileItem], tags_by_file: dict[Tuple[str, str], Optional[MetaMusic]],
) -> Optional[MetaMusic]:
    """
    从同一发行目录的原始音频标签提取可信艺人与专辑共识。
    """
    artist_values: list[str] = []
    track_artists: list[str] = []
    album_values: list[str] = []
    metas: list[MetaMusic] = []
    for item in items:
        if getattr(item, "storage", "local") != "local" or not item.path:
            continue
        tag_meta = tags_by_file.get(_music_file_key(item))
        if not tag_meta:
            continue
        artist = _album_artist(tag_meta, _release_directory(item))
        if artist:
            artist_values.append(artist)
        if tag_meta.album:
            album_values.append(tag_meta.album)
        if len(tag_meta.artists) == 1:
            track_artists.append(tag_meta.artists[0])
        metas.append(tag_meta)
    artist = _music_directory_consensus(artist_values, artist=True)
    track_artist = _music_directory_consensus(track_artists, artist=True)
    album = _music_directory_consensus(album_values)
    if not artist and not album:
        return None
    evidence = MetaMusic(
        artists=[track_artist] if track_artist and not _collective_artist(track_artist) else None,
        album_artist=artist,
        album=album,
    )
    for key in ("musicbrainz_release_id", "musicbrainz_release_group_id", "album_type", "original_year", "release_year"):
        values = {getattr(meta, key) for meta in metas if getattr(meta, key)}
        if len(values) == 1:
            setattr(evidence, key, next(iter(values)))
    secondary = {tuple(meta.secondary_types) for meta in metas if meta.secondary_types}
    if len(secondary) == 1:
        evidence.secondary_types = list(next(iter(secondary)))
    discs = [meta.total_discs or meta.disc_number or 1 for meta in metas]
    discs.extend(MetaMusic.parse_disc_dir(_release_item_path(item).parent.name) or 1 for item in items)
    evidence.total_discs = max(discs, default=1) if max(discs, default=1) > 1 else None
    if evidence.total_discs:
        evidence.field_sources["total_discs"] = (
            "album_tags" if any(meta.total_discs == evidence.total_discs for meta in metas) else "directory"
        )
    return evidence


def _collective_artist(value: Optional[str]) -> bool:
    """
    识别专辑层的群星署名，不把它复制成每首歌曲的演唱者。
    """
    return music_text_key(value) in {
        music_text_key(name) for name in ("Various Artists", "Various", "VA", "群星", "众艺人", "眾藝人")
    }


def _album_artist(meta: MetaMusic, directory: Path) -> Optional[str]:
    """
    专辑署名优先读 Album Artist，明确的合辑标志可补群星，但不改逐曲艺人。
    """
    if meta.album_artist:
        return meta.album_artist
    if "Compilation" in meta.secondary_types:
        return "Various Artists"
    parsed = MetaMusic.parse_album_dir(directory.name)
    if _collective_artist(parsed.get("artist")) and music_text_key(parsed.get("album")) == music_text_key(meta.album):
        return cast(str, parsed["artist"])
    return meta.artists[0] if len(meta.artists) == 1 else None


def _release_signature(meta: MetaMusic, directory: Path) -> tuple[str, str, Any]:
    """
    缺少发行 ID 时，以专辑署名、标题和当前年份限定可关联的标签。
    """
    artist = _album_artist(meta, directory)
    artist_key = "variousartists" if _collective_artist(artist) else music_text_key(artist)
    return artist_key, music_text_key(meta.album), meta.release_year or meta.year


def _rendition_groups(group: list[FileItem], tags: dict[Tuple[str, str], Optional[MetaMusic]]) -> list[list[FileItem]]:
    """
    同一曲序存在多份时按实际编码区分版本，正常混合介质的多碟仍保持一组。
    """
    positions = Counter(
        (meta.disc_number or MetaMusic.parse_disc_dir(_release_item_path(item).parent.name) or 1, meta.track_number)
        for item in group if (meta := tags.get(_music_file_key(item))) and meta.track_number
    )
    if not any(count > 1 for count in positions.values()):
        return [group]
    renditions: dict[tuple[Any, ...], list[FileItem]] = {}
    for item in group:
        meta = tags.get(_music_file_key(item))
        key = (meta.audio_format, meta.bit_depth, meta.sample_rate) if meta else (None,)
        renditions.setdefault(key, []).append(item)
    return list(renditions.values())


def _release_groups(items: list[FileItem], tags_by_file: dict[Tuple[str, str], Optional[MetaMusic]]) -> list[MusicReleaseGroup]:
    """
    优先按具体发行 ID 分组，缺 ID 时按专辑署名、标题及发行年隔离同目录多专辑。
    """
    grouped: dict[tuple[Any, ...], list[FileItem]] = {}
    unassigned: list[FileItem] = []
    known: dict[tuple[str, str, Any], set[str]] = {}
    for item in items:
        meta = tags_by_file.get(_music_file_key(item))
        if meta and meta.musicbrainz_release_id:
            known.setdefault(_release_signature(meta, _release_directory(item)), set()).add(meta.musicbrainz_release_id)
    for item in items:
        meta = tags_by_file.get(_music_file_key(item))
        if not meta:
            unassigned.append(item)
            continue
        signature = _release_signature(meta, _release_directory(item))
        matching_ids = known.get(signature, set())
        key: tuple[Any, ...]
        if meta.musicbrainz_release_id:
            key = ("release", meta.musicbrainz_release_id)
        elif len(matching_ids) == 1:
            key = ("release", next(iter(matching_ids)))
        elif signature[0] and signature[1]:
            key = ("tags", *signature)
        else:
            unassigned.append(item)
            continue
        grouped.setdefault(key, []).append(item)
    if len(grouped) == 1:
        existing = next(iter(grouped.values()))
        album_names = {music_text_key(meta.album) for item in existing if (meta := tags_by_file.get(_music_file_key(item))) and meta.album}
        album_artists = {_album_artist(meta, _release_directory(item)) for item in existing
                         if (meta := tags_by_file.get(_music_file_key(item)))}
        artist_keys = {music_text_key(artist) for artist in album_artists if artist}
        collective = any(_collective_artist(artist) for artist in album_artists)
        directory = MetaMusic.parse_album_dir(_release_directory(existing[0]).name)
        directory_matches = bool(
            (directory.get("artist") or directory.get("year"))
            and music_text_key(directory.get("album")) in album_names
        )
        enough_tags = len(existing) * 2 >= len(items) or directory_matches
        remaining = []
        for item in unassigned:
            meta = tags_by_file.get(_music_file_key(item))
            if not enough_tags:
                remaining.append(item)
                continue
            if meta and not meta.album and meta.artists and not collective and not (
                artist_keys & {music_text_key(artist) for artist in meta.artists}
            ):
                remaining.append(item)
                continue
            if not meta or not meta.album or music_text_key(meta.album) in album_names:
                existing.append(item)
            else:
                remaining.append(item)
        unassigned = remaining
    if unassigned:
        grouped[("unassigned",)] = unassigned
    output = []
    for group in grouped.values():
        for rendition in _rendition_groups(group, tags_by_file):
            root = _release_directory(rendition[0])
            evidence = _music_directory_evidence(rendition, tags_by_file)
            output.append(MusicReleaseGroup(root, tuple(rendition), evidence))
    return output


def _release_root(path: Path) -> Path:
    """
    把 CD/Disc 子目录定位到所属专辑根，不跨越其它子专辑目录。
    """
    parent = path.parent
    return parent.parent if MetaMusic.parse_disc_dir(parent.name) is not None else parent


def _release_directory(item: FileItem) -> Path:
    """
    把 CD/Disc 子目录定位到所属专辑根，不跨越其它子专辑目录。
    """
    return _release_root(_release_item_path(item))


def _apply_music_directory_evidence(
        meta: MetaMusic,
        evidence: Optional[MetaMusic],
) -> MetaMusic:
    """
    仅补齐缺失的作品身份字段，不覆盖单曲原有标签。
    """
    if not evidence:
        return meta
    merged = deepcopy(meta)
    if not merged.artists and evidence.artists:
        merged.artists = list(evidence.artists)
        merged.field_sources["artists"] = "album_tags"
    if not merged.album_artist and evidence.album_artist:
        merged.album_artist = evidence.album_artist
        merged.field_sources["album_artist"] = "album_tags"
    if not merged.album and evidence.album:
        merged.album = evidence.album
        merged.field_sources["album"] = "album_tags"
    for key in ("musicbrainz_release_id", "musicbrainz_release_group_id", "total_discs", "album_type",
                "original_year", "release_year"):
        if not getattr(merged, key) and getattr(evidence, key):
            setattr(merged, key, getattr(evidence, key))
            merged.field_sources[key] = evidence.field_sources.get(key, "album_tags")
    if not merged.secondary_types and evidence.secondary_types:
        merged.secondary_types = list(evidence.secondary_types)
        merged.field_sources["secondary_types"] = "album_tags"
    if not merged.year and (merged.release_year or merged.original_year):
        merged.year = cast(Any, merged.release_year or merged.original_year)
        merged.field_sources["year"] = merged.field_sources.get("release_year", merged.field_sources.get("original_year", "album_tags"))
    return merged


def _apply_music_directory_year(meta: MetaMusic, file_path: Path) -> MetaMusic:
    """
    保留明确的标签发行年，仅用目录年份补正旧版未区分语义的 year。
    """
    if meta.release_year and meta.field_sources.get("release_year") in {"tag", "album_tags"}:
        merged = deepcopy(meta)
        merged.year = cast(Any, meta.release_year)
        merged.field_sources["year"] = meta.field_sources["release_year"]
        return merged
    for parent in list(file_path.parents)[:4]:
        match = re.match(r"^((?:19|20)\d{2})(?:\D|$)", parent.name)
        if not match:
            continue
        merged = deepcopy(meta)
        merged.year = cast(Any, int(match.group(1)))
        merged.field_sources["year"] = "directory"
        return merged
    return meta


def _local_music_context(
        owner: _TransferOwnerBase,
        file_item: FileItem,
        file_path: Path,
        batch_context: MusicBatchContext,
        file_meta: MetaMusic,
) -> Optional[tuple[MetaMusic, MusicInfo]]:
    """
    仅以本地真实标签建立快速整理上下文，不向在线来源确认身份。
    """
    if file_item.storage != "local" or not owner._is_audio_file(file_item):
        return None
    if file_meta.organization_error:
        return file_meta, MusicInfo.from_meta(file_meta)
    if file_meta.music_layout in {"image_cue", "tracks_cue"} and music_tags_are_usable(file_meta):
        return file_meta, _local_music_info(file_meta, "local_cue")
    tags = batch_context.tags_by_file.get(_music_file_key(file_item)) if _music_file_key(file_item) in batch_context.tags_by_file else AudioMetadataHelper.read_tags(file_path)
    if tags:
        tags = deepcopy(tags)
        if owner._get_file_key(file_item) in batch_context.album_main_keys:
            tags = _apply_music_directory_evidence(tags, batch_context.album_evidence_by_main_key.get(owner._get_file_key(file_item)))
    if tags is None or not music_tags_are_usable(tags):
        return None
    meta = tags.apply_path_context(file_path)
    logger.info(f"{file_path.name} 使用完整音频标签整理：{meta.artist} - {meta.title}")
    return meta, _local_music_info(meta, "local_tags")


def _local_music_info(meta: MetaMusic, status: str) -> MusicInfo:
    """
    记录已通过本地整理准入的证据类型，标签即使含MBID也不声明在线确认。
    """
    info = MusicInfo.from_meta(meta)
    info.raw_data["recognition"] = {"status": status}
    return info


def prepare_music_batch_context(
        owner: _TransferOwnerBase,
        file_items: list[tuple[FileItem, bool]],
        batch_mtype: Optional[MediaType],
) -> MusicBatchContext:
    """
    建立同目录音轨、歌词、封面和单音轨目录的批次索引；歧义发行不共享封面。
    """
    context = MusicBatchContext()
    if batch_mtype not in (None, MediaType.MUSIC):
        return context
    main_items_by_dir: dict[Tuple[str, str], list[FileItem]] = {}
    release_items: dict[Tuple[str, str], list[FileItem]] = {}
    for current_item, current_bluray_dir in file_items:
        if not current_bluray_dir and owner._is_media_file(current_item, MediaType.MUSIC):
            main_items_by_dir.setdefault(
                owner._get_file_parent_key(current_item), []
            ).append(current_item)
            if current_item.path:
                release_items.setdefault((current_item.storage or "local", str(_release_directory(current_item))), []).append(current_item)
                if current_item.storage == "local":
                    context.tags_by_file[_music_file_key(current_item)] = AudioMetadataHelper.read_tags(Path(current_item.path))
                    tags = context.tags_by_file[_music_file_key(current_item)] or AudioMetadataHelper.read_filename(Path(current_item.path))
                    cue_meta = AudioMetadataHelper.with_cue_context(Path(current_item.path), tags)
                    if cue_meta.music_layout:
                        context.cue_by_main_key[owner._get_file_key(current_item)] = cue_meta
    context.single_main_keys = {
        owner._get_file_key(items[0])
        for items in release_items.values()
        if len(items) == 1
    }
    for items in release_items.values():
        for group in _release_groups(items, context.tags_by_file):
            evidence = group.evidence
            for item in group.files:
                item_key = owner._get_file_key(item)
                context.release_by_main_key[item_key] = group
                if evidence:
                    context.album_evidence_by_main_key[item_key] = evidence
                if evidence and len(group.files) > 1 and evidence.album and (evidence.album_artist or evidence.artists):
                    context.album_main_keys.add(item_key)
    for current_item, _current_bluray_dir in file_items:
        _bind_music_cover_context(owner, context, current_item, main_items_by_dir)
        if str(current_item.extension or "").casefold() == "cue":
            for main_key, cue_meta in context.cue_by_main_key.items():
                if (cue_meta.music_layout == "image_cue" and current_item.storage == main_key[0]
                        and current_item.path == str(Path(main_key[1]).parent / str(cue_meta.cue_filename))):
                    context.related_main_keys[owner._get_file_key(current_item)] = main_key
        if not owner._is_music_lyrics_file(current_item):
            continue
        related_key = owner._get_related_main_file_key(
            current_item,
            main_items_by_dir.get(owner._get_file_parent_key(current_item), []),
        )
        if related_key:
            context.related_main_keys[owner._get_file_key(current_item)] = related_key
    return context


def _bind_music_cover_context(
        owner: _TransferOwnerBase, context: MusicBatchContext, item: FileItem,
        main_items_by_dir: dict[Tuple[str, str], list[FileItem]],
) -> None:
    """
    只把封面绑定到同目录的唯一物理发行，避免多专辑目录共享错图。
    """
    if not owner._is_music_cover_file(item):
        return
    main_items = main_items_by_dir.get(owner._get_file_parent_key(item), [])
    groups = {context.release_by_main_key[owner._get_file_key(main)].preview_id for main in main_items}
    if len(groups) == 1:
        context.related_main_keys[owner._get_file_key(item)] = owner._get_file_key(main_items[0])


def _apply_grouped_music_album_evidence(
    context: MusicBatchContext,
    key: tuple[str, str],
    meta: MetaMusic,
    info: MusicInfo,
) -> tuple[MetaMusic, MusicInfo]:
    """
    把多音轨标签共识应用到专辑字段，保留字段来源和明确的版本类型。
    """
    meta, info = deepcopy(meta), deepcopy(info)
    evidence = context.album_evidence_by_main_key.get(key)
    for name in ("album", "album_artist", "total_discs"):
        value = getattr(evidence, name, None)
        if value:
            setattr(meta, name, value)
            setattr(info, name, value)
            source = evidence.field_sources.get(name, "album_tags") if evidence else "album_tags"
            meta.field_sources[name] = info.field_sources[name] = source
    if meta.year:
        info.year = meta.year
    if meta.album_type:
        info.album_type = meta.album_type
        info.field_sources["album_type"] = meta.field_sources.get("album_type", "album_tags")
    elif str(info.album_type or "").casefold() not in {"ep", "broadcast", "other"}:
        # 未声明具体类型的多音轨标签共识沿用 Album 兜底，不能覆盖已声明的 EP/Single。
        info.album_type = "Album"
        info.field_sources["album_type"] = "album_tags"
    if meta.secondary_types:
        info.secondary_types = list(meta.secondary_types)
        info.field_sources["secondary_types"] = meta.field_sources.get("secondary_types", "album_tags")
    return meta, info


def _album_artist_is_declared(meta: MetaMusic, directory: Path) -> bool:
    """
    专辑署名是否已由标签、合辑标志或目录群星署名明确给出。
    """
    if meta.album_artist or "Compilation" in meta.secondary_types:
        return True
    parsed = MetaMusic.parse_album_dir(directory.name)
    return bool(
        _collective_artist(parsed.get("artist"))
        and music_text_key(parsed.get("album")) == music_text_key(meta.album)
    )


def _album_artist_intersection(
        context: MusicBatchContext,
        key: Tuple[str, str],
        meta: MetaMusic,
) -> Optional[str]:
    """
    同一目录组全部曲目唯一共同的非群星艺人；缺曲、无交集或多人共同时不回退。

    专辑署名缺失会让分组按不同署名拆开，因此按目录组而非发行 ID 取全集；
    同目录下专辑名不同的版本仍相互隔离。标签里的合作曲可能把多位艺人写成
    单个署名（如 ``A&B``），先按支持的分隔符展开成单个艺人再取交集。
    """
    storage, path_text = key
    directory = _release_root(Path(path_text))
    album_key = music_text_key(meta.album)
    artists_by_track: list[dict[str, str]] = []
    for peer_key, peer_meta in context.tags_by_file.items():
        if peer_key[0] != storage or not peer_meta or not peer_meta.artists:
            continue
        if _release_root(Path(peer_key[1])) != directory:
            continue
        if album_key and peer_meta.album and music_text_key(peer_meta.album) != album_key:
            continue
        artists: dict[str, str] = {}
        for credit in peer_meta.artists:
            for artist in split_music_artist_credit(credit or ""):
                artist_key = music_text_key(artist)
                if artist_key and not _collective_artist(artist):
                    artists.setdefault(artist_key, artist.strip())
        if not artists:
            return None
        artists_by_track.append(artists)
    if len(artists_by_track) < 2:
        return None
    common = set(artists_by_track[0])
    for artists in artists_by_track[1:]:
        common &= set(artists)
    if len(common) != 1:
        return None
    return artists_by_track[0][next(iter(common))]


def _apply_release_album_artist_fallback(
        context: MusicBatchContext,
        key: Tuple[str, str],
        meta: MetaMusic,
        info: MusicInfo,
        directory: Path,
) -> tuple[MetaMusic, MusicInfo]:
    """
    专辑署名不可用时，以同目录组全部曲目唯一共同的非群星艺人兜底。

    已有 Album Artist、合辑和目录群星署名不进入此回退；单艺人合计仍得到
    同一结果，因此单艺人专辑的命名与写标签行为保持不变。
    """
    if info.album_artist or _album_artist_is_declared(meta, directory):
        return meta, info
    artist = _album_artist_intersection(context, key, meta)
    if not artist:
        return meta, info
    meta, info = deepcopy(meta), deepcopy(info)
    meta.album_artist = info.album_artist = artist
    meta.field_sources["album_artist"] = info.field_sources["album_artist"] = "album_tags"
    return meta, info


def _simplify_music_group_context(
    owner: _TransferOwnerBase,
    meta: MetaMusic,
    info: MusicInfo,
    *,
    local: bool,
    grouped: bool,
) -> tuple[MetaMusic, MusicInfo]:
    """
    整理本地标签或分组专辑元数据，并同步可能更新的目录上下文。
    """
    if not (local or grouped):
        return meta, info
    info = cast(MusicInfo, owner._transfer_media_chain()._simplify_recognized_music_info(info))
    meta = deepcopy(meta)
    for name in ("title", "artists", "album", "album_artist"):
        setattr(meta, name, deepcopy(getattr(info, name)))
    finalized = owner._finalize_recognition_result(
        info, **({"allow_enrichment": False} if local else {"refresh": True}),
    )
    if isinstance(finalized, MusicInfo):
        info = finalized
    if not local and grouped and not info.classification and info.album_type == "Album":
        # 没有装配分类服务的旧调用方保留兼容目录；真实策略结果不能被硬编码覆盖。
        info.set_library_category("Album")
    return meta, info


def _normalize_music_group_artist_names(
    owner: _TransferOwnerBase,
    context: MusicBatchContext,
    meta: MetaMusic,
    info: MusicInfo,
) -> tuple[MetaMusic, MusicInfo]:
    """
    使用批次共享的艺人解析器统一标签和命名上下文中的显示名。
    """
    media_chain = owner._transfer_media_chain()
    if context.artist_name_normalizer is None:
        context.artist_name_normalizer = media_chain._music_artist_name_normalizer()
    if context.artist_name_normalizer is None:
        return meta, info
    info = context.artist_name_normalizer.normalize(info)
    info = cast(MusicInfo, media_chain._simplify_recognized_music_info(info))
    meta = deepcopy(meta)
    for name in ("title", "artists", "album", "album_artist"):
        setattr(meta, name, deepcopy(getattr(info, name)))
    return meta, info


def _music_album_track_context(
    owner: _TransferOwnerBase,
    item: FileItem,
    meta: MetaMusic,
    info: MusicInfo,
) -> tuple[MetaMusic, MusicInfo]:
    """
    未逐曲对齐的专辑身份只提供专辑信息，分轨曲名和位置沿用文件证据。

    先保存专辑标题再回填曲目字段，避免名称规范化把包级标题写回每首歌曲。
    已确认的单曲及整轨 CUE 不进入此回落；没有有效曲名时在文件副作用前拒绝整理。
    返回独立副本，不修改批次共享的下载或手选媒体对象。
    """
    if (
        info.music_type != MUSIC_ENTITY_ALBUM or meta.music_layout == "image_cue"
        or not owner._is_audio_file(item)
    ):
        return meta, info
    meta, info = deepcopy(meta), deepcopy(info)
    info.album = info.album or info.title
    for name in ("title", "track_number", "disc_number"):
        setattr(info, name, deepcopy(getattr(meta, name)))
        info.field_sources.pop(name, None)
        if name in meta.field_sources:
            info.field_sources[name] = meta.field_sources[name]
    if music_track_title_is_weak(meta):
        meta.organization_error = meta.organization_error or (
            "专辑曲目未可靠匹配，音频标签和文件名均无法确定曲名，请补充标签或手动选择曲目"
        )
        info.organization_error = meta.organization_error
        logger.warning(f"{item.name} {meta.organization_error}")
    else:
        logger.warning(f"{item.name} 未获得可靠的逐曲匹配，保留文件曲名、碟号和曲序：{meta.title}")
    return meta, info


def _finalize_music_group_context(
    owner: _TransferOwnerBase,
    context: MusicBatchContext,
    item: FileItem,
    meta: Any,
    info: Optional[Union[MediaInfo, MusicInfo]],
    *,
    local: bool,
    preserve_selection: bool,
    authoritative: bool = False,
) -> tuple[Any, Optional[Union[MediaInfo, MusicInfo]]]:
    """
    统一同一发行的专辑名称、简体展示与分类，保留各曲艺人及用户明确选择。

    ``authoritative`` 为真时，插件专辑级身份已确定为权威来源，本地多音轨标签共识
    不得再覆盖专辑名称、专辑艺人和总碟数；逐曲曲名、碟号与曲序仍以本地文件为准。
    """
    if not isinstance(meta, MetaMusic) or not isinstance(info, MusicInfo):
        return meta, info
    recognition = info.raw_data.get("recognition")
    if isinstance(recognition, dict) and recognition.get("status") in BLOCKING_MUSIC_RECOGNITION_STATES:
        return meta, info
    meta, info = _music_album_track_context(owner, item, meta, info)
    if meta.organization_error:
        return meta, info
    key = owner._get_file_key(item)
    grouped = key in context.album_main_keys and not preserve_selection
    if grouped and not authoritative:
        meta, info = _apply_grouped_music_album_evidence(context, key, meta, info)
    if local:
        meta, info = _apply_release_album_artist_fallback(
            context, key, meta, info, _release_directory(item),
        )
    meta, info = _simplify_music_group_context(owner, meta, info, local=local, grouped=grouped)
    if owner.runtime_config.music_artist_canonical_name:
        meta, info = _normalize_music_group_artist_names(owner, context, meta, info)
    return meta, info


_MUSICBRAINZ_ID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _plugin_identity_ids(
    result: Any,
) -> tuple[Optional[str], Optional[str], Optional[dict[str, Any]], str]:
    """
    从插件返回事件中读取 MusicBrainz 发行组、发行版 ID、专辑级字段包与来源名称。
    """
    data = getattr(result, "event_data", None) if result else None
    if isinstance(data, MusicIdentityResolveEventData):
        return data.release_group_id, data.release_id, data.mediainfo, data.source or "未知插件"
    if isinstance(data, dict):
        return (
            data.get("release_group_id"),
            data.get("release_id"),
            data.get("mediainfo"),
            data.get("source") or "未知插件",
        )
    return None, None, None, "未知插件"


def _resolve_plugin_music_identity(
        owner: _TransferOwnerBase,
        file_item: FileItem,
        file_path: Path,
        file_meta: MetaMusic,
        track_count: int,
) -> Optional[dict[str, Any]]:
    """广播音乐身份解析事件，返回含发行组/发行版 ID、专辑级 mediainfo 与来源的 hint，或 None。"""
    if not eventmanager.check(ChainEventType.MusicIdentityResolve):
        return None
    try:
        payload = MusicIdentityResolveEventData(
            fileitem=file_item,
            path=str(file_path),
            directory=str(file_path.parent),
            title=file_meta.title,
            album=file_meta.album,
            album_artist=file_meta.album_artist,
            artists=list(file_meta.artists or []),
            year=file_meta.year,
            isrc=file_meta.isrc,
            track_number=file_meta.track_number,
            disc_number=file_meta.disc_number,
            duration=file_meta.duration,
            album_type=file_meta.album_type,
            music_type=file_meta.music_type,
            track_count=track_count,
        )
        result = eventmanager.send_event(ChainEventType.MusicIdentityResolve, payload)
        release_group_id, release_id, mediainfo, source = _plugin_identity_ids(result)
        raw_ids = [value for value in (release_group_id, release_id) if value]
        if not raw_ids:
            return None
        if not all(isinstance(value, str) and _MUSICBRAINZ_ID_PATTERN.match(value) for value in raw_ids):
            logger.warning(f"{file_path.name} 插件提供的音乐身份不是合法 MusicBrainz ID，已忽略：{release_id or release_group_id}")
            return None
        hint = {
            "release_group_id": release_group_id,
            "release_id": release_id,
            "mediainfo": mediainfo if isinstance(mediainfo, dict) and mediainfo else None,
            "source": source,
        }
        logger.info(f"{file_path.name} 插件提供音乐身份：{source} {release_id or release_group_id}")
        return hint
    except Exception as err:  # pylint: disable=broad-except
        logger.warning(f"{file_path.name} 插件音乐身份解析失败，回落原有流程：{err}")
        return None


def _apply_plugin_identity(
        owner: _TransferOwnerBase,
        file_item: FileItem,
        file_path: Path,
        file_meta: MetaMusic,
        hint: dict[str, Any],
) -> Optional[tuple[MetaMusic, MusicInfo]]:
    """
    以插件给出的 MusicBrainz ID 触发原生专辑目录识别，逐曲对位成功后按手动选定语义合并；
    逐曲对位失败时退回插件回写的专辑级 mediainfo 身份兜底，仍然不可用则回落原有流程。
    """
    for key, hint_value in (
            ("musicbrainz_release_id", hint.get("release_id")),
            ("musicbrainz_release_group_id", hint.get("release_group_id")),
    ):
        current = getattr(file_meta, key, None)
        if current and hint_value and str(current).casefold() != str(hint_value).casefold():
            logger.debug(f"{file_path.name} 本地标签已有不同发行身份，忽略插件音乐身份")
            return None
    release_group_id = hint.get("release_group_id") or hint.get("release_id") or ""
    # 第一段（B）：原生目录识别 + 严格逐曲对位，成功即以手动选定发行版语义合并。
    media_chain = owner._transfer_media_chain()
    album = media_chain.get_music_album(
        MediaSource.MusicBrainz,
        release_group_id,
        musicbrainz_release_id=hint.get("release_id"),
    )
    if not album or not album.tracks:
        logger.debug(f"{file_path.name} 插件音乐身份取专辑详情失败，回落原有流程")
    else:
        try:
            aligned = media_chain._align_selected_music_album([file_path], album, track_match="strict")
        except Exception as err:  # pylint: disable=broad-except
            logger.debug(f"{file_path.name} 插件音乐身份曲目对位失败，回落原有流程：{err}")
        else:
            info = aligned.get(str(file_path.resolve()))
            if info and info.media_id:
                return cast(
                    tuple[MetaMusic, MusicInfo],
                    owner._merge_music_track_context(file_meta, info, selected_release=True),
                )
            logger.debug(f"{file_path.name} 插件音乐身份未能对位到具体曲目，回落原有流程")
    # 第二段（A）：逐曲对位失败时，采用插件回写的专辑级身份作为权威兜底。
    try:
        mediainfo = hint.get("mediainfo")
        if not mediainfo:
            return None
        info = MusicInfo.from_dict(mediainfo)
        info.media_source = MediaSource.MusicBrainz
        if not info.media_id:
            info.media_id = release_group_id
        info.raw_data["music_identity_authoritative"] = True
        info.raw_data["music_identity_source"] = hint.get("source")
        finalized = owner._finalize_recognition_result(info, allow_enrichment=False)
        if isinstance(finalized, MusicInfo):
            info = finalized
        logger.info(f"{file_path.name} 插件音乐身份逐曲对位失败，采用专辑级身份兜底：{release_group_id}")
        return cast(
            tuple[MetaMusic, MusicInfo],
            owner._merge_music_track_context(file_meta, info, selected_release=False),
        )
    except Exception as err:  # pylint: disable=broad-except
        logger.debug(f"{file_path.name} 插件音乐身份专辑级兜底失败，回落原有流程：{err}")
        return None


def _apply_cue_music_context(
        file_meta: Any,
        task_mediainfo: Optional[Union[MediaInfo, MusicInfo]],
        cue_meta: MetaMusic,
        selected_context: bool,
) -> Any:
    """
    用整轨 CUE 结构覆盖本地元数据；已选中上下文时只合并 CUE 结构并保留原错误。
    """
    incoming_error = file_meta.organization_error if isinstance(file_meta, MetaMusic) else None
    if selected_context and isinstance(file_meta, MetaMusic):
        file_meta = deepcopy(file_meta)
        for name in ("music_layout", "cue_filename", "cue_tracks", "organization_error"):
            setattr(file_meta, name, deepcopy(getattr(cue_meta, name)))
        if cue_meta.music_layout == "image_cue":
            file_meta.track_number = None
            if isinstance(task_mediainfo, MusicInfo) and task_mediainfo.music_type != "album":
                file_meta.organization_error = "整轨 CUE 包含多首歌曲，请选择专辑身份整理"
    else:
        file_meta = deepcopy(cue_meta)
    if incoming_error:
        file_meta.organization_error = incoming_error
    return file_meta


def _apply_plugin_music_identity_context(
        owner: _TransferOwnerBase,
        *,
        task_mediainfo: Optional[Union[MediaInfo, MusicInfo]],
        batch_context: MusicBatchContext,
        file_item: FileItem,
        file_path: Path,
        file_meta: Any,
) -> Optional[tuple[MetaMusic, MusicInfo]]:
    """
    本地无识别结果时向插件请求音乐身份并应用；
    未触发、插件未给出可用身份或逐曲对位失败时返回 None，回落原有流程。
    """
    if (
            task_mediainfo
            or not isinstance(file_meta, MetaMusic)
            or file_item.storage != "local"
    ):
        return None
    hint = _resolve_plugin_music_identity(
        owner, file_item, file_path, file_meta,
        track_count=len(batch_context.tags_by_file) or 1,
    )
    if not hint:
        return None
    plugin_context = _apply_plugin_identity(owner, file_item, file_path, file_meta, hint)
    if not plugin_context:
        logger.debug(f"{file_path.name} 插件音乐身份未通过对位，回落原有流程")
    return plugin_context


def resolve_music_batch_file_context(
        owner: _TransferOwnerBase,
        *,
        batch_context: MusicBatchContext,
        file_item: FileItem,
        file_path: Path,
        file_meta: Any,
        selected_tracks: dict[str, MusicInfo],
        fallback: Optional[Union[MediaInfo, MusicInfo]],
        discard_shared_identity: bool,
        multi_track_batch: bool,
        release_regions: Optional[list[str]],
        release_scripts: Optional[list[str]],
        manual_recording: bool = False,
) -> tuple[Any, Optional[Union[MediaInfo, MusicInfo]]]:
    """
    解析一项音乐上下文，并让同名歌词复用主音轨结果。

    :param manual_recording: 单音轨手动整理时，允许用明确选择的录音信息覆盖文件名和目录推断值
    """
    file_key = owner._get_file_key(file_item)
    related_key = batch_context.related_main_keys.get(file_key)
    related_context = (
        batch_context.resolved_contexts.get(related_key)
        if related_key
        else None
    )
    if related_context:
        return deepcopy(related_context[0]), deepcopy(related_context[1])

    file_meta, task_mediainfo = owner._selected_music_task_context(
        file_item,
        file_path,
        file_meta,
        selected_tracks,
        fallback,
        manual_recording=manual_recording,
    )
    selected_context = task_mediainfo is not None
    cue_meta = batch_context.cue_by_main_key.get(file_key)
    if cue_meta:
        file_meta = _apply_cue_music_context(
            file_meta, task_mediainfo, cue_meta, selected_context,
        )
    plugin_context = _apply_plugin_music_identity_context(
        owner,
        task_mediainfo=task_mediainfo,
        batch_context=batch_context,
        file_item=file_item,
        file_path=file_path,
        file_meta=file_meta,
    )
    if plugin_context:
        file_meta, task_mediainfo = plugin_context
    local_context = (
        _local_music_context(owner, file_item, file_path, batch_context, file_meta)
        if not task_mediainfo and isinstance(file_meta, MetaMusic)
        else None
    )
    if local_context:
        file_meta, task_mediainfo = local_context
    if isinstance(file_meta, MetaMusic):
        file_key = owner._get_file_key(file_item)
        file_meta = _apply_music_directory_evidence(
            file_meta,
            batch_context.album_evidence_by_main_key.get(file_key),
        )
        if discard_shared_identity and not local_context and not plugin_context:
            file_meta = _apply_music_directory_year(file_meta, file_path)
    if not task_mediainfo and isinstance(file_meta, MetaMusic):
        file_meta, task_mediainfo = _recognize_music_batch_file(
            owner,
            batch_context=batch_context,
            file_item=file_item,
            file_path=file_path,
            file_meta=file_meta,
            discard_shared_identity=discard_shared_identity,
            multi_track_batch=multi_track_batch,
            release_regions=release_regions,
            release_scripts=release_scripts,
        )
    if discard_shared_identity and not local_context and not plugin_context and isinstance(file_meta, MetaMusic):
        # 目录年份是当前下载包/发行目录的本地强证据。目录级或逐曲远端识别
        # 可能再次用再版年份覆盖前面已经纠正的年份，因此在所有识别层结束后
        # 重放一次目录年份约束。显式指定 MusicBrainz 身份时不会进入此分支。
        file_meta = _apply_music_directory_year(file_meta, file_path)
        if isinstance(task_mediainfo, MusicInfo) and file_meta.year:
            task_mediainfo = deepcopy(task_mediainfo)
            task_mediainfo.year = file_meta.year
    file_meta, task_mediainfo = _finalize_music_group_context(
        owner, batch_context, file_item, file_meta, task_mediainfo,
        local=bool(local_context), preserve_selection=selected_context or bool(plugin_context),
        authoritative=bool(
            plugin_context
            and isinstance(plugin_context[1], MusicInfo)
            and plugin_context[1].raw_data.get("music_identity_authoritative")
        ),
    )
    if (
            owner._is_audio_file(file_item)
            and isinstance(file_meta, MetaMusic)
            and isinstance(task_mediainfo, MusicInfo)
    ):
        batch_context.resolved_contexts[owner._get_file_key(file_item)] = (
            deepcopy(file_meta),
            deepcopy(task_mediainfo),
        )
    return file_meta, task_mediainfo


def _recognize_music_batch_file(
        owner: _TransferOwnerBase,
        *,
        batch_context: MusicBatchContext,
        file_item: FileItem,
        file_path: Path,
        file_meta: MetaMusic,
        discard_shared_identity: bool,
        multi_track_batch: bool,
        release_regions: Optional[list[str]],
        release_scripts: Optional[list[str]],
) -> tuple[MetaMusic, Optional[MusicInfo]]:
    """
    按专辑、曲目证据和单音轨目录结构依次补齐音乐身份。
    """
    file_meta, task_mediainfo = owner._match_music_album_context(
        file_item,
        file_path,
        file_meta,
        release_regions,
        release_scripts,
        release_group=batch_context.release_by_main_key.get(owner._get_file_key(file_item)),
    )
    if not task_mediainfo and discard_shared_identity and owner._is_audio_file(file_item):
        file_meta, task_mediainfo = owner._match_music_recording_context(
            file_item,
            file_path,
            file_meta,
        )
    if task_mediainfo or not discard_shared_identity:
        return file_meta, task_mediainfo

    task_mediainfo = owner._music_info_from_meta(file_meta)
    if (
            multi_track_batch
            and owner._get_file_key(file_item) in batch_context.album_main_keys
    ):
        task_mediainfo.album_type = file_meta.album_type or "Album"
        finalized = owner._finalize_recognition_result(task_mediainfo, allow_enrichment=False)
        if isinstance(finalized, MusicInfo):
            task_mediainfo = finalized
        if not task_mediainfo.library_category and not task_mediainfo.classification:
            task_mediainfo.set_library_category(task_mediainfo.album_type)
        return file_meta, task_mediainfo
    if owner._get_file_key(file_item) not in batch_context.single_main_keys:
        return file_meta, task_mediainfo

    # 远端识别均未命中时，仅单音轨子目录可安全按 Single 兜底；
    # 多音轨目录仍保持未识别，避免把缺失专辑误判为单曲。
    task_mediainfo.album_type = file_meta.album_type or "Single"
    finalized = owner._finalize_recognition_result(task_mediainfo, allow_enrichment=False)
    if isinstance(finalized, MusicInfo):
        task_mediainfo = finalized
    if not task_mediainfo.library_category and not task_mediainfo.classification:
        # 隔离测试可能没有装配分类服务，保留旧分类路径作为测试兼容。
        task_mediainfo.set_library_category(task_mediainfo.album_type)
    return file_meta, task_mediainfo
