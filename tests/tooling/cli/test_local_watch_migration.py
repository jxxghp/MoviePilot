"""
用合成 Emby 导出、临时媒体索引和真实 SQLite 或 PostgreSQL 用户表验证离线迁移。
"""

import hashlib
import json
import os
import sqlite3
import uuid
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from sqlalchemy import URL, Engine, MetaData, create_engine, text
from sqlalchemy.schema import CreateSchema, DropSchema

from app.adapters.system import locallibrary as files
from app.db.engine import _sync_postgresql_driver
from app.db.models.user import User
from app.db.models.userconfig import UserConfig
from app.modules.localmedia import library
from scripts import migrate_local_watch as tool


@pytest.fixture
def home(tmp_path, monkeypatch):
    """
    创建与部署数据完全隔离的两名成员、媒体和索引。

    :param tmp_path: 本测试的配置目录
    :param monkeypatch: 隔离设置和时长探测
    :yields: 数据库连接、合成输入及计划路径
    """
    root = tmp_path / "media"
    root.mkdir()
    for name in ("电影.2025", "剧名.S01E02", "剧名.S00E01"):
        (root / f"{name}.mkv").write_bytes(b"fixture")
    (root / "电影.2025.nfo").write_text("<movie><tmdbid>321</tmdbid><title>电影</title><year>2025</year></movie>")
    folders = tmp_path / "media-libraries.json"
    folders.write_text(json.dumps([{"id": "home", "name": "家庭库", "users": [1], "root": str(root)}]))
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(tool, "get_runtime_setting", lambda key: {"DB_TYPE": "sqlite", "CONFIG_PATH": tmp_path}[key])
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: tmp_path)
    monkeypatch.setattr(files, "_probe", lambda *_: {"format": {"duration": "1200"}})
    engine = create_engine(f"sqlite:///{tmp_path / 'user.db'}")
    User.__table__.create(engine)
    UserConfig.__table__.create(engine)
    engine.dispose()
    db = sqlite3.connect(tmp_path / "user.db")
    db.executemany("INSERT INTO user(id,name,account_type,is_active,is_superuser,notification_identity) "
                   "VALUES (?,?,'local',1,0,?)", [(1, "alice", "fixture-a"), (2, "bob", "fixture-b")])
    db.commit()
    movie = {"Type": "Movie", "Name": "其他译名", "ProviderIds": {"Tmdb": "321"}, "RunTimeTicks": 12000000000,
             "UserData": {"Played": False, "PlaybackPositionTicks": 654320000,
                          "LastPlayedDate": "2025-01-01T00:00:00.0000000Z"}}
    episode = {"Type": "Episode", "SeriesName": "剧名", "Name": "第二集", "ParentIndexNumber": 1,
               "IndexNumber": 2, "RunTimeTicks": 12000000000, "UserData": {"Played": True, "UserId": "source"}}
    source = tmp_path / "items.json"
    source.write_text(json.dumps({"Items": [movie, episode]}))
    plan = tmp_path / "plan.json"
    args = ["--member", "alice", "--plan", str(plan)]
    preview = ["preview", *args, "--export", str(source), "--emby-user", "source"]
    yield SimpleNamespace(db=db, root=root, folders=folders, source=source, plan=plan, movie=movie, episode=episode,
                          args=args, preview=preview)
    db.close()
    library._index.cache_clear()
    files.scan.cache_clear()
    files._nfo.cache_clear()


def _commit(home, action="apply"):
    """
    模拟操作员针对具体动作和完整计划输入确认码。

    :param home: 隔离数据
    :param action: 应用或撤回
    :return: 命令退出码
    """
    digest = hashlib.sha256(home.plan.read_bytes()).hexdigest()
    return tool.main([action, *home.args, "--confirm", action + "-" + digest])


def _records(home):
    """
    检查持久化结果，不读取全局配置。

    :param home: 隔离数据
    :return: 按实际键索引的测试账号记录
    """
    return {key: json.loads(value) for key, value in home.db.execute(
        "SELECT key,value FROM userconfig WHERE username='alice'")}


