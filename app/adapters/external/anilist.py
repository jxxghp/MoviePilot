"""
AniList 中文数据的流式解析与只读索引。只依赖标准库，构建端不导入宿主模块或网络栈。
"""

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from itertools import batched
from math import isfinite
from pathlib import Path
from typing import Any, TextIO

# 单条异常数据的缓冲上限，正常条目按 64 Ki 字符顺序读取。
_CHUNK = 65536
_MAX_ITEM = 1024 * 1024
_SCHEMA = 1

type Titles = dict[object, dict[str, Any]]


class _Reader:
    """
    分块解码顶层数组以及旧版带过期时间的快照，仅保留当前条目和未读尾部。
    """

    def __init__(self, source: TextIO) -> None:
        """
        绑定以 UTF-8 打开的输入流。
        """
        self.source = source
        self.buffer = ""
        self.position = 0
        self.decoder = json.JSONDecoder()
        self.expiry: float | None = None

    def _more(self) -> bool:
        """
        仅在需要跨块读取时移动未消费的数据。
        """
        if len(self.buffer) - self.position >= _MAX_ITEM:
            raise ValueError("AniList 单条记录过长")
        chunk = self.source.read(_CHUNK)
        self.buffer = self.buffer[self.position:] + chunk
        self.position = 0
        return bool(chunk)

    def _peek(self) -> str:
        """
        跳过 JSON 空白并返回下一字符，空字符串表示输入结束。
        """
        while True:
            while self.position < len(self.buffer):
                char = self.buffer[self.position]
                if char not in " \n\r\t":
                    return char
                self.position += 1
            if not self._more():
                return ""

    def _take(self, token: str) -> None:
        """
        严格消费分隔符，拒绝缺失、截断和尾逗号。
        """
        if self._peek() != token:
            raise ValueError("AniList 中文数据结构异常")
        self.position += 1

    def _value(self) -> Any:
        """
        一个值可跨多个块。数字在块尾可能尚未读完，需确认后续分隔符。
        """
        self._peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.position)
            except json.JSONDecodeError:
                if not self._more():
                    raise
                continue
            if isinstance(value, (int, float)) and self.buffer[end:end + 1] not in (",", "]", "}", " ", "\n", "\t", "\r"):
                if self._more():
                    continue
                raise ValueError("AniList 数值不完整")
            if end - self.position > _MAX_ITEM:
                raise ValueError("AniList 单条记录过长")
            self.position = end
            return value

    def _items(self) -> Iterator[Any]:
        """
        逐条解析数组，避免创建全量 Python 列表。
        """
        self._take("[")
        if self._peek() != "]":
            yield self._value()
            while self._peek() == ",":
                self._take(",")
                yield self._value()
        self._take("]")

    def records(self, legacy: bool) -> Iterator[Any]:
        """
        迁移时保留原有效期，下载响应只接受数组。必须完整读到文件结束。
        """
        if legacy:
            self._take("{")
            seen = set()
            while True:
                key = self._value()
                self._take(":")
                if key not in ("items", "expires_at") or key in seen:
                    raise ValueError("未知或重复的快照字段")
                seen.add(key)
                if key == "items":
                    yield from self._items()
                else:
                    value = self._value()
                    if key == "expires_at" and isinstance(value, (int, float)) and isfinite(value):
                        self.expiry = float(value)
                if self._peek() != ",":
                    break
                self._take(",")
            self._take("}")
            if self.expiry is None:
                raise ValueError("缺少有效的过期时间")
        else:
            yield from self._items()
        if self._peek():
            raise ValueError("中文数据末尾含多余内容")


def valid(item: Any) -> bool:
    """
    沿用原始数据校验，忽略无标识、无标题或别名不合法的单条记录。
    """
    return bool(isinstance(item, dict) and isinstance(item.get("id"), (int, str)) and item.get("id")
                and isinstance(item.get("title"), str) and isinstance(item.get("synonyms", []), list)
                and all(isinstance(alias, str) for alias in item.get("synonyms", [])))


def _rows(items: Iterable[Any]) -> Iterator[tuple[str, str]]:
    """
    将键编码成 JSON 标量以区分数字与字符串，限制持有的值为标题与别名。
    """
    for item in items:
        if valid(item):
            row = {name: item[name] for name in ("id", "title", "synonyms") if name in item}
            yield json.dumps(item["id"]), json.dumps(row, ensure_ascii=False)


def build(request: dict[str, Any]) -> dict[str, Any]:
    """
    在私有目录中新建候选，逐行执行预编译插入，每 500 行提交一次。失败的候选不会发布。
    """
    root = Path(request["root"])
    source = Path(request["source"])
    target = root / "titles.sqlite"
    with source.open(encoding="utf-8-sig") as stream, closing(sqlite3.connect(target)) as db:
        reader = _Reader(stream)
        db.execute("PRAGMA cache_size=-1024")
        db.execute("PRAGMA temp_store=FILE")
        db.execute("CREATE TABLE titles (id TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID")
        insert = "INSERT OR REPLACE INTO titles VALUES (?, ?)"
        for number, row in enumerate(_rows(reader.records(request["legacy"])), 1):
            db.execute(insert, row)
            if number % 500 == 0:
                db.commit()
        count = db.execute("SELECT COUNT(*) FROM titles").fetchone()[0]
        if not count:
            raise ValueError("中文数据没有有效记录")
        expiry = reader.expiry if reader.expiry is not None else request["expiry"]
        db.execute("CREATE TABLE metadata (version INTEGER, expiry REAL, count INTEGER)")
        db.execute("INSERT INTO metadata VALUES (?, ?, ?)", (_SCHEMA, expiry, count))
        db.commit()
        if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise ValueError("中文索引完整性检查失败")
    return {"count": count, "expiry": expiry, "size": target.stat().st_size}


def lookup(path: Path, ids: set[object]) -> tuple[float, Titles]:
    """
    只读打开独立快照，按请求中实际出现的 ID 分批查询。立即关闭以允许 Windows 替换文件。
    """
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA cache_size=-512")
        db.execute("PRAGMA trusted_schema=OFF")
        meta = db.execute("SELECT version, expiry, count FROM metadata").fetchone()
        if not meta or meta[0] != _SCHEMA or not isfinite(meta[1]) or meta[2] < 1:
            raise ValueError("中文索引版本或有效期异常")
        result: Titles = {}
        for batch in batched(ids, 400):
            params = tuple(map(json.dumps, batch))
            placeholders = ",".join("?" for _ in params)
            for value, in db.execute(f"SELECT value FROM titles WHERE id IN ({placeholders})", params):
                item = json.loads(value)
                if not valid(item) or item["id"] not in ids:
                    raise ValueError("无效的标题索引")
                result[item["id"]] = item
        return meta[1], result
