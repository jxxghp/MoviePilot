"""
站点 SQLAlchemy 适配器的快照与事务边界测试。
"""

from datetime import datetime
from unittest.mock import Mock

import pytest

from app.application.security.image import SiteImageDomainCache
from app.application.site.contract import (
    SiteMutation,
    SitePriorityMutation,
    SiteSnapshot,
    SiteStatisticSnapshot,
    SiteUserDataMutation,
    SiteUserDataSnapshot,
)
from app.application.site.query import SiteQueryService
from app.chain.site import SiteChain
from app.db.adapters import site as site_adapter
from app.db.adapters.site import SessionSiteRepository, TransactionalSiteRepository
from app.db.models.site import Site
from app.db.models.siteicon import SiteIcon
from app.db.models.sitestatistic import SiteStatistic
from app.db.models.siteuserdata import SiteUserData
from app.db.oper.site import SiteOper
from app.db.session import SessionFactory, async_session_scope
from app.db.uow import SqlAlchemyAsyncUnitOfWork
from app.schemas.site import SiteUserData as SiteUserDataSchema


def _transactional_repository() -> TransactionalSiteRepository:
    """
    按生产组合方式构造短 Session 站点仓储。
    """
    return TransactionalSiteRepository(
        sync_session=SessionFactory,
        async_session=async_session_scope,
    )


@pytest.mark.asyncio
async def test_site_writes_refresh_image_domains(db, monkeypatch) -> None:
    """
    同步新增、同步改址和异步改址提交后均撤销旧图片域名快照。
    """
    db.watermark(Site)
    cache = SiteImageDomainCache()
    monkeypatch.setattr(site_adapter, "site_image_domains", cache)
    repository = _transactional_repository()
    source = SiteQueryService(repository=repository)
    original = await cache.get(source)
    assert repository.add(SiteMutation({
        "name": "图片缓存", "domain": "image-cache.example", "url": "https://old-image.example/",
    })).success
    snapshot = repository.get_by_domain("image-cache.example")
    assert snapshot is not None
    assert "https://old-image.example" in await cache.get(source) - original
    repository.update(snapshot.id, SiteMutation({"url": "https://new-image.example/"}))
    domains = await cache.get(source)
    assert "https://old-image.example" not in domains
    assert "https://new-image.example" in domains
    await repository.async_update(snapshot.id, SiteMutation({"url": "https://async-image.example/"}))
    domains = await cache.get(source)
    assert "https://new-image.example" not in domains
    assert "https://async-image.example" in domains


@pytest.mark.parametrize("old_content", [None, "", "data:image/ico;base64,QUJD"])
def test_missing_site_icon_ids_follow_cached_content(db, old_content) -> None:
    """
    未缓存及仅有旧地址的站点需要补抓，写入有效内容后退出补抓范围。
    """
    domain = "icon.example"
    site = Site(name="图标站点", domain=domain, url="https://icon.example/")
    db.add(site)
    db.watermark(SiteIcon)
    repository = _transactional_repository()
    assert site.id in repository.get_missing_icon_site_ids()
    db.add(SiteIcon(name=site.name, domain=domain, url="https://icon.example/favicon.ico", base64=old_content))
    assert (site.id in repository.get_missing_icon_site_ids()) == (not old_content)
    repository.update_icon(site.name, domain, "https://icon.example/static/favicon.png", "aWNvbg==")
    assert site.id not in repository.get_missing_icon_site_ids()


def test_transactional_repository_projects_frozen_site_snapshot(db) -> None:
    """
    独立仓储应在 Session 内复制 JSON 并返回不可变站点快照。
    """
    db.watermark(Site)
    note = {"nested": ["before"]}
    repository = _transactional_repository()

    result = repository.add(
        SiteMutation(
            {
                "name": "快照站点",
                "domain": "typed-site.example",
                "url": "https://typed-site.example/",
                "note": note,
                "is_active": True,
            }
        )
    )
    note["nested"].append("after")
    snapshot = repository.get_by_domain("typed-site.example")

    assert result.success is True
    assert isinstance(snapshot, SiteSnapshot)
    assert snapshot.note == {"nested": ["before"]}
    with pytest.raises(TypeError, match="不可修改"):
        # 主动修改快照中的嵌套数据，验证对外投影与持久对象隔离。
        snapshot.note["new"] = True  # type: ignore[index]


