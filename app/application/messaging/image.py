"""
消息渠道使用的外部图片地址转换与签名能力。
"""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from threading import Lock
from typing import Optional
from urllib.parse import urlparse

from app.application.security.url import SecurityUtils
from app.foundation.url import UrlUtils
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting

WECHAT_IMAGE_SIGNATURE_PURPOSE = "wechat-notification-image"
_WECHAT_IMAGE_PROXY_PATH = "/system/notification-image"

SYNOLOGYCHAT_IMAGE_DIR_NAME = "synology_chat_images"
# 群晖 Chat 在消息送达时拉取 file_url，凭证只需覆盖这段窗口；过期映射由
# 登记与校验路径共同清理，避免历史地址长期可匿名取图。
SYNOLOGYCHAT_IMAGE_TTL_SECONDS = 7 * 24 * 60 * 60
_SYNOLOGYCHAT_IMAGE_TOKEN_BYTES = 16
_SYNOLOGYCHAT_IMAGE_TOKEN_LENGTH = _SYNOLOGYCHAT_IMAGE_TOKEN_BYTES * 2
_SYNOLOGYCHAT_IMAGE_MAX_ENTRIES = 4096  # 登记时预留一位，确保写入后不超过上限。
_SYNOLOGYCHAT_IMAGE_PROXY_PATH = "/system/img/true"
_SYNOLOGYCHAT_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
_synologychat_image_lock = Lock()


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

    群晖 Chat 只接受路径以图片扩展名结尾、查询串不含百分号编码的地址，其余
    地址会让 webhook 返回 error 117 并丢弃整条消息（含正文）。

    :param image_url: 待校验的图片地址
    :return: 可直接交给群晖 Chat 时返回 True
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
    返回群晖 Chat 图片凭证目录。

    目录位于配置目录内，随容器持久化，进程重启后已发出的图片地址仍可解析。

    :return: 图片凭证目录路径
    """
    try:
        base_path = str(get_runtime_setting("CONFIG_PATH") or "").strip()
    except AttributeError:
        base_path = ""
    return Path(base_path or "/config") / SYNOLOGYCHAT_IMAGE_DIR_NAME


def _synologychat_image_path(image_id: str, directory: Path) -> Optional[Path]:
    """
    把外部传入的图片标识解析为凭证文件路径。

    标识只接受固定长度的十六进制字符串，避免路径穿越读取配置目录中的其他文件。

    :param image_id: 中转地址路径里的标识
    :param directory: 图片凭证目录
    :return: 凭证文件路径；格式非法时返回 None
    """
    candidate = (image_id or "").strip().lower()
    if len(candidate) != _SYNOLOGYCHAT_IMAGE_TOKEN_LENGTH:
        return None
    if any(character not in "0123456789abcdef" for character in candidate):
        return None
    return directory / f"{candidate}.json"


def _read_synologychat_image_record(path: Path) -> Optional[dict[str, object]]:
    """
    读取单条图片凭证。

    :param path: 凭证文件路径
    :return: 凭证内容；文件不可读、内容损坏或不是对象时返回 None
    """
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _discard_synologychat_image(path: Path) -> bool:
    """
    删除单条图片凭证，忽略并发删除导致的文件缺失。

    :param path: 凭证文件路径
    :return: 文件确实被删除时返回 True
    """
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return False
    return True


def _prune_synologychat_images(directory: Path, now: int, reserve: int = 0) -> None:
    """
    清理过期与超出上限的图片凭证。

    过期判断使用凭证文件的写入时间，避免每次登记都逐个解析 JSON；超出上限时
    先移除最旧的记录，避免通知持续写入让映射目录无限增长。

    :param directory: 图片凭证目录
    :param now: 当前时间戳，单位为秒
    :param reserve: 登记新凭证时预留的名额数
    """
    try:
        paths = list(directory.glob("*.json"))
    except OSError:
        return
    live: list[tuple[float, Path]] = []
    for path in paths:
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if modified + SYNOLOGYCHAT_IMAGE_TTL_SECONDS <= now:
            _discard_synologychat_image(path)
            continue
        live.append((modified, path))
    overflow = len(live) - (_SYNOLOGYCHAT_IMAGE_MAX_ENTRIES - reserve)
    if overflow <= 0:
        return
    for _, path in sorted(live)[:overflow]:
        _discard_synologychat_image(path)


def register_synologychat_image(image_url: str) -> Optional[str]:
    """
    把原图地址登记为一次性的随机凭证，返回可放进请求路径的短标识。

    标识由 `secrets.token_hex` 生成，无法由原图地址推导，因此外部既不能枚举也
    不能伪造；凭证带过期时间并落盘到配置目录，进程重启后仍可解析，删除文件即可
    撤销。

    :param image_url: 待中转的原始图片地址
    :return: 十六进制标识；目录不可写时返回 None
    """
    now = int(time.time())
    directory = _synologychat_image_directory()
    image_id = secrets.token_hex(_SYNOLOGYCHAT_IMAGE_TOKEN_BYTES)
    target = directory / f"{image_id}.json"
    temp = directory / f"{image_id}.tmp"
    record = json.dumps(
        {"url": image_url, "expires_at": now + SYNOLOGYCHAT_IMAGE_TTL_SECONDS},
        ensure_ascii=False,
    )
    temp_created = False
    try:
        with _synologychat_image_lock:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            directory.chmod(0o700)
            _prune_synologychat_images(directory, now, reserve=1)
            file_descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            temp_created = True
            with os.fdopen(file_descriptor, "w", encoding="utf-8") as image_file:
                image_file.write(record)
            temp.replace(target)
    except OSError as err:
        if temp_created:
            _discard_synologychat_image(temp)
        logger.debug(f"群晖 Chat 图片凭证写入失败：{err}")
        return None
    return image_id


def verify_synologychat_image_url(image_id: str) -> Optional[str]:
    """
    校验图片凭证并返回原始图片地址。

    过期、格式非法、未登记或内容损坏的标识一律返回 None，过期时顺手删除映射；
    回源地址仍需通过统一图片代理的域名、DNS 与图片内容校验。

    :param image_id: 中转地址路径里的十六进制标识
    :return: 仍在有效期内的原始图片地址；无效或已过期时返回 None
    """
    directory = _synologychat_image_directory()
    path = _synologychat_image_path(image_id, directory)
    if path is None:
        return None
    record = _read_synologychat_image_record(path)
    if not record:
        _discard_synologychat_image(path)
        return None
    image_url = record.get("url")
    expires_at = record.get("expires_at")
    if not isinstance(image_url, str) or not isinstance(expires_at, (int, float)):
        _discard_synologychat_image(path)
        return None
    if expires_at <= int(time.time()):
        _discard_synologychat_image(path)
        return None
    parsed_url = urlparse(image_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        _discard_synologychat_image(path)
        return None
    return image_url


def revoke_synologychat_image(image_id: str) -> bool:
    """
    撤销图片凭证，之后同一中转地址不再可取图。

    :param image_id: 中转地址路径里的十六进制标识
    :return: 确实删除了已登记凭证时返回 True
    """
    path = _synologychat_image_path(image_id, _synologychat_image_directory())
    return _discard_synologychat_image(path) if path is not None else False


def build_synologychat_image_url(image_url: Optional[str]) -> Optional[str]:
    """
    为群晖 Chat 生成可被其拉取的图片地址。

    群晖 Chat 只接受路径以图片扩展名结尾、查询串不含百分号编码的 file_url，
    不满足时整条消息（含正文）会以 error 117 被丢弃。已满足校验的地址原样返回；
    否则登记随机凭证并改写成路径式中转地址。未配置 APP_DOMAIN 或地址非法时保留
    原值，由发送失败后的纯文本降级兜底。

    :param image_url: 通知携带的原始图片地址
    :return: 群晖 Chat 可拉取的图片地址；无图片时返回 None
    """
    normalized_url = (image_url or "").strip()
    if not normalized_url or is_synologychat_fetchable_image(normalized_url):
        return image_url

    parsed_url = urlparse(normalized_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        return image_url

    try:
        app_domain = str(get_runtime_setting("APP_DOMAIN") or "").strip().rstrip("/")
        api_v1_path = str(get_runtime_setting("API_V1_STR") or "/api/v1").rstrip("/")
    except AttributeError:
        return image_url
    if not app_domain:
        return image_url

    image_id = register_synologychat_image(normalized_url)
    if not image_id:
        return image_url
    return f"{app_domain}{api_v1_path}{_SYNOLOGYCHAT_IMAGE_PROXY_PATH}/{image_id}.jpg"
