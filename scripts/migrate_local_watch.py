"""
离线迁移一名成员授权导出的 Emby 观看记录。

只操作显式指定的 MoviePilot SQLite 或 PostgreSQL 实例。预览不写数据库，应用和撤回均检查成员、目录及记录快照。
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import Connection, NullPool, create_engine, inspect, text
from sqlalchemy.exc import SQLAlchemyError

from app.adapters.system import locallibrary as files
from app.application.localwatch import WATCH_PREFIX, watch_order
from app.db.engine import _sync_postgresql_driver
from app.modules.localmedia.library import LocalLibrary
from app.runtime.settings import get_runtime_setting
from app.schemas.mediaserver import MediaServerItemDetail
from app.schemas.token import TokenPayload

_PREFIX = WATCH_PREFIX
_FORMAT = "moviepilot-local-watch/v1"
_MAX_BYTES = 64 * 1024 * 1024


class SkipRecord(ValueError):
    """
    可安全写入预览报告的跳过原因，不包含文件路径、凭证或原始异常。
    """


def _json(value: Any) -> str:
    """
    生成稳定的 JSON，确保确认码对应磁盘上的完整计划。

    :param value: 待保存的快照
    :return: 不含非有限浮点数的文本
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _read(path: Path) -> bytes:
    """
    只读取有界本地普通文件。

    :param path: 用户指定的导出或计划
    :return: 文件原始内容
    """
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_BYTES:
        raise ValueError("输入必须是 64 MiB 以内的普通文件")
    return path.read_bytes()


def _integer(value: Any) -> int:
    """
    严格解析非负计数，拒绝布尔值、负数及浮点截断。

    :param value: 数字或纯数字字符串
    :return: 非负整数
    """
    if not re.fullmatch(r"[0-9]{1,19}", str(value)):
        raise ValueError("数字格式无效")
    return int(value)


def _title(value: Any) -> str:
    """
    仅统一大小写、全半角及分隔符，保留有意义的标点和数字。

    :param value: 作品或剧集名称
    :return: 规范名称
    """
    if not isinstance(value, str):
        return ""
    return re.sub(r"[\s._]+", " ", unicodedata.normalize("NFKC", value).casefold()).strip()


def _timestamp(value: Any) -> int:
    """
    解析 Emby 带时区的观看时间，缺失时不推断为刚刚观看。

    :param value: LastPlayedDate
    :return: Unix 纳秒或未知值零
    """
    if not value:
        return 0
    instant = datetime.fromisoformat(value)
    if not instant.tzinfo:
        raise ValueError("观看时间缺少时区")
    return int(instant.timestamp() * 1_000_000) * 1000


def _identity(kind: str, name: str, year: Any, season: Any, episode: Any) -> tuple:
    """
    生成分集坐标或带年份的电影键，季号零代表特别篇。

    :param kind: Movie 或 Episode
    :param name: 电影名或剧名
    :param year: 上映年
    :param season: 季号
    :param episode: 集号
    :return: 辅助匹配键，空元组表示信息不足
    """
    title = _title(name)
    if kind == "Episode":
        return (kind, title, _integer(season), _integer(episode)) if title else ()
    if title and re.fullmatch(r"\d{4}", str(year)):
        return kind, re.sub(rf"\s*\(?{year}\)?$", "", title).strip(), str(year)
    return ()