@pytest.mark.asyncio
async def test_transactional_repository_projects_related_snapshots(db) -> None:
    """
    用户数据、图标与统计查询均不得把 ORM 对象带出 Session。
    """
    db.add(
        SiteUserData(
            domain="related-site.example",
            name="关联站点",
            seeding_info={"size": [1, 2]},
            message_unread_contents=[{"title": "notice"}],
            err_msg="",
        ),
        SiteIcon(
            name="关联站点",
            domain="related-site.example",
            url="https://related-site.example/favicon.ico",
        ),
        SiteStatistic(
            domain="related-site.example",
            success=2,
            fail=1,
            note={"2026-08-28 10:00:00": 3},
        ),
    )
    repository = _transactional_repository()

    userdata = await repository.async_get_userdata_by_domain("related-site.example")
    icon = await repository.async_get_icon_by_domain("related-site.example")
    statistic = await repository.async_get_statistic_by_domain("related-site.example")

    assert isinstance(userdata[0], SiteUserDataSnapshot)
    assert userdata[0].seeding_info == {"size": [1, 2]}
    assert icon is not None and icon.domain == "related-site.example"
    assert isinstance(statistic, SiteStatisticSnapshot)
    assert statistic.note == {"2026-08-28 10:00:00": 3}


@pytest.mark.parametrize(
    ("ratio_fields", "expected_ratio"),
    [({}, 0), ({"ratio": None}, None), ({"ratio": 0}, 0), ({"ratio": 1.23}, 1.23)],
)
def test_userdata_ratio_preserves_null_and_default_through_storage(db, ratio_fields, expected_ratio) -> None:
    """
    首次写入与当天更新均保留显式空分享率，省略字段仍使用默认零值。
    """
    db.watermark(SiteUserData)
    domain = "nullable-ratio.example"
    repository = _transactional_repository()
    assert repository.update_userdata(
        domain, "空分享率站点", SiteUserDataMutation({"download": 0, **ratio_fields}),
    ).success

    def read_ratio():
        """
        通过生产查询 DTO 读取已提交的分享率。
        """
        records = SiteQueryService(repository).userdata_latest_sync()
        return next(item.ratio for item in records if item.domain == domain)

    assert read_ratio() == expected_ratio
    repository.update_userdata(domain, "空分享率站点", SiteUserDataMutation({"ratio": 2.5}))
    assert read_ratio() == 2.5
    repository.update_userdata(domain, "空分享率站点", SiteUserDataMutation({"ratio": None}))
    assert read_ratio() is None


def test_userdata_default_seeding_info_is_compatible_with_sync_query_dto(db) -> None:
    """
    省略做种明细时，查询 DTO 应收到空列表而不是 JSON 对象。
    """
    db.watermark(SiteUserData)
    domain = "default-seeding-info.example"
    db.add(SiteUserData(domain=domain, name="默认做种明细站点", err_msg=""))

    result = SiteQueryService(_transactional_repository()).userdata_latest_sync()

    userdata = next(item for item in result if item.domain == domain)
    assert userdata.seeding_info == []


@pytest.mark.parametrize(
    ("history", "refreshes"),
    [
        pytest.param([], [(5, 1), (5, 0)], id="first-seen"),
        pytest.param([("09:00:00", 0, "")], [(5, 1), (5, 0)], id="from-zero"),
        pytest.param([("09:00:00", 4, "")], [(5, 1), (5, 0)], id="increased"),
        pytest.param([("09:00:00", 7, "")], [(5, 1), (5, 0)], id="decreased"),
        pytest.param([("09:00:00", 5, "")], [(5, 0), (5, 0)], id="unchanged"),
        pytest.param([("09:00:00", 5, "")], [(0, 0), (5, 1)], id="read-then-new"),
        pytest.param([("09:00:00", 5, ""), ("15:00:00", 4, "")], [(5, 1)], id="same-day-rows"),
        pytest.param([("09:00:00", 4, ""), ("15:00:00", 5, "解析失败")], [(5, 1)], id="failed-row"),
    ],
)
def test_refresh_userdata_posts_count_only_unread_once(
    db,
    history: list[tuple[str, int, str]],
    refreshes: list[tuple[int, int]],
) -> None:
    """
    只有未读数量时，仅在首次出现或相对最近一次成功记录发生变化时通知。

    历史记录放在更早日期，连续刷新同时覆盖跨天比较与当天记录更新。
    """
    db.watermark(SiteUserData)
    domain = "unread-count.example"
    for updated_time, message_unread, err_msg in history:
        db.add(SiteUserData(
            domain=domain, name="未读站点", updated_day="2000-01-01",
            updated_time=updated_time, message_unread=message_unread, err_msg=err_msg,
        ))
    chain = object.__new__(SiteChain)
    chain.site_repository = _transactional_repository()
    chain.eventmanager = Mock()
    site = {"id": 1, "name": "未读站点", "url": f"https://{domain}/"}

    for current_unread, expected_posts in refreshes:
        chain.post_message = Mock()
        chain.run_module = Mock(return_value=SiteUserDataSchema(userid="1", message_unread=current_unread))

        chain.refresh_userdata(site)

        assert chain.post_message.call_count == expected_posts


