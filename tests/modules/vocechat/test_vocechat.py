"""
验证VoceChat 通知客户端的消息请求与响应处理。
"""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.modules.vocechat import VoceChatModule
from app.modules.vocechat.vocechat import VoceChat


@pytest.mark.parametrize(
    ("userid", "endpoint"),
    [
        ("123", "send_to_user/123"),
        ("UID#123", "send_to_user/123"),
        ("GID#456", "send_to_group/456"),
    ],
)
def test_send_msg_normalizes_vocechat_target(userid: str, endpoint: str):
    """
    VoceChat 目标标识归一化到正确的用户或频道发送端点。
    """
    client = Mock()
    client.post_res.return_value = SimpleNamespace(status_code=200)
    vocechat = VoceChat(
        VOCECHAT_HOST="https://voce.example.com",
        VOCECHAT_API_KEY="test-key",
        VOCECHAT_CHANNEL_ID="456",
    )
    vocechat._client = client

    assert vocechat.send_msg(title="测试消息", userid=userid) is True
    assert client.post_res.call_args.args[0] == (
        f"https://voce.example.com/api/bot/{endpoint}"
    )


@pytest.mark.parametrize("userid", ["UID#", "GID#", "SID#123", "abc"])
def test_send_msg_rejects_invalid_vocechat_target(userid: str):
    """
    非法 VoceChat 目标在发起请求前被拒绝，避免误发消息。
    """
    client = Mock()
    vocechat = VoceChat(
        VOCECHAT_HOST="https://voce.example.com",
        VOCECHAT_API_KEY="test-key",
        VOCECHAT_CHANNEL_ID="456",
    )
    vocechat._client = client

    assert vocechat.send_msg(title="测试消息", userid=userid) is False
    client.post_res.assert_not_called()


@pytest.mark.parametrize(
    ("target", "content", "expected_userid", "endpoint"),
    [
        ({"gid": 2}, "搜索 测试影片", "GID#2", "send_to_group/2"),
        ({"gid": 2}, "1", "GID#2", "send_to_group/2"),
        ({"uid": 1}, "搜索 测试影片", "UID#7", "send_to_user/7"),
    ],
)
def test_message_parser_routes_reply_to_origin(
    target: dict, content: str, expected_userid: str, endpoint: str
):
    """
    频道搜索与序号交互回原频道，私聊回复发起用户。
    """
    module = VoceChatModule()
    vocechat = VoceChat(
        VOCECHAT_HOST="https://voce.example.com",
        VOCECHAT_API_KEY="test-key",
        VOCECHAT_CHANNEL_ID="2",
    )
    client = Mock()
    client.post_res.return_value = SimpleNamespace(status_code=200)
    vocechat._client = client
    body = json.dumps(
        {
            "detail": {"type": "normal", "content_type": "text/plain", "content": content},
            "from_uid": 7,
            "target": target,
        }
    )

    with patch.object(
        module,
        "get_config",
        return_value=SimpleNamespace(
            name="vocechat-test", config={"VOCECHAT_CHANNEL_ID": "2"}
        ),
    ), patch.object(module, "get_instance", return_value=vocechat):
        message = module.message_parser("vocechat-test", body, {}, {})

    assert message is not None
    assert message.userid == "UID#7"
    assert message.chat_id == expected_userid
    assert message.text == content
    assert vocechat.send_msg(title="搜索结果", userid=message.chat_id) is True
    assert client.post_res.call_args.args[0] == (
        f"https://voce.example.com/api/bot/{endpoint}"
    )


def test_group_rule_proof_requires_configured_callback_token():
    """
    VoceChat 群事件只有提供正确口令后才进入规则处理，并保留个人身份和群 ID。
    """
    from app.schemas.channel import InteractionPolicy
    from app.schemas.system import NotificationConf

    module = VoceChatModule()
    policy = InteractionPolicy(connection_id="voce", identity_namespace="voce", enabled=True, revision=3)
    config = NotificationConf(
        id="voce", name="voce", type="vocechat", interaction_policy=policy,
        config={"VOCECHAT_INBOUND_TOKEN": "fixture-token"},
    )
    body = json.dumps({
        "mid": 23, "from_uid": 7, "target": {"gid": 2},
        "detail": {"type": "normal", "content_type": "text/plain", "content": "搜索"},
    })
    with patch.object(module, "get_config", return_value=config), patch.object(module, "get_instance"):
        assert module.message_parser("voce", body, {}, {"channel_token": "incorrect"}) is None
        incoming = module.message_parser("voce", body, {}, {"channel_token": "fixture-token"})
        assert module.message_parser("voce", "invalid-json", {}, {"channel_token": "fixture-token"}) is None
    assert incoming is not None and incoming.message_id == 23
    proof = incoming._admission_proof
    assert (proof.connection_id, proof.revision, proof.sender, proof.conversation) == ("voce", 3, "UID#7", "2")
