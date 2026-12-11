"""
通知模板预览使用的渠道正文与协议编码接口。
"""

from typing import Any, Protocol

from app.schemas.message import Message


class TemplateChannelFormatPort(Protocol):
    """
    复用正式渠道的无发送格式处理，应用用例不依赖具体协议实现。
    """

    def rich_payload(self, message: Message) -> tuple[str | None, str, str | None]:
        """
        一次选择富文本源文、协议格式与可读纯文本回退。

        :param message: 已完成模板处理的消息，身份和投递绑定只读
        :return: 富文本源文、``markdown``／``html`` 格式和可选纯文本回退
        :raises ValueError: HTML 不符合渠道白名单
        """
        ...

    def encode(self, source: str, rich_message_format: str) -> list[dict[str, Any]]:
        """
        完成与正式发送相同的格式转换和分段，不请求平台。

        :param source: 已选定的完整富文本源文
        :param rich_message_format: 源文格式，允许 ``markdown`` 或 ``html``
        :return: 可发送的协议分段，仅用于校验和预览
        :raises ValueError: 源文或格式不符合渠道合同
        """
        ...
