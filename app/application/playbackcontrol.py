"""本地媒体库播放策略、会话准入和可撤销租约。"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import Lock, RLock
from time import monotonic
from typing import Literal
from uuid import uuid4

from app.runtime.log import logger

MAX_LEASE_SECONDS = 15
_TERMINAL_RETENTION = 60
_MAX_SESSIONS = 2048


@dataclass(frozen=True, slots=True)
class PlaybackContext:
    """
    供策略读取的会话身份，所有媒体标识均由宿主解析。

    :param session_id: 宿主生成的会话标识
    :param member_id: 当前认证的成员主键
    :param item_id: 本地库规范条目
    :param media_source_id: 已授权的播放版本
    :param title: 条目名称
    :param media_type: 视频或音频
    :param season_number: 剧集季号
    :param episode_number: 剧集集号
    :param client_id: 可选客户端安装标识，仅用于展示
    :param platform: 可选客户端平台，仅用于展示
    """

    session_id: str
    member_id: int
    item_id: str
    media_source_id: str
    title: str
    media_type: Literal["audio", "video"]
    season_number: int | None = None
    episode_number: int | None = None
    client_id: str | None = None
    platform: str | None = None


@dataclass(frozen=True, slots=True)
class PlaybackRequest:
    """
    一次准入或续期请求。剩余授权值供策略幂等计算新增额度。

    :param context: 不变的会话身份
    :param action: 首次播放、续期或暂停后恢复
    :param sequence: 严格递增的控制请求序号
    :param remaining_ms: 本次请求开始时上一笔授权的剩余毫秒
    :param limit_ms: 宿主允许的最大租约毫秒数
    """

    context: PlaybackContext
    action: Literal["play", "renew", "resume"]
    sequence: int
    remaining_ms: int
    limit_ms: int


@dataclass(frozen=True, slots=True)
class PlaybackDecision:
    """
    插件返回的播放授权。拒绝使用可向本成员展示的简短文案。

    :param duration_ms: 从本次请求开始允许播放的毫秒数，零表示拒绝
    :param reason: 拒绝或授权到期时展示的原因
    """

    duration_ms: int
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class PlaybackSnapshot:
    """
    会话公开快照，与观看进度记录独立。

    :param context: 会话身份及媒体信息
    :param state: 当前控制状态
    :param remaining_ms: 当前授权剩余毫秒
    :param reason: 停止或到期提示
    :param sequence: 最后接受的控制序号
    :param position_ms: 最近一次接受的播放位置
    """

    context: PlaybackContext
    state: Literal["ready", "playing", "paused", "stopped"]
    remaining_ms: int
    reason: str | None
    sequence: int
    position_ms: int = 0


@dataclass(frozen=True, slots=True)
class PlaybackEvent:
    """
    一次已接受的播放状态变更，仅供本机可信插件增量读取。

    :param cursor: 进程内单调递增的事件序号
    :param action: 准入、起播、进度、暂停、恢复或终止
    :param snapshot: 变更完成时的不可变状态
    """

    cursor: int
    action: Literal["ready", "started", "progress", "paused", "resumed", "stopped"]
    snapshot: PlaybackSnapshot


class PlaybackDenied(Exception):
    """播放准入失败，异常文本可以作为当前成员的提示。"""


@dataclass(frozen=True, slots=True)
class _Policy:
    """
    注册时固定的受控成员范围，回调不可用时保留范围用于拒绝放行。

    :param members: 需要应用该策略的成员集合
    :param authorize: 当前版本的策略实现，空值表示暂时不可用
    """

    members: frozenset[int]
    authorize: Callable[[PlaybackRequest], PlaybackDecision] | None


@dataclass(slots=True)
class _Session:
    """
    当前进程中的会话记录，由注册表锁保护。

    :param snapshot: 对外可见的不可变快照
    :param deadline: 使用单调时钟的授权截止
    :param gate: 控制请求串行化，策略回调期间不持有注册表锁
    """

    snapshot: PlaybackSnapshot
    deadline: float
    gate: Lock


class LocalPlaybackControl:
    """执行已注册的受控成员策略，维护与观看记录独立的本地会话。"""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        """允许测试注入单调时间，生产中使用系统单调时钟。"""
        self._clock = clock
        self._lock = RLock()
        self._policies: dict[str, _Policy] = {}
        self._sessions: dict[str, _Session] = {}
        self._events: deque[PlaybackEvent] = deque(maxlen=2048)
        self._cursor = 0

    def events(self, after: int = 0, member_id: int | None = None) -> tuple[PlaybackEvent, ...]:
        """返回已接受的状态变更。轮询会封存超时会话，不执行任何策略回调。"""
        with self._lock:
            self._prune()
            return tuple(
                event
                for event in self._events
                if event.cursor > after and (member_id is None or event.snapshot.context.member_id == member_id)
            )

    def _record(
        self,
        action: Literal["ready", "started", "progress", "paused", "resumed", "stopped"],
        snapshot: PlaybackSnapshot,
    ) -> None:
        """在注册表锁内记录事件，避免在取流线程执行任意插件监听逻辑。"""
        self._cursor += 1
        self._events.append(PlaybackEvent(self._cursor, action, snapshot))

    def configure(
        self,
        owner: str,
        members: frozenset[int],
        authorize: Callable[[PlaybackRequest], PlaybackDecision] | None,
        changed: frozenset[int] | None = None,
    ) -> None:
        """原子替换策略，仅撤销受此策略旧范围或新范围影响的会话。"""
        with self._lock:
            previous = self._policies.pop(owner, None)
            if members:
                self._policies[owner] = _Policy(members, authorize)
            affected = members | (previous.members if previous else frozenset())
            if previous and previous.authorize == authorize and changed is not None:
                affected = (members ^ previous.members) | (changed & affected)
            for session in self._sessions.values():
                if session.snapshot.context.member_id in affected:
                    self._stop(session, "播放规则已更新，请重新打开播放器")

    def suspend(self, owner: str, authorize: Callable[[PlaybackRequest], PlaybackDecision]) -> None:
        """暂停旧实例的策略并保留成员范围，忽略新实例替换后的迟到卸载。"""
        with self._lock:
            policy = self._policies.get(owner)
            if policy and policy.authorize == authorize:
                self.configure(owner, policy.members, None)

    def controlled(self, member_id: int | None) -> bool:
        """若某个策略约束该成员，则取流必须验证受控会话。"""
        with self._lock:
            return any(member_id in policy.members for policy in self._policies.values())

    def open(self, context: PlaybackContext) -> PlaybackSnapshot:
        """完成准入后登记待播会话，失败不暴露可用流地址。"""
        with self._lock:
            self._prune()
            if len(self._sessions) >= _MAX_SESSIONS:
                raise PlaybackDenied("受控播放会话过多，请稍后重试")
            session = _Session(
                PlaybackSnapshot(context, "ready", 0, None, -1), self._clock() + MAX_LEASE_SECONDS, Lock()
            )
            self._sessions[context.session_id] = session
        try:
            return self._authorize(session, "play", 0, 0)
        except PlaybackDenied:
            self.terminate(context.session_id, "未获得播放授权")
            raise

    def contains(self, session_id: str | None) -> bool:
        """识别签发过的受控会话，同时保留旧播放器添加普通会话号的行为。"""
        with self._lock:
            return session_id is not None and session_id in self._sessions

    def status(self, session_id: str, member_id: int | None) -> PlaybackSnapshot:
        """只返回当前成员的会话状态，并在读到过期状态时封存。"""
        with self._lock:
            return self._status(self._owned(session_id, member_id))

    def check_stream(self, session_id: str, member_id: int | None, item_id: str, source_id: str) -> PlaybackSnapshot:
        """核对真实条目、版本及授权状态，不能凭会话号跨账号取流。"""
        snapshot = self.status(session_id, member_id)
        if snapshot.context.item_id != item_id or snapshot.context.media_source_id != source_id:
            raise PlaybackDenied("播放条目与会话不一致")
        if snapshot.state not in {"ready", "playing"} or snapshot.remaining_ms <= 0:
            raise PlaybackDenied(snapshot.reason or "播放授权已结束")
        return snapshot

    def update(
        self,
        session_id: str,
        member_id: int,
        sequence: int,
        position_ms: int,
        action: Literal["renew", "pause", "resume", "stop"],
    ) -> PlaybackSnapshot:
        """保序更新会话。暂停释放客户端播放权，恢复必须重新获批。"""
        with self._lock:
            session = self._owned(session_id, member_id)
        with session.gate:
            with self._lock:
                snapshot = self._status(session)
                if snapshot.state == "stopped" or sequence <= snapshot.sequence:
                    return snapshot
                if action == "stop":
                    return self._stop(session, "播放已结束", sequence, position_ms)
                if action == "pause":
                    session.snapshot = replace(
                        snapshot, state="paused", remaining_ms=0, sequence=sequence, position_ms=position_ms
                    )
                    session.deadline = self._clock() + _TERMINAL_RETENTION
                    self._record("paused", session.snapshot)
                    return session.snapshot
                if (action == "resume") != (snapshot.state == "paused"):
                    return snapshot
            try:
                return self._authorize(session, action, sequence, position_ms)
            except PlaybackDenied as exc:
                with self._lock:
                    return self._stop(session, str(exc), sequence, position_ms)

    def active(self, member_id: int | None = None) -> tuple[PlaybackSnapshot, ...]:
        """返回满足成员过滤条件的活跃会话快照。"""
        with self._lock:
            self._prune()
            return tuple(
                snapshot
                for session in self._sessions.values()
                if (snapshot := self._status(session)).state in {"ready", "playing", "paused"}
                and (member_id is None or snapshot.context.member_id == member_id)
            )

    def terminate(self, session_id: str, reason: str) -> bool:
        """幂等终止会话。迟到的授权回执不能恢复已停止的会话。"""
        with self._lock:
            session = self._sessions.get(session_id)
            if not session or self._status(session).state == "stopped":
                return False
            self._stop(session, reason)
            return True

    def _owned(self, session_id: str, member_id: int | None) -> _Session:
        """必须在持锁时确认会话归属。"""
        session = self._sessions.get(session_id)
        if session is None or session.snapshot.context.member_id != member_id:
            raise PlaybackDenied("播放会话已失效")
        return session

    def _status(self, session: _Session) -> PlaybackSnapshot:
        """计算当前剩余时长，按单调时钟转换已过截止的会话。"""
        snapshot = session.snapshot
        if snapshot.state == "stopped":
            return snapshot
        remaining = max(0, int((session.deadline - self._clock()) * 1000))
        if not remaining:
            return self._stop(session, snapshot.reason or "播放授权已结束")
        return replace(snapshot, remaining_ms=0 if snapshot.state == "paused" else remaining)

    def _stop(
        self, session: _Session, reason: str, sequence: int | None = None, position_ms: int | None = None
    ) -> PlaybackSnapshot:
        """保持第一个终止原因与终止状态，短期保留供断线重连读取。"""
        snapshot = session.snapshot
        if snapshot.state != "stopped":
            session.snapshot = replace(
                snapshot,
                state="stopped",
                remaining_ms=0,
                reason=reason[:200],
                sequence=snapshot.sequence if sequence is None else sequence,
                position_ms=snapshot.position_ms if position_ms is None else position_ms,
            )
            session.deadline = self._clock() + _TERMINAL_RETENTION
            if snapshot.sequence >= 0:
                self._record("stopped", session.snapshot)
        return session.snapshot

    def _prune(self) -> None:
        """回收终态保留期已经结束的记录。"""
        now = self._clock()
        for session_id, session in tuple(self._sessions.items()):
            if self._status(session).state == "stopped" and session.deadline <= now:
                del self._sessions[session_id]

    def _authorize(
        self, session: _Session, action: Literal["play", "renew", "resume"], sequence: int, position_ms: int
    ) -> PlaybackSnapshot:
        """在锁外逐个收窄授权，提交时复核撤销状态和截止时间。"""
        with self._lock:
            started = self._clock()
            snapshot = session.snapshot
            context = snapshot.context
            policies = tuple(policy for policy in self._policies.values() if context.member_id in policy.members)
            remaining = int(max(0.0, session.deadline - started) * 1000) if action == "renew" else 0
        decision = self._decide(policies, context, action, sequence, remaining)
        with self._lock:
            if session.snapshot.state == "stopped":
                raise PlaybackDenied(session.snapshot.reason or "播放授权已结束")
            deadline = started + decision.duration_ms / 1000
            if deadline <= self._clock() or (action != "play" and session.deadline <= self._clock()):
                self._stop(session, decision.reason or "播放授权已结束", sequence, position_ms)
                raise PlaybackDenied(session.snapshot.reason or "播放授权已结束")
            session.deadline = deadline
            session.snapshot = PlaybackSnapshot(
                context, "ready" if action == "play" else "playing", 0, decision.reason, sequence, position_ms
            )
            current = self._status(session)
            if current.state == "stopped":
                raise PlaybackDenied(current.reason or "播放授权已结束")
            if action == "play":
                self._record("ready", current)
            elif action == "resume":
                self._record("resumed", current)
            else:
                self._record("started" if snapshot.state == "ready" else "progress", current)
            return current

    @staticmethod
    def _decide(
        policies: tuple[_Policy, ...],
        context: PlaybackContext,
        action: Literal["play", "renew", "resume"],
        sequence: int,
        remaining: int,
    ) -> PlaybackDecision:
        """任一拒绝生效，允许的时长取最小值，策略异常按受控成员失败关闭。"""
        decision = PlaybackDecision(MAX_LEASE_SECONDS * 1000)
        if not policies:
            raise PlaybackDenied("播放策略已变更，请重新打开播放器")
        for policy in policies:
            try:
                authorize = policy.authorize
                if authorize is None:
                    raise PlaybackDenied("播放策略暂不可用，请稍后重试")
                result = authorize(PlaybackRequest(context, action, sequence, remaining, decision.duration_ms))
                if type(result.duration_ms) is not int:
                    raise ValueError("租约时长无效")
                reason = result.reason if isinstance(result.reason, str) else None
            except PlaybackDenied:
                raise
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.warning("本地播放策略调用失败，错误类型 %s", type(exc).__name__)
                raise PlaybackDenied("播放策略暂不可用，请稍后重试") from exc
            if result.duration_ms <= 0:
                raise PlaybackDenied(reason or "当前不可播放")
            if result.duration_ms <= decision.duration_ms:
                decision = PlaybackDecision(result.duration_ms, reason[:200] if reason else None)
        return decision


local_playback = LocalPlaybackControl()


def new_playback_id() -> str:
    """签发与已有认证并用的不可预测会话标识。"""
    return uuid4().hex
