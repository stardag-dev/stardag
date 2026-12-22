"""``task``: the completion and its global state.

One row per completion hash (``task_id``) per environment. It holds **no
parameters** — those live on ``task_instance`` bodies — only the identity
fields the hash is computed from, the global status, and the claim.
See ``docs/design/registry-v2/design.md``, "Entities".
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from stardag_api.models.base import (
    Base,
    EnvironmentScopedMixin,
    generate_uuid7,
    pg_enum,
)
from stardag_api.models.enums import TaskStatus

if TYPE_CHECKING:
    from stardag_api.models.environment import Environment


class Task(EnvironmentScopedMixin, Base):
    """A completion: "is this output done?" and "who is running it?".

    The claim is **live** when ``status = RUNNING AND claim_expires_at >
    now()``; RUNNING with a past expiry is a **lapsed** claim, which the
    next claiming start takes over. Claim arbitration locks this row with
    ``FOR NO KEY UPDATE`` (not ``FOR UPDATE``), so the ``FOR KEY SHARE``
    that every insert referencing it takes through its foreign key does not
    block on a claim.
    """

    __tablename__ = "task"
    __table_args__ = (
        UniqueConstraint(
            "environment_id", "task_id", name="uq_task_environment_task_id"
        ),
        # Target of every composite FK onto ``task`` (the environment rule).
        UniqueConstraint("environment_id", "id", name="uq_task_environment_id"),
        CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="ck_task_running_has_claim_expiry",
        ),
        # The holder: a claim can only name a plan that holds this task.
        # SET NULL on the pointer column only — a plain SET NULL would null
        # ``environment_id`` and ``id`` too. Both pointer FKs are deferred
        # to commit, for the reason given on ``event``: one build deletion
        # reaches this row through both of them.
        ForeignKeyConstraint(
            ["environment_id", "claim_plan_id", "id"],
            [
                "plan_member.environment_id",
                "plan_member.plan_id",
                "plan_member.task_pk",
            ],
            name="fk_task_claim_plan_member",
            ondelete="SET NULL (claim_plan_id)",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        # The current execution, which must be an execution of this task.
        ForeignKeyConstraint(
            ["environment_id", "id", "execution_id"],
            ["execution.environment_id", "execution.task_pk", "execution.id"],
            name="fk_task_execution",
            ondelete="SET NULL (execution_id)",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        Index("ix_task_environment_status", "environment_id", "status", "status_at"),
        Index("ix_task_environment_name", "environment_id", "task_name"),
        # ``GET /tasks`` (STA-149). ``tag=``: containment (``tags @>
        # ARRAY[...]``).
        Index("ix_task_tags", "tags", postgresql_using="gin"),
        # ``q=``: ``ILIKE '%x%'`` on each of the three columns, OR-ed; one
        # multicolumn trigram index serves all three (a BitmapOr of three
        # scans of it), at one index write per row. Needs ``pg_trgm``, and
        # 3+ characters to help.
        Index(
            "ix_task_search_trgm",
            "task_name",
            "task_namespace",
            "description",
            postgresql_using="gin",
            postgresql_ops={
                "task_name": "gin_trgm_ops",
                "task_namespace": "gin_trgm_ops",
                "description": "gin_trgm_ops",
            },
        ),
        # ``id_prefix=``: ``LIKE 'abc%'``. Under a non-C collation the
        # unique ``(environment_id, task_id)`` index cannot serve it.
        Index(
            "ix_task_environment_task_id_prefix",
            "environment_id",
            "task_id",
            postgresql_ops={"task_id": "text_pattern_ops"},
        ),
        # The listing's order and keyset: ``ORDER BY status_at DESC, id
        # DESC`` with ``(status_at, id) < (...)``, scanned backwards.
        Index("ix_task_environment_status_at", "environment_id", "status_at", "id"),
        Index(
            "ix_task_running_claim_plan",
            "claim_plan_id",
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=generate_uuid7)

    # The completion hash, computed by the SDK over the completion-significant
    # parameters. User-facing, and the key every client addresses a task by.
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)

    # Identity-level: part of the hash, or derived from it. An existing row
    # must agree on all four at registration (409 task_identity_conflict).
    task_namespace: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", server_default=""
    )
    task_name: Mapped[str] = mapped_column(String(255), nullable=False)
    version: Mapped[str | None] = mapped_column(String(64))
    output_uri: Mapped[str | None] = mapped_column(String(2048))
    # The four identity columns above were set by a completed task reference
    # (an instance with ``is_reference``), not by the task's own class: the
    # referenced task was built but never registered in this environment. A
    # reference never conflicts on identity, and the first registration of a
    # real (non-reference) item overwrites the four columns and clears this
    # flag.
    identity_provisional: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    status: Mapped[TaskStatus] = mapped_column(
        pg_enum(TaskStatus, "task_status"),
        nullable=False,
        default=TaskStatus.PENDING,
        server_default=TaskStatus.PENDING.value,
    )
    status_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Timestamp of the completion now on record; an invalidation compares the
    # observation's ``observed_at`` against it.
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str | None] = mapped_column(Text)

    # Expiry of the claim. NOT NULL whenever RUNNING (CHECK above): every
    # execution has a finite expiry, nothing is live forever.
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # The plan holding the claim. Implies the build and, via ``plan_member``,
    # the instance body that is running.
    claim_plan_id: Mapped[UUID | None] = mapped_column(Uuid)

    # Current execution, minted by the client before the claim. Executor
    # details are read from the execution row, never copied here.
    execution_id: Mapped[UUID | None] = mapped_column(Uuid)

    # When the platform last reported a preemption: a restart is due.
    preempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Annotations of the completion (STA-149): mutable, set by ``PATCH
    # /tasks/{task_id}`` only, and outside every hash and every registration
    # payload. ``tags`` is kept normalised (trimmed, deduplicated, sorted).
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default="{}"
    )
    description: Mapped[str | None] = mapped_column(Text)

    environment: Mapped[Environment] = relationship(back_populates="tasks")
