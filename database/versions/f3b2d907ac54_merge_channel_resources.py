"""
合并渠道资源和同一发行周期的上游迁移链。
"""

revision = "f3b2d907ac54"
down_revision = ("a6d9e4c2b731", "62c91ad8b057")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    两条迁移已分别完成结构和数据更新，此处只合并版本。
    """


def downgrade() -> None:
    """
    合并节点本身没有数据变更；渠道资源的回退仍需恢复备份。
    """
