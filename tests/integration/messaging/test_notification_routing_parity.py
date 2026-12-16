"""
验证通知渠道同步与异步路由的一致性。
"""

import asyncio
from types import SimpleNamespace
from typing import Optional, Union
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.messaging.message import MessageQueueClient, MessageQueueManager
from app.application.security.user import OwnerNotificationSettings
from app.chain._messaging import MessageProcessingMixin, NotificationMixin
from app.modules.apppush import AppPushModule
from app.modules.discord import DiscordModule
from app.modules.slack import SlackModule
from app.modules.telegram.module import TelegramModule
from app.modules.wechat import WechatModule
from app.schemas.channel import NotificationRule
from app.schemas.message import Message
from app.schemas.system import NotificationConf
from app.schemas.types import MessageType, NotificationChannel


class _NotificationSettingsRepository:
    """
    记录同步和异步通知设置查询，并返回同一份测试快照。
    """

    def __init__(
        self,
        settings: dict[str, Optional[dict[str, object]]],
        *,
        failure: Optional[str] = None,
        owners: Optional[dict[str, OwnerNotificationSettings]] = None,
    ) -> None:
        """
        保存用户名设置、订阅归属快照及两种查询调用记录。
        """
        self.settings = settings
        self.failure = failure
        self.owners = owners or {}
        self.sync_calls: list[str] = []
        self.async_calls: list[str] = []

    def get_notification_settings(
        self, username: str
    ) -> Optional[dict[str, object]]:
        """
        同步返回指定用户的通知设置。
        """
        self.sync_calls.append(username)
        if username == self.failure:
            raise RuntimeError(f"无法读取 {username} 的通知设置")
        return self.settings.get(username)

    async def async_get_notification_settings(
        self, username: str
    ) -> Optional[dict[str, object]]:
        """
        异步返回指定用户的通知设置。
        """
        self.async_calls.append(username)
        if username == self.failure:
            raise RuntimeError(f"无法读取 {username} 的通知设置")
        return self.settings.get(username)

    def get_notification_broadcast_targets(self) -> dict[str, tuple[str, ...]]:
        """
        只为需要逐账号投递的 AppPush 提供测试用户身份，不读取真实数据库。
        """
        owners = tuple(
            str(settings["apppush"])
            for settings in self.settings.values()
            if settings and settings.get("apppush")
        )
        return {"apppush": owners} if owners else {}

    async def async_get_notification_broadcast_targets(self) -> dict[str, tuple[str, ...]]:
        """
        异步查询使用相同的测试账号集合。
        """
        return self.get_notification_broadcast_targets()

    def get_owner_notification_settings(self, owner_identity: str) -> Optional[OwnerNotificationSettings]:
        """
        按订阅归属返回测试账号快照。

        :param owner_identity: 测试账号的稳定身份
        :return: 已配置的账号快照；归属失效时返回 None
        """
        return self.owners.get(owner_identity)

    async def async_get_owner_notification_settings(self, owner_identity: str) -> Optional[OwnerNotificationSettings]:
        """
        异步返回同一份测试账号快照。

        :param owner_identity: 测试账号的稳定身份
        :return: 已配置的账号快照；归属失效时返回 None
        """
        return self.get_owner_notification_settings(owner_identity)


class _NotificationHarness(MessageProcessingMixin, NotificationMixin):
    """
    提供通知 mixin 所需的最小可观测同步和异步边界。
    """

    def __init__(self, repository: _NotificationSettingsRepository) -> None:
        """
        注入用户设置仓库及可断言的历史、事件和队列替身。
        """
        self.user_repository = repository
        self.runtime_config = SimpleNamespace(superuser="admin")
        self.messageoper = SimpleNamespace(
            add=Mock(),
            async_add=AsyncMock(),
            exists_by_source=Mock(return_value=False),
        )
        self.eventmanager = SimpleNamespace(
            send_event=Mock(),
            async_send_event=AsyncMock(),
        )
        self.messagequeue = SimpleNamespace(
            send_message=Mock(),
            async_send_message=AsyncMock(),
        )


