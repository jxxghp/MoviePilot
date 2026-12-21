"""
MFA (Multi-Factor Authentication) API 端点
包含 OTP 和 PassKey 相关功能
"""

import base64
import json
from typing import Annotated, Any, Optional

from fastapi import Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel as _SchemaBaseModel
from pydantic import Field as _Field

from app.adapters.web.security.access import set_or_refresh_resource_token_cookie
from app.api.dependencies.auth import (
    get_current_active_superuser,
    get_current_active_user,
    get_current_active_user_async,
    get_passkey_service,
    get_user_service,
)
from app.api.principal import ApiPrincipal
from app.api.response import (
    COLLECTION_TOTAL_HEADER,
    COLLECTION_TOTAL_OPENAPI_KEY,
    RAW_RESPONSE_OPENAPI_KEY,
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
    resolve_compatible_pagination,
)
from app.application.security.auth import get_configured_auth_service
from app.application.security.otp import OtpUtils
from app.application.security.passkey import (
    NATIVE_PASSKEY_RP_ID,
    NativePasskeyPlatform,
    PasskeyChallengeStore,
    PassKeyHelper,
    PassKeyRegistrationOriginMismatchError,
    PassKeyRegistrationVerificationError,
    PasskeyService,
)
from app.application.security.user import (
    UserService,
    get_configured_user_id_lookup,
    get_configured_user_name_lookup,
)
from app.runtime.log import logger
from app.schemas.common import JsonData as _SchemaJsonData
from app.schemas.mfa import NativePasskeyInstanceSetup as _SchemaNativePasskeyInstanceSetup
from app.schemas.mfa import NativePasskeyStatusData as _SchemaNativePasskeyStatusData
from app.schemas.mfa import OtpGenerateData as _SchemaOtpGenerateData
from app.schemas.mfa import PasskeyInfo as _SchemaPasskeyInfo
from app.schemas.mfa import PasskeyStartData as _SchemaPasskeyStartData
from app.schemas.response import Response as _SchemaResponse
from app.schemas.token import Token as _SchemaToken
from app.schemas.token import TokenPayload as _SchemaTokenPayload

router = ResponseAPIRouter()

# 辅助函数
def _build_credential_list(passkeys: list[Any]) -> list[dict[str, Any]]:
    """
    构建凭证列表

    :param passkeys: PassKey 列表
    :return: 凭证字典列表
    """
    return (
        [
            {"credential_id": pk.credential_id, "transports": pk.transports}
            for pk in passkeys
        ]
        if passkeys
        else []
    )


def _extract_and_standardize_credential_id(credential: dict[str, _SchemaJsonData]) -> str:
    """
    从凭证中提取并标准化 credential_id

    :param credential: 凭证字典
    :return: 标准化后的 credential_id
    :raises ValueError: 如果凭证无效
    """
    credential_id_raw = credential.get("id") or credential.get("rawId")
    if not isinstance(credential_id_raw, str) or not credential_id_raw:
        raise ValueError("无效的凭证")
    return PassKeyHelper.standardize_credential_id(credential_id_raw)


def _verify_passkey_and_update(
    credential: dict[str, _SchemaJsonData],
    challenge: str,
    passkey: Any,
    service: PasskeyService,
    expected_origin: Optional[str | list[str]] = None,
    expected_rp_id: Optional[str] = None,
) -> tuple[bool, int]:
    """
    验证 PassKey 并更新使用时间和签名计数

    :param credential: 凭证字典
    :param challenge: 挑战值
    :param passkey: PassKey 对象
    :return: (验证是否成功, 新的签名计数)
    """
    success, new_sign_count = PassKeyHelper.verify_authentication_response(
        credential=credential,
        expected_challenge=challenge,
        credential_public_key=passkey.public_key,
        credential_current_sign_count=passkey.sign_count,
        expected_origin=expected_origin,
        expected_rp_id=expected_rp_id,
    )

    if success:
        success = service.compare_and_update_sign_count(
            passkey_id=passkey.id,
            expected_sign_count=int(passkey.sign_count or 0),
            sign_count=new_sign_count,
        )

    return success, new_sign_count


