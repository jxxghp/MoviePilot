"""
下载任务内部归属绑定的事务内写入与查询。
"""

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.db.base import DbOper
from app.db.models.downloadhistory import DownloadHistory
from app.db.models.downloadtask import DownloadTask


class DownloadTaskOper(DbOper):
    """
    在调用方会话中维护独立于历史保留周期的任务归属。
    """

    def stage_bind(
        self, *, downloader: str, download_hash: str, owner_identity: str | None, history_id: int,
    ) -> None:
        """
        原子替换新建任务的归属，与历史及后续事件使用同一事务。

        :param downloader: 实际下载器实例名称
        :param download_hash: 新建任务的 Hash
        :param owner_identity: 已认证账号身份；为空时清除同任务键的旧归属
        :param history_id: 本次新建任务已分配的历史主键
        :raises RuntimeError: 调用方未提供同步 Session
        """
        if not isinstance(self._db, Session):
            raise RuntimeError("下载任务归属写入需要调用方提供同步 Session")
        insert = pg_insert if self._db.get_bind().dialect.name == "postgresql" else sqlite_insert
        statement = insert(DownloadTask).values(
            downloader=downloader, download_hash=download_hash,
            owner_identity=owner_identity, history_id=history_id,
        )
        self._db.execute(statement.on_conflict_do_update(
            index_elements=[DownloadTask.downloader, DownloadTask.download_hash],
            set_={"owner_identity": statement.excluded.owner_identity, "history_id": statement.excluded.history_id},
        ))

    def owned_task_keys(self, owner_identity: str, downloader: str | None) -> list[tuple[str, str]] | None:
        """
        只读绑定表的实例和哈希。超过一次定向查询的上限时返回 None，保留按下载状态查询。

        :param owner_identity: 已认证的稳定账号身份
        :param downloader: 可选的下载器名称
        :return: 小规模候选键，空列表表示没有绑定
        """
        if not owner_identity:
            return []

        def read(session: Session) -> list[tuple[str, str]] | None:
            """
            利用账号索引限制读取量，避免加载历史模型及长期积累的失效绑定。
            """
            query = select(DownloadTask.downloader, DownloadTask.download_hash).where(
                DownloadTask.owner_identity == owner_identity,
            )
            if downloader:
                query = query.where(DownloadTask.downloader == downloader)
            rows = session.execute(query.limit(201)).all()
            return [(name, value) for name, value in rows] if len(rows) <= 200 else None

        return self._execute_sync_query(read)

    def get_owned_tasks(
        self, owner_identity: str, tasks: list[tuple[str, str]],
    ) -> dict[tuple[str, str], DownloadHistory | None]:
        """
        从内部表核对本人任务，并一次查询取得仍保留的历史展示信息。

        :param owner_identity: 已认证的稳定账号身份；为空时不查询
        :param tasks: 当前下载器实例与 Hash 对；为空时不查询
        :return: 本人任务到历史记录的映射；历史已删除时值为空，绑定仍有效
        """
        if not owner_identity or not tasks:
            return {}

        def read(session: Session) -> dict[tuple[str, str], DownloadHistory | None]:
            """
            外连接历史以保留清理历史后的任务可见性。
            """
            records = session.execute(select(DownloadTask, DownloadHistory).outerjoin(
                DownloadHistory, DownloadTask.history_id == DownloadHistory.id,
            ).where(
                DownloadTask.owner_identity == owner_identity,
                tuple_(DownloadTask.downloader, DownloadTask.download_hash).in_(tasks),
            ))
            return {(task.downloader, task.download_hash): history for task, history in records}

        return self._execute_sync_query(read)
