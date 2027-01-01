"""
存量登录账号默认保留媒体库和播放权限，已显式设置的权限保持不变。
"""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "e38ac4b624d1"
down_revision = "d13c4e7b82af"
branch_labels = None
depends_on = None

_MARKER_KEY = "LibraryPermissionMigration"


def _parse_json(value: Any) -> Any:
    """
    兼容 SQLite 以文本行读取 JSON 列时的情况。

    :param value: 持久化列的值
    :return: 已解析的 JSON 值或原值
    """
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _migrate_users(connection: sa.Connection) -> None:
    """
    存量本地网页账号默认保留升级前已具备的媒体库访问能力。

    :param connection: Alembic 当前迁移事务的连接
    """
    if "user" not in sa.inspect(connection).get_table_names():
        return
    user = sa.Table("user", sa.MetaData(), autoload_with=connection)
    columns = set(user.c.keys())
    if "permissions" not in columns:
        return
    selected = (user.c.id, user.c.permissions)
    if "account_type" in columns:
        selected = (*selected, user.c.account_type)
    rows = connection.execute(sa.select(*selected)).all()
    for row in rows:
        if "account_type" in columns and row.account_type != "local":
            continue
        raw = _parse_json(row.permissions)
        if raw is None:
            permissions = {"library": True}
        elif isinstance(raw, dict):
            if "library" in raw:
                continue
            permissions = {**raw, "library": True}
        else:
            continue
        connection.execute(user.update().where(user.c.id == row.id).values(permissions=permissions))


def upgrade() -> None:
    """
    执行一次性的存量权限兼容迁移。
    """
    connection = op.get_bind()
    if "systemconfig" in sa.inspect(connection).get_table_names():
        table = sa.Table("systemconfig", sa.MetaData(), autoload_with=connection)
        marker = connection.execute(
            sa.select(table.c.value).where(table.c.key == _MARKER_KEY)
        ).scalar_one_or_none()
        if marker is not None:
            return
    _migrate_users(connection)
    if "systemconfig" in sa.inspect(connection).get_table_names():
        table = sa.Table("systemconfig", sa.MetaData(), autoload_with=connection)
        connection.execute(table.insert().values(key=_MARKER_KEY, value={"version": 1}))


def downgrade() -> None:
    """
    保留已授予的权限与迁移标记；回退数据需使用升级前备份。
    """
