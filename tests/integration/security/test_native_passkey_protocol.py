"""
以真实 WebAuthn 编解码和签名验证固定 RP 的注册、登录与隔离边界。
"""

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException, Request, Response

from app.api.endpoints import mfa as endpoint
from app.application.security import passkey as policy
from app.application.security.passkey import NATIVE_PASSKEY_RP_ID, PasskeyChallengeStore, PassKeyHelper
from app.runtime.cache import TTLCache

INSTANCE = "https://instance.example/moviepilot"
ORIGIN = "https://movie-pilot.org"


def encode(value: bytes) -> str:
    """
    编码合成认证器字节，所有密钥与挑战仅存在当前测试进程。
    """
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


@pytest.fixture(autouse=True)
def isolated_protocol(monkeypatch):
    """
    隔离挑战缓存和配置快照，测试结束后恢复原有装配。
    """
    monkeypatch.setattr(PasskeyChallengeStore, "_cache", TTLCache(region="native-protocol", maxsize=128, ttl=300))
    config = SimpleNamespace(
        app_domain=INSTANCE, passkey_native_instance_urls="", passkey_native_ios_origin=ORIGIN,
        passkey_native_android_origin="", passkey_native_harmony_origin="", passkey_require_uv=True,
    )
    confirmed = []

    def update(_key, mutation):
        """
        在隔离内存中执行持久化端口的原子合并，禁止测试访问真实配置。
        """
        result, values = mutation(list(confirmed))
        confirmed[:] = values
        return result

    configuration = SimpleNamespace(get=lambda _key: list(confirmed), update_atomically=update)
    monkeypatch.setattr(policy, "get_configured_system_config", lambda: configuration)
    config.confirmed_native_urls = confirmed
    monkeypatch.setattr(policy, "get_api_runtime_config_snapshot", lambda: config)
    return config


@pytest.fixture
def account():
    """
    创建仅属于本实例的内存用户、凭据仓储和临时 P-256 认证器。
    """
    user = SimpleNamespace(id=11, name="member", settings={}, is_active=True, is_superuser=False)
    records = []

    def create(data):
        """
        只在测试内存中保存已通过验证的凭据。
        """
        records.append(SimpleNamespace(id=len(records) + 1, **data))

    service = SimpleNamespace(
        list_by_user_id=Mock(side_effect=lambda user_id: [key for key in records if key.user_id == user_id]),
        list=Mock(side_effect=lambda: list(records)), create=Mock(side_effect=create),
        get_by_credential_id=Mock(side_effect=lambda value: next((key for key in records if key.credential_id == value), None)),
        compare_and_update_sign_count=Mock(return_value=True),
    )
    return user, service, records, ec.generate_private_key(ec.SECP256R1())


def register(account, origin=ORIGIN, rp_id=NATIVE_PASSKEY_RP_ID, flags=0x45):
    """
    构造 none attestation 并通过真实注册验证保存凭据，不替换密码学边界。
    """
    user, service, _, key = account
    user_service = SimpleNamespace(verify_password=AsyncMock(return_value=True))
    start = asyncio.run(endpoint.native_passkey_register_start(
        endpoint.NativePasskeyRegistrationStart(platform="ios", instance_url=INSTANCE, name="手机", password="password"),
        user, service, user_service,
    ))
    assert start.success
    options = start.data["options"]
    numbers = key.public_key().public_numbers()
    cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})
    credential_id = b"local-credential"
    auth_data = (hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + bytes(4) + bytes(16)
                 + len(credential_id).to_bytes(2, "big") + credential_id + cose)
    client = json.dumps({"type": "webauthn.create", "challenge": options["challenge"], "origin": origin}).encode()
    credential = {
        "id": encode(credential_id), "rawId": encode(credential_id), "type": "public-key",
        "response": {"clientDataJSON": encode(client), "attestationObject": encode(cbor2.dumps({
            "fmt": "none", "attStmt": {}, "authData": auth_data,
        })), "transports": ["internal"]},
    }
    result = endpoint.native_passkey_register_finish(
        endpoint.NativePasskeyRegistrationFinish(credential=credential, transaction_token=start.data["transaction_token"]),
        user, service,
    )
    return result, options


