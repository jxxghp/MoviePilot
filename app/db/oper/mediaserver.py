"""
媒体服务器条目缓存的数据访问入口，适配调用方会话及兼容事务执行器。
"""

from collections.abc import Collection, Iterable
from itertools import batched
from typing import TYPE_CHECKING, Any, Optional, Union, cast
from uuid import uuid4

from sqlalchemy import delete, insert, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.application.mediaserver import LocalIndexBatch
from app.application.subscription.cards import LibraryCandidate
from app.db.base import DbOper
from app.db.models.mediaserver import (
    LocalDirectory,
    LocalIndexState,
    LocalLibraryRevision,
    LocalMediaEntry,
    LocalMediaVersion,
    MediaServerItem,
)
from app.schemas.mediaserver import LOCAL_MEDIA_SERVER

if TYPE_CHECKING:
    from app.schemas.types import MediaSource


class MediaServerOper(DbOper):
    """
    媒体服务器数据管理
    """

    def __init__(
        self,
        db: Optional[Union[Session, AsyncSession]] = None,
    ) -> None:
        """
        保存调用方提供的同步或异步查询会话。
        """
        super().__init__(db)

    @staticmethod
    def __prepare_payload(kwargs: dict[str, Any]) -> dict[str, Any]:
        """
        过滤数据库模型不存在或不应由远端覆盖的字段
        """
        payload = {
            k: v for k, v in kwargs.items()
            if hasattr(MediaServerItem, k) and k != "id"
        }
        if "title" in payload:
            payload.setdefault("title_initial", None)
        return payload

    @staticmethod
    def _contains_season(item: MediaServerItem, season: int) -> bool:
        """
        兼容 JSON 往返后变为字符串的 seasoninfo 键。
        """
        seasoninfo = item.seasoninfo or {}
        return season in seasoninfo or str(season) in seasoninfo

    @classmethod
    def _select_cross_source_item(
        cls,
        items: list[MediaServerItem],
        season: Optional[int] = None,
    ) -> Optional[MediaServerItem]:
        """
        从跨来源标题候选中选出唯一作品。

        跨来源无法比对 ID，标题和年份只有在候选指向同一身份时才可信；
        同名同年的不同作品无法区分，宁可判为未入库也不能借用他人的季集。
        """
        identities = {
            (item.media_source, item.media_id)
            for item in items
            if item.media_source and item.media_id
        }
        if len(identities) > 1:
            return None
        if season is not None:
            # 同一作品分布在多个媒体库时，优先选择包含目标季的条目。
            return next(
                (item for item in items if cls._contains_season(item, season)),
                None,
            )
        return items[0] if items else None

    def add(self, **kwargs: Any) -> bool:
        """
        新增媒体服务器数据
        """
        kwargs = self.__prepare_payload(kwargs)
        server = kwargs.get("server")
        item_id = kwargs.get("item_id")
        if not server or not item_id:
            return False
        item = MediaServerItem(**kwargs)
        existing = self._execute_sync_query(
            lambda session: MediaServerItem.get_by_server_itemid(
                session, server, item_id
            )
        )
        if not existing:
            self._stage_create(item)
            return True
        return False

    def upsert(self, **kwargs: Any) -> bool:
        """
        按媒体服务器和条目ID新增或更新数据
        """
        kwargs = self.__prepare_payload(kwargs)
        server = kwargs.get("server")
        item_id = kwargs.get("item_id")
        if not server or not item_id:
            return False

        item = self._execute_sync_query(
            lambda session: MediaServerItem.get_by_server_itemid(
                session, server, item_id
            )
        )
        if item:
            self._stage_update(item, kwargs)
            return False

        self._stage_create(MediaServerItem(**kwargs))
        return True

    @classmethod
    def _replace_relations(cls, session: Session, batch: LocalIndexBatch, previous: Optional[LocalIndexState]) -> set[str]:
        """
        只重写变化目录及其新旧版本所涉及的作品，其他目录贡献的同一作品需一起重算。

        :param session: 与兼容投影共享的会话
        :param batch: 本次已确认的分库
        :param previous: 上一代提交标记，首次回填为空
        :return: 变化目录在新旧两代中涉及的顶层作品标识
        """
        library = batch.library
        generation = uuid4().hex
        if previous:
            # SQLite 不支持行级 FOR UPDATE，依靠条件更新拒绝读后已过期的工作副本。
            marker = session.scalar(update(LocalIndexState).where(
                LocalIndexState.library == library, LocalIndexState.generation == previous.generation,
            ).values(generation=generation, scope_key=batch.scope_key, fingerprint=batch.fingerprint,
                     manifest=batch.manifest).returning(LocalIndexState.id))
            if marker is None:
                raise ValueError("本地媒体库提交代号已失效")
        old = cls._directory_digests(session, batch) if previous else {}
        dirty = {key for key, row in batch.directories.items() if old.get(key) != row["digest"]}
        removed = old.keys() - batch.directories.keys() if batch.base_fingerprint is None else set(batch.removed_directories)
        works = {row.work_id for row in batch.versions if row.directory_id in dirty}
        works.update(cls._remove_directory_rows(session, library, removed | (dirty & old.keys())))
        if batch.base_fingerprint is not None:
            if not works.issubset(batch.works):
                raise ValueError("本地媒体库局部批次缺少受影响的作品")
            works.update(batch.works)
        cls._write_relation_rows(session, batch, dirty, works, replace=previous is not None)
        if not previous:
            session.execute(insert(LocalIndexState), [dict(library=library, scope_key=batch.scope_key,
                                                           fingerprint=batch.fingerprint, generation=generation,
                                                           manifest=batch.manifest)])
        return works

    @staticmethod
    def _directory_digests(session: Session, batch: LocalIndexBatch) -> dict[str, str]:
        """
        局部批次仅查询将被写入或移除的目录摘要。完整批次按全部旧目录核对可能的删除。
        """
        directory = LocalDirectory
        statement = select(directory.directory_id, directory.digest).where(directory.library == batch.library)
        if batch.base_fingerprint is None:
            return dict(session.execute(statement).tuples().all())
        keys = sorted(batch.directories.keys() | batch.removed_directories)
        return {key: digest for chunk in batched(keys, 400) for key, digest in session.execute(
            statement.where(directory.directory_id.in_(chunk))).tuples()}

    @staticmethod
    def _remove_directory_rows(session: Session, library: str, directories: set[str]) -> set[str]:
        """
        先从待替换版本反查原作品，再删除目录贡献。调用方必须在同一事务内恢复受影响作品。
        """
        works: set[str] = set()
        for keys in batched(sorted(directories), 400):
            scope = (LocalMediaVersion.library == library, LocalMediaVersion.directory_id.in_(keys))
            works.update(session.scalars(select(LocalMediaVersion.work_id).where(*scope)))
            session.execute(delete(LocalMediaVersion).where(*scope))
            session.execute(delete(LocalDirectory).where(LocalDirectory.library == library,
                                                         LocalDirectory.directory_id.in_(keys)))
        return works

    @staticmethod
    def _write_relation_rows(session: Session, batch: LocalIndexBatch, dirty: set[str], works: set[str], *,
                             replace: bool) -> None:
        """
        只重写待更新的目录贡献及其完整聚合，未受影响的记录保留原主键。
        """
        if replace:
            for keys in batched(sorted(works), 400):
                session.execute(delete(LocalMediaEntry).where(LocalMediaEntry.library == batch.library,
                                                              LocalMediaEntry.work_id.in_(keys)))
        directories = batch.directory_rows if batch.directory_rows is not None else batch.directories.values()
        for model, rows in (
            (LocalDirectory, (row for row in directories if row["directory_id"] in dirty)),
            (LocalMediaVersion, (row._asdict() for row in batch.versions if row.directory_id in dirty)),
            (LocalMediaEntry, (row._asdict() for row in batch.entries if row.work_id in works)),
        ):
            for chunk in batched(rows, 500):
                # 关联行不需要 ORM 状态或回填主键，直接执行当前批次的列参数。
                session.execute(insert(model.__table__), list(chunk))

    @staticmethod
    def _require_relation_base(batch: LocalIndexBatch, previous: Optional[LocalIndexState],
                               affected: Optional[set[str]]) -> None:
        """
        局部批次只能接在同分库、同指纹的已确认索引和兼容投影之后，禁止被当作全库内容使用。
        """
        if batch.base_fingerprint is None:
            return
        if (affected is None or previous is None or previous.scope_key != batch.scope_key
                or previous.fingerprint != batch.base_fingerprint):
            raise ValueError("本地媒体库局部批次的原索引已失效")
        if (not batch.removed_directories.isdisjoint(batch.directories)
                or any(row.directory_id not in batch.directories for row in batch.versions)
                or any(row.work_id not in batch.works for row in batch.entries)):
            raise ValueError("本地媒体库局部批次内容超出变更范围")

    @classmethod
    def _publish_relations(cls, session: Session, batches: list[LocalIndexBatch], expected: dict[str, str],
                           libraries: Optional[set[str]], revisions: dict[str, str], *,
                           incremental: bool = False) -> Optional[set[str]]:
        """
        锁定提交代号后再核对，拒绝覆盖其他进程刚完成的校准，完整扫描才可移除已删除分库。
        """
        states = {row.library: row for row in session.scalars(
            select(LocalIndexState).order_by(LocalIndexState.library).with_for_update())}
        if (libraries is not None and libraries != set(revisions)) or (
                {row.library: row.fingerprint for row in batches} != revisions or len(batches) != len(revisions)):
            raise ValueError("本地媒体库发布范围不完整")
        if {key: row.generation for key, row in states.items()} != expected:
            raise ValueError("本地媒体库已被其他任务更新")
        affected = cls._incremental_projection(session, batches, states) if incremental else None
        for batch in batches:
            previous = states.pop(batch.library, None)
            cls._require_relation_base(batch, previous, affected)
            if previous and previous.fingerprint == batch.fingerprint and previous.scope_key == batch.scope_key:
                continue
            updated = cls._replace_relations(session, batch, previous)
            if affected is not None:
                affected.update(updated)
        if libraries is None and states:
            for model in (LocalDirectory, LocalMediaEntry, LocalMediaVersion, LocalIndexState):
                session.execute(delete(model).where(model.library.in_(list(states))))
        return affected

    @staticmethod
    def _incremental_projection(session: Session, batches: list[LocalIndexBatch],
                                states: dict[str, LocalIndexState]) -> Optional[set[str]]:
        """
        仅当单个非合并分库已有同代的关系索引与兼容投影时，按受影响作品更新投影。
        """
        if len(batches) != 1:
            return None
        batch = batches[0]
        state = states.get(batch.library)
        if not state or state.scope_key != batch.scope_key:
            return None
        receipt = session.scalar(select(LocalLibraryRevision.fingerprint).where(LocalLibraryRevision.library == batch.library))
        return set() if receipt == state.fingerprint else None

    @staticmethod
    def _previous_projection(session: Session, libraries: Optional[set[str]],
                             affected: Optional[set[str]]) -> dict[Optional[str], MediaServerItem]:
        """
        仅加载投影范围内由本地索引生成的旧记录，分批控制 SQL 参数数量。
        """
        item = MediaServerItem
        statement = select(item).where(item.server == LOCAL_MEDIA_SERVER)
        if libraries is not None:
            statement = statement.where(item.library.in_(libraries))
        queries = (statement.where(item.item_id.in_(keys)) for keys in batched(affected, 400)) if affected is not None else (statement,)
        return {row.item_id: row for query in queries for row in session.scalars(query)
                if isinstance(row.note, dict) and row.note.get("local_index") == 1}

    @staticmethod
    def _publish_revisions(session: Session, revisions: dict[str, str], libraries: Optional[set[str]]) -> None:
        """
        同步兼容分页使用的分库指纹，只有完整扫描能移除不再配置的分库。
        """
        versions = {row.library: row for row in session.scalars(select(LocalLibraryRevision))}
        added_versions = []
        for library_id, fingerprint in revisions.items():
            if marker := versions.pop(library_id, None):
                marker.fingerprint = fingerprint
            else:
                added_versions.append(dict(library=library_id, fingerprint=fingerprint))
        if added_versions:
            session.execute(insert(LocalLibraryRevision), added_versions)
        if libraries is None:
            for marker in versions.values():
                session.delete(marker)

    @staticmethod
    def _insert_local_projection(session: Session, additions: list[dict[str, Any]]) -> None:
        """
        按批写入兼容投影，显式空值保持不同元数据来源使用同样的列集合。
        """
        session.execute(insert(MediaServerItem).execution_options(render_nulls=True), additions)
        additions.clear()

    @classmethod
    def _merge_projection(cls, session: Session, payloads: Iterable[dict[str, Any]],
                          libraries: set[str] | None, affected: set[str] | None) -> tuple[int, int]:
        """
        分批读取待比对的旧作品，只保留已见编号。小范围增量只做一次查询，完整同步最后再清理陈旧行。
        """
        limited = affected is not None and len(affected) <= 400
        previous = cls._previous_projection(session, libraries, affected) if limited else {}
        seen: set[str] = set()
        changed = 0
        for chunk in batched((row for row in payloads if affected is None or row["item_id"] in affected), 400):
            keys = {row["item_id"] for row in chunk}
            if not limited:
                previous = cls._previous_projection(session, libraries, keys)
            seen.update(keys)
            changed += cls._merge_projection_chunk(session, chunk, libraries, previous)
        if limited:
            for row in previous.values():
                session.delete(row)
            return changed, len(previous)
        return changed, cls._remove_stale_projection(session, libraries, affected, seen)

    @classmethod
    def _merge_projection_chunk(cls, session: Session, chunk: tuple[dict[str, Any], ...],
                                libraries: set[str] | None, previous: dict[str | None, MediaServerItem]) -> int:
        """
        仅更新实际改变的行，每批刷新会话，避免持有此前批次的 ORM 对象。
        """
        additions = []
        changed = 0
        for payload in chunk:
            if payload["server"] != LOCAL_MEDIA_SERVER or (libraries is not None and payload["library"] not in libraries):
                raise ValueError("本地条目超出本次同步范围")
            old = previous.pop(payload["item_id"], None)
            if old is None:
                additions.append(payload)
                changed += 1
                continue
            normalized = dict(payload, seasoninfo={str(k): v for k, v in payload["seasoninfo"].items()},
                              year=str(payload["year"]) if payload["year"] is not None else None)
            if any(getattr(old, k) != v for k, v in normalized.items() if k != "lst_mod_date"):
                for key, value in normalized.items():
                    setattr(old, key, value)
                changed += 1
        if additions:
            cls._insert_local_projection(session, additions)
        session.flush()
        return changed

    @staticmethod
    def _remove_stale_projection(session: Session, libraries: set[str] | None,
                                 affected: set[str] | None, seen: set[str]) -> int:
        """
        流式核对未被本次投影覆盖的旧行，只按主键移除本地索引生成的记录。
        """
        item = MediaServerItem
        statement = select(item.id, item.item_id, item.note).where(item.server == LOCAL_MEDIA_SERVER)
        if libraries is not None:
            statement = statement.where(item.library.in_(libraries))
        queries = (statement.where(item.item_id.in_(keys)) for keys in batched(affected - seen, 400)) if affected is not None else (statement,)
        stale = [pk for query in queries for pk, key, note in session.execute(query.execution_options(yield_per=400))
                 if key not in seen and isinstance(note, dict) and note.get("local_index") == 1]
        for ids in batched(stale, 400):
            session.execute(delete(item).where(item.id.in_(ids)))
        return len(stale)

    def replace_local(self, payloads: Iterable[dict[str, Any]], libraries: Optional[set[str]],
                      revisions: dict[str, str], *, batches: Optional[list[LocalIndexBatch]] = None,
                      expected: Optional[dict[str, str]] = None, incremental: bool = False) -> tuple[int, int]:
        """
        比对完整快照，只写变化行。保留历史同名外部配置的数据，禁止用不完整索引覆盖整库。
        """
        def publish(session: Session) -> tuple[int, int]:
            """
            在调用方事务内完成差异写入和过期清理，禁止逐条提交。
            """
            affected = self._publish_relations(
                session, batches, expected or {}, libraries, revisions, incremental=incremental and libraries is not None,
            ) if batches is not None else None
            result = self._merge_projection(session, payloads, libraries, affected)
            self._publish_revisions(session, revisions, libraries)
            return result

        return self._execute_sync_write(publish)

    def empty(self, server: Optional[str] = None) -> None:
        """
        清空媒体服务器数据
        """
        self._execute_sync_write(
            lambda session: MediaServerItem.empty(session, server)
        )

    def delete_item(self, server: str, item_id: str) -> int:
        """
        删除指定服务器与条目标识对应的本地媒体库同步记录。

        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 删除的记录数
        """
        return self._execute_sync_write(
            lambda session: MediaServerItem.delete_by_server_itemid(
                session,
                server,
                item_id,
            )
        )

    def delete_stale(self, server: str, sync_time: str) -> int:
        """
        删除本轮同步未更新的旧数据
        """
        return self._execute_sync_write(
            lambda session: MediaServerItem.delete_stale(
                session,
                server,
                sync_time,
            )
        )

    def delete_excluded_servers(self, servers: list[str]) -> int:
        """
        删除未启用或已移除媒体服务器的数据
        """
        return self._execute_sync_write(
            lambda session: MediaServerItem.delete_excluded_servers(
                session,
                servers,
            )
        )

    def exists(self, **kwargs: Any) -> Optional[MediaServerItem]:
        """
        判断媒体服务器数据是否存在，来源身份未命中时按标题信息跨来源回退。
        """
        if kwargs.get("media_source") and kwargs.get("media_id"):
            item = self._execute_sync_query(
                lambda session: MediaServerItem.exist_by_media_identity(
                    session,
                    media_source=cast("MediaSource | str", kwargs.get("media_source")),
                    media_id=cast(str, kwargs.get("media_id")),
                    mtype=cast(Optional[str], kwargs.get("mtype")),
                    server=kwargs.get("server"),
                )
            )
            if not item and kwargs.get("title") and kwargs.get("year"):
                # 媒体库只保存一个主来源，非主来源卡片需要标题和年份兜底。
                item = self._select_cross_source_item(
                    self._execute_sync_query(
                        lambda session: MediaServerItem.list_cross_source_by_title(
                            session,
                            title=cast(str, kwargs.get("title")),
                            mtype=cast(Optional[str], kwargs.get("mtype")),
                            year=cast(str | int, kwargs.get("year")),
                            media_source=cast("MediaSource | str", kwargs["media_source"]),
                            server=kwargs.get("server"),
                        )
                    ),
                    kwargs.get("season"),
                )
        elif kwargs.get("title"):
            # 按标题、类型、年份查
            item = self._execute_sync_query(
                lambda session: MediaServerItem.exists_by_title(
                    session,
                    title=cast(str, kwargs.get("title")),
                    mtype=cast(Optional[str], kwargs.get("mtype")),
                    year=cast(Optional[str | int], kwargs.get("year")),
                    server=kwargs.get("server"),
                )
            )
        else:
            return None
        if not item:
            return None

        if kwargs.get("season") is not None:
            # 判断季是否存在
            if not self._contains_season(item, kwargs["season"]):
                return None
        return item

    async def async_exists(self, **kwargs: Any) -> Optional[MediaServerItem]:
        """
        异步判断媒体服务器数据是否存在，来源身份未命中时按标题信息跨来源回退。
        """
        servers = cast(Optional[Collection[str]], kwargs.get("servers"))
        if kwargs.get("media_source") and kwargs.get("media_id"):
            item = await self._execute_async_query(
                lambda session: MediaServerItem.async_exist_by_media_identity(
                    session,
                    media_source=cast("MediaSource | str", kwargs.get("media_source")),
                    media_id=cast(str, kwargs.get("media_id")),
                    mtype=cast(Optional[str], kwargs.get("mtype")),
                    server=kwargs.get("server"),
                    servers=servers,
                )
            )
            if not item and kwargs.get("title") and kwargs.get("year"):
                # 与同步入口保持一致：跨来源卡片按标题和年份回退匹配媒体库条目。
                item = self._select_cross_source_item(
                    await self._execute_async_query(
                        lambda session: MediaServerItem.async_list_cross_source_by_title(
                            session,
                            title=cast(str, kwargs.get("title")),
                            mtype=cast(Optional[str], kwargs.get("mtype")),
                            year=cast(str | int, kwargs.get("year")),
                            media_source=cast("MediaSource | str", kwargs["media_source"]),
                            server=kwargs.get("server"),
                            servers=servers,
                        )
                    ),
                    kwargs.get("season"),
                )
        elif kwargs.get("title"):
            # 按标题、类型、年份查
            item = await self._execute_async_query(
                lambda session: MediaServerItem.async_exists_by_title(
                    session,
                    title=cast(str, kwargs.get("title")),
                    mtype=cast(Optional[str], kwargs.get("mtype")),
                    year=cast(Optional[str | int], kwargs.get("year")),
                    server=kwargs.get("server"),
                    servers=servers,
                )
            )
        else:
            return None
        if not item:
            return None

        if kwargs.get("season") is not None:
            # 判断季是否存在
            if not self._contains_season(item, kwargs["season"]):
                return None
        return item

    def get_item_id(self, **kwargs: Any) -> Optional[str]:
        """
        获取媒体服务器数据ID
        """
        item = self.exists(**kwargs)
        if not item:
            return None
        return str(item.item_id)

    async def async_card_items(
        self,
        media_ids: set[str],
        titles: set[str],
        include_seasons: bool,
        *,
        servers: Optional[Collection[str]] = None,
    ) -> list[LibraryCandidate]:
        """
        用标识和标题索引一次读取候选集。无需选季时跳过可能很大的季集 JSON。

        :param media_ids: 卡片标识与本机已知的 TMDB 目标标识
        :param titles: 需要回退的标题集合
        :param include_seasons: 本批是否需检查季号
        :param servers: 允许命中的外部媒体服务器名称集合；传入空集合时不查询，传入 None 时保持全外部库查询
        :return: 按主键排序的轻量媒体库候选
        """
        if not media_ids and not titles:
            return []
        if servers is not None and not servers:
            return []
        item = MediaServerItem
        server_filter = (
            item.server.in_(tuple(servers))
            if servers is not None
            else or_(item.server.is_(None), item.server != LOCAL_MEDIA_SERVER)
        )
        statement = select(
            item.media_source, item.media_id, item.title, item.year, item.item_type, item.server, item.item_id,
            item.seasoninfo if include_seasons else literal(None),
        ).where(
            or_(item.media_id.in_(media_ids), item.title.in_(titles)),
            server_filter,
        ).order_by(item.id)
        rows = await self._execute_async_query(lambda session: session.execute(statement))
        return [
            LibraryCandidate(source, media_id, title, year, mtype, server or "", item_id,
                             frozenset(str(key) for key in seasons or ()))
            for source, media_id, title, year, mtype, server, item_id, seasons in rows
            if item_id
        ]

    async def async_get_item_id(self, **kwargs: Any) -> Optional[str]:
        """
        异步获取媒体服务器数据ID
        """
        item = await self.async_exists(**kwargs)
        if not item:
            return None
        return str(item.item_id)

    async def async_get_item_ref(self, **kwargs: Any) -> Optional[tuple[str, str]]:
        """
        异步获取命中记录的服务器名称与条目标识。

        条目标识只在所属服务器内唯一，两者从同一行读取，不能先取标识再反查归属。

        :param kwargs: 与 async_exists 相同的匹配条件
        :return: （服务器配置名称, 条目标识），服务器名称缺失时为空字符串；未命中时为 None
        """
        item = await self.async_exists(**kwargs)
        if not item:
            return None
        return str(item.server or ""), str(item.item_id)
