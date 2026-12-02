"""
用户个人 MCP API 密钥记录；完整密钥明文绝不落库，仅保存单向摘要、作用域约束与展示前缀。
"""

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, get_id_column


class McpApiKey(Base):
    """
    每用户独立的个人 MCP API 密钥记录，删除账号时级联清除并额外核验不可变 owner。
    """

    id = get_id_column()
    # 随机密钥 UUID，不以数据库自增主键暴露外部标识。
    key_id: Mapped[str] = mapped_column(String(36), nullable=False)
    # 归属账号主键，外键不代替运行期不可变身份校验。
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    # 数据库分配的不可变账号身份，阻止删号重建或主键复用后继承旧密钥。
    owner: Mapped[str] = mapped_column(String(32), nullable=False)
    # 用户自定义的密钥备注名称，用于区分不同 MCP 客户端。
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # 脱敏后的展示前缀（仅含令牌前部标识，不含随机密钥主体）。
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    # 完整个人 MCP API 密钥的 SHA-256 十六进制摘要。
    secret_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    # 是否将本密钥限制为只读模式；开启后禁止任何写入与原生管理员工具。
    read_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 可选权限分类子集（规范逗号分隔，如 discovery,search,subscribe）；为空表示继承账号实时权限。
    scopes: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 创建时间的 UTC Unix 秒。
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    # 可选过期时间的 UTC Unix 秒；为空表示未设到期时间。
    expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 最近一次通过 MCP 认证的 UTC Unix 秒；尚未使用时为空。
    last_used_at: Mapped[float | None] = mapped_column(Float, nullable=True)

    __table_args__ = (
        UniqueConstraint("key_id", name="uq_mcpapikey_key_id"),
        Index("ix_mcpapikey_user_id", "user_id"),
        Index("ix_mcpapikey_owner", "owner"),
    )
