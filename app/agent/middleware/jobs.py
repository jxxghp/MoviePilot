"""
加载任务定义并把有效任务摘要注入 Agent 上下文。
"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, NotRequired, TypedDict, cast

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ContextT,
    ModelRequest,
    ModelResponse,
    PrivateStateAttr,  # noqa
    ResponseT,
)
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from app.agent.jobs import ACTIVE_JOB_STATUSES, JobMetadata, filter_active_jobs, load_jobs_metadata
from app.agent.middleware.utils import append_to_system_message


class JobsState(AgentState):
    """
    jobs 中间件状态。

    :ivar jobs_metadata: 已加载的任务元数据；缺失表示尚未加载，私有状态不传播给父智能体
    """

    jobs_metadata: NotRequired[Annotated[list[JobMetadata], PrivateStateAttr]]


class JobsStateUpdate(TypedDict):
    """
    jobs 中间件状态更新项。

    :ivar jobs_metadata: 待合并到图状态的任务元数据列表
    """

    jobs_metadata: list[JobMetadata]


JOBS_SYSTEM_PROMPT = """
<jobs_system>
You have a scheduled jobs system for user-requested delayed or recurring work.

**Jobs Location:** `{jobs_location}`

**Current Jobs:**

{jobs_list}

Rules:
- For new delayed, recurring, reminder, or monitoring work, use `agent_task`
  with `action=create|list|update|run|delete`. These actions use integer task IDs.
  Do not create or edit JOB.md files for new tasks.
- Use `moviepilot_api` operations `scheduler.list` and `scheduler.run` only for
  MoviePilot system, plugin, or workflow runtime services; never pass their string
  job IDs to `agent_task`.
- Do not create tasks for immediate one-time work or work already handled by MoviePilot schedulers.
- Entries listed above are legacy JOB.md tasks. Read their files only when a heartbeat asks you to execute them.
- During heartbeat checks, act only on `pending` or `in_progress` jobs, update status/last_run/logs, and leave recurring jobs `pending` after each run.
</jobs_system>
"""


class JobsMiddleware(AgentMiddleware[JobsState, ContextT, ResponseT]):  # noqa
    """
    加载并向系统提示词注入 Agent Jobs 的中间件。

    扫描 jobs 目录下的 JOB.md 文件，解析元数据并注入到系统提示词中，
    使智能体了解当前的长期任务及其状态。
    """

    state_schema = JobsState

    def __init__(self, *, sources: list[str]) -> None:
        """
        初始化 Jobs 中间件。
        """
        self.sources = sources
        self.system_prompt_template = JOBS_SYSTEM_PROMPT

    @staticmethod
    def _format_jobs_list(jobs: list[JobMetadata]) -> str:
        """
        格式化任务元数据列表用于系统提示词。
        """
        if not jobs:
            return "(No active legacy JOB.md tasks. Use agent_task action=create for new scheduled work.)"

        lines = []
        for job in jobs:
            status_emoji = {
                "pending": "⏳",
                "in_progress": "🔄",
                "completed": "✅",
                "cancelled": "❌",
            }.get(job["status"], "❓")

            schedule_label = "recurring (重复)" if job["schedule"] == "recurring" else "once (一次性)"
            desc_line = f"- {status_emoji} **{job['id']}**: {job['name']} [{schedule_label}] - {job['description']}"
            if job.get("last_run"):
                desc_line += f" (上次执行: {job['last_run']})"
            lines.append(desc_line)
            lines.append(f"  -> Read `{job['path']}` for full details")

        return "\n".join(lines)

    def modify_request(self, request: ModelRequest[ContextT]) -> ModelRequest[ContextT]:
        """
        将任务文档注入模型请求的系统消息中。
        """
        jobs_metadata = cast(JobsState, request.state).get("jobs_metadata", [])  # noqa

        # 仅注入真正活跃的任务，避免把已完成任务继续塞进心跳上下文。
        active_jobs = filter_active_jobs(jobs_metadata)

        jobs_list = self._format_jobs_list(active_jobs)
        jobs_location = self.sources[0] if self.sources else ""

        jobs_section = self.system_prompt_template.format(
            jobs_location=jobs_location,
            jobs_list=jobs_list,
        )

        new_system_message = append_to_system_message(request.system_message, jobs_section)

        return request.override(system_message=new_system_message)

    async def abefore_agent(  # noqa
        self, state: JobsState, runtime: Runtime[ContextT], config: RunnableConfig | None = None
    ) -> dict[str, Any] | None:
        """
        在 Agent 执行前异步加载任务元数据。
        """
        return {"jobs_metadata": await load_jobs_metadata(self.sources)}

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
    ) -> ModelResponse[ResponseT]:
        """
        在模型调用时注入任务文档。
        """
        modified_request = self.modify_request(request)
        return await handler(modified_request)


__all__ = [
    "ACTIVE_JOB_STATUSES",
    "JobMetadata",
    "JobsMiddleware",
    "filter_active_jobs",
    "load_jobs_metadata",
]
