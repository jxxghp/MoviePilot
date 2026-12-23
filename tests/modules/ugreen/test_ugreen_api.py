"""
验证绿联服务接口的认证、请求与响应处理。
"""

import base64
import json
from types import SimpleNamespace
from typing import Optional, Union
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.modules.ugreen.api import Api, UgreenMediaApi


class _FakeResponse:
    """
    回放绿联 HTTP 响应，保留空正文触发的 JSON 解析错误。
    """

    def __init__(
        self,
        payload: Union[dict, bytes],
        headers: Optional[dict] = None,
        status_code: int = 200,
    ) -> None:
        """
        将字典编码为 JSON，原始字节按服务端返回内容保留。
        """
        self.content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.headers = headers or {}
        self.status_code = status_code

    def json(self) -> dict:
        """
        按真实客户端的行为解析响应正文。
        """
        return json.loads(self.content)


class _FakeSession:
    """
    按请求顺序回放预置响应并记录实际发送的参数。
    """

    def __init__(
        self,
        get_responses: Optional[list[_FakeResponse]] = None,
        post_responses: Optional[list[_FakeResponse]] = None,
    ) -> None:
        """
        初始化伪造 HTTP 会话
        """
        self._get_responses = list(get_responses or [])
        self._post_responses = list(post_responses or [])
        self.calls: list[tuple[str, dict]] = []
        self.cookies = SimpleNamespace(
            get_dict=lambda: {},
            update=lambda *_args, **_kwargs: None,
        )

    def get(self, *args: object, **kwargs: object) -> _FakeResponse:
        """
        记录 GET 请求并返回预置响应
        """
        if args:
            kwargs = {"url": args[0], **kwargs}
        self.calls.append(("GET", kwargs))
        return self._get_responses.pop(0) if self._get_responses else _FakeResponse({})

    def get_res(self, *args: object, **kwargs: object) -> _FakeResponse:
        """
        模拟统一请求客户端的 GET 响应接口。
        """
        return self.get(*args, **kwargs)

    def post(self, *args: object, **kwargs: object) -> _FakeResponse:
        """
        记录 POST 请求并返回预置响应
        """
        if args:
            kwargs = {"url": args[0], **kwargs}
        self.calls.append(("POST", kwargs))
        return self._post_responses.pop(0) if self._post_responses else _FakeResponse({})

    def post_res(self, *args: object, **kwargs: object) -> _FakeResponse:
        """
        模拟统一请求客户端的 POST 响应接口。
        """
        return self.post(*args, **kwargs)

    def get_cookies(self) -> dict:
        """
        返回伪造 Cookie 快照。
        """
        return self.cookies.get_dict()

    def update_cookies(self, cookies: dict) -> None:
        """
        更新伪造 Cookie。
        """
        self.cookies.update(cookies)

    @staticmethod
    def close() -> None:
        """
        关闭伪造会话
        """
        return None


