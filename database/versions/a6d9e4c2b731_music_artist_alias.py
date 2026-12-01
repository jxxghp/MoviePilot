"""
持久化 MusicBrainz 艺人规范名、别名及已见来源署名。
"""

import sqlalchemy as sa
from alembic import op

revision = "a6d9e4c2b731"
down_revision = "bd47f1c9e2a6"
branch_labels = None
depends_on = None

_TABLE = "musicartistalias"


def upgrade() -> None:
    """
    幂等创建艺人名称映射表与按名称查询的索引。
    """
    bind = op.get_bind()
    if _TABLE not in sa.inspect(bind).get_table_names():
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("musicbrainz_artist_id", sa.String(length=36), nullable=False),
            sa.Column("canonical_name", sa.String(length=500), nullable=False),
            sa.Column("alias_name", sa.String(length=500), nullable=False),
            sa.Column("alias_key", sa.String(length=500), nullable=False),
            sa.Column("alias_locale", sa.String(length=35), nullable=True),
            sa.Column("alias_type", sa.String(length=100), nullable=True),
            sa.Column("alias_primary", sa.Boolean(), nullable=True),
            sa.Column("display_name", sa.String(length=500), nullable=True),
            sa.UniqueConstraint(
                "musicbrainz_artist_id",
                "alias_key",
                name="ux_musicartistalias_artist_key",
            ),
        )
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes(_TABLE)}
    if "ix_musicartistalias_alias_key" not in indexes:
        op.create_index("ix_musicartistalias_alias_key", _TABLE, ["alias_key"])


def downgrade() -> None:
    """
    删除艺人名称映射表。
    """
    op.drop_table(_TABLE)
