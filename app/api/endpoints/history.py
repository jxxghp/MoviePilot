"""
提供下载与整理历史查询、清理确认和整理恢复接口。
"""

from typing import Any, List, Literal, Optional

from fastapi import Depends, HTTPException, Response

from app.api.dependencies.auth import (
    get_current_active_superuser,
    require_operation_token,
    require_web_operation,
    require_web_operation_async,
)
from app.api.dependencies.history import (
    get_download_history_mutation_command,
    get_history_query_service,
    get_transfer_execution_repository,
    get_transfer_history_mutation_command,
    get_transfer_registration_command,
)
from app.api.response import (
    COLLECTION_TOTAL_HEADER,
    COLLECTION_TOTAL_OPENAPI_KEY,
    PositiveCountParam,
    PositivePageParam,
    ResponseAPIRouter,
)
from app.application.history import (
    DownloadHistoryMutationCommand,
    HistoryQueryService,
    TransferHistoryMutationCommand,
)
from app.application.history.registration import (
    RegistrationActor,
    RegistrationConflictError,
    RegistrationValidationError,
    TransferRegistrationCommand,
)
from app.application.transfer.execution import (
    TransferExecutionRepository,
)
from app.application.transfer.recovery import TransferRecoveryCommand
from app.schemas.history import DownloadHistory as _SchemaDownloadHistory
from app.schemas.history import TransferHistory as _SchemaTransferHistory
from app.schemas.history import TransferHistoryDeleteResult as _SchemaTransferHistoryDeleteResult
from app.schemas.history import TransferHistoryDiscardResult as _SchemaTransferHistoryDiscardResult
from app.schemas.history import TransferHistoryPage as _SchemaTransferHistoryPage
from app.schemas.history import TransferHistoryRegisterRequest as _SchemaTransferHistoryRegisterRequest
from app.schemas.history import TransferHistoryRegisterResult as _SchemaTransferHistoryRegisterResult
from app.schemas.response import Response as _SchemaResponse
from app.schemas.token import TokenPayload as _SchemaTokenPayload

router = ResponseAPIRouter()


def _resolve_download_history_filters(token: _SchemaTokenPayload) -> dict[str, Optional[str]]:
    """
    复核实时权限，生成渠道不可变归属或网页登录用户名的下载历史查询条件。

    :param token: 已校验的访问令牌载荷
    :return: 已授权的查询条件；管理员及网页下载管理用户允许全局查询
    """
    if token.super_user:
        return {"username": None}
    if token.sub is not None:
        from app.application.security.user import get_configured_user_id_lookup
        from app.domain.authorization import has_web_permission

        web_user = get_configured_user_id_lookup()(int(token.sub))
        if web_user is None or not web_user.is_active:
            raise HTTPException(status_code=401, detail="用户未激活")
        if web_user.is_superuser or has_web_permission(False, web_user.permissions, "manage", "manage.downloading"):
            return {"username": None}
        if has_web_permission(False, web_user.permissions, "search", "search.resource") or has_web_permission(
            False, web_user.permissions, "subscribe"
        ):
            return {"username": web_user.name}
        raise HTTPException(status_code=403, detail="用户权限不足")
    if token.username:
        return {"username": token.username}
    raise HTTPException(status_code=403, detail="用户权限不足")


