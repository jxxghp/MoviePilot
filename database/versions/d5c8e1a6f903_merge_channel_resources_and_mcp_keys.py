"""
合并渠道资源与个人 MCP 密钥迁移链，保留两条已使用迁移的历史和数据。
"""

revision = "d5c8e1a6f903"
down_revision = ("f3b2d907ac54", "c3e8b5a1d942")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    两条分支各自完成升级后，仅合并版本标记，不重复转换权限或生成密钥。
    """


def downgrade() -> None:
    """
    仅拆分版本标记，渠道数据的回退仍要求恢复升级前的完整备份。
    """
