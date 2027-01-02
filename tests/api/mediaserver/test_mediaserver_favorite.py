"""
媒体服务器用户收藏表、事务仓储、用例服务与 API 端点测试。
"""

from __future__ import annotations

from functools import partial
from importlib import import_module
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.api.endpoints import mediaserver as mediaserver_endpoint
from app.application.mediaserverfavorite import MediaServerFavoriteService
from app.db.adapters.mediaserverfavorite import mediaserver_favorite_scope
from app.db.base import Base
from app.db.models.mediaserverfavorite import MediaServerFavorite
from app.db.models.user import User
from app.schemas.mediaserver import MediaServerFavoriteRequest, MediaServerItemDetail
from app.schemas.token import TokenPayload


def _make_session_factory(tmp_path: Path):
    """
    在临时目录创建独立 SQLite 数据库并返回会话工厂与引擎。
    """
    db_path = tmp_path / "favorites.sqlite"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine, tables=[User.__table__, MediaServerFavorite.__table__])
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return engine, factory


def _seed_user(session_factory, *, name: str, identity: str, is_active: bool = True) -> int:
    """
    插入测试用户并返回主键。
    """
    with session_factory() as session:
        user = User(
            name=name,
            email=f"{name}@example.invalid",
            hashed_password="x",
            is_active=is_active,
            is_superuser=False,
            notification_identity=identity,
        )
        session.add(user)
        session.commit()
        return user.id


def test_mediaserver_favorite_service_isolates_users_and_orders_desc(tmp_path: Path) -> None:
    """
    不同用户的收藏相互隔离，结果按收藏时间倒序排列且重复收藏幂等更新。
    """
    engine, factory = _make_session_factory(tmp_path)
    try:
        alice_id = _seed_user(factory, name="alice", identity="owner-alice-0001")
        bob_id = _seed_user(factory, name="bob", identity="owner-bob-000002")
        now = {"ts": 100.0}
        service = MediaServerFavoriteService(
            partial(mediaserver_favorite_scope, factory),
            clock=lambda: now["ts"],
        )

        assert service.is_favorite(alice_id, "家庭Emby", "item-1") is False

        assert service.set_favorite(
            alice_id,
            server="家庭Emby",
            item_id="item-1",
            favorite=True,
            title="流浪地球",
            item_type="Movie",
            media_type="电影",
            year="2019",
        ) is True
        now["ts"] = 200.0
        service.set_favorite(
            alice_id,
            server="家庭Emby",
            item_id="item-2",
            favorite=True,
            title="三体",
            item_type="Series",
            media_type="电视剧",
            year="2023",
        )
        now["ts"] = 300.0
        service.set_favorite(
            alice_id,
            server="家庭Emby",
            item_id="item-1",
            favorite=True,
            title="流浪地球（更新）",
            item_type="Movie",
            media_type="电影",
            year="2019",
        )

        # Bob 看不到 Alice 的收藏，也无法删除 Alice 的记录。
        assert service.is_favorite(bob_id, "家庭Emby", "item-1") is False
        assert service.list_favorites(bob_id) == []
        service.set_favorite(bob_id, server="家庭Emby", item_id="item-1", favorite=False)
        assert service.is_favorite(alice_id, "家庭Emby", "item-1") is True

        listed = service.list_favorites(alice_id)
        assert [row.item_id for row in listed] == ["item-1", "item-2"]
        assert listed[0].title == "流浪地球（更新）"

        # 取消收藏后幂等返回 False 并从列表移除。
        assert service.set_favorite(alice_id, server="家庭Emby", item_id="item-1", favorite=False) is False
        assert [row.item_id for row in service.list_favorites(alice_id)] == ["item-2"]
    finally:
        engine.dispose()