@router.get(
    "/download",
    summary="查询下载历史记录",
    response_model=List[_SchemaDownloadHistory],
    openapi_extra={COLLECTION_TOTAL_OPENAPI_KEY: True},
)
async def download_history(
    response: Response,
    page: PositivePageParam = 1,
    count: PositiveCountParam = 30,
    query: HistoryQueryService = Depends(get_history_query_service),
    _: _SchemaTokenPayload = Depends(require_operation_token("download.history.list")),
) -> Any:
    """
    按下载时间倒序分页查询下载历史记录，并通过响应头写入精确总数。

    :param response: 由 FastAPI 注入的响应对象，用于设置集合总数响应头
    :param page: 页码，从 1 开始，最小为 1；直接调用传入 None 时默认第 1 页
    :param count: 每页最多返回条数，最小为 1；直接调用传入 None 时默认 30 条
    :param query: 下载与整理历史查询服务
    :param _: 已验证的访问令牌载荷
    :return: 当前分页窗口内的下载历史记录列表
    """
    page = page if page is not None else 1
    count = count if count is not None else 30
    if isinstance(_, _SchemaTokenPayload) and not _.super_user:
        from app.runtime.execution import run_in_threadpool

        filters = await run_in_threadpool(_resolve_download_history_filters, _)
        results = await query.list_download(page=page, count=count, **filters)
        if response is not None:
            response.headers[COLLECTION_TOTAL_HEADER] = str(await query.count_download(**filters))
        return results
    results = await query.list_download(page=page, count=count)
    if response is not None:
        response.headers[COLLECTION_TOTAL_HEADER] = str(await query.count_download())
    return results


@router.delete(
    "/download",
    summary="删除下载历史记录",
    response_model=_SchemaResponse[None],
)
def delete_download_history(
    history_in: _SchemaDownloadHistory,
    command: DownloadHistoryMutationCommand = Depends(get_download_history_mutation_command),
    _: Any = Depends(require_web_operation("download.history.delete")),
) -> Any:
    """
    删除下载历史记录
    """
    result = command.delete(history_in.id)
    return _SchemaResponse(success=result.success, message=result.message)


@router.get(
    "/transfer",
    summary="查询整理记录",
    response_model=_SchemaResponse[_SchemaTransferHistoryPage],
)
async def transfer_history(
    title: Optional[str] = None,
    page: PositivePageParam = 1,
    count: PositiveCountParam = 30,
    status: Optional[bool] = None,
    origin: Optional[Literal["external"]] = None,
    query: HistoryQueryService = Depends(get_history_query_service),
    _: object = Depends(require_web_operation_async("transfer.history")),
) -> Any:
    """
    按条件分页查询整理记录，title 支持通配符 * 和 ?（如 *.mkv、*2024*）。

    :param title: 可选标题或路径匹配条件，支持通配符与分词模糊检索
    :param page: 页码，从 1 开始，最小为 1；直接调用传入 None 时默认第 1 页
    :param count: 每页最多返回条数，最小为 1；直接调用传入 None 时默认 30 条
    :param status: 可选整理成功状态筛选，None 表示不限制
    :param origin: 可选来源筛选，external 仅返回外部登记历史
    :param query: 下载与整理历史查询服务
    :param _: 具备整理历史权限的当前用户
    :return: 包含当前页整理记录与精确总数的统一响应
    """
    page = page if page is not None else 1
    count = count if count is not None else 30
    if origin is None:
        result = await query.list_transfer(title=title, page=page, count=count, status=status)
    else:
        result = await query.list_transfer(
            title=title,
            page=page,
            count=count,
            status=status,
            origin=origin,
        )
    return _SchemaResponse(success=True, data=result)


@router.post(
    "/transfer",
    summary="登记已完成的外部整理",
    response_model=_SchemaResponse[_SchemaTransferHistoryRegisterResult],
)
def register_transfer_history(
    payload: _SchemaTransferHistoryRegisterRequest,
    command: TransferRegistrationCommand = Depends(get_transfer_registration_command),
    user: Any = Depends(get_current_active_superuser),
) -> Any:
    """
    管理员登记外部复制、硬链接或移动事实，只写历史，不操作文件、下载器或订阅。
    """
    try:
        result = command.execute(payload, RegistrationActor(id=user.id, name=user.name))
    except RegistrationConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except RegistrationValidationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return _SchemaResponse(
        success=True,
        data=_SchemaTransferHistoryRegisterResult(
            history=_SchemaTransferHistory.model_validate(result.history), created=result.created,
        ),
    )


def _clear_transfer_history(
    command: TransferHistoryMutationCommand,
) -> _SchemaResponse[None]:
    """
    执行旧整理历史清理，并统一构造兼容响应。
    """
    result = command.truncate()
    return _SchemaResponse(success=result.success, message=result.message)


