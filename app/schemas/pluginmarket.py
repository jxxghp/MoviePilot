"""
插件市场只读分页和跨页筛选契约。
"""

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.plugin import Plugin


class PluginMarketQuery(BaseModel):
    """
    同一筛选项内取并集，各筛选项之间取交集。
    """

    page: int = Field(default=1, ge=1, le=2147483647, description="从 1 开始的页码")
    count: int = Field(default=20, ge=1, le=200, description="每页最多返回的插件数")
    keyword: str = Field(default="", max_length=512, description="插件标识、名称、描述、作者或标签中的文本")
    author: list[str] = Field(default_factory=list, max_length=200, description="作者列表")
    label: list[str] = Field(default_factory=list, max_length=200, description="标签列表")
    repo: list[str] = Field(default_factory=list, max_length=200, description="仓库列表，本地仓库用 local:// 表示")
    view: Literal["available", "all", "updates"] = Field(default="available", description="可安装、全部或可更新")
    refresh: bool = Field(default=False, description="从当前仓库索引重新生成展示快照")
    sort_by: Literal["default", "latest", "count", "average_rating", "plugin_name", "plugin_author", "repo_url", "add_time"] = Field(
        default="count", description="安装量和评分降序，其余字段升序"
    )
    force: bool = Field(default=False, description="重新读取市场索引并更新快照")
    wait: bool = Field(default=False, description="存在进行中的后台刷新时等待刷新完成再返回")


class PluginMarketOptions(BaseModel):
    """
    独立于当前筛选条件的市场选项与已安装插件更新。
    """

    authors: list[str] = Field(default_factory=list, description="所有作者")
    labels: list[str] = Field(default_factory=list, description="拆分去重后的所有标签")
    repos: list[str] = Field(default_factory=list, description="仓库选项，本地仓库置顶")
    updates: list[Plugin] = Field(default_factory=list, description="遵循来源绑定规则的已安装插件更新候选")


class PluginMarketCard(Plugin):
    """
    携带排序时采用的公开指标，翻页无需重新下载全市场统计。
    """

    average_rating: float = Field(default=0, description="平均评分")
    rating_count: int = Field(default=0, description="评分人数")


class PluginMarketPage(BaseModel):
    """
    市场展示页，筛选选项和更新提示仅随第一页返回。
    """

    items: list[PluginMarketCard] = Field(description="本页市场卡片")
    total: int = Field(description="筛选后插件总数")
    revision: str = Field(description="快照标识，跨页变化时重新查询首屏")
    stale: bool = Field(default=False, description="刷新失败后正在使用上次可用快照")
    refreshing: bool = Field(default=False, description="正在后台刷新快照，完成后可静默拉取新数据")
    options: PluginMarketOptions | None = Field(default=None, description="首屏附带的全市场信息")
