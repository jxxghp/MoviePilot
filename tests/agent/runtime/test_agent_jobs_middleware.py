"""
验证任务中间件的活跃任务过滤、目录排序和损坏文本处理。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from anyio import Path as AsyncPath
from langchain_core.messages import SystemMessage

from app.agent import jobs as job_reader
from app.agent.jobs import _alist_jobs, filter_active_jobs
from app.agent.middleware.jobs import JobsMiddleware


def test_filter_active_jobs_only_keeps_pending_and_in_progress():
    """
    筛选任务时只保留待执行和执行中的任务。
    """
    jobs_metadata = [
        {
            "id": "pending-job",
            "name": "待执行任务",
            "description": "desc",
            "path": "/tmp/pending/JOB.md",
            "schedule": "once",
            "status": "pending",
            "last_run": None,
        },
        {
            "id": "running-job",
            "name": "执行中任务",
            "description": "desc",
            "path": "/tmp/running/JOB.md",
            "schedule": "recurring",
            "status": "in_progress",
            "last_run": "2026-05-10 10:00",
        },
        {
            "id": "completed-recurring-job",
            "name": "已完成循环任务",
            "description": "desc",
            "path": "/tmp/completed/JOB.md",
            "schedule": "recurring",
            "status": "completed",
            "last_run": "2026-05-10 11:00",
        },
        {
            "id": "cancelled-job",
            "name": "已取消任务",
            "description": "desc",
            "path": "/tmp/cancelled/JOB.md",
            "schedule": "once",
            "status": "cancelled",
            "last_run": None,
        },
    ]

    active_job_ids = [job["id"] for job in filter_active_jobs(jobs_metadata)]

    assert active_job_ids == ["pending-job", "running-job"]


def test_alist_jobs_sorts_job_directories_by_name(tmp_path):
    """
    加载任务元数据时按任务目录名稳定排序。
    """
    for job_id in ("z-job", "a-job", "m-job"):
        job_dir = tmp_path / job_id
        job_dir.mkdir()
        (job_dir / "JOB.md").write_text(
            f"""---
name: {job_id}
description: test
schedule: once
status: pending
---
# {job_id}
""",
            encoding="utf-8",
        )

    jobs = anyio.run(_alist_jobs, AsyncPath(str(tmp_path)))

    assert [job["id"] for job in jobs] == ["a-job", "m-job", "z-job"]


def test_alist_jobs_tolerates_invalid_utf8_bytes(tmp_path):
    """
    加载任务元数据时非法 UTF-8 字节不应中断整个 Agent。
    """
    job_dir = tmp_path / "broken-job"
    job_dir.mkdir()
    (job_dir / "JOB.md").write_bytes(
        b"""---
name: broken-job
description: test
schedule: once
status: pending
---
# broken-job
\x90
"""
    )

    jobs = anyio.run(_alist_jobs, AsyncPath(str(tmp_path)))

    assert [job["id"] for job in jobs] == ["broken-job"]


@pytest.mark.asyncio
async def test_legacy_jobs_loader_and_middleware_keep_active_metadata(tmp_path, monkeypatch):
    """
    忽略损坏和过大定义，并把仍可执行的旧任务注入系统消息。
    """
    monkeypatch.setattr(job_reader, "MAX_JOB_FILE_SIZE", 256)
    contents = {
        "active": "---\nname: active\nschedule: unknown\nstatus: unknown\nlast_run: yesterday\n---\n",
        "done": "---\nname: done\nstatus: completed\n---\n",
        "large": "x" * 257,
        "no-frontmatter": "name: unmarked",
        "invalid-yaml": "---\nname: [broken\n---\n",
        "not-a-mapping": "---\n- some list\n---\n",
        "no-name": "---\ndescription: no name\n---\n",
    }
    for job, content in contents.items():
        folder = tmp_path / job
        folder.mkdir()
        (folder / "JOB.md").write_text(content, encoding="utf-8")

    missing = tmp_path / "uncreated"
    middleware = JobsMiddleware(sources=[str(missing), str(tmp_path)])
    state = await middleware.abefore_agent({}, None)
    assert missing.is_dir()
    assert [job["id"] for job in state["jobs_metadata"]] == ["active", "done"]
    assert state["jobs_metadata"][0]["schedule"] == "once"
    assert state["jobs_metadata"][0]["status"] == "pending"

    request = Mock(state=state, system_message=SystemMessage(content="原有系统提示"))
    request.override.side_effect = lambda **changes: SimpleNamespace(**changes)
    handler = AsyncMock()
    await middleware.awrap_model_call(request, handler)
    text = str(handler.await_args.args[0].system_message.content)
    assert "原有系统提示" in text
    assert "**active**" in text and "yesterday" in text
    assert "**done**" not in text
