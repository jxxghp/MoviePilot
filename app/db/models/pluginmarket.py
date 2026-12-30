"""
插件市场展示快照，不参与安装来源和插件权限判定。
"""

from typing import Any

from sqlalchemy import JSON, Boolean, Float, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PluginMarketSnapshot(Base):
    """
    最新一次市场查询的配置指纹、刷新时间和全局筛选信息，空市场也有快照。
    """

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    scope: Mapped[str] = mapped_column(String(64))
    revision: Mapped[str] = mapped_column(String(32))
    refreshed: Mapped[float] = mapped_column(Float)
    options: Mapped[dict[str, Any]] = mapped_column(JSON)


class PluginMarketItem(Base):
    """
    按合并后的目录顺序编号，相同排序值下以编号保证分页稳定。
    """

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    is_update: Mapped[bool] = mapped_column(Boolean)
    authors: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    search_text: Mapped[str] = mapped_column(Text)
    author: Mapped[str] = mapped_column(Text)
    labels: Mapped[str] = mapped_column(Text)
    repo: Mapped[str] = mapped_column(Text)
    repo_url: Mapped[str] = mapped_column(Text)
    add_time: Mapped[int] = mapped_column(Integer)
    installs: Mapped[int] = mapped_column(Integer)
    rating: Mapped[float] = mapped_column(Float)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)

    __table_args__ = (
        Index("ix_pluginmarketitem_installs", installs.desc(), id),
        Index("ix_pluginmarketitem_rating", rating.desc(), id),
    )
