"""
管理中文词表的候选文件、按需查询与原子发布。构建进程只接触本次文件，不接收网络或账号设置。
"""

import json
import sqlite3
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from threading import Event
from typing import BinaryIO

from app.adapters.external.anilist import Titles, lookup, valid
from app.adapters.system.workers import runner
from app.adapters.system.workers.process import workspace
from app.runtime.workers.manager import WorkerCancelled, WorkerSpec

# 仅在无法创建本地工作目录时允许有界内存回退。
_MAX_FALLBACK = 16 * 1024 * 1024
_MAX_DOWNLOAD = 128 * 1024 * 1024


def memory_titles(items: object) -> Titles:
    """
    保留旧版数字与字符串键，仅在磁盘不可写时持有完整词典。
    """
    return {item["id"]: item for item in items if valid(item)} if isinstance(items, list) else {}


class TitleIndex:
    """
    在调用方共享写锁内管理单个本地索引。正常路径不缓存任何标题。
    """

    def __init__(self, base: Path) -> None:
        """
        仅保存文件位置，首次有媒体请求时才访问磁盘。
        """
        self.base = base
        self.target = base / "anilist-chinese.sqlite"
        self.legacy = base / "anilist-chinese.json"
        self.fallback: Titles = {}
        self.expiry = 0.0
        self.retry = 0.0

    def current(self, ids: set[object], now: float, cancel: Event) -> tuple[bool, Titles]:
        """
        优先保留比旧磁盘更新的降级数据。过期时仍返回可用的旧值供网络失败时使用。
        """
        if self.fallback and self.expiry > now:
            return True, self._select(ids)
        try:
            expiry, data = lookup(self.target, ids)
        except (OSError, sqlite3.Error, TypeError, ValueError):
            expiry, data = self._migrate(ids, cancel) if not self.fallback and now >= self.retry else (0.0, {})
        if self.fallback and self.expiry >= expiry:
            return now < self.retry, self._select(ids)
        return now < max(expiry, self.retry), data

    def _select(self, ids: set[object]) -> Titles:
        """
        降级状态只向调用方返回当前请求的子集。
        """
        return {key: self.fallback[key] for key in ids if key in self.fallback}

    def _migrate(self, ids: set[object], cancel: Event) -> tuple[float, Titles]:
        """
        从旧 JSON 原位构建候选，保留原过期时间。损坏数据按未命中处理。
        """
        if self.legacy.is_file():
            try:
                with workspace(self.base, "migrate-") as root:
                    return self.publish(root, self.legacy, ids, 0, cancel, legacy=True)
            except WorkerCancelled:
                raise
            except (OSError, sqlite3.Error, ValueError):
                pass
        return 0, {}

    def publish(self, root: Path, source: Path, ids: set[object], expiry: float, cancel: Event,
                *, legacy: bool = False) -> tuple[float, Titles]:
        """
        只接受指定文件的有效回执，确认进程已退出且可查询后再替换正式文件。
        """
        receipt = runner.run(WorkerSpec("anilist.index", timeout=300, wait=2),
                             dict(root=str(root), source=str(source), expiry=expiry, legacy=legacy), cancel=cancel)
        candidate = root / "titles.sqlite"
        actual, result = lookup(candidate, ids)
        if (receipt.get("expiry") != actual or receipt.get("size") != candidate.stat().st_size
                or not isinstance(receipt.get("count"), int) or receipt["count"] <= 0 or (not legacy and expiry != actual)):
            raise OSError("中文索引回执与候选不一致")
        if cancel.is_set():
            raise WorkerCancelled("词表构建取消")
        try:
            candidate.replace(self.target)
        except OSError:
            # 原子替换失败仍保留已验证数据，不能让旧快照覆盖刚下载的内容。
            raw = json.loads(source.read_bytes()) if source.stat().st_size <= _MAX_FALLBACK else None
            self.fallback = memory_titles(raw.get("items") if legacy and raw else raw)
            self.expiry = actual
        else:
            self.fallback.clear()
            self.expiry = 0
        self.retry = 0
        return actual, result


class Download:
    """
    每次下载独占同卷工作目录，流式写入源文件。读取、构建或取消失败均释放临时资源。
    """

    def __init__(self, index: TitleIndex) -> None:
        """
        初始化本次下载的资源栈，只有无法写盘时才启用小容量回退。
        """
        self.index = index
        self.stack = ExitStack()
        self.root: Path | None = None
        self.output: BinaryIO | None = None
        self.memory: BytesIO | None = None

    def open(self) -> None:
        """
        由调用方在清理保护范围内申请资源，使异步取消也能关闭已创建的文件。
        """
        index = self.index
        try:
            index.base.mkdir(parents=True, exist_ok=True)
            root = self.stack.enter_context(workspace(index.base, "download-"))
            self.output = self.stack.enter_context((root / "source.json").open("xb"))
            self.root = root
        except OSError:
            self.stack.close()
            self.memory = BytesIO()
            self.output = self.memory

    def write(self, chunk: bytes) -> None:
        """
        以解压后的实际字节计量，阻止异常响应耗尽缓存卷或降级内存。
        """
        if self.output is None:
            raise OSError("尚未打开中文数据集文件")
        if self.output.tell() + len(chunk) > (_MAX_DOWNLOAD if self.root else _MAX_FALLBACK):
            raise ValueError("中文数据集超过大小限制")
        self.output.write(chunk)

    def finish(self, ids: set[object], expiry: float, cancel: Event) -> Titles:
        """
        关闭写句柄后才交给子进程。无可写目录时复用已下载的有效数据。
        """
        if self.output is None:
            raise OSError("尚未打开中文数据集文件")
        if self.memory is not None:
            data = memory_titles(json.loads(self.memory.getvalue()))
            if not data:
                raise ValueError("无有效中文数据")
            if cancel.is_set():
                raise WorkerCancelled("词表构建取消")
            self.index.fallback = data
            self.index.expiry = expiry
            self.index.retry = 0
            return {key: data[key] for key in ids if key in data}
        self.output.close()
        if self.root is None:
            raise OSError("缺少中文数据集工作目录")
        return self.index.publish(self.root, self.root / "source.json", ids, expiry, cancel)[1]

    def close(self) -> None:
        """
        清除当前下载的文件和缓冲区，不接触已发布的索引。
        """
        try:
            if self.output is not None:
                self.output.close()
        finally:
            self.stack.close()