class _FakeCrypto:
    """
    用可断言的固定结果隔离会话协议和加密算法。
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        """
        初始化伪造加密工具
        """
        return None

    @staticmethod
    def rsa_encrypt_long(raw: str) -> str:
        """
        返回可断言的伪造 RSA 加密内容
        """
        return f"enc:{raw}"

    @staticmethod
    def build_encrypted_request(
        url: str,
        method: str = "GET",
        params: Optional[dict] = None,
        **kwargs: object,
    ) -> SimpleNamespace:
        """
        构造伪造加密请求对象
        """
        _ = method, kwargs
        return SimpleNamespace(
            url=url,
            headers={},
            params=params or {},
            json=None,
            aes_key="k",
        )

    @staticmethod
    def decrypt_response(payload: dict, aes_key: str) -> dict:
        """
        原样返回伪造响应内容
        """
        _ = aes_key
        return payload


def test_request_json_default_verify_ssl_true() -> None:
    """
    默认请求应开启 HTTPS 证书校验
    """
    api = Api(host="https://example.com")
    fake_session = _FakeSession(
        get_responses=[_FakeResponse({"code": 200})],
        post_responses=[_FakeResponse({"code": 200})],
    )
    api._request_utils = fake_session

    api._request_json(url="https://example.com/a", method="GET")
    api._request_json(url="https://example.com/b", method="POST", json_data={"x": 1})

    assert fake_session.calls[0][1].get("verify") is True
    assert fake_session.calls[1][1].get("verify") is True


def test_login_logout_requests_follow_client_configuration() -> None:
    """
    登录与登出请求应沿用证书配置并携带一致的客户端标识
    """
    api = Api(host="https://example.com", verify_ssl=False)
    fake_session = _FakeSession(
        get_responses=[_FakeResponse({})],
        post_responses=[
            _FakeResponse(
                {"code": 200, "msg": "ok", "data": {}},
                headers={"x-rsa-token": "BEGIN CHECK KEY"},
            ),
            _FakeResponse(
                {
                    "code": 200,
                    "msg": "ok",
                    "data": {
                        "token": "token-value",
                        "public_key": "BEGIN LOGIN KEY",
                        "static_token": "static-token",
                        "is_ugk": False,
                    },
                }
            ),
        ],
    )
    api._request_utils = fake_session

    with patch("app.modules.ugreen.api.UgreenCrypto", _FakeCrypto):
        token = api.login("tester", "pwd")
        assert token == "token-value"
        assert api.public_key == "BEGIN LOGIN KEY"
        assert api.static_token == "static-token"
        api.logout()

    assert len(fake_session.calls) == 3
    assert fake_session.calls[0][0] == "POST"
    assert fake_session.calls[1][0] == "POST"
    assert fake_session.calls[2][0] == "GET"
    assert fake_session.calls[0][1].get("verify") is False
    assert fake_session.calls[1][1].get("verify") is False
    assert fake_session.calls[2][1].get("verify") is False
    check_headers = fake_session.calls[0][1]["headers"]
    login_headers = fake_session.calls[1][1]["headers"]
    assert check_headers["UG-Client-Id"] == check_headers["Client-Id"]
    assert login_headers["UG-Client-Id"] == check_headers["UG-Client-Id"]


@pytest.mark.parametrize("login_code", [200, 1003])
def test_login_encrypts_password_with_header_only_public_key(login_code: int) -> None:
    """
    预检正文为空时用响应头公钥加密密码，登录被拒绝时不重试或写入会话。
    """
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.PKCS1)
    session = _FakeSession(
        post_responses=[
            _FakeResponse(b"", headers={"x-rsa-token": base64.b64encode(public_key).decode()}),
            _FakeResponse({"code": login_code, "data": {"token_id": "session-id"}}),
        ]
    )
    api = Api(host="https://nas.example:9443")
    api._request_utils = session

    expected_token = "session-id" if login_code == 200 else None
    assert api.login("tester", "测试密码") == expected_token
    assert api.token == expected_token
    assert api.public_key == (public_key.decode() if login_code == 200 else None)
    check, login = session.calls
    assert check[1]["json"] == {"username": "tester"}
    assert login[1]["url"].endswith("/ugreen/v1/verify/login")
    ciphertext = base64.b64decode(login[1]["json"]["password"], validate=True)
    assert private_key.decrypt(ciphertext, padding.PKCS1v15()).decode() == "测试密码"


@pytest.mark.parametrize(
    "payload,headers,expected_key",
    [
        (b" \r\n", {"X-RSA-Token": "BEGIN HEADER"}, "BEGIN HEADER"),
        ({"code": 200, "xRsaToken": "BEGIN BODY"}, {"x-rsa-token": "BEGIN HEADER"}, "BEGIN HEADER"),
        ({"code": 200, "xRsaToken": "BEGIN BODY"}, {}, "BEGIN BODY"),
        ({"code": "200", "data": {"x-rsa-token": "BEGIN DATA"}}, {}, "BEGIN DATA"),
    ],
)
def test_login_prefers_header_and_supports_json_keys(
    payload: Union[dict, bytes], headers: dict[str, str], expected_key: str,
) -> None:
    """
    预检公钥优先取响应头，并兼容旧版顶层和 data 中的令牌。
    """
    api = Api(host="https://nas.example")
    api._request_utils = _FakeSession(
        post_responses=[
            _FakeResponse(payload, headers=headers),
            _FakeResponse({"code": 200, "data": {"token": "session-id"}}),
        ]
    )
    with patch("app.modules.ugreen.api.UgreenCrypto", _FakeCrypto):
        assert api.login("tester", "pwd") == "session-id"
    assert api.public_key == expected_key


@pytest.mark.parametrize(
    "status,payload,token",
    [
        (403, {"code": 200}, "BEGIN HEADER"),
        (200, {"code": 1003, "msg": "预检被拒绝"}, "BEGIN HEADER"),
        (200, b"", ""),
        (200, b"", "invalid-key"),
        (200, b"<html>NAS</html>", "BEGIN HEADER"),
    ],
)
def test_login_stops_on_failed_check(status: int, payload: Union[dict, bytes], token: str) -> None:
    """
    HTTP 或业务预检失败、未取得可用公钥时不得发送登录请求。
    """
    api = Api(host="https://nas.example")
    session = _FakeSession(
        post_responses=[_FakeResponse(payload, headers={"x-rsa-token": token}, status_code=status)]
    )
    api._request_utils = session
    with patch("app.modules.ugreen.api.UgreenCrypto", _FakeCrypto):
        assert api.login("tester", "pwd") is None
    assert len(session.calls) == 1
    assert api.token is None


def test_login_rejects_malformed_header_key() -> None:
    """
    响应头可解码但内容不是合法公钥时，终止登录且不记录密钥内容。
    """
    token = base64.b64encode(b"malformed-public-key").decode()
    api = Api(host="https://nas.example")
    session = _FakeSession(post_responses=[_FakeResponse(b"", headers={"x-rsa-token": token})])
    api._request_utils = session
    with patch("app.modules.ugreen.api.logger.error") as error:
        assert api.login("tester", "pwd") is None
    assert len(session.calls) == 1
    error.assert_called_once()
    assert token not in error.call_args.args[0]
    assert "malformed-public-key" not in error.call_args.args[0]


def test_login_accepts_token_id_and_reuses_check_public_key() -> None:
    """
    登录响应只有 token_id 时应复用检查接口公钥完成会话初始化
    """
    api = Api(host="https://example.com")
    fake_session = _FakeSession(
        post_responses=[
            _FakeResponse(
                {"code": 200, "msg": "ok", "data": {}},
                headers={"x-rsa-token": "BEGIN CHECK KEY"},
            ),
            _FakeResponse(
                {
                    "code": 200,
                    "msg": "success",
                    "data": {
                        "enable_otp": True,
                        "is_exceed": False,
                        "role": "admin",
                        "token_id": "token-id-value",
                        "uid": 1000,
                        "urgent_email": "tester@example.com",
                    },
                }
            ),
        ],
    )
    api._request_utils = fake_session

    with patch("app.modules.ugreen.api.UgreenCrypto", _FakeCrypto):
        token = api.login("tester", "pwd")

    assert token == "token-id-value"
    assert api.token == "token-id-value"
    assert api.static_token == "token-id-value"
    assert api.public_key == "BEGIN CHECK KEY"


def test_media_api_authenticates_and_uses_user_scoped_items() -> None:
    """
    媒体库服务应使用 AuthenticateByName，并通过用户接口携带 AccessToken。
    """
    api = UgreenMediaApi(host="https://nas.example:9443", verify_ssl=False)
    fake_session = _FakeSession(
        get_responses=[
            _FakeResponse(
                {
                    "Items": [],
                    "TotalRecordCount": 0,
                }
            )
        ],
        post_responses=[
            _FakeResponse(
                {
                    "AccessToken": "media-token",
                    "ServerId": "server-id",
                    "User": {"Id": "user-id", "Name": "tester"},
                }
            )
        ],
    )
    api._request_utils = fake_session

    session = api.authenticate("tester", "pwd")
    assert session is not None
    assert session.token == "media-token"
    assert session.user_id == "user-id"
    assert session.server_id == "server-id"

    result = api.items(parent_id="library-id", limit=0)
    assert result == {"Items": [], "TotalRecordCount": 0}
    assert fake_session.calls[0][1]["url"].endswith("/emby/Users/AuthenticateByName")
    assert fake_session.calls[0][1]["json"] == {
        "Username": "tester",
        "Pw": "pwd",
    }
    assert "api_key" not in fake_session.calls[0][1]["params"]
    assert fake_session.calls[1][1]["url"].endswith("/emby/Users/user-id/Items")
    assert fake_session.calls[1][1]["params"] == {
        "Recursive": "true",
        "ParentId": "library-id",
        "Limit": 0,
        "api_key": "media-token",
    }
    assert 'Token="media-token"' in fake_session.calls[1][1]["headers"]["X-Emby-Authorization"]
    assert fake_session.calls[1][1]["verify"] is False


def test_media_api_tracks_status_code_and_formats_ssl_hint() -> None:
    """
    媒体库接口应记录失败状态码，并在证书校验异常时补充自签证书提示。
    """
    api = UgreenMediaApi(host="https://nas.example:9443", verify_ssl=True)
    api._request_utils = _FakeSession(
        post_responses=[_FakeResponse({"Message": "Unauthorized"}, status_code=401)]
    )
    with patch("app.modules.ugreen.api.logger.error") as mocked_error:
        session = api.authenticate("tester", "pwd", log_failure=False)
    assert session is None
    assert api.last_status_code == 401
    mocked_error.assert_not_called()

    def _raise_ssl(*_args: object, **_kwargs: object) -> None:
        """
        模拟自签证书校验失败。
        """
        raise OSError("SSL: CERTIFICATE_VERIFY_FAILED self-signed certificate")

    api._request_utils = SimpleNamespace(post_res=_raise_ssl, close=lambda: None)
    with patch("app.modules.ugreen.api.logger.error") as mocked_error:
        session = api.authenticate("tester", "pwd", log_failure=False)
    assert session is None
    assert api.last_status_code is None
    mocked_error.assert_called_once()
    assert "校验 SSL 证书" in mocked_error.call_args.args[0]


def test_media_api_item_uses_direct_item_endpoint_and_handles_404() -> None:
    """
    媒体库单条目查询应优先访问 Users/{id}/Items/{item_id}，404 静默返回 None。
    """
    api = UgreenMediaApi(host="https://nas.example:9443", verify_ssl=False)
    api._token = "media-token"
    api._user_id = "user-id"
    fake_session = _FakeSession(
        get_responses=[
            _FakeResponse({"Id": "19394", "Name": "示例剧集", "Type": "Series"}),
            _FakeResponse({"Message": "Not Found"}, status_code=404),
            _FakeResponse({"Message": "Method Not Allowed"}, status_code=405),
            _FakeResponse({"Items": [{"Id": "8531", "Name": "回退电影", "Type": "Movie"}]}),
        ]
    )
    api._request_utils = fake_session

    item = api.item("19394")
    assert item == {"Id": "19394", "Name": "示例剧集", "Type": "Series"}
    assert fake_session.calls[0][1]["url"].endswith("/emby/Users/user-id/Items/19394")

    with patch("app.modules.ugreen.api.logger.error") as mocked_error:
        missing = api.item("999999")
    assert missing is None
    assert api.last_status_code == 404
    mocked_error.assert_not_called()

    fallback_item = api.item("8531")
    assert fallback_item == {"Id": "8531", "Name": "回退电影", "Type": "Movie"}
    assert fake_session.calls[3][1]["params"]["Ids"] == "8531"


def test_media_api_uses_distinct_device_ids_per_instance() -> None:
    """
    不同媒体库客户端实例应使用独立 DeviceId，避免临时认证踢掉主会话令牌。
    """
    first = UgreenMediaApi(host="https://nas.example:9443", verify_ssl=False)
    second = UgreenMediaApi(host="https://nas.example:9443", verify_ssl=False)

    assert first._headers()["X-Emby-Authorization"] != second._headers()["X-Emby-Authorization"]
