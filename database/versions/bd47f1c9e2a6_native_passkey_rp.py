"""
为通行密钥记录增加 RP ID，区分网页旧凭据和固定 RP 原生凭据。
"""

import sqlalchemy as sa
from alembic import op

revision = "bd47f1c9e2a6"
down_revision = "c4e8f1a29b03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    增加原生 RP、平台和用户标识，既有记录保留 NULL 作为网页凭据标记。
    """
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("passkey")}
    if "rp_id" not in columns:
        op.add_column("passkey", sa.Column("rp_id", sa.String(), nullable=True))
    if "platform" not in columns:
        op.add_column("passkey", sa.Column("platform", sa.String(), nullable=True))
    if "user_handle" not in columns:
        op.add_column("passkey", sa.Column("user_handle", sa.String(), nullable=True))
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes("passkey")}
    if "ix_passkey_rp_id" not in indexes:
        op.create_index("ix_passkey_rp_id", "passkey", ["rp_id"], unique=False)


def downgrade() -> None:
    """
    仅在无原生凭据时移除新增列，避免回退后把原生凭据误当成网页凭据。
    """
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("passkey")}
    if "rp_id" in columns:
        native_count = bind.execute(sa.text("SELECT COUNT(*) FROM passkey WHERE rp_id IS NOT NULL")).scalar_one()
        if native_count:
            raise RuntimeError("请先通过账号设置删除原生通行密钥，再回退数据库结构；网页旧凭据不受影响")
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes("passkey")}
    if "ix_passkey_rp_id" in indexes:
        op.drop_index("ix_passkey_rp_id", table_name="passkey")
    columns = {column["name"] for column in sa.inspect(bind).get_columns("passkey")}
    if "rp_id" in columns:
        op.drop_column("passkey", "rp_id")
    if "platform" in columns:
        op.drop_column("passkey", "platform")
    if "user_handle" in columns:
        op.drop_column("passkey", "user_handle")
