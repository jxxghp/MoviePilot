"""
用户个人 MCP API 密钥管理接口的请求与响应模型。
"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

McpKeyScope = Literal["discovery", "search", "subscribe", "manage"]


class McpApiKeyCreateRequest(BaseModel):
    """
    当前登录用户创建个人 MCP API 密钥的请求载荷。
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="便于区分客户端用途的密钥名称，去除首尾空白后长度须为 1 至 64 个字符",
    )
    expires_in_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="可选有效天数，范围 1 至 3650 天；省略或为空表示永不过期",
    )
    read_only: bool = Field(
        default=False,
        description="是否开启只读模式；开启后仅允许安全只读操作，即使归属超级管理员也禁止写入与原生管理员工具",
    )
    scopes: list[McpKeyScope] | None = Field(
        default=None,
        description="可选权限分类子集（discovery/search/subscribe/manage）；为空时继承账号实时权限，非空时取交集",
    )

    @field_validator("name")
    @classmethod
    def _normalize_name(cls, value: str) -> str:
        """
        去除名称首尾空白并拒绝纯空白名称。

        :param value: 请求提交的原始名称
        :return: 规范化后的非空名称
        :raises ValueError: 去除空白后为空字符串
        """
        normalized = value.strip()
        if not normalized:
            raise ValueError("密钥名称不能为空")
        return normalized

    @field_validator("scopes")
    @classmethod
    def _normalize_scopes(cls, value: list[McpKeyScope] | None) -> list[McpKeyScope] | None:
        """
        去重并按固定顺序规范化可选权限分类列表；空列表视为未限定（继承账号实时权限）。

        :param value: 请求提交的可选权限分类列表
        :return: 规范化后的非空分类列表或 None
        """
        if not value:
            return None
        order: tuple[McpKeyScope, ...] = ("discovery", "search", "subscribe", "manage")
        selected = set(value)
        return [category for category in order if category in selected]


class McpApiKeyInfo(BaseModel):
    """
    单条个人 MCP API 密钥的脱敏元数据，不包含任何密钥明文或摘要。
    """

    key_id: UUID = Field(description="服务端生成的随机密钥唯一标识")
    name: str = Field(description="密钥备注名称")
    key_prefix: str = Field(description="脱敏展示前缀，仅用于客户端核对，无法用于认证")
    read_only: bool = Field(default=False, description="是否限制为只读模式")
    scopes: list[McpKeyScope] | None = Field(
        default=None,
        description="该密钥声明的权限分类子集；为空表示按归属账号实时权限生效",
    )
    created_at: float = Field(gt=0, allow_inf_nan=False, description="创建时间的 UTC Unix 秒")
    expires_at: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description="到期时间的 UTC Unix 秒；未设过期时为空",
    )
    last_used_at: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description="最近一次用于 MCP 认证的 UTC Unix 秒；尚未使用时为空",
    )
    is_expired: bool = Field(default=False, description="当前时刻该密钥是否已过期")


class McpApiKeyCreated(McpApiKeyInfo):
    """
    创建个人 MCP API 密钥成功后仅返回一次的响应，包含一次性明文密钥。
    """

    secret: str = Field(
        repr=False,
        description="仅在本次创建响应返回一次的完整个人 MCP API 密钥，须通过 X-API-KEY 或 Bearer 请求头发送",
    )
