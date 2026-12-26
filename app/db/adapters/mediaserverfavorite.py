"""
将媒体服务器用户收藏事务端口适配为独占短生命周期 SQLAlchemy 会话。
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Optional

from sqlalchemy.orm import Session

from app.application.mediaserverfavorite import (
    MediaServerFavoriteRecord,
    MediaServerFavoriteUnitOfWork,
)
from app.application.security.user import UserSnapshot
from app.db.adapters.user import SqlAlchemyUserRepository
from app.db.models.mediaserverfavorite import MediaServerFavorite
from app.db.oper.mediaserverfavorite import MediaServerFavoriteOper


def _to_record(row: MediaServerFavorite) -> MediaServerFavoriteRecord:
    """
    将 ORM 行复制为脱离会话的不可变收藏快照。

    :param row: 收藏表 ORM 行
    :return: 应用层收藏快照
    """
    return MediaServerFavoriteRecord(
        user_id=row.user_id,
        owner=row.owner,
        server=row.server,
        item_id=row.item_id,
        title=row.title,
        created_at=row.created_at,
        server_type=row.server_type,
        item_type=row.item_type,
        media_type=row.media_type,
        year=row.year,
        link=row.link,
        use_cookies=row.use_cookies,
    )


class SqlAlchemyMediaServerFavoriteUnitOfWork:
    """
    保存单次收藏操作的同步会话，显式提交后变更才对外可见。
    """

    def __init__(self, session: Session) -> None:
        """
        保存当前作用域独占的同步会话。

        :param session: 组合根提供的 SQLAlchemy 会话
        """
        self._session = session
        self._oper = MediaServerFavoriteOper(session)

    def get_user(self, user_id: int) -> Optional[UserSnapshot]:
        """
        按主键读取用户快照。

        :param user_id: 用户主键
        :return: 用户快照；不存在时返回 None
        """
        return SqlAlchemyUserRepository(self._session).get_by_id(user_id)

    def is_favorite(self, owner: str, server: str, item_id: str) -> bool:
        """
        检查指定用户是否已收藏目标条目。

        :param owner: 用户不可变身份标识
        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 已收藏返回 True
        """
        return self._oper.get(owner, server, item_id) is not None

    def list_favorites(
        self,
        owner: str,
        *,
        server: Optional[str] = None,
        offset: int = 0,
        limit: int = 20,
    ) -> list[MediaServerFavoriteRecord]:
        """
        分页读取指定用户的收藏记录并转换为快照列表。

        :param owner: 用户不可变身份标识
        :param server: 可选媒体服务器配置名称过滤
        :param offset: 零基偏移量
        :param limit: 返回数量上限
        :return: 收藏快照列表
        """
        rows = self._oper.list_by_owner(owner, server=server, offset=offset, limit=limit)
        return [_to_record(row) for row in rows]

    def save_favorite(self, record: MediaServerFavoriteRecord) -> None:
        """
        在当前事务内暂存新增或更新操作。

        :param record: 待保存的收藏快照
        """
        self._oper.upsert(record)

    def list_favorite_keys(
        self,
        owner: str,
        *,
        server: Optional[str] = None,
    ) -> set[tuple[str, str]]:
        """
        批量读取指定用户已收藏的 `(server, item_id)` 集合。

        :param owner: 用户不可变身份标识
        :param server: 可选媒体服务器配置名称过滤
        :return: `(server, item_id)` 集合
        """
        return self._oper.list_item_keys_by_owner(owner, server=server)

    def delete_item_favorites(self, server: str, item_id: str) -> int:
        """
        在当前事务内移除指定媒体条目在所有用户下的收藏记录。

        :param server: 媒体服务器配置名称
        :param item_id: 已删除的媒体服务器条目标识
        :return: 实际删除的记录数
        """
        return self._oper.delete_by_item(server, item_id)

    def delete_favorite(self, owner: str, server: str, item_id: str) -> bool:
        """
        在当前事务内暂存删除操作。

        :param owner: 用户不可变身份标识
        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 实际删除时返回 True
        """
        return self._oper.delete(owner, server, item_id)

    def commit(self) -> None:
        """
        提交当前事务变更。
        """
        self._session.commit()


@contextmanager
def mediaserver_favorite_scope(
    session_factory: Callable[[], Session],
) -> Iterator[MediaServerFavoriteUnitOfWork]:
    """
    进入时创建私有同步会话，退出时自动回滚未提交变更。

    :param session_factory: 启动组合根提供的 Session 工厂
    :yields: 生命周期仅限当前调用的收藏事务端口
    """
    with session_factory() as session:
        try:
            yield SqlAlchemyMediaServerFavoriteUnitOfWork(session)
        finally:
            session.rollback()
