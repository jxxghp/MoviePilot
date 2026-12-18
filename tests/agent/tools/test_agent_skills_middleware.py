"""
验证技能中间件暴露读取工具，并通过工具获取技能内容。
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anyio import Path as AsyncPath
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import SystemMessage

from app.agent.callback import StreamingHandler
from app.agent.middleware.skills import (
    MAX_SKILL_CONTENT_BYTES,
    SKILL_TOOL_NAME,
    SkillsMiddleware,
    _alist_skills,
    _skill_content_fingerprint,
    _sync_bundled_skills,
)
from app.agent.tools.base import DEFAULT_TOOL_RESULT_MAX_CHARS
from app.agent.tools.tags import ToolTag

PROJECT_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def anyio_backend():
    """
    使用 asyncio 后端运行 anyio 异步测试。
    """
    return "asyncio"


def _write_skill(
    root,
    skill_id: str,
    name: str | None = None,
    allowed_api_operations: str = "",
) -> None:
    """
    写入测试用 Skill 文件。
    """
    skill_dir = root / skill_id
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        f"""---
name: {name or skill_id}
description: test skill {skill_id}
allowed-tools: "read_file execute_command"
{f'allowed-api-operations: "{allowed_api_operations}"' if allowed_api_operations else ""}
---
# {skill_id}

