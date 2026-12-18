"""
Swagger UI、ReDoc 与 OpenAPI 文档路由，按运行时开关逐请求决定是否开放。

FastAPI 自带的文档路由只能在创建应用时开启或关闭；这里始终注册路由、每次请求读取开关，
修改设置后无需重启。文档生成后缓存已序列化的响应，关闭后的首个文档请求会释放该缓存。
"""

from collections.abc import Callable
from threading import Lock

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.routing import APIRoute

DOCS_PATH = "/docs"
DOCS_OAUTH2_REDIRECT_PATH = "/docs/oauth2-redirect"
REDOC_PATH = "/redoc"


class _OpenAPIDocument:
    """
    缓存当前路由表的 OpenAPI 响应字节，对并发的首次生成只执行一次。
    """

    def __init__(self, app: FastAPI) -> None:
        """
        绑定单个应用及其文档生命周期。
        """
        self._app = app
        self._lock = Lock()
        self._build_lock = Lock()
        self._generation = 0
        self._cached: tuple[int, bytes] | None = None

    def invalidate(self) -> None:
        """
        即时废弃文档缓存，避免事件循环等待正在生成文档的线程。
        """
        with self._lock:
            self._generation += 1
            self._cached = None
            self._app.openapi_schema = None

    def body(self) -> bytes:
        """
        返回原 JSON 响应字节，生成后归还 FastAPI 的解析对象树。

        在生成期间改动路由或关闭文档时，本次已在途的响应仍可返回，
        下一次请求按新的路由表重新生成。
        """
        with self._build_lock:
            version = self._app.router._get_routes_version()  # pylint: disable=protected-access
            with self._lock:
                generation, cached = self._generation, self._cached
                if cached is not None and cached[0] == version:
                    return cached[1]
            try:
                encoded = bytes(JSONResponse(self._app.openapi()).body)
            finally:
                self._app.openapi_schema = None
            with self._lock:
                if self._generation == generation:
                    self._cached = version, encoded
            return encoded


def invalidate_openapi(app: FastAPI) -> None:
    """
    让应用的 OpenAPI 字节投影及 FastAPI 缓存从下次请求起重新生成。
    """
    document = getattr(getattr(app, "state", None), "moviepilot_openapi_document", None)
    if document is not None:
        document.invalidate()
    else:
        app.openapi_schema = None


def install_api_docs_routes(
    app: FastAPI,
    *,
    openapi_path: str,
    enabled: Callable[[], bool],
) -> None:
    """
    注册文档路由；创建应用时需关闭 FastAPI 自带的同名路由。

    :param app: 需要挂载文档的 FastAPI 应用
    :param openapi_path: OpenAPI JSON 的路径，不含反向代理的 root_path
    :param enabled: 每次请求调用，返回当前是否开放文档
    """

    document = _OpenAPIDocument(app)
    app.state.moviepilot_openapi_document = document

    def ensure_enabled() -> None:
        """
        未开放时返回 404，并释放开放期间缓存的文档。
        """
        if enabled():
            return
        document.invalidate()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    def root_path(request: Request) -> str:
        """
        与 FastAPI 自带文档一致，文档页引用的地址带上反向代理前缀。
        """
        return str(request.scope.get("root_path", "")).rstrip("/")

    def openapi(_: Request) -> Response:
        """
        返回 OpenAPI 文档；首次生成约需数秒 CPU，同步端点由 FastAPI 放进线程池，不阻塞事件循环。
        """
        ensure_enabled()
        return Response(content=document.body(), media_type="application/json")

    async def swagger_ui(request: Request) -> HTMLResponse:
        """
        返回 Swagger UI 页面。
        """
        ensure_enabled()
        prefix = root_path(request)
        return get_swagger_ui_html(
            openapi_url=f"{prefix}{openapi_path}",
            title=f"{app.title} - Swagger UI",
            oauth2_redirect_url=f"{prefix}{DOCS_OAUTH2_REDIRECT_PATH}",
            init_oauth=app.swagger_ui_init_oauth,
            swagger_ui_parameters=app.swagger_ui_parameters,
        )

    async def swagger_ui_redirect(_: Request) -> HTMLResponse:
        """
        返回 Swagger UI 的 OAuth2 回调页面。
        """
        ensure_enabled()
        return get_swagger_ui_oauth2_redirect_html()

    async def redoc(request: Request) -> HTMLResponse:
        """
        返回 ReDoc 页面。
        """
        ensure_enabled()
        return get_redoc_html(
            openapi_url=f"{root_path(request)}{openapi_path}",
            title=f"{app.title} - ReDoc",
        )

    for path, endpoint, response_class in (
        (openapi_path, openapi, JSONResponse),
        (DOCS_PATH, swagger_ui, HTMLResponse),
        (DOCS_OAUTH2_REDIRECT_PATH, swagger_ui_redirect, HTMLResponse),
        (REDOC_PATH, redoc, HTMLResponse),
    ):
        app.router.add_api_route(
            path,
            endpoint,
            methods=["GET"],
            response_class=response_class,
            include_in_schema=False,
            route_class_override=APIRoute,
        )
