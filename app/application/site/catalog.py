"""
站点资源的补充索引声明，由宿主在取得资源助手后登记，避免索引器初始化时反向创建站点目录。
"""

from collections.abc import Container
from typing import Protocol

from app.schemas.types import MediaType

DIGITALCORE_DOMAIN = "digitalcore.club"
DIGITALCORE_ORIGIN = f"https://{DIGITALCORE_DOMAIN}/"
DIGITALCORE_PAGE_SIZE = 100
DIGITALCORE_CATEGORIES = {
    MediaType.MOVIE: {1: "DVD", 2: "SD", 3: "BluRay", 4: "2160p", 5: "720p", 6: "1080p", 7: "合集", 38: "UHD BluRay"},
    MediaType.TV: {8: "720p", 9: "1080p", 10: "SD", 11: "DVD", 12: "合集", 13: "2160p", 14: "BluRay", 15: "体育"},
}


class IndexerCatalog(Protocol):
    """
    可扩展的站点资源目录。注册只在当前进程生效。
    """

    def get_indexsites(self) -> Container[str]:
        """
        读取已支持的站点域名集合，用于保留资源包自带的声明。
        """
        ...

    def add_indexer(self, *, domain: str, indexer: dict[str, object]) -> bool:
        """
        注册一个站点的索引声明。

        :param domain: 站点规范域名
        :param indexer: 不包含用户凭据的索引配置
        :return: 是否成功登记
        """
        ...


def register_supplemental_indexers(helper: IndexerCatalog) -> None:
    """
    只为尚未收录 DigitalCore 的站点资源补充进程内索引声明。

    :param helper: 当前宿主提供的站点资源助手
    """
    if callable(getattr(helper, "add_indexer", None)) and DIGITALCORE_DOMAIN not in helper.get_indexsites():
        helper.add_indexer(domain=DIGITALCORE_DOMAIN, indexer={
            "id": "digitalcore", "name": "DigitalCore", "domain": DIGITALCORE_ORIGIN, "parser": "DigitalCore",
            "public": False, "encoding": "UTF-8", "language": "en", "result_num": DIGITALCORE_PAGE_SIZE,
            "timeout": 15, "proxy": False,
            "category": {
                kind.name.lower(): [{"id": code, "desc": f"{kind.value} {label}"} for code, label in codes.items()]
                for kind, codes in DIGITALCORE_CATEGORIES.items()
            },
        })
