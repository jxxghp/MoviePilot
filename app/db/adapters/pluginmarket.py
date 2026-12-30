"""
将市场展示数据转换为可分页的快照行。
"""

import re
import time
from typing import Any
from uuid import uuid4

from app.db.oper.pluginmarket import PluginMarketOper
from app.schemas.plugin import Plugin
from app.schemas.pluginmarket import PluginMarketOptions


def _repo(plugin: Plugin) -> str:
    """
    统一本地来源标识，保留线上仓库的完整来源地址。
    """
    url = plugin.repo_url or ""
    if plugin.is_local or url.startswith("local://"):
        return "local://"
    return url.strip().rstrip("/")


class PluginMarketStore:
    """
    适配市场快照读写端口，避免会话跨越远程目录加载。
    """

    def __init__(self, oper: PluginMarketOper) -> None:
        """
        复用宿主事务执行器提供的短会话。
        """
        self._oper = oper
        self.refreshed_at = oper.refreshed_at
        self.page = oper.page

    async def publish(
        self, scope: str, plugins: list[Plugin], counts: dict[str, int], ratings: dict[str, tuple[float, int]],
    ) -> None:
        """
        分离已安装更新与可安装卡片；只保存公开指标，不持久化个人评分。
        """
        options = PluginMarketOptions()
        rows: list[dict[str, Any]] = []
        authors: dict[str, None] = {}
        labels: dict[str, None] = {}
        repos: dict[str, None] = {}
        for plugin in plugins:
            is_update = bool(plugin.installed and plugin.has_update)
            if is_update:
                options.updates.append(plugin)
            name = plugin.plugin_name or ""
            author = (plugin.plugin_author or "").strip()
            repo = _repo(plugin)
            names = [part.strip() for part in re.split("[,，]", author) if part.strip()]
            tags = re.split(r"[,，\s]+", (plugin.plugin_label or "").strip())
            tags = [tag for tag in tags if tag]
            authors.update(dict.fromkeys(names))
            if repo:
                repos[repo] = None
            labels.update(dict.fromkeys(tags))
            key = (plugin.id or "").lower()
            average, votes = ratings.get(key, (0.0, 0))
            installs = counts.get(key, 0)
            payload = plugin.model_dump(mode="json", exclude_defaults=True)
            payload.update(install_count=installs, average_rating=average, rating_count=votes)
            rows.append(dict(
                is_update=is_update, authors=f",{','.join(names)},",
                id=len(rows) + 1, name=name, author=author, repo=repo, repo_url=plugin.repo_url or "",
                search_text=f"{name} {plugin.plugin_desc or ''} {key} {author} {plugin.plugin_label or ''}".casefold(),
                labels=f",{','.join(tags)},",
                add_time=plugin.add_time or 0, installs=installs, rating=average,
                payload=payload,
            ))
        options.authors = list(authors)
        options.labels = list(labels)
        options.repos = sorted(repos, key=lambda value: value != "local://")
        await self._oper.replace(dict(
            id=1, scope=scope, revision=uuid4().hex, refreshed=time.time(),
            options=options.model_dump(mode="json", exclude_defaults=True),
        ), rows)
