"""
用户配置快照的显式短会话与事务适配器。
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import TYPE_CHECKING, Optional, Union

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.application.security.userconfig import LOCAL_WATCH_KEY_PREFIX as WATCH_PREFIX
from app.db.models.systemconfig import SystemConfig
from app.db.oper.userconfig import UserConfigOper
from app.db.uow import SqlAlchemyUnitOfWork
from app.schemas.common import JsonData
from app.schemas.types import SystemConfigKey, UserConfigKey

if TYPE_CHECKING:
    from app.application.localwatch import WatchRepository

# 两份规则配置在行首次创建前也需要跨进程串行化，数字值是本功能固定锁域。
_RULE_CONFIGURATION_ADVISORY_LOCK_KEY = int.from_bytes(b"MPRULES", "big")
_RULE_CONFIGURATION_KEYS = frozenset({
    SystemConfigKey.UserFilterRuleGroups,
    SystemConfigKey.CustomFilterRules,
})


class SessionSystemConfigurationRepository:
    """
    复用调用方 Session 锁定和暂存 SystemConfig，且不拥有提交。
    """

    def __init__(self, session: Session | AsyncSession) -> None:
        """
        绑定规则组命令持有的同步或异步 Session。
        """
        self._session = session

    def _sync_session(self) -> Session:
        """
        返回同步 Session，并拒绝同步异步混用。
        """
        if not isinstance(self._session, Session):
            raise RuntimeError("该系统配置操作需要同步 Session")
        return self._session

    def _async_session(self) -> AsyncSession:
        """
        返回异步 Session，并拒绝同步异步混用。
        """
        if not isinstance(self._session, AsyncSession):
            raise RuntimeError("该系统配置操作需要异步 Session")
        return self._session

    def get_for_update(self, key: SystemConfigKey) -> JsonData:
        """
        同步锁定配置行并返回独立值副本。
        """
        session = self._sync_session()
        if (
            key in _RULE_CONFIGURATION_KEYS
            and session.get_bind().dialect.name == "postgresql"
        ):
            # FOR UPDATE 不会锁定尚不存在的配置行，事务级 advisory lock 补齐首次插入竞争。
            session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {"lock_key": _RULE_CONFIGURATION_ADVISORY_LOCK_KEY},
            )
        if session.get_bind().dialect.name == "sqlite":
            session.execute(update(SystemConfig).where(SystemConfig.key == key.value)
                            .values(id=SystemConfig.id).execution_options(synchronize_session=False))
        record = session.execute(
            select(SystemConfig)
            .where(SystemConfig.key == key.value)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        return copy.deepcopy(record.value if record is not None else None)

    async def async_get_for_update(self, key: SystemConfigKey) -> JsonData:
        """
        异步锁定配置行并返回独立值副本。
        """
        session = self._async_session()
        if (
            key in _RULE_CONFIGURATION_KEYS
            and session.get_bind().dialect.name == "postgresql"
        ):
            # 同步和异步入口共用数据库级锁，锁随调用方事务一并释放。
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {"lock_key": _RULE_CONFIGURATION_ADVISORY_LOCK_KEY},
            )
        if session.get_bind().dialect.name == "sqlite":
            await session.execute(update(SystemConfig).where(SystemConfig.key == key.value)
                                  .values(id=SystemConfig.id).execution_options(synchronize_session=False))
        result = await session.execute(
            select(SystemConfig)
            .where(SystemConfig.key == key.value)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        record = result.scalar_one_or_none()
        return copy.deepcopy(record.value if record is not None else None)

    def stage_set(self, key: SystemConfigKey, value: JsonData) -> None:
        """
        在同步 Session 中暂存配置值，不提交事务。
        """
        session = self._sync_session()
        record = session.execute(
            select(SystemConfig).where(SystemConfig.key == key.value)
        ).scalar_one_or_none()
        if record is None:
            session.add(SystemConfig(key=key.value, value=copy.deepcopy(value)))
        else:
            record.value = copy.deepcopy(value)

    async def async_stage_set(
        self,
        key: SystemConfigKey,
        value: JsonData,
    ) -> None:
        """
        在 AsyncSession 中暂存配置值，不提交事务。
        """
        session = self._async_session()
        result = await session.execute(
            select(SystemConfig).where(SystemConfig.key == key.value)
        )
        record = result.scalar_one_or_none()
        if record is None:
            session.add(SystemConfig(key=key.value, value=copy.deepcopy(value)))
        else:
            record.value = copy.deepcopy(value)


class TransactionalUserConfigurationRepository:
    """
    在短事务提交后发布用户配置缓存，并在发布失败时重载事实源。
    """

    def __init__(
        self,
        session_factory: Callable[[], Session],
        snapshot: Optional[UserConfigOper] = None,
        *, watch_repository: Optional[WatchRepository] = None,
    ) -> None:
        """
        保存会话工厂及进程级用户配置快照。
        """
        self._session_factory = session_factory
        self._snapshot = snapshot or UserConfigOper()
        self._watch_repository = watch_repository

    def load_snapshot(self) -> None:
        """
        使用独立只读会话从数据库发布完整配置快照。
        """
        with self._session_factory() as session:
            self._snapshot.load_snapshot(session)

    def get(
        self,
        username: str,
        key: Union[str, UserConfigKey],
    ) -> JsonData:
        """
        从配置快照读取一项深拷贝。历史观看键仍可通过原接口读取。
        """
        if self._watch_repository is not None and isinstance(key, str) and key.startswith(WATCH_PREFIX):
            item = key[len(WATCH_PREFIX):]
            return self._watch_repository.read(username, {item}).get(item)
        return self._snapshot.get(username=username, key=key)

    def get_many(self, username: str, keys: set[str]) -> dict[str, JsonData]:
        """
        在同一版本的配置快照中批量读取指定用户的配置，不读取其他用户或未请求的键。

        :param username: 经过验证的本机用户名，空用户名不访问全局配置
        :param keys: 待读取的完整配置键集合
        :return: 存在的配置键及独立值副本，未命中返回空映射
        """
        if not username or not keys:
            return {}
        if self._watch_repository is None:
            return self._snapshot.get_many(username, keys)
        watch = {key for key in keys if key.startswith(WATCH_PREFIX)}
        result = self._snapshot.get_many(username, keys - watch)
        if watch:
            values = self._watch_repository.read(username, {key[len(WATCH_PREFIX):] for key in watch})
            result.update({WATCH_PREFIX + key: value for key, value in values.items()})
        return result

    def set(
        self,
        username: str,
        key: Union[str, UserConfigKey],
        value: JsonData,
    ) -> None:
        """
        提交一项配置后发布快照，历史观看键直接更新独立表。
        """
        if self._watch_repository is not None and isinstance(key, str) and key.startswith(WATCH_PREFIX):
            self._watch_repository.write(username, {key[len(WATCH_PREFIX):]: value})
            return
        with self._snapshot.write_scope():
            with self._session_factory() as session:
                unit_of_work = SqlAlchemyUnitOfWork(session)
                try:
                    deleted = self._snapshot.stage_set(
                        session,
                        username,
                        key,
                        value,
                    )
                    unit_of_work.commit()
                except Exception:
                    unit_of_work.rollback()
                    raise
            try:
                self._snapshot.publish(
                    username,
                    key,
                    value,
                    deleted=deleted,
                )
            except Exception:
                self.load_snapshot()
                raise

    def upsert_many(self, username: str, values: dict[str, JsonData]) -> None:
        """
        批量更新和单键写入共用写锁，提交失败回滚整批，发布失败从数据库恢复。

        :param username: 本机用户名
        :param values: 需要在同一事务内生效的非空配置
        """
        with self._snapshot.write_scope():
            with self._session_factory() as session:
                unit_of_work = SqlAlchemyUnitOfWork(session)
                try:
                    self._snapshot.stage_upserts(session, username, values)
                    unit_of_work.commit()
                except Exception:
                    unit_of_work.rollback()
                    raise
            try:
                self._snapshot.publish_many(username, values)
            except Exception:
                self.load_snapshot()
                raise

    def publish_rename(self, previous_name: str, current_name: str) -> None:
        """
        发布已提交用户改名，并在同一写锁内以数据库事实源收口。
        """
        with self._snapshot.write_scope():
            try:
                self._snapshot.publish_rename(previous_name, current_name)
            except Exception:
                self.load_snapshot()
                raise
            self.load_snapshot()

    def publish_delete(self, username: str) -> None:
        """
        发布已提交用户删除，并在同一写锁内以数据库事实源收口。
        """
        with self._snapshot.write_scope():
            try:
                self._snapshot.publish_delete(username)
            except Exception:
                self.load_snapshot()
                raise
            self.load_snapshot()