@router.delete(
    "/transfer/all",
    summary="清空旧整理记录",
    response_model=_SchemaResponse[None],
)
def clear_transfer_history(
    command: TransferHistoryMutationCommand = Depends(get_transfer_history_mutation_command),
    _: object = Depends(get_current_active_superuser),
) -> Any:
    """
    清空没有持久任务回执的旧整理记录，不删除任何文件。
    """
    return _clear_transfer_history(command)


@router.delete(
    "/transfer",
    summary="删除整理记录",
    response_model=_SchemaResponse[_SchemaTransferHistoryDeleteResult],
)
def delete_transfer_history(
    history_in: _SchemaTransferHistory,
    deletesrc: Optional[bool] = False,
    deletedest: Optional[bool] = False,
    command: TransferHistoryMutationCommand = Depends(get_transfer_history_mutation_command),
    _: object = Depends(require_web_operation("transfer.history.delete")),
) -> Any:
    """
    删除整理记录。
    """
    result = command.delete(
        history_in.id,
        delete_source=bool(deletesrc),
        delete_destination=bool(deletedest),
    )
    return _SchemaResponse(
        success=result.success,
        message=result.message,
        data=result,
    )


# FastAPI 装饰器在当前 mypy 配置下无类型；数据仍由显式响应模型和命令契约约束。
@router.post(
    "/transfer/{history_id}/cleanup-resolved",
    summary="确认下载器清理已完成",
    response_model=_SchemaResponse[None],
)
def resolve_transfer_cleanup(
    history_id: int,
    command: TransferHistoryMutationCommand = Depends(get_transfer_history_mutation_command),
    _: object = Depends(require_web_operation("transfer.history.delete")),
) -> Any:
    """
    确认用户已在下载器中人工完成清理，并关闭该历史的清理失败提示。
    """
    result = command.resolve_cleanup(history_id)
    return _SchemaResponse(success=result.success, message=result.message)


async def _get_discard_transfer_history(
    history_id: int,
    query: HistoryQueryService = Depends(get_history_query_service),
) -> Optional[_SchemaTransferHistory]:
    """
    异步加载历史 DTO，随后由 FastAPI 工作线程执行同步原子清理。
    """
    return await query.get_transfer(history_id)


# FastAPI 装饰器在当前 mypy 配置下视为无类型，响应仍由具体 Pydantic 模型约束。
@router.post(
    "/transfer/{history_id}/discard-corrupt",
    summary="放弃损坏的整理任务",
    response_model=_SchemaResponse[_SchemaTransferHistoryDiscardResult],
)
def discard_corrupt_transfer_history(
    history_id: int,
    _: object = Depends(require_web_operation("transfer.history.delete")),
    history: Optional[_SchemaTransferHistory] = Depends(_get_discard_transfer_history),
    execution_repository: TransferExecutionRepository = Depends(get_transfer_execution_repository),
) -> Any:
    """
    清理无活动租约的损坏 durable 任务，保留历史供重新生成计划。
    """
    if not history:
        return _SchemaResponse(success=False, message="整理记录不存在")
    if not history.transfer_task_id:
        return _SchemaResponse(
            success=True, message="整理任务已清理",
            data=_SchemaTransferHistoryDiscardResult(history_id=history_id),
        )
    result = TransferRecoveryCommand(execution_repository).discard_corrupt_by_history(
        task_id=history.transfer_task_id,
        history_id=history_id,
    )
    return _SchemaResponse(
        success=result.discarded, message=result.message,
        data=_SchemaTransferHistoryDiscardResult(history_id=history_id),
    )


@router.get(
    "/empty/transfer",
    summary="清空整理记录",
    response_model=_SchemaResponse[None],
    include_in_schema=False,
    deprecated=True,
)
def empty_transfer_history(
    command: TransferHistoryMutationCommand = Depends(get_transfer_history_mutation_command),
    _: object = Depends(get_current_active_superuser),
) -> Any:
    """
    兼容旧客户端的清空入口；新调用应使用 DELETE /transfer/all。
    """
    return _clear_transfer_history(command)
