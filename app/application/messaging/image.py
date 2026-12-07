"""
消息渠道使用的外部图片地址转换与签名能力。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from app.application.security.url import SecurityUtils
from app.foundation.url import UrlUtils
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting

WECHAT_IMAGE_SIGNATURE_PURPOSE = "wechat-notification-image"
_WECHAT_IMAGE_PROXY_PATH = "/system/notification-image"

SYNOLOGYCHAT_IMAGE_DIR_NAME = "synology_chat_images"
_SYNOLOGYCHAT_IMAGE_ID_LENGTH = 16
_SYNOLOGYCHAT_IMAGE_PROXY_PATH = "/system/img/true"
_SYNOLOGYCHAT_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")


def _is_douban_image_url(image_url: str) -> bool:
    """
    判断地址是否来自豆瓣图片 CDN，避免公开代理暴露其他资源。
    """
    hostname = (urlparse(image_url).hostname or "").lower().rstrip(".")
    return hostname == "doubanio.com" or hostname.endswith(".doubanio.com")


def build_wechat_image_url(image_url: Optional[str]) -> Optional[str]:
    """
    为企业微信通知图片生成可由微信服务器访问的签名代理地址。

    企业微信服务器不会携带 MoviePilot 的登录 Cookie，只有配置了对外域名时
    才能访问本地代理；未配置时保留原始地址，避免改变现有通知行为。
    """
    normalized_url = (image_url or "").strip()
    if not normalized_url:
        return image_url

    parsed_url = urlparse(normalized_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        return image_url
    if not _is_douban_image_url(normalized_url):
        return image_url

    try:
        app_domain = str(get_runtime_setting("APP_DOMAIN") or "").strip()
        api_v1_path = str(get_runtime_setting("API_V1_STR") or "/api/v1").rstrip("/")
    except AttributeError:
        return image_url
    if not app_domain:
        return image_url

    signed_url = SecurityUtils.sign_url(
        normalized_url,
        purpose=WECHAT_IMAGE_SIGNATURE_PURPOSE,
    )
    proxy_url = UrlUtils.combine_url(
        host=app_domain,
        path=f"{api_v1_path}{_WECHAT_IMAGE_PROXY_PATH}",
        query={"url": signed_url},
    )
    return proxy_url or image_url


def verify_wechat_image_url(image_url: str) -> Optional[str]:
    """
    验证企业微信豆瓣图片代理地址并返回去签名的原始图片地址。
    """
    source_url = SecurityUtils.verify_signed_url(
        image_url,
        purpose=WECHAT_IMAGE_SIGNATURE_PURPOSE,
    )
    return source_url if source_url and _is_douban_image_url(source_url) else None


def is_synologychat_fetchable_image(image_url: str) -> bool:
    """
    判断地址是否满足群晖 Chat 的 file_url 校验。

    群晖 Chat 只接受路径以图片扩展名结尾、查询串不含百分号编码的地址，
    其余地址会让 webhook 返回 error 117 并丢弃整条消息（含正文）。
    """
    parsed_url = urlparse(image_url)
    return (
        parsed_url.scheme in {"http", "https"}
        and bool(parsed_url.netloc)
        and parsed_url.path.lower().endswith(_SYNOLOGYCHAT_IMAGE_SUFFIXES)
        and "%" not in (parsed_url.query or "")
    )


def _synologychat_image_directory() -> Path:
    """
    返回群晖 Chat 图片短 id 映射目录。

    目录位于配置目录内，随容器持久化，进程重启后已发出的图片地址仍可解析。
    """
    base = str(get_runtime_setting("CONFIG_PATH", "") or "").strip()
    return Path(base or "/config") / SYNOLOGYCHAT_IMAGE_DIR_NAME


def _register_synologychat_image(image_url: str) -> Optional[str]:
    """
    将原图地址登记为短 id 映射。

    短 id 由原图地址摘要生成，同一原图始终得到同一 id，映射可重复写入，
    也不依赖进程内密钥，因此重启后历史图片地址依然有效。
    """
    image_id = hashlib.sha256(image_url.encode("utf-8")).hexdigest()[:_SYNOLOGYCHAT_IMAGE_ID_LENGTH]
    directory = _synologychat_image_directory()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{image_id}.url"
        if not target.exists():
            target.write_text(image_url, encoding="utf-8")
    except OSError as err:
        logger.debug(f"群晖 Chat 图片映射写入失败：{err}")
        return None
    return image_id


def build_synologychat_image_url(image_url: Optional[str]) -> Optional[str]:
    """
    为群晖 Chat 生成可被其拉取的图片地址。

    已满足群晖校验的地址原样返回；否则登记为短 id 并改写成路径式中转地址，
    避免把原图地址和长签名暴露在群晖展示的文件名里。未配置 APP_DOMAIN 或
    地址非法时保留原值，不改变现有通知行为。
    """
    normalized_url = (image_url or "").strip()
    if not normalized_url or is_synologychat_fetchable_image(normalized_url):
        return image_url

    parsed_url = urlparse(normalized_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        return image_url

    app_domain = str(get_runtime_setting("APP_DOMAIN", "") or "").strip().rstrip("/")
    api_v1_path = str(get_runtime_setting("API_V1_STR", "/api/v1") or "/api/v1").rstrip("/")
    if not app_domain:
        return image_url

    image_id = _register_synologychat_image(normalized_url)
    if not image_id:
        return image_url
    return f"{app_domain}{api_v1_path}{_SYNOLOGYCHAT_IMAGE_PROXY_PATH}/{image_id}.jpg"


def verify_synologychat_image_url(image_id: str) -> Optional[str]:
    """
    校验群晖 Chat 图片短 id 并返回原始图片地址。

    只接受已登记、格式正确的短 id，回源地址仍需通过统一图片代理的域名、
    DNS 与图片内容校验。
    """
    candidate = (image_id or "").strip().lower()
    if len(candidate) != _SYNOLOGYCHAT_IMAGE_ID_LENGTH:
        return None
    if any(character not in "0123456789abcdef" for character in candidate):
        return None
    try:
        image_url = (_synologychat_image_directory() / f"{candidate}.url").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    parsed_url = urlparse(image_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        return None
    return image_url
