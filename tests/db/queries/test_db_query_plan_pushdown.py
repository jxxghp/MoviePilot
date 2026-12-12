"""
验证高频清理与单行查询的索引顺序对齐、NOT EXISTS 反连接与 LIMIT 1 提前返回下推。
"""

import pytest
from sqlalchemy import event

from app.db.models.downloadhistory import DownloadFiles, DownloadHistory
from app.db.models.message import Message
from app.db.models.siteuserdata import SiteUserData
from app.db.models.subscribe import Subscribe
from app.db.models.subscribeactivity import SubscribeActivity
from app.db.models.subscribehistory import SubscribeHistory
from app.db.models.transferhistory import TransferHistory
from app.db.oper.downloadhistory import DownloadHistoryOper
from app.db.oper.subscribe import SubscribeOper
from app.db.oper.subscribeactivity import SubscribeActivityOper
from app.db.oper.subscribehistory import SubscribeHistoryOper
from app.db.oper.transferhistory import TransferHistoryOper


@pytest.mark.parametrize(("model", "oper_type"), [
    (Subscribe, SubscribeOper), (SubscribeHistory, SubscribeHistoryOper),
    (DownloadHistory, DownloadHistoryOper), (TransferHistory, TransferHistoryOper),
])
def test_template_selector_groups_media_before_pagination(db, model, oper_type):
    """
    四种来源都在分页前合并媒体身份，保留最新且不混并同名异片、季或类型。

    :param db: 使用临时数据库并负责回收本次记录的 fixture
    :param model: 当前来源的 ORM 表类型
    :param oper_type: 对应表级查询入口
    """
    db.watermark(model)
    title_field = "name" if model in {Subscribe, SubscribeHistory} else "title"
    season_field = "season" if model in {Subscribe, SubscribeHistory} else "seasons"
    def record(index, *, media_id="identity", media_type="电视剧", year="2026", season=1, source="themoviedb", date=None):
        """
        构造独立的历史或订阅记录；同媒体的文件与集数变化不扩大分组身份。
        """
        values = {
            title_field: "同名影片", "type": media_type, "year": year,
            "media_source": source, "media_id": media_id,
            "date": date if date is not None else f"2026-12-01 00:00:{index:02d}",
            season_field: season if season_field == "season" else f"S{season:02d}",
        }
        if model is Subscribe:
            values["username"] = f"user-{index}"
        if model is TransferHistory:
            values.update(src=f"/temp/{index}", src_storage="local", status=True)
        if model is DownloadHistory:
            values.update(
                path=f"/media/{index}", download_hash=f"template-{index}", torrent_name=f"种子 {index}"
            )
        return model(**values)
    older, latest = db.add(record(1), record(2))
    same_name_other_id = db.add(record(3, media_id="other"))
    other_season = db.add(record(4, season=2))
    other_type = db.add(record(5, media_type="电影"))
    fallback_older, fallback_latest = db.add(record(6, media_id=None, source=None), record(7, media_id=None, source=None))
    other_year = db.add(record(8, media_id=None, source=None, year="2025"))
    null_date = db.add(record(9, media_id="null-date", date=""))
    same_date_latest = db.add(record(10, media_id="other", date="2026-12-01 00:00:03"))
    same_time_other_group = db.add(record(12, media_id="tie-order", date="2026-12-01 00:00:03"))
    if model is TransferHistory:
        failed = record(11)
        failed.status = False
        db.add(failed)
    async def query(session):
        """
        在真实异步会话中读取全部页、媒体筛选和关键词范围。
        """
        oper = oper_type(session)
        first, total = await oper.async_template_page(page=1, count=2)
        statements, detach = _capture_sql(session)
        try:
            latest_rows, latest_count = await oper.async_template_page(latest_only=True)
        finally:
            detach()
        assert latest_rows == first[:1] and latest_count == 1
        assert len(statements) == 1
        sql = statements[0].upper()
        assert "LIMIT" in sql and "ROW_NUMBER" not in sql and "COUNT(" not in sql
        second, total2 = await oper.async_template_page(page=2, count=2)
        third, total3 = await oper.async_template_page(page=3, count=2)
        fourth, total4 = await oper.async_template_page(page=4, count=2)
        filtered, filtered_total = await oper.async_template_page(media_type="电影")
        matching, matching_total = await oper.async_template_page(keyword="同名")
        empty, empty_total = await oper.async_template_page(keyword="不存在")
        return first + second + third + fourth, (total, total2, total3, total4), filtered, filtered_total, matching, matching_total, empty, empty_total
    rows, totals, filtered, filtered_total, matching, matching_total, empty, empty_total = db.run_async_session(query)
    ordered = [other_year.id, fallback_latest.id, other_type.id, other_season.id,
               same_time_other_group.id, same_date_latest.id, latest.id, null_date.id]
    expected = set(ordered)
    assert [row.id for row in rows] == ordered
    assert totals == (len(expected),) * 4
    assert rows[-1].id == null_date.id
    assert not ({older.id, fallback_older.id, same_name_other_id.id} & {row.id for row in rows})
    assert [row.id for row in filtered] == [other_type.id] and filtered_total == 1
    assert [row.id for row in matching] == ordered and matching_total == len(expected)
    assert empty == [] and empty_total == 0


def _capture_sql(session):
    """
    记录当前会话发出的全部 SQL 语句，用于断言索引排序与 LIMIT 下推。
    """
    statements: list[str] = []
    engine = session.get_bind()

    def _before_cursor_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        """
        记录本次捕获期间执行的语句。
        """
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
