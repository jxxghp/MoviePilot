"""
MCP 调用方身份归一化、Streamable HTTP 会话追踪与有界可检索审计日志存储。

为全局 ``API_TOKEN`` 与个人 ``mpm_`` MCP API 密钥提供统一的调用方归因：
1. 规范化并清洗 ``X-MCP-Client-Id``、``Mcp-Session-Id``、``User-Agent``、直连来源 IP
   与全局 ``API_TOKEN_LABEL``，防止控制字符注入日志或非法字符破坏 HTTP 头。
2. 维护有界线程安全的 Streamable HTTP 会话映射，按认证主体绑定隔离 ``Mcp-Session-Id``，
   把 ``initialize`` 阶段声明的 ``clientInfo`` 关联到后续 ``tools/call``。
3. 为全局 ``API_TOKEN`` 推导稳定的 ``mcp-api:...`` 会话标识，替代启动期随机 32 位 hex。
4. 以有界轮转 JSONL 文件（``mcp_audit.jsonl``）持久化脱敏 MCP 调用审计记录，并支持按
   写操作、调用方、工具、操作与时间窗口倒序检索。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast

from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting

# 客户端显式声明稳定标识的 HTTP 请求头。
MCP_CLIENT_ID_HEADER = "X-MCP-Client-Id"
# MCP Streamable HTTP 会话标识请求/响应头。
MCP_SESSION_ID_HEADER = "Mcp-Session-Id"
# 独立 MCP 审计日志文件名（存放在 LOG_PATH 下）。
MCP_AUDIT_LOG_FILENAME = "mcp_audit.jsonl"
# 单份审计日志文件上限（5 MiB）与保留轮转份数，确保磁盘占用有界。
MCP_AUDIT_MAX_BYTES = 5 * 1024 * 1024
MCP_AUDIT_BACKUP_COUNT = 5
# 审计查询默认与最大返回条数。
MCP_AUDIT_DEFAULT_QUERY_LIMIT = 50
MCP_AUDIT_MAX_QUERY_LIMIT = 200
# 进程内 MCP 会话缓存上限与空闲过期时间（24 小时）。
MCP_SESSION_MAX_ENTRIES = 1024
MCP_SESSION_TTL_SECONDS = 24 * 3600.0

_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._:@/-]{0,63}$")
_MCP_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_ASCII_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SLUG_INVALID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")

McpAuthMode = Literal["admin_integration", "user_key"]
McpTransport = Literal["jsonrpc", "rest"]


def sanitize_mcp_client_id(raw: str | None) -> str | None:
    """
    校验并规范化客户端通过 ``X-MCP-Client-Id`` 传入的稳定调用方标识。

    :param raw: 请求头中的原始客户端标识
    :return: 符合安全字符集与长度上限的标识；空值或非法值返回 None
    """
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or not _CLIENT_ID_RE.fullmatch(candidate):
        return None
    return candidate


def sanitize_mcp_session_id(raw: str | None) -> str | None:
    """
    校验并规范化 ``Mcp-Session-Id`` 请求头中的会话标识。

    :param raw: 请求头中的原始会话标识
    :return: 合法会话标识；空值或格式非法时返回 None
    """
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or not _MCP_SESSION_ID_RE.fullmatch(candidate):
        return None
    return candidate


def sanitize_mcp_label(raw: str | None, *, max_length: int = 64) -> str | None:
    """
    清洗客户端名称、版本或 ``API_TOKEN_LABEL`` 等展示文本，去除控制字符并限制长度。

    :param raw: 原始文本值
    :param max_length: 清洗后允许保留的最大字符数
    :return: 清洗后的单行文本；空值返回 None
    """
    if not isinstance(raw, str):
        return None
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return None
    return cleaned[:max_length]


def sanitize_user_agent(raw: str | None, *, max_length: int = 128) -> str | None:
    """
    清洗 ``User-Agent`` 请求头，防止换行或控制字符污染结构化日志。

    :param raw: 原始 ``User-Agent`` 头文本
    :param max_length: 保留的最大字符数
    :return: 清洗后的单行 ``User-Agent``；空值返回 None
    """
    return sanitize_mcp_label(raw, max_length=max_length)


def sanitize_client_ip(raw: str | None) -> str | None:
    """
    清洗直连客户端来源 IP 文本。

    :param raw: 直连连接对端主机地址（不信任可伪造的代理转发头）
    :return: 清洗后的 IP 字符串；缺失时返回 None
    """
    return sanitize_mcp_label(raw, max_length=64)


def stable_session_slug(raw: str | None, *, max_length: int = 32) -> str | None:
    """
    把任意名称或标签转换为确定性、ASCII 安全且无碰撞风险的会话片段。

    纯 ASCII 合法标识直接保留可读形式；含中文或特殊字符时附加短 SHA-256 摘要，
    既保证可放入 ``X-MoviePilot-Agent-Session`` HTTP 头，又避免不同标签折叠冲突。

    :param raw: 客户端名称或全局令牌标签
    :param max_length: 输出片段最大长度
    :return: ASCII 安全的稳定片段；输入为空时返回 None
    """
    cleaned = sanitize_mcp_label(raw, max_length=128)
    if not cleaned:
        return None
    hyphenated = _WHITESPACE_RE.sub("-", cleaned)
    if _ASCII_SLUG_RE.fullmatch(hyphenated) and len(hyphenated) <= max_length:
        return hyphenated
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]
    ascii_prefix = _SLUG_INVALID_RE.sub("-", cleaned).strip(".-_")
    prefix_budget = max(0, max_length - 9)
    if ascii_prefix and prefix_budget > 0:
        return f"{ascii_prefix[:prefix_budget]}-{digest}"
    return f"lbl-{digest}"


def get_api_token_label() -> str | None:
    """
    读取并清洗运行时配置的全局 ``API_TOKEN_LABEL``。

    :return: 已配置的清洗后标签；未配置时返回 None
    """
    raw = get_runtime_setting("API_TOKEN_LABEL", "")
    return sanitize_mcp_label(raw if isinstance(raw, str) else None)


def is_mcp_api_token_write_enabled() -> bool:
    """
    读取运行时开关 ``MCP_API_TOKEN_WRITE_ENABLE``，默认开启以保持向后兼容。

    :return: 允许全局 ``API_TOKEN`` 通过 MCP 执行写操作和敏感读取时返回 True
    """
    raw = get_runtime_setting("MCP_API_TOKEN_WRITE_ENABLE", True)
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(raw)


@dataclass(frozen=True, slots=True)
class McpSessionRecord:
    """
    一次 Streamable HTTP ``initialize`` 握手建立的 MCP 会话归因快照。

    :param mcp_session_id: 服务端签发的 ``Mcp-Session-Id``
    :param principal_binding: 绑定的认证主体键（``admin_integration`` 或 ``user_key:<id>``）
    :param client_name: 客户端在 ``clientInfo.name`` 中声明的名称
    :param client_version: 客户端在 ``clientInfo.version`` 中声明的版本
    :param client_id: 握手时通过 ``X-MCP-Client-Id`` 提供的稳定客户端标识
    :param token_label: 握手时全局 ``API_TOKEN_LABEL`` 快照
    :param client_ip: 握手时的直连客户端来源 IP
    :param user_agent: 握手时的客户端 ``User-Agent``
    :param created_at: 会话建立的单调时间戳
    :param last_seen: 最近一次活跃的单调时间戳
    """

    mcp_session_id: str
    principal_binding: str
    client_name: str | None = None
    client_version: str | None = None
    client_id: str | None = None
    token_label: str | None = None
    client_ip: str | None = None
    user_agent: str | None = None
    created_at: float = 0.0
    last_seen: float = 0.0


class McpSessionStore:
    """
    有界线程安全的进程内 MCP Streamable HTTP 会话映射表。

    会话记录与认证主体绑定：不同主体携带他人 ``Mcp-Session-Id`` 时不会命中，
    避免跨密钥或跨身份串用客户端元数据。
    """

    def __init__(
        self,
        *,
        max_entries: int = MCP_SESSION_MAX_ENTRIES,
        ttl_seconds: float = MCP_SESSION_TTL_SECONDS,
    ) -> None:
        """
        初始化会话容量上限与空闲过期时间。

        :param max_entries: 最多保留的活跃会话条数，超出按 LRU 淘汰
        :param ttl_seconds: 会话空闲过期时长（秒）
        """
        self._max_entries = max(1, int(max_entries))
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._sessions: OrderedDict[str, McpSessionRecord] = OrderedDict()

    def _prune_locked(self, now: float) -> None:
        """
        在持锁状态下移除已过期的旧会话。

        :param now: 当前单调时钟秒数
        """
        expired = [
            session_id
            for session_id, record in self._sessions.items()
            if now - record.last_seen > self._ttl_seconds
        ]
        for session_id in expired:
            self._sessions.pop(session_id, None)

    def create(
        self,
        *,
        principal_binding: str,
        client_name: str | None = None,
        client_version: str | None = None,
        client_id: str | None = None,
        token_label: str | None = None,
        client_ip: str | None = None,
        user_agent: str | None = None,
    ) -> McpSessionRecord:
        """
        签发一个新的 ``Mcp-Session-Id`` 并记录其客户端归因信息。

        :param principal_binding: 绑定的认证主体键
        :param client_name: 握手声明的客户端名称
        :param client_version: 握手声明的客户端版本
        :param client_id: 请求头声明的稳定客户端标识
        :param token_label: 全局令牌标签快照
        :param client_ip: 直连来源 IP
        :param user_agent: 清洗后的 ``User-Agent``
        :return: 新建的不可变会话记录
        """
        now = time.monotonic()
        record = McpSessionRecord(
            mcp_session_id=f"mcp_{secrets.token_urlsafe(18)}",
            principal_binding=principal_binding,
            client_name=sanitize_mcp_label(client_name),
            client_version=sanitize_mcp_label(client_version, max_length=32),
            client_id=sanitize_mcp_client_id(client_id),
            token_label=sanitize_mcp_label(token_label),
            client_ip=sanitize_client_ip(client_ip),
            user_agent=sanitize_user_agent(user_agent),
            created_at=now,
            last_seen=now,
        )
        with self._lock:
            self._prune_locked(now)
            while len(self._sessions) >= self._max_entries:
                self._sessions.popitem(last=False)
            self._sessions[record.mcp_session_id] = record
        return record

    def get(
        self,
        mcp_session_id: str | None,
        *,
        principal_binding: str,
    ) -> McpSessionRecord | None:
        """
        按认证主体绑定读取并续期已签发的 MCP 会话。

        :param mcp_session_id: 请求头中的 ``Mcp-Session-Id``
        :param principal_binding: 当前请求的认证主体键
        :return: 匹配且未过期的会话记录；未命中、已过期或主体不匹配时返回 None
        """
        normalized_id = sanitize_mcp_session_id(mcp_session_id)
        if not normalized_id:
            return None
        now = time.monotonic()
        with self._lock:
            record = self._sessions.get(normalized_id)
            if record is None:
                return None
            if now - record.last_seen > self._ttl_seconds:
                self._sessions.pop(normalized_id, None)
                return None
            if record.principal_binding != principal_binding:
                return None
            refreshed = McpSessionRecord(
                mcp_session_id=record.mcp_session_id,
                principal_binding=record.principal_binding,
                client_name=record.client_name,
                client_version=record.client_version,
                client_id=record.client_id,
                token_label=record.token_label,
                client_ip=record.client_ip,
                user_agent=record.user_agent,
                created_at=record.created_at,
                last_seen=now,
            )
            self._sessions[normalized_id] = refreshed
            self._sessions.move_to_end(normalized_id)
            return refreshed

    def delete(
        self,
        mcp_session_id: str | None,
        *,
        principal_binding: str,
    ) -> bool:
        """
        仅在认证主体匹配时删除指定的 MCP 会话记录。

        :param mcp_session_id: 请求头中的 ``Mcp-Session-Id``
        :param principal_binding: 当前请求的认证主体键
        :return: 命中并成功删除返回 True，否则返回 False
        """
        normalized_id = sanitize_mcp_session_id(mcp_session_id)
        if not normalized_id:
            return False
        with self._lock:
            record = self._sessions.get(normalized_id)
            if record is None or record.principal_binding != principal_binding:
                return False
            self._sessions.pop(normalized_id, None)
            return True

    def clear(self) -> None:
        """
        清空全部内存会话记录，供测试环境隔离使用。
        """
        with self._lock:
            self._sessions.clear()


def resolve_mcp_session_id(
    *,
    mode: McpAuthMode,
    key_id: str | None = None,
    client_id: str | None = None,
    session_record: McpSessionRecord | None = None,
    token_label: str | None = None,
) -> str:
    """
    为本次 MCP 请求解析稳定、可追踪且 ASCII 安全的服务端会话标识。

    个人密钥沿用 ``mcp-key:<key_id>`` 契约；全局 ``API_TOKEN`` 按以下优先级生成：
    1. 显式 ``X-MCP-Client-Id``（本次请求或已关联会话）→ ``mcp-api:<client_id>``
    2. 已关联的 ``Mcp-Session-Id``（带 ``clientInfo.name`` 时包含其安全片段）→
       ``mcp-api:<slug>:<sid12>`` 或 ``mcp-api:session:<sid12>``
    3. 已配置的 ``API_TOKEN_LABEL`` → ``mcp-api:<label_slug>``
    4. 默认回退 → ``mcp-api:global``

    :param mode: 认证模式
    :param key_id: 个人 MCP 密钥 UUID
    :param client_id: 当前请求清洗后的 ``X-MCP-Client-Id``
    :param session_record: 当前请求关联的 Streamable HTTP 会话记录
    :param token_label: 当前全局 ``API_TOKEN_LABEL``
    :return: 稳定的服务端会话标识，绝不返回裸随机 32 位 hex
    """
    if mode == "user_key" and key_id:
        return f"mcp-key:{key_id}"

    effective_client_id = client_id or (session_record.client_id if session_record else None)
    if effective_client_id:
        return f"mcp-api:{effective_client_id}"

    if session_record is not None:
        short_sid = session_record.mcp_session_id.removeprefix("mcp_")[:12]
        name_slug = stable_session_slug(session_record.client_name, max_length=24)
        if name_slug:
            return f"mcp-api:{name_slug}:{short_sid}"
        return f"mcp-api:session:{short_sid}"

    effective_label = token_label or None
    label_slug = stable_session_slug(effective_label, max_length=32)
    if label_slug:
        return f"mcp-api:{label_slug}"

    return "mcp-api:global"


@dataclass(frozen=True, slots=True)
class McpAuditEntry:
    """
    单条脱敏的 MCP 工具调用审计记录，不包含任何凭据或原始敏感参数。

    :param timestamp: 记录写入时的 UTC ISO-8601 时间戳
    :param invocation_id: 本次工具调用唯一标识，可与 ``agentinvocation`` 对账
    :param auth_mode: 认证模式（``admin_integration`` 或 ``user_key``）
    :param token_label: 全局 ``API_TOKEN_LABEL``（个人密钥模式下为 None）
    :param key_id: 个人 MCP 密钥 UUID（全局令牌模式下为 None）
    :param key_name: 个人 MCP 密钥名称（全局令牌模式下为 None）
    :param user_id: 个人密钥关联的本地用户主键
    :param username: 个人密钥关联的本地用户名
    :param session_id: 服务端推导的稳定会话标识（如 ``mcp-api:...`` / ``mcp-key:...``）
    :param mcp_session_id: 客户端携带的已验证 ``Mcp-Session-Id``
    :param client_id: 客户端声明的 ``X-MCP-Client-Id``
    :param client_name: ``initialize`` 阶段声明的 ``clientInfo.name``
    :param client_version: ``initialize`` 阶段声明的 ``clientInfo.version``
    :param client_ip: 直连客户端来源 IP
    :param user_agent: 清洗后的客户端 ``User-Agent``
    :param transport: 入口传输形态（``jsonrpc`` 或 ``rest``）
    :param tool_name: 被调用的 MCP 工具名称
    :param operation_id: ``moviepilot_api`` 的业务操作标识；其他工具为 None
    :param effect: 策略解析出的操作副作用类别
    :param is_write: 是否属于写操作或非只读副作用调用
    :param read_only: 本次主体是否处于只读约束模式
    :param outcome: 调用结果状态（如 ``executed``、``denied_read_only``、``failed``）
    :param duration_ms: 工具执行耗时（毫秒）
    :param input_summary: 经宿主脱敏器生成的有界参数摘要
    """

    timestamp: str
    invocation_id: str
    auth_mode: McpAuthMode
    token_label: str | None
    key_id: str | None
    key_name: str | None
    user_id: int | None
    username: str | None
    session_id: str
    mcp_session_id: str | None
    client_id: str | None
    client_name: str | None
    client_version: str | None
    client_ip: str | None
    user_agent: str | None
    transport: McpTransport
    tool_name: str
    operation_id: str | None
    effect: str
    is_write: bool
    read_only: bool
    outcome: str
    duration_ms: int
    input_summary: str

    def to_dict(self) -> dict[str, Any]:
        """
        序列化为可写入 JSONL 与 API 响应的标准字典。

        :return: 字段完整且可直接 JSON 编码的字典
        """
        return {
            "timestamp": self.timestamp,
            "invocation_id": self.invocation_id,
            "auth_mode": self.auth_mode,
            "token_label": self.token_label,
            "key_id": self.key_id,
            "key_name": self.key_name,
            "user_id": self.user_id,
            "username": self.username,
            "session_id": self.session_id,
            "mcp_session_id": self.mcp_session_id,
            "client_id": self.client_id,
            "client_name": self.client_name,
            "client_version": self.client_version,
            "client_ip": self.client_ip,
            "user_agent": self.user_agent,
            "transport": self.transport,
            "tool_name": self.tool_name,
            "operation_id": self.operation_id,
            "effect": self.effect,
            "is_write": self.is_write,
            "read_only": self.read_only,
            "outcome": self.outcome,
            "duration_ms": self.duration_ms,
            "input_summary": self.input_summary,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> McpAuditEntry | None:
        """
        从单行 JSON 对象反序列化审计记录；损坏或缺少必填字段时返回 None。

        :param payload: 解析自 JSONL 的映射对象
        :return: 合法的 ``McpAuditEntry`` 实例；字段无效时返回 None
        """
        auth_mode = payload.get("auth_mode")
        transport = payload.get("transport")
        timestamp = payload.get("timestamp")
        invocation_id = payload.get("invocation_id")
        session_id = payload.get("session_id")
        tool_name = payload.get("tool_name")
        effect = payload.get("effect")
        outcome = payload.get("outcome")
        if (
            auth_mode not in ("admin_integration", "user_key")
            or transport not in ("jsonrpc", "rest")
            or not isinstance(timestamp, str)
            or not isinstance(invocation_id, str)
            or not isinstance(session_id, str)
            or not isinstance(tool_name, str)
            or not isinstance(effect, str)
            or not isinstance(outcome, str)
        ):
            return None
        raw_user_id = payload.get("user_id")
        user_id = raw_user_id if type(raw_user_id) is int else None
        raw_duration = payload.get("duration_ms", 0)
        duration_ms = raw_duration if type(raw_duration) is int and raw_duration >= 0 else 0
        return cls(
            timestamp=timestamp,
            invocation_id=invocation_id,
            auth_mode=cast(McpAuthMode, auth_mode),
            token_label=_optional_str(payload.get("token_label")),
            key_id=_optional_str(payload.get("key_id")),
            key_name=_optional_str(payload.get("key_name")),
            user_id=user_id,
            username=_optional_str(payload.get("username")),
            session_id=session_id,
            mcp_session_id=_optional_str(payload.get("mcp_session_id")),
            client_id=_optional_str(payload.get("client_id")),
            client_name=_optional_str(payload.get("client_name")),
            client_version=_optional_str(payload.get("client_version")),
            client_ip=_optional_str(payload.get("client_ip")),
            user_agent=_optional_str(payload.get("user_agent")),
            transport=cast(McpTransport, transport),
            tool_name=tool_name,
            operation_id=_optional_str(payload.get("operation_id")),
            effect=effect,
            is_write=bool(payload.get("is_write", False)),
            read_only=bool(payload.get("read_only", False)),
            outcome=outcome,
            duration_ms=duration_ms,
            input_summary=_optional_str(payload.get("input_summary")) or "{}",
        )


def _optional_str(value: Any) -> str | None:
    """
    安全提取可选字符串字段，非字符串值视为 None。

    :param value: 待检查字段值
    :return: 原字符串或 None
    """
    return value if isinstance(value, str) else None


def _parse_iso_timestamp(raw: str) -> datetime:
    """
    解析 ISO-8601 时间戳并归一化为 UTC ``datetime``。

    :param raw: ISO-8601 时间字符串（支持 ``Z`` 后缀）
    :return: 带 UTC 时区信息的 ``datetime``
    :raises ValueError: 时间格式不合法时抛出
    """
    text = raw.strip()
    if not text:
        raise ValueError("时间戳不能为空")
    normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _matches_audit_filters(
    entry: McpAuditEntry,
    *,
    only_writes: bool,
    auth_mode: str | None,
    tool_name: str | None,
    operation_id: str | None,
    client_id: str | None,
    session_id: str | None,
    outcome: str | None,
    since_dt: datetime | None,
) -> bool:
    """
    判断单条审计记录是否满足全部查询过滤条件。

    :param entry: 反序列化后的审计记录
    :param only_writes: 是否仅保留写操作记录
    :param auth_mode: 认证模式过滤值
    :param tool_name: 工具名称过滤值
    :param operation_id: 业务操作标识过滤值
    :param client_id: 客户端标识过滤值
    :param session_id: 会话标识过滤值
    :param outcome: 执行结果过滤值
    :param since_dt: 起始时间下界（含边界，UTC）
    :return: 满足全部过滤条件返回 True
    """
    if only_writes and not entry.is_write:
        return False
    checks = (
        (auth_mode, entry.auth_mode),
        (tool_name, entry.tool_name),
        (operation_id, entry.operation_id),
        (client_id, entry.client_id),
        (session_id, entry.session_id),
        (outcome, entry.outcome),
    )
    if any(expected is not None and actual != expected for expected, actual in checks):
        return False
    if since_dt is None:
        return True
    try:
        return _parse_iso_timestamp(entry.timestamp) >= since_dt
    except ValueError:
        return False


class McpAuditStore:
    """
    基于有界轮转 JSONL 文件的 MCP 审计日志存储与检索器。

    所有写入均以 fail-open 方式执行，磁盘只读或 I/O 故障只输出告警，
    不阻断主流程中的 MCP 工具调用。
    """

    def __init__(
        self,
        *,
        log_path: Path | None = None,
        max_bytes: int = MCP_AUDIT_MAX_BYTES,
        backup_count: int = MCP_AUDIT_BACKUP_COUNT,
    ) -> None:
        """
        初始化审计日志文件路径与轮转上限。

        :param log_path: 显式指定审计文件绝对路径；为空时按运行期 ``LOG_PATH`` 动态解析
        :param max_bytes: 单份 JSONL 文件触发轮转的字节上限
        :param backup_count: 轮转后最多保留的历史文件份数
        """
        self._log_path = log_path
        self._max_bytes = max(1024, int(max_bytes))
        self._backup_count = max(0, int(backup_count))
        self._lock = threading.Lock()

    def _resolve_file_path(self) -> Path:
        """
        解析当前应读写的审计 JSONL 文件路径。

        :return: 审计日志文件的 ``Path`` 对象
        """
        if self._log_path is not None:
            return self._log_path
        log_dir = get_runtime_setting("LOG_PATH", None)
        if isinstance(log_dir, Path):
            return log_dir / MCP_AUDIT_LOG_FILENAME
        if isinstance(log_dir, str) and log_dir.strip():
            return Path(log_dir.strip()) / MCP_AUDIT_LOG_FILENAME
        return Path("config/logs") / MCP_AUDIT_LOG_FILENAME

    def _iter_audit_files(self, base_path: Path) -> list[Path]:
        """
        按从新到旧顺序列出主文件及全部轮转历史文件路径。

        :param base_path: 主审计日志文件路径
        :return: 从最新到最旧排列的候选文件路径列表
        """
        files = [base_path]
        for index in range(1, self._backup_count + 1):
            files.append(base_path.with_name(f"{base_path.name}.{index}"))
        return files

    def _rotate_locked(self, file_path: Path) -> None:
        """
        在持锁状态下按 ``.1`` 到 ``.N`` 顺序原子轮转审计文件。

        :param file_path: 主审计日志文件路径
        """
        if self._backup_count <= 0:
            file_path.unlink(missing_ok=True)
            return
        oldest = file_path.with_name(f"{file_path.name}.{self._backup_count}")
        oldest.unlink(missing_ok=True)
        for index in range(self._backup_count - 1, 0, -1):
            source = file_path.with_name(f"{file_path.name}.{index}")
            target = file_path.with_name(f"{file_path.name}.{index + 1}")
            if source.exists():
                os.replace(source, target)
        if file_path.exists():
            os.replace(file_path, file_path.with_name(f"{file_path.name}.1"))

    def append(self, entry: McpAuditEntry) -> bool:
        """
        将一条脱敏审计记录以 JSONL 追加落盘；超出单文件上限时自动轮转。

        :param entry: 待持久化的审计记录
        :return: 写入成功返回 True；发生 I/O 异常时输出告警并返回 False
        """
        line = json.dumps(entry.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
        encoded_size = len(line.encode("utf-8"))
        file_path = self._resolve_file_path()
        try:
            with self._lock:
                file_path.parent.mkdir(parents=True, exist_ok=True)
                if file_path.exists() and file_path.stat().st_size + encoded_size > self._max_bytes:
                    self._rotate_locked(file_path)
                with file_path.open("a", encoding="utf-8") as handle:
                    handle.write(line)
            return True
        except OSError as error:
            logger.warning(f"写入 MCP 审计日志失败: path={file_path}, error={type(error).__name__}")
            return False

    def query(
        self,
        *,
        only_writes: bool = False,
        auth_mode: str | None = None,
        tool_name: str | None = None,
        operation_id: str | None = None,
        client_id: str | None = None,
        session_id: str | None = None,
        outcome: str | None = None,
        since: str | None = None,
        limit: int = MCP_AUDIT_DEFAULT_QUERY_LIMIT,
    ) -> tuple[list[McpAuditEntry], bool]:
        """
        按时间倒序跨主文件与轮转备份检索审计记录。

        :param only_writes: True 时仅返回写操作或非只读调用
        :param auth_mode: 可选认证模式筛选
        :param tool_name: 可选工具名称筛选
        :param operation_id: 可选业务操作标识筛选
        :param client_id: 可选 ``X-MCP-Client-Id`` 筛选
        :param session_id: 可选服务端会话标识筛选
        :param outcome: 可选调用结果筛选
        :param since: 可选 ISO-8601 起始时间下界（含边界）
        :param limit: 返回条数上限，自动钳位至 ``[1, 200]``
        :return: ``(匹配记录列表, 是否存在更早记录)`` 二元组
        :raises ValueError: ``since`` 不是合法 ISO-8601 时间戳时抛出
        """
        clamped_limit = max(1, min(int(limit), MCP_AUDIT_MAX_QUERY_LIMIT))
        since_dt = _parse_iso_timestamp(since) if since is not None else None
        base_path = self._resolve_file_path()
        matched: list[McpAuditEntry] = []

        with self._lock:
            for candidate in self._iter_audit_files(base_path):
                if not candidate.is_file():
                    continue
                try:
                    lines = candidate.read_text(encoding="utf-8").splitlines()
                except OSError as error:
                    logger.warning(f"读取 MCP 审计日志失败: path={candidate}, error={type(error).__name__}")
                    continue
                for raw_line in reversed(lines):
                    if not raw_line.strip():
                        continue
                    try:
                        parsed = json.loads(raw_line)
                    except ValueError:
                        continue
                    if not isinstance(parsed, Mapping):
                        continue
                    entry = McpAuditEntry.from_dict(parsed)
                    if entry is None:
                        continue
                    if not _matches_audit_filters(
                        entry,
                        only_writes=only_writes,
                        auth_mode=auth_mode,
                        tool_name=tool_name,
                        operation_id=operation_id,
                        client_id=client_id,
                        session_id=session_id,
                        outcome=outcome,
                        since_dt=since_dt,
                    ):
                        continue
                    matched.append(entry)
                    if len(matched) > clamped_limit:
                        return matched[:clamped_limit], True

        return matched, False


DEFAULT_MCP_SESSION_STORE = McpSessionStore()
DEFAULT_MCP_AUDIT_STORE = McpAuditStore()

__all__ = [
    "DEFAULT_MCP_AUDIT_STORE",
    "DEFAULT_MCP_SESSION_STORE",
    "MCP_AUDIT_BACKUP_COUNT",
    "MCP_AUDIT_DEFAULT_QUERY_LIMIT",
    "MCP_AUDIT_LOG_FILENAME",
    "MCP_AUDIT_MAX_BYTES",
    "MCP_AUDIT_MAX_QUERY_LIMIT",
    "MCP_CLIENT_ID_HEADER",
    "MCP_SESSION_ID_HEADER",
    "MCP_SESSION_MAX_ENTRIES",
    "MCP_SESSION_TTL_SECONDS",
    "McpAuditEntry",
    "McpAuditStore",
    "McpAuthMode",
    "McpSessionRecord",
    "McpSessionStore",
    "McpTransport",
    "get_api_token_label",
    "is_mcp_api_token_write_enabled",
    "resolve_mcp_session_id",
    "sanitize_client_ip",
    "sanitize_mcp_client_id",
    "sanitize_mcp_label",
    "sanitize_mcp_session_id",
    "sanitize_user_agent",
    "stable_session_slug",
]
