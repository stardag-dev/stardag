"""Registration's ``task`` step: insert-if-absent and the identity rule.

Split from ``registration_chunk.py`` (module-size rule). Every registration
item names a completion (``task_id``) with its identity-level columns
(namespace, name, version, output URI); an existing row must agree on all
four (409 ``task_identity_conflict``). A completed task reference
(``RegistrationItem.is_reference``, STA-191) is the one exception: it never
takes part in the comparison, a row it creates is ``identity_provisional``,
and the first real item to meet such a row overwrites its identity
(:func:`settle_provisional`, run in the chunk's task-lock phase). See
design.md, "Registration".
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from stardag_api.models import Task, TaskStatus
from stardag_api.models.base import generate_uuid7
from stardag_api.schemas_v2 import RegistrationItem
from stardag_api.services.errors import BadRequest, Conflict


@dataclass
class TaskRows:
    """What :func:`insert_tasks` found or made, by task id."""

    #: Task ids whose row this chunk inserted.
    created: set[str] = field(default_factory=set)
    task_pk: dict[str, UUID] = field(default_factory=dict)
    task_status: dict[str, TaskStatus] = field(default_factory=dict)
    #: Provisional rows a real item of the chunk overwrites, settled in the
    #: chunk's task-lock phase: task id -> (task pk, the real item).
    to_settle: dict[str, tuple[UUID, RegistrationItem]] = field(default_factory=dict)


def check_references(items: Iterable[RegistrationItem]) -> None:
    """A completed task reference states a done task and nothing about its
    structure: ``observed_complete`` and no upstreams, or 400."""
    for it in items:
        if it.is_reference and (
            not it.observed_complete or it.declared_upstreams != []
        ):
            raise BadRequest(
                "reference_item_invalid",
                "a completed task reference must be observed complete and"
                " declare no upstreams (declared_upstreams = [])",
                task_id=it.task_id,
                instance_hash=it.instance_hash,
            )


async def insert_tasks(
    session: AsyncSession,
    environment_id: UUID,
    items: Sequence[RegistrationItem],
    *,
    now: datetime,
) -> TaskRows:
    """``task`` insert-if-absent by ``task_id``; an existing row must agree
    on every identity-level column.

    A completed task reference (``is_reference``) never takes part in that
    comparison. Per task, the chunk's identity is its real items' (which
    must agree with each other), or, with references only, the first
    reference's, and a row created from it is ``identity_provisional``. A
    real item that meets a provisional row overwrites the identity and
    clears the flag (:func:`settle_provisional`) — not here, but in the
    chunk's one task-lock phase, so this step locks no ``task`` row: the
    rows to settle are returned in ``TaskRows.to_settle``.
    """
    firsts: dict[str, RegistrationItem] = {}
    for it in items:
        seen = firsts.get(it.task_id)
        if seen is None or (seen.is_reference and not it.is_reference):
            firsts[it.task_id] = it
        elif not it.is_reference and _identity(seen) != _identity(it):
            raise _identity_conflict(it.task_id, _identity(seen), _identity(it))
    created = (
        await session.scalars(
            pg_insert(Task)
            .values(
                [
                    {
                        "id": generate_uuid7(),
                        "environment_id": environment_id,
                        "task_id": it.task_id,
                        "task_namespace": it.task_namespace,
                        "task_name": it.task_name,
                        "version": it.version,
                        "output_uri": it.output_uri,
                        "identity_provisional": it.is_reference,
                        "status": TaskStatus.PENDING,
                        "status_at": now,
                        "created_at": now,
                    }
                    for it in firsts.values()
                ]
            )
            .on_conflict_do_nothing(constraint="uq_task_environment_task_id")
            .returning(Task.task_id)
        )
    ).all()
    out = TaskRows(created=set(created))
    rows = await session.execute(
        select(
            Task.task_id,
            Task.id,
            Task.status,
            Task.task_namespace,
            Task.task_name,
            Task.version,
            Task.output_uri,
            Task.identity_provisional,
        )
        .where(Task.environment_id == environment_id, Task.task_id.in_(firsts))
        .order_by(Task.task_id)
    )
    for task_id, pk, status, namespace, name, version, output_uri, prov in rows:
        out.task_pk[task_id] = pk
        out.task_status[task_id] = status
        item = firsts[task_id]
        if item.is_reference or task_id in out.created:
            continue
        recorded = (namespace, name, version, output_uri)
        if prov:
            out.to_settle[task_id] = (pk, item)
        elif recorded != _identity(item):
            raise _identity_conflict(task_id, recorded, _identity(item))
    return out


async def settle_provisional(
    session: AsyncSession, task_id: str, task_pk: UUID, item: RegistrationItem
) -> None:
    """A real item met a row a reference created: write the item's identity
    and clear ``identity_provisional``.

    Guarded on the flag, so of two real chunks racing over one provisional
    row exactly one writes: the other's ``UPDATE`` waits on the row lock,
    re-evaluates the guard against the committed row, matches nothing, and
    the identity it then reads is compared as for any recorded row (409
    ``task_identity_conflict`` if the winner was another class). The
    ``UPDATE`` takes ``FOR NO KEY UPDATE`` on the task row (no key column
    changes), which an insert's ``FOR KEY SHARE`` does not wait for. It runs
    in ``registration_chunk._apply_observations``' loop, so a chunk's task-row locks — these and
    the observations' — are taken in one ``task_id``-ordered phase.
    """
    written = (
        await session.execute(
            update(Task)
            .where(Task.id == task_pk, Task.identity_provisional)
            .values(
                task_namespace=item.task_namespace,
                task_name=item.task_name,
                version=item.version,
                output_uri=item.output_uri,
                identity_provisional=False,
            )
            .returning(Task.id)
            .execution_options(synchronize_session=False)
        )
    ).one_or_none()
    if written is not None:
        return
    row = (
        await session.execute(
            select(
                Task.task_namespace, Task.task_name, Task.version, Task.output_uri
            ).where(Task.id == task_pk)
        )
    ).one()
    recorded = (row[0], row[1], row[2], row[3])
    if recorded != _identity(item):
        raise _identity_conflict(task_id, recorded, _identity(item))


def _identity(it: RegistrationItem) -> tuple[str, str, str | None, str | None]:
    return (it.task_namespace, it.task_name, it.version, it.output_uri)


_IDENTITY_FIELDS = ("task_namespace", "task_name", "version", "output_uri")


def _identity_conflict(
    task_id: str, recorded: tuple[Any, ...], sent: tuple[Any, ...]
) -> Conflict:
    fields = [f for f, a, b in zip(_IDENTITY_FIELDS, recorded, sent) if a != b]
    return Conflict(
        "task_identity_conflict",
        f"task {task_id} is recorded with another {', '.join(fields)}",
        task_id=task_id,
        fields=fields,
    )