def _delivery_snapshot(mock: Union[Mock, AsyncMock]) -> list[tuple[dict, bool]]:
    """
    把队列调用投影为与同步方式无关的消息和立即投递标志。
    """
    return [
        (
            call.kwargs["message"].model_dump(mode="json"),
            bool(call.kwargs.get("immediately", False)),
        )
        for call in mock.call_args_list
    ]


def _event_snapshot(mock: Union[Mock, AsyncMock]) -> list[dict]:
    """
    返回通知事件调用中的稳定数据载荷。
    """
    return [call.kwargs["data"] for call in mock.call_args_list]


@pytest.mark.parametrize(
    ("action", "settings", "expected_users", "expected_targets"),
    [
        (
            "user,all",
            {"alice": {"telegram": "1001"}},
            ["alice"],
            [{"telegram": "1001"}, None],
        ),
        (
            "user,admin",
            {"alice": None, "admin": {"telegram": "9001"}},
            ["alice", "admin"],
            [{"telegram": "9001"}],
        ),
        (
            "admin,user",
            {"alice": None, "admin": {"telegram": "9001"}},
            ["admin", "alice"],
            [{"telegram": "9001"}],
        ),
    ],
)
def test_notification_routing_sync_async_parity(
    monkeypatch,
    action: str,
    settings: dict[str, Optional[dict[str, object]]],
    expected_users: list[str],
    expected_targets: list[Optional[dict[str, object]]],
) -> None:
    """
    同步与异步入口应共享用户路由、管理员回退和原消息投递决策。
    """
    monkeypatch.setattr(
        "app.chain._messaging.get_notification_switch",
        lambda _mtype: action,
    )
    sync_repository = _NotificationSettingsRepository(settings)
    async_repository = _NotificationSettingsRepository(settings)
    sync_chain = _NotificationHarness(sync_repository)
    async_chain = _NotificationHarness(async_repository)
    message = Message(
        mtype=MessageType.Download,
        title="下载完成",
        text="影片已加入下载器",
        username="alice",
    )

    sync_chain.post_message(message.model_copy(deep=True))
    asyncio.run(async_chain.async_post_message(message.model_copy(deep=True)))

    sync_deliveries = _delivery_snapshot(sync_chain.messagequeue.send_message)
    async_deliveries = _delivery_snapshot(
        async_chain.messagequeue.async_send_message
    )
    assert sync_repository.sync_calls == expected_users
    assert async_repository.async_calls == expected_users
    assert [item[0]["targets"] for item in sync_deliveries] == expected_targets
    assert sync_deliveries == async_deliveries
    assert _event_snapshot(sync_chain.eventmanager.send_event) == _event_snapshot(
        async_chain.eventmanager.async_send_event
    )
    assert sync_chain.messageoper.add.call_count == 1
    assert async_chain.messageoper.async_add.await_count == 1


