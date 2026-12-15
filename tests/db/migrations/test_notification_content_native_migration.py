"""
通知模板一次性迁移的保真转换、默认回退、事务和版本链测试。
"""

import ast
import importlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from jinja2 import Template
from sqlalchemy.engine import Connection

from app.schemas.types import SystemConfigKey

_MIGRATION = "database.versions.f2a6c8e1d903_notification_content_native"
_SCENES = ("organizeSuccess", "downloadAdded", "subscribeAdded", "subscribeComplete")
_MigrationDatabase = tuple[ModuleType, sa.Table, Connection]


@pytest.fixture
def migration_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> Iterator[_MigrationDatabase]:
    """
    创建独立 SQLite，迁移只使用夹具持有的连接，退出时释放引擎。
    """
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    table = sa.Table(
        "systemconfig", sa.MetaData(),
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(), nullable=False, unique=True),
        sa.Column("value", sa.JSON()),
    )
    table.create(engine)
    migration = importlib.import_module(_MIGRATION)
    try:
        with engine.connect() as connection:
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            yield migration, table, connection
    finally:
        engine.dispose()


def _save(connection: Connection, table: sa.Table, value: Any) -> None:
    """
    在临时数据库提交待迁移的原始配置。

    :param connection: 夹具持有的独立连接
    :param table: 临时系统配置表
    :param value: 模拟升级前保存的配置值
    """
    connection.execute(table.insert().values(key="NotificationTemplates", value=value))
    connection.commit()


def _stored(connection: Connection, table: sa.Table) -> Any:
    """
    确认隔离库中只有活动模板，未另存原文。

    :param connection: 夹具持有的独立连接
    :param table: 临时系统配置表
    :return: 数据库中的完整配置值
    """
    key, value = connection.execute(sa.select(table.c.key, table.c.value)).one()
    assert key == SystemConfigKey.NotificationTemplates.value
    return value


def _scripts() -> tuple[Config, ScriptDirectory]:
    """
    加载仓库内正式 Alembic 修订链。

    :return: 迁移配置和修订目录
    """
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[3] / "database"))
    return config, ScriptDirectory.from_config(config)


def test_upgrade_keeps_only_fields_changed_from_shipped_v3_defaults(migration_database, monkeypatch) -> None:
    """
    真实 V3 脚本初始化四个场景，局部改动只保留管理员修改的那个字段。
    """
    migration, table, connection = migration_database
    original = importlib.import_module("database.versions.4dadad1d161a_3_0_0")
    monkeypatch.setattr(original, "op", migration.op)
    original.upgrade()
    saved = _stored(connection, table)
    fields = ast.literal_eval(saved["downloadAdded"])
    saved["downloadAdded"] = repr({**fields, "title": "用户标题"})
    connection.execute(table.update().values(value=saved))
    migration.upgrade()
    assert _stored(connection, table) == {
        "organizeSuccess": {}, "downloadAdded": {"title": "用户标题"}, "subscribeAdded": {}, "subscribeComplete": {},
    }


def test_python_and_json_preserve_actual_content_and_explicit_empty_fields(
    migration_database: _MigrationDatabase,
) -> None:
    """
    标题和正文中的控制字符、中文和显式空串均按旧字面量保留。
    """
    migration, table, connection = migration_database
    python_source = r'''{
        'title': '{{ title }}' ' 已下载',
        'text': '中文\n换行\r回车\t制表\b退格\f换页\u4e2d文'
    }'''
    json_fields = {"title": "", "text": "第一行\n第二行\t制表"}
    original = {
        "downloadAdded": python_source,
        "organizeSuccess": json.dumps(json_fields, ensure_ascii=False),
        "subscribeAdded": {"title": "明确对象", "text": ""},
        "subscribeComplete": "{'title': '完成'}",
    }
    _save(connection, table, original)

    migration.upgrade()

    expected_python = ast.literal_eval(python_source)
    assert _stored(connection, table) == {
        "downloadAdded": expected_python,
        "organizeSuccess": json_fields,
        "subscribeAdded": {"title": "明确对象", "text": ""},
        "subscribeComplete": {"title": "完成"},
    }
    for field, content in expected_python.items():
        assert Template(_stored(connection, table)["downloadAdded"][field]).render(title="电影") == (
            Template(content).render(title="电影")
        )


