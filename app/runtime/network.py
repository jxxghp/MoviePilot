"""
保存由组合根注入的出站站点访问策略，供宿主和插件共用网络适配器执行。
"""

from collections.abc import Callable

_site_access_policy: Callable[[str], bool] | None = None


def configure_site_access_policy(policy: Callable[[str], bool] | None) -> None:
    """
    原子替换站点策略；传入 None 时释放组合根持有的引用。

    :param policy: 只读取本地事实的访问判定函数
    """
    global _site_access_policy
    _site_access_policy = policy


def site_request_allowed(url: str) -> bool:
    """
    在真正发送请求前检查当前站点策略，启动装配前维持原有网络行为。

    :param url: 即将访问的 HTTP(S) 地址
    :return: 是否允许发送请求
    """
    policy = _site_access_policy
    return policy is None or policy(url)
