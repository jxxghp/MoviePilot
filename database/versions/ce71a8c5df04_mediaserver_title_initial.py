"""
在媒体库本地同步记录中保存标题的首字母。
"""

import sqlalchemy as sa
from alembic import op

revision = "ce71a8c5df04"
down_revision = "d46f3b90ce27"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    增加可空缓存列，既有媒体在后续同步时填充。
    """
    if not _has_title_initial():
        op.add_column("mediaserveritem", sa.Column("title_initial", sa.String(1), nullable=True))


def downgrade() -> None:
    """
    移除可重新生成的首字母缓存。
    """
    if _has_title_initial():
        op.drop_column("mediaserveritem", "title_initial")


def _has_title_initial() -> bool:
    """
    检查当前数据库是否已随 ORM 元数据创建缓存列。
    """
    columns = sa.inspect(op.get_bind()).get_columns("mediaserveritem")
    return any(column["name"] == "title_initial" for column in columns)
