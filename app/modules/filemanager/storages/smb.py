"""
SMB 单共享与多共享存储的路径映射、严格查询和服务端文件操作。
"""

import errno
import ntpath
import struct
import threading
import time
from collections.abc import Callable
from pathlib import Path
from stat import S_IFDIR, S_IFREG, S_ISDIR
from typing import Any, Iterator, List, NamedTuple, Optional, TypeVar, Union

from app.foundation.singleton import Singleton
from app.modules.filemanager.storages import StorageBase, transfer_process
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.runtime.stop import runtime_stop_state
from app.schemas.exception import StorageQueryError
from app.schemas.file import FileItem as _SchemaFileItem
from app.schemas.file import StorageUsage as _SchemaStorageUsage
from app.schemas.types import StorageSchema

# SMB SDK（smbclient/smbprotocol/spnego）约 12MB，存储发现会导入全部存储实现，
# 因此各方法内按需导入，未配置 SMB 时不加载

SMBResult = TypeVar("SMBResult")


class _DirectoryAttributes(NamedTuple):
    """单条 SMB 目录回执，保留与严格 stat 相同的 100ns 精度。"""

    name: str
    flags: int
    st_mode: int
    st_size: int
    st_mtime: int
    st_mtime_ns: int
    st_chgtime_ns: int


def _directory_attributes(buffer: bytes) -> Iterator[_DirectoryAttributes]:
    """读取 FILE_ID_FULL_DIRECTORY_INFORMATION 原始时间，避免 SDK 转 datetime 抹去末位。"""
    from smbprotocol.file_info import FileAttributes
    from smbprotocol.structure import DateTimeField

    header = struct.Struct("<IIQQQQQQIIIIQ")
    offset = 0
    while len(buffer) - offset >= header.size:
        following, _, _, _, modified, changed, size, _, flags, name_size, _, _, _ = header.unpack_from(buffer, offset)
        end = offset + header.size + name_size
        if (not name_size or name_size % 2 or end > len(buffer)
                or following and (offset + following < end or offset + following >= len(buffer))):
            break
        name = buffer[offset + header.size:end].decode("utf-16-le")
        if name not in (".", ".."):
            if not name or any(character in name for character in ("/", "\\", "\x00", ":")):
                raise ValueError("SMB 目录回执包含无效文件名")
            mtime = (modified - DateTimeField.EPOCH_FILETIME) * 100
            mode = S_IFDIR if flags & FileAttributes.FILE_ATTRIBUTE_DIRECTORY else S_IFREG
            yield _DirectoryAttributes(name, flags, mode, size, mtime // 1_000_000_000, mtime,
                                       (changed - DateTimeField.EPOCH_FILETIME) * 100)
        if not following:
            return
        offset += following
    raise ValueError("SMB 目录回执不完整")


def _query_directory_attributes(path: str, **options: Any) -> list[_DirectoryAttributes]:
    """一次遍历读取每批目录属性。读取或解析失败时不对调用方暴露中间批次。"""
    from smbclient._io import SMBDirectoryIO
    from smbprotocol.exceptions import NoMoreFiles
    from smbprotocol.file_info import FileInformationClass
    from smbprotocol.open import QueryDirectoryFlags, SMB2QueryDirectoryResponse

    rows: list[_DirectoryAttributes] = []
    with SMBDirectoryIO(path, share_access="rwd", **options) as directory:
        handle = directory.fd
        tree = handle.tree_connect
        flags = QueryDirectoryFlags.SMB2_RESTART_SCANS
        while True:
            message, _ = handle.query_directory(
                "*", FileInformationClass.FILE_ID_FULL_DIRECTORY_INFORMATION, flags=flags, send=False,
            )
            request = handle.connection.send(message, tree.session.session_id, tree.tree_connect_id)
            try:
                raw = handle.connection.receive(request)
            except NoMoreFiles:
                return rows
            response = SMB2QueryDirectoryResponse()
            response.unpack(raw["data"].get_value())
            rows.extend(_directory_attributes(response["buffer"].get_value()))
            flags = 0


class SMBConnectionError(Exception):
    """
    SMB 连接错误。
    """

    pass


class _SMBReadStream:
    """
    为 SMB 流式播放句柄提供线程安全的定位、分块读取、关闭与断线感知包装。

    浏览器播放大视频时会并发发起多个 HTTP Range 请求并在探头后立即取消旧请求：
    - 单句柄锁保证 ``seek`` / ``read`` / ``close`` 不会并发重入同一 SMB 句柄；
    - 存储实例级读锁串行化共享连接上的单个分块读取，避免多线程同时读空 ``smbprotocol``
      credits 触发 ``credits available`` 异常或 0 字节短读提前截断响应；
    - 读取阶段遇到连接故障时同步使当前连接代次失效，让下一次 Range 请求自动重连。
    """

    def __init__(
        self,
        raw: Any,
        io_lock: threading.RLock,
        on_error: Callable[[Exception], None],
    ) -> None:
        """
        绑定底层 SMB 文件句柄、共享连接读锁与断线失效回调。

        :param raw: ``smbclient.open_file`` 返回的只读二进制句柄
        :param io_lock: 所属 SMB 存储实例的共享连接读写锁
        :param on_error: 读取异常时触发的断线状态更新回调
        """
        self._raw = raw
        self._io_lock = io_lock
        self._on_error = on_error
        self._handle_lock = threading.RLock()
        self._closed = False

    def seek(self, offset: int, whence: int = 0) -> int:
        """
        在句柄锁保护下移动文件读取偏移。

        :param offset: 目标字节偏移
        :param whence: 定位基准（默认从文件头开始）
        :return: 移动后的绝对字节偏移
        """
        with self._handle_lock:
            if self._closed:
                return 0
            return int(self._raw.seek(offset, whence))

    def read(self, size: int = -1) -> bytes:
        """
        在实例读锁与句柄锁保护下读取一块字节；已关闭时直接返回空字节。

        :param size: 本次期望读取的最大字节数
        :return: 读取到的字节数据；已关闭或到达文件末尾时返回空字节
        """
        with self._handle_lock:
            if self._closed:
                return b""
            with self._io_lock:
                if self._closed:
                    return b""
                try:
                    data = self._raw.read(size)
                    return bytes(data) if data else b""
                except Exception as err:
                    self._on_error(err)
                    raise

    def close(self) -> None:
        """
        幂等关闭底层 SMB 文件句柄，等待在途读块结束后再发送关闭指令。
        """
        with self._handle_lock:
            if self._closed:
                return
            self._closed = True
            with self._io_lock:
                try:
                    self._raw.close()
                except Exception as err:
                    logger.debug(f"【SMB】关闭流式句柄失败：{err}")


