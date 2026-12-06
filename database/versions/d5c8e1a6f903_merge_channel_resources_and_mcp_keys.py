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
    在拆分版本标记前拒绝降级，避免先删除并行分支的个人 MCP 密钥。

    :raises RuntimeError: 不可逆渠道迁移必须通过升级前的完整备份回退
    """
    raise RuntimeError("消息渠道与账号归属不可自动降级，请使用升级前完整数据库备份回退")
