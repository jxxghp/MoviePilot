"""验证租约单调时钟、成员绑定、终态及并发撤销。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response

from app.application.playbackcontrol import (
    LocalPlaybackControl,
    PlaybackContext,
    PlaybackDecision,
    PlaybackDenied,
    PlaybackRequest,
)


def test_session_expiration_and_binding():
    """取流只允许真实成员及版本，截止以后原会话不可续期。"""
    now = [10.0]
    control = LocalPlaybackControl(lambda: now[0])
    control.configure("limit", frozenset({7}), lambda _: PlaybackDecision(2000, "今日额度用完"))
    assert not control.controlled(8)
    assert control.open(PlaybackContext("id", 7, "item", "source", "影片", "video")).remaining_ms == 2000
    with pytest.raises(PlaybackDenied, match="会话已失效"):
        control.check_stream("id", 8, "item", "source")
    with pytest.raises(PlaybackDenied, match="不一致"):
        control.check_stream("id", 7, "item", "other")
    now[0] = 11.0
    assert control.update("id", 7, 1, 300, "renew").state == "playing"
    assert control.active(7)[0].position_ms == 300
    now[0] = 13.0
    with pytest.raises(PlaybackDenied, match="今日额度用完"):
        control.check_stream("id", 7, "item", "source")
    assert control.update("id", 7, 2, 400, "resume").state == "stopped"


def test_pause_resume_and_duplicate():
    """暂停拒绝取流，恢复重新授权，重复序号不会重复调用策略。"""
    seen = []

    def authorize(request: PlaybackRequest) -> PlaybackDecision:
        """记录被调用的控制操作。"""
        seen.append(request.action)
        return PlaybackDecision(1000)

    control = LocalPlaybackControl(lambda: 10.0)
    control.configure("limit", frozenset({7}), authorize)
    control.open(PlaybackContext("id", 7, "item", "source", "影片", "video"))
    assert control.update("id", 7, 1, 100, "pause").state == "paused"
    with pytest.raises(PlaybackDenied):
        control.check_stream("id", 7, "item", "source")
    assert control.update("id", 7, 2, 200, "resume").state == "playing"
    assert control.update("id", 7, 2, 999, "renew").position_ms == 200
    assert seen == ["play", "resume"]


def test_policy_composition_and_suspend():
    """最短租约生效，暂停插件期间保留成员限制。"""
    control = LocalPlaybackControl(lambda: 10.0)

    def upstream(request: PlaybackRequest) -> PlaybackDecision:
        """以短于宿主的时长授权。"""
        return PlaybackDecision(min(1000, request.limit_ms))

    control.configure("first", frozenset({7}), upstream)
    control.configure("second", frozenset({7}), lambda _: PlaybackDecision(500))
    assert control.open(PlaybackContext("a", 7, "item", "source", "影片", "video")).remaining_ms == 500
    control.suspend("first", upstream)
    assert control.controlled(7)
    assert control.status("a", 7).state == "stopped"
    with pytest.raises(PlaybackDenied, match="暂不可用"):
        control.open(PlaybackContext("b", 7, "item", "source", "影片", "video"))


def test_terminate_during_renewal():
    """插件回调进行中仍可撤销，迟到的结果无法复活会话。"""
    entered, release = Event(), Event()

    def authorize(request: PlaybackRequest) -> PlaybackDecision:
        """让续期与终止操作交错。"""
        if request.action == "renew":
            entered.set()
            assert release.wait(2)
        return PlaybackDecision(500)

    control = LocalPlaybackControl(lambda: 10.0)
    control.configure("limit", frozenset({7}), authorize)
    control.open(PlaybackContext("id", 7, "item", "source", "影片", "video"))
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(control.update, "id", 7, 1, 100, "renew")
        try:
            assert entered.wait(2)
            assert control.terminate("id", "管理员已停止")
            assert not control.terminate("id", "另一条原因")
        finally:
            release.set()
        result = pending.result(timeout=2)
    assert (result.state, result.reason) == ("stopped", "管理员已停止")


def test_renewal_refusal_is_terminal():
    """续期拒绝后，旧租约即刻失效。"""
    control = LocalPlaybackControl(lambda: 8.0)
    control.configure("limit", frozenset({7}), lambda request: (
        PlaybackDecision(1000) if request.action == "play" else PlaybackDecision(0, "时段结束")
    ))
    control.open(PlaybackContext("id", 7, "item", "source", "影片", "video"))
    assert control.update("id", 7, 1, 20, "renew").reason == "时段结束"
    with pytest.raises(PlaybackDenied, match="时段结束"):
        control.check_stream("id", 7, "item", "source")


def test_sdk_lifecycle_cursor_and_member_isolation(monkeypatch):
    """SDK 仅记录一次已接受的状态变更，重复指令及其他成员不会污染增量游标。"""
    from app.sdk import playback

    now = [2.0]
    control = LocalPlaybackControl(lambda: now[0])
    monkeypatch.setattr(playback, "local_playback", control)
    playback.configure_policy("example", [2, 3], lambda _: PlaybackDecision(1000))
    control.open(PlaybackContext("session", 2, "item", "v", "电影", "video"))
    control.open(PlaybackContext("another", 3, "item", "v", "电影", "video"))
    for seq, action in enumerate(("renew", "renew", "pause", "resume"), 1):
        control.update("session", 2, seq, 300 * seq, action)
        control.update("session", 2, seq, 900 * seq, action)
    events = playback.playback_events(member_id=2)
    assert [event.action for event in events] == ["ready", "started", "progress", "paused", "resumed"]
    assert events[-1].snapshot.position_ms == 1200
    now[0] += 2
    assert [event.action for event in playback.playback_events(events[-1].cursor, 2)] == ["stopped"]
    assert playback.list_active_sessions() == ()


def test_admin_sdk_preserves_published_dependency_identity():
    """
    已发布的插件导入路径与 FastAPI 实际依赖对象保持一致。
    """
    from app.sdk import playback_admin
    from app.sdk.playback_admin import access

    assert playback_admin.PlaybackAdmin is access.PlaybackAdmin
    assert playback_admin.require_playback_admin is access.require_playback_admin
    with pytest.raises(AttributeError):
        getattr(playback_admin, "unknown_policy")


@pytest.mark.asyncio
@pytest.mark.parametrize(("superuser", "authorization_id"), [(False, None), (True, "delegated")])
async def test_admin_sdk_denies_member_and_delegate_before_listing(superuser, authorization_id):
    """普通用户和代理凭据无法枚举家庭成员，即便代理的授权方是管理员。"""
    from app.sdk import playback_admin

    actor = SimpleNamespace(id=1, is_superuser=superuser, authorization_id=authorization_id)
    service = SimpleNamespace(list=AsyncMock())
    with pytest.raises(HTTPException) as denied:
        await playback_admin.require_playback_admin(Response(), actor, service)
    assert denied.value.status_code == 403
    service.list.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_sdk_exposes_only_active_local_members_without_caching():
    """管理员仅获得有效的本地普通成员标识和名称，响应禁止缓存。"""
    from app.sdk import playback_admin

    actor = SimpleNamespace(id=1, name="管理员", account_type="local", is_active=True, is_superuser=True)
    users = [
        actor,
        SimpleNamespace(id=2, name="家庭成员", account_type="local", is_active=True, is_superuser=False),
        SimpleNamespace(id=3, name="停用成员", account_type="local", is_active=False, is_superuser=False),
        SimpleNamespace(id=4, name="外部成员", account_type="external", is_active=True, is_superuser=False),
    ]
    service = SimpleNamespace(list=AsyncMock(return_value=users))
    response = Response()
    result = await playback_admin.require_playback_admin(response, actor, service)
    assert result == playback_admin.PlaybackAdmin(1, {2: "家庭成员"})
    assert response.headers["Cache-Control"] == "private, no-store"


def test_sdk_revocation_and_policy_suspension(monkeypatch):
    """单次停止只影响指定会话，旧实例的卸载不能暂停新实例接手的策略。"""
    from app.sdk import playback

    control = LocalPlaybackControl(lambda: 10.0)
    monkeypatch.setattr(playback, "local_playback", control)

    def authorize(request: PlaybackRequest) -> PlaybackDecision:
        """对受控成员发放短期授权。"""
        return PlaybackDecision(min(request.limit_ms, 1000))

    playback.configure_policy("family", [2, 3], authorize)
    control.open(PlaybackContext("a", 2, "item", "v", "电影", "video"))
    control.open(PlaybackContext("b", 3, "item", "v", "电影", "video"))
    playback.configure_policy("family", [2, 3], authorize, changed=[2])
    assert playback.list_active_sessions(2) == ()
    playback.suspend_policy("family", lambda _: PlaybackDecision(0))
    assert len(playback.list_active_sessions(3)) == 1
    assert playback.terminate_session("b", "管理员停止")
    assert not playback.terminate_session("b", "重复停止")
    assert control.status("b", 3).reason == "管理员停止"
    playback.suspend_policy("family", authorize)
    with pytest.raises(PlaybackDenied, match="暂不可用"):
        control.open(PlaybackContext("c", 2, "item", "v", "电影", "video"))
