"""
媒体服务器用户收藏表级数据操作，会话与事务由调用方管理。
"""

from typing import Optional

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.application.mediaserverfavorite import MediaServerFavoriteRecord
from app.db.models.mediaserverfavorite import MediaServerFavorite


class MediaServerFavoriteOper:
    """
    对 `mediaserverfavorite` 表执行按不可变用户身份隔离的查询、写入和删除。
    """

    def __init__(self, session: Session) -> None:
        """
        保存调用方提供的同步会话，不接管事务边界。

        :param session: 调用方持有的 SQLAlchemy 同步会话
        """
        self._session = session

    def get(self, owner: str, server: str, item_id: str) -> Optional[MediaServerFavorite]:
        """
        查询指定用户在指定媒体服务器上是否收藏了某条目。

        :param owner: 用户不可变身份标识
        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 匹配的收藏 ORM 行；未收藏时返回 None
        """
        statement = select(MediaServerFavorite).where(
            MediaServerFavorite.owner == owner,
            MediaServerFavorite.server == server,
            MediaServerFavorite.item_id == item_id,
        )
        row: Optional[MediaServerFavorite] = self._session.execute(statement).scalars().first()
        return row

    def list_by_owner(
        self,
        owner: str,
        *,
        server: Optional[str] = None,
        offset: int = 0,
        limit: int = 20,
    ) -> list[MediaServerFavorite]:
        """
        按收藏时间倒序分页读取指定用户的收藏记录。

        :param owner: 用户不可变身份标识
        :param server: 可选媒体服务器配置名称筛选
        :param offset: 零基偏移量
        :param limit: 返回条数上限
        :return: 收藏 ORM 行列表
        """
        statement = select(MediaServerFavorite).where(MediaServerFavorite.owner == owner)
        if server:
            statement = statement.where(MediaServerFavorite.server == server)
        statement = (
            statement.order_by(MediaServerFavorite.created_at.desc(), MediaServerFavorite.id.desc())
            .offset(max(0, offset))
            .limit(max(1, limit))
        )
        return list(self._session.execute(statement).scalars().all())

    def upsert(self, record: MediaServerFavoriteRecord) -> MediaServerFavorite:
        """
        在调用方事务中新增或更新一条收藏记录并刷新元数据快照。

        :param record: 待持久化的收藏记录快照
        :return: 已暂存的 ORM 行
        """
        existing = self.get(record.owner, record.server, record.item_id)
        if existing is not None:
            existing.user_id = record.user_id
            existing.server_type = record.server_type
            existing.item_type = record.item_type
            existing.media_type = record.media_type
            existing.title = record.title
            existing.year = record.year
            existing.link = record.link
            existing.use_cookies = record.use_cookies
            existing.created_at = record.created_at
            self._session.flush()
            return existing
        row = MediaServerFavorite(
            user_id=record.user_id,
            owner=record.owner,
            server=record.server,
            server_type=record.server_type,
            item_id=record.item_id,
            item_type=record.item_type,
            media_type=record.media_type,
            title=record.title,
            year=record.year,
            link=record.link,
            use_cookies=record.use_cookies,
            created_at=record.created_at,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def list_item_keys_by_owner(
        self,
        owner: str,
        *,
        server: Optional[str] = None,
    ) -> set[tuple[str, str]]:
        """
        一次性读取指定用户已收藏的 `(server, item_id)` 键集合，用于列表卡片状态回填。

        :param owner: 用户不可变身份标识
        :param server: 可选媒体服务器配置名称过滤
        :return: 已收藏条目的 `(server, item_id)` 集合
        """
        statement = select(MediaServerFavorite.server, MediaServerFavorite.item_id).where(
            MediaServerFavorite.owner == owner,
        )
        if server:
            statement = statement.where(MediaServerFavorite.server == server)
        return {(row[0], row[1]) for row in self._session.execute(statement).all()}

    def delete_by_item(self, server: str, item_id: str) -> int:
        """
        在调用方事务中清理所有用户指向已删除媒体条目的收藏记录。

        :param server: 媒体服务器配置名称
        :param item_id: 已删除的媒体服务器条目标识
        :return: 删除的收藏记录条数
        """
        result = self._session.execute(
            delete(MediaServerFavorite).where(
                MediaServerFavorite.server == server,
                MediaServerFavorite.item_id == item_id,
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)

    def delete(self, owner: str, server: str, item_id: str) -> bool:
        """
        在调用方事务中删除指定用户的某条收藏记录。

        :param owner: 用户不可变身份标识
        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 实际删除了记录时返回 True
        """
        result = self._session.execute(
            delete(MediaServerFavorite).where(
                MediaServerFavorite.owner == owner,
                MediaServerFavorite.server == server,
                MediaServerFavorite.item_id == item_id,
            )
        )
        return bool(getattr(result, "rowcount", 0))
