"""
私有 AppPush 的认证边界、用户身份迁移和现有通知路由回归。
"""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from app.adapters.external.server import MoviePilotServerHelper, PushRelayError, RelayFieldRejectedError
from app.api.dependencies.auth import get_current_active_user
from app.api.endpoints import notification
from app.modules.apppush import AppPushModule
from app.schemas.message import Message
from app.schemas.system import NotificationConf
from app.schemas.types import MessageType, NotificationChannel


def test_app_device_endpoint_forces_authenticated_owner(monkeypatch):
    """
    当前用户可管理自己的安装，正文提交其他 owner 必须在进入渠道前拒绝。
    """
    calls = []

    class Chain:
        """
        记录最终进入通知链的参数，不触发真实模块和网络。
        """

        def manage_channel(self, **params):
            """
            返回测试绑定并保留由端点注入的账号身份。
            """
            calls.append(params)
            return {"success": True, "data": {"owner": params["owner"]}}

    monkeypatch.setattr(notification, "NotificationChain", Chain)
    app = FastAPI()
    app.include_router(notification.router, prefix="/notification")
    app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(notification_identity="a" * 32)
    body = {"action": "status", "installation": "installation-001", "origin": "https://mp.test"}
    with TestClient(app) as client:
        assert client.post("/notification/app", json={**body, "owner": "b" * 32}).status_code == 422
        result = client.post("/notification/app", json=body)
    assert result.status_code == 200
    assert result.json()["data"]["owner"] == "a" * 32
    assert len(calls) == 1
    assert calls[0]["channel"] == "AppPush"


def test_apppush_reuses_message_switches_and_never_broadcasts(monkeypatch):
    """
    仅命中现有消息开关、渠道、来源与定向用户时向 Server 发送。
    """
    conf = NotificationConf(name="private", type="apppush", enabled=True, switchs=["资源下载"])
    module = AppPushModule.__new__(AppPushModule)
    module._channel = NotificationChannel.AppPush
    module._configs = {"private": conf}
    monkeypatch.setattr(module, "get_configs", lambda: {"private": conf})
    calls = []
    monkeypatch.setattr(module, "_request", lambda *args: calls.append(args) or {"total": 1, "accepted": 1})
    base = {"mtype": MessageType.Download, "title": "下载完成", "targets": {"apppush": "a" * 32}}
    message = Message(**base, link="https://foreign.test")
    message.set_notification_route_scope("user")
    module.post_message(message)
    assert len(calls) == 1
    assert calls[0][3]["owner"] == "a" * 32
    assert calls[0][3]["route"] == "/?shotcut=message"
    module.post_message(Message(**{**base, "targets": {}}))
    module.post_message(Message(**base, channel=NotificationChannel.Telegram))
    module.post_message(Message(**base, source="other"))
    conf.switchs = []
    module.post_message(Message(**base))
    assert len(calls) == 1


@pytest.mark.parametrize(("poster", "image", "expected"), [
    ("https://images.test/poster.jpg", "https://images.test/backdrop.jpg", "https://images.test/poster.jpg"),
    (None, "https://images.test/backdrop.jpg", "https://images.test/backdrop.jpg"),
    ("data:image/png;base64,AA", "https://images.test/legacy.jpg", "https://images.test/legacy.jpg"),
    (None, "javascript:alert(1)", None),
    (None, "https://user:secret@images.test/poster.jpg", None),
    (None, "https://images.test/" + "a" * 2048, None),
    (None, None, None),
])
def test_apppush_preserves_poster_and_keeps_invalid_images_out_of_relay(monkeypatch, poster, image, expected):
    """
    真实消息投递优先海报并兼容旧图片，无效附件不阻断正文和实例内跳转。
    """
    conf = NotificationConf(name="App", type="apppush", enabled=True, switchs=["资源下载"])
    module = AppPushModule.__new__(AppPushModule)
    module._channel = NotificationChannel.AppPush
    module._configs = {conf.name: conf}
    calls = []
    monkeypatch.setattr(module, "get_configs", lambda: {conf.name: conf})
    monkeypatch.setattr(module, "_request", lambda *args: calls.append(args) or {"accepted": 1})
    message = Message(mtype=MessageType.Download, targets={"apppush": "a" * 32}, title="下载完成",
                      text="第一行\n第二行" + "长正文与海报应完整交接。\n" * 500, link="/history", poster=poster, image=image)
    message.set_notification_route_scope("user")
    module.post_message(message)
    assert len(calls) == 1
    payload = calls[0][3]
    assert payload["title"] == message.title and payload["body"] == message.text and payload["route"] == "/history"
    assert payload.get("image") == expected
    assert ("image" in payload) == (expected is not None)


