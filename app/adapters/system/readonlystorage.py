"""
按存储实例限定只读目录，文件检查、完整列举与小文件取流共用文件管理的提供方。
"""

from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import Any, Protocol

from app.schemas.exception import StorageQueryError
from app.schemas.file import FileItem
from app.schemas.system import StorageConf


class ReadStorage(Protocol):
    """由宿主装配文件管理链，只公开目录读取所需的能力。"""

    def get_file_item_strict(self, storage: str, path: Path) -> FileItem | None:
        """按实例查询路径，查询失败必须抛出异常。"""
        ...

    def list_files_strict(self, fileitem: FileItem) -> list[FileItem]:
        """完整列出指定目录的直接子项。"""
        ...

    def supports_file_stream(self, storage: str) -> bool:
        """确认提供方支持随机读取或签发流地址。"""
        ...

    def get_file_stream_url(self, fileitem: FileItem) -> tuple[str, dict[str, str]] | None:
        """按需取得临时地址，不写入文件清单。"""
        ...

    def open_file_stream(self, fileitem: FileItem) -> tuple[Any, int] | None:
        """打开由调用方关闭的随机读取句柄。"""
        ...


_reader: Callable[[], ReadStorage] | None = None
_accounts: Callable[[], list[StorageConf]] | None = None


def configure_storage_reader(reader: Callable[[], ReadStorage] | None, accounts: Callable[[], list[StorageConf]] | None) -> None:
    """随宿主启动和释放设置存储入口，不缓存连接、账号配置或签名地址。"""
    global _reader, _accounts
    _reader, _accounts = reader, accounts


def storage_labels() -> tuple[dict[str, str], dict[str, str]]:
    """管理界面只需稳定实例编号、显示名和提供方图标类型，本地存储由界面本地化。"""
    names, providers = {}, {}
    for row in _accounts() if _accounts else []:
        if row.id and row.type and row.type != "local":
            names[row.id] = row.name or row.type
            providers[row.id] = row.type
    return names, providers


def local_children(directory: Path, *, extensions: frozenset[str] | None = None) -> Iterator[FileItem]:
    """完整枚举本地普通文件和目录，拒绝跟随软链接或将挂载异常解释为空目录。"""
    if directory.resolve(strict=True) != directory or not directory.is_dir():
        raise OSError("存储目录不可读")
    for path in sorted(directory.iterdir()):
        if extensions is not None and (path.name.startswith(".") or (
                not path.info.is_dir(follow_symlinks=False) and path.suffix.lower() not in extensions)):
            continue
        info = path.lstat()
        folder = S_ISDIR(info.st_mode)
        if not folder and not S_ISREG(info.st_mode):
            continue
        yield FileItem(storage="local", type="dir" if folder else "file", path=path.as_posix() + ("/" if folder else ""),
                       name=path.name, basename=path.stem, extension=None if folder else path.suffix[1:],
                       size=None if folder else info.st_size, modify_time=info.st_mtime, modify_time_ns=info.st_mtime_ns,
                       change_time_ns=info.st_ctime_ns, fileid=f"{info.st_dev}:{info.st_ino}")


def storage_account(storage: str, kind: str = "") -> StorageConf:
    """只接受精确实例身份和原提供方，账号移除或换型后不回落到同类第一个账号。"""
    for account in _accounts() if _accounts else []:
        if account.id == storage and account.type and account.type != "local" and (not kind or kind == account.type):
            return account
    raise OSError("存储实例已移除或类型已变更")


def validate_storage_path(path: Path) -> bool:
    """存储内统一使用绝对路径；不将反斜杠、父级、盘符或网络共享路径交给提供方解释。"""
    return (path.as_posix().startswith("/") and not path.as_posix().startswith("//") and
            all(part not in (".", "..") and "\\" not in part and "\x00" not in part for part in path.parts))


class StorageDirectory:
    """绑定稳定的存储实例、提供方和目录，严格限定每次列举、查询与读取的范围。"""

    def __init__(self, storage: str, kind: str, root: Path):
        """验证根目录的词法边界，远端路径永远不解析为宿主文件。"""
        if not kind or not validate_storage_path(root) or root.parent == root:
            raise OSError("无效的存储目录")
        self.storage = storage
        self.kind = kind
        self.root = root

    def reader(self) -> ReadStorage:
        """逐次校验当前存储实例，使用当次调用的文件管理链。"""
        storage_account(self.storage, self.kind)
        if not _reader:
            raise OSError("存储服务不可用")
        return _reader()

    def _check(self, item: FileItem | None, path: Path) -> FileItem:
        """同时核验提供方返回的实例、目录、文件名及类型，拒绝跨实例或跨目录回执。"""
        if (not item or item.storage != self.storage or not item.path or not item.name
                or item.type not in ("file", "dir") or item.name != path.name or Path(item.path) != path
                or not path.is_relative_to(self.root) or not validate_storage_path(path)):
            raise OSError("存储未能确认文件身份")
        return item

    def get(self, path: Path, *, directory: bool = False) -> FileItem:
        """在发起请求前限定目标路径，只返回类型和路径均已确认的文件项。"""
        if not path.is_relative_to(self.root) or not validate_storage_path(path):
            raise OSError("文件超出存储目录")
        try:
            item = self._check(self.reader().get_file_item_strict(self.storage, path), path)
        except StorageQueryError as exc:
            raise OSError("无法查询存储目录") from exc
        if item.type != ("dir" if directory else "file"):
            raise OSError("存储文件类型已变化")
        return item

    def children(self, parent: FileItem) -> list[FileItem]:
        """完整列出一级子项，同名、跨层或来源不明的记录会中止本次快照。"""
        path = Path(parent.path or "")
        if self._check(parent, path).type != "dir":
            raise OSError("无效的上级目录")
        try:
            items = self.reader().list_files_strict(parent)
        except StorageQueryError as exc:
            raise OSError("未能完整列出存储目录") from exc
        names: set[str] = set()
        for item in items:
            name = item.name or ""
            if not name or name in names or Path(name).name != name:
                raise OSError("存储目录包含重复或无效的名称")
            self._check(item, path / name)
            names.add(name)
        return sorted(items, key=lambda row: row.name or "")

    def iter_children(self, parent: FileItem) -> Iterator[FileItem]:
        """
        默认复用提供方已校验的本层列表，跨进程目录可覆盖此入口逐行交付。
        """
        yield from self.children(parent)

    def read_small(self, item: FileItem, limit: int) -> bytes:
        """用公共存储流有界读取小文件，始终释放句柄，不把媒体文件下载到本机。"""
        if self._check(item, Path(item.path or "")).type != "file" or (item.size or 0) > limit:
            raise ValueError("文件类型错误或超出读取上限")
        reader = self.reader()
        direct = reader.get_file_stream_url(item)
        if direct:
            from app.adapters.mediastream import _configured_stream_hosts, read_stream_bytes

            hosts = _configured_stream_hosts([], [storage_account(self.storage, self.kind)])
            data = read_stream_bytes(direct[0], direct[1], hosts, limit)
        else:
            opened = reader.open_file_stream(item)
            if not opened:
                raise OSError("存储未能提供文件流")
            with closing(opened[0]) as handle:
                data = handle.read(limit + 1)
        if len(data) > limit:
            raise ValueError("文件超出读取上限")
        if item.size is not None and len(data) != item.size:
            raise OSError("未完整读取文件")
        return bytes(data)
