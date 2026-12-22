"""
飞书长连接事件处理、通知卡片、附件和流式消息生命周期。
"""

import json
import re
import tempfile
import threading
import time
import uuid
from functools import partial
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union, cast
from urllib.parse import urlparse

from app.adapters.network.feishu import FeishuLongConnection
from app.adapters.network.http import RequestUtils
from app.adapters.network.ip import IpUtils
from app.adapters.system.attachment import image_upload_bytes, image_upload_file, load_image
from app.application.messaging.channel.admin import matches_channel_admin
from app.application.messaging.ingress import submit_bound_payload as _submit_bound_payload
from app.application.security.user import get_configured_user_channel_lookup
from app.domain.context import Context, MediaInfo
from app.foundation import size as size_tools
from app.modules.feishu.openapi import FEISHU_DOMAIN, NETWORK_ERROR_CODE, FeishuOpenApi, FeishuResponse, JsonDict
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.runtime.thread import ThreadHelper
from app.schemas.delivery import DeliveryPartOutcome, DeliveryPartPlanner, DeliveryPartSender, DeliveryReceipt
from app.schemas.message import IncomingMessage, Message, NotificationContent, NotificationField
from app.schemas.notification import NotificationTextFormat
from app.schemas.types import MessageType, NotificationChannel

type _NotificationPart = tuple[str, Callable[[str], DeliveryPartOutcome]]
_TRACKED_IMAGE_PLACEHOLDER = "img_v3_moviepilot_notification"


