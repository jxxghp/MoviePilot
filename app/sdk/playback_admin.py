"""播放策略管理端的最小身份依赖，仅向本地超级管理员提供可管理成员。"""

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Response

from app.api.dependencies.auth import get_current_active_superuser_async, get_user_service
from app.api.principal import ApiPrincipal
from app.application.security.user import UserService

__all__ = ["PlaybackAdmin", "require_playback_admin"]


@dataclass(frozen=True, slots=True)
class PlaybackAdmin:
    """
    管理员身份和当前可授权的本地成员，不包含目录、凭证或 ORM 对象。

    :param actor: 当前管理员主键
    :param members: 有效普通成员主键到显示名称的映射
    """

    actor: int
    members: dict[int, str]


async def require_playback_admin(
    response: Response,
    admin: ApiPrincipal = Depends(get_current_active_superuser_async),
    service: UserService = Depends(get_user_service),
) -> PlaybackAdmin:
    """重读管理员身份，拒绝代理凭据，沿用分库设置的成员范围。"""
    if getattr(admin, "authorization_id", None) or not admin.is_superuser:
        raise HTTPException(403, "请使用管理员账号")
    response.headers["Cache-Control"] = "private, no-store"
    members = {
        user.id: user.name
        for user in await service.list()
        if user.is_active and user.account_type == "local" and not user.is_superuser
    }
    return PlaybackAdmin(admin.id, members)
