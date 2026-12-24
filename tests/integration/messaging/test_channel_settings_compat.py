"""
验证旧版渠道设置客户端省略新增字段时，不改变已保存的公共助手开关。
"""

import pytest

from app.application.messaging import channel as channel_platform
from app.application.messaging.channel import platform as channel_platform_module
from app.application.messaging.channel.settings import ChannelSettingsService
from app.schemas.channel import (
    ChannelConnection,
    ChannelSettings,
    InteractionPolicy,
    InteractionPolicyEdit,
    NotificationRoute,
)
from app.schemas.types import SystemConfigKey


class _SettingsConfig:
    """
    只实现渠道设置事务所需的最小配置端口。
    """

    def __init__(self, raw: dict):
        self.raw = raw
        self.published = []

    def get(self, key: SystemConfigKey):
        """
        返回渠道设置快照，旧通知配置视为尚未迁移。
        """
        if key == SystemConfigKey.ChannelSettings:
            return self.raw
        return None

    async def async_update_atomically(self, _key: SystemConfigKey, mutate):
        """
        执行一次条件写入并保存规范化后的快照。
        """
        result, serialized = mutate(self.raw)
        self.raw = serialized
        return result

    async def async_publish_committed_change(self, key: SystemConfigKey):
        """
        记录已提交配置的失效通知。
        """
        self.published.append(key)


@pytest.mark.asyncio
async def test_old_policy_edit_omitting_public_agent_keeps_saved_value(monkeypatch):
    """
    旧前端提交交互设置时省略 allow_public_agent，保持原开关并正常递增版本。
    """
    connection_id = "legacy-open"
    monkeypatch.setattr(channel_platform, "platform_catalog", lambda: {})
    monkeypatch.setattr(channel_platform_module, "platform_catalog", lambda: {})
    connection = ChannelConnection(
        id=connection_id, name="旧版开放连接", provider="compat-test", mode="standard",
        identity_namespace=connection_id, enabled=True, revision=1, provider_config={},
    )
    route = NotificationRoute(
        connection_id=connection_id, identity_namespace=connection_id,
        enabled=True, revision=1, message_types=(),
    )
    policy = InteractionPolicy(
        connection_id=connection_id, identity_namespace=connection_id,
        enabled=True, admission="open", allow_public_agent=True, revision=1,
    )
    config = _SettingsConfig(
        ChannelSettings(
            connections={connection_id: connection},
            notifications={connection_id: route},
            interactions={connection_id: policy},
        ).model_dump(mode="json")
    )
    service = ChannelSettingsService(config)

    edited = await service.edit_interaction(
        connection_id, InteractionPolicyEdit(enabled=True, expected_revision=1)
    )

    assert edited.allow_public_agent is True
    assert edited.revision == 2
    saved = config.raw["interactions"][connection_id]
    assert saved["allow_public_agent"] is True
    assert saved["revision"] == 2