def test_preview_apply_rollback_protects_playback(home):
    """
    预览只读，记录正确换算为毫秒。撤回不触碰新播放和其他成员。

    :param home: 隔离数据
    """
    source = home.source.read_bytes()
    assert tool.main(home.preview) == 0
    assert not _records(home)
    assert home.plan.stat().st_mode & 0o077 == 0
    assert tool.main(home.preview) == 2
    assert tool.main(["apply", *home.args, "--confirm", "wrong"]) == 2
    assert not _records(home)
    assert _commit(home) == _commit(home) == 0
    records = _records(home)
    assert len(records) == 2
    assert sorted((row["played"], row["position"], row["duration"]) for row in records.values()) == [
        (False, 65432, 1200000), (True, 0, 1200000)]
    key = next(key for key, value in records.items() if not value["played"])
    assert records[key]["updated"] == 1735689600000000000
    home.db.execute("UPDATE userconfig SET value=? WHERE key=?", (json.dumps({"position": 93000}), key))
    home.db.execute("INSERT INTO userconfig(username,key,value) VALUES('bob',?,'{}')", (key,))
    home.db.commit()
    assert _commit(home, "rollback") == _commit(home, "rollback") == 0
    assert _records(home) == {key: {"position": 93000}}
    assert home.db.execute("SELECT count(*) FROM userconfig WHERE username='bob'").fetchone()[0] == 1
    assert home.source.read_bytes() == source


def test_conflicts_keep_newer_and_restore(home):
    """
    默认跳过旧记录，可明确选择较新导出，撤回时精确恢复旧配置。

    :param home: 隔离数据
    """
    assert tool.main(home.preview) == 0
    changes = json.loads(home.plan.read_bytes())["changes"]
    key = "LibraryWatch." + changes[0]["item"]
    original = '{"position": 50000, "updated": 1, "extra": "kept"}'
    home.db.execute("INSERT INTO userconfig(username,key,value) VALUES('alice',?,?)", (key, original))
    home.db.commit()
    assert _commit(home) == 0
    assert _records(home)[key]["position"] == 50000
    home.plan.unlink()
    assert tool.main(home.preview) == 0
    assert not json.loads(home.plan.read_bytes())["changes"]
    home.plan.unlink()
    assert tool.main([*home.preview, "--prefer-newer"]) == 0
    assert _commit(home) == 0
    assert _records(home)[key]["position"] == 65432
    assert _commit(home, "rollback") == 0
    assert home.db.execute("SELECT value FROM userconfig WHERE key=?", (key,)).fetchone()[0] == original


def test_import_and_rollback_update_independent_resume_index(home):
    """
    已升级实例的预览、应用及撤回使用观看专表，续播索引和值保持同步。
    """
    from app.db.models.localwatch import LocalWatchRecord

    engine = create_engine(f"sqlite:///{home.plan.parent / 'user.db'}")
    LocalWatchRecord.__table__.create(engine)
    engine.dispose()
    assert tool.main(home.preview) == 0
    assert _commit(home) == _commit(home) == 0
    assert home.db.execute("SELECT updated FROM localwatchrecord WHERE resumable=1").fetchall() == [
        (1735689600000000000,),
    ]
    assert not _records(home)
    assert _commit(home, "rollback") == 0
    assert home.db.execute("SELECT count(*) FROM localwatchrecord").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["member", "identity", "permission", "revision", "plan", "inactive"])
def test_recheck_authorization_and_snapshot(home, change):
    """
    预览后的账号、授权、输入和文件变化均不得静默写入。

    :param home: 隔离数据
    :param change: 被改变的事实
    """
    assert tool.main(home.preview) == 0
    code = "apply-" + hashlib.sha256(home.plan.read_bytes()).hexdigest()
    if change == "member":
        home.args[1] = "bob"
    elif change == "identity":
        home.db.execute("UPDATE user SET notification_identity='rebuilt' WHERE id=1")
    elif change == "inactive":
        home.db.execute("UPDATE user SET is_active=0 WHERE id=1")
    elif change == "permission":
        home.folders.write_text("[]")
    elif change == "revision":
        (home.root / "电影.2025.mkv").write_bytes(b"updated-video")
    else:
        home.plan.write_bytes(home.plan.read_bytes() + b" ")
    home.db.commit()
    assert tool.main(["apply", *home.args, "--confirm", code]) == 2
    assert home.db.execute("SELECT count(*) FROM userconfig").fetchone()[0] == 0


