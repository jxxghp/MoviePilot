"""
通知渠道稳定身份与缓存同步契约。
"""

import pytest

from app.api.endpoints.notification import _normalize_configs, save_config
from app.modules.wechatclawbot.wechatclawbot import WechatClawBot
from app.runtime.cache import FileCache
from app.runtime.config import settings
from app.schemas.channel import ChannelConnectionInfo
from app.schemas.system import NotificationConf


def test_notification_config_normalizes_names_and_rejects_duplicates():
    """
    保存渠道配置前清理名称空白，并按不区分大小写的身份规则拒绝重名。
    """
    configs = [NotificationConf(name=" Alpha ", type="telegram")]
    assert _normalize_configs(configs)[0]["name"] == "Alpha"

    with pytest.raises(ValueError, match="重复"):
        _normalize_configs(
            [
                NotificationConf(name="Alpha", type="telegram"),
                NotificationConf(name=" alpha ", type="wechat"),
            ]
        )


def test_notification_channel_switches_keep_string_list_contract():
    """
    渠道场景开关仍按消息类型名称列表存储并参与匹配。
    """
    config = NotificationConf(
        name="Alpha",
        type="telegram",
        switchs=["资源下载"],
    )

    assert config.switchs == ["资源下载"]


def test_reconcile_cached_states_migrates_renamed_identity_and_cleans_removed(tmp_path, monkeypatch):
    """
    渠道改名时迁移对应会话缓存，并清理已删除渠道的缓存。
    """
    monkeypatch.setattr(settings, "CONFIG_DIR", str(tmp_path))
    legacy = FileCache(local_only=True)
    current = FileCache(base=settings.CACHE_PATH / "wechatclawbot", local_only=True)
    old_name = WechatClawBot._build_cache_key("旧名")
    removed_id = WechatClawBot._build_cache_key("removed-id")
    legacy.set(old_name, b"state")
    legacy.set(removed_id, b"stale")
    current.set(removed_id, b"removed-state")

    result = WechatClawBot.reconcile_cached_states(
        [
            {"id": "stable-id", "name": "旧名", "type": "wechatclawbot"},
            {"id": "removed-id", "name": "已删除", "type": "wechatclawbot"},
        ],
        [{"id": "stable-id", "name": "新名", "type": "wechatclawbot"}],
    )

    assert result["success"] is True
    assert current.get(WechatClawBot._build_cache_key("stable-id")) == b"state"
    assert not legacy.exists(old_name) and not current.exists(old_name)
    assert not legacy.exists(removed_id) and not current.exists(removed_id)


@pytest.mark.parametrize("identity", ["stable-id", "display-name"])
def test_cache_key_is_stable_for_same_identity(identity):
    """
    同一渠道身份始终生成相同缓存键，保证会话可重复定位。
    """
    assert WechatClawBot._build_cache_key(identity) == WechatClawBot._build_cache_key(identity)


@pytest.mark.asyncio
async def test_archiving_disabled_clawbot_clears_credentials_without_running_module(tmp_path, monkeypatch):
    """
    停用连接没有运行模块，移除时仍须清理稳定 ID 和旧名称下的登录缓存。
    """
    from app.startup.initializers.modules import _reconcile_channel_connections

    monkeypatch.setattr(settings, "CONFIG_DIR", str(tmp_path))
    legacy = FileCache(local_only=True)
    current = FileCache(base=settings.CACHE_PATH / "wechatclawbot", local_only=True)
    stable_key = WechatClawBot._build_cache_key("claw")
    legacy_key = WechatClawBot._build_cache_key("旧连接")
    current.set(stable_key, b"state")
    legacy.set(legacy_key, b"old-state")
    old = ChannelConnectionInfo(id="claw", identity_namespace="claw", name="旧连接", provider="wechatclawbot",
                                mode="standard", enabled=False, revision=1)
    await _reconcile_channel_connections((old,), ())
    assert not current.exists(stable_key)
    assert not legacy.exists(legacy_key)


@pytest.mark.asyncio
async def test_save_config_does_not_touch_cache_when_persistence_fails(monkeypatch):
    """
    配置持久化失败时不提前迁移或清理渠道会话缓存。
    """
    calls = {"reconcile": 0}

    class FakeConfig:
        """
        模拟通知配置读写结果，隔离真实系统配置存储。
        """
        def get(self, _key):
            """
            返回空的既有渠道配置。
            """
            return None

        async def async_update_atomically(self, _key, _change):
            """
            模拟数据库拒绝提交，验证缓存不会提前更新。
            """
            raise ValueError("写入失败")

    monkeypatch.setattr(
        "app.api.endpoints.notification.get_configured_system_config",
        lambda: FakeConfig(),
    )

    def fail_if_reconciled(_previous, _current):
        calls["reconcile"] += 1
        return {"success": True}

    monkeypatch.setattr(WechatClawBot, "reconcile_cached_states", fail_if_reconciled)
    response = await save_config([NotificationConf(name="Alpha", type="telegram")], None)

    assert response.success is False
    assert response.message.startswith("通知配置保存失败")
    assert calls["reconcile"] == 0


@pytest.mark.asyncio
async def test_save_config_saves_channels_without_loaded_clawbot_module(monkeypatch):
    """
    微信机器人模块尚未加载时仍可正常保存渠道配置。
    """
    calls = []

    class FakeConfig:
        """
        模拟通知配置读写结果，隔离真实系统配置存储。
        """
        def get(self, _key):
            """
            返回空的既有渠道配置。
            """
            return None

        async def async_update_atomically(self, _key, change):
            """
            保存此次原子迁移，把事务内结果返回给旧设置页。
            """
            result, config = change(None)
            calls.append(config)
            return result

        async def async_publish_committed_change(self, _key):
            """
            无活动模块时完成配置变更通知。
            """

    monkeypatch.setattr(
        "app.api.endpoints.notification.get_configured_system_config",
        lambda: FakeConfig(),
    )
    monkeypatch.setattr(
        WechatClawBot,
        "reconcile_cached_states",
        lambda _previous, _current: {"success": True},
    )

    response = await save_config([NotificationConf(name="TG", type="telegram")], None)

    assert response.success is True
    assert response.data["value"][0]["name"] == "TG"
    assert len(calls) == 1
