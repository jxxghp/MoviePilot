"""
按媒体服务器与分库过滤顶层作品。保留历史条目，回退只移除新增索引和指纹表。
"""

import sqlalchemy as sa
from alembic import op

revision = "ce41af6d802b"
down_revision = "9b7c4d2e1f60"
branch_labels = None
depends_on = None
_TABLE = "mediaserveritem"
_INDEX = "ix_mediaserveritem_library_browse"


def upgrade() -> None:
    """
    兼容已按最新模型建表的新安装与旧数据库升级。
    """
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("locallibraryrevision"):
        op.create_table("locallibraryrevision", sa.Column("id", sa.Integer(), primary_key=True),
                        sa.Column("library", sa.String(48), nullable=False, unique=True),
                        sa.Column("fingerprint", sa.String(32), nullable=False))
    if inspector.has_table(_TABLE) and not inspector.has_index(_TABLE, _INDEX):
        op.create_index(_INDEX, _TABLE, ["server", "library", "item_type", "title"])


def downgrade() -> None:
    """
    撤销查询索引及可重建指纹，不删除已同步条目和观看记录。
    """
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("locallibraryrevision"):
        op.drop_table("locallibraryrevision")
    if inspector.has_table(_TABLE) and inspector.has_index(_TABLE, _INDEX):
        op.drop_index(_INDEX, table_name=_TABLE)