@pytest.mark.parametrize(
    ("owner", "targets", "expected"),
    [
        ("", None, []),
        ("deleted-identity", None, []),
        ("original-identity", {"telegram": "confirmed-destination"}, [{"telegram": "confirmed-destination"}]),
    ],
)
def test_subscription_notification_routes_by_confirmed_owner(monkeypatch, owner, targets, expected):
    """
    缺失、停用或同名重建的账号不能按旧用户名接收个人通知。
    """
    monkeypatch.setattr("app.chain._messaging.get_notification_switch", lambda _mtype: "user")
    repository = _NotificationSettingsRepository({"reused-name": {"telegram": "other-destination"}})
    settings = OwnerNotificationSettings(username="reused-name", targets=targets) if targets else None
    sync_lookup = Mock(return_value=settings)
    async_lookup = AsyncMock(return_value=settings)
    monkeypatch.setattr(repository, "get_owner_notification_settings", sync_lookup)
    monkeypatch.setattr(repository, "async_get_owner_notification_settings", async_lookup)
    chain = _NotificationHarness(repository)
    message = Message(
        mtype=MessageType.Subscribe, title="订阅完成", username="reused-name", subscription_owner_identity=owner,
    )

    chain.post_message(message.model_copy(deep=True))
    asyncio.run(chain.async_post_message(message.model_copy(deep=True)))

    assert not repository.sync_calls
    assert not repository.async_calls
    assert [delivery[0]["targets"] for delivery in _delivery_snapshot(chain.messagequeue.send_message)] == expected
    assert [delivery[0]["targets"] for delivery in _delivery_snapshot(chain.messagequeue.async_send_message)] == expected
    if owner:
        sync_lookup.assert_called_once_with(owner)
        async_lookup.assert_awaited_once_with(owner)
    else:
        sync_lookup.assert_not_called()
        async_lookup.assert_not_awaited()


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("action", ["user,admin", "admin,user"])
@pytest.mark.parametrize(
    ("owner_name", "operator", "wechat_binding", "admin_recipient", "expected_recipients"),
    [
        ("admin", "cmk", "admin-chat", "admin-chat", ["admin-chat"]),
        ("admin", "cmk", "admin-chat", "admin-other", ["admin-chat", "admin-other"]),
        ("admin", "cmk", None, "admin-default", ["admin-default"]),
        ("cmk", "admin", "cmk-chat", "admin-chat", ["cmk-chat", "admin-chat"]),
    ],
)
def test_configured_admin_owner_skips_duplicate_admin_route(
    monkeypatch,
    mode: str,
    action: str,
    owner_name: str,
    operator: str,
    wechat_binding: str | None,
    admin_recipient: str,
    expected_recipients: list[str],
) -> None:
    """
    以归属账号合并两种受众，企业微信保留个人规则和管理员默认目标。

    :param mode: 同步或异步通知入口
    :param action: 全局个人和管理员范围的顺序
    :param owner_name: 已确认的订阅归属账号
    :param operator: 本次操作的用户名
    :param wechat_binding: 归属账号的企业微信绑定，空值使用管理员默认规则
    :param admin_recipient: 管理员范围中规则配置的企业微信接收人
    :param expected_recipients: 个人范围在前时实际投递的企业微信接收人
    """
    monkeypatch.setattr("app.chain._messaging.get_notification_switch", lambda _mtype: action)
    owner_identity = f"{owner_name}-identity"
    owner_targets = {"apppush": owner_identity, "webpush": owner_identity}
    if wechat_binding:
        owner_targets["wechat_userid"] = wechat_binding
    repository = _NotificationSettingsRepository(
        {"admin": {"wechat_userid": "admin-chat"}},
        owners={owner_identity: OwnerNotificationSettings(username=owner_name, targets=owner_targets)},
    )
    chain = _NotificationHarness(repository)
    message = Message(
        mtype=MessageType.Subscribe,
        title="已添加订阅",
        username=operator,
        subscription_owner_identity=owner_identity,
    )

    if mode == "sync":
        chain.post_message(message)
        deliveries = chain.messagequeue.send_message
    else:
        asyncio.run(chain.async_post_message(message))
        deliveries = chain.messagequeue.async_send_message

    module = WechatModule()
    event_types = (MessageType.Subscribe.value,)
    conf = NotificationConf(
        id="wechat-test", name="wechat-test", type="wechat", enabled=True,
        notification_rules=(
            NotificationRule(kind="bound", audiences=("user",), message_types=event_types),
            NotificationRule(
                kind="user", target=admin_recipient, audiences=("admin",), message_types=event_types,
                fallback_only=wechat_binding is None,
            ),
        ),
    )
    client = Mock()
    module._configs = {conf.name: conf}
    monkeypatch.setattr(module, "get_configs", lambda: {conf.name: conf})
    monkeypatch.setattr(module, "get_instance", lambda _name: client)

    sent = [call.kwargs["message"] for call in deliveries.call_args_list]
    admin_owner = owner_name == "admin"
    assert len(sent) == (1 if admin_owner else 2)
    assert all(item.notification_includes_user == admin_owner for item in sent)
    for routed in sent:
        module.post_message(routed)
    expected = expected_recipients if admin_owner or action == "user,admin" else list(reversed(expected_recipients))
    assert [call.kwargs["userid"] for call in client.send_msg.call_args_list] == expected


