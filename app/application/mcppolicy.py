"""
MCP API 调度使用的副作用与授权合同。

这些类型只描述 MCP 入口需要的固定 API 操作，不包含 Agent 会话、模型或工具编排状态。
"""

from enum import Enum


class PrincipalRole(str, Enum):
    """固定 API 操作要求的最低主体角色。"""

    USER = "user"
    SYSTEM_ADMIN = "system_admin"


class ActionEffect(str, Enum):
    """固定 API 操作可能产生的副作用类别。"""

    SAFE_READ = "safe_read"
    SENSITIVE_READ = "sensitive_read"
    REVERSIBLE_WRITE = "reversible_write"
    DESTRUCTIVE_WRITE = "destructive_write"
    EXTERNAL_SIDE_EFFECT = "external_side_effect"


class ConfirmationMode(str, Enum):
    """固定 API 操作的确认要求。"""

    NONE = "none"
    REQUIRED = "required"


class RecoveryMode(str, Enum):
    """固定 API 操作的恢复或核对保证。"""

    NONE = "none"
    TRANSACTION = "transaction"
    BEFORE_STATE = "before_state"
    RECOVERABLE_DELETE = "recoverable_delete"
    IDEMPOTENT = "idempotent"
    RECONCILE = "reconcile"
    MANUAL_ONLY = "manual_only"


class ResultSensitivity(str, Enum):
    """固定 API 操作结果的敏感等级。"""

    NORMAL = "normal"
    PRIVATE = "private"
    SECRET = "secret"


__all__ = [
    "ActionEffect",
    "ConfirmationMode",
    "PrincipalRole",
    "RecoveryMode",
    "ResultSensitivity",
]
