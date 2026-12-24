"""
Scheduler 声明、catalog、execution state 与协程执行预算语义测试。
"""

import asyncio
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from app.application.scheduling import (
    JobCatalog,
    JobExecutionState,
    JobOverlapPolicy,
    JobRecoveryPolicy,
    JobSpec,
)
from app.scheduler import execution as scheduler_execution
from app.scheduler.facade import Scheduler
from app.scheduler.registry import ExecutionRegistry


def test_job_spec_exports_complete_legacy_state() -> None:
    """
    每个声明必须显式暴露 owner、overlap、timeout、manual 和 recovery。
    """
    state = JobSpec(
        "outbox",
        "恢复副作用",
        MagicMock(),
        "outbox",
        timeout_seconds=30,
        recovery=JobRecoveryPolicy.DURABLE_QUEUE,
    ).to_runtime_state()

    assert state["owner"] == "outbox"
    assert state["overlap"] == JobOverlapPolicy.SKIP.value
    assert state["timeout_seconds"] == 30
    assert state["manual"] is False
    assert state["recovery"] == JobRecoveryPolicy.DURABLE_QUEUE.value


def test_job_catalog_rejects_duplicate_ids() -> None:
    """
    重复 job ID 在 APScheduler 注册前即失败。
    """
    spec = JobSpec("same", "相同", MagicMock(), "test")

    with pytest.raises(ValueError, match="不得重复"):
        JobCatalog([spec, spec])


def test_execution_state_skips_overlap_and_records_terminal_state() -> None:
    """
    统一 execution state 保持旧的跳过重入并记录失败终态。
    """
    state = JobSpec("job", "任务", MagicMock(), "test").to_runtime_state()

    assert JobExecutionState.begin(state, "start") is True
    assert JobExecutionState.begin(state, "second") is False
    JobExecutionState.finish(state, "finish", "failed")

    assert state["running"] is False
    assert state["last_started_at"] == "start"
    assert state["last_finished_at"] == "finish"
    assert state["last_error"] == "failed"


@pytest.mark.asyncio
async def test_execution_state_cancels_coroutine_after_timeout() -> None:
    """
    声明的 timeout 必须取消协程并向 Facade 抛出超时。
    """
    cancelled = asyncio.Event()

    async def wait_forever() -> None:
        """
        模拟只能由取消信号结束的协程任务。
        """
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with pytest.raises(asyncio.TimeoutError):
        await JobExecutionState.await_result(wait_forever(), timeout_seconds=0.01)

    assert cancelled.is_set()


def test_manual_job_declares_restart_policy() -> None:
    """
    只允许人工触发的任务必须显式声明重启后不自动补跑。
    """
    state = JobSpec(
        "manual",
        "人工任务",
        MagicMock(),
        "runtime",
        manual=True,
        recovery=JobRecoveryPolicy.MANUAL_ONLY,
    ).to_runtime_state()

    assert state["manual"] is True
    assert state["recovery"] == JobRecoveryPolicy.MANUAL_ONLY.value


async def _coro_job() -> None:
    """
    协程任务样本，只提供可内省的异步签名。
    """
    return None


def _resolved_timeout(spec: JobSpec, default_seconds: int) -> Any:
    """
    用最小 Scheduler owner 走一遍预算补齐路径，返回运行状态里的最终超时值。

    :param spec: 待解析的任务声明
    :param default_seconds: 模拟的全局协程默认预算
    :return: 补齐后的 `timeout_seconds`
    """
    scheduler = object.__new__(Scheduler)
    scheduler._lock = threading.RLock()
    scheduler._registry = ExecutionRegistry(scheduler._lock)
    state = spec.to_runtime_state()
    with patch.object(
        scheduler_execution,
        "get_runtime_setting",
        return_value=default_seconds,
    ):
        scheduler._assign_job_generation(spec.job_id, state)
    return state["timeout_seconds"]


