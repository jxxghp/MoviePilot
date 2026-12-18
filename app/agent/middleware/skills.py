"""
加载和筛选技能目录，并提供受控的技能文档读取工具。
"""

import hashlib
import json
import re
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, List, NotRequired, Optional, TypedDict, cast

import yaml  # noqa
from anyio import Path as AsyncPath
from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ContextT,
    ModelRequest,
    ModelResponse,
    PrivateStateAttr,  # noqa
    ResponseT,
    ToolCallRequest,
)
from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field

from app.agent.middleware.utils import append_to_system_message
from app.agent.policy.sanitizer import sanitize_for_host, summarize_error
from app.agent.skills.metadata import MAX_SKILL_CONTENT_BYTES, SkillMetadata, parse_skill_metadata
from app.agent.tools.tags import ToolTag
from app.runtime.log import logger

SKILL_CONTENT_TRUNCATION_MESSAGE = (
    "SKILL.md exceeds 512 KiB; content contains only the first 512 KiB. "
    "Do not use read_file to bypass this limit."
)
SUPPORTING_FILE_TRUNCATION_MESSAGE = (
    "The requested supporting skill file exceeds 512 KiB; content contains only the first 512 KiB. "
    "Do not use read_file to bypass this limit."
)


class SkillsState(AgentState):
    """
    skills 中间件状态。

    :ivar skills_metadata: 已加载的技能元数据；缺失表示尚未加载，私有状态不传播给父智能体
    """

    skills_metadata: NotRequired[Annotated[list[SkillMetadata], PrivateStateAttr]]


class SkillsStateUpdate(TypedDict):
    """
    skills 中间件状态更新项。

    :ivar skills_metadata: 待合并到图状态的技能元数据列表
    """

    skills_metadata: list[SkillMetadata]


class SkillToolInput(BaseModel):
    """
    Skill 加载工具的输入参数模型。
    """

    name: str = Field(
        ...,
        description="可用技能列表中的名称或标识",
    )
    file: Optional[str] = Field(
        default=None,
        description=(
            "技能目录内的可选支持文件相对路径；已列出的技能文档应通过 read_skill 的此参数读取"
        ),
    )


def _format_skill_annotations(skill: SkillMetadata) -> str:
    """
    构建许可证和兼容性说明字符串。
    """
    parts: list[str] = []
    if skill.get("license"):
        parts.append(f"License: {skill['license']}")
    if skill.get("compatibility"):
        parts.append(f"Compatibility: {skill['compatibility']}")
    return ", ".join(parts)


async def _alist_skills(source_path: AsyncPath) -> list[SkillMetadata]:
    """
    异步列出指定路径下的所有技能。

    扫描包含 SKILL.md 的目录并解析其元数据。
    """
    skills: list[SkillMetadata] = []

    # 查找所有技能目录 (包含 SKILL.md 的目录)
    skill_dirs: List[AsyncPath] = []
    async for path in source_path.iterdir():
        if await path.is_dir() and await (path / "SKILL.md").is_file():
            skill_dirs.append(path)

    if not skill_dirs:
        return []

    # 显式按目录名排序，避免文件系统返回顺序不稳定时破坏提示词缓存命中。
    skill_dirs.sort(key=lambda p: p.name.casefold())

    # 解析已下载的 SKILL.md
    for skill_path in skill_dirs:
        skill_md_path = skill_path / "SKILL.md"

        async with await skill_md_path.open("rb") as handle:
            raw_content = await handle.read(MAX_SKILL_CONTENT_BYTES)
        skill_content = raw_content.decode("utf-8", errors="replace")

        # 解析元数据
        skill_metadata = parse_skill_metadata(
            content=skill_content,
            skill_path=str(skill_md_path),
            skill_id=skill_path.name,
        )
        if skill_metadata:
            skills.append(skill_metadata)

    return skills


