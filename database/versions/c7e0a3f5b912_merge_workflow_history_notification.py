"""
合并工作流定义、Agent 展示历史与原生通知内容的迁移分支。

两侧业务变更由各自父修订执行；拒绝拆分为多个 current revision 或进行部分降级。
"""

revision = "c7e0a3f5b912"
down_revision = ("b6d9f2a4c810", "f2a6c8e1d903")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    由 Alembic 补齐缺少的父分支后汇合版本，不重复执行业务迁移。
    """


def downgrade() -> None:
    """
    在拆分版本或删除历史字段前拒绝自动降级，要求恢复完整备份。

    :raises RuntimeError: 必须停服务后恢复升级前完整数据库备份与配套旧版本
    """
    raise RuntimeError("通知内容与历史版本迁移合并后不支持自动降级；请停服务并恢复升级前完整备份与配套旧版本")
