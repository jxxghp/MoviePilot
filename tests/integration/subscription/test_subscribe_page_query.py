"""
测试订阅列表与分页接口的服务端筛选、搜索、排序、自定义顺序与权限隔离。
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.endpoints.subexecution import _accessible_subscription_ids
from app.api.endpoints.subscribe import read_subscribe_page, router
from app.api.response import COLLECTION_TOTAL_HEADER
from app.application.subscription.contract import SubscriptionPageWindow
from app.application.subscription.query import (
    SubscriptionQueryService,
    _compute_subscribe_effective_progress,
    _compute_subscribe_status,
    _compute_type_counts,
    _matches_subscribe_status,
    _parse_subscribe_timestamp,
    _sort_subscribe_views,
    normalize_subscribe_media_type,
    normalize_subscribe_sort_by,
    normalize_subscribe_sort_order,
    normalize_subscribe_status,
)
from app.db.adapters.subscription import SessionSubscriptionRepository, TransactionalSubscriptionRepository
from app.db.models.subscribe import Subscribe
from app.db.session import SessionFactory, async_session_scope
from app.schemas.subscribe import Subscribe as SubscribeSchema


@dataclass
class _StubSubscribeRecord:
    """
    用于模拟订阅仓储返回的轻量记录对象。

    :ivar id: 订阅主键
    :ivar name: 订阅名称
    :ivar type: 媒体类型
    :ivar state: 订阅状态码
    :ivar date: 创建时间
    :ivar last_update: 最后更新时间
    :ivar year: 年份
    :ivar keyword: 自定义搜索词
    :ivar description: 简介
    :ivar username: 归属用户名
    :ivar owner_identity: 归属身份标识
    :ivar total_episode: 总集数
    :ivar start_episode: 开始集数
    :ivar lack_episode: 缺失集数
    :ivar best_version: 洗版标记
    :ivar total_tracks: 专辑总曲目数
    :ivar downloaded_tracks: 已下载音轨列表
    :ivar music_type: 音乐实体类型
    :ivar season: 季号
    :ivar activity_key: 活动键
    :ivar media_source: 媒体来源
    :ivar media_id: 媒体原生标识
    :ivar episode_group: 剧集组
    """

    id: int
    name: str
    type: str = "电视剧"
    state: str = "R"
    date: str = "2026-01-01 00:00:00"
    last_update: Optional[str] = None
    year: Optional[str] = "2026"
    keyword: Optional[str] = None
    description: Optional[str] = None
    username: Optional[str] = "admin"
    owner_identity: Optional[str] = None
    total_episode: int = 0
    start_episode: int = 0
    lack_episode: int = 0
    best_version: int = 0
    total_tracks: Optional[int] = None
    downloaded_tracks: Optional[list[str]] = None
    music_type: Optional[str] = None
    season: Optional[int] = None
    activity_key: Optional[str] = None
    media_source: Optional[str] = None
    media_id: Optional[str] = None
    episode_group: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        """
        将模拟订阅记录转换为与 ORM 一致的字典表示。

        :return: 订阅字段字典
        """
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "state": self.state,
            "date": self.date,
            "last_update": self.last_update,
            "year": self.year,
            "keyword": self.keyword,
            "description": self.description,
            "username": self.username,
            "owner_identity": self.owner_identity,
            "total_episode": self.total_episode,
            "start_episode": self.start_episode,
            "lack_episode": self.lack_episode,
            "best_version": self.best_version,
            "total_tracks": self.total_tracks,
            "downloaded_tracks": self.downloaded_tracks,
            "music_type": self.music_type,
            "season": self.season,
        }


class _StubSubscriptionRepo:
    """
    用于验证服务端分页查询的内存订阅仓储桩。
    """

    def __init__(self, records: list[_StubSubscribeRecord]) -> None:
        """
        保存预置的模拟订阅记录。

        :param records: 订阅记录列表
        """
        self._records = list(records)

    async def async_sorted_page(self, window: SubscriptionPageWindow) -> None:
        """
        内存桩只提供原始数据，覆盖非标准日期等需要应用层排序的兼容路径。
        """
        return None

    async def async_list(
        self,
        state: Optional[str] = None,
        page: Optional[int] = None,
        count: Optional[int] = None,
    ) -> list[_StubSubscribeRecord]:
        """
        返回全部或按状态窗口切分的模拟记录。

        :param state: 可选状态过滤
        :param page: 可选页码
        :param count: 可选每页条数
        :return: 匹配的订阅记录列表
        """
        rows = self._records
        if state:
            states = set(state.split(","))
            rows = [item for item in rows if item.state in states]
        if page is not None and count is not None:
            start = (page - 1) * count
            return rows[start : start + count]
        return list(rows)

    async def async_list_by_username(
        self,
        username: str,
        state: Optional[str] = None,
        mtype: Optional[str] = None,
        page: Optional[int] = None,
        count: Optional[int] = None,
        *,
        owner_identity: str | None = None,
    ) -> list[_StubSubscribeRecord]:
        """
        按用户名或归属身份过滤模拟订阅记录。

        :param username: 用户名
        :param state: 可选状态
        :param mtype: 可选媒体类型
        :param page: 可选页码
        :param count: 可选每页条数
        :param owner_identity: 可选归属身份
        :return: 过滤后的订阅记录列表
        """
        rows = [
            item
            for item in self._records
            if (item.owner_identity == owner_identity if owner_identity is not None else item.username == username)
        ]
        if state:
            rows = [item for item in rows if item.state == state]
        if mtype:
            rows = [item for item in rows if item.type == mtype]
        if page is not None and count is not None:
            start = (page - 1) * count
            return rows[start : start + count]
        return rows

    async def async_count(
        self,
        state: Optional[str] = None,
        username: Optional[str] = None,
        mtype: Optional[str] = None,
        *,
        owner_identity: str | None = None,
    ) -> int:
        """
        返回模拟仓储中的记录总数。

        :param state: 可选状态
        :param username: 可选用户名
        :param mtype: 可选媒体类型
        :param owner_identity: 可选归属身份
        :return: 匹配记录数
        """
        if owner_identity is not None or username:
            rows = await self.async_list_by_username(
                username or "",
                state=state,
                mtype=mtype,
                owner_identity=owner_identity,
            )
            return len(rows)
        rows = await self.async_list(state=state)
        if mtype:
            rows = [item for item in rows if item.type == mtype]
        return len(rows)


class _StubUserConfig:
    """
    用于模拟用户自定义订阅排序配置的配置服务桩。
    """

    def __init__(self, values: dict[tuple[str, str], Any]) -> None:
        """
        保存按 ``(username, key)`` 索引的配置值。

        :param values: 配置映射表
        """
        self._values = values

    def get(self, username: str, key: str) -> Any:
        """
        同步读取指定用户的配置值。

        :param username: 用户名
        :param key: 配置键
        :return: 预设配置值
        """
        return self._values.get((username, key))

    async def async_get(self, username: str, key: str) -> Any:
        """
        异步读取指定用户的配置值。

        :param username: 用户名
        :param key: 配置键名
        :return: 配置值，不存在时返回 None
        """
        return self._values.get((username, key))


def _make_query(records: list[_StubSubscribeRecord]) -> SubscriptionQueryService:
    """
    构造绑定内存仓储桩的订阅查询服务。

    :param records: 预置订阅记录列表
    :return: 订阅查询服务实例
    """
    repo: Any = _StubSubscriptionRepo(records)
    return SubscriptionQueryService(repo, async_repository=repo)


def _make_user(name: str = "admin", *, is_superuser: bool = True, identity: Optional[str] = None) -> Any:
    """
    构造用于端点测试的轻量用户主体。

    :param name: 用户名
    :param is_superuser: 是否为超级用户
    :param identity: 可选稳定归属身份
    :return: 轻量用户对象
    """
    return SimpleNamespace(name=name, is_superuser=is_superuser, notification_identity=identity)


@pytest.mark.asyncio
async def test_read_subscribe_page_filters_searches_sorts_and_paginates() -> None:
    """
    订阅分页接口应在服务端完成全量筛选、搜索、排序后再切片，并返回精确总数与各类型计数。
    """
    records = [
        _StubSubscribeRecord(
            id=1,
            name="沙丘",
            type="电影",
            state="R",
            date="2026-01-01 10:00:00",
            last_update="2026-01-05 10:00:00",
            year="2021",
            best_version=1,
        ),
        _StubSubscribeRecord(
            id=2,
            name="三体",
            type="电视剧",
            state="R",
            date="2026-01-03 10:00:00",
            last_update="2026-01-02 10:00:00",
            total_episode=10,
            lack_episode=2,
        ),
        _StubSubscribeRecord(
            id=3,
            name="辐射",
            type="电视剧",
            state="S",
            date="2026-01-04 10:00:00",
            last_update="2026-01-08 10:00:00",
            total_episode=8,
            lack_episode=8,
            keyword="Fallout",
        ),
        _StubSubscribeRecord(
            id=4,
            name="黑镜",
            type="电视剧",
            state="R",
            date="2026-01-02 10:00:00",
            last_update="2026-01-09 10:00:00",
            total_episode=6,
            lack_episode=6,
        ),
        _StubSubscribeRecord(
            id=5,
            name="夜曲专辑",
            type="音乐",
            state="P",
            date="2026-01-05 10:00:00",
            music_type="album",
            total_tracks=10,
            downloaded_tracks=["t1", "t2", "t3"],
        ),
    ]
    query = _make_query(records)
    admin = _make_user("admin", is_superuser=True)
    status_service: Any = SimpleNamespace()

    # 按剧集缺集倒序分页，每页 2 条
    page1 = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        page=1,
        count=2,
        mtype="电视剧",
        sort_by="lack_episode",
    )
    assert [item.id for item in page1.items] == [3, 4]
    assert page1.total == 3
    assert page1.has_more is True
    assert page1.type_counts.all == 5
    assert page1.type_counts.movie == 1
    assert page1.type_counts.tv == 3
    assert page1.type_counts.music == 1
    assert "block_versions" not in page1.model_dump()
    options = dict(query=query, status_service=status_service, current_user=admin,
                   page=1, count=2, mtype="电视剧", sort_by="lack_episode")
    initial = await read_subscribe_page(**options, blocks="v1")
    assert initial.items == page1.items and len(initial.block_versions) == 1
    previous = "v1." + initial.block_versions[0]
    unchanged = await read_subscribe_page(**options, blocks=previous)
    assert unchanged.items == [] and unchanged.total == 3 and unchanged.has_more
    moved = await read_subscribe_page(**{**options, "page": 2}, blocks=previous)
    assert moved.items and moved.block_versions != initial.block_versions

    page2 = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        page=2,
        count=2,
        mtype="电视剧",
        sort_by="lack_episode",
    )
    assert [item.id for item in page2.items] == [2]
    assert page2.has_more is False

    # 服务端关键词搜索可命中自定义搜索词（忽略大小写）
    searched = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        page=1,
        count=24,
        keyword="fallout",
    )
    assert [item.id for item in searched.items] == [3]
    assert searched.total == 1

    # 状态筛选支持 subscribing、not_started、paused、pending、best_version、active
    subscribing = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        mtype="电视剧",
        status="subscribing",
    )
    assert [item.id for item in subscribing.items] == [2]

    not_started = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        mtype="电视剧",
        status="not_started",
    )
    assert [item.id for item in not_started.items] == [4]

    best_version = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        status="best_version",
    )
    assert [item.id for item in best_version.items] == [1]

    paused = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        status="paused",
    )
    assert [item.id for item in paused.items] == [3]

    pending = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        status="pending",
    )
    assert [item.id for item in pending.items] == [5]

    active = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        status="active",
    )
    assert {item.id for item in active.items} == {1, 2, 4, 5}


@pytest.mark.asyncio
async def test_read_subscribe_page_supports_custom_order_and_progress_sort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    自定义排序应读取用户排序配置并把未配置项按添加时间倒序排在后面，进度排序按完成比例降序。
    """
    records = [
        _StubSubscribeRecord(
            id=10,
            name="B剧",
            type="电视剧",
            date="2026-01-01 00:00:00",
            total_episode=10,
            lack_episode=5,
        ),
        _StubSubscribeRecord(
            id=11,
            name="A剧",
            type="电视剧",
            date="2026-01-03 00:00:00",
            total_episode=10,
            lack_episode=1,
        ),
        _StubSubscribeRecord(
            id=12,
            name="C剧",
            type="电视剧",
            date="2026-01-02 00:00:00",
            total_episode=10,
            lack_episode=10,
        ),
    ]
    user_config = _StubUserConfig({("admin", "SubscribeTvOrder"): [{"id": 12}, {"id": 10}]})
    monkeypatch.setattr(
        "app.api.endpoints.subscribe.get_configured_user_configuration",
        lambda: user_config,
    )
    query = _make_query(records)
    admin = _make_user("admin", is_superuser=True)
    status_service: Any = SimpleNamespace()

    custom_page = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        page=1,
        count=2,
        mtype="电视剧",
        sort_by="custom",
    )
    assert [item.id for item in custom_page.items] == [12, 10]
    assert custom_page.has_more is True

    custom_page2 = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        page=2,
        count=2,
        mtype="电视剧",
        sort_by="custom",
    )
    assert [item.id for item in custom_page2.items] == [11]

    progress_page = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        page=1,
        count=10,
        mtype="电视剧",
        sort_by="progress",
    )
    assert [item.id for item in progress_page.items] == [11, 10, 12]

    name_page = await read_subscribe_page(
        query=query,
        status_service=status_service,
        current_user=admin,
        page=1,
        count=10,
        mtype="电视剧",
        sort_by="name",
    )
    assert [item.id for item in name_page.items] == [11, 10, 12]


