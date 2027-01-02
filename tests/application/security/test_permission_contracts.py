"""
Lite 共用能力目录与订阅媒体类型权限合同的离线回归。
"""

from typing import get_args

import pytest
from pydantic import ValidationError

from app.domain.authorization import (
    AUTHORIZATION_SCOPES,
    DEFAULT_MEMBER_SCOPES,
    OPEN_MEDIA_SCOPES,
    AuthorizationScope,
    authorize_web_operation,
)
from app.schemas.authorization import ChannelAuthorizationData, ChannelMemberBatch, ChannelMemberUpdate, ChannelScope
from app.schemas.channel import AdmissionRule, ChannelSettingsView, InteractionScope


def test_lite_channel_schemas_share_the_supported_capability_catalog():
    """
    审批、批量操作和准入规则共用 Lite 能力目录，并保持已裁剪能力关闭。
    """
    assert ChannelScope.__value__ is AuthorizationScope
    assert InteractionScope.__value__ is AuthorizationScope
    assert get_args(AuthorizationScope.__value__) == AUTHORIZATION_SCOPES
    assert set(AUTHORIZATION_SCOPES) == {"search", "subscribe", "download", "library"}
    assert DEFAULT_MEMBER_SCOPES == OPEN_MEDIA_SCOPES == ("search", "subscribe", "download")
    assert ChannelMemberUpdate(status="approved").scopes == list(DEFAULT_MEMBER_SCOPES)
    assert ChannelMemberBatch.model_fields["scopes"].get_default(call_default_factory=True) == list(DEFAULT_MEMBER_SCOPES)
    assert ChannelAuthorizationData(members=[], channels=[]).scopes == list(AUTHORIZATION_SCOPES)
    assert ChannelSettingsView.model_fields["interaction_scopes"].default == AUTHORIZATION_SCOPES
    assert AdmissionRule(kind="private", scopes=AUTHORIZATION_SCOPES).scopes == AUTHORIZATION_SCOPES
    for unsupported in ("agent_chat", "schedule"):
        with pytest.raises(ValidationError):
            ChannelMemberUpdate(status="approved", scopes=[unsupported])
        with pytest.raises(ValidationError):
            AdmissionRule(kind="private", scopes=[unsupported])


@pytest.mark.parametrize("operation_id", ["subscription.add", "subscription.update"])
@pytest.mark.parametrize("media_type", [None, "unknown", ""])
def test_final_subscription_type_requires_every_permission_when_unknown(operation_id, media_type):
    """
    写入边界无法确定类型时不能绕过受限账号的电影、电视剧或音乐订阅限制。
    """
    restricted = {"subscribe": True, "features": {"subscribe.movie": False}}
    allowed, reason = authorize_web_operation(
        False, restricted, operation_id, media_type=media_type, final_media_type=True,
    )
    assert not allowed and "媒体类型未确定" in reason
    assert authorize_web_operation(
        False, {"subscribe": True}, operation_id, media_type=media_type, final_media_type=True,
    ) == (True, "")


def test_subscription_type_can_be_deferred_only_before_final_validation():
    """
    发现阶段可暂缺类型，显式未知类型和最终校验必须遵守细粒度订阅权限。
    """
    restricted = {"subscribe": True, "features": {"subscribe.movie": False}}
    assert authorize_web_operation(False, restricted, "subscription.add") == (True, "")
    assert not authorize_web_operation(False, restricted, "subscription.add", media_type="unknown")[0]
    assert not authorize_web_operation(False, restricted, "subscription.add", media_type="movie")[0]
    assert authorize_web_operation(False, restricted, "subscription.add", media_type="tv") == (True, "")
    assert authorize_web_operation(True, {}, "subscription.add", final_media_type=True) == (True, "")
