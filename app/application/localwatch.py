"""
本地媒体的成员观看记录及跨设备续播顺序控制。
"""

import time
import uuid
from collections.abc import Iterable
from threading import RLock
from typing import Any

from app.application.security.userconfig import get_configured_user_configuration
from app.schemas.common import JsonData
from app.schemas.mediaserver import MediaServerProgressReportRequest

_LOCK = RLock()


class WatchHistory:
    """
    用户配置服务沿用宿主的持久化、用户改名与注销语义。
    """

    def __init__(self, username: str):
        """
        绑定当前认证成员，禁止空用户名读取全局快照。

        :param username: 已验证的成员名称
        """
        self.username = username
        self.previous: dict[str, list[str]] = {}

    def read(self, item_id: str) -> dict[str, Any]:
        """
        按内部生成的条目标识读取当前用户的记录，忽略不合法的历史数据。

        :param item_id: 本地媒体条目标识
        :return: 播放位置、已看状态及会话顺序信息
        """
        return self.read_many((item_id,)).get(item_id, {})

    def read_many(self, item_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """
        将成员可见的作品编号及兼容旧编号合并为一次快照查询，不跨请求保留进度。

        :param item_ids: 已按目录与分级过滤的可播放编号
        :return: 有有效观看记录的编号及进度，未观看的作品不占用记录
        """
        if not self.username:
            return {}
        items = set(item_ids)
        if not items:
            return {}
        keys = {"LibraryWatch." + item for item in items}
        if self.previous:
            keys.update("LibraryWatch." + old for item in items for old in self.previous.get(item, ()))
        values = get_configured_user_configuration().get_many(self.username, keys)
        if not values:
            return {}
        return {item: row for item in items if (row := self._record(item, values))}

    def _record(self, item_id: str, values: dict[str, JsonData]) -> dict[str, Any]:
        """
        优先当前编号，旧记录只继承有权访问的最新播放位置，避免旧会话取得写入权限。

        :param item_id: 目标作品编号
        :param values: 本次查询取得的成员配置
        :return: 已过滤的观看信息，无有效值时为空映射
        """
        value = values.get("LibraryWatch." + item_id)
        if isinstance(value, dict):
            return {key: field for key, field in value.items() if isinstance(field, (int, str, bool))}
        # 仅首次读取合并作品时继承当前有权查看的最新历史，不复用旧会话的写入权。
        best: dict[str, Any] = {}
        for previous in self.previous.get(item_id, ()):
            row = values.get("LibraryWatch." + previous)
            if not isinstance(row, dict) or type(row.get("updated")) is not int:
                continue
            if row["updated"] > best.get("updated", 0):
                best = {key: row[key] for key in ("duration", "position", "updated", "played")
                        if isinstance(row.get(key), (bool, int))}
        return best

    def _store(self, item_id: str, record: dict[str, Any]) -> None:
        """
        通过宿主的配置事务写入当前成员记录。

        :param item_id: 已验证所属库的条目标识
        :param record: 可持久化的观看记录
        """
        if self.username:
            get_configured_user_configuration().set(self.username, "LibraryWatch." + item_id, record)

    def begin(self, item_id: str, source_id: str) -> str:
        """
        新设备取得播放权时继承已有位置，并使此前的会话不能覆盖新断点。

        :param item_id: 媒体条目标识
        :param source_id: 本次的媒体版本
        :return: 播放会话标识
        """
        session = uuid.uuid4().hex
        with _LOCK:
            previous = self.read(item_id)
            previous.update(session=session, source=source_id, seq=-1, stopped=False)
            self._store(item_id, previous)
        return session

    def played(self, item_id: str, played: bool) -> None:
        """
        显式修改已看状态时结束旧会话。

        :param item_id: 媒体条目标识
        :param played: 是否已看
        """
        with _LOCK:
            self._store(item_id, {"position": 0, "played": played, "updated": time.time_ns()})

    def played_many(self, item_ids: Iterable[str], played: bool) -> None:
        """
        使用同一时间戳和事务标记整季或整剧，清除原播放会话，阻止旧设备回写。

        :param item_ids: 当前成员可访问的分集编号
        :param played: 目标已看状态
        """
        if not self.username:
            return
        with _LOCK:
            updated = time.time_ns()
            values: dict[str, JsonData] = {
                "LibraryWatch." + key: {"position": 0, "played": played, "updated": updated} for key in item_ids
            }
            if values:
                get_configured_user_configuration().upsert_many(self.username, values)

    def report(self, report: MediaServerProgressReportRequest) -> bool:
        """
        拒绝跨版本、旧设备、乱序和结束后的心跳。首次零位置回调保留服务端断点。

        :param report: 当前用户的定位或播放事件
        :return: 是否接受本次写入
        """
        with _LOCK:
            record = self.read(report.item_id)
            if not self._accepts(record, report):
                return False
            previous = record.get("duration")
            duration = report.duration_ms or (previous if type(previous) is int and previous > 0 else 0)
            position = min(report.position_ms, duration) if duration else report.position_ms
            if report.state == "started" and not position:
                record["duration"] = duration
                if report.seq is not None:
                    record["seq"] = report.seq
                self._store(report.item_id, record)
                return True
            stopped = report.state == "stopped"
            played = bool(stopped and duration and position >= duration * 0.95)
            record.update(position=0 if played else position, duration=duration, played=played,
                          stopped=stopped, updated=time.time_ns())
            if report.seq is not None:
                record["seq"] = report.seq
            self._store(report.item_id, record)
            return True

    @staticmethod
    def _accepts(record: dict[str, Any], report: MediaServerProgressReportRequest) -> bool:
        """
        比较已分配会话与单调序号。

        :param record: 保存的用户状态
        :param report: 待处理的心跳
        :return: 是否仍为当前会话
        """
        if not report.play_session_id or record.get("session") != report.play_session_id or record.get("stopped"):
            return False
        if report.media_source_id and report.media_source_id != record.get("source"):
            return False
        seq = record.get("seq")
        # 仅兼容一直未提供序号的旧客户端，已进入有序会话后禁止无序补报倒退进度。
        if report.seq is None:
            return not isinstance(seq, int) or seq < 0
        return not isinstance(seq, int) or report.seq > seq