def test_legacy_subscription_list_ignores_page_only_filters() -> None:
    """
    旧客户端多传筛选参数时，列表顺序、分页和归属计数仍按原契约返回。
    """
    query = _make_query([
        _StubSubscribeRecord(id=1, name="甲", type="电影", owner_identity="one"),
        _StubSubscribeRecord(id=2, name="乙", type="电视剧", owner_identity="one"),
        _StubSubscribeRecord(id=3, name="丙", type="电影", owner_identity="two"),
    ])
    app = FastAPI()
    app.include_router(router, prefix="/subscribe")
    route = next(item for item in router.routes if item.path == "/" and "GET" in item.methods)
    overrides = {
        "query": lambda: query,
        "status_service": lambda: SimpleNamespace(),
        "current_user": lambda: _make_user("renamed", is_superuser=False, identity="one"),
    }
    for dependency in route.dependant.dependencies:
        app.dependency_overrides[dependency.call] = overrides[dependency.name]
    params = {"type": "movie", "status": "R", "keyword": "丙", "sort_by": "date", "sort_order": "desc"}
    with TestClient(app) as client:
        full = client.get("/subscribe/", params=params)
        assert full.status_code == 200
        assert [item["id"] for item in full.json()["data"]] == [1, 2]
        second = client.get("/subscribe/", params={**params, "page": 2, "count": 1})
        assert second.headers[COLLECTION_TOTAL_HEADER] == "2"
        assert second.headers["X-Result-Count"] == "1"
        assert [item["id"] for item in second.json()["data"]] == [2]
    parameters = app.openapi()["paths"]["/subscribe/"]["get"]["parameters"]
    assert {item["name"] for item in parameters if item["in"] == "query"}.isdisjoint(params)


