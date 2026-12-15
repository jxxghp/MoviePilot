"""
一次性将旧通知模板转换为原生内容对象。

只保留通过校验的定制字段。未转换的内容不另存，日志只记录问题位置和原因。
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
from app.schemas.types import SystemConfigKey

revision = "f2a6c8e1d903"
down_revision = "9b7a2e4c6d81"
branch_labels = None
depends_on = None

# 固定历史场景和字段，避免未来运行时枚举变化改变已发布迁移的含义。
_SCENES = ("organizeSuccess", "downloadAdded", "subscribeAdded", "subscribeComplete")
_FIELDS = frozenset(("title", "text"))
_FIELD_MAX_LENGTH = 32768
_CONFIG_KEY = SystemConfigKey.NotificationTemplates.value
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
# 旧处理器在渲染后再次还原控制字符。不能在编译前改写含这类转义的 Jinja 表达式。
_AMBIGUOUS_ESCAPE = re.compile(r"\\[nrtbf]")


class _JSONObject(dict[str, Any]):
    """
    保存原始对象及重复键，避免把最后一次出现的值误当成唯一配置。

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
    只解析 JSON 或 Python 字面量，保留重复字段的标记，不执行模板。

    :param source: 一个场景的旧模板源码
    :return: 尚未校验字段契约的模板字典
    :raises ValueError: 模板不是可靠的字面量字典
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
        parsed = _JSONObject([(key, ast.literal_eval(value)) for key, value in zip(keys, expression.values)])
    if not isinstance(parsed, dict):
        raise ValueError("invalid_scene_structure")
    return parsed


def _field_issue(value: Any) -> Optional[str]:
    """
    检查旧标题或正文能否直接沿用。

    :param value: 旧配置中的字段值
    :return: 不可转换的原因，能直接沿用时返回 None
    """
    if not isinstance(value, str):
        return "non_string_field（字段不是字符串）"
    if len(value) > _FIELD_MAX_LENGTH:
        return f"field_too_long（超过 {_FIELD_MAX_LENGTH} 字符）"
    if _AMBIGUOUS_ESCAPE.search(value):
        return "ambiguous_escape（控制字符转义含义不明确）"
    return None


def _validate_scene(scene: str, custom: dict[str, str], issues: list[str]) -> None:
    """
    用正式保存校验定位不兼容字段，移除后重新检查剩余普通文字来源。

    :param scene: 固定历史场景
    :param custom: 原地移除无法启用的字段，省略项继承系统默认
    :param issues: 追加不含用户内容的字段诊断
    """
    from app.application.messaging.template.render import TemplateRenderError, validate_templates

    while custom:
        try:
            validate_templates({scene: custom})
            return
        except TemplateRenderError as error:
            diagnostic = error.diagnostic
            field = diagnostic.field
            if not custom.get(field, "").strip():
                # 清空唯一的普通文字来源时，诊断指向正文，但缺失的也可能是标题。
                issues.append(f"{scene}.title/text：empty_plain_content（缺少标题或普通正文）")
                custom.clear()
                return
            issues.append(f"incompatible_template（{diagnostic.message}）")
            del custom[field]


def _convert_scene(source: Any, scene: str, issues: list[str]) -> dict[str, str]:
    """
    按字段继承 V3 默认文案，保留其余可用的定制。

    :param source: 场景的旧模板字面量或已解码对象
    :param scene: 固定历史场景
    :param issues: 追加未转换字段的诊断，不包含模板原文
    :return: 通过当前运行时静态校验的定制字段
    """
    if source is None or source == "":
        return {}
    try:
        parsed = _parse_scene(source) if isinstance(source, str) else source
    except (ValueError, SyntaxError, SyntaxWarning, TypeError, RecursionError) as error:
        reason = str(error)
        if reason not in {"invalid_fields", "invalid_scene_structure"}:
            reason = "invalid_literal"
        issues.append(f"{scene}：{reason}（无法解析旧模板字典）")
        return {}
    if not isinstance(parsed, dict):
        issues.append(f"{scene}：invalid_scene_structure（场景不是字典）")
        return {}
    if parsed.keys() - _FIELDS:
        issues.append(f"{scene}：extra_fields（含不支持的字段）")
    custom = {}
    for field, value in parsed.items():
        if field not in _FIELDS:
            continue
        if isinstance(parsed, _JSONObject) and field in parsed.duplicate_keys:
            issues.append(f"{scene}.{field}：duplicate_keys（字段重复）")
            continue
        issue = _field_issue(value)
        if issue:
            issues.append(f"{scene}.{field}：{issue}")
            continue
        try:
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            issues.append(f"{scene}.{field}：invalid_unicode（无法编码为 UTF-8）")
            continue
        if digest != _V3_DEFAULT_DIGESTS[scene].get(field):
            custom[field] = value
    _validate_scene(scene, custom, issues)
    return custom


def _convert_config(original: Optional[str]) -> tuple[dict[str, dict[str, str]], list[str]]:
    """
    构造四场景配置，重复场景继承默认内容，其他场景独立转换。

    :param original: 数据库存储的 JSON 原文，缺失或 SQL NULL 时为 None
    :return: 可直接保存的配置和不含用户原文的诊断
    """
    config: dict[str, dict[str, str]] = {scene: {} for scene in _SCENES}
    issues: list[str] = []
    if original is None:
        return config, issues
    try:
        source = json.loads(original, object_pairs_hook=_JSONObject)
    except (ValueError, RecursionError):
        source = None
    if not isinstance(source, _JSONObject):
        return config, ["invalid_top_level（通知模板配置不是有效的场景映射）"]
    for scene in _SCENES:
        if scene in source.duplicate_keys:
            issues.append(f"{scene}：duplicate_keys（场景重复）")
        elif scene in source:
            config[scene] = _convert_scene(source[scene], scene, issues)
    if source.keys() - config.keys():
        issues.append("unknown_scene（含不支持的场景）")
    return config, issues


def upgrade() -> None:
    """
    在 Alembic 事务内更新通知模板，省略的字段由运行时继承系统默认。
    """
    connection = op.get_bind()
    systemconfig = sa.table(
        "systemconfig", sa.column("key", sa.String()), sa.column("value", sa.JSON()),
    )
    row = connection.execute(
        sa.select(sa.cast(systemconfig.c.value, sa.Text())).where(systemconfig.c.key == _CONFIG_KEY)
    ).first()
    config, issues = _convert_config(row[0] if row else None)
    if row is None:
        connection.execute(systemconfig.insert().values(key=_CONFIG_KEY, value=config))
    else:
        connection.execute(systemconfig.update().where(systemconfig.c.key == _CONFIG_KEY).values(value=config))
    for issue in issues:
        logger.error(f"通知模板迁移 {revision}：{issue}。已跳过不兼容的内容，请在通知设置中检查并预览。")
    logger.info(f"通知模板迁移 {revision}：保留 {sum(map(len, config.values()))} 个定制字段，发现 {len(issues)} 个问题")


def downgrade() -> None:
    """
    拒绝逆向猜测旧源码，要求离线恢复完整备份。

    :raises RuntimeError: 必须停服务后恢复升级前完整数据库备份与配套旧版本
    """
    raise RuntimeError("通知模板迁移不支持自动降级；请停服务并恢复升级前完整备份与配套旧版本")
