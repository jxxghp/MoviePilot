"""
验证高频清理与单行查询的索引顺序对齐、NOT EXISTS 反连接与 LIMIT 1 提前返回下推。
"""

from sqlalchemy import event

from app.db.models.downloadhistory import DownloadFiles, DownloadHistory
from app.db.models.message import Message
from app.db.models.siteuserdata import SiteUserData
from app.db.models.subscribe import Subscribe
from app.db.models.subscribeactivity import SubscribeActivity
from app.db.models.transferhistory import TransferHistory
from app.db.oper.subscribeactivity import SubscribeActivityOper


def _capture_sql(session):
    """
    记录当前会话发出的全部 SQL 语句，用于断言索引排序与 LIMIT 下推。
    """
    statements: list[str] = []
    engine = session.get_bind()

    def _before_cursor_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _before_cursor_execute)
    return statements, lambda: event.remove(engine, "before_cursor_execute", _before_cursor_execute)


def test_delete_before_queries_align_order_by_with_composite_time_id_indexes(db):
    """
    批量过期清理查询的 ORDER BY 必须与 (时间列, id) 复合索引一致，避免额外排序。
    """
    sql_log, detach = _capture_sql(db.session)
    try:
        Message.delete_before(db.session, before_time="2020-01-01", limit=10)
        SiteUserData.delete_before(db.session, before_day="2020-01-01", limit=10)
        DownloadHistory.delete_before(db.session, before_time="2020-01-01", limit=10)
        TransferHistory.delete_before(db.session, before_time="2020-01-01", limit=10)
    finally:
        detach()

    joined = "\n".join(sql_log)
    assert "ORDER BY message.reg_time ASC, message.id ASC" in joined
    assert "ORDER BY siteuserdata.updated_day ASC, siteuserdata.id ASC" in joined
    assert "ORDER BY downloadhistory.date ASC, downloadhistory.id ASC" in joined
    assert "ORDER BY transferhistory.date ASC, transferhistory.id ASC" in joined


def test_downloadfiles_delete_orphans_uses_not_exists_anti_join(db):
    """
    DownloadFiles 孤儿清理应使用 NOT EXISTS 反连接替代 LEFT OUTER JOIN，避免大规模嵌套回表。
    """
    sql_log, detach = _capture_sql(db.session)
    try:
        DownloadFiles.delete_orphans(db.session, limit=10)
    finally:
        detach()

    select_sql = "\n".join(sql_log)
    assert "NOT (EXISTS (" in select_sql
    assert "LEFT OUTER JOIN" not in select_sql


def test_single_row_lookups_push_limit_one_down_to_sql(db):
    """
    单行查询应把 LIMIT 1 下推到 SQL 层，避免拉取并排序同一路径或媒体的全部历史行。
    """
    sql_log, detach = _capture_sql(db.session)
    try:
        DownloadHistory.get_by_hash(db.session, "hash-none")
        DownloadFiles.get_by_fullpath(db.session, "/missing.mkv", all_files=False)
        TransferHistory.get_by_hash(db.session, "hash-none")
        TransferHistory.get_by_src(db.session, "/missing.mkv")
        TransferHistory.get_success_by_src(db.session, "/missing.mkv")
        TransferHistory.get_by_dest(db.session, "/dest.mkv")
        TransferHistory.get_by_media_identity(db.session, "themoviedb", "1", "电影")
    finally:
        detach()

    select_stmts = [stmt for stmt in sql_log if stmt.lstrip().upper().startswith("SELECT")]
    assert len(select_stmts) == 7
    for stmt in select_stmts:
        assert "LIMIT" in stmt.upper(), f"缺少 LIMIT 1 下推: {stmt}"


def test_subscribe_activity_reclaim_orphans_early_returns_without_delete_when_clean(db):
    """
    无孤儿活动键时，两步孤儿回收应在 DISTINCT 索引探查后提前返回，不再执行 ID 批量查询或 DELETE。
    """
    db.session.add(
        Subscribe(
            name="在追剧",
            type="电视剧",
            activity_key="sub-key-alive",
        )
    )
    db.session.add(
        SubscribeActivity(
            activity_key="sub-key-alive",
            event_id="evt-alive-1",
            kind="match",
            source="scheduler",
            status="completed",
            started_at="2026-12-01 00:00:00",
        )
    )
    db.session.flush()

    sql_log, detach = _capture_sql(db.session)
    try:
        deleted = SubscribeActivityOper.reclaim_orphans(db.session, 50)
    finally:
        detach()

    assert deleted == 0
    assert any("DISTINCT subscribeactivity.activity_key" in stmt for stmt in sql_log)
    assert not any(stmt.lstrip().upper().startswith("DELETE") for stmt in sql_log)


def test_subscribe_activity_reclaim_orphans_deletes_only_unowned_keys(db):
    """
    两步回收只删除无订阅且无历史归属的活动键行，仍被订阅引用的活动保持不变。
    """
    db.session.add(Subscribe(name="在追剧", type="电视剧", activity_key="sub-key-alive"))
    for key, event_id in (
        ("sub-key-alive", "evt-alive-1"),
        ("sub-key-gone", "evt-gone-1"),
        ("sub-key-gone", "evt-gone-2"),
    ):
        db.session.add(SubscribeActivity(
            activity_key=key, event_id=event_id, kind="match", source="scheduler",
            status="completed", started_at="2026-12-01 00:00:00",
        ))
    db.session.flush()

    deleted = SubscribeActivityOper.reclaim_orphans(db.session, 50)

    assert deleted == 2
    remaining = {row.event_id for row in db.session.query(SubscribeActivity).all()}
    assert remaining == {"evt-alive-1"}
