"""
构建 ASGI 应用并装配接口与启动生命周期。
"""

import json
from typing import Any, Awaitable, Callable, cast

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.types import ExceptionHandler

from app.adapters.observability.otel import build_observation_port
from app.adapters.web.clientctx import ClientContextMiddleware
from app.adapters.web.correlation import CorrelationIdMiddleware
from app.adapters.web.docs import install_api_docs_routes
from app.adapters.web.health import install_health_routes
from app.adapters.web.metrics import HttpMetricsMiddleware
from app.adapters.web.plugin.routes import FastAPIDynamicRouteRegistry
from app.adapters.web.security.access import (
    configure_token_codec,
    verify_apikey,
    verify_token,
)
from app.api.response import ResponseAPIRoute
from app.application.outbox import PostCommitEffectError
from app.application.plugin.routes import configure_plugin_routes
from app.application.plugin.runtime import get_plugin_manager
from app.application.security.token import create_access_token, decode_access_token
from app.runtime.correlation import get_correlation_id
from app.runtime.localization import LocaleHelper
from app.runtime.log import configure_correlation_id_provider, logger
from app.runtime.loop import main_loop_registry
from app.runtime.observability import configure_observation
from app.runtime.settings import get_runtime_setting
from app.runtime.version import get_app_version
from app.schemas.exception import (
    PersistenceUnavailableError,
)
from app.schemas.response import Response as ApiResponse
from app.schemas.response import ValidationIssue
from app.startup.lifecycle import lifespan


def _get_http_exception_message(detail: Any) -> str:
    """
    将 HTTPException 的 detail 转换为统一消息文本。
    """
    if isinstance(detail, str) and detail:
        return detail
    if detail is None:
        return "请求失败"
    try:
        return json.dumps(detail, ensure_ascii=False)
    except TypeError:
        return str(detail)


def _localize_exception_message(request: Request, message: str) -> str:
    """
    直接按异常所属请求的语言翻译消息，避免中间件上下文已被恢复。
    """
    return LocaleHelper.translate_text(
        message,
        locale=LocaleHelper.get_locale_from_request(request),
    )


async def localized_http_exception_handler(
        request: Request,
        exc: HTTPException,
) -> JSONResponse:
    """
    将 HTTPException 响应统一封装为 Response 结构并隐藏内部实现细节。

    :param request: 当前 HTTP 请求
    :param exc: FastAPI HTTP 异常
    :return: 统一 JSON 错误响应
    """
    from app.runtime.errors import public_error_message

    message = _localize_exception_message(
        request,
        public_error_message(_get_http_exception_message(exc.detail)),
    )
    path = getattr(getattr(request, "url", None), "path", "")
    if path.rstrip("/") == f"{get_runtime_setting('API_V1_STR')}/mcp":
        # MCP 根路径沿用 v3 的 JSON-RPC 认证错误，密钥管理子路径使用 REST 响应。
        error_codes = {400: -32600, 401: -32001, 403: -32001, 404: -32601, 409: -32009}
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": error_codes.get(exc.status_code, -32000), "message": message},
            },
            headers=exc.headers,
        )
    return JSONResponse(
        status_code=exc.status_code,
        content=ApiResponse[None](success=False, message=message).model_dump(mode="json"),
        headers=exc.headers,
    )


async def persistence_unavailable_handler(
        request: Request,
        _exc: PersistenceUnavailableError,
) -> JSONResponse:
    """
    将持久化能力暂不可用映射为可重试的 503 响应。
    """
    return await localized_http_exception_handler(
        request,
        HTTPException(
            status_code=503,
            detail="服务当前繁忙，请稍后重试",
            headers={"Retry-After": "1"},
        ),
    )


async def localized_validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
) -> JSONResponse:
    """
    将请求参数校验错误转换为统一响应并保留结构化错误数据。

    :param request: 当前 HTTP 请求
    :param exc: FastAPI 请求参数校验异常
    :return: 统一 JSON 错误响应
    """

    errors = [
        ValidationIssue(
            location=list(error.get("loc", ())),
            message=str(error.get("msg") or "请求参数错误"),
            error_type=str(error.get("type") or "validation_error"),
        )
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content=ApiResponse[list[ValidationIssue]](
            success=False,
            message=_localize_exception_message(request, "请求参数不正确"),
            data=errors,
        ).model_dump(mode="json"),
    )