def test_mixed_members_and_ambiguous_data(home):
    """
    混合用户拒绝整份导出。重复项、错误时长、冲突编号和空进度不写入，特别篇保留。

    :param home: 隔离数据
    """
    home.source.write_text(json.dumps({"UserId": "other", "Items": [home.movie, home.episode]}))
    assert tool.main(home.preview) == 2
    assert not home.plan.exists()
    home.source.write_text(json.dumps([
        home.movie, home.movie,
        dict(home.episode, ParentIndexNumber=0, IndexNumber=1),
        dict(home.episode, RunTimeTicks=2000000000),
        dict(home.movie, Name="电影", ProductionYear=2025, ProviderIds={"Tmdb": "999"}),
        dict(home.movie, UserData={"Played": False, "PlaybackPositionTicks": 0}),
    ]))
    assert tool.main(home.preview) == 0
    plan = json.loads(home.plan.read_bytes())
    assert len(plan["changes"]) == 1
    assert plan["changes"][0]["title"] == "剧名 S00E01"
    assert plan["skipped"]["重复目标"] == 2
    assert _commit(home) == 0
    assert len(_records(home)) == 1


def test_write_failure_rolls_back_entire_batch(home):
    """
    写入到一半时出错，整个事务必须撤销。

    :param home: 隔离数据
    """
    home.db.execute("CREATE TRIGGER stop_after_one BEFORE INSERT ON userconfig "
                    "WHEN (SELECT COUNT(*) FROM userconfig) > 0 BEGIN SELECT RAISE(ABORT, 'fixture'); END")
    home.db.commit()
    assert tool.main(home.preview) == 0
    assert _commit(home) == 2
    assert not _records(home)


def test_ambiguous_libraries_and_live_sessions(home):
    """
    同一部作品存在于两个获授权目录时不猜目标，活跃播放也不接受按时间替换。

    :param home: 目标实例
    """
    folders = json.loads(home.folders.read_bytes())
    folders.append(dict(folders[0], id="shared"))
    home.folders.write_text(json.dumps(folders))
    assert tool.main(home.preview) == 0
    assert json.loads(home.plan.read_bytes())["skipped"] == {"匹配不唯一": 2}
    assert not tool._replace('{"session":"open","updated":1}', {"updated": 2}, True)
    assert not tool._replace('{"updated":3}', {"updated": 2}, True)


def test_movie_fallback_and_database_guard(home, monkeypatch):
    """
    电影可按片名、年份、时长后备匹配，未选择 SQLite 时不读取或写入同名文件。

    :param home: 目标实例
    :param monkeypatch: 切断配置入口
    """
    home.source.write_text(json.dumps([dict(home.movie, Name="电影", ProductionYear=2025, ProviderIds={})]))
    assert tool.main(home.preview) == 0
    assert len(json.loads(home.plan.read_bytes())["changes"]) == 1
    monkeypatch.delenv("CONFIG_DIR")
    assert _commit(home) == 2
    assert not _records(home)