def _list_skills(source_path: Path) -> list[SkillMetadata]:
    """
    同步列出指定路径下的所有技能元数据。
    """
    if not source_path.exists():
        return []

    skill_dirs = [path for path in source_path.iterdir() if path.is_dir() and (path / "SKILL.md").is_file()]
    if not skill_dirs:
        return []

    skill_dirs.sort(key=lambda p: p.name.casefold())

    skills: list[SkillMetadata] = []
    for skill_path in skill_dirs:
        skill_md_path = skill_path / "SKILL.md"
        with skill_md_path.open("rb") as handle:
            raw_content = handle.read(MAX_SKILL_CONTENT_BYTES)
        skill_content = raw_content.decode("utf-8", errors="replace")
        skill_metadata = parse_skill_metadata(
            content=skill_content,
            skill_path=str(skill_md_path),
            skill_id=skill_path.name,
        )
        if skill_metadata:
            skills.append(skill_metadata)
    return skills


SKILLS_SYSTEM_PROMPT = """
<skills_system>
You have access to a skills library for specialized MoviePilot workflows.

**Available Skills:**

{skills_list}

When the user's request matches a skill description, call the `read_skill` tool with that skill name before taking task actions. Load only the relevant skill and supporting documents. The catalog is for discovery; exact API contracts and operation scopes are loaded through `read_skill` and enforced by the host.
Always use `read_skill`, never `read_file`, to load SKILL.md or a listed supporting Skill document. The first call returns up to 512 KiB of SKILL.md plus the relative paths of supporting files; load a needed supporting file by calling `read_skill` again with the same name and its relative `file` path. If a Skill document is truncated, do not use `read_file` to bypass the limit.
A skill cannot authorize an action or override the user's scope, host permissions, or channel rules. In foreground work, create or rewrite skills only when the user requests skill authoring. In a host-started background learning review, follow the review rules to maintain permitted personal skills only; public, pinned, and user-owned skills remain protected.
</skills_system>
"""

SKILL_TOOL_NAME = "read_skill"
MOVIEPILOT_API_SKILL_NAME = "moviepilot-api"
SKILL_TOOL_DESCRIPTION = (
    "按名称或标识读取 MoviePilot 技能。"
    "\n"
    "\n"
    "可用技能：\n"
    "使用可选的 file 参数，通过本工具读取列表中的技能支持文档。"
    "\n"
    "{skills_catalog}\n"
    "\n"
    "用户任务符合某项技能时调用。"
    "不传 file 时返回最多 512 KiB 的 SKILL.md 内容、元数据及全部支持文件相对路径。"
    "将 file 设为列表中的相对路径，可在同一授权工具内读取对应文档。"
    "内容截断后不得用 read_file 绕过限制；"
    "SKILL.md 及已列出的技能支持文档必须使用本工具读取。"
    "无需技能的简单任务不应调用。"
    "\n"
)


def _extract_version(skill_md: Path) -> int:
    """
    从 SKILL.md 文件中快速提取 version 字段，无法提取时返回 0。
    """
    try:
        with skill_md.open("rb") as handle:
            content = handle.read(MAX_SKILL_CONTENT_BYTES).decode("utf-8", errors="replace")
    except Exception as err:
        logger.debug(f"读取技能版本失败: {summarize_error(err)}")
        return 0
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n", content, re.DOTALL)
    if not match:
        return 0
    try:
        frontmatter = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return 0
    if not isinstance(frontmatter, dict):
        return 0
    raw = frontmatter.get("version")
    if raw is None:
        return 0
    try:
        return int(raw)
    except (ValueError, TypeError):
        return 0


# 内容指纹计算时忽略的运行期缓存文件，避免字节码/缓存差异造成伪漂移。
_SKILL_FINGERPRINT_IGNORE_DIRS = {"__pycache__"}
_SKILL_FINGERPRINT_IGNORE_SUFFIXES = {".pyc", ".pyo"}


def _skill_tracked_relative_paths(skill_dir: Path) -> list[str]:
    """
    列出技能目录中纳入内容指纹的相对路径（POSIX 风格、排序后返回）。

    忽略 ``__pycache__`` 与字节码等运行期产物，避免其造成伪漂移。

    :param skill_dir: 单个技能目录
    :return: 排序后的相对路径列表
    """
    relative_paths: list[str] = []
    for path in skill_dir.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(skill_dir)
        if any(part in _SKILL_FINGERPRINT_IGNORE_DIRS for part in relative.parts):
            continue
        if path.suffix.lower() in _SKILL_FINGERPRINT_IGNORE_SUFFIXES:
            continue
        relative_paths.append(relative.as_posix())
    return sorted(relative_paths)