class SMB(StorageBase, metaclass=Singleton):
    """
    通过 smbclient 操作已配置的 SMB 共享及其文件。

    单共享模式使用共享内路径；多共享模式在虚拟根下暴露各共享名称。
    客户端按实例 ID 复用，连接缓存、重连锁和资源清理均限定在当前实例内。
    """

    # 存储类型
    schema = StorageSchema.SMB

    # 支持的整理方式
    transtype = {
        "move": "移动",
        "copy": "复制",
        "link": "硬链接",
    }

    # 文件读写块大小，默认 10 MiB
    chunk_size = 10 * 1024 * 1024

    # 重连失败后等待 30 秒，避免整理队列对故障服务器连续认证。
    reconnect_interval = 30
    # 每次重建都推进代数，旧请求的迟到异常不能再次清除新连接。
    _connection_generation = 0

    @property
    def snapshot_check_folder_modtime(self) -> bool:
        """
        禁用目录修改时间剪枝，避免漏掉后代目录变化。

        :return: 固定为 False，快照遍历到配置深度上限
        """
        return False

    @property
    def snapshot_strict_query(self) -> bool:
        """
        要求快照使用严格查询，避免故障被记作空目录。

        :return: 固定为 True
        """
        return True

    def __init__(self, storage_id: Optional[str] = None) -> None:
        """
        加载绑定实例的 SMB 配置，并使用私有连接缓存尝试建立连接。

        :param storage_id: 独立实例 ID；省略时兼容首个 SMB 配置
        """
        super().__init__(storage_id)
        self._connection_lock = threading.RLock()
        self._stream_io_lock = threading.RLock()
        self._connection_cache: dict[str, Any] = {}
        self._retired_connections: dict[int, Any] = {}
        self._connection_configuration: dict[str, Any] = {}
        self._connected = False
        self._server_path: Optional[str] = None
        self._shares: dict[str, str] = {}
        self._multi_share = False
        self._host: Optional[str] = None
        self._username: Optional[str] = None
        self._password: Optional[str] = None
        self._port = 445
        self._reconnect_after = 0.0

        with self._connection_lock:
            self._init_connection()

    def _connection_options(self) -> dict[str, Any]:
        """
        给每次 SDK 调用显式传入当前实例的凭据、端口和连接缓存。
        """
        return {
            "username": self._username,
            "password": self._password,
            "port": self._port,
            "encrypt": False,
            "connection_timeout": 60,
            "connection_cache": self._connection_cache,
            "auth_protocol": "negotiate",
        }

    def _init_connection(self) -> None:
        """
        在连接锁内按当前配置建立连接，失败后延迟下一次自动重连。
        """
        self._connection_generation += 1
        self._connected = False
        self._server_path = None
        self._shares = {}
        self._multi_share = False
        from smbclient import ClientConfig, register_session
        try:
            conf = self.get_conf()
            self._connection_configuration = conf
            if not conf:
                return

            self._host = conf.get("host")
            self._username = conf.get("username")
            self._password = conf.get("password")
            domain = conf.get("domain", "")
            if domain and self._username and "\\" not in self._username and "@" not in self._username:
                self._username = f"{domain}\\{self._username}"
            port = conf.get("port", 445)
            self._port = port

            if not self._host:
                return
            self._configure_shares(conf)

            # SDK 的协商策略只有进程级入口；凭据与端口绝不写入全局 ClientConfig。
            ClientConfig(require_secure_negotiate=False)
            register_session(self._host, **self._connection_options())

            self._test_connection()

            self._connected = True
            if self._is_anonymous_access():
                logger.info(f"【SMB】匿名连接成功：{self._server_path}")
            else:
                logger.info(
                    f"【SMB】认证连接成功：{self._server_path} (用户：{self._username})"
                )

        except Exception as e:
            logger.error(f"【SMB】连接初始化失败：{e}")
            self._connected = False
        finally:
            self._reconnect_after = (
                0.0 if self._connected else time.monotonic() + self.reconnect_interval
            )

    def _configure_shares(self, conf: dict[str, object]) -> None:
        """
        显式 shares 配置启用共享根命名空间，旧 share 保持共享内路径。
        """
        self._multi_share = "shares" in conf
        names = conf.get("shares") if self._multi_share else [conf.get("share", "")]
        if not isinstance(names, list) or not names:
            raise ValueError("至少配置一个 SMB 共享名称")
        shares = {}
        for name in names:
            if not isinstance(name, str):
                raise ValueError("SMB 共享名称必须为字符串")
            name = name.strip()
            if not name or name in (".", "..") or any(char in name for char in "/\\:\x00"):
                raise ValueError("SMB 共享名称不能包含路径分隔符或越界目录")
            if name.casefold() in shares:
                raise ValueError("SMB 共享名称不能重复")
            shares[name.casefold()] = name
        self._shares = shares
        server = f"\\\\{self._host}"
        self._server_path = server if self._multi_share else f"{server}\\{names[0].strip()}"

    def _test_connection(self) -> None:
        """
        测试SMB连接。
        """
        import smbclient
        from smbprotocol.exceptions import SMBAuthenticationError, SMBException, SMBResponseException
        try:
            for share in self._shares.values():
                smbclient.listdir(f"\\\\{self._host}\\{share}", **self._connection_options())
        except SMBAuthenticationError as e:
            raise SMBConnectionError(f"SMB认证失败：{e}") from e
        except SMBResponseException as e:
            raise SMBConnectionError(f"SMB响应错误：{e}") from e
        except SMBException as e:
            raise SMBConnectionError(f"SMB连接错误：{e}") from e
        except Exception as e:
            raise SMBConnectionError(f"连接测试失败：{e}") from e

    def _is_anonymous_access(self) -> bool:
        """
        检查是否为匿名访问。
        """
        return not self._username and not self._password

    def _check_connection(self) -> None:
        """
        连接失效时串行替换当前主机的会话，失败后按退避时间再试。

        :raises SMBConnectionError: 未配置共享、处于退避期或重连失败
        """
        with self._connection_lock:
            if self._connection_configuration != self.get_conf():
                self.init_storage()
            if (not self._connected and self._server_path
                    and time.monotonic() >= self._reconnect_after):
                from smbclient import delete_session

                previous = self._connection_cache.get(f"{(self._host or '').lower()}:{self._port}")
                try:
                    # SDK 可能仍缓存 transport.connected 为真的失效会话，直接注册会复用它。
                    delete_session(self._host, port=self._port, timeout=5, connection_cache=self._connection_cache)
                except Exception as err:
                    # SDK 先移除缓存再关闭连接；关闭失败也应继续创建新会话。
                    logger.debug(f"【SMB】关闭失效会话失败：{err}")
                    if previous is not None:
                        self._retired_connections[id(previous)] = previous
                self._init_connection()
            if not self._connected or not self._server_path:
                raise SMBConnectionError("【SMB】连接未建立或已断开，请检查配置！")

    @staticmethod
    def _is_connection_error(error: Exception) -> bool:
        """
        识别网络、会话失效与 credits 耗尽，保留缺失、权限和空间错误。

        :param error: SDK 原始异常或连接探测包装的异常
        :return: 是否需要丢弃缓存会话后重连
        """
        from smbprotocol.exceptions import SMBConnectionClosed, SMBException
        from smbprotocol.header import NtStatus

        if isinstance(error, SMBConnectionError) and isinstance(error.__cause__, Exception):
            return SMB._is_connection_error(error.__cause__)
        if isinstance(error, (ConnectionError, TimeoutError, SMBConnectionClosed)):
            return True
        if isinstance(error, OSError) and error.errno in (
                errno.ECONNRESET, errno.ECONNABORTED, errno.ENOTCONN, errno.EPIPE,
                errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ENETDOWN,
        ):
            return True
        status = getattr(error, "ntstatus", None) or getattr(error, "status", None)
        if status in (
                NtStatus.STATUS_NETWORK_NAME_DELETED, NtStatus.STATUS_USER_SESSION_DELETED,
                NtStatus.STATUS_IO_TIMEOUT,
        ):
            return True
        message = str(error)
        return isinstance(error, SMBException) and (
            ("credits but only" in message and "credits are available" in message)
            or (message.startswith("Connection timeout of ")
                and "response from the server" in message)
        )

    def _call_smb(
            self, operation: Callable[..., SMBResult], *args: Any,
            retry: bool = False, session: bool = True, **kwargs: Any,
    ) -> SMBResult:
        """
        记录 SDK 连接故障，仅对可安全重放的查询重连并重试一次。

        写操作及已打开句柄的读写失败只失效当前连接，由后续操作恢复，避免重复副作用。

        :param operation: SMB SDK 操作或连接探测
        :param args: 操作的位置参数
        :param retry: 是否允许在重连后重放一次只读操作
        :param session: SDK 路径操作注入私有连接参数；已打开句柄的读写设为 False
        :param kwargs: 操作的关键字参数
        :return: SDK 操作的原始结果
        :raises Exception: 普通错误、写操作错误或重试后仍失败的原始异常
        """
        if session and getattr(operation, "__self__", None) is not self:
            kwargs.update(self._connection_options())
        with self._connection_lock:
            generation = self._connection_generation
        try:
            return operation(*args, **kwargs)
        except Exception as err:
            if not self._is_connection_error(err):
                raise
            with self._connection_lock:
                if generation == self._connection_generation:
                    self._connected = False
                    if not retry:
                        self._reconnect_after = time.monotonic() + self.reconnect_interval
            if not retry:
                raise
            self._check_connection()
            return self._call_smb(operation, *args, session=session, **kwargs)

    def _normalize_path(self, path: Union[str, Path], *, writable: bool = False) -> str:
        """
        映射存储路径到已配置共享，禁止越界以及修改虚拟根或共享根。
        """
        path_str = str(path).replace("\\", "/")
        parts = [part for part in path_str.split("/") if part and part != "."]
        if ".." in parts or any(":" in part or "\x00" in part for part in parts):
            raise ValueError("SMB 路径不能越界或包含协议地址")
        if self._multi_share:
            if not parts:
                raise ValueError("SMB 虚拟根目录不能执行文件操作")
            share = self._shares.get(parts[0].casefold())
            if not share:
                raise ValueError(f"SMB 共享未配置：{parts[0]}")
            if writable and len(parts) == 1:
                raise ValueError("不能修改 SMB 共享根目录")
            parts[0] = share
        elif writable and not parts:
            raise ValueError("不能修改 SMB 共享根目录")
        if not self._server_path:
            raise SMBConnectionError("SMB 连接尚未初始化")
        return self._server_path + ("\\" + "\\".join(parts) if parts else "")

    def _relative_path(self, file_path: str) -> str:
        """
        去掉当前命名空间的 UNC 前缀，保留多共享模式的共享名称。
        """
        prefix = f"{self._server_path}\\"
        if not file_path.casefold().startswith(prefix.casefold()):
            raise ValueError("文件不属于当前 SMB 存储")
        return "/" + file_path[len(prefix):].replace("\\", "/")

    def _create_fileitem(
        self, stat_result: Any, file_path: str, name: str, *, strict: bool = False
    ) -> _SchemaFileItem:
        """
        创建文件项。严格查询保留服务端原始纳秒属性，避免同一秒的多次写入被增量扫描合并。
        """
        import smbclient
        try:
            # 严格查询已经取得同一文件的类型，避免每个目录的属性核对再发一次 SMB 请求。
            mode = getattr(stat_result, "st_mode", None) if strict else None
            is_directory = S_ISDIR(mode) if isinstance(mode, int) else self._call_smb(smbclient.path.isdir, file_path, retry=True)

            relative_path = self._relative_path(file_path)
            if not relative_path.startswith("/"):
                relative_path = "/" + relative_path

            if is_directory and not relative_path.endswith("/"):
                relative_path += "/"

            try:
                modify_time = int(stat_result.st_mtime)
            except (AttributeError, TypeError):
                modify_time = int(time.time())

            if is_directory:
                return _SchemaFileItem(
                    storage=self.storage,
                    type="dir",
                    path=relative_path,
                    name=name,
                    basename=name,
                    modify_time=modify_time,
                    modify_time_ns=getattr(stat_result, "st_mtime_ns", None) if strict else None,
                    change_time_ns=getattr(stat_result, "st_chgtime_ns", None) if strict else None,
                )
            else:
                return _SchemaFileItem(
                    storage=self.storage,
                    type="file",
                    path=relative_path,
                    name=name,
                    basename=Path(name).stem,
                    extension=Path(name).suffix[1:] if Path(name).suffix else None,
                    size=getattr(stat_result, "st_size", 0),
                    modify_time=modify_time,
                    modify_time_ns=getattr(stat_result, "st_mtime_ns", None) if strict else None,
                    change_time_ns=getattr(stat_result, "st_chgtime_ns", None) if strict else None,
                )
        except Exception as e:
            if strict:
                raise StorageQueryError(f"【SMB】创建文件项失败: {file_path} - {e}") from e
            logger.error(f"【SMB】创建文件项失败：{e}")
            return _SchemaFileItem(
                storage=self.storage,
                type="file",
                path=self._relative_path(file_path),
                name=name,
                basename=Path(name).stem,
                modify_time=int(time.time()),
            )

    def init_storage(self) -> None:
        """
        保存或重置配置后只关闭本实例的旧会话，再按最新配置重连。
        """
        with self._connection_lock:
            if not self.close():
                raise SMBConnectionError("【SMB】旧连接尚未关闭，请稍后重试")
            self._init_connection()

    def close(self) -> bool:
        """
        有界关闭本实例的全部连接，失败的连接保留供 owner 重试，绝不清理 SDK 全局缓存。

        :return: 全部连接释放后为 True；任何连接关闭失败时为 False
        """
        with self._connection_lock:
            self._connected = False
            pending = {**self._retired_connections, **{
                id(connection): connection for connection in self._connection_cache.values()
            }}
            for identity, connection in pending.items():
                try:
                    connection.disconnect(close=True, timeout=5)
                except Exception as error:
                    self._retired_connections[identity] = connection
                    logger.debug(f"【SMB】关闭实例连接失败，保留重试：{error}")
                    continue
                self._retired_connections.pop(identity, None)
                for key, current in list(self._connection_cache.items()):
                    if current is connection:
                        self._connection_cache.pop(key)
            return not self._retired_connections and not self._connection_cache

    def check(self) -> bool:
        """
        列举各已配置共享以确认连接可用。

        :return: 全部共享探测成功返回 True；连接故障自动恢复一次，仍失败时返回 False
        """
        try:
            self._check_connection()
            self._call_smb(self._test_connection, retry=True)
            return True
        except Exception as e:
            logger.debug(f"【SMB】连接检查失败：{e}")
            return False

    def _list_with_attributes(self, path: str) -> Optional[list[_SchemaFileItem]]:
        """严格列举时批量读取常规条目，重解析点逐项检查，旧服务端沿用严格兼容路径。"""
        import smbclient
        from smbprotocol.exceptions import InvalidInfoClass, NotSupported
        from smbprotocol.file_info import FileAttributes

        try:
            rows = self._call_smb(_query_directory_attributes, path, retry=True)
        except (InvalidInfoClass, NotSupported):
            return None
        items = []
        for row in rows:
            entry = f"{path}\\{row.name}"
            stat = (self._call_smb(smbclient.stat, entry, retry=True)
                    if row.flags & FileAttributes.FILE_ATTRIBUTE_REPARSE_POINT else row)
            items.append(self._create_fileitem(stat, entry, row.name, strict=True))
        return items

    def list_strict(self, fileitem: _SchemaFileItem) -> List[_SchemaFileItem]:
        """
        完整列举目录，任一子项读取失败都拒绝返回部分结果。

        :param fileitem: 目标目录项；文件项会执行严格详情查询
        :return: 完整直接子项列表；文件不存在时为空列表
        :raises StorageQueryError: 连接、目录或任一子项查询失败
        """
        try:
            return self.list(fileitem, strict=True)
        except StorageQueryError:
            raise
        except Exception as err:
            raise StorageQueryError(f"【SMB】查询目录失败: {fileitem.path} - {err}") from err

    def list(self, fileitem: _SchemaFileItem, *, strict: bool = False) -> List[_SchemaFileItem]:
        """
        浏览共享中的文件或目录，支持严格与普通容错模式。

        :param fileitem: 待浏览项；多共享模式的根目录返回已配置共享列表
        :param strict: 是否传播查询错误；默认 False，普通浏览会跳过失败子项
        :return: 文件自身或直接子项列表；普通模式失败可返回部分结果或空列表
        """
        import smbclient
        from smbprotocol.exceptions import SMBException, SMBResponseException
        try:
            self._check_connection()

            file_path = fileitem.path
            if not file_path:
                raise StorageQueryError("【SMB】文件查询缺少路径")

            if fileitem.type == "file":
                item = self.get_item_strict(Path(file_path)) if strict else self.detail(fileitem)
                if item:
                    return [item]
                return []

            if self._multi_share and not file_path.rstrip("/\\"):
                return [
                    _SchemaFileItem(storage=self.storage, type="dir", path=f"/{share}/",
                                    name=share, basename=share)
                    for share in self._shares.values()
                ]

            smb_path = self._normalize_path(file_path.rstrip("/"))
            if strict and (items := self._list_with_attributes(smb_path)) is not None:
                return items

            try:
                entries = self._call_smb(smbclient.listdir, smb_path, retry=True)
            except (SMBResponseException, SMBException) as e:
                logger.error(f"【SMB】列出目录失败: {smb_path} - {e}")
                if strict:
                    raise
                return []

            items = []
            for entry in entries:
                if entry in [".", ".."]:
                    continue

                entry_path = f"{smb_path}\\{entry}"
                try:
                    stat_result = self._call_smb(smbclient.stat, entry_path, retry=True)
                    item = self._create_fileitem(stat_result, entry_path, entry, strict=strict)
                    items.append(item)
                except Exception as e:
                    if strict:
                        raise
                    logger.debug(f"【SMB】获取文件信息失败: {entry_path} - {e}")
                    continue

            return items
        except Exception as e:
            if strict:
                raise
            logger.error(f"【SMB】列出文件失败: {e}")
            return []

    def create_folder(
        self, fileitem: _SchemaFileItem, name: str
    ) -> Optional[_SchemaFileItem]:
        """
        创建共享内子目录，不允许修改虚拟根或共享根。

        :param fileitem: 已有父目录项
        :param name: 新子目录名称
        :return: 创建后的目录项；路径、连接或创建失败返回 None
        """
        import smbclient
        try:
            self._check_connection()
            file_path = fileitem.path
            if not file_path:
                raise ValueError("父目录路径不能为空")

            new_path = self._normalize_path(Path(file_path) / name, writable=True)

            self._call_smb(smbclient.mkdir, new_path)

            return _SchemaFileItem(
                storage=self.storage,
                type="dir",
                path=f"{file_path.rstrip('/')}/{name}/",
                name=name,
                basename=name,
                modify_time=int(time.time()),
            )
        except Exception as e:
            logger.error(f"【SMB】创建目录失败: {e}")
            return None

    def get_folder(self, path: Path) -> Optional[_SchemaFileItem]:
        """
        取得共享内目录，必要时逐级创建缺失目录。

        :param path: 以根目录开头的存储路径，多共享模式包含共享名
        :return: 目标目录项；父项查询或创建失败返回 None
        """
        folder = self.get_item(path)
        if folder:
            return folder

        parts = path.parts
        current_path = Path("/")

        for part in parts[1:]:
            current_path = current_path / part
            folder = self.get_item(current_path)
            if not folder:
                parent_folder = self.get_item(current_path.parent)
                if not parent_folder:
                    logger.error(f"【SMB】父目录不存在: {current_path.parent}")
                    return None
                folder = self.create_folder(parent_folder, part)
                if not folder:
                    return None

        return folder

    def get_item(self, path: Path) -> Optional[_SchemaFileItem]:
        """
        查询存储路径，根路径返回虚拟目录信息。

        :param path: 存储内路径，多共享模式包含共享名
        :return: 文件或目录项；不存在、路径不合法或查询失败返回 None
        """
        import smbclient
        try:
            self._check_connection()

            if str(path) == "/":
                return _SchemaFileItem(
                    storage=self.storage,
                    type="dir",
                    path="/",
                    name="",
                    basename="",
                    modify_time=int(time.time()),
                )

            smb_path = self._normalize_path(str(path).rstrip("/"))

            if not self._call_smb(smbclient.path.exists, smb_path, retry=True):
                return None

            stat_result = self._call_smb(smbclient.stat, smb_path, retry=True)
            file_name = Path(path).name

            return self._create_fileitem(stat_result, smb_path, file_name)

        except Exception as e:
            logger.debug(f"【SMB】获取文件项失败: {e}")
            return None

    def get_item_strict(self, path: Path) -> Optional[_SchemaFileItem]:
        """
        严格查询 SMB 路径，区分缺失和连接或认证故障。

        :param path: 需要确认状态的存储内路径
        :return: 文件或目录项；只有 ENOENT 或 ENOTDIR 表示确认缺失并返回 None
        :raises StorageQueryError: 连接、路径或元数据状态无法确认
        """
        import smbclient
        try:
            self._check_connection()

            if str(path) == "/":
                return _SchemaFileItem(
                    storage=self.storage,
                    type="dir",
                    path="/",
                    name="",
                    basename="",
                    modify_time=int(time.time()),
                )

            smb_path = self._normalize_path(str(path).rstrip("/"))
            try:
                stat_result = self._call_smb(smbclient.stat, smb_path, retry=True)
            except OSError as err:
                if err.errno in (errno.ENOENT, errno.ENOTDIR):
                    return None
                raise StorageQueryError(f"【SMB】查询文件项失败: {path} - {err}") from err
            return self._create_fileitem(stat_result, smb_path, Path(path).name, strict=True)
        except StorageQueryError:
            raise
        except Exception as e:
            raise StorageQueryError(f"【SMB】查询文件项失败: {path} - {e}") from e

    def detail(self, fileitem: _SchemaFileItem) -> Optional[_SchemaFileItem]:
        """
        按存储项路径重新查询元数据。

        :param fileitem: 待查询的文件或目录项
        :return: 最新存储项；不存在或普通查询失败返回 None
        """
        return self.get_item(Path(fileitem.path)) if fileitem.path else None

    def delete(self, fileitem: _SchemaFileItem) -> bool:
        """
        删除文件或递归删除目录，保护虚拟根和共享根。

        :param fileitem: 待删除的存储项；type 决定文件或目录删除方式
        :return: 删除完成或普通存在性检查显示路径缺失返回 True；其他失败返回 False
        """
        import smbclient
        from smbprotocol.exceptions import SMBException, SMBResponseException
        try:
            self._check_connection()
            file_path = fileitem.path
            if not file_path:
                raise ValueError("文件路径不能为空")

            smb_path = self._normalize_path(file_path.rstrip("/"), writable=True)
            logger.info(f"【SMB】开始删除: {file_path} (类型: {fileitem.type})")

            if not self._call_smb(smbclient.path.exists, smb_path, retry=True):
                logger.warn(f"【SMB】路径不存在，跳过删除: {file_path}")
                return True

            if fileitem.type == "dir":
                logger.debug(f"【SMB】递归删除目录: {smb_path}")
                self._recursive_delete(smb_path)
            else:
                logger.debug(f"【SMB】删除文件: {smb_path}")
                self._call_smb(smbclient.remove, smb_path)

            logger.info(f"【SMB】删除成功: {fileitem.path}")
            return True
        except SMBConnectionError as e:
            logger.error(f"【SMB】删除失败 - 连接错误: {fileitem.path} - {e}")
            return False
        except SMBResponseException as e:
            logger.error(f"【SMB】删除失败 - SMB响应错误: {fileitem.path} - {e}")
            return False
        except SMBException as e:
            logger.error(f"【SMB】删除失败 - SMB错误: {fileitem.path} - {e}")
            return False
        except Exception as e:
            logger.error(f"【SMB】删除失败 - 未知错误: {fileitem.path} - {e}")
            return False

    def _recursive_delete(self, smb_path: str) -> None:
        """
        递归删除目录及其所有内容。
        """
        import smbclient
        from smbprotocol.exceptions import SMBException, SMBResponseException
        try:
            if not self._call_smb(smbclient.path.exists, smb_path, retry=True):
                logger.debug(f"【SMB】路径不存在，跳过删除: {smb_path}")
                return

            if self._call_smb(smbclient.path.isfile, smb_path, retry=True):
                logger.debug(f"【SMB】删除文件: {smb_path}")
                self._call_smb(smbclient.remove, smb_path)
                return

            if self._call_smb(smbclient.path.isdir, smb_path, retry=True):
                logger.debug(f"【SMB】开始删除目录内容: {smb_path}")
                try:
                    entries = self._call_smb(smbclient.listdir, smb_path, retry=True)
                    logger.debug(f"【SMB】目录 {smb_path} 包含 {len(entries)} 个项目")

                    for entry in entries:
                        if entry in [".", ".."]:
                            continue
                        entry_path = f"{smb_path}\\{entry}"
                        logger.debug(f"【SMB】递归删除子项: {entry_path}")
                        self._recursive_delete(entry_path)

                    logger.debug(f"【SMB】删除空目录: {smb_path}")
                    self._call_smb(smbclient.rmdir, smb_path)
                    logger.debug(f"【SMB】目录删除成功: {smb_path}")

                except SMBResponseException as e:
                    if self._is_connection_error(e):
                        raise
                    # 如果目录不为空，尝试强制删除
                    logger.warn(f"【SMB】目录不为空，尝试强制删除: {smb_path} - {e}")
                    # 使用remove方法尝试删除（某些SMB服务器支持）
                    try:
                        self._call_smb(smbclient.remove, smb_path)
                        logger.info(f"【SMB】强制删除目录成功: {smb_path}")
                    except Exception as remove_error:
                        logger.error(
                            f"【SMB】无法删除非空目录: {smb_path} - {remove_error}"
                        )
                        raise SMBConnectionError(
                            f"无法删除非空目录 {smb_path}: {remove_error}"
                        )
                except SMBException as e:
                    logger.error(f"【SMB】SMB操作失败: {smb_path} - {e}")
                    raise SMBConnectionError(f"SMB操作失败 {smb_path}: {e}")

        except SMBConnectionError:
            raise
        except Exception as e:
            logger.error(f"【SMB】递归删除失败: {smb_path} - {e}")
            raise SMBConnectionError(f"递归删除失败 {smb_path}: {e}")

    def rename(self, fileitem: _SchemaFileItem, name: str) -> bool:
        """
        在原父目录内重命名存储项，禁止修改共享根。

        :param fileitem: 源文件或目录项
        :param name: 目标名称；已有目标由服务器重命名语义决定
        :return: 操作完成返回 True，路径、连接或服务器失败返回 False
        """
        import smbclient
        try:
            self._check_connection()
            file_path = fileitem.path
            if not file_path:
                raise ValueError("文件路径不能为空")

            old_path = self._normalize_path(file_path.rstrip("/"), writable=True)
            parent_path = Path(file_path).parent
            new_path = self._normalize_path(parent_path / name, writable=True)

            self._call_smb(smbclient.rename, old_path, new_path)

            logger.info(f"【SMB】重命名成功: {file_path} -> {name}")
            return True
        except Exception as e:
            logger.error(f"【SMB】重命名失败: {e}")
            return False

    def _invalidate_on_stream_error(self, error: Exception, generation: int) -> None:
        """
        流式读取阶段遇到网络、会话失效或 credits 耗尽时标记当前连接代次失效，供后续 Range 请求自动重连。

        :param error: 流式读取抛出的原始异常
        :param generation: 打开该流句柄时记录的连接代次
        """
        if not self._is_connection_error(error):
            return
        with self._connection_lock:
            if generation == self._connection_generation:
                self._connected = False
                self._reconnect_after = 0.0

    def open_file_stream(self, fileitem: _SchemaFileItem) -> Optional[tuple[Any, int]]:
        """
        以可随机定位的二进制只读句柄打开 SMB 共享文件，供流媒体端点按 HTTP Range 边加载边播放。

        :param fileitem: 待打开的共享内文件
        :return: 线程安全包装后的只读句柄与字节长度；连接或打开失败返回 None
        """
        import smbclient

        file_path = fileitem.path
        if not file_path:
            return None
        try:
            self._check_connection()
            smb_path = self._normalize_path(file_path)
            stat_info = self._call_smb(smbclient.stat, smb_path, retry=True)
            size = int(stat_info.st_size)
            stream = self._call_smb(
                smbclient.open_file,
                smb_path,
                mode="rb",
                buffering=0,
                share_access="rwd",
                retry=True,
            )
            with self._connection_lock:
                generation = self._connection_generation
            if getattr(self, "_stream_io_lock", None) is None:
                self._stream_io_lock = threading.RLock()
            return _SMBReadStream(
                stream,
                self._stream_io_lock,
                lambda error: self._invalidate_on_stream_error(error, generation),
            ), size
        except Exception as e:
            logger.error(f"【SMB】打开流式读取失败: {fileitem.name} - {e}")
            return None

    def download(self, fileitem: _SchemaFileItem, path: Optional[Path] = None) -> Optional[Path]:
        """
        分块读取 SMB 文件到本地路径并报告进度。

        取消时可能保留部分本地文件；捕获传输异常时尝试删除残留。路径规范化错误可直接传播。

        :param fileitem: 源文件项，size 用于进度计算
        :param path: 本地保存目录；为空时使用 TEMP_PATH，缺失目录会创建
        :return: 下载完成的本地路径；取消或传输失败返回 None
        """
        import smbclient
        file_path = fileitem.path
        if not file_path:
            return None
        temp_path = path or get_runtime_setting('TEMP_PATH')
        if not isinstance(temp_path, Path):
            temp_path = Path(str(temp_path or "."))
        local_path = self._build_download_path(fileitem, temp_path)
        if not local_path:
            return None
        try:
            self._check_connection()
            smb_path = self._normalize_path(file_path)

            local_path.parent.mkdir(parents=True, exist_ok=True)

            file_size = fileitem.size

            logger.info(f"【SMB】开始下载: {fileitem.name} -> {local_path}")
            progress_callback = transfer_process(Path(file_path).as_posix())

            with self._call_smb(
                smbclient.open_file,
                smb_path,
                mode="rb",
                share_access="rwd",
                retry=True,
            ) as src_file:
                with open(local_path, "wb") as dst_file:
                    downloaded_size = 0
                    while True:
                        if runtime_stop_state.consume_transfer_stop(file_path):
                            logger.info(f"【SMB】{file_path} 下载已取消！")
                            return None
                        chunk = self._call_smb(src_file.read, self.chunk_size, session=False)
                        if not chunk:
                            break
                        dst_file.write(chunk)
                        downloaded_size += len(chunk)
                        if file_size:
                            progress = (downloaded_size * 100) / file_size
                            progress_callback(progress)

            progress_callback(100)
            logger.info(f"【SMB】下载完成: {fileitem.name}")
            return local_path

        except Exception as e:
            logger.error(f"【SMB】下载失败: {fileitem.name} - {e}")
            # 删除可能部分下载的文件
            if local_path.exists():
                local_path.unlink()
            return None

    def upload(
        self, fileitem: _SchemaFileItem, path: Path, new_name: Optional[str] = None
    ) -> Optional[_SchemaFileItem]:
        """
        分块写入远端文件并报告进度，保留本地源文件。

        :param fileitem: 远端已有目标目录
        :param path: 本地源文件路径
        :param new_name: 可选目标文件名；为空时使用本地文件名
        :return: 上传后查询到的文件项；取消、传输或查询失败返回 None，远端可能保留部分内容
        """
        import smbclient
        if not fileitem.path:
            return None
        target_name = new_name or path.name
        target_path = Path(fileitem.path) / target_name
        try:
            self._check_connection()
            smb_path = self._normalize_path(target_path, writable=True)

            file_size = path.stat().st_size

            logger.info(f"【SMB】开始上传: {path} -> {target_path}")
            progress_callback = transfer_process(path.as_posix())

            with open(path, "rb") as src_file:
                with self._call_smb(smbclient.open_file, smb_path, mode="wb") as dst_file:
                    uploaded_size = 0
                    while True:
                        if runtime_stop_state.consume_transfer_stop(path.as_posix()):
                            logger.info(f"【SMB】{path} 上传已取消！")
                            return None
                        chunk = src_file.read(self.chunk_size)
                        if not chunk:
                            break
                        self._call_smb(dst_file.write, chunk, session=False)
                        uploaded_size += len(chunk)
                        if file_size:
                            progress = (uploaded_size * 100) / file_size
                            progress_callback(progress)

            progress_callback(100)
            logger.info(f"【SMB】上传完成: {target_name}")

            return self.get_item(target_path)

        except Exception as e:
            logger.error(f"【SMB】上传失败: {target_name} - {e}")
            return None

    def copy(self, fileitem: _SchemaFileItem, path: Path, new_name: str, **_kwargs: Any) -> bool:
        """
        在同一服务器的已配置共享间执行 CopyChunk 服务端复制。

        不回退到本地下载上传；失败后的目标状态由整理恢复流程核验。

        :param fileitem: 源文件项，不得与目标表示同一文件
        :param path: 目标共享中的目录路径
        :param new_name: 目标文件名
        :return: 复制完成返回 True，失败返回 False 且保留已产生的目标内容
        """
        import smbclient
        try:
            self._check_connection()
            if not fileitem.path:
                raise ValueError("源文件路径不能为空")
            src_path = self._normalize_path(fileitem.path, writable=True)
            dst_path = self._normalize_path(path / new_name, writable=True)
            try:
                if self._call_smb(smbclient.path.samefile, src_path, dst_path, retry=True):
                    raise ValueError("源文件和目标是同一文件，不能执行服务端复制")
            except OSError as err:
                if err.errno != errno.ENOENT:
                    raise
            self._call_smb(smbclient.copyfile, src_path, dst_path)
            logger.info(f"【SMB】服务端复制成功: {src_path} -> {dst_path}")
            return True
        except Exception as e:
            logger.error(f"【SMB】服务端复制失败，不进行本地中转: {e}")
            return False

    def move(self, fileitem: _SchemaFileItem, path: Path, new_name: str) -> bool:
        """
        共享内直接改名，跨共享先服务端复制再删除源文件。

        跨共享只接受不存在的新目标，移动不具备整体原子性；删除源失败时保留两份。

        :param fileitem: 源文件项
        :param path: 已配置共享中的目标目录
        :param new_name: 目标文件名
        :return: 全部步骤完成返回 True；复制或源文件删除失败返回 False
        """
        import smbclient
        try:
            self._check_connection()
            if not fileitem.path:
                raise ValueError("源文件路径不能为空")
            src_path = self._normalize_path(fileitem.path, writable=True)
            dst_path = self._normalize_path(path / new_name, writable=True)
            if not self.supports_rename_move(Path(fileitem.path), path / new_name):
                self._move_between_shares(fileitem, path, new_name, src_path, dst_path)
            else:
                self._call_smb(smbclient.rename, src_path, dst_path)
            logger.info(f"【SMB】服务端移动成功: {src_path} -> {dst_path}")
            return True
        except Exception as e:
            logger.error(f"【SMB】服务端移动失败，不进行本地中转: {e}")
            return False

    def supports_rename_move(self, source_path: Path, target_path: Path) -> bool:
        """
        只有源和目标映射到同一 SMB 共享时才允许用服务端改名代替复制。

        :param source_path: SMB 虚拟根中的源文件路径
        :param target_path: SMB 虚拟根中的目标文件路径
        :return: 两条路径映射到同一共享且共享名非空时为 True
        """
        source = self._normalize_path(source_path, writable=True)
        target = self._normalize_path(target_path, writable=True)
        source_share = ntpath.splitdrive(source)[0]
        target_share = ntpath.splitdrive(target)[0]
        return bool(source_share) and source_share.casefold() == target_share.casefold()

    def _move_between_shares(
            self, fileitem: _SchemaFileItem, path: Path, new_name: str, src_path: str, dst_path: str,
    ) -> None:
        """
        跨共享移动仅接受新目标，CopyChunk 完整成功后才允许删除源文件。
        """
        import smbclient
        try:
            self._call_smb(smbclient.stat, dst_path, retry=True)
        except OSError as err:
            if err.errno != errno.ENOENT:
                raise
        else:
            raise FileExistsError("跨共享移动的目标已存在，请先由整理覆盖策略处理")
        if not self.copy(fileitem, path, new_name):
            raise OSError("跨共享服务端复制失败，保留源文件")
        self._call_smb(smbclient.remove, src_path)

    def link(self, fileitem: _SchemaFileItem, target_file: Path) -> bool:
        """
        在同一共享内创建服务端硬链接并按需创建父目录。

        :param fileitem: 源文件项，需存在且与目标在同一共享
        :param target_file: 完整目标链接路径
        :return: 创建成功返回 True；跨共享、路径或服务器不支持等失败返回 False
        """
        import smbclient
        from smbprotocol.exceptions import SMBResponseException
        try:
            self._check_connection()
            if not fileitem.path:
                raise ValueError("源文件路径不能为空")
            src_path = self._normalize_path(fileitem.path, writable=True)
            dst_path = self._normalize_path(target_file, writable=True)

            if ntpath.splitdrive(src_path)[0].casefold() != ntpath.splitdrive(dst_path)[0].casefold():
                raise ValueError("SMB 不支持跨共享硬链接，请改用复制或移动，或使用包含两者的共同共享")

            if not self._call_smb(smbclient.path.exists, src_path, retry=True):
                raise FileNotFoundError(f"源文件不存在: {src_path}")

            dst_parent = "\\".join(dst_path.rsplit("\\", 1)[:-1])
            if dst_parent and not self._call_smb(smbclient.path.exists, dst_parent, retry=True):
                logger.info(f"【SMB】创建目标目录: {dst_parent}")
                self._call_smb(smbclient.makedirs, dst_parent, exist_ok=True)

            self._call_smb(smbclient.link, src_path, dst_path)
            logger.info(f"【SMB】硬链接创建成功: {src_path} -> {dst_path}")
            return True

        except SMBResponseException as e:
            # SMB协议错误，可能不支持硬链接
            logger.error(f"【SMB】创建硬链接失败(当前Samba服务器可能不支持硬链接): {e}")
            return False
        except Exception as e:
            logger.error(f"【SMB】创建硬链接失败: {e}")
            return False

    def softlink(self, fileitem: _SchemaFileItem, target_file: Path) -> bool:
        """
        保留符号链接接口；当前 SMB 存储不实现此操作。

        :param fileitem: 兼容接口的源文件项，当前忽略
        :param target_file: 兼容接口的目标路径，当前忽略
        :return: 固定返回 None，不创建链接
        """
        return False

    def usage(self) -> Optional[_SchemaStorageUsage]:
        """
        通过配置中的首个共享查询卷容量，避免累加重叠共享。

        :return: 以字节为单位的卷总容量和当前账号可用容量；连接或查询失败返回 None
        """
        import smbclient
        try:
            self._check_connection()
            # 多个共享可能共用存储池；SMB 的卷序列号也可能按共享生成，不能据此累加。
            # 沿用单卷用量合同，以配置首项作为容量查询入口，保持卡片和仪表板可用。
            share = next(iter(self._shares.values()))
            volume_stat = self._call_smb(smbclient.stat_volume, f"\\\\{self._host}\\{share}", retry=True)
            return _SchemaStorageUsage(
                total=volume_stat.total_size,
                available=volume_stat.caller_available_size,
            )

        except Exception as e:
            logger.error(f"【SMB】获取存储使用情况失败: {e}")
            return None

    def __del__(self) -> None:
        """
        实例回收时尽力关闭自己的连接，不影响其他实例或插件的 SMB 会话。
        """
        try:
            if getattr(self, "_connection_lock", None) is not None:
                self.close()
        except Exception as e:
            logger.debug(f"【SMB】清理连接失败: {e}")
