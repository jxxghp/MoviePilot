"""
年度报告 API 的应用服务依赖装配。
"""

from typing import cast

from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.context import get_async_session, get_host_runtime
from app.application.annual_report.contracts import AsyncAnnualReportRepository
from app.application.annual_report.service import AnnualReportService
from app.startup.composition.context import HostRuntime


def get_annual_report_service(
    db: AsyncSession = Depends(get_async_session),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> AnnualReportService:
    """
    为当前请求组装年度报告只读聚合服务。

    :param db: 当前请求持有的异步数据库会话
    :param runtime: 启动阶段装配的宿主运行时
    :return: 年度报告应用服务实例
    """
    factory = runtime.history.annual_report_repository
    if factory is None:
        raise HTTPException(status_code=503, detail="年度报告服务尚未初始化")
    return AnnualReportService(
        repository=cast(
            AsyncAnnualReportRepository,
            factory(db),
        )
    )