@pytest.mark.parametrize(("icon", "expected"), [
    ("site:12", "site:12"),
    ("plugin:Paramount+_A.png", "plugin:Paramount+_A.png"),
    ("https://icons.test/plugin.png", "https://icons.test/plugin.png"),
    ("site:0", None),
    ("site:abc", None),
    ("plugin:../secret.png", None),
    ("plugin:", None),
    ("data:image/png;base64,AA", None),
    ("https://user:secret@icons.test/plugin.png", None),
    ("https://icons.test/a b.png", None),
    ("https://icons.test/" + "a" * 2048, None),
    (None, None),
])
def test_apppush_forwards_only_resolvable_source_icons(monkeypatch, icon, expected):
    """
    来源图标与海报并存交接；格式不合法的图标引用被忽略且不阻断正文。
    """
    conf = NotificationConf(name="App", type="apppush", enabled=True, switchs=["站点"])
    module = AppPushModule.__new__(AppPushModule)
    module._channel = NotificationChannel.AppPush
    module._configs = {conf.name: conf}
    calls = []
    monkeypatch.setattr(module, "get_configs", lambda: {conf.name: conf})
    monkeypatch.setattr(module, "_request", lambda *args: calls.append(args) or {"accepted": 1})
    message = Message(mtype=MessageType.SiteMessage, targets={"apppush": "a" * 32}, title="站点消息",
                      text="正文", poster="https://images.test/poster.jpg", icon=icon)
    message.set_notification_route_scope("user")
    module.post_message(message)
    assert len(calls) == 1
    payload = calls[0][3]
    assert payload["title"] == "站点消息" and payload["body"] == "正文"
    assert payload["image"] == "https://images.test/poster.jpg"
    assert payload.get("icon") == expected
    assert ("icon" in payload) == (expected is not None)


@pytest.mark.parametrize(("responses", "expected", "attempts"), [
    ([RelayFieldRejectedError("字段拒绝"), {"total": 1, "accepted": 1}], ("confirmed", None), 2),
    ([RelayFieldRejectedError("字段拒绝"), RelayFieldRejectedError("仍然拒绝")],
     ("permanent_failure", "relay_rejected"), 2),
    ([PushRelayError("限流", 429, 7)], ("retryable_failure", "rate_limited", None, 7), 1),
    ([ValueError("结果未知")], ("unknown", "relay_unconfirmed"), 1),
])
def test_apppush_icon_fallback_preserves_tracked_delivery_status(monkeypatch, responses, expected, attempts):
    """
    来源图标兼容重试保留最终投递状态，限流及未知结果不因可选字段而重复发送。
    """
    module = AppPushModule.__new__(AppPushModule)
    conf = NotificationConf(name="App", type="apppush", enabled=True)
    payload = {"owner": "a" * 32, "title": "测试", "body": "正文", "route": "/", "icon": "https://icons.test/a.png"}
    calls = []
    outcomes = iter(responses)

    def request(_conf, _method, _path, body):
        """
        记录真实请求体并依序模拟服务端明确拒绝、确认或未知结果。
        """
        calls.append(dict(body))
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(module, "_request", request)
    assert module._submit_tracked(conf, payload) == expected
    assert len(calls) == attempts
    assert "icon" in payload and "icon" in calls[0]
    if attempts == 2:
        assert calls[1] == {key: value for key, value in payload.items() if key != "icon"}


