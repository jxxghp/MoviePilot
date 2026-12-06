"""
按稳定存储身份协调凭据变更和临时授权，不保存连接或账号凭据。
"""

import threading
from uuid import uuid4
from weakref import WeakValueDictionary


class StorageSession:
    """
    同一账号的旧类型别名和稳定 ID 共享互斥与授权代次，不同账号分别拥有状态。
    """

    def __init__(self, storage_id: str) -> None:
        """
        创建账号级可重入锁与仅在内存中使用的授权代次。

        :param storage_id: 稳定实例身份；未配置的旧提供方保留类型别名
        """
        self.storage_id = storage_id
        self.lock = threading.RLock()
        self.cache_namespace = uuid4().hex
        self.authorization_revision = 0

    def invalidate_authorization(self) -> None:
        """
        使该账号所有尚未完成的授权失效，不影响其他存储实例。
        """
        with self.lock:
            self.authorization_revision += 1


_sessions: WeakValueDictionary[str, StorageSession] = WeakValueDictionary()
_session_lock = threading.RLock()


def get_storage_session(storage_id: str) -> StorageSession:
    """
    复用仍被客户端或授权持有的账号协调器，无客户端后自动释放登记项。

    :param storage_id: 精确实例身份
    :return: 同一身份共享的协调器；不访问配置、网络或持久化资源
    """
    with _session_lock:
        session = _sessions.get(storage_id)
        if session is None:
            session = StorageSession(storage_id)
            _sessions[storage_id] = session
        return session
