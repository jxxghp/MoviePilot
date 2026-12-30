"""
Transmission 下载模块，负责实例路由、任务投影与下载文件选择。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Literal, Optional, Set, Tuple, Union, overload

from app.domain import torrent as torrent_rules
from app.domain.metainfo import MetaInfo
from app.foundation import size as size_tools
from app.foundation import temporal as time_tools
from app.modules._base.downloader import TRANSFERRED_TAG, _DownloaderModuleBase
from app.modules.transmission.transmission import Transmission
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
    from transmission_rpc import Torrent

# 只描述 SDK 已公开的数值字段及旧版别名；不转换原始返回值。
_IntTorrentAttribute = Literal[
    "size_when_done", "sizeWhenDone",
    "total_size", "totalSize", "rate_download", "rateDownload", "rate_upload", "rateUpload",
    "left_until_done", "leftUntilDone", "seed_idle_limit", "seedIdleLimit",
    "download_limit", "downloadLimit", "upload_limit", "uploadLimit",
]
_FloatTorrentAttribute = Literal["progress", "percent_done", "seed_ratio_limit", "seedRatioLimit"]

_TRANSMISSION_DOWNLOADING_STATES = {
    "download pending",
    "downloading",
}
_TRANSMISSION_PAUSED_STATES = {
    "stopped",
}
# Transmission 任务 error 字段：3 为本地错误（例如数据文件缺失），1/2 为 Tracker 警告或错误。
_TRANSMISSION_LOCAL_ERROR = 3
# 撤回"已整理"前读取当前标签的最多次数与间隔秒数；读不到就不撤回，避免用旧列表整体覆盖掉别处新加的标签。
_LABEL_REREAD_ATTEMPTS = 3
_LABEL_REREAD_INTERVAL = 1
# 暂停磁力取元数据时最多等待 10 秒（每秒查询一次），仍无文件列表则恢复暂停并报错。
_TORRENT_METADATA_RETRY_TIMES = 10
# 取元数据时文件索引查询之间的等待秒数。
_TORRENT_METADATA_RETRY_INTERVAL = 1


@overload
def _get_torrent_attr(torrent_data: Torrent, *attr_names: _IntTorrentAttribute) -> Optional[int]:
    """
    读取 SDK 整数计数或限额，字段均不可用时返回空值。
    """
    ...

@overload
def _get_torrent_attr(torrent_data: Torrent, *attr_names: _FloatTorrentAttribute) -> Optional[float]:
    """
    读取 SDK 比例或进度，字段均不可用时返回空值。
    """
    ...

def _get_torrent_attr(
    torrent_data: Torrent, *attr_names: Union[_IntTorrentAttribute, _FloatTorrentAttribute],
) -> Optional[Union[int, float]]:
    """
    兼容 transmission-rpc 新旧字段名。
    """
    for attr_name in attr_names:
        try:
            value: Optional[Union[int, float]] = getattr(torrent_data, attr_name)
            return value
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return None


def _normalize_transmission_progress(
    torrent_data: Torrent, attr_getter: Callable[[Torrent, _FloatTorrentAttribute], Optional[float]]
) -> float:
    """
    读取 Transmission 任务进度并统一为百分比。
    """
    progress = attr_getter(torrent_data, "progress")
    if progress is not None:
        return float(progress or 0)
    percent_done = attr_getter(torrent_data, "percent_done")
    if percent_done is None:
        return 0
    # transmission-rpc 的 percent_done 原始值范围是 0..1；
    # 兼容旧适配器时仍可能收到已经归一化的百分比。
    percent_value = float(percent_done)
    return percent_value * 100 if 0 <= percent_value <= 1 else percent_value


class TransmissionModule(_DownloaderModuleBase[Transmission]):
    """
    Transmission 下载器模块，负责任务添加、标签和文件选择。
    """

    def init_module(self) -> None:
        """
        根据系统下载器配置创建并注册本类型的客户端实例。
        """
        super().init_service(service_name=Transmission.__name__.lower(),
                             service_type=Transmission)

    @staticmethod
    def get_name() -> str:
        """
        返回模块展示名称。
        """
        return "Transmission"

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
        return DownloaderType.Transmission

    @staticmethod
    def get_priority() -> int:
        """
        获取模块优先级，数字越小优先级越高，只有同一接口下优先级才生效。
        """
        return 2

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

        同一 hash 已存在时（包括 RPC 返回的重复添加结果）不新建任务，而是核验已有任务能否受理本次
        请求并做最小追加，详见 ``_accept_existing_task``；只有目标确认受理才返回 hash。

        :param content: 本地种子路径、磁力链接或种子文件字节内容；普通 URL 不会由本方法下载
        :param download_dir: MoviePilot 侧的下载目录，会映射为下载器路径
        :param cookie: 传给下载器的站点 Cookie
        :param episodes: 目标集数集合；非空时新任务以暂停状态添加并执行文件选择，已有任务只追加
            这些集的文件；为空时新任务整包下载，已有任务确保全部文件已选中
        :param category: 下载器任务分类，当前下载器不使用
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

        # 如果要选择文件则先暂停
        is_paused = True if episodes else False

        # 逗号分隔的标签去掉空白再写入，与整理轮询、已有任务受理的标签解析一致
        if label:
            labels = [item.strip() for item in label.split(',') if item.strip()] or None
        elif get_runtime_setting('TORRENT_TAG'):
            labels = [item.strip() for item in get_runtime_setting('TORRENT_TAG').split(',') if item.strip()] or None
        else:
            labels = None
        added_torrent, already_exists = server.add_torrent_with_status(
            content=torrent_content,
            download_dir=self.normalize_path(download_dir, downloader),
            is_paused=is_paused,
            labels=labels,
            cookie=cookie
        )
        # TR 始终使用原始种子布局, 返回"Original"
        torrent_layout = "Original"

        if added_torrent and already_exists:
            torrent_hash = added_torrent.hashString
            logger.warn(f"下载器中已存在该种子任务：{torrent_hash}")
            return self._finish_existing_task(
                server, torrent_hash, episodes, custom_words, downloader, episode_selection, confirmed_selection,
                user_specified=user_specified,
            )

        if not added_torrent:
            # 查询所有下载器的种子
            torrents, error = server.get_torrents()
            if error:
                return None, None, None, "无法连接transmission下载器"
            if torrents:
                try:
                    for torrent in torrents:
                        candidate_hashes = {
                            str(getattr(torrent, key, None) or "").lower()
                            for key in ("hashString", "hash_string", "infohash_v1", "infohash_v2")
                        }
                        if expected_hashes.intersection(candidate_hashes):
                            torrent_hash = torrent.hashString
                            logger.warn(f"下载器中已存在该种子任务：{torrent_hash} - {torrent.name}")
                            return self._finish_existing_task(
                                server, torrent_hash,
                                episodes, custom_words, downloader, episode_selection, confirmed_selection,
                                user_specified=user_specified,
                            )
                finally:
                    torrents.clear()
                    del torrents
            return None, None, None, f"添加种子任务失败：{torrent_desc}"
        else:
            torrent_hash = added_torrent.hashString
            if is_paused:
                selected, message = self._select_download_files(
                    server, torrent_hash, episodes or set(), custom_words,
                    episode_selection,
                )
                if not selected:
                    return None, None, None, self._discard_failed_selection(server, torrent_hash, message)
                return downloader or self.get_default_config_name(), torrent_hash, torrent_layout, "添加下载任务成功"
            else:
                return downloader or self.get_default_config_name(), torrent_hash, torrent_layout, "添加下载任务成功"

    def _finish_existing_task(
            self, server: Transmission, torrent_hash: str, episodes: Optional[Set[int]],
            custom_words: Optional[str], downloader: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection] = None,
            confirmed_selection: Optional[torrent_rules.ConfirmedSelection] = None,
            user_specified: bool = False,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
        """
        核验已有任务能否受理本次请求，受理后返回任务信息，规则见 ``_accept_existing_task``。

        拒绝时不改动任务（包括标签），并且不返回 hash，下载链会按失败处理并保留缺集。

        :param server: 当前 Transmission 客户端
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
        # TR 始终使用原始种子布局, 返回"Original"
        return downloader or self.get_default_config_name(), torrent_hash, "Original", message

    def _lookup_pending_task_hash(
            self, server: Transmission, expected_hashes: frozenset[str],
    ) -> Tuple[Optional[str], bool]:
        """
        按已知哈希集合严格查询 Transmission 中是否已出现对应任务。
        """
        torrents, error = server.get_torrents(ids=list(expected_hashes))
        if error:
            return None, True
        try:
            for torrent in torrents:
                candidate_hashes = {
                    str(getattr(torrent, key, None) or "").lower()
                    for key in ("hashString", "hash_string", "infohash_v1", "infohash_v2")
                }
                if expected_hashes.intersection(candidate_hashes):
                    return str(torrent.hashString), False
            return None, False
        finally:
            torrents.clear()

    def _finish_pending_whole_download(
            self, server: Transmission, torrent_hash: str,
            downloader: Optional[str], state: torrent_rules.ExistingTaskState,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
        """
        完成无需选集的待确认 Transmission 任务收尾。
        """
        return downloader or self.get_default_config_name(), torrent_hash, "Original", "添加下载任务成功"

    def _finish_pending_selected_download(
            self, server: Transmission, torrent_hash: str, episodes: Set[int],
            custom_words: Optional[str], downloader: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection],
    ) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
        """
        为延迟落地的 Transmission 暂停新任务补做选集并启动。
        """
        selected, message = self._select_download_files(
            server, torrent_hash, episodes, custom_words, episode_selection,
        )
        if not selected:
            return None, None, None, self._discard_failed_selection(server, torrent_hash, message)
        return downloader or self.get_default_config_name(), torrent_hash, "Original", "添加下载任务成功"

    def _finish_pending_existing_task(
            self, server: Transmission, torrent_hash: str, episodes: Optional[Set[int]],
            custom_words: Optional[str], downloader: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection],
            confirmed_selection: Optional[torrent_rules.ConfirmedSelection],
            user_specified: bool,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
        """
        将待确认任务转交 Transmission 已有任务核验流程。
        """
        return self._finish_existing_task(
            server, torrent_hash, episodes, custom_words, downloader,
            episode_selection, confirmed_selection, user_specified=user_specified,
        )

    def _existing_task_files(
            self, server: Transmission, torrent_hash: str,
    ) -> Optional[List[torrent_rules.ExistingTaskFile]]:
        """
        读取已有任务的文件选择与完成状态；selected 视为已选中，已完成字节数达到文件大小视为已完成。
        """
        torrent_files = server.get_files(torrent_hash)
        if not torrent_files:
            return None
        return [
            torrent_rules.ExistingTaskFile(
                file_id=item.id, name=item.name, wanted=bool(item.selected), completed=item.completed >= item.size,
            )
            for item in torrent_files
        ]

    def _enable_existing_files(self, server: Transmission, torrent_hash: str, file_ids: List[int]) -> bool:
        """
        把指定文件设为需要下载；只发送 files-wanted，不发送 files-unwanted，也不改文件优先级。
        """
        return server.set_files(torrent_hash, file_ids)

    def _resume_existing_task(self, server: Transmission, torrent_hash: str) -> bool:
        """
        恢复已暂停的任务，并确认任务已进入校验、下载、做种或对应的排队状态；与新建任务选集后的启动方式一致。
        """
        return server.ensure_torrent_state(torrent_hash, paused=False)

    def _existing_task_state(
            self, server: Transmission, torrent_hash: str,
    ) -> torrent_rules.ExistingTaskState:
        """
        按 Transmission 原始状态归一：stopped 为暂停，本地错误（error=3）为错误，其余为运行。

        Tracker 警告或错误（error=1/2）不影响本地下载，仍按运行处理。
        """
        torrents, error = server.get_torrents(ids=torrent_hash)
        if error or not torrents:
            return torrent_rules.ExistingTaskState.UNKNOWN
        torrent = torrents[0]
        if getattr(torrent, "error", 0) == _TRANSMISSION_LOCAL_ERROR:
            return torrent_rules.ExistingTaskState.ERROR
        if self.__normalize_torrent_state(getattr(torrent, "status", None)) == DownloadTaskState.PAUSED.value:
            return torrent_rules.ExistingTaskState.PAUSED
        return torrent_rules.ExistingTaskState.RUNNING

    def _task_tags(self, server: Transmission, torrent_hash: str) -> Optional[List[str]]:
        """
        读取任务标签；不用 ``get_torrent_tags``，它在查询失败时返回空列表，无法与"没有标签"区分。
        """
        torrents, error = server.get_torrents(ids=torrent_hash)
        if error or not torrents:
            return None
        return [str(tag).strip() for tag in (getattr(torrents[0], "labels", None) or []) if str(tag).strip()]

    def _add_task_tags(self, server: Transmission, torrent_hash: str, tags: List[str], current: List[str]) -> bool:
        """
        Transmission 只能整体覆盖标签，用调用方刚读取的当前标签计算新值。
        """
        labels = current + [tag for tag in tags if tag not in current]
        return server.replace_torrent_labels(ids=torrent_hash, labels=labels)

    def _remove_task_tags(self, server: Transmission, torrent_hash: str, tags: List[str], current: List[str]) -> bool:
        """
        Transmission 只能整体覆盖标签，用调用方刚读取的当前标签计算新值；结果为空时会真正清空标签。
        """
        return server.replace_torrent_labels(ids=torrent_hash, labels=[tag for tag in current if tag not in tags])

    @staticmethod
    def _fetch_files_with_metadata(
            server: Transmission, torrent_hash: str, failure: str,
    ) -> Tuple[List[Any], bool, Optional[str]]:
        """
        暂停磁力取元数据：先启动任务再轮询文件列表，拿到后重新暂停。

        暂停的磁力不建立 peer/DHT 连接，文件列表恒为空；先启动取元数据，
        拿到后再重新暂停选集，超时仍恢复暂停，避免任务永久留在暂停状态。

        :param server: 已配置的 Transmission 客户端
        :param torrent_hash: 需要取元数据的任务哈希
        :param failure: 任务保持暂停时的失败前缀
        :return: 文件列表、取元数据后是否确认暂停、失败说明；失败说明非空时
            文件列表为空列表，暂停状态无效
        """
        if not server.ensure_torrent_state(torrent_hash, paused=False):
            return [], True, f"选集失败，任务 {torrent_hash} 启动任务未确认，请在下载器核实，未记录成功"
        torrent_files = server.get_files(
            torrent_hash,
            retry=_TORRENT_METADATA_RETRY_TIMES,
            interval=_TORRENT_METADATA_RETRY_INTERVAL,
        )
        if not torrent_files:
            if not server.ensure_torrent_state(torrent_hash, paused=True):
                return [], False, f"选集失败，任务 {torrent_hash} 启动任务未确认，请在下载器核实，未记录成功"
            return [], True, f"{failure}：获取种子文件失败"
        paused = server.ensure_torrent_state(torrent_hash, paused=True)
        if not paused:
            logger.warning(f"种子 {torrent_hash} 获取元数据后无法确认暂停，继续选集")
        return torrent_files, paused, None

    @staticmethod
    def _select_download_files(
            server: Transmission, torrent_hash: str, episodes: Set[int], custom_words: Optional[str],
            episode_selection: Optional[torrent_rules.EpisodeSelection] = None,
    ) -> Tuple[bool, str]:
        """
        先确认任务暂停再按来源集数映射选集，确认启动状态后才返回成功。

        视频按目标集交集选择，保留无集号非视频附件；单集请求保留唯一视频兜底。

        :param server: 已配置的 Transmission 客户端
        :param torrent_hash: 需要暂停、选集并恢复的任务哈希
        :param episodes: 需要完整匹配的目标集数；空集合不启动任务
        :param custom_words: 来源识别词，按行参与物理文件名识别
        :param episode_selection: 目标季与已确认的季集对应关系，跨季冲突不参与唯一视频兜底
        :return: 是否确认选集及启动成功，以及失败时的下载器核查说明
        """
        if not server.ensure_torrent_state(torrent_hash, paused=True):
            return False, f"选集失败，任务 {torrent_hash} 无法确认暂停，未执行选集，请在下载器核实"
        failure = f"选集失败，任务 {torrent_hash} 保持暂停，请在下载器检查"
        paused = True
        torrent_files = server.get_files(torrent_hash)
        if not torrent_files:
            torrent_files, paused, error = TransmissionModule._fetch_files_with_metadata(
                server, torrent_hash, failure,
            )
            if error:
                return False, error
        # 取元数据后无法确认暂停时任务仍在运行，后续失败不得再称“保持暂停”。
        state_failure = failure if paused else (
            f"选集失败，任务 {torrent_hash} 启动任务未确认，请在下载器核实，未记录成功"
        )
        media_extensions = {
            str(extension).lower()
            for extension in get_runtime_setting("RMT_MEDIAEXT", [])
        }
        try:
            wanted, unwanted, matched = torrent_rules.select_torrent_files(
                ((item.id, item.name) for item in torrent_files),
                episodes, media_extensions, custom_words, episode_selection,
            )
        finally:
            torrent_files.clear()
        if not episodes or not episodes.issubset(matched):
            return False, f"{state_failure}：未找到目标集数 {sorted(set(episodes) - matched)}，请检查季集映射"
        if not server.set_files(torrent_hash, wanted) or not server.set_unwanted_files(torrent_hash, unwanted):
            return False, f"{state_failure}：文件选择设置未确认"
        if not server.ensure_torrent_state(torrent_hash, paused=False):
            if server.ensure_torrent_state(torrent_hash, paused=True):
                return False, f"{failure}：启动任务未确认，未记录成功"
            return False, f"选集失败，任务 {torrent_hash} 启动任务未确认，请在下载器核实，未记录成功"
        return True, "添加下载任务成功"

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
        servers: Dict[Optional[str], Transmission]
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

        def __get_torrent_size(torrent_data: Torrent) -> int:
            """
            获取任务大小。
            """
            return _get_torrent_attr(torrent_data, "total_size", "totalSize") or 0

        def __get_torrent_labels(torrent_data: Torrent) -> str:
            """
            获取任务标签。
            """
            return ",".join(getattr(torrent_data, "labels", None) or [])

        def __get_torrent_path(torrent_data: Torrent) -> Path:
            """
            获取任务内容路径。
            """
            torrent_path: Path = Path(torrent_data.download_dir) / torrent_data.name
            return torrent_path

        def __build_torrent(downloader_name: Optional[str], torrent_data: Torrent) -> DownloaderTorrent:
            """
            构造统一下载器任务对象。
            """
            meta = MetaInfo(torrent_data.name)
            dlspeed = _get_torrent_attr(
                torrent_data, "rate_download", "rateDownload"
            ) or 0
            upspeed = _get_torrent_attr(
                torrent_data, "rate_upload", "rateUpload"
            ) or 0
            left_until_done = _get_torrent_attr(
                torrent_data, "left_until_done", "leftUntilDone"
            ) or 0
            torrent_path = __get_torrent_path(torrent_data)
            ratio_limit = _get_torrent_attr(torrent_data, "seed_ratio_limit", "seedRatioLimit")
            seeding_time_limit = _get_torrent_attr(torrent_data, "seed_idle_limit", "seedIdleLimit")
            return DownloaderTorrent(
                downloader=downloader_name,
                hash=torrent_data.hashString,
                title=torrent_data.name,
                name=meta.name,
                year=str(meta.year) if meta.year is not None else None,
                season_episode=meta.season_episode,
                path=Path(self.normalize_return_path(torrent_path, downloader_name)),
                save_path=self.normalize_return_path(
                    Path(torrent_data.download_dir), downloader_name
                ) if getattr(torrent_data, "download_dir", None) else None,
                content_path=self.normalize_return_path(torrent_path, downloader_name),
                progress=_normalize_transmission_progress(torrent_data, _get_torrent_attr),
                size=__get_torrent_size(torrent_data),
                # sizeWhenDone 是选中文件全部下载后的数据量，随文件选择变化。
                selected_size=_get_torrent_attr(torrent_data, "size_when_done", "sizeWhenDone"),
                state=self.__normalize_torrent_state(torrent_data.status),
                dlspeed=size_tools.format_compact_size(dlspeed),
                upspeed=size_tools.format_compact_size(upspeed),
                tags=__get_torrent_labels(torrent_data),
                download_limit=_get_torrent_attr(torrent_data, "download_limit", "downloadLimit"),
                upload_limit=_get_torrent_attr(torrent_data, "upload_limit", "uploadLimit"),
                ratio_limit=ratio_limit,
                seeding_time_limit=seeding_time_limit,
                left_time=time_tools.format_duration(
                    left_until_done / dlspeed
                ) if dlspeed > 0 else ''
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
            # 获取已完成且未整理的
            for name, server in servers.items():
                torrents = server.get_completed_torrents(tags=query_tags, transfer=True) or []
                try:
                    for torrent_info in torrents:
                        # 含"已整理"tag的不处理
                        if "已整理" in torrent_info.labels or []:
                            continue
                        path = torrent_info.download_dir
                        # 无法获取下载路径的不处理
                        if not path:
                            logger.debug(f"未获取到 {torrent_info.name} 下载保存路径")
                            continue
                        ret_torrents.extend(self._admit_transfer_torrent(
                            server, __build_torrent(name, torrent_info),
                            save_path=path, content_path=__get_torrent_path(torrent_info),
                        ))
                finally:
                    torrents.clear()
                    del torrents
        elif query_status == TorrentQueryStatus.DOWNLOADING:
            for name, server in servers.items():
                torrents = server.get_downloading_torrents(tags=query_tags) or []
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
                        torrent_state = self.__normalize_torrent_state(torrent_info.status)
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
    def __normalize_torrent_state(status: Optional[str]) -> str:
        """
        归一 Transmission 原始任务状态。
        """
        status_text = str(status or "").strip().lower()
        if status_text in _TRANSMISSION_PAUSED_STATES:
            return DownloadTaskState.PAUSED.value
        if status_text in _TRANSMISSION_DOWNLOADING_STATES:
            return DownloadTaskState.DOWNLOADING.value
        return DownloadTaskState.COMPLETED.value

    def transfer_completed(self, hashs: str, downloader: Optional[str] = None) -> None:
        """
        为整理完成的种子添加“已整理”标签。

        Transmission 只能整体覆盖标签，必须先读到当前标签：旧实现用 ``get_torrent_tags``，它在查询
        失败时返回空列表，覆盖写会清掉 PT 站标签和系统种子标签，只剩"已整理"。现在读取失败就不写，
        任务留在待整理列表，下一轮整理会跳过已整理过的文件并重试打标签。
        写入后若发现期间有新文件被追加（见 ``_has_pending_wanted_files``），撤回标签，让追加的文件
        下载完成后重新进入整理。

        :param hashs: 已完成整理的种子哈希
        :param downloader: 下载器配置名称，省略时使用默认实例
        """
        server = self.get_instance(downloader)
        if not server:
            return None
        labels = self._task_tags(server, hashs)
        if labels is None:
            logger.warning(f"读取种子 {hashs} 的标签失败，本次不写入已整理标签，下一轮整理会重试")
            return None
        tagged = labels if TRANSFERRED_TAG in labels else labels + [TRANSFERRED_TAG]
        if tagged is not labels and not self._add_task_tags(server, hashs, [TRANSFERRED_TAG], labels):
            return None
        if self._has_pending_wanted_files(server, hashs):
            logger.info(f"种子 {hashs} 在整理期间追加了新文件，撤回已整理标签")
            self._withdraw_transferred_label(server, hashs)
        return None

    def _withdraw_transferred_label(self, server: Transmission, torrent_hash: str) -> None:
        """
        撤回刚写入的"已整理"标签，必须基于重新读到的当前标签计算。

        Transmission 只能整体覆盖标签，复核期间别处（PT 站工具、辅种插件）可能刚加了标签，用写入前的旧列表覆盖会
        把它们清掉。读取或写入失败时短暂重试，每次重试都重新读取当前标签；仍不成功就不撤回、只记录：复核走到这里多半
        是因为文件状态也读不到（下载器暂时不可用，"有待下载的文件"只是保守假设），此时标签多数本来就该留着；确实有新
        选中的文件时，下一次对该任务的受理会移除"已整理"，或需要在下载器中手动移除。

        :param server: 当前 Transmission 客户端
        :param torrent_hash: 刚写入"已整理"的任务 hash
        """
        for attempt in range(_LABEL_REREAD_ATTEMPTS):
            if attempt:
                time.sleep(_LABEL_REREAD_INTERVAL)
            current = self._task_tags(server, torrent_hash)
            if current is None:
                continue
            if TRANSFERRED_TAG not in current:
                return
            if self._remove_task_tags(server, torrent_hash, [TRANSFERRED_TAG], current):
                return
        logger.warning(
            f"读取或写入种子 {torrent_hash} 的标签失败，未撤回已整理标签（不用旧列表覆盖，以免清掉其他标签）；"
            "如该任务有新选中的文件，下载完成后请在下载器中移除已整理标签"
        )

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
        :return: 客户端报告的执行结果；找不到适用的下载器时返回 None
        """
        server = self.get_instance(downloader)
        if not server:
            return None
        # 获取原标签，TR默认会覆盖，需追加
        org_tags = server.get_torrent_tags(ids=hashs)
        return server.set_torrent_tag(ids=hashs, tags=tags, org_tags=org_tags)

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
        :param category: 分类，Transmission 不支持
        :param ratio_limit: 分享率限制
        :param seeding_time_limit: 空闲做种时间限制，单位分钟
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
            change_result = server.change_torrent(
                hash_string=hash_string,
                download_limit=download_limit,
                upload_limit=upload_limit,
                ratio_limit=ratio_limit,
                seeding_time_limit=seeding_time_limit,
            )
            results["limits"] = change_result
        if save_path is not None:
            results["save_path"] = server.set_torrent_location(
                hash_string=hash_string,
                location=self.normalize_path(Path(save_path), downloader),
            )
        if tracker_list is not None:
            results["trackers"] = server.update_tracker(
                hash_string=hash_string, tracker_list=tracker_list
            )
        if category is not None:
            results["category"] = False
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
        servers: Dict[Optional[str], Transmission]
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

    def stop_torrents(self, hashs: Union[list[str], str],
                      downloader: Optional[str] = None) -> Optional[bool]:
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
        servers: Iterable[Transmission]
        if downloader:
            server = self.get_instance(downloader)
            if not server:
                return None
            servers = [server]
        else:
            servers = self.get_instances().values()
        # 调用 Transmission 会话接口查询实时传输信息。
        ret_info = []
        for server in servers:
            info = server.transfer_info()
            if not info:
                continue
            ret_info.append(_SchemaDownloaderInfo(
                download_speed=info.download_speed,
                upload_speed=info.upload_speed,
                download_size=info.current_stats.downloaded_bytes,
                upload_size=info.current_stats.uploaded_bytes
            ))
        return ret_info