def test_apppush_resends_without_icon_when_relay_rejects_the_field(monkeypatch):
    """
    旧版 Server 以 422 拒绝来源图标时去掉图标重发一次；没有图标的拒绝不重试。
    """
    conf = NotificationConf(name="App", type="apppush", enabled=True, switchs=["站点"])
    module = AppPushModule.__new__(AppPushModule)
    module._channel = NotificationChannel.AppPush
    module._configs = {conf.name: conf}
    calls = []

    def request(_conf, _method, _path, payload):
        """
        模拟只认识旧字段的 Server：带图标即拒绝，其余接受。
        """
        calls.append(dict(payload))
        if "icon" in payload or payload["title"] == "非法":
            raise RelayFieldRejectedError("私有通知服务请求失败（422）")
        return {"accepted": 1}

    monkeypatch.setattr(module, "get_configs", lambda: {conf.name: conf})
    monkeypatch.setattr(module, "_request", request)
    for title, icon in (("站点消息", "site:12"), ("非法", None)):
        message = Message(mtype=MessageType.SiteMessage, targets={"apppush": "a" * 32}, title=title, text="正文", icon=icon)
        message.set_notification_route_scope("user")
        module.post_message(message)
    assert [("icon" in call, call["title"]) for call in calls] == [(True, "站点消息"), (False, "站点消息"), (False, "非法")]
    assert calls[1]["body"] == "正文" and calls[1]["route"] == "/?shotcut=message"


@pytest.mark.parametrize("scope", [None, "user", "admin", "all"])
def test_apppush_account_sets_require_explicit_all_scope(monkeypatch, scope):
    """
    账号集合只在明确的所有用户范围生效，重复身份去重且单账号失败不阻断后续账号。
    """
    conf = NotificationConf(name="App", type="apppush", enabled=True, switchs=["资源下载"])
    module = AppPushModule.__new__(AppPushModule)
    module._channel = NotificationChannel.AppPush
    module._configs = {conf.name: conf}
    monkeypatch.setattr(module, "get_configs", lambda: {conf.name: conf})
    owners = []

    def request(_conf, _method, _path, data):
        """
        在中转边界记录账号并模拟首个接收账号投递失败。
        """
        owners.append(data["owner"])
        if len(owners) == 1:
            raise ValueError("临时投递失败")
        return {"total": 1, "accepted": 1}

    monkeypatch.setattr(module, "_request", request)
    message = Message(mtype=MessageType.Download, targets={"apppush": ("a" * 32, "a" * 32, "b" * 32)})
    message.set_notification_route_scope(scope)
    module.post_message(message)
    assert owners == (["a" * 32, "b" * 32] if scope == "all" else [])