@pytest.mark.parametrize(("source", "reason", "kept"), [
    ("{'title': '一', 'title': '二', 'text': '保留'}", "duplicate_keys", {"text": "保留"}),
    ('{"text": "一", "text": "二"}', "duplicate_keys", {}),
    ("{'title': '正常', 'image': '海报'}", "extra_fields", {"title": "正常"}),
    ({"title": "正常", "userid": "receiver"}, "extra_fields", {"title": "正常"}),
    ("{'title': None}", "non_string_field", {}),
    ('{"title": null}', "non_string_field", {}),
    ({"title": "正常", "text": 1}, "non_string_field", {"title": "正常"}),
    ({"title": "正常", "text": False}, "non_string_field", {"title": "正常"}),
    ({"title": "正常", "text": []}, "non_string_field", {"title": "正常"}),
    ({"title": "", "text": ""}, "empty_plain_content", {}),
    ({"title": " ", "text": "\n"}, "empty_plain_content", {}),
    ({"title": "标题", "rich_message": "**标题**"}, "extra_fields", {"title": "标题"}),
    ({"text": "正文", "rich_message": ""}, "extra_fields", {"text": "正文"}),
    (r"{'title': '正常', 'text': '第一行\\n第二行'}", "ambiguous_escape", {"title": "正常"}),
    ('{"title": "正常", "text": "第一行\\\\n第二行"}', "ambiguous_escape", {"title": "正常"}),
    ({"title": "正常", "text": r"含有\r控制符"}, "ambiguous_escape", {"title": "正常"}),
    ({"title": "x" * 32769, "text": "保留"}, "field_too_long", {"text": "保留"}),
    ({"title": "\ud800", "text": "保留"}, "invalid_unicode", {"text": "保留"}),
    (r"{'title': '\q'}", "invalid_literal", {}),
    ("{'title': unknown}", "invalid_literal", {}),
    ("dict(title='禁止执行')", "invalid_scene_structure", {}),
    ("{'title': __import__('os').getcwd()}", "invalid_literal", {}),
    ("{'title': '一', **{'text': '不解包'}}", "invalid_literal", {}),
    ("{1: '非字符串键'}", "invalid_fields", {}),
    ("[('title', '列表')]", "invalid_scene_structure", {}),
    ([], "invalid_scene_structure", {}),
    (False, "invalid_scene_structure", {}),
    ("   ", "invalid_literal", {}),
])
def test_migration_keeps_only_usable_fields(
    migration_database: _MigrationDatabase, source: Any, reason: str, kept: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    旧场景有不可用内容时，保留同场景的有效字段和其他场景的定制。
    """
    from app.application.messaging.template.render import validate_templates

    migration, table, connection = migration_database
    original = {"downloadAdded": source, "subscribeAdded": "{'title': '保留'}"}
    _save(connection, table, original)
    errors: list[str] = []
    monkeypatch.setattr(migration.logger, "error", errors.append)
    migration.upgrade()
    converted = _stored(connection, table)
    assert validate_templates(converted) == {
        "organizeSuccess": {}, "downloadAdded": kept,
        "subscribeAdded": {"title": "保留"}, "subscribeComplete": {},
    }
    assert any("downloadAdded" in error and reason in error for error in errors)


def test_compatible_template_filters_survive_migration(migration_database: _MigrationDatabase) -> None:
    """
    已受支持的普通文字过滤器原样保留，迁移不因字段引用需要在运行时解析而丢弃场景。
    """
    migration, table, connection = migration_database
    fields = {"title": "{{ title | safe }}", "text": "{{ title | attr('name') }} {{ '%.1f' | format(score) }}"}
    _save(connection, table, {"downloadAdded": repr(fields)})
    migration.upgrade()
    assert _stored(connection, table)["downloadAdded"] == fields


@pytest.mark.parametrize("source", ["{{ title | missing_filter }}", "{% if %}"])
def test_incompatible_jinja_restores_field_and_allows_saving_other_scene(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    """
    不兼容标题恢复默认，正文继续生效，日志定位模板行，随后保存其他场景不受阻。
    """
    from app.application.messaging.template.render import render_content, validate_templates
    from app.schemas.message import Message
    from app.schemas.notification import NotificationTemplate
    from app.schemas.types import ContentType

    migration, table, connection = migration_database
    original = {
        "downloadAdded": repr({"title": "前缀\n" + source, "text": "保留正文"}), "subscribeAdded": {"title": "保留"},
    }
    _save(connection, table, original)
    errors: list[str] = []
    monkeypatch.setattr(migration.logger, "error", errors.append)
    migration.upgrade()
    converted = _stored(connection, table)
    assert converted["downloadAdded"] == {"text": "保留正文"}
    assert len(errors) == 1 and "incompatible_template" in errors[0] and "downloadAdded.title 第 2 行" in errors[0]
    assert source not in errors[0]
    converted["subscribeAdded"] = {"title": "修改另一个场景"}
    assert validate_templates(converted) == converted
    rendered = render_content(
        Message(ctype=ContentType.DownloadAdded), NotificationTemplate.model_validate(converted["downloadAdded"]),
        {"title_year": "电影 (2026)"},
    )
    assert (rendered.title, rendered.text) == ("电影 (2026) 开始下载", "保留正文")


@pytest.mark.parametrize("length", [32768, 32769])
def test_migrated_field_lengths_match_runtime_and_whole_config_save(
    migration_database: _MigrationDatabase, length: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    迁移长度上限与正式模型一致，超限字段恢复默认后不阻塞其他场景保存。
    """
    from app.application.messaging.template.render import validate_templates

    migration, table, connection = migration_database
    original = {"title": "x" * length}
    _save(connection, table, {"downloadAdded": original})
    errors: list[str] = []
    monkeypatch.setattr(migration.logger, "error", errors.append)
    migration.upgrade()
    converted = _stored(connection, table)
    assert converted["downloadAdded"] == (original if length == 32768 else {})
    if length == 32769:
        assert any("field_too_long" in error for error in errors)
    converted["subscribeAdded"] = {"title": "其他场景的新标题"}
    assert validate_templates(converted) == converted


def test_migration_respects_scene_default_plain_sources(migration_database: _MigrationDatabase) -> None:
    """
    添加订阅没有默认正文，清空唯一标题须恢复默认；有默认正文的下载场景可清空标题。
    """
    from app.application.messaging.template.render import validate_templates

    migration, table, connection = migration_database
    _save(connection, table, {"subscribeAdded": {"title": "", "text": "{% if %}"}, "downloadAdded": {"title": ""}})
    migration.upgrade()
    converted = _stored(connection, table)
    assert converted["subscribeAdded"] == {}
    assert converted["downloadAdded"] == {"title": ""}
    assert validate_templates(converted) == converted


@pytest.mark.parametrize("raw", [
    None, "null", "[]", '"字典字符串不是映射"', "12", "false", "{broken json",
])
def test_invalid_top_level_becomes_four_defaults(
    migration_database: _MigrationDatabase, raw: Optional[str],
) -> None:
    """
    顶层损坏或为 SQL NULL 时，四个场景均继承系统默认。
    """
    migration, table, connection = migration_database
    connection.execute(sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)"),
                       {"key": "NotificationTemplates", "value": raw})
    connection.commit()

    migration.upgrade()

    assert _stored(connection, table) == dict.fromkeys(_SCENES, {})


