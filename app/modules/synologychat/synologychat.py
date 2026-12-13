"""
通过群晖 Chat Webhook 发送消息并查询机器人可见用户。
"""

import json
import re
from functools import partial
from threading import Lock
from typing import List, Optional
from urllib.parse import quote

from app.adapters.network.http import RequestUtils
from app.application.messaging.image import build_synologychat_image_url
from app.domain.context import Context, MediaInfo
from app.domain.metainfo import MetaInfo
from app.foundation import size as size_tools
from app.foundation import url as url_tools
from app.runtime.log import logger
from app.schemas.delivery import DeliveryPartPlanner, DeliveryPartSender, DeliveryReceipt, DeliveryStatus

lock = Lock()


def _detail_link_enabled(value: object) -> bool:
    """
    解析连接配置中的快捷跳转开关，兼容布尔、数字和字符串形态。

    :param value: 连接 provider_config 中的原始值
    :return: 缺省或无法识别时返回 True，保持附带「查看详情」的既有行为
    """
    if value is None or value == "":
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in {"false", "0", "off", "no"}


class SynologyChat:
    """
    管理群晖 Chat 机器人凭据并发送文本和资源列表。
    """

    # 连接级「查看详情」开关的默认值；测试替身直接构造实例时同样保持既有行为。
    _detail_link = True

    def __init__(self, SYNOLOGYCHAT_WEBHOOK: Optional[str] = None, SYNOLOGYCHAT_TOKEN: Optional[str] = None,
                 SYNOLOGYCHAT_DETAIL_LINK: object = None, **kwargs: object) -> None:
        """
        保存群晖机器人凭据，配置完整时创建 HTTP 客户端。

        缺少任一凭据时保留禁用状态，不执行网络请求。

        :param SYNOLOGYCHAT_WEBHOOK: 发送消息的 Webhook 地址
        :param SYNOLOGYCHAT_TOKEN: 机器人认证令牌，供入站校验和用户查询共用
        :param SYNOLOGYCHAT_DETAIL_LINK: 是否在通知正文附带「查看详情」，缺省开启
        :param kwargs: 兼容通知配置中的其他字段，当前忽略
        """
        self._webhook_url = ""
        self._token: Optional[str] = None
        self._domain: Optional[str] = None
        self._detail_link = _detail_link_enabled(SYNOLOGYCHAT_DETAIL_LINK)
        if not SYNOLOGYCHAT_WEBHOOK or not SYNOLOGYCHAT_TOKEN:
            logger.error("SynologyChat配置不完整！")
            return
        self._req = RequestUtils(content_type="application/x-www-form-urlencoded")
        self._webhook_url = SYNOLOGYCHAT_WEBHOOK
        self._token = SYNOLOGYCHAT_TOKEN
        if self._webhook_url:
            self._domain = url_tools.base_url(self._webhook_url)

    def check_token(self, token: Optional[str]) -> bool:
        """
        仅接受已配置机器人令牌，缺失配置和缺失入站令牌均不能通过认证。
        """
        return self._token is not None and token == self._token

    def get_state(self) -> bool:
        """
        通过机器人用户查询检查服务是否可用。

        :return: 配置完整且查询到至少一个未删除用户时返回 True
        """
        if not self._webhook_url or not self._token:
            return False
        ret = self.__get_bot_users()
        if ret:
            return True
        return False

    def send_msg(self, title: Optional[str], text: Optional[str] = None, image: Optional[str] = None,
                 userid: Optional[str] = None, link: Optional[str] = None) -> Optional[bool]:
        """
        向指定用户或机器人全部可见用户发送消息。

        仅在平台明确拒绝带图请求时重发正文；请求结果不确定时不重试，避免重复通知。

        :param title: 消息标题，可与正文择一提供；为空时只发送正文
        :param text: 消息正文
        :param image: 可选图片下载地址
        :param userid: 指定数字用户标识；为空时查询机器人全部可见用户
        :param link: 兼容调用参数；当前不附进正文，避免群晖 Chat 抓取链接预览
        :return: 发送成功返回 True；配置、内容、用户查询或发送失败时返回 False
        """
        if not title and not text:
            logger.error("标题和内容不能同时为空")
            return False
        if not self._webhook_url or not self._token:
            return False
        try:
            payload_data = self._message_payload(title, text, image, None)
            if userid:
                payload_data['user_ids'] = [int(userid)]
            else:
                userids = self.__get_bot_users()
                if not userids:
                    logger.error("SynologyChat机器人没有对任何用户可见")
                    return False
                payload_data['user_ids'] = userids

            status, _ = self.__post_tracked_payload(payload_data)
            if status == "confirmed":
                return True
            if status == "permanent_failure" and payload_data.pop("file_url", None):
                logger.warning("SynologyChat拒绝带图消息，降级为纯文本重发")
                fallback_status, _ = self.__post_tracked_payload(payload_data)
                return fallback_status == "confirmed"
            return False

        except Exception as msg_e:
            logger.error(f"SynologyChat发送消息错误：{str(msg_e)}")
            return False

    @staticmethod
    def _render_caption(title: str | None, text: str | None) -> str:
        """
        渲染消息正文，供首次发送和带图降级重发复用。

        :param title: 消息标题，可包含换行并由首行充当标题
        :param text: 消息正文
        :return: 群晖 Chat 展示用的正文
        """
        if title and "\n" in title:
            title, continuation = title.split("\n", 1)
            text = "\n".join(part for part in (continuation, text) if part)
        caption = f"*{title}*\n{text}" if title and text else (title or text or "")
        return caption.replace("\n\n", "\n")

    @classmethod
    def _message_payload(
        cls, title: str | None, text: str | None, image: str | None, link: str | None,
        *, detail_link: bool = True, resolve_image: bool = True,
    ) -> dict[str, object]:
        """
        渲染统一消息为群晖 Chat Webhook 请求体。

        群晖 Chat 不渲染 Markdown 链接，改用与列表消息一致的 Slack 语法；图片
        地址不满足群晖校验时由 ``build_synologychat_image_url`` 改写为限时中转地址。
        需要稳定内容摘要的 Outbox 分段计划可关闭 ``resolve_image``，把随机中转凭证
        推迟到实际提交前再签发。

        :param title: 消息标题
        :param text: 消息正文
        :param image: 可选图片下载地址
        :param link: 可选详情链接
        :param detail_link: 是否附带详情链接；关闭后不生成链接预览
        :param resolve_image: 是否立即将不合规图片改写为随机限时中转地址
        :return: Webhook 请求体
        """
        caption = cls._render_caption(title, text)
        if link and detail_link:
            caption = f"{caption}\n<{link}|查看详情>"
        payload: dict[str, object] = {"text": quote(caption)}
        file_url = build_synologychat_image_url(image) if resolve_image else image
        if file_url:
            payload["file_url"] = quote(file_url)
        return payload

    def send_tracked_chunks(
        self, title: str | None, texts: list[str | None], image: str | None, link: str | None, userid: str | None,
        *, broadcast: bool, receipt: DeliveryReceipt, part_sender: DeliveryPartSender, plan: DeliveryPartPlanner,
    ) -> bool:
        """
        按接收人拆分群晖 Chat 分段，并在明确拒绝带图请求时仅降级重发正文。

        :param title: 消息标题
        :param texts: 按顺序发送的正文分段
        :param image: 可选图片地址；不满足群晖规则时在实际提交前改写为限时凭证地址
        :param link: 可选详情链接
        :param userid: 指定接收人；广播时为空
        :param broadcast: userid 为空时是否查询并发送给全部可见用户
        :param receipt: 记录每个接收人分段的投递结果
        :param part_sender: 执行带确认状态的分段发送
        :param plan: 持久化本次投递的目标、分段和载荷
        :return: 所有目标的分段均确认送达时返回 True
        """
        if not self._webhook_url or not self._token:
            receipt(None, 0, "retryable_failure", "client_unavailable")
            return False
        target_ids = [userid] if userid else (self.__get_bot_users() if broadcast else [])
        targets = tuple(dict.fromkeys(int(item) for item in map(str, target_ids) if item.isascii() and item.isdecimal()))
        chunks = [
            self._message_payload(
                title, text, image, link, detail_link=self._detail_link, resolve_image=False,
            )
            for text in texts if title or text
        ]
        if not targets or not chunks:
            receipt(None, 0, "skipped", "no_target" if not targets else "empty_content")
            return False
        parts = [(f"user:{target}", index, {**payload, "user_ids": [target]})
                 for target in targets for index, payload in enumerate(chunks)]
        prepared = [(target, index, json.dumps(payload, sort_keys=True), payload) for target, index, payload in parts]
        plan(tuple((target, index, content) for target, index, content, _ in prepared))
        resolved_image: list[str] = []

        def submit_chunk(base_payload: dict[str, object]) -> tuple[DeliveryStatus, str | None]:
            """
            仅在真正提交前签发并复用本轮中转图片凭证，避免预检和重试破坏摘要一致性。
            """
            payload = base_payload
            if image:
                if not resolved_image:
                    resolved_image.append(build_synologychat_image_url(image) or image)
                payload = {**base_payload, "file_url": quote(resolved_image[0])}
            return self._post_tracked_chunk(payload, allow_text_fallback=True)

        confirmed_targets: dict[str, bool] = {}
        for target, index, content, payload in prepared:
            confirmed = confirmed_targets.get(target, True)
            status, code = part_sender(
                target, index, content, confirmed,
                partial(submit_chunk, payload),
            )
            confirmed_targets[target] = confirmed and status == "confirmed"
            receipt(target, index, status, code)
        return all(confirmed_targets.values())

    def _post_tracked_chunk(
        self, payload: dict[str, object], *, allow_text_fallback: bool = False,
    ) -> tuple[DeliveryStatus, str | None]:
        """
        按 HTTP 和业务响应判断当前群晖分段的确认状态。

        群晖 Chat 对不合规的 file_url 会返回 error 117 并丢弃整条消息；带图分段被
        平台拒绝时只重发正文，不把可能含媒体服务器凭据的原始图片地址写进聊天。

        :param payload: 已编码的分段请求体
        :param allow_text_fallback: 平台拒绝带图分段时是否允许降级为纯文本重发
        :return: 状态与稳定原因代码
        """
        status, code = self.__post_tracked_payload(payload)
        if status != "permanent_failure" or not allow_text_fallback or not payload.get("file_url"):
            return status, code
        logger.warning("SynologyChat带图消息被拒绝，降级为纯文本重发")
        fallback_payload = {key: value for key, value in payload.items() if key != "file_url"}
        fallback_status, fallback_code = self.__post_tracked_payload(fallback_payload)
        if fallback_status == "confirmed":
            return "confirmed", "image_text_fallback"
        return fallback_status, fallback_code

    def __post_tracked_payload(self, payload: dict[str, object]) -> tuple[DeliveryStatus, str | None]:
        """
        提交单条群晖 Webhook 请求并给出确认状态。

        :param payload: 已编码的分段请求体
        :return: 状态与稳定原因代码
        """
        response = self._req.post_res(
            url=self._webhook_url, data=f"payload={json.dumps(payload)}", allow_redirects=False,
        )
        if response is None:
            return "unknown", "response_unconfirmed"
        try:
            if response.status_code == 429:
                return "retryable_failure", "rate_limited"
            if response.status_code in {400, 401, 403, 404}:
                return "permanent_failure", "platform_rejected"
            if response.status_code != 200:
                return "unknown", "platform_unconfirmed"
            body = response.json()
            if not isinstance(body, dict):
                return "unknown", "response_unconfirmed"
            error = body.get("error")
            if isinstance(error, dict) and error.get("code"):
                return "permanent_failure", "platform_rejected"
            if body.get("success") is True:
                return "confirmed", None
            if body.get("success") is False:
                return "permanent_failure", "platform_rejected"
            return "unknown", "response_unconfirmed"
        except ValueError:
            return "unknown", "response_unconfirmed"
        finally:
            response.close()

    def send_medias_msg(self, medias: List[MediaInfo], userid: Optional[str] = None, title: Optional[str] = None) -> Optional[bool]:
        """
        将媒体条目组成带详情链接的列表消息。

        :param medias: 待展示媒体列表，不接受空列表
        :param userid: 数字用户标识；为空时发送给机器人全部可见用户
        :param title: 列表标题，必须提供非空值
        :return: 发送成功返回 True；输入、配置或发送失败返回 False
        """
        if not medias:
            return False
        if not self._webhook_url or not self._token:
            return False
        try:
            if not title or not isinstance(medias, list):
                return False
            image: Optional[str]
            index, image, caption = 1, "", "*%s*" % title
            for media in medias:
                if not image:
                    image = media.get_message_image()
                if media.vote_average:
                    caption = "%s\n%s. <%s|%s>\n_%s，%s_" % (caption,
                                                            index,
                                                            media.detail_link,
                                                            media.title_year,
                                                            f"类型：{media.type.value if media.type else ''}",
                                                            f"评分：{media.vote_average}")
                else:
                    caption = "%s\n%s. <%s|%s>\n_%s_" % (caption,
                                                         index,
                                                         media.detail_link,
                                                         media.title_year,
                                                         f"类型：{media.type.value if media.type else ''}")
                index += 1

            userids: List[object]
            if userid:
                userids = [int(userid)]
            else:
                userids = self.__get_bot_users()
            payload_data: dict[str, object] = {
                "text": quote(caption),
                "user_ids": userids
            }
            return self.__send_request(payload_data)

        except Exception as msg_e:
            logger.error(f"SynologyChat发送消息错误：{str(msg_e)}")
            return False

    def send_torrents_msg(self, torrents: List[Context],
                          userid: Optional[str] = None, title: Optional[str] = None, link: Optional[str] = None) -> Optional[bool]:
        """
        将种子上下文组成带站点和资源信息的列表消息。

        :param torrents: 待展示种子列表，不接受空列表
        :param userid: 数字用户标识；为空时发送给机器人全部可见用户
        :param title: 列表标题
        :param link: 兼容调用参数；当前循环会覆盖为最后一个种子的详情地址
        :return: 发送成功返回 True；配置缺失返回 None；空列表或发送失败返回 False
        """
        if not self._webhook_url or not self._token:
            return None

        if not torrents:
            return False

        try:
            index, caption = 1, "*%s*" % title
            for context in torrents:
                torrent = context.torrent_info
                if torrent is None:
                    continue
                site_name = torrent.site_name or ""
                meta = MetaInfo(torrent.title or "", torrent.description)
                link = torrent.page_url
                title = f"{meta.season_episode} " \
                    f"{meta.resource_term} " \
                    f"{meta.video_term} " \
                    f"{meta.release_group}"
                title = re.sub(r"\s+", " ", title).strip()
                free = torrent.volume_factor
                seeder = f"{torrent.seeders}↑"
                description = torrent.description
                caption = f"{caption}\n{index}.【{site_name}】<{link}|{title}> " \
                    f"{size_tools.format_compact_size(torrent.size)} {free} {seeder}\n" \
                    f"_{description}_"
                index += 1

            if link:
                caption = f"{caption}\n[查看详情]({link})"

            userids: List[object]
            if userid:
                userids = [int(userid)]
            else:
                userids = self.__get_bot_users()

            payload_data: dict[str, object] = {
                "text": quote(caption),
                "user_ids": userids
            }
            return self.__send_request(payload_data)
        except Exception as msg_e:
            logger.error(f"SynologyChat发送消息错误：{str(msg_e)}")
            return False

    def __get_bot_users(self) -> List[object]:
        """
        查询机器人可见且未删除的用户标识。

        :return: 用户标识列表；缺少配置或请求失败返回空列表
        """
        if not self._domain or not self._token:
            return []
        req_url = f"{self._domain}" \
            f"/webapi/entry.cgi?api=SYNO.Chat.External&method=user_list&version=2&token=" \
            f"{self._token}"
        ret = self._req.get_res(url=req_url)
        if ret and ret.status_code == 200:
            users = ret.json().get("data", {}).get("users", []) or []
            return [user.get("user_id") for user in users if user.get("deleted", True) is False]
        else:
            return []

    def __send_request(self, payload_data: dict[str, object]) -> bool:
        """
        提交群晖消息载荷，同时检查 HTTP 和业务错误码。

        :param payload_data: 已编码的消息正文、接收人和可选文件地址
        :return: HTTP 200 且非空响应没有业务错误码时返回 True，否则返回 False
        """
        payload = f"payload={json.dumps(payload_data)}"
        ret = self._req.post_res(url=self._webhook_url, data=payload)
        if ret and ret.status_code == 200:
            result = ret.json()
            if result:
                errno = result.get('error', {}).get('code')
                errmsg = result.get('error', {}).get('errors')
                if not errno:
                    return True
                logger.error(f"SynologyChat返回错误：{errno}-{errmsg}")
                return False
            else:
                logger.error(f"SynologyChat返回：{ret.text}")
                return False
        elif ret is not None:
            logger.error(f"SynologyChat请求失败，错误码：{ret.status_code}，错误原因：{ret.reason}")
            return False
        else:
            logger.error("SynologyChat请求失败，未获取到返回信息")
            return False
