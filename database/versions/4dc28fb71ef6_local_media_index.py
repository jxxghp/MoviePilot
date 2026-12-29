"""
增加可重建的本地目录、作品和文件版本索引。旧投影没有文件级证据，保留到首次完整校准。
"""

import sqlalchemy as sa
from alembic import op

revision = "4dc28fb71ef6"
down_revision = "ce41af6d802b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    兼容启动时已由模型创建的表，部分索引尚未创建时补齐。
    """
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("localindexstate"):
        op.create_table(
            "localindexstate",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("library", sa.String(48), nullable=False),
            sa.Column("scope_key", sa.String(32), nullable=False),
            sa.Column("fingerprint", sa.String(32), nullable=False),
            sa.Column("generation", sa.String(32), nullable=False),
            sa.Column("manifest", sa.JSON, nullable=False),
        )
    if not sa.inspect(op.get_bind()).has_index("localindexstate", "ux_localindexstate_library"):
        op.create_index("ux_localindexstate_library", "localindexstate",
                        ["library"], unique=True)
    if not inspector.has_table("localdirectory"):
        op.create_table(
            "localdirectory",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("library", sa.String(48), nullable=False),
            sa.Column("directory_id", sa.String(32), nullable=False),
            sa.Column("parent_id", sa.String(32), nullable=False),
            sa.Column("relative_path", sa.String, nullable=False),
            sa.Column("digest", sa.String(64), nullable=False),
            sa.Column("listing", sa.LargeBinary, nullable=False),
            sa.Column("cards", sa.LargeBinary, nullable=False),
        )
    if not sa.inspect(op.get_bind()).has_index("localdirectory", "ux_localdirectory_directory_id"):
        op.create_index("ux_localdirectory_directory_id", "localdirectory",
                        ["library", "directory_id"], unique=True)
    if not sa.inspect(op.get_bind()).has_index("localdirectory", "ix_localdirectory_parent_id"):
        op.create_index("ix_localdirectory_parent_id", "localdirectory",
                        ["library", "parent_id"])
    if not inspector.has_table("localmediaentry"):
        op.create_table(
            "localmediaentry",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("library", sa.String(48), nullable=False),
            sa.Column("item_id", sa.String(32), nullable=False),
            sa.Column("work_id", sa.String(32), nullable=False),
            sa.Column("parent_id", sa.String(32), nullable=False),
            sa.Column("kind", sa.String(24), nullable=False),
            sa.Column("provider", sa.String(32), nullable=False),
            sa.Column("provider_id", sa.String, nullable=False),
            sa.Column("title", sa.String, nullable=False),
            sa.Column("original", sa.String, nullable=False),
            sa.Column("initial", sa.String(1), nullable=False),
            sa.Column("year", sa.String(16), nullable=False),
            sa.Column("premiere", sa.String, nullable=False),
            sa.Column("rating", sa.Float, nullable=False),
            sa.Column("modified", sa.BigInteger, nullable=False),
            sa.Column("detail", sa.LargeBinary, nullable=False),
        )
    if not sa.inspect(op.get_bind()).has_index("localmediaentry", "ux_localmediaentry_item_id"):
        op.create_index("ux_localmediaentry_item_id", "localmediaentry",
                        ["library", "item_id"], unique=True)
    if not sa.inspect(op.get_bind()).has_index("localmediaentry", "ix_localmediaentry_parent_id_modified_title"):
        op.create_index("ix_localmediaentry_parent_id_modified_title", "localmediaentry",
                        ["library", "parent_id", "modified", "title", "item_id"])
    if not sa.inspect(op.get_bind()).has_index("localmediaentry", "ix_localmediaentry_parent_id_title_item_id"):
        op.create_index("ix_localmediaentry_parent_id_title_item_id", "localmediaentry",
                        ["library", "parent_id", "title", "item_id"])
    if not sa.inspect(op.get_bind()).has_index("localmediaentry", "ix_localmediaentry_work_id"):
        op.create_index("ix_localmediaentry_work_id", "localmediaentry",
                        ["library", "work_id"])
    if not sa.inspect(op.get_bind()).has_index("localmediaentry", "ix_localmediaentry_provider_provider_id_kind"):
        op.create_index("ix_localmediaentry_provider_provider_id_kind", "localmediaentry",
                        ["library", "provider", "provider_id", "kind"])
    if not sa.inspect(op.get_bind()).has_index("localmediaentry", "ix_localmediaentry_library_parent_provider_id"):
        op.create_index("ix_localmediaentry_library_parent_provider_id", "localmediaentry",
                        ["library", "parent_id", "provider_id"])
    if not inspector.has_table("localmediaversion"):
        op.create_table(
            "localmediaversion",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("library", sa.String(48), nullable=False),
            sa.Column("version_id", sa.String(32), nullable=False),
            sa.Column("item_id", sa.String(32), nullable=False),
            sa.Column("work_id", sa.String(32), nullable=False),
            sa.Column("directory_id", sa.String(32), nullable=False),
            sa.Column("relative_path", sa.String, nullable=False),
            sa.Column("modified", sa.BigInteger, nullable=False),
            sa.Column("classification", sa.String, nullable=False),
            sa.Column("nfo_stamp", sa.JSON, nullable=False),
        )
    if not sa.inspect(op.get_bind()).has_index("localmediaversion", "ux_localmediaversion_version_id"):
        op.create_index("ux_localmediaversion_version_id", "localmediaversion",
                        ["library", "version_id"], unique=True)
    if not sa.inspect(op.get_bind()).has_index("localmediaversion", "ix_localmediaversion_item_id"):
        op.create_index("ix_localmediaversion_item_id", "localmediaversion",
                        ["library", "item_id"])
    if not sa.inspect(op.get_bind()).has_index("localmediaversion", "ix_localmediaversion_directory_id"):
        op.create_index("ix_localmediaversion_directory_id", "localmediaversion",
                        ["library", "directory_id"])
    if not sa.inspect(op.get_bind()).has_index("localmediaversion", "ix_localmediaversion_work_id_classification"):
        op.create_index("ix_localmediaversion_work_id_classification", "localmediaversion",
                        ["library", "work_id", "classification"])


def downgrade() -> None:
    """
    仅移除可从文件重建的关系，保留原有媒体服务器条目、分库回执和用户记录。
    """
    inspector = sa.inspect(op.get_bind())
    for table in ("localmediaversion", "localmediaentry", "localdirectory", "localindexstate"):
        if inspector.has_table(table):
            op.drop_table(table)