@pytest.mark.parametrize("mode", ["sync", "async", "strict"])
@pytest.mark.parametrize("mtype", [MessageType.Download, MessageType.Organize, MessageType.Subscribe])
@pytest.mark.parametrize(
    ("action", "expected_owners"),
    [
        ("all", ["a" * 32, "b" * 32]),
        ("user", ["a" * 32]),
        ("admin", ["b" * 32]),
        ("user,admin", ["a" * 32, "b" * 32]),
        ("user,all", ["a" * 32, "b" * 32]),
    ],
)
def test_apppush_receives_business_notifications_through_real_routing(
    monkeypatch, mode: str, mtype: MessageType, action: str, expected_owners: list[str],
) -> None:
    """
    业务消息经同步、异步和持久事件入口到达真实渠道，所有用户范围逐账号去重投递。
    """
    monkeypatch.setattr("app.chain._messaging.get_notification_switch", lambda _mtype: action)
    repository = _NotificationSettingsRepository({
        "alice": {"apppush": "a" * 32},
        "admin": {"apppush": "b" * 32},
    })
    chain = _NotificationHarness(repository)
    conf = NotificationConf(name="App", type="apppush", enabled=True, switchs=[mtype.value])
    module = AppPushModule.__new__(AppPushModule)
    module._channel = NotificationChannel.AppPush
    module._configs = {conf.name: conf}
    monkeypatch.setattr(module, "get_configs", lambda: {conf.name: conf})
    requests = Mock(return_value={"total": 1, "accepted": 1})
    monkeypatch.setattr(module, "_request", requests)

    def deliver(_method: str, *, message: Message, **_kwargs: object) -> None:
        """
        仅在最终中转 HTTP 边界使用替身，保留链路和渠道的真实筛选。
        """
        module.post_message(message)

    chain.messagequeue.send_message.side_effect = deliver
    chain.messagequeue.async_send_message.side_effect = deliver
    chain.run_module_strict = Mock(side_effect=deliver)
    message = Message(mtype=mtype, title="业务通知", username="alice", save_history=False)
    if mode == "async":
        asyncio.run(chain.async_post_message(message))
    elif mode == "strict":
        chain.post_message_strict(message, event_key="download.added.notification:test")
    else:
        chain.post_message(message)

    assert [call.args[3]["owner"] for call in requests.call_args_list] == expected_owners
    assert all(call.args[2] == "messages" for call in requests.call_args_list)
    assert message.targets is None
    assert message.notification_route_scope is None


@pytest.mark.parametrize("mode", ["sync", "async", "strict"])
def test_all_dispatch_paths_preserve_each_target_of_partial_delivery(monkeypatch, mode):
    """
    普通队列和严格派发都保留成功账号与部分失败账号，严格路径报告未完全投递。
    """
    alice, bob = "a" * 32, "b" * 32
    monkeypatch.setattr("app.chain._messaging.get_notification_switch", lambda _mtype: "all")
    chain = _NotificationHarness(_NotificationSettingsRepository({
        "alice": {"apppush": alice}, "bob": {"apppush": bob},
    }))
    module = AppPushModule()
    module._channel = NotificationChannel.AppPush
    config = NotificationConf(id="app", name="app", type="apppush", enabled=True,
                              switchs=[MessageType.Download.value])
    monkeypatch.setattr(module, "get_configs", lambda: {config.name: config})
    monkeypatch.setattr(module, "get_config", lambda _: config)
    submit = Mock(side_effect=[{"total": 1, "accepted": 1}, {"total": 2, "accepted": 1}])
    monkeypatch.setattr(module, "_request", submit)
    outcomes = []

    def dispatch(_method, *, message, **_kwargs):
        """
        从真实队列发送边界或严格入口进入宿主适配器。
        """
        module.post_message(message)
        outcomes.extend((result.target_id, result.status) for result in message.collect_delivery_results())

    queue = object.__new__(MessageQueueManager)
    queue.schedule_periods = []
    chain.messagequeue = MessageQueueClient(queue, dispatch)
    chain.run_module_strict = dispatch
    message = Message(channel=NotificationChannel.AppPush, mtype=MessageType.Download, text="仅正文", save_history=False)
    if mode == "strict":
        with pytest.raises(RuntimeError, match="部分通知投递尚未确认"):
            chain.post_message_strict(message, event_key="download:fixture")
    elif mode == "async":
        asyncio.run(chain.async_post_message(message))
    else:
        chain.post_message(message)

    assert [call.args[3]["owner"] for call in submit.call_args_list] == [alice, bob]
    assert outcomes == [(alice, "confirmed"), (bob, "unknown")]


