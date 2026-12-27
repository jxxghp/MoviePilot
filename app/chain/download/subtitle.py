"""
字幕获取、解压和存储 owner。
"""

from __future__ import annotations

import re
import shutil
import tempfile
import time
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any, Callable, List, Optional, Tuple, Union, cast

from app.application.configuration import get_chain_runtime_config_snapshot
from app.application.directory import (
    DirectoryHelper,
    build_media_download_path,
    specified_download_save_path,
    validate_download_save_path,
)
from app.application.torrent.download import TorrentHelper
from app.chain.download.contract import (
    SiteSubtitleContentPending as SiteSubtitleContentPending,
)
from app.chain.download.contract import _DownloadOwnerBase
from app.chain.download.ports import (
    DownloadArchivePort,
    DownloadResponsePort,
    _close_download_response,
    _download_ports_snapshot,
)
from app.chain.media import MediaChain
from app.chain.storage import StorageChain
from app.domain import site as site_rules
from app.domain.context import (
    Context,
    MediaInfo,
    SubtitleInfo,
)
from app.domain.metainfo import MetaInfo
from app.foundation.url import UrlUtils
from app.runtime.log import logger
from app.schemas.file import FileItem as _SchemaFileItem
from app.schemas.file import FileURI
from app.schemas.system import TransferDirectoryConf as _SchemaTransferDirectoryConf
from app.schemas.types import (
    MediaSource,
    MediaType,
)

if TYPE_CHECKING:
    from app.application.history import TransferHistorySnapshot
    from app.schemas.transfer import DownloaderTorrent

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _normalize_storage_path(raw_path: object) -> Tuple[Optional[str], Optional[Path]]:
    """
    规范化下载器返回的路径或存储 URI，使 Linux 宿主也能按层级比较远程 Windows 路径。

    :param raw_path: 下载器返回的原始路径或带存储前缀的 URI
    :return: 存储标识与规范化后的路径；输入为空或路径为空时返回 (None, None)
    """
    if not raw_path:
        return None, None
    uri = FileURI.from_uri(str(raw_path))
    if not uri.path:
        return None, None
    path_text = uri.path
    if _WINDOWS_DRIVE_RE.match(path_text):
        posix = PureWindowsPath(path_text).as_posix()
        path_text = f"{posix[0].upper()}{posix[1:]}"
    return uri.storage or "local", Path(path_text)


def _torrent_content_pending(torrent: Any, folder_name: str) -> bool:
    """
    判断任务内容是否仍在最终保存目录之外的临时目录。

    下载器完成后只迁移种子自身的文件，提前写入临时目录的字幕会被遗留。
    临时目录可能是保存目录的子目录，因此按相对层级判断，不能只比较路径前缀。

    :param torrent: 下载器任务信息
    :param folder_name: 种子根目录名，单文件种子为空
    :return: 内容尚未迁入最终保存目录时为 True；信息不足时为 False
    """
    content_storage, content = _normalize_storage_path(getattr(torrent, "content_path", None))
    save_storage, save = _normalize_storage_path(getattr(torrent, "save_path", None))
    if content is None or save is None:
        return False
    if content_storage != save_storage or not content.is_relative_to(save):
        # 已下完但仍在迁移的任务也会被归一为已完成，不能凭进度放行。
        return True
    if (getattr(torrent, "progress", None) or 0) >= 100:
        return False
    parts = content.relative_to(save).parts
    return len(parts) > 1 and parts[0] != folder_name