# 请求模型
class OtpVerifyRequest(_SchemaBaseModel):
    """
    OTP验证请求
    """

    uri: str = _Field(description="待绑定的 OTP 密钥 URI，包含用于本次校验和保存的密钥")
    otpPassword: str = _Field(description="用户输入的动态验证码")
    password: Optional[str] = _Field(
        default=None,
        description="已启用 OTP 时覆盖密钥所需的当前登录密码，首次绑定无需提供",
    )


class OtpDisableRequest(_SchemaBaseModel):
    """
    OTP禁用请求
    """

    password: str = _Field(description="当前用户的登录密码，用于确认关闭 OTP")


class PassKeyDeleteRequest(_SchemaBaseModel):
    """
    PassKey删除请求
    """

    passkey_id: int = _Field(description="要删除的通行密钥记录主键")
    password: str = _Field(description="当前用户的登录密码，用于确认删除")


# OTP 相关接口
@router.post(
    "/otp/generate",
    summary="生成 OTP 验证 URI",
    response_model=_SchemaResponse[_SchemaOtpGenerateData],
)
def otp_generate(
    current_user: Annotated[ApiPrincipal, Depends(get_current_active_user)],
) -> Any:
    """
    生成 OTP 密钥及对应的 URI
    """
    secret, uri = OtpUtils.generate_secret_key(current_user.name)
    return _SchemaResponse(success=secret != "", data={"secret": secret, "uri": uri})


