"""
MoviePilot 自有媒体库宿主模块。启动时不触碰挂载点，按请求建立独立视图。
"""

from typing import Any, Optional

from app.modules import _ModuleBase
from app.modules.localmedia.library import LocalLibrary, _index
from app.schemas.token import TokenPayload
from app.schemas.types import MediaServerType, ModuleType


class LocalMediaModule(_ModuleBase):
    """
    以本地登录主体作为访问凭据的只读媒体服务器，无需外部账号或常驻扫描任务。
    """

    @staticmethod
    def get_name() -> str:
        """
        返回本地媒体服务的名称。
        """
        return "MoviePilot Local"

    @staticmethod
    def get_type() -> ModuleType:
        """
        声明媒体服务器能力。
        """
        return ModuleType.MediaServer

    @staticmethod
    def get_subtype() -> MediaServerType:
        """
        区分本地目录与远程媒体服务。
        """
        return MediaServerType.Local

    @staticmethod
    def get_priority() -> int:
        """
        本地库仅响应显式指定的宿主请求。
        """
        return 10

    def init_setting(self) -> None:
        """
        目录配置实时读取，不使用外部媒体服务器的密钥或启用开关。
        """

    def init_module(self) -> None:
        """
        初始化时没有需要建立的远程连接。
        """

    def test(self) -> tuple[bool, str]:
        """
        不主动探测成员目录，路径可读性在保存时验证。
        """
        return True, "使用本地目录，无需连接测试"

    def stop(self) -> None:
        """
        释放可复用索引，用户历史不随模块释放。
        """
        _index.cache_clear()

    @staticmethod
    def get_instances() -> dict[Optional[str], Any]:
        """
        本地媒体库按登录请求动态构造授权视图，不维护全局外部客户端实例。

        :return: 空实例映射，兼容遍历媒体服务器模块的宿主服务与插件
        """
        return {}

    @staticmethod
    def get_instance(name: Optional[str] = None) -> Optional[Any]:
        """
        与多实例媒体服务器模块保持接口对称，不暴露全局共享实例。

        :param name: 可选实例名称
        :return: 始终返回 None
        """
        del name
        return None

    def mediaserver_user_library(self, user: TokenPayload, item_id: str | None = None,
                                 history: bool = True) -> LocalLibrary:
        """
        只接受宿主验证的账号；禁止跨请求保存成员视图、凭据或进度。
        """
        return LocalLibrary(user, item_id, history=history)
