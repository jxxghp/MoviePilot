"""
一次性将旧通知模板转换为原生内容对象。

无法可靠转换的场景使用默认模板，并在 ERROR 日志中记录失败原文，不建立归档表。
配置替换由 Alembic 事务管理。
"""

import ast
import hashlib
import json
import re
import warnings
from typing import Any, Optional

import sqlalchemy as sa
from alembic import op

from app.runtime.log import logger

revision = "f2a6c8e1d903"
down_revision = "9b7a2e4c6d81"
branch_labels = None
depends_on = None

# 固定历史场景和字段，避免未来运行时枚举变化改变已发布迁移的含义。
_SCENES = ("organizeSuccess", "downloadAdded", "subscribeAdded", "subscribeComplete")
_FIELDS = frozenset(("title", "text", "rich_message"))
_FIELD_MAX_LENGTH = 32768
_CONFIG_KEY = "NotificationTemplates"
# 4dadad1d161a 实际写入的七个字段的 UTF-8 摘要，按解析后的源码比较。
# 固定历史值，避免未来修改系统默认文案改变这次升级对用户定制的判断。
_V3_DEFAULT_DIGESTS = {
    "organizeSuccess": {
        "title": "613f9db74cc5f46974c3d871b81c8b95287ba1854da38c0b0527e16d7f5b8021",
        "text": "8b30a1099b7b3838254b7dcc2760ce2055d18acbe918be4ed912132583aab452",
    },
    "downloadAdded": {
        "title": "eeb427eed83f31935d218f75aa20397efb6f4ded739cc791020c06bfba3cbbe4",
        "text": "2979c7af536ced848c88a34bdcbbddd517cf43dd1451ae707b6e2eb48819df24",
    },
    "subscribeAdded": {"title": "8c503c3ae7b5a345262da52a95584e9fb05253acce78ad359342badced695664"},
    "subscribeComplete": {
        "title": "0e782eb59369b974e974ec6d142ee458ffb2b48e81cd1eb5a900cbbe8d52bbd7",
        "text": "eec8ea4b4b8b304683c70eca1a2e0da060827fcf2c92b9470cdabe5991048daa",
    },
}
# 旧处理器会再次还原这些控制字符；残留转义无法区分用户原意，必须恢复默认。
_AMBIGUOUS_ESCAPE = re.compile(r"\\[nrtbf]")


class _JSONObject(dict[str, Any]):
    """
    保存 JSON 对象及重复键，允许只恢复有问题的场景。

    :ivar duplicate_keys: 同一对象中重复出现的键，不包含模板值
    """

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        """
        从原始键值序列构造对象，同时保留重复键证据。

        :param pairs: JSON 解码器按原文顺序提供的键值对
        """
        super().__init__()
        self.duplicate_keys: set[str] = set()
        for key, value in pairs:
            if key in self:
                self.duplicate_keys.add(key)
            self[key] = value


def _parse_scene(source: str) -> dict[str, Any]:
    """
    仅在迁移中解析 JSON 或 Python 字面量，拒绝重复键和非字典表达式。

    :param source: 一个场景的旧模板源码
    :return: 尚未校验字段契约的模板字典
    :raises ValueError: 模板不是可靠的字面量字典，或包含重复键
    """
    try:
        parsed = json.loads(source, object_pairs_hook=_JSONObject)
    except json.JSONDecodeError:
        # 非法转义的默认警告可能包含完整源码；按语法错误处理，避免泄露模板内容。
        with warnings.catch_warnings():
            warnings.simplefilter("error", SyntaxWarning)
            expression = ast.parse(source.strip(), mode="eval").body
        if not isinstance(expression, ast.Dict):
            raise ValueError("invalid_scene_structure")
        keys = [ast.literal_eval(key) for key in expression.keys]
        if any(not isinstance(key, str) for key in keys):
            raise ValueError("invalid_fields")
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate_keys")
        parsed = ast.literal_eval(expression)
    if not isinstance(parsed, dict):
        raise ValueError("invalid_scene_structure")
    if isinstance(parsed, _JSONObject) and parsed.duplicate_keys:
        raise ValueError("duplicate_keys")
    return parsed


