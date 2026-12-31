"""
下载历史类型化适配器的投影与事务测试。
"""

import asyncio
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.application.history import (
    DownloadFileSnapshot,
    DownloadFileWrite,
    DownloadHistorySnapshot,
    DownloadHistoryWrite,
)
from app.db.adapters.history.download import (
    SessionDownloadHistoryRepository,
    TransactionalDownloadHistoryRepository,
    stage_download_history,
)
from app.db.models.downloadhistory import DownloadFiles, DownloadHistory
from app.db.models.downloadtask import DownloadTask
from app.db.session import SessionFactory, async_session_scope
from app.db.uow import SqlAlchemyUnitOfWork
from app.schemas.types import MediaSource, MediaType


@pytest.fixture(autouse=True)
def _track(db) -> None:
    """
    回收仓储通过独立事务写入的历史与文件，避免污染后续用例。
    """
    db.watermark(DownloadTask, DownloadHistory, DownloadFiles)


def _repository() -> TransactionalDownloadHistoryRepository:
    """
    构造绑定测试数据库短 Session 的下载历史仓储。
    """
    return TransactionalDownloadHistoryRepository(
        sync_session=SessionFactory,
        async_session=async_session_scope,
    )


def test_download_owner_migration_keeps_old_rows_unclaimed(monkeypatch):
    """
    重复升级保留旧记录，只有实际写入归属后才要求通过备份回退。
    """
    migration = import_module("database.versions.62c91ad8b057_channel_resources")
    with sa.create_engine("sqlite://").begin() as connection:
        history = sa.Table(
            "downloadhistory", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("username", sa.String), sa.Column("date", sa.String),
        )
        history.create(connection)
        connection.execute(history.insert().values(id=1, username="old-name"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration._add_download_ownership()
        migration._add_download_ownership()
        current = sa.Table("downloadhistory", sa.MetaData(), autoload_with=connection)
        assert connection.execute(sa.select(current.c.username, current.c.owner_identity)).one() == ("old-name", None)
        assert any(index["name"] == "ix_downloadhistory_owner_date_id"
                   for index in sa.inspect(connection).get_indexes("downloadhistory"))
        connection.execute(current.update().values(owner_identity="a" * 32))
        with pytest.raises(RuntimeError, match="备份"):
            migration.downgrade()


def _history_write(
    *,
    download_hash: str = "typed-history-hash",
) -> DownloadHistoryWrite:
    """
    构造覆盖 Chain 消费字段的类型化下载历史写入。
    """
    return DownloadHistoryWrite(
        path="/downloads/Typed.Show.S01",
        type=MediaType.TV.value,
        title="Typed Show",
        year="2026",
        media_source=MediaSource.TMDB,
        media_id="7001",
        music_type=None,
        seasons="S01",
        episodes="E01-E02",
        image="https://example.test/backdrop.jpg",
        poster="https://example.test/poster.jpg",
        downloader="qb",
        download_hash=download_hash,
        torrent_name="Typed Show torrent",
        torrent_description="description",
        torrent_site="Example",
        userid=7,
        username="alice",
        channel="telegram",
        date="2026-08-28 10:00:00",
        note={
            "source": "subscribe",
            "nested": {"season": 1, "episodes": [1, 2]},
        },
        media_category_id="tv.episode",
        media_category="剧集",
        classification_rule_id="rule.tv.episode",
        classification_policy_revision=9,
        classification_source="automatic",
        episode_group="group-1",
        custom_words="S02 => S01",
    )


def _file_write(
    *,
    download_hash: str = "typed-history-hash",
) -> DownloadFileWrite:
    """
    构造与类型化历史关联的下载文件写入。
    """
    return DownloadFileWrite(
        downloader="qb",
        download_hash=download_hash,
        fullpath="/downloads/Typed.Show.S01/Episode01.mkv",
        savepath="/downloads/Typed.Show.S01",
        filepath="Episode01.mkv",
        torrentname="Typed Show torrent",
    )


def test_transactional_repository_projects_detached_snapshots(db) -> None:
    """
    所有同步查询都应在 Session 内投影，且 JSON 不与后续查询共享。
    """
    repository = _repository()
    history_id = repository.add(_history_write(), (_file_write(),))

    by_hash = repository.get_by_hash("typed-history-hash")
    by_path = repository.get_by_path("/downloads/Typed.Show.S01")
    by_hashes = repository.get_by_hashes(["typed-history-hash"])
    by_identity = repository.get_by_media_identity(
        MediaSource.TMDB,
        "7001",
    )
    by_fullpath = repository.get_file_by_fullpath("/downloads/Typed.Show.S01/Episode01.mkv")
    by_file_hash = repository.get_files_by_hash(
        "typed-history-hash",
        state=1,
    )
    by_savepath = repository.get_files_by_savepath("/downloads/Typed.Show.S01")

    assert isinstance(by_hash, DownloadHistorySnapshot)
    assert by_hash.id == history_id
    assert by_hash.userid == "7"
    assert by_hash.media_source == MediaSource.TMDB
    assert by_hash.media_category_id == "tv.episode"
    assert by_hash.media_category == "剧集"
    assert by_hash.classification_rule_id == "rule.tv.episode"
    assert by_hash.classification_policy_revision == 9
    assert by_hash.classification_source == "automatic"
    assert by_path == by_hash
    assert by_hashes == {"typed-history-hash": by_hash}
    assert by_identity == [by_hash]
    assert isinstance(by_fullpath, DownloadFileSnapshot)
    assert by_file_hash == [by_fullpath]
    assert by_savepath == [by_fullpath]
    assert not hasattr(by_hash, "_sa_instance_state")
    assert not hasattr(by_fullpath, "_sa_instance_state")

    assert isinstance(by_hash.note, dict)
    with pytest.raises(TypeError, match="不可修改"):
        by_hash.note["source"] = "mutated"
    nested = by_hash.note["nested"]
    assert isinstance(nested, dict)
    with pytest.raises(TypeError, match="不可修改"):
        nested["season"] = 2
    episodes = nested["episodes"]
    assert isinstance(episodes, list)
    with pytest.raises(TypeError, match="不可修改"):
        episodes.append(3)
    refreshed = repository.get_by_hash("typed-history-hash")
    assert refreshed is not None
    assert refreshed.note == {
        "source": "subscribe",
        "nested": {"season": 1, "episodes": [1, 2]},
    }


def test_transactional_repository_rolls_back_history_and_files_on_commit_failure(
    db,
    monkeypatch,
) -> None:
    """
    历史与文件提交失败时必须整体回滚，不得留下半写入记录。
    """
    repository = _repository()
    download_hash = "typed-rollback-hash"

    def fail_commit(_unit_of_work) -> None:
        """
        模拟数据库提交失败。
        """
        raise RuntimeError("commit failed")

    monkeypatch.setattr(SqlAlchemyUnitOfWork, "commit", fail_commit)

    with pytest.raises(RuntimeError, match="commit failed"):
        repository.add(
            _history_write(download_hash=download_hash),
            (_file_write(download_hash=download_hash),),
        )

    assert repository.get_by_hash(download_hash) is None
    assert repository.get_files_by_hash(download_hash) == []


def test_transactional_repository_async_query_and_delete(db) -> None:
    """
    异步分页返回脱离 Session 的快照，删除由独立事务提交。
    """
    repository = _repository()
    baseline_count = asyncio.run(repository.async_count())
    history_id = repository.add(_history_write(download_hash="typed-async-hash"))

    async def exercise() -> list[DownloadHistorySnapshot]:
        """
        在同一事件循环中执行异步分页和删除。
        """
        records = await repository.async_list_by_page(count=10)
        assert await repository.async_count() == baseline_count + 1
        await repository.async_delete(history_id)
        return records

    records = asyncio.run(exercise())

    assert any(record.id == history_id for record in records)
    assert all(not hasattr(record, "_sa_instance_state") for record in records)
    assert repository.get_by_hash("typed-async-hash") is None


def test_session_repository_obeys_caller_transaction(db) -> None:
    """
    请求级 adapter 只暂存变更，提交与回滚由调用方 UoW 决定。
    """
    history = db.add(
        DownloadHistory(
            path="/downloads/request-history",
            type=MediaType.MOVIE.value,
            title="Request History",
            download_hash="request-history-hash",
        )
    )

    with SessionFactory() as session:
        repository = SessionDownloadHistoryRepository(session)
        repository.stage_delete_history(history.id)
        session.rollback()
    assert _repository().get_by_hash("request-history-hash") is not None

    with SessionFactory() as session:
        repository = SessionDownloadHistoryRepository(session)
        repository.stage_delete_history(history.id)
        session.commit()
    assert _repository().get_by_hash("request-history-hash") is None


def test_session_repository_counts_history_in_caller_async_session(db) -> None:
    """
    请求级 adapter 在调用方 AsyncSession 内统计总数，与分页读取口径一致。
    """
    repository = _repository()
    baseline_count = asyncio.run(repository.async_count())
    history_id = repository.add(_history_write(download_hash="request-async-count-hash"))

    async def exercise() -> tuple[int, list[DownloadHistorySnapshot]]:
        """
        在同一请求 AsyncSession 内先统计总数再分页读取。
        """
        async with async_session_scope() as session:
            session_repository = SessionDownloadHistoryRepository(session)
            total = await session_repository.async_count()
            records = await session_repository.async_list_by_page(count=10)
            return total, records

    total, records = asyncio.run(exercise())

    assert total == baseline_count + 1
    assert any(record.id == history_id for record in records)

    with SessionFactory() as session:
        with pytest.raises(RuntimeError):
            asyncio.run(SessionDownloadHistoryRepository(session).async_count())


def test_session_download_context_lookup_returns_snapshot_by_id(db) -> None:
    """
    模板上下文按主键有界读取下载快照，缺失记录返回空，不泄露 ORM。
    """
    history_id = _repository().add(_history_write(download_hash="notification-context-id"))

    async def exercise():
        """
        在请求会话内读取存在和缺失的主键。
        """
        async with async_session_scope() as session:
            repository = SessionDownloadHistoryRepository(session)
            found = await repository.async_get(history_id)
            missing = await repository.async_get(history_id + 100000)
            return found, missing

    found, missing = asyncio.run(exercise())
    assert isinstance(found, DownloadHistorySnapshot)
    assert found.id == history_id and found.title == "Typed Show"
    assert not hasattr(found, "_sa_instance_state")
    assert missing is None
    with SessionFactory() as session:
        with pytest.raises(RuntimeError, match="AsyncSession"):
            asyncio.run(SessionDownloadHistoryRepository(session).async_get(history_id))


def test_owned_tasks_match_latest_creation_without_claiming_reused_tasks():
    """
    按下载器与 Hash 查询最近新建任务的归属，复用、重建及无归属任务不会误认领。
    """
    from app.db.oper.downloadtask import DownloadTaskOper

    repository = _repository()
    for history in (
        DownloadHistoryWrite(path="/own", title="Own", type="电影", downloader="qb", download_hash="shared",
                             owner_identity="owner-a", task_reference="mp-task-" + "a" * 32),
        DownloadHistoryWrite(path="/foreign", title="Foreign", type="电影", downloader="tr", download_hash="shared",
                             owner_identity="owner-b", task_reference="task-foreign"),
        DownloadHistoryWrite(path="/reused", title="Reused", type="电影", downloader="qb", download_hash="shared",
                             username="owner-b"),
        DownloadHistoryWrite(path="/legacy", title="Legacy", type="电影", downloader="qb", download_hash="legacy",
                             username="owner-a"),
    ):
        repository.add(history)
    tasks = [("qb", "shared"), ("tr", "shared"), ("qb", "legacy")]
    assert repository.owned_task_keys("owner-a", None) == [("qb", "shared")]
    assert repository.owned_task_keys("owner-a", "tr") == []
    assert repository.owned_task_keys("", None) == []
    result = repository.get_owned_tasks("owner-a", tasks)
    assert set(result) == {("qb", "shared")} and result[("qb", "shared")].title == "Own"
    assert repository.get_owned_tasks("", tasks) == {}
    assert repository.get_owned_tasks("owner-a", []) == {}
    with SessionFactory() as session:
        oper = DownloadTaskOper(session)
        assert set(oper.get_owned_tasks("owner-b", tasks)) == {("tr", "shared")}
    replacement_id = repository.add(DownloadHistoryWrite(
        path="/replacement", type="电影", title="Replacement", downloader="qb", download_hash="shared",
        owner_identity="owner-b", task_reference="task-replacement",
    ))
    assert repository.get_owned_tasks("owner-a", tasks) == {}
    assert set(repository.get_owned_tasks("owner-b", tasks)) == {("qb", "shared"), ("tr", "shared")}
    asyncio.run(repository.async_delete(replacement_id))
    assert repository.get_owned_tasks("owner-b", tasks)[("qb", "shared")] is None
    assert repository.get_owned_tasks("owner-a", tasks) == {}
    with SessionFactory() as session:
        stage_download_history(session, DownloadHistoryWrite(
            path="/rollback", type="电影", title="Rollback", downloader="qb", download_hash="shared",
            owner_identity="owner-a", task_reference="task-rollback",
        ))
        session.rollback()
    assert repository.get_owned_tasks("owner-a", tasks) == {}
    assert ("qb", "shared") in repository.get_owned_tasks("owner-b", tasks)
    repository.add(DownloadHistoryWrite(
        path="/system", type="电影", title="System", downloader="qb", download_hash="shared",
        task_reference="task-system",
    ))
    assert set(repository.get_owned_tasks("owner-b", tasks)) == {("tr", "shared")}


def test_task_binding_migration_preserves_latest_explicit_owner(monkeypatch):
    """
    升级只迁入明确的新建记录，不凭复用用户名认领，重复升级不重放旧绑定。
    """
    migration = import_module("database.versions.9b7a2e4c6d81_download_task_ownership")
    with sa.create_engine("sqlite://").begin() as connection:
        history = sa.Table(
            "downloadhistory", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("downloader", sa.String), sa.Column("download_hash", sa.String),
            sa.Column("owner_identity", sa.String), sa.Column("task_reference", sa.String),
        )
        history.create(connection)
        connection.execute(history.insert(), [
            {"id": 1, "downloader": "qb", "download_hash": "same", "owner_identity": "old", "task_reference": "old"},
            {"id": 2, "downloader": "qb", "download_hash": "same", "owner_identity": "new", "task_reference": "new"},
            {"id": 3, "downloader": "qb", "download_hash": "same", "owner_identity": None, "task_reference": None},
            {"id": 4, "downloader": "qb", "download_hash": "legacy", "owner_identity": None, "task_reference": None},
            {"id": 5, "downloader": "tr", "download_hash": "same", "owner_identity": "other", "task_reference": "tr"},
        ])
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        tasks = sa.Table("downloadtask", sa.MetaData(), autoload_with=connection)
        assert set(connection.execute(sa.select(tasks.c.downloader, tasks.c.owner_identity, tasks.c.history_id))) == {
            ("qb", "new", 2), ("tr", "other", 5),
        }
        connection.execute(tasks.update().where(tasks.c.downloader == "qb").values(owner_identity="current"))
        migration.upgrade()
        assert connection.scalar(sa.select(tasks.c.owner_identity).where(tasks.c.downloader == "qb")) == "current"
        with pytest.raises(RuntimeError, match="备份"):
            migration.downgrade()
        connection.execute(tasks.delete())
        migration.downgrade()
        migration.downgrade()
        assert not sa.inspect(connection).has_table("downloadtask")


def test_download_context_search_uses_template_page_and_literal_keyword(db):
    """
    下载选择器仅通过专用分页检索标题或种子名，百分号不作为通配符解释。
    """
    first, second, _other = db.add(
        DownloadHistory(path="/one", type="电影", title="context%one", date="2026-01-01"),
        DownloadHistory(path="/two", type="电影", title="other", torrent_name="context%two", date="2026-01-01"),
        DownloadHistory(path="/wild", type="电影", title="contextXwild", date="2026-01-01"),
    )

    async def exercise():
        """
        在选择器实际使用的请求仓储中检查两页结果与总数。
        """
        async with async_session_scope() as session:
            repository = SessionDownloadHistoryRepository(session)
            records, total = await repository.async_template_page(page=1, count=1, keyword="context%")
            assert [record.id for record in records] == [second.id]
            assert total == 2
            records, total = await repository.async_template_page(page=2, count=1, keyword="context%")
            assert [record.id for record in records] == [first.id]
            assert total == 2

    asyncio.run(exercise())


def test_owned_task_keys_never_truncate_large_accounts():
    """
    超过定向上限必须按状态查询，不能只返回账号前二百个可能早已失效的绑定。
    """
    with SessionFactory() as session:
        session.add_all(DownloadTask(downloader="qb" if i < 200 else "tr", download_hash=f"{i:040x}",
                                     owner_identity="batch-owner") for i in range(201))
        session.commit()
    repository = _repository()
    assert repository.owned_task_keys("batch-owner", None) is None
    assert len(repository.owned_task_keys("batch-owner", "qb")) == 200