def test_declared_zero_timeout_keeps_job_unlimited() -> None:
    """
    显式声明 0 秒的协程任务不得继承全局预算：托管消费者取消不掉，套上总时长上限只会
    把正常长轮次记成超时失败。
    """
    spec = JobSpec(
        "queue",
        "队列恢复",
        _coro_job,
        "subscription",
        timeout_seconds=0,
        recovery=JobRecoveryPolicy.DURABLE_QUEUE,
    )

    assert _resolved_timeout(spec, default_seconds=3600) is None


def test_undeclared_coroutine_timeout_inherits_global_default() -> None:
    """
    未声明预算的协程任务继承全局默认，同步任务保持不限时。
    """
    assert _resolved_timeout(
        JobSpec("coro", "协程任务", _coro_job, "runtime"),
        default_seconds=120,
    ) == 120
    assert _resolved_timeout(
        JobSpec("sync", "同步任务", MagicMock(), "runtime"),
        default_seconds=120,
    ) is None


def test_positive_declared_timeout_wins_over_global_default() -> None:
    """
    正数声明是本次执行的总时长上限，不被全局默认覆盖。
    """
    assert _resolved_timeout(
        JobSpec("bounded", "有界任务", _coro_job, "runtime", timeout_seconds=30),
        default_seconds=3600,
    ) == 30


def test_timeout_error_keeps_descriptive_message() -> None:
    """
    `asyncio` 超时异常的文本为空，日志、系统通知和事件都必须带上可读的超时说明。
    """
    job = {"name": "恢复订阅搜索队列", "timeout_seconds": 3600}
    helper = MagicMock()
    with (
        patch.object(scheduler_execution.logger, "error") as error_log,
        patch.object(scheduler_execution, "_message_helper_factory", new=lambda: helper),
        patch.object(scheduler_execution.eventmanager, "send_event") as send_event,
    ):
        Scheduler._handle_job_error(
            job_id="subscribe_search_queue",
            job=job,
            error=asyncio.TimeoutError(),
            detail="任务执行超时（3600 秒）",
        )

    expected = "任务执行超时（3600 秒）"
    assert expected in error_log.call_args.args[0]
    assert helper.put.call_args.kwargs["message"] == expected
    assert send_event.call_args.args[1]["error"] == expected


def test_job_error_falls_back_to_exception_text() -> None:
    """
    未提供说明时沿用异常文本，普通异常的错误链路不变。
    """
    helper = MagicMock()
    with (
        patch.object(scheduler_execution.logger, "error") as error_log,
        patch.object(scheduler_execution, "_message_helper_factory", new=lambda: helper),
        patch.object(scheduler_execution.eventmanager, "send_event"),
    ):
        Scheduler._handle_job_error(
            job_id="job",
            job={"name": "普通任务"},
            error=RuntimeError("站点无响应"),
        )

    assert "站点无响应" in error_log.call_args.args[0]
    assert helper.put.call_args.kwargs["message"] == "站点无响应"


def test_job_removal_is_noop_after_scheduler_reset() -> None:
    """
    关停时定时器先于插件重置，插件 stop_service 中的任务清理不应抛出未初始化错误。
    """
    from app.application import scheduling

    previous = scheduling.register_scheduler_class(None)
    try:
        scheduling.remove_plugin_job("DemoPlugin")
        scheduling.remove_plugin_once_job("DemoPlugin", "once")
        with pytest.raises(RuntimeError, match="调度器服务未初始化"):
            scheduling.list_scheduler_jobs()
    finally:
        scheduling.register_scheduler_class(previous)


def test_schedule_dates_and_cron_follow_server_timezone() -> None:
    """
    本地单次任务与显式 UTC 时间应一致，五段表达式按服务器时区推进。
    """
    from datetime import datetime

    from app.runtime.scheduling import TimerUtils

    tz = "Asia/Shanghai"
    now = datetime(2026, 1, 1, 9, 0)
    expected = datetime.fromisoformat("2026-01-02T08:00:00+08:00")
    for kind, value in (("date", "2026-01-02 08:00"), ("date", "2026-01-02T00:00Z"), (" Cron ", "0  8 * * *")):
        assert TimerUtils.get_schedule_next_run_time(kind, value, tz, now) == expected


