"""
独立观看表的短会话持久化。
"""

from collections.abc import Callable

from sqlalchemy import delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.application.localwatch import watch_order
from app.db.models.localwatch import LocalWatchRecord
from app.schemas.common import JsonData

_BATCH_SIZE = 400


class TransactionalWatchRepository:
    """
    通过用户名外键继承账号改名和删除语义，续播按索引读取。
    """

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """
        使用宿主数据库的短会话工厂。
        """
        self._session_factory = session_factory

    def read(self, username: str, keys: set[str]) -> dict[str, JsonData]:
        """
        按参数预算读取本账号指定的观看记录。
        """
        if not username or not keys:
            return {}
        model = LocalWatchRecord
        selected = list(keys)
        values: dict[str, JsonData] = {}
        with self._session_factory() as session:
            for offset in range(0, len(selected), _BATCH_SIZE):
                rows = session.execute(select(model.item_id, model.value).where(
                    model.username == username, model.item_id.in_(selected[offset:offset + _BATCH_SIZE]),
                ))
                values.update((key, value) for key, value in rows)
        return values

    def write(self, username: str, values: dict[str, JsonData]) -> None:
        """
        在同一事务更新或删除条目，更新续播键与原始记录不可分割。
        """
        if not username or not values:
            return
        model = LocalWatchRecord
        with self._session_factory() as session, session.begin():
            insert = postgresql_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
            statement = insert(model.__table__)
            upsert = statement.on_conflict_do_update(index_elements=[model.username, model.item_id], set_={
                "updated": statement.excluded.updated, "resumable": statement.excluded.resumable,
                "value": statement.excluded.value,
            })
            rows = []
            remove = []
            for key, value in values.items():
                if value:
                    updated, resumable = watch_order(value)
                    rows.append(dict(username=username, item_id=key, updated=updated, resumable=resumable, value=value))
                else:
                    remove.append(key)
            if rows:
                session.execute(upsert, rows)
            for offset in range(0, len(remove), _BATCH_SIZE):
                session.execute(delete(model).where(model.username == username,
                               model.item_id.in_(remove[offset:offset + _BATCH_SIZE])))

    def recent(self, username: str, after: tuple[int, str] | None, limit: int) -> list[tuple[int, str]]:
        """
        只遍历本账号有断点的索引项，时间相同时以条目标识作为游标。
        """
        if not username or limit <= 0:
            return []
        model = LocalWatchRecord
        query = select(model.updated, model.item_id).where(model.username == username, model.resumable.is_(True))
        if after is not None:
            query = query.where(tuple_(model.updated, model.item_id) < after)
        with self._session_factory() as session:
            return [(updated, key) for updated, key in session.execute(
                query.order_by(model.updated.desc(), model.item_id.desc()).limit(limit),
            )]
