"""
整理请求身份作用域与插件双端视图，隔离冻结输入和插件持有的结果对象。
"""

import inspect
from contextlib import contextmanager
from functools import wraps
from typing import Any, Callable, Iterator, Mapping, Optional, ParamSpec, TypeVar

from app.application.storage import StorageModuleCallPolicy, StorageSnapshot
from app.application.transfer.models import TransferPlanCheckpoint, TransferPlanningInput
from app.runtime.invocation import ModuleProviderInvocation
from app.schemas.exception import StorageQueryError
from app.schemas.file import FileItem, FileItemQueryResult
from app.schemas.system import TransferDirectoryConf
from app.schemas.transfer import TransferInfo

_P = ParamSpec("_P")
_T = TypeVar("_T")


def transfer_storage_invocation(function: Callable[_P, _T]) -> Callable[_P, _T]:
    """
    给宿主内部规划和执行入口建立身份作用域，不投影或改写冻结 DTO。

    :param function: 接受 planning_input 或 checkpoint 的同步宿主方法
    :return: 保留原签名、对象和返回值的入口包装
    """
    signature = inspect.signature(function)

    @wraps(function)
    def invoke(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        """
        持久身份表优先于外层请求，旧任务只固定本次调用的当前首项。
        """
        arguments = signature.bind(*args, **kwargs).arguments
        checkpoint = arguments.get("checkpoint")
        planning_input = (checkpoint.planning_input if isinstance(checkpoint, TransferPlanCheckpoint)
                          else arguments.get("planning_input"))
        payload = (planning_input.options.get("_storage_identity")
                   if isinstance(planning_input, TransferPlanningInput) else None)
        snapshot = StorageSnapshot.capture(
            snapshot=StorageSnapshot.from_payload(payload) if payload is not None else None,
        )
        with StorageModuleCallPolicy("local", methods=(), snapshot=snapshot).reference_scope():
            return function(*args, **kwargs)

    return invoke


class TransferStorageCallPolicy:
    """
    同时校验整理源和目标账号，仅给可处理两端的插件生成兼容调用副本。
    """

    def __init__(self, source: str, target: str, *, snapshot: Optional[StorageSnapshot] = None) -> None:
        """
        保存请求冻结身份，仍由普通存储策略在执行前验证账号存在及类型。

        :param source: 冻结源存储引用
        :param target: 冻结目标存储引用
        :param snapshot: 新任务持久身份表；旧任务省略时沿用兼容类型解析
        """
        self._snapshot = snapshot or StorageSnapshot.capture()
        self._source = StorageModuleCallPolicy(source, snapshot=self._snapshot)
        with self._source.reference_scope():
            self._target = StorageModuleCallPolicy(target, snapshot=self._snapshot)

    @contextmanager
    def reference_scope(self) -> Iterator[None]:
        """
        让整理插件内部的旧类型配置读写与本次双端身份保持一致。
        """
        with self._source.reference_scope():
            yield

    @staticmethod
    def _file_view(
        value: Optional[FileItem], policy: StorageModuleCallPolicy, reference: str,
        *, accepted: Optional[set[str]] = None,
    ) -> Optional[FileItem]:
        """
        复制并校验一个指定端的文件树，禁止插件回传兄弟账号的同路径文件。

        :param value: 源或目标文件项；允许 None
        :param policy: 对应端的固定身份
        :param reference: 本次视图需要输出的存储引用
        :param accepted: 对应提供方可返回的引用；实例感知提供方不能返回含糊的类型
        :return: 保留插件对象不变的独立文件项
        :raises StorageQueryError: 文件项不属于对应的请求端
        """
        if value is None:
            return None
        aliases = accepted if accepted is not None else {policy.storage, policy.storage_id, reference}
        if value.storage not in aliases:
            raise StorageQueryError("存储插件返回了不属于请求实例的文件项")
        return value.model_copy(update={
            "storage": reference,
            "children": ([TransferStorageCallPolicy._file_view(child, policy, reference, accepted=aliases)
                          for child in value.children]
                         if value.children is not None else None),
        }, deep=True)

    def prepare_call(
        self, method: str, provider: Callable[..., Any], args: tuple[Any, ...], kwargs: Mapping[str, Any],
    ) -> Optional[ModuleProviderInvocation]:
        """
        两端均可处理后才暴露调用参数，兼容插件不能接管任一端的第二实例。

        :param method: 当前模块方法，只对 transfer 安装双端视图
        :param provider: 实际插件方法或声明实例感知的所属对象
        :param args: 原始位置参数；冻结整理调用使用关键字参数
        :param kwargs: 原始冻结调用的运行期投影
        :return: 独立调用与结果映射；不支持时跳过该提供方
        """
        if method != "transfer":
            return ModuleProviderInvocation(args, kwargs)
        source_ref = self._source.get_provider_reference(provider, allow_bound_instance=False)
        target_ref = self._target.get_provider_reference(provider, allow_bound_instance=False)
        if source_ref is None or target_ref is None:
            return None
        call = dict(kwargs)
        if "fileitem" in call:
            call["fileitem"] = self._file_view(call["fileitem"], self._source, source_ref)
        if "target_storage" in call and call["target_storage"] is not None:
            call["target_storage"] = target_ref
        if isinstance(directory := call.get("target_directory"), TransferDirectoryConf):
            directory_view = self._directory_view(directory, provider)
            if directory_view is None:
                return None
            call["target_directory"] = directory_view
        for key, policy, reference in (("source_oper", self._source, source_ref),
                                       ("target_oper", self._target, target_ref)):
            if call.get(key) is not None:
                call[key] = _TransferStorageOperator(call[key], policy, reference)

        def project_result(value: Any) -> Any:
            """
            只回传本次源、目标的原始身份，不修改插件缓存或已持久调用快照。
            """
            if not isinstance(value, TransferInfo):
                return value
            return value.model_copy(update={
                "fileitem": self._file_view(value.fileitem, self._source, self._source.storage,
                                            accepted={source_ref, self._source.storage_id}),
                "target_item": self._file_view(value.target_item, self._target, self._target.storage,
                                               accepted={target_ref, self._target.storage_id}),
                "target_diritem": self._file_view(value.target_diritem, self._target, self._target.storage,
                                                  accepted={target_ref, self._target.storage_id}),
            }, deep=True)

        return ModuleProviderInvocation(args, call, project_result)

    def _directory_view(
        self, directory: TransferDirectoryConf, provider: Callable[..., Any],
    ) -> Optional[TransferDirectoryConf]:
        """
        连同显式目录中未参与本次文件操作的存储引用一起校验，避免向旧插件泄露第二账号。

        :param directory: 冻结调用的下载与媒体库配置
        :param provider: 实际整理插件方法
        :return: 独立目录视图；任何引用无法兼容时跳过提供方
        """
        updates = {}
        for key in ("storage", "library_storage"):
            value = getattr(directory, key)
            if value is None:
                continue
            policy = StorageModuleCallPolicy(value, snapshot=self._snapshot)
            reference = policy.get_provider_reference(provider, allow_bound_instance=False)
            if reference is None:
                return None
            updates[key] = reference
        return directory.model_copy(update=updates, deep=True)


class _TransferStorageOperator:
    """
    将宿主已绑定适配器暴露为当前整理插件的单端视图，不接管其生命周期。
    """

    def __init__(self, operator: Any, policy: StorageModuleCallPolicy, reference: str) -> None:
        """
        保存真实适配器、固定账号及提供方实际收到的存储引用。
        """
        self._operator = operator
        self._policy = policy
        self._reference = reference

    def _view(self, value: Any, reference: str) -> Any:
        """
        只投影存储文件对象及严格查询回执，不改路径字符串和普通业务字典。
        """
        if isinstance(value, FileItem):
            return TransferStorageCallPolicy._file_view(value, self._policy, reference,
                accepted={self._reference, self._policy.storage, self._policy.storage_id})
        if isinstance(value, FileItemQueryResult):
            return value.model_copy(update={"item": self._view(value.item, reference)}, deep=True)
        if isinstance(value, list):
            return [self._view(item, reference) for item in value]
        if isinstance(value, tuple):
            return tuple(self._view(item, reference) for item in value)
        return value

    def __getattr__(self, name: str) -> Any:
        """
        每次调用前验证账号，入参给真实适配器 ID，结果给旧插件原类型视图。
        """
        value = getattr(self._operator, name)
        if not callable(value):
            return self._reference if name == "storage" else value

        def invoke(*args: Any, **kwargs: Any) -> Any:
            """
            不允许已删除的账号在插件持有适配器后继续触发外部操作。
            """
            if not self._policy.is_valid:
                raise StorageQueryError("存储插件不支持指定实例")
            with self._policy.reference_scope():
                result = value(*(self._view(item, self._policy.storage_id) for item in args),
                               **{key: self._view(item, self._policy.storage_id) for key, item in kwargs.items()})
            return self._view(result, self._reference)

        return invoke
