"""
远程目录快照的磁盘索引和候选构建。子进程只加载标准库和流式解析器。
"""

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from itertools import batched
from math import isfinite
from pathlib import Path
from typing import Any, TextIO

from app.foundation.jsonstream import JsonStream

_COLUMNS = "(path TEXT PRIMARY KEY, info TEXT NOT NULL, mtime REAL NOT NULL) WITHOUT ROWID"
_RANGE = "path = ? OR (path >= ? AND path < ?)"


def bounds(path: str) -> tuple[str, str, str]:
    """
    用二进制排序的半开区间匹配根和后代，不将路径中的通配字符解释成模式。
    """
    root = path.rstrip("/")
    return root or "/", root + "/", root + "0"


def connect(path: Path, *, create: bool = False) -> sqlite3.Connection:
    """
    限制缓存，临时排序和暂存表使用磁盘，禁止意外创建空基线。
    """
    db = sqlite3.connect(path.resolve().as_uri() + ("?mode=rwc" if create else "?mode=rw"), uri=True)
    db.executescript("PRAGMA cache_size=-1024; PRAGMA temp_store=FILE; PRAGMA temp.cache_size=-1024;")
    return db


def metadata(db: sqlite3.Connection) -> dict[str, Any]:
    """
    启动时仅读取单行摘要，缺少有效代次不能当作首次监控。
    """
    row = db.execute("SELECT version,timestamp,file_count,generation FROM meta").fetchone()
    if not row or row[3] < 1 or row[2] < 0 or not isfinite(row[1]):
        raise ValueError("快照摘要无效")
    return dict(zip(("version", "timestamp", "file_count", "generation"), row))


def _finish(db: sqlite3.Connection, version: int, generation: int, cursor: float,
            pinned: bool) -> dict[str, Any]:
    """
    完成对账后一起提交游标和文件数量，失败根或强制单根扫描时固定游标。
    """
    count, newest = db.execute("SELECT count(*),max(mtime) FROM files").fetchone()
    if not pinned:
        cursor = max(cursor, newest or 0) or time.time()
    db.execute("DELETE FROM meta")
    db.execute("INSERT INTO meta VALUES(?,?,?,?)", (version, cursor, count, generation + 1))
    result = metadata(db)
    db.commit()
    return result


def _row(path: str, info: Any) -> tuple[str, str, float]:
    """
    单独保存时间供聚合，原值完整保留旧标量及提供方扩展。
    """
    if not isinstance(path, str) or not path or not isinstance(info, (dict, int, float)):
        raise ValueError("快照文件记录无效")
    modified = info.get("modify_time") if isinstance(info, dict) else 0
    return path, json.dumps(info, ensure_ascii=False, allow_nan=False), float(modified or 0)


def _legacy(source: TextIO, meta: dict[str, Any]) -> Iterator[tuple[str, str, float]]:
    """
    旧 JSON 字段顺序不固定，必须读完整个对象再采纳其游标。
    """
    reader = JsonStream(source)
    for key in reader.keys():
        if key in meta:
            raise ValueError("重复快照字段")
        if key == "snapshot":
            meta[key] = True
            for path in reader.keys():
                yield _row(path, reader.value())
        else:
            value = reader.value()
            if key in ("version", "timestamp", "file_count"):
                meta[key] = value
    reader.finish()
    if not meta.get("snapshot"):
        raise ValueError("缺少快照记录")


def _lines(source: TextIO) -> Iterator[tuple[str, str, float]]:
    """
    逐行消费宿主提供的工作清单，禁止截断或无界的记录。
    """
    while line := source.readline(1024 * 1024):
        if not line.endswith("\n"):
            raise ValueError("快照清单损坏")
        path, info = json.loads(line)
        yield _row(path, info)


