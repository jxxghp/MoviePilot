"""
Qbittorrent 下载模块，负责实例路由、任务投影与下载文件选择。
"""

from __future__ import annotations

import time
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Set, Tuple, Union

from app.domain import torrent as torrent_rules
from app.domain.metainfo import MetaInfo
from app.foundation import size as size_tools
from app.foundation import temporal as time_tools
from app.foundation import text as text_tools
from app.modules._base.downloader import _DownloaderModuleBase
from app.modules.qbittorrent.qbittorrent import Qbittorrent
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.schemas.dashboard import DownloaderInfo as _SchemaDownloaderInfo
from app.schemas.transfer import DownloaderFile, DownloaderTorrent
from app.schemas.types import (
    DownloaderType,
    DownloadTaskState,
    ModuleType,
    TorrentQueryStatus,
    TorrentStatus,
)

if TYPE_CHECKING:
    from qbittorrentapi import TorrentDictionary

_QBITTORRENT_DOWNLOADING_STATES = {
    "allocating",
    "checkingdl",
    "downloading",
    "forceddl",
    "metadl",
    "queueddl",
    "stalleddl",
}
_QBITTORRENT_PAUSED_STATES = {
    "paused",
    "pauseddl",
    "pausedup",
    "stoppeddl",
    "stoppedup",
}
# 任务出错（数据文件缺失等）：已有任务受理时按"错误"处理，不当成可继续下载。
_QBITTORRENT_ERROR_STATES = {
    "error",
    "missingfiles",
}
# 新任务文件索引最多查询 5 次，确认可选文件后才恢复下载。
_TORRENT_FILES_RETRY_TIMES = 5
# 文件索引查询之间的等待秒数。
_TORRENT_FILES_RETRY_INTERVAL = 1
# 暂停磁力取元数据时最多等待 10 秒（每秒查询一次），仍无文件列表则恢复暂停并报错。
_TORRENT_METADATA_RETRY_TIMES = 10
# 取元数据时文件索引查询之间的等待秒数。
_TORRENT_METADATA_RETRY_INTERVAL = 1


