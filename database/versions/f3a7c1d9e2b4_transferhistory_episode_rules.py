"""
保存手动整理使用的集数定位、指定集数、偏移和分段参数。
"""

import sqlalchemy as sa
from alembic import op

revision = "f3a7c1d9e2b4"
down_revision = "ce71a8c5df04"
branch_labels = None
depends_on = None

_COLUMNS = ("episode_format", "episode_detail", "episode_offset", "episode_part")


def upgrade() -> None:
    """
    增加可空列，既有整理记录保持为空。
    """
    columns = _existing_columns()
    for name in _COLUMNS:
        if name not in columns:
            op.add_column("transferhistory", sa.Column(name, sa.String(), nullable=True))


def downgrade() -> None:
    """
    移除仅用于复用参数的可空列。
    """
    columns = _existing_columns()
    for name in _COLUMNS:
        if name in columns:
            op.drop_column("transferhistory", name)


def _existing_columns() -> set[str]:
    """
    检查当前数据库是否已随 ORM 元数据创建这些列。
    """
    columns = sa.inspect(op.get_bind()).get_columns("transferhistory")
    return {column["name"] for column in columns}