def build(request: dict[str, Any], migrate: bool) -> dict[str, Any]:
    """
    Worker 在私有工作区构建候选，单根全扫沿用旧库的其他根。
    """
    root = Path(request["root"])
    meta: dict[str, Any] = {}
    total = 0
    with closing(connect(root / "next.db", create=True)) as db:
        if request.get("previous"):
            with closing(connect(Path(request["previous"]))) as previous:
                if metadata(previous)["generation"] != request["generation"]:
                    raise ValueError("快照代次已变化")
                previous.backup(db)
            db.execute(f"DELETE FROM files WHERE {_RANGE}", bounds(request["scope"]))
        else:
            db.execute(f"CREATE TABLE files {_COLUMNS}")
            db.execute("CREATE TABLE meta(version INTEGER,timestamp REAL,file_count INTEGER,generation INTEGER)")
        with Path(request["source"]).open(encoding="utf-8") as source:
            rows = _legacy(source, meta) if migrate else _lines(source)
            for batch in batched(rows, 500):
                db.executemany("INSERT OR REPLACE INTO files VALUES(?,?,?)", batch)
                total += len(batch)
                db.commit()
        if not migrate and total != request["rows"]:
            raise ValueError("快照清单不完整")
        result = _finish(db, meta.get("version", request["version"]), request["generation"],
                         meta.get("timestamp", request["cursor"]), migrate or request["pinned"])
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("候选快照校验失败")
        return result


def entries(db: sqlite3.Connection, scope: str | None = None) -> Iterator[tuple[str, Any]]:
    """
    显式兼容读取或强制派发指定根，逐行解码。
    """
    rows = (db.execute(f"SELECT path,info FROM files WHERE {_RANGE}", bounds(scope))
            if scope else db.execute("SELECT path,info FROM files"))
    for path, info in rows:
        yield path, json.loads(info)


class Increment:
    """
    用连接私有的磁盘临时表暂存增量，未列举的文件范围原位保留。
    """

    def __init__(self, db: sqlite3.Connection):
        """
        每个监控根独立使用保存点，失败不会覆盖已成功的根。
        """
        self.db = db
        db.execute(f"CREATE TEMP TABLE pending {_COLUMNS}")
        db.execute("CREATE TEMP TABLE kept(lo TEXT,hi TEXT)")
        db.execute("BEGIN")

    def write(self, path: str, info: Any) -> None:
        """
        后扫描的重叠路径覆盖早先的结果。
        """
        self.db.execute("INSERT OR REPLACE INTO pending VALUES(?,?,?)", _row(path, info))

    def retain(self, path: str) -> None:
        """
        跳过未变化或读取失败的子树时仅记录范围，不复制历史记录。
        """
        exact, lo, hi = bounds(path)
        self.db.execute("INSERT INTO kept VALUES(?,?)", (lo, hi))
        self.db.execute("INSERT OR IGNORE INTO pending SELECT * FROM files WHERE path=?", (exact,))

    def changes(self) -> Iterator[tuple[str, Any, Any]]:
        """
        仅解码新增或原始内容不同的条目，精确业务比较仍由监控层决定。
        """
        for path, old, new in self.db.execute(
            "SELECT p.path,f.info,p.info FROM pending p LEFT JOIN files f USING(path) "
            "WHERE f.path IS NULL OR p.info<>f.info ORDER BY f.path IS NOT NULL"
        ):
            yield path, json.loads(old) if old else None, json.loads(new)

    def publish(self, version: int, old: dict[str, Any], pinned: bool) -> int:
        """
        按顺序合并保留区间，删除其余区间内已消失的文件，并在同一事务内更新摘要。
        """
        start = ""
        delete = "DELETE FROM files WHERE path>=? AND path NOT IN (SELECT path FROM pending)"
        for lo, hi in self.db.execute("SELECT lo,hi FROM kept ORDER BY lo"):
            if lo > start:
                self.db.execute(delete + " AND path<?", (start, lo))
            start = max(start, hi)
        self.db.execute(delete, (start,))
        self.db.execute("INSERT OR REPLACE INTO files SELECT p.* FROM pending p LEFT JOIN files f USING(path) "
                        "WHERE f.path IS NULL OR f.info<>p.info")
        result = _finish(self.db, version, old["generation"], old["timestamp"], pinned)
        return int(result["file_count"])