class Feishu:
    """
    飞书通知客户端，负责长连接收消息与主动发送通知。
    """

    # 用于表示消息正在处理的飞书表情名称
    PROCESSING_REACTION_EMOJI = "GLANCE"
    # 关闭长连接时等待接收线程退出的秒数
    _ws_join_timeout_seconds = 5
    # CardKit 后续更新依赖的固定组件标识
    STREAM_CARD_TITLE_ELEMENT_ID = "mp_stream_title"
    STREAM_CARD_BODY_ELEMENT_ID = "mp_stream_body"
    # 飞书报告流式模式已关闭的业务错误码，可触发一次重新开启
    _STREAM_CLOSED_CODES = {200850, 300309}
    # 失败更新的退避秒数，从 2 秒倍增到最多 60 秒
    _STREAM_RETRY_INITIAL_SECONDS = 2
    _STREAM_RETRY_MAX_SECONDS = 60
    # 报告卡片 JSON 的目标字节预算，为平台上限预留余量
    _NOTIFICATION_CARD_BYTES = 24000
    # 飞书原生表格单个组件最多展示十行数据，每张卡片最多容纳五个表格组件
    _CARD_TABLE_PAGE_SIZE = 10
    _CARD_TABLE_LIMIT = 5
    IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tiff", ".heic"}
    MARKDOWN_IMAGE_PATTERN = re.compile(r"!\[(?P<alt>[^\]\n]*)]\((?P<target>[^)\n]*)\)")

    def __init__(
            self,
            FEISHU_APP_ID: Optional[str] = None,
            FEISHU_APP_SECRET: Optional[str] = None,
            FEISHU_OPEN_ID: Optional[str] = None,
            FEISHU_CHAT_ID: Optional[str] = None,
            FEISHU_ADMINS: Optional[str] = None,
            FEISHU_VERIFICATION_TOKEN: Optional[str] = None,
            FEISHU_ENCRYPT_KEY: Optional[str] = None,
            name: Optional[str] = None,
            *,
            start_ws: bool = True,
            **kwargs: Any,
    ) -> None:
        """
        读取应用配置并启动后台长连接接收线程。

        :param FEISHU_APP_ID: 自建应用标识；与密钥任一缺失时不启动客户端
        :param FEISHU_APP_SECRET: 自建应用密钥
        :param FEISHU_OPEN_ID: 默认接收用户的 open_id
        :param FEISHU_CHAT_ID: 默认接收会话标识
        :param FEISHU_ADMINS: 逗号分隔的管理员标识；未配置时不拒绝管理员命令
        :param FEISHU_VERIFICATION_TOKEN: 兼容配置中保留的校验令牌，长连接分发不使用
        :param FEISHU_ENCRYPT_KEY: 兼容配置中保留的加密密钥，长连接分发不使用
        :param name: 实例名称，未提供时使用 feishu
        :param start_ws: 是否启动入站长连接，关闭时保留出站 OpenAPI 客户端
        :param kwargs: 通知实例传入的其他配置，当前忽略
        """
        self._name = name or "feishu"
        self._message_ingress = kwargs.get("message_ingress")
        self._app_id = (FEISHU_APP_ID or "").strip()
        self._app_secret = (FEISHU_APP_SECRET or "").strip()
        self._default_open_id = (FEISHU_OPEN_ID or "").strip() or None
        self._default_chat_id = (FEISHU_CHAT_ID or "").strip() or None
        self._admins = [item.strip() for item in (FEISHU_ADMINS or "").split(",") if item.strip()]
        self._verification_token = (FEISHU_VERIFICATION_TOKEN or "").strip()
        self._encrypt_key = (FEISHU_ENCRYPT_KEY or "").strip()

        self._api_client: Optional[FeishuOpenApi] = None
        self._ws_client: Optional[FeishuLongConnection] = None
        self._ready = threading.Event()
        self._ws_thread: Optional[threading.Thread] = None
        self._user_chat_mapping: Dict[str, str] = {}
        self._user_receive_id_type_mapping: Dict[str, str] = {}
        self._chat_open_mapping: Dict[str, str] = {}

        if not self._app_id or not self._app_secret:
            logger.error("飞书配置不完整：缺少 App ID 或 App Secret")
            return

        self._api_client = self._build_api_client()
        if start_ws:
            self._start_ws_client()
        else:
            self._ready.set()

    def _should_reject_admin_command(
            self, *user_ids: Optional[Union[str, int]]
    ) -> bool:
        """
        判断飞书命令或命令型按钮回调是否应因非管理员身份被拒绝。
        """
        from app.application.security.authorization import get_channel_authorization

        if get_channel_authorization() is not None:
            return False
        if not self._admins:
            return False
        return not matches_channel_admin(
            NotificationChannel.Feishu,
            {
                "FEISHU_ADMINS": ",".join(self._admins),
                "FEISHU_OPEN_ID": self._default_open_id,
            },
            *user_ids,
        )

    def _build_api_client(self) -> FeishuOpenApi:
        """
        构造用于发送和编辑消息的飞书 OpenAPI 客户端。

        :return: 绑定本实例应用凭据的客户端
        """
        return FeishuOpenApi(self._app_id, self._app_secret, domain=FEISHU_DOMAIN)

    def _event_handlers(self) -> Dict[str, Callable[[JsonDict], Optional[JsonDict]]]:
        """
        事件类型到处理函数的映射；未列出的事件只记录调试日志并正常应答。
        """
        return {
            "im.message.receive_v1": self._on_message,
            "im.message.message_read_v1": self._on_message_read,
            "im.message.reaction.created_v1": self._on_message_reaction_created,
            "im.message.reaction.deleted_v1": self._on_message_reaction_deleted,
            "im.message.recalled_v1": self._on_message_recalled,
            "im.chat.access_event.bot_p2p_chat_entered_v1": self._on_bot_p2p_chat_entered,
            "card.action.trigger": self._on_card_action,
        }

    def _dispatch_event(self, payload: bytes) -> Optional[JsonDict]:
        """
        分发长连接收到的 2.0 版事件，返回值由长连接编码进应答帧。

        长连接事件不经过加密与签名校验（与 lark-oapi 长连接模式一致），
        FEISHU_ENCRYPT_KEY / FEISHU_VERIFICATION_TOKEN 只对 HTTP 回调模式有意义。
        """
        body = json.loads(payload.decode("utf-8"))
        if not isinstance(body, dict):
            return None
        header = body.get("header") or {}
        event_type = str(header.get("event_type") or "")
        handler = self._event_handlers().get(event_type)
        if handler is None:
            logger.debug("忽略未处理的飞书事件：%s", event_type)
            return None
        event = body.get("event")
        return handler(event if isinstance(event, dict) else {})

    def _start_ws_client(self) -> None:
        """
        启动飞书长连接客户端线程。
        """
        if self._ws_thread and self._ws_thread.is_alive():
            return

        self._ws_client = FeishuLongConnection(
            self._app_id,
            self._app_secret,
            on_event=self._dispatch_event,
            domain=FEISHU_DOMAIN,
            name=self._name,
        )
        self._ws_thread = threading.Thread(target=self._run_ws_client, daemon=True)
        self._ws_thread.start()

    def _run_ws_client(self) -> None:
        """
        在后台线程中运行飞书长连接，直到停止或遇到不可重试的错误。
        """
        ws_client = self._ws_client
        if ws_client is None:
            return
        self._ready.set()
        logger.info("飞书长连接服务启动：%s", self._name)
        try:
            ws_client.run()
        except Exception as err:
            logger.error(f"飞书长连接服务异常退出：{err}")
        finally:
            self._ready.clear()

    def _forward_to_message_chain(self, payload: dict[str, Any]) -> bool:
        """
        将已认证事件交给当前连接的绑定入口；提交失败在当前路径结束。
        """
        return _submit_bound_payload(
            payload, getattr(self, "_message_ingress", None), self._name, submit=ThreadHelper().submit,
        )

    @staticmethod
    def _parse_message_content(message: JsonDict) -> Tuple[
        str, Optional[List[IncomingMessage.MessageImage]], Optional[List[str]], Optional[
            List[IncomingMessage.MessageAttachment]]]:
        """
        从飞书事件消息体中提取文本、图片、音频和文件引用。
        """
        raw_content = message.get("content")
        if not raw_content:
            return "", None, None, None
        try:
            content = json.loads(raw_content)
        except Exception:
            return "", None, None, None
        if not isinstance(content, dict):
            return "", None, None, None

        message_type = message.get("message_type")
        message_id = str(message.get("message_id") or "").strip()
        text = content.get("text", "").strip() if isinstance(content.get("text"), str) else ""
        images = None
        audio_refs = None
        files = None

        if message_type == "image":
            image_key = str(content.get("image_key") or "").strip()
            if image_key:
                if message_id:
                    images = [IncomingMessage.MessageImage(ref=f"feishu://image/{message_id}/{image_key}")]
                else:
                    images = [IncomingMessage.MessageImage(ref=f"feishu://image/{image_key}")]
        elif message_type in {"audio", "media", "file"}:
            file_key = str(content.get("file_key") or "").strip()
            file_name = str(content.get("file_name") or "").strip() or None
            if file_key:
                if message_type == "audio":
                    resource_path = f"{message_id}/{file_key}" if message_id else file_key
                    audio_refs = [f"feishu://file/{resource_path}/{file_name or 'audio.opus'}"]
                else:
                    resource_path = f"{message_id}/{file_key}" if message_id else file_key
                    files = [
                        IncomingMessage.MessageAttachment(
                            ref=f"feishu://file/{resource_path}/{file_name or 'attachment'}",
                            name=file_name,
                        )
                    ]
        elif message_type == "post" and not text:
            text, images = Feishu._parse_post_message_content(
                content=content,
                message_id=message_id,
            )

        return text, images, audio_refs, files

    @staticmethod
    def _resolve_post_message_body(content: JsonDict) -> Optional[JsonDict]:
        """
        解析飞书富文本消息在事件和 webhook 结构中的正文节点。
        """
        if isinstance(content.get("content"), list):
            return content

        post = content.get("post")
        if isinstance(post, dict):
            preferred_locales = ("zh_cn", "en_us", "ja_jp")
            for locale in preferred_locales:
                locale_body = post.get(locale)
                if isinstance(locale_body, dict):
                    return locale_body
            for locale_body in post.values():
                if isinstance(locale_body, dict):
                    return locale_body

        return None

    @staticmethod
    def _parse_post_element_text(element: JsonDict) -> str:
        """
        将飞书富文本元素转换为消息链可消费的纯文本片段。
        """
        tag = str(element.get("tag") or "").strip()
        if tag in {"text", "plain_text"}:
            return str(element.get("text") or element.get("content") or "")
        if tag == "a":
            link_text = str(element.get("text") or "").strip()
            href = str(element.get("href") or element.get("url") or "").strip()
            if link_text and href and link_text != href:
                return f"{link_text} {href}"
            return link_text or href
        if tag == "at":
            user_name = str(element.get("user_name") or element.get("name") or "").strip()
            user_id = str(element.get("user_id") or "").strip()
            target = user_name or user_id
            return f" @{target}" if target else ""
        if tag in {"code_block", "pre"}:
            code = str(element.get("text") or element.get("content") or "").strip()
            language = str(element.get("language") or "").strip()
            if not code:
                return ""
            return f"```{language}\n{code}\n```" if language else f"```\n{code}\n```"
        return str(element.get("text") or element.get("content") or "")

    @staticmethod
    def _parse_post_message_content(
            content: JsonDict,
            message_id: Optional[str] = None,
    ) -> Tuple[str, Optional[List[IncomingMessage.MessageImage]]]:
        """
        从飞书富文本消息中提取可转发的文本和图片引用。
        """
        post_body = Feishu._resolve_post_message_body(content)
        if not post_body:
            return "", None

        lines = []
        title = str(post_body.get("title") or "").strip()
        if title:
            lines.append(title)

        images = []
        post_content = post_body.get("content")
        if isinstance(post_content, list):
            for row in post_content:
                if not isinstance(row, list):
                    continue
                row_parts = []
                for element in row:
                    if not isinstance(element, dict):
                        continue
                    image_key = str(element.get("image_key") or "").strip()
                    if element.get("tag") == "img" and image_key:
                        if message_id:
                            images.append(IncomingMessage.MessageImage(ref=f"feishu://image/{message_id}/{image_key}"))
                        else:
                            images.append(IncomingMessage.MessageImage(ref=f"feishu://image/{image_key}"))
                    element_text = Feishu._parse_post_element_text(element)
                    if element_text:
                        row_parts.append(element_text)
                row_text = "".join(row_parts).strip()
                if row_text:
                    lines.append(row_text)

        text = "\n".join(lines).strip()
        return text, images or None

    def _remember_target(self, userid: Optional[str], chat_id: Optional[str]) -> None:
        """
        记录最近互动的用户与会话映射，便于后续主动回复。
        """
        normalized_userid = (userid or "").strip()
        normalized_chat_id = (chat_id or "").strip()
        if not normalized_userid or not normalized_chat_id:
            return
        self._user_chat_mapping[normalized_userid] = normalized_chat_id
        self._chat_open_mapping[normalized_chat_id] = normalized_userid

    def _remember_user_id_type(
            self,
            open_id: Optional[str] = None,
            user_id: Optional[str] = None,
    ) -> None:
        """
        记住用户对应的飞书 ID 类型，避免回消息时误用 open_id/user_id。
        """
        normalized_open_id = (open_id or "").strip()
        normalized_user_id = (user_id or "").strip()
        if normalized_open_id:
            self._user_receive_id_type_mapping[normalized_open_id] = "open_id"
        if normalized_user_id:
            self._user_receive_id_type_mapping[normalized_user_id] = "user_id"

    @staticmethod
    def _resolve_username(
            open_id: Optional[str],
            user_id: Optional[str],
            fallback: Optional[str],
    ) -> Optional[str]:
        """
        根据飞书绑定 ID 映射 MoviePilot 用户名，未绑定时保留渠道名称。
        """
        binding_ids = {}
        if open_id:
            binding_ids["feishu_openid"] = open_id
        if user_id:
            binding_ids["feishu_userid"] = user_id
        if binding_ids:
            try:
                mapped_username = get_configured_user_channel_lookup()(**binding_ids)
                if mapped_username:
                    return mapped_username
            except Exception as err:
                logger.debug(f"解析飞书用户绑定失败：{err}")
        return fallback

    @staticmethod
    def _sender_ids(user: Any) -> Tuple[Optional[str], Optional[str]]:
        """
        从事件中的用户 ID 结构（open_id/user_id/union_id）取出 open_id 与 user_id。
        """
        if not isinstance(user, dict):
            return None, None
        return user.get("open_id") or None, user.get("user_id") or None

    def _on_message(self, event: JsonDict) -> None:
        """
        处理飞书长连接收到的普通消息事件（im.message.receive_v1）。
        """
        sender = event.get("sender") or {}
        message = event.get("message") or {}
        open_id, user_id = self._sender_ids(sender.get("sender_id"))
        chat_id = message.get("chat_id")
        text, images, audio_refs, files = self._parse_message_content(message)
        message_type = message.get("message_type")

        payload = {
            "type": "message",
            "source": self._name,
            "message_id": message.get("message_id"),
            "chat_id": chat_id,
            "chat_type": message.get("chat_type"),
            "message_type": message_type,
            "text": text,
            "images": [image.model_dump() for image in images] if images else None,
            "audio_refs": audio_refs,
            "files": [file.model_dump() for file in files] if files else None,
            "sender": {
                "open_id": open_id,
                "user_id": user_id,
                "name": open_id or user_id,
            },
        }
        userid = open_id or user_id
        self._remember_user_id_type(open_id=open_id, user_id=user_id)
        self._remember_target(userid=userid, chat_id=chat_id)
        logger.info(
            "收到来自 %s 的飞书消息：userid=%s, chat_id=%s, type=%s, text=%s",
            self._name,
            userid,
            chat_id,
            message_type,
            text,
        )
        self._forward_to_message_chain(payload)

    def _on_card_action(self, event: JsonDict) -> JsonDict:
        """
        处理飞书卡片按钮回调（card.action.trigger），同步回统一消息链并返回 toast。
        """
        open_id, user_id = self._sender_ids(event.get("operator"))
        action = event.get("action") or {}
        context = event.get("context") or {}
        callback_data = self._extract_card_callback_data(
            value=action.get("value"),
            name=action.get("name"),
        )

        payload: JsonDict = {
            "type": "cardAction",
            "source": self._name,
            "message_id": context.get("open_message_id"),
            "chat_id": context.get("open_chat_id"),
            "callback_data": callback_data,
            "sender": {
                "open_id": open_id,
                "user_id": user_id,
                "name": open_id or user_id,
            },
        }
        userid = open_id or user_id
        self._remember_user_id_type(open_id=open_id, user_id=user_id)
        self._remember_target(userid=userid, chat_id=payload.get("chat_id"))
        logger.info(
            "收到来自 %s 的飞书按钮回调：userid=%s, callback_data=%s",
            self._name,
            userid,
            callback_data,
        )
        accepted = self._forward_to_message_chain(payload)

        return {
            "toast": {
                "type": "info" if accepted else "error",
                "content": "操作已提交" if accepted else "操作提交失败，请重试",
            }
        }

    @classmethod
    def _on_message_read(cls, event: JsonDict) -> None:
        """
        忽略消息已读事件，只记录调试日志。
        """
        open_id, user_id = cls._sender_ids((event.get("reader") or {}).get("reader_id"))
        logger.debug(
            "收到飞书消息已读事件：reader=%s, message_count=%s",
            open_id or user_id,
            len(event.get("message_id_list") or []),
        )

    @classmethod
    def _on_message_reaction_created(cls, event: JsonDict) -> None:
        """
        忽略消息表情新增事件，只记录调试日志。
        """
        open_id, user_id = cls._sender_ids(event.get("user_id"))
        logger.debug(
            "收到飞书消息表情新增事件：message_id=%s, user=%s, emoji=%s",
            event.get("message_id"),
            open_id or user_id,
            (event.get("reaction_type") or {}).get("emoji_type"),
        )

    @classmethod
    def _on_message_reaction_deleted(cls, event: JsonDict) -> None:
        """
        忽略消息表情删除事件，只记录调试日志。
        """
        open_id, user_id = cls._sender_ids(event.get("user_id"))
        logger.debug(
            "收到飞书消息表情删除事件：message_id=%s, user=%s, emoji=%s",
            event.get("message_id"),
            open_id or user_id,
            (event.get("reaction_type") or {}).get("emoji_type"),
        )

    @staticmethod
    def _on_message_recalled(event: JsonDict) -> None:
        """
        忽略消息撤回事件，只记录调试日志。
        """
        logger.debug(
            "收到飞书消息撤回事件：message_id=%s, chat_id=%s",
            event.get("message_id"),
            event.get("chat_id"),
        )

    @classmethod
    def _on_bot_p2p_chat_entered(cls, event: JsonDict) -> None:
        """
        忽略机器人进入单聊事件，只记录调试日志。
        """
        open_id, user_id = cls._sender_ids(event.get("operator_id"))
        logger.debug(
            "收到飞书机器人进入单聊事件：chat_id=%s, user=%s",
            event.get("chat_id"),
            open_id or user_id,
        )

    def get_state(self) -> bool:
        """
        检查长连接运行标记和发送客户端是否均已就绪。

        :return: 后台运行标记已设置且 API 客户端存在时返回 True；不代表远端认证已验证
        """
        return self._ready.is_set() and self._api_client is not None

    def stop(self) -> bool:
        """
        停止长连接并在接收线程退出后关闭 HTTP 会话。

        :return: 接收线程已退出且完成会话清理时返回 True；等待 5 秒后线程仍存活时返回 False
        """
        self._message_ingress = None
        self._ready.clear()
        ws_client = self._ws_client
        ws_thread = self._ws_thread
        if ws_client:
            ws_client.stop()
        if (
            ws_thread
            and ws_thread.is_alive()
            and ws_thread is not threading.current_thread()
        ):
            ws_thread.join(timeout=self._ws_join_timeout_seconds)
        if ws_thread and ws_thread.is_alive():
            logger.error("飞书长连接线程未在关闭预算内退出")
            return False
        if self._api_client:
            self._api_client.close()
        return True

    def parse_message(self, body: Any) -> Optional[IncomingMessage]:
        """
        将统一入口报文解析为飞书消息并检查管理员命令权限。

        :param body: JSON 文本、字节或已解析字典；卡片操作使用内部 cardAction 结构
        :return: 含附件、回调和管理员标记的消息；非法 JSON、无发送者、无内容或权限不足返回 None
        """
        try:
            message = json.loads(body) if isinstance(body, (str, bytes, bytearray)) else body
        except Exception as err:
            logger.debug(f"解析飞书消息失败：{err}")
            return None

        if not isinstance(message, dict):
            return None

        sender = message.get("sender") or {}
        open_id = sender.get("open_id")
        user_id = sender.get("user_id")
        username = self._resolve_username(
            open_id=open_id,
            user_id=user_id,
            fallback=sender.get("name") or open_id or user_id,
        )
        userid = open_id or user_id
        if not userid:
            return None
        from app.application.security.authorization import get_channel_authorization

        authorization = get_channel_authorization()
        if authorization is not None:
            try:
                authorization.observe_aliases(NotificationChannel.Feishu.value, self._name, str(userid), open_id, user_id)
            except (PermissionError, ValueError) as error:
                logger.warning(f"飞书渠道发送者身份无法确认：{error}")
                return None

        if message.get("type") == "cardAction":
            callback_data = message.get("callback_data")
            if not callback_data:
                return None
            if str(callback_data).strip().startswith("/") and self._should_reject_admin_command(
                    open_id, user_id
            ):
                self.send_text(
                    "只有管理员才有权限执行此命令",
                    userid=str(userid),
                    chat_id=message.get("chat_id"),
                    receive_id_type="open_id" if open_id else "user_id",
                )
                return None
            return IncomingMessage(
                channel=NotificationChannel.Feishu,
                source=self._name,
                userid=userid,
                username=username,
                is_channel_admin=matches_channel_admin(
                    NotificationChannel.Feishu,
                    {
                        "FEISHU_ADMINS": ",".join(self._admins),
                        "FEISHU_OPEN_ID": self._default_open_id,
                    },
                    open_id,
                    user_id,
                    source=self._name,
                ),
                text=f"CALLBACK:{callback_data}",
                is_callback=True,
                callback_data=callback_data,
                message_id=message.get("message_id"),
                chat_id=message.get("chat_id"),
            )

        text = (message.get("text") or "").strip()
        images = IncomingMessage.MessageImage.normalize_list(message.get("images"))
        audio_refs = None
        if isinstance(message.get("audio_refs"), list):
            audio_refs = [str(item).strip() for item in (message.get("audio_refs") or []) if str(item).strip()] or None
        files = None
        if isinstance(message.get("files"), list):
            normalized_files = []
            for item in (message.get("files") or []):
                if isinstance(item, dict) and item.get("ref"):
                    normalized_files.append(IncomingMessage.MessageAttachment(**item))
            files = normalized_files or None

        if not text and not images and not audio_refs and not files:
            return None

        if text.startswith("/") and self._should_reject_admin_command(open_id, user_id):
            self.send_text(
                "只有管理员才有权限执行此命令",
                userid=str(userid),
                chat_id=message.get("chat_id"),
                receive_id_type="open_id" if open_id else "user_id",
            )
            return None

        return IncomingMessage(
            channel=NotificationChannel.Feishu,
            source=self._name,
            userid=userid,
            username=username,
            is_channel_admin=matches_channel_admin(
                NotificationChannel.Feishu,
                {
                    "FEISHU_ADMINS": ",".join(self._admins),
                    "FEISHU_OPEN_ID": self._default_open_id,
                },
                open_id,
                user_id,
                source=self._name,
            ),
            text=text,
            message_id=message.get("message_id"),
            chat_id=message.get("chat_id"),
            conversation_type="private" if message.get("chat_type") == "p2p" else "group" if message.get("chat_type") == "group" else "unknown",
            images=images,
            audio_refs=audio_refs,
            files=files,
        )

    def _resolve_target(
            self,
            userid: Optional[Union[str, int]] = None,
            chat_id: Optional[str] = None,
            receive_id_type: Optional[str] = None,
    ) -> Optional[Tuple[str, str]]:
        """
        解析用户或会话目标，必要时回退到默认配置。

        :param userid: 显式用户标识；未提供用户和会话时回退到默认配置或已互动会话
        :param chat_id: 显式会话标识；接收类型为 chat_id 时优先使用
        :param receive_id_type: open_id、user_id 或 chat_id；未指定时依据已记录身份推断
        :return: 接收标识与类型的二元组；无显式及默认目标返回 None
        """
        user_value = userid or ""
        if isinstance(user_value, int):
            # 保留历史非零整数在目标解析处失败的异常类型与外层捕获边界。
            raise AttributeError("'int' object has no attribute 'strip'")
        resolved_userid = user_value.strip() or None
        resolved_chat_id = (chat_id or "").strip() or None
        normalized_receive_id_type = (receive_id_type or "").strip() or None
        if not resolved_userid and not resolved_chat_id:
            resolved_userid = self._default_open_id
            resolved_chat_id = self._default_chat_id
            if resolved_userid and not normalized_receive_id_type:
                normalized_receive_id_type = "open_id"
        if normalized_receive_id_type == "chat_id" and resolved_chat_id:
            return resolved_chat_id, "chat_id"
        if resolved_userid:
            if normalized_receive_id_type in {"open_id", "user_id"}:
                return resolved_userid, normalized_receive_id_type
            remembered_type = self._user_receive_id_type_mapping.get(resolved_userid)
            return resolved_userid, remembered_type or "open_id"
        if resolved_chat_id:
            return resolved_chat_id, "chat_id"
        return None

    def _remembered_broadcast_targets(self) -> List[Tuple[str, str]]:
        """
        收集已互动会话并按首次出现顺序去重。

        :return: 以 chat_id 寻址的会话目标列表；无记录时为空列表
        """
        seen = set()
        targets = []
        for remembered_chat_id in self._user_chat_mapping.values():
            normalized = (remembered_chat_id or "").strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            targets.append((normalized, "chat_id"))
        return targets

    def _send_with_fallback_broadcast(
            self,
            msg_type: str,
            content: JsonDict,
            userid: Optional[Union[str, int]] = None,
            chat_id: Optional[str] = None,
            receive_id_type: Optional[str] = None,
    ) -> Optional[JsonDict]:
        """
        按解析目标发送消息，无明确目标时发送给已互动会话。

        无任何目标时抛出 ValueError。各会话独立发送，单个失败不会阻断其余会话。

        :param msg_type: 飞书消息类型
        :param content: 尚未序列化的消息正文
        :param userid: 显式用户标识；未提供用户和会话时回退到默认配置或已互动会话
        :param chat_id: 显式会话标识；接收类型为 chat_id 时优先使用
        :param receive_id_type: open_id、user_id 或 chat_id；未指定时依据已记录身份推断
        :return: 首个成功会话的发送结果；全部发送失败返回 None
        """
        resolved = self._resolve_target(
            userid=userid,
            chat_id=chat_id,
            receive_id_type=receive_id_type,
        )
        targets = [resolved] if resolved else self._remembered_broadcast_targets()
        if not targets:
            raise ValueError(
                "未找到可发送的飞书目标，请在飞书通知配置中设置默认接收人（FEISHU_OPEN_ID）或默认会话（FEISHU_CHAT_ID）"
            )
        result = None
        for receive_id, resolved_receive_id_type in targets:
            # 广播场景下单个会话发送失败不应阻断其余会话。
            try:
                sent = self._send_message(
                    receive_id,
                    resolved_receive_id_type,
                    msg_type,
                    content,
                )
            except Exception as err:
                logger.error(f"飞书消息发送失败：receive_id={receive_id}, err={err}")
                sent = None
            if sent:
                result = result or sent
        return result

    @staticmethod
    def _escape_card_text(text: Optional[str]) -> str:
        """
        转义飞书卡片 markdown 中易误触的字符。
        """
        if not text:
            return ""
        escaped = str(text)
        for source, target in {
            "\\": "&#92;",
            "<": "&#60;",
            ">": "&#62;",
        }.items():
            escaped = escaped.replace(source, target)
        return escaped

    @classmethod
    def _strip_streaming_markdown_images(cls, text: Optional[str]) -> str:
        """
        从流式卡片文本中剥离 Markdown 图片语法，图片由独立消息发送。
        """
        if not text:
            return ""

        normalized_text = cls._strip_trailing_incomplete_markdown_image(str(text))
        parts = []
        last_end = 0
        for match in cls.MARKDOWN_IMAGE_PATTERN.finditer(normalized_text):
            parts.append(normalized_text[last_end:match.start()])
            alt_text = (match.group("alt") or "").strip()
            if alt_text:
                parts.append(alt_text)
            last_end = match.end()
        parts.append(normalized_text[last_end:])
        return "".join(parts)

    @classmethod
    def _strip_trailing_incomplete_markdown_image(cls, text: str) -> str:
        """
        隐藏末尾尚未闭合的 Markdown 图片片段，等流式累计完整后再处理。
        """
        if not text:
            return ""

        start = text.rfind("![")
        if start < 0:
            return text
        fragment = text[start:]
        if "\n" in fragment or "\r" in fragment or cls.MARKDOWN_IMAGE_PATTERN.fullmatch(fragment):
            return text

        if ")" not in fragment:
            return text[:start].rstrip()
        return text

    @classmethod
    def _extract_markdown_image_urls(cls, text: Optional[str]) -> List[str]:
        """
        提取 Markdown 图片中的外部 URL，供 Agent 流式回复单独发送图片。
        """
        if not text:
            return []
        urls = []
        for match in cls.MARKDOWN_IMAGE_PATTERN.finditer(str(text)):
            image_url = (match.group("target") or "").strip()
            if image_url and cls._is_external_image_url(image_url):
                urls.append(image_url)
        return urls

    @staticmethod
    def _is_external_image_url(image_url: str) -> bool:
        """
        判断图片地址是否可以按远程图片下载上传。
        """
        normalized_url = (image_url or "").strip().lower()
        return normalized_url.startswith(("http://", "https://", "feishu://image/"))

    @classmethod
    def _is_supported_remote_image_response(
            cls,
            image_url: str,
            content_type: Optional[str] = None,
            content: Optional[bytes] = None,
    ) -> bool:
        """
        校验远程响应是否像图片，避免把普通网页链接上传到飞书图片接口。
        """
        normalized_type = (content_type or "").split(";", 1)[0].strip().lower()
        if normalized_type:
            return normalized_type.startswith("image/")
        path_suffix = Path(urlparse(image_url).path).suffix.lower()
        return path_suffix in cls.IMAGE_SUFFIXES and cls._looks_like_image_content(content)

    @staticmethod
    def _looks_like_image_content(content: Optional[bytes]) -> bool:
        """
        在响应缺少 Content-Type 时用文件头兜底判断是否为常见图片。
        """
        if not content:
            return False
        head = bytes(content[:32])
        if head.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM")):
            return True
        if head.startswith((b"II*\x00", b"MM\x00*", b"\x00\x00\x01\x00")):
            return True
        if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return True
        if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in {
            b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"avif",
        }:
            return True
        return False

    @staticmethod
    def _dedupe_image_urls(image_urls: List[str]) -> List[str]:
        """
        按出现顺序去重图片 URL，避免 Agent 同一张图重复发送。
        """
        deduped = []
        seen = set()
        for image_url in image_urls:
            normalized_url = (image_url or "").strip()
            if not normalized_url or normalized_url in seen:
                continue
            seen.add(normalized_url)
            deduped.append(normalized_url)
        return deduped

    @classmethod
    def _build_markdown_section(
            cls,
            text: Optional[str],
            text_size: str = "normal",
            margin: Optional[str] = None,
    ) -> Optional[JsonDict]:
        """
        构造非空卡片文字区块，按需设置图片布局所需的外边距。
        """
        content = cls._escape_card_text(text).strip()
        if not content:
            return None
        section = {
            "tag": "markdown",
            "text_size": text_size,
            "content": content,
        }
        if margin:
            # 图片卡片需要 body 零边距，文字留白转移到组件外边距上。
            section["margin"] = margin
        return section

    @staticmethod
    def _build_message_text(title: Optional[str], text: Optional[str], link: Optional[str] = None) -> str:
        """
        拼接飞书 Markdown 文本内容。
        """
        parts = []
        if title:
            parts.append(f"**{Feishu._escape_card_text(title).strip()}**")
        if text:
            parts.append(Feishu._escape_card_text(text).strip())
        if link:
            parts.append(f"[查看详情]({link.strip()})")
        return "\n\n".join(part for part in parts if part)

    @staticmethod
    def _guess_image_suffix(image_url: str, content_type: Optional[str] = None) -> str:
        """
        根据 URL 或响应 Content-Type 推断临时图片后缀。
        """
        content_type = (content_type or "").split(";", 1)[0].strip().lower()
        suffix_map = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "image/bmp": ".bmp",
            "image/tiff": ".tiff",
            "image/heic": ".heic",
        }
        if content_type in suffix_map:
            return suffix_map[content_type]
        path_suffix = Path(urlparse(image_url).path).suffix.lower()
        if path_suffix in Feishu.IMAGE_SUFFIXES:
            return path_suffix
        return ".jpg"

    def _upload_remote_image(self, image_url: Optional[str]) -> Optional[str]:
        """
        按图片来源配置防盗链与代理，上传后返回飞书卡片所需的 image_key。
        """
        image_url = (image_url or "").strip()
        if not image_url:
            return None
        if image_url.startswith("feishu://image/"):
            resource_path = image_url.replace("feishu://image/", "", 1)
            return resource_path.rsplit("/", 1)[-1].strip() or None

        response = None
        temp_path = None
        try:
            # 与统一取图策略一致：豆瓣需要 Referer，豆瓣和内网图片均保持直连。
            referer = "https://movie.douban.com/" if "doubanio.com" in image_url else None
            proxies = get_runtime_setting('PROXY')
            is_internal = cast(Callable[[str], bool], IpUtils.is_internal)
            if referer or (proxies and is_internal(image_url)):
                proxies = None
            request_options: Dict[str, Any] = {
                "timeout": 30,
                "ua": get_runtime_setting('USER_AGENT'),
                "referer": referer,
                "proxies": proxies,
            }
            response = RequestUtils(**request_options).get_res(image_url)
            if not response or not getattr(response, "content", None):
                logger.warning(f"飞书图片下载失败：{image_url}")
                return None
            content_type = response.headers.get("Content-Type") if response.headers else None
            if not self._is_supported_remote_image_response(image_url, content_type, response.content):
                logger.warning(f"飞书图片地址不是有效图片：{image_url}, content_type={content_type}")
                return None
            suffix = self._guess_image_suffix(image_url=image_url, content_type=content_type)
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as fp:
                fp.write(response.content)
                temp_path = Path(fp.name)
            return self._upload_image(temp_path)
        except Exception as err:
            logger.error(f"飞书远程图片上传失败：{err}")
            return None
        finally:
            if response is not None:
                response.close()
            if temp_path:
                try:
                    temp_path.unlink(missing_ok=True)
                except Exception as err:
                    logger.debug(f"删除飞书临时图片失败：{err}")

    @staticmethod
    def _extract_card_callback_data(value: Any, name: Optional[str] = None) -> Optional[str]:
        """
        从新版/旧版飞书卡片回调中提取统一的 callback_data。
        """
        callback_data = None
        if isinstance(value, dict):
            callback_data = value.get("callback_data") or value.get("value")
        elif isinstance(value, str):
            callback_data = value
        if not callback_data:
            callback_data = name
        return str(callback_data).strip() if callback_data else None

    @staticmethod
    def _card_actions(buttons: Optional[List[List[JsonDict]]], margin: Optional[str] = None) -> List[JsonDict]:
        """
        将统一按钮结构转换为飞书卡片按钮配置。
        """
        if not buttons:
            return []
        card_rows = []
        for button_row in buttons[:8]:
            columns = []
            for button in button_row[:3]:
                text = (button or {}).get("text")
                if not text:
                    continue
                url = (button or {}).get("url")
                callback_data = (button or {}).get("callback_data")
                behaviors = []
                # 长连接模式不支持旧版消息卡片回传，必须使用新版 behaviors callback。
                if callback_data:
                    behaviors.append(
                        {
                            "type": "callback",
                            "value": {"callback_data": str(callback_data)},
                        }
                    )
                if url:
                    behaviors.append(
                        {
                            "type": "open_url",
                            "default_url": str(url),
                            "pc_url": str(url),
                            "android_url": str(url),
                            "ios_url": str(url),
                        }
                    )
                if not behaviors:
                    behaviors.append(
                        {
                            "type": "callback",
                            "value": {"callback_data": str(text)},
                        }
                    )
                element = {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": text[:20]},
                    "type": "default",
                    "behaviors": behaviors,
                }
                columns.append(
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "elements": [element],
                    }
                )
            if columns:
                card_row: JsonDict = {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "columns": columns,
                }
                if margin:
                    card_row["margin"] = margin
                card_rows.append(card_row)
        return card_rows

    def _build_card(
            self,
            title: Optional[str],
            text: Optional[str],
            link: Optional[str],
            buttons: Optional[List[List[JsonDict]]],
            image_key: Optional[str] = None,
            content_elements: Optional[List[JsonDict]] = None,
    ) -> Dict[str, Any]:
        """
        构建飞书交互卡片结构。

        :param title: 卡片标题
        :param text: Markdown 正文
        :param link: 正文末尾的详情链接
        :param buttons: 交互按钮布局
        :param image_key: 已上传的封面图片标识
        :param content_elements: 位于标题与正文之间的原生组件，例如字段表格
        :return: 飞书卡片 JSON 2.0 结构
        """
        elements: List[JsonDict] = []
        if image_key:
            # 图文混合消息需要让图片贴近卡片顶部，避免先展示文字再露出海报。
            elements.append(
                {
                    "tag": "img",
                    "img_key": image_key,
                    "alt": {
                        "tag": "plain_text",
                        "content": title or "图片",
                    },
                    "mode": "fit_horizontal",
                }
            )
        text_margin = "12px 12px 0px 12px" if image_key else None
        body_margin = "4px 12px 12px 12px" if image_key else None
        action_margin = "0px 12px 12px 12px" if image_key else None
        title_section = self._build_markdown_section(title, text_size="heading", margin=text_margin)
        body_section = self._build_markdown_section(
            self._build_message_text(title=None, text=text, link=link),
            text_size="normal",
            margin=body_margin,
        )
        if title_section:
            elements.append(title_section)
        if content_elements:
            # 封面图片卡片使用零内边距，原生组件补齐与正文一致的左右留白。
            content_margin = "4px 12px 0px 12px" if image_key else None
            for element in content_elements:
                if content_margin and not element.get("margin"):
                    elements.append({**element, "margin": content_margin})
                else:
                    elements.append(element)
        if body_section:
            elements.append(body_section)
        elements.extend(self._card_actions(buttons, margin=action_margin))
        return {
            # 飞书卡片消息要支持后续 PATCH 更新，发送和更新时都必须显式声明 update_multi。
            "schema": "2.0",
            "config": {
                "wide_screen_mode": True,
                "enable_forward": True,
                "update_multi": True,
                "summary": {
                    "content": title or "MoviePilot",
                },
            },
            "body": {
                "direction": "vertical",
                "padding": "0px 0px 0px 0px" if image_key else "12px 12px 12px 12px",
                "elements": elements,
            },
        }

    def _build_streaming_card_payload(
            self,
            title: Optional[str],
            text: Optional[str],
    ) -> Dict[str, Any]:
        """
        构建支持 CardKit 流式更新的飞书卡片 JSON 2.0。
        """
        elements: List[JsonDict] = []
        title_content = self._escape_card_text(title).strip() if title else ""
        body_content = self._escape_card_text(
            self._strip_streaming_markdown_images(text)
        ).strip()
        if title_content:
            elements.append(
                {
                    "tag": "markdown",
                    "element_id": self.STREAM_CARD_TITLE_ELEMENT_ID,
                    "content": f"**{title_content}**",
                }
            )
        elements.append(
            {
                "tag": "markdown",
                "element_id": self.STREAM_CARD_BODY_ELEMENT_ID,
                "content": body_content or " ",
            }
        )
        return {
            "schema": "2.0",
            "config": {
                "wide_screen_mode": True,
                "enable_forward": True,
                "update_multi": True,
                "streaming_mode": True,
                "summary": {
                    "content": title or "MoviePilot助手",
                },
                "streaming_config": {
                    "print_frequency_ms": {"default": 70},
                    "print_step": {"default": 1},
                    "print_strategy": "fast",
                },
            },
            "body": {
                "direction": "vertical",
                "padding": "12px 12px 12px 12px",
                "elements": elements,
            },
        }

    def _create_streaming_card(self, title: Optional[str], text: Optional[str]) -> Optional[str]:
        """
        创建支持后续增量编辑的飞书卡片并返回卡片标识。
        """
        if not self._api_client:
            return None
        response = self._api_client.create_card(
            json.dumps(self._build_streaming_card_payload(title=title, text=text), ensure_ascii=False)
        )
        if response.success():
            return response.data.get("card_id")
        logger.warn(
            "飞书流式卡片创建失败：code=%s, msg=%s, log_id=%s",
            response.code,
            response.msg,
            response.log_id,
        )
        return None

    def _send_streaming_card_message(
            self,
            title: Optional[str],
            text: Optional[str],
            userid: Optional[Union[str, int]] = None,
            chat_id: Optional[str] = None,
            receive_id_type: Optional[str] = None,
            original_message_id: Optional[str] = None,
    ) -> Optional[JsonDict]:
        """
        发送或回复流式卡片，并记录后续更新需要的卡片标识与序号。
        """
        card_id = self._create_streaming_card(title=title, text=text)
        if not card_id:
            return None
        if original_message_id:
            result = self._reply_message(
                message_id=original_message_id,
                msg_type="interactive",
                content={"type": "card", "data": {"card_id": card_id}},
            )
        else:
            result = self._send_with_fallback_broadcast(
                "interactive",
                {"type": "card", "data": {"card_id": card_id}},
                userid=userid,
                chat_id=chat_id,
                receive_id_type=receive_id_type,
            )
        if not result:
            return None
        result["metadata"] = {
            "feishu_streaming": {
                "card_id": card_id,
                "element_id": self.STREAM_CARD_BODY_ELEMENT_ID,
                # CardKit 的后续 PATCH/设置调用都依赖单调递增 sequence，
                # 首次建卡后尚未发生内容更新，因此从 0 开始记录。
                "sequence": 0,
            }
        }
        return result

    def _send_agent_streaming_images(
            self,
            image_urls: List[str],
            userid: Optional[Union[str, int]] = None,
            chat_id: Optional[str] = None,
            receive_id_type: Optional[str] = None,
            sent_image_urls: Optional[List[str]] = None,
    ) -> List[str]:
        """
        将 Agent 流式回复中的图片作为独立图片卡片发送，避免污染流式文本组件。
        """
        sent_images = list(sent_image_urls or [])
        pending_image_urls = [
            image_url
            for image_url in self._dedupe_image_urls(image_urls)
            if image_url not in sent_images
        ]
        for image_url in pending_image_urls:
            image_key = self._upload_remote_image(image_url)
            if not image_key:
                continue
            payload = self._build_card(
                title=None,
                text=None,
                link=None,
                buttons=None,
                image_key=image_key,
            )
            try:
                self._send_with_fallback_broadcast(
                    "interactive",
                    payload,
                    userid=userid,
                    chat_id=chat_id,
                    receive_id_type=receive_id_type,
                )
                sent_images.append(image_url)
            except Exception as err:
                logger.error(f"飞书 Agent 图片消息发送失败：{err}")
        return sent_images

    def _update_streaming_card_content(
            self,
            card_id: str,
            element_id: str,
            content: str,
            stream_meta: dict[str, Any],
    ) -> bool:
        """
        流式模式超时关闭时重开一次；失败退避，避免 Agent 定时刷新刷屏。
        """
        if not self._api_client:
            return False
        if time.monotonic() < stream_meta.get("retry_at", 0):
            return False
        delay = stream_meta.get("retry_delay", self._STREAM_RETRY_INITIAL_SECONDS)
        # 请求异常也须进入冷却；冷却期间返回失败，保留调用方尚未发送的文本。
        stream_meta["retry_at"] = time.monotonic() + delay
        stream_meta["retry_delay"] = min(delay * 2, self._STREAM_RETRY_MAX_SECONDS)
        response = self._request_streaming_card_content(card_id, element_id, content, stream_meta)
        if response.code in self._STREAM_CLOSED_CODES:
            # 飞书会在开启流式十分钟后自动关闭。设置与文本更新共用递增序号。
            stream_meta["sequence"] += 1
            response = self._api_client.update_card_settings(
                card_id=card_id,
                settings=json.dumps({"config": {"streaming_mode": True}}, ensure_ascii=False),
                sequence=stream_meta["sequence"],
                uuid=str(uuid.uuid4()),
            )
            if response.success():
                response = self._request_streaming_card_content(card_id, element_id, content, stream_meta)
        if response.success():
            stream_meta.pop("retry_at", None)
            stream_meta.pop("retry_delay", None)
            return True
        stream_meta["retry_at"] = time.monotonic() + delay
        logger.warning(
            f"飞书流式卡片更新失败，{delay} 秒后重试：card_id={card_id}, "
            f"sequence={stream_meta['sequence']}, code={response.code}, "
            f"msg={response.msg}, log_id={response.log_id}"
        )
        return False

    def _request_streaming_card_content(
            self, card_id: str, element_id: str, content: str, stream_meta: dict[str, Any],
    ) -> FeishuResponse:
        """
        请求前消耗序号，确保远端已处理但本地超时后仍可继续更新和收尾。
        """
        assert self._api_client is not None
        stream_meta["sequence"] = int(stream_meta.get("sequence") or 0) + 1
        return self._api_client.update_card_element_content(
            card_id=card_id,
            element_id=element_id,
            content=content or " ",
            sequence=stream_meta["sequence"],
            uuid=str(uuid.uuid4()),
        )

    def close_streaming_card(self, card_id: str, sequence: int) -> bool:
        """
        关闭卡片流式展示，保留已发送正文。

        :param card_id: 卡片实体标识
        :param sequence: 高于本卡片此前更新序号的新序号，由调用方递增
        :return: 接口接受关闭时返回 True；客户端或卡片缺失及业务失败返回 False
        """
        if not self._api_client or not card_id:
            return False
        response = self._api_client.update_card_settings(
            card_id=card_id,
            settings=json.dumps({"config": {"streaming_mode": False}}, ensure_ascii=False),
            sequence=sequence,
            uuid=str(uuid.uuid4()),
        )
        if response.success():
            return True
        logger.warn(
            "飞书关闭流式卡片失败：card_id=%s, sequence=%s, code=%s, msg=%s, log_id=%s",
            card_id,
            sequence,
            response.code,
            response.msg,
            response.log_id,
        )
        return False

    def _send_message(self, receive_id: str, receive_id_type: str, msg_type: str, content: JsonDict) -> Optional[JsonDict]:
        """
        调用飞书 IM API 发送消息，并返回统一结果结构。
        """
        if not self._api_client:
            raise RuntimeError("飞书客户端未初始化")

        response = self._api_client.create_message(
            receive_id_type=receive_id_type,
            receive_id=receive_id,
            msg_type=msg_type,
            content=json.dumps(content, ensure_ascii=False),
            uuid=str(uuid.uuid4()),
        )
        if not response.success():
            logger.error(
                "飞书消息发送失败：code=%s, msg=%s, log_id=%s",
                response.code,
                response.msg,
                response.log_id,
            )
            return None

        data = response.data
        logger.info(
            "_send_message 飞书回复消息成功：message_id=%s",
            data.get("message_id"),
        )
        return {
            "success": True,
            "message_id": data.get("message_id"),
            "chat_id": data.get("chat_id"),
            "msg_type": data.get("msg_type"),
        }

    def _reply_message(
            self,
            message_id: str,
            msg_type: str,
            content: JsonDict,
            reply_in_thread: bool = False,
    ) -> Optional[JsonDict]:
        """
        按原消息回复，保持飞书会话中的引用关系。
        """
        if not self._api_client:
            raise RuntimeError("飞书客户端未初始化")

        response = self._api_client.reply_message(
            message_id=message_id,
            msg_type=msg_type,
            content=json.dumps(content, ensure_ascii=False),
            reply_in_thread=reply_in_thread,
            uuid=str(uuid.uuid4()),
        )
        if not response.success():
            logger.error(
                "飞书回复消息失败：code=%s, msg=%s, log_id=%s",
                response.code,
                response.msg,
                response.log_id,
            )
            return None

        data = response.data
        logger.info(
            "_reply_message 飞书回复消息成功：message_id=%s",
            data.get("message_id"),
        )
        return {
            "success": True,
            "message_id": data.get("message_id"),
            "chat_id": data.get("chat_id"),
            "msg_type": data.get("msg_type"),
            "root_id": data.get("root_id"),
            "parent_id": data.get("parent_id"),
            "thread_id": data.get("thread_id"),
        }

    @staticmethod
    def _guess_file_type(file_path: Path) -> str:
        """
        映射飞书支持的文件类型，其余扩展名按通用文件上传。
        """
        suffix = file_path.suffix.lower().lstrip(".")
        if suffix == "opus":
            return "opus"
        if suffix == "mp4":
            return "mp4"
        if suffix in {"pdf", "doc", "xls", "ppt"}:
            return suffix
        return "stream"

    def _upload_image(self, file_path: Path) -> Optional[str]:
        """
        上传本地图片，返回消息与卡片可引用的图片标识。
        """
        if not self._api_client:
            return None
        response = self._api_client.upload_image(file_path)
        if not response.success():
            logger.error(
                "飞书图片上传失败：code=%s, msg=%s, log_id=%s",
                response.code,
                response.msg,
                response.log_id,
            )
            return None
        return response.data.get("image_key")

    def _upload_file(self, file_path: Path, file_name: Optional[str] = None, duration: Optional[int] = None) -> \
            Optional[str]:
        """
        上传文件及其展示元数据，返回可用于发送消息的文件标识。
        """
        if not self._api_client:
            return None
        response = self._api_client.upload_file(
            file_path,
            file_type=self._guess_file_type(file_path),
            file_name=file_name or file_path.name,
            duration=duration,
        )
        if not response.success():
            logger.error(
                "飞书文件上传失败：code=%s, msg=%s, log_id=%s",
                response.code,
                response.msg,
                response.log_id,
            )
            return None
        return response.data.get("file_key")

    def download_image_bytes(self, image_key: str) -> Optional[Tuple[bytes, Optional[str], Optional[str]]]:
        """
        下载机器人上传的图片。

        :param image_key: 飞书图片标识
        :return: 内容字节、可选文件名和 MIME 类型的三元组；标识或客户端缺失及下载失败返回 None
        """
        if not self._api_client or not image_key:
            return None
        return self._api_client.download_image(image_key)

    def download_file_bytes(self, file_key: str) -> Optional[Tuple[bytes, Optional[str], Optional[str]]]:
        """
        下载机器人上传的文件。

        :param file_key: 飞书文件标识
        :return: 内容字节、可选文件名和 MIME 类型的三元组；标识或客户端缺失及下载失败返回 None
        """
        if not self._api_client or not file_key:
            return None
        return self._api_client.download_file(file_key)

    def download_message_resource_bytes(self, message_id: str, file_key: str, resource_type: str) -> Optional[
            Tuple[bytes, Optional[str], Optional[str]]]:
        """
        下载用户消息附带的资源。

        :param message_id: 原消息标识
        :param file_key: 资源标识
        :param resource_type: 资源类型，如 image、audio 或 file
        :return: 内容字节、可选文件名和 MIME 类型的三元组；必要参数或客户端缺失及下载失败返回 None
        """
        if not self._api_client or not message_id or not file_key:
            return None
        return self._api_client.download_message_resource(message_id, file_key, resource_type)

    def send_text(
            self,
            text: str,
            userid: Optional[str] = None,
            chat_id: Optional[str] = None,
            receive_id_type: Optional[str] = None,
            original_message_id: Optional[str] = None,
    ) -> Optional[JsonDict]:
        """
        发送纯文本，按原消息回复或按目标投递。

        :param text: 原样写入文本字段的正文
        :param userid: 显式用户标识；未提供用户和会话时回退到默认配置或已互动会话
        :param chat_id: 显式会话标识；接收类型为 chat_id 时优先使用
        :param receive_id_type: open_id、user_id 或 chat_id；未指定时依据已记录身份推断
        :param original_message_id: 原消息标识；非空时直接回复该消息，不按普通目标广播
        :return: 含 success、消息标识和会话标识的结果；失败时返回 success 为 False 的字典
        """
        try:
            if original_message_id:
                result = self._reply_message(
                    message_id=original_message_id,
                    msg_type="text",
                    content={"text": text},
                )
            else:
                result = self._send_with_fallback_broadcast(
                    "text",
                    {"text": text},
                    userid=userid,
                    chat_id=chat_id,
                    receive_id_type=receive_id_type,
                )
        except Exception as err:
            logger.error(f"飞书文本消息发送失败：{err}")
            return {"success": False}

        if not result:
            return {"success": False}
        result["chat_id"] = (
            result.get("chat_id") or chat_id
            or (self._user_chat_mapping.get(userid or "") if isinstance(userid, str) or not userid else None)
            or self._default_chat_id
        )
        return result

    def send_image(self, image: str, title: Optional[str] = None, text: Optional[str] = None,
                   userid: Optional[str] = None, chat_id: Optional[str] = None,
                   receive_id_type: Optional[str] = None, original_message_id: Optional[str] = None,
                   buttons: Optional[List[List[dict[str, Any]]]] = None) -> Optional[JsonDict]:
        """
        发送独立图片消息，说明和交互按钮另发卡片，保留原消息回复目标。

        :param image: HTTP(S)、Base64 或本地 JPG/PNG
        :param title: 图片说明标题
        :param text: 图片说明正文
        :param userid: 接收用户标识
        :param chat_id: 接收会话标识
        :param receive_id_type: 沿用宿主解析的 open_id、user_id 或 chat_id
        :param original_message_id: 原消息标识，非空时回复该消息
        :param buttons: 可选的交互按钮，随说明发送一次
        :return: 图片消息的发送结果；图片或说明失败时 success 为 False
        """
        with image_upload_file(image) as path:
            image_key = self._upload_image(path) if path is not None else None
            if not image_key:
                return {"success": False}
        if title or text or buttons:
            caption = self.send_notification(
                Message(title=title or (None if text else "图片"), text=text, buttons=buttons), userid=userid, chat_id=chat_id,
                receive_id_type=receive_id_type, original_message_id=original_message_id,
            )
            if not caption or not caption.get("success"):
                return {"success": False}
        if original_message_id:
            result = self._reply_message(original_message_id, "image", {"image_key": image_key})
        else:
            result = self._send_with_fallback_broadcast(
                "image", {"image_key": image_key}, userid=userid, chat_id=chat_id,
                receive_id_type=receive_id_type,
            )
        return result or {"success": False}

    def send_file(
            self,
            file_path: str,
            userid: Optional[str] = None,
            chat_id: Optional[str] = None,
            title: Optional[str] = None,
            text: Optional[str] = None,
            file_name: Optional[str] = None,
            receive_id_type: Optional[str] = None,
            original_message_id: Optional[str] = None,
    ) -> Optional[JsonDict]:
        """
        发送本地图片卡片或普通文件，必要时补发说明。

        发送过程保留本地文件。返回值代表附件或图片卡片发送结果，补充文本的结果不影响返回值。

        :param file_path: 本地普通文件路径；根据后缀判断是否发送图片卡片
        :param userid: 显式用户标识；未提供用户和会话时回退到默认配置或已互动会话
        :param chat_id: 显式会话标识；接收类型为 chat_id 时优先使用
        :param title: 图片卡片标题；普通文件发送后作为补充文本发送
        :param text: 图片卡片正文；普通文件发送后作为补充文本发送
        :param file_name: 普通文件的显示名称；为空时使用路径中的文件名
        :param receive_id_type: open_id、user_id 或 chat_id；未指定时依据已记录身份推断
        :param original_message_id: 原消息标识；非空时直接回复该消息，不按普通目标广播
        :return: 含 success、消息标识和会话标识的结果；失败时返回 success 为 False 的字典
        """
        local_file = Path(file_path)
        if not local_file.exists() or not local_file.is_file():
            logger.error(f"飞书附件不存在：{local_file}")
            return {"success": False}

        suffix = local_file.suffix.lower()
        is_image = suffix in self.IMAGE_SUFFIXES
        try:
            if is_image:
                image_key = self._upload_image(local_file)
                if not image_key:
                    return {"success": False}
                payload = self._build_card(
                    title=title,
                    text=text,
                    link=None,
                    buttons=None,
                    image_key=image_key,
                )
                if original_message_id:
                    result = self._reply_message(
                        message_id=original_message_id,
                        msg_type="interactive",
                        content=payload,
                    )
                else:
                    result = self._send_with_fallback_broadcast(
                        "interactive",
                        payload,
                        userid=userid,
                        chat_id=chat_id,
                        receive_id_type=receive_id_type,
                    )
            else:
                file_key = self._upload_file(local_file, file_name=file_name)
                if not file_key:
                    return {"success": False}
                if original_message_id:
                    result = self._reply_message(
                        message_id=original_message_id,
                        msg_type="file",
                        content={"file_key": file_key},
                    )
                else:
                    result = self._send_with_fallback_broadcast(
                        "file",
                        {"file_key": file_key},
                        userid=userid,
                        chat_id=chat_id,
                        receive_id_type=receive_id_type,
                    )
            if result and (title or text) and not is_image:
                self.send_text(
                    self._build_message_text(title=title, text=text),
                    userid=userid,
                    chat_id=chat_id,
                    receive_id_type=receive_id_type,
                    original_message_id=original_message_id,
                )
        except Exception as err:
            logger.error(f"飞书附件发送失败：{err}")
            return {"success": False}

        if not result:
            return {"success": False}
        result["chat_id"] = (
            result.get("chat_id") or chat_id
            or (self._user_chat_mapping.get(userid or "") if isinstance(userid, str) or not userid else None)
            or self._default_chat_id
        )
        return result

    def send_voice(
            self,
            voice_path: str,
            userid: Optional[str] = None,
            chat_id: Optional[str] = None,
            caption: Optional[str] = None,
            receive_id_type: Optional[str] = None,
            original_message_id: Optional[str] = None,
    ) -> Optional[JsonDict]:
        """
        上传并发送本地语音，可另外发送文字说明。

        :param voice_path: 本地语音文件路径；发送后保留源文件
        :param userid: 显式用户标识；未提供用户和会话时回退到默认配置或已互动会话
        :param chat_id: 显式会话标识；接收类型为 chat_id 时优先使用
        :param caption: 可选文字说明，其发送结果不影响语音返回值
        :param receive_id_type: open_id、user_id 或 chat_id；未指定时依据已记录身份推断
        :param original_message_id: 原消息标识；非空时直接回复该消息，不按普通目标广播
        :return: 含 success、消息标识和会话标识的结果；失败时返回 success 为 False 的字典
        """
        local_file = Path(voice_path)
        if not local_file.exists() or not local_file.is_file():
            logger.error(f"飞书语音文件不存在：{local_file}")
            return {"success": False}

        try:
            file_key = self._upload_file(local_file, file_name=local_file.name)
            if not file_key:
                return {"success": False}
            if original_message_id:
                result = self._reply_message(
                    message_id=original_message_id,
                    msg_type="audio",
                    content={"file_key": file_key},
                )
            else:
                result = self._send_with_fallback_broadcast(
                    "audio",
                    {"file_key": file_key},
                    userid=userid,
                    chat_id=chat_id,
                    receive_id_type=receive_id_type,
                )
            if result and caption:
                self.send_text(
                    caption,
                    userid=userid,
                    chat_id=chat_id,
                    receive_id_type=receive_id_type,
                    original_message_id=original_message_id,
                )
        except Exception as err:
            logger.error(f"飞书语音消息发送失败：{err}")
            return {"success": False}

        if not result:
            return {"success": False}
        result["chat_id"] = (
            result.get("chat_id") or chat_id
            or (self._user_chat_mapping.get(userid or "") if isinstance(userid, str) or not userid else None)
            or self._default_chat_id
        )
        return result

    def send_notification(
            self,
            message: Message,
            userid: Optional[Union[str, int]] = None,
            chat_id: Optional[str] = None,
            receive_id_type: Optional[str] = None,
            original_message_id: Optional[str] = None,
    ) -> Optional[JsonDict]:
        """
        发送通知卡片，符合条件的 Agent 正文使用流式卡片。

        普通报告可按段落拆成多个卡片，返回最后一个卡片的投递结果；每次广播至少一个会话成功即保留成功结果。

        :param message: 通知内容；Agent 消息无按钮和链接时使用流式卡片，图片另发
        :param userid: 显式用户标识；未提供用户和会话时回退到默认配置或已互动会话
        :param chat_id: 显式会话标识；接收类型为 chat_id 时优先使用
        :param receive_id_type: open_id、user_id 或 chat_id；未指定时依据已记录身份推断
        :param original_message_id: 原消息标识；非空时直接回复该消息，不按普通目标广播
        :return: 含 success、消息标识和会话标识的结果；失败时返回 success 为 False 的字典；流式卡片额外返回供更新使用的 metadata
        """
        is_streaming_agent_text = (
            message.mtype == MessageType.Agent
            and not message.buttons
            and not message.link
        )
        if is_streaming_agent_text:
            try:
                stream_image_urls: List[str] = []
                if message.image and self._is_external_image_url(message.image):
                    stream_image_urls.append(message.image)
                stream_image_urls.extend(self._extract_markdown_image_urls(message.text))
                result = self._send_streaming_card_message(
                    title=message.title,
                    text=message.text,
                    userid=userid,
                    chat_id=chat_id,
                    receive_id_type=receive_id_type,
                    original_message_id=original_message_id,
                )
            except Exception as err:
                logger.warn(f"飞书流式卡片发送失败：{err}")
                return {"success": False}
            if not result:
                return {"success": False}
            result["chat_id"] = (
                result.get("chat_id") or chat_id
                or (self._user_chat_mapping.get(userid or "") if isinstance(userid, str) or not userid else None)
                or self._default_chat_id
            )
            sent_image_urls = self._send_agent_streaming_images(
                stream_image_urls,
                userid=userid,
                chat_id=result.get("chat_id") or chat_id,
                receive_id_type=receive_id_type,
            )
            stream_meta = result.get("metadata", {}).get("feishu_streaming")
            if isinstance(stream_meta, dict):
                stream_meta["sent_image_urls"] = sent_image_urls
            return result

        image_key = self._upload_remote_image(message.image)
        payloads = self._build_notification_cards(message, image_key)
        try:
            for payload in payloads:
                if original_message_id:
                    result = self._reply_message(
                        message_id=original_message_id,
                        msg_type="interactive",
                        content=payload,
                    )
                else:
                    result = self._send_with_fallback_broadcast(
                        "interactive",
                        payload,
                        userid=userid,
                        chat_id=chat_id,
                        receive_id_type=receive_id_type,
                    )
                if not result:
                    return {"success": False}
        except Exception as err:
            logger.error(f"飞书通知发送失败：{err}")
            return {"success": False}

        if not result:
            return {"success": False}
        result["chat_id"] = (
            result.get("chat_id") or chat_id
            or (self._user_chat_mapping.get(userid or "") if isinstance(userid, str) or not userid else None)
            or self._default_chat_id
        )
        return result

    def send_tracked_notification(
        self, message: Message, target: tuple[str | None, str | None, str | None], *, nonce: str,
        receipt: DeliveryReceipt, part_sender: DeliveryPartSender, plan: DeliveryPartPlanner,
    ) -> bool:
        """
        保存明确的飞书地址类型及卡片分段，重试时复用平台去重标识。

        :param message: 待投递的卡片内容
        :param target: 显式用户、会话及接收标识类型
        :param nonce: 业务事件与连接身份组成的稳定标识
        :param receipt: 记录各卡片的确认结果
        :param part_sender: 发送前核对当前分段
        :param plan: 提交前保存解析后的完整清单
        :return: 全部卡片得到确认时返回 True
        """
        original = str(message.original_message_id) if message.original_message_id and not message.private_delivery else None
        address = (original, "reply") if original is not None else self._resolve_target(*target)
        if address is None:
            receipt(None, 0, "skipped", "no_target")
            return False
        receive_id, receive_type = address
        typed_target = f"{receive_type}:{receive_id}"
        parts = self._tracked_notification_parts(message, address)
        plan(tuple((typed_target, part, content) for part, (content, _) in enumerate(parts)))
        confirmed = True
        for part, (content, submit) in enumerate(parts):
            dedup = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{nonce}:{typed_target}:{message.attachment_part_offset + part}"))
            status, code = part_sender(
                typed_target, part, content, confirmed, partial(submit, dedup),
            )
            receipt(typed_target, part, status, code)
            confirmed = confirmed and status == "confirmed"
        return bool(parts) and confirmed

    def _tracked_notification_parts(self, message: Message, address: tuple[str, str]) -> list[_NotificationPart]:
        """
        生成保留封面与附件说明的飞书分段清单。
        """
        if message.native_image and message.image:
            return self._tracked_native_image(message, address)
        local_path = message.file_path or message.voice_path
        if not local_path:
            return self._tracked_cards(message, address)
        if message.file_path and message.image:
            cards = self._tracked_cards(message, address)
            attachment = message.model_copy(update={"title": None, "text": None})
            return cards + self._tracked_attachment_parts(attachment, address, Path(local_path))
        return self._tracked_attachment_parts(message, address, Path(local_path))

    def _tracked_native_image(self, message: Message, address: tuple[str, str]) -> list[_NotificationPart]:
        """
        将原图与携带正文和按钮的说明分别登记，使用同一接收地址。
        """
        image = load_image(message.image or "")
        parts = []
        if message.title or message.text or message.buttons:
            caption = message.model_copy(update={"image": None, "native_image": False, "link": None})
            parts.extend(self._tracked_cards(caption, address))
        signature = json.dumps(("native-image", sha256(image[0]).hexdigest() if image else None))
        parts.append((signature, partial(self._submit_tracked_native_image, address, image)))
        return parts

    def _submit_tracked_native_image(
        self, address: tuple[str, str], image: tuple[bytes, str] | None, dedup: str,
    ) -> DeliveryPartOutcome:
        """
        在分段获准提交后上传已冻结的原图字节。
        """
        if image is None:
            return "permanent_failure", "attachment_unavailable"
        with image_upload_bytes(image) as path:
            key = self._upload_image(path)
        if not key:
            return "retryable_failure", "attachment_upload_failed"
        return self._submit_tracked_message(address, "image", json.dumps({"image_key": key}), dedup)

    def _tracked_cards(self, message: Message, address: tuple[str, str]) -> list[_NotificationPart]:
        """
        将渲染后的卡片与原始封面绑定，不让临时图片标识改变投递身份。
        """
        image_key = _TRACKED_IMAGE_PLACEHOLDER if message.image else None
        payloads = [json.dumps(payload, ensure_ascii=False, sort_keys=True)
                    for payload in self._build_notification_cards(message, image_key)]
        uploaded_key: str | None = None

        def send_card(payload: str, dedup: str) -> DeliveryPartOutcome:
            """
            上传封面后只提交已获准发送的卡片。
            """
            nonlocal uploaded_key
            if message.image:
                if uploaded_key is None:
                    uploaded_key = self._upload_remote_image(message.image)
                if not uploaded_key:
                    return "retryable_failure", "image_upload_failed"
                payload = self._tracked_card_content(payload, uploaded_key, image_key)
            return self._submit_tracked_message(address, "interactive", payload, dedup)

        return [
            (self._tracked_card_content(payload, message.image, image_key),
             partial(send_card, payload))
            for payload in payloads
        ]

    def _tracked_attachment_parts(
        self, message: Message, address: tuple[str, str], source: Path,
    ) -> list[_NotificationPart]:
        """
        为本地附件和附加正文分别创建同一地址上的有序分段。
        """
        if message.file_path:
            is_image = source.suffix.lower() in self.IMAGE_SUFFIXES
            kind = "interactive" if is_image else "file"
            caption = message.text if is_image else (
                self._build_message_text(message.title, message.text) if message.title or message.text else None
            )
        else:
            kind = "audio"
            caption = message.voice_caption
        title = message.title if kind == "interactive" else None
        name = message.file_name or source.name
        try:
            if not source.is_file():
                raise FileNotFoundError
            with source.open("rb") as stream:
                digest = file_digest(stream, "sha256").hexdigest()
        except OSError:
            digest = None
        content = json.dumps((kind, digest, name, title, caption), ensure_ascii=False)
        parts: list[_NotificationPart] = [(
            content,
            partial(self._submit_tracked_attachment, address, source, name, kind, title, caption, digest),
        )]
        if kind != "interactive" and caption:
            payload = json.dumps({"text": caption}, ensure_ascii=False)
            parts.append((payload, partial(self._submit_tracked_message, address, "text", payload)))
        return parts

    def _submit_tracked_attachment(
        self, address: tuple[str, str], source: Path, name: str, kind: str, title: str | None, caption: str | None,
        digest: str | None, dedup: str,
    ) -> DeliveryPartOutcome:
        """
        在附件获准提交后上传素材，并记录实际发送确认。
        """
        if digest is None or not source.is_file():
            return "permanent_failure", "attachment_unavailable"
        if kind == "interactive":
            image_key = self._upload_image(source)
            if not image_key:
                return "retryable_failure", "attachment_upload_failed"
            payload = self._build_card(title=title, text=caption, link=None, buttons=None, image_key=image_key)
        else:
            file_key = self._upload_file(source, file_name=name)
            if not file_key:
                return "retryable_failure", "attachment_upload_failed"
            payload = {"file_key": file_key}
        return self._submit_tracked_message(address, kind, json.dumps(payload, ensure_ascii=False), dedup)

    @staticmethod
    def _tracked_card_content(payload: str, image_reference: str | None, image_key: str | None) -> str:
        """
        用当前阶段的源地址或平台图片标识替换卡片的预留字段。
        """
        if not image_key:
            return payload
        return payload.replace(
            f'"img_key": {json.dumps(image_key, ensure_ascii=False)}',
            f'"img_key": {json.dumps(image_reference, ensure_ascii=False)}',
        )

    def _submit_tracked_message(
        self, address: tuple[str, str], message_type: str, payload: str, dedup: str,
    ) -> DeliveryPartOutcome:
        """
        在明确地址提交一个分段，并保留平台返回的消息引用。
        """
        if not self._api_client:
            return "retryable_failure", "client_unavailable"
        if address[1] == "reply":
            response = self._api_client.reply_message(
                message_id=address[0], msg_type=message_type, content=payload, reply_in_thread=False, uuid=dedup,
            )
        else:
            response = self._api_client.create_message(
                receive_id_type=address[1], receive_id=address[0], msg_type=message_type, content=payload, uuid=dedup,
            )
        message_id = response.data.get("message_id")
        if response.success() and isinstance(message_id, str) and message_id:
            return "confirmed", None, message_id
        if response.code == 99991400:
            return "retryable_failure", "rate_limited"
        if response.code not in {0, NETWORK_ERROR_CODE}:
            return "permanent_failure", "platform_rejected"
        return "unknown", "response_unconfirmed"

    @staticmethod
    def _card_table_cell(value: Any) -> str:
        """
        将字段文本压平为飞书原生表格单元格可展示的单行纯文本。

        :param value: 字段名称或字段值
        :return: 保留普通标点、阻断提醒且不含换行的文本
        """
        text = str(value or "").replace("@", "@\u200b")
        return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()

    @classmethod
    def _field_table_rows(
            cls, fields: List[NotificationField],
    ) -> Tuple[List[JsonDict], List[Dict[str, str]]]:
        """
        按通知模板预览规则生成飞书原生表格的列与行配置。

        相邻的非整行字段两两并排为四列表格；不存在并排字段时使用两列表格。

        :param fields: 结构化通知字段列表
        :return: 飞书 table 组件的 columns 与 rows 配置
        """
        grouped: List[List[NotificationField]] = []
        for field in fields:
            if not field.label and not field.value:
                continue
            if (not field.full_width and grouped and len(grouped[-1]) == 1
                    and not grouped[-1][0].full_width):
                grouped[-1].append(field)
            else:
                grouped.append([field])
        paired = any(len(row) == 2 for row in grouped)
        if not paired:
            columns = [
                {"name": "label", "display_name": "字段", "data_type": "text", "width": "25%"},
                {"name": "value", "display_name": "值", "data_type": "text", "width": "75%"},
            ]
            plain_rows = [
                {"label": cls._card_table_cell(field.label), "value": cls._card_table_cell(field.value)}
                for row in grouped for field in row
            ]
            return columns, plain_rows
        columns = [
            {"name": "label_1", "display_name": "字段", "data_type": "text", "width": "20%"},
            {"name": "value_1", "display_name": "值", "data_type": "text", "width": "30%"},
            {"name": "label_2", "display_name": "字段", "data_type": "text", "width": "20%"},
            {"name": "value_2", "display_name": "值", "data_type": "text", "width": "30%"},
        ]
        rows: List[Dict[str, str]] = []
        for row in grouped:
            cells = {
                "label_1": cls._card_table_cell(row[0].label),
                "value_1": cls._card_table_cell(row[0].value),
                "label_2": cls._card_table_cell(row[1].label) if len(row) == 2 else "",
                "value_2": cls._card_table_cell(row[1].value) if len(row) == 2 else "",
            }
            rows.append(cells)
        return columns, rows

    @staticmethod
    def _build_field_table(columns: List[JsonDict], rows: List[Dict[str, str]]) -> JsonDict:
        """
        构建单个飞书 JSON 2.0 原生表格组件。

        :param columns: 字段表格的列定义
        :param rows: 字段表格的行数据
        :return: 飞书 table 组件配置
        """
        return {
            "tag": "table",
            "page_size": len(rows),
            "row_height": "auto",
            "header_style": {
                "text_align": "left",
                "text_size": "normal",
                "background_style": "grey",
                "text_color": "default",
                "bold": True,
                "lines": 1,
            },
            "columns": columns,
            "rows": rows,
        }

    def _field_tables(
            self,
            columns: List[JsonDict],
            rows: List[Dict[str, str]],
            fits: Callable[[List[JsonDict], Optional[str]], bool],
    ) -> Optional[List[JsonDict]]:
        """
        将字段行按单表行数与卡片预算拆分为原生表格组件。

        :param columns: 字段表格的列定义
        :param rows: 字段表格的行数据
        :param fits: 判断组件与正文是否满足卡片字节预算
        :return: 表格组件列表；单行字段超限时返回 None
        """
        tables: List[JsonDict] = []
        current_rows: List[Dict[str, str]] = []
        for row in rows:
            candidate_rows = [*current_rows, row]
            if len(candidate_rows) <= self._CARD_TABLE_PAGE_SIZE:
                candidate = self._build_field_table(columns, candidate_rows)
                if fits([candidate], None):
                    current_rows = candidate_rows
                    continue
            single = self._build_field_table(columns, [row])
            if not fits([single], None):
                return None
            if current_rows:
                tables.append(self._build_field_table(columns, current_rows))
            current_rows = [row]
        if current_rows:
            tables.append(self._build_field_table(columns, current_rows))
        return tables

    def _field_card_specs(
            self,
            tables: List[JsonDict],
            text_chunks: List[str],
            fits: Callable[[List[JsonDict], Optional[str]], bool],
    ) -> Optional[List[Tuple[List[JsonDict], List[str]]]]:
        """
        按单卡表格上限与字节预算组合表格和正文分页。

        :param tables: 字段表格组件列表
        :param text_chunks: 正文分段列表
        :param fits: 判断卡片内容是否满足字节预算
        :return: 每张卡片的表格与正文配置；无法容纳时返回 None
        """
        units: List[Tuple[str, Any]] = [("table", table) for table in tables]
        units.extend(("text", chunk) for chunk in text_chunks)
        card_specs: List[Tuple[List[JsonDict], List[str]]] = []
        current_tables: List[JsonDict] = []
        current_texts: List[str] = []
        for kind, unit in units:
            candidate_tables = [*current_tables, unit] if kind == "table" else current_tables
            candidate_texts = [*current_texts, unit] if kind == "text" else current_texts
            candidate_text = "\n\n".join(candidate_texts) if candidate_texts else None
            if (len(candidate_tables) <= self._CARD_TABLE_LIMIT
                    and fits(candidate_tables, candidate_text)):
                current_tables, current_texts = candidate_tables, candidate_texts
                continue
            if current_tables or current_texts:
                card_specs.append((current_tables, current_texts))
            if kind == "table":
                current_tables, current_texts = [unit], []
            else:
                current_tables, current_texts = [], [unit]
            if not fits(current_tables, "\n\n".join(current_texts) if current_texts else None):
                return None
        if current_tables or current_texts:
            card_specs.append((current_tables, current_texts))
        return card_specs

    def _build_rich_field_cards(
            self, message: Message, image_key: Optional[str],
    ) -> Optional[List[JsonDict]]:
        """
        将结构化通知字段渲染为飞书卡片原生表格组件，并按字节预算分组卡片。

        :param message: 含结构化通知字段的消息
        :param image_key: 已上传的封面标识
        :return: 使用原生表格的卡片列表；无字段或单行字段超限时返回 None 以回退到 Markdown 正文
        """
        content = message.rich_content
        if content is None or not any(field.label or field.value for field in content.fields):
            return None
        columns, rows = self._field_table_rows(content.fields)
        if not rows:
            return None
        body_content = NotificationContent(blocks=content.blocks, links=content.links, footer=content.footer)
        body = body_content.render(NotificationTextFormat.CARD_MARKDOWN)
        heading = message.title or "MoviePilot"
        digits = "9" * max(1, len(str(len(body) + len(rows))))

        def fits(tables: List[JsonDict], text: Optional[str]) -> bool:
            """
            按含分页标题、图片、链接和按钮的实际 JSON 测量卡片容量。
            """
            card = self._build_card(
                f"{heading}（{digits}/{digits}）", text, message.link, message.buttons, image_key, tables,
            )
            return len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= self._NOTIFICATION_CARD_BYTES

        tables = self._field_tables(columns, rows, fits)
        if tables is None:
            return None
        text_chunks = self._notification_card_texts(body, lambda text: fits([], text)) if body else []
        card_specs = self._field_card_specs(tables, text_chunks, fits)
        if card_specs is None:
            return None
        total = len(card_specs)
        return [self._build_card(
            title=f"{heading}（{index + 1}/{total}）" if total > 1 else message.title,
            text="\n\n".join(texts) if texts else None,
            link=message.link,
            buttons=message.buttons,
            image_key=image_key,
            content_elements=card_tables or None,
        ) for index, (card_tables, texts) in enumerate(card_specs)]

    def _build_notification_cards(self, message: Message, image_key: Optional[str]) -> List[JsonDict]:
        """
        按实际卡片字节拆分通知，优先保持段落完整并为分页标题留出空间。

        :param message: 原通知与可选的渠道专用富文本
        :param image_key: 已上传的封面标识
        :return: 保留标题、链接和按钮的卡片列表
        """
        field_cards = self._build_rich_field_cards(message, image_key)
        if field_cards is not None:
            return field_cards
        body = message.channel_text(NotificationChannel.Feishu) or message.text
        original = self._build_card(message.title, body, message.link, message.buttons, image_key)
        if not body or len(json.dumps(original, ensure_ascii=False).encode("utf-8")) <= self._NOTIFICATION_CARD_BYTES:
            return [original]

        heading = message.title or "MoviePilot"
        digits = "9" * len(str(len(body)))

        def fits(text: str) -> bool:
            """
            按含分页标题、图片、链接与按钮的实际 JSON 测量容量。
            """
            card = self._build_card(f"{heading}（{digits}/{digits}）", text, message.link, message.buttons, image_key)
            return len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= self._NOTIFICATION_CARD_BYTES

        texts = self._notification_card_texts(body, fits)
        total = len(texts)
        return [self._build_card(
            title=f"{heading}（{index + 1}/{total}）" if total > 1 else message.title,
            text=text, link=message.link, buttons=message.buttons, image_key=image_key,
        ) for index, text in enumerate(texts)]

    def _notification_card_texts(self, body: str, fits: Callable[[str], bool]) -> list[str]:
        """
        先按段落成组，单段超出容量时再按 Unicode 字符分片。
        """
        groups: list[str] = []
        current: list[str] = []
        for paragraph in body.split("\n\n"):
            if current and not fits("\n\n".join([*current, paragraph])):
                groups.append("\n\n".join(current))
                current = []
            if not fits(paragraph):
                pieces = self._split_notification_paragraph(paragraph, fits)
                if pieces is None:
                    # 卡片固定字段过大，交给平台拒绝，不能静默丢掉正文或操作按钮。
                    return [body]
                groups.extend(pieces[:-1])
                current.append(pieces[-1])
            else:
                current.append(paragraph)
        if current:
            groups.append("\n\n".join(current))
        return groups

    def _split_notification_paragraph(
        self, paragraph: str, fits: Callable[[str], bool],
    ) -> list[str] | None:
        """
        用二分查找找到每个分片的最长前缀，避免拆开单个多字节字符。
        """
        parts: list[str] = []
        start = 0
        while start < len(paragraph):
            low, high = start, min(start + self._NOTIFICATION_CARD_BYTES, len(paragraph))
            while low < high:
                middle = (low + high + 1) // 2
                if fits(paragraph[start:middle]):
                    low = middle
                else:
                    high = middle - 1
            if low == start:
                return None
            parts.append(paragraph[start:low])
            start = low
        return parts or None

    def edit_message(self, message_id: str, title: Optional[str] = None, text: Optional[str] = None,
                     buttons: Optional[List[List[JsonDict]]] = None, metadata: Optional[JsonDict] = None,
                     chat_id: Optional[str] = None) -> bool:
        """
        更新普通交互卡片或继续写入流式正文。

        :param message_id: 普通卡片的消息标识
        :param title: 普通卡片的新标题；流式更新不修改标题
        :param text: 完整的新正文
        :param buttons: 普通卡片按钮；非空时不走流式更新
        :param metadata: 流式状态，序号、重试时间和已发送图片列表会被原地修改
        :param chat_id: 流式更新补发图片使用的会话
        :return: 卡片内容更新成功返回 True；客户端缺失、退避等待或接口业务失败返回 False
        """
        if not self._api_client:
            return False

        stream_meta = (metadata or {}).get("feishu_streaming") if isinstance(metadata, dict) else None
        if isinstance(stream_meta, dict) and not buttons:
            card_id = str(stream_meta.get("card_id") or "").strip()
            element_id = str(stream_meta.get("element_id") or self.STREAM_CARD_BODY_ELEMENT_ID).strip()
            if card_id and element_id:
                content = self._escape_card_text(
                    self._strip_streaming_markdown_images(text)
                ).strip()
                if self._update_streaming_card_content(
                        card_id=card_id,
                        element_id=element_id,
                        content=content or " ",
                        stream_meta=stream_meta,
                ):
                    stream_image_urls = self._extract_markdown_image_urls(text)
                    stream_meta["sent_image_urls"] = self._send_agent_streaming_images(
                        stream_image_urls,
                        chat_id=chat_id,
                        sent_image_urls=stream_meta.get("sent_image_urls") or [],
                    )
                    return True
                return False

        card = self._build_card(title=title, text=text, link=None, buttons=buttons)
        try:
            response = self._api_client.patch_message(
                message_id, json.dumps(card, ensure_ascii=False)
            )
            if response.success():
                return True
            logger.error(
                "飞书消息更新失败：code=%s, msg=%s, log_id=%s",
                response.code,
                response.msg,
                response.log_id,
            )
        except Exception as err:
            logger.error(f"飞书消息更新失败：{err}")
        return False

    def add_message_reaction(
            self,
            message_id: str,
            emoji_type: str,
    ) -> Optional[str]:
        """
        为原消息添加指定表情回应。

        :param message_id: 目标消息标识
        :param emoji_type: 飞书表情名称
        :return: 成功回应标识；参数或客户端缺失及接口失败返回 None
        """
        if not self._api_client or not message_id or not emoji_type:
            return None

        try:
            response = self._api_client.create_message_reaction(message_id, emoji_type)
            if not response.success():
                logger.error(
                    "飞书消息表情添加失败：message_id=%s, emoji_type=%s, code=%s, msg=%s, log_id=%s",
                    message_id,
                    emoji_type,
                    response.code,
                    response.msg,
                    response.log_id,
                )
                return None
            return response.data.get("reaction_id")
        except Exception as err:
            logger.error(f"飞书消息表情添加失败：{err}")
            return None

    def delete_message_reaction(self, message_id: str, reaction_id: str) -> bool:
        """
        删除原消息上的指定回应。

        :param message_id: 目标消息标识
        :param reaction_id: 待删除的回应标识
        :return: 接口报告删除成功返回 True，否则返回 False
        """
        if not self._api_client or not message_id or not reaction_id:
            return False

        try:
            response = self._api_client.delete_message_reaction(message_id, reaction_id)
            if response.success():
                return True
            logger.error(
                "飞书消息表情删除失败：message_id=%s, reaction_id=%s, code=%s, msg=%s, log_id=%s",
                message_id,
                reaction_id,
                response.code,
                response.msg,
                response.log_id,
            )
        except Exception as err:
            logger.error(f"飞书消息表情删除失败：{err}")
        return False

    def send_medias_message(
            self,
            message: Message,
            medias: List[MediaInfo],
            userid: Optional[str] = None,
            chat_id: Optional[str] = None,
            receive_id_type: Optional[str] = None,
    ) -> Optional[JsonDict]:
        """
        将前 10 个媒体候选项渲染为通知卡片。

        :param message: 原通知标题、图片、按钮、链接和目标
        :param medias: 按输入顺序展示的媒体候选项
        :param userid: 显式用户标识；未提供用户和会话时回退到默认配置或已互动会话
        :param chat_id: 显式会话标识；接收类型为 chat_id 时优先使用
        :param receive_id_type: open_id、user_id 或 chat_id；未指定时依据已记录身份推断
        :return: 含 success、消息标识和会话标识的结果；失败时返回 success 为 False 的字典
        """
        lines = []
        image = message.image
        for index, media in enumerate(medias[:10], start=1):
            if not image:
                image = media.get_message_image()
            title = getattr(media, "title_year", None) or getattr(media, "title", None) or "未知媒体"
            lines.append(f"{index}. {title}")
        proxy_message = Message(
            title=message.title,
            text="\n".join(lines),
            image=image,
            link=message.link,
            buttons=message.buttons,
            userid=message.userid,
            targets=message.targets,
        )
        return self.send_notification(
            proxy_message,
            userid=userid or message.userid,
            chat_id=chat_id,
            receive_id_type=receive_id_type,
        )

    def send_torrents_message(
            self,
            message: Message,
            torrents: List[Context],
            userid: Optional[str] = None,
            chat_id: Optional[str] = None,
            receive_id_type: Optional[str] = None,
    ) -> Optional[JsonDict]:
        """
        将前 10 个种子候选项渲染为通知卡片。

        每项显示站点、标题、大小和做种数；缺失或为零的详情不展示，保留输入顺序与选择序号。

        :param message: 原通知标题、按钮、链接和目标
        :param torrents: 含种子信息的候选上下文
        :param userid: 显式用户标识；未提供用户和会话时回退到默认配置或已互动会话
        :param chat_id: 显式会话标识；接收类型为 chat_id 时优先使用
        :param receive_id_type: open_id、user_id 或 chat_id；未指定时依据已记录身份推断
        :return: 含 success、消息标识和会话标识的结果；失败时返回 success 为 False 的字典
        """
        lines = []
        for index, torrent in enumerate(torrents[:10], start=1):
            torrent_info = getattr(torrent, "torrent_info", None)
            title = getattr(torrent_info, "title", None) or getattr(torrent_info, "site_name", None) or "未知种子"
            site_name = getattr(torrent_info, "site_name", None)
            size = getattr(torrent_info, "size", None)
            seeders = getattr(torrent_info, "seeders", None)
            site_prefix = f"【{site_name}】" if site_name else " "
            details = [f"{index}.{site_prefix}{title}"]
            if size:
                details.append(size_tools.format_compact_size(size))
            if seeders:
                details.append(f"{seeders}↑")
            lines.append(" ".join(details))
        proxy_message = Message(
            title=message.title,
            text="\n".join(lines),
            link=message.link,
            buttons=message.buttons,
            userid=message.userid,
            targets=message.targets,
        )
        return self.send_notification(
            proxy_message,
            userid=userid or message.userid,
            chat_id=chat_id,
            receive_id_type=receive_id_type,
        )
