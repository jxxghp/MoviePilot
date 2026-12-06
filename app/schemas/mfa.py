"""
多因素认证 API 输出模型。
"""

from typing import Literal, Optional

from pydantic import BaseModel, Field, RootModel

from app.schemas.common import JsonData


class PasskeyOptions(RootModel[dict[str, JsonData]]):
    """
    浏览器 WebAuthn API 使用的动态选项。
    """


class OtpGenerateData(BaseModel):
    """
    OTP 绑定密钥和验证 URI。
    """

    secret: str = Field(description="OTP 密钥")
    uri: str = Field(description="OTP 验证 URI")


class PasskeyStartData(BaseModel):
    """
    PassKey 注册或认证的启动数据。
    """

    options: PasskeyOptions = Field(description="WebAuthn 选项")
    transaction_token: str = Field(description="一次性事务令牌")


class NativePasskeyStatusData(BaseModel):
    """
    指定原生平台的固定 RP 配置及本地凭据可用状态。
    """

    available: bool = Field(description="服务端是否配置了该平台的精确受信任 Origin 及允许的实例入口")
    enabled: bool = Field(description="当前实例是否已有该平台可使用的原生通行密钥")
    reason: Optional[str] = Field(
        default=None,
        description="不可用时的原因标识：platform_not_configured、instance_url_not_configured 或 instance_url_mismatch",
    )


class PasskeyInfo(BaseModel):
    """
    当前用户绑定的 PassKey 摘要。
    """

    id: int = Field(description="记录标识")
    name: str = Field(description="显示名称")
    created_at: Optional[str] = Field(default=None, description="创建时间")
    last_used_at: Optional[str] = Field(default=None, description="通行密钥最近使用时间")
    aaguid: Optional[str] = Field(default=None, description="验证器型号的全局唯一标识")
    transports: Optional[str] = Field(default=None, description="通行密钥支持的传输方式")
    client: str = Field(default="web", description="凭据注册方式：web 或 native")
    platform: Optional[str] = Field(default=None, description="原生凭据最初注册的平台")


class NativePasskeyInstanceSetup(BaseModel):
    """
    已认证管理员明确确认当前 App 的原生通行密钥入口。
    """

    platform: Literal["ios", "android", "harmony"] = Field(description="当前官方 App 的原生平台")
    instance_url: str = Field(min_length=1, max_length=2048, description="管理员在确认框中核对的完整实例入口")
