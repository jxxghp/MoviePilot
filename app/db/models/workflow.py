"""
工作流定义及执行状态的 ORM 模型与会话内数据操作。

会话及事务由调用方管理，本模块不负责提交或回滚。
"""

from builtins import list as builtin_list
from datetime import datetime
from typing import Any, Optional, Self

from sqlalchemy import JSON, Index, Integer, String, and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.db.base import Base, get_id_column


class Workflow(Base):
    """
    工作流表
    """
    # 工作流记录的数据库主键。
    id = get_id_column()
    # 名称
    name: Mapped[str] = mapped_column(String, index=True, nullable=False)
    # 描述
    description: Mapped[Optional[str]] = mapped_column(String)
    # 定时器
    timer: Mapped[Optional[str]] = mapped_column(String)
    # 触发类型：timer-定时触发 event-事件触发 manual-手动触发
    trigger_type: Mapped[Optional[str]] = mapped_column(String, default='timer')
    # 事件类型（当trigger_type为event时使用）
    event_type: Mapped[Optional[str]] = mapped_column(String)
    # 事件条件（JSON格式，用于过滤事件）
    event_conditions: Mapped[Optional[Any]] = mapped_column(JSON, default=dict)
    # 状态：W-等待 R-运行中 P-暂停 S-成功 F-失败
    state: Mapped[str] = mapped_column(String, nullable=False, index=True, default='W')
    # 可编辑定义的条件写版本；运行状态更新不递增此版本。
    definition_revision: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    # 已执行动作（,分隔）
    current_action: Mapped[Optional[str]] = mapped_column(String)
    # 任务执行结果
    result: Mapped[Optional[str]] = mapped_column(String)
    # 已执行次数
    run_count: Mapped[Optional[int]] = mapped_column(Integer, default=0)
    # 任务列表
    actions: Mapped[Optional[Any]] = mapped_column(JSON, default=builtin_list)
    # 任务流
    flows: Mapped[Optional[Any]] = mapped_column(JSON, default=builtin_list)
    # 执行上下文
    context: Mapped[Optional[Any]] = mapped_column(JSON, default=dict)
    # 执行配置
    execution_config: Mapped[Optional[Any]] = mapped_column(JSON, default=dict)
    # 结构化执行状态
    execution_state: Mapped[Optional[Any]] = mapped_column(JSON, default=dict)
    # 创建时间
    add_time: Mapped[Optional[str]] = mapped_column(String, default=lambda: datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    # 最后执行时间
    last_time: Mapped[Optional[str]] = mapped_column(String)

    __table_args__ = (
        Index('ix_workflow_trigger_type_state', 'trigger_type', 'state'),
    )

    @classmethod
    def get_enabled_workflows(cls, db: Session) -> list[Self]:
        """
        读取全部未暂停的工作流。
        """
        return list(db.execute(select(cls).where(cls.state != 'P')).scalars().all())

    @classmethod
    async def async_get_enabled_workflows(cls, db: AsyncSession) -> list[Self]:
        """
        异步读取全部未暂停的工作流。
        """
        result = await db.execute(select(cls).where(cls.state != 'P'))
        return list(result.scalars().all())

    @classmethod
    def get_timer_triggered_workflows(cls, db: Session) -> list[Self]:
        """
        获取定时触发的工作流
        """
        return list(db.execute(select(cls).where(
            and_(
                or_(
                    cls.trigger_type == 'timer',
                    cls.trigger_type.is_(None)
                ),
                cls.state != 'P'
            )
        )).scalars().all())

    @classmethod
    async def async_get_timer_triggered_workflows(cls, db: AsyncSession) -> list[Self]:
        """
        异步获取定时触发的工作流
        """
        result = await db.execute(select(cls).where(
            and_(
                or_(
                    cls.trigger_type == 'timer',
                    cls.trigger_type.is_(None)
                ),
                cls.state != 'P'
            )
        ))
        return list(result.scalars().all())

    @classmethod
    def get_event_triggered_workflows(cls, db: Session) -> list[Self]:
        """
        获取事件触发的工作流
        """
        return list(db.execute(select(cls).where(
            and_(
                cls.trigger_type == 'event',
                cls.state != 'P'
            )
        )).scalars().all())

    @classmethod
    async def async_get_event_triggered_workflows(cls, db: AsyncSession) -> list[Self]:
        """
        异步获取事件触发的工作流
        """
        result = await db.execute(select(cls).where(
            and_(
                cls.trigger_type == 'event',
                cls.state != 'P'
            )
        ))
        return list(result.scalars().all())

    @classmethod
    def get_by_name(cls, db: Session, name: str) -> Optional[Self]:
        """
        在调用方会话中按名称查询工作流。
        """
        workflow: Optional[Self] = db.execute(select(cls).where(cls.name == name)).scalars().first()
        return workflow

    @classmethod
    async def async_get_by_name(cls, db: AsyncSession, name: str) -> Optional[Self]:
        """
        在调用方异步会话中按名称查询工作流。
        """
        result = await db.execute(select(cls).where(cls.name == name))
        workflow: Optional[Self] = result.scalars().first()
        return workflow

    @classmethod
    def update_state(cls, db: Session, wid: int, state: str) -> bool:
        """
        在调用方事务中暂存指定工作流状态。
        """
        db.execute(update(cls).where(cls.id == wid).values(state=state))
        return True

    @classmethod
    async def async_update_state(cls, db: AsyncSession, wid: int, state: str) -> bool:
        """
        在调用方持有的异步事务中暂存工作流状态。
        """
        await db.execute(update(cls).where(cls.id == wid).values(state=state))
        return True

    @classmethod
    def start(cls, db: Session, wid: int) -> bool:
        """
        在调用方事务中暂存运行中状态。
        """
        db.execute(update(cls).where(cls.id == wid).values(state='R'))
        return True

    @classmethod
    async def async_start(cls, db: AsyncSession, wid: int) -> bool:
        """
        在调用方持有的异步事务中暂存运行中状态。
        """
        await db.execute(update(cls).where(cls.id == wid).values(state='R'))
        return True

    @classmethod
    def fail(cls, db: Session, wid: int, result: str) -> bool:
        """
        暂存未暂停工作流的失败结果和执行时间。
        """
        db.execute(update(cls).where(
            and_(cls.id == wid, cls.state != "P")
        ).values(
            state='F',
            result=result,
            last_time=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        ))
        return True

    @classmethod
    async def async_fail(cls, db: AsyncSession, wid: int, result: str) -> bool:
        """
        在调用方持有的异步事务中暂存失败结果。
        """
        await db.execute(update(cls).where(
            and_(cls.id == wid, cls.state != "P")
        ).values(
            state='F',
            result=result,
            last_time=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        ))
        return True

    @classmethod
    def success(cls, db: Session, wid: int, result: Optional[str] = None) -> bool:
        """
        暂存未暂停工作流的成功结果并递增运行次数。
        """
        db.execute(update(cls).where(
            and_(cls.id == wid, cls.state != "P")
        ).values(
            state='S',
            result=result,
            run_count=cls.run_count + 1,
            last_time=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        ))
        return True

    @classmethod
    async def async_success(cls, db: AsyncSession, wid: int, result: Optional[str] = None) -> bool:
        """
        在调用方持有的异步事务中暂存成功结果。
        """
        await db.execute(update(cls).where(
            and_(cls.id == wid, cls.state != "P")
        ).values(
            state='S',
            result=result,
            run_count=cls.run_count + 1,
            last_time=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        ))
        return True

    @classmethod
    def reset(cls, db: Session, wid: int, reset_count: Optional[bool] = False) -> bool:
        """
        清空执行上下文，可选择同时重置运行次数。
        """
        db.execute(update(cls).where(cls.id == wid).values(
            state='W',
            result=None,
            current_action=None,
            context={},
            execution_state={},
            run_count=0 if reset_count else cls.run_count,
        ))
        return True

    @classmethod
    async def async_reset(cls, db: AsyncSession, wid: int, reset_count: Optional[bool] = False) -> bool:
        """
        在调用方持有的异步事务中暂存执行状态重置。
        """
        await db.execute(update(cls).where(cls.id == wid).values(
            state='W',
            result=None,
            current_action=None,
            context={},
            execution_state={},
            run_count=0 if reset_count else cls.run_count,
        ))
        return True

    @classmethod
    def update_current_action(cls, db: Session, wid: int, action_id: str, context: dict[str, object],
                              execution_state: Optional[dict[str, object]] = None) -> bool:
        """
        去重记录已执行动作并暂存上下文和执行状态。
        """
        workflow = db.execute(select(cls).where(cls.id == wid)).scalars().first()
        current_actions = []
        if workflow and workflow.current_action:
            current_actions = [item for item in workflow.current_action.split(",") if item]
        if action_id and action_id not in current_actions:
            current_actions.append(action_id)
        update_values = {
            "current_action": ",".join(current_actions),
            "context": context
        }
        if execution_state is not None:
            update_values["execution_state"] = execution_state
        db.execute(update(cls).where(cls.id == wid).values(**update_values))
        return True

    @classmethod
    async def async_update_current_action(cls, db: AsyncSession, wid: int, action_id: str, context: dict[str, object],
                                          execution_state: Optional[dict[str, object]] = None) -> bool:
        """
        在调用方持有的异步事务中暂存动作进度。
        """
        # 先获取当前current_action
        result = await db.execute(select(cls.current_action).where(cls.id == wid))
        current_action = result.scalar()
        current_actions = [item for item in (current_action or "").split(",") if item]
        if action_id and action_id not in current_actions:
            current_actions.append(action_id)
        new_current_action = ",".join(current_actions)

        update_values = {
            "current_action": new_current_action,
            "context": context
        }
        if execution_state is not None:
            update_values["execution_state"] = execution_state
        await db.execute(update(cls).where(cls.id == wid).values(**update_values))
        return True
