"""
验证随机均分调度器的边界行为。
"""

from app.runtime.scheduling import TimerUtils


def test_random_even_scheduler_zero_executions_returns_empty():
    """
    执行次数为 0 时返回空列表，不除零崩溃。
    """
    assert TimerUtils.random_even_scheduler(num_executions=0) == []


def test_random_even_scheduler_negative_executions_returns_empty():
    """
    执行次数为负数时同样返回空列表。
    """
    assert TimerUtils.random_even_scheduler(num_executions=-1) == []


def test_random_even_scheduler_returns_requested_count():
    """
    正常执行次数返回对应数量的随机时刻。
    """
    result = TimerUtils.random_even_scheduler(num_executions=3)
    assert len(result) == 3
