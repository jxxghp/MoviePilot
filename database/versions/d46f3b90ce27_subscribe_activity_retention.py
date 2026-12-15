"""
为订阅轮次按状态和结束时间分批清理增加索引。
"""

from alembic import op


revision = "d46f3b90ce27"
down_revision = "c7e0a3f5b912"
branch_labels = None
depends_on = None

_INDEX = "ix_subscribeactivity_status_finished_id"
_TABLE = "subscribeactivity"


def upgrade() -> None:
    """
    补充已安装库的保留期索引，兼容启动时已由模型元数据创建索引的新库。
    """
    op.create_index(_INDEX, _TABLE, ["status", "finished_at", "id"], if_not_exists=True)


def downgrade() -> None:
    """
    移除保留期索引，保留现有订阅活动行。
    """
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
