"""
站点认证与索引资源扩展的宿主类型声明。

实现由发布资源提供，此文件供宿主静态检查使用。
"""

from typing import Any, List, Optional, Tuple

class SitesHelper:
    """
    声明 Cython 站点认证与索引扩展的宿主接口。
    """

    def __init__(self) -> None:
        """
        返回进程内共享的站点助手实例。
        """
        ...

    @property
    def auth_version(self) -> str:
        """
        返回认证资源版本。
        """
        ...

    @property
    def indexer_version(self) -> str:
        """
        返回站点索引资源版本。
        """
        ...

    @property
    def auth_level(self) -> int:
        """
        返回当前用户认证等级。
        """
        ...

    def check(self, domain: str) -> Tuple[bool, str]:
        """
        检查规范站点域名是否触发访问频率限制。

        ``domain`` 必须是域名键，而不是 ``get_indexers()`` 返回项中的站点入口地址。
        如果值来自索引配置，请先使用宿主的站点域名解析入口归一化。

        :param domain: 用于流控匹配的规范站点域名，例如 ``example.cn``
        :return: 是否处于流控状态及可展示的原因
        """
        ...

    def get_indexers(self) -> List[dict[str, Any]]:
        """
        返回全部可用站点索引配置。

        返回项中的 ``domain`` 是站点资源声明的入口地址，通常为带协议的 URL，
        不是用于站点目录、持久化或流控匹配的规范域名键。``url`` 是否存在以及其含义
        由具体站点适配器声明，可能是 API 或其他请求端点，不能替代 ``domain`` 的地址语义。

        :return: 站点索引配置列表；每项的 ``domain`` 应按站点地址处理
        """
        ...

    async def async_get_indexers(self) -> List[dict[str, Any]]:
        """
        异步返回全部可用站点索引配置。

        返回项的 ``domain`` 与同步方法相同，是站点入口地址而非规范域名键。

        :return: 站点索引配置列表；每项的 ``domain`` 应按站点地址处理
        """
        ...

    def get_indexer(self, domain: str) -> Optional[dict[str, Any]]:
        """
        按规范域名返回单个站点索引配置。

        ``domain`` 是站点目录使用的规范域名键；不能直接传入
        ``get_indexers()`` 返回项中的 URL 形态 ``domain`` 值。

        :param domain: 规范站点域名，例如 ``example.cn``
        :return: 匹配的站点索引配置；不存在时返回 None
        """
        ...

    async def async_get_indexer(self, domain: str) -> Optional[dict[str, Any]]:
        """
        异步按规范域名返回单个站点索引配置。

        ``domain`` 是站点目录使用的规范域名键；不能直接传入
        ``async_get_indexers()`` 返回项中的 URL 形态 ``domain`` 值。

        :param domain: 规范站点域名，例如 ``example.cn``
        :return: 匹配的站点索引配置；不存在时返回 None
        """
        ...

    def get_authsites(self) -> dict[str, Any]:
        """
        返回认证站点配置。
        """
        ...

    def get_indexsites(self) -> dict[str, Any]:
        """
        返回内置站点索引配置。
        """
        ...

    def check_user(
        self,
        site: Optional[str] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> Tuple[bool, str]:
        """
        校验用户站点认证信息并返回状态与消息。
        """
        ...
