"""
汇总并注册应用的 API 路由。
"""

from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from starlette._utils import get_route_path
from starlette.datastructures import URLPath
from starlette.routing import Match, NoMatchFound
from starlette.types import Scope


def _include_prefixed_router(
    app: FastAPI,
    router: APIRouter,
    prefix: str,
    tags: tuple[str, ...] = (),
) -> None:
    """
    注册宿主的字面前缀路由组，避免无关请求触发 FastAPI 有效路由和依赖树构造。

    FastAPI 0.141 在首次匹配每个 include_router 节点时装配整组路由。
    宿主注册的固定前缀可以在此之前筛选，以便只初始化实际访问的路由组。
    """
    app.include_router(router, prefix=prefix, tags=list(tags) if tags else None)
    included = app.routes[-1]
    context = getattr(included, "include_context", None)
    effective_prefix = getattr(context, "prefix", None)
    if (
        getattr(included, "original_router", None) is not router
        or not isinstance(effective_prefix, str)
        or not effective_prefix
        or "{" in effective_prefix
    ):
        return

    prefix_with_slash = effective_prefix + "/"
    original_matches = included.matches
    original_url_path_for = included.url_path_for

    def matches(scope: Scope) -> tuple[Match, Scope]:
        """
        按 Starlette 的 root_path 语义筛选完整路径段，匹配及方法校验仍交给原路由。
        """
        if scope["type"] not in ("http", "websocket"):
            return original_matches(scope)
        path = get_route_path(scope)
        if path != effective_prefix and not path.startswith(prefix_with_slash):
            return Match.NONE, {}
        return original_matches(scope)

    def url_path_for(name: str, /, **path_params: Any) -> URLPath:
        """
        反向查找只跳过确认没有同名 API 路由的组；包含嵌套路由时沿用原查找。
        """
        routes = router.routes
        if all(isinstance(route, APIRoute) for route in routes) and not any(
            getattr(route, "name", None) == name for route in routes
        ):
            raise NoMatchFound(name, path_params)
        return original_url_path_for(name, **path_params)

    # 仅作用于本次注册的宿主节点，OpenAPI 遍历及其他 include_router 调用保留原行为。
    setattr(included, "matches", matches)
    setattr(included, "url_path_for", url_path_for)


def init_routers(app: FastAPI, api_prefix: str = "/api/v1") -> None:
    """
    初始化路由

    :param app: 需要挂载路由的 FastAPI 应用
    :param api_prefix: v1 API 根路径，由启动组合根传入
    """
    from app.api.response import share_effective_error_response_fields
    from app.api.routers import API_V1_ROUTER_SPECS
    from app.api.servarr import arr_router
    from app.api.servcookie import cookie_router
    share_effective_error_response_fields()
    # 直接聚合端点路由，避免先构建兼容路由器再克隆到最终应用。
    for spec in API_V1_ROUTER_SPECS:
        _include_prefixed_router(
            app,
            spec.router,
            prefix=f"{api_prefix}{spec.prefix}",
            tags=spec.tags,
        )
    # Radarr、Sonarr路由
    _include_prefixed_router(app, arr_router, prefix="/api/v3")
    # CookieCloud路由
    _include_prefixed_router(app, cookie_router, prefix="/cookiecloud")