def test_top_level_and_native_object_duplicates_only_reset_affected_fields(
    migration_database: _MigrationDatabase,
) -> None:
    """
    重复场景与字段恢复默认，跳过未知场景，保留无歧义的字段。
    """
    migration, table, connection = migration_database
    raw = '''{"downloadAdded": {"title": "一"}, "downloadAdded": {"title": "二"},
              "organizeSuccess": {"title": "三", "title": "四", "text": "正文"},
              "subscribeAdded": {"title": "保留"}, "unknown": "原文"}'''
    connection.execute(sa.text("INSERT INTO systemconfig (key, value) VALUES ('NotificationTemplates', :raw)"),
                       {"raw": raw})
    connection.commit()

    migration.upgrade()

    assert _stored(connection, table) == {
        "downloadAdded": {}, "organizeSuccess": {"text": "正文"},
        "subscribeAdded": {"title": "保留"}, "subscribeComplete": {},
    }


def test_missing_config_uses_defaults_and_other_settings_are_untouched(migration_database: _MigrationDatabase) -> None:
    """
    未配置模板时写入四场景默认，不创建归档或改动其他配置。
    """
    migration, table, connection = migration_database
    connection.execute(table.insert().values(key="Other", value={"keep": True}))
    connection.commit()

    migration.upgrade()

    assert dict(connection.execute(sa.select(table.c.key, table.c.value)).all()) == {
        SystemConfigKey.NotificationTemplates.value: dict.fromkeys(_SCENES, {}),
        "Other": {"keep": True},
    }


