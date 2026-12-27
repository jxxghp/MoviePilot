"""
用合成 Emby 导出、临时媒体索引和真实 SQLite 用户表验证离线迁移。
"""

import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from app.adapters.system import locallibrary as files
from app.api.dependencies import locallibrary as library
from app.db.models.user import User
from app.db.models.userconfig import UserConfig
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
