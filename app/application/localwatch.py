"""
本地媒体的成员观看记录及跨设备续播顺序控制。
"""

import time
import uuid
from collections.abc import Iterable
from threading import RLock
from typing import Any, Optional, Protocol

from app.application.security.userconfig import (
    LOCAL_WATCH_KEY_PREFIX as WATCH_PREFIX,
)
from app.application.security.userconfig import get_configured_user_configuration
from app.schemas.common import JsonData
from app.schemas.mediaserver import MediaServerProgressReportRequest

_LOCK = RLock()


def video_completion_ms(duration_ms: Optional[int], credits_ms: int) -> Optional[int]:
    """
    按当前版本的片尾章节判定已看。没有片尾时取总时长的 90%，向上取整到毫秒。

    :param duration_ms: 版本或播放器提供的时长，单位为毫秒
    :param credits_ms: 已核实的片尾起点，零表示没有标记
    :return: 首个视为已看的位置，时长未知时不推测
    """
    if not duration_ms or duration_ms <= 0:
        return None
    if type(credits_ms) is int and 0 < credits_ms < duration_ms:
        return credits_ms
    return (duration_ms * 9 + 9) // 10


def watch_order(value: JsonData) -> tuple[int, bool]:
    """
    从历史记录取得纳秒排序键和有效续播标记，忽略负数及布尔型时间。
    """
    if not isinstance(value, dict):
        return 0, False
    updated, position = value.get("updated"), value.get("position")
    return (updated if type(updated) is int and 0 < updated < 2 ** 63 else 0,
            type(position) is int and position > 0 and value.get("played") is not True)


class WatchRepository(Protocol):
    """
    隔离按条目读取、成批更新和按时间取断点的持久化端口。
    """

    def read(self, username: str, keys: set[str]) -> dict[str, JsonData]:
        """
        读取指定成员的原始记录，保留兼容字段。
        """

    def write(self, username: str, values: dict[str, JsonData]) -> None:
        """
        提交该成员的全部修改，空值表示删除对应记录。
        """

    def recent(self, username: str, after: tuple[int, str] | None,
               limit: int) -> list[tuple[int, str]]:
        """
        倒序返回有效断点的时间与条目，从上次结束位置继续读取。
        """


_repository: WatchRepository | None = None


def configure_watch_repository(repository: WatchRepository | None) -> None:
    """
    在宿主启动时绑定独立观看表，在宿主关闭时解除绑定。
    """
    global _repository
    _repository = repository


class WatchHistory:
    """
    管理成员进度和兼容编号。未装配独立仓储的调用仍可读取旧配置。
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
        keys = items | {old for item in items for old in self.previous.get(item, ())}
        if _repository is not None:
            values = _repository.read(self.username, keys)
        else:
            legacy = get_configured_user_configuration().get_many(self.username, {WATCH_PREFIX + key for key in keys})
            values = {key[len(WATCH_PREFIX):]: value for key, value in legacy.items()}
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
        value = values.get(item_id)
        if isinstance(value, dict):
            return {key: field for key, field in value.items() if isinstance(field, (int, str, bool))}
        # 仅首次读取合并作品时继承当前有权查看的最新历史，不复用旧会话的写入权。
        best: dict[str, Any] = {}
        for previous in self.previous.get(item_id, ()):
            row = values.get(previous)
            if not isinstance(row, dict) or type(row.get("updated")) is not int:
                continue
            if row["updated"] > best.get("updated", 0):
                best = {key: row[key] for key in ("duration", "position", "updated", "played")
                        if isinstance(row.get(key), (bool, int))}
        return best

    def _store(self, item_id: str, record: dict[str, Any]) -> None:
        """
        通过当前仓储事务写入成员记录。

        :param item_id: 已验证所属库的条目标识
        :param record: 可持久化的观看记录
        """
        if self.username:
            if _repository is not None:
                _repository.write(self.username, {item_id: record})
            else:
                get_configured_user_configuration().set(self.username, WATCH_PREFIX + item_id, record)

    def recent(self, after: tuple[int, str] | None, limit: int) -> list[tuple[int, str]] | None:
        """
        从独立观看表按时间取断点编号，未绑定仓储时让调用方使用兼容路径。
        """
        if _repository is None:
            return None
        return _repository.recent(self.username, after, limit) if self.username else []

    def begin(self, item_id: str, source_id: str, session_id: str | None = None, *,
              duration_ms: Optional[int] = None, credits_ms: int = 0, audio: bool = False) -> str:
        """
        新设备取得播放权时继承已有位置，并使此前的会话不能覆盖新断点。

        :param item_id: 媒体条目标识
        :param source_id: 本次的媒体版本
        :param session_id: 已获宿主批准的受控会话标识
        :param duration_ms: 当前版本的探测时长，供未携带时长的进度上报使用
        :param credits_ms: 当前版本的片尾起点，单位为毫秒，零表示无标记
        :param audio: 音频沿用停止播放时的完成规则
        :return: 播放会话标识
        """
        session = session_id or uuid.uuid4().hex
        with _LOCK:
            previous = self.read(item_id)
            if duration_ms or previous.get("source") not in (None, source_id):
                previous["duration"] = duration_ms or 0
            previous.update(session=session, source=source_id, seq=-1, stopped=False,
                            credits_ms=credits_ms, audio=audio, session_completed=False)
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
                key: {"position": 0, "played": played, "updated": updated} for key in item_ids
            }
            if values:
                if _repository is not None:
                    _repository.write(self.username, values)
                else:
                    get_configured_user_configuration().upsert_many(
                        self.username, {WATCH_PREFIX + key: value for key, value in values.items()},
                    )

    def report(self, report: MediaServerProgressReportRequest) -> bool:
        """
        拒绝跨版本、旧设备、乱序和结束后的心跳。首次零位置回调保留服务端断点。
        视频进入片尾时同时标记已看并清除续播位置，停止事件才结束会话。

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
            if record.get("audio") is True:
                played = bool(stopped and duration and position >= duration * 0.95)
            else:
                boundary = video_completion_ms(duration, record.get("credits_ms", 0))
                # 同一会话仍可播放彩蛋。回退、暂停或退出时的归零不能让已看条目重新进入续播。
                played = record.get("session_completed") is True or (boundary is not None and position >= boundary)
                record["session_completed"] = played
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
