"""
扩容整理步骤类型，兼容旧插件 provider 序列的完整稳定标识。
"""

import sqlalchemy as sa
from alembic import op

revision = "6e0d4b9a2f71"
down_revision = "d5c8e1a6f903"
branch_labels = None
depends_on = None

_TABLE = "transferexecutionstep"


def upgrade() -> None:
    """
    将步骤类型扩到 64 字符，保留用户已扩容的更宽或不限长字段。
    """
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        return
    column = next(item for item in inspector.get_columns(_TABLE) if item["name"] == "kind")
    length = getattr(column["type"], "length", None)
    if length is None or length >= 64:
        return
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.alter_column(
            "kind",
            existing_type=column["type"],
            type_=sa.String(64),
            existing_nullable=column["nullable"],
        )


def downgrade() -> None:
    """
    仅在全部步骤类型仍符合旧长度时回退，拒绝截断恢复证据。

    :raises RuntimeError: 已保存超过 32 字符的步骤类型，无法安全缩短字段
    """
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        return
    table = sa.table(_TABLE, sa.column("kind", sa.String()))
    if bind.scalar(sa.select(sa.exists().where(sa.func.length(table.c.kind) > 32))):
        raise RuntimeError("整理步骤类型超过旧版 32 字符上限，拒绝缩短字段以免损坏恢复证据")
    column = next(item for item in inspector.get_columns(_TABLE) if item["name"] == "kind")
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.alter_column(
            "kind",
            existing_type=column["type"],
            type_=sa.String(32),
            existing_nullable=column["nullable"],
        )
