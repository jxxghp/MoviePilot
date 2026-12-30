"""
插件市场快照的事务读写和数据库分页。
"""

from typing import Any

from sqlalchemy import case, delete, func, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import DbOper
from app.db.models.pluginmarket import PluginMarketItem as Item
from app.db.models.pluginmarket import PluginMarketSnapshot as Snapshot
from app.schemas.pluginmarket import PluginMarketCard, PluginMarketOptions, PluginMarketPage, PluginMarketQuery


class PluginMarketOper(DbOper):
    """
    只维护最近一份展示快照，目录和筛选项在同一事务中发布。
    """

    async def refreshed_at(self, scope: str) -> float | None:
        """
        只读取当前配置对应的刷新时间，未命中时不读取旧数据。
        """
        return await self._execute_async_query(
            lambda db: db.scalar(select(Snapshot.refreshed).where(Snapshot.scope == scope))
        )

    async def replace(self, header: dict[str, Any], rows: list[dict[str, Any]]) -> None:
        """
        使用批量插入替换旧目录，写入失败时由事务执行器整体回滚。
        """
        async def write(db: AsyncSession) -> None:
            """
            先替换唯一快照头，再发布同一轮的全部卡片。
            """
            await db.execute(delete(Snapshot))
            await db.execute(insert(Snapshot), [header])
            await db.execute(delete(Item))
            if rows:
                await db.execute(insert(Item), rows)

        await self._execute_async_write(write)

    async def page(self, scope: str, query: PluginMarketQuery) -> PluginMarketPage | None:
        """
        先在库内过滤计数，仅反序列化目标页和首屏选项。
        """
        async def read(db: AsyncSession) -> PluginMarketPage | None:
            """
            通过快照头共享锁避免多次查询之间跨越发布事务。
            """
            columns: list[Any] = [Snapshot.revision]
            if query.page == 1:
                columns.append(Snapshot.options)
            header = (await db.execute(
                select(*columns).where(Snapshot.scope == scope).with_for_update(read=True)
            )).first()
            if header is None:
                return None
            filters = _filters(query, db.get_bind().dialect.name)
            total = await db.scalar(select(func.count()).select_from(Item).where(*filters))
            order = {
                "default": Item.id.asc(),
                "latest": case((Item.add_time > 0, Item.add_time), else_=2147483647).asc(),
                "count": Item.installs.desc(), "average_rating": Item.rating.desc(),
                "plugin_name": Item.name.asc(), "plugin_author": Item.author.asc(),
                "repo_url": Item.repo_url.asc(), "add_time": Item.add_time.asc(),
            }[query.sort_by]
            items = await db.scalars(
                select(Item.payload).where(*filters).order_by(order, Item.id)
                .offset((query.page - 1) * query.count).limit(query.count)
            )
            return PluginMarketPage(
                revision=header[0], total=total or 0, items=[PluginMarketCard.model_validate(item) for item in items],
                options=PluginMarketOptions.model_validate(header[1]) if query.page == 1 else None,
            )

        return await self._execute_async_query(read)


def _filters(query: PluginMarketQuery, dialect: str) -> list[Any]:
    """
    名称描述按归一化文本匹配，标签用分隔符精确匹配，避免通配符与子串误命中。
    """
    filters: list[Any] = []
    if query.view != "all":
        filters.append(Item.is_update.is_(query.view == "updates"))
    position = func.strpos if dialect == "postgresql" else func.instr
    if query.keyword:
        filters.append(Item.search_text.contains(query.keyword.casefold(), autoescape=True))
    if query.author:
        filters.append(or_(*(position(Item.authors, f",{author},") > 0 for author in query.author)))
    if query.repo:
        filters.append(Item.repo.in_(query.repo))
    if query.label:
        filters.append(or_(*(position(Item.labels, f",{label},") > 0 for label in query.label)))
    return filters