@pytest.mark.parametrize(
    ("module_type", "channel"),
    [
        (TelegramModule, NotificationChannel.Telegram),
        (SlackModule, NotificationChannel.Slack),
        (DiscordModule, NotificationChannel.Discord),
        (WechatModule, NotificationChannel.Wechat),
    ],
)
def test_all_user_apppush_targets_preserve_other_channel_defaults(monkeypatch, module_type, channel) -> None:
    """
    补齐 AppPush 账号后，其他渠道仍只发送一次默认通知，不误判为缺少个人绑定。
    """
    monkeypatch.setattr("app.chain._messaging.get_notification_switch", lambda _mtype: "all")
    chain = _NotificationHarness(_NotificationSettingsRepository({"admin": {"apppush": "a" * 32}}))
    chain.post_message(Message(mtype=MessageType.Download, title="下载完成"))
    message = chain.messagequeue.send_message.call_args.kwargs["message"]
    from app.application.messaging.channel import platform_for_channel
    conf = NotificationConf(name="channel", type=platform_for_channel(channel.value).provider, enabled=True, switchs=["资源下载"])
    module = module_type.__new__(module_type)
    module._channel = channel
    module._configs = {conf.name: conf}
    client = Mock()
    module._instances = {conf.name: client}
    monkeypatch.setattr(module, "get_configs", lambda: {conf.name: conf})
    monkeypatch.setattr(module, "get_instance", lambda _name: client)

    assert module.get_notification_targets(message) is None
    module.post_message(message)
    client.send_msg.assert_called_once()
    assert client.send_msg.call_args.kwargs["userid"] is None


def test_notification_routing_lookup_failure_sync_async_parity(monkeypatch) -> None:
    """
    用户设置查询失败时两种入口都应传播错误且不得产生错误路由投递。
    """
    monkeypatch.setattr(
        "app.chain._messaging.get_notification_switch",
        lambda _mtype: "user",
    )
    sync_chain = _NotificationHarness(
        _NotificationSettingsRepository({}, failure="alice")
    )
    async_chain = _NotificationHarness(
        _NotificationSettingsRepository({}, failure="alice")
    )
    message = Message(
        mtype=MessageType.Download,
        title="下载完成",
        username="alice",
    )

    with pytest.raises(RuntimeError, match="无法读取 alice"):
        sync_chain.post_message(message.model_copy(deep=True))
    with pytest.raises(RuntimeError, match="无法读取 alice"):
        asyncio.run(async_chain.async_post_message(message.model_copy(deep=True)))

    sync_chain.eventmanager.send_event.assert_not_called()
    async_chain.eventmanager.async_send_event.assert_not_awaited()
    sync_chain.messagequeue.send_message.assert_not_called()
    async_chain.messagequeue.async_send_message.assert_not_awaited()
    assert sync_chain.messageoper.add.call_count == 1
    assert async_chain.messageoper.async_add.await_count == 1


def test_untyped_notification_defaults_to_admin_sync_async(monkeypatch) -> None:
    """
    未设置消息类型的通知应同步、异步都只查询管理员并按其设置投递。
    """
    monkeypatch.setattr(
        "app.chain._messaging.get_notification_switch",
        lambda _mtype: None,
    )
    settings = {"admin": {"wechat_userid": "admin-1"}}
    sync_repository = _NotificationSettingsRepository(settings)
    async_repository = _NotificationSettingsRepository(settings)
    sync_chain = _NotificationHarness(sync_repository)
    async_chain = _NotificationHarness(async_repository)
    message = Message(title="工作流结果", text="执行完成")

    sync_chain.post_message(message.model_copy(deep=True))
    asyncio.run(async_chain.async_post_message(message.model_copy(deep=True)))

    assert sync_repository.sync_calls == ["admin"]
    assert async_repository.async_calls == ["admin"]
    expected_targets = [{"wechat_userid": "admin-1"}]
    assert [
        item[0]["targets"]
        for item in _delivery_snapshot(sync_chain.messagequeue.send_message)
    ] == expected_targets
    assert [
        item[0]["targets"]
        for item in _delivery_snapshot(async_chain.messagequeue.async_send_message)
    ] == expected_targets


