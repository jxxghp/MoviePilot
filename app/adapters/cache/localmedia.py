"""
本地媒体库可再生索引的存取。复用宿主本地文件后端，不保存媒体数据、账户或观看记录。
"""

import hashlib
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any
from weakref import WeakValueDictionary

from pydantic_core import from_json, to_json

from app.runtime.cache import CacheBackend, FileCache
from app.runtime.log import logger

_REGION = "local-media"


class LiveIndexCache[**P, T]:
    """
    让构建、阅读和复核期间的同一分库共用发布对象，空闲后只保留最近十二项。

    仅适用于按固定参数调用、支持弱引用的目录树和卡片索引。淘汰最近使用记录
    不能创建第二套发布锁或使尚未结束的查询误判目录离线。
    """

    def __init__(self, factory: Callable[P, T]):
        """
        为每种索引单独维护在用对象和最近使用记录。

        :param factory: 仅初始化索引、不执行扫描的工厂
        """
        self._factory = factory
        self._lock = Lock()
        self._live: WeakValueDictionary[tuple[Any, ...], T] = WeakValueDictionary()
        self._recent: OrderedDict[tuple[Any, ...], T] = OrderedDict()

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> T:
        """
        在同一临界区复用仍由请求持有的对象，避免并发未命中生成两个发布者。

        :param args: 目录或分库的身份参数
        :param kwargs: 工厂的附加选项
        :return: 对应该身份的共享索引
        """
        key = (args, tuple(sorted(kwargs.items())))
        with self._lock:
            instance = self._live.get(key)
            if instance is None:
                instance = self._factory(*args, **kwargs)
                self._live[key] = instance
            self._recent[key] = instance
            self._recent.move_to_end(key)
            if len(self._recent) > 12:
                self._recent.popitem(last=False)
            return instance

    def cache_clear(self) -> None:
        """
        模块停止时切断旧生命周期的引用，重启后从提交回执恢复。
        """
        with self._lock:
            self._recent.clear()
            self._live.clear()


class IndexCache:
    """
    在配置卷保存可独立校验的再生索引，避免大对象进入共享 Redis。
    """

    def __init__(self, location: Path):
        """
        保存宿主内部生成的文件位置。

        :param location: 宿主生成的缓存文件位置，不接受用户路径
        """
        self._location = location

    def _backend(self) -> CacheBackend:
        """
        沿用文件后端的目录与原子替换，仅在本机读写。
        """
        return FileCache(base=self._location.parent.parent, local_only=True)

    def read(self) -> bytes | None:
        """
        读取可重建内容，失败时调用者从数据库或正常扫描恢复。
        """
        try:
            data = self._backend().get(self._location.name, region=_REGION)
            return data if isinstance(data, bytes) else None
        except Exception as exc:
            logger.debug("本地媒体库索引缓存读取失败，将重新构建：%s", type(exc).__name__)
            return None

    def verified(self, digest: bytes) -> bytes | None:
        """
        核对已提交代的原始内容，缺失或摘要不一致时不复用。

        :param digest: 上次成功发布时保留的完整内容摘要
        :return: 已核验的原始字节，未命中或摘要不一致时返回空值
        """
        data = self.read()
        return data if data and hashlib.sha256(data).digest() == digest else None

    def write(self, data: bytes) -> bool:
        """
        通过宿主本地文件后端原子替换索引。

        :param data: 已排除授权与观看状态的结构化字节
        :return: 仅当写入得到确认时返回真
        """
        try:
            self._backend().set(self._location.name, data, region=_REGION)
            return True
        except Exception as exc:
            logger.debug("本地媒体库索引缓存写入失败，本次仍使用已核验结果：%s", type(exc).__name__)
            return False

    def load(self) -> dict[str, Any]:
        """
        恢复目录及 NFO 的旧版 JSON 字典，格式不符时要求重新生成。
        """
        data = self.read()
        if data:
            try:
                result = from_json(data, cache_strings=False)
                if isinstance(result, dict):
                    return result
            except (ValueError, RecursionError):
                pass
        return {}

    def save(self, entries: dict[str, Any]) -> bool:
        """
        保留旧版本地 JSON 格式。

        :param entries: 同一完整快照对应的描述数据
        :return: 此次缓存是否已成功发布
        """
        return self.write(to_json(entries))
