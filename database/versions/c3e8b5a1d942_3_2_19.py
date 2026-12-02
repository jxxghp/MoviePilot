"""
3.2.19 新增用户个人 MCP API 密钥表，不迁移全局 API_TOKEN 或生成默认密钥。
"""

import sqlalchemy as sa
from alembic import op

revision = "c3e8b5a1d942"
down_revision = "a6d9e4c2b731"
branch_labels = None
depends_on = None

_TABLE = "mcpapikey"


def upgrade() -> None:
    """
    为旧库幂等创建个人 MCP API 密钥表与索引；已存在时补齐缺失列与索引。
    """
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("key_id", sa.String(36), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
            sa.Column("owner", sa.String(32), nullable=False),
            sa.Column("name", sa.String(64), nullable=False),
            sa.Column("key_prefix", sa.String(16), nullable=False),
            sa.Column("secret_digest", sa.String(64), nullable=False),
            sa.Column("read_only", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("scopes", sa.String(128), nullable=True),
            sa.Column("created_at", sa.Float(), nullable=False),
            sa.Column("expires_at", sa.Float(), nullable=True),
            sa.Column("last_used_at", sa.Float(), nullable=True),
            sa.UniqueConstraint("key_id", name="uq_mcpapikey_key_id"),
        )
    else:
        columns = {column["name"] for column in inspector.get_columns(_TABLE)}
        if "read_only" not in columns:
            op.add_column(
                _TABLE,
                sa.Column("read_only", sa.Boolean(), nullable=False, server_default=sa.false()),
            )
        if "scopes" not in columns:
            op.add_column(_TABLE, sa.Column("scopes", sa.String(128), nullable=True))
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes(_TABLE)}
    if "ix_mcpapikey_user_id" not in indexes:
        op.create_index("ix_mcpapikey_user_id", _TABLE, ["user_id"])
    if "ix_mcpapikey_owner" not in indexes:
        op.create_index("ix_mcpapikey_owner", _TABLE, ["owner"])


def downgrade() -> None:
    """
    仅移除用户个人 MCP API 密钥表，不影响用户账号、权限与其它业务数据。
    """
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
