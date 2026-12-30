"""
本地索引一次性进程。私有管道只传任务参数、进度和存储读请求，大批量数据通过临时文件顺序交接。
"""

import base64
import hashlib
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import IO, Any

from pydantic_core import from_json, to_json

from app.adapters.system.readonlystorage import StorageDirectory
from app.adapters.system.workers.protocol import Channel
from app.schemas.file import FileItem


class _RowWriter:
    """
    在候选行写入文件的同时累计摘要，不保留已经写出的数据。
    """

    def __init__(self, output: IO[bytes]):
        """
        绑定由调用方管理的单个任务文件。
        """
        self.output = output
        self.digest = hashlib.sha256()

    def write(self, row: Any) -> None:
        """
        写入一行 UTF-8 JSON 并计入文件摘要。
        """
        data = to_json(row) + b"\n"
        self.digest.update(data)
        self.output.write(data)


def write_rows(path: Path, rows: Iterable[Any]) -> str:
    """
    按行保存候选并返回内容摘要。
    """
    with path.open("xb") as output:
        writer = _RowWriter(output)
        for row in rows:
            writer.write(row)
    return writer.digest.hexdigest()


def write_directories(root: Path, number: int, rows: Iterable[tuple[dict[str, Any], Iterable[Any]]]) -> dict[str, str]:
    """
    单次遍历同时写出目录摘要、清单卡片和版本。每消费一个目录即可释放其编码和版本列表。
    """
    with ((root / f"{number}.digests").open("xb") as keys,
          (root / f"{number}.directories").open("xb") as data,
          (root / f"{number}.versions").open("xb") as paths):
        digests, directories, versions = _RowWriter(keys), _RowWriter(data), _RowWriter(paths)
        for record, files in rows:
            digests.write((record["directory_id"], record["digest"]))
            directories.write(record)
            for version in files:
                versions.write(version)
    return dict(digests=digests.digest.hexdigest(), directories=directories.digest.hexdigest(),
                versions=versions.digest.hexdigest())


class ScanRows[T]:
    """
    关系差异计算和批量写入可分别顺序读取同一文件，读取不完整时中断事务。
    """

    def __init__(self, path: Path, digest: str, decode: Callable[[Any], T], check: Callable[[], None]):
        """
        绑定单个受信任的任务文件、预期摘要、行解码器和取消检查。
        """
        self.path = path
        self.digest = digest
        self.decode = decode
        self.check = check

    def __iter__(self) -> Iterator[T]:
        """
        只在当前批次内持有解码结果，结束时核对摘要，拒绝被截短的候选。
        """
        digest = hashlib.sha256()
        with self.path.open("rb") as source:
            for number, data in enumerate(source):
                if not number % 256:
                    self.check()
                digest.update(data)
                yield self.decode(from_json(data, cache_strings=False))
        if digest.hexdigest() != self.digest:
            raise OSError("媒体库候选数据不完整")


def read_storage(directories: dict[str, StorageDirectory], request: dict[str, Any],
                 workspace: Path | None = None) -> dict[str, Any]:
    """
    只为已授权分库代理根目录确认、直接子项及小型 NFO 读取。网盘凭据续期和插件调用留在宿主。
    """
    directory = directories[request["library"]]
    try:
        if request["operation"] == "root":
            return {"item": directory.get(directory.root, directory=True)}
        item = FileItem.model_validate(request["item"])
        if request["operation"] == "list":
            children = directory.children(item)
            if workspace is not None and len(children) > 256:
                # 每个通道仅允许一个在途读取，消费后由扫描端释放中转文件。
                return {"rows": write_rows(workspace / "children.jsonl", children)}
            return {"children": children}
        if request["operation"] == "nfo" and (item.name or "").lower().endswith(".nfo"):
            return {"data": base64.b64encode(directory.read_small(item, 1024 * 1024)).decode("ascii")}
    except ValueError:
        return {"invalid": True}
    except OSError:
        return {"offline": True}
    raise OSError("索引进程请求了不支持的存储操作")


class ProxyDirectory(StorageDirectory):
    """
    将依赖宿主登录会话的网盘和插件读取交给父进程，扫描器只接收当前层和所需描述文件。
    """

    def __init__(self, directory: StorageDirectory, library: str, output: Channel, workspace: Path | None = None):
        """
        绑定宿主已确认的分库编号和本进程专用的双向管道。
        """
        super().__init__(directory.storage, directory.kind, directory.root)
        self.workspace = workspace
        self.library = library
        self.output = output

    def _read(self, operation: str, item: FileItem | None = None) -> dict[str, Any]:
        """
        每次只允许一个请求在途，宿主断开或未能完整读取时按离线处理。
        """
        response = self.output.request(dict(library=self.library, operation=operation, item=item))
        if response.get("offline"):
            raise OSError("存储服务暂不可用")
        if response.get("invalid"):
            raise ValueError("存储内容无效")
        return response

    def get(self, path: Path, *, directory: bool = False) -> FileItem:
        """
        仅支持本次扫描所需的分库根查询。
        """
        if path != self.root or not directory:
            raise OSError("超出媒体库扫描范围")
        return FileItem.model_validate(self._read("root")["item"])

    def children(self, parent: FileItem) -> list[FileItem]:
        """
        取得宿主已逐项确认的直接子项。
        """
        return list(self.iter_children(parent))

    def iter_children(self, parent: FileItem) -> Iterator[FileItem]:
        """
        大目录逐行校验和解码，仅保留当前条目，结束或提前中止均释放临时文件。
        """
        response = self._read("list", parent)
        if "rows" in response and self.workspace is not None:
            path = self.workspace / "children.jsonl"
            try:
                yield from ScanRows(path, response["rows"], FileItem.model_validate, lambda: None)
            finally:
                path.unlink(missing_ok=True)
        else:
            for row in response["children"]:
                yield FileItem.model_validate(row)

    def read_small(self, item: FileItem, limit: int) -> bytes:
        """
        只读有大小限制的 NFO 原文，解析工作留在子进程。
        """
        data = base64.b64decode(self._read("nfo", item)["data"], validate=True)
        if len(data) > limit:
            raise ValueError("文件超出读取上限")
        return data