class Catalog:
    """
    按目标成员的可见目录构建匹配表。只探测候选文件，避免全库调用 ffprobe。
    """

    def __init__(self, member: TokenPayload):
        """
        复用服务端真实的条目编号、NFO 解析与目录授权。

        :param member: 从目标数据库确认的有效成员
        """
        self.library = LocalLibrary(member, history=False)
        self.ids: dict[tuple, list[MediaServerItemDetail]] = defaultdict(list)
        self.names: dict[tuple, list[MediaServerItemDetail]] = defaultdict(list)
        for item in self.library.items.values():
            if not item.can_play:
                continue
            if item.tmdb_id:
                self.ids[(item.item_type, item.tmdb_id)].append(item)
            key = _identity(item.item_type, item.series_name or item.title, item.year,
                            item.season_number, item.episode_number)
            if key:
                self.names[key].append(item)

    def versions(self, item_id: str) -> list[list]:
        """
        列出当前真实文件版本及其修订，不把路径或转换副本写入计划。

        :param item_id: 本地条目编号
        :return: 版本、字节数、修订时间和时长毫秒数
        """
        rows = []
        for version, path in self.library.paths[item_id].items():
            folder = self.library.source_folder(version)
            if files.contained(folder.root, path):
                stat = path.stat()
                duration = files.source(path, version).duration_ms
                rows.append([version, stat.st_size, stat.st_mtime_ns, duration or 0])
        return sorted(rows)

    def match(self, row: dict, duration: int) -> tuple:
        """
        首选同类型 TMDB，后备匹配不接受相互矛盾的编号。时长只用于校验和消歧。

        :param row: 导出中的一部电影或一集
        :param duration: 导出时长毫秒数
        :return: 唯一目标、文件快照、目标时长和匹配依据
        """
        kind = row["Type"]
        tmdb = str((row.get("ProviderIds") or {}).get("Tmdb") or "").strip()
        if tmdb and not re.fullmatch(r"[1-9]\d*", tmdb):
            raise ValueError("TMDB 无效")
        key = _identity(kind, row.get("SeriesName") if kind == "Episode" else row.get("Name"),
                        row.get("ProductionYear"), row.get("ParentIndexNumber"), row.get("IndexNumber"))
        exact = self.ids.get((kind, tmdb), [])
        candidates = exact or self.names.get(key, [])
        matches = []
        for item in candidates:
            if tmdb and item.tmdb_id and item.tmdb_id != tmdb:
                continue
            if kind == "Episode" and (not key or key[-2:] != (item.season_number, item.episode_number)):
                continue
            versions = self.versions(item.item_id)
            lengths = [entry[3] for entry in versions if entry[3] > 0]
            if not lengths or not duration:
                continue
            nearest = min(lengths, key=lambda length: abs(length - duration))
            if abs(nearest - duration) <= min(120000, max(30000, duration // 50)):
                matches.append((item, versions, nearest, "TMDB" if exact else "名称及季集或年份"))
        if len(matches) != 1:
            raise SkipRecord("匹配不唯一" if matches else "无匹配或时长不符")
        return matches[0]


def _source(raw: bytes, source_user: str) -> list[dict]:
    """
    验证单成员导出，不接受多个用户混在一起或嵌套身份不一致的记录。

    :param raw: 原始导出内容
    :param source_user: 操作者确认的 Emby 用户编号
    :return: 该成员的条目
    """
    data = json.loads(raw)
    rows = data.get("Items") if isinstance(data, dict) else data
    if not source_user.strip() or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("导出须包含单名成员的 Items 列表")
    for entry in [data, *rows]:
        if not isinstance(entry, dict):
            continue
        for scope in (entry, entry.get("UserData")):
            if isinstance(scope, dict) and "UserId" in scope and str(scope["UserId"]) != source_user:
                raise ValueError("导出含其他成员或未知身份")
    return rows


def _change(row: dict, catalog: Catalog, batch: str) -> dict:
    """
    将一项观看记录转换为 MoviePilot 的毫秒进度，已看优先于残余断点。

    :param row: 一项 Emby 条目
    :param catalog: 授权范围内的本地条目
    :param batch: 用于回滚时识别本次导入的标记
    :return: 拟写入的变更
    """
    user = row.get("UserData")
    if row.get("Type") not in ("Movie", "Episode") or not isinstance(user, dict):
        raise SkipRecord("缺少播放数据或类型不支持")
    played = user.get("Played", False)
    position = _integer(user.get("PlaybackPositionTicks", 0)) // 10000
    duration = _integer(row.get("RunTimeTicks", 0)) // 10000
    if type(played) is not bool or not duration or (not played and not 0 < position < duration):
        raise SkipRecord("空进度或时长无效")
    item, versions, length, basis = catalog.match(row, duration)
    if not played and position >= length:
        raise SkipRecord("断点超出本地时长")
    record = {"played": played, "position": 0 if played else position, "duration": length, "stopped": True,
              "updated": _timestamp(user.get("LastPlayedDate")), "migration": batch}
    return {"item": item.item_id, "title": item.title, "basis": basis, "versions": versions, "after": record,
            "library": catalog.library.locations[item.item_id].id}


@contextmanager
def _database(directory: Path, preview: bool) -> Iterator[Connection]:
    """
    仅打开已部署的数据库，预览和写入前复核均以只读方式访问。

    :param directory: 已核对的实例配置目录
    :param preview: 是否只生成预览
    :yields: 独立的同步连接，不启动服务或初始化数据库
    """
    backend = get_runtime_setting("DB_TYPE").lower()
    if backend == "sqlite":
        path = directory / "user.db"
        if path.is_symlink() or not path.is_file():
            raise ValueError("未找到已有的 user.db")
        mode = "ro" if preview else "rw"
        engine = create_engine("sqlite://", poolclass=NullPool,
                               creator=lambda: sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True))
    elif backend == "postgresql":
        url = get_runtime_setting("DB_POSTGRESQL_URL")(_sync_postgresql_driver())
        engine = create_engine(url, poolclass=NullPool, hide_parameters=True, isolation_level="READ COMMITTED",
                               connect_args=dict(get_runtime_setting("DB_CONNECT_ARGS") or {}))
    else:
        raise ValueError("不支持的数据库类型")
    try:
        with engine.connect() as db:
            if backend == "postgresql":
                db.exec_driver_sql("SET TRANSACTION READ ONLY")
            else:
                db.exec_driver_sql("PRAGMA foreign_keys=ON")
            yield db
    finally:
        engine.dispose()


def _member(db: Connection, name: str, lock: bool = False) -> tuple[TokenPayload, str]:
    """
    核对本地成员，写入事务内锁定账号。保留原 SQLite 计划摘要的计算方式。

    :param db: 明确指定的 MoviePilot 实例
    :param name: 接收记录的本地成员
    :param lock: 是否在写入事务中锁定成员
    :return: 授权上下文及不可复用的身份摘要
    """
    postgres = db.dialect.name == "postgresql"
    statement = ('SELECT id, is_superuser, notification_identity FROM "user" '
                 "WHERE name=:name AND is_active=TRUE AND account_type='local'")
    if postgres and lock:
        statement += " FOR UPDATE"
    row = db.execute(text(statement), {"name": name}).first()
    if not row or not row[2]:
        raise ValueError("未找到有效的本地成员")
    identity = [name, *row]
    if postgres:
        # 同一账号的备份可出现在不同数据库或模式中，只允许在预览的目标执行计划。
        target = db.exec_driver_sql("SELECT current_database(), current_schema()").one()
        identity.extend(["postgresql", get_runtime_setting("DB_POSTGRESQL_TARGET"), *target])
    return (TokenPayload(sub=row[0], username=name, super_user=bool(row[1])),
            hashlib.sha256(_json(identity).encode()).hexdigest())


def _current(db: Connection, name: str, item: str, *, indexed: bool = False) -> Optional[str]:
    """
    保留原 JSON 字面值，恢复时不丢弃额外字段。

    :param db: 本次显式事务
    :param name: 目标用户名
    :param item: 服务端生成的条目标识
    :param indexed: 此实例已迁入专用观看表
    :return: 旧 JSON 文本或无记录
    """
    # PostgreSQL 的 JSON 驱动会自动反序列化，显式取文本才能按原样撤回。
    column = "CAST(value AS TEXT)" if db.dialect.name == "postgresql" else "value"
    table, key = ("localwatchrecord", "item_id") if indexed else ("userconfig", "key")
    row = db.execute(text(f"SELECT {column} FROM {table} WHERE username=:name AND {key}=:key"),
                     {"name": name, "key": item if indexed else _PREFIX + item}).first()
    if row and not isinstance(row[0], str):
        raise ValueError("现有配置格式无效")
    return row[0] if row else None


def _replace(old: Optional[str], new: dict, newer: bool) -> bool:
    """
    默认保留任何已有记录。主动选择较新记录时仍保护活动会话和未知时间。

    :param old: 现有记录
    :param new: 候选记录
    :param newer: 是否允许采用时间更晚的导出
    :return: 是否可纳入计划
    """
    if old is None:
        return True
    value = json.loads(old)
    if not newer or not isinstance(value, dict) or (value.get("session") and value.get("stopped") is not True):
        return False
    updated = value.get("updated")
    return type(updated) is int and 0 < updated < new["updated"]


def _preview(db: Connection, args: argparse.Namespace, member: TokenPayload, owner: str) -> dict:
    """
    生成独立预览，重复映射到同一目标的来源全部跳过。

    :param db: 只读连接
    :param args: 导出参数
    :param member: 目标成员
    :param owner: 成员身份摘要
    :return: 可确认和撤回的计划
    """
    rows = _source(_read(args.export), args.emby_user)
    catalog = Catalog(member)
    batch = uuid.uuid4().hex
    changes = []
    rejected = []
    for index, row in enumerate(rows, 1):
        try:
            change = _change(row, catalog, batch)
        except SkipRecord as error:
            rejected.append({"row": index, "reason": str(error)})
            continue
        except (ValueError, TypeError, AttributeError, OverflowError):
            rejected.append({"row": index, "reason": "观看数据无效"})
            continue
        change["row"] = index
        changes.append(change)
    counts = Counter(change["item"] for change in changes)
    accepted = []
    indexed = inspect(db).has_table("localwatchrecord")
    for change in changes:
        if counts[change["item"]] > 1:
            rejected.append({"row": change["row"], "reason": "重复目标"})
            continue
        before = _current(db, args.member, change["item"], indexed=indexed)
        if not _replace(before, change["after"], args.prefer_newer):
            rejected.append({"row": change["row"], "reason": "已有记录"})
            continue
        change["before"] = before
        accepted.append(change)
    skipped = Counter(entry["reason"] for entry in rejected)
    return {"format": _FORMAT, "batch": batch, "member": args.member, "owner": owner, "emby_user": args.emby_user,
            "changes": accepted, "skipped": skipped, "rejected": rejected, "created": time.time_ns()}


def _save(path: Path, plan: dict) -> str:
    """
    独占创建私有文件，避免覆盖旧计划和导出。计划同时保留恢复所需的旧记录。

    :param path: 新计划路径
    :param plan: 已检查的预览
    :return: 完整文件的确认摘要
    """
    raw = json.dumps(plan, indent=2, ensure_ascii=False, allow_nan=False).encode()
    if len(raw) > _MAX_BYTES:
        raise ValueError("计划过大，请分批导出")
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    return hashlib.sha256(raw).hexdigest()


def _verified(args: argparse.Namespace, member: TokenPayload, owner: str) -> dict:
    """
    应用前重新核对计划、成员和可见文件，任何变动都需要重新预览。

    :param args: 确认操作及文件
    :param member: 当前目标成员
    :param owner: 身份摘要
    :return: 经确认的完整计划
    """
    raw = _read(args.plan)
    if args.confirm != args.action + "-" + hashlib.sha256(raw).hexdigest():
        raise ValueError("确认码与操作或计划不一致")
    plan = json.loads(raw)
    if plan["format"] != _FORMAT or plan["owner"] != owner or plan["member"] != args.member:
        raise ValueError("计划不属于该成员")
    catalog = Catalog(member)
    for change in plan["changes"]:
        item = change["item"]
        if not re.fullmatch(r"[a-f0-9]{32}", item) or item not in catalog.library.paths:
            raise ValueError("目标不再可见")
        if catalog.library.locations[item].id != change["library"]:
            raise ValueError("所属媒体库已变化")
        if args.action == "apply" and catalog.versions(item) != change["versions"]:
            raise ValueError("媒体版本已变化，请重新预览")
        if change["after"]["migration"] != plan["batch"]:
            raise ValueError("迁移标记不一致")
    return plan


def _commands(indexed: bool, postgres: bool):
    """
    为旧配置表和新版观看表准备同样的比较写入，专表同时维护续播索引。
    """
    value = "CAST(:desired AS JSON)" if postgres else ":desired"
    table, key = ("localwatchrecord", "item_id") if indexed else ("userconfig", "key")
    condition = f"username=:name AND {key}=:key AND CAST(value AS TEXT)=:expected"
    fields, extras, changes = (",updated,resumable", ",:updated,:resumable", ",updated=:updated,resumable=:resumable"
                               ) if indexed else ("", "", "")
    return (
        text(f"INSERT INTO {table} (username,{key},value{fields}) VALUES (:name,:key,{value}{extras}) "
             f"ON CONFLICT (username,{key}) DO NOTHING"),
        text(f"UPDATE {table} SET value={value}{changes} WHERE {condition}"),
        text(f"DELETE FROM {table} WHERE {condition}"),
    )


def _write(db: Connection, plan: dict, rollback: bool) -> tuple[int, int]:
    """
    在短写事务中逐项比较整条原记录。预览后的变化和迁移后的新播放一律保留。

    :param db: 目标连接
    :param plan: 已确认的预览
    :param rollback: 是否撤回本次写入
    :return: 写入条数及因并发变化而保留的条数
    """
    name = plan["member"]
    count = 0
    postgres = db.dialect.name == "postgresql"
    with db.begin():
        if not postgres:
            db.exec_driver_sql("BEGIN IMMEDIATE")
        if _member(db, name, lock=True)[1] != plan["owner"]:
            raise ValueError("成员身份已变化")
        indexed = inspect(db).has_table("localwatchrecord")
        insert, update, delete = _commands(indexed, postgres)
        for change in plan["changes"]:
            before, after = change["before"], _json(change["after"])
            expected, desired = (after, before) if rollback else (before, after)
            statement = delete if desired is None else insert if expected is None else update
            key = change["item"] if indexed else _PREFIX + change["item"]
            updated, resumable = watch_order(json.loads(desired)) if indexed and desired else (0, False)
            params = {"name": name, "key": key, "expected": expected, "desired": desired,
                      "updated": updated, "resumable": resumable}
            count += db.execute(statement, params).rowcount
    return count, len(plan["changes"]) - count


def _arguments(argv: Optional[list[str]]) -> argparse.Namespace:
    """
    每次显式指定单个目标成员，应用及撤回要求不同的确认码。

    :param argv: 命令参数
    :return: 已解析的选项
    """
    parser = argparse.ArgumentParser(description="离线迁移单个成员的 Emby 观看记录，操作前请停止 MoviePilot")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "apply", "rollback"):
        command = commands.add_parser(action)
        command.add_argument("--member", required=True, help="接收记录的本地用户名")
        command.add_argument("--plan", type=Path, required=True, help="预览与撤回文件")
        if action == "preview":
            command.add_argument("--export", type=Path, required=True, help="单成员导出文件")
            command.add_argument("--emby-user", required=True, help="导出所属 Emby 用户编号")
            command.add_argument("--prefer-newer", action="store_true", help="仅在两方时间已知时采用较新的导出")
        else:
            command.add_argument("--confirm", required=True, help="操作名加连字符与预览摘要")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    """
    仅使用显式配置目录对应的现有数据库，不启动服务或访问导出来源。

    :param argv: 可注入的命令参数
    :return: 成功返回零，输入或存储失败返回二
    """
    args = _arguments(argv)
    try:
        directory = Path(os.environ.get("CONFIG_DIR", ""))
        if not directory.is_absolute() or directory.resolve() != Path(get_runtime_setting("CONFIG_PATH")).resolve():
            raise ValueError("请明确设置实例的绝对 CONFIG_DIR")
        with _database(directory, args.action == "preview") as db:
            member, owner = _member(db, args.member)
            if args.action == "preview":
                plan = _preview(db, args, member, owner)
                code = _save(args.plan, plan)
                print(f"拟写入 {len(plan['changes'])} 条，跳过 {_json(plan['skipped'])}。请检查私有计划文件。")
                print(f"应用确认码 apply-{code}\n撤回确认码 rollback-{code}")
            else:
                plan = _verified(args, member, owner)
                # 先结束只读复核，再开启独立的短写事务。
                db.rollback()
                count, skipped = _write(db, plan, args.action == "rollback")
                print(f"已处理 {count} 条，保留变化或已处理记录 {skipped} 条。")
        return 0
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error, SQLAlchemyError, RecursionError) as error:
        print(f"迁移未完成（{type(error).__name__}）。请核对成员、目录、文件和确认码。")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