class QbittorrentModule(_DownloaderModuleBase[Qbittorrent]):
    """
    qBittorrent 下载器模块，负责下载任务添加、文件选择和任务管理。
    """

    def init_module(self) -> None:
        """
        根据系统下载器配置创建并注册本类型的客户端实例。
        """
        super().init_service(service_name=Qbittorrent.__name__.lower(),
                             service_type=Qbittorrent)

    @staticmethod
    def get_name() -> str:
        """
        获取模块名称。
        """
        return "Qbittorrent"

    @staticmethod
    def get_type() -> ModuleType:
        """
        获取模块类型。
        """
        return ModuleType.Downloader

    @staticmethod
    def get_subtype() -> DownloaderType:
        """
        获取模块子类型。
        """
        return DownloaderType.Qbittorrent

    @staticmethod
    def get_priority() -> int:
        """
        获取模块优先级，数字越小优先级越高，只有同一接口下优先级才生效。
        """
        return 1

    def stop(self) -> None:
        """
        保留模块停止入口；本实现没有额外的停止动作。
        """
        pass

    def init_setting(self) -> Optional[Tuple[str, Union[str, bool]]]:
        """
        由下载器实例配置控制启用状态，不声明独立的模块开关。
        """
        pass

    def download(self, content: Union[Path, str, bytes], download_dir: Path, cookie: str,
                 episodes: Optional[Set[int]] = None, category: Optional[str] = None, label: Optional[str] = None,
                 downloader: Optional[str] = None,
                 custom_words: Optional[str] = None,
                 episode_selection: Optional[torrent_rules.EpisodeSelection] = None,
                 confirmed_selection: Optional[torrent_rules.ConfirmedSelection] = None,
                 user_specified: bool = False,
                 ) -> Optional[Tuple[Optional[str], Optional[str], Optional[str], str]]:
        """
        读取种子内容并添加下载任务，按需选择剧集文件。

        同一 hash 已存在时不新建任务，而是核验已有任务能否受理本次请求并做最小追加，详见
        ``_accept_existing_task``；只有目标确认受理才返回 hash。无论添加或后续处理是否成功，
        都会尝试清理随机临时标签。

        :param content: 本地种子路径、磁力链接或种子文件字节内容；普通 URL 不会由本方法下载
        :param download_dir: MoviePilot 侧的下载目录，会映射为下载器路径
        :param cookie: 传给下载器的站点 Cookie
        :param episodes: 目标集数集合；非空时新任务以暂停状态添加并执行文件选择，已有任务只追加
            这些集的文件；为空时新任务整包下载，已有任务确保全部文件已选中
        :param category: 下载器任务分类，仅在启用自动管理时传给客户端
        :param label: 逗号分隔的任务标签；省略时使用系统种子标签
        :param downloader: 下载器配置名称，省略时使用默认实例
        :param custom_words: 来源识别词，按行参与文件名识别，使选集结果与订阅一致
        :param episode_selection: 目标季与已确认的季集对应关系；选集失败清理本次新增任务并保留文件
        :param confirmed_selection: 下载链从下载历史读出的"MP 此前在同一种子上确认选中过的文件"（按下载器分开），
            只在同一 hash 已存在时使用；None 表示 MP 没有该 hash 的下载历史
        :param user_specified: 用户明确指定了这个种子（Web、接口、智能助手、消息交互），只在同一 hash 已存在时
            使用：重新选中之前被取消的目标，任务已暂停且目标未下完时恢复任务
        :return: 下载器名称、任务哈希、内容布局和结果说明；无适用实例时返回 None，
            添加或已有任务核验失败时前三项为空，说明包含失败原因；已有任务的说明为
            ``app.schemas.download`` 中约定的三个常量之一
        """
        if not content:
            return None, None, None, "下载内容为空"

        torrent_from_file, torrent_content = self._get_torrent_info(content)
        expected_hashes = torrent_rules.download_hashes(torrent_content) if isinstance(torrent_content, (str, bytes)) else frozenset()
        is_magnet = isinstance(torrent_content, str) and torrent_content.startswith("magnet:") or isinstance(torrent_content,
                                                                                             bytes) and torrent_content.startswith(
            b"magnet:")
        if not torrent_content or (not torrent_from_file and not is_magnet):
            return None, None, None, "添加种子任务失败：无法读取种子文件"

        # 失败提示使用种子名称（磁力链接保留原文），不拼接种子文件的二进制内容
        torrent_desc = str(torrent_from_file.name if torrent_from_file else torrent_content)

        server = self.get_instance(downloader)
        if not server:
            return None

        # 生成随机Tag
        tag = text_tools.random_string(10)
        if label:
            tags = label.split(',') + [tag]
        elif get_runtime_setting('TORRENT_TAG'):
            tags = [tag, get_runtime_setting('TORRENT_TAG')]
        else:
            tags = [tag]
        # 如果要选择文件则先暂停
        is_paused = True if episodes else False
        torrent_hash = None
        temporary_tag_cleaned = False
        try:
            state, added_torrent_ids = server.add_torrent(
                content=torrent_content,
                download_dir=self.normalize_path(download_dir, downloader),
                is_paused=is_paused,
                tag=tags,
                cookie=cookie,
                category=category,
                ignore_category_check=False
            )

            if not state:
                torrent_hash, error = self._find_rejected_task(server, expected_hashes, tag)
                if error:
                    return None, None, None, "无法连接qbittorrent下载器"
                if torrent_hash:
                    temporary_tag_cleaned = server.delete_torrents_tag(torrent_hash, tag)
                    logger.warn(f"下载器中已存在该种子任务：{torrent_hash}")
                    return self._finish_existing_task(
                        server, torrent_hash, episodes, custom_words, downloader, episode_selection, confirmed_selection,
                        user_specified=user_specified,
                    )
                return None, None, None, f"添加种子任务失败：{torrent_desc}"
            else:
                result, torrent_hash, temporary_tag_cleaned = self._finish_added_task(
                    server=server,
                    added_torrent_ids=added_torrent_ids,
                    tag=tag,
                    expected_hashes=expected_hashes,
                    torrent_desc=torrent_desc,
                    is_paused=is_paused,
                    episodes=episodes,
                    custom_words=custom_words,
                    downloader=downloader,
                    episode_selection=episode_selection,
                    confirmed_selection=confirmed_selection,
                    user_specified=user_specified,
                )
                return result

        finally:
            # qBittorrent 可能在添加或查询链路中途失败，仍需清理已注册的临时标签。
            if not temporary_tag_cleaned:
                server.delete_torrents_tag(torrent_hash, tag)

    def _finish_added_task(
            self,
            *,
            server: Qbittorrent,
            added_torrent_ids: Iterable[str],
            tag: str,
            expected_hashes: frozenset[str],
            torrent_desc: str,
            is_paused: bool,
            episodes: Optional[Set[int]],
            custom_words: Optional[str],
            downloader: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection],
            confirmed_selection: Optional[torrent_rules.ConfirmedSelection],
            user_specified: bool,
    ) -> Tuple[Tuple[Optional[str], Optional[str], Optional[str], str], Optional[str], bool]:
        """
        处理 qBittorrent 受理添加后的定位、标签清理与选集/启动收尾。

        优先使用响应返回的任务 ID，其次按临时标签轮询，超时后按已知哈希兜底区分本次新建与
        静默去重的已有任务；仍未查到时返回“已受理但未确认”说明。
        """
        torrent_hash = next(iter(added_torrent_ids), None)
        if not torrent_hash:
            torrent_hash = server.get_torrent_id_by_tag(tags=tag)
        if not torrent_hash and expected_hashes:
            torrent_hash, existing_hash = self._locate_added_task_by_hashes(server, tag, expected_hashes)
            if existing_hash is not None:
                logger.warn(f"下载器中已存在该种子任务：{existing_hash} - {torrent_desc}")
                return (
                    self._finish_existing_task(
                        server, existing_hash, episodes, custom_words,
                        downloader, episode_selection, confirmed_selection,
                        user_specified=user_specified,
                    ),
                    None,
                    False,
                )
        temporary_tag_cleaned = server.delete_torrents_tag(torrent_hash, tag) if torrent_hash else False
        if not torrent_hash:
            return (
                (None, None, None, f"下载任务添加成功，但获取Qbittorrent任务信息失败：{torrent_desc}"),
                None,
                temporary_tag_cleaned,
            )
        # 获取种子内容布局: `Original: 原始, Subfolder: 创建子文件夹, NoSubfolder: 不创建子文件夹`
        torrent_layout = server.get_content_layout()
        if is_paused:
            result = self._finish_selected_download(
                server, torrent_hash, episodes or set(), custom_words, downloader, torrent_layout,
                episode_selection,
            )
            return result, torrent_hash, temporary_tag_cleaned
        if server.is_force_resume():
            server.torrents_set_force_start(torrent_hash)
        return (
            (downloader or self.get_default_config_name(), torrent_hash, torrent_layout, "添加下载成功"),
            torrent_hash,
            temporary_tag_cleaned,
        )

    @staticmethod
    def _match_torrent_by_hashes(
            torrents: Iterable[Any], expected_hashes: frozenset[str],
    ) -> Optional[Any]:
        """
        在 qBittorrent 返回的任务集合中按 v1/v2 哈希匹配首个任务。
        """
        for torrent in torrents:
            candidate_hashes = {
                str(torrent.get(key) or "").lower()
                for key in ("hash", "infohash_v1", "infohash_v2")
            }
            if expected_hashes.intersection(candidate_hashes):
                return torrent
        return None

    def _find_rejected_task(self, server: Qbittorrent, expected: frozenset[str],
                            tag: str) -> tuple[str | None, bool]:
        """
        拒绝添加时优先按实际哈希定位。没有可靠身份只核对连接，不接管任务。
        v2 别名未被主键查询命中时才逐页核对，命中即可停止。
        """
        if not expected:
            _, error = server.get_torrents(tags=tag)
            return None, error
        rows, error = server.get_torrents(ids=list(expected))
        if error:
            return None, True
        try:
            candidates = (server.iter_torrents() if not rows and any(len(key) == 64 for key in expected) else rows)
            match = self._match_torrent_by_hashes(candidates, expected)
            return (match.get("hash") if match else None), False
        except Exception as exc:
            logger.warning(f"查询已有种子失败：{exc}")
            return None, True

    def _locate_added_task_by_hashes(
            self, server: Qbittorrent, tag: str, expected_hashes: frozenset[str],
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        临时标签轮询超时后按已知哈希兜底核对，区分本次新建任务与静默去重的已有任务。

        qBittorrent 部分版本对已存在种子仍返回 Ok. 且不写入本次随机标签；按哈希查到且不带本次
        随机标签时，直接转已有任务核验，避免误判为添加后查不到任务。

        :param server: 当前 qBittorrent 客户端
        :param tag: 本次添加生成的随机临时标签
        :param expected_hashes: 由种子内容计算出的小写 v1/v2 哈希集合
        :return: 本次新建任务哈希与已有任务哈希，至多一项非空
        """
        torrents, error = server.get_torrents(ids=list(expected_hashes))
        if error or not torrents:
            return None, None
        try:
            matched = self._match_torrent_by_hashes(torrents, expected_hashes)
            if matched is None:
                return None, None
            matched_hash = matched.get("hash")
            if not matched_hash:
                return None, None
            torrent_tags = {
                str(item).strip()
                for item in str(matched.get("tags") or "").split(",")
                if str(item).strip()
            }
            if tag in torrent_tags:
                return str(matched_hash), None
            return None, str(matched_hash)
        finally:
            torrents.clear()

    def _lookup_pending_task_hash(
            self, server: Qbittorrent, expected_hashes: frozenset[str],
    ) -> Tuple[Optional[str], bool]:
        """
        按已知哈希集合严格查询 qBittorrent 中是否已出现对应任务。
        """
        torrents, error = server.get_torrents(ids=list(expected_hashes))
        if error:
            return None, True
        try:
            matched = self._match_torrent_by_hashes(torrents, expected_hashes)
            matched_hash = matched.get("hash") if matched is not None else None
            return (str(matched_hash) if matched_hash else None), False
        finally:
            torrents.clear()

    def _finish_pending_whole_download(
            self, server: Qbittorrent, torrent_hash: str,
            downloader: Optional[str], state: torrent_rules.ExistingTaskState,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
        """
        完成无需选集的待确认 qBittorrent 任务收尾；仅运行态且启用强制继续时补设强制开始。
        """
        torrent_layout = server.get_content_layout()
        if state is torrent_rules.ExistingTaskState.RUNNING and server.is_force_resume():
            server.torrents_set_force_start(torrent_hash)
        return downloader or self.get_default_config_name(), torrent_hash, torrent_layout, "添加下载成功"

    def _finish_pending_selected_download(
            self, server: Qbittorrent, torrent_hash: str, episodes: Set[int],
            custom_words: Optional[str], downloader: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection],
    ) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
        """
        为延迟落地的 qBittorrent 暂停新任务补做选集并启动。
        """
        return self._finish_selected_download(
            server, torrent_hash, episodes, custom_words, downloader,
            server.get_content_layout(), episode_selection,
        )

    def _finish_pending_existing_task(
            self, server: Qbittorrent, torrent_hash: str, episodes: Optional[Set[int]],
            custom_words: Optional[str], downloader: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection],
            confirmed_selection: Optional[torrent_rules.ConfirmedSelection],
            user_specified: bool,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
        """
        将待确认任务转交 qBittorrent 已有任务核验流程。
        """
        return self._finish_existing_task(
            server, torrent_hash, episodes, custom_words, downloader,
            episode_selection, confirmed_selection, user_specified=user_specified,
        )

    def _finish_existing_task(
            self, server: Qbittorrent, torrent_hash: str, episodes: Optional[Set[int]],
            custom_words: Optional[str], downloader: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection] = None,
            confirmed_selection: Optional[torrent_rules.ConfirmedSelection] = None,
            user_specified: bool = False,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
        """
        核验已有任务能否受理本次请求，受理后返回任务信息，规则见 ``_accept_existing_task``。

        拒绝时不改动任务（包括标签），并且不返回 hash，下载链会按失败处理并保留缺集。

        :param server: 当前 qBittorrent 客户端
        :param torrent_hash: 已有任务的 hash
        :param episodes: 本次目标集号；为空表示整个种子
        :param custom_words: 来源识别词
        :param downloader: 下载器配置名称，省略时使用默认实例
        :param episode_selection: 目标季与已确认的季集映射
        :param confirmed_selection: MP 此前在同一种子上确认选中过的文件（按下载器分开）；None 表示没有下载历史
        :param user_specified: 用户明确指定了这个种子，见 ``_accept_existing_task``
        :return: 下载器名称、任务哈希、内容布局和约定说明；失败时前三项为空
        """
        accepted, message = self._accept_existing_task(
            server, torrent_hash, episodes, custom_words, episode_selection, confirmed_selection, downloader,
            user_specified=user_specified,
        )
        if not accepted:
            return None, None, None, message
        # 获取种子内容布局: `Original: 原始, Subfolder: 创建子文件夹, NoSubfolder: 不创建子文件夹`
        return downloader or self.get_default_config_name(), torrent_hash, server.get_content_layout(), message

    def _existing_task_files(
            self, server: Qbittorrent, torrent_hash: str,
    ) -> Optional[List[torrent_rules.ExistingTaskFile]]:
        """
        读取任务的实时文件选择与完成状态；优先级大于 0 视为已选中，进度为 1 视为已完成。

        qBittorrent 的逐文件优先级与进度在写入后立即可读，不受任务列表状态的刷新间隔影响。
        """
        torrent_files = server.get_files(torrent_hash)
        if not torrent_files:
            return None
        try:
            return [
                torrent_rules.ExistingTaskFile(
                    file_id=item.get("id"),
                    name=item.get("name"),
                    wanted=(item.get("priority") or 0) > 0,
                    # 空文件没有可下载的数据，按已完成处理，避免被误判为仍待下载。
                    completed=(item.get("progress") or 0) >= 1 or item.get("size") == 0,
                )
                for item in torrent_files
            ]
        finally:
            torrent_files.clear()

    def _enable_existing_files(self, server: Qbittorrent, torrent_hash: str, file_ids: List[int]) -> bool:
        """
        把指定文件设为普通优先级；不触碰其他文件，已有的高优先级设置保持不变。
        """
        return server.set_files(torrent_hash=torrent_hash, file_ids=file_ids, priority=1)

    def _resume_existing_task(self, server: Qbittorrent, torrent_hash: str) -> bool:
        """
        恢复已暂停的任务，与新建任务选集后的启动方式一致：开启强制继续时强制开始，否则普通开始。

        qBittorrent 的启停在会话线程里异步生效，立即回读状态可能仍是暂停，因此与新建任务一样以请求完成为准。
        """
        if server.is_force_resume():
            return server.torrents_set_force_start(torrent_hash)
        return server.start_torrents(torrent_hash)

    def _existing_task_state(
            self, server: Qbittorrent, torrent_hash: str,
    ) -> torrent_rules.ExistingTaskState:
        """
        按 qBittorrent 原始状态归一：paused*/stopped* 为暂停，error/missingFiles 为错误，其余已知状态为运行。
        """
        torrents, error = server.get_torrents(ids=torrent_hash)
        if error or not torrents:
            return torrent_rules.ExistingTaskState.UNKNOWN
        try:
            state = str(torrents[0].get("state") or "").strip().lower()
        finally:
            torrents.clear()
        if state in _QBITTORRENT_PAUSED_STATES:
            return torrent_rules.ExistingTaskState.PAUSED
        if state in _QBITTORRENT_ERROR_STATES:
            return torrent_rules.ExistingTaskState.ERROR
        if not state or state == "unknown":
            return torrent_rules.ExistingTaskState.UNKNOWN
        # 下载、排队、校验、做种、移动中等状态都会让追加的文件自然开始下载。
        return torrent_rules.ExistingTaskState.RUNNING

    def _task_tags(self, server: Qbittorrent, torrent_hash: str) -> Optional[List[str]]:
        """
        读取任务的逗号分隔标签；查询失败返回 None。
        """
        torrents, error = server.get_torrents(ids=torrent_hash)
        if error or not torrents:
            return None
        try:
            return [str(item).strip() for item in str(torrents[0].get("tags") or "").split(",") if str(item).strip()]
        finally:
            torrents.clear()

    def _add_task_tags(self, server: Qbittorrent, torrent_hash: str, tags: List[str], current: List[str]) -> bool:
        """
        qBittorrent 支持单独追加标签，不需要使用当前标签。
        """
        return server.set_torrents_tag(ids=torrent_hash, tags=tags)

    def _remove_task_tags(self, server: Qbittorrent, torrent_hash: str, tags: List[str], current: List[str]) -> bool:
        """
        qBittorrent 支持单独移除标签，不需要使用当前标签。
        """
        return server.remove_torrents_tag(ids=torrent_hash, tag=tags)

    def _finish_selected_download(
            self, server: Qbittorrent, torrent_hash: str, episodes: Set[int], custom_words: Optional[str],
            downloader: Optional[str], torrent_layout: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection] = None,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
        """
        完成新任务选集，失败不向下载链返回成功 hash。
        """
        selected, message = self._select_download_files(server, torrent_hash, episodes, custom_words, episode_selection)
        if not selected:
            return None, None, None, self._discard_failed_selection(server, torrent_hash, message)
        return downloader or self.get_default_config_name(), torrent_hash, torrent_layout, message

    @staticmethod
    def _fetch_files_with_metadata(
            server: Qbittorrent, torrent_hash: str, failure: str,
    ) -> Tuple[List[Any], bool, Optional[str]]:
        """
        暂停磁力取元数据：先启动任务再轮询文件列表，拿到后重新暂停。

        暂停的磁力不建立 peer/DHT 连接，文件列表恒为空；先启动取元数据，
        拿到后再重新暂停选集，超时仍恢复暂停，避免任务永久留在暂停状态。

        :param server: 已配置的 qBittorrent 客户端
        :param torrent_hash: 需要取元数据的任务哈希
        :param failure: 任务保持暂停时的失败前缀
        :return: 文件列表、取元数据后是否确认暂停、失败说明；失败说明非空时
            文件列表为空列表，暂停状态无效
        """
        if not server.start_torrents(torrent_hash):
            return [], True, f"{failure}：获取种子文件失败"
        torrent_files = server.get_files(
            torrent_hash,
            retry=_TORRENT_METADATA_RETRY_TIMES,
            interval=_TORRENT_METADATA_RETRY_INTERVAL,
        )
        if not torrent_files:
            if not server.stop_torrents(torrent_hash):
                return [], False, (
                    f"选集失败，任务 {torrent_hash} 启动任务未确认，请在下载器核实，未记录成功"
                )
            return [], True, f"{failure}：获取种子文件失败"
        paused = server.stop_torrents(torrent_hash)
        if not paused:
            logger.warning(f"种子 {torrent_hash} 获取元数据后无法重新暂停，继续选集")
        return torrent_files, paused, None

    @staticmethod
    def _wait_for_file_priorities(
            server: Qbittorrent,
            torrent_hash: str,
            *,
            unwanted_ids: Set[Any],
            wanted_ids: Set[Any],
            retry: int = _TORRENT_FILES_RETRY_TIMES,
            interval: float = _TORRENT_FILES_RETRY_INTERVAL,
    ) -> Optional[list[dict[str, Any]]]:
        """
        轮询 qBittorrent 文件列表，直到不需要的文件确认为 priority=0 且目标文件已选中。
        """
        attempts = max(retry, 1)
        for attempt in range(attempts):
            files = server.get_files(torrent_hash, retry=1, interval=0)
            if files:
                priorities = {item.get("id"): item.get("priority") for item in files}
                unwanted_ok = all(
                    fid in priorities and (priorities[fid] or 0) == 0
                    for fid in unwanted_ids
                )
                wanted_ok = all(
                    fid in priorities and (priorities[fid] or 0) > 0
                    for fid in wanted_ids
                )
                if unwanted_ok and wanted_ok:
                    return list(files)
            if attempt + 1 < attempts and interval > 0:
                time.sleep(interval)
        return None

    @staticmethod
    def _select_download_files(
            server: Qbittorrent, torrent_hash: str, episodes: Set[int], custom_words: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection] = None,
    ) -> Tuple[bool, str]:
        """
        验证全部目标集数及优先级后启动；失败不确认成功，并明确暂停或未知状态。

        视频按目标集交集选择，保留无集号非视频附件；单集请求保留唯一视频兜底。
        有目标季时先核对季集依据，跨季冲突不参与兜底。
        """
        failure = f"选集失败，任务 {torrent_hash} 保持暂停，请在下载器检查"
        paused = True
        torrent_files = server.get_files(
            torrent_hash, retry=_TORRENT_FILES_RETRY_TIMES, interval=_TORRENT_FILES_RETRY_INTERVAL,
        )
        if not torrent_files:
            torrent_files, paused, error = QbittorrentModule._fetch_files_with_metadata(
                server, torrent_hash, failure,
            )
            if error:
                return False, error
        # 取元数据后无法重新暂停时任务仍在运行，后续失败不得再称“保持暂停”。
        state_failure = failure if paused else (
            f"选集失败，任务 {torrent_hash} 启动任务未确认，请在下载器核实，未记录成功"
        )
        media_extensions = {
            str(extension).lower()
            for extension in get_runtime_setting("RMT_MEDIAEXT", [])
        }
        has_priorities = all("priority" in item for item in torrent_files)
        initial_priorities = (
            {item.get("id"): item.get("priority") for item in torrent_files}
            if has_priorities
            else {}
        )
        try:
            wanted, unwanted, matched = torrent_rules.select_torrent_files(
                ((item.get("id"), item.get("name")) for item in torrent_files),
                episodes, media_extensions, custom_words, episode_selection,
            )
        finally:
            torrent_files.clear()
        if not episodes or not episodes.issubset(matched):
            return False, f"{state_failure}：未找到目标集数 {sorted(set(episodes) - matched)}，请检查季集映射"
        if unwanted and not server.set_files(torrent_hash=torrent_hash, file_ids=unwanted, priority=0):
            return False, f"{state_failure}：文件优先级设置未确认"
        if has_priorities:
            unwanted_ids = set(unwanted)
            wanted_ids = set(wanted)
            if unwanted:
                settled = QbittorrentModule._wait_for_file_priorities(
                    server, torrent_hash, unwanted_ids=unwanted_ids, wanted_ids=set(),
                )
                if settled is None:
                    return False, f"{state_failure}：取消不需要的文件优先级未确认"
                current_priorities = {item.get("id"): item.get("priority") for item in settled}
            else:
                current_priorities = initial_priorities
            pending_wanted = [fid for fid in wanted if (current_priorities.get(fid) or 0) == 0]
            if pending_wanted:
                if not server.set_files(torrent_hash=torrent_hash, file_ids=pending_wanted, priority=1):
                    return False, f"{state_failure}：目标文件优先级设置未确认"
                if QbittorrentModule._wait_for_file_priorities(
                    server, torrent_hash, unwanted_ids=unwanted_ids, wanted_ids=wanted_ids,
                ) is None:
                    return False, f"{state_failure}：启动前文件优先级状态未确认"
        elif not server.set_files(torrent_hash=torrent_hash, file_ids=wanted, priority=1):
            return False, f"{state_failure}：目标文件优先级设置未确认"
        started = (
            server.torrents_set_force_start(torrent_hash)
            if server.is_force_resume() else server.start_torrents(torrent_hash)
        )
        if not started:
            if server.stop_torrents(torrent_hash):
                return False, f"{failure}：启动任务未确认，未记录成功"
            return False, f"选集失败，任务 {torrent_hash} 启动任务未确认，请在下载器核实，未记录成功"
        return True, f"添加下载成功，已选择集数：{sorted(matched)}"

    def list_torrents(self, status: Optional[Union[TorrentStatus, TorrentQueryStatus, str]] = None,
                      hashs: Optional[Union[list[str], str]] = None,
                      downloader: Optional[str] = None,
                      include_all_tags: bool = False,
                      ) -> Optional[List[DownloaderTorrent]]:
        """
        将下载器任务转换为统一列表，并按状态和标签筛选。

        :param status: 任务查询状态；空值或未知值归一为查询全部
        :param hashs: 指定任务哈希或列表；提供时优先于状态筛选
        :param downloader: 下载器配置名称；省略时汇总本类型的所有实例
        :param include_all_tags: 是否包含未设置系统种子标签的任务，默认只查询系统标签范围
        :return: 匹配任务列表；指定实例不可用时返回 None，查询失败的实例不贡献结果
        """
        servers: Dict[Optional[str], Qbittorrent]
        if downloader:
            server = self.get_instance(downloader)
            if not server:
                return None
            servers = {downloader: server}
        else:
            servers = self.get_instances()
        ret_torrents = []
        query_status = self._normalize_query_status(status)
        query_tags = None if include_all_tags else get_runtime_setting('TORRENT_TAG')

        def __get_torrent_path(torrent_data: TorrentDictionary) -> Path:
            """
            获取种子内容路径。
            """
            content_path = torrent_data.get("content_path")
            if content_path:
                return Path(content_path)
            torrent_path: Path = Path(torrent_data.get('save_path')) / torrent_data.get('name')
            return torrent_path

        def __build_torrent(downloader_name: Optional[str], torrent_data: TorrentDictionary) -> DownloaderTorrent:
            """
            构造统一下载器任务对象。
            """
            meta = MetaInfo(torrent_data.get('name'))
            torrent_path = __get_torrent_path(torrent_data)
            dlspeed = torrent_data.get('dlspeed') or 0
            total_size = torrent_data.get('total_size') or 0
            completed_size = torrent_data.get('completed') or 0
            return DownloaderTorrent(
                downloader=downloader_name,
                title=torrent_data.get('name'),
                name=meta.name,
                year=str(meta.year) if meta.year is not None else None,
                season_episode=meta.season_episode,
                path=Path(self.normalize_return_path(torrent_path, downloader_name)),
                save_path=self.normalize_return_path(
                    Path(torrent_data.get('save_path') or ""), downloader_name
                ) if torrent_data.get('save_path') else None,
                content_path=self.normalize_return_path(torrent_path, downloader_name),
                hash=torrent_data.get('hash'),
                size=total_size,
                # qBittorrent 的 size 为选中下载的文件总大小，total_size 才包含未选文件。
                selected_size=torrent_data.get('size'),
                tags=torrent_data.get('tags'),
                category=torrent_data.get('category'),
                download_limit=(torrent_data.get('dl_limit') or 0) / 1024,
                upload_limit=(torrent_data.get('up_limit') or 0) / 1024,
                ratio_limit=torrent_data.get('ratio_limit'),
                seeding_time_limit=torrent_data.get('seeding_time_limit'),
                progress=(torrent_data.get('progress') or 0) * 100,
                state=self.__normalize_torrent_state(torrent_data.get('state')),
                dlspeed=size_tools.format_compact_size(dlspeed),
                upspeed=size_tools.format_compact_size(torrent_data.get('upspeed')),
                left_time=time_tools.format_duration(
                    (total_size - completed_size) / dlspeed
                ) if dlspeed > 0 else '',
            )

        def project(name: Optional[str], server: Qbittorrent, torrent_info: TorrentDictionary) -> list[DownloaderTorrent]:
            """
            单条检查整理标签与文件完整性，原始下载器任务不进入结果集合。
            """
            tags = torrent_info.get("tags") or []
            if "已整理" in tags:
                return []
            return self._admit_transfer_torrent(
                server, __build_torrent(name, torrent_info),
                save_path=torrent_info.get('save_path'), content_path=__get_torrent_path(torrent_info),
            )

        if hashs:
            for name, server in servers.items():
                torrents, _ = server.get_torrents(ids=hashs, tags=query_tags) or []
                try:
                    for torrent_info in torrents:
                        ret_torrents.append(__build_torrent(name, torrent_info))
                finally:
                    torrents.clear()
                    del torrents
        elif query_status == TorrentQueryStatus.TRANSFER:
            for name, server in servers.items():
                ret_torrents.extend(self._transfer_tasks(server, query_tags, partial(project, name, server)))
        elif query_status == TorrentQueryStatus.DOWNLOADING:
            for name, server in servers.items():
                torrents = self._downloading_tasks(server, name, query_tags)
                try:
                    for torrent_info in torrents:
                        ret_torrents.append(__build_torrent(name, torrent_info))
                finally:
                    torrents.clear()
                    del torrents
        elif query_status in (
                TorrentQueryStatus.ALL,
                TorrentQueryStatus.COMPLETED,
                TorrentQueryStatus.PAUSED,
        ):
            # 获取完整任务列表，由 MoviePilot 统一归一实际下载器状态。
            for name, server in servers.items():
                torrents, _ = server.get_torrents(tags=query_tags) or []
                try:
                    for torrent_info in torrents:
                        torrent_state = self.__normalize_torrent_state(torrent_info.get('state'))
                        if (
                                query_status != TorrentQueryStatus.ALL
                                and torrent_state != query_status.value
                        ):
                            continue
                        ret_torrents.append(__build_torrent(name, torrent_info))
                finally:
                    torrents.clear()
                    del torrents
        else:
            return None
        # 这里返回统一模型列表，保留既有的下载器接口兼容检查豁免。
        return ret_torrents  # noqa

    @staticmethod
    def __normalize_torrent_state(state: Optional[Union[str, int]]) -> str:
        """
        归一 qBittorrent 原始任务状态。
        """
        state_text = str(state or "").strip().lower()
        if state_text in _QBITTORRENT_PAUSED_STATES:
            return DownloadTaskState.PAUSED.value
        if state_text in _QBITTORRENT_DOWNLOADING_STATES:
            return DownloadTaskState.DOWNLOADING.value
        return DownloadTaskState.COMPLETED.value

    def transfer_completed(self, hashs: str, downloader: Optional[str] = None) -> None:
        """
        为整理完成的种子添加“已整理”标签。

        找不到适用实例时直接返回；标签写入失败不向调用方返回确认。写入后若发现期间有新文件被
        追加（见 ``_has_pending_wanted_files``），撤回标签，让追加的文件下载完成后重新进入整理。

        :param hashs: 已完成整理的种子哈希
        :param downloader: 下载器配置名称，省略时使用默认实例
        """
        server = self.get_instance(downloader)
        if not server:
            return None
        server.set_torrents_tag(ids=hashs, tags=['已整理'])
        if self._has_pending_wanted_files(server, hashs):
            logger.info(f"种子 {hashs} 在整理期间追加了新文件，撤回已整理标签")
            server.remove_torrents_tag(ids=hashs, tag=['已整理'])
        return None

    def remove_torrents(self, hashs: Union[str, list[str]], delete_file: Optional[bool] = True,
                        downloader: Optional[str] = None) -> Optional[bool]:
        """
        删除指定下载任务。

        :param hashs: 种子哈希或哈希列表
        :param delete_file: 是否同时删除下载文件，默认删除
        :param downloader: 下载器配置名称，省略时使用默认实例
        :return: 客户端报告的执行结果；找不到适用的下载器时返回 None
        """
        server = self.get_instance(downloader)
        if not server:
            return None
        return server.delete_torrents(delete_file=delete_file, ids=hashs)

    def set_torrents_tag(self, hashs: Union[str, list[str]], tags: list[str],
                         downloader: Optional[str] = None) -> Optional[bool]:
        """
        为指定下载任务追加标签。

        :param hashs: 种子哈希或哈希列表
        :param tags: 需要追加的标签列表
        :param downloader: 下载器配置名称，省略时使用默认实例
        :return: 客户端接受标签写入时返回 True，RPC失败时返回 False；找不到实例时返回 None
        """
        server = self.get_instance(downloader)
        if not server:
            return None
        return server.set_torrents_tag(ids=hashs, tags=tags)

    def update_torrent(
            self,
            hash_string: str,
            downloader: Optional[str] = None,
            download_limit: Optional[float] = None,
            upload_limit: Optional[float] = None,
            tracker_list: Optional[list[str]] = None,
            save_path: Optional[str] = None,
            category: Optional[str] = None,
            ratio_limit: Optional[float] = None,
            seeding_time_limit: Optional[int] = None,
    ) -> Optional[Dict[str, bool]]:
        """
        修改下载任务属性。

        :param hash_string: 种子Hash
        :param downloader: 下载器配置名称，省略时使用默认实例
        :param download_limit: 下载限速，单位 KB/s；0 表示不限速，None 表示不修改
        :param upload_limit: 上传限速，单位 KB/s；0 表示不限速，None 表示不修改
        :param tracker_list: Tracker URL列表
        :param save_path: 保存目录
        :param category: 分类
        :param ratio_limit: 分享率限制
        :param seeding_time_limit: 做种时间限制，单位分钟
        :return: 各项请求的执行结果；未提供的项不写入结果，找不到适用实例时返回 None
        """
        server = self.get_instance(downloader)
        if not server:
            return None
        results = {}
        if any(
                value is not None
                for value in (download_limit, upload_limit, ratio_limit, seeding_time_limit)
        ):
            results["limits"] = server.change_torrent(
                hash_string=hash_string,
                download_limit=download_limit,
                upload_limit=upload_limit,
                ratio_limit=ratio_limit,
                seeding_time_limit=seeding_time_limit,
            )
        if tracker_list is not None:
            results["trackers"] = server.update_tracker(
                hash_string=hash_string, tracker_list=tracker_list
            )
        if save_path is not None:
            results["save_path"] = server.set_torrent_location(
                hash_string=hash_string,
                location=self.normalize_path(Path(save_path), downloader),
            )
        if category is not None:
            results["category"] = server.set_torrent_category(
                hash_string=hash_string, category=category
            )
        return results

    def get_torrent_trackers(
            self,
            hash_string: str,
            downloader: Optional[str] = None,
    ) -> Optional[Dict[Optional[str], List[str]]]:
        """
        查询指定种子在下载器中的 Tracker 地址。

        :param hash_string: 种子哈希
        :param downloader: 下载器配置名称；省略时查询本类型的所有实例
        :return: 实例名称到 Tracker 地址列表的映射；指定实例不可用时返回 None，查询失败的实例被跳过
        """
        servers: Dict[Optional[str], Qbittorrent]
        if downloader:
            server = self.get_instance(downloader)
            if not server:
                return None
            servers = {downloader: server}
        else:
            servers = self.get_instances()
        ret_trackers = {}
        for name, server in servers.items():
            trackers = server.get_trackers(hash_string)
            if trackers is not None:
                ret_trackers[name] = trackers
        return ret_trackers

    def start_torrents(self, hashs: Union[list[str], str],
                       downloader: Optional[str] = None) -> Optional[bool]:
        """
        启动指定下载任务。

        :param hashs: 种子哈希或哈希列表
        :param downloader: 下载器配置名称，省略时使用默认实例
        :return: 客户端报告的执行结果；找不到适用的下载器时返回 None
        """
        server = self.get_instance(downloader)
        if not server:
            return None
        return server.start_torrents(ids=hashs)

    def stop_torrents(self, hashs: Union[list[str], str], downloader: Optional[str] = None) -> Optional[bool]:
        """
        暂停指定下载任务。

        :param hashs: 种子哈希或哈希列表
        :param downloader: 下载器配置名称，省略时使用默认实例
        :return: 客户端报告的执行结果；找不到适用的下载器时返回 None
        """
        server = self.get_instance(downloader)
        if not server:
            return None
        return server.stop_torrents(ids=hashs)

    def torrent_files(
        self, tid: str, downloader: Optional[str] = None
    ) -> Optional[List[DownloaderFile]]:
        """
        将下载器文件列表转换为统一的文件模型。

        :param tid: 种子哈希
        :param downloader: 下载器配置名称，省略时使用默认实例
        :return: 统一文件列表；找不到适用实例或客户端没有返回文件清单时返回 None
        """
        server = self.get_instance(downloader)
        if not server:
            return None
        return self._normalize_torrent_files(
            server.get_files(tid=tid), DownloaderFile.model_validate
        )

    def downloader_info(self, downloader: Optional[str] = None) -> Optional[List[_SchemaDownloaderInfo]]:
        """
        汇总下载器的上下行速度和累计传输量。

        :param downloader: 下载器配置名称；省略时查询本类型的所有实例
        :return: 各可用实例的统计列表，速度单位为字节/秒、传输量为字节；
            指定实例不可用时返回 None，统计查询失败的实例被跳过
        """
        servers: Iterable[Qbittorrent]
        if downloader:
            server = self.get_instance(downloader)
            if not server:
                return None
            servers = [server]
        else:
            servers = self.get_instances().values()
        # 调用Qbittorrent API查询实时信息
        ret_info = []
        for server in servers:
            info = server.transfer_info()
            if not info:
                continue
            ret_info.append(_SchemaDownloaderInfo(
                download_speed=info.get("dl_info_speed"),
                upload_speed=info.get("up_info_speed"),
                download_size=info.get("dl_info_data"),
                upload_size=info.get("up_info_data")
            ))
        return ret_info
