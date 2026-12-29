"""
115 云盘开放接口授权、文件管理与 OSS 上传适配。
"""

import base64
import json
import secrets
import time
from dataclasses import asdict, dataclass, field
from functools import partial
from hashlib import sha1, sha256
from pathlib import Path
from threading import Lock
from typing import Any, Callable, List, Optional, Tuple, TypeVar, Union, cast, overload

from app.adapters.network.http import HttpRequestError, RequestUtils
from app.adapters.system.fileio import DropBehindReader, streaming_digests
from app.foundation import size as size_tools
from app.foundation.singleton import Singleton
from app.modules.filemanager.storages import StorageBase, storage_authorization, transfer_process
from app.runtime.cache import CacheBackend, FileCache
from app.runtime.log import logger
from app.runtime.rate import QpsRateLimiter, RateStats
from app.runtime.settings import get_runtime_setting
from app.runtime.stop import runtime_stop_state
from app.schemas.exception import StorageOperationUncertainError, StorageQueryError
from app.schemas.file import FileItem as _SchemaFileItem
from app.schemas.file import StorageUsage as _SchemaStorageUsage
from app.schemas.types import StorageSchema

_T = TypeVar("_T")

# 上传初始化的 preid 取文件前 128 MiB 的 SHA1。
U115_UPLOAD_PREID_BYTES = 128 * 1024 * 1024
# 上传校验摘要不用于安全场景，允许在 FIPS 等受限环境中使用 SHA1。
_sha1 = partial(sha1, usedforsecurity=False)
# 上传分片目标的最低字节数为 1 MiB；实际大小还需向上匹配预设档位。
MIN_U115_UPLOAD_PART_SIZE = 1 * 1024 * 1024
# 按约 96 片估算分片大小，以控制大文件的上传请求数量。
U115_UPLOAD_PART_COUNT_TARGET = 96
# 一般接口允许调用方处理成功码 0 和记录已存在或不存在相关码 20004。
U115_DEFAULT_ACCEPTED_CODES = (0, 20004)
# 路径详情额外接受 430004，使明确不存在可与请求失败区分。
U115_GET_INFO_ACCEPTED_CODES = (*U115_DEFAULT_ACCEPTED_CODES, 430004)
# 可选分片大小按字节递增，从 10 MiB 到 1 GiB。
U115_UPLOAD_PART_SIZE_STEPS = (
    10 * 1024 * 1024,
    16 * 1024 * 1024,
    32 * 1024 * 1024,
    64 * 1024 * 1024,
    128 * 1024 * 1024,
    256 * 1024 * 1024,
    512 * 1024 * 1024,
    1024 * 1024 * 1024,
)
# 秒传后按文件标识确认详情：首次立即查询，之后依次等待这些秒数再重试，总等待不超过旧版固定的 2 秒。
U115_RAPID_UPLOAD_CONFIRM_DELAYS = (0.25, 0.5, 1.0)


# 上传摘要与分片续传状态共用的缓存区域。
U115_UPLOAD_STATE_REGION = "u115_upload"
# 上传状态最长保留 7 天；文件缓存后端同时受临时目录的启动清理周期约束。
U115_UPLOAD_STATE_TTL = 7 * 24 * 60 * 60
# 上传状态最多保留的条目数，新建记录超出时按保存时间淘汰最旧记录。
U115_UPLOAD_STATE_MAX_ENTRIES = 256
# 上传状态结构版本，结构变化后旧记录自动失效。
U115_UPLOAD_STATE_VERSION = 1
# 上传接口响应中不得原样写入日志的敏感字段，按小写键名匹配。
U115_LOG_SENSITIVE_KEYS = frozenset({
    "accesskeyid",
    "accesskeysecret",
    "securitytoken",
    "sign_key",
    "pick_code",
    "callback",
})


def _mask_u115_log_fields(value: Any) -> Any:
    """
    递归脱敏 115 接口响应，避免 STS 凭证与上传会话签名落入日志。

    :param value: 待脱敏的接口响应或其子结构
    :return: 敏感字段替换为占位符后的副本，其余字段原样保留
    """
    if isinstance(value, dict):
        return {
            key: "<REDACTED>" if str(key).lower() in U115_LOG_SENSITIVE_KEYS else _mask_u115_log_fields(val)
            for key, val in value.items()
        }
    if isinstance(value, list):
        return [_mask_u115_log_fields(item) for item in value]
    return value


@dataclass(frozen=True)
class U115UploadFileIdentity:
    """
    本地源文件的强身份，任一字段变化都视为不同文件。

    :param path: 源文件绝对路径
    :param device: 所在设备号
    :param inode: 文件 inode
    :param size: 精确字节数
    :param mtime_ns: 纳秒精度的修改时间
    """

    path: str
    device: int
    inode: int
    size: int
    mtime_ns: int

    @classmethod
    def of(cls, local_path: Path) -> "U115UploadFileIdentity":
        """
        读取本地文件当前的身份。

        :param local_path: 本地源文件
        :return: 由绝对路径和 stat 结果组成的身份
        :raises OSError: 文件不存在或无法读取元数据
        """
        stat = local_path.stat()
        return cls(
            path=str(local_path.absolute()),
            device=stat.st_dev,
            inode=stat.st_ino,
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
        )

    def cache_key(self, kind: str, *scope: str) -> str:
        """
        生成与身份及作用域绑定、可安全用作缓存文件名的键。

        :param kind: 状态类别
        :param scope: 额外作用域，如目标目录标识和目标文件名
        :return: 类别前缀加 SHA256 摘要
        """
        payload = json.dumps([kind, asdict(self), *scope], ensure_ascii=False, sort_keys=True)
        return f"{kind}-{sha256(payload.encode('utf-8')).hexdigest()}"


