"""
插件发送结构化通知和声明通知类型使用的数据类型。
"""

from app.schemas.message import (
    NotificationBlock,
    NotificationContent,
    NotificationField,
    NotificationLink,
    PluginNotificationSample,
    PluginNotificationType,
)
from app.schemas.types import ContentType

__all__ = [
    "ContentType",
    "NotificationBlock",
    "NotificationContent",
    "NotificationField",
    "NotificationLink",
    "PluginNotificationSample",
    "PluginNotificationType",
]