def test_user_route_without_username_falls_back_to_admin(monkeypatch) -> None:
    """
    用户范围通知缺少责任人时应回退管理员，不得恢复为全体广播。
    """
    monkeypatch.setattr(
        "app.chain._messaging.get_notification_switch",
        lambda _mtype: "user,all",
    )
    repository = _NotificationSettingsRepository(
        {"admin": {"telegram_userid": "admin-1"}}
    )
    chain = _NotificationHarness(repository)

    chain.post_message(Message(mtype=MessageType.Download, title="下载完成"))

    assert repository.sync_calls == ["admin"]
    deliveries = _delivery_snapshot(chain.messagequeue.send_message)
    assert [item[0]["targets"] for item in deliveries] == [
        {"telegram_userid": "admin-1"}
    ]
    assert [item[1] for item in deliveries] == [False]


def test_user_route_without_channel_binding_does_not_send(monkeypatch) -> None:
    """
    已识别操作用户但没有渠道绑定时，仅操作用户范围不得产生投递。
    """
    monkeypatch.setattr(
        "app.chain._messaging.get_notification_switch",
        lambda _mtype: "user",
    )
    repository = _NotificationSettingsRepository({"alice": {}})
    chain = _NotificationHarness(repository)

    chain.post_message(
        Message(mtype=MessageType.Download, title="下载完成", username="alice")
    )

    assert repository.sync_calls == ["alice"]
    chain.messagequeue.send_message.assert_not_called()
    chain.eventmanager.send_event.assert_not_called()


def test_admin_route_keeps_default_target_scope_when_personal_binding_is_empty(
    monkeypatch,
) -> None:
    """
    管理员没有个人绑定时仍产出管理员范围消息，交由渠道使用默认目标。
    """
    monkeypatch.setattr(
        "app.chain._messaging.get_notification_switch",
        lambda _mtype: "admin",
    )
    repository = _NotificationSettingsRepository({"admin": {}})
    chain = _NotificationHarness(repository)

    chain.post_message(Message(mtype=MessageType.Download, title="下载完成"))

    delivery = chain.messagequeue.send_message.call_args.kwargs["message"]
    assert delivery.targets == {}
    assert delivery.notification_route_scope == "admin"


def test_notification_channel_default_is_only_an_admin_target() -> None:
    """
    渠道默认 ID 只允许管理员范围使用，用户范围必须有个人绑定。
    """
    module = TelegramModule()
    config = NotificationConf(
        name="telegram-test",
        type="telegram",
        enabled=True,
        switchs=[MessageType.Download.value],
        config={"TELEGRAM_CHAT_ID": "admin-default"},
    )
    module._configs = {config.name: config}
    client = Mock()
    module.get_configs = Mock(return_value={config.name: config})
    module.get_instance = Mock(return_value=client)

    admin_message = Message(mtype=MessageType.Download, title="管理员通知")
    admin_message.set_notification_route_scope("admin")
    user_message = Message(mtype=MessageType.Download, title="用户通知", targets={})
    user_message.set_notification_route_scope("user")
    bound_user_message = Message(
        mtype=MessageType.Download,
        targets={"telegram_userid": "user-id"},
    )
    bound_user_message.set_notification_route_scope("user")

    assert module.check_message(admin_message, config.name)
    assert not module.check_message(user_message, config.name)
    assert module.check_message(bound_user_message, config.name)

    module.post_message(admin_message)
    client.send_msg.assert_called_once()
    assert client.send_msg.call_args.kwargs["userid"] is None

    client.reset_mock()
    module.post_message(user_message)
    client.send_msg.assert_not_called()

    module.post_medias_message(bound_user_message, [])
    assert client.send_medias_msg.call_args.kwargs["userid"] == "user-id"


