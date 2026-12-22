"""
MoviePilot 2026 年度报告只读 API 端点。
"""

from fastapi import Depends, HTTPException, Query

from app.api.dependencies.annual_report import get_annual_report_service
from app.api.dependencies.auth import get_current_active_superuser_async
from app.api.principal import ApiPrincipal
from app.api.response import ResponseAPIRouter
from app.application.annual_report.service import (
    ANNUAL_REPORT_YEAR,
    AnnualReportService,
    AnnualReportYearError,
)
from app.schemas.annual_report import AnnualReportData
from app.schemas.response import Response as _SchemaResponse

router = ResponseAPIRouter()


@router.get(
    "",
    summary="查询年度自动化报告",
    response_model=_SchemaResponse[AnnualReportData],
)
async def get_annual_report(
    year: int = Query(default=ANNUAL_REPORT_YEAR, description="统计年份，当前支持 2026"),
    _: ApiPrincipal = Depends(get_current_active_superuser_async),
    service: AnnualReportService = Depends(get_annual_report_service),
) -> _SchemaResponse[AnnualReportData]:
    """
    返回指定年份的脱敏年度自动化报告，仅对超级管理员开放。

    :param year: 请求的统计年份
    :param _: 已校验的超级管理员身份
    :param service: 请求级年度报告应用服务
    :return: 包装在统一响应壳中的年度报告数据
    """
    try:
        data = await service.build_report(year=year)
    except AnnualReportYearError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return _SchemaResponse(success=True, data=data)