def _resolve_torrent_content_dir(
    list_torrents: Callable[..., Optional[List[DownloaderTorrent]]],
    *,
    download_hash: Optional[str],
    downloader: Optional[str],
    default_storage: str,
    folder_name: str = "",
) -> Tuple[Optional[str], Optional[Path]]:
    """
    查询下载器当前内容路径，返回其父目录和对应存储。

    下载器启用 TempPath 时，任务的 content_path 在完成前可能位于
    save_path 之外；此时抛出 SiteSubtitleContentPending，由调用方等待内容迁出。

    :param list_torrents: 下载器任务查询回调
    :param download_hash: 下载器任务哈希
    :param downloader: 下载器名称
    :param default_storage: 未携带存储前缀时的默认存储标识
    :param folder_name: 种子根目录名，单文件种子为空
    :return: 内容所在存储标识及父目录；无法查询时返回 (None, None)
    :raises SiteSubtitleContentPending: 下载内容仍在下载器临时目录
    """
    if not download_hash:
        return None, None
    try:
        torrents = list_torrents(
            hashs=[download_hash],
            downloader=downloader,
        )
    except Exception as err:
        logger.debug(f"查询下载任务实际内容路径失败：{str(err)}")
        return None, None
    if not torrents:
        return None, None

    torrent = next(
        (
            item for item in torrents
            if str(getattr(item, "hash", "")) == str(download_hash)
        ),
        torrents[0],
    )
    if _torrent_content_pending(torrent, folder_name):
        raise SiteSubtitleContentPending(
            f"下载内容仍在临时目录，等待迁入保存目录后再下载站点字幕：{torrent.content_path}"
        )
    content_storage, content = _normalize_storage_path(getattr(torrent, "content_path", None))
    if content is None:
        return None, None
    storage = content_storage or default_storage
    if storage == "local" and default_storage != "local":
        storage = default_storage
    # content_path 指向单文件时是文件本身，指向多文件种子时是根目录；
    # 统一返回其父目录，保留下方按 folder_name 拼接的既有路径规则。
    content_dir = content.parent
    return storage, content_dir


def _resolve_site_subtitle_target_dir(
    *,
    download_dir: Path,
    folder_name: str,
    download_hash: Optional[str],
    downloader: Optional[str],
    list_torrents: Callable[..., Optional[List[DownloaderTorrent]]],
) -> Tuple[Optional[str], Optional[Path]]:
    """
    结合下载器当前内容路径解析字幕目录，避免已包含的种子目录名被重复追加。

    :param download_dir: 预期保存根目录
    :param folder_name: 种子根目录名，单文件种子为空
    :param download_hash: 下载器任务哈希
    :param downloader: 下载器名称
    :param list_torrents: 下载器任务查询回调
    :return: 存储标识与最终字幕落盘目录；下载目录为空时返回 (None, None)
    :raises SiteSubtitleContentPending: 下载内容仍在下载器临时目录
    """
    file_uri = FileURI.from_uri(download_dir.as_posix())
    storage = file_uri.storage or "local"
    if not file_uri.path:
        logger.error("下载目录路径为空，无法保存字幕")
        return None, None
    download_dir = Path(file_uri.path)
    content_storage, content_dir = _resolve_torrent_content_dir(
        list_torrents,
        download_hash=download_hash,
        downloader=downloader,
        default_storage=storage,
        folder_name=folder_name,
    )
    if content_dir:
        storage = content_storage or storage
        # content_path 指向同名目录内的单文件时，父目录已经是种子根目录。
        if folder_name and content_dir.name == folder_name:
            return storage, content_dir
        download_dir = content_dir
    return storage, download_dir / folder_name


def _get_completed_transfer_histories(
    repository: Any,
    download_hash: Optional[str],
) -> Optional[List[TransferHistorySnapshot]]:
    """
    读取同一下载任务已成功整理的源文件与目标文件对应关系。
    """
    if not download_hash:
        return []
    try:
        return [
            history
            for history in repository.list_by_hash(download_hash)
            if history.status and history.src and history.dest
        ]
    except Exception as err:
        logger.debug(f"查询下载任务整理历史失败：{str(err)}")
        return None


def _prepare_site_subtitle_directory(
    *,
    storage_chain: StorageChain,
    storage: str,
    target_dir: Path,
    transfer_history_repository: Any,
    download_hash: Optional[str],
) -> Tuple[Optional[_SchemaFileItem], bool]:
    """
    等待下载目录或为已整理任务恢复空目录，仅返回字幕落盘所需状态。
    """
    working_dir_item = None
    video_already_transferred = False
    for attempt in range(30):
        found = storage_chain.get_file_item(storage, target_dir)
        if found:
            working_dir_item = found
            histories = _get_completed_transfer_histories(
                transfer_history_repository,
                download_hash,
            )
            video_already_transferred = bool(histories)
            break
        if attempt == 0:
            histories = _get_completed_transfer_histories(
                transfer_history_repository,
                download_hash,
            )
            if histories:
                try:
                    working_dir_item = storage_chain.get_folder(storage, target_dir)
                except Exception as err:
                    logger.error(f"重建已整理任务下载目录失败：{target_dir} - {err}")
                video_already_transferred = bool(histories)
                if working_dir_item:
                    logger.info(f"下载源目录已被整理清理，重建下载目录以保存字幕：{target_dir}")
                    break
        time.sleep(1)
    if not working_dir_item:
        histories = _get_completed_transfer_histories(
            transfer_history_repository,
            download_hash,
        )
        if histories:
            try:
                working_dir_item = storage_chain.get_folder(storage, target_dir)
            except Exception as err:
                logger.error(f"重建已整理任务下载目录失败：{target_dir} - {err}")
            video_already_transferred = bool(histories)
            if working_dir_item:
                logger.info(f"下载源目录已被整理清理，重建下载目录以保存字幕：{target_dir}")
    return working_dir_item, video_already_transferred