def _skill_content_fingerprint(
        skill_dir: Path,
        relative_paths: Optional[list[str]] = None,
) -> str:
    """
    计算技能目录受管文件的确定性内容指纹。

    按相对路径排序后，把“相对路径 + 文件字节”依次写入同一个 sha256，
    使文件增删、改名或内容变化都能改变指纹；忽略 ``__pycache__`` 与字节码，
    避免运行期产物导致内置副本与源目录误判为不一致。

    :param skill_dir: 单个技能目录
    :param relative_paths: 仅核对这些相对路径；为 None 时遍历目录全部受管文件。
        比较内置与用户副本时传入内置文件集，使用户额外添加的文件不被计入漂移。
    :return: 十六进制 sha256 指纹；目录为空或文件均不可读时仍返回稳定摘要
    """
    digest = hashlib.sha256()
    if relative_paths is None:
        relative_paths = _skill_tracked_relative_paths(skill_dir)

    for relative_path in sorted(relative_paths):
        path = skill_dir / relative_path
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError as err:
            # 单个文件缺失/不可读不应让整次指纹计算崩溃；写入稳定占位，
            # 使“读不到”与“读到其它内容”可区分。
            logger.debug(f"计算技能内容指纹时读取文件失败 {path}: {summarize_error(err)}")
            digest.update(b"<unreadable>")
        digest.update(b"\0")
    return digest.hexdigest()


def _sync_bundled_skills(bundled_dir: Path, target_dir: Path) -> None:
    """
    将项目自带的技能同步到用户目录。

    - 目标目录中不存在对应技能子目录时，直接复制。
    - 目标目录中已存在时，先比较 SKILL.md 的 version 字段：
      - 内置版本更高时，直接覆盖用户目录中的旧版本。
      - 用户版本更高时，跳过以保留用户的显式升级/定制。
      - 版本相同时再比较整目录内容指纹：内容一致则跳过；内容漂移
        （发布时改了技能内容却未 bump version）时仍覆盖，避免副本永久过期。
    - 内置 SKILL.md 无 version 字段（视为 0）时，不覆盖。

    Parameters
    ----------
    bundled_dir : Path
        项目内置技能目录（如 ``ROOT_PATH / "skills"``）。
    target_dir : Path
        用户配置技能目录（如 ``CONFIG_PATH / "agent" / "skills"``）。
    """
    if not bundled_dir.is_dir():
        return

    target_dir.mkdir(parents=True, exist_ok=True)

    for skill_src in bundled_dir.iterdir():
        if not skill_src.is_dir():
            continue
        skill_md = skill_src / "SKILL.md"
        if not skill_md.is_file():
            continue

        skill_dst = target_dir / skill_src.name

        if not skill_dst.exists():
            # 目标不存在，直接复制
            try:
                shutil.copytree(str(skill_src), str(skill_dst))
                logger.info("已自动复制内置技能 '%s' -> '%s'", skill_src.name, skill_dst)
            except Exception as e:
                logger.warning(
                    "复制内置技能 '%s' 失败: %s",
                    sanitize_for_host(skill_src.name),
                    summarize_error(e),
                )
            continue

        # 目标已存在，比较版本号
        bundled_version = _extract_version(skill_md)
        if bundled_version <= 0:
            # 内置技能无版本号，保持旧逻辑不覆盖
            continue

        user_skill_md = skill_dst / "SKILL.md"
        user_version = _extract_version(user_skill_md) if user_skill_md.is_file() else 0

        update_reason: Optional[str] = None
        if bundled_version > user_version:
            # 内置版本更高，按版本升级覆盖
            update_reason = "version"
        elif bundled_version == user_version:
            # 版本号相同不代表内容相同：发布可能改了 SKILL.md/脚本却忘记 bump version。
            # 用内容指纹兜底，内容漂移时仍覆盖，避免 Agent 长期使用过期合同。
            # 只以内置技能的文件集为准核对副本，用户额外添加的文件不计入漂移。
            try:
                bundled_paths = _skill_tracked_relative_paths(skill_src)
                content_changed = _skill_content_fingerprint(
                    skill_src, bundled_paths
                ) != _skill_content_fingerprint(skill_dst, bundled_paths)
            except Exception as err:
                logger.debug(
                    "计算内置技能 '%s' 内容指纹失败，按版本一致跳过: %s",
                    skill_src.name,
                    summarize_error(err),
                )
                continue
            if content_changed:
                update_reason = "content"
            else:
                logger.debug(
                    "内置技能 '%s' 版本与内容均一致，跳过同步",
                    skill_src.name,
                )
                continue
        else:
            # 用户版本高于内置版本，保留用户副本
            continue

        # 需要更新：删除旧版本后整体覆盖
        try:
            shutil.rmtree(str(skill_dst))
            shutil.copytree(str(skill_src), str(skill_dst))
            if update_reason == "content":
                logger.info(
                    "内置技能 '%s' 内容已更新但版本号仍为 v%d，已同步到用户副本",
                    skill_src.name,
                    bundled_version,
                )
            else:
                logger.info(
                    "已更新内置技能 '%s' (v%d -> v%d)",
                    skill_src.name,
                    user_version,
                    bundled_version,
                )
        except Exception as e:
            logger.warning(
                "更新内置技能 '%s' 失败: %s",
                sanitize_for_host(skill_src.name),
                summarize_error(e),
            )


