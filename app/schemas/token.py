"""
访问令牌、认证结果及令牌载荷的数据结构。
"""

from typing import Optional

from pydantic import BaseModel, Field

from app.schemas.user import UserPermissions


class MfaChallenge(BaseModel):
    """
    密码认证通过后需要继续完成的二次验证信息。
    """

    mfa_methods: list[str] = Field(default_factory=list, description="可用的二次验证方式")


class Token(BaseModel):
    """
    OAuth2 登录成功后返回的访问令牌。
    """

    access_token: str = Field(description="令牌")
    token_type: str = Field(description="令牌类型")
    super_user: bool = Field(description="超级用户")
    user_id: int = Field(description="用户ID")
    user_name: str = Field(description="用户名")
    avatar: Optional[str] = Field(default=None, description="头像")
    level: int = Field(default=1, description="权限级别")
    permissions: Optional[UserPermissions] = Field(default_factory=UserPermissions, description="详细权限")


class TokenPayload(BaseModel):
    """
    访问令牌中携带的用户身份与授权信息。
    """

    sub: Optional[int] = Field(default=None, description="用户ID")
    username: Optional[str] = Field(default=None, description="用户名")
    super_user: Optional[bool] = Field(default=None, description="超级用户")
    level: Optional[int] = Field(default=None, description="权限级别")
    purpose: Optional[str] = Field(default=None, description="令牌用途 authentication\\resource")
    agent_channel: Optional[str] = Field(
        default=None,
        description="宿主 Agent 签发令牌时绑定的消息渠道；仅宿主内部调用的令牌携带",
    )
    agent_channel_user: Optional[str] = Field(
        default=None,
        description="宿主 Agent 签发令牌时绑定的渠道发起用户标识；仅宿主内部调用的令牌携带",
    )
    agent_authorization_id: Optional[str] = Field(default=None, description="统一渠道成员身份；每次请求重新校验当前授权")
    agent_operation: Optional[str] = Field(default=None, description="当前受控业务操作，不得复用于其它 API")
    agent_method: Optional[str] = Field(default=None, description="本次内部 API 请求的固定 HTTP 方法")
    agent_path: Optional[str] = Field(default=None, description="本次内部 API 请求的固定路径，不含查询参数")
    mcp_key_scoped: Optional[bool] = Field(
        default=None,
        description="个人 MCP 密钥受限会话签发的内部令牌，超级管理员身份可能按密钥权限降权",
    )
