"""
下载器任务与账号的内部绑定，不随下载历史清理而删除。
"""

from sqlalchemy import ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, get_id_column


class DownloadTask(Base):
    """
    保存每个下载器与 Hash 最近一次新建任务的账号归属。

    :ivar id: 内部绑定记录主键
    :ivar downloader: 实际下载器实例名称
    :ivar download_hash: 下载器中的任务 Hash
    :ivar owner_identity: 新建任务时的稳定账号身份；系统任务为空
    :ivar history_id: 新建任务的历史记录主键；历史删除后为空，归属仍保留
    """

    id = get_id_column()
    downloader: Mapped[str] = mapped_column(String, nullable=False)
    download_hash: Mapped[str] = mapped_column(String, nullable=False)
    owner_identity: Mapped[str | None] = mapped_column(String(32))
    history_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("downloadhistory.id", ondelete="SET NULL"),
    )

    __table_args__ = (
        Index("ux_downloadtask_downloader_hash", "downloader", "download_hash", unique=True),
        Index("ix_downloadtask_owner_identity", "owner_identity"),
    )