def test_scoped_notification_still_honors_channel_switch() -> None:
    """
    隔离路由只改变目标解析，不应绕过渠道消息类型开关。
    """
    module = TelegramModule()
    config = NotificationConf(
        name="telegram-test",
        type="telegram",
        enabled=True,
        switchs=[],
        config={"TELEGRAM_CHAT_ID": "admin-default"},
    )
    module._configs = {config.name: config}

    admin_message = Message(mtype=MessageType.Download, title="管理员通知")
    admin_message.set_notification_route_scope("admin")
    user_message = Message(
        mtype=MessageType.Download,
        title="用户通知",
        targets={"telegram_userid": "user-id"},
    )
    user_message.set_notification_route_scope("user")

    assert not module.check_message(admin_message, config.name)
    assert not module.check_message(user_message, config.name)


def test_wechat_rejects_untyped_broadcast_without_explicit_targets(monkeypatch) -> None:
    """
    企业微信渠道不得把无类型且无目标的消息交给客户端默认广播。
    """
    module = WechatModule()
    config = NotificationConf(name="wechat-test", type="wechat", enabled=True)
    module._configs = {config.name: config}
    client = Mock()
    monkeypatch.setattr(module, "get_configs", lambda: {config.name: config})
    monkeypatch.setattr(module, "get_instance", lambda _name: client)

    module.post_message(
        Message(source=config.name, title="工作流结果", text="执行完成")
    )
    client.send_msg.assert_not_called()

    module.post_message(
        Message(
            source=config.name,
            title="工作流结果",
            text="执行完成",
            targets={"wechat_userid": "admin-1"},
        )
    )
    client.send_msg.assert_called_once()
    assert client.send_msg.call_args.kwargs["userid"] == "admin-1"


@pytest.mark.parametrize("username", [None, "missing-user"])
@pytest.mark.parametrize("action,policy,expected", [
    ("user", "skip", []), ("user", "admin", [{"telegram_userid": "admin-1"}]),
    ("user,admin", "skip", [{"telegram_userid": "admin-1"}]),
    ("admin,user", "skip", [{"telegram_userid": "admin-1"}]),
])
def test_missing_operation_user_policy_sync_async_parity(monkeypatch, username, action, policy, expected):
    """
    显式跳过只影响缺失操作用户的个人分支，同步和异步都保留明确选择的管理员通知。
    """
    monkeypatch.setattr("app.chain._messaging.get_notification_switch", lambda _mtype: action)
    monkeypatch.setattr("app.chain._messaging.get_notification_missing_user_policy", lambda _mtype: policy)
    repositories = [_NotificationSettingsRepository({"admin": {"telegram_userid": "admin-1"}}) for _ in range(2)]
    sync, asynchronous = [_NotificationHarness(repository) for repository in repositories]
    message = Message(mtype=MessageType.Download, title="完成", username=username)
    sync.post_message(message.model_copy(deep=True))
    asyncio.run(asynchronous.async_post_message(message.model_copy(deep=True)))
    sync_results = _delivery_snapshot(sync.messagequeue.send_message)
    async_results = _delivery_snapshot(asynchronous.messagequeue.async_send_message)
    assert [item[0]["targets"] for item in sync_results] == expected
    assert sync_results == async_results
    assert repositories[0].sync_calls == repositories[1].async_calls


@pytest.mark.parametrize("policy", ["skip", "admin"])
def test_missing_user_policy_does_not_replace_existing_user_without_binding(monkeypatch, policy):
    """
    已有用户但未绑定地址仍跳过个人投递，不误当缺少用户而回退管理员。
    """
    monkeypatch.setattr("app.chain._messaging.get_notification_switch", lambda _mtype: "user")
    monkeypatch.setattr("app.chain._messaging.get_notification_missing_user_policy", lambda _mtype: policy)
    chain = _NotificationHarness(_NotificationSettingsRepository({"alice": {}}))
    chain.post_message(Message(mtype=MessageType.Download, username="alice"))
    assert not _delivery_snapshot(chain.messagequeue.send_message)
