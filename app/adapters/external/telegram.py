"""
Telegram 正式通知与管理预览共用的无发送正文转换。

业务 Markdown 使用 ``telegramify_markdown`` 编码；自定义 HTML 按 Telegram
白名单校验后直接分段。正文、格式和纯文本回退由同一次选择确定。
"""

import html as html_lib
from typing import Any, Optional
from urllib.parse import quote

from telegramify_markdown import richify, split_rich

from app.adapters.external.html import split_telegram_rich_html
from app.domain.html import telegram_rich_html_plain_text, telegram_rich_html_with_plain_text
from app.schemas.message import Message
from app.schemas.types import NotificationChannel


def telegram_notification_rich_source(message: Message) -> tuple[Optional[str], str]:
    """
    选择 Telegram 富文本正文和协议格式，供分段及可选纯文本回退使用。

    结构化内容采用业务 Markdown，显式富文本采用消息声明的格式。系统详情入口
    随结构化内容或 HTML 附加，业务已提供的 Markdown 保持原文。

    :param message: 已完成内容处理的消息，不修改身份、正文或投递绑定
    :return: 可选富文本源文及 ``markdown``／``html`` 格式
    """
    source = message.channel_text(NotificationChannel.Telegram)
    rich_message_format = "markdown" if source else message.rich_message_format
    if source:
        if message.link:
            link = quote(message.link, safe=":/?#&=%")
            source = f"{source}\n\n[查看详情](<{link}>)"
    else:
        source = message.rich_message
        if not source or not source.strip():
            return None, rich_message_format
        if rich_message_format == "html" and message.link:
            link = html_lib.escape(quote(message.link, safe=":/?#&=%"), quote=True)
            source = f'{source}\n\n<a href="{link}">查看详情</a>'
    return source, rich_message_format


def telegram_notification_rich_payload(message: Message) -> tuple[Optional[str], str, Optional[str]]:
    """
    为预览返回同次选择的规范富文和可读回退。

    :param message: 已完成文字渲染的通知
    :return: 可选富文本源文、其格式和回退文字
    :raises ValueError: 正文不符合渠道格式合同
    """
    source, rich_message_format = telegram_notification_rich_source(message)
    if source and rich_message_format == "html":
        source, fallback = telegram_rich_html_with_plain_text(source)
        return source, rich_message_format, fallback
    return source, rich_message_format, telegram_rich_message_fallback_text(source, rich_message_format) if source else None


def telegram_rich_message_fallback_text(source: str, rich_message_format: str = "markdown") -> str:
    """
    将富文本源文转换为平台明确拒绝时使用的纯文本。

    :param source: 已选定的 Markdown 或受限 HTML 源文
    :param rich_message_format: 源文格式；缺省沿用业务 Markdown
    :return: HTML 的可读正文或原有 Markdown 回退，不包含 HTML 标签源码
    :raises ValueError: 源文或格式不符合渠道合同
    """
    if rich_message_format == "html":
        return telegram_rich_html_plain_text(source)
    if rich_message_format != "markdown":
        raise ValueError("富文本格式不受支持")
    return source


def telegram_rich_message_chunks(source: str, rich_message_format: str = "markdown") -> list[dict[str, Any]]:
    """
    按源文格式生成 Telegram Rich Message 协议分段。

    :param source: 已选定的完整富文本源文
    :param rich_message_format: 源文格式；缺省沿用业务 Markdown
    :return: Telegram InputRichMessage 分段，不执行平台请求
    :raises ValueError: 源文或格式不符合渠道合同
    """
    if rich_message_format == "html":
        return [{"html": chunk} for chunk in split_telegram_rich_html(source)]
    if rich_message_format != "markdown":
        raise ValueError("富文本格式不受支持")
    return [
        {key: value for key, value in chunk.to_dict().items()
         if key in {"html", "markdown", "is_rtl", "skip_entity_detection"} and value is not None}
        for chunk in split_rich(richify(source, mode="html"))
    ]


def prepare_telegram_notification(message: Message) -> Message:
    """
    为已生成但富文本编码为空的场景通知提供普通文字回退。

    不重新渲染冻结的业务内容；普通消息、附件和可发送富文本保持原样。

    :param message: 已绑定宿主投递身份的通知
    :return: 原消息或保留身份与共享回执的场景提示副本
    """
    if (not message.content_generated or not message.ctype
            or any(str(value or "").strip() for value in (message.title, message.text))
            or message.file_path or message.voice_path or message.native_image):
        return message
    source, rich_message_format = telegram_notification_rich_source(message)
    if source and telegram_rich_message_chunks(source, rich_message_format):
        return message
    return message.model_copy(update={
        "title": f"{message.ctype.value} 通知", "text": "业务操作已完成",
        "rich_message": None, "rich_message_format": "markdown", "rich_content": None,
    })


class TelegramTemplateFormat:
    """
    为应用层注入正式 Telegram 正文选择和编码，不持有客户端或凭据。
    """

    def rich_payload(self, message: Message) -> tuple[str | None, str, str | None]:
        """
        返回正式发送与预览共用的正文、格式和纯文本回退。

        :param message: 已完成内容处理的消息，身份和投递绑定只读
        :return: 富文本源文、格式和可读回退；无富文本时源文及回退为空
        :raises ValueError: 源文或格式不符合渠道合同
        """
        return telegram_notification_rich_payload(message)

    def encode(self, source: str, rich_message_format: str) -> list[dict[str, Any]]:
        """
        转换并分段为 Telegram 请求所需结构。

        :param source: 已选择的完整富文本源文
        :param rich_message_format: 源文格式，允许 ``markdown`` 或 ``html``
        :return: 有界协议分段，不执行网络请求
        :raises ValueError: 源文或格式不符合渠道合同
        """
        return telegram_rich_message_chunks(source, rich_message_format)
