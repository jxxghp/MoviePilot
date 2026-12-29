"""
按戏台之上公开前端调用契约回放搜索、认证下载和用户统计，凭据及账号均为合成值。
"""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from requests import Response

from app.application.search.session import torrent_snapshot
from app.application.site.observation import capture_site_search_observation
from app.domain.context import TorrentInfo
from app.modules.indexer import SPIDER_PARSER_CLASSES, IndexerModule
from app.modules.indexer.parser.stageabove import StageAboveSiteUserInfo
from app.modules.indexer.spider import stageabove
from app.schemas.exception import RateLimitExceededException
from app.schemas.types import MediaType

SITE = {"id": 42, "name": "戏台之上", "domain": "https://www.stageabove.top/",
        "schema": "StageAbove", "parser": "StageAbove", "apikey": "synthetic-key",
        "token": "unused-token", "cookie": "unused-cookie", "ua": "Synthetic-UA", "proxy": False,
        "category": {"movie": [{"id": 3}, {"id": 5}, {"id": 10}],
                     "tv": [{"id": 1}, {"id": 4}, {"id": 5}, {"id": 10}], "music": [{"id": 8}, {"id": 11}]}}
ITEM = {"id": 12, "name": "Synthetic.2026.1080p.WEB-DL", "small_descr": "合成资源",
        "size": "9007199254740993", "seeders": 7, "leechers": 3, "times_completed": 19,
        "added": "2026-12-17 10:20:30", "category": 4, "category_name": "剧集", "sp_state": 4,
        "promotion": {"up_multiplier": 2, "down_multiplier": 0},
        "promotion_active": True, "hr": 1, "tag_names": ["中字"]}


def response(data=None, status=200):
    """
    构造具有真实 HTTP 布尔语义并可断言关闭动作的响应。
    """
    result = Response()
    result.status_code = status
    result._content = json.dumps({"code": 0, "data": data}).encode()
    result.close = Mock()
    result.aclose = AsyncMock()
    return result


@pytest.fixture
def boundary(monkeypatch):
    """
    替换传输、流控和运行配置，保留真实参数构造及响应解析。
    """
    wait, async_wait, defer = Mock(), AsyncMock(), Mock()
    monkeypatch.setattr(stageabove, "wait_for_site_request", wait)
    monkeypatch.setattr(stageabove, "async_wait_for_site_request", async_wait)
    monkeypatch.setattr(stageabove, "defer_site_request", defer)
    result = response({"items": [ITEM], "total": 1, "page": 1, "per_page": 100})
    sync = Mock(get_res=Mock(return_value=result))
    asynchronous = Mock(get_res=AsyncMock(return_value=result))
    factory, async_factory = Mock(return_value=sync), Mock(return_value=asynchronous)
    monkeypatch.setattr(stageabove, "RequestUtils", factory)
    monkeypatch.setattr(stageabove, "AsyncRequestUtils", async_factory)
    return SimpleNamespace(result=result, sync=sync, asynchronous=asynchronous, factory=factory,
                           async_factory=async_factory, wait=wait, async_wait=async_wait, defer=defer)


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("keyword,page", [(None, 0), ("合成资源", 2)])
@pytest.mark.asyncio
async def test_stageabove_search_and_download_keep_authentication(boundary, asynchronous, keyword, page):
    """
    同异步均使用长期令牌，页码正确转换，搜索阶段不下载文件也不夹带 Cookie。
    """
    spider = stageabove.StageAboveSpider(SITE)
    boundary.result._content = json.dumps({"code": 0, "data": {"items": [ITEM], "total": page * 100 + 1,
                                                             "page": page + 1, "per_page": 100}}).encode()
    result = await spider.async_search(keyword, page=page) if asynchronous else spider.search(keyword, page=page)
    failed, items = result
    assert failed is False and len(items) == 1
    item = items[0]
    assert item["size"] == 9007199254740993
    assert (item["seeders"], item["peers"], item["grabs"]) == (7, 3, 19)
    assert (item["downloadvolumefactor"], item["uploadvolumefactor"]) == (0, 2)
    assert item["hit_and_run"] is True and item["labels"] == ["中字"]
    assert item["page_url"] == "https://www.stageabove.top/torrents/12"
    config, url = item["enclosure"][1:].split("]", 1)
    recipe = json.loads(base64.b64decode(config))
    assert recipe["cookie"] is False and recipe["allow_redirects"] is False and recipe["method"] == "get"
    assert recipe["header"]["Authorization"] == "Bearer synthetic-key"
    assert url == "https://www.stageabove.top/api/v1/torrents/12/download"
    params = {"page": page + 1, "per_page": 100, "sort": "id", "order": "desc"}
    if keyword:
        params["search"] = keyword
    client = boundary.asynchronous if asynchronous else boundary.sync
    client.get_res.assert_called_once_with(url="https://www.stageabove.top/api/v1/torrents", params=params,
                                           allow_redirects=False)
    if asynchronous:
        boundary.result.aclose.assert_awaited_once()
    else:
        boundary.result.close.assert_called_once()