@pytest.mark.parametrize("failure_point", ["update", "commit"])
def test_update_and_commit_failure_roll_back_configuration(
    migration_database: _MigrationDatabase, failure_point: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    配置覆盖或提交失败时回滚到旧模板，重试可正常完成。
    """
    migration, table, connection = migration_database
    original = {"downloadAdded": "{'title': '原始值', 'image': '旧海报'}"}
    _save(connection, table, original)
    transaction = connection.begin()
    update_seen = False

    def fail_after_write(_connection, _cursor, statement, _parameters, _context, _executemany):
        """
        在配置更新后注入异常，验证旧配置随事务回滚。
        """
        nonlocal update_seen
        normalized = statement.lstrip().upper()
        if normalized.startswith("UPDATE SYSTEMCONFIG"):
            update_seen = True
            if failure_point == "update":
                raise RuntimeError("update failure")

    def fail_commit(_connection):
        """
        在数据库提交边界拒绝提交，模拟不能持久化的事务。
        """
        raise RuntimeError("commit failure")

    sa.event.listen(connection, "after_cursor_execute", fail_after_write)
    if failure_point == "commit":
        sa.event.listen(connection, "commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match=f"{failure_point} failure"):
            migration.upgrade()
            transaction.commit()
    finally:
        sa.event.remove(connection, "after_cursor_execute", fail_after_write)
        if failure_point == "commit":
            sa.event.remove(connection, "commit", fail_commit)
        transaction.rollback()
    assert update_seen
    # 提交被拒绝时，连接退出作用域后由连接池回滚底层事务；重新连接检查持久化事实。
    connection.close()
    with connection.engine.connect() as verification:
        assert _stored(verification, table) == original

        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(verification)))
        migration.upgrade()
        verification.commit()
        assert _stored(verification, table)["downloadAdded"] == {"title": "原始值"}


def test_native_configuration_is_preserved_and_downgrade_is_blocked(
    migration_database: _MigrationDatabase,
) -> None:
    """
    已结构化的配置保持不变，降级仍要求恢复完整备份。
    """
    migration, table, connection = migration_database
    edited = {scene: {} for scene in _SCENES}
    edited["downloadAdded"] = {"text": "管理员修改"}
    _save(connection, table, edited)
    migration.upgrade()
    with pytest.raises(RuntimeError, match="停服务.*完整备份"):
        migration.downgrade()

    assert _stored(connection, table) == edited


def test_alembic_version_prevents_notification_migration_reexecution(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    真实 Alembic 升级后，历史表达式可用于正式通知，再次请求同一修订保留后续编辑。
    """
    from app.application.messaging import message as messaging
    from app.schemas.message import Message
    from app.schemas.types import ContentType

    migration, table, connection = migration_database
    config, script = _scripts()
    assert script.get_revision(migration.revision).down_revision == "9b7a2e4c6d81"
    fields = {
        "title": "{{ title.strip().replace(' ', '.') }} S{{ '%02d' % season }}",
        "text": "{% set _ = tags.append('中文') %}{{ tags | join('/') }}\n评分 {{ '{:.1f}'.format(score) }}",
    }
    original = {"downloadAdded": repr(fields), "subscribeAdded": "{'title': '保留'}"}
    _save(connection, table, original)
    connection.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
    connection.execute(sa.text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": migration.down_revision})
    connection.commit()

    def upgrade_revisions(current, _context):
        """
        从当前修订计算真实升级步骤，供隔离迁移环境执行。
        """
        return script._upgrade_revs(migration.revision, current)

    def run_upgrade() -> None:
        """
        由版本表决定是否执行本次转换。
        """
        with EnvironmentContext(config, script, fn=upgrade_revisions) as environment:
            environment.configure(connection=connection)
            with environment.begin_transaction():
                environment.run_migrations()

    run_upgrade()
    saved = _stored(connection, table)
    assert saved["subscribeAdded"] == {"title": "保留"}
    monkeypatch.setattr(messaging, "get_configured_system_config", lambda: {SystemConfigKey.NotificationTemplates: saved})
    monkeypatch.setattr(messaging.TemplateHelper(), "cache", {})
    values = {"title": " 甲 乙 ", "season": 2, "tags": ["4K"], "score": 8.25}
    rendered = messaging.MessageTemplateHelper.render(Message(ctype=ContentType.DownloadAdded), **values)
    assert (rendered.title, rendered.text, rendered.rich_message) == ("甲.乙 S02", "4K/中文\n评分 8.2", None)
    assert values["tags"] == ["4K"]
    saved["subscribeAdded"] = {"title": "升级后修改", "rich_message": "<b>已添加订阅</b>"}
    connection.execute(table.update().where(table.c.key == "NotificationTemplates").values(value=saved))
    connection.commit()
    run_upgrade()
    assert MigrationContext.configure(connection).get_current_heads() == (migration.revision,)
    assert _stored(connection, table) == saved


def test_migration_logs_only_diagnostics(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch,
    recwarn: pytest.WarningsRecorder, capsys: pytest.CaptureFixture[str],
) -> None:
    """
    诊断给出失败位置和原因，不输出原文、未知场景名或解析警告。
    """
    migration, table, connection = migration_database
    secret = "private-template-value"
    messages = []
    errors = []
    monkeypatch.setattr(migration.logger, "info", messages.append)
    monkeypatch.setattr(migration.logger, "error", errors.append)
    _save(connection, table, {
        "downloadAdded": "{'title': 'successful-template-value'}",
        "organizeSuccess": "{'text': '" + secret + r"\q'}",
        secret: secret,
    })
    migration.upgrade()
    output = capsys.readouterr()
    assert not recwarn.list
    assert secret not in output.out + output.err
    assert len(messages) == 1
    assert secret not in messages[0]
    assert migration.revision in messages[0]
    assert "保留 1 个定制字段" in messages[0]
    assert "发现 2 个问题" in messages[0]
    assert len(errors) == 2
    assert "organizeSuccess" in errors[0]
    assert "invalid_literal" in errors[0]
    assert "通知设置" in errors[0]
    assert "unknown_scene" in errors[1]
    assert all(secret not in message and "successful-template-value" not in message for message in errors)
    assert _stored(connection, table)["downloadAdded"] == {"title": "successful-template-value"}


@pytest.mark.parametrize("value", [None, {}, {"downloadAdded": ""}, {"downloadAdded": "{}"},
                                   {"downloadAdded": None}, {"downloadAdded": {}}])
def test_missing_and_empty_templates_do_not_log_errors(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch, value: Any,
) -> None:
    """
    配置不存在、场景缺失或模板为空时正常使用默认，不输出错误告警。
    """
    migration, table, connection = migration_database
    errors = []
    monkeypatch.setattr(migration.logger, "error", errors.append)
    if value is not None:
        _save(connection, table, value)
    migration.upgrade()
    assert not errors
    assert _stored(connection, table) == dict.fromkeys(_SCENES, {})


def test_migration_preserves_line_breaks_when_skipping_extra_fields(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    跳过未知字段时，正文中的换行仍按旧字面量解析，日志不输出被跳过的内容。
    """
    migration, table, connection = migration_database
    source = "{\n    'title': '下载通知',\n    'text': '第一行\\n第二行',\n    'image': '旧海报'\n}"
    _save(connection, table, {"downloadAdded": source})
    errors = []
    monkeypatch.setattr(migration.logger, "error", errors.append)
    migration.upgrade()
    assert _stored(connection, table)["downloadAdded"]["text"] == "第一行\n第二行"
    assert len(errors) == 1 and "旧海报" not in errors[0]


def test_fresh_install_runs_historical_chain_and_ends_with_native_templates(tmp_path: Path) -> None:
    """
    新安装执行完整历史迁移链后，四场景均继承代码默认，数据库位于仓库当前 head。
    """
    repository = Path(__file__).resolve().parents[3]
    script = '''
from alembic.config import Config
from alembic.script import ScriptDirectory
from app.testing.bootstrap import ensure_sites_stub
ensure_sites_stub()
from app.testing.network import block_real_network
from sqlalchemy import MetaData, Table, inspect, select, text
from app.db import get_engine
from app.startup.initializers.database import init_db, update_db

init_db()
update_db()
engine = get_engine()
with engine.connect() as connection:
    table = Table("systemconfig", MetaData(), autoload_with=connection)
    value = connection.scalar(select(table.c.value).where(table.c.key == "NotificationTemplates"))
    assert not inspect(connection).has_table("notificationtemplatearchive")
    assert set(value) == {"organizeSuccess", "downloadAdded", "subscribeAdded", "subscribeComplete"}
    assert all(scene == {} for scene in value.values())
    config = Config()
    config.set_main_option("script_location", "database")
    assert connection.scalar(text("SELECT version_num FROM alembic_version")) == ScriptDirectory.from_config(config).get_current_head()
update_db()
with engine.connect() as connection:
    assert connection.scalar(select(table.c.value).where(table.c.key == "NotificationTemplates")) == value
'''
    environment = os.environ.copy()
    environment.update({"CONFIG_DIR": str(tmp_path), "DB_TYPE": "sqlite"})
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=repository, env=environment,
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
