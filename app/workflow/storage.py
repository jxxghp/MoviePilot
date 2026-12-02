"""
内置文件动作的请求身份作用域及旧工作流缓存兼容。
"""

from contextvars import ContextVar
from functools import wraps
from typing import Callable, TypeVar

from app.application.storage import StorageHelper, StorageModuleCallPolicy, StorageSnapshot
from app.schemas.file import FileItem
from app.schemas.workflow import ActionContext

_Action = TypeVar("_Action")
_action_storage_snapshot: ContextVar[StorageSnapshot | None] = ContextVar("workflow_storage_snapshot", default=None)


def get_action_storage_snapshot() -> StorageSnapshot:
    """
    读取当前动作入口的身份表；独立调用辅助函数时创建本次只读快照。

    :return: 不含凭据、不会随动作内配置改序改变的账号身份
    """
    return _action_storage_snapshot.get() or StorageSnapshot(StorageHelper.get_storagies())


def storage_action_invocation(
    function: Callable[[_Action, int, dict[str, object], ActionContext], ActionContext],
) -> Callable[[_Action, int, dict[str, object], ActionContext], ActionContext]:
    """
    为内置文件动作固定参数和上下文账号，后续节点继续收到精确 ID。

    :param function: 采用标准 execute 签名的内置文件动作；不包装第三方动作
    :return: 保留方法签名、原参数字典和原文件对象的执行入口
    """
    @wraps(function)
    def invoke(action: _Action, workflow_id: int, params: dict[str, object], context: ActionContext) -> ActionContext:
        """
        同一动作的嵌套存储请求共享别名；异常和并发退出后恢复外层身份表。
        """
        snapshot = get_action_storage_snapshot()
        policy = StorageModuleCallPolicy("local", methods=(), snapshot=snapshot)
        parameters = params
        if isinstance(storage := (params or {}).get("storage"), str) and storage:
            parameters = {**params, "storage": snapshot.get_id(storage)}
        if context.fileitems is not None:
            context.fileitems[:] = [snapshot.bind_fileitem(item) for item in context.fileitems]
        token = _action_storage_snapshot.set(snapshot)
        try:
            with policy.reference_scope():
                return function(action, workflow_id, parameters, context)
        finally:
            _action_storage_snapshot.reset(token)

    return invoke


def file_cache_keys(fileitem: FileItem) -> tuple[str, ...]:
    """
    按实例隔离文件动作缓存，仅首账号可只读兼容历史裸路径键。

    :param fileitem: 已在动作入口绑定账号的文件
    :return: 新写入键在前；本地继续沿用裸路径，旧键不会被改写或删除
    """
    path = fileitem.path or ""
    storage = fileitem.storage or "local"
    if storage == "local":
        return (path,)
    snapshot = get_action_storage_snapshot()
    keys = (f"{storage}:{path}",)
    return (*keys, path) if snapshot.get_type(storage) in snapshot.get_aliases(storage) else keys
