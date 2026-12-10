"""
为工作流定义增加条件写版本，拒绝保存过期草稿覆盖其他会话的修改。
"""

import sqlalchemy as sa
from alembic import op

revision = "a4c8e2f6b901"
down_revision = "9b7a2e4c6d81"
branch_labels = None
depends_on = None

_TABLE = "workflow"
_COLUMN = "definition_revision"


def _has_column() -> bool:
    """
    检查工作流表是否已经有定义版本字段。
    """
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        return False
    return _COLUMN in {column["name"] for column in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    """
    为现有和新建工作流补充从零开始的条件写版本。
    """
    if not sa.inspect(op.get_bind()).has_table(_TABLE) or _has_column():
        return
    op.add_column(
        _TABLE,
        sa.Column(
            _COLUMN,
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    """
    移除工作流定义条件写版本字段。
    """
    if _has_column():
        op.drop_column(_TABLE, _COLUMN)
