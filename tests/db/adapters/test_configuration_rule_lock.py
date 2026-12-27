"""
验证规则配置行缺失时的 PostgreSQL 事务级并发锁。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.db.adapters.configuration import SessionSystemConfigurationRepository
from app.schemas.types import SystemConfigKey


def _postgres_sync_session() -> MagicMock:
    """
    构造记录 SQL 的 PostgreSQL 同步 Session 伪件。
    """
    session = MagicMock(spec=Session)
    session.get_bind.return_value.dialect.name = "postgresql"
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute.return_value = result
    return session


def _postgres_async_session() -> AsyncMock:
    """
    构造记录 SQL 的 PostgreSQL 异步 Session 伪件。
    """
    session = AsyncMock(spec=AsyncSession)
    session.get_bind.return_value.dialect.name = "postgresql"
    result = SimpleNamespace(scalar_one_or_none=lambda: None)
    session.execute = AsyncMock(return_value=result)
    return session


def test_sync_rule_reads_acquire_the_same_advisory_lock_before_row_locking() -> None:
    """
    两种规则配置均先获得同一事务锁，缺失行时也串行执行初次写入。
    """
    session = _postgres_sync_session()
    repository = SessionSystemConfigurationRepository(session)

    repository.get_for_update(SystemConfigKey.UserFilterRuleGroups)
    first_lock = session.execute.call_args_list[0]
    repository.get_for_update(SystemConfigKey.CustomFilterRules)
    second_lock = session.execute.call_args_list[2]

    assert "pg_advisory_xact_lock" in str(first_lock.args[0])
    assert "pg_advisory_xact_lock" in str(second_lock.args[0])
    assert first_lock.kwargs == second_lock.kwargs
    assert len(first_lock.args) == 2
    assert len(second_lock.args) == 2
    assert first_lock.args[1] == second_lock.args[1]


@pytest.mark.asyncio
async def test_async_rule_reads_acquire_the_same_advisory_lock_before_row_locking() -> None:
    """
    异步事务也在读取配置行前串行化两个规则键。
    """
    session = _postgres_async_session()
    repository = SessionSystemConfigurationRepository(session)

    await repository.async_get_for_update(SystemConfigKey.UserFilterRuleGroups)
    first_lock = session.execute.await_args_list[0]
    await repository.async_get_for_update(SystemConfigKey.CustomFilterRules)
    second_lock = session.execute.await_args_list[2]

    assert "pg_advisory_xact_lock" in str(first_lock.args[0])
    assert "pg_advisory_xact_lock" in str(second_lock.args[0])
    assert first_lock.kwargs == second_lock.kwargs
    assert len(first_lock.args) == 2
    assert len(second_lock.args) == 2
    assert first_lock.args[1] == second_lock.args[1]
