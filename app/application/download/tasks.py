"""
下载任务查询与控制应用服务。
"""

from contextvars import ContextVar
from typing import Any, Callable, List, Optional

from app.application.directory import validate_download_save_path
from app.application.download.validation import validate_torrent_hash
from app.application.history import DownloadHistorySnapshot
from app.schemas.transfer import DownloaderTorrent, DownloadTaskMedia
from app.schemas.types import TorrentStatus

# 仅向内置下载器提供本次查询的候选提示，不参与授权，插件调用参数保持原样。
_download_candidates: ContextVar[dict[str, list[str]] | None] = ContextVar("download_candidates", default=None)


def downloading_candidates(name: str | None) -> list[str] | None:
    """
    返回当前实例可定向查询的任务。无提示时仍按原状态查询，空列表不得变成全量查询。
    """
    scope = _download_candidates.get()
    return scope.get(name or "", []) if scope is not None else None


class DownloadTaskService:
    """
    通过下载器和历史端口查询、启停及删除下载任务。
    """

    def __init__(
        self,
        list_torrents: Callable[..., List[DownloaderTorrent]],
        get_history_by_hashes: Callable[
            [list[str]],
            dict[str, DownloadHistorySnapshot],
        ],
        start_torrents: Callable[..., bool],
        stop_torrents: Callable[..., bool],
        remove_torrents: Callable[..., bool],
        *,
        owned_task_keys: Callable[[str, str | None], list[tuple[str, str]] | None] | None = None,
        get_owned_tasks: Callable[
            [str, list[tuple[str, str]]], dict[tuple[str, str], DownloadHistorySnapshot | None]
        ] | None = None,
    ) -> None:
        """
        注入下载器操作和历史读取端口。
        """
        self._list_torrents = list_torrents
        self._get_history_by_hashes = get_history_by_hashes
        self._start_torrents = start_torrents
        self._stop_torrents = stop_torrents
        self._remove_torrents = remove_torrents
        self._get_owned_tasks = get_owned_tasks
        self._owned_task_keys = owned_task_keys

    def downloading(self, name: Optional[str] = None, *, owner_identity: str | None = None) -> List[DownloaderTorrent]:
        """
        查询下载中任务，并附加对应下载历史的媒体与用户信息。

        指定 ``owner_identity`` 时只保留该账号实际提交的任务。

        :param name: 指定下载器；为空时沿用下载器选择规则
        :param owner_identity: 限制到已授权账号实际提交的任务，为空时返回全部任务
        :return: 当前下载中任务及其历史归属信息
        """
        if owner_identity is not None:
            return self._query_owned(name, owner_identity)
        torrents = self._list_torrents(downloader=name, status=TorrentStatus.DOWNLOADING)
        if not torrents:
            return []
        history_map = self._get_history_by_hashes([torrent.hash for torrent in torrents if torrent.hash])
        for torrent in torrents:
            if not torrent.hash:
                continue
            history = history_map.get(torrent.hash)
            if not history:
                continue
            self._populate_history(torrent, history)
        return torrents

    def _query_owned(self, name: str | None, owner: str) -> list[DownloaderTorrent]:
        """
        先界定候选实例，释放数据库会话后查询下载器，最后按实时绑定重新授权。
        """
        if not owner or not self._get_owned_tasks:
            return []
        keys = self._owned_task_keys(owner, name) if self._owned_task_keys else None
        scope: dict[str, list[str]] | None = None
        if keys is not None:
            if not keys:
                return []
            scope = {}
            for instance, value in keys:
                scope.setdefault(instance, []).append(value)
        token = _download_candidates.set(scope)
        try:
            torrents = self._list_torrents(downloader=name, status=TorrentStatus.DOWNLOADING)
        finally:
            _download_candidates.reset(token)
        return self._owned_downloading(torrents, owner) if torrents else []

    def _owned_downloading(
        self, torrents: list[DownloaderTorrent], owner_identity: str,
    ) -> list[DownloaderTorrent]:
        """
        按内部绑定表中的账号归属、下载器和任务 Hash 查询本人任务，不依赖任务标签。

        返回独立副本，保留下载器返回的标签。

        :param torrents: 下载器返回的当前任务列表
        :param owner_identity: 本次请求的稳定账号身份
        :return: 匹配到的任务副本，无匹配记录时返回空列表
        """
        lookup = self._get_owned_tasks
        if not lookup or not owner_identity:
            return []
        tasks = sorted({(torrent.downloader, torrent.hash) for torrent in torrents if torrent.downloader and torrent.hash})
        history_map = lookup(owner_identity, tasks)
        owned = []
        for torrent in torrents:
            task = (torrent.downloader, torrent.hash) if torrent.downloader and torrent.hash else None
            if task is not None and task in history_map:
                snapshot = torrent.model_copy()
                if history := history_map[task]:
                    self._populate_history(snapshot, history)
                owned.append(snapshot)
        return owned

    @staticmethod
    def _populate_history(torrent: DownloaderTorrent, history: DownloadHistorySnapshot) -> None:
        """
        把已定位的下载历史展示信息填充到任务对象。
        """
        torrent.media = DownloadTaskMedia(
            media_source=history.media_source,
            media_id=history.media_id,
            type=history.type,
            title=history.title,
            season=history.seasons,
            episode=history.episodes,
            image=history.poster,
            poster=history.poster,
            backdrop=history.image,
        )
        torrent.site_name = history.torrent_site
        torrent.userid = history.userid
        torrent.username = history.username

    def set_downloading(
        self,
        hash_str: str,
        operation: str,
        name: Optional[str] = None,
    ) -> bool:
        """
        按 start/stop 操作控制单个下载任务。
        """
        if operation == "start":
            return self._start_torrents(hashs=[hash_str], downloader=name)
        if operation == "stop":
            return self._stop_torrents(hashs=[hash_str], downloader=name)
        return False

    def remove_downloading(
        self,
        hash_str: str,
        name: Optional[str] = None,
    ) -> bool:
        """
        删除单个下载任务。
        """
        return self._remove_torrents(hashs=[hash_str], downloader=name)