def test_device_management_endpoint_reaches_private_relay_without_exposing_key(monkeypatch):
    """
    真实端点经渠道和 HTTP 适配器管理本账号设备，私有密钥只进入中转请求头。
    """
    owner = "a" * 32
    key = "server-private-key-" * 3
    conf = NotificationConf(name="private", type="apppush", enabled=True, config={
        "PUSH_SERVER_URL": "https://relay.test/", "PUSH_RELAY_KEY": key,
    })
    module = AppPushModule.__new__(AppPushModule)
    monkeypatch.setattr(module, "get_configs", lambda: {"private": conf})
    requests = []
    reply = {"status": 200}

    class Transport:
        """
        在最后的 HTTP 边界模拟 Server，不替换渠道的请求构造与响应处理。
        """

        def __init__(self, **options):
            """
            保存客户端请求头，验证发送凭据只在鉴权头中传递。
            """
            self.headers = options["headers"]
            assert self.headers == {"Authorization": "Bearer " + key}

        def request(self, method, url, **options):
            """
            记录真实出站消息并返回相应设备操作结果或带敏感正文的拒绝响应。
            """
            data = options.get("params") if method == "GET" else options.get("json")
            requests.append((method, url, data, options))
            assert data["owner"] == owner
            assert key not in url and key not in str(data)
            assert options["allow_redirects"] is False
            payload = ({"devices": []} if method == "GET" else
                       {"code": "once-only-binding-code", "expires_in": 600} if url.endswith("/pairings") else
                       {"total": 1, "accepted": 1, "failed": []} if url.endswith("/messages") else
                       {"removed": True} if method == "DELETE" else {"id": "device-1", "transport": "apns"})
            return SimpleNamespace(status_code=reply["status"], json=lambda: payload, text=key)

    class Chain:
        """
        将已鉴权端点直接交给真实 AppPush 模块，复用既有链的分发参数。
        """

        def manage_channel(self, **params):
            """
            保留端点注入的用户身份，不在测试链中补写或替换请求。
            """
            return module.channel_manage(**params)

    monkeypatch.setattr("app.adapters.external.server.RequestUtils", Transport)
    monkeypatch.setattr(notification, "NotificationChain", Chain)
    app = FastAPI()
    app.include_router(notification.router, prefix="/notification")
    app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(notification_identity=owner)
    body = {"installation": "installation-001", "origin": "https://mp.test/base"}
    with TestClient(app) as client:
        status = client.post("/notification/app", json={**body, "action": "status"}).json()
        assert status["data"] == {"devices": [], "owner": owner, "relay_url": "https://relay.test/push/app/"}
        paired = client.post("/notification/app", json={**body, "action": "pair"}).json()
        assert paired["data"]["expires_in"] == 600
        assert paired["data"]["relay_url"] == status["data"]["relay_url"]
        missing = client.post("/notification/app", json={**body, "action": "register"}).json()
        assert missing["success"] is False and len(requests) == 2
        registered = client.post("/notification/app", json={**body, "action": "register", "token": "c" * 64,
                                                          "topic": "com.example.moviepilot", "environment": "sandbox"}).json()
        assert registered["data"]["id"] == "device-1"
        tested = client.post("/notification/app", json={**body, "action": "test"}).json()
        assert tested["data"]["accepted"] == 1
        removed = client.post("/notification/app", json={**body, "action": "unregister"}).json()
        assert removed["data"]["removed"] is True
        assert requests[-1][:3] == ("DELETE", "https://relay.test/push/devices", {"owner": owner, "installation": body["installation"]})
        assert all(key not in str(result) for result in (status, paired, missing, registered, tested, removed))
        assert client.post("/notification/app", json={**body, "action": "pair", "source": "unknown"}).json()["success"] is False
        reply["status"] = 503
        rejected = client.post("/notification/app", json={**body, "action": "status"}).json()
        assert rejected["success"] is False and key not in str(rejected)
    assert module.channel_manage("Telegram", "status", owner=owner) is None
    assert module.channel_manage("AppPush", "status", owner="")["success"] is False
    assert module.channel_manage("AppPush", "unsupported", owner=owner)["success"] is False


