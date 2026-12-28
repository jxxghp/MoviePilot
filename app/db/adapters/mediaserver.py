"""
媒体服务器本地缓存的显式短会话与事务适配器。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Optional, TypeVar, Union

from sqlalchemy import BigInteger, func, or_, select
from sqlalchemy.orm import Session

from app.application.mediaserver import LocalPageQuery, MediaServerSyncItem
from app.db.models.mediaserver import LocalLibraryRevision, MediaServerItem
from app.db.oper.mediaserver import MediaServerOper
from app.db.uow import SqlAlchemyUnitOfWork
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER
from app.schemas.types import MediaSource

T = TypeVar("T")


class TransactionalMediaServerRepository:
    """
    让每次媒体库缓存查询或变更各自拥有一个短生命周期 Session。
    """

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        """
        保存由启动组合根提供的同步会话工厂。
        """
        self._session_factory = session_factory

    def _read(self, operation: Callable[[MediaServerOper], T]) -> T:
        """
        在独立只读会话中执行媒体库缓存查询。
        """
        with self._session_factory() as session:
            return operation(MediaServerOper(db=session))

    def _write(self, operation: Callable[[MediaServerOper], T]) -> T:
        """
        在独立 UoW 中执行并提交一项媒体库缓存变更。
        """
        with self._session_factory() as session:
            unit_of_work = SqlAlchemyUnitOfWork(session)
            try:
                result = operation(MediaServerOper(db=session))
                unit_of_work.commit()
                return result
            except Exception:
                unit_of_work.rollback()
                raise

    def get_item_id(
        self,
        *,
        server: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[Union[str, int]] = None,
        mtype: Optional[str] = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        season: Optional[int] = None,
    ) -> Optional[str]:
        """
        在短会话中返回匹配条目的服务器 item_id。
        """
        item_id: Optional[str] = self._read(
            lambda repository: repository.get_item_id(
                server=server,
                title=title,
                year=year,
                mtype=mtype,
                media_source=media_source,
                media_id=media_id,
                season=season,
            )
        )
        return item_id

    @staticmethod
    def _payload(item: MediaServerSyncItem) -> dict[str, Any]:
        """
        解冻统一媒体条目，保持外部服务器和本地目录使用相同的身份及季集列。
        """
        return {
            "server": item.server,
            "library": item.library,
            "item_id": item.item_id,
            "item_type": item.item_type,
            "title": item.title,
            "title_initial": item.title_initial,
            "original_title": item.original_title,
            "year": item.year,
            "media_source": item.media_source,
            "media_id": item.media_id,
            "path": item.path,
            "seasoninfo": {
                season: list(episodes)
                for season, episodes in item.seasoninfo
            },
            "note": (
                json.loads(item.note_json)
                if item.note_json is not None
                else None
            ),
            "lst_mod_date": item.lst_mod_date,
        }

    def upsert(self, item: MediaServerSyncItem) -> bool:
        """
        在单个短事务中新增或更新一个媒体库同步条目。
        """
        payload = self._payload(item)
        created: bool = self._write(
            lambda repository: repository.upsert(**payload)
        )
        return created

    def local_page(self, query: LocalPageQuery) -> Optional[tuple[list[str], int]]:
        """
        先核对所有目标目录版本，再在数据库完成过滤、稳定排序、计数与截取。只返回标识。

        :param query: 已授权分库的指纹、筛选与分页条件
        :return: 本页条目标识和匹配总数，目录版本不一致时返回空值让调用方重新核对
        """
        if not query.revisions:
            return None
        item = MediaServerItem
        note = item.note
        conditions = [item.server == LOCAL_MEDIA_SERVER, item.library.in_(list(query.revisions)),
                      note["local_index"].as_integer() == 1]
        if query.item_types:
            conditions.append(item.item_type.in_(query.item_types))
        if query.year:
            conditions.append(item.year == query.year)
        title = note["title"].as_string()
        if query.keyword:
            conditions.append(or_(title.contains(query.keyword, autoescape=True),
                                  note["original"].as_string().contains(query.keyword, autoescape=True)))
        sort = {"name": title, "premiere_date": note["premiere"].as_string(), "rating": note["rating"].as_float()}
        # 文件修改时间以纳秒保存。先提取 JSON 标量再转 64 位，避免 PostgreSQL 先按 INTEGER 溢出。
        primary = sort.get(query.sort, note["modified"].as_string().cast(BigInteger))
        ordering = [primary, title, item.item_id] if query.sort != "name" else [title, item.item_id]
        with self._session_factory() as session:
            versions = session.execute(select(LocalLibraryRevision.library, LocalLibraryRevision.fingerprint).where(
                LocalLibraryRevision.library.in_(list(query.revisions))))
            if dict(versions.tuples().all()) != query.revisions:
                return None
            total = session.scalar(select(func.count()).select_from(item).where(*conditions)) or 0
            order = [column.desc() if query.descending else column.asc() for column in ordering]
            keys = session.scalars(select(item.item_id).where(*conditions).order_by(*order)
                                   .offset(query.offset).limit(query.limit))
            return [key for key in keys if key], total

    def replace_local(self, items: list[MediaServerSyncItem], libraries: Optional[set[str]],
                      revisions: dict[str, str]) -> tuple[int, int]:
        """
        所有目录确认成功后才开启写事务。只替换本地投影，保留未扫描的分库和所有外部服务。
        """
        payloads = [self._payload(item) for item in items]
        return self._write(lambda repository: repository.replace_local(payloads, libraries, revisions))

    def delete_item(self, *, server: str, item_id: str) -> int:
        """
        在短事务中删除指定服务器和条目标识的本地媒体库缓存记录。

        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 删除的缓存记录数
        """
        deleted: int = self._write(
            lambda repository: repository.delete_item(
                server=server,
                item_id=item_id,
            ),
        )
        return deleted

    def delete_stale(self, *, server: str, sync_time: str) -> int:
        """
        在短事务中删除指定服务器本轮未更新的条目。
        """
        deleted: int = self._write(
            lambda repository: repository.delete_stale(
                server=server,
                sync_time=sync_time,
            ),
        )
        return deleted

    def get_browse_initials(self, server: str, item_ids: list[str]) -> dict[str, tuple[str, str]]:
        """
        复用服务器和条目标识联合索引，批量读取已同步的标题和拼音首字母。

        :param server: 媒体服务器配置名称
        :param item_ids: 当前用户查询已返回的上游条目标识
        :return: 对应标题及首字母，旧记录或未同步条目不返回
        """
        with self._session_factory() as session:
            rows = session.execute(
                select(MediaServerItem.item_id, MediaServerItem.title, MediaServerItem.title_initial).where(
                    MediaServerItem.server == server,
                    MediaServerItem.item_id.in_(item_ids),
                    MediaServerItem.title_initial.is_not(None),
                )
            )
            return {item_id: (title.strip(), initial) for item_id, title, initial in rows if item_id and title and initial}

    def delete_excluded_servers(self, servers: list[str]) -> int:
        """
        在短事务中删除已停用或已移除服务器的条目。
        """
        deleted: int = self._write(
            lambda repository: repository.delete_excluded_servers([*servers, LOCAL_MEDIA_SERVER])
        )
        return deleted
