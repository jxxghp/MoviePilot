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
    读取迁移后的通知配置值。

    :param connection: 夹具持有的独立连接
    :param table: 临时系统配置表
    :return: 数据库中的完整配置值
    """
    return connection.scalar(sa.select(table.c.value).where(table.c.key == "NotificationTemplates"))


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
    标题、普通正文和显式空串无损转换；旧 Markdown 富文本由独立回退规则处理。
    """
    migration, table, connection = migration_database
    python_source = r'''{
        'title': '{{ title }}' ' 已下载',
        'text': '中文\n换行\r回车\t制表\b退格\f换页\u4e2d文',
        'rich_message': ''
    }'''
    json_fields = {"title": "", "text": "第一行\n第二行\t制表", "rich_message": ""}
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


@pytest.mark.parametrize(("source", "reason"), [
    ("{'title': '一', 'title': '二'}", "duplicate_keys"),
    ('{"text": "一", "text": "二"}', "duplicate_keys"),
    ("{'title': '正常', 'image': '海报'}", "extra_fields"),
    ({"title": "正常", "userid": "receiver"}, "extra_fields"),
    ("{'title': None}", "non_string_field"),
    ('{"title": null}', "non_string_field"),
    ({"title": "正常", "text": 1}, "non_string_field"),
    ({"title": "正常", "text": False}, "non_string_field"),
    ({"title": "正常", "rich_message": []}, "non_string_field"),
    ({"title": "", "text": "", "rich_message": ""}, "empty_plain_content"),
    ({"title": " ", "text": "\n"}, "empty_plain_content"),
    ({"title": "标题", "rich_message": "**{{ title }}**"}, "legacy_rich_message"),
    ({"rich_message": "<b>旧业务格式</b>"}, "legacy_rich_message"),
    (r"{'title': '正常', 'text': '第一行\\n第二行'}", "ambiguous_escape"),
    ('{"title": "正常", "text": "第一行\\\\n第二行"}', "ambiguous_escape"),
    ({"title": "正常", "text": r"含有\r控制符"}, "ambiguous_escape"),
    ({"title": "x" * 32769}, "field_too_long"),
    (r"{'title': '\q'}", "invalid_literal"),
    ("{'title': unknown}", "invalid_literal"),
    ("dict(title='禁止执行')", "invalid_scene_structure"),
    ("{'title': __import__('os').getcwd()}", "invalid_literal"),
    ("{'title': '一', **{'text': '不解包'}}", "invalid_literal"),
    ("{1: '非字符串键'}", "invalid_fields"),
    ("[('title', '列表')]", "invalid_scene_structure"),
    ([], "invalid_scene_structure"),
    (False, "invalid_scene_structure"),
    ("   ", "invalid_literal"),
    ("", "empty_template"),
    (None, "empty_template"),
    ({}, "empty_template"),
    ("{}", "empty_template"),
])
def test_invalid_scene_is_wholly_restored_to_default(
    migration_database: _MigrationDatabase, source: Any, reason: str,
) -> None:
    """
    任一非法字段导致整个场景恢复默认，保留其他合法场景，不创建归档。
    """
    migration, table, connection = migration_database
    original = {"downloadAdded": source, "subscribeAdded": "{'title': '保留'}"}
    _save(connection, table, original)

    migration.upgrade()

    assert _stored(connection, table) == {
        "organizeSuccess": {}, "downloadAdded": {},
        "subscribeAdded": {"title": "保留"}, "subscribeComplete": {},
    }
    assert migration._convert_scene(source, scene="downloadAdded")[1:] == ("restored_default", reason)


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
def test_incompatible_jinja_restores_scene_and_allows_saving_other_scene(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    """
    迁移不执行旧表达式；不兼容源码恢复默认并记录原文，随后保存其他场景不受阻。
    """
    from app.application.messaging.template.render import render_content, validate_templates
    from app.schemas.message import Message
    from app.schemas.notification import NotificationTemplate
    from app.schemas.types import ContentType

    migration, table, connection = migration_database
    _save(connection, table, {"downloadAdded": repr({"title": source}), "subscribeAdded": {"title": "保留"}})
    errors: list[str] = []
    monkeypatch.setattr(migration.logger, "error", errors.append)
    migration.upgrade()
    converted = _stored(connection, table)
    assert converted["downloadAdded"] == {}
    assert any("incompatible_template" in error and source in error for error in errors)
    converted["subscribeAdded"] = {"title": "修改另一个场景"}
    assert validate_templates(converted) == converted
    rendered = render_content(
        Message(ctype=ContentType.DownloadAdded), NotificationTemplate(), {"title_year": "电影 (2026)"},
    )
    assert rendered.title == "电影 (2026) 开始下载"


@pytest.mark.parametrize("length", [32768, 32769])
def test_migrated_field_lengths_match_runtime_and_whole_config_save(
    migration_database: _MigrationDatabase, length: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    迁移长度上限与正式模型一致，超限场景恢复默认后不阻塞其他场景保存。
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
    _save(connection, table, {"subscribeAdded": {"title": ""}, "downloadAdded": {"title": ""}})
    migration.upgrade()
    converted = _stored(connection, table)
    assert converted["subscribeAdded"] == {}
    assert converted["downloadAdded"] == {"title": ""}
    assert validate_templates(converted) == converted


@pytest.mark.parametrize("legacy_rich", ["**{{ title_year }}**", "A & B", "<blockquote>旧引用</blockquote>"])
def test_legacy_rich_migration_uses_renderable_default_without_changing_format(
    migration_database: _MigrationDatabase, legacy_rich: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    旧富文本不能原样冒充 HTML；迁移记录回退原因，最终渲染和 Telegram 编码采用有效默认。
    """
    from app.adapters.external.telegram import TelegramTemplateFormat
    from app.application.messaging.template.render import render_content, validate_templates
    from app.schemas.message import Message
    from app.schemas.notification import NotificationTemplate
    from app.schemas.types import ContentType

    migration, table, connection = migration_database
    original = {"title": "旧标题", "text": "旧正文", "rich_message": legacy_rich}
    _save(connection, table, {"downloadAdded": original})
    errors = []
    monkeypatch.setattr(migration.logger, "error", errors.append)

    migration.upgrade()

    converted = _stored(connection, table)
    assert converted["downloadAdded"] == {}
    assert validate_templates(converted) == converted
    assert any("legacy_rich_message" in error and legacy_rich in error for error in errors)
    message = render_content(
        Message(ctype=ContentType.DownloadAdded),
        NotificationTemplate.model_validate(converted["downloadAdded"]),
        {"title_year": "电影 (2026)"},
    )
    assert message.title == "电影 (2026) 开始下载"
    assert message.rich_message is None
    source, rich_message_format, fallback = TelegramTemplateFormat().rich_payload(message)
    assert source is None and fallback is None and rich_message_format == "markdown"


@pytest.mark.parametrize("raw", [
    None, "null", "[]", '"字典字符串不是映射"', "12", "false", "{broken json",
])
def test_invalid_top_level_becomes_four_defaults_without_archive(
    migration_database: _MigrationDatabase, raw: Optional[str],
) -> None:
    """
    非法顶层与 SQL NULL 统一替换为四场景默认，不保留旧配置。
    """
    migration, table, connection = migration_database
    connection.execute(sa.text("INSERT INTO systemconfig (key, value) VALUES (:key, :value)"),
                       {"key": "NotificationTemplates", "value": raw})
    connection.commit()

    migration.upgrade()

    assert _stored(connection, table) == dict.fromkeys(_SCENES, {})


def test_top_level_and_native_object_duplicates_only_reset_affected_scenes(
    migration_database: _MigrationDatabase,
) -> None:
    """
    原始 JSON 中的重复场景和字段恢复默认，未知场景不进入新配置。
    """
    migration, table, connection = migration_database
    raw = '''{"downloadAdded": {"title": "一"}, "downloadAdded": {"title": "二"},
              "organizeSuccess": {"title": "三", "title": "四"},
              "subscribeAdded": {"title": "保留"}, "unknown": "原文"}'''
    connection.execute(sa.text("INSERT INTO systemconfig (key, value) VALUES ('NotificationTemplates', :raw)"),
                       {"raw": raw})
    connection.commit()

    migration.upgrade()

    assert _stored(connection, table) == {
        "downloadAdded": {}, "organizeSuccess": {},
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

    assert _stored(connection, table) == dict.fromkeys(_SCENES, {})
    assert connection.scalar(sa.select(table.c.value).where(table.c.key == "Other")) == {"keep": True}


@pytest.mark.parametrize("failure_point", ["update", "commit"])
def test_update_and_commit_failure_roll_back_configuration(
    migration_database: _MigrationDatabase, failure_point: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    配置覆盖或提交失败不得留下部分更新，重试可正常完成。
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
        assert _stored(verification, table)["downloadAdded"] == {}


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
    migration_database: _MigrationDatabase,
) -> None:
    """
    真实 Alembic 从前置版本升级到本修订，再次请求本修订不执行迁移。
    """
    migration, table, connection = migration_database
    config, script = _scripts()
    assert script.get_revision(migration.revision).down_revision == "9b7a2e4c6d81"
    _save(connection, table, {"subscribeAdded": "{'title': '保留'}"})
    connection.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
    connection.execute(sa.text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": migration.down_revision})
    connection.commit()

    def upgrade_revisions(current, _context):
        """
        从当前修订计算真实升级步骤，供隔离迁移环境执行。
        """
        return script._upgrade_revs(migration.revision, current)

    for _ in range(2):
        with EnvironmentContext(config, script, fn=upgrade_revisions) as environment:
            environment.configure(connection=connection)
            with environment.begin_transaction():
                environment.run_migrations()
    assert MigrationContext.configure(connection).get_current_heads() == (migration.revision,)
    assert _stored(connection, table)["subscribeAdded"] == {"title": "保留"}


def test_migration_logs_failed_original_at_error_but_not_successful_template(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch,
    recwarn: pytest.WarningsRecorder, capsys: pytest.CaptureFixture[str],
) -> None:
    """
    转换失败输出 ERROR 原文和原因，成功模板不输出原文，解析警告不重复打印。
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
    assert "已转换 1 场景" in messages[0]
    assert "已恢复默认 3 场景" in messages[0]
    assert len(errors) == 2
    assert "organizeSuccess" in errors[0]
    assert "invalid_literal" in errors[0]
    assert "已恢复默认" in errors[0]
    assert "通知设置" in errors[0]
    assert "不支持的场景" in errors[1]
    assert "unknown_scene" in errors[1]
    assert "升级前原文：\n{'text': '" + secret + r"\q'}" in errors[0]
    assert "升级前原文：\n" + secret in errors[1]
    assert all("successful-template-value" not in message for message in errors)


@pytest.mark.parametrize("value", [None, {}, {"downloadAdded": ""}, {"downloadAdded": "{}"}])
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


def test_invalid_configuration_logs_error_for_each_restored_scene(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    非法顶层配置在四场景输出错误原因及完整配置原文。
    """
    migration, table, connection = migration_database
    errors = []
    monkeypatch.setattr(migration.logger, "error", errors.append)
    _save(connection, table, "private-invalid-config")
    migration.upgrade()
    assert len(errors) == 4
    assert all("invalid_top_level" in error and "private-invalid-config" in error for error in errors)
    assert all(any(scene in error for error in errors) for scene in _SCENES)


def test_duplicate_scene_logs_complete_original_configuration(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    重复场景无法从解码值还原，错误日志完整保留被覆盖前后的旧值。
    """
    migration, _table, connection = migration_database
    raw = '{"downloadAdded": {"title": "旧一"}, "downloadAdded": {"title": "旧二"}}'
    connection.execute(sa.text("INSERT INTO systemconfig (key, value) VALUES ('NotificationTemplates', :raw)"), {"raw": raw})
    connection.commit()
    errors = []
    monkeypatch.setattr(migration.logger, "error", errors.append)
    migration.upgrade()
    assert len(errors) == 1
    assert "duplicate_keys" in errors[0]
    assert "升级前原文：\n" + raw in errors[0]


def test_failed_template_log_preserves_actual_line_breaks(
    migration_database: _MigrationDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    失败模板原文单独起行，真实换行保持原样，字面量反斜杠不再次解码。
    """
    migration, table, connection = migration_database
    source = "{\n    'title': '下载通知',\n    'text': '第一行\\n第二行',\n    'image': '旧海报'\n}"
    _save(connection, table, {"downloadAdded": source})
    errors = []
    monkeypatch.setattr(migration.logger, "error", errors.append)
    migration.upgrade()
    assert len(errors) == 1
    assert errors[0].endswith("升级前原文：\n" + source)
    assert "\n    'title':" in errors[0]
    assert "第一行\\n第二行" in errors[0]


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