def test_harmony_device_management_keeps_provider_and_account_scoped(monkeypatch):
    """
    鸿蒙安装使用独立存量兼容接口，测试只转发当前账号的指定设备。
    """
    owner = "a" * 32
    installation = "1" * 32
    conf = NotificationConf(name="private", type="apppush", enabled=True)
    module = AppPushModule.__new__(AppPushModule)
    calls = []
    accepted = True

    def relay(_configuration, method, path, payload):
        """
        模拟外部中转边界，状态夹具含另一个平台的同号设备。
        """
        calls.append((method, path, payload))
        if method == "GET":
            return {"devices": [{"installation": installation, "transport": "apns"},
                                {"installation": installation, "transport": "harmony"}]}
        if path == "devices/harmony/test":
            return {"total": 1, "accepted": int(accepted), "failed": [] if accepted else ["provider-error"]}
        return {"transport": "harmony", "removed": True}

    class Chain:
        """
        通过真实 AppPush 模块消费专用端点传来的账号和安装。
        """

        def manage_channel(self, **params):
            """
            保留已经由端点认证的参数。
            """
            return module.channel_manage(**params)

    monkeypatch.setattr(module, "get_configs", lambda: {"private": conf})
    monkeypatch.setattr(module, "_request", relay)
    monkeypatch.setattr(notification, "NotificationChain", Chain)
    app = FastAPI()
    app.include_router(notification.router, prefix="/notification")
    app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(notification_identity=owner)
    body = {"installation": installation, "origin": "https://mp.test/base"}
    token = "CaseSensitive+PushKitToken="
    path = "/notification/app/harmony"
    with TestClient(app) as client:
        assert client.post(path, json={**body, "action": "status", "owner": "b" * 32}).status_code == 422
        assert client.post(path, json={**body, "action": "status"}).json()["data"] == {"registered": True}
        assert client.post(path, json={**body, "action": "register"}).json()["success"] is False
        registered = client.post(path, json={**body, "action": "register", "token": token, "topic": "com.moviepilot.client"})
        assert registered.json()["success"] is True
        assert calls[-1] == ("POST", "devices/harmony", {**body, "token": token, "owner": owner,
                                                        "topic": "com.moviepilot.client"})
        assert client.post(path, json={**body, "action": "test"}).json()["success"] is True
        assert calls[-1] == ("POST", "devices/harmony/test", {"owner": owner, "installation": installation})
        accepted = False
        assert client.post(path, json={**body, "action": "test"}).json()["success"] is False
        assert client.post(path, json={**body, "action": "unregister"}).json()["success"] is True
        assert calls[-1] == ("DELETE", "devices", {"owner": owner, "installation": installation})


def test_server_request_keeps_key_in_header_and_rejects_redirects(monkeypatch):
    """
    中转只允许固定接口和 HTTPS，不跟随重定向，不把错误正文或密钥暴露给客户端。
    """
    captured = {}

    class Request:
        """
        在实际传输调用处记录 headers、params 和重定向策略。
        """

        def __init__(self, **kwargs):
            """
            保存 HTTP 客户端初始化参数。
            """
            captured.update(kwargs)

        def request(self, method, url, **kwargs):
            """
            模拟 Server 返回成功或重定向响应。
            """
            captured.update(method=method, url=url, **kwargs)
            return SimpleNamespace(status_code=200, json=lambda: {"devices": []})

    monkeypatch.setattr("app.adapters.external.server.RequestUtils", Request)
    key = "private-key-" * 4
    assert MoviePilotServerHelper.relay_push("https://relay.test", key, "GET", "devices", {"owner": "a" * 32}) == {"devices": []}
    assert captured["headers"] == {"Authorization": "Bearer " + key}
    assert captured["allow_redirects"] is False and captured["verify"] is True
    assert key not in captured["url"] and key not in str(captured["params"])
    with pytest.raises(ValueError, match="HTTPS"):
        MoviePilotServerHelper.relay_push("http://relay.test", key, "POST", "messages", {})


def test_notification_identity_migration_is_stable_and_non_nullable(tmp_path):
    """
    旧用户逐个获得不同身份，重复迁移不改已绑定值，改名和主键复用不会串设备。
    """
    path = Path(__file__).parents[3] / "database/versions/da73b6f20418_notification_identity.py"
    spec = importlib.util.spec_from_file_location("notification_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE user (id INTEGER PRIMARY KEY, name TEXT NOT NULL)'))
        connection.execute(text("INSERT INTO user (name) VALUES ('alice'), ('bob')"))
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
            first = list(connection.execute(text('SELECT notification_identity FROM user ORDER BY id')).scalars())
            module.upgrade()
        assert len(set(first)) == 2 and all(len(value) == 32 for value in first)
        assert list(connection.execute(text('SELECT notification_identity FROM user ORDER BY id')).scalars()) == first
        assert next(column for column in inspect(connection).get_columns('user') if column['name'] == 'notification_identity')['nullable'] is False
    engine.dispose()
