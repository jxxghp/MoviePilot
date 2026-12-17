"""
按北洋园当前真实页面结构构造合成数据，验证首页迁移和完整用户统计。
"""

from unittest.mock import Mock

from app.modules.indexer import IndexerModule
from app.modules.indexer.parser.nexus_php import NexusPhpSiteUserInfo

HOME = """
<table id="info_block"><tr><td>
  <a href="userdetails.php?id=42" class="User_Name"><b><span>合成用户</span></b></a>
  <a href="logout.php">退出</a><a href="/classes.php#1"><span>无名小辈</span></a>
  魔力值 [<a href="mybonus.php">使用</a>]: <a href="bonus.php?show=log">1,234.5</a>
  做种积分: <a href="bonus.php?show=description">9,876.5</a>
  <span>上传量:</span> 3.5 TiB
  <img class="arrowup">2<img class="arrowdown">3
</td></tr></table>
<a href="userdetails.php?id=99">其他用户</a><p>总上传量: 999 PiB</p>
"""
DETAIL = """
<table><tr><td>加入日期</td><td>2025-01-02 03:04:05 (<span>1年前</span>)</td></tr>
<tr><td>等级</td><td><span>无名小辈</span></td></tr></table>
"""
SEEDING = """
<b>2</b>条记录 - 总大小3.0 GiB<br><table class="coltable table-left torrentlist">
<tr><td>类型</td><td>标题</td><td><img class="size" alt="size"></td>
<td><img class="seeders" alt="seeders"></td><td>下载数</td></tr>
<tr><td>电影</td><td><a href="details.php?id=11">合成资源一</a></td><td>1.0<br>GiB</td><td>7</td><td>0</td></tr>
<tr><td>剧集</td><td><a href="details.php?id=12">合成资源二</a></td><td>2.0<br>GiB</td><td>8</td><td>1</td></tr>
</table>
"""


def test_tjupt_userdata_lifecycle_uses_configured_page_and_complete_seeding(monkeypatch):
    """
    新首页无资料时从资源指定的种子页读取，不混用做种积分，也不重复累加做种数。
    """
    pages = {"https://www.tjupt.org/torrents.php": HOME,
             "https://www.tjupt.org/userdetails.php?id=42": DETAIL,
             "https://www.tjupt.org/getusertorrentlistajax.php?userid=42&type=seeding": SEEDING}
    calls = []

    def read(_parser, url, **_kwargs):
        """
        只允许读取合成页面，错误路由直接使测试失败。
        """
        calls.append(url)
        return pages[url]

    monkeypatch.setattr(NexusPhpSiteUserInfo, "_get_page_content", read)
    module = object.__new__(IndexerModule)
    module._site_schemas = [NexusPhpSiteUserInfo]
    result = module.refresh_userdata({"name": "北洋园", "url": "https://www.tjupt.org/", "schema": "NexusPhp",
                                      "userdata_path": "torrents.php", "cookie": "synthetic-cookie"})
    assert result is not None and str(result.userid) == "42"
    assert result.username == "合成用户" and result.user_level == "无名小辈"
    assert result.bonus == 1234.5 and result.upload == int(3.5 * 1024 ** 4)
    assert result.download == 0 and result.ratio == 0
    assert result.seeding == 2 and result.seeding_size == 3 * 1024 ** 3
    assert result.leeching == 3 and result.join_at == "2025-01-02 03:04:05"
    assert calls == list(pages)


def test_tjupt_spa_does_not_create_a_user_identity():
    """
    登录页和新版空壳首页不应从任意链接猜测登录身份。
    """
    parser = NexusPhpSiteUserInfo("北洋园", "https://www.tjupt.org/torrents.php", None, None, None,
                              request_utils=Mock())
    parser._parse_site_page('<html><div id="root"></div></html>')
    assert parser.userid is None
