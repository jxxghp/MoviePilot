"""
远程监控的单实例快照发布与兼容读取。
"""

import json
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event
from typing import Any, TextIO

from app.adapters.system import snapshotindex
from app.adapters.system.workers import runner
from app.adapters.system.workers.process import workspace
from app.application.storage import SnapshotOutput
from app.runtime.workers.manager import WorkerCancelled, WorkerSpec


class Manifest:
    """
    将全量扫描结果顺序交付给后续短命子进程，不通过通信管道传输文件树。
    """

    def __init__(self, stream: TextIO, check: Callable[[], None], force: bool):
        """
        绑定本轮私有清单及关停检查。
        """
        self.stream = stream
        self.check = check
        self.count = 0
        self.output = SnapshotOutput(self.write, lambda _: None, lambda: None if force else {})

    def write(self, path: str, info: Any) -> None:
        """
        每一行只写入一个文件，统计实际行数用于校验。
        """
        self.check()
        self.stream.write(json.dumps((path, info), ensure_ascii=False) + "\n")
        self.count += 1


class SnapshotIndex:
    """
    同一存储由宿主串行更新，跨进程仅传工作区路径、游标和计数。
    """

    def __init__(self, target: Path, version: int, cancel: Event | None):
        """
        绑定实例的稳定路径与监控生命周期。
        """
        self.target = target
        self.version = version
        self.cancel = cancel

    def check(self) -> None:
        """
        关停时阻止继续写入、派发与发布。
        """
        if self.cancel is not None and self.cancel.is_set():
            raise WorkerCancelled("远程监控已停止")

    def read(self, *, full: bool = False) -> dict[str, Any] | None:
        """
        普通读取仅返回元数据，显式兼容接口才物化完整字典。
        """
        if not self.target.exists():
            return None
        with closing(snapshotindex.connect(self.target)) as db:
            data = snapshotindex.metadata(db)
            if full:
                data["snapshot"] = dict(snapshotindex.entries(db))
                del data["generation"]
            return data

    def migrate(self, legacy: Path | bytes) -> None:
        """
        本地旧文件原位只读，历史 Redis 二进制载荷先交给私有目录。
        """
        with workspace(self.target.parent, "migrate-") as root:
            if isinstance(legacy, bytes):
                source = root / "old.json"
                source.write_bytes(legacy)
            else:
                source = legacy
            self._publish(root, {"source": str(source), "generation": 0, "cursor": 0}, migrate=True)

    def rebuild(self, collect: Callable[[SnapshotOutput], None], *, scope: str | None = None,
                dispatch: Callable[[str, Any], None] | None = None, cursor: float | None = None,
                previous_time: float = 0) -> int:
        """
        先完整收集，再启动重建。强制扫描只覆盖指定根且不能推进存储游标。
        """
        old = self.read() or {}
        with workspace(self.target.parent, "rebuild-") as root:
            source = root / "files.jsonl"
            with source.open("w", encoding="utf-8") as stream:
                manifest = Manifest(stream, self.check, bool(scope))
                collect(manifest.output)
            request = dict(source=str(source), rows=manifest.count, generation=old.get("generation", 0),
                           cursor=old.get("timestamp", 0) if scope else (cursor if cursor is not None else previous_time),
                           pinned=bool(scope) or cursor is not None, scope=scope,
                           previous=str(self.target) if scope and old else None)
            return self._publish(root, request, dispatch=dispatch)

    def _publish(self, root: Path, request: dict[str, Any], *, migrate: bool = False,
                 dispatch: Callable[[str, Any], None] | None = None) -> int:
        """
        核对工作进程回执和原始代次，派发完成后才替换旧快照。
        """
        name = "snapshot.migrate" if migrate else "snapshot.rebuild"
        result = runner.run(WorkerSpec(name, heavy=True, timeout=900),
                            dict(request, root=str(root), version=self.version), cancel=self.cancel)
        candidate = root / "next.db"
        with closing(snapshotindex.connect(candidate)) as db:
            if (snapshotindex.metadata(db) != result or result["generation"] != request["generation"] + 1
                    or db.execute("SELECT count(*) FROM files").fetchone()[0] != result["file_count"]):
                raise ValueError("快照回执不一致")
            if dispatch:
                for path, info in snapshotindex.entries(db, request["scope"]):
                    self.check()
                    dispatch(path, info)
        self.check()
        if (self.read() or {}).get("generation", 0) != request["generation"]:
            raise ValueError("快照代次冲突")
        candidate.replace(self.target)
        return int(result["file_count"])

    @contextmanager
    def increment(self) -> Iterator[snapshotindex.Increment]:
        """
        每轮单独打开连接，异常关闭时隐式回滚并释放暂存表。
        """
        with closing(snapshotindex.connect(self.target)) as db:
            yield snapshotindex.Increment(db)