class DownloadTaskMutationService:
    """
    执行单个下载任务的受控高级修改。
    """

    def __init__(
        self,
        *,
        list_torrents: Callable[..., list[Any]],
        set_tags: Callable[..., bool],
        set_downloading: Callable[..., bool],
        update_torrent: Callable[..., dict[str, bool]],
    ) -> None:
        """
        注入下载器查询和修改端口。
        """
        self._list_torrents = list_torrents
        self._set_tags = set_tags
        self._set_downloading = set_downloading
        self._update_torrent = update_torrent

    @staticmethod
    def _normalize_list(values: Optional[list[str]]) -> Optional[list[str]]:
        """
        移除字符串列表中的空项。
        """
        if values is None:
            return None
        return [str(value).strip() for value in values if str(value).strip()]

    @staticmethod
    def _result(operation: str, success: bool, message: str) -> dict[str, Any]:
        """
        构造一个稳定的子操作响应。
        """
        return {
            "operation": operation,
            "success": success,
            "message": message,
        }

    def update(
        self,
        *,
        hash_value: str,
        action: Optional[str] = None,
        tags: Optional[list[str]] = None,
        downloader: Optional[str] = None,
        download_limit: Optional[float] = None,
        upload_limit: Optional[float] = None,
        trackers: Optional[list[str]] = None,
        save_path: Optional[str] = None,
        category: Optional[str] = None,
        ratio_limit: Optional[float] = None,
        seeding_time_limit: Optional[int] = None,
    ) -> dict[str, Any]:
        """
        校验并执行启停、标签、限速、Tracker 与保存位置修改。
        """
        validate_torrent_hash(hash_value)
        if action not in {None, "start", "stop"}:
            raise ValueError("action 只支持 start 或 stop")
        tags = self._normalize_list(tags)
        trackers = self._normalize_list(trackers)
        mutation_values = (
            action,
            tags,
            download_limit,
            upload_limit,
            trackers,
            save_path,
            category,
            ratio_limit,
            seeding_time_limit,
        )
        if not any(value is not None and value != [] for value in mutation_values):
            raise ValueError("至少需要指定一个要更新的字段")
        resolved_downloader = downloader
        if not resolved_downloader:
            torrents = (
                self._list_torrents(
                    hashs=[hash_value],
                    include_all_tags=True,
                )
                or []
            )
            resolved_downloader = getattr(torrents[0], "downloader", None) if torrents else None
        if not resolved_downloader:
            raise ValueError("未找到下载任务或下载器不可用")
        if save_path is not None:
            save_path = validate_download_save_path(save_path)
        results = []
        if tags:
            success = bool(
                self._set_tags(
                    hashs=[hash_value],
                    tags=tags,
                    downloader=resolved_downloader,
                )
            )
            results.append(
                self._result(
                    "tags",
                    success,
                    f"成功设置标签：{', '.join(tags)}" if success else "设置标签失败",
                )
            )
        if action:
            success = bool(
                self._set_downloading(
                    hash_str=hash_value,
                    oper=action,
                    name=resolved_downloader,
                )
            )
            action_name = "开始" if action == "start" else "暂停"
            results.append(
                self._result(
                    action,
                    success,
                    f"成功{action_name}下载任务" if success else f"{action_name}下载任务失败",
                )
            )
        advanced_values = (
            download_limit,
            upload_limit,
            trackers,
            save_path,
            category,
            ratio_limit,
            seeding_time_limit,
        )
        if any(value is not None and value != [] for value in advanced_values):
            update_result = (
                self._update_torrent(
                    hash_string=hash_value,
                    downloader=resolved_downloader,
                    download_limit=download_limit,
                    upload_limit=upload_limit,
                    tracker_list=trackers,
                    save_path=save_path,
                    category=category,
                    ratio_limit=ratio_limit,
                    seeding_time_limit=seeding_time_limit,
                )
                or {}
            )
            labels = {
                "limits": "限速/做种策略",
                "trackers": "Tracker",
                "save_path": "保存目录",
                "category": "分类",
            }
            for operation, success in update_result.items():
                label = labels.get(operation, operation)
                results.append(
                    self._result(
                        operation,
                        bool(success),
                        f"{label}修改成功" if success else f"{label}修改失败或下载器不支持",
                    )
                )
        return {
            "hash": hash_value,
            "downloader": resolved_downloader,
            "results": results,
        }