async def localized_unhandled_exception_handler(
        request: Request,
        exc: Exception,
) -> JSONResponse:
    """
    将未捕获异常隐藏为统一的服务器错误响应，避免泄露内部细节。

    :param request: 当前 HTTP 请求
    :param exc: 未捕获异常
    :return: 统一 JSON 错误响应
    """
    logger.error(
        f"API 请求发生未捕获异常: {exc}",
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    message = (
        str(exc)
        if isinstance(exc, PostCommitEffectError)
        else "未知错误"
    )
    return JSONResponse(
        status_code=500,
        content=ApiResponse[None](
            success=False,
            message=_localize_exception_message(request, message),
        ).model_dump(mode="json"),
    )


def resolve_cors_policy(allowed_hosts: Any) -> tuple[list[str], bool]:
    """
    把 ALLOWED_HOSTS 解析为 CORS 的允许来源与凭据开关。

    通配来源不得与 allow_credentials 并用：Starlette 在两者同时成立时会把任意
    请求 Origin 原样回显并声明允许携带凭据，等于对所有站点开放带 Cookie 的跨域
    访问。只有显式列出来源时才允许携带凭据。
    """
    origins = [str(item).strip() for item in (allowed_hosts or ["*"]) if str(item).strip()]
    if not origins or "*" in origins:
        return ["*"], False
    return origins, True


def create_app() -> FastAPI:
    """
    创建并配置 FastAPI 应用实例。
    """
    configure_correlation_id_provider(get_correlation_id)
    configure_observation(build_observation_port())
    openapi_path = f"{get_runtime_setting('API_V1_STR')}/openapi.json"
    # 自带文档路由只能在创建时开关；改由 install_api_docs_routes 按 API_DOCS_ENABLE 逐请求判断
    _app = FastAPI(
        title=get_runtime_setting('PROJECT_NAME'),
        version=get_app_version(),
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan
    )

    _app.add_exception_handler(HTTPException, cast(ExceptionHandler, localized_http_exception_handler))
    _app.add_exception_handler(
        PersistenceUnavailableError,
        cast(ExceptionHandler, persistence_unavailable_handler),
    )
    _app.add_exception_handler(
        RequestValidationError,
        cast(ExceptionHandler, localized_validation_exception_handler),
    )
    _app.add_exception_handler(Exception, localized_unhandled_exception_handler)
    # 主程序静态路由统一使用 ResponseAPIRoute；动态插件注册时会显式覆盖为原生 APIRoute。
    _app.router.route_class = ResponseAPIRoute
    # 编排器探针使用原生 APIRoute 和最小响应，不进入业务响应包络或版本前缀。
    install_health_routes(_app)
    install_api_docs_routes(
        _app,
        openapi_path=openapi_path,
        enabled=lambda: bool(get_runtime_setting("API_DOCS_ENABLE")),
    )

    # 配置 CORS 中间件；通配来源时不允许携带凭据
    allow_origins, allow_credentials = resolve_cors_policy(get_runtime_setting('ALLOWED_HOSTS'))
    _app.add_middleware(
        CORSMiddleware,  # noqa
        allow_origins=allow_origins,
        allow_credentials=allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "X-Total-Count",
            "X-Result-Count",
            "X-Page",
            "X-Page-Size",
        ],
    )
    _app.add_middleware(CorrelationIdMiddleware)
    _app.add_middleware(ClientContextMiddleware)
    _app.add_middleware(HttpMetricsMiddleware)

    @_app.middleware("http")
    async def locale_context_middleware(
            request: Request,
            call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """
        为每个请求设置后端多语言上下文。
        """
        token = LocaleHelper.set_current_locale(
            LocaleHelper.get_locale_from_request(request)
        )
        try:
            return await call_next(request)
        finally:
            LocaleHelper.reset_current_locale(token)

    # HTTP 适配器只持有令牌编解码端口，具体实现由组合根在创建应用时连接。
    configure_token_codec(create_access_token, decode_access_token)

    # 向 application 层插件路由服务注入应用实例，插件 API 的动态注册/移除
    # 统一经服务完成，避免 api.endpoints 反向依赖本模块。
    configure_plugin_routes(FastAPIDynamicRouteRegistry(
        app=_app,
        plugin_ids=lambda: get_plugin_manager().get_running_plugin_ids(),
        plugin_apis=lambda plugin_id: get_plugin_manager().get_plugin_apis(plugin_id),
        verify_token=verify_token,
        verify_apikey=verify_apikey,
        prefix=f"{get_runtime_setting('API_V1_STR')}/plugin",
        log=logger,
        event_loop=lambda: main_loop_registry.current,
    ))

    return _app


# 创建 FastAPI 应用实例；所有组合根装配副作用都在 create_app() 内部完成
app = create_app()