@dataclass
class U115MultipartResumeState:
    """
    一次 OSS 分片上传的续传记录。

    :param file_sha1: 上传初始化使用的完整 SHA1
    :param part_size: 分片字节数，续传时必须与本次计算一致
    :param bucket: 115 分配的 OSS 存储桶
    :param object_name: 115 分配的 OSS 对象名
    :param upload_id: OSS 分片上传标识
    :param pick_code: 115 上传会话的提取码，续传时用于取回该会话的回调参数
    :param parts: 已确认分片号到 (ETag, 字节数) 的映射
    """

    file_sha1: str
    part_size: int
    bucket: str
    object_name: str
    upload_id: str
    pick_code: str
    parts: dict[int, Tuple[str, int]] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        """
        转换为可 JSON 序列化的字典。

        :return: 续传记录字段
        """
        return {
            "file_sha1": self.file_sha1,
            "part_size": self.part_size,
            "bucket": self.bucket,
            "object": self.object_name,
            "upload_id": self.upload_id,
            "pick_code": self.pick_code,
            "parts": [[number, etag, size] for number, (etag, size) in sorted(self.parts.items())],
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> Optional["U115MultipartResumeState"]:
        """
        严格解析续传记录，任何字段缺失或类型不符都放弃。

        :param payload: 缓存中读取的字典
        :return: 续传记录；结构无效时返回 None
        """
        try:
            parts: dict[int, Tuple[str, int]] = {}
            for number, etag, size in payload["parts"]:
                if (not isinstance(number, int) or not isinstance(size, int)
                        or not isinstance(etag, str) or number in parts):
                    return None
                parts[number] = (etag, size)
            state = cls(
                file_sha1=payload["file_sha1"], part_size=payload["part_size"],
                bucket=payload["bucket"], object_name=payload["object"],
                upload_id=payload["upload_id"], pick_code=payload["pick_code"], parts=parts,
            )
        except (KeyError, TypeError, ValueError):
            return None
        text_fields = (state.file_sha1, state.bucket, state.object_name, state.upload_id, state.pick_code)
        if not all(isinstance(value, str) for value in text_fields) or not isinstance(state.part_size, int):
            return None
        if not (state.file_sha1 and state.bucket and state.object_name and state.upload_id) or state.part_size <= 0:
            return None
        return state


class U115UploadStateStore:
    """
    持久化上传摘要和分片续传记录，读取时核对文件身份并按有效期失效。

    记录以 JSON 存入运行时文件缓存（启用 Redis 时随之写入 Redis），单条仅数百字节；
    缓存读写失败一律视为未命中，不影响上传本身。
    """

    def __init__(
        self,
        backend: Optional[CacheBackend] = None,
        *,
        ttl: int = U115_UPLOAD_STATE_TTL,
        max_entries: int = U115_UPLOAD_STATE_MAX_ENTRIES,
    ) -> None:
        """
        配置上传状态缓存的后端、有效期和容量，暂不创建默认后端。

        :param backend: 缓存后端；省略时首次使用才创建运行时文件缓存
        :param ttl: 记录有效期，单位秒
        :param max_entries: 区域内最多保留的记录数
        """
        self._backend = backend
        self._ttl = ttl
        self._max_entries = max_entries

    def _cache(self) -> CacheBackend:
        """
        返回缓存后端，首次调用时按运行时配置创建。
        """
        if self._backend is None:
            self._backend = FileCache(ttl=self._ttl)
        return self._backend

    def _read(self, key: str, identity: U115UploadFileIdentity) -> Optional[dict[str, Any]]:
        """
        读取一条记录并核对版本、文件身份和有效期。

        :param key: 缓存键
        :param identity: 当前文件身份
        :return: 记录正文；未命中、过期或身份不符时返回 None
        """
        try:
            raw = self._cache().get(key, region=U115_UPLOAD_STATE_REGION)
            if not raw:
                return None
            record = json.loads(raw)
            saved_at = record.get("saved_at") if isinstance(record, dict) else None
            if (not isinstance(record, dict)
                    or record.get("version") != U115_UPLOAD_STATE_VERSION
                    or record.get("identity") != asdict(identity)
                    or not isinstance(saved_at, (int, float))
                    or not 0 <= time.time() - saved_at <= self._ttl
                    or not isinstance(record.get("data"), dict)):
                self._cache().delete(key, region=U115_UPLOAD_STATE_REGION)
                return None
            return cast(dict[str, Any], record["data"])
        except Exception as error:
            logger.warn(f"【115】读取上传状态缓存失败，按未命中处理：{error}")
            return None

    def _write(
        self, key: str, identity: U115UploadFileIdentity, data: dict[str, Any], prune: bool = False,
    ) -> None:
        """
        写入一条记录，新建时顺带淘汰过期和超额记录。

        :param key: 缓存键
        :param identity: 记录绑定的文件身份
        :param data: 记录正文
        :param prune: 是否执行容量与有效期回收
        """
        record = {
            "version": U115_UPLOAD_STATE_VERSION,
            "identity": asdict(identity),
            "saved_at": time.time(),
            "data": data,
        }
        try:
            if prune:
                self._prune()
            self._cache().set(
                key, json.dumps(record).encode("utf-8"),
                ttl=self._ttl, region=U115_UPLOAD_STATE_REGION,
            )
        except Exception as error:
            logger.warn(f"【115】保存上传状态缓存失败：{error}")

    def _prune(self) -> None:
        """
        删除已过期记录，并按保存时间淘汰超出容量的最旧记录，为新记录预留一个位置。
        """
        now = time.time()
        entries: list[Tuple[float, str]] = []
        for key, raw in list(self._cache().items(region=U115_UPLOAD_STATE_REGION)):
            try:
                saved_at = float(json.loads(raw)["saved_at"])
            except Exception:
                saved_at = 0.0
            entries.append((saved_at, key))
        entries.sort()
        expired = [key for saved_at, key in entries if not 0 <= now - saved_at <= self._ttl]
        alive = [key for saved_at, key in entries if 0 <= now - saved_at <= self._ttl]
        overflow = max(0, len(alive) - self._max_entries + 1)
        for key in expired + alive[:overflow]:
            self._cache().delete(key, region=U115_UPLOAD_STATE_REGION)

    def load_hashes(self, identity: U115UploadFileIdentity) -> Optional[Tuple[str, str]]:
        """
        读取与文件身份匹配的完整 SHA1 和前缀 SHA1。

        :param identity: 当前文件身份
        :return: (完整 SHA1, 前缀 SHA1)；未命中时返回 None
        """
        data = self._read(identity.cache_key("hash"), identity)
        if not data:
            return None
        file_sha1, file_preid = data.get("sha1"), data.get("preid")
        if not isinstance(file_sha1, str) or not isinstance(file_preid, str) or not file_sha1 or not file_preid:
            return None
        return file_sha1, file_preid

    def save_hashes(self, identity: U115UploadFileIdentity, file_sha1: str, file_preid: str) -> None:
        """
        保存文件摘要。

        :param identity: 计算摘要前后一致的文件身份
        :param file_sha1: 完整 SHA1
        :param file_preid: 前缀 SHA1
        """
        self._write(identity.cache_key("hash"), identity, {"sha1": file_sha1, "preid": file_preid}, prune=True)

    def load_resume(
        self, identity: U115UploadFileIdentity, scope: Tuple[str, str],
    ) -> Optional[U115MultipartResumeState]:
        """
        读取同一文件上传到同一目标的续传记录。

        :param identity: 当前文件身份
        :param scope: (目标目录标识, 目标文件名)
        :return: 续传记录；未命中或结构无效时返回 None
        """
        data = self._read(identity.cache_key("resume", *scope), identity)
        return U115MultipartResumeState.from_payload(data) if data else None

    def save_resume(
        self, identity: U115UploadFileIdentity, scope: Tuple[str, str],
        state: U115MultipartResumeState, prune: bool = False,
    ) -> None:
        """
        保存续传记录。

        :param identity: 当前文件身份
        :param scope: (目标目录标识, 目标文件名)
        :param state: 续传记录
        :param prune: 是否执行容量与有效期回收，新建分片任务时开启
        """
        self._write(identity.cache_key("resume", *scope), identity, state.to_payload(), prune=prune)

    def clear_resume(self, identity: U115UploadFileIdentity, scope: Tuple[str, str]) -> None:
        """
        删除续传记录，失败只记录日志。

        :param identity: 当前文件身份
        :param scope: (目标目录标识, 目标文件名)
        """
        try:
            self._cache().delete(identity.cache_key("resume", *scope), region=U115_UPLOAD_STATE_REGION)
        except Exception as error:
            logger.warn(f"【115】清除上传续传记录失败：{error}")


@dataclass
class _U115MultipartSession:
    """
    单次上传中 OSS 分片任务的可变上下文。

    :param bucket: 当前使用的 OSS 存储桶客户端，凭据刷新后替换
    :param bucket_name: OSS 存储桶名
    :param object_name: OSS 对象名
    :param file_size: 源文件字节数
    :param part_size: 分片字节数
    :param target_name: 目标文件名，仅用于日志
    :param identity: 源文件身份
    :param scope: 续传记录作用域 (目标目录标识, 目标文件名)
    :param file_sha1: 完整 SHA1
    :param pick_code: 本次分片任务对应的 115 提取码
    :param upload_id: OSS 分片上传标识
    :param parts: 已确认分片号到 (ETag, 字节数) 的映射
    """

    bucket: Any
    bucket_name: str
    object_name: str
    file_size: int
    part_size: int
    target_name: str
    identity: U115UploadFileIdentity
    scope: Tuple[str, str]
    file_sha1: str
    pick_code: str
    upload_id: str = ""
    parts: dict[int, Tuple[str, int]] = field(default_factory=dict)

    @property
    def total_parts(self) -> int:
        """
        按分片大小计算的分片总数；空文件为 0。
        """
        return -(-self.file_size // self.part_size)

    def expected_part_size(self, part_number: int) -> int:
        """
        计算指定分片应有的字节数。

        :param part_number: 从 1 开始的分片号
        :return: 末片为剩余字节数，其余为分片大小
        """
        return min(self.part_size, self.file_size - (part_number - 1) * self.part_size)

    def resume_state(self) -> U115MultipartResumeState:
        """
        生成当前进度的续传记录。
        """
        return U115MultipartResumeState(
            file_sha1=self.file_sha1, part_size=self.part_size, bucket=self.bucket_name,
            object_name=self.object_name, upload_id=self.upload_id,
            pick_code=self.pick_code, parts=dict(self.parts),
        )


def _normalize_etag(etag: Any) -> str:
    """
    去除 ETag 两侧引号并统一大写，便于比较。

    :param etag: OSS 返回的 ETag
    :return: 规范化后的 ETag；为空时返回空字符串
    """
    return str(etag or "").strip().strip('"').upper()


def _list_uploaded_parts(bucket: Any, object_name: str, upload_id: str) -> List[Any]:
    """
    分页列举 OSS 分片任务中已上传的全部分片。

    :param bucket: OSS 存储桶客户端
    :param object_name: OSS 对象名
    :param upload_id: OSS 分片上传标识
    :return: OSS SDK 的 PartInfo 列表
    :raises ValueError: 分页标记没有前进
    :raises oss2.exceptions.OssError: OSS 请求失败，包括分片任务不存在
    """
    parts: List[Any] = []
    marker = 0
    while True:
        result = bucket.list_parts(object_name, upload_id, marker=str(marker) if marker else "")
        parts.extend(result.parts)
        if not result.is_truncated:
            return parts
        next_marker = int(result.next_marker or 0)
        if next_marker <= marker:
            raise ValueError("OSS 分片列表分页标记未前进")
        marker = next_marker


def _validate_uploaded_parts(
    listed: List[Any], session: _U115MultipartSession, state: U115MultipartResumeState,
) -> Optional[dict[int, Tuple[str, int]]]:
    """
    核对 OSS 列出的分片与本次上传的分片划分及本地记录是否一致。

    :param listed: OSS 列出的分片
    :param session: 本次上传上下文，提供文件大小和分片大小
    :param state: 本地续传记录，已记录分片的 ETag 和大小必须一致
    :return: 可复用的分片映射；任一分片不符时返回 None
    """
    parts: dict[int, Tuple[str, int]] = {}
    for part in listed:
        number, size, etag = int(part.part_number), int(part.size), _normalize_etag(part.etag)
        if not 1 <= number <= session.total_parts or number in parts or not etag:
            return None
        if size != session.expected_part_size(number):
            return None
        recorded = state.parts.get(number)
        if recorded is not None and (_normalize_etag(recorded[0]) != etag or recorded[1] != size):
            return None
        parts[number] = (str(part.etag).strip().strip('"'), size)
    return parts


class NoCheckInException(Exception):
    """
    115 存储没有可用于开放接口的登录凭据。
    """
    pass


class U115Pan(StorageBase, metaclass=Singleton):
    """
    管理 115 开放接口授权、文件操作和 OSS 分片上传。

    下载地址接口与其他文件接口分别限流，风控冷却状态由本实例的所有请求共享。
    普通文件操作经开放接口调用，上传数据使用按需加载的 OSS SDK。
    """

    schema = StorageSchema.U115

    transtype = {"move": "移动", "copy": "复制"}
    base_url = "https://proapi.115.com"

    # 下载流每次读取 10 MiB，避免一次载入整个文件。
    chunk_size = 10 * 1024 * 1024

    download_endpoint = "/open/ufile/downurl"
    # 风控触发后休眠时间（秒）
    limit_sleep_seconds = 3600

    def __init__(self, storage_id: Optional[str] = None) -> None:
        """
        初始化当前实例的会话、授权状态和限流统计。

        下载地址接口限速为每秒 1 次，其他文件接口为每秒 3 次；授权接口直接使用会话。

        :param storage_id: 独立存储实例 ID；省略时兼容首个 115 配置
        """
        super().__init__(storage_id)
        self._token_lock = Lock()
        self._auth_state: dict[str, Union[str, int, None]] = {}
        self._request_utils = RequestUtils(
            use_session=True,
            timeout=20,
            verify=True,
        )
        self._init_session()
        self._download_limiter = QpsRateLimiter(1)
        self._api_limiter = QpsRateLimiter(3)
        self._limit_until = 0.0
        self._limit_lock = Lock()
        self._rate_stats = RateStats(source="115")
        self._usage_cache: Optional[_SchemaStorageUsage] = None
        self._usage_cache_until: float = 0.0
        self._upload_state_store: Optional[U115UploadStateStore] = None

    @property
    def snapshot_check_folder_modtime(self) -> bool:
        """
        115 子项变化不保证更新祖先目录时间，快照必须继续遍历子目录。

        :return: 始终为 False，不依据目录修改时间跳过子树
        """
        return False

    def _init_session(self) -> None:
        """
        设置 115 开放接口使用的客户端标识及表单请求头。
        """
        self._request_utils.update_headers(
            {
                "User-Agent": "W115Storage/2.0",
                "Accept-Encoding": "gzip, deflate",
                "Content-Type": "application/x-www-form-urlencoded",
            }
        )

    def close(self) -> None:
        """
        关闭 115 HTTP 客户端。
        """
        super().close()
        self.init_storage()
        self._request_utils.close()

    def _check_session(self) -> None:
        """
        按需刷新令牌并检查当前是否有可用凭据。

        :raises NoCheckInException: 无法取得有效的访问令牌
        """
        if not self.access_token:
            raise NoCheckInException("【115】请先扫码登录！")

    @property
    def access_token(self) -> Optional[str]:
        """
        串行读取令牌，过期时刷新配置并更新会话请求头。

        令牌过期时间由刷新时间的 Unix 秒数与有效秒数相加得到。

        :return: 访问令牌；缺少刷新令牌、刷新失败或没有访问令牌时返回 None
        """
        with self._token_lock, self._configuration_scope():
            tokens = self.get_conf()
            refresh_token = tokens.get("refresh_token")
            if not refresh_token:
                return None
            expires_in = tokens.get("expires_in", 0)
            refresh_time = tokens.get("refresh_time", 0)
            if expires_in and refresh_time + expires_in < int(time.time()):
                refreshed_tokens = self.__refresh_access_token(refresh_token)
                if refreshed_tokens:
                    tokens = {**tokens, **refreshed_tokens}
                    self.set_config({**tokens, "refresh_time": int(time.time())})
                else:
                    return None
            access_token = tokens.get("access_token")
            if access_token:
                self._request_utils.update_headers(
                    {"Authorization": f"Bearer {access_token}"}
                )
            return access_token

    @storage_authorization(begin=True)
    def generate_auth_url(self) -> Tuple[dict[str, Any], str]:
        """
        向配置的授权服务申请 OAuth2 登录地址。

        state 仅保存在当前实例内存，后续登录轮询依赖同一实例。

        :return: 包含 authUrl 和 state 的字典及空错误文本；失败时返回空字典和原因
        """
        try:
            resp = self._request_utils.get_res(
                f"{get_runtime_setting('U115_AUTH_SERVER')}/u115/auth_url"
            )
            if resp is None:
                return {}, "无法连接到授权服务器"

            result = resp.json()
            if not result.get("success"):
                return {}, result.get("message", "获取授权URL失败")

            data = result.get("data", {})
            auth_url = data.get("auth_url")
            state = data.get("state")

            if not auth_url or not state:
                return {}, "授权服务器返回数据不完整"

            self._auth_state = {"state": state}

            return {"authUrl": auth_url, "state": state}, ""
        except HttpRequestError as e:
            logger.error(f"【115】获取授权 URL 失败: {str(e)}")
            return {}, f"获取授权 URL 失败: {str(e)}"

    @storage_authorization(begin=True)
    def generate_qrcode(self) -> Tuple[dict[str, Any], str]:
        """
        使用 SHA256 校验值申请设备授权二维码。

        校验值使用 SHA256 摘要的 Base64 编码；设备标识、签名和校验原文仅保存在内存。

        :return: 包含 codeContent 的字典及空错误文本；失败时返回空字典和原因
        """
        code_verifier = secrets.token_urlsafe(96)[:128]
        code_challenge = base64.b64encode(
            sha256(code_verifier.encode("utf-8")).digest()
        ).decode("utf-8")
        resp = self._request_utils.post_res(
            "https://passportapi.115.com/open/authDeviceCode",
            data={
                "client_id": get_runtime_setting('U115_APP_ID'),
                "code_challenge": code_challenge,
                "code_challenge_method": "sha256",
            },
        )
        if resp is None:
            return {}, "网络错误"
        result = resp.json()
        if result.get("code") != 0:
            return {}, result.get("message")
        self._auth_state = {
            "code_verifier": code_verifier,
            "uid": result["data"]["uid"],
            "time": result["data"]["time"],
            "sign": result["data"]["sign"],
        }

        return {"codeContent": result["data"]["qrcode"]}, ""

    @storage_authorization()
    def check_login(self) -> Tuple[dict[str, Any], str]:
        """
        按当前授权方式轮询登录状态，并在成功时保存令牌。

        存在 OAuth2 state 时调用授权服务，否则查询二维码状态；二维码令牌交换异常可能向上传播。

        :return: 状态与提示字典及空错误文本；缺少授权或请求失败时返回空字典和原因
        """
        if self._auth_state and self._auth_state.get("state"):
            return self.__check_oauth_login()

        if not self._auth_state:
            return {}, "生成二维码失败"
        try:
            resp = self._request_utils.get_res(
                "https://qrcodeapi.115.com/get/status/",
                params={
                    "uid": self._auth_state["uid"],
                    "time": self._auth_state["time"],
                    "sign": self._auth_state["sign"],
                },
            )
            if resp is None:
                return {}, "网络错误"
            result = resp.json()
            if result.get("code") != 0 or not result.get("data"):
                return {}, result.get("message")
            if result["data"]["status"] == 2:
                tokens = self.__get_access_token()
                self.set_config({"refresh_time": int(time.time()), **tokens})
            return {
                "status": result["data"]["status"],
                "tip": result["data"]["msg"],
            }, ""
        except HttpRequestError as e:
            return {}, str(e)

    def __check_oauth_login(self) -> Tuple[dict[str, Any], str]:
        """
        查询授权服务并转换为统一的数字登录状态。

        成功时持久化访问令牌、刷新令牌和有效时间；成功或过期后清除内存授权状态。

        :return: 状态 2 表示成功、-1 表示过期、0 表示等待；失败时返回空字典和错误文本
        """
        state = self._auth_state.get("state")
        if not state:
            return {}, "state为空"

        try:
            resp = self._request_utils.get_res(
                f"{get_runtime_setting('U115_AUTH_SERVER')}/u115/token", params={"state": state}
            )
            if resp is None:
                return {}, "无法连接到授权服务器"

            result = resp.json()
            status = result.get("status", "pending")

            if status == "completed":
                data = result.get("data", {})
                if data:
                    self.set_config(
                        {
                            "refresh_time": int(time.time()),
                            "access_token": data.get("access_token"),
                            "refresh_token": data.get("refresh_token"),
                            "expires_in": data.get("expires_in"),
                        }
                    )
                    self._auth_state = {}
                    return {"status": 2, "tip": "授权成功"}, ""
                return {}, "授权服务器返回数据不完整"
            elif status == "expired":
                self._auth_state = {}
                return {"status": -1, "tip": result.get("message", "授权已过期")}, ""
            else:
                return {"status": 0, "tip": "等待用户授权"}, ""
        except Exception as e:
            logger.error(f"【115】检查授权状态失败: {str(e)}")
            return {}, f"检查授权状态失败: {str(e)}"

    def __get_access_token(self) -> dict[str, Any]:
        """
        使用已确认的设备码和校验原文换取访问令牌。

        :raises Exception: 设备授权状态缺失、请求无响应或接口返回业务错误
        :return: 授权响应中的令牌数据
        """
        if not self._auth_state:
            raise Exception("【115】请先生成二维码")
        resp = self._request_utils.post_res(
            "https://passportapi.115.com/open/deviceCodeToToken",
            data={
                "uid": self._auth_state["uid"],
                "code_verifier": self._auth_state["code_verifier"],
            },
        )
        if resp is None:
            raise Exception("获取 access_token 失败")
        result = resp.json()
        if result.get("code") != 0:
            raise Exception(result.get("message"))
        data = result["data"]
        if not isinstance(data, dict):
            raise ValueError("授权服务器返回的令牌数据不是对象")
        return data

    def __refresh_access_token(self, refresh_token: str) -> Optional[dict[str, Any]]:
        """
        使用刷新令牌申请新的访问凭据。

        :param refresh_token: 上次授权或刷新返回的刷新令牌
        :return: 新的令牌数据；无响应、业务失败或无数据时返回 None
        """
        resp = self._request_utils.post_res(
            "https://passportapi.115.com/open/refreshToken",
            data={"refresh_token": refresh_token},
        )
        if resp is None:
            logger.error(
                "【115】刷新 access_token 失败：未收到响应"
            )
            return None
        result = resp.json()
        if result.get("code") != 0:
            logger.warn(
                f"【115】刷新 access_token 失败：{result.get('code')} - {result.get('message')}！"
            )
            return None
        data = result.get("data")
        return data if isinstance(data, dict) else None

    @overload
    def _request_api(
        self, method: str, endpoint: str, result_key: None = None,
        **kwargs: Any,
    ) -> Optional[dict[str, Any]]:
        """
        返回开放接口的完整 JSON 对象。
        """
        ...

    @overload
    def _request_api(
        self, method: str, endpoint: str, result_key: Optional[str],
        **kwargs: Any,
    ) -> Optional[Union[dict[str, Any], list[Any]]]:
        """
        返回调用方选取的 JSON 对象或列表字段。
        """
        ...

    def _request_api(
        self,
        method: str,
        endpoint: str,
        result_key: Optional[str] = None,
        *,
        accepted_codes: Tuple[int, ...] = U115_DEFAULT_ACCEPTED_CODES,
        **kwargs: Any,
    ) -> Optional[Union[dict[str, Any], list[Any]]]:
        """
        执行带限流、共享冷却和有限重试的开放接口请求。

        HTTP 429 或访问上限错误触发共享风控冷却；其他 HTTP 错误按指数间隔重试。
        网络调用直接抛出的异常不重试；登录检查异常向上传播。

        :param method: HTTP 方法
        :param endpoint: 以斜杠开头的开放接口相对路径
        :param result_key: 需要提取的响应字段；为空时返回整个响应
        :param accepted_codes: 当前接口可由调用方继续处理的业务码
        :param kwargs: HTTP 请求参数；no_error_log 控制业务错误日志，retry_limit 默认允许重试 3 次
        :return: 响应或指定字段；网络错误、未接受的业务码或重试用尽时返回 None
        """
        self._check_session()

        no_error_log = kwargs.pop("no_error_log", False)
        retry_times = kwargs.pop("retry_limit", 3)

        if endpoint == self.download_endpoint:
            self._download_limiter.acquire()
        else:
            self._api_limiter.acquire()
        self._rate_stats.record()

        # 风控冷却期间快速返回失败，避免在同步工作线程中休眠 3600 秒导致线程池耗尽
        with self._limit_lock:
            wait_until = self._limit_until
        if wait_until > time.time():
            wait_secs = wait_until - time.time()
            logger.warning(
                f"【115】风控冷却中（剩余 {wait_secs:.0f} 秒），跳过本次请求 {endpoint}"
            )
            return None

        try:
            resp = self._request_utils.request(
                method,
                f"{self.base_url}{endpoint}",
                raise_exception=True,
                **kwargs,
            )
        except Exception as e:
            logger.error(f"【115】{method} 请求 {endpoint} 网络错误: {str(e)}")
            return None

        if resp is None:
            logger.warn(f"【115】{method} 请求 {endpoint} 失败！")
            return None

        kwargs["retry_limit"] = retry_times

        if resp.status_code == 429:
            self._rate_stats.log_stats("warning")
            if retry_times <= 0:
                logger.error(
                    f"【115】{method} 请求 {endpoint} 触发限流(429)，重试次数用尽！"
                )
                return None
            with self._limit_lock:
                self._limit_until = max(
                    self._limit_until,
                    time.time() + self.limit_sleep_seconds,
                )
            logger.warning(
                f"【115】触发限流(429)，全体接口进入风控冷却 {self.limit_sleep_seconds} 秒，本次请求直接返回失败"
            )
            return None

        try:
            resp.raise_for_status()
        except Exception as e:
            if retry_times <= 0:
                logger.error(
                    f"【115】{method} 请求 {endpoint} 错误 {e}，重试次数用尽！"
                )
                return None
            kwargs["retry_limit"] = retry_times - 1
            kwargs["no_error_log"] = no_error_log
            sleep_duration = 2 ** (5 - retry_times + 1)
            logger.info(
                f"【115】{method} 请求 {endpoint} 错误 {e}，等待 {sleep_duration} 秒后重试..."
            )
            time.sleep(sleep_duration)
            return self._request_api(
                method,
                endpoint,
                result_key,
                accepted_codes=accepted_codes,
                **kwargs,
            )

        ret_data = resp.json()
        if not isinstance(ret_data, dict):
            logger.warning("开放接口返回了非对象 JSON：%s", endpoint)
            return None
        if ret_data.get("code") not in accepted_codes:
            error_msg = ret_data.get("message", "")
            if not no_error_log:
                logger.warn(f"【115】{method} 请求 {endpoint} 出错：{error_msg}")
            if "已达到当前访问上限" in error_msg:
                self._rate_stats.log_stats("warning")
                if retry_times <= 0:
                    logger.error(
                        f"【115】{method} 请求 {endpoint} 触发风控(访问上限)，重试次数用尽！"
                    )
                    return None
                with self._limit_lock:
                    self._limit_until = max(
                        self._limit_until,
                        time.time() + self.limit_sleep_seconds,
                    )
                logger.warning(
                    f"【115】触发风控(访问上限)，全体接口进入风控冷却 {self.limit_sleep_seconds} 秒，本次请求直接返回失败"
                )
                return None
            return None

        if result_key:
            value = ret_data.get(result_key)
            return value if isinstance(value, (dict, list)) else None
        return ret_data

    @staticmethod
    def _calc_upload_sha1(filepath: Path) -> Tuple[str, str]:
        """
        单遍读取文件，计算上传初始化所需的完整 SHA1 和前 128 MiB 前缀 SHA1。

        读取过程中回收已消费的页缓存，避免大文件挤占受限容器的内存。

        :param filepath: 本地源文件
        :return: 小写十六进制的完整摘要和前缀摘要；文件不足 128 MiB 时两者相同
        """
        digests = streaming_digests(
            filepath,
            {"full": _sha1, "prefix": _sha1},
            {"prefix": U115_UPLOAD_PREID_BYTES},
        )
        return digests["full"], digests["prefix"]

    @staticmethod
    def __get_upload_part_size(file_size: int) -> int:
        """
        按约 96 个分片的目标选择上传分片档位。

        向上选择预设档位，超过最大档位时截为 1 GiB；后续 OSS SDK 仍可调整实际分片大小。

        :param file_size: 文件总字节数；非正数使用最小档位
        :return: 10 MiB 至 1 GiB 的分片字节数
        """
        if file_size <= 0:
            return U115_UPLOAD_PART_SIZE_STEPS[0]

        target_part_size = max(
            MIN_U115_UPLOAD_PART_SIZE,
            (file_size + U115_UPLOAD_PART_COUNT_TARGET - 1)
            // U115_UPLOAD_PART_COUNT_TARGET,
        )
        for part_size in U115_UPLOAD_PART_SIZE_STEPS:
            if target_part_size <= part_size:
                return part_size
        return U115_UPLOAD_PART_SIZE_STEPS[-1]

    def init_storage(self) -> None:
        """
        清除本实例的临时授权状态与容量缓存，不影响其他账号。
        """
        self._auth_state.clear()
        self._usage_cache = None
        self._usage_cache_until = 0.0

    def list_strict(self, fileitem: _SchemaFileItem) -> List[_SchemaFileItem]:
        """
        严格列出直接子项，用于要求完整快照的同步和整理任务。

        :param fileitem: 已解析的目录
        :return: 全部分页合并的文件清单
        :raises StorageQueryError: 无法确认目录、请求出错或分页返回无效
        """
        if fileitem.type != "dir" or not fileitem.path or (fileitem.path != "/" and not fileitem.fileid):
            raise StorageQueryError("缺少存储目录标识")
        try:
            return self.list(fileitem, strict=True)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise StorageQueryError("无法完整读取存储目录") from exc

    def _directory_id(self, fileitem: _SchemaFileItem) -> Optional[str]:
        """优先使用清单中的目录编号，兼容只给绝对路径的文件管理请求。"""
        if fileitem.path == "/":
            return "0"
        if fileitem.fileid or not fileitem.path:
            return fileitem.fileid
        resolved = self.get_item(Path(fileitem.path))
        if not resolved:
            logger.warn(f"【115】获取目录 {fileitem.path} 失败！")
            return None
        return resolved.fileid

    def list(self, fileitem: _SchemaFileItem, *, strict: bool = False) -> List[_SchemaFileItem]:
        """
        分页列出目录直接子项，文件输入则刷新其详情。

        每页读取最多 1000 项，以短页结束；目录列表请求失败时抛出 FileNotFoundError。

        :param strict: 启用完整性检查，任何一页不可确认时整次列举失败
        :param fileitem: 待查询文件或目录；目录缺少标识时先按路径补查
        :return: 文件项列表；文件详情或目录标识查询失败时返回空列表
        """
        if not fileitem.path:
            return []
        if fileitem.type == "file":
            detail_item = self.detail(fileitem)
            return [detail_item] if detail_item else []
        cid = self._directory_id(fileitem)
        if not cid:
            return []
        items = []
        offset = 0
        seen: set[str] = set()

        while True:
            resp = self._request_api(
                "GET",
                "/open/ufile/files",
                "data",
                params={
                    "cid": int(cid),
                    "limit": 1000,
                    "offset": offset,
                    "cur": True,
                    "show_dir": 1,
                },
            )
            if resp is None:
                raise FileNotFoundError(f"【115】{fileitem.path} 检索出错！")
            if strict and not isinstance(resp, list):
                raise StorageQueryError("115 目录分页返回无效")
            if not isinstance(resp, list) or not resp:
                break
            for item in resp:
                if strict:
                    if (not isinstance(item, dict) or not item.get("fid") or str(item["fid"]) in seen
                            or item.get("fc") not in ("0", "1") or not item.get("fn")):
                        raise StorageQueryError("115 目录分页重复或子项无效")
                    seen.add(str(item["fid"]))
                if not isinstance(item, dict):
                    continue
                parent_path = Path(fileitem.path)
                item_name = item["fn"]
                full_path = parent_path / item_name
                items.append(
                    _SchemaFileItem(
                        storage=self.storage,
                        fileid=str(item["fid"]),
                        parent_fileid=cid,
                        name=item["fn"],
                        basename=Path(item["fn"]).stem,
                        extension=item["ico"] if item["fc"] == "1" else None,
                        type="dir" if item["fc"] == "0" else "file",
                        path=full_path.as_posix() + ("/" if item["fc"] == "0" else ""),
                        size=item["fs"] if item["fc"] == "1" else None,
                        modify_time=item["upt"],
                        pickcode=item["pc"],
                    )
                )

            if len(resp) < 1000:
                break
            offset += len(resp)

        return items

    def create_folder(
        self, parent_item: _SchemaFileItem, name: str
    ) -> Optional[_SchemaFileItem]:
        """
        在指定父目录下创建目录，同名已存在时重新查询。

        :param parent_item: 父目录；根路径或缺少标识时使用目录标识 0
        :param name: 要创建的直接子目录名
        :return: 新目录或已存在的目录项；失败时返回 None
        """
        if not parent_item.path:
            return None
        new_path = Path(parent_item.path) / name
        resp = self._request_api(
            "POST",
            "/open/folder/add",
            data={
                "pid": 0 if parent_item.path == "/" else int(parent_item.fileid or 0),
                "file_name": name,
            },
        )
        if not resp:
            return None
        if not resp.get("state"):
            if resp.get("code") == 20004:
                return self.get_item(new_path)
            logger.warn(f"【115】创建目录失败: {resp.get('error')}")
            return None
        return _SchemaFileItem(
            storage=self.storage,
            fileid=str(resp["data"]["file_id"]),
            path=new_path.as_posix() + "/",
            name=name,
            basename=name,
            type="dir",
            modify_time=int(time.time()),
        )

    def _upload_state(self) -> U115UploadStateStore:
        """
        返回上传状态缓存，首次使用时创建。
        """
        store = cast(Optional[U115UploadStateStore], getattr(self, "_upload_state_store", None))
        if store is None:
            store = U115UploadStateStore()
            self._upload_state_store = store
        return store

    def __upload_hashes(self, local_path: Path, identity: U115UploadFileIdentity) -> Tuple[str, str]:
        """
        取得上传初始化所需的摘要，文件身份未变时复用缓存，避免重新读取整个文件。

        计算前后文件身份不一致时不缓存结果，防止把读取期间被改写的摘要留给后续上传。

        :param local_path: 本地源文件
        :param identity: 计算前读取的文件身份
        :return: (完整 SHA1, 前 128 MiB SHA1)
        """
        store = self._upload_state()
        cached = store.load_hashes(identity)
        if cached:
            logger.info(f"【115】{local_path.name} 文件未变化，复用已缓存的上传摘要")
            return cached
        file_sha1, file_preid = self._calc_upload_sha1(local_path)
        if U115UploadFileIdentity.of(local_path) == identity:
            store.save_hashes(identity, file_sha1, file_preid)
        else:
            logger.warn(f"【115】{local_path.name} 在计算摘要期间发生变化，不缓存本次摘要")
        return file_sha1, file_preid

    def upload(
        self,
        target_dir: _SchemaFileItem,
        local_path: Path,
        new_name: Optional[str] = None,
    ) -> Optional[_SchemaFileItem]:
        """
        上传本地文件，支持秒传校验、OSS 分片传输和中断后续传。

        二次校验使用服务端指定的闭区间内容摘要；秒传后优先按远端标识查询。
        文件身份（路径、设备、inode、大小、修改时间）未变时复用缓存的摘要；
        同一文件上传到同一目标的未完成分片任务经 OSS 列举核对后只补传缺失分片，
        核对失败则重新创建分片任务。凭据过期时对当前分片或完成请求最多刷新重试 5 次。
        取消不主动中止远端分片任务并保留续传记录；分片阶段的其他异常向上传播。
        成功后若索引尚不可见，按目标路径合成文件项，不保证此时已有远端文件标识。
        完成回调失败时先核验目标身份，无法确认则交由调用方人工复核，禁止自动重传。
        秒传回执与路径命中不同 ID 时，仅在同目录、同名、大小及 SHA1 均一致后清理本次冗余副本。

        :param target_dir: 带文件标识的目标目录
        :param local_path: 本地源文件，完成后保留
        :param new_name: 目标文件名；为空时沿用源文件名
        :return: 上传或已存在的目标项；初始化、明确上传失败或取消时返回 None
        :raises StorageOperationUncertainError: 数据可能已上传，但无法确认 115 目标文件身份
        """
        # oss2 连同阿里云 SDK 约 19MB，存储发现会导入全部存储实现，上传时才按需导入
        import oss2
        from oss2 import determine_part_size

        target_name = new_name or local_path.name
        target_path = Path(cast(str, target_dir.path)) / target_name
        identity = U115UploadFileIdentity.of(local_path)
        file_size = identity.size
        file_sha1, file_preid = self.__upload_hashes(local_path, identity)

        target_cid = target_dir.fileid
        target_param = f"U_1_{target_cid}"
        resume_scope = (str(target_cid), target_name)

        init_data = {
            "file_name": target_name,
            "file_size": file_size,
            "target": target_param,
            "fileid": file_sha1,
            "preid": file_preid,
        }
        init_resp = self._request_api("POST", "/open/upload/init", data=init_data)
        if not init_resp:
            return None
        if not init_resp.get("state"):
            logger.warn(f"【115】初始化上传失败: {init_resp.get('error')}")
            return None
        init_result = cast(dict[str, Any], init_resp.get("data"))
        logger.debug(f"【115】上传 Step 1 初始化结果: {_mask_u115_log_fields(init_result)}")
        bucket_name = init_result.get("bucket")
        object_name = init_result.get("object")
        callback = init_result.get("callback")
        sign_check = init_result.get("sign_check")
        pick_code = init_result.get("pick_code")
        sign_key = init_result.get("sign_key")

        if init_result.get("code") in [700, 701] and sign_check:
            # 校验区间以连字符分隔，首尾字节都计入内容摘要。
            sign_checks = sign_check.split("-")
            start = int(sign_checks[0])
            end = int(sign_checks[1])
            with open(local_path, "rb") as f:
                f.seek(start)
                chunk = f.read(end - start + 1)
                sign_val = _sha1(chunk).hexdigest().upper()
            init_data.update(
                {"pick_code": pick_code, "sign_key": sign_key, "sign_val": sign_val}
            )
            init_resp = self._request_api("POST", "/open/upload/init", data=init_data)
            if not init_resp:
                return None
            if not init_resp.get("state"):
                logger.warn(f"【115】上传二次认证失败: {init_resp.get('error')}")
                return None
            init_result = cast(dict[str, Any], init_resp.get("data"))
            logger.debug(f"【115】上传 Step 2 二次认证结果: {_mask_u115_log_fields(init_result)}")
            if not pick_code:
                pick_code = init_result.get("pick_code")
            if not bucket_name:
                bucket_name = init_result.get("bucket")
            if not object_name:
                object_name = init_result.get("object")
            if not callback:
                callback = init_result.get("callback")

        if init_result.get("status") == 2:
            logger.info(f"【115】{target_name} 秒传成功")
            self._upload_state().clear_resume(identity, resume_scope)
            return self.__resolve_rapid_upload(
                init_result.get("file_id"), target_path, local_path, file_size,
                target_dir=target_dir, file_sha1=file_sha1,
            )

        token_resp = self._request_api("GET", "/open/upload/get_token", "data")
        if not isinstance(token_resp, dict) or not token_resp:
            logger.warn("【115】获取上传凭证失败")
            return None
        logger.debug(f"【115】上传 Step 4 获取上传凭证结果: {_mask_u115_log_fields(token_resp)}")

        bucket_name, object_name, callback, resume_state = self.__negotiate_upload_session(
            file_size, target_param, file_sha1, pick_code,
            (bucket_name, object_name, callback),
            self._upload_state().load_resume(identity, resume_scope),
        )
        bucket = oss2.Bucket(
            oss2.StsAuth(
                access_key_id=token_resp.get("AccessKeyId"),
                access_key_secret=token_resp.get("AccessKeySecret"),
                security_token=token_resp.get("SecurityToken"),
            ),
            token_resp.get("endpoint"),
            bucket_name,
        )
        part_size = determine_part_size(
            file_size, preferred_size=self.__get_upload_part_size(file_size)
        )

        logger.info(
            f"【115】开始上传: {local_path} -> {target_path}，分片大小：{size_tools.format_compact_size(part_size)}"
        )
        progress_callback = transfer_process(local_path.as_posix())
        session = _U115MultipartSession(
            bucket=bucket, bucket_name=cast(str, bucket_name), object_name=cast(str, object_name),
            file_size=file_size, part_size=part_size, target_name=target_name,
            identity=identity, scope=resume_scope, file_sha1=file_sha1,
            pick_code=str((resume_state.pick_code if resume_state else pick_code) or ""),
        )
        self.__prepare_multipart(session, resume_state)
        if not self.__upload_missing_parts(session, local_path, progress_callback):
            return None
        progress_callback(100)
        return self.__complete_multipart(
            session, cast(dict[str, str], callback), target_path, local_path,
        )

    def __request_upload_resume(
        self, file_size: int, target_param: str, file_sha1: str, pick_code: Any,
    ) -> Optional[dict[str, Any]]:
        """
        调用 115 断点续传接口取回上传会话的 OSS 目标和回调参数。

        :param file_size: 源文件字节数
        :param target_param: 115 上传目标参数
        :param file_sha1: 完整 SHA1
        :param pick_code: 上传会话提取码
        :return: 接口数据；失败或为空时返回 None
        """
        resume_resp = self._request_api(
            "POST",
            "/open/upload/resume",
            "data",
            data={
                "file_size": file_size,
                "target": target_param,
                "fileid": file_sha1,
                "pick_code": pick_code,
            },
        )
        if isinstance(resume_resp, dict) and resume_resp:
            logger.debug(f"【115】上传 Step 5 断点续传结果: {_mask_u115_log_fields(resume_resp)}")
            return resume_resp
        return None

    def __negotiate_upload_session(
        self, file_size: int, target_param: str, file_sha1: str, pick_code: Any,
        init_target: Tuple[Any, Any, Any],
        resume_state: Optional[U115MultipartResumeState],
    ) -> Tuple[Any, Any, Any, Optional[U115MultipartResumeState]]:
        """
        确定本次上传使用的 OSS 目标与回调，并判断续传记录是否仍对应同一 OSS 对象。

        续传记录的提取码与本次初始化不同时，先按记录的提取码调用续传接口；只有接口返回的
        存储桶、对象名与记录一致且带回调参数时才沿用旧会话，否则放弃记录并按原流程处理。

        :param file_size: 源文件字节数
        :param target_param: 115 上传目标参数
        :param file_sha1: 完整 SHA1
        :param pick_code: 本次初始化返回的提取码
        :param init_target: 本次初始化返回的 (存储桶, 对象名, 回调参数)
        :param resume_state: 本地续传记录
        :return: (存储桶, 对象名, 回调参数, 可尝试续传的记录或 None)
        """
        bucket_name, object_name, callback = init_target
        if resume_state is not None and resume_state.pick_code and resume_state.pick_code != pick_code:
            previous = self.__request_upload_resume(
                file_size, target_param, file_sha1, resume_state.pick_code,
            )
            if (previous is not None
                    and previous.get("bucket") == resume_state.bucket
                    and previous.get("object") == resume_state.object_name
                    and isinstance(previous.get("callback"), dict)):
                return resume_state.bucket, resume_state.object_name, previous["callback"], resume_state
            logger.info("【115】上次的上传会话已失效，重新创建分片上传")
            resume_state = None
        current = self.__request_upload_resume(file_size, target_param, file_sha1, pick_code)
        if current is not None and current.get("callback"):
            callback = current["callback"]
        if resume_state is not None and (resume_state.bucket, resume_state.object_name) != (bucket_name, object_name):
            logger.info("【115】上传目标对象已变化，重新创建分片上传")
            resume_state = None
        return bucket_name, object_name, callback, resume_state

    def __refresh_upload_bucket(self, bucket_name: str) -> Any:
        """
        刷新临时上传凭据并重建同一存储桶的 OSS 客户端。

        :param bucket_name: OSS 存储桶名
        :raises Exception: 无法取得新的临时上传凭据
        :return: 使用新凭据的存储桶客户端
        """
        import oss2

        token_resp = self._request_api("GET", "/open/upload/get_token", "data")
        if not isinstance(token_resp, dict) or not token_resp:
            raise Exception("【115】重新获取上传凭证失败")
        logger.info("【115】已重新获取上传凭证，继续上传")
        return oss2.Bucket(
            oss2.StsAuth(
                access_key_id=token_resp.get("AccessKeyId"),
                access_key_secret=token_resp.get("AccessKeySecret"),
                security_token=token_resp.get("SecurityToken"),
            ),
            token_resp.get("endpoint"),
            bucket_name,
        )

    def __call_oss(
        self, session: _U115MultipartSession, action: Callable[[Any], _T], description: str,
    ) -> _T:
        """
        执行 OSS 请求，上传凭证过期时刷新凭证后重试（最多重试 5 次）。

        :param session: 分片上传上下文，刷新后替换其存储桶客户端
        :param action: 接收存储桶客户端并发起请求的回调
        :param description: 重试日志中的操作描述
        :return: 回调返回值
        :raises oss2.exceptions.OssError: 非凭证过期错误或重试次数用尽
        """
        import oss2

        retries = 0
        while True:
            try:
                return action(session.bucket)
            except oss2.exceptions.OssError as e:
                if e.status == 403 and e.code == "SecurityTokenExpired" and retries < 5:
                    retries += 1
                    logger.warn(
                        f"【115】上传凭证已过期，重新获取凭证后重试{description}（第 {retries} 次）"
                    )
                    session.bucket = self.__refresh_upload_bucket(session.bucket_name)
                    continue
                raise

    def __save_resume_state(self, session: _U115MultipartSession, prune: bool = False) -> None:
        """
        保存当前分片进度，供中断后续传。

        :param session: 分片上传上下文
        :param prune: 是否回收过期和超额记录
        """
        self._upload_state().save_resume(session.identity, session.scope, session.resume_state(), prune=prune)

    def __clear_resume_state(self, session: _U115MultipartSession) -> None:
        """
        删除本次上传的续传记录。

        :param session: 分片上传上下文
        """
        self._upload_state().clear_resume(session.identity, session.scope)

    def __restore_uploaded_parts(
        self, session: _U115MultipartSession, state: U115MultipartResumeState,
    ) -> Optional[dict[int, Tuple[str, int]]]:
        """
        向 OSS 列举续传记录中分片任务的已上传分片，并核对能否安全复用。

        摘要、分片大小或 OSS 目标与本次不同、任务已不存在、列举失败或分片不符时都放弃续传；
        分片不符时尽力中止旧任务，避免残留错误数据。

        :param session: 本次上传上下文
        :param state: 本地续传记录
        :return: 可复用的分片映射；不能续传时返回 None
        """
        import oss2

        if (state.file_sha1 != session.file_sha1 or state.part_size != session.part_size
                or (state.bucket, state.object_name) != (session.bucket_name, session.object_name)):
            logger.info(f"【115】{session.target_name} 续传记录与本次上传参数不一致，重新上传")
            return None
        try:
            listed = self.__call_oss(
                session,
                lambda bucket: _list_uploaded_parts(bucket, session.object_name, state.upload_id),
                "列举已上传分片",
            )
        except oss2.exceptions.NoSuchUpload:
            logger.info(f"【115】{session.target_name} 上次的分片上传任务已失效，重新上传")
            return None
        except Exception as e:
            logger.warn(f"【115】{session.target_name} 读取已上传分片失败，重新上传：{e}")
            return None
        parts = _validate_uploaded_parts(listed, session, state)
        if parts is None:
            logger.warn(f"【115】{session.target_name} 已上传分片与本地记录不一致，放弃续传并重新上传")
            try:
                session.bucket.abort_multipart_upload(session.object_name, state.upload_id)
            except Exception as e:
                logger.debug(f"【115】中止旧分片上传任务失败：{e}")
        return parts

    def __prepare_multipart(
        self, session: _U115MultipartSession, resume_state: Optional[U115MultipartResumeState],
    ) -> None:
        """
        复用可核对的旧分片任务，否则创建新任务，并立即保存续传记录。

        :param session: 分片上传上下文，写入分片上传标识与已完成分片
        :param resume_state: 本地续传记录
        """
        if resume_state is not None:
            parts = self.__restore_uploaded_parts(session, resume_state)
            if parts is not None:
                session.upload_id = resume_state.upload_id
                session.parts = parts
                self.__save_resume_state(session)
                return
        session.upload_id = session.bucket.init_multipart_upload(
            session.object_name, params={"encoding-type": "url", "sequential": ""}
        ).upload_id
        session.parts = {}
        self.__save_resume_state(session, prune=True)

    def __upload_missing_parts(
        self, session: _U115MultipartSession, local_path: Path,
        progress_callback: Callable[[float], Any],
    ) -> bool:
        """
        顺序上传尚未完成的分片，每片确认后保存续传记录。

        :param session: 分片上传上下文
        :param local_path: 本地源文件
        :param progress_callback: 接收 0~100 进度百分比的回调
        :return: 全部分片已上传返回 True；被取消返回 False
        """
        from oss2 import SizedFileAdapter

        file_size, target_name = session.file_size, session.target_name
        uploaded = sum(size for _etag, size in session.parts.values())
        if session.parts:
            logger.info(
                f"【115】{target_name} 续传：跳过已上传的 {len(session.parts)} 个分片"
                f"（{size_tools.format_compact_size(uploaded)}）"
            )
            progress_callback(uploaded * 100 / file_size)
        # 顺序读取并在游标之后回收页缓存；关闭时回收整个文件的干净缓存
        with DropBehindReader(open(local_path, "rb")) as fileobj:
            for part_number in range(1, session.total_parts + 1):
                if runtime_stop_state.consume_transfer_stop(local_path.as_posix()):
                    logger.info(f"【115】{local_path} 上传已取消！")
                    return False
                if part_number in session.parts:
                    continue
                offset = (part_number - 1) * session.part_size
                num_to_upload = session.expected_part_size(part_number)
                logger.info(
                    f"【115】开始上传 {target_name} 分片 {part_number}: {offset} -> {offset + num_to_upload}"
                )

                def send_part(bucket: Any, number: int = part_number, start: int = offset,
                              length: int = num_to_upload) -> Any:
                    """
                    从分片起始位置读取并上传一个分片，失败重试时重新定位。
                    """
                    fileobj.seek(start)
                    return bucket.upload_part(
                        session.object_name, session.upload_id, number,
                        data=SizedFileAdapter(fileobj, length),
                    )

                result = self.__call_oss(session, send_part, f" {target_name} 分片 {part_number}")
                session.parts[part_number] = (result.etag, num_to_upload)
                self.__save_resume_state(session)
                # 分片确认后不会再回读，立即回收该分片剩余的页缓存
                fileobj.release_consumed()
                logger.info(f"【115】{target_name} 分片 {part_number} 上传完成")
                uploaded += num_to_upload
                progress_callback(uploaded * 100 / file_size)
        return True

    def __complete_multipart(
        self, session: _U115MultipartSession, callback: dict[str, str],
        target_path: Path, local_path: Path,
    ) -> Optional[_SchemaFileItem]:
        """
        按分片号顺序提交全部分片并解析 115 回调；提交有结果后删除续传记录。

        :param session: 分片上传上下文
        :param callback: 115 回调参数，含 callback 与 callback_var
        :param target_path: 完整目标路径
        :param local_path: 本地源文件
        :return: 上传后的目标项；明确失败时返回 None
        :raises StorageOperationUncertainError: 数据可能已上传，但无法确认 115 目标文件身份
        """
        import oss2
        from oss2.models import PartInfo

        target_name = target_path.name
        if sorted(session.parts) != list(range(1, session.total_parts + 1)):
            logger.error(f"【115】{target_name} 分片不完整，放弃完成上传")
            self.__clear_resume_state(session)
            return None
        parts = [PartInfo(number, etag) for number, (etag, _size) in sorted(session.parts.items())]
        headers = {
            "X-oss-callback": cast(str, oss2.utils.b64encode_as_string(callback["callback"])),
            "x-oss-callback-var": cast(str, oss2.utils.b64encode_as_string(callback["callback_var"])),
            "x-oss-forbid-overwrite": "false",
        }
        try:
            result = self.__call_oss(
                session,
                lambda bucket: bucket.complete_multipart_upload(
                    session.object_name, session.upload_id, parts, headers=headers
                ),
                "完成上传",
            )
        except oss2.exceptions.OssError as e:
            self.__clear_resume_state(session)
            if e.status == 203 or e.code == "CallbackFailed":
                return self.__verify_completed_upload(target_path, session.file_size, session.file_sha1)
            if e.code != "FileAlreadyExists":
                logger.error(
                    f"【115】{target_name} 上传失败: {e.status}, 错误码: {e.code}, 详情: {e.message}"
                )
                return None
            logger.warn(f"【115】{target_name} 已存在")
            uploaded_item = self.get_item(target_path)
            if uploaded_item:
                return uploaded_item
            logger.warn(
                f"【115】{target_name} 上传已完成但元数据暂不可见，使用目标路径构造整理结果"
            )
            return self.__build_uploaded_fileitem(target_path, local_path, session.file_size)
        self.__clear_resume_state(session)
        if result.status not in (200, 203):
            logger.warn(f"【115】{target_name} 上传失败，错误码: {result.status}")
            return None
        return self.__resolve_upload_completion(
            result, target_path, local_path, session.file_size, session.file_sha1,
        )

    def __resolve_upload_completion(
        self, result: Any, target_path: Path, local_path: Path,
        file_size: int, file_sha1: str,
    ) -> _SchemaFileItem:
        """
        解析 OSS 完成回调，回调失败时仅凭远端身份核验确认成功。

        HTTP 203 表示 OSS 已保存对象但回调失败；缺失或无效回调同样不能证明 115 已登记文件。
        只有明确成功的 HTTP 200 回调继续允许索引延迟时使用临时元数据。

        :param result: OSS 完成请求返回的 200 或 203 响应
        :param target_path: 上传请求指定的完整目标路径
        :param local_path: 本地源文件，仅用于成功回执的兼容元数据
        :param file_size: 已上传文件的精确字节数
        :param file_sha1: 上传初始化使用的完整 SHA1
        :return: 已确认的远端文件或明确成功回调对应的临时文件项
        :raises StorageOperationUncertainError: 回调及远端查询无法确认目标身份
        """
        try:
            callback_result = result.resp.response.json()
        except Exception:
            callback_result = None
        if (result.status == 203 or not isinstance(callback_result, dict)
                or not callback_result.get("state")):
            logger.warn(
                f"【115】{target_path.name} 上传完成回调未确认（HTTP {result.status}），正在核验远端文件"
            )
            callback_data = callback_result.get("data") if isinstance(callback_result, dict) else None
            file_id = callback_data.get("file_id") if isinstance(callback_data, dict) else None
            return self.__verify_completed_upload(target_path, file_size, file_sha1, file_id)
        logger.info(f"【115】{target_path.name} 上传成功")
        return self.get_item(target_path) or self.__build_uploaded_fileitem(
            target_path, local_path, file_size,
        )

    def __verify_completed_upload(
        self, target_path: Path, file_size: int, file_sha1: str,
        file_id: Optional[Union[str, int]] = None,
    ) -> _SchemaFileItem:
        """
        按目标目录和名称核验回调异常后的文件，不触发初始化、补传或源文件删除。

        必须取得文件标识、文件类型、原名和精确大小；回调提供标识或远端提供 SHA1 时一并核对。
        目录暂不可见、查询失败和身份不符均保留不确定性，不能当作上传未执行。

        :param target_path: 上传指定的完整目标路径，路径查询同时限定目标目录
        :param file_size: 本地上传内容的精确字节数
        :param file_sha1: 上传初始化使用的完整 SHA1
        :param file_id: 回调可用时返回的远端文件标识；未提供时不核对该项
        :return: 身份核验通过的远端文件项
        :raises StorageOperationUncertainError: 目标不可见、查询失败或文件身份不一致
        """
        try:
            resp = self._request_api(
                "POST", "/open/folder/get_info", data={"path": target_path.as_posix()},
                no_error_log=True, accepted_codes=U115_GET_INFO_ACCEPTED_CODES,
            )
            data = resp.get("data") if resp and resp.get("state") else None
            if not isinstance(data, dict) or not data.get("file_id"):
                raise ValueError("目标文件元数据尚不可见")
            if (str(data.get("file_category")) != "1"
                    or data.get("file_name") != target_path.name
                    or str(data.get("size_byte")) != str(file_size)):
                raise ValueError("目标文件类型、名称或精确大小不一致")
            if file_id is not None and str(data["file_id"]) != str(file_id):
                raise ValueError("目标文件标识与回调不一致")
            if data.get("sha1") and str(data["sha1"]).casefold() != file_sha1.casefold():
                raise ValueError("目标文件 SHA1 不一致")
            return _SchemaFileItem(
                storage=self.storage, fileid=str(data["file_id"]),
                path=target_path.as_posix(), type="file", name=target_path.name,
                basename=target_path.stem, extension=target_path.suffix[1:] or None,
                size=file_size, pickcode=data.get("pick_code"), modify_time=data.get("utime"),
            )
        except Exception as error:
            raise StorageOperationUncertainError(
                f"【115】{target_path} 上传可能已完成，但无法确认远端文件身份，"
                f"已保留源文件，禁止自动重传，请人工复核：{error}"
            ) from error

    def __build_uploaded_fileitem(
        self, target_path: Path, local_path: Path, file_size: int
    ) -> _SchemaFileItem:
        """
        为上传成功但目录索引尚不可见的文件构造临时元数据。

        :param target_path: 最终目标文件路径
        :param local_path: 本地源文件，存在时读取其修改时间
        :param file_size: 已上传文件的字节数
        :return: 不带远端文件标识的目标文件项
        """
        return _SchemaFileItem(
            storage=self.storage,
            path=target_path.as_posix(),
            type="file",
            name=target_path.name,
            basename=target_path.stem,
            extension=target_path.suffix[1:] or None,
            size=file_size,
            modify_time=local_path.stat().st_mtime if local_path.exists() else None,
        )

    def _risk_cooldown_active(self) -> bool:
        """
        判断全体开放接口是否处于共享风控冷却期。

        :return: 冷却截止时间尚未到达时返回 True
        """
        with self._limit_lock:
            return self._limit_until > time.time()

    def __resolve_rapid_upload(
        self, file_id: Optional[Union[str, int]], target_path: Path,
        local_path: Path, file_size: int, *, target_dir: _SchemaFileItem, file_sha1: str,
    ) -> _SchemaFileItem:
        """
        确认秒传结果，无法确认时沿用按路径查询和临时元数据兜底。

        秒传已在远端生效，取消信号不在此处消费，避免把已存在的目标误报为失败。
        风控冷却期间不再发起任何确认查询，直接返回临时元数据。

        :param file_id: 秒传初始化返回的远端文件标识；缺失时跳过按标识确认
        :param target_path: 上传请求指定的完整目标路径
        :param local_path: 本地源文件，用于临时元数据的修改时间
        :param file_size: 本地上传内容的精确字节数
        :param target_dir: 上传指定的目录，用于限定重名文件的内容核验范围
        :param file_sha1: 本地完整 SHA1，不能仅凭同名、同大小清理冗余副本
        :return: 已确认的远端文件项，或按目标路径构造的临时文件项
        """
        if file_id:
            logger.debug(f"【115】{target_path.name} 使用秒传返回ID获取文件信息")
            confirmed = self.__confirm_rapid_upload(file_id, target_path, file_size)
            if confirmed:
                return self.__reconcile_rapid_upload(confirmed, target_dir, file_sha1)
        if self._risk_cooldown_active():
            logger.warn(f"【115】{target_path.name} 秒传后风控冷却中，使用目标路径构造整理结果")
            return self.__build_uploaded_fileitem(target_path, local_path, file_size)
        uploaded_item = self.get_item(target_path)
        return uploaded_item or self.__build_uploaded_fileitem(
            target_path, local_path, file_size
        )

    def __reconcile_rapid_upload(
        self, uploaded: _SchemaFileItem, target_dir: _SchemaFileItem, file_sha1: str,
    ) -> _SchemaFileItem:
        """
        收敛秒传偶发的同内容重名副本，使回执与后续路径查询指向同一文件。

        正常情况只追加一次路径查询；两个 ID 不同时才分页核对目录内的同名、大小和 SHA1。
        只删除本次秒传返回的副本，保留路径命中项及其他既有文件。证据不足时沿用原回执，
        让整理步骤继续拦停不一致的目标；清理结果不确定时禁止自动重传。

        :param uploaded: 已按秒传 ID 确认的文件项
        :param target_dir: 上传请求指定的目标目录
        :param file_sha1: 本地完整 SHA1
        :return: 冗余副本已清理时返回路径命中项，否则保留秒传回执
        :raises StorageOperationUncertainError: 冗余副本的删除未明确成功
        """
        if not target_dir.fileid or self._risk_cooldown_active():
            return uploaded
        target_path = Path(cast(str, uploaded.path))
        retained = self.get_item(target_path)
        if (retained is None or not retained.fileid or retained.fileid == uploaded.fileid
                or retained.type != "file" or retained.name != target_path.name
                or retained.size != uploaded.size):
            return uploaded
        try:
            matched_ids = self.__rapid_upload_content_ids(target_dir, uploaded, file_sha1)
            if not {uploaded.fileid, retained.fileid}.issubset(matched_ids):
                return uploaded
            current = self.get_item_strict(target_path)
        except Exception as error:
            logger.warn(f"【115】{target_path} 重名副本核验失败，保留原秒传回执：{error}")
            return uploaded
        if (current is None or current.fileid != retained.fileid
                or current.type != "file" or current.name != target_path.name
                or current.size != uploaded.size):
            return uploaded
        try:
            if not self.delete(uploaded):
                raise ValueError("删除接口未确认成功")
        except Exception as error:
            raise StorageOperationUncertainError(
                f"【115】{target_path} 秒传已完成，但冗余副本清理结果不确定，"
                f"请人工复核，禁止自动重传：{error}"
            ) from error
        logger.info(f"【115】{target_path} 已清理本次秒传冗余副本 {uploaded.fileid}，保留 {current.fileid}")
        return current

    def __rapid_upload_content_ids(
        self, target_dir: _SchemaFileItem, uploaded: _SchemaFileItem, file_sha1: str,
    ) -> set[str]:
        """
        分页取得目标目录中与秒传内容完全匹配的文件 ID，不执行任何清理。

        列表失败或响应格式错误时丢弃部分结果，避免用不完整证据发起删除。

        :param target_dir: 带目录 ID 的上传目标
        :param uploaded: 提供目标文件名和精确字节数的秒传回执
        :param file_sha1: 本地完整 SHA1，比较时忽略大小写
        :return: 同目录、同名、同大小且同 SHA1 的文件 ID 集合
        :raises StorageQueryError: 目录分页查询失败或响应不是列表
        """
        matched: set[str] = set()
        target_name = Path(cast(str, uploaded.path)).name
        offset = 0
        while True:
            entries = self._request_api(
                "GET", "/open/ufile/files", "data",
                params={"cid": int(cast(str, target_dir.fileid)), "limit": 1000,
                        "offset": offset, "cur": True, "show_dir": 1},
            )
            if not isinstance(entries, list):
                raise StorageQueryError(f"【115】无法核验 {target_dir.path} 的重名文件")
            for entry in entries:
                if (isinstance(entry, dict) and entry.get("fid")
                        and str(entry.get("fc")) == "1" and entry.get("fn") == target_name
                        and str(entry.get("fs")) == str(uploaded.size)
                        and isinstance(entry.get("sha1"), str)
                        and entry["sha1"].casefold() == file_sha1.casefold()):
                    matched.add(str(entry["fid"]))
            if len(entries) < 1000:
                return matched
            offset += len(entries)

    def __confirm_rapid_upload(
        self, file_id: Union[str, int], target_path: Path, file_size: int,
    ) -> Optional[_SchemaFileItem]:
        """
        按秒传返回的文件标识有限重试查询详情，替代固定等待。

        首次立即查询，未确认时按 U115_RAPID_UPLOAD_CONFIRM_DELAYS 退避重试；每次查询仍经过接口限流，
        进入风控冷却后立即停止。详情必须是同一标识的文件且精确大小一致；
        标识与类型匹配但大小尚未填充时，重试用尽后以本地精确字节数补全大小返回。

        :param file_id: 秒传初始化返回的远端文件标识
        :param target_path: 上传请求指定的完整目标路径，作为返回文件项的路径
        :param file_size: 本地上传内容的精确字节数
        :return: 已确认或大小待填充的文件项；均未取得时返回 None
        """
        pending: Optional[dict[str, Any]] = None
        for attempt, delay in enumerate((0.0, *U115_RAPID_UPLOAD_CONFIRM_DELAYS)):
            if self._risk_cooldown_active():
                logger.debug(f"【115】{target_path.name} 风控冷却中，停止秒传确认")
                break
            if delay:
                time.sleep(delay)
            info = self._request_api(
                "GET", "/open/folder/get_info", "data",
                params={"file_id": int(file_id)}, no_error_log=True,
            )
            state = self.__rapid_upload_info_state(info, file_id, file_size)
            if state == "confirmed":
                return self.__fileitem_from_info(target_path, cast(dict[str, Any], info))
            if state == "pending":
                pending = cast(dict[str, Any], info)
            logger.debug(f"【115】{target_path.name} 第 {attempt + 1} 次秒传确认未通过：{state}")
        if pending is None:
            return None
        logger.info(f"【115】{target_path.name} 秒传文件大小尚未同步，使用本地精确字节数")
        return self.__fileitem_from_info(target_path, {**pending, "size_byte": file_size})

    @staticmethod
    def __rapid_upload_info_state(
        info: Any, file_id: Union[str, int], file_size: int,
    ) -> str:
        """
        判断秒传后的文件详情是否足以确认目标文件。

        :param info: 文件详情接口的 data 对象，查询失败时为 None
        :param file_id: 秒传初始化返回的远端文件标识
        :param file_size: 本地上传内容的精确字节数
        :return: confirmed 表示已确认；pending 表示同一文件但大小未填充；其他值说明未确认原因
        """
        if not isinstance(info, dict) or not info.get("file_id"):
            return "not_visible"
        if str(info["file_id"]) != str(file_id) or info.get("file_category") != "1":
            return "mismatch"
        try:
            remote_size = int(info.get("size_byte") or 0)
        except (TypeError, ValueError):
            return "mismatch"
        if remote_size == file_size:
            return "confirmed"
        return "pending" if remote_size == 0 else "mismatch"

    def _resolve_stream_user_agent(self) -> str:
        """
        返回与 /open/ufile/downurl 签链会话一致的 User-Agent。
        """
        get_user_agent = getattr(self._request_utils, "get_user_agent", None)
        if callable(get_user_agent):
            ua = get_user_agent()
            if ua:
                return str(ua)
        get_headers = getattr(self._request_utils, "get_headers", None)
        headers = get_headers() if callable(get_headers) else getattr(self._request_utils, "_headers", None)
        if isinstance(headers, dict):
            for key, value in headers.items():
                if str(key).lower() == "user-agent" and value is not None:
                    text = str(value).strip()
                    if text:
                        return text
        ua = getattr(self._request_utils, "_ua", None)
        if ua:
            return str(ua)
        return str(get_runtime_setting("NORMAL_USER_AGENT"))

    def get_stream_url(self, fileitem: _SchemaFileItem) -> Optional[Tuple[str, dict[str, str]]]:
        """
        返回 115 网盘文件的直链与请求头，用于 HTTP Range 渐进式流媒体代理。
        """
        if not fileitem.path:
            return None
        pickcode = fileitem.pickcode
        if not pickcode:
            detail = self.get_item(Path(fileitem.path))
            if not detail or not detail.pickcode:
                return None
            pickcode = detail.pickcode
        download_info = self._request_api(
            "POST", "/open/ufile/downurl", "data", data={"pick_code": pickcode}
        )
        if not isinstance(download_info, dict) or not download_info:
            return None
        download_url = list(download_info.values())[0].get("url", {}).get("url")
        if not download_url:
            return None
        return str(download_url), {"User-Agent": self._resolve_stream_user_agent()}

    def download(self, fileitem: _SchemaFileItem, path: Optional[Path] = None) -> Optional[Path]:
        """
        查询下载地址后将云端文件写入本地目录并报告进度。

        同名目标会被覆盖；取消时保留部分文件，异常时尝试删除部分文件。

        :param fileitem: 提供源文件路径和名称的文件项
        :param path: 本地目标目录；为空时使用临时目录，目录需已存在
        :return: 下载完成的本地路径；查询失败、取消或传输异常时返回 None
        """
        if not fileitem.path:
            return None
        detail = self.get_item(Path(fileitem.path))
        if not detail:
            logger.error(f"【115】获取文件详情失败: {fileitem.name}")
            return None

        download_info = self._request_api(
            "POST", "/open/ufile/downurl", "data", data={"pick_code": detail.pickcode}
        )
        if not isinstance(download_info, dict) or not download_info:
            logger.error(f"【115】获取下载链接失败: {fileitem.name}")
            return None

        download_url = list(download_info.values())[0].get("url", {}).get("url")
        if not download_url:
            logger.error(f"【115】下载链接为空: {fileitem.name}")
            return None

        local_path = self._build_download_path(fileitem, path or get_runtime_setting('TEMP_PATH'))
        if not local_path:
            return None

        file_size = detail.size

        logger.info(f"【115】开始下载: {fileitem.name} -> {local_path}")
        progress_callback = transfer_process(Path(fileitem.path).as_posix())

        try:
            with self._request_utils.get_stream(
                download_url, raise_exception=True
            ) as r:
                if r is None:
                    return None
                r.raise_for_status()
                downloaded_size = 0

                with open(local_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=self.chunk_size):
                        if runtime_stop_state.consume_transfer_stop(fileitem.path):
                            logger.info(f"【115】{fileitem.path} 下载已取消！")
                            r.close()
                            return None
                        f.write(chunk)
                        downloaded_size += len(chunk)
                        if file_size:
                            progress = (downloaded_size * 100) / file_size
                            progress_callback(progress)

                progress_callback(100)
                logger.info(f"【115】下载完成: {fileitem.name}")
        except HttpRequestError as e:
            logger.error(f"【115】下载网络错误: {fileitem.name} - {str(e)}")
            if local_path.exists():
                local_path.unlink()
            return None
        except Exception as e:
            logger.error(f"【115】下载失败: {fileitem.name} - {str(e)}")
            if local_path.exists():
                local_path.unlink()
            return None

        return local_path

    def check(self) -> bool:
        """
        检查本地凭据是否能提供访问令牌。

        :return: 存在访问令牌时返回 True；不代表已执行远端权限检查
        """
        return self.access_token is not None

    def delete(self, fileitem: _SchemaFileItem) -> bool:
        """
        向 115 提交文件或目录删除请求。

        :param fileitem: 带远端文件标识的待删除项
        :return: 接口明确返回成功时为 True；请求失败或业务拒绝时为 False
        """
        if not fileitem.fileid:
            return False
        try:
            resp = self._request_api(
                "POST", "/open/ufile/delete", data={"file_ids": int(fileitem.fileid)}
            )
            return bool(isinstance(resp, dict) and resp.get("state"))
        except HttpRequestError:
            return False

    def rename(self, fileitem: _SchemaFileItem, name: str) -> bool:
        """
        修改远端文件或目录名称。

        :param fileitem: 带远端文件标识的目标项
        :param name: 新的名称
        :return: 响应中的 state 为真时返回 True；无响应或失败时返回 False
        """
        if not fileitem.fileid:
            return False
        resp = self._request_api(
            "POST",
            "/open/ufile/update",
            data={"file_id": int(fileitem.fileid), "file_name": name},
        )
        if not resp:
            return False
        if resp["state"]:
            return True
        return False

    def __get_info_item(self, path: Path) -> Optional[_SchemaFileItem]:
        """
        查询路径详情并区分目标不存在与状态无法确认。

        业务码 20004 和 430004 分别表示记录、路径不存在。

        :raises StorageQueryError: 请求失败或业务码不属于可确认的结果
        :param path: 云盘内的绝对路径
        :return: 文件或目录项；可接受响应缺少数据或文件标识时返回 None
        """
        resp = self._request_api(
            "POST",
            "/open/folder/get_info",
            data={"path": path.as_posix()},
            no_error_log=True,
            accepted_codes=U115_GET_INFO_ACCEPTED_CODES,
        )
        if resp is None:
            raise StorageQueryError(f"【115】无法确认文件状态（请求失败或接口错误）: {path}")
        data = resp.get("data") if isinstance(resp, dict) else None
        if not data or not data.get("file_id"):
            # 115 对记录不存在和路径不存在返回不同业务码，两者都可确认目标不存在
            return None
        return self.__fileitem_from_info(path, data)

    def __fileitem_from_info(self, path: Path, data: dict[str, Any]) -> _SchemaFileItem:
        """
        将文件详情接口的数据转换为指定路径的文件项。

        展示用 size 已舍入，文件大小必须取 size_byte 精确字节数，供清理源文件前的身份校验使用。

        :param path: 文件项使用的云盘绝对路径，目录会追加末尾斜杠
        :param data: 文件详情接口返回的 data 对象，必须带文件标识、类型、名称、提取码和修改时间
        :return: 文件或目录项
        """
        is_file = data["file_category"] == "1"
        return _SchemaFileItem(
            storage=self.storage,
            fileid=str(data["file_id"]),
            path=path.as_posix() + ("/" if data["file_category"] == "0" else ""),
            type="file" if is_file else "dir",
            name=data["file_name"],
            basename=Path(data["file_name"]).stem,
            extension=Path(data["file_name"]).suffix[1:] if is_file else None,
            pickcode=data["pick_code"],
            size=data["size_byte"] if is_file else None,
            modify_time=data["utime"],
        )

    def get_item(self, path: Path) -> Optional[_SchemaFileItem]:
        """
        宽松查询路径，将查询异常转换为未找到。

        :param path: 云盘内的绝对路径
        :return: 文件或目录项；不存在或查询异常时返回 None
        """
        try:
            return self.__get_info_item(path)
        except Exception as e:
            logger.debug(f"【115】获取文件信息失败: {str(e)}")
            return None

    def get_item_strict(self, path: Path) -> Optional[_SchemaFileItem]:
        """
        严格查询路径，保留状态无法确认的错误。

        :raises StorageQueryError: 网络、授权或其他错误导致状态无法确认
        :param path: 云盘内的绝对路径
        :return: 文件或目录项；明确不存在时返回 None
        """
        try:
            return self.__get_info_item(path)
        except StorageQueryError:
            raise
        except Exception as e:
            raise StorageQueryError(f"【115】查询文件信息失败: {path} - {e}") from e

    def get_folder(self, path: Path) -> Optional[_SchemaFileItem]:
        """
        查询目标路径，缺失时从根目录逐级查找或创建。

        已存在的目标直接返回，不额外验证其是否为目录。

        :param path: 云盘内的绝对目录路径
        :return: 已存在的项或创建后的目录；创建失败时返回 None
        """

        def __find_dir(
            _fileitem: _SchemaFileItem, _name: str
        ) -> Optional[_SchemaFileItem]:
            """
            在父目录直接子项中查找精确同名的目录。

            :param _fileitem: 待列举的父目录
            :param _name: 目标子目录名称
            :return: 匹配目录；不存在时返回 None
            """
            for sub_folder in self.list(_fileitem):
                if sub_folder.type != "dir":
                    continue
                if sub_folder.name == _name:
                    return sub_folder
            return None

        folder = self.get_item(path)
        if folder:
            return folder
        fileitem = _SchemaFileItem(storage=self.storage, path="/")
        for part in path.parts[1:]:
            dir_file = __find_dir(fileitem, part)
            if dir_file:
                fileitem = dir_file
            else:
                dir_file = self.create_folder(fileitem, part)
                if not dir_file:
                    logger.warn(f"【115】创建目录 {fileitem.path}{part} 失败！")
                    return None
                fileitem = dir_file
        return fileitem

    def detail(self, fileitem: _SchemaFileItem) -> Optional[_SchemaFileItem]:
        """
        按文件项路径刷新远端元数据。

        :param fileitem: 提供查询路径的文件或目录项
        :return: 查到的项；不存在或查询失败时返回 None
        """
        if not fileitem.path:
            return None
        return self.get_item(Path(fileitem.path))

    def copy(self, fileitem: _SchemaFileItem, path: Path, new_name: str, **_kwargs: Any) -> bool:
        """
        兼容布尔复制接口，使用隔离暂存目录避免操作目标目录中的同名旧文件。

        :param fileitem: 源文件项；缺少远端标识时先按路径查询
        :param path: 已存在的目标目录路径
        :param new_name: 复制后的名称
        :return: 完成复制、改名和目标身份核验时为 True，否则为 False
        """
        try:
            return self.copy_item(fileitem, path, new_name) is not None
        except StorageQueryError as error:
            logger.warn(f"【115】复制未完成: {error}")
            return False

    def copy_item(
            self, fileitem: _SchemaFileItem, path: Path, new_name: str,
    ) -> Optional[_SchemaFileItem]:
        """
        在独立目录内复制和改名，再按文件 ID 移入目标，返回严格确认的文件项。

        115 复制接口先保留源名；直接复制进媒体目录可能生成编号副本，按原名查询还
        可能误改已有文件。暂存目录使用随机名称，异常时保留现场并交由人工复核。
        复制请求不做 HTTP 层自动重放，空目录清理失败不撤销已经确认的传输成功。

        :param fileitem: 带大小和远端文件 ID 的源文件
        :param path: 已存在的目标目录
        :param new_name: 最终文件名，已有同名目标时拒绝操作
        :return: 最终文件项；明确失败时为 None
        :raises StorageQueryError: 复制结果缺少身份或无法确认，保留暂存文件
        """
        destination = self.get_item_strict(path)
        if not destination or not destination.fileid or destination.type != "dir":
            return None
        if self.get_item_strict(path / new_name) is not None:
            return None
        if not fileitem.path:
            raise StorageQueryError("【115】复制源缺少路径")
        source = self.get_item_strict(Path(fileitem.path))
        if (not source or not source.fileid or not source.name
                or source.type == "file" and source.size is None):
            raise StorageQueryError(f"【115】复制源身份无法确认: {fileitem.path}")
        if fileitem.fileid and fileitem.fileid != source.fileid:
            raise StorageQueryError(f"【115】复制源已被替换: {fileitem.path}")
        if source.size != fileitem.size or source.type != fileitem.type:
            raise StorageQueryError(f"【115】复制源大小或类型已变化: {fileitem.path}")
        staging = self.create_folder(destination, f"mp-transfer-{secrets.token_hex(16)}")
        if not staging or not staging.fileid or not staging.path:
            return None
        if self.list(staging):
            raise StorageQueryError(f"【115】复制暂存目录非空，保留现场: {staging.path}")
        resp = self._request_api(
            "POST", "/open/ufile/copy", retry_limit=0,
            data={"file_id": int(source.fileid), "pid": int(staging.fileid)},
        )
        if not isinstance(resp, dict) or not resp.get("state"):
            raise StorageQueryError(f"【115】复制结果无法确认，保留暂存目录: {staging.path}")
        copied = self.get_item_strict(Path(staging.path) / source.name)
        if (not copied or not copied.fileid or copied.fileid == source.fileid
                or copied.size != source.size or copied.type != source.type):
            raise StorageQueryError(f"【115】复制文件身份无法确认，保留暂存目录: {staging.path}")
        if copied.name != new_name:
            if not self.rename(copied, new_name):
                raise StorageQueryError(f"【115】复制后改名失败，保留暂存目录: {staging.path}")
            copied = self.__confirm_transfer_item(copied, Path(staging.path) / new_name)
        result = self.move_item(copied, path, new_name)
        if result is None:
            raise StorageQueryError(f"【115】复制后改名或移动未完成，保留暂存目录: {staging.path}")
        self.__cleanup_transfer_directory(staging)
        return result

    def __cleanup_transfer_directory(self, staging: _SchemaFileItem) -> None:
        """
        只清理已经移出成功副本的空目录，清理失败不得再次执行复制。

        :param staging: 本次复制创建的独立暂存目录；非空或查询失败时保留
        """
        try:
            if self.list(staging) or not self.delete(staging):
                logger.warn(f"【115】文件整理完成，暂存目录未清理: {staging.path}")
        except Exception as error:
            logger.warn(f"【115】文件整理完成，暂存目录清理失败: {staging.path} - {error}")

    def move(self, fileitem: _SchemaFileItem, path: Path, new_name: str) -> bool:
        """
        兼容布尔移动接口，始终按源文件 ID 操作并严格确认最终目标。

        :param fileitem: 源文件项；缺少远端标识时先按路径查询
        :param path: 已存在的目标目录路径
        :param new_name: 移动后的名称
        :return: 移动、改名及目标身份核验成功时为 True，否则为 False
        """
        try:
            return self.move_item(fileitem, path, new_name) is not None
        except StorageQueryError as error:
            logger.warn(f"【115】移动未完成: {error}")
            return False

    def move_item(
            self, fileitem: _SchemaFileItem, path: Path, new_name: str,
    ) -> Optional[_SchemaFileItem]:
        """
        按 ID 移动和改名，避免查询原名时误操作目标目录中的旧文件。

        改名或移动失败可能已有外部副作用，持久整理必须进入人工复核而非自动重放。

        :param fileitem: 待移动文件的路径和冻结身份
        :param path: 已存在的目标目录
        :param new_name: 最终文件名
        :return: 严格核验 ID、类型和大小后的目标；明确失败时为 None
        :raises StorageQueryError: 源或目标身份变化，或无法取得严格查询结果
        """
        if not fileitem.path:
            raise StorageQueryError("【115】移动源缺少路径")
        source = self.get_item_strict(Path(fileitem.path))
        if not source or not source.fileid:
            return None
        if fileitem.fileid and fileitem.fileid != source.fileid:
            raise StorageQueryError(f"【115】移动源已被替换: {fileitem.path}")
        if source.size != fileitem.size or source.type != fileitem.type:
            raise StorageQueryError(f"【115】移动源大小或类型已变化: {fileitem.path}")
        dest_fileitem = self.get_item_strict(path)
        if not dest_fileitem or not dest_fileitem.fileid or dest_fileitem.type != "dir":
            return None
        if self.get_item_strict(path / new_name) is not None:
            return None
        resp = self._request_api(
            "POST", "/open/ufile/move", retry_limit=0,
            data={"file_ids": int(source.fileid), "to_cid": int(dest_fileitem.fileid)},
        )
        if not isinstance(resp, dict) or not resp.get("state"):
            return None
        if source.name != new_name and not self.rename(source, new_name):
            return None
        return self.__confirm_transfer_item(source, path / new_name)

    def __confirm_transfer_item(self, source: _SchemaFileItem, path: Path) -> _SchemaFileItem:
        """
        严格确认改名或移动后的对象仍具有原 ID、类型及精确大小。

        :param source: 操作前已确认的对象身份
        :param path: 操作后应出现的路径
        :return: 严格查询确认的文件项
        :raises StorageQueryError: 目标缺失、被替换或大小类型发生变化
        """
        result = self.get_item_strict(path)
        if (not result or result.fileid != source.fileid
                or result.type != source.type or result.size != source.size):
            raise StorageQueryError(f"【115】传输目标身份无法确认: {path}")
        return result

    def link(self, fileitem: _SchemaFileItem, target_file: Path) -> bool:
        """
        保留硬链接入口；115 云盘不支持此操作。

        :param fileitem: 源文件项，当前不使用
        :param target_file: 链接目标路径，当前不使用
        :return: 固定返回 False，不创建链接
        """
        return False

    def softlink(self, fileitem: _SchemaFileItem, target_file: Path) -> bool:
        """
        保留软链接入口；115 云盘不支持此操作。

        :param fileitem: 源文件项，当前不使用
        :param target_file: 链接目标路径，当前不使用
        :return: 固定返回 False，不创建链接
        """
        return False

    def usage(self) -> Optional[_SchemaStorageUsage]:
        """
        查询账号空间的总容量与可用容量（短期缓存并在风控冷却期返回缓存值，避免高频轮询耗尽配额或阻塞线程）。

        :return: 以字节计的容量信息；未登录或接口无数据时返回缓存或 None
        """
        now = time.time()
        if self._usage_cache is not None and now < self._usage_cache_until:
            return self._usage_cache
        with self._limit_lock:
            if self._limit_until > now:
                return self._usage_cache
        try:
            resp = self._request_api("GET", "/open/user/info", "data")
            if not isinstance(resp, dict) or not resp:
                return self._usage_cache
            space = resp["rt_space_info"]
            usage = _SchemaStorageUsage(
                total=space["all_total"]["size"], available=space["all_remain"]["size"]
            )
            self._usage_cache = usage
            self._usage_cache_until = now + 300.0
            return usage
        except NoCheckInException:
            return None