def assertion(account, options, origin=ORIGIN, rp_id=NATIVE_PASSKEY_RP_ID, flags=5):
    """
    用合成认证器私钥签署当前随机挑战，产生标准 WebAuthn assertion。
    """
    _, _, records, key = account
    client = json.dumps({"type": "webauthn.get", "challenge": options["challenge"], "origin": origin}).encode()
    auth_data = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + (1).to_bytes(4, "big")
    signature = key.sign(auth_data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
    return {
        "id": records[0].credential_id, "rawId": records[0].credential_id, "type": "public-key",
        "response": {"clientDataJSON": encode(client), "authenticatorData": encode(auth_data),
                     "signature": encode(signature), "userHandle": records[0].user_handle},
    }


def start_login(account):
    """
    签发原生一次性认证事务，只允许当前实例当前用户的原生凭据。
    """
    return endpoint.native_passkey_authenticate_start(
        endpoint.NativePasskeyAuthenticationStart(platform="ios", instance_url=INSTANCE, username="member"), account[1],
    )


def finish_login(account, start, credential):
    """
    提交认证断言，隔离令牌签发和响应 Cookie 的外部边界。
    """
    with (patch.object(endpoint, "get_configured_user_id_lookup", return_value=lambda _: account[0]),
          patch.object(endpoint, "get_configured_auth_service") as auth,
          patch.object(endpoint, "set_or_refresh_resource_token_cookie")):
        auth.return_value.build_token_response.return_value = SimpleNamespace(level=1, access_token="test-only")
        return endpoint.native_passkey_authenticate_finish(
            Request({"type": "http", "method": "POST", "path": "/", "headers": []}), Response(),
            endpoint.NativePasskeyAuthenticationFinish(
                credential=credential, transaction_token=start.data["transaction_token"],
            ), account[1],
        )


def test_registration_and_signed_login_are_instance_bound(account):
    """
    真实注册和签名断言可通过；原生事务一次消费，并保存平台、实例用户标识。
    """
    result, options = register(account)
    assert result.success
    record = account[2][0]
    assert record.rp_id == NATIVE_PASSKEY_RP_ID and record.platform == "ios" and record.name == "手机"
    challenge = base64.urlsafe_b64decode(options["challenge"] + "==")
    assert challenge[:37] == b"MPN1\0" + hashlib.sha256(INSTANCE.encode()).digest()
    assert len(challenge) == 69
    assert record.user_handle == options["user"]["id"]
    with patch.object(endpoint, "get_configured_user_name_lookup", return_value=lambda _: account[0]):
        start = start_login(account)
    credential = assertion(account, start.data["options"])
    assert finish_login(account, start, credential).access_token == "test-only"
    with pytest.raises(HTTPException, match="401"):
        finish_login(account, start, credential)


@pytest.mark.parametrize("origin,rp_id,flags", [("https://untrusted.example", NATIVE_PASSKEY_RP_ID, 5),
                                               (ORIGIN, "other.example", 5), (ORIGIN, NATIVE_PASSKEY_RP_ID, 1)])
def test_signed_assertion_rejects_wrong_origin_rp_or_missing_uv(account, origin, rp_id, flags):
    """
    即使私钥签名有效，错误 Origin、RP 或缺少用户验证的断言均不能登录。
    """
    assert register(account)[0].success
    with patch.object(endpoint, "get_configured_user_name_lookup", return_value=lambda _: account[0]):
        start = start_login(account)
    with pytest.raises(HTTPException):
        finish_login(account, start, assertion(account, start.data["options"], origin, rp_id, flags))
    account[1].compare_and_update_sign_count.assert_not_called()


@pytest.mark.parametrize("origin,rp_id,flags", [("https://untrusted.example", NATIVE_PASSKEY_RP_ID, 0x45),
                                               (ORIGIN, "other.example", 0x45), (ORIGIN, NATIVE_PASSKEY_RP_ID, 0x41)])
def test_registration_rejects_wrong_origin_rp_or_missing_uv(account, origin, rp_id, flags):
    """
    不受信任的原生注册响应不能落库。
    """
    assert not register(account, origin, rp_id, flags)[0].success
    account[1].create.assert_not_called()


def test_unknown_instance_cannot_request_relayable_challenge(account):
    """
    客户端和 Host 不能自行声明新实例地址以中继另一个实例的合法 challenge。
    """
    with pytest.raises(ValueError):
        PassKeyHelper.native_challenge("https://evil.example")
    user_service = SimpleNamespace(verify_password=AsyncMock(return_value=True))
    result = asyncio.run(endpoint.native_passkey_register_start(endpoint.NativePasskeyRegistrationStart(
        platform="ios", instance_url="https://evil.example", password="password"), account[0], account[1], user_service))
    assert not result.success
    account[1].create.assert_not_called()


def test_native_register_start_requires_password(account):
    """
    原生通行密钥注册前必须校验登录密码，密码错误时不得签发注册挑战。
    """
    user, service, records, _ = account
    user_service = SimpleNamespace(verify_password=AsyncMock(return_value=False))

    result = asyncio.run(endpoint.native_passkey_register_start(
        endpoint.NativePasskeyRegistrationStart(
            platform="ios", instance_url=INSTANCE, name="手机", password="wrong",
        ),
        user, service, user_service,
    ))

    assert not result.success
    assert result.message == "密码错误"
    user_service.verify_password.assert_awaited_once_with(user.id, "wrong")
    assert records == []


def test_random_handles_isolate_instances_even_when_username_and_domain_match():
    """
    相同本地用户 ID、用户名甚至 localhost 入口也不产生相同凭据 user handle。
    """
    first = PassKeyHelper.native_user_handle([])
    second = PassKeyHelper.native_user_handle([])
    assert len(first) == 32 and first != second
    assert PassKeyHelper.native_user_handle([SimpleNamespace(user_handle=encode(first))]) == first


def test_finish_rejects_credential_from_other_user_or_instance(account):
    """
    认证事务签发后才添加的凭据不能代替事务允许的本地凭据。
    """
    assert register(account)[0].success
    with patch.object(endpoint, "get_configured_user_name_lookup", return_value=lambda _: account[0]):
        start = start_login(account)
    credential = assertion(account, start.data["options"])
    credential["id"] = encode(b"another-instance-key")
    with pytest.raises(HTTPException):
        finish_login(account, start, credential)
    account[1].get_by_credential_id.assert_not_called()


def test_origin_revocation_invalidates_outstanding_transaction(account, isolated_protocol):
    """
    管理员撤销平台来源后，已签发但未完成的挑战也立即失效。
    """
    assert register(account)[0].success
    with patch.object(endpoint, "get_configured_user_name_lookup", return_value=lambda _: account[0]):
        start = start_login(account)
    isolated_protocol.passkey_native_ios_origin = ""
    with pytest.raises(HTTPException):
        finish_login(account, start, assertion(account, start.data["options"]))


def test_native_finish_rejects_web_challenge_before_verification():
    """
    网页事务不能通过原生完成接口使用，即使事务令牌有效。
    """
    token = PasskeyChallengeStore.issue(challenge="test", purpose="authentication", user_id=None)
    with pytest.raises(HTTPException):
        endpoint.native_passkey_authenticate_finish(None, None, endpoint.NativePasskeyAuthenticationFinish(
            credential={"id": encode(b"credential")}, transaction_token=token), SimpleNamespace())


def test_platform_not_configured_is_unavailable(account):
    """
    未配置平台 Origin 时不可用，并返回 platform_not_configured 原因。
    """
    for platform in ("android", "harmony"):
        status = endpoint.native_passkey_status(platform, account[1]).data
        assert status["available"] is False
        assert status["enabled"] is False
        assert status["reason"] == "platform_not_configured"


def test_default_android_and_harmony_origins_are_valid(isolated_protocol):
    """
    默认配置内置官方三端受信任 Origin，免除普通用户手工填写环境变量。
    """
    from app.runtime.config import Settings

    default_android = Settings.model_fields["PASSKEY_NATIVE_ANDROID_ORIGIN"].default
    default_harmony = Settings.model_fields["PASSKEY_NATIVE_HARMONY_ORIGIN"].default
    assert default_android == "android:apk-key-hash:EMhXiAVptikj1He-2TWXkQOJ0ODMwVzfYSDteTSTSgw"
    assert default_harmony == "https://movie-pilot.org"
    isolated_protocol.passkey_native_android_origin = default_android
    isolated_protocol.passkey_native_harmony_origin = default_harmony
    assert PassKeyHelper.get_native_origins("android") == [default_android]
    assert PassKeyHelper.get_native_origins("harmony") == [default_harmony]


def test_status_reports_missing_or_mismatched_instance_url_and_normalizes_bare_app_domain(account, isolated_protocol):
    """
    未配置域名或当前地址不在允许列表时返回明确 reason；未带协议头的 APP_DOMAIN 按 https 规范化。
    """
    isolated_protocol.app_domain = ""
    isolated_protocol.passkey_native_instance_urls = ""
    missing = endpoint.native_passkey_status("ios", account[1], instance_url="https://nas.example").data
    assert missing == {"available": False, "enabled": False, "reason": "instance_url_not_configured"}

    isolated_protocol.app_domain = "nas.example/moviepilot/"
    assert PassKeyHelper.native_instance_urls() == ["https://nas.example/moviepilot"]

    matched = endpoint.native_passkey_status("ios", account[1], instance_url="https://nas.example/moviepilot/").data
    assert matched == {"available": True, "enabled": False, "reason": None}

    mismatch = endpoint.native_passkey_status("ios", account[1], instance_url="http://192.168.1.10:3000").data
    assert mismatch == {"available": False, "enabled": False, "reason": "instance_url_mismatch"}


def test_native_always_requires_uv_when_web_policy_is_disabled(account, isolated_protocol):
    """
    网页可选 UV 的历史配置不能削弱原生协议的强制用户验证。
    """
    isolated_protocol.passkey_require_uv = False
    assert not register(account, flags=0x41)[0].success
    assert register(account)[0].success
    with patch.object(endpoint, "get_configured_user_name_lookup", return_value=lambda _: account[0]):
        start = start_login(account)
    assert start.data["options"]["userVerification"] == "required"
    with pytest.raises(HTTPException):
        finish_login(account, start, assertion(account, start.data["options"], flags=1))


@pytest.mark.parametrize("changed_user_id,changed_handle", [(12, None), (None, "different-local-user")])
def test_account_binding_survives_credential_lookup(account, changed_user_id, changed_handle):
    """
    凭据 ID 查询成功也不能绕过预绑定账号或实例用户 handle 的检查。
    """
    assert register(account)[0].success
    with patch.object(endpoint, "get_configured_user_name_lookup", return_value=lambda _: account[0]):
        start = start_login(account)
    credential = assertion(account, start.data["options"])
    if changed_user_id:
        account[0].id = changed_user_id
    if changed_handle:
        credential["response"]["userHandle"] = changed_handle
    with pytest.raises(HTTPException):
        finish_login(account, start, credential)
    account[1].compare_and_update_sign_count.assert_not_called()


@pytest.mark.parametrize("configured", ["android:apk-key-hash:x", "android:apk-key-hash:" + "a" * 42 + "=", "https://movie-pilot.org"])
def test_android_origin_requires_exact_final_certificate_digest(isolated_protocol, configured):
    """
    签名前缀、长度或规范编码不匹配时不能把任意配置当成正式 Android 信任身份。
    """
    isolated_protocol.passkey_native_android_origin = configured
    assert PassKeyHelper.get_native_origins("android") == []


def test_valid_android_origin_and_explicit_instance_alias(isolated_protocol):
    """
    证书 SHA-256 使用无填充 URL 编码；别名须由管理员明确声明。
    """
    origin = "android:apk-key-hash:" + encode(bytes(32))
    isolated_protocol.passkey_native_android_origin = origin
    isolated_protocol.passkey_native_instance_urls = "http://[::1]:3000/mp/,https://NAS.EXAMPLE:443/mp/"
    assert PassKeyHelper.get_native_origins("android") == [origin]
    assert PassKeyHelper.native_instance_urls() == [INSTANCE, "http://[::1]:3000/mp", "https://nas.example/mp"]
    assert len(PassKeyHelper.native_challenge("https://nas.example/mp/")) == 69


@pytest.mark.parametrize("vector", json.loads(
    (Path(__file__).resolve().parents[2] / "fixtures/security/native-passkey-addresses.json").read_text(encoding="utf-8"),
))
def test_native_address_contract_matches_clients(vector):
    """
    与原生 Swift/Rust 共用同一组规范化向量，保留编码斜杠并匹配 MPN1 字节。
    """
    assert PassKeyHelper.normalize_native_instance_url(vector["input"]) == vector["expected"]


@pytest.mark.parametrize("value", [
    "https://user@nas.example/mp", "https://nas.example/mp?", "https://nas.example/mp#",
    "https://nas.example/a%2", "https://nas.example:0/mp", "https://nas.example/a\\b",
])
def test_native_address_refuses_ambiguous_boundaries(value):
    """
    用户信息、查询/片段、非法转义和端口不能进入入口白名单。
    """
    with pytest.raises(ValueError):
        PassKeyHelper.normalize_native_instance_url(value)


def test_confirmed_instance_enables_first_key_and_preserves_other_entries(account, isolated_protocol):
    """
    全新实例经管理员确认即可注册第一把密钥，重复确认幂等且不覆盖其它入口。
    """
    isolated_protocol.app_domain = ""
    assert PassKeyHelper.native_status_reason("ios", INSTANCE) == "instance_url_not_configured"
    PassKeyHelper.confirm_native_instance_url(INSTANCE + "/")
    PassKeyHelper.confirm_native_instance_url(INSTANCE)
    alias = "http://192.168.1.2:3001"
    PassKeyHelper.confirm_native_instance_url(alias)
    assert isolated_protocol.confirmed_native_urls == [INSTANCE, alias]
    status = endpoint.native_passkey_status("ios", account[1], instance_url=INSTANCE).data
    assert status == {"available": True, "enabled": False, "reason": None}
    result, _ = register(account)
    assert result.success
    assert PassKeyHelper.native_status_reason("ios", "https://unconfirmed.example") == "instance_url_mismatch"


def test_instance_confirmation_requires_authenticated_administrator(account, isolated_protocol):
    """
    通过真实管理员依赖检查普通用户不能增信任入口，管理员只添加自己明确提交的地址。
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(endpoint.router)
    user = account[0]
    app.dependency_overrides[endpoint.get_current_active_user] = lambda: user
    app.dependency_overrides[endpoint.get_passkey_service] = lambda: account[1]
    with TestClient(app) as client:
        body = {"platform": "ios", "instance_url": INSTANCE}
        assert client.post("/passkey/native/instance", json=body).status_code == 403
        assert isolated_protocol.confirmed_native_urls == []
        user.is_superuser = True
        assert client.post("/passkey/native/instance", json=body).status_code == 200
        assert isolated_protocol.confirmed_native_urls == [INSTANCE]
        assert client.post("/passkey/native/instance", json={**body, "instance_url": "https://user@nas.example"}).status_code == 400
        assert client.post("/passkey/native/instance", json={**body, "platform": "android"}).status_code == 400
        assert isolated_protocol.confirmed_native_urls == [INSTANCE]


def test_instance_confirmation_limit_does_not_drop_previous_addresses(isolated_protocol):
    """
    达到配置上限后拒绝新地址，原有允许入口保持完整且原子更新不覆盖。
    """
    existing = [f"https://instance{i}.example" for i in range(32)]
    isolated_protocol.confirmed_native_urls[:] = existing
    with pytest.raises(ValueError, match="上限"):
        PassKeyHelper.confirm_native_instance_url("https://one-more.example")
    assert isolated_protocol.confirmed_native_urls == existing