def test_sqlite_existing_plan_and_unknown_database(home: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    保留已有 SQLite 确认文件，错误的数据库类型不得回退到同一目录下的 SQLite。

    :param home: 隔离数据
    :param monkeypatch: 替换本次迁移的配置入口
    """
    assert tool.main(home.preview) == 0
    assert json.loads(home.plan.read_bytes())["owner"] == hashlib.sha256(b'["alice",1,0,"fixture-a"]').hexdigest()
    monkeypatch.setattr(tool, "get_runtime_setting", {"DB_TYPE": "other", "CONFIG_PATH": home.plan.parent}.__getitem__)
    assert _commit(home) == 2
    assert not _records(home)


@pytest.fixture
def postgres(home: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """
    仅在指定了独立测试库时建立随机模式，不读取运行实例的数据库参数。

    :param home: 同一目录下的 SQLite 对照数据及媒体文件
    :param monkeypatch: 限定工具只读取隔离的连接设置
    :yields: 使用该模式的同步引擎
    """
    prefix = "MOVIEPILOT_TEST_POSTGRESQL_"
    host = os.getenv(prefix + "HOST")
    database = os.getenv(prefix + "DATABASE")
    username = os.getenv(prefix + "USERNAME")
    if not host or not database or not username:
        pytest.skip("未配置独立的 PostgreSQL 迁移测试库")
    driver = _sync_postgresql_driver()
    port = int(os.getenv(prefix + "PORT", "5432"))
    url = URL.create("postgresql" if not driver else f"postgresql+{driver}", username=username,
                     password=os.getenv(prefix + "PASSWORD", ""), host=host, port=port, database=database)
    schema = f"watch_{uuid.uuid4().hex}"
    options = {"options": f"-csearch_path={schema}"}
    settings = {"DB_TYPE": "postgresql", "CONFIG_PATH": home.plan.parent, "DB_CONNECT_ARGS": options,
                "DB_POSTGRESQL_TARGET": f"{host}:{port}", "DB_POSTGRESQL_URL": lambda _: url}
    monkeypatch.setattr(tool, "get_runtime_setting", settings.__getitem__)
    engine = create_engine(url, connect_args=options)
    try:
        with engine.begin() as db:
            db.execute(CreateSchema(schema))
            # 测试进程由 SQLite 引导，复制模型后去除 SQLite 专用序列，让 PostgreSQL 分配主键。
            metadata = MetaData()
            for model in (User, UserConfig):
                model.__table__.to_metadata(metadata).c.id.default = None
            metadata.create_all(db)
            db.exec_driver_sql('INSERT INTO "user"(id,name,account_type,is_active,is_superuser,notification_identity) '
                               "VALUES (1,'alice','local',true,false,'fixture-a'),"
                               "(2,'bob','local',true,false,'fixture-b')")
        yield engine
    finally:
        with engine.begin() as db:
            db.execute(DropSchema(schema, if_exists=True, cascade=True))
        engine.dispose()


def test_postgres_preview_apply_and_restore(home: SimpleNamespace, postgres: Engine) -> None:
    """
    预览使用只读事务。重复应用与撤回只处理本批次原值，旧 JSON 的格式和字段原样恢复。

    :param home: 临时媒体、计划和 SQLite 对照库
    :param postgres: 隔离的 PostgreSQL 模式
    """
    with tool._database(home.plan.parent, True) as db:
        assert db.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
    assert tool.main(home.preview) == 0
    changes = json.loads(home.plan.read_bytes())["changes"]
    movie, episode = ["LibraryWatch." + change["item"] for change in changes]
    original = '{"position": 30, "updated": 1, "extra": "保留旧字段"}'
    query = text("SELECT CAST(value AS TEXT) FROM userconfig WHERE username='alice' AND key=:key")
    with postgres.begin() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM userconfig").scalar_one() == 0
        db.execute(text("INSERT INTO userconfig(username,key,value) VALUES ('alice',:key,CAST(:value AS JSON)),"
                        "('bob',:key,'{}')"), {"key": movie, "value": original})
    assert _commit(home) == 0
    with postgres.connect() as db:
        assert db.execute(query, {"key": movie}).scalar_one() == original
    home.plan.unlink()
    assert tool.main([*home.preview, "--prefer-newer"]) == 0
    assert _commit(home) == _commit(home) == 0
    with postgres.connect() as db:
        assert json.loads(db.execute(query, {"key": movie}).scalar_one())["position"] == 65432
        assert json.loads(db.execute(query, {"key": episode}).scalar_one())["played"] is True
    assert _commit(home, "rollback") == _commit(home, "rollback") == 0
    with postgres.connect() as db:
        assert db.execute(query, {"key": movie}).scalar_one() == original
        assert db.exec_driver_sql("SELECT CAST(value AS TEXT) FROM userconfig WHERE username='bob'").scalar_one() == "{}"
    assert not _records(home)


def test_postgres_member_changes_and_transaction(home: SimpleNamespace, postgres: Engine,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """
    确认时重新检查权限。第二条失败时第一条也回滚，撤回跳过迁移后有新进度的条目。

    :param home: 隔离输入和计划
    :param postgres: 专用测试模式
    :param monkeypatch: 验证连接目标变化会使确认失效
    """
    assert tool.main(home.preview) == 0
    assert _commit(home, "rollback") == 0
    setting = tool.get_runtime_setting
    with monkeypatch.context() as patch:
        patch.setattr(tool, "get_runtime_setting", lambda key: "other" if key == "DB_POSTGRESQL_TARGET" else setting(key))
        assert _commit(home) == 2
    with postgres.begin() as db:
        db.exec_driver_sql('UPDATE "user" SET is_active=false WHERE id=1')
    assert _commit(home) == 2
    with postgres.begin() as db:
        db.exec_driver_sql('UPDATE "user" SET is_active=true WHERE id=1')
        db.exec_driver_sql("ALTER TABLE userconfig ADD CONSTRAINT fail_played CHECK (value->>'played' <> 'true')")
    assert _commit(home) == 2
    with postgres.begin() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM userconfig").scalar_one() == 0
        db.exec_driver_sql("ALTER TABLE userconfig DROP CONSTRAINT fail_played")
    assert _commit(home) == 0
    with postgres.begin() as db:
        db.exec_driver_sql("UPDATE userconfig SET value='{}' WHERE value->>'played'='true'")
    assert _commit(home, "rollback") == 0
    with postgres.connect() as db:
        assert db.exec_driver_sql("SELECT CAST(value AS TEXT) FROM userconfig").scalar_one() == "{}"
    assert not _records(home)
