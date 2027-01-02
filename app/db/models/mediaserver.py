"""
媒体服务器条目缓存的 ORM 模型与会话内数据操作。

会话及事务由调用方管理，本模块不负责提交或回滚。
"""

from collections.abc import Collection
from datetime import datetime
from typing import Any, List, Optional, Self

from sqlalchemy import JSON, BigInteger, Float, Index, LargeBinary, Select, String, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.db.base import Base, execute_dml, get_id_column
from app.db.models._constraints import media_identity_constraint
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER
from app.schemas.types import MediaSource


class MediaServerItem(Base):
    """
    媒体服务器媒体条目表
    """
    id = get_id_column()
    # 服务器类型
    server: Mapped[Optional[str]] = mapped_column(String)
    # 媒体库ID
    library: Mapped[Optional[str]] = mapped_column(String)
    # 媒体服务器分配的条目标识。
    item_id: Mapped[Optional[str]] = mapped_column(String, index=True)
    # 类型
    item_type: Mapped[Optional[str]] = mapped_column(String)
    # 标题
    title: Mapped[Optional[str]] = mapped_column(String, index=True)
    # 同步时预生成的浏览首字母，旧记录可在浏览时补算。
    title_initial: Mapped[Optional[str]] = mapped_column(String(1))
    # 原标题
    original_title: Mapped[Optional[str]] = mapped_column(String)
    # 年份
    year: Mapped[Optional[str]] = mapped_column(String)
    # 媒体数据源与原生ID
    media_source: Mapped[Optional[str]] = mapped_column(String, index=True)
    media_id: Mapped[Optional[str]] = mapped_column(String, index=True)
    # 路径
    path: Mapped[Optional[str]] = mapped_column(String)
    # 季集
    seasoninfo: Mapped[Optional[Any]] = mapped_column(JSON, default=dict)
    # 备注
    note: Mapped[Optional[Any]] = mapped_column(JSON)
    # 同步时间
    lst_mod_date: Mapped[Optional[str]] = mapped_column(
        String, default=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    )

    __table_args__ = (
        media_identity_constraint("mediaserveritem"),
        Index('ix_mediaserveritem_library_browse', 'server', 'library', 'item_type', 'title'),
        Index('ux_mediaserveritem_server_item_id', 'server', 'item_id', unique=True),
        Index(
            'ix_mediaserveritem_media_identity_type',
            'media_source', 'media_id', 'item_type',
        ),
    )

    @classmethod
    def get_by_itemid(cls, db: Session, item_id: str) -> Optional[Self]:
        """
        按媒体条目 ID 查询首条记录。
        """
        item: Optional[Self] = db.execute(select(cls).where(cls.item_id == item_id)).scalars().first()
        return item

    @classmethod
    def get_by_server_itemid(cls, db: Session, server: str, item_id: str) -> Optional[Self]:
        """
        在指定服务器中按媒体条目 ID 查询首条记录。
        """
        item: Optional[Self] = db.execute(
            select(cls).where(cls.server == server, cls.item_id == item_id)
        ).scalars().first()
        return item

    @classmethod
    def empty(cls, db: Session, server: Optional[str] = None) -> None:
        """
        在调用方事务中暂存媒体服务器条目清空操作。
        """
        statement = delete(cls)
        if server is not None:
            statement = statement.where(cls.server == server)
        db.execute(statement, execution_options={"synchronize_session": False})

    @classmethod
    def delete_by_server_itemid(cls, db: Session, server: str, item_id: str) -> int:
        """
        在调用方事务中删除指定服务器和条目标识对应的本地同步缓存记录。

        :param db: 当前数据库会话
        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 实际删除的行数
        """
        return execute_dml(
            db,
            delete(cls).where(cls.server == server, cls.item_id == item_id),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def delete_stale(cls, db: Session, server: str, sync_time: str) -> int:
        """
        在调用方事务中删除本轮同步未更新的条目。
        """
        return execute_dml(
            db,
            delete(cls).where(
                cls.server == server,
                or_(cls.lst_mod_date.is_(None), cls.lst_mod_date != sync_time),
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def delete_excluded_servers(cls, db: Session, servers: List[str]) -> int:
        """
        在调用方事务中删除不属于启用服务器的外部缓存条目，保留内置本地媒体库投影。
        """
        statement = delete(cls).where(
            or_(cls.server.is_(None), cls.server != LOCAL_MEDIA_SERVER)
        )
        if servers:
            statement = statement.where(
                or_(cls.server.is_(None), ~cls.server.in_(servers))
            )
        return execute_dml(
            db, statement, execution_options={"synchronize_session": False}
        )

    @classmethod
    def exist_by_media_identity(
            cls, db: Session, media_source: MediaSource | str, media_id: str,
            mtype: Optional[str],
            server: Optional[str] = None,
    ) -> Optional[Self]:
        """
        按规范媒体身份和类型查询媒体服务器条目。
        """
        statement = select(cls).where(
            cls.media_source == str(media_source),
            cls.media_id == str(media_id),
            cls.item_type == mtype,
        )
        if server:
            statement = statement.where(cls.server == server)
        item: Optional[Self] = db.execute(statement).scalars().first()
        return item

    @classmethod
    def exists_by_title(
            cls, db: Session, title: str, mtype: Optional[str], year: Optional[str | int],
            server: Optional[str] = None,
    ) -> Optional[Self]:
        """
        按标题及可选类型、年份和服务器查询首条记录。
        """
        statement = select(cls).where(cls.title == title)
        if mtype:
            statement = statement.where(cls.item_type == mtype)
        if year:
            statement = statement.where(cls.year == str(year))
        if server:
            statement = statement.where(cls.server == server)
        item: Optional[Self] = db.execute(statement).scalars().first()
        return item

    @classmethod
    def _apply_server_scope(
            cls,
            statement: Select[tuple["MediaServerItem"]],
            server: Optional[str] = None,
            servers: Optional[Collection[str]] = None,
            *,
            exclude_local_default: bool = True,
    ) -> Select[tuple["MediaServerItem"]]:
        """
        为查询语句附加媒体服务器范围约束；未指定外部列表时默认排除本地媒体库条目。
        """
        if server:
            return statement.where(cls.server == server)
        if servers is not None:
            return statement.where(cls.server.in_(tuple(servers)))
        if exclude_local_default:
            # 未绑定成员的通用查询只包含外部缓存。本地命中由授权视图投影。
            return statement.where(or_(cls.server.is_(None), cls.server != LOCAL_MEDIA_SERVER))
        return statement

    @classmethod
    def _cross_source_title_statement(
            cls, title: str, mtype: Optional[str], year: str | int,
            media_source: MediaSource | str, server: Optional[str] = None,
            servers: Optional[Collection[str]] = None,
            exclude_local_default: bool = False,
    ) -> Select[tuple["MediaServerItem"]]:
        """
        构造跨来源标题回退查询；同来源条目在精确身份未命中时必然是另一部作品。
        """
        statement = select(cls).where(
            cls.title == title,
            cls.year == str(year),
            or_(cls.media_source.is_(None), cls.media_source != str(media_source)),
        )
        if mtype:
            statement = statement.where(cls.item_type == mtype)
        statement = cls._apply_server_scope(
            statement, server=server, servers=servers, exclude_local_default=exclude_local_default
        )
        return statement.order_by(cls.id)

    @classmethod
    def list_cross_source_by_title(
            cls, db: Session, title: str, mtype: Optional[str], year: str | int,
            media_source: MediaSource | str, server: Optional[str] = None,
    ) -> List["MediaServerItem"]:
        """
        返回可作为跨来源候选的同标题同年份条目。
        """
        statement = cls._cross_source_title_statement(
            title, mtype, year, media_source, server
        )
        return list(db.execute(statement).scalars().all())

    @classmethod
    async def async_get_by_itemid(cls, db: AsyncSession, item_id: str) -> Optional[Self]:
        """
        异步按媒体条目 ID 查询首条记录。
        """
        result = await db.execute(select(cls).filter(cls.item_id == item_id))
        item: Optional[Self] = result.scalars().first()
        return item

    @classmethod
    async def async_exist_by_media_identity(
            cls, db: AsyncSession, media_source: MediaSource | str, media_id: str,
            mtype: Optional[str],
            server: Optional[str] = None,
            servers: Optional[Collection[str]] = None,
    ) -> Optional[Self]:
        """
        异步按规范媒体身份和类型查询媒体服务器条目。
        """
        if not server and servers is not None and not servers:
            return None
        statement = cls._apply_server_scope(
            select(cls).filter(
                cls.media_source == str(media_source),
                cls.media_id == str(media_id),
                cls.item_type == mtype,
            ),
            server=server,
            servers=servers,
        )
        result = await db.execute(statement)
        item: Optional[Self] = result.scalars().first()
        return item

    @classmethod
    async def async_list_cross_source_by_title(
            cls, db: AsyncSession, title: str, mtype: Optional[str], year: str | int,
            media_source: MediaSource | str, server: Optional[str] = None,
            servers: Optional[Collection[str]] = None,
    ) -> List["MediaServerItem"]:
        """
        异步返回可作为跨来源候选的同标题同年份条目。
        """
        if not server and servers is not None and not servers:
            return []
        statement = cls._cross_source_title_statement(
            title, mtype, year, media_source, server, servers=servers, exclude_local_default=True
        )
        result = await db.execute(statement)
        return list(result.scalars().all())

    @classmethod
    async def async_exists_by_title(
            cls, db: AsyncSession, title: str, mtype: Optional[str], year: Optional[str | int],
            server: Optional[str] = None,
            servers: Optional[Collection[str]] = None,
    ) -> Optional[Self]:
        """
        异步按标题及可选类型、年份和服务器查询首条记录。
        """
        if not server and servers is not None and not servers:
            return None
        if not mtype and not year:
            statement = select(cls).filter(cls.title == title)
        elif not year:
            statement = select(cls).filter(cls.title == title, cls.item_type == mtype)
        elif not mtype:
            statement = select(cls).filter(cls.title == title, cls.year == str(year))
        else:
            statement = select(cls).filter(
                cls.title == title,
                cls.item_type == mtype,
                cls.year == str(year),
            )
        statement = cls._apply_server_scope(statement, server=server, servers=servers)
        result = await db.execute(statement)
        item: Optional[Self] = result.scalars().first()
        return item


class LocalLibraryRevision(Base):
    """
    与条目同事务发布的目录指纹。数据库仅在指纹与当前已核验的目录完全一致时承担分页。
    """

    # 分库固定标识，不保存路径或成员授权。
    id = get_id_column()
    library: Mapped[str] = mapped_column(String(48), nullable=False, unique=True)
    # 目录、文件和附属文件的内容版本摘要。
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False)


class LocalIndexState(Base):
    """
    分库最近成功发布的完整关系索引，根目录、合并组及音乐开关共同限定有效范围。
    """

    id = get_id_column()
    # 分库固定标识。
    library: Mapped[str] = mapped_column(String(48), nullable=False)
    # 存储、根路径、合并组和音乐开关的摘要。
    scope_key: Mapped[str] = mapped_column(String(32), nullable=False)
    # 与兼容投影同一事务的内容指纹。
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False)
    # 每次发布生成的新代号，阻止过期写入。
    generation: Mapped[str] = mapped_column(String(32), nullable=False)
    # 目录身份、数量和概览，不含成员资料。
    manifest: Mapped[Any] = mapped_column(JSON, nullable=False)

    __table_args__ = (
        Index("ux_localindexstate_library", "library", unique=True),
    )


class LocalDirectory(Base):
    """
    单层目录的可重建清单及该目录对作品的贡献，便于按目录增量替换。
    """

    id = get_id_column()
    # 所属分库。
    library: Mapped[str] = mapped_column(String(48), nullable=False)
    # 相对目录身份摘要。
    directory_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # 上级目录摘要，根目录为空字符串。
    parent_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # 相对分库根的路径。
    relative_path: Mapped[str] = mapped_column(String, nullable=False)
    # 目录与卡片内容摘要。
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    # 目录属性、子项和附属文件清单。
    listing: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # 合并前的卡片、别名及重名冲突依据。
    cards: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    __table_args__ = (
        Index("ux_localdirectory_directory_id", "library", "directory_id", unique=True),
        Index("ix_localdirectory_parent_id", "library", "parent_id"),
    )


class LocalMediaEntry(Base):
    """
    分库内独立的作品、季集或音乐条目。跨库合并时仅聚合成员可见的来源。
    """

    id = get_id_column()
    # 所属分库。
    library: Mapped[str] = mapped_column(String(48), nullable=False)
    # 稳定的逻辑条目标识。
    item_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # 顶层作品标识。
    work_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # 直接父项，顶层为空字符串。
    parent_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # 电影、剧集、季、集、专辑或曲目。
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    # 媒体来源。
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    # 媒体来源中的原生编号。
    provider_id: Mapped[str] = mapped_column(String, nullable=False)
    # 规范化排序标题。
    title: Mapped[str] = mapped_column(String, nullable=False)
    # 规范化原始标题。
    original: Mapped[str] = mapped_column(String, nullable=False)
    # 标题首字母。
    initial: Mapped[str] = mapped_column(String(1), nullable=False)
    # 年份。
    year: Mapped[str] = mapped_column(String(16), nullable=False)
    # 首播日期或年份。
    premiere: Mapped[str] = mapped_column(String, nullable=False)
    # 评分。
    rating: Mapped[float] = mapped_column(Float, nullable=False)
    # 文件更新时间，纳秒。
    modified: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 独立于成员状态的展示卡片和相对图片路径。
    detail: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    __table_args__ = (
        Index("ux_localmediaentry_item_id", "library", "item_id", unique=True),
        Index("ix_localmediaentry_parent_id_modified_title", "library", "parent_id", "modified", "title", "item_id"),
        Index("ix_localmediaentry_parent_id_title_item_id", "library", "parent_id", "title", "item_id"),
        Index("ix_localmediaentry_work_id", "library", "work_id"),
        Index("ix_localmediaentry_provider_provider_id_kind", "library", "provider", "provider_id", "kind"),
        Index("ix_localmediaentry_library_parent_provider_id", "library", "parent_id", "provider_id"),
    )


class LocalMediaVersion(Base):
    """
    单个已收录的文件版本，按分库隔离物理来源和同名描述文件的分级证据。
    """

    id = get_id_column()
    # 所属分库。
    library: Mapped[str] = mapped_column(String(48), nullable=False)
    # 版本号。
    version_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # 可播放的叶子标识。
    item_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # 所属顶层作品。
    work_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # 文件所在目录身份摘要。
    directory_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # 相对文件路径。
    relative_path: Mapped[str] = mapped_column(String, nullable=False)
    # 文件更新时间，纳秒。
    modified: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 同名描述文件的唯一分级，缺失或冲突为空。
    classification: Mapped[str] = mapped_column(String, nullable=False)
    # 分级依据的文件修订信息，缺失时为空数组。
    nfo_stamp: Mapped[Any] = mapped_column(JSON, nullable=False)

    __table_args__ = (
        Index("ux_localmediaversion_version_id", "library", "version_id", unique=True),
        Index("ix_localmediaversion_item_id", "library", "item_id"),
        Index("ix_localmediaversion_directory_id", "library", "directory_id"),
        Index("ix_localmediaversion_work_id_classification", "library", "work_id", "classification"),
    )
