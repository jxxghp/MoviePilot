"""
下载器任务查询和控制 owner。
"""

from typing import Any, List, Optional, Union

from app.application.download.tasks import DownloadTaskService
from app.chain.download.contract import _DownloadOwnerBase
from app.foundation import size as size_tools
from app.runtime.events import Event
from app.runtime.log import logger
from app.schemas.message import Message
from app.schemas.transfer import DownloaderTorrent
from app.schemas.transfer import DownloaderTorrent as _SchemaDownloaderTorrent
from app.schemas.types import (
    EventType,
    MessageType,
    NotificationChannel,
    TorrentStatus,
)


class DownloadTaskOwner(_DownloadOwnerBase):
    """
    下载器任务查询和控制 owner。
    """

    def remote_downloading(
        self,
        channel: NotificationChannel,
        userid: Union[str, int, None] = None,
        source: Optional[str] = None,
    ) -> None:
        """
        查询正在下载的任务，并发送消息
        """
        torrents = self.list_torrents(status=TorrentStatus.DOWNLOADING)
        if not torrents:
            self.post_message(Message(
                channel=channel,
                source=source,
                mtype=MessageType.Download,
                title="没有正在下载的任务！",
                userid=userid,
                link=self.runtime_config.downloading_url,
                save_history=False,
            ))
            return
        title = f"共 {len(torrents)} 个任务正在下载："
        messages = []
        index = 1
        for torrent in torrents:
            messages.append(f"{index}. {torrent.title} "
                            f"{size_tools.format_compact_size(torrent.size or 0)} "
                            f"{round(torrent.progress or 0, 1)}%")
            index += 1
        self.post_message(Message(
            channel=channel,
            source=source,
            mtype=MessageType.Download,
            title=title,
            text="\n".join(messages),
            userid=userid,
            link=self.runtime_config.downloading_url,
            save_history=False,
        ))

    def downloading(
        self, name: Optional[str] = None, *, require_source: bool = False, owner_identity: str | None = None,
    ) -> List[DownloaderTorrent]:
        """
        查询下载中任务并补全历史归属，小组件可要求来源报告明确结果。

        :param name: 指定下载器；为空时沿用原选择规则
        :param require_source: 拒绝来源返回 None，普通页面仍保留原空列表兼容行为
        :param owner_identity: 限制到已授权账号实际提交的任务
        :return: 当前下载任务与原历史用户归属信息
        :raises ValueError: 严格读取未取得有效来源结果
        """
        return self._download_task_service(require_source=require_source).downloading(name, owner_identity=owner_identity)

    def set_downloading(self, hash_str: str, oper: str, name: Optional[str] = None) -> bool:
        """
        控制下载任务 start/stop
        """
        return self._download_task_service().set_downloading(
            hash_str,
            oper,
            name,
        )

    def remove_downloading(self, hash_str: str, name: Optional[str] = None) -> bool:
        """
        删除下载任务
        """
        return self._download_task_service().remove_downloading(hash_str, name)

    def _download_task_service(self, *, require_source: bool = False) -> DownloadTaskService:
        """
        构造绑定当前下载器能力与历史仓储的任务服务。

        :param require_source: 开启时不将未知来源状态归一为成功空结果
        :return: 使用当前链端口的任务查询服务
        """
        def list_torrents(**kwargs: Any) -> List[DownloaderTorrent]:
            """
            把下载器允许的空结果归一为应用服务要求的列表。
            """
            result = self.list_torrents(**kwargs)
            if require_source and result is None:
                raise ValueError("下载来源暂不可用")
            return result or []

        return DownloadTaskService(
            list_torrents=list_torrents,
            get_history_by_hashes=self.download_history_repository.get_by_hashes,
            start_torrents=self.start_torrents,
            stop_torrents=self.stop_torrents,
            remove_torrents=self.remove_torrents,
            owned_task_keys=getattr(self.download_history_repository, "owned_task_keys", None),
            get_owned_tasks=getattr(self.download_history_repository, "get_owned_tasks", None),
        )

    def _download_file_deleted(self, event: Event) -> None:
        """
        下载文件删除时，按查询到的下载器实例同步删除任务并通知下游。

        旧 provider 未返回实例名时保留默认实例调用，兼容既有插件实现。
        """
        if not event:
            return
        event_data = event.event_data if isinstance(event.event_data, dict) else {}
        hash_str = event_data.get("hash")
        if not hash_str:
            return
        logger.warn(f"检测到下载源文件被删除，删除下载任务（不含文件）：{hash_str}")
        torrents: List[_SchemaDownloaderTorrent] = self.list_torrents(hashs=[hash_str]) or []
        if torrents:
            downloaders = list(dict.fromkeys(
                torrent.downloader for torrent in torrents if torrent.downloader
            ))
            if downloaders:
                for downloader in downloaders:
                    self.remove_torrents(
                        hashs=[hash_str],
                        delete_file=False,
                        downloader=downloader,
                    )
            else:
                self.remove_torrents(hashs=[hash_str], delete_file=False)
            # 发出下载任务删除事件，如需处理辅种，可监听该事件
            self.eventmanager.send_event(EventType.DownloadDeleted, {
                "hash": hash_str,
                "torrents": [torrent.model_dump() for torrent in torrents]
            })
        else:
            logger.info(f"没有在下载器中查询到 {hash_str} 对应的下载任务")