@pytest.mark.parametrize("promotion,expected", [({"down_multiplier": 0, "up_multiplier": 1}, (0, 1)),
                                                ({"down_multiplier": 0.25, "up_multiplier": 3}, (0.25, 3)),
                                                ({"down_multiplier": 1, "up_multiplier": 1}, (1, 1)),
                                                (None, (None, None))])
def test_stageabove_uses_official_effective_promotion_factors(promotion, expected):
    """
    使用服务端当前计费倍率，兼容新增档位，缺少倍率时保留未知。
    """
    item = stageabove.StageAboveSpider(SITE)._parse_item({**ITEM, "sp_state": 99, "promotion": promotion})
    assert (item["downloadvolumefactor"], item["uploadvolumefactor"]) == expected


@pytest.mark.parametrize("status", [401, 403, 500])
def test_stageabove_errors_are_not_empty_success_and_response_closes(boundary, status):
    """
    认证和服务端错误保持失败，并关闭失败响应。
    """
    boundary.result.status_code = status
    spider = stageabove.StageAboveSpider(SITE)
    assert spider.search(None) == (True, [])
    assert spider.error_detail and "synthetic-key" not in spider.error_detail
    boundary.result.close.assert_called_once()


def test_stageabove_registration_and_missing_key_make_no_request(boundary):
    """
    资源路由选择专用协议，缺少长期令牌时提前给出配置指引。
    """
    assert SPIDER_PARSER_CLASSES["StageAbove"] is stageabove.StageAboveSpider
    assert IndexerModule.get_search_page_size(SITE) == 100
    spider = stageabove.StageAboveSpider({**SITE, "apikey": "", "token": ""})
    assert spider.search(None) == (True, [])
    assert spider.test_connection() == (False, stageabove.TOKEN_REQUIRED)
    boundary.sync.get_res.assert_not_called()


def test_stageabove_rate_limit_defers_and_closes_response(boundary):
    """
    HTTP 429 传播为共享冷却，不伪装成空列表。
    """
    boundary.result.status_code = 429
    with pytest.raises(RateLimitExceededException):
        stageabove.StageAboveSpider(SITE).search(None)
    boundary.defer.assert_called_once()
    boundary.result.close.assert_called_once()


@pytest.mark.parametrize("second_page_error", [False, True])
def test_stageabove_userdata_paginates_and_rejects_partial_statistics(monkeypatch, second_page_error):
    """
    完整分页才发布统计，第二页失败不能把部分做种体积写入站点数据。
    """
    profile = {"id": 42, "username": "合成用户", "class_name": "User", "uploaded": "9007199254740993",
               "downloaded": 1024, "seedbonus": "123.5", "added": "2025-01-02 03:04:05",
               "stats": {"seeding": 2, "leeching": 3, "uploads": 4}}
    replies = [response({"user": {"id": 42, "username": "合成用户"}}), response(profile),
               response({"items": [{"torrent_id": 11, "size": 1024}], "total": 2,
                         "page": 1, "per_page": 1, "type": "seeding"}),
               response({"items": [{"torrent_id": 11, "size": 2048}], "total": 2,
                         "page": 2, "per_page": 1, "type": "seeding"},
                        status=500 if second_page_error else 200)]
    client = Mock(get_res=Mock(side_effect=replies))
    monkeypatch.setattr("app.modules.indexer.parser.stageabove.wait_for_site_request", Mock())
    monkeypatch.setattr(StageAboveSiteUserInfo, "_size", 1)
    parser = StageAboveSiteUserInfo("戏台之上", SITE["domain"], "unused-cookie", "synthetic-key", None,
                                    request_utils=client, ua="Synthetic-UA")
    parser.parse()
    assert len(client.get_res.call_args_list) == 4
    assert [call.kwargs["url"] for call in client.get_res.call_args_list] == [
        "https://www.stageabove.top/api/v1/auth/me",
        "https://www.stageabove.top/api/v1/users/42",
        "https://www.stageabove.top/api/v1/users/42/resources?type=seeding&page=1&per_page=1",
        "https://www.stageabove.top/api/v1/users/42/resources?type=seeding&page=2&per_page=1",
    ]
    assert all(call.kwargs["cookies"] is None and call.kwargs["allow_redirects"] is False
               for call in client.get_res.call_args_list)
    assert all(call.kwargs["headers"]["Authorization"] == "Bearer synthetic-key"
               for call in client.get_res.call_args_list)
    assert all(reply.close.call_count == 1 for reply in replies)
    if second_page_error:
        assert parser.userid is None and parser.err_msg
    else:
        assert parser.userid == 42 and parser.username == "合成用户"
        assert parser.seeding == 2 and parser.seeding_size == 3072
        assert parser.upload == 9007199254740993 and parser.bonus == 123.5 and parser.leeching == 3