def test_refresh_userdata_keeps_posting_unread_contents(db) -> None:
    """
    带消息正文时不按数量判重，无来源标识的消息保持每次发送。
    """
    db.watermark(SiteUserData)
    chain = object.__new__(SiteChain)
    chain.site_repository = _transactional_repository()
    chain.eventmanager = Mock()
    chain.post_message = Mock()
    chain.run_module = Mock(return_value=SiteUserDataSchema(
        userid="1", message_unread=5,
        message_unread_contents=[("标题", "2026-01-01 00:00:00", "正文")],
    ))
    site = {"id": 1, "name": "正文站点", "url": "https://unread-content.example/"}

    chain.refresh_userdata(site)
    chain.refresh_userdata(site)

    assert chain.post_message.call_count == 2


@pytest.mark.asyncio
async def test_session_repository_leaves_commit_and_rollback_to_caller(db) -> None:
    """
    请求级仓储仅暂存，外层回滚和提交应分别决定最终可见性。
    """
    db.watermark(Site)
    repository = _transactional_repository()
    domain = "request-site.example"

    async with async_session_scope() as session:
        request_repository = SessionSiteRepository(session)
        await request_repository.stage_create(
            SiteMutation(
                {
                    "name": "请求站点",
                    "domain": domain,
                    "url": f"https://{domain}/",
                    "pri": 1,
                }
            )
        )
        assert await request_repository.async_get_by_domain(domain) is not None
        await session.rollback()

    assert repository.get_by_domain(domain) is None

    async with async_session_scope() as session:
        request_repository = SessionSiteRepository(session)
        await request_repository.stage_create(
            SiteMutation(
                {
                    "name": "请求站点",
                    "domain": domain,
                    "url": f"https://{domain}/",
                    "pri": 1,
                }
            )
        )
        await SqlAlchemyAsyncUnitOfWork(session).commit()

    snapshot = repository.get_by_domain(domain)
    assert snapshot is not None and snapshot.pri == 1

    async with async_session_scope() as session:
        request_repository = SessionSiteRepository(session)
        await request_repository.stage_priorities((SitePriorityMutation(site_id=snapshot.id, priority=8),))
        await SqlAlchemyAsyncUnitOfWork(session).commit()

    # 本用例已构造非空数据，直接检查或修改其内容以验证快照契约。
    assert repository.get(snapshot.id).pri == 8  # type: ignore[union-attr]


@pytest.mark.parametrize("previous", [None, "", "https://rss-save.example/rss?passkey=OLD"])
def test_rss_compare_update_commits_with_nullable_fields(db, previous) -> None:
    """
    真实 SQL 条件正确匹配空字段，缺失补抓和旧链接续期都在返回成功前提交。
    """
    db.add(Site(name="RSS保存", domain="rss-save.example", url="https://rss-save.example/",
                rss=previous, cookie="FAKECOOKIE"))
    repository = _transactional_repository()
    original = repository.get_by_domain("rss-save.example")
    assert original is not None
    assert original.proxy is None and original.token is None

    result = repository.update_rss_if_unchanged(original, "https://rss-save.example/rss?passkey=NEW")

    assert result.success
    # 另开短会话读取，避免测试被当前 Session 的对象缓存误导。
    saved = _transactional_repository().get(original.id)
    assert saved is not None and saved.rss == "https://rss-save.example/rss?passkey=NEW"
    assert not repository.update_rss_if_unchanged(original, "https://rss-save.example/rss?passkey=STALE").success


@pytest.mark.parametrize("mutation", [
    {"rss": "https://rss-race.example/manual"}, {"cookie": "FAKENEWCOOKIE"},
    {"url": "https://new-rss-race.example/"}, {"ua": "New UA"}, {"apikey": "FAKEAPI"},
    {"token": "FAKETOKEN"}, {"proxy": 1}, {"timeout": 60}, {"render": 1},
    {"public": 1}, {"is_active": False},
])
def test_rss_compare_update_rejects_changed_configuration(db, mutation) -> None:
    """
    网络请求期间发生认证、访问配置或手工 RSS 修改时，单条条件更新不能覆盖新配置。
    """
    db.add(Site(name="RSS并发", domain="rss-race.example", url="https://rss-race.example/",
                rss="https://rss-race.example/rss?passkey=OLD", cookie="FAKECOOKIE"))
    repository = _transactional_repository()
    original = repository.get_by_domain("rss-race.example")
    assert original is not None
    changed = repository.update(original.id, SiteMutation(mutation))
    assert changed is not None

    result = repository.update_rss_if_unchanged(original, "https://rss-race.example/rss?passkey=NEW")

    assert not result.success
    assert repository.get(original.id) == changed


