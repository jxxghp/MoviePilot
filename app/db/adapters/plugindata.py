"""
插件持久化数据的异步只读仓储适配器。
"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from copy import deepcopy
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.oper.plugindata import PluginDataOper
from app.schemas.common import JsonData


class TransactionalPluginDataRepository:
    """
    为插件持久化数据查询创建短生命周期异步 Session。
    """

    def __init__(
        self,
        async_session: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    ) -> None:
        """
        保存由启动组合根提供的异步 Session 工厂。
        """
        self._async_session = async_session

    async def get(self, plugin_id: str, key: str) -> JsonData:
        """
        在短事务内读取单个键并复制 JSON 值。
        """
        async with self._async_session() as session:
            value = await PluginDataOper(session).async_get_data(plugin_id, key)
            return cast(JsonData, deepcopy(value))

    async def list(self, plugin_id: str) -> dict[str, JsonData]:
        """
        读取全部键值并在 Session 内投影为普通字典。
        """
        async with self._async_session() as session:
            rows = await PluginDataOper(session).async_get_data_all(plugin_id) or []
            return {
                str(row.key): cast(JsonData, deepcopy(row.value))
                for row in rows
            }
