"""
用户个性化配置应用服务。
"""

from __future__ import annotations

import json
from functools import partial
from typing import Optional, Protocol, Union

from app.application.database import AsyncDatabaseExecutor
from app.schemas.common import JsonData
from app.schemas.types import UserConfigKey

# 本地观看记录保留的历史用户配置键前缀。
LOCAL_WATCH_KEY_PREFIX = "LibraryWatch."

# Agent 助手形象私有数据的用户配置键 前缀，完整键 为 AgentPetState.<plugin_id>.<pet_key>
AGENT_PET_STATE_KEY_PREFIX = "AgentPetState."
# 助手形象私有数据按紧凑 JSON 的 UTF-8 字节计算的上限，只承载位置、偏好等小块状态
AGENT_PET_STATE_MAX_BYTES = 16 * 1024


class UserConfigurationValueTooLargeError(ValueError):
    """
    用户配置值超出该配置键 允许的序列化大小。
    """


def validate_user_configuration_value(key: Union[str, UserConfigKey], value: JsonData) -> None:
    """
    校验写入值是否满足配置键的约束，目前仅限制助手形象私有数据的大小。
    """
    key_name = key.value if isinstance(key, UserConfigKey) else key
    if not key_name.startswith(AGENT_PET_STATE_KEY_PREFIX):
        return
    size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size > AGENT_PET_STATE_MAX_BYTES:
        raise UserConfigurationValueTooLargeError(
            f"助手形象数据序列化后为 {size} 字节，超过 {AGENT_PET_STATE_MAX_BYTES} 字节上限"
        )


class UserConfigurationRepository(Protocol):
    """
    用户配置数据端口。
    """

    def get(
        self,
        username: str,
        key: Union[str, UserConfigKey],
    ) -> JsonData:
        """
        读取用户配置。

        :param username: 配置所属的本地用户名
        :param key: 待读取或写入的配置键
        :return: 该用户的配置值；未保存时返回 None
        """

    def get_many(self, username: str, keys: set[str]) -> dict[str, JsonData]:
        """
        在同一版本的配置快照中批量读取指定用户的配置，不读取其他用户或未请求的键。

        :param username: 经过验证的本机用户名，空用户名不访问全局配置
        :param keys: 待读取的完整配置键集合
        :return: 存在的配置键及独立值副本，未命中返回空映射
        """
        ...

    def set(
        self,
        username: str,
        key: Union[str, UserConfigKey],
        value: JsonData,
    ) -> None:
        """
        写入用户配置。

        :param username: 配置所属的本地用户名
        :param key: 待读取或写入的配置键
        :param value: 待保存的 JSON 配置值
        """

    def upsert_many(self, username: str, values: dict[str, JsonData]) -> None:
        """
        在同一事务写入一个成员的多项非空配置，提交成功后统一发布快照。

        :param username: 本机用户名
        :param values: 经过校验的非空配置映射
        """

    def publish_rename(self, previous_name: str, current_name: str) -> None:
        """
        在用户改名提交后迁移进程级配置快照。

        :param previous_name: 事务提交前的用户名
        :param current_name: 事务提交后的新用户名
        """

    def publish_delete(self, username: str) -> None:
        """
        在用户删除提交后移除进程级配置快照。

        :param username: 配置所属的本地用户名
        """


class UserConfigurationService:
    """
    编排用户个性化配置读写。
    """

    def __init__(
        self,
        repository: UserConfigurationRepository,
        *,
        async_executor: Optional[AsyncDatabaseExecutor] = None,
    ) -> None:
        """
        注入用户配置数据端口及可选的异步事务执行能力。
        """
        self._repository = repository
        self._async_executor = async_executor

    def get(
        self,
        username: str,
        key: Union[str, UserConfigKey],
    ) -> JsonData:
        """
        读取用户配置。
        """
        return self._repository.get(username=username, key=key)

    async def async_get(self, username: str, key: Union[str, UserConfigKey]) -> JsonData:
        """
        通过数据库执行端口读取用户配置。兼容观看键可能需要短数据库查询。
        """
        if self._async_executor is None:
            raise RuntimeError("用户配置异步数据库执行端口尚未配置")
        return await self._async_executor.run(partial(self._repository.get, username=username, key=key))

    def get_many(self, username: str, keys: set[str]) -> dict[str, JsonData]:
        """
        在同一版本的配置快照中批量读取指定用户的配置，不读取其他用户或未请求的键。

        :param username: 经过验证的本机用户名，空用户名不访问全局配置
        :param keys: 待读取的完整配置键集合
        :return: 存在的配置键及独立值副本，未命中返回空映射
        """
        return self._repository.get_many(username, keys) if username and keys else {}

    def set(
        self,
        username: str,
        key: Union[str, UserConfigKey],
        value: JsonData,
    ) -> None:
        """
        写入用户配置，值超出 key 约束时抛出 ``UserConfigurationValueTooLargeError``。
        """
        validate_user_configuration_value(key, value)
        self._repository.set(username=username, key=key, value=value)

    def upsert_many(self, username: str, values: dict[str, JsonData]) -> None:
        """
        先校验全部值再批量写入，避免一组相关的配置只更新一部分。删除仍使用单键接口。

        :param username: 本机用户名
        :param values: 键和值均非空的待写配置
        :raises ValueError: 用户名、配置键或配置值为空，或值超出配置限制
        """
        if not username:
            raise ValueError("批量写入用户配置需要用户名")
        for key, value in values.items():
            if not key or not value:
                raise ValueError("批量写入仅支持非空配置")
            validate_user_configuration_value(key, value)
        if values:
            self._repository.upsert_many(username, values)

    async def async_set(
        self,
        username: str,
        key: Union[str, UserConfigKey],
        value: JsonData,
    ) -> None:
        """
        异步写入用户配置，并等待数据库提交或回滚完成；值超出 key 约束时不落库并抛错。
        """
        if self._async_executor is None:
            raise RuntimeError("用户配置异步数据库执行端口尚未配置")
        validate_user_configuration_value(key, value)
        await self._async_executor.run(partial(self._repository.set, username=username, key=key, value=value))

    async def rename(self, previous_name: str, current_name: str) -> None:
        """
        异步发布已提交的用户名配置迁移。
        """
        if self._async_executor is None:
            raise RuntimeError("用户配置异步数据库执行端口尚未配置")
        await self._async_executor.run(partial(self._repository.publish_rename, previous_name, current_name))

    async def delete(self, username: str) -> None:
        """
        异步发布已提交的用户名配置删除。
        """
        if self._async_executor is None:
            raise RuntimeError("用户配置异步数据库执行端口尚未配置")
        await self._async_executor.run(partial(self._repository.publish_delete, username))


_configured_user_configuration: Optional[UserConfigurationService] = None


def configure_user_configuration(service: UserConfigurationService) -> None:
    """
    由启动组合根登记用户配置服务。
    """
    global _configured_user_configuration
    _configured_user_configuration = service


def reset_user_configuration() -> None:
    """
    清除当前应用生命周期 的用户配置服务，避免重复启动复用旧实例。
    """
    global _configured_user_configuration
    _configured_user_configuration = None


def get_configured_user_configuration() -> UserConfigurationService:
    """
    返回启动阶段登记的用户配置服务。
    """
    if _configured_user_configuration is None:
        raise RuntimeError("用户配置服务尚未配置")
    return _configured_user_configuration