@pytest.mark.parametrize("recreate", [False, True])
def test_rss_compare_update_rejects_deleted_or_replaced_site(db, recreate) -> None:
    """
    删除站点或在同域名重建记录后，旧任务不得将新地址写入替代记录。
    """
    record = db.add(Site(name="RSS删除", domain="rss-delete.example", url="https://rss-delete.example/",
                         cookie="FAKECOOKIE"))
    repository = _transactional_repository()
    original = repository.get(record.id)
    assert original is not None
    db.session.delete(record)
    db.session.commit()
    if recreate:
        db.add(Site(id=original.id + 1, name="RSS重建", domain=original.domain, url=original.url,
                    cookie=original.cookie))

    assert not repository.update_rss_if_unchanged(original, "https://rss-delete.example/rss?passkey=NEW").success
    current = repository.get_by_domain("rss-delete.example")
    if recreate:
        assert current is not None and current.rss is None
    else:
        assert current is None


def test_rss_oper_leaves_transaction_to_caller(db) -> None:
    """
    Oper 的条件写入只暂存，调用方回滚后原地址仍可被独立会话读取。
    """
    record = db.add(Site(name="RSS回滚", domain="rss-rollback.example", url="https://rss-rollback.example/"))
    with SessionFactory() as session:
        result = SiteOper(db=session).update_rss_if_unchanged(
            record.id, "https://rss-rollback.example/rss?passkey=NEW", {"rss": None},
        )
        assert result[0]
        session.rollback()

    saved = _transactional_repository().get(record.id)
    assert saved is not None and saved.rss is None


def test_update_cookie_trims_surrounding_whitespace(db) -> None:
    """
    通过站点仓储更新 Cookie 时应裁剪首尾空白，避免带入非法请求头空格。
    """
    db.add(Site(name="Cookie裁剪", domain="cookie-trim.example", url="https://cookie-trim.example/"))
    repository = _transactional_repository()

    result = repository.update_cookie("cookie-trim.example", " sid=abc; uid=1 \n")

    assert result.success is True
    saved = repository.get_by_domain("cookie-trim.example")
    assert saved is not None and saved.cookie == "sid=abc; uid=1"


class _FixedDateTime:
    """
    固定返回指定时刻的 datetime 替身，把第 11 次访问的 note 键固定为最新值。
    """

    def __init__(self, value: datetime) -> None:
        """
        保存固定返回的日期时间。

        :param value: 每次 now() 都要返回的时刻
        """
        self._value = value

    def now(self) -> datetime:
        """
        返回构造时固定的时刻，替代 datetime.now()。

        :return: 固定时刻
        """
        return self._value


def test_success_averages_last_ten_notes_after_truncation(db, monkeypatch) -> None:
    """
    note 累计超过 10 条时，平均耗时按截断后保留的最近 10 个值计算，分母为 10。

    回归修复：曾在截断前取 len(note)=11 作分母，却用截断后 10 个值之和做分子，
    使平均耗时被低估约 9%。
    """
    domain = "avg-response.example"
    # 10 条历史耗时：最旧一条值为 1（超出上限后会被丢弃），其余 9 条值为 10。
    old_note = {
        f"2026-08-13 10:00:{index:02d}": (1 if index == 0 else 10)
        for index in range(10)
    }
    db.add(SiteStatistic(domain=domain, success=10, fail=0, seconds=1, note=old_note))

    # 固定第 11 次访问的时间键，晚于全部历史键，避免与历史键同秒冲突。
    monkeypatch.setattr(
        "app.db.oper.site.datetime",
        _FixedDateTime(datetime(2026, 8, 13, 10, 0, 30)),
    )
    SiteOper().success(domain, seconds=10)

    with SessionFactory() as session:
        saved = SiteStatistic.get_by_domain(session, domain)

    assert saved is not None
    # 截断后保留最近 10 个值：9 条历史 10 加上新增 10，合计 100，平均 = 100 // 10。
    assert saved.seconds == 10
    assert len(saved.note) == 10
    assert "2026-08-13 10:00:00" not in saved.note


@pytest.mark.asyncio
async def test_async_success_averages_last_ten_notes_after_truncation(db, monkeypatch) -> None:
    """
    异步站点访问成功与同步一致：note 超过 10 条时按截断后保留的 10 个值取平均。
    """
    domain = "avg-response-async.example"
    old_note = {
        f"2026-08-13 10:00:{index:02d}": (1 if index == 0 else 10)
        for index in range(10)
    }
    db.add(SiteStatistic(domain=domain, success=10, fail=0, seconds=1, note=old_note))

    monkeypatch.setattr(
        "app.db.oper.site.datetime",
        _FixedDateTime(datetime(2026, 8, 13, 10, 0, 30)),
    )
    await SiteOper().async_success(domain, seconds=10)

    with SessionFactory() as session:
        saved = SiteStatistic.get_by_domain(session, domain)

    assert saved is not None
    assert saved.seconds == 10
    assert len(saved.note) == 10
    assert "2026-08-13 10:00:00" not in saved.note
