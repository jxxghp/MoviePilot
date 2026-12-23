"""
通知模板管理用例的请求级依赖装配。
"""

from typing import cast

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.context import get_async_session, get_host_runtime
from app.api.dependencies.history import get_history_query_service
from app.api.dependencies.subscription import get_subscription_query_service
from app.application.history import HistoryQueryService
from app.application.messaging.message import AsyncMessageQueryRepository, MessageQueryService
from app.application.messaging.template.preview import NotificationTemplatePreviewService
from app.application.subscription.query import SubscriptionQueryService
from app.startup.composition.context import HostRuntime
from app.startup.composition.system import compose_notification_template_preview_service


def get_notification_template_preview_service(
    subscriptions: SubscriptionQueryService = Depends(get_subscription_query_service),
    history: HistoryQueryService = Depends(get_history_query_service),
) -> NotificationTemplatePreviewService:
    """
    复用业务查询端口，不在 API 或应用层构造具体数据库适配器。

    :param subscriptions: 既有订阅及订阅历史查询用例
    :param history: 既有下载及整理历史查询用例
    :return: 请求级通知模板预览和试发服务
    """
    return compose_notification_template_preview_service(subscriptions=subscriptions, history=history)


def get_message_query_service(
    db: AsyncSession = Depends(get_async_session),
    runtime: HostRuntime = Depends(get_host_runtime),
) -> MessageQueryService:
    """
    组装消息历史异步查询服务。
    """
    return MessageQueryService(
        repository=cast(AsyncMessageQueryRepository, runtime.messaging.repository(db)),
    )