@router.post("/otp/verify", summary="绑定并验证 OTP", response_model=_SchemaResponse[None])
async def otp_verify(
    data: OtpVerifyRequest,
    service: UserService = Depends(get_user_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    验证用户输入的 OTP 码，验证通过后正式开启 OTP 验证
    """
    # 已启用 OTP 的用户覆盖密钥属于敏感操作，需要再次校验当前登录密码
    if getattr(current_user, "is_otp", False):
        if not data.password or not await service.verify_password(current_user.id, data.password):
            return _SchemaResponse(success=False, message="密码错误")
    if not OtpUtils.is_legal(data.uri, data.otpPassword):
        return _SchemaResponse(success=False, message="验证码错误")
    await service.update_otp(
        current_user.name,
        True,
        OtpUtils.get_secret(data.uri),
    )
    return _SchemaResponse(success=True)


@router.post(
    "/otp/disable",
    summary="关闭当前用户的 OTP 验证",
    response_model=_SchemaResponse[None],
)
async def otp_disable(
    data: OtpDisableRequest,
    service: UserService = Depends(get_user_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    关闭当前用户的 OTP 验证功能
    """
    # 验证密码
    if not await service.verify_password(current_user.id, data.password):
        return _SchemaResponse(success=False, message="密码错误")
    await service.update_otp(current_user.name, False, "")
    return _SchemaResponse(success=True)


# PassKey 相关接口
class PassKeyRegistrationStart(_SchemaBaseModel):
    """
    PassKey注册开始请求
    """

    name: str = _Field(default="通行密钥", description="待注册通行密钥的显示名称，默认通行密钥")
    password: str = _Field(description="当前用户的登录密码，用于确认新增敏感凭据")


class PassKeyRegistrationFinish(_SchemaBaseModel):
    """
    PassKey注册完成请求
    """

    credential: dict[str, _SchemaJsonData] = _Field(description="浏览器返回的 WebAuthn 注册凭据对象")
    transaction_token: str = _Field(description="注册开始时签发的挑战事务令牌")
    name: str = _Field(default="通行密钥", description="注册成功后保存的通行密钥显示名称，默认通行密钥")


class PassKeyAuthenticationStart(_SchemaBaseModel):
    """
    PassKey认证开始请求
    """

    username: Optional[str] = _Field(default=None, description="要登录的账号名称；None 或空字符串表示使用可发现凭据进行无用户名认证")


class PassKeyAuthenticationFinish(_SchemaBaseModel):
    """
    PassKey认证完成请求
    """

    credential: dict[str, _SchemaJsonData] = _Field(description="浏览器返回的 WebAuthn 认证断言对象")
    transaction_token: str = _Field(description="认证开始时签发的挑战事务令牌")


class NativePasskeyRegistrationStart(_SchemaBaseModel):
    """
    当前已登录用户发起固定 RP 的原生通行密钥注册。
    """

    name: str = _Field(default="通行密钥", max_length=100, description="注册后显示的通行密钥名称")
    platform: NativePasskeyPlatform = _Field(description="原生客户端平台标识")
    instance_url: str = _Field(min_length=1, max_length=2048, description="App 当前选择的实例入口，必须已由管理员声明")
    password: str = _Field(description="当前用户的登录密码，用于确认新增敏感凭据")


class NativePasskeyRegistrationFinish(_SchemaBaseModel):
    """
    提交系统原生认证器生成的固定 RP 注册凭据。
    """

    credential: dict[str, _SchemaJsonData] = _Field(description="系统原生认证器返回的 WebAuthn 注册凭据对象")
    transaction_token: str = _Field(description="注册开始时签发的一次性挑战事务令牌")


class NativePasskeyAuthenticationStart(_SchemaBaseModel):
    """
    为指定原生平台生成固定 RP 登录选项。
    """

    username: Optional[str] = _Field(default=None, description="可选的本地账号名称")
    platform: NativePasskeyPlatform = _Field(description="原生客户端平台标识")
    instance_url: str = _Field(min_length=1, max_length=2048, description="App 当前选择的实例入口，必须已由管理员声明")


class NativePasskeyAuthenticationFinish(_SchemaBaseModel):
    """
    提交系统原生认证器生成的一次性登录断言。
    """

    credential: dict[str, _SchemaJsonData] = _Field(description="系统原生认证器返回的 WebAuthn 认证断言对象")
    transaction_token: str = _Field(description="认证开始时签发的一次性挑战事务令牌")


def _native_credentials(passkeys: list[Any]) -> list[Any]:
    """
    仅返回固定官方 RP 注册的凭据，避免与实例域名网页凭据混用。
    """
    return [passkey for passkey in passkeys if getattr(passkey, "rp_id", None) == NATIVE_PASSKEY_RP_ID]


def _legacy_credentials(passkeys: list[Any]) -> list[Any]:
    """
    仅返回历史实例域名 RP 注册的凭据，保持旧网页认证边界。
    """
    return [passkey for passkey in passkeys if getattr(passkey, "rp_id", None) is None]


@router.post(
    "/passkey/register/start",
    summary="开始注册 PassKey",
    response_model=_SchemaResponse[_SchemaPasskeyStartData],
)
async def passkey_register_start(
    passkey_req: PassKeyRegistrationStart,
    current_user: Annotated[ApiPrincipal, Depends(get_current_active_user_async)],
    service: PasskeyService = Depends(get_passkey_service),
    user_service: UserService = Depends(get_user_service),
) -> Any:
    """
    开始注册 PassKey - 生成注册选项

    新增敏感凭据前校验当前登录密码，防止仅凭会话令牌注册通行密钥。
    """
    # 验证密码
    if not await user_service.verify_password(current_user.id, passkey_req.password):
        return _SchemaResponse(success=False, message="密码错误")
    try:
        # 获取用户已有的PassKey
        existing_passkeys = _legacy_credentials(service.list_by_user_id(current_user.id))
        existing_credentials = (
            _build_credential_list(existing_passkeys) if existing_passkeys else None
        )

        # 生成注册选项
        options_json, challenge = PassKeyHelper.generate_registration_options(
            user_id=current_user.id,
            username=current_user.name,
            display_name=getattr(current_user, "settings", {}).get("nickname")
            if getattr(current_user, "settings", None)
            else None,
            existing_credentials=existing_credentials,
        )

        transaction_token = PasskeyChallengeStore.issue(
            challenge=challenge,
            purpose="registration",
            user_id=current_user.id,
        )
        return _SchemaResponse(
            success=True,
            data={
                "options": json.loads(options_json),
                "transaction_token": transaction_token,
            },
        )
    except Exception as e:
        logger.error(f"生成PassKey注册选项失败: {e}")
        return _SchemaResponse(success=False, message=f"生成注册选项失败: {str(e)}")


@router.post(
    "/passkey/register/finish",
    summary="完成注册 PassKey",
    response_model=_SchemaResponse[None],
)
def passkey_register_finish(
    passkey_req: PassKeyRegistrationFinish,
    current_user: Annotated[ApiPrincipal, Depends(get_current_active_user)],
    service: PasskeyService = Depends(get_passkey_service),
) -> Any:
    """
    完成注册 PassKey - 验证并保存凭证
    """
    try:
        challenge_state = PasskeyChallengeStore.consume(
            transaction_token=passkey_req.transaction_token,
            purpose="registration",
        )
        if (
            not challenge_state
            or challenge_state.client != "web"
            or challenge_state.rp_id is not None
            or challenge_state.user_id != current_user.id
        ):
            return _SchemaResponse(
                success=False,
                message="注册请求已失效，请重新发起注册",
            )

        # 验证注册响应
        credential_id, public_key, sign_count, aaguid = (
            PassKeyHelper.verify_registration_response(
                credential=passkey_req.credential,
                expected_challenge=challenge_state.challenge,
            )
        )

        # 提取transports
        transports = None
        response_data = passkey_req.credential.get("response")
        if isinstance(response_data, dict):
            transport_data = response_data.get("transports")
            if isinstance(transport_data, list):
                transport_values = [item for item in transport_data if isinstance(item, str)]
                if len(transport_values) == len(transport_data):
                    transports = ",".join(transport_values)

        # 保存到数据库
        service.create({
            "user_id": current_user.id,
            "credential_id": credential_id,
            "public_key": public_key,
            "sign_count": sign_count,
            "name": passkey_req.name or "通行密钥",
            "aaguid": aaguid,
            "transports": transports,
        })

        logger.info(f"用户 {current_user.name} 成功注册PassKey: {passkey_req.name}")

        return _SchemaResponse(success=True, message="通行密钥注册成功")
    except PassKeyRegistrationOriginMismatchError:
        return _SchemaResponse(
            success=False,
            message="访问域名与系统配置不一致，请使用配置的域名重试",
        )
    except PassKeyRegistrationVerificationError:
        return _SchemaResponse(
            success=False,
            message="通行密钥注册验证失败，请重新发起注册后重试",
        )
    except Exception as e:
        logger.error(f"注册PassKey失败: {e}")
        return _SchemaResponse(success=False, message="通行密钥注册失败，请稍后重试")


@router.post(
    "/passkey/authenticate/start",
    summary="开始 PassKey 认证",
    response_model=_SchemaResponse[_SchemaPasskeyStartData],
)
def passkey_authenticate_start(
    passkey_req: PassKeyAuthenticationStart = Body(...),
    service: PasskeyService = Depends(get_passkey_service),
) -> Any:
    """
    开始 PassKey 认证 - 生成认证选项
    """
    try:
        existing_credentials = None
        user_id = None

        # 如果指定了用户名，只允许该用户的PassKey
        if passkey_req.username:
            user = get_configured_user_name_lookup()(passkey_req.username)
            existing_passkeys = _legacy_credentials(service.list_by_user_id(user.id)) if user else None

            if not user or not existing_passkeys:
                return _SchemaResponse(success=False, message="认证失败")

            existing_credentials = _build_credential_list(existing_passkeys)
            user_id = user.id

        # 生成认证选项
        options_json, challenge = PassKeyHelper.generate_authentication_options(
            existing_credentials=existing_credentials
        )

        transaction_token = PasskeyChallengeStore.issue(
            challenge=challenge,
            purpose="authentication",
            user_id=user_id,
        )
        return _SchemaResponse(
            success=True,
            data={
                "options": json.loads(options_json),
                "transaction_token": transaction_token,
            },
        )
    except Exception as e:
        logger.error(f"生成PassKey认证选项失败: {e}")
        return _SchemaResponse(success=False, message="认证失败")


@router.post(
    "/passkey/authenticate/finish",
    summary="完成 PassKey 认证",
    response_model=_SchemaToken,
    openapi_extra={RAW_RESPONSE_OPENAPI_KEY: True},
)
def passkey_authenticate_finish(
    request: Request,
    response: Response,
    passkey_req: PassKeyAuthenticationFinish,
    service: PasskeyService = Depends(get_passkey_service),
) -> Any:
    """
    完成 PassKey 认证 - 验证凭证并返回 token
    """
    try:
        challenge_state = PasskeyChallengeStore.consume(
            transaction_token=passkey_req.transaction_token,
            purpose="authentication",
        )
        if not challenge_state or challenge_state.client != "web" or challenge_state.rp_id is not None:
            raise HTTPException(status_code=401, detail="认证请求已失效")

        # 提取并标准化凭证ID
        try:
            credential_id = _extract_and_standardize_credential_id(
                passkey_req.credential
            )
        except ValueError as e:
            logger.warning(f"PassKey认证失败，提供的凭证无效: {e}")
            raise HTTPException(status_code=401, detail="认证失败")

        # 查找PassKey并获取用户
        passkey = service.get_by_credential_id(credential_id)
        user = get_configured_user_id_lookup()(passkey.user_id) if passkey else None
        if not passkey or getattr(passkey, "rp_id", None) is not None or not user or not user.is_active:
            raise HTTPException(status_code=401, detail="认证失败")
        if challenge_state.user_id is not None and challenge_state.user_id != user.id:
            raise HTTPException(status_code=401, detail="认证失败")

        # 验证认证响应并更新
        success, _ = _verify_passkey_and_update(
            credential=passkey_req.credential,
            challenge=challenge_state.challenge,
            passkey=passkey,
            service=service,
        )

        if not success:
            raise HTTPException(status_code=401, detail="认证失败")

        logger.info(f"用户 {user.name} 通过PassKey认证成功")

        # 生成token
        token = get_configured_auth_service().build_token_response(user)
        set_or_refresh_resource_token_cookie(
            request,
            response,
            _SchemaTokenPayload(
                sub=user.id,
                username=user.name,
                super_user=user.is_superuser,
                level=token.level,
                purpose="authentication",
            ),
        )
        return token
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"PassKey认证失败: {e}")
        raise HTTPException(status_code=401, detail="认证失败")


@router.get(
    "/passkey/native/status",
    summary="查询固定 RP 原生通行密钥状态",
    response_model=_SchemaResponse[_SchemaNativePasskeyStatusData],
)
def native_passkey_status(
    platform: NativePasskeyPlatform,
    service: PasskeyService = Depends(get_passkey_service),
    instance_url: Optional[str] = None,
) -> Any:
    """
    返回平台 Origin 配置、实例入口核验结果与本实例原生凭据可用状态，不返回任何凭据资料。
    """
    reason = PassKeyHelper.native_status_reason(platform, instance_url=instance_url)
    available = reason is None
    enabled = available and bool(_native_credentials(service.list()))
    return _SchemaResponse(
        success=True,
        data={"available": available, "enabled": enabled, "reason": reason},
    )


@router.post(
    "/passkey/native/instance",
    summary="确认当前原生通行密钥实例入口",
    response_model=_SchemaResponse[_SchemaNativePasskeyStatusData],
)
def confirm_native_passkey_instance(
    request: _SchemaNativePasskeyInstanceSetup,
    _: ApiPrincipal = Depends(get_current_active_superuser),
    service: PasskeyService = Depends(get_passkey_service),
) -> Any:
    """
    仅允许已认证管理员明确添加当前地址，不信任匿名 Host 或自动扩大白名单。

    :param request: 当前平台与管理员确认的完整实例地址
    :param _: 由鉴权依赖验证的管理员身份
    :param service: 当前业务实例的通行密钥服务
    :return: 确认后的原生通行密钥状态
    :raises HTTPException: 平台被禁用、地址无效或允许入口已达上限
    """
    if not PassKeyHelper.get_native_origins(request.platform):
        raise HTTPException(status_code=400, detail="当前平台尚未启用原生通行密钥")
    try:
        PassKeyHelper.confirm_native_instance_url(request.instance_url)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return native_passkey_status(request.platform, service, instance_url=request.instance_url)


@router.post(
    "/passkey/native/register/start",
    summary="开始注册原生通行密钥",
    response_model=_SchemaResponse[_SchemaPasskeyStartData],
)
async def native_passkey_register_start(
    passkey_req: NativePasskeyRegistrationStart,
    current_user: Annotated[ApiPrincipal, Depends(get_current_active_user_async)],
    service: PasskeyService = Depends(get_passkey_service),
    user_service: UserService = Depends(get_user_service),
) -> Any:
    """
    为当前已登录用户生成绑定官方 RP 与受信任平台 Origin 的注册挑战。

    新增敏感凭据前校验当前登录密码，防止仅凭会话令牌注册通行密钥。
    """
    # 验证密码
    if not await user_service.verify_password(current_user.id, passkey_req.password):
        return _SchemaResponse(success=False, message="密码错误")
    try:
        expected_origins = PassKeyHelper.get_native_origins(passkey_req.platform)
        if not expected_origins:
            return _SchemaResponse(success=False, message="该平台的原生通行密钥尚未配置")
        existing_passkeys = _native_credentials(service.list_by_user_id(current_user.id))
        user_handle = PassKeyHelper.native_user_handle(existing_passkeys)
        bound_challenge = PassKeyHelper.native_challenge(passkey_req.instance_url)
        options_json, challenge = PassKeyHelper.generate_registration_options(
            user_id=current_user.id,
            username=current_user.name,
            display_name=getattr(current_user, "settings", {}).get("nickname")
            if getattr(current_user, "settings", None)
            else None,
            existing_credentials=_build_credential_list(existing_passkeys),
            rp_id=NATIVE_PASSKEY_RP_ID,
            user_handle=user_handle,
            challenge=bound_challenge,
            user_verification="required",
        )
        transaction_token = PasskeyChallengeStore.issue(
            challenge=challenge,
            purpose="registration",
            user_id=current_user.id,
            client="native",
            rp_id=NATIVE_PASSKEY_RP_ID,
            platform=passkey_req.platform,
            expected_origins=tuple(expected_origins),
            user_handle=base64.urlsafe_b64encode(user_handle).decode("ascii").rstrip("="),
            credential_name=passkey_req.name.strip()[:100] or "通行密钥",
        )
        return _SchemaResponse(
            success=True,
            data={"options": json.loads(options_json), "transaction_token": transaction_token},
        )
    except ValueError:
        return _SchemaResponse(success=False, message="请将当前实例地址加入 APP_DOMAIN 或 PASSKEY_NATIVE_INSTANCE_URLS")
    except Exception as error:
        logger.error(f"生成原生通行密钥注册选项失败: {type(error).__name__}")
        return _SchemaResponse(success=False, message="生成注册选项失败，请稍后重试")


@router.post(
    "/passkey/native/register/finish",
    summary="完成原生通行密钥注册",
    response_model=_SchemaResponse[None],
)
def native_passkey_register_finish(
    passkey_req: NativePasskeyRegistrationFinish,
    current_user: Annotated[ApiPrincipal, Depends(get_current_active_user)],
    service: PasskeyService = Depends(get_passkey_service),
) -> Any:
    """
    验证原生注册响应，并把固定 RP 凭据写入当前实例和当前用户。
    """
    try:
        challenge_state = PasskeyChallengeStore.consume(
            transaction_token=passkey_req.transaction_token,
            purpose="registration",
        )
        if (
            not challenge_state
            or challenge_state.client != "native"
            or challenge_state.rp_id != NATIVE_PASSKEY_RP_ID
            or challenge_state.user_id != current_user.id
            or challenge_state.platform is None
            or not challenge_state.user_handle
        ):
            return _SchemaResponse(success=False, message="注册请求已失效，请重新发起注册")
        expected_origins = [
            origin for origin in challenge_state.expected_origins
            if origin in PassKeyHelper.get_native_origins(challenge_state.platform)
        ]
        if not expected_origins:
            return _SchemaResponse(success=False, message="该平台的原生通行密钥尚未配置")

        credential_id, public_key, sign_count, aaguid = PassKeyHelper.verify_registration_response(
            credential=passkey_req.credential,
            expected_challenge=challenge_state.challenge,
            expected_origin=expected_origins,
            expected_rp_id=NATIVE_PASSKEY_RP_ID,
        )
        response_data = passkey_req.credential.get("response")
        transport_data = response_data.get("transports") if isinstance(response_data, dict) else None
        transports = (
            ",".join(item for item in transport_data if isinstance(item, str))
            if isinstance(transport_data, list) and all(isinstance(item, str) for item in transport_data)
            else None
        )
        service.create({
            "user_id": current_user.id,
            "credential_id": credential_id,
            "public_key": public_key,
            "sign_count": sign_count,
            "name": challenge_state.credential_name,
            "aaguid": aaguid,
            "transports": transports,
            "rp_id": NATIVE_PASSKEY_RP_ID,
            "platform": challenge_state.platform,
            "user_handle": challenge_state.user_handle,
        })
        logger.info(f"用户 {current_user.name} 成功注册原生通行密钥")
        return _SchemaResponse(success=True, message="原生通行密钥注册成功")
    except PassKeyRegistrationOriginMismatchError:
        return _SchemaResponse(success=False, message="原生认证器来源不受信任，无法完成注册")
    except PassKeyRegistrationVerificationError:
        return _SchemaResponse(success=False, message="通行密钥注册验证失败，请重新发起注册后重试")
    except Exception as error:
        logger.error(f"注册原生通行密钥失败: {type(error).__name__}")
        return _SchemaResponse(success=False, message="通行密钥注册失败，请稍后重试")


@router.post(
    "/passkey/native/authenticate/start",
    summary="开始原生通行密钥认证",
    response_model=_SchemaResponse[_SchemaPasskeyStartData],
)
def native_passkey_authenticate_start(
    passkey_req: NativePasskeyAuthenticationStart,
    service: PasskeyService = Depends(get_passkey_service),
) -> Any:
    """
    只向原生认证器提供当前实例 fixed RP 凭据的允许列表。
    """
    try:
        expected_origins = PassKeyHelper.get_native_origins(passkey_req.platform)
        if not expected_origins:
            return _SchemaResponse(success=False, message="该平台的原生通行密钥尚未配置")
        normalized_username = (passkey_req.username or "").strip()
        user_id = None
        if normalized_username:
            user = get_configured_user_name_lookup()(normalized_username)
            passkeys = _native_credentials(service.list_by_user_id(user.id)) if user else []
            if not user or not passkeys:
                return _SchemaResponse(success=False, message="认证失败")
            user_id = user.id
        else:
            passkeys = _native_credentials(service.list())
            if not passkeys:
                return _SchemaResponse(success=False, message="认证失败")

        options_json, challenge = PassKeyHelper.generate_authentication_options(
            existing_credentials=_build_credential_list(passkeys),
            rp_id=NATIVE_PASSKEY_RP_ID,
            user_verification="required",
            challenge=PassKeyHelper.native_challenge(passkey_req.instance_url),
        )
        transaction_token = PasskeyChallengeStore.issue(
            challenge=challenge,
            purpose="authentication",
            user_id=user_id,
            client="native",
            rp_id=NATIVE_PASSKEY_RP_ID,
            platform=passkey_req.platform,
            expected_origins=tuple(expected_origins),
            credential_ids=tuple(passkey.credential_id for passkey in passkeys),
        )
        return _SchemaResponse(
            success=True,
            data={"options": json.loads(options_json), "transaction_token": transaction_token},
        )
    except Exception as error:
        logger.error(f"生成原生通行密钥认证选项失败: {type(error).__name__}")
        return _SchemaResponse(success=False, message="认证失败")


@router.post(
    "/passkey/native/authenticate/finish",
    summary="完成原生通行密钥认证",
    response_model=_SchemaToken,
    openapi_extra={RAW_RESPONSE_OPENAPI_KEY: True},
)
def native_passkey_authenticate_finish(
    request: Request,
    response: Response,
    passkey_req: NativePasskeyAuthenticationFinish,
    service: PasskeyService = Depends(get_passkey_service),
) -> Any:
    """
    使用挑战绑定的平台 Origin 和固定 RP 验证断言，再签发当前实例令牌。
    """
    try:
        challenge_state = PasskeyChallengeStore.consume(
            transaction_token=passkey_req.transaction_token,
            purpose="authentication",
        )
        if (
            not challenge_state
            or challenge_state.client != "native"
            or challenge_state.rp_id != NATIVE_PASSKEY_RP_ID
            or challenge_state.platform is None
        ):
            raise HTTPException(status_code=401, detail="认证请求已失效")
        expected_origins = [
            origin for origin in challenge_state.expected_origins
            if origin in PassKeyHelper.get_native_origins(challenge_state.platform)
        ]
        if not expected_origins:
            raise HTTPException(status_code=401, detail="认证失败")

        try:
            credential_id = _extract_and_standardize_credential_id(passkey_req.credential)
        except ValueError as error:
            logger.warning(f"原生 PassKey 认证失败，凭据无效: {type(error).__name__}")
            raise HTTPException(status_code=401, detail="认证失败") from error

        if credential_id not in challenge_state.credential_ids:
            raise HTTPException(status_code=401, detail="认证失败")

        passkey = service.get_by_credential_id(credential_id)
        user = get_configured_user_id_lookup()(passkey.user_id) if passkey else None
        if (
            not passkey
            or getattr(passkey, "rp_id", None) != NATIVE_PASSKEY_RP_ID
            or not user
            or not user.is_active
        ):
            raise HTTPException(status_code=401, detail="认证失败")
        if challenge_state.user_id is not None and challenge_state.user_id != user.id:
            raise HTTPException(status_code=401, detail="认证失败")

        response_data = passkey_req.credential.get("response")
        user_handle = response_data.get("userHandle") if isinstance(response_data, dict) else None
        if user_handle is not None and user_handle != getattr(passkey, "user_handle", None):
            raise HTTPException(status_code=401, detail="认证失败")

        success, _ = _verify_passkey_and_update(
            credential=passkey_req.credential,
            challenge=challenge_state.challenge,
            passkey=passkey,
            service=service,
            expected_origin=expected_origins,
            expected_rp_id=NATIVE_PASSKEY_RP_ID,
        )
        if not success:
            raise HTTPException(status_code=401, detail="认证失败")

        logger.info(f"用户 {user.name} 通过原生 PassKey 认证成功")
        token = get_configured_auth_service().build_token_response(user)
        set_or_refresh_resource_token_cookie(
            request,
            response,
            _SchemaTokenPayload(
                sub=user.id,
                username=user.name,
                super_user=user.is_superuser,
                level=token.level,
                purpose="authentication",
            ),
        )
        return token
    except HTTPException:
        raise
    except Exception as error:
        logger.error(f"原生 PassKey 认证失败: {type(error).__name__}")
        raise HTTPException(status_code=401, detail="认证失败") from error


@router.get(
    "/passkey/list",
    summary="获取当前用户的 PassKey 列表",
    response_model=_SchemaResponse[list[_SchemaPasskeyInfo]],
    openapi_extra={COLLECTION_TOTAL_OPENAPI_KEY: True},
)
def passkey_list(
    current_user: Annotated[ApiPrincipal, Depends(get_current_active_user)],
    response: Response = None,  # type: ignore[assignment]
    service: PasskeyService = Depends(get_passkey_service),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    获取当前用户的所有 PassKey
    """
    try:
        page, count = resolve_compatible_pagination(page, count)
        passkeys = service.list_by_user_id(current_user.id, page=page, count=count)
        if response is not None:
            response.headers[COLLECTION_TOTAL_HEADER] = str(
                service.count_by_user_id(current_user.id)
            )

        key_list = (
            [
                {
                    "id": pk.id,
                    "name": pk.name,
                    "created_at": pk.created_at.isoformat() if pk.created_at else None,
                    "last_used_at": pk.last_used_at.isoformat()
                    if pk.last_used_at
                    else None,
                    "aaguid": pk.aaguid,
                    "transports": pk.transports,
                    "client": "native" if getattr(pk, "rp_id", None) == NATIVE_PASSKEY_RP_ID else "web",
                    "platform": getattr(pk, "platform", None),
                }
                for pk in passkeys
            ]
            if passkeys
            else []
        )

        return _SchemaResponse(success=True, data=key_list)
    except Exception as e:
        logger.error(f"获取PassKey列表失败: {e}")
        return _SchemaResponse(success=False, message=f"获取列表失败: {str(e)}")


@router.post(
    "/passkey/delete",
    summary="删除 PassKey",
    response_model=_SchemaResponse[None],
)
async def passkey_delete(
    data: PassKeyDeleteRequest,
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
    service: PasskeyService = Depends(get_passkey_service),
    user_service: UserService = Depends(get_user_service),
) -> Any:
    """
    删除指定的 PassKey
    """
    try:
        # 验证密码
        if not await user_service.verify_password(current_user.id, data.password):
            return _SchemaResponse(success=False, message="密码错误")

        success = service.delete_by_id(data.passkey_id, current_user.id)

        if success:
            logger.info(f"用户 {current_user.name} 删除了PassKey: {data.passkey_id}")
            return _SchemaResponse(success=True, message="通行密钥已删除")
        else:
            return _SchemaResponse(success=False, message="通行密钥不存在或无权删除")
    except Exception as e:
        logger.error(f"删除PassKey失败: {e}")
        return _SchemaResponse(success=False, message=f"删除失败: {str(e)}")
