"""
MusicBrainz 艺人规范名与已确认别名的 ORM 模型。

会话及事务由调用方管理，本模块不负责提交或回滚。
"""

from typing import Self

from sqlalchemy import Boolean, Index, String, UniqueConstraint, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.db.base import Base, get_id_column


class MusicArtistAlias(Base):
    """
    一条 MusicBrainz 艺人名称映射；同名名称允许关联多个艺人以保留消歧信息。

    :ivar id: 数据库行主键，不接受初始化参数
    :param musicbrainz_artist_id: MusicBrainz Artist UUID
    :param canonical_name: MusicBrainz Artist 的规范主名称
    :param alias_name: 该艺人的规范名、来源署名或已确认别名
    :param alias_key: 忽略繁简、大小写、变音符和标点的匹配键
    :param alias_locale: MusicBrainz 别名语言或区域
    :param alias_type: MusicBrainz 别名类型
    :param alias_primary: MusicBrainz 首选标记
    :param display_name: 可选人工指定显示名
    """

    __table_args__ = (
        UniqueConstraint(
            "musicbrainz_artist_id",
            "alias_key",
            name="ux_musicartistalias_artist_key",
        ),
        Index("ix_musicartistalias_alias_key", "alias_key"),
    )

    id = get_id_column()
    musicbrainz_artist_id: Mapped[str] = mapped_column(String(36), nullable=False)
    canonical_name: Mapped[str] = mapped_column(String(500), nullable=False)
    alias_name: Mapped[str] = mapped_column(String(500), nullable=False)
    alias_key: Mapped[str] = mapped_column(String(500), nullable=False)
    alias_locale: Mapped[str | None] = mapped_column(String(35), nullable=True)
    alias_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    alias_primary: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(500), nullable=True)

    @classmethod
    def get_by_artist_id(cls, db: Session, artist_id: str) -> list[Self]:
        """
        在调用方 Session 中读取同一 MusicBrainz 艺人的全部名称映射。

        :param db: 调用方持有的数据库会话
        :param artist_id: MusicBrainz Artist UUID
        :return: 该艺人的名称映射行
        """
        return list(db.execute(select(cls).where(cls.musicbrainz_artist_id == artist_id)).scalars().all())

    @classmethod
    def get_by_alias_key(cls, db: Session, alias_key: str) -> list[Self]:
        """
        在调用方 Session 中按精确标准化名称键读取匹配的艺人映射。

        :param db: 调用方持有的数据库会话
        :param alias_key: 已标准化的艺名键
        :return: 可能对应一个或多个 MusicBrainz 艺人的名称映射行
        """
        return list(db.execute(select(cls).where(cls.alias_key == alias_key)).scalars().all())