def _enqueue_completed_site_subtitles(
    *,
    storage_chain: StorageChain,
    working_dir_item: _SchemaFileItem,
    context: Context,
    download_hash: Optional[str],
    downloader: Optional[str],
    is_subtitle_file: Callable[[str], bool],
) -> None:
    """
    把已整理任务下载目录中的站点字幕送入标准整理队列。
    """
    try:
        subtitle_items = [
            item
            for item in storage_chain.list_files(working_dir_item, recursion=False) or []
            if item.type == "file"
            and is_subtitle_file(item.name or Path(item.path or "").name)
        ]
    except Exception as err:
        logger.error(f"读取已整理下载目录中的字幕文件失败：{err}")
        return
    if not subtitle_items:
        return

    from app.chain.transfer.facade import TransferChain

    mediainfo = context.media_info
    media_type = getattr(mediainfo, "type", None)
    if media_type in (None, MediaType.UNKNOWN):
        media_type = getattr(context.meta_info, "type", None)
    transfer_chain = TransferChain()
    for subtitle_item in subtitle_items:
        try:
            success, message = transfer_chain.do_transfer(
                fileitem=subtitle_item,
                mediainfo=mediainfo,
                mtype=media_type,
                downloader=downloader,
                download_hash=download_hash,
                background=True,
            )
            if not success:
                logger.warn(f"站点字幕加入整理队列失败：{subtitle_item.path} - {message}")
        except Exception as err:
            logger.error(f"站点字幕加入整理队列异常：{subtitle_item.path} - {err}", exc_info=True)


