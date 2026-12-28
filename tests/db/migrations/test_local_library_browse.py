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
