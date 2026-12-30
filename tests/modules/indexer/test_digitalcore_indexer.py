"""
用合成响应验证 DigitalCore 搜索、资源注册、取种地址和鉴权边界。
"""

from unittest.mock import AsyncMock, Mock

import pytest

import app.modules.indexer as indexer
from app.application.search.session import torrent_snapshot
from app.application.site import catalog
from app.modules.indexer.spider import digitalcore as dc
from app.schemas.exception import RateLimitExceededException
from app.schemas.types import MediaType

SITE = {"name": "DigitalCore", "domain": "https://digitalcore.club/", "id": 91, "parser": "DigitalCore",
        "apikey": "sample-key", "ua": "test", "cookie": "ignored", "pri": 3}
ITEM = {"name": "Example.2026.WEB", "id": 14, "size": 18 * 1024**3, "category": 6, "frileech": 1,
        "added": "2026-12-03 09:10:11", "imdbid2": "tt1234567", "seeders": 8, "leechers": 3, "times_completed": 11}
URL = "https://digitalcore.club/api/v1/torrents/download/14"


@pytest.fixture
def requests(monkeypatch):
    """
    只替换同步、异步客户端的请求边界，保留真实上下文管理器。
    """
    response = Mock(status_code=200, aclose=AsyncMock())
    response.json.return_value = [ITEM]
    sync, asynchronous = Mock(return_value=response), AsyncMock(return_value=response)
    monkeypatch.setattr(dc.RequestUtils, "request", sync)
    monkeypatch.setattr(dc.AsyncRequestUtils, "request", asynchronous)
    return response, sync, asynchronous


def test_registration_is_additive():
    """
    只补充一次站点目录，不覆盖新资源。
    """
    helper = Mock()
    helper.get_indexsites.side_effect = [{}, {catalog.DIGITALCORE_DOMAIN: {}}]
    catalog.register_supplemental_indexers(helper)
    catalog.register_supplemental_indexers(helper)
    helper.add_indexer.assert_called_once()
    declaration = helper.add_indexer.call_args.kwargs
    assert declaration["domain"] == catalog.DIGITALCORE_DOMAIN
    assert declaration["indexer"]["parser"] == SITE["parser"]
    assert not declaration["indexer"]["public"]
    category = declaration["indexer"]["category"]
    assert {"id": 12, "desc": "电视剧 合集"} in category["tv"]
    assert {"id": 6, "desc": "电影 1080p"} in category["movie"]


def test_connection_key_only(requests):
    """
    探测只申请一条数据，不能为网页登录背书。
    """
    _, sync, _ = requests
    assert not indexer.IndexerModule.test_site({**SITE, "apikey": ""}).success
    sync.assert_not_called()
    probe = indexer.IndexerModule.test_site(SITE)
    assert probe.supported and probe.success and not probe.cookie_verified
    assert sync.call_args.kwargs["params"]["limit"] == 1
    assert sync.call_args.kwargs["allow_redirects"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("keyword", ["tt1234567", None])
async def test_indexer_search_and_refresh(requests, monkeypatch, asynchronous, keyword):
    """
    搜索、订阅刷新都应保留站点、分页、优惠、媒体身份和私有链接边界。
    """
    _, sync, async_request = requests
    health = Mock(async_success=AsyncMock())
    monkeypatch.setattr(indexer, "get_configured_site_health_service", lambda: health)
    monkeypatch.setattr(indexer, "SitesHelper", Mock(return_value=Mock(check=Mock(return_value=(False, "")))))
    module = object.__new__(indexer.IndexerModule)
    method = "search_torrents" if keyword else "refresh_torrents"
    args = {"site": SITE, "keyword": keyword, "page": 2, "mtype": MediaType.MOVIE}
    if asynchronous:
        result = await getattr(module, "async_" + method)(**args)
    else:
        result = getattr(module, method)(**args)
    params = (async_request if asynchronous else sync).call_args.kwargs["params"]
    assert params["index"] == 200 and params["limit"] == 100
    assert params["searchText"] == (keyword or "") and 6 in params["categories[]"]
    item, = result
    assert (item.site, item.site_order, item.media_id) == (91, 3, "tt1234567")
    assert item.category == MediaType.MOVIE.value
    assert (item.size, item.seeders, item.peers, item.grabs) == (ITEM["size"], 8, 3, 11)
    assert item.downloadvolumefactor == 0 and item.hit_and_run
    assert item.enclosure == URL and SITE["apikey"] not in repr(item)
    assert module.torrent_resource_identity(item) == ("91", "id=14")
    snapshot = torrent_snapshot(item)
    assert not snapshot["enclosure"] and SITE["apikey"] not in repr(snapshot)
    restored = module.restore_search_torrent(SITE, snapshot)
    assert restored.enclosure == URL and restored.site == 91


@pytest.mark.parametrize("status,data", [(401, []), (403, []), (302, []), (500, []), (200, {}), (200, [None])])
def test_error_is_not_empty_success(requests, status, data):
    """
    认证和协议失败不得算成无匹配。
    """
    response, _, _ = requests
    response.status_code = status
    response.json.return_value = data
    spider = dc.DigitalCoreSpider(SITE)
    assert spider.search() == (True, [])
    assert spider.error_detail and SITE["apikey"] not in spider.error_detail


def test_rate_limit_and_empty_page(requests):
    """
    空列表正常结束分页，429 交给宿主冷却。
    """
    response, _, _ = requests
    spider = dc.DigitalCoreSpider(SITE)
    response.json.return_value = []
    assert spider.search() == (False, [])
    response.status_code = 429
    with pytest.raises(RateLimitExceededException):
        spider.search()


def test_unconfirmed_promotion_and_category(requests):
    """
    大包不推测免费。显式分类优先，单条异常不影响其余记录。
    """
    response, sync, _ = requests
    response.json.return_value = [{**ITEM, "id": "../2"}, {**ITEM, "category": 12, "frileech": "0"}]
    failed, rows = dc.DigitalCoreSpider(SITE).search(mtype=MediaType.TV, cat="12,13")
    assert not failed and len(rows) == 1
    assert rows[0]["downloadvolumefactor"] == 1 and rows[0]["category"] == MediaType.TV.value
    assert sync.call_args.kwargs["params"]["categories[]"] == [12, 13]


@pytest.mark.parametrize("url", [URL + "?x", URL + "#fragment", URL + "/../2", URL.replace("https:", "http:"),
                                 URL.replace(".club", ".club.invalid"), URL.replace(".club", ".club@invalid")])
def test_only_canonical_download_url_is_authenticated(url):
    """
    不允许把密钥附加到非规范路径或其他来源。
    """
    assert not dc.download_domain(url)
