"""
将旧观看配置迁入独立表。回退将记录合并回旧配置，避免丢失新版产生的断点。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

revision = "18ef53be214c"
down_revision = "4dc28fb71ef6"
branch_labels = None
depends_on = None

_PREFIX = "LibraryWatch."
_BATCH = 400


def _watch_table() -> sa.Table:
    """
    迁移使用本版本冻结的列定义。
    """
    return sa.table("localwatchrecord", sa.column("username", sa.String), sa.column("item_id", sa.String),
                    sa.column("updated", sa.BigInteger), sa.column("resumable", sa.Boolean),
                    sa.column("value", sa.JSON))


def _config_table() -> sa.Table:
    """
    定义读取或恢复历史配置所需的原表列。
    """
    return sa.table("userconfig", sa.column("id", sa.Integer), sa.column("username", sa.String),
                    sa.column("key", sa.String), sa.column("value", sa.JSON))


def _watch_row(username: str, key: str, value) -> dict:
    """
    保留完整 JSON，并生成与新版写入一致的索引值。
    """
    fields = value if isinstance(value, dict) else {}
    updated, position = fields.get("updated"), fields.get("position")
    return dict(username=username, item_id=key[len(_PREFIX):], value=value,
                updated=updated if type(updated) is int and 0 < updated < 2 ** 63 else 0,
                resumable=type(position) is int and position > 0 and fields.get("played") is not True)


def upgrade() -> None:
    """
    按主键成批搬迁旧记录，普通用户配置保持不变。
    """
    db = op.get_bind()
    if not sa.inspect(db).has_table("localwatchrecord"):
        op.create_table("localwatchrecord",
                        sa.Column("id", sa.Integer, primary_key=True),
                        sa.Column("username", sa.String, sa.ForeignKey("user.name", onupdate="CASCADE", ondelete="CASCADE"),
                                  nullable=False),
                        sa.Column("item_id", sa.String, nullable=False),
                        sa.Column("updated", sa.BigInteger, nullable=False),
                        sa.Column("resumable", sa.Boolean, nullable=False),
                        sa.Column("value", sa.JSON, nullable=False),
                        sa.UniqueConstraint("username", "item_id", name="uq_localwatchrecord_username_item_id"))
    if not sa.inspect(db).has_index("localwatchrecord", "ix_localwatchrecord_resume"):
        op.create_index("ix_localwatchrecord_resume", "localwatchrecord", ["username", "resumable", "updated", "item_id"])
    source, target = _config_table(), _watch_table()
    insert = postgresql_insert if db.dialect.name == "postgresql" else sqlite_insert
    save = insert(target).on_conflict_do_nothing(index_elements=["username", "item_id"])
    query = sa.select(source).where(source.c.key.startswith(_PREFIX)).order_by(source.c.id).limit(_BATCH)
    page = query
    while rows := db.execute(page).all():
        db.execute(save, [_watch_row(row.username, row.key, row.value) for row in rows])
        db.execute(sa.delete(source).where(source.c.id.in_([row.id for row in rows])))
        page = query.where(source.c.id > rows[-1].id)


def downgrade() -> None:
    """
    以独立观看表为准恢复原键，并删除已不再使用的专表。
    """
    db = op.get_bind()
    if not sa.inspect(db).has_table("localwatchrecord"):
        return
    source, target = _watch_table(), _config_table()
    insert = postgresql_insert if db.dialect.name == "postgresql" else sqlite_insert
    statement = insert(target)
    save = statement.on_conflict_do_update(index_elements=["username", "key"],
                                           set_={"value": statement.excluded.value})
    cursor = sa.tuple_(source.c.username, source.c.item_id)
    query = sa.select(source).order_by(source.c.username, source.c.item_id).limit(_BATCH)
    page = query
    while rows := db.execute(page).all():
        db.execute(save, [dict(username=row.username, key=_PREFIX + row.item_id, value=row.value) for row in rows])
        page = query.where(cursor > (rows[-1].username, rows[-1].item_id))
    op.drop_table("localwatchrecord")
