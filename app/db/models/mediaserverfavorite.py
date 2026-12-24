"""
按用户隔离的媒体服务器条目标记收藏记录的 ORM 模型。

会话及事务由调用方管理，本模块不负责提交或回滚。
"""

from typing import Optional

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, get_id_column


class MediaServerFavorite(Base):
    """
    媒体服务器用户收藏条目表。

    通过 `user_id` 关联当前用户并在删除用户时级联清理，同时使用不可变的 `owner`
    （用户 `notification_identity`）隔离记录，防止删除重建账号或主键复用继承旧收藏。
    """

    id = get_id_column()
    # 当前用户主键，仅用于外键级联清理。
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    # 不可变用户身份标识，防止账号删除重建或主键复用造成数据串户。
    owner: Mapped[str] = mapped_column(String(32), nullable=False)
    # 媒体服务器配置名称。
    server: Mapped[str] = mapped_column(String(120), nullable=False)
    # 媒体服务器类型标识，例如 emby、jellyfin、plex。
    server_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    # 媒体服务器分配的条目标识。
    item_id: Mapped[str] = mapped_column(String(200), nullable=False)
    # 条目维度：Movie、Series、Season、Episode、MusicAlbum、Audio 等。
    item_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    # 统一业务媒体类型：电影、电视剧、音乐。
    media_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    # 条目标题快照，用于服务器暂时离线时兜底展示。
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    # 发行或首播年份快照。
    year: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # 可选媒体服务器网页跳转地址快照（不保存任何凭据或过期签名图片）。
    link: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    # 图片代理访问是否需要携带服务端 Cookie。
    use_cookies: Mapped[Optional[bool]] = mapped_column(Boolean(), default=False, nullable=True)
    # 收藏时间（UTC Unix 秒），用于按最新收藏倒序展示。
    created_at: Mapped[float] = mapped_column(Float, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "owner",
            "server",
            "item_id",
            name="uq_mediaserverfavorite_owner_server_item",
        ),
        Index("ix_mediaserverfavorite_owner_created", "owner", "created_at", "id"),
    )
