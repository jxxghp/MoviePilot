"""
QQ 的身份、配置与地址协议扩展；不决定成员角色、审批或业务权限。
"""

import re
from collections.abc import Mapping
from typing import Any

from app.domain.authorization import ChannelActor
from app.modules._base.channel import ChannelPlatformBase
from app.schemas.channel import (
    ChannelConnection,
    ChannelPlatformCapabilities,
    NotificationRule,
    NotificationTargetKind,
)
from app.schemas.message import Message, MessageAttachmentRead

_BROADCAST_TARGET_PRIORITIES = frozenset({"private", "group"})


class QQPlatform(ChannelPlatformBase):
    """
    由模块能力清单注册的平台事实及协议实现。
    """

    provider = "qqbot"
    channel = "QQ"
    attachment_schemes = ("qq",)
    private_forbidden_prefixes = ("group:", "gid#")
    private_forbidden_suffixes = ("@chatroom",)
    interaction = True
    binding_fields = ("qq_userid", "qq_openid")
    edit_fields = (
        "QQ_OPENID",
        "QQ_GROUP_OPENID",
        "QQ_APP_SECRET",
        "QQ_GROUP_CONTEXT",
        "QQ_TASK_RESULT_TO_GROUP",
        "QQ_BROADCAST_TARGET_PRIORITY",
    )
    public_fields = frozenset({"QQ_APP_ID"})
    write_only = frozenset({"QQ_APP_SECRET"})
    default_targets = (("QQ_GROUP_OPENID", "conversation"), ("QQ_OPENID", "user"))
    bound_targets = (
        ("qq_userid", "user", True),
        ("qq_openid", "user", True),
        ("qq_group_openid", "conversation", True),
        ("qq_group", "conversation", True),
    )
    _group_first_bound_targets: tuple[tuple[str, NotificationTargetKind, bool], ...] = (
        ("qq_group_openid", "conversation", True),
        ("qq_group", "conversation", True),
        ("qq_userid", "user", True),
        ("qq_openid", "user", True),
    )
    target_patterns = {"user": "[^:\\s]+", "conversation": "[^:\\s]+"}
    needs_target_review = True
    capabilities_model = ChannelPlatformCapabilities(
        rule_kinds=("group", "user"), target_kinds=("bound", "user", "conversation")
    )
    conversation_prefix = "group:"

    def actor(self, value: str) -> ChannelActor:
        """
        QQ 群组 OpenID 的兼容前缀是会话地址，不能作为个人授权主体。
        """
        text = value.strip()
        return ChannelActor(text, "group" if text.lower().startswith("group:") else "person")

    def conversation(self, address: str) -> str:
        """
        将认证群事件中的兼容会话前缀还原为群组 OpenID。
        """
        return address.removeprefix("group:")

    def task_result_group(self, config: Mapping[str, object], origin_chat_id: str) -> str | None:
        """
        仅在连接显式启用群结果时解析定时任务记录中的 QQ 群地址。

        :param config: 当前连接的管理员配置
        :param origin_chat_id: 创建任务时记录的 QQ 会话地址
        :return: 可用于主动投递的原 QQ 群地址，否则为空
        """
        if config.get("QQ_TASK_RESULT_TO_GROUP") is True and re.fullmatch(r"group:[A-Za-z0-9_-]+", origin_chat_id):
            return origin_chat_id
        return None

    def patch_config(
        self,
        connection: ChannelConnection,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        """
        校验并规范化 QQ 广播目标优先级，保留既有受保护字段约束。

        :param connection: 当前已保存的 QQ 渠道连接
        :param patch: 本次编辑提交的私有配置增量
        :return: 校验并合并后的新私有配置字典
        :raises ValueError: 提交了受保护字段或不支持的广播优先级取值
        """
        normalized_patch = dict(patch)
        if "QQ_BROADCAST_TARGET_PRIORITY" in normalized_patch:
            raw_priority = normalized_patch["QQ_BROADCAST_TARGET_PRIORITY"]
            if raw_priority in (None, ""):
                normalized_patch["QQ_BROADCAST_TARGET_PRIORITY"] = "private"
            elif (
                isinstance(raw_priority, str)
                and (priority := raw_priority.strip().lower()) in _BROADCAST_TARGET_PRIORITIES
            ):
                normalized_patch["QQ_BROADCAST_TARGET_PRIORITY"] = priority
            else:
                raise ValueError("QQ 广播通知目标优先级仅支持 private 或 group")
        return super().patch_config(connection, normalized_patch)

    def bound_address_for_config(
        self,
        message: Message,
        config: Mapping[str, object] | None = None,
    ) -> NotificationRule | None:
        """
        根据 ``QQ_BROADCAST_TARGET_PRIORITY`` 解析 QQ 绑定目标规范地址，仅用于路由窗口合并。

        :param message: 宿主已限制受众的消息
        :param config: 当前 QQ 连接的私有配置
        :return: 配置为 ``group`` 时优先群目标、否则私聊优先的规范绑定地址
        """
        raw_priority = (config or {}).get("QQ_BROADCAST_TARGET_PRIORITY")
        target_order = (
            self._group_first_bound_targets
            if isinstance(raw_priority, str) and raw_priority.strip().lower() == "group"
            else self.bound_targets
        )
        return self._resolve_bound_address(message, target_order)

    def attachment_reference(self, kind: str, reference: str) -> MessageAttachmentRead | None:
        """
        解释本平台的附件引用并复用既有下载方法，其他平台的引用不进入此连接。
        """
        if kind != "image" and reference.startswith("qq://file/"):
            return MessageAttachmentRead(method="download_qq_file_bytes", parameters={"file_ref": reference})
        return None
