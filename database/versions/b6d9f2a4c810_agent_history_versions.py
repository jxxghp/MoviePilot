"""
为 Agent 展示历史增加实例版本和原子轮次回执，保留全部遗留重复会话。
"""

import hashlib
import json
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "b6d9f2a4c810"
down_revision = "a4c8e2f6b901"
branch_labels = None
depends_on = None

_TABLE = "agentchat"
_INDEX = "ux_agentchat_history_key"


def upgrade() -> None:
    """
    为所有旧行分配独立 epoch，仅将每个精确主体的最新行绑定唯一规范身份。

    None、空串和真实账号分别编码；旧重复行及其消息保持原样，不按用户名合并。
    """
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        return
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    additions = (
        sa.Column("display_epoch", sa.String(36), nullable=False, server_default=""),
        sa.Column("display_revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("history_key", sa.String(64), nullable=True),
        sa.Column("history_protected", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("history_turns", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("history_pending_count", sa.Integer(), nullable=False, server_default="0"),
    )
    for column in additions:
        if column.name not in columns:
            op.add_column(_TABLE, column)
    table = sa.Table(_TABLE, sa.MetaData(), autoload_with=bind)
    identities = set(bind.execute(sa.select(table.c.history_key).where(
        table.c.history_key.is_not(None),
    )).scalars())
    records = bind.execute(sa.select(table.c.id, table.c.session_id, table.c.user_id,
                                    table.c.display_epoch, table.c.history_key, table.c.history_turns,
                                    table.c.history_pending_count).order_by(table.c.id.desc()))
    for row in records:
        key = hashlib.sha256(json.dumps([row.session_id, row.user_id], ensure_ascii=False,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        values = {}
        pending = sum(1 for receipt in (row.history_turns or {}).values()
                      if isinstance(receipt, dict) and receipt.get("state") == "accepted")
        if row.history_pending_count != pending:
            values["history_pending_count"] = pending
        if not row.display_epoch:
            values["display_epoch"] = str(uuid4())
        if key not in identities and row.history_key is None:
            values["history_key"] = key
        identities.add(key)
        if values:
            bind.execute(table.update().where(table.c.id == row.id).values(**values))
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes(_TABLE)}
    if _INDEX not in indexes:
        op.create_index(_INDEX, _TABLE, ["history_key"], unique=True)


def downgrade() -> None:
    """
    移除版本合同字段，保留原展示与 Agent 上下文；降级会丢失新轮次回执。
    """
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        return
    if _INDEX in {index["name"] for index in inspector.get_indexes(_TABLE)}:
        op.drop_index(_INDEX, table_name=_TABLE)
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    for name in ("history_pending_count", "history_turns", "history_protected", "history_key", "display_revision", "display_epoch"):
        if name in columns:
            op.drop_column(_TABLE, name)