class DownloadSubtitleOwner(_DownloadOwnerBase):
    """
    字幕获取、解压和存储 owner。
    """

    _SUBTITLE_ARCHIVE_FORMATS = {
        ".zip": "zip",
        ".rar": "rar",
    }

    @staticmethod
    def _safe_subtitle_file_name(file_name: str, fallback_name: str) -> str:
        """
        生成安全的字幕文件名。
        """
        file_name = Path((file_name or fallback_name).replace("\\", "/")).name
        if file_name in ("", ".", ".."):
            file_name = Path(fallback_name).name
        if not Path(file_name).suffix and Path(fallback_name).suffix:
            file_name = f"{file_name}{Path(fallback_name).suffix}"
        return file_name

    @classmethod
    def _is_subtitle_archive(cls, file_name: str) -> bool:
        """
        判断是否为字幕压缩包。
        """
        return Path(file_name).suffix.lower() in cls._SUBTITLE_ARCHIVE_FORMATS

    @classmethod
    def _subtitle_archive_format(cls, file_name: str) -> Optional[str]:
        """
        获取字幕压缩包格式。
        """
        return cls._SUBTITLE_ARCHIVE_FORMATS.get(Path(file_name).suffix.lower())

    @staticmethod
    def _is_subtitle_file(file_name: str) -> bool:
        """
        判断是否为支持的字幕文件。
        """
        return (
            Path(file_name).suffix.lower()
            in get_chain_runtime_config_snapshot().subtitle_extensions
        )

    @classmethod
    def _get_subtitle_working_dir(
            cls,
            storage_chain: StorageChain,
            storage: str,
            target_path: Path,
    ) -> Tuple[Optional[_SchemaFileItem], str]:
        """
        获取字幕保存目录，返回失败原因供前端展示。
        """
        try:
            working_dir_item = storage_chain.get_folder(storage, target_path)
        except Exception as err:
            message = f"下载目录获取失败，无法保存字幕：{target_path} - {str(err)}"
            logger.error(message)
            return None, message

        if not working_dir_item:
            message = f"下载目录不存在，无法保存字幕：{target_path}"
            logger.error(message)
            return None, message
        return working_dir_item, ""

    @staticmethod
    def _detect_subtitle_fallback_name(subtitle: SubtitleInfo, content: bytes) -> str:
        """
        根据响应内容生成兜底字幕文件名。
        """
        suffix = ".zip" if content.startswith(b"PK") else ".srt"
        return f"{subtitle.title or subtitle.subtitle_id or 'subtitle'}{suffix}"

    @classmethod
    def _resolve_media_download_dir(
            cls,
            media_info: MediaInfo,
            save_path: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[Path], str]:
        """
        显式路径沿用原有校验与分类规则，默认路径按配置优先级选择可用下载目录。

        :param media_info: 待下载媒体信息
        :param save_path: 显式保存路径；空白值视为未指定
        :return: 存储类型、保存目录及错误信息
        """
        storage = 'local'
        save_path = specified_download_save_path(save_path)
        if save_path is not None:
            try:
                validated_save_path = validate_download_save_path(save_path)
            except ValueError as err:
                logger.warn(str(err))
                return None, None, str(err)
            if re.match(r"^[A-Za-z]:/", validated_save_path):
                target_dir = Path(validated_save_path)
            else:
                file_uri = FileURI.from_uri(validated_save_path)
                storage = file_uri.storage or storage
                if not file_uri.path:
                    return None, None, "下载目录路径为空"
                target_dir = Path(file_uri.path)

            dir_info = DirectoryHelper().get_download_dir_by_save_path(
                media=media_info,
                save_path=validated_save_path,
            )
            if dir_info:
                target_dir = cls._append_download_classification(
                    root_path=target_dir,
                    dir_info=dir_info,
                    media_info=media_info,
                )
            return storage, target_dir, ""

        dir_info = DirectoryHelper().get_download_dir(media_info)
        storage = (dir_info.storage or storage) if dir_info else storage
        if not dir_info:
            logger.error(f"未找到下载目录：{media_info.type.value if media_info.type else ""} {media_info.title_year}")
            return None, None, "未找到下载目录"

        if not dir_info.download_path:
            return None, None, "下载目录路径为空"
        # 远程下载器可以运行在 Windows，默认目录也不能按 NAS 的 POSIX 分隔符解释。
        root_path = dir_info.download_path
        if storage == 'local' and re.match(r"^[A-Za-z]:[\\/]", root_path):
            root_path = PureWindowsPath(root_path).as_posix()
        download_dir = cls._append_download_classification(
            root_path=Path(root_path),
            dir_info=dir_info,
            media_info=media_info,
        )
        return storage, download_dir, ""

    @staticmethod
    def _append_download_classification(
            root_path: Path,
            dir_info: _SchemaTransferDirectoryConf,
            media_info: MediaInfo,
    ) -> Path:
        """
        按下载目录配置拼装媒体类型和类别子目录。

        :param root_path: 下载根目录
        :param dir_info: 下载目录配置
        :param media_info: 媒体信息
        :return: 应传给存储或下载器的媒体下载目录
        """
        return build_media_download_path(root_path, dir_info, media_info)

    @staticmethod
    def _upload_subtitle_file(
            storage_chain: StorageChain,
            storage: str,
            working_dir_item: _SchemaFileItem,
            subtitle_file: Path,
    ) -> Tuple[Optional[str], str]:
        """
        上传单个字幕文件到目标目录。
        """
        if not working_dir_item.path:
            return None, "字幕工作目录路径为空"
        target_sub_file = Path(working_dir_item.path) / subtitle_file.name
        if storage_chain.get_file_item(storage, target_sub_file):
            logger.info(f"字幕文件已存在：{target_sub_file}")
            return target_sub_file.as_posix(), ""
        logger.info(f"转移字幕 {subtitle_file} 到 {target_sub_file} ...")
        uploaded = storage_chain.upload_file(working_dir_item, subtitle_file)
        if uploaded:
            return uploaded.path, ""
        message = f"保存字幕文件失败：{target_sub_file}"
        logger.error(message)
        return None, message

    @staticmethod
    def _build_subtitle_download_error(response: DownloadResponsePort) -> str:
        """
        从字幕下载响应中提取前端可展示的失败原因。
        """
        status_code = getattr(response, "status_code", None)
        reason = getattr(response, "reason", "") or ""
        message = "下载字幕文件失败"
        if status_code:
            message = f"{message}，状态码：{status_code}"
            if reason:
                message = f"{message} {reason}"
        try:
            response_text = (getattr(response, "text", "") or "").strip()
            response_text = re.sub(r"\s+", " ", response_text)
            if response_text:
                message = f"{message}：{response_text[:200]}"
        except Exception as err:
            logger.debug(f"读取字幕下载失败响应内容失败：{str(err)}")
        return message

    def _save_subtitle_response(
            self,
            subtitle: SubtitleInfo,
            response: DownloadResponsePort,
            storage: str,
            target_dir: Path,
    ) -> Tuple[bool, str, List[str]]:
        """
        保存字幕下载响应到目标目录。
        """
        fallback_name = self._detect_subtitle_fallback_name(subtitle, response.content)
        file_name = subtitle.file_name or TorrentHelper.get_url_filename(response, subtitle.enclosure or "")
        if not Path(file_name).suffix:
            file_name = fallback_name
        file_name = self._safe_subtitle_file_name(
            file_name=file_name,
            fallback_name=fallback_name,
        )
        if not self._is_subtitle_archive(file_name) and not self._is_subtitle_file(file_name):
            message = f"下载链接不是支持的字幕文件：{file_name}"
            logger.warn(f"{message}，链接：{subtitle.enclosure}")
            return False, message, []

        storage_chain = StorageChain()
        working_dir_item, message = self._get_subtitle_working_dir(
            storage_chain=storage_chain,
            storage=storage,
            target_path=target_dir,
        )
        if not working_dir_item:
            return False, message, []

        saved_files = []
        temp_root = None
        try:
            self.runtime_config.temporary_path.mkdir(parents=True, exist_ok=True)
            temp_root = Path(tempfile.mkdtemp(prefix="subtitle-", dir=self.runtime_config.temporary_path))
            temp_file = temp_root / file_name
            temp_extract_dir = temp_root / "extracted"
            temp_file.write_bytes(response.content)
            if self._is_subtitle_archive(file_name):
                try:
                    _, archive_port = _download_ports_snapshot()
                    archive_port.unpack(
                        temp_file,
                        temp_extract_dir,
                        archive_format=self._subtitle_archive_format(file_name),
                    )
                except Exception as err:
                    message = f"字幕压缩包解压失败：{str(err)}"
                    logger.error(f"{message}，文件：{temp_file}")
                    return False, message, []
                for sub_file in archive_port.list_files(
                    temp_extract_dir,
                    self.runtime_config.subtitle_extensions,
                ):
                    if not sub_file.resolve().is_relative_to(temp_extract_dir.resolve()):
                        logger.warning("字幕解压结果越过临时目录，拒绝上传")
                        continue
                    uploaded_path, message = self._upload_subtitle_file(
                        storage_chain=storage_chain,
                        storage=storage,
                        working_dir_item=working_dir_item,
                        subtitle_file=sub_file,
                    )
                    if uploaded_path:
                        saved_files.append(uploaded_path)
                    elif message:
                        logger.error(message)
            else:
                uploaded_path, message = self._upload_subtitle_file(
                    storage_chain=storage_chain,
                    storage=storage,
                    working_dir_item=working_dir_item,
                    subtitle_file=temp_file,
                )
                if uploaded_path:
                    saved_files.append(uploaded_path)
                elif message:
                    return False, message, []
            if not saved_files:
                message = "未保存任何字幕文件"
                logger.error(message)
                return False, message, []
            return True, "字幕文件保存成功", saved_files
        except Exception as err:
            message = f"保存字幕文件失败：{str(err)}"
            logger.error(message)
            return False, message, []
        finally:
            try:
                if temp_root is not None:
                    shutil.rmtree(temp_root)
            except Exception as err:
                logger.error(f"删除临时字幕文件失败：{str(err)}")

    def download_subtitle(
            self,
            subtitle: SubtitleInfo,
            media_source: MediaSource,
            media_id: str,
            save_path: Optional[str] = None,
            username: Optional[str] = None,
    ) -> Tuple[bool, str, List[str]]:
        """
        下载字幕文件并保存到媒体对应的下载目录。

        :param subtitle: 字幕搜索结果
        :param media_source: 媒体数据源
        :param media_id: 数据源原生ID
        :param save_path: 保存路径
        :param username: 调用下载的用户名
        :return: 成功状态、提示消息、保存文件列表
        """
        if not subtitle or not subtitle.enclosure:
            return False, "字幕下载链接为空", []

        metainfo = MetaInfo(title=subtitle.title or "", subtitle=subtitle.description)
        mediainfo = MediaChain().recognize_media(
            meta=metainfo,
            media_source=media_source,
            media_id=media_id,
        )
        if not mediainfo:
            return False, "无法识别媒体信息", []
        supplemented_media = MediaChain().supplement_tmdb_info(mediainfo, metainfo)
        if not isinstance(supplemented_media, MediaInfo):
            return False, "字幕下载仅支持影视媒体", []
        mediainfo = supplemented_media

        storage, target_dir, error_msg = self._resolve_media_download_dir(
            media_info=mediainfo,
            save_path=save_path,
        )
        if not target_dir or not storage:
            return False, error_msg or "未找到下载目录", []

        try:
            http, _ = _download_ports_snapshot()
            response = http.get(
                subtitle.enclosure,
                cookies=subtitle.site_cookie,
                ua=site_rules.resolve_site_user_agent(
                    subtitle.site_ua,
                    getattr(self.runtime_config, "site_user_agent", None),
                    self.runtime_config.user_agent,
                ),
                proxies=self.runtime_config.proxy if subtitle.site_proxy else None,
                raise_exception=True,
            )
        except Exception as err:
            message = f"下载字幕文件失败：{str(err)}"
            logger.error(message)
            return False, message, []
        if response is None:
            return False, "下载字幕文件失败：未收到站点响应", []
        try:
            if response.status_code != 200:
                message = self._build_subtitle_download_error(response)
                logger.error(message)
                return False, message, []

            success, message, saved_files = self._save_subtitle_response(
                subtitle=subtitle,
                response=response,
                storage=storage,
                target_dir=target_dir,
            )
            if not success:
                return False, message, []
        finally:
            _close_download_response(response)

        logger.info(
            f"{mediainfo.title_year} 字幕下载完成：{subtitle.site_name} - {subtitle.title}，用户：{username}"
        )
        return True, "字幕下载成功", saved_files

    def _site_subtitle_links(self, context: Context) -> Optional[List[str]]:
        """
        解析站点详情页的字幕下载链接，模块内部自行区分页面解析与API站点
        """
        return cast(
            Optional[List[str]],
            self.run_module("site_subtitle_links", context=context),
        )

    def _save_site_subtitle_response(
        self,
        *,
        response: DownloadResponsePort,
        sublink: str,
        archive_port: DownloadArchivePort,
        storage_chain: StorageChain,
        storage: str,
        working_dir_item: _SchemaFileItem,
    ) -> None:
        """
        保存站点详情页返回的单个字幕响应，响应所有权仍归调用方。
        """
        if response.status_code != 200:
            logger.error(f"下载字幕文件失败：{sublink}")
            return
        raw_name = TorrentHelper.get_url_filename(response, sublink)
        if not raw_name:
            logger.warn(f"链接不是字幕文件：{sublink}")
            return
        file_name = self._safe_subtitle_file_name(raw_name, "subtitle.srt")
        archive_format = self._subtitle_archive_format(file_name)
        if not archive_format and Path(file_name).suffix.lower() not in self.runtime_config.subtitle_extensions:
            logger.warn(f"链接不是支持的字幕文件：{sublink} - {file_name}")
            return
        self.runtime_config.temporary_path.mkdir(parents=True, exist_ok=True)
        # 临时目录只属于本次响应；清理范围不由远端文件名或压缩包名称决定。
        with tempfile.TemporaryDirectory(prefix="site-subtitle-", dir=self.runtime_config.temporary_path) as directory:
            temporary = Path(directory)
            subtitle_file = temporary / file_name
            subtitle_file.write_bytes(response.content)
            try:
                if archive_format:
                    archive_path = temporary / "extracted"
                    archive_port.unpack(subtitle_file, archive_path, archive_format=archive_format)
                    files = archive_port.list_files(archive_path, self.runtime_config.subtitle_extensions)
                else:
                    archive_path, files = temporary, [subtitle_file]
                for sub_file in files:
                    if not sub_file.resolve().is_relative_to(archive_path.resolve()):
                        logger.warning("字幕解压结果越过临时目录，拒绝上传")
                        continue
                    self._upload_subtitle_file(storage_chain, storage, working_dir_item, sub_file)
            except Exception as err:
                logger.error(f"保存站点字幕失败：{str(err)}")

    def download_site_subtitles(
            self,
            context: Context,
            download_dir: Path,
            torrent_content: Optional[Union[str, bytes]] = None,
            download_hash: Optional[str] = None,
            downloader: Optional[str] = None,
    ) -> None:
        """
        从站点下载字幕并保存；已整理任务的字幕会加入标准整理队列。

        :param context: 下载上下文，包含媒体与种子信息
        :param download_dir: 预期下载根目录
        :param torrent_content: 种子内容或磁力链接
        :param download_hash: 下载器任务哈希
        :param downloader: 下载器名称
        :raises SiteSubtitleContentPending: 下载内容仍在下载器临时目录
        """
        if not self.runtime_config.download_subtitle:
            return

        if not torrent_content:
            return

        torrent = context.torrent_info
        if not torrent or not torrent.page_url:
            return
        logger.info("开始从站点下载字幕：%s" % torrent.page_url)
        folder_name, _ = cast(Any, TorrentHelper)().get_fileinfo_from_torrent_content(
            torrent_content
        )
        # 文件保存目录，如果是单文件种子，则folder_name是空，此时文件保存目录就是下载目录
        storage_chain = StorageChain()
        storage, target_dir = _resolve_site_subtitle_target_dir(
            download_dir=download_dir,
            folder_name=folder_name,
            download_hash=download_hash,
            downloader=downloader,
            list_torrents=self.list_torrents,
        )
        if not storage or not target_dir:
            return
        # 等待原下载目录出现；已成功整理时只恢复字幕落盘目录，不恢复视频文件。
        working_dir_item, video_already_transferred = _prepare_site_subtitle_directory(
            storage_chain=storage_chain,
            storage=storage,
            target_dir=target_dir,
            transfer_history_repository=getattr(self, "transfer_history_repository", None),
            download_hash=download_hash,
        )
        if not working_dir_item:
            logger.error(f"下载目录不存在，无法保存字幕：{target_dir}")
            return
        sublink_list = self._site_subtitle_links(context)
        if not sublink_list:
            logger.warn(f"{torrent.page_url} 页面未找到字幕下载链接")
            return
        try:
            http, archive_port = _download_ports_snapshot()
        except RuntimeError as err:
            logger.error(str(err))
            return
        self.runtime_config.temporary_path.mkdir(parents=True, exist_ok=True)
        for sublink in sublink_list:
            logger.info(f"找到字幕下载链接：{sublink}，开始下载...")
            ret = http.get(
                sublink,
                cookies=torrent.site_cookie if UrlUtils.same_origin(torrent.page_url, sublink) else None,
                ua=torrent.site_ua,
                proxies=self.runtime_config.proxy if torrent.site_proxy else None,
            )
            if ret is None:
                logger.error(f"下载字幕文件失败：{sublink}")
                continue
            try:
                self._save_site_subtitle_response(
                    response=ret,
                    sublink=sublink,
                    archive_port=archive_port,
                    storage_chain=storage_chain,
                    storage=storage,
                    working_dir_item=working_dir_item,
                )
            finally:
                _close_download_response(ret)
        if not video_already_transferred:
            transfer_histories = _get_completed_transfer_histories(
                getattr(self, "transfer_history_repository", None),
                download_hash,
            )
            video_already_transferred = bool(transfer_histories)
        if video_already_transferred:
            _enqueue_completed_site_subtitles(
                storage_chain=storage_chain,
                working_dir_item=working_dir_item,
                context=context,
                download_hash=download_hash,
                downloader=downloader,
                is_subtitle_file=self._is_subtitle_file,
            )
        logger.info(f"{torrent.page_url} 页面字幕下载完成")