def test_mediaserver_favorite_endpoints_enrich_unplayed_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    收藏接口写入独立表；列表接口补齐实时未看集数和海报，离线时回退快照；详情接口回填 favorite。
    """
    engine, factory = _make_session_factory(tmp_path)
    try:
        user_id = _seed_user(factory, name="viewer", identity="owner-viewer-001")
        service = MediaServerFavoriteService(
            partial(mediaserver_favorite_scope, factory),
            clock=lambda: 1700000000.0,
        )
        userinfo = TokenPayload(sub=user_id, username="viewer", super_user=False, level=1)

        class FakeChain:
            """
            模拟媒体服务器详情查询：剧集在线返回未看集数，电影模拟离线返回 None。
            """

            def item_detail(self, server: str, item_id: str, **_kwargs):
                """
                按条目标识返回在线详情或离线空结果。
                """
                if item_id == "tv-1":
                    return MediaServerItemDetail(
                        item_id="tv-1",
                        server=server,
                        server_type="emby",
                        item_type="Series",
                        media_type="电视剧",
                        title="庆余年",
                        year=2024,
                        poster="/api/v1/system/img/fresh-tv-1",
                        backdrop="/api/v1/system/img/fresh-tv-1-backdrop",
                        genres=["古装", "权谋"],
                        played=False,
                        unplayed_count=6,
                    )
                return None

        monkeypatch.setattr(mediaserver_endpoint, "MediaServerChain", lambda: FakeChain())
        monkeypatch.setattr(
            mediaserver_endpoint,
            "get_user_mediaserver_credential",
            lambda _username, _server, **_kwargs: None,
        )

        res_tv = mediaserver_endpoint.set_favorite(
            MediaServerFavoriteRequest(
                server="家庭Emby",
                item_id="tv-1",
                favorite=True,
                server_type="emby",
                item_type="Series",
                media_type="电视剧",
                title="庆余年",
                year="2024",
            ),
            userinfo=userinfo,
            favorite_service=service,
        )
        assert res_tv.success is True
        assert res_tv.data is True

        res_offline = mediaserver_endpoint.set_favorite(
            MediaServerFavoriteRequest(
                server="家庭Emby",
                item_id="movie-off",
                favorite=True,
                server_type="emby",
                item_type="Movie",
                media_type="电影",
                title="离线电影",
                year="2020",
            ),
            userinfo=userinfo,
            favorite_service=service,
        )
        assert res_offline.data is True

        status_res = mediaserver_endpoint.get_favorite_status(
            server="家庭Emby",
            item_id="tv-1",
            userinfo=userinfo,
            favorite_service=service,
        )
        assert status_res.data is True

        items = mediaserver_endpoint.list_favorites(
            server=None,
            count=20,
            page=1,
            userinfo=userinfo,
            favorite_service=service,
        )
        by_id = {str(item.item_id): item for item in items}
        assert by_id["tv-1"].unplayed_count == 6
        assert by_id["tv-1"].played is False
        assert by_id["tv-1"].image == "/api/v1/system/img/fresh-tv-1"
        assert by_id["tv-1"].backdrop == "/api/v1/system/img/fresh-tv-1-backdrop"
        assert by_id["tv-1"].genres == ["古装", "权谋"]
        assert by_id["movie-off"].title == "离线电影"
        assert by_id["movie-off"].year == "2020"
        assert by_id["movie-off"].backdrop is None
        assert "backdrop" not in by_id["movie-off"].model_dump()

        detail_res = mediaserver_endpoint.item_detail(
            itemid="tv-1",
            server="家庭Emby",
            userinfo=userinfo,
            favorite_service=service,
        )
        assert detail_res.data is not None
        assert detail_res.data.favorite is True

        # 取消收藏后状态变为 False
        mediaserver_endpoint.set_favorite(
            MediaServerFavoriteRequest(server="家庭Emby", item_id="tv-1", favorite=False),
            userinfo=userinfo,
            favorite_service=service,
        )
        detail_after = mediaserver_endpoint.item_detail(
            itemid="tv-1",
            server="家庭Emby",
            userinfo=userinfo,
            favorite_service=service,
        )
        assert detail_after.data is not None
        assert detail_after.data.favorite is False
    finally:
        engine.dispose()


def test_mediaserver_favorite_stamps_browse_latest_playing_and_cleans_deleted_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    浏览、最新入库、正在播放端点批量回填 favorite 标志；删除条目清理所有用户对应收藏。
    """
    from app.schemas.mediaserver import MediaServerBrowseItem, MediaServerBrowsePage, MediaServerPlayItem

    engine, factory = _make_session_factory(tmp_path)
    try:
        alice_id = _seed_user(factory, name="alice", identity="owner-alice-1")
        bob_id = _seed_user(factory, name="bob", identity="owner-bob-2")
        service = MediaServerFavoriteService(
            partial(mediaserver_favorite_scope, factory),
            clock=lambda: 1700000000.0,
        )
        service.set_favorite(alice_id, server="HomeEmby", item_id="m-1", favorite=True, title="电影一")
        service.set_favorite(bob_id, server="HomeEmby", item_id="m-1", favorite=True, title="电影一")
        alice_info = TokenPayload(sub=alice_id, username="alice", super_user=False, level=1)

        class FakeChain:
            """提供固定浏览、最新入库与正在播放结果的测试媒体链。"""

            def browse_items(self, **_kwargs):
                """返回两条媒体库浏览卡片，其中一条已被收藏。"""
                return MediaServerBrowsePage(
                    items=[
                        MediaServerBrowseItem(item_id="m-1", server="HomeEmby", title="电影一"),
                        MediaServerBrowseItem(item_id="m-2", server="HomeEmby", title="电影二"),
                    ],
                    total_count=2,
                )

            def latest(self, **_kwargs):
                """返回两条最新入库卡片。"""
                return [
                    MediaServerPlayItem(id="m-1", item_id="m-1", server="HomeEmby", title="电影一"),
                    MediaServerPlayItem(id="m-2", item_id="m-2", server="HomeEmby", title="电影二"),
                ]

            def playing(self, **_kwargs):
                """返回一条正在播放卡片。"""
                return [MediaServerPlayItem(id="m-1", item_id="m-1", server="HomeEmby", title="电影一")]

        monkeypatch.setattr(mediaserver_endpoint, "MediaServerChain", FakeChain)
        monkeypatch.setattr(mediaserver_endpoint, "_browse_user_options", lambda *_a, **_kw: {"username": "alice"})
        monkeypatch.setattr(mediaserver_endpoint, "get_user_mediaserver_credential", lambda *_a, **_kw: None)

        browse_res = mediaserver_endpoint.browse_library(
            server="HomeEmby", userinfo=alice_info, favorite_service=service
        )
        assert browse_res.data is not None
        assert [(it.item_id, it.favorite) for it in browse_res.data.items] == [("m-1", True), ("m-2", False)]

        latest_items = mediaserver_endpoint.latest(
            server="HomeEmby", userinfo=alice_info, favorite_service=service
        )
        assert [(it.item_id, it.favorite) for it in latest_items] == [("m-1", True), ("m-2", False)]

        playing_items = mediaserver_endpoint.playing(
            server="HomeEmby", userinfo=alice_info, favorite_service=service
        )
        assert [(it.item_id, it.favorite) for it in playing_items] == [("m-1", True)]

        # 清理已删除条目后，所有用户的失效收藏一并移除
        assert service.remove_item_favorites("HomeEmby", "m-1") == 2
        assert service.is_favorite(alice_id, "HomeEmby", "m-1") is False
        assert service.is_favorite(bob_id, "HomeEmby", "m-1") is False
    finally:
        engine.dispose()


def test_mediaserver_favorite_migration_upgrade_and_downgrade(tmp_path: Path) -> None:
    """
    Alembic 迁移能够幂等创建与回滚 `mediaserverfavorite` 表及其索引。
    """
    migration = import_module("database.versions.a4c9e2f1b8d3_mediaserver_favorite")
    db_path = tmp_path / "migration.sqlite"
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        Base.metadata.create_all(engine, tables=[User.__table__])
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            ops = Operations(ctx)
            migration.op = ops
            migration.upgrade()
            migration.upgrade()
            tables = set(inspect(conn).get_table_names())
            assert "mediaserverfavorite" in tables
            indexes = {idx["name"] for idx in inspect(conn).get_indexes("mediaserverfavorite")}
            assert "ix_mediaserverfavorite_owner_created" in indexes
            migration.downgrade()
            assert "mediaserverfavorite" not in set(inspect(conn).get_table_names())
    finally:
        engine.dispose()
