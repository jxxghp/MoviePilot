"""
媒体服务器本地缓存的显式短会话与事务适配器。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any, Optional, TypeVar, Union

from sqlalchemy import BigInteger, case, func, or_, select, true
from sqlalchemy.orm import Session

from app.application.mediaserver import (
    LocalCandidateQuery,
    LocalIndexBatch,
    LocalPageEpisodes,
    LocalPageQuery,
    MediaServerBrowseName,
    MediaServerSyncItem,
)
from app.db.models.mediaserver import (
    LocalDirectory,
    LocalIndexState,
    LocalLibraryRevision,
    LocalMediaEntry,
    MediaServerItem,
)
from app.db.oper.mediaserver import MediaServerOper
from app.db.uow import SqlAlchemyUnitOfWork
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER
from app.schemas.types import MediaSource, MediaType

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
        核对授权目录版本后过滤、排序并截取一页，可一并传出同代作品与季集。

        :param query: 已授权分库的指纹、筛选与分页条件
        :return: 本页条目标识和匹配总数，目录版本不一致时返回空值让调用方重新核对
        """
        if not query.revisions or (query.member_library and query.member_library not in query.revisions):
            return None
        with self._session_factory() as session:
            revision = LocalLibraryRevision
            state = LocalIndexState
            receipts = session.execute(select(revision.library, revision.fingerprint, state.fingerprint,
                                              state.generation, state.manifest).outerjoin(
                state, revision.library == state.library,
            ).where(revision.library.in_(list(query.revisions)))).all()
            if {row[0]: row[1] for row in receipts} != query.revisions:
                return None
            if all(row[1] == row[2] for row in receipts):
                generations = [row[3] for row in receipts]
                if query.merged:
                    return self._merged_entry_page(session, query, generations)
                known_count = sum(row[4]["works"] for row in receipts) if all(
                    "works" in row[4] for row in receipts) else None
                return self._entry_page(session, query, generations, known_count)
            return None if query.merged or query.receive_names else self._legacy_page(session, query)

    @staticmethod
    def _merged_entry_page(session: Session, query: LocalPageQuery,
                           generations: list[str]) -> Optional[tuple[list[str], int]]:
        """
        在当前成员可见范围内按编号归并。标题等字段由第一个来源提供，入库时间取授权版本最大值。
        """
        item = LocalMediaEntry
        rank = case({key: order for order, key in enumerate(query.revisions)}, value=item.library)
        merged = select(item.item_id, item.title, item.initial, item.original, item.kind, item.year,
                        item.premiere, item.rating,
                        func.max(item.modified).over(partition_by=item.item_id).label("modified"),
                        func.row_number().over(partition_by=item.item_id, order_by=rank).label("priority")).where(
            item.library.in_(list(query.revisions)), item.parent_id == "",
        ).subquery()
        columns = merged.c
        matching = select(columns.item_id, columns.title, columns.initial, columns.kind,
                          columns.modified, columns.premiere, columns.rating).where(
            columns.priority == 1, *TransactionalMediaServerRepository._merged_entry_filters(columns, query),
        ).cte("matching_local_works")
        fields = matching.c
        primary = {"premiere_date": fields.premiere, "rating": fields.rating}.get(query.sort, fields.modified)
        order = [fields.title, fields.item_id] if query.sort == "name" else [primary, fields.title, fields.item_id]
        ordering = [column.desc() if query.descending else column.asc() for column in order]
        page = select(fields.item_id, func.row_number().over(order_by=ordering).label("position")).order_by(
            *ordering,
        ).offset(query.offset).limit(query.limit).subquery()
        current = select(func.count()).select_from(LocalIndexState).where(
            LocalIndexState.library.in_(list(query.revisions)), LocalIndexState.generation.in_(generations),
        ).scalar_subquery()
        if query.receive_names:
            return TransactionalMediaServerRepository._entry_initials(session, query, fields, current, ordering)
        receipt = select(func.count().label("total")).select_from(matching).having(current == len(generations)).subquery()
        rows = session.execute(select(page.c.item_id, receipt.c.total).select_from(receipt.outerjoin(page, true()))
                               .order_by(page.c.position)).all()
        return ([key for key, _ in rows if key], rows[0][1]) if rows else None

    @staticmethod
    def _merged_entry_filters(columns: Any, query: LocalPageQuery) -> list[Any]:
        """
        作品属于所选分库即可入选。片名、类型和年份使用归并后的主来源字段。
        """
        item = LocalMediaEntry
        clauses = []
        if query.member_library:
            clauses.append(columns.item_id.in_(select(item.item_id).where(
                item.library == query.member_library, item.parent_id == "",
            )))
        if query.item_types:
            kinds = {MediaType.MOVIE.value: "Movie", MediaType.TV.value: "Series"}
            clauses.append(columns.kind.in_([kinds.get(kind, kind) for kind in query.item_types]))
        if query.year:
            clauses.append(columns.year == query.year)
        if query.keyword:
            clauses.append(or_(columns.title.contains(query.keyword, autoescape=True),
                               columns.original.contains(query.keyword, autoescape=True)))
        return clauses

    @staticmethod
    def _entry_page(session: Session, query: LocalPageQuery, generations: list[str],
                    known_count: Optional[int]) -> Optional[tuple[list[str], int]]:
        """
        用组合索引直接定位顶层作品。页查询再次检查代号，阻止读已提交隔离下跨代拼接。
        """
        item = LocalMediaEntry
        conditions = [item.library.in_(list(query.revisions)), item.parent_id == ""]
        if query.item_types:
            mapping = {MediaType.MOVIE.value: "Movie", MediaType.TV.value: "Series", MediaType.MUSIC.value: "MusicAlbum"}
            conditions.append(item.kind.in_([mapping.get(kind, kind) for kind in query.item_types]))
        if query.year:
            conditions.append(item.year == query.year)
        if query.keyword:
            conditions.append(or_(item.title.contains(query.keyword, autoescape=True),
                                  item.original.contains(query.keyword, autoescape=True)))
        current = select(func.count()).select_from(LocalIndexState).where(
            LocalIndexState.library.in_(list(query.revisions)), LocalIndexState.generation.in_(generations),
        ).scalar_subquery()
        if query.receive_names:
            fields = select(item.item_id, item.title, item.initial, item.kind).where(*conditions).subquery().c
            order = [column.desc() if query.descending else column.asc() for column in (fields.title, fields.item_id)]
            return TransactionalMediaServerRepository._entry_initials(session, query, fields, current, order)
        total = known_count
        if total is None or query.item_types or query.year or query.keyword:
            total = session.scalar(select(func.count()).select_from(item).where(*conditions)) or 0
        primary = {"premiere_date": item.premiere, "rating": item.rating}.get(query.sort, item.modified)
        ordering = [item.title, item.item_id] if query.sort == "name" else [primary, item.title, item.item_id]
        details = TransactionalMediaServerRepository._entry_details(session, query, conditions, current, ordering)
        rows = [row for row in details if not row.parent_id]
        if len(rows) != min(query.limit, max(0, total - query.offset)):
            return None
        if not rows and session.scalar(select(current)) != len(generations):
            return None
        supported = ("Movie", "Series") if query.include_series else ("Movie",)
        if query.receive and rows and all(row.kind in supported for row in rows):
            if query.receive_episodes and query.include_series:
                episodes: LocalPageEpisodes = {}
                cards = []
                for key, library, detail, work, kind, parent in details:
                    if kind == "Episode":
                        episodes.setdefault((library, work, parent), []).append(key)
                    else:
                        cards.append((library, detail))
                query.receive_episodes(episodes)
                query.receive(cards)
            else:
                query.receive([(row.library, row.detail) for row in details])
        return [row.item_id for row in rows], total

    @staticmethod
    def _entry_details(session: Session, query: LocalPageQuery, conditions: list[Any],
                       current: Any, ordering: list[Any]) -> list[Any]:
        """
        先用窄列排序并截取顶层作品，再按授权分库和作品编号补齐该页季集。
        代号、顶层卡片与子项使用同一条语句，避免跨提交读取或把子项计入分页。
        """
        item = LocalMediaEntry

        def order(columns: list[Any]) -> list[Any]:
            """
            保持数据库定位页与最终响应相同的排序方向。
            """
            return [column.desc() if query.descending else column.asc() for column in columns]

        page = select(item.id, item.library, item.kind, *ordering).where(
            *conditions, current == len(query.revisions),
        ).order_by(*order(ordering)).offset(query.offset).limit(query.limit).subquery()
        match = item.id == page.c.id
        if query.receive and query.include_series:
            # 专辑等其他父项仍走分块恢复，不为它们额外取出所有下级。
            match = ((item.library == page.c.library) & (item.work_id == page.c.item_id)
                     & or_(page.c.kind == "Series", item.id == page.c.id))
        # 列表统计和季卡片必须来自同一条语句。省去单集大字段，避免数据库排序和驱动传输整季的路径与简介。
        fields: list[Any] = [item.detail]
        if query.receive_episodes and query.include_series:
            fields = [case((item.kind == "Episode", None), else_=item.detail).label("detail"), item.work_id]
        statement = select(item.item_id, item.library, *fields, item.kind, item.parent_id).join(
            page, match,
        ).order_by(*order([page.c[column.key] for column in ordering]), item.id)
        return list(session.execute(statement.execution_options(yield_per=128)))

    @staticmethod
    def _entry_initials(session: Session, query: LocalPageQuery, fields: Any, current: Any,
                        ordering: list[Any]) -> Optional[tuple[list[str], int]]:
        """
        按普通页顺序编号后再取每组首个位置，单次数据库读取最多返回 27 个首字母。
        """
        indexed = select(fields.item_id, fields.title, fields.initial, fields.kind,
                         (func.row_number().over(order_by=ordering) - 1).label("offset")).subquery().c
        first = select(indexed, func.row_number().over(
            partition_by=indexed.initial, order_by=indexed.offset,
        ).label("priority")).where(indexed.initial != "", indexed.title != "")
        if not query.include_music:
            first = first.where(indexed.kind.not_in(("MusicAlbum", "Audio")))
        matches = first.subquery()
        names = matches.c
        receipt = select(current.label("count")).where(current == len(query.revisions)).subquery()
        rows = session.execute(select(names.item_id, names.title, names.kind, names.initial, names.offset).select_from(
            receipt.outerjoin(matches, names.priority == 1),
        ).order_by(names.offset)).all()
        if not rows or query.receive_names is None:
            return None
        query.receive_names([MediaServerBrowseName(row.offset, row.item_id, row.title, row.kind, row.initial)
                             for row in rows if row.item_id])
        return [], 0

    @staticmethod
    def _legacy_page(session: Session, query: LocalPageQuery) -> tuple[list[str], int]:
        """
        旧库仍未完成首次校准时保留原有 JSON 查询及纳秒顺序。
        """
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
        total = session.scalar(select(func.count()).select_from(item).where(*conditions)) or 0
        order = [column.desc() if query.descending else column.asc() for column in ordering]
        keys = session.scalars(select(item.item_id).where(*conditions).order_by(*order)
                               .offset(query.offset).limit(query.limit))
        return [key for key in keys if key], total

    def local_candidates(self, query: LocalCandidateQuery) -> Optional[dict[str, list[bytes]]]:
        """
        只读取命中标题或编号的作品及相关季集。回执和内容在同一 SQL 快照中读取。
        """
        if not query.revisions or not (query.ids or query.titles):
            return {}
        entry = LocalMediaEntry
        state = LocalIndexState
        conditions = (entry.library.in_(list(query.revisions)), entry.parent_id == "")
        matches = []
        if query.ids:
            matches.append(select(entry.id).where(*conditions, entry.provider_id.in_(query.ids)))
        if query.titles:
            matches.append(select(entry.id).where(*conditions, entry.title.in_({title.casefold() for title in query.titles})))
        keys = (matches[0].union(matches[1]) if len(matches) == 2 else matches[0]).cte()
        works = select(entry.library, entry.item_id, entry.detail, entry.id).join(keys, entry.id == keys.c.id).cte()
        children = select(entry.library, entry.detail, entry.id).join(
            works, (entry.library == works.c.library) & (entry.work_id == works.c.item_id),
        ).where(entry.kind == ("Episode" if query.include_episodes else "Season"))
        cards = select(works.c.library, works.c.detail, works.c.id).union_all(children).subquery()
        statement = select(state.library, state.fingerprint, cards.c.detail).outerjoin(
            cards, state.library == cards.c.library,
        ).where(state.library.in_(list(query.revisions))).order_by(cards.c.id)
        with self._session_factory() as session:
            revisions: dict[str, str] = {}
            result: dict[str, list[bytes]] = {}
            for library, fingerprint, detail in session.execute(statement):
                revisions[library] = fingerprint
                if detail is not None:
                    result.setdefault(library, []).append(detail)
        return result if revisions == query.revisions else None

    def local_snapshot(self, library: str, scope_key: str) -> Optional[LocalIndexBatch]:
        """
        单条查询取得同代目录贡献和回执，只在可重建缓存失效时读取。

        :param library: 已授权的分库编号
        :param scope_key: 根目录、实例、合并配置和音乐开关摘要
        :return: 已提交的原始目录，不重复载入可以从目录推导的作品和版本
        """
        state = LocalIndexState
        directory = LocalDirectory
        with self._session_factory() as session:
            statement = select(state.fingerprint, state.manifest, directory.directory_id, directory.relative_path,
                               directory.digest, directory.listing, directory.cards).join_from(
                state, directory, state.library == directory.library,
            ).where(state.library == library, state.scope_key == scope_key)
            batch = None
            for row in session.execute(statement.execution_options(yield_per=128)):
                if batch is None:
                    batch = LocalIndexBatch(library, scope_key, row.fingerprint, row.manifest, {}, [], [])
                batch.directories[row.directory_id] = dict(relative_path=row.relative_path, digest=row.digest,
                                                           listing=row.listing, cards=row.cards)
            if batch and len(batch.directories) == batch.manifest.get("directories"):
                return batch
            return None

    def local_generations(self) -> dict[str, str]:
        """
        在目录扫描前关闭读会话，避免远端访问期间占有数据库连接。
        """
        with self._session_factory() as session:
            return dict(session.execute(select(LocalIndexState.library, LocalIndexState.generation)).tuples().all())

    def local_revisions(self, expected: dict[str, str]) -> dict[str, str]:
        """
        校准结束后用一次轻量查询复核提交代和兼容投影回执，无需读取作品。
        """
        if not expected:
            return {}
        state, legacy = LocalIndexState, LocalLibraryRevision
        with self._session_factory() as session:
            rows = session.execute(select(state.library, state.generation, legacy.fingerprint).outerjoin(
                legacy, (legacy.library == state.library) & (legacy.fingerprint == state.fingerprint),
            )).all()
        if {library: generation for library, generation, _ in rows} != expected:
            return {}
        return {library: fingerprint for library, _, fingerprint in rows if fingerprint is not None}

    def replace_local(self, items: Iterable[MediaServerSyncItem], libraries: Optional[set[str]],
                      revisions: dict[str, str], *, batches: Optional[list[LocalIndexBatch]] = None,
                      expected: Optional[dict[str, str]] = None, incremental: bool = False,
                      before_commit: Callable[[], None] | None = None) -> tuple[int, int]:
        """
        所有目录确认成功后才开启写事务。只替换本地投影，保留未扫描的分库和所有外部服务。
        """
        payloads = (self._payload(item) for item in items)

        def publish(repository: MediaServerOper) -> tuple[int, int]:
            """
            所有关系及投影均已写入后再复核停止信号，抛错由调用方工作单元整体回滚。
            """
            result = repository.replace_local(
                payloads, libraries, revisions, batches=batches, expected=expected, incremental=incremental,
            )
            if before_commit:
                before_commit()
            return result

        return self._write(publish)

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
