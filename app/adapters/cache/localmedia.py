"""
本地媒体库可再生索引的存取。复用宿主文件和 Redis 后端，不保存媒体数据、账户或观看记录。
"""

import base64
import hashlib
import time
import zlib
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any
from weakref import WeakValueDictionary

from pydantic_core import from_json, to_json

from app.runtime.cache import AtomicCacheBackend, CacheBackend, FileCache
from app.runtime.log import logger

_REGION = "local-media"
# 只使用短期结构化索引。单个 Redis 值有界，分片全部可读且摘要一致才消费。
_BLOCK = 384 * 1024
_MAX_BLOCKS = 256
_MAX_BYTES = 256 * 1024 * 1024
_TTL = 48 * 3600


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
    通过宿主已装配的缓存后端存取单份索引。Redis 失效按未命中处理，避免在两处读到不同版本。
    """

    def __init__(self, location: Path):
        """
        用配置目录和逻辑文件名隔离实例，Redis 中只使用摘要键。

        :param location: 宿主生成的缓存文件位置，不接受用户路径
        """
        self._location = location
        self._name = hashlib.sha256(str(location).encode()).hexdigest()
        self._renew = False

    def _backend(self) -> CacheBackend:
        """
        遵循宿主启动时选定的缓存，文件后端沿用历史目录。
        """
        return FileCache(base=self._location.parent.parent, ttl=_TTL)

    def _read_redis(self, backend: CacheBackend) -> bytes | None:
        """
        先获取本次发布的清单，拒绝过期、损坏、跨代或超限的缓存。

        :param backend: 当前 Redis 缓存
        :return: 完整的 JSON 字节，未命中时返回空值
        """
        manifest = backend.get(self._name, region=_REGION)
        if not isinstance(manifest, list) or len(manifest) not in (2, 3):
            return None
        digest, count = manifest[:2]
        if (not isinstance(digest, str) or len(digest) != 64 or type(count) is not int
                or not 0 < count <= _MAX_BLOCKS):
            return None
        decoder = zlib.decompressobj()
        data = bytearray()
        for number in range(count):
            chunk = backend.get(f"{self._name}.{digest}.{number}", region=_REGION)
            if not isinstance(chunk, str) or len(chunk) > _BLOCK * 4 // 3:
                return None
            data.extend(decoder.decompress(base64.b64decode(chunk, validate=True), _MAX_BYTES + 1 - len(data)))
            if len(data) > _MAX_BYTES or decoder.unused_data or decoder.unconsumed_tail:
                return None
        if not decoder.eof or hashlib.sha256(data).hexdigest() != digest:
            return None
        # 兼容旧版的两项清单。仅后台索引任务可以给仍在使用的分片续期。
        self._renew = len(manifest) == 2 or type(manifest[2]) is not int or time.time() - manifest[2] >= _TTL // 2
        return bytes(data)

    def read(self) -> bytes | None:
        """
        读取可重建内容，失败时调用者重新核对目录，不能推断目录为空。
        """
        try:
            self._renew = False
            backend = self._backend()
            if backend.is_redis():
                return self._read_redis(backend)
            data = backend.get(self._location.name, region=_REGION)
            return data if isinstance(data, bytes) else None
        except Exception as exc:
            logger.debug("本地媒体库索引缓存读取失败，将重新构建：%s", type(exc).__name__)
            return None

    def verified(self, digest: bytes, *, renew: bool = False) -> bytes | None:
        """
        后台持有扫描权时核对本代内容。过半有效期的 Redis 分片随校准续期，文件缓存不重复写入。

        :param digest: 上次成功发布时保留的完整内容摘要
        :param renew: 仅供持有写入权的后台扫描任务续期，业务请求始终只读
        :return: 已核验的原始字节，未命中或摘要不一致时返回空值
        """
        data = self.read()
        if not data or hashlib.sha256(data).digest() != digest:
            return None
        if renew and self._renew:
            self.write(data)
        return data

    def write(self, data: bytes) -> bool:
        """
        本地原子替换文件，Redis 先严格写入各分片再发布清单，旧分片自行过期。

        :param data: 已排除授权与观看状态的结构化字节
        :return: 仅当所有写入得到确认时返回真
        """
        try:
            backend = self._backend()
            if not backend.is_redis():
                backend.set(self._location.name, data, region=_REGION)
                return True
            if not isinstance(backend, AtomicCacheBackend) or len(data) > _MAX_BYTES:
                return False
            packed = zlib.compress(data, level=1)
            count = (len(packed) + _BLOCK - 1) // _BLOCK
            if count > _MAX_BLOCKS:
                return False
            digest = hashlib.sha256(data).hexdigest()
            for number in range(count):
                chunk = packed[number * _BLOCK:(number + 1) * _BLOCK]
                backend.store(f"{self._name}.{digest}.{number}", base64.b64encode(chunk).decode("ascii"),
                              ttl=_TTL, region=_REGION)
            backend.store(self._name, [digest, count, int(time.time())], ttl=_TTL, region=_REGION)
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
        保留旧版本地 JSON 格式，允许用户切换缓存后端后重新生成。

        :param entries: 同一完整快照对应的描述数据
        :return: 此次缓存是否已成功发布
        """
        return self.write(to_json(entries))
