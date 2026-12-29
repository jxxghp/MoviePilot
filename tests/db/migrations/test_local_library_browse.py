"""
验证媒体库分页索引的前滚、重复初始化和无损回退。
"""

from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.db.models.mediaserver import MediaServerItem


def test_upgrade_and_downgrade_preserve_existing_rows(monkeypatch) -> None:
    """
    旧服务器缓存及已入库编号在整个迁移周期保持不变。
    """
    migration = import_module("database.versions.ce41af6d802b_local_library_browse")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        MediaServerItem.__table__.create(connection)
        connection.execute(sa.insert(MediaServerItem).values(server="existing", item_id="preserve"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        for operation, present in ((migration.upgrade, True), (migration.downgrade, False),
                                   (migration.upgrade, True), (migration.upgrade, True), (migration.downgrade, False)):
            operation()
            assert sa.inspect(connection).has_table("locallibraryrevision") is present
            assert sa.inspect(connection).has_index("mediaserveritem", "ix_mediaserveritem_library_browse") is present
            assert connection.execute(sa.select(MediaServerItem.server, MediaServerItem.item_id)).all() == [
                ("existing", "preserve")]
    engine.dispose()


def test_local_relations_preserve_legacy_projection(monkeypatch) -> None:
    """
    旧库升级不推断版本授权，重复升级不覆盖新索引，回退后仍能读取原始投影。

    :param monkeypatch: 将迁移操作绑定到隔离连接
    """
    from app.db.models.mediaserver import LocalDirectory, LocalIndexState, LocalMediaEntry, LocalMediaVersion

    migration = import_module("database.versions.4dc28fb71ef6_local_media_index")
    tables = (LocalIndexState, LocalDirectory, LocalMediaEntry, LocalMediaVersion)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        MediaServerItem.__table__.create(connection)
        connection.execute(sa.insert(MediaServerItem).values(server="existing", item_id="keep"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        assert connection.scalar(sa.select(sa.func.count()).select_from(LocalIndexState)) == 0
        connection.execute(sa.insert(LocalIndexState).values(
            library="home", scope_key="root", fingerprint="snapshot", generation="one", manifest={},
        ))
        migration.upgrade()
        inspector = sa.inspect(connection)
        for model in tables:
            table = model.__table__
            assert {row["name"] for row in inspector.get_columns(table.name)} == set(table.columns.keys())
            assert {(row["name"], tuple(row["column_names"]), bool(row["unique"]))
                    for row in inspector.get_indexes(table.name)} == {
                (index.name, tuple(index.columns.keys()), index.unique) for index in table.indexes
            }
        assert connection.scalar(sa.select(LocalIndexState.generation)) == "one"
        migration.downgrade()
        migration.downgrade()
        assert sa.inspect(connection).get_table_names() == ["mediaserveritem"]
        assert connection.scalar(sa.select(MediaServerItem.item_id)) == "keep"
    engine.dispose()