class _SkillToolProvider:
    """
    Skill 工具的目录扫描和文件读取实现。
    """

    def __init__(self, *, sources: list[str]) -> None:
        """
        初始化 Skill 工具数据源。
        """
        self._sources = sources
        self._allowed_api_operations: set[str] = set()
        self._api_scope_declared = False

    @property
    def api_scope_declared(self) -> bool:
        """
        返回当前会话是否加载过声明 API 操作范围的 Skill。
        """
        return self._api_scope_declared

    def reset_api_scope(self) -> None:
        """
        在新一轮 Agent 执行前清除上轮 Skill 的 API 操作范围。
        """
        self._allowed_api_operations.clear()
        self._api_scope_declared = False

    def is_api_operation_allowed(self, operation_id: str) -> bool:
        """
        判断 operation ID 是否位于当前已加载 Skill 的联合授权范围。
        """
        return operation_id in self._allowed_api_operations

    async def ensure_api_operation_allowed(self, operation_id: str) -> bool:
        """
        在 API 网关首次调用时自动加载内置网关 Skill 并校验操作范围。
        """
        if not operation_id:
            return False
        if self.is_api_operation_allowed(operation_id):
            return True
        await self.load_skill(MOVIEPILOT_API_SKILL_NAME)
        return self.is_api_operation_allowed(operation_id)

    @staticmethod
    def _normalize_name(value: object) -> str:
        """
        标准化技能名称用于匹配。
        """
        return str(value or "").strip().casefold()

    @classmethod
    def _skill_matches(cls, skill: SkillMetadata, query: str) -> bool:
        """
        判断技能元数据是否匹配用户提供的名称。
        """
        normalized_query = cls._normalize_name(query)
        candidates = [
            skill.get("id"),
            skill.get("name"),
        ]
        return any(cls._normalize_name(candidate) == normalized_query for candidate in candidates)

    async def _find_skill(self, name: str) -> Optional[SkillMetadata]:
        """
        从中间件配置的 skills 目录中查找指定技能。
        """
        all_skills: dict[str, SkillMetadata] = {}
        for source_path in self._sources:
            skill_source_path = AsyncPath(source_path)
            if not await skill_source_path.exists():
                continue
            for skill in await _alist_skills(skill_source_path):
                all_skills[skill["name"]] = skill

        for skill in all_skills.values():
            if self._skill_matches(skill, name):
                return skill
        return None

    @staticmethod
    async def _read_skill_content(skill_path: str) -> tuple[str, bool]:
        """
        读取最多 512 KiB 技能主体，并报告内容是否截断。
        """
        path = AsyncPath(skill_path)
        async with await path.open("rb") as handle:
            raw_content = await handle.read(MAX_SKILL_CONTENT_BYTES + 1)
        truncated = len(raw_content) > MAX_SKILL_CONTENT_BYTES
        bounded_content = raw_content[:MAX_SKILL_CONTENT_BYTES]
        decode_errors = "ignore" if truncated else "replace"
        return bounded_content.decode("utf-8", errors=decode_errors), truncated

    @classmethod
    async def _read_supporting_file(cls, skill_path: str, relative_path: str) -> tuple[str, bool]:
        """
        读取 Skill 目录中已列出的辅助文档，避免绕过 Skill 权限边界。
        """
        supporting_files = await cls._list_supporting_files(skill_path)
        if relative_path not in supporting_files:
            raise ValueError(f"Skill supporting file is not listed: {relative_path}")

        candidate = AsyncPath(str(Path(skill_path).parent / relative_path))
        if await candidate.is_symlink() or not await candidate.is_file():
            raise ValueError(f"Skill supporting file is unavailable: {relative_path}")
        return await cls._read_skill_content(str(candidate))

    @staticmethod
    async def _list_supporting_files(skill_path: str) -> list[str]:
        """
        列出技能目录内除 SKILL.md 外的全部普通文件相对路径。
        """
        skill_file = AsyncPath(skill_path)
        skill_root = skill_file.parent
        root_path = Path(str(skill_root))
        supporting_files = []
        async for path in skill_root.rglob("*", recurse_symlinks=False):
            if await path.is_symlink() or not await path.is_file():
                continue
            relative_path = Path(str(path)).relative_to(root_path).as_posix()
            if relative_path != "SKILL.md":
                supporting_files.append(relative_path)
        return sorted(supporting_files, key=str.casefold)

    async def load_skill(self, name: str, file: Optional[str] = None) -> str:
        """
        加载指定 Skill 主体或一个已列出的辅助文档并返回 JSON 字符串。
        """
        logger.info(f"加载 Skill: name={sanitize_for_host(name)}")
        try:
            skill = await self._find_skill(name)
            if not skill:
                return json.dumps(
                    {
                        "success": False,
                        "message": f"未找到 Skill: {name}",
                    },
                    ensure_ascii=False,
                )

            supporting_files = await self._list_supporting_files(skill["path"])
            if file is None:
                content, truncated = await self._read_skill_content(skill["path"])
                truncation_message = SKILL_CONTENT_TRUNCATION_MESSAGE if truncated else None
            else:
                content, truncated = await self._read_supporting_file(skill["path"], file)
                truncation_message = SUPPORTING_FILE_TRUNCATION_MESSAGE if truncated else None
            declared_operations = skill.get("allowed_api_operations", [])
            if declared_operations:
                self._api_scope_declared = True
                self._allowed_api_operations.update(declared_operations)
            return json.dumps(
                {
                    "success": True,
                    "skill": {
                        "id": skill.get("id"),
                        "name": skill.get("name"),
                        "description": skill.get("description"),
                        "path": skill.get("path"),
                        "allowed_tools": skill.get("allowed_tools", []),
                        "allowed_api_operations": declared_operations,
                    },
                    "content": content,
                    "loaded_file": file,
                    "content_limit_bytes": MAX_SKILL_CONTENT_BYTES,
                    "supporting_files": supporting_files,
                    "truncated": truncated,
                    "truncation_message": truncation_message,
                },
                ensure_ascii=False,
                indent=2,
            )
        except Exception as err:
            error_summary = summarize_error(err)
            logger.error(f"加载 Skill 失败: {error_summary}")
            return json.dumps(
                {
                    "success": False,
                    "message": f"加载 Skill 时发生错误: {error_summary}",
                },
                ensure_ascii=False,
            )


