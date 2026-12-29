"""
本地媒体的成员观看记录。
"""

from sqlalchemy import JSON, BigInteger, Boolean, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, get_id_column
from app.schemas.common import JsonData


class LocalWatchRecord(Base):
    """
    以成员与逻辑条目标识保存断点。用户名由账号外键管理，作品移出媒体库不删除断点。
    """

    id = get_id_column()
    username: Mapped[str] = mapped_column(
        String, ForeignKey("user.name", onupdate="CASCADE", ondelete="CASCADE"), nullable=False,
    )
    item_id: Mapped[str] = mapped_column(String, nullable=False)
    updated: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resumable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    value: Mapped[JsonData] = mapped_column(JSON, nullable=False)

    __table_args__ = (
        UniqueConstraint("username", "item_id", name="uq_localwatchrecord_username_item_id"),
        Index("ix_localwatchrecord_resume", "username", "resumable", "updated", "item_id"),
    )
