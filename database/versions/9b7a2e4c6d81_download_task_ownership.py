"""
将下载任务归属迁入独立内部表，停止依赖下载器标签。
"""

import sqlalchemy as sa
from alembic import op

revision = "9b7a2e4c6d81"
down_revision = "6e0d4b9a2f71"
branch_labels = None
depends_on = None

_TABLE = "downloadtask"


def upgrade() -> None:
    """
    建立按下载器与 Hash 唯一的绑定，迁入最近一次明确新建的归属。

    重复执行不重放旧历史，避免历史删除后恢复已替换的绑定。
    """
    bind = op.get_bind()
    if sa.inspect(bind).has_table(_TABLE):
        return
    table = op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("downloader", sa.String, nullable=False),
        sa.Column("download_hash", sa.String, nullable=False),
        sa.Column("owner_identity", sa.String(32)),
        sa.Column("history_id", sa.Integer, sa.ForeignKey("downloadhistory.id", ondelete="SET NULL")),
    )
    op.create_index("ux_downloadtask_downloader_hash", _TABLE, ["downloader", "download_hash"], unique=True)
    op.create_index("ix_downloadtask_owner_identity", _TABLE, ["owner_identity"])
    history = sa.table(
        "downloadhistory", sa.column("id", sa.Integer), sa.column("downloader", sa.String),
        sa.column("download_hash", sa.String), sa.column("owner_identity", sa.String),
        sa.column("task_reference", sa.String),
    )
    latest = sa.select(sa.func.max(history.c.id)).where(
        history.c.task_reference.is_not(None),
        history.c.downloader.is_not(None), history.c.downloader != "",
        history.c.download_hash.is_not(None), history.c.download_hash != "",
    ).group_by(history.c.downloader, history.c.download_hash)
    bind.execute(table.insert().from_select(
        ["downloader", "download_hash", "owner_identity", "history_id"],
        sa.select(history.c.downloader, history.c.download_hash, history.c.owner_identity, history.c.id).where(
            history.c.id.in_(latest),
        ),
    ))


def downgrade() -> None:
    """
    仅允许回退空表，避免丢失已脱离历史保留周期的账号绑定。

    :raises RuntimeError: 内部表仍有任务绑定，需要通过备份回退
    """
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        return
    table = sa.table(_TABLE, sa.column("id", sa.Integer))
    if bind.scalar(sa.select(sa.exists().select_from(table))):
        raise RuntimeError("下载任务归属已保存在内部表，请通过备份回退，避免丢失账号绑定")
    op.drop_table(_TABLE)
