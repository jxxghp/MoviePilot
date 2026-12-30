"""
持久化可重建的插件市场展示目录，按安装量和评分建立常用分页索引。
"""

import sqlalchemy as sa
from alembic import op

revision = "d13c4e7b82af"
down_revision = "18ef53be214c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    创建市场快照和逐插件查询表，首次访问时填充。
    """
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("pluginmarketsnapshot"):
        op.create_table(
            "pluginmarketsnapshot",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("scope", sa.String(64), nullable=False),
            sa.Column("revision", sa.String(32), nullable=False),
            sa.Column("refreshed", sa.Float(), nullable=False),
            sa.Column("options", sa.JSON(), nullable=False),
        )
    if inspector.has_table("pluginmarketitem"):
        return
    op.create_table(
        "pluginmarketitem",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        *(
            sa.Column(field, sa.Text(), nullable=False)
            for field in (
                "name",
                "search_text",
                "author",
                "labels",
                "repo",
                "repo_url",
            )
        ),
        sa.Column("is_update", sa.Boolean(), nullable=False),
        sa.Column("authors", sa.Text(), nullable=False),
        sa.Column("add_time", sa.Integer(), nullable=False),
        sa.Column("installs", sa.Integer(), nullable=False),
        sa.Column("rating", sa.Float(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    for column in ("installs", "rating"):
        op.create_index(f"ix_pluginmarketitem_{column}", "pluginmarketitem", [sa.text(f"{column} DESC"), "id"])


def downgrade() -> None:
    """
    移除展示缓存，不影响插件安装、来源和配置记录。
    """
    op.drop_table("pluginmarketitem")
    op.drop_table("pluginmarketsnapshot")
