"""
媒体服务器用户收藏的应用层端口、不可变记录模型与用例服务。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Optional, Protocol

from app.application.security.user import UserSnapshot


@dataclass(frozen=True, slots=True)
class MediaServerFavoriteRecord:
    """
    单条媒体服务器收藏记录的应用层快照，不绑定数据库会话生命周期。

    :param user_id: 当前用户主键
    :param owner: 用户不可变身份标识
    :param server: 媒体服务器配置名称
    :param item_id: 媒体服务器条目标识
    :param title: 条目标题快照
    :param created_at: 收藏时间（UTC Unix 秒）
    :param server_type: 媒体服务器类型标识
    :param item_type: 条目维度
    :param media_type: 统一业务媒体类型
    :param year: 发行或首播年份快照
    :param link: 可选外部跳转地址快照
    :param use_cookies: 图片代理访问是否需要 Cookie
    """

    user_id: int
    owner: str
    server: str
    item_id: str
    title: str
    created_at: float
    server_type: Optional[str] = None
    item_type: Optional[str] = None
    media_type: Optional[str] = None
    year: Optional[str] = None
    link: Optional[str] = None
    use_cookies: Optional[bool] = False


class MediaServerFavoriteUnitOfWork(Protocol):
    """
    媒体服务器收藏单次短事务的持久化端口。
    """

    def get_user(self, user_id: int) -> Optional[UserSnapshot]:
        """
        按主键读取当前用户快照。

        :param user_id: 用户主键
        :return: 用户快照；不存在时返回 None
        """
        ...

    def is_favorite(self, owner: str, server: str, item_id: str) -> bool:
        """
        判断指定用户是否已收藏目标条目。

        :param owner: 用户不可变身份标识
        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 已收藏返回 True
        """
        ...

    def list_favorites(
        self,
        owner: str,
        *,
        server: Optional[str] = None,
        offset: int = 0,
        limit: int = 20,
    ) -> list[MediaServerFavoriteRecord]:
        """
        按收藏时间倒序分页读取指定用户的收藏记录。

        :param owner: 用户不可变身份标识
        :param server: 可选媒体服务器配置名称过滤
        :param offset: 零基偏移量
        :param limit: 返回上限
        :return: 收藏快照列表
        """
        ...

    def save_favorite(self, record: MediaServerFavoriteRecord) -> None:
        """
        在当前事务内新增或更新收藏记录。

        :param record: 待保存的收藏快照
        """
        ...

    def list_favorite_keys(
        self,
        owner: str,
        *,
        server: Optional[str] = None,
    ) -> set[tuple[str, str]]:
        """
        批量读取指定用户已收藏的 `(server, item_id)` 键集合。

        :param owner: 用户不可变身份标识
        :param server: 可选媒体服务器配置名称过滤
        :return: 已收藏条目的 `(server, item_id)` 集合
        """
        ...

    def delete_item_favorites(self, server: str, item_id: str) -> int:
        """
        在当前事务内移除指定媒体条目在所有用户下的收藏记录。

        :param server: 媒体服务器配置名称
        :param item_id: 已删除的媒体条目标识
        :return: 删除的收藏记录数
        """
        ...

    def delete_favorite(self, owner: str, server: str, item_id: str) -> bool:
        """
        在当前事务内移除收藏记录。

        :param owner: 用户不可变身份标识
        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 实际删除时返回 True
        """
        ...

    def commit(self) -> None:
        """
        提交当前事务变更。
        """
        ...


MediaServerFavoriteScopeFactory = Callable[[], AbstractContextManager[MediaServerFavoriteUnitOfWork]]


class MediaServerFavoriteError(Exception):
    """
    收藏用例层可安全返回给 HTTP 边界的业务异常。
    """

    def __init__(self, status: int, message: str) -> None:
        """
        保存 HTTP 状态码与面向用户的中文错误信息。

        :param status: 建议返回的 HTTP 状态码
        :param message: 中文错误提示
        """
        super().__init__(message)
        self.status = status


class MediaServerFavoriteService:
    """
    管理当前登录用户的媒体服务器条目收藏状态与收藏列表。
    """

    def __init__(
        self,
        scope_factory: MediaServerFavoriteScopeFactory,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """
        注入短事务工厂和时钟来源。

        :param scope_factory: 创建独占短事务上下文的工厂
        :param clock: 返回 UTC Unix 秒的时钟函数
        """
        self._scope_factory = scope_factory
        self._clock = clock

    @staticmethod
    def _require_owner(uow: MediaServerFavoriteUnitOfWork, user_id: Optional[int]) -> tuple[int, str]:
        """
        核验当前用户仍存在并提取不可变身份标识。

        :param uow: 当前短事务端口
        :param user_id: 令牌中的用户主键
        :return: `(user_id, owner)` 二元组
        :raises MediaServerFavoriteError: 未登录或用户已失效时抛出 401
        """
        if not user_id:
            raise MediaServerFavoriteError(401, "当前登录身份缺少用户标识")
        user = uow.get_user(user_id)
        if user is None or not user.is_active:
            raise MediaServerFavoriteError(401, "当前用户不存在或已停用")
        owner = user.notification_identity
        if not owner:
            raise MediaServerFavoriteError(500, "用户身份标识异常")
        return user.id, owner

    def is_favorite(self, user_id: Optional[int], server: str, item_id: str) -> bool:
        """
        查询当前用户是否已收藏指定媒体服务器条目。

        :param user_id: 令牌中的用户主键
        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :return: 已收藏返回 True
        """
        with self._scope_factory() as uow:
            _, owner = self._require_owner(uow, user_id)
            return uow.is_favorite(owner, server, item_id)

    def list_favorites(
        self,
        user_id: Optional[int],
        *,
        server: Optional[str] = None,
        page: int = 1,
        count: int = 20,
    ) -> list[MediaServerFavoriteRecord]:
        """
        按收藏时间倒序分页读取当前用户的收藏记录。

        :param user_id: 令牌中的用户主键
        :param server: 可选媒体服务器配置名称过滤
        :param page: 1 基页码
        :param count: 每页数量
        :return: 当前页收藏快照列表
        """
        safe_page = max(1, page)
        safe_count = max(1, min(count, 100))
        offset = (safe_page - 1) * safe_count
        with self._scope_factory() as uow:
            _, owner = self._require_owner(uow, user_id)
            return uow.list_favorites(owner, server=server, offset=offset, limit=safe_count)

    def list_favorite_keys(
        self,
        user_id: Optional[int],
        *,
        server: Optional[str] = None,
    ) -> set[tuple[str, str]]:
        """
        读取当前登录用户已收藏的 `(server, item_id)` 集合，用于为卡片列表批量回填收藏状态。

        :param user_id: 令牌中的用户主键
        :param server: 可选媒体服务器配置名称过滤
        :return: `(server, item_id)` 集合
        """
        with self._scope_factory() as uow:
            _, owner = self._require_owner(uow, user_id)
            return uow.list_favorite_keys(owner, server=server)

    def remove_item_favorites(self, server: str, item_id: str) -> int:
        """
        在媒体服务器条目被删除后清理所有用户指向该条目的失效收藏记录。

        :param server: 媒体服务器配置名称
        :param item_id: 已删除的媒体服务器条目标识
        :return: 实际清理的收藏记录数
        """
        with self._scope_factory() as uow:
            removed = uow.delete_item_favorites(server, item_id)
            uow.commit()
            return removed

    def set_favorite(
        self,
        user_id: Optional[int],
        *,
        server: str,
        item_id: str,
        favorite: bool,
        title: Optional[str] = None,
        server_type: Optional[str] = None,
        item_type: Optional[str] = None,
        media_type: Optional[str] = None,
        year: Optional[str] = None,
        link: Optional[str] = None,
        use_cookies: Optional[bool] = None,
    ) -> bool:
        """
        设置当前用户对指定媒体服务器条目的收藏状态。

        :param user_id: 令牌中的用户主键
        :param server: 媒体服务器配置名称
        :param item_id: 媒体服务器条目标识
        :param favorite: True 收藏，False 取消收藏
        :param title: 收藏时保存的标题快照
        :param server_type: 媒体服务器类型标识
        :param item_type: 条目维度
        :param media_type: 统一业务媒体类型
        :param year: 发行或首播年份快照
        :param link: 可选外部跳转地址快照
        :param use_cookies: 图片代理访问是否需要 Cookie
        :return: 目标收藏状态
        """
        with self._scope_factory() as uow:
            resolved_user_id, owner = self._require_owner(uow, user_id)
            if favorite:
                record = MediaServerFavoriteRecord(
                    user_id=resolved_user_id,
                    owner=owner,
                    server=server,
                    item_id=item_id,
                    title=(title or item_id).strip()[:500] or item_id,
                    created_at=float(self._clock()),
                    server_type=server_type,
                    item_type=item_type,
                    media_type=media_type,
                    year=year,
                    link=link,
                    use_cookies=bool(use_cookies) if use_cookies is not None else False,
                )
                uow.save_favorite(record)
            else:
                uow.delete_favorite(owner, server, item_id)
            uow.commit()
            return favorite