@pytest.mark.asyncio
async def test_subscription_database_page_respects_owner_and_sort(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    常用排序仅加载当前页，状态计数限定账号，跨类型计数不受筛选影响。
    """
    owner = "page-owner"
    for index, (kind, state) in enumerate((("电影", "R"), ("电视剧", "S"), ("电影", "P"), ("电影", "R"))):
        db.add(Subscribe(
            name=f"订阅{index}", type=kind, username="previous", owner_identity=owner, state=state,
            media_source="themoviedb", media_id=str(index + 1), date="2026-01-01 00:00:00", lack_episode=index, best_version=int(index == 2),
            last_update="2026-01-02 00:00:00" if index == 0 else None,
        ))
    db.add(Subscribe(name="其他账号", type="电影", username="renamed", owner_identity="someone-else"))
    async with async_session_scope() as session:
        repository = SessionSubscriptionRepository(session)
        query = SubscriptionQueryService(repository, async_repository=repository)

        async def reject_full_read(*args: Any, **kwargs: Any) -> None:
            """
            常规分页不得回退到全表快照。
            """
            pytest.fail("unexpected full subscription read")

        monkeypatch.setattr(repository, "async_list_by_username", reject_full_read)
        member = SimpleNamespace(name="renamed", is_superuser=False, notification_identity=owner)
        owned = await _accessible_subscription_ids(query, member)
        assert len(owned) == 4 and owned == await query.owned_ids("previous")
        assert not owned.intersection(await query.owned_ids("renamed"))
        assert await query.owned_ids("previous", owner_identity="unknown") == set()
        assert await _accessible_subscription_ids(query, SimpleNamespace(is_superuser=True)) is None
        for status, sort, direction, expected in (
            (None, "date", "desc", [3, 2, 0]), ("active", "date", "asc", [0, 2, 3]),
            ("pending", "date", "desc", [2]), ("paused", "date", "desc", []),
            ("best_version", "date", "desc", [2]), (None, "last_update", "desc", [0, 3, 2]),
            (None, "lack_episode", "asc", [0, 2, 3]),
        ):
            for page in range(1, len(expected) + 2):
                rows, total, counts = await query.query_public_page(
                    "renamed", owner_identity=owner, mtype="movie", page=page, count=1,
                    sort_by=sort, sort_order=direction, status=status, include_type_counts=True,
                )
                assert total == len(expected)
                assert [item.name for item in rows] == [f"订阅{i}" for i in expected[page - 1:page]]
                assert (counts.all, counts.movie, counts.tv, counts.music) == (4, 3, 1, 0)

    repository_tx = TransactionalSubscriptionRepository(SessionFactory, async_session_scope)
    service = SubscriptionQueryService(repository_tx, async_repository=repository_tx)
    assert await service.owned_ids("renamed", owner_identity=owner) == owned
    rows, total, _ = await service.query_public_page("previous", sort_by="date", page=1, count=1)
    assert total == 4 and rows[0].name == "订阅3"
    db.add(Subscribe(name="旧格式", type="电影", username="previous", date="2026-01-01T04:00:00+08:00"))
    rows, total, _ = await service.query_public_page("previous", sort_by="date", page=1, count=1)
    assert total == 5 and rows[0].name == "订阅3"


def test_subscribe_query_helpers_and_sorting_branches() -> None:
    """
    覆盖订阅类型/状态/时间解析、进度状态推导与全排序方向分支，确保服务端查询口径完整稳定。
    """
    assert normalize_subscribe_media_type(None) is None
    assert normalize_subscribe_media_type("all") is None
    assert normalize_subscribe_media_type("movie") == "电影"
    assert normalize_subscribe_media_type("电视剧") == "电视剧"
    assert normalize_subscribe_media_type("纪录片") == "纪录片"

    assert normalize_subscribe_status("ALL") is None
    assert normalize_subscribe_status("enabled") == "active"
    assert normalize_subscribe_status("paused") == "paused"

    assert normalize_subscribe_sort_by("") is None
    assert normalize_subscribe_sort_by("unknown_field") == "date"
    assert normalize_subscribe_sort_order("asc", "date") == "asc"
    assert normalize_subscribe_sort_order("desc", "name") == "desc"
    assert normalize_subscribe_sort_order(None, "custom") == "asc"
    assert normalize_subscribe_sort_order(None, "date") == "desc"

    assert _parse_subscribe_timestamp(None) == 0.0
    assert _parse_subscribe_timestamp("invalid-date") == 0.0
    ts_z = _parse_subscribe_timestamp("2026-05-01T12:00:00Z")
    ts_offset = _parse_subscribe_timestamp("2026-05-01T20:00:00+08:00")
    assert ts_z == ts_offset and ts_z > 0.0
    assert _parse_subscribe_timestamp("2026/05/01 12:30") > 0.0
    assert _parse_subscribe_timestamp("2026-05-01") > 0.0

    music_album_done = SubscribeSchema(
        id=1, name="AlbumDone", type="音乐", music_type="album", total_tracks=10, completed_tracks=10, state="R"
    )
    music_album_partial = SubscribeSchema(
        id=2, name="AlbumPart", type="音乐", music_type="album", total_tracks=10, completed_tracks=4, state="R"
    )
    music_album_empty = SubscribeSchema(
        id=3, name="AlbumEmpty", type="音乐", music_type="album", total_tracks=0, completed_tracks=0, state="R"
    )
    music_album_zero = SubscribeSchema(
        id=4, name="AlbumZero", type="音乐", music_type="album", total_tracks=8, completed_tracks=0, state="R"
    )
    music_artist = SubscribeSchema(id=5, name="Artist", type="音乐", music_type="artist", state="R")
    tv_best = SubscribeSchema(
        id=6,
        name="TvBest",
        type="电视剧",
        total_episode=12,
        start_episode=3,
        lack_episode=4,
        best_version=1,
        completed_episode=7,
        state="R",
        date="2026-03-01 00:00:00",
        last_update="2026-04-02 00:00:00",
    )
    tv_done = SubscribeSchema(
        id=7,
        name="TvDone",
        type="电视剧",
        total_episode=10,
        lack_episode=0,
        completed_episode=10,
        state="R",
        date="2026-03-02 00:00:00",
        last_update="2026-04-01 00:00:00",
    )
    tv_zero = SubscribeSchema(id=8, name="TvZero", type="电视剧", total_episode=0, state="R")
    pending_sub = SubscribeSchema(id=9, name="Pending", type="电影", state="P")
    paused_sub = SubscribeSchema(id=10, name="Paused", type="电影", state="S")
    unknown_type_sub = SubscribeSchema(id=11, name="Other", type="纪录片", state="R")

    assert _compute_subscribe_effective_progress(music_album_partial) == (4, 10)
    assert _compute_subscribe_effective_progress(music_album_empty) == (0, 0)
    assert _compute_subscribe_effective_progress(tv_best) == (5, 10)
    assert _compute_subscribe_effective_progress(tv_zero) == (0, 0)
    assert _compute_subscribe_effective_progress(pending_sub) == (0, 0)

    assert _compute_subscribe_status(pending_sub) == "pending"
    assert _compute_subscribe_status(paused_sub) == "paused"
    assert _compute_subscribe_status(music_artist) == "all"
    assert _compute_subscribe_status(music_album_empty) == "all"
    assert _compute_subscribe_status(music_album_done) == "completed"
    assert _compute_subscribe_status(music_album_partial) == "subscribing"
    assert _compute_subscribe_status(music_album_zero) == "not_started"
    assert _compute_subscribe_status(tv_done) == "completed"
    assert _compute_subscribe_status(tv_zero) == "not_started"

    assert _matches_subscribe_status(pending_sub, "pending") is True
    assert _matches_subscribe_status(paused_sub, "paused") is True
    assert _matches_subscribe_status(tv_best, "best_version") is True
    assert _matches_subscribe_status(tv_done, "completed") is True

    sortable = [tv_best, tv_done]
    assert [s.id for s in _sort_subscribe_views(sortable, sort_by="last_update", sort_order="asc")] == [7, 6]
    assert [s.id for s in _sort_subscribe_views(sortable, sort_by="last_update", sort_order="desc")] == [6, 7]
    assert [s.id for s in _sort_subscribe_views(sortable, sort_by="lack_episode", sort_order="asc")] == [7, 6]
    assert [s.id for s in _sort_subscribe_views(sortable, sort_by="lack_episode", sort_order="desc")] == [6, 7]
    assert [s.id for s in _sort_subscribe_views(sortable, sort_by="progress", sort_order="asc")] == [6, 7]
    assert [s.id for s in _sort_subscribe_views(sortable, sort_by="progress", sort_order="desc")] == [7, 6]
    assert [s.id for s in _sort_subscribe_views(sortable, sort_by="date", sort_order="asc")] == [6, 7]
    assert [s.id for s in _sort_subscribe_views(sortable, sort_by="date", sort_order="desc")] == [7, 6]
    assert [s.id for s in _sort_subscribe_views(sortable, sort_by="name", sort_order="desc")] == [7, 6]

    counts = _compute_type_counts([music_artist, tv_done, paused_sub, unknown_type_sub])
    assert (counts.all, counts.movie, counts.tv, counts.music) == (4, 1, 1, 1)
