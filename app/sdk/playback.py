"""向已安装的可信插件开放受控播放准入、会话查询与停止能力。"""

from collections.abc import Callable, Iterable

from app.application.playbackcontrol import PlaybackContext, PlaybackDecision, PlaybackRequest, PlaybackSnapshot, local_playback

__all__ = ["PlaybackContext", "PlaybackDecision", "PlaybackRequest", "PlaybackSnapshot", "configure_policy",
           "suspend_policy", "list_active_sessions", "terminate_session"]


def configure_policy(owner: str, member_ids: Iterable[int],
                     authorize: Callable[[PlaybackRequest], PlaybackDecision]) -> None:
    """替换插件的受控成员及策略。空成员列表表示显式移除该策略。"""
    local_playback.configure(owner, frozenset(member_ids), authorize)


def suspend_policy(owner: str, authorize: Callable[[PlaybackRequest], PlaybackDecision]) -> None:
    """插件停止钩子暂停当前策略，保留成员保护直至重新注册。"""
    local_playback.suspend(owner, authorize)


def list_active_sessions(member_id: int | None = None) -> tuple[PlaybackSnapshot, ...]:
    """读取受控的活跃播放会话，可按认证成员主键筛选。"""
    return local_playback.active(member_id)


def terminate_session(session_id: str, reason: str) -> bool:
    """撤销指定会话，返回本次操作是否改变了会话状态。"""
    return local_playback.terminate(session_id, reason)