Use this skill carefully.
""",
        encoding="utf-8",
    )


@pytest.mark.anyio
async def test_alist_skills_sorts_skill_directories_by_name(tmp_path):
    """
    异步扫描技能目录时应按目录名稳定排序。
    """
    for skill_id in ("z-skill", "a-skill", "m-skill"):
        _write_skill(tmp_path, skill_id)

    skills = await _alist_skills(AsyncPath(str(tmp_path)))

    assert ["a-skill", "m-skill", "z-skill"] == [skill["id"] for skill in skills]


def test_skills_middleware_exposes_read_skill_tool(tmp_path):
    """
    SkillsMiddleware 应以中间件私有工具形式暴露 read_skill。
    """
    _write_skill(tmp_path, "moviepilot-api")

    middleware = SkillsMiddleware(sources=[str(tmp_path)])

    assert [tool.name for tool in middleware.tools] == [SKILL_TOOL_NAME]
    assert SKILL_TOOL_NAME == "read_skill"
    assert ToolTag.Read in middleware.tools[0].tags
    assert ToolTag.Skill in middleware.tools[0].tags
    assert "moviepilot-api" in middleware.tools[0].description


@pytest.mark.anyio
@pytest.mark.parametrize("body_arguments", [{}, {"file": None}], ids=["omitted", "null"])
async def test_read_skill_loads_body_and_supporting_files_by_id_and_name(tmp_path, body_arguments):
    """
    省略 file 或传 null 均按 id/name 加载主体，列出的路径则读取辅助文档。
    """
    _write_skill(tmp_path, "moviepilot-api", name="MoviePilot API")
    skill_dir = tmp_path / "moviepilot-api"
    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "usage.md").write_text("usage", encoding="utf-8")
    (skill_dir / "scripts").mkdir()
    (skill_dir / "scripts" / "run.py").write_text("print('ok')", encoding="utf-8")
    middleware = SkillsMiddleware(sources=[str(tmp_path)])
    skill_tool = middleware.tools[0]

    by_id = json.loads(await skill_tool.ainvoke({"name": "moviepilot-api", **body_arguments}))
    by_name = json.loads(await skill_tool.ainvoke({"name": "MoviePilot API", **body_arguments}))

    assert by_id["success"] is True
    assert by_id["skill"]["id"] == "moviepilot-api"
    assert "# moviepilot-api" in by_id["content"]
    assert by_id["skill"]["allowed_api_operations"] == []
    assert by_id["supporting_files"] == [
        "references/usage.md",
        "scripts/run.py",
    ]
    assert by_id["truncated"] is False
    assert by_id["loaded_file"] is None
    assert by_name["success"] is True
    assert by_name["skill"]["name"] == "MoviePilot API"
    assert by_name["loaded_file"] is None

    supporting = json.loads(
        await skill_tool.ainvoke(
            {"name": "moviepilot-api", "file": "references/usage.md"}
        )
    )
    assert supporting["success"] is True
    assert supporting["content"] == "usage"
    assert supporting["loaded_file"] == "references/usage.md"
    assert supporting["skill"]["id"] == "moviepilot-api"


@pytest.mark.anyio
@pytest.mark.parametrize("file", ["", "SKILL.md", "../SKILL.md", "/SKILL.md", "references/missing.md"])
async def test_read_skill_rejects_unlisted_supporting_files(tmp_path, file: str):
    """
    空串、主体文件及未列出的路径仍须拒绝，不作为 null 的替代值。
    """
    _write_skill(tmp_path, "moviepilot-api")
    middleware = SkillsMiddleware(sources=[str(tmp_path)])

    invalid = json.loads(
        await middleware.tools[0].ainvoke(
            {"name": "moviepilot-api", "file": file}
        )
    )
    assert invalid["success"] is False
    assert "Skill supporting file is not listed" in invalid["message"]


@pytest.mark.anyio
async def test_read_skill_caps_body_at_512_kib_without_global_64_kib_truncation(tmp_path):
    """
    read_skill 应绕过普通裁剪，但将技能主体限制为 512 KiB。
    """
    _write_skill(tmp_path, "large-skill")
    skill_path = tmp_path / "large-skill" / "SKILL.md"
    final_marker = "END-OF-LARGE-SKILL"
    with skill_path.open("a", encoding="utf-8") as file_handle:
        file_handle.write("\n" + ("large-line\n" * 120000) + final_marker)

    middleware = SkillsMiddleware(sources=[str(tmp_path)])
    result = await middleware.tools[0].ainvoke({"name": "large-skill"})
    payload = json.loads(result)

    assert len(result) > DEFAULT_TOOL_RESULT_MAX_CHARS
    assert payload["success"] is True
    assert payload["content_limit_bytes"] == MAX_SKILL_CONTENT_BYTES
    assert len(payload["content"].encode("utf-8")) <= MAX_SKILL_CONTENT_BYTES
    assert payload["truncated"] is True
    assert "512 KiB" in payload["truncation_message"]
    assert final_marker not in payload["content"]
    assert payload["supporting_files"] == []


@pytest.mark.anyio
async def test_bundled_moviepilot_api_skill_loads_complete_contract() -> None:
    """
    内置 API Skill 的完整 operation 合同必须在运行时上限内且不截断。
    """
    middleware = SkillsMiddleware(sources=[str(PROJECT_ROOT / "skills")])

    result = await middleware.tools[0].ainvoke({"name": "moviepilot-api"})
    payload = json.loads(result)

    assert payload["success"] is True
    assert payload["content_limit_bytes"] == MAX_SKILL_CONTENT_BYTES
    assert payload["truncated"] is False
    assert payload["truncation_message"] is None
    assert len(payload["skill"]["allowed_api_operations"]) == 233
    assert "## API Category Index" in payload["content"]
    assert "### `workflow.update`" not in payload["content"]
    assert "api/workflow.md" in payload["supporting_files"]
    assert "api/models.md" not in payload["supporting_files"]

    category = json.loads(
        await middleware.tools[0].ainvoke(
            {"name": "moviepilot-api", "file": "api/workflow.md"}
        )
    )
    assert category["success"] is True
    assert category["loaded_file"] == "api/workflow.md"
    assert "### `workflow.update`" in category["content"]
    assert "## Body Models" in category["content"]
    assert "### `WorkflowExecutionConfig-Input`" in category["content"]


@pytest.mark.anyio
async def test_skill_tool_returns_not_found_for_unknown_skill(tmp_path):
    """
    read_skill 找不到技能时应返回结构化失败信息。
    """
    middleware = SkillsMiddleware(sources=[str(tmp_path)])
    skill_tool = middleware.tools[0]

    result = json.loads(await skill_tool.ainvoke({"name": "missing-skill"}))

    assert result["success"] is False
    assert "missing-skill" in result["message"]


@pytest.mark.anyio
async def test_skill_operation_scope_is_enforced_for_api_gateway(tmp_path):
    """
    声明 API 操作范围的 Skill 只能调用联合授权范围内的 operation。
    """
    _write_skill(
        tmp_path,
        "media-skill",
        allowed_api_operations="media.search media.detail",
    )
    middleware = SkillsMiddleware(sources=[str(tmp_path)])
    skill_tool = middleware.tools[0]
    await skill_tool.ainvoke({"name": "media-skill"})

    denied_request = SimpleNamespace(
        tool=SimpleNamespace(name="moviepilot_api"),
        tool_call={
            "id": "call-1",
            "args": {"operation_id": "subscription.delete"},
        },
    )
    handler = AsyncMock(return_value="should-not-run")

    result = await middleware.awrap_tool_call(denied_request, handler)

    assert result.name == "moviepilot_api"
    assert "skill_operation_denied" in result.content
    handler.assert_not_awaited()


@pytest.mark.anyio
async def test_api_gateway_auto_loads_builtin_moviepilot_skill(tmp_path):
    """
    直接调用 API 网关时应自动加载内置 MoviePilot API Skill。
    """
    _write_skill(
        tmp_path,
        "moviepilot-api",
        allowed_api_operations="subscription.list",
    )
    middleware = SkillsMiddleware(sources=[str(tmp_path)])
    request = SimpleNamespace(
        tool=SimpleNamespace(name="moviepilot_api"),
        tool_call={
            "id": "call-auto-load",
            "args": {"operation_id": "subscription.list"},
        },
    )
    handler = AsyncMock(return_value="allowed-after-auto-load")

    result = await middleware.awrap_tool_call(request, handler)

    assert result == "allowed-after-auto-load"
    handler.assert_awaited_once_with(request)


@pytest.mark.anyio
async def test_api_gateway_requires_skill_declared_operation(tmp_path):
    """
    未加载声明 operation 的 Skill 时 API 网关必须默认拒绝。
    """
    _write_skill(tmp_path, "plain-skill")
    middleware = SkillsMiddleware(sources=[str(tmp_path)])
    await middleware.tools[0].ainvoke({"name": "plain-skill"})
    request = SimpleNamespace(
        tool=SimpleNamespace(name="moviepilot_api"),
        tool_call={
            "id": "call-default-deny",
            "args": {"operation_id": "media.search"},
        },
    )
    handler = AsyncMock(return_value="should-not-run")

    result = await middleware.awrap_tool_call(request, handler)

    assert "skill_operation_denied" in result.content
    handler.assert_not_awaited()


@pytest.mark.anyio
async def test_skill_operation_scope_allows_declared_api_operation(tmp_path):
    """
    声明范围内的 API operation 应继续进入真实工具 handler。
    """
    _write_skill(
        tmp_path,
        "media-skill",
        allowed_api_operations="media.search",
    )
    middleware = SkillsMiddleware(sources=[str(tmp_path)])
    await middleware.tools[0].ainvoke({"name": "media-skill"})
    request = SimpleNamespace(
        tool=SimpleNamespace(name="moviepilot_api"),
        tool_call={
            "id": "call-2",
            "args": {"operation_id": "media.search"},
        },
    )
    handler = AsyncMock(return_value="allowed")

    result = await middleware.awrap_tool_call(request, handler)

    assert result == "allowed"
    handler.assert_awaited_once_with(request)


def test_modify_request_instructs_model_to_use_read_skill_without_paths(tmp_path):
    """
    发现目录按需加载文档且不展开 API 清单，同时保留宿主使用的操作范围。
    """
    _write_skill(tmp_path, "moviepilot-api", allowed_api_operations="media.search media.detail")
    middleware = SkillsMiddleware(sources=[str(tmp_path)])
    skills_metadata = middleware._load_skills_metadata()
    request = ModelRequest(
        model=None,
        messages=[],
        system_message=SystemMessage(content="BASE"),
        state={"skills_metadata": skills_metadata},
        runtime=None,
    )

    modified = middleware.modify_request(request)
    system_content = str(modified.system_message.content)

    assert "`read_skill` tool" in system_content
    assert "never `read_file`" in system_content
    assert "supporting Skill document" in system_content
    assert "relative `file` path" in system_content
    assert "up to 512 KiB" in system_content
    assert "moviepilot-api" in system_content
    assert "media.search" not in system_content
    assert "media.detail" not in system_content
    assert skills_metadata[0]["allowed_api_operations"] == ["media.search", "media.detail"]
    assert "host-started background learning review" in system_content
    assert "public, pinned, and user-owned skills remain protected" in system_content
    assert "Read `" not in system_content
    assert str(tmp_path) not in system_content


@pytest.mark.anyio
async def test_read_skill_tool_call_reports_streaming_execution(tmp_path):
    """
    read_skill 工具执行时应使用统一的工具显示策略。
    """
    _write_skill(tmp_path, "moviepilot-api")
    calls = []
    stream_handler = SimpleNamespace(
        is_streaming=True,
        report_tool_call=lambda **kwargs: calls.append(kwargs),
    )
    middleware = SkillsMiddleware(
        sources=[str(tmp_path)],
        stream_handler=stream_handler,
    )
    request = SimpleNamespace(
        tool=SimpleNamespace(name=SKILL_TOOL_NAME),
        tool_call={
            "args": {
                "name": "moviepilot-api",
            }
        },
    )

    async def _fake_handler(_request):
        """
        返回模拟工具结果。
        """
        return "ok"

    result = await middleware.awrap_tool_call(request, _fake_handler)

    assert result == "ok"
    assert calls == [
        {
            "tool_name": SKILL_TOOL_NAME,
            "tool_message": "读取技能说明：moviepilot-api",
            "tool_kwargs": {
                "name": "moviepilot-api",
            },
        }
    ]


@pytest.mark.anyio
async def test_read_skill_tool_call_emits_detail_in_verbose_mode(tmp_path):
    """
    啰嗦模式下 read_skill 应逐条显示详情而不是生成技能汇总。
    """
    _write_skill(tmp_path, "moviepilot-api")
    stream_handler = StreamingHandler()
    await stream_handler.start_streaming()
    middleware = SkillsMiddleware(
        sources=[str(tmp_path)],
        stream_handler=stream_handler,
    )
    request = SimpleNamespace(
        tool=SimpleNamespace(name=SKILL_TOOL_NAME),
        tool_call={"args": {"name": "moviepilot-api"}},
    )

    async def _fake_handler(_request):
        """
        返回模拟工具结果。
        """
        return "ok"

    with patch("app.agent.callback.get_runtime_setting", return_value=True):
        result = await middleware.awrap_tool_call(request, _fake_handler)
    buffered_message = await stream_handler.take()

    assert result == "ok"
    assert buffered_message == "\n\n⚙️ => 读取技能说明：moviepilot-api\n\n"
    assert "查询了 1 个技能说明" not in buffered_message


@pytest.mark.anyio
async def test_skill_middleware_sanitizes_its_own_logs(tmp_path):
    """
    Skill 中间件读取参数和异常写日志时必须脱敏。
    """
    secret_marker = "skill-secret-marker-2471"
    stream_handler = SimpleNamespace(
        is_streaming=True,
        report_tool_call=MagicMock(),
    )
    middleware = SkillsMiddleware(
        sources=[str(tmp_path)],
        stream_handler=stream_handler,
    )
    request = SimpleNamespace(
        tool=SimpleNamespace(name=SKILL_TOOL_NAME),
        tool_call={"args": {"name": f"api_key={secret_marker}"}},
    )
    mock_logger = MagicMock()

    async def _failing_handler(_request):
        """
        模拟含凭据的执行异常以验证中间件日志脱敏。
        """
        raise RuntimeError(f"Authorization: Bearer {secret_marker}")

    with (
        patch("app.agent.middleware.skills.logger", mock_logger),
        pytest.raises(RuntimeError),
    ):
        await middleware.awrap_tool_call(request, _failing_handler)

    assert secret_marker not in str(mock_logger.method_calls)
    assert "***" in str(mock_logger.method_calls)


@pytest.mark.anyio
async def test_skill_provider_error_does_not_echo_secret(tmp_path):
    """
    Skill provider 内部捕获的异常不能进入日志或模型错误结果。
    """
    secret_marker = "skill-provider-secret-6518"
    middleware = SkillsMiddleware(sources=[str(tmp_path)])
    mock_logger = MagicMock()

    with (
        patch.object(
            middleware._skill_provider,
            "_find_skill",
            new=AsyncMock(side_effect=RuntimeError(f"DATABASE_PASSWORD={secret_marker}")),
        ),
        patch("app.agent.middleware.skills.logger", mock_logger),
    ):
        result = await middleware._skill_provider.load_skill("visible-skill")

    assert secret_marker not in result
    assert secret_marker not in str(mock_logger.method_calls)
    assert "***" in result
    assert "***" in str(mock_logger.method_calls)


def _write_versioned_skill(root: Path, skill_id: str, version: int, body: str) -> Path:
    """
    在指定根目录写入带 version frontmatter 的技能，返回技能目录。
    """
    skill_dir = root / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {skill_id}\nversion: {version}\n---\n{body}\n",
        encoding="utf-8",
    )
    return skill_dir


def test_sync_copies_missing_bundled_skill(tmp_path: Path) -> None:
    """
    用户目录缺少技能时直接复制内置技能。
    """
    bundled = tmp_path / "bundled"
    target = tmp_path / "target"
    _write_versioned_skill(bundled, "demo", 1, "upstream")

    _sync_bundled_skills(bundled, target)

    copied = target / "demo" / "SKILL.md"
    assert copied.is_file()
    assert "upstream" in copied.read_text(encoding="utf-8")


def test_sync_overwrites_same_version_content_drift(tmp_path: Path) -> None:
    """
    #7976：版本号相同但内置内容已更新（忘记 bump version）时必须覆盖过期副本。
    """
    bundled = tmp_path / "bundled"
    target = tmp_path / "target"
    upstream = _write_versioned_skill(bundled, "demo", 7, "new contract")
    (upstream / "scripts").mkdir()
    (upstream / "scripts" / "mp_demo.py").write_text("print('new')\n", encoding="utf-8")

    user_copy = _write_versioned_skill(target, "demo", 7, "stale contract")
    (user_copy / "scripts").mkdir()
    (user_copy / "scripts" / "mp_demo.py").write_text("print('old')\n", encoding="utf-8")

    _sync_bundled_skills(bundled, target)

    synced_md = (target / "demo" / "SKILL.md").read_text(encoding="utf-8")
    synced_script = (target / "demo" / "scripts" / "mp_demo.py").read_text(encoding="utf-8")
    assert "new contract" in synced_md
    assert "stale contract" not in synced_md
    assert synced_script.strip() == "print('new')"


def test_sync_skips_identical_same_version_and_keeps_extra_files(tmp_path: Path) -> None:
    """
    版本与内容指纹都一致时跳过，不得删除用户副本里的额外文件。
    """
    bundled = tmp_path / "bundled"
    target = tmp_path / "target"
    _write_versioned_skill(bundled, "demo", 3, "same body")
    user_copy = _write_versioned_skill(target, "demo", 3, "same body")
    extra = user_copy / "user-note.txt"
    extra.write_text("keep me", encoding="utf-8")

    _sync_bundled_skills(bundled, target)

    assert extra.read_text(encoding="utf-8") == "keep me"
    assert "same body" in (user_copy / "SKILL.md").read_text(encoding="utf-8")


def test_sync_upgrades_lower_user_version(tmp_path: Path) -> None:
    """
    内置版本高于副本版本时按版本升级覆盖。
    """
    bundled = tmp_path / "bundled"
    target = tmp_path / "target"
    _write_versioned_skill(bundled, "demo", 9, "v9")
    _write_versioned_skill(target, "demo", 2, "v2")

    _sync_bundled_skills(bundled, target)

    assert "v9" in (target / "demo" / "SKILL.md").read_text(encoding="utf-8")


def test_sync_preserves_higher_user_version(tmp_path: Path) -> None:
    """
    用户副本版本高于内置版本时保留用户定制，不因内容差异覆盖。
    """
    bundled = tmp_path / "bundled"
    target = tmp_path / "target"
    _write_versioned_skill(bundled, "demo", 4, "upstream")
    user_copy = _write_versioned_skill(target, "demo", 12, "user custom")

    _sync_bundled_skills(bundled, target)

    assert "user custom" in (user_copy / "SKILL.md").read_text(encoding="utf-8")


def test_sync_never_overwrites_unversioned_bundled_skill(tmp_path: Path) -> None:
    """
    内置技能没有 version 字段时维持旧契约，不覆盖已有副本。
    """
    bundled = tmp_path / "bundled"
    target = tmp_path / "target"
    upstream = bundled / "demo"
    upstream.mkdir(parents=True)
    (upstream / "SKILL.md").write_text("# no version\nupstream\n", encoding="utf-8")
    user_copy = target / "demo"
    user_copy.mkdir(parents=True)
    (user_copy / "SKILL.md").write_text("user content\n", encoding="utf-8")

    _sync_bundled_skills(bundled, target)

    assert (user_copy / "SKILL.md").read_text(encoding="utf-8") == "user content\n"


def test_skill_content_fingerprint_ignores_pycache_and_is_stable(tmp_path: Path) -> None:
    """
    指纹忽略 __pycache__/字节码，且对相同内容稳定、对内容变化敏感。
    """
    skill_dir = tmp_path / "demo"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("version: 1\n", encoding="utf-8")
    cache_dir = skill_dir / "__pycache__"
    cache_dir.mkdir()
    (cache_dir / "demo.cpython-314.pyc").write_bytes(b"bytecode")

    first = _skill_content_fingerprint(skill_dir)
    second = _skill_content_fingerprint(skill_dir)
    assert first == second
    assert len(first) == 64

    (skill_dir / "SKILL.md").write_text("version: 2\n", encoding="utf-8")
    assert _skill_content_fingerprint(skill_dir) != first
