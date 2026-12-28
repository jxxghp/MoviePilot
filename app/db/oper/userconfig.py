"""
按用户隔离的配置键值的数据访问入口，适配调用方会话及兼容事务执行器。
"""

import builtins
import copy
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Optional, Union

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.db.base import DbOper
from app.db.models.userconfig import UserConfig
from app.foundation.singleton import Singleton
from app.schemas.common import JsonData
from app.schemas.types import UserConfigKey


class UserConfigOper(DbOper, metaclass=Singleton):
    """
    用户配置管理
    """

    def __init__(self) -> None:
        """
        初始化空快照，数据库加载由启动组合根显式执行。
        """
        super().__init__()
        self.__USERCONF: dict[str, dict[str, JsonData]] = {}
        self._snapshot_lock = threading.RLock()
        self._write_lock = threading.RLock()
        self._loaded = False

    def load_snapshot(self, db: Optional[Session] = None) -> None:
        """
        从显式会话或 Oper 事务边界加载用户配置并发布内存快照。
        """
        with self._write_lock:
            snapshot: dict[str, dict[str, JsonData]] = {}
            items = UserConfig.list(db) if db is not None else self._execute_sync_query(
                UserConfig.list
            )
            for item in items:
                if item.username and item.key:
                    snapshot.setdefault(item.username, {})[item.key] = copy.deepcopy(
                        item.value
                    )
            with self._snapshot_lock:
                self.__USERCONF = snapshot
                self._loaded = True

    def _require_loaded(self) -> None:
        """
        阻止消费者读取尚未完成启动加载的半成品快照。
        """
        if not self._loaded:
            raise RuntimeError("用户配置快照尚未加载")

    @contextmanager
    def write_scope(self) -> Iterator[None]:
        """
        串行化数据库提交与对应快照发布，避免并发写入乱序。
        """
        self._require_loaded()
        with self._write_lock:
            yield

    def stage_set(
        self,
        db: Session,
        username: str,
        key: Union[str, UserConfigKey],
        value: JsonData,
    ) -> bool:
        """
        在调用方 Session 中暂存写入，返回提交后是否应移除缓存项。

        SQLite 写锁在读取配置前获取，避免并发删除用户后对已消失配置执行过期更新。
        事务提交和回滚仍由调用方负责，用户不存在时由既有外键约束拒绝新增。
        """
        if isinstance(key, UserConfigKey):
            key = key.value
        if db.get_bind().dialect.name == "sqlite":
            db.execute(update(UserConfig).where(UserConfig.username == username, UserConfig.key == key)
                       .values(id=UserConfig.id).execution_options(synchronize_session=False))
        conf = UserConfig.get_by_key(db=db, username=username, key=key)
        if conf:
            if value:
                conf.value = copy.deepcopy(value)
                return False
            db.delete(conf)
            return True
        db.add(
            UserConfig(
                username=username,
                key=key,
                value=copy.deepcopy(value),
            )
        )
        return False

    @staticmethod
    def stage_upserts(db: Session, username: str, values: dict[str, JsonData]) -> None:
        """
        按用户名与配置键批量插入或更新，同一批不逐项查询。事务由调用方提交。

        :param db: 本次写入的会话
        :param username: 本机用户名
        :param values: 经过应用层校验的非空配置
        """
        insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        statement = insert(UserConfig.__table__)
        db.execute(statement.on_conflict_do_update(
            index_elements=[UserConfig.username, UserConfig.key], set_={"value": statement.excluded.value},
        ), [{"username": username, "key": key, "value": value} for key, value in values.items()])

    def publish_many(self, username: str, values: dict[str, JsonData]) -> None:
        """
        提交后在同一把快照锁内更新全部键，读取方不会看到半批结果。

        :param username: 本机用户名
        :param values: 已提交的配置映射
        """
        snapshot = copy.deepcopy(values)
        with self._snapshot_lock:
            self.__USERCONF.setdefault(username, {}).update(snapshot)

    def publish(
        self,
        username: str,
        key: Union[str, UserConfigKey],
        value: JsonData,
        *,
        deleted: bool,
    ) -> None:
        """
        仅在数据库提交成功后原子发布对应配置快照。
        """
        if isinstance(key, UserConfigKey):
            key = key.value
        if not username or not key:
            return
        with self._snapshot_lock:
            if deleted:
                user_cache = self.__USERCONF.get(username)
                if user_cache is None:
                    return
                user_cache.pop(key, None)
                if not user_cache:
                    self.__USERCONF.pop(username, None)
                return
            self.__USERCONF.setdefault(username, {})[key] = copy.deepcopy(value)

    def publish_rename(self, previous_name: str, current_name: str) -> None:
        """
        原子迁移已提交改名对应的配置快照，并清理目标孤儿配置。
        """
        if not previous_name or not current_name or previous_name == current_name:
            return
        with self._snapshot_lock:
            self._require_loaded()
            values = self.__USERCONF.pop(previous_name, None)
            self.__USERCONF.pop(current_name, None)
            if values:
                self.__USERCONF[current_name] = copy.deepcopy(values)

    def publish_delete(self, username: str) -> None:
        """
        原子移除已提交用户删除对应的配置快照。
        """
        if not username:
            return
        with self._snapshot_lock:
            self._require_loaded()
            self.__USERCONF.pop(username, None)

    def set(
        self,
        username: str,
        key: Union[str, UserConfigKey],
        value: JsonData,
    ) -> None:
        """
        通过兼容事务入口设置用户配置。

        新宿主调用应使用 ``TransactionalUserConfigurationRepository``；此方法保留给
        旧插件 ABI，并与规范适配器共享同一暂存、提交后发布及失败恢复语义。
        """
        with self.write_scope():
            deleted = self._execute_sync_write(
                lambda db: self.stage_set(db, username, key, value)
            )
            try:
                self.publish(username, key, value, deleted=deleted)
            except Exception:
                self.load_snapshot()
                raise

    def get_many(self, username: str, keys: builtins.set[str]) -> dict[str, JsonData]:
        """
        在同一版本的配置快照中批量读取指定用户的配置，不读取其他用户或未请求的键。

        :param username: 经过验证的本机用户名，空用户名不访问全局配置
        :param keys: 待读取的完整配置键集合
        :return: 存在的配置键及独立值副本，未命中返回空映射
        """
        if not username or not keys:
            return {}
        with self._snapshot_lock:
            self._require_loaded()
            values = self.__USERCONF.get(username)
            if not values:
                return {}
            return copy.deepcopy({key: values[key] for key in values.keys() & keys})

    def get(
        self,
        username: Optional[str],
        key: Optional[Union[str, UserConfigKey]] = None,
    ) -> JsonData:
        """
        从已加载的快照读取用户配置并返回独立副本。

        :param username: 用户名；为空时返回全部用户配置
        :param key: 配置键；未提供时返回该用户的全部配置
        :return: 对应的 JSON 值或配置映射；不存在时返回 None
        """
        with self._snapshot_lock:
            self._require_loaded()
            if not username:
                snapshot: dict[str, JsonData] = dict(self.__USERCONF)
                return copy.deepcopy(snapshot)
            if isinstance(key, UserConfigKey):
                key = key.value
            if not key:
                return copy.deepcopy(self.__USERCONF.get(username))
            user_cache = self.__USERCONF.get(username)
            return copy.deepcopy(user_cache.get(key) if user_cache else None)