@pytest.mark.parametrize(("kind", "value", "error"), [
    ("interval", "10", "trigger_type"),
    ("cron", " ", "不能为空"),
    ("cron", "* * *", "五段"),
    ("date", "not-a-time", "ISO"),
    ("date", "2001-01-01", "晚于当前时间"),
])
def test_schedule_rejects_invalid_or_expired_input(kind, value, error) -> None:
    """
    无效配置及禁止回填的过去时间不能注册到调度器。
    """
    from app.runtime.scheduling import TimerUtils

    with pytest.raises(ValueError, match=error):
        TimerUtils.normalize_schedule_trigger(kind, value, "UTC", require_future=True)


def test_schedule_countdown_hides_expired_jobs() -> None:
    """
    调度列表不显示已过期倒计时；未来跨日任务只显示到分钟。
    """
    from datetime import datetime, timedelta, timezone

    from app.runtime.scheduling import TimerUtils

    now = datetime.now(timezone.utc)
    assert TimerUtils.time_difference(None) == ""
    assert TimerUtils.time_difference(now - timedelta(minutes=1)) == ""
    assert TimerUtils.time_difference(now + timedelta(days=1, hours=2, minutes=3, seconds=30)) == "1天2小时3分钟"


def test_cron_weekday_uses_standard_crontab_numbering() -> None:
    """
    标准 crontab 的数字星期以 0/7=周日、1=周一 开头，需在 APScheduler 边界正确换算。

    回归 #8050：原先直接透传给 CronTrigger.from_crontab，导致数字星期整体
    错位一天且标准的 7（周日）被判越界。
    """
    from datetime import datetime

    import pytz

    from app.runtime.scheduling import TimerUtils, _standard_cron_weekday_to_apscheduler

    assert _standard_cron_weekday_to_apscheduler("0 9 * * 1") == "0 9 * * mon"
    assert _standard_cron_weekday_to_apscheduler("0 9 * * 0") == "0 9 * * sun"
    assert _standard_cron_weekday_to_apscheduler("0 9 * * 7") == "0 9 * * sun"
    assert _standard_cron_weekday_to_apscheduler("0 9 * * 1,3") == "0 9 * * mon,wed"
    assert _standard_cron_weekday_to_apscheduler("0 9 * * 1-5") == (
        "0 9 * * mon,tue,wed,thu,fri"
    )
    assert _standard_cron_weekday_to_apscheduler("0 9 * * 0,7") == "0 9 * * sun"
    assert _standard_cron_weekday_to_apscheduler("0 9 * * mon") == "0 9 * * mon"
    assert _standard_cron_weekday_to_apscheduler("0 9 * * *") == "0 9 * * *"
    assert _standard_cron_weekday_to_apscheduler("0 9 * *") == "0 9 * *"

    # normalize 接受标准的 7，且存储/展示仍保留用户填写的标准表达式。
    normalized_type, normalized_value = TimerUtils.normalize_schedule_trigger(
        trigger_type="cron",
        trigger_value="0 9 * * 7",
        timezone_name="Asia/Shanghai",
    )
    assert normalized_type == "cron" and normalized_value == "0 9 * * 7"

    # 以 2026-12-22（周二）12:00 Asia/Shanghai 为基准核对下次触发日。
    tz = pytz.timezone("Asia/Shanghai")
    now = datetime(2026, 12, 22, 12, 0, tzinfo=tz)
    expected = {
        "0 9 * * 1": "2026-12-28 Monday",
        "0 9 * * 0": "2026-12-27 Sunday",
        "0 9 * * 7": "2026-12-27 Sunday",
        "0 9 * * 1,3": "2026-12-23 Wednesday",
        "0 9 * * 1-5": "2026-12-23 Wednesday",
        "0 9 * * 0-6": "2026-12-23 Wednesday",
        "0 9 * * mon": "2026-12-28 Monday",
    }
    for expression, wanted in expected.items():
        next_run = TimerUtils.get_schedule_next_run_time(
            trigger_type="cron",
            trigger_value=expression,
            timezone_name="Asia/Shanghai",
            now=now,
        )
        assert next_run.strftime("%Y-%m-%d %A") == wanted, expression
