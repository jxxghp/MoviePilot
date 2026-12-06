"""
存储授权 API 输出模型。
"""

from typing import Optional

from pydantic import BaseModel, Field
from pydantic import ConfigDict as _ConfigDict


class StorageQrCodeData(BaseModel):
    """
    云存储扫码授权二维码。
    """

    codeContent: Optional[str] = Field(default=None, description="二维码原始内容")
    codeUrl: Optional[str] = Field(default=None, description="二维码图片地址")


class StorageAuthUrlData(BaseModel):
    """
    云存储 OAuth 授权入口。
    """

    authUrl: str = Field(description="授权地址")
    state: str = Field(description="授权状态校验值")


class StorageLoginStatusData(BaseModel):
    """
    云存储扫码或 OAuth 登录状态。
    """

    status: int | str = Field(description="授权状态")
    tip: str = Field(description="状态提示")


class StorageOption(BaseModel):
    """
    前端选择控件可安全消费的存储摘要。
    """

    id: Optional[str] = Field(default=None, description="存储实例 ID；旧服务端可能不返回")
    name: str = Field(description="存储显示名称")
    type: str = Field(description="存储类型标识")


class StorageInstanceSettings(BaseModel):
    """
    存储卡片的身份、名称和排序输入，不接收或覆盖连接凭据。
    """

    model_config = _ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=48, description="不可变实例 ID；本地固定为 local")
    type: str = Field(min_length=1, description="不可变的存储提供方类型")
    name: str = Field(min_length=1, description="自定义显示名称")


class StorageCatalogOption(BaseModel):
    """
    前端新增存储和路径选择器可消费的存储类型目录项。
    """

    type: str = Field(description="存储类型标识")
    name: str = Field(description="存储原始显示名称")
    name_i18n: str = Field(description="按请求语言返回的显示名称")
    icon: str = Field(description="Vuetify 存储图标")
    remote: bool = Field(description="是否为远程存储")
