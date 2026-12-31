"""
读取下载任务并写入工作流上下文。
"""

from itertools import batched
from typing import Any

from app.runtime.stop import runtime_stop_state
from app.schemas.download import DownloadTask
from app.schemas.workflow import ActionContext, ActionParams
from app.workflow.actions import ActionChain, BaseAction


class FetchDownloadsParams(ActionParams):
    """
    获取下载任务参数
    """
    pass


class FetchDownloadsAction(BaseAction):
    """
    获取下载任务
    """

    contract = {
        "inputs": [{"name": "downloads", "label": "下载任务", "kind": "list"}],
        "outputs": [{"name": "downloads", "label": "下载任务", "kind": "list", "merge": "replace"}],
        "concurrency_key": "download",
    }

    def __init__(self, action_id: str) -> None:
        """
        初始化当前动作独立的执行状态。
        """
        super().__init__(action_id)
        self._downloads: list[DownloadTask] = []

    name = "获取下载任务"
    description = "获取下载队列中的任务状态"
    data = FetchDownloadsParams().model_dump()

    @property
    def success(self) -> bool:
        """
        返回当前动作是否已达到完成条件。
        """
        return self.done

    def execute(self, workflow_id: int, params: dict[str, object], context: ActionContext) -> ActionContext:
        """
        更新downloads中的下载任务状态
        """
        self._downloads = context.downloads or []
        if not self._downloads:
            self.job_done("无下载任务")
            return context

        groups: dict[str | None, dict[str, list[DownloadTask]]] = {}
        for download in self._downloads:
            if download.download_id:
                groups.setdefault(download.downloader, {}).setdefault(download.download_id, []).append(download)
        for downloader, tasks in groups.items():
            chain = ActionChain()
            for keys in batched(tasks, 200):
                if runtime_stop_state.is_workflow_stopped(workflow_id):
                    return context
                rows = chain.list_torrents(hashs=list(keys), downloader=downloader)
                if len(keys) > 1 and (rows is None or any(not getattr(row, "hash", None) for row in rows)):
                    # 旧插件可能不支持批量关联，回到原来的逐任务查询。
                    for key in keys:
                        if runtime_stop_state.is_workflow_stopped(workflow_id):
                            return context
                        single = chain.list_torrents(hashs=[key], downloader=downloader)
                        self._apply_batch(tasks, (key,), single or [])
                else:
                    self._apply_batch(tasks, keys, rows or [])
        if all(d.completed for d in self._downloads):
            self.job_done("下载任务已全部完成")
        return context

    @staticmethod
    def _apply_batch(tasks: dict[str, list[DownloadTask]], keys: tuple[str, ...], rows: list[Any]) -> None:
        """
        按实例内的哈希关联乱序响应。保留单任务旧插件的无哈希响应与原有缺失任务完成语义。
        """
        matched = {}
        for row in rows:
            key = keys[0] if len(keys) == 1 else getattr(row, "hash", None)
            if key:
                matched[key.casefold()] = row
        for key in keys:
            row = matched.get(key.casefold())
            for task in tasks[key]:
                if row is not None:
                    task.path = str(row.path) if row.path is not None else None
                task.completed = row is None or (row.progress is not None and row.progress >= 100)
