"""
持久化整理任务、检查点与租约的 ORM 模型与会话内数据操作。

会话及事务由调用方管理，本模块不负责提交或回滚。
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any, List, Optional, cast
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    and_,
    column,
    delete,
    exists,
    func,
    or_,
    select,
    table,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlalchemy.sql.elements import ColumnElement

from app.db.base import Base, execute_dml, get_id_column

_TRANSFER_EXECUTION_STEP = table("transferexecutionstep", column("task_id"))
_TRANSFER_HISTORY = table(
    "transferhistory",
    column("id"),
    column("transfer_task_id"),
    column("transfer_settlement_revision"),
)


class TransferPending(Base):
    """
    待整理文件登记。

    整理队列是纯内存的 queue.Queue：进程一旦重启（挂载挂死后的人工重启、版本
    升级、OOM、宿主重启），队列里的任务会连同「这些文件还没整理」这个事实一起
    蒸发。而已经稳定落地的文件不会再产生任何监控事件，也不会有新的补偿扫描起点
    ——结果就是永久漏件，只能靠人工比对补整理。

    准入时保存版本化规划输入和指纹；provider 调用快照与宿主文件计划分别原子推进到
    provider_pending、planned，并记录本阶段的计划冻结时间。重启恢复直接消费检查点，
    避免再次触发 rename 等插件事件。
    所有执行期 mutation 都以稳定任务身份和租约 token 进行 CAS fencing。
    """

    id = get_id_column()
    # 稳定任务标识
    task_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=lambda: uuid4().hex
    )
    # 存储
    storage: Mapped[str] = mapped_column(String, nullable=False)
    # 源文件路径
    src_path: Mapped[str] = mapped_column(String, nullable=False)
    # 登记时间
    created_at: Mapped[Optional[str]] = mapped_column(String)
    # 持久状态
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="accepted")
    # 最后更新时间
    updated_at: Mapped[str] = mapped_column(
        String(40), nullable=False,
        default=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    # 最近一次入队失败原因
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    # 规划输入格式版本
    input_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # 版本化规划输入 JSON
    planning_input: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False
    )
    # 规划输入规范 JSON 的 SHA-256 指纹
    input_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False
    )
    # 完整计划格式版本，尚未规划时为空
    checkpoint_version: Mapped[Optional[int]] = mapped_column(Integer)
    # 完整有序计划 JSON，尚未规划时为空
    checkpoint_payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    # 规划完成时间
    planned_at: Mapped[Optional[str]] = mapped_column(String(40))
    # 当前租约拥有者
    lease_owner: Mapped[Optional[str]] = mapped_column(String(128))
    # 当前租约的唯一防陈旧令牌
    lease_token: Mapped[Optional[str]] = mapped_column(String(64))
    # 当前租约的 UTC 到期时间
    lease_expires_at: Mapped[Optional[str]] = mapped_column(String(40))
    # 最近一次成功 claim 或 heartbeat 的 UTC 时间
    heartbeat_at: Mapped[Optional[str]] = mapped_column(String(40))
    # 真正取得新 token 的累计次数
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 与规划状态正交的执行状态
    execution_state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="not_started"
    )
    # 聚合执行检查点格式版本
    execution_version: Mapped[Optional[int]] = mapped_column(Integer)
    # 可独立重放终态结算的聚合执行结果
    execution_payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    # 聚合执行结果规范 JSON 的 SHA-256 指纹
    execution_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))
    # 每次进入 retry_wait 都递增的调度世代
    retry_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 已持久提交的步骤重试次数
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 下一次允许 claim 的 UTC 时间
    retry_due_at: Mapped[Optional[str]] = mapped_column(String(40))
    # 最近一次终态失败重试请求身份
    retry_requested_by: Mapped[Optional[str]] = mapped_column(String(128))
    # 最近一次终态失败重试请求原因
    retry_reason: Mapped[Optional[str]] = mapped_column(Text)
    # 当前待消费的人工身份修正授权；每个任务最多保存一份
    manual_identity_authorization: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    # 已完成终态结算的单调版本
    settlement_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 失败终态保留的整理历史标识
    terminal_history_id: Mapped[Optional[int]] = mapped_column(Integer)
    # 人工判定的单调审计版本
    manual_review_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    # 最近一次人工判定时间
    reviewed_at: Mapped[Optional[str]] = mapped_column(String(40))
    # 最近一次人工判定操作者
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(128))
    # 最近一次人工判定原因
    review_reason: Mapped[Optional[str]] = mapped_column(Text)
    # 最近一次人工判定结论
    review_decision: Mapped[Optional[str]] = mapped_column(String(32))

    __table_args__ = (
        # 同一个文件重复入队只保留一条，回放时不会重复送入整理链
        Index("ux_transferpending_storage_path", "storage", "src_path", unique=True),
        # 恢复主查询按状态过滤、登记时间与主键稳定排序
        Index(
            "ix_transferpending_state_created",
            "state",
            "created_at",
            "id",
        ),
        # 恢复调度按业务状态和租约到期时间筛选可接管任务
        Index(
            "ix_transferpending_recovery_lease",
            "state",
            "lease_expires_at",
            "created_at",
            "id",
        ),
        Index(
            "ix_transferpending_execution_due",
            "execution_state",
            "retry_due_at",
            "state",
            "created_at",
            "id",
        ),
        UniqueConstraint("task_id", name="uq_transferpending_task_id"),
    )

    @classmethod
    def stage_admit(cls, db: Session, *, task_id: str, storage: str,
                    src_path: str, state: str,
                    now_time: str, input_version: int,
                    planning_input: dict[str, Any],
                    input_fingerprint: str) -> Optional["TransferPending"]:
        """
        在调用方会话中暂存一条持久接纳记录。

        相同存储与路径已存在时返回原记录，确保重复监控事件复用同一个任务标识。

        :param db: 数据库会话
        :param task_id: 任务标识
        :param storage: 存储
        :param src_path: 源文件路径
        :param state: 持久状态
        :param now_time: 当前时间
        :param input_version: 规划输入格式版本
        :param planning_input: 版本化规划输入 JSON
        :param input_fingerprint: 规划输入规范 JSON 指纹
        :return: 接纳记录
        """
        if (
                not task_id
                or not storage
                or not src_path
                or not state
                or not planning_input
                or not input_fingerprint
        ):
            return None
        pending = db.execute(
            select(cls).where(cls.storage == storage, cls.src_path == src_path)
        ).scalars().first()
        if pending:
            return cast("TransferPending", pending)
        pending = cls(
            task_id=task_id,
            storage=storage,
            src_path=src_path,
            state=state,
            created_at=now_time,
            updated_at=now_time,
            input_version=input_version,
            planning_input=planning_input,
            input_fingerprint=input_fingerprint,
        )
        db.add(pending)
        return pending

    @classmethod
    def get_by_identity(cls, db: Session, *, storage: str,
                        src_path: str) -> Optional["TransferPending"]:
        """
        按存储与源路径查询一条持久接纳记录。

        :param db: 数据库会话
        :param storage: 存储
        :param src_path: 源文件路径
        :return: 接纳记录
        """
        if not storage or not src_path:
            return None
        return cast(
            Optional["TransferPending"],
            db.execute(
                select(cls).where(
                    cls.storage == storage,
                    cls.src_path == src_path,
                )
            ).scalars().first(),
        )

    @classmethod
    def get_by_task_id(cls, db: Session, *, task_id: str) -> Optional["TransferPending"]:
        """
        按稳定任务标识查询一条持久登记。

        :param db: 数据库会话
        :param task_id: 稳定任务标识
        :return: 接纳记录
        """
        if not task_id:
            return None
        return cast(
            Optional["TransferPending"],
            db.execute(select(cls).where(cls.task_id == task_id)).scalars().first(),
        )

    @classmethod
    def get_task_id_by_identity(
            cls, db: Session, *, storage: str, src_path: str,
    ) -> Optional[str]:
        """
        仅查询源文件的稳定身份，使显式重做不依赖损坏规划 JSON 的反序列化。
        """
        return cast(Optional[str], db.scalar(select(cls.task_id).where(
            cls.storage == storage, cls.src_path == src_path,
        )))

    @classmethod
    def has_torrent_tasks(cls, db: Session, *, download_hash: str, downloader: Optional[str]) -> bool:
        """
        从冻结规划输入匹配种子身份，确认是否仍有文件未成功结算。

        成功结算会原子删除登记；因此任何剩余状态都阻止已整理标签，不能仅检查可回放状态。
        未指定实例的旧输入保守匹配同 Hash，查询不要求其余规划字段或检查点可以投影。

        :param db: 调用方拥有的数据库会话
        :param download_hash: 下载任务的 Hash
        :param downloader: 下载器实例名称；None 表示不限实例
        :return: 任意匹配的持久任务存在时为 True
        """
        options = cls.planning_input["options"]
        statement = select(cls.task_id).where(options["download_hash"].as_string() == download_hash)
        if downloader is not None:
            statement = statement.where(or_(
                options["downloader"].as_string() == downloader,
                options["downloader"].as_string().is_(None),
            ))
        return db.scalar(statement.limit(1)) is not None

    @classmethod
    def list_claimable_candidates(
            cls,
            db: Session,
            *,
            states: tuple[str, ...],
            now_time: str,
            limit: int,
            after_cursor: Optional[tuple[str, int]] = None,
    ) -> List[tuple[str, str, int]]:
        """
        按稳定游标列出未租用或租约已过期的候选任务。

        返回候选不等于取得租约；调用方必须继续执行带相同过期条件的 claim CAS，
        并以受影响行数决定竞争结果。

        :param db: 数据库会话
        :param states: 可恢复业务状态
        :param now_time: 当前 UTC 时间
        :param limit: 候选数量上限
        :param after_cursor: 上一页最后一条的规范登记时间与主键
        :return: 任务标识、规范登记时间与主键组成的稳定游标列表
        """
        if not states or not now_time or limit <= 0:
            return []
        cursor_created_at = func.coalesce(cls.created_at, "")
        statement = select(cls.task_id, cursor_created_at, cls.id).where(
            cls.state.in_(states),
            cls.execution_state.in_((
                "not_started",
                "running",
                "retry_wait",
                "settling",
            )),
            or_(
                cls.execution_state != "retry_wait",
                and_(
                    cls.retry_due_at.is_not(None),
                    cls.retry_due_at <= now_time,
                ),
            ),
            or_(
                cls.lease_token.is_(None),
                cls.lease_expires_at.is_(None),
                cls.lease_expires_at <= now_time,
            ),
        )
        if after_cursor is not None:
            after_created_at, after_id = after_cursor
            statement = statement.where(or_(
                cursor_created_at > after_created_at,
                and_(
                    cursor_created_at == after_created_at,
                    cls.id > after_id,
                ),
            ))
        rows = db.execute(
            statement
            .order_by(cursor_created_at.asc(), cls.id.asc())
            .limit(limit)
        ).all()
        return [
            (task_id, created_at or "", int(row_id))
            for task_id, created_at, row_id in rows
        ]

    @classmethod
    def claim_task(
            cls,
            db: Session,
            *,
            task_id: str,
            states: tuple[str, ...],
            owner_id: str,
            lease_token: str,
            now_time: str,
            lease_expires_at: str,
            updated_at: str,
    ) -> int:
        """
        以未租用或租约已过期为条件原子取得任务租约。

        :param db: 数据库会话
        :param task_id: 稳定任务标识
        :param states: 允许 claim 的业务状态
        :param owner_id: 新租约拥有者
        :param lease_token: 新租约唯一令牌
        :param now_time: 当前 UTC 时间
        :param lease_expires_at: 新租约到期时间
        :param updated_at: 与既有业务审计字段一致的宿主本地时间
        :return: 更新的记录数，1 表示赢得竞争
        """
        if not all((
                task_id,
                states,
                owner_id,
                lease_token,
                now_time,
                lease_expires_at,
                updated_at,
        )):
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.state.in_(states),
                cls.execution_state.in_((
                    "not_started",
                    "running",
                    "retry_wait",
                    "settling",
                )),
                or_(
                    cls.execution_state != "retry_wait",
                    and_(
                        cls.retry_due_at.is_not(None),
                        cls.retry_due_at <= now_time,
                    ),
                ),
                or_(
                    cls.lease_token.is_(None),
                    cls.lease_expires_at.is_(None),
                    cls.lease_expires_at <= now_time,
                ),
            )
            .values(
                lease_owner=owner_id,
                lease_token=lease_token,
                lease_expires_at=lease_expires_at,
                heartbeat_at=now_time,
                attempt_count=cls.attempt_count + 1,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def stage_execution_running(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            admission_state: str,
            checkpoint_version: int,
            checkpoint_payload: dict[str, Any],
            now_utc: str,
            updated_at: str,
    ) -> int:
        """
        仅以有效租约和完整冻结计划把任务推进或保持为 running。

        PostgreSQL 的 JSON 类型不支持直接等值比较，计划匹配条件会在该方言下
        临时转换为 JSONB，避免执行 CAS 时触发数据库操作符错误。
        """
        if not all((
                task_id,
                lease_token,
                admission_state,
                checkpoint_version,
                checkpoint_payload,
                now_utc,
                updated_at,
        )):
            return 0
        checkpoint_payload_match = cls._checkpoint_payload_match(
            db,
            checkpoint_payload,
        )
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.state == admission_state,
                cls.state.in_(("planned", "provider_pending")),
                cls.checkpoint_version == checkpoint_version,
                checkpoint_payload_match,
                cls.planned_at.is_not(None),
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_utc,
                cls.execution_state.in_(("not_started", "running", "retry_wait")),
            )
            .values(
                execution_state="running",
                retry_due_at=None,
                last_error=None,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def _checkpoint_payload_match(
            cls,
            db: Session,
            checkpoint_payload: dict[str, Any],
    ) -> ColumnElement[bool]:
        """
        构造跨数据库的冻结计划匹配条件。
        """
        if db.get_bind(mapper=cls).dialect.name == "postgresql":
            return sql_cast(cls.checkpoint_payload, JSONB) == sql_cast(
                checkpoint_payload,
                JSONB,
            )
        return cls.checkpoint_payload == checkpoint_payload

    @classmethod
    def defer_execution(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            error: str,
            retry_due_at: str,
            now_utc: str,
            updated_at: str,
    ) -> int:
        """
        以有效租约进入 retry_wait，并原子释放当前租约。
        """
        if not all((task_id, lease_token, error, retry_due_at, now_utc, updated_at)):
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.state.in_(("planned", "provider_pending")),
                cls.checkpoint_version.is_not(None),
                cls.checkpoint_payload.is_not(None),
                cls.planned_at.is_not(None),
                cls.execution_state == "running",
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_utc,
            )
            .values(
                execution_state="retry_wait",
                retry_generation=cls.retry_generation + 1,
                retry_count=cls.retry_count + 1,
                retry_due_at=retry_due_at,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                heartbeat_at=None,
                last_error=error,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def mark_execution_manual_review(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            error: str,
            now_utc: str,
            updated_at: str,
    ) -> int:
        """
        以有效租约隔离执行结果未知的任务，并释放自动调度租约。
        """
        if not all((task_id, lease_token, error, now_utc, updated_at)):
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.state.in_(("planned", "provider_pending")),
                cls.checkpoint_version.is_not(None),
                cls.checkpoint_payload.is_not(None),
                cls.planned_at.is_not(None),
                cls.execution_state.in_(("not_started", "running", "retry_wait")),
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_utc,
            )
            .values(
                execution_state="manual_review",
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                heartbeat_at=None,
                last_error=error,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def checkpoint_execution(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            execution_version: int,
            execution_payload: dict[str, Any],
            execution_fingerprint: str,
            now_utc: str,
            updated_at: str,
    ) -> int:
        """
        以有效租约保存可重放执行检查点并进入 settling。
        """
        if not all((
                task_id,
                lease_token,
                execution_version,
                execution_payload,
                execution_fingerprint,
                now_utc,
                updated_at,
        )):
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.state.in_(("planned", "provider_pending")),
                cls.checkpoint_version.is_not(None),
                cls.checkpoint_payload.is_not(None),
                cls.planned_at.is_not(None),
                cls.execution_state == "running",
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_utc,
            )
            .values(
                execution_state="settling",
                execution_version=execution_version,
                execution_payload=execution_payload,
                execution_fingerprint=execution_fingerprint,
                retry_due_at=None,
                last_error=None,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def checkpoint_exhausted_failure(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            execution_version: int,
            execution_payload: dict[str, Any],
            execution_fingerprint: str,
            error: str,
            now_utc: str,
            updated_at: str,
    ) -> int:
        """
        以有效 lease 保存预算耗尽失败检查点并保持租约进入 settling。
        """
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.state.in_(("planned", "provider_pending")),
                cls.checkpoint_version.is_not(None),
                cls.checkpoint_payload.is_not(None),
                cls.planned_at.is_not(None),
                cls.execution_state == "running",
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_utc,
            )
            .values(
                execution_state="settling",
                execution_version=execution_version,
                execution_payload=execution_payload,
                execution_fingerprint=execution_fingerprint,
                retry_due_at=None,
                last_error=error,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def request_execution_retry(
            cls,
            db: Session,
            *,
            task_id: str,
            reason: str,
            requested_by: str,
            retry_due_at: str,
            updated_at: str,
    ) -> int:
        """
        仅将无租约 FAILED 任务 CAS 为立即到期的 retry_wait。
        """
        if not all((task_id, reason, requested_by, retry_due_at, updated_at)):
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.execution_state == "failed",
                cls.lease_token.is_(None),
            )
            .values(
                execution_state="retry_wait",
                retry_generation=cls.retry_generation + 1,
                retry_due_at=retry_due_at,
                retry_requested_by=requested_by,
                retry_reason=reason,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def resolve_manual_review(
            cls,
            db: Session,
            *,
            task_id: str,
            decision: str,
            actor: str,
            reason: str,
            retry_due_at: str,
            updated_at: str,
    ) -> int:
        """
        无 lease 地 CAS 提交人工判定审计并交回 retry_wait 调度。
        """
        if decision not in {"not_applied", "applied"}:
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.execution_state == "manual_review",
                cls.lease_token.is_(None),
                cls.lease_owner.is_(None),
            )
            .values(
                execution_state="retry_wait",
                retry_generation=cls.retry_generation + 1,
                retry_due_at=retry_due_at,
                manual_review_revision=cls.manual_review_revision + 1,
                reviewed_at=updated_at,
                reviewed_by=actor,
                review_reason=reason,
                review_decision=decision,
                last_error=(reason if decision == "not_applied" else None),
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def stage_terminal_failure(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            execution_fingerprint: str,
            expected_revision: int,
            history_id: int,
            error: Optional[str],
            now_utc: str,
            updated_at: str,
    ) -> int:
        """
        以执行指纹和结算版本 CAS 保留失败终态及其历史。
        """
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.execution_state == "settling",
                cls.execution_fingerprint == execution_fingerprint,
                cls.settlement_revision == expected_revision,
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_utc,
            )
            .values(
                execution_state="failed",
                settlement_revision=cls.settlement_revision + 1,
                terminal_history_id=history_id,
                manual_identity_authorization=None,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                heartbeat_at=None,
                last_error=error,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def delete_terminal_failure(
            cls,
            db: Session,
            *,
            task_id: str,
            history_id: int,
            settlement_revision: int,
    ) -> int:
        """
        仅删除仍与指定失败历史精确绑定的无租约终态任务。

        历史存在性子查询把用户看到的失败回执纳入同一个 CAS，避免陈旧页面误删
        已重试、已人工判定或已产生新结算版本的任务。

        :param db: 数据库会话
        :param task_id: 稳定任务标识
        :param history_id: 失败终态历史标识
        :param settlement_revision: 失败回执结算版本
        :return: 删除的任务数，1 表示成功取得放弃权
        """
        if not task_id or history_id <= 0 or settlement_revision <= 0:
            return 0
        return execute_dml(
            db,
            delete(cls).where(
                cls.task_id == task_id,
                cls.execution_state == "failed",
                cls.terminal_history_id == history_id,
                cls.settlement_revision == settlement_revision,
                cls.lease_owner.is_(None),
                cls.lease_token.is_(None),
                exists(
                    select(_TRANSFER_HISTORY.c.id).where(
                        _TRANSFER_HISTORY.c.id == history_id,
                        _TRANSFER_HISTORY.c.transfer_task_id == cls.task_id,
                        _TRANSFER_HISTORY.c.transfer_settlement_revision
                        == cls.settlement_revision,
                    )
                ),
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def delete_terminal_success(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            execution_fingerprint: str,
            expected_revision: int,
            now_utc: str,
    ) -> int:
        """
        以执行指纹和结算版本 CAS 删除已成功结算的 pending。
        """
        return execute_dml(
            db,
            delete(cls).where(
                cls.task_id == task_id,
                cls.execution_state == "settling",
                cls.execution_fingerprint == execution_fingerprint,
                cls.settlement_revision == expected_revision,
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_utc,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def record_projection_failure(
            cls,
            db: Session,
            *,
            task_id: str,
            states: tuple[str, ...],
            error: str,
            now_time: str,
            updated_at: str,
    ) -> int:
        """
        在没有有效租约且诊断发生变化时原子记录恢复投影损坏。

        claim 的投影失败会先回滚，因此这里不得重新占用租约。CAS 同时保护
        已被其他 worker 领取的任务，并避免周期恢复反复刷新相同错误。

        :param db: 数据库会话
        :param task_id: 稳定任务标识
        :param states: 可恢复业务状态
        :param error: 可持久化的稳定诊断文本
        :param now_time: 当前 UTC 租约时间
        :param updated_at: 宿主本地业务审计时间
        :return: 更新的记录数，1 表示首次或变化后的诊断被记录
        """
        if not all((task_id, states, error, now_time, updated_at)):
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.state.in_(states),
                or_(
                    cls.lease_token.is_(None),
                    cls.lease_expires_at.is_(None),
                    cls.lease_expires_at <= now_time,
                ),
                cls.last_error.is_distinct_from(error),
            )
            .values(
                last_error=error,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def heartbeat(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            now_time: str,
            lease_expires_at: str,
    ) -> int:
        """
        仅以当前且未过期的 token 原子延长任务租约。

        :param db: 数据库会话
        :param task_id: 稳定任务标识
        :param lease_token: 当前租约令牌
        :param now_time: 当前 UTC 时间
        :param lease_expires_at: 新租约到期时间
        :return: 更新的记录数
        """
        if not all((task_id, lease_token, now_time, lease_expires_at)):
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_time,
            )
            .values(
                lease_expires_at=lease_expires_at,
                heartbeat_at=now_time,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def heartbeat_batch(
            cls,
            db: Session,
            *,
            owner_id: str,
            leases: Sequence[tuple[str, str]],
            now_time: str,
            lease_expires_at: str,
    ) -> set[str]:
        """
        在调用方单个事务内按拥有者与令牌批量续期未过期整理任务租约。

        :param db: 数据库会话
        :param owner_id: 当前整理进程标识
        :param leases: 待续期的 ``(task_id, lease_token)`` 序列
        :param now_time: 当前 UTC 时间
        :param lease_expires_at: 新租约到期时间
        :return: 本次成功续期的任务标识集合
        """
        if not owner_id or not leases or not now_time or not lease_expires_at:
            return set()
        renewed: set[str] = set()
        for task_id, lease_token in leases:
            if not task_id or not lease_token:
                continue
            updated = execute_dml(
                db,
                update(cls)
                .where(
                    cls.task_id == task_id,
                    cls.lease_owner == owner_id,
                    cls.lease_token == lease_token,
                    cls.lease_expires_at.is_not(None),
                    cls.lease_expires_at > now_time,
                )
                .values(
                    lease_expires_at=lease_expires_at,
                    heartbeat_at=now_time,
                ),
                execution_options={"synchronize_session": False},
            )
            if updated:
                renewed.add(task_id)
        return renewed

    @classmethod
    def defer_planning(
            cls, db: Session, *, task_id: str, lease_token: str, error: str,
            retry_due_at: str, now_time: str, updated_at: str, max_retries: int,
    ) -> int:
        """
        只对尚无文件计划和操作证据的接纳任务记录可恢复失败，并原子释放租约。
        """
        return execute_dml(
            db, update(cls).where(
                cls.task_id == task_id, cls.state == "accepted",
                cls.lease_token == lease_token, cls.lease_expires_at > now_time,
                cls.checkpoint_version.is_(None), cls.checkpoint_payload.is_(None), cls.planned_at.is_(None),
                cls.execution_state.in_(("not_started", "retry_wait")),
                cls.execution_version.is_(None), cls.execution_payload.is_(None), cls.execution_fingerprint.is_(None),
                cls.terminal_history_id.is_(None), cls.settlement_revision == 0,
                cls.retry_count < max_retries,
                ~exists(select(_TRANSFER_EXECUTION_STEP.c.task_id).where(_TRANSFER_EXECUTION_STEP.c.task_id == cls.task_id)),
                ~exists(select(_TRANSFER_HISTORY.c.transfer_task_id).where(_TRANSFER_HISTORY.c.transfer_task_id == cls.task_id)),
            ).values(
                execution_state="retry_wait", retry_count=cls.retry_count + 1,
                retry_generation=cls.retry_generation + 1, retry_due_at=retry_due_at,
                lease_owner=None, lease_token=None, lease_expires_at=None, heartbeat_at=None,
                last_error=error, updated_at=updated_at,
            ), execution_options={"synchronize_session": False},
        )

    @classmethod
    def release_claim(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            error: Optional[str],
            now_time: str,
            updated_at: str,
    ) -> int:
        """
        仅以当前且未过期的 token 释放租约并保存本次执行错误。

        :param db: 数据库会话
        :param task_id: 稳定任务标识
        :param lease_token: 当前租约令牌
        :param error: 本次执行错误，成功释放时为空
        :param now_time: 当前 UTC 时间
        :param updated_at: 与既有业务审计字段一致的宿主本地时间
        :return: 更新的记录数
        """
        if not task_id or not lease_token or not now_time or not updated_at:
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_time,
            )
            .values(
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                heartbeat_at=None,
                last_error=error,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def _unstarted_cancel_filters(cls) -> tuple[ColumnElement[bool], ...]:
        """
        返回可安全取消的未开始任务过滤条件。

        仅允许命中尚未产生任何外部步骤、执行检查点、人工复核或历史记录的
        待整理任务，避免静默丢弃已经执行或需要人工判定的状态。

        :return: 可直接传入 SQLAlchemy ``where`` 的过滤条件元组
        """
        return (
            cls.state.in_(("accepted", "provider_pending", "planned")),
            or_(
                cls.execution_state == "not_started",
                and_(
                    cls.state == "accepted",
                    cls.execution_state == "retry_wait",
                    cls.checkpoint_version.is_(None),
                    cls.checkpoint_payload.is_(None),
                    cls.planned_at.is_(None),
                ),
            ),
            cls.execution_version.is_(None),
            cls.execution_payload.is_(None),
            cls.execution_fingerprint.is_(None),
            cls.settlement_revision == 0,
            cls.terminal_history_id.is_(None),
            cls.manual_review_revision == 0,
            ~exists(
                select(_TRANSFER_EXECUTION_STEP.c.task_id).where(
                    _TRANSFER_EXECUTION_STEP.c.task_id == cls.task_id
                )
            ),
            ~exists(
                select(_TRANSFER_HISTORY.c.transfer_task_id).where(
                    _TRANSFER_HISTORY.c.transfer_task_id == cls.task_id
                )
            ),
        )

    @classmethod
    def cancel_unstarted_by_identity(
            cls,
            db: Session,
            *,
            storage: str,
            src_path: str,
            owner_id: Optional[str],
            now_time: str,
    ) -> int:
        """
        删除指定源文件的未开始持久整理任务，避免重启后继续回放已取消任务。

        仅删除无租约、租约已过期或由当前进程持有的未开始任务，不会影响其他
        存活进程正在执行的任务或已进入执行步骤/人工复核的任务。

        :param db: 数据库会话
        :param storage: 源文件存储标识
        :param src_path: 源文件规范路径
        :param owner_id: 当前进程租约拥有者标识，可为空
        :param now_time: 当前 UTC 时间
        :return: 实际删除的记录数
        """
        if not storage or not src_path or not now_time:
            return 0
        lease_filters = [
            cls.lease_token.is_(None),
            cls.lease_expires_at.is_(None),
            cls.lease_expires_at <= now_time,
        ]
        if owner_id:
            lease_filters.append(cls.lease_owner == owner_id)
        return execute_dml(
            db,
            delete(cls).where(
                cls.storage == storage,
                cls.src_path == src_path,
                or_(*lease_filters),
                *cls._unstarted_cancel_filters(),
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def cancel_all_unstarted(
            cls,
            db: Session,
            *,
            owner_id: Optional[str],
            now_time: str,
    ) -> int:
        """
        批量删除所有尚未开始外部副作用的待整理任务。

        同时清理已由当前进程认领但尚未执行的队列项与仍在数据库中等待回放的
        未认领任务；已进入执行步骤、结算或人工复核的任务全部保留。

        :param db: 数据库会话
        :param owner_id: 当前进程租约拥有者标识，可为空
        :param now_time: 当前 UTC 时间
        :return: 实际删除的记录数
        """
        if not now_time:
            return 0
        lease_filters = [
            cls.lease_token.is_(None),
            cls.lease_expires_at.is_(None),
            cls.lease_expires_at <= now_time,
        ]
        if owner_id:
            lease_filters.append(cls.lease_owner == owner_id)
        return execute_dml(
            db,
            delete(cls).where(
                or_(*lease_filters),
                *cls._unstarted_cancel_filters(),
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def count_unclaimed_unstarted(
            cls,
            db: Session,
            *,
            now_time: str,
    ) -> int:
        """
        统计尚未被工作线程认领（或租约已过期）的未开始持久整理任务数。

        用于前端在重启恢复或超大批次整理时展示真实的待恢复数量，避免界面只显示
        已载入内存视图的少量任务。

        :param db: 数据库会话
        :param now_time: 当前 UTC 时间
        :return: 未认领且未开始的持久任务总数
        """
        if not now_time:
            return 0
        count = db.scalar(
            select(func.count(cls.id)).where(
                or_(
                    cls.lease_token.is_(None),
                    cls.lease_expires_at.is_(None),
                    cls.lease_expires_at <= now_time,
                ),
                *cls._unstarted_cancel_filters(),
            )
        )
        return int(count or 0)

    @classmethod
    def abandon_unstarted(
            cls,
            db: Session,
            *,
            task_id: str,
            lease_token: str,
            now_time: str,
    ) -> int:
        """
        仅以当前且未过期的 token 删除确认从未执行的缺失源任务。

        任何执行状态、聚合检查点或步骤证据都意味着外部结果需要由状态机
        判定；即使源文件已经消失，也不能以此推断 move 已经安全完成。

        :param db: 数据库会话
        :param task_id: 稳定任务标识
        :param lease_token: 当前租约令牌
        :param now_time: 当前 UTC 时间
        :return: 删除的记录数
        """
        if not task_id or not lease_token or not now_time:
            return 0
        return execute_dml(
            db,
            delete(cls).where(
                cls.task_id == task_id,
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_time,
                cls.state == "accepted",
                cls.checkpoint_version.is_(None),
                cls.checkpoint_payload.is_(None),
                cls.planned_at.is_(None),
                or_(
                    and_(cls.execution_state == "not_started", cls.retry_generation == 0,
                         cls.retry_count == 0, cls.retry_due_at.is_(None)),
                    and_(cls.execution_state == "retry_wait", cls.retry_generation > 0,
                         cls.retry_count > 0, cls.retry_due_at.is_not(None)),
                ),
                cls.execution_version.is_(None),
                cls.execution_payload.is_(None),
                cls.execution_fingerprint.is_(None),
                cls.settlement_revision == 0,
                cls.terminal_history_id.is_(None),
                ~exists(
                    select(_TRANSFER_EXECUTION_STEP.c.task_id).where(
                        _TRANSFER_EXECUTION_STEP.c.task_id == cls.task_id
                    )
                ),
                ~exists(
                    select(_TRANSFER_HISTORY.c.transfer_task_id).where(
                        _TRANSFER_HISTORY.c.transfer_task_id == cls.task_id
                    )
                ),
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def delete_inactive_for_replacement(
            cls,
            db: Session,
            *,
            task_id: str,
            storage: str,
            src_path: str,
            now_time: str,
    ) -> int:
        """
        仅为显式重做删除无有效租约且无真实历史绑定的旧任务。

        旧规划或执行状态可能损坏，放弃权只由稳定身份、当前租约和实际历史决定；
        悬空历史标识不能永久阻挡重做。步骤由调用方在同一事务中清理。
        """
        if not all((task_id, storage, src_path, now_time)):
            return 0
        return execute_dml(
            db,
            delete(cls).where(
                cls.task_id == task_id,
                cls.storage == storage,
                cls.src_path == src_path,
                or_(
                    cls.lease_token.is_(None),
                    cls.lease_expires_at.is_(None),
                    cls.lease_expires_at <= now_time,
                ),
                ~exists(
                    select(_TRANSFER_HISTORY.c.id).where(
                        or_(
                            _TRANSFER_HISTORY.c.transfer_task_id == cls.task_id,
                            _TRANSFER_HISTORY.c.id == cls.terminal_history_id,
                        )
                    )
                ),
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def checkpoint_plan(cls, db: Session, *, task_id: str,
                        input_fingerprint: str, checkpoint_version: int,
                        checkpoint_payload: dict[str, Any],
                        source_states: tuple[str, ...], target_state: str,
                        lease_token: str, now_time: str,
                        updated_at: str) -> int:
        """
        以输入指纹为 CAS 条件原子保存检查点并推进到本阶段可执行状态。

        provider 调用快照也属于冻结计划，必须同事务写入 planned_at 才能准备执行；
        后续回退到宿主计划时，以新的检查点提交时间刷新该字段。

        :param db: 数据库会话
        :param task_id: 稳定任务标识
        :param input_fingerprint: 规划输入规范 JSON 指纹
        :param checkpoint_version: 检查点格式版本
        :param checkpoint_payload: 完整有序计划 JSON
        :param source_states: 允许推进检查点的起始状态
        :param target_state: 检查点提交后的目标状态
        :param lease_token: 当前且未过期的租约令牌
        :param now_time: 用于租约 fencing 的当前 UTC 时间
        :param updated_at: 与既有业务审计字段一致的宿主本地时间
        :return: 更新的记录数
        """
        if (
                not task_id
                or not input_fingerprint
                or not checkpoint_payload
                or not source_states
                or not target_state
                or not lease_token
                or not updated_at
        ):
            return 0
        values: dict[str, Any] = {
            "state": target_state,
            "checkpoint_version": checkpoint_version,
            "checkpoint_payload": checkpoint_payload,
            "last_error": None,
            "updated_at": updated_at,
        }
        if target_state in ("planned", "provider_pending"):
            values["planned_at"] = updated_at
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.state.in_(source_states),
                cls.input_fingerprint == input_fingerprint,
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_time,
            )
            .values(**values),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def isolate_unhandled_failure(
            cls, db: Session, *, task_id: str, lease_token: str,
            error: str, now_utc: str, updated_at: str,
    ) -> int:
        """
        以当前租约收口未记账异常；已释放租约的重试和复核不得重复计数。
        """
        return execute_dml(
            db,
            update(cls).where(
                cls.task_id == task_id,
                cls.state.in_(("accepted", "planned", "provider_pending")),
                cls.execution_state.in_(("not_started", "running", "retry_wait")),
                cls.execution_payload.is_(None),
                cls.terminal_history_id.is_(None),
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_utc,
            ).values(
                execution_state="manual_review",
                retry_count=cls.retry_count + 1,
                retry_due_at=None,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                heartbeat_at=None,
                last_error=error,
                updated_at=updated_at,
            ),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def record_planning_failure(cls, db: Session, *, task_id: str,
                                lease_token: str, error: str,
                                now_time: str, updated_at: str) -> int:
        """
        为接纳态或 provider 待执行任务记录规划失败，不改变其恢复状态。

        :param db: 数据库会话
        :param task_id: 稳定任务标识
        :param lease_token: 当前且未过期的租约令牌
        :param error: 失败原因
        :param now_time: 用于租约 fencing 的当前 UTC 时间
        :param updated_at: 与既有业务审计字段一致的宿主本地时间
        :return: 更新的记录数
        """
        if not task_id or not lease_token or not now_time or not updated_at:
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.state.in_(("accepted", "provider_pending")),
                cls.lease_token == lease_token,
                cls.lease_expires_at.is_not(None),
                cls.lease_expires_at > now_time,
            )
            .values(last_error=error, updated_at=updated_at),
            execution_options={"synchronize_session": False},
        )

    @classmethod
    def record_enqueue_failure(cls, db: Session, *, task_id: str,
                               error: str, now_time: str) -> int:
        """
        在调用方会话中记录任务最近一次入队失败。

        :param db: 数据库会话
        :param task_id: 任务标识
        :param error: 失败原因
        :param now_time: 当前时间
        :return: 更新的记录数
        """
        if not task_id:
            return 0
        return execute_dml(
            db,
            update(cls)
            .where(
                cls.task_id == task_id,
                cls.lease_token.is_(None),
            )
            .values(last_error=error, updated_at=now_time),
            execution_options={"synchronize_session": "fetch"},
        )