@pytest.mark.parametrize("mtype,cat,expected", [(MediaType.TV, None, [12]), (MediaType.MOVIE, None, []),
                                              (MediaType.MUSIC, "4,8", [12]), (None, "3", [])])
def test_category_filters_do_not_widen_and_keep_raw_page_facts(boundary, mtype, cat, expected):
    """
    API 只接受单分类，多分类在当前页筛选，过滤后的空列表仍保留正确的分页事实。
    """
    spider = stageabove.StageAboveSpider(SITE)
    with capture_site_search_observation() as observation:
        failed, result = spider.search(None, mtype=mtype, cat=cat)
    assert not failed and [int(x["page_url"].rsplit("/", 1)[-1]) for x in result] == expected
    assert observation.raw_count == 1 and observation.has_more is False
    params = boundary.sync.get_res.call_args.kwargs["params"]
    assert params.get("category") == (3 if cat == "3" else None)


@pytest.mark.parametrize("change", [{"page": 2}, {"per_page": 50}, {"total": 101}, {"items": []}])
def test_invalid_search_pagination_is_not_success(boundary, change):
    """
    错页、容量变化和缺失记录不能被当成成功列表或末页。
    """
    data = {"page": 1, "per_page": 100, "total": 1, "items": [ITEM], **change}
    boundary.result._content = json.dumps({"code": 0, "data": data}).encode()
    spider = stageabove.StageAboveSpider(SITE)
    assert spider.search(None) == (True, []) and spider.error_detail
    boundary.result.close.assert_called_once()


def test_restore_candidate_rebuilds_download_recipe_with_current_credentials():
    """
    搜索快照和 RSS 详情路径都能定位本站种子，更新 Token 后不再使用旧下载认证。
    """
    item = stageabove.StageAboveSpider(SITE)._parse_item(ITEM)
    torrent = TorrentInfo(site=42, **item)
    record = torrent_snapshot(torrent)
    current = {**SITE, "apikey": "new-synthetic-key"}
    restored = IndexerModule.restore_search_torrent(current, record)
    assert restored is not None
    encoded, url = restored.enclosure[1:].split("]", 1)
    assert json.loads(base64.b64decode(encoded))["header"]["Authorization"] == "Bearer new-synthetic-key"
    assert url == "https://www.stageabove.top/api/v1/torrents/12/download"
    assert stageabove.StageAboveSpider.torrent_id_from_url(url) == "12"
    rss = TorrentInfo(site=42, page_url="https://www.stageabove.top/torrents/12")
    assert IndexerModule.torrent_resource_identity(rss) == ("42", "id=12")
    assert stageabove.StageAboveSpider.torrent_id_from_url("https://other.test/torrents/12") is None


@pytest.mark.parametrize("path", [
    "/torrents/12", "/api/torrents/12/download", "/bff/web/torrents/12/download", "/api/v1/torrents/12/download",
])
def test_stageabove_identifies_torrents_in_current_and_legacy_urls(path):
    """
    当前 API、旧下载地址和网页详情都保留同一站内种子 ID。
    """
    assert stageabove.StageAboveSpider.torrent_id_from_url(f"https://www.stageabove.top{path}") == "12"


def test_connection_checks_token_and_closes_response(boundary):
    """
    连接检测验证当前用户，不能以 SPA 首页可达冒充认证成功。
    """
    boundary.result._content = json.dumps({"code": 0, "data": {"user": {"id": 42, "enabled": "yes"}}}).encode()
    spider = stageabove.StageAboveSpider({**SITE, "apikey": "  ", "token": "fallback-key"})
    assert spider.test_connection() == (True, "连接成功")
    assert boundary.factory.call_args.kwargs["headers"]["Authorization"] == "Bearer fallback-key"
    boundary.sync.get_res.assert_called_once_with(url="https://www.stageabove.top/api/v1/auth/me",
                                                  allow_redirects=False)
    boundary.result.close.assert_called_once()


def test_missing_token_in_userdata_reports_configuration_error():
    """
    缺少令牌时清除旧身份并给出配置提示，不发送 API 或网页请求。
    """
    client = Mock()
    parser = StageAboveSiteUserInfo("戏台之上", SITE["domain"], "unused-cookie", None, None, request_utils=client)
    parser.userid = 42
    parser.parse()
    assert parser.userid is None and parser.err_msg == stageabove.TOKEN_REQUIRED
    client.get_res.assert_not_called()