def _format_skill_tool_catalog(skills: list[SkillMetadata]) -> str:
    """
    渲染 Skill 工具描述中的可用技能目录。
    """
    if not skills:
        return "(No skills are currently available.)"
    return "\n".join(f"- {skill['id']}: {skill['name']} - {skill['description']}" for skill in skills)


class SkillsMiddleware(AgentMiddleware[SkillsState, ContextT, ResponseT]):  # noqa
    """
    加载并向系统提示词注入 Agent Skill 的中间件。

    按源顺序加载 Skill，后加载的会覆盖重名的。
    启动时自动将项目内置技能（bundled_skills_dir）同步到用户技能目录。
    """

    state_schema = SkillsState

    def __init__(
        self,
        *,
        sources: list[str],
        bundled_skills_dir: str | None = None,
        stream_handler: Optional[Any] = None,
    ) -> None:
        """
        初始化 Skill 中间件。

        Parameters
        ----------
        sources : list[str]
            用户技能目录列表。
        bundled_skills_dir : str | None
            项目内置技能目录路径。若提供，在首次加载前会将其中不存在于
            sources 首个目录的技能自动复制过去。
        stream_handler : Optional[Any]
            流式输出处理器，用于记录 read_skill 工具调用摘要。
        """
        self.sources = sources
        self.bundled_skills_dir = bundled_skills_dir
        self.stream_handler = stream_handler
        self.system_prompt_template = SKILLS_SYSTEM_PROMPT
        self._skill_provider = _SkillToolProvider(sources=sources)
        # read_skill 保持为中间件私有 StructuredTool：不注册到 MoviePilotToolFactory，
        # 因而不会进入 HTTP/MCP 工具目录，也不会经过 MoviePilotTool 的 64 KiB 结果裁剪。
        self.tools = [
            StructuredTool.from_function(
                coroutine=self._skill_provider.load_skill,
                name=SKILL_TOOL_NAME,
                description=SKILL_TOOL_DESCRIPTION.format(
                    skills_catalog=_format_skill_tool_catalog(self._load_skills_metadata())
                ),
                args_schema=SkillToolInput,
                tags=[ToolTag.Read, ToolTag.Skill],
            )
        ]

    def _sync_bundled_skills(self) -> None:
        """
        将项目内置 Skill 同步到首个用户技能目录。
        """
        if not self.bundled_skills_dir or not self.sources:
            return
        bundled = Path(self.bundled_skills_dir)
        target = Path(self.sources[0])
        try:
            _sync_bundled_skills(bundled, target)
        except Exception as e:
            logger.warning(f"同步内置技能失败: {summarize_error(e)}")

    def _load_skills_metadata(self) -> list[SkillMetadata]:
        """
        同步加载当前配置目录中的 Skill 元数据。
        """
        self._sync_bundled_skills()
        all_skills: dict[str, SkillMetadata] = {}
        for source_path in self.sources:
            for skill in _list_skills(Path(source_path)):
                all_skills[skill["name"]] = skill
        return list(all_skills.values())

    def _refresh_skill_tool_description(self, skills: list[SkillMetadata]) -> None:
        """
        刷新 read_skill 工具描述中的可用技能目录。
        """
        if not self.tools:
            return
        self.tools[0].description = SKILL_TOOL_DESCRIPTION.format(skills_catalog=_format_skill_tool_catalog(skills))

    @staticmethod
    def _format_skills_list(skills: list[SkillMetadata]) -> str:
        """
        生成精简发现目录；操作白名单保留在元数据中供宿主执行校验。
        """
        if not skills:
            return "(No skills available yet.)"

        lines = []
        for skill in skills:
            annotations = _format_skill_annotations(skill)
            desc_line = f"- **{skill['id']}**: {skill['name']} - {skill['description']}"
            if annotations:
                desc_line += f" ({annotations})"
            lines.append(desc_line)
            if skill["allowed_tools"]:
                lines.append(f"  -> Allowed tools: {', '.join(skill['allowed_tools'])}")

        return "\n".join(lines)

    def modify_request(self, request: ModelRequest[ContextT]) -> ModelRequest[ContextT]:
        """
        将技能文档注入模型请求的系统消息中。
        """
        skills_metadata = cast(SkillsState, request.state).get("skills_metadata", [])  # noqa
        skills_list = self._format_skills_list(skills_metadata)

        skills_section = self.system_prompt_template.format(
            skills_list=skills_list,
        )

        new_system_message = append_to_system_message(request.system_message, skills_section)

        return request.override(system_message=new_system_message)

    async def abefore_agent(  # noqa
        self, state: SkillsState, runtime: Runtime[ContextT], config: RunnableConfig | None = None
    ) -> dict[str, Any] | None:
        """
        在 Agent 执行前异步加载技能元数据。

        首次加载时，会先将内置技能同步到用户目录（如不存在）。
        """
        self._sync_bundled_skills()
        self._skill_provider.reset_api_scope()

        all_skills: dict[str, SkillMetadata] = {}

        # 遍历源按顺序加载技能，重名时后者覆盖前者
        for source_path in self.sources:
            skill_source_path = AsyncPath(source_path)
            if not await skill_source_path.exists():
                await skill_source_path.mkdir(parents=True, exist_ok=True)
                continue
            source_skills = await _alist_skills(skill_source_path)
            for skill in source_skills:
                all_skills[skill["name"]] = skill

        skills = list(all_skills.values())
        self._refresh_skill_tool_description(skills)
        return {"skills_metadata": skills}

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
    ) -> ModelResponse[ResponseT]:
        """
        在模型调用时注入技能文档。
        """
        modified_request = self.modify_request(request)
        return await handler(modified_request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        """
        在 read_skill 工具执行时输出当前模式对应的执行信息。
        """
        tool = request.tool
        tool_name = getattr(tool, "name", None)
        tool_call = request.tool_call or {}
        tool_args = tool_call.get("args") or {}
        if not isinstance(tool_args, dict):
            tool_args = {}

        if tool_name == "moviepilot_api":
            operation_id = str(tool_args.get("operation_id") or "")
            if not await self._skill_provider.ensure_api_operation_allowed(operation_id):
                logger.warning(f"Skill API 操作范围拒绝调用: operation={sanitize_for_host(operation_id)}")
                return ToolMessage(
                    content=json.dumps(
                        {
                            "success": False,
                            "error": "skill_operation_denied",
                            "message": (
                                "当前已加载 Skill 未授权该 MoviePilot API 操作，"
                                "请先加载声明了该 operation 的领域 Skill。"
                            ),
                        },
                        ensure_ascii=False,
                    ),
                    tool_call_id=str(tool_call.get("id") or ""),
                    name="moviepilot_api",
                )

        if tool_name != SKILL_TOOL_NAME:
            return await handler(request)

        logged_args = sanitize_for_host(tool_args)
        if not isinstance(logged_args, dict):
            logged_args = {}
        logger.info(f"开始执行 Skill 工具: name={logged_args.get('name') or '-'}")
        tool_call_id = ""
        if self.stream_handler and getattr(self.stream_handler, "is_streaming", False):
            tool_call_id = self.stream_handler.report_tool_call(
                tool_name=SKILL_TOOL_NAME,
                tool_message=f"读取技能说明：{logged_args.get('name') or '-'}",
                tool_kwargs=tool_args,
            )
        try:
            result = await handler(request)
        except Exception as err:
            if tool_call_id:
                finish_tool_call = getattr(self.stream_handler, "tool_call_finished", None)
                if callable(finish_tool_call):
                    finish_tool_call(tool_call_id, "error")
            logger.error(f"Skill 工具执行失败: error={summarize_error(err)}")
            raise
        if tool_call_id:
            finish_tool_call = getattr(self.stream_handler, "tool_call_finished", None)
            if callable(finish_tool_call):
                finish_tool_call(tool_call_id, "done")
        logger.info("Skill 工具执行完成")
        return result


__all__ = [
    "MAX_SKILL_CONTENT_BYTES",
    "MOVIEPILOT_API_SKILL_NAME",
    "SKILL_TOOL_NAME",
    "SkillMetadata",
    "SkillsMiddleware",
]
