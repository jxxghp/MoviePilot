"""
只读查询 Oper 共享的持久化原语。

本模块只承载跨表完全相同的查询表示规则和分页执行步骤。每个具体 Oper 仍负责
声明本表模型、筛选字段、SQLAlchemy 条件、count/page 语句以及排序，避免这里退化
成任意表的 Repository。
"""

from collections.abc import Iterable
from enum import Enum
from typing import Any, TypeVar

from sqlalchemy import String, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.db.base import Base
from app.schemas.query import QueryPageRequest, QuerySortDirection
from app.schemas.types import MEDIA_SOURCE_IDENTIFIER_PATTERN, MUSIC_ENTITY_RECORDING

ModelT = TypeVar("ModelT", bound=Base)


def enum_value(value: Any) -> Any:
    """
    返回筛选枚举对应的数据库值。
    """
    return value.value if isinstance(value, Enum) else value


def enum_values(values: Iterable[Any]) -> tuple[Any, ...]:
    """
    去除空筛选值、归一枚举，并保留调用方顺序。
    """
    normalized: list[Any] = []
    for value in values:
        value = enum_value(value)
        if value in (None, ""):
            continue
        normalized.append(value)
    return tuple(dict.fromkeys(normalized))


def literal_contains(column: Any, value: str) -> Any:
    """
    构造不区分大小写且不解释 ``%``、``_`` 通配符的字面包含条件。
    """
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.ilike(f"%{escaped}%", escape="\\")


def media_identity_conditions(model: Any, query: Any) -> list[Any]:
    """
    按媒体来源与原生 ID 的成对合同构造条件，并对非法身份 fail-closed。
    """
    media_source = query.media_source
    media_id = query.media_id
    if (media_source is None) != (media_id is None):
        raise ValueError("media_source 和 media_id 必须同时提供")
    if media_source is None:
        return []
    normalized_id = str(media_id).strip()
    if not normalized_id or normalized_id == "0":
        raise ValueError("media_id 必须是非零的来源原生 ID")
    return [
        model.media_source == enum_value(media_source),
        model.media_id == normalized_id,
    ]


def required_media_identity_conditions(model: Any) -> list[Any]:
    """
    构造只保留可解析来源与非空、非零原生 ID 的条件。
    """
    return [
        model.media_source.is_not(None),
        func.trim(model.media_source) != "",
        func.lower(func.trim(model.media_source)).regexp_match(
            MEDIA_SOURCE_IDENTIFIER_PATTERN
        ),
        model.media_id.is_not(None),
        func.trim(model.media_id) != "",
        func.trim(model.media_id) != "0",
    ]


def music_type_condition(column: Any, music_type: str | None) -> Any | None:
    """
    兼容未标注音乐类型的历史单曲记录。
    """
    music_type = enum_value(music_type)
    if not music_type:
        return None
    if music_type == MUSIC_ENTITY_RECORDING:
        return or_(column == music_type, column.is_(None))
    return column == music_type


def execute_page(
    session: Session,
    count_statement: Any,
    page_statement: Any,
    page: QueryPageRequest,
) -> tuple[list[ModelT], int]:
    """
    在同一同步 Session 内先统计再读取一页已构造的查询语句。
    """
    total = int(session.execute(count_statement).scalar_one() or 0)
    records = list(
        session.execute(page_statement.offset((page.page - 1) * page.count).limit(page.count)).scalars().all()
    )
    return records, total


def media_group_keys(
    *, record_id: Any, media_type: Any, media_source: Any, media_id: Any,
    title: Any, year: Any, season: Any, music_type: Any,
) -> list[Any]:
    """
    为只读选择器构造媒体身份分组列，不按标题合并同名异片。

    :param record_id: 无可用身份或标题时隔离记录的主键列
    :param media_type: 媒体分类列
    :param media_source: 原生媒体来源列
    :param media_id: 来源内媒体标识列
    :param title: 没有原生身份时使用的标题列
    :param year: 标题回退身份的年份列
    :param season: 电视剧的季号或季范围列
    :param music_type: 音乐实体类型列
    :return: 可供窗口函数使用的分组列；来源、类型、年份和季不会互相混并
    """
    source = func.trim(func.coalesce(media_source, ""))
    identifier = func.trim(func.coalesce(media_id, ""))
    name = func.trim(func.coalesce(title, ""))
    native = (source != "") & (identifier != "") & (identifier != "0")
    return [
        func.coalesce(media_type, ""),
        case((native, "native"), (name != "", "title"), else_="record"),
        case((native, source), else_=""),
        case((native, identifier), (name != "", name), else_=cast(record_id, String)),
        case(((media_type == "电影") | ~native, func.coalesce(year, "")), else_=""),
        case((media_type == "电视剧", func.coalesce(cast(season, String), "")), else_=""),
        case((media_type == "音乐", func.coalesce(music_type, "recording")), else_=""),
    ]


async def execute_template_page(
    session: AsyncSession, model: type[ModelT], groups: list[Any], order: list[Any], conditions: list[Any],
    page: int, count: int, *, latest_only: bool = False,
) -> tuple[list[ModelT], int]:
    """
    按调用方的表、条件和稳定排序取默认记录，或对媒体分组计数并分页。

    :param session: 调用方持有的异步会话
    :param model: 具体历史表或订阅表
    :param groups: 具体表的媒体身份列
    :param order: 业务时间和主键降序
    :param conditions: 当前来源的成功状态、媒体类型与检索条件
    :param page: 分组查询的页码
    :param count: 分组查询的每页上限
    :param latest_only: 仅查询最新一条，结果总数为零或一
    :return: 当前窗口的记录和该查询范围的精确总数
    """
    if latest_only:
        statement = select(model).where(*conditions).order_by(*order).limit(1)
        latest = list((await session.execute(statement)).scalars().all())
        return latest, len(latest)
    ranked = select(
        model.id.label("record_id"), func.row_number().over(partition_by=groups, order_by=order).label("rank"),
    ).where(*conditions).subquery()
    matches = model.id.in_(select(ranked.c.record_id).where(ranked.c.rank == 1))
    total = int((await session.execute(select(func.count(model.id)).where(matches))).scalar_one() or 0)
    statement = select(model).where(matches).order_by(*order).offset((page - 1) * count).limit(count)
    return list((await session.execute(statement)).scalars().all()), total


def descending(page: QueryPageRequest) -> bool:
    """
    返回公开分页排序是否为降序，集中处理枚举表示。
    """
    return page.sort.direction == QuerySortDirection.DESC


__all__ = [
    "descending",
    "enum_value",
    "enum_values",
    "execute_page",
    "execute_template_page",
    "media_group_keys",
    "literal_contains",
    "media_identity_conditions",
    "music_type_condition",
    "required_media_identity_conditions",
]