def _convert_scene(source: Any, *, scene: str) -> tuple[dict[str, str], str, str]:
    """
    整个场景无损转换，任何字段不可靠时恢复该场景默认。

    :param source: 旧模板字符串或已结构化对象；空模板恢复默认
    :param scene: 固定历史场景，用于判断缺省普通正文是否有系统来源
    :return: 三字段对象、处理状态和不含用户内容的原因码
    """
    if source is None or source == "":
        return {}, "restored_default", "empty_template"
    try:
        parsed = _parse_scene(source) if isinstance(source, str) else source
    except (ValueError, SyntaxError, SyntaxWarning, TypeError, RecursionError) as error:
        reason = str(error)
        if reason not in {"duplicate_keys", "invalid_fields", "invalid_scene_structure"}:
            reason = "invalid_literal"
        return {}, "restored_default", reason
    if not isinstance(parsed, dict):
        return {}, "restored_default", "invalid_scene_structure"
    if isinstance(parsed, _JSONObject) and parsed.duplicate_keys:
        return {}, "restored_default", "duplicate_keys"
    if any(key not in _FIELDS for key in parsed):
        return {}, "restored_default", "extra_fields"
    if any(not isinstance(value, str) for value in parsed.values()):
        return {}, "restored_default", "non_string_field"
    if any(len(value) > _FIELD_MAX_LENGTH for value in parsed.values()):
        return {}, "restored_default", "field_too_long"
    if any(_AMBIGUOUS_ESCAPE.search(value) for value in parsed.values()):
        return {}, "restored_default", "ambiguous_escape"
    if not parsed:
        return {}, "restored_default", "empty_template"
    if parsed.get("rich_message", "").strip():
        # 旧字段采用 Markdown，不能在 HTML 模板合同中原样继承或声称无损转换。
        return {}, "restored_default", "legacy_rich_message"
    if all(field in parsed and not parsed[field].strip() for field in ("title", "text")) or (
        scene == "subscribeAdded" and "title" in parsed and not parsed["title"].strip()
        and not parsed.get("text", "").strip()
    ):
        return {}, "restored_default", "empty_plain_content"
    # 转换后的源码还必须满足本次升级安装的运行时合同，且此检查不执行模板。
    from app.application.messaging.template.render import validate_templates

    custom = {
        field: value for field, value in parsed.items()
        if hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest() != _V3_DEFAULT_DIGESTS[scene].get(field)
    }
    try:
        validate_templates({scene: custom})
    except ValueError:
        return {}, "restored_default", "incompatible_template"
    return custom, "converted", "lossless"


def _convert_config(
    original: Optional[str], source_present: bool,
) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    """
    构造四场景的新配置及仅供本次日志统计的处理报告。

    :param original: 数据库保存的完整 JSON 文本，SQL NULL 保持 None
    :param source_present: 原配置行是否存在，用于区别首次安装和已有空值
    :return: 新场景映射和逐场景处理报告，失败项附带仅供日志输出的原文
    """
    config = {scene: {} for scene in _SCENES}
    report: dict[str, Any] = {"scenes": {}, "unknown_scenes": []}
    try:
        source = json.loads(original, object_pairs_hook=_JSONObject) if original is not None else None
    except (ValueError, RecursionError):
        source = None
    if not isinstance(source, dict):
        reason = "invalid_top_level" if source_present else "missing_configuration"
        report["scenes"] = {
            scene: {"status": "restored_default", "reason": reason, "original": original}
            for scene in _SCENES
        }
        return config, report
    for scene in _SCENES:
        if scene not in source:
            status, reason = "restored_default", "missing_scene"
        elif scene in source.duplicate_keys:
            status, reason = "restored_default", "duplicate_keys"
        else:
            config[scene], status, reason = _convert_scene(source[scene], scene=scene)
        report["scenes"][scene] = {"status": status, "reason": reason}
        if status == "restored_default" and scene in source:
            value = source[scene]
            # 重复键在解码时发生覆盖，输出完整配置以保留全部旧值。
            report["scenes"][scene]["original"] = original if (
                scene in source.duplicate_keys or isinstance(value, _JSONObject) and value.duplicate_keys
            ) else value
    report["unknown_scenes"] = [
        {"scene": scene, "status": "restored_default", "reason": "unknown_scene", "original": source[scene]}
        for scene in source if scene not in _SCENES
    ]
    return config, report


def upgrade() -> None:
    """
    转换旧配置，无法可靠转换的场景恢复默认，原文仅输出到错误日志。

    不自行提交，更新失败由 Alembic 事务回滚；版本表防止重复升级。
    空场景对象由运行时继承对应默认模板。
    """
    connection = op.get_bind()
    systemconfig = sa.table(
        "systemconfig", sa.column("key", sa.String()), sa.column("value", sa.JSON()),
    )
    row = connection.execute(
        sa.select(sa.cast(systemconfig.c.value, sa.Text())).where(systemconfig.c.key == _CONFIG_KEY)
    ).first()
    original = row[0] if row else None
    config, report = _convert_config(original, row is not None)
    if row is None:
        connection.execute(systemconfig.insert().values(key=_CONFIG_KEY, value=config))
    else:
        connection.execute(systemconfig.update().where(systemconfig.c.key == _CONFIG_KEY).values(value=config))
    for scene, result in report["scenes"].items():
        if result["status"] == "restored_default" and result["reason"] not in {
            "empty_template", "missing_scene", "missing_configuration",
        }:
            logger.error(
                f"通知模板迁移 {revision}：场景 {scene} 转换失败，"
                f"原因：{result['reason']}；已恢复默认，请在通知设置中检查并修改模板；"
                f"升级前原文：\n{result.get('original')}"
            )
    for result in report["unknown_scenes"]:
        logger.error(
            f"通知模板迁移 {revision}：不支持的场景 {result['scene']!r}，"
            "原因：unknown_scene；未保留该场景，请在通知设置中检查模板；"
            f"升级前原文：\n{result['original']}"
        )
    converted = sum(item["status"] == "converted" for item in report["scenes"].values())
    logger.info(
        f"通知模板迁移 {revision}：已转换 {converted} 场景，"
        f"已恢复默认 {len(_SCENES) - converted} 场景"
    )


def downgrade() -> None:
    """
    拒绝逆向猜测旧源码，要求离线恢复完整备份。

    :raises RuntimeError: 必须停服务后恢复升级前完整数据库备份与配套旧版本
    """
    raise RuntimeError("通知模板迁移不支持自动降级；请停服务并恢复升级前完整备份与配套旧版本")
