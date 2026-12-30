"""
本地索引一次性进程。私有管道只传任务参数、进度和存储读请求，大批量数据通过临时文件顺序交接。
"""

import base64
import hashlib
import os
import selectors
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import IO, Any

from pydantic_core import from_json, to_json

from app.adapters.system.readonlystorage import StorageDirectory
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


def send_message(output: IO[bytes], data: Any) -> None:
    """
    使用独立管道传输一条 JSON 消息，参数和存储配置不写入命令行或持久日志。
    """
    output.write(to_json(data) + b"\n")
    output.flush()


def _messages(process: subprocess.Popen[bytes], source: IO[bytes], check: Callable[[], None]) -> Iterator[dict[str, Any]]:
    """
    持续排空子进程管道。无进度或远端读取长时间阻塞时也能响应停止信号。
    """
    descriptor = source.fileno()
    os.set_blocking(descriptor, False)
    with selectors.DefaultSelector() as selector:
        if os.name != "nt":
            selector.register(descriptor, selectors.EVENT_READ)
        yield from _read_messages(descriptor, selector, check)
    if process.wait(timeout=5):
        raise OSError("本地索引进程异常退出")


def _read_messages(descriptor: int, selector: selectors.BaseSelector,
                   check: Callable[[], None]) -> Iterator[dict[str, Any]]:
    """
    按换行符拆分控制消息，等待期间定期检查停止状态。Windows 的选择器不支持匿名管道。
    """
    pending = bytearray()
    while True:
        check()
        try:
            chunk = os.read(descriptor, 65536)
        except BlockingIOError:
            if os.name == "nt":
                time.sleep(0.01)
            else:
                selector.select(0.1)
            continue
        if not chunk:
            break
        pending.extend(chunk)
        while (offset := pending.find(b"\n")) >= 0:
            yield from_json(pending[:offset], cache_strings=False)
            del pending[:offset + 1]
    if pending:
        raise OSError("本地索引管道消息不完整")


def run_worker(request: dict[str, Any], check: Callable[[], None], progress: Callable[..., None],
               read: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    """
    启动全新解释器并等待其真正退出。任何回调异常、停止或管道故障均终止并回收本轮子进程。
    """
    command = [sys.executable, "-m", "app.startup.composition.localindex"]
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--local-index-worker"]
    result = None
    directory = None if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[3]
    with subprocess.Popen(command, cwd=directory, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            if process.stdin is None or process.stdout is None:
                raise OSError("本地索引任务管道不可用")
            check()
            send_message(process.stdin, request)
            for message in _messages(process, process.stdout, check):
                if result is not None:
                    raise OSError("本地索引进程重复提交结果")
                if "progress" in message:
                    progress(**message["progress"])
                elif "read" in message:
                    send_message(process.stdin, read(message["read"]))
                elif "result" in message:
                    result = message["result"]
                else:
                    raise OSError(f"本地索引任务失败（{message.get('error', 'unknown')}）")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    if not isinstance(result, dict):
        raise OSError("本地索引任务缺少完成回执")
    return result


def read_storage(directories: dict[str, StorageDirectory], request: dict[str, Any]) -> dict[str, Any]:
    """
    只为已授权分库代理根目录确认、直接子项及小型 NFO 读取。网盘凭据续期和插件调用留在宿主。
    """
    directory = directories[request["library"]]
    try:
        if request["operation"] == "root":
            return {"item": directory.get(directory.root, directory=True)}
        item = FileItem.model_validate(request["item"])
        if request["operation"] == "list":
            return {"children": directory.children(item)}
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

    def __init__(self, directory: StorageDirectory, library: str, output: IO[bytes]):
        """
        绑定宿主已确认的分库编号和本进程专用的双向管道。
        """
        super().__init__(directory.storage, directory.kind, directory.root)
        self.library = library
        self.output = output

    def _read(self, operation: str, item: FileItem | None = None) -> dict[str, Any]:
        """
        每次只允许一个请求在途，宿主断开或未能完整读取时按离线处理。
        """
        send_message(self.output, {"read": dict(library=self.library, operation=operation, item=item)})
        response: dict[str, Any] = from_json(sys.stdin.buffer.readline(), cache_strings=False)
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
        return [FileItem.model_validate(row) for row in self._read("list", parent)["children"]]

    def read_small(self, item: FileItem, limit: int) -> bytes:
        """
        只读有大小限制的 NFO 原文，解析工作留在子进程。
        """
        data = base64.b64decode(self._read("nfo", item)["data"], validate=True)
        if len(data) > limit:
            raise ValueError("文件超出读取上限")
        return data
