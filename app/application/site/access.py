"""
以本地站点资源和即时音乐站点策略约束访问，不进行远端探测。
"""

from collections.abc import Mapping
from urllib.parse import urlsplit

from app.domain.site import is_music_only_site
from app.runtime.features import music_enabled, music_site_access_enabled


def site_resource_access_allowed(site: Mapping[str, object]) -> bool:
    """
    音乐关闭时停止纯音乐站点的资源抓取，保留访问只用于站点维护。

    :param site: 含资源媒体类型及分类的站点索引配置
    :return: 当前音乐业务策略是否允许抓取该站点资源
    """
    return music_enabled() or not is_music_only_site(site)


def site_access_allowed(site: Mapping[str, object]) -> bool:
    """
    按音乐业务及保留站点访问选项约束纯音乐站点，混合站点不受影响。

    :param site: 含资源媒体类型及分类的站点索引配置
    :return: 当前音乐策略是否允许访问该站点
    """
    return music_site_access_enabled() or not is_music_only_site(site)


def site_url_access_allowed(url: str) -> bool:
    """
    按资源域名及其子域判定出站地址，覆盖插件通过宿主网络 SDK 发起的访问。

    :param url: 即将访问的完整地址
    :return: 当前开关允许访问时为 True
    """
    if music_site_access_enabled():
        return True
    # 目录只包含名称和地址；匹配后再读完整本地索引，避免把展示目录误当媒体类型声明。
    from app.application.site.sites import SitesHelper  # pylint: disable=import-error,no-name-in-module

    host = (urlsplit(url if "://" in url else f"https://{url}").hostname or "").lower().rstrip(".")
    helper = SitesHelper()
    for domain in helper.get_indexsites():
        site_host = (urlsplit(domain if "://" in domain else f"https://{domain}").hostname or "").lower().rstrip(".")
        if site_host and (host == site_host or host.endswith(f".{site_host}")):
            return site_access_allowed(helper.get_indexer(domain) or {})
    return True
