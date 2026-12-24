"""
新增按用户隔离的媒体服务器收藏表 `mediaserverfavorite`。
"""

import sqlalchemy as sa
from alembic import op

revision = "a4c9e2f1b8d3"
down_revision = "f3a7c1d9e2b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    创建媒体服务器用户收藏表及唯一约束、排序索引。
    """
    inspector = sa.inspect(op.get_bind())
    if "mediaserverfavorite" in inspector.get_table_names():
        return
    op.create_table(
        "mediaserverfavorite",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("owner", sa.String(32), nullable=False),
        sa.Column("server", sa.String(120), nullable=False),
        sa.Column("server_type", sa.String(40), nullable=True),
        sa.Column("item_id", sa.String(200), nullable=False),
        sa.Column("item_type", sa.String(40), nullable=True),
        sa.Column("media_type", sa.String(40), nullable=True),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("year", sa.String(16), nullable=True),
        sa.Column("link", sa.String(1024), nullable=True),
        sa.Column("use_cookies", sa.Boolean(), nullable=True, server_default=sa.false()),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.UniqueConstraint(
            "owner",
            "server",
            "item_id",
            name="uq_mediaserverfavorite_owner_server_item",
        ),
    )
    op.create_index(
        "ix_mediaserverfavorite_owner_created",
        "mediaserverfavorite",
        ["owner", "created_at", "id"],
    )


def downgrade() -> None:
    """
    移除媒体服务器用户收藏表，不影响原有媒体库缓存与用户表。
    """
    inspector = sa.inspect(op.get_bind())
    if "mediaserverfavorite" in inspector.get_table_names():
        op.drop_table("mediaserverfavorite")
