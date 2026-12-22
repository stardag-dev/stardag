"""Discovery and registration: the one static-phase path of every driver.

Every driver — the resident engines, the reactive bootstrap, a tick's
discovery job or rollover, and a worker's yield — does the same two things
(design.md, "Registration"):

1. **Walk** the DAG from some roots under its scope (:func:`walk_aio`). The
   walk stops at complete tasks and never evaluates their ``requires()``;
   it tracks instances by task id (:class:`SeenInstances`, raising
   :class:`~stardag.exceptions.InstanceConflictError` on two constructions
   of one task id) and checks each distinct instance's serialization is a
   fixed point (:func:`check_serialization_stability`), both before
   anything is sent. Completion checks run concurrently; the order is
   rebuilt afterwards by a sequential post-order pass, so nothing depends
   on which check answered first.
2. **Register** the walk as :class:`RegistrationItem` s: roots first via
   ``POST /builds/{id}/plans`` (unexpanded), then the post-order in chunks
   of at most 1000 via ``POST /plans/{id}/members``, then ``/seal``
   (:func:`register_plan_aio`); or, for a yield into the sealed plan,
   ``/yield`` batches of at most 1000 (:func:`yield_batches`).

An item states what the driver saw: ``declared_upstreams`` (instance
hashes) for an expanded task, ``None`` for a pruned one;
``observed_complete`` and ``observed_at`` for its target. The registry
follows the world from those observations — marks a task COMPLETED, or
withdraws a completion whose target vanished.
"""

from __future__ import annotations

import asyncio
import logging
import typing
from collections.abc import Callable, Collection, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from uuid import UUID

import uuid6

from stardag._core.base_task import BaseTask, TaskStruct, flatten_task_struct
from stardag._core.completed_reference import is_reference
from stardag._core.task_ref import resolve_refs_aio
from stardag._core.instance import (
    SeenInstances,
    check_serialization_stability,
    extend_path,
)
from stardag.exceptions import (
    APIError,
    ExternalTaskIncompleteError,
    ReferenceBlockedError,
    ReferenceIncompleteError,
    ReferenceYieldedError,
    StardagError,
)
from stardag.registry import PlanInfo, RegistrationItem, RegistryABC
from stardag.target._freshness import begin_observation

logger = logging.getLogger(__name__)

#: The registry's per-chunk cap (``POST /plans/{id}/members``, ``/yield``).
MAX_CHUNK_ITEMS = 1000

#: Completion checks in flight during a walk. Bounded by the *target
#: backend's* tolerance, not the registry's: measured against a Modal volume
#: from a laptop, 16 finished a 64-task layer in ~26 s and 50 failed with
#: ResourceExhaustedError.
DEFAULT_MAX_CONCURRENT_DISCOVER = 16

#: Refusals of a retry that mean "nothing to reset": the task completed, or
#: another execution holds a live claim on it.
_RETRY_NOOP_CODES = frozenset({"task_already_completed", "task_already_running"})


class RequiresError(StardagError):
    """A task's ``requires()`` raised during a walk: a property of the code
    under this scope (the cause is chained), not an outage."""

    def __init__(self, task: BaseTask, cause: BaseException) -> None:
        super().__init__(
            f"{task.get_name()} {task.id}: requires() raised "
            f"{type(cause).__name__}: {cause}"
        )
        self.task_id = str(task.id)


def new_id() -> UUID:
    """A client-minted, time-ordered id (plans, executions, deployments,
    builds, yield batches)."""
    return UUID(str(uuid6.uuid7()))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _output_uri(task: BaseTask) -> str | None:
    """The task's target URI, best-effort (a URI is constructed, nothing is
    checked)."""
    target_method = getattr(task, "target", None)
    try:
        target = target_method() if callable(target_method) else None
    except Exception as e:
        logger.debug(f"Could not resolve the target of task {task.id}: {e}")
        return None
    uri = getattr(target, "uri", None)
    return uri if isinstance(uri, str) else None


def registration_item(
    task: BaseTask,
    *,
    declared_upstreams: Sequence[BaseTask] | None,
    observed_complete: bool,
    observed_at: datetime,
) -> RegistrationItem:
    """The registration item of one task object (one instance).

    A completed task reference is always sent as a complete leaf
    (``declared_upstreams=[]``, ``observed_complete=True``) flagged
    ``is_reference``, whatever the caller passed: the registry refuses a
    reference item in any other shape, and the walk has already refused an
    incomplete one (:class:`~stardag.exceptions.ReferenceIncompleteError`).
    """
    reference = is_reference(task)
    if reference:
        declared_upstreams = []
        observed_complete = True
    return RegistrationItem(
        task_id=str(task.id),
        task_namespace=task.get_namespace(),
        task_name=task.get_name(),
        version=task.version,
        output_uri=_output_uri(task),
        instance_hash=str(task.instance_hash),
        body=task.instance_body(),
        declared_upstreams=None
        if declared_upstreams is None
        else [str(dep.instance_hash) for dep in declared_upstreams],
        observed_complete=observed_complete,
        observed_at=observed_at,
        is_reference=reference,
    )


# -----------------------------------------------------------------------------
# Reference roots
# -----------------------------------------------------------------------------


def static_reference_ids(walk: Walk) -> frozenset[UUID]:
    """The task ids of the completed task references ``walk`` (a build's
    static walk) reached, so registered as members. Reference roots are not
    among them: they are checked and dropped before the walk, never
    registered."""
    return frozenset(t.id for t in walk.order if is_reference(t))


def seen_with_reference_roots(roots: Sequence[BaseTask]) -> SeenInstances:
    """A :class:`~stardag._core.instance.SeenInstances` holding the completed
    task references among ``roots``.

    Reference roots are checked and dropped before the walk (they are never
    sent as roots), so the walk would not see them; a build entry point
    seeds the walk with this instead, so a reference root and another
    construction of its task id -- another reference root, or the real task
    anywhere in the walk -- conflict as any two constructions do.

    Raises:
        InstanceConflictError: Two reference roots name one task id with
            different instances.
    """
    seen = SeenInstances()
    for root in roots:
        if is_reference(root):
            seen.observe(root, extend_path(None, root))
    return seen


def _without_reference_roots(
    roots: Sequence[BaseTask], complete: Sequence[bool]
) -> list[BaseTask]:
    references = [r for r in roots if is_reference(r)]
    incomplete = sorted(
        {r.id: r for r, done in zip(references, complete) if not done}.values()
    )
    if incomplete:
        raise ReferenceIncompleteError(
            [(type(t).__name__, str(t.id)) for t in incomplete]
        )
    return [r for r in roots if not is_reference(r)]


async def drop_reference_roots_aio(
    roots: Sequence[BaseTask],
    *,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT_DISCOVER,
) -> list[BaseTask]:
    """The roots that are not completed task references, after checking
    that every reference among them is complete.

    A reference has nothing to build, and the registry takes a build's
    roots unexpanded while a reference is always sent as an expanded leaf,
    so a reference is never sent as a root: a build entry point checks it
    here and drops it. A build left with no roots has nothing to do.

    Raises:
        ReferenceIncompleteError: A reference among the roots is not
            complete (all of them are named). Nothing has been registered.
    """
    references = [r for r in roots if is_reference(r)]
    if not references:
        return list(roots)
    # A dropped root is never checked again: its answer must be fresh, not a
    # warm cache's (see ``stardag.target._freshness``).
    begin_observation()
    semaphore = asyncio.Semaphore(max(1, max_concurrent))

    async def check(task: BaseTask) -> bool:
        async with semaphore:
            return await task.complete_aio()

    complete = await asyncio.gather(*(check(r) for r in references))
    return _without_reference_roots(roots, complete)


def drop_reference_roots(roots: Sequence[BaseTask]) -> list[BaseTask]:
    """The sync form of :func:`drop_reference_roots_aio`."""
    references = [r for r in roots if is_reference(r)]
    if not references:
        return list(roots)
    begin_observation()
    return _without_reference_roots(roots, [r.complete() for r in references])


# -----------------------------------------------------------------------------
# The walk
# -----------------------------------------------------------------------------


@dataclass
class Walk:
    """What a walk found. ``order`` is post-order (upstreams first), each
    task id once; ``deps`` holds the static upstreams of every task the walk
    expanded (an absent task was pruned at, complete)."""

    roots: list[BaseTask]
    order: list[BaseTask] = field(default_factory=list)
    complete: dict[UUID, bool] = field(default_factory=dict)
    deps: dict[UUID, list[BaseTask]] = field(default_factory=dict)
    observed_at: dict[UUID, datetime] = field(default_factory=dict)
    seen: SeenInstances = field(default_factory=SeenInstances)

    @property
    def incomplete(self) -> list[BaseTask]:
        return [t for t in self.order if not self.complete[t.id]]

    @property
    def previously_completed(self) -> list[BaseTask]:
        return [t for t in self.order if self.complete[t.id]]

    def item(self, task: BaseTask, *, expanded: bool = True) -> RegistrationItem:
        return registration_item(
            task,
            declared_upstreams=self.deps.get(task.id) if expanded else None,
            observed_complete=self.complete[task.id],
            observed_at=self.observed_at[task.id],
        )

    def items(self, tasks: Sequence[BaseTask] | None = None) -> list[RegistrationItem]:
        """Items for ``tasks`` (default: the whole walk), in walk order."""
        return [self.item(t) for t in (self.order if tasks is None else tasks)]

    def root_items(self) -> list[RegistrationItem]:
        """The roots, unexpanded — what ``POST /builds/{id}/plans`` admits."""
        unique = {r.id: r for r in self.roots}
        return [self.item(r, expanded=False) for r in unique.values()]


_Factory = Callable[[], Coroutine[typing.Any, typing.Any, typing.Any]]


def _first_leaf(error: BaseException) -> BaseException:
    inner = getattr(error, "exceptions", None)
    return _first_leaf(inner[0]) if inner else error


async def run_concurrently(factories: Sequence[_Factory]) -> None:
    """Run the factories' coroutines concurrently and wait for all of them;
    a failure surfaces as itself (the first leaf of the group, its own cause
    kept; the group is its context). Factories rather than coroutines, so
    nothing is constructed that a cancellation could leave un-awaited."""
    if not factories:
        return
    try:
        async with asyncio.TaskGroup() as group:
            for factory in factories:
                group.create_task(factory())
    except BaseExceptionGroup as group_error:  # noqa: F821
        raise _first_leaf(group_error)


async def run_bounded(
    factories: Sequence[_Factory], semaphore: asyncio.Semaphore
) -> None:
    """:func:`run_concurrently` with ``semaphore`` held per coroutine."""

    async def one(factory: _Factory) -> None:
        async with semaphore:
            await factory()

    await run_concurrently([partial(one, f) for f in factories])


async def run_bounded_settled(
    factories: Sequence[_Factory],
    semaphore: asyncio.Semaphore,
    *,
    prefer: Callable[[BaseException], bool] | None = None,
) -> None:
    """:func:`run_bounded`, but one coroutine's failure cancels none of the
    others: every one runs to its end, and then the first failure (in
    submission order) is raised.

    For work whose individual units must not be abandoned half-way once
    started -- a tick's claim, spawn and ref record, where cancelling a
    sibling between its claim and its spawn strands that claim until its
    TTL lapses (STA-135)."""

    async def one(factory: _Factory) -> None:
        async with semaphore:
            await factory()

    results = await asyncio.gather(*(one(f) for f in factories), return_exceptions=True)
    failures = [r for r in results if isinstance(r, BaseException)]
    if not failures:
        return
    # The one raised is the first ``prefer`` picks out (the caller decides
    # what matters most to whoever handles it), else the first; the rest
    # are logged.
    raised = next(
        (f for f in failures if prefer is not None and prefer(f)), failures[0]
    )
    for other in failures:
        if other is not raised:
            logger.warning(f"A concurrent action also failed: {other!r}")
    raise raised


async def walk_aio(
    roots: TaskStruct,
    *,
    max_concurrent_discover: int = DEFAULT_MAX_CONCURRENT_DISCOVER,
    register_all: bool = False,
    seen: SeenInstances | None = None,
    prior: Walk | None = None,
    root_path: str | None = None,
    check_stability: bool = True,
    registry: RegistryABC | None = None,
    report_incomplete_leaves: bool = False,
    yielded_by: BaseTask | None = None,
    static_references: Collection[UUID] = frozenset(),
) -> Walk:
    """Walk ``roots``' DAG under the current scope; see the module docstring.

    Args:
        roots: The task objects to start from.
        max_concurrent_discover: Completion checks in flight.
        register_all: Expand complete tasks too (a resident build that wants
            every edge recorded); the default stops at them.
        seen: The instances already seen in this build's discovery, shared
            across walks so a later walk (a yield) detects a conflict with an
            earlier one.
        prior: An earlier walk of this build; its expansion results
            (``requires()``) are reused rather than recomputed. Completion is
            always re-observed.
        root_path: The construction path of the task that reached ``roots``
            (a yielding parent), for conflict messages.
        check_stability: Run the serialization round trip once per distinct
            instance.
        report_incomplete_leaves: Record an incomplete completed task
            reference or a missing external task as not complete instead of
            raising (a dry run that shows the plan); never for a build.
        yielded_by: The task whose yield this walk discovers. A completed
            task reference the walk reaches then raises
            :class:`~stardag.exceptions.ReferenceYieldedError` unless its
            task id is in ``static_references``: references are static
            only. The walk stops at complete tasks, so a reference under a
            complete yielded task is never reached.
        static_references: With ``yielded_by``, the task ids of the
            references the build's static walk registered as members (see
            :func:`static_reference_ids`), which a yield's walk may reach
            again; the walk's shared ``seen`` still refuses a different
            construction of one. Static registration ends before anything
            runs, so the answer does not depend on build order.
        registry: Where a ``TaskRef`` among the roots, or returned by a
            ``requires()``, is hydrated from. Default: the configured
            registry. The walk's ``roots`` are the hydrated tasks: a caller
            holding references reads them from there.

    Raises:
        InstanceConflictError: Two constructions of one task id differ.
        UnstableSerializationError: An instance body is not a fixed point.
        RequiresError: A task's ``requires()`` raised.
        ReferenceIncompleteError: A completed task reference the walk
            reached is not complete (all of them are named). Nothing has
            been registered or run.
        ReferenceYieldedError: With ``yielded_by``, the walk reached a
            completed task reference.

    A completion check that raises (the target backend is unreachable)
    propagates as itself: an outage, not a verdict on the task.
    """
    # Every completion answered below must be at least as fresh as this
    # walk (see ``stardag.target._freshness``).
    begin_observation()
    # References (``Task.ref``) become their hydrated tasks before anything
    # is observed: every driver walks real tasks only. The build entry
    # points hydrate theirs already (with the build's registry); this
    # covers the other walkers, and a reference a ``requires()`` builds.
    root_list = await resolve_refs_aio(flatten_task_struct(roots), registry)
    walk = Walk(roots=root_list, seen=seen if seen is not None else SeenInstances())
    lock = asyncio.Lock()
    visited: set[UUID] = set()
    semaphore = asyncio.Semaphore(max(1, max_concurrent_discover))
    # Every completed task reference the walk checked and found incomplete.
    incomplete_references: list[BaseTask] = []

    async def visit(task: BaseTask, parent_path: str | None) -> None:
        if (
            yielded_by is not None
            and is_reference(task)
            and task.id not in static_references
        ):
            raise ReferenceYieldedError(
                type(yielded_by).__name__, type(task).__name__, str(task.id)
            )
        path = extend_path(parent_path, task)
        async with lock:
            first = walk.seen.observe(task, path)
            if task.id in visited:
                return
            visited.add(task.id)
        if first and check_stability:
            check_serialization_stability(task)
        # Completion is observed afresh on every walk, a prior walk's answer
        # notwithstanding: a target the build saw complete may have been
        # deleted since, and a yield that re-sent the old answer would keep a
        # completion the world no longer has (S28). Structure (``deps``) is
        # reused -- within a scope it is deterministic; completion is not.
        async with semaphore:
            try:
                complete = await task.complete_aio()
            except ExternalTaskIncompleteError:
                if not report_incomplete_leaves:
                    raise
                complete = False
        walk.observed_at[task.id] = _now()
        walk.complete[task.id] = complete
        if is_reference(task):
            # A leaf, never expanded nor run; an incomplete one fails the
            # walk below, once every reference has been checked.
            walk.deps[task.id] = []
            if not complete:
                incomplete_references.append(task)
            return
        if complete and not register_all:
            return
        if prior is not None and task.id in prior.deps:
            deps = prior.deps[task.id]
        else:
            try:
                deps = flatten_task_struct(task.requires())
            except Exception as e:
                raise RequiresError(task, e) from e
            deps = await resolve_refs_aio(deps, registry)
        walk.deps[task.id] = deps
        await run_concurrently([partial(visit, dep, path) for dep in deps])

    await run_concurrently([partial(visit, root, root_path) for root in root_list])
    if incomplete_references and not report_incomplete_leaves:
        raise ReferenceIncompleteError(
            [
                (type(t).__name__, str(t.id))
                for t in sorted(incomplete_references, key=lambda t: str(t.id))
            ]
        )

    emitted: set[UUID] = set()

    def emit(task: BaseTask) -> None:
        if task.id in emitted:
            return
        emitted.add(task.id)
        for dep in walk.deps.get(task.id, ()):
            emit(dep)
        walk.order.append(task)

    for root in root_list:
        emit(root)
    return walk


# -----------------------------------------------------------------------------
# Registration
# -----------------------------------------------------------------------------


def chunks(items: Sequence[RegistrationItem], size: int = MAX_CHUNK_ITEMS):
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


async def _retry_members_aio(
    registry: RegistryABC,
    plan_id: UUID,
    task_ids: Sequence[str],
    semaphore: asyncio.Semaphore,
) -> None:
    """Reset members to PENDING (a re-trigger's retry of what failed before);
    a member that completed, or that someone runs, needs nothing."""

    async def one(task_id: str) -> None:
        try:
            await registry.member_retry_aio(plan_id, task_id)
        except APIError as e:
            if e.code not in _RETRY_NOOP_CODES:
                raise

    await run_bounded([partial(one, t) for t in task_ids], semaphore)


async def register_members_aio(
    registry: RegistryABC,
    plan_id: UUID,
    items: Sequence[RegistrationItem],
    *,
    retry_failed: bool = False,
    chunk_size: int = MAX_CHUNK_ITEMS,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT_DISCOVER,
) -> None:
    """Register ``items`` (post-order) in sequential chunks.

    Sequential, because chunk *n* may hold the upstreams of chunk *n+1*.
    With ``retry_failed``, the not-complete members of a chunk that did not
    consist only of new tasks are reset to PENDING afterwards — a task that
    failed (or was cancelled, skipped, suspended, interrupted) before gets
    another run under this request.
    """
    semaphore = asyncio.Semaphore(max(1, max_concurrent))
    for chunk in chunks(items, chunk_size):
        result = await registry.plan_register_members_aio(plan_id, chunk)
        if retry_failed and result.tasks_created < len(chunk):
            await _retry_members_aio(
                registry,
                plan_id,
                [i.task_id for i in chunk if not i.observed_complete],
                semaphore,
            )


async def register_plan_aio(
    registry: RegistryABC,
    build_id: UUID,
    walk: Walk,
    *,
    deployment_id: UUID,
    settings: typing.Mapping[str, str],
    retry_failed: bool = False,
    chunk_size: int = MAX_CHUNK_ITEMS,
) -> PlanInfo:
    """The static phase: roots first, the walk in chunks, then seal.

    Lookup-or-create by ``(build, scope)``: a build re-triggered under the
    same scope gets its existing plan back and every step is a no-op except
    the observations, which are re-sent (a vanished output is invalidated,
    and with ``retry_failed`` a failed member is reset). A crash at any
    point is recoverable — the roots land first, unexpanded, so any tick
    finds them as discovery jobs.

    Returns the sealed plan.

    Raises:
        APIError: A refusal (``root_instance_conflict``,
            ``instance_conflict``, ``plan_superseded``,
            ``deployment_not_current``, ...).
        ReferenceBlockedError: The walk holds completed task references the
            registry reports blocked (see :func:`raise_on_blocked_references_aio`).
    """
    plan = await registry.plan_create_aio(
        build_id,
        plan_id=new_id(),
        deployment_id=deployment_id,
        settings=settings,
        roots=walk.root_items(),
    )
    await register_members_aio(
        registry,
        plan.id,
        walk.items(),
        retry_failed=retry_failed,
        chunk_size=chunk_size,
    )
    sealed = await registry.plan_seal_aio(plan.id)
    if any(is_reference(t) for t in walk.order):
        await raise_on_blocked_references_aio(registry, build_id)
    return sealed


async def raise_on_blocked_references_aio(
    registry: RegistryABC, build_id: UUID
) -> None:
    """Fail fast on references the registry will not count as complete.

    The registry completes a task from a reference's observation only when
    no real task class registered it, or the build allows it
    (``allow_reference_completion``); otherwise the reference member is
    reported ``blocked`` (``reference_incomplete``) and nothing downstream
    of it can run. Checked once, right after the static phase and before
    any work, from the build's frontier; an older registry serves no
    ``blocked`` list, and nothing is raised.

    Raises:
        ReferenceBlockedError: Naming each blocked reference.
    """
    frontier = await registry.build_get_frontier_aio(build_id)
    blocked = [m for m in frontier.blocked if m.reason == "reference_incomplete"]
    if blocked:
        raise ReferenceBlockedError(
            [(str(m.body.get("__name", "?")), m.task_id) for m in blocked]
        )


# -----------------------------------------------------------------------------
# Yields
# -----------------------------------------------------------------------------


@dataclass(frozen=True)
class YieldBatch:
    """One ``/yield`` request of a yield: ``items`` in post-order, the
    ``yielded`` instance hashes (each one of ``items``) the parent gets a
    dynamic edge to, and whether this request suspends the parent.

    ``yielded`` is empty for a batch of closure only. ``stand_in`` is then
    the hash yielded instead to an older registry, which refuses an empty
    ``yielded`` (see :func:`send_yield_aio`); None otherwise."""

    items: list[RegistrationItem]
    yielded: list[str]
    suspend: bool
    stand_in: str | None = None


def yield_batches(
    walk: Walk,
    children: Sequence[BaseTask],
    *,
    suspend: bool,
    known: Collection[UUID] = (),
    chunk_size: int = MAX_CHUNK_ITEMS,
) -> list[YieldBatch]:
    """Split one yield into ``/yield`` requests.

    The children and their static closure go in post-order (upstreams
    first), cut into chunks of at most ``chunk_size`` items, the registry's
    per-request cap. Usually that is one request. Every chunk goes through
    ``/yield``, never ``/members``: a yield happens while the plan is
    sealed, and a sealed plan takes new structure only through ``/yield``
    (STA-182). Post-order puts every item's upstreams in its own batch or
    an earlier one, which the registry requires of each request. Only the
    last batch carries ``suspend``, and it always holds a child (the last
    one in post-order).

    A batch yields the children it carries. A batch of closure only (one
    child's closure alone spanning a chunk) yields nothing: the registry
    admits its items as closure, with no dynamic edge from the parent. An
    older registry refuses a batch that yields nothing, so such a batch
    also names a ``stand_in``, its last item, which :func:`send_yield_aio`
    yields instead there. That item is in the closure of a child of a later
    batch, so the parent's dynamic edge to it is implied by its edge to
    that child: it gates nothing that was not gated already.

    A yield of nothing is no batch at all: nothing is sent, and the
    generator carries on, as it always has.

    Tasks in ``known`` (already registered into the plan by this driver)
    are not re-sent unless they are children themselves.
    """
    child_ids = {c.id for c in children}
    child_hashes = {str(c.instance_hash) for c in children}
    items = walk.items(
        [t for t in walk.order if t.id in child_ids or t.id not in known]
    )
    batches = []
    for chunk in chunks(items, chunk_size):
        yielded = [i.instance_hash for i in chunk if i.instance_hash in child_hashes]
        batches.append(
            YieldBatch(
                items=chunk,
                yielded=yielded,
                suspend=False,
                stand_in=None if yielded else chunk[-1].instance_hash,
            )
        )
    if batches:
        # The last item in post-order is a child, so the last batch yields;
        # its stand-in covers a caller whose children are not the walk's
        # roots, since a batch that suspends must yield.
        last = batches[-1]
        batches[-1] = YieldBatch(
            items=last.items,
            yielded=last.yielded or [typing.cast(str, last.stand_in)],
            suspend=suspend,
        )
    return batches


def _refuses_empty_yielded(error: APIError) -> bool:
    """An older registry's refusal of a batch that yields nothing: its
    request validation (FastAPI's 422) naming ``yielded`` as too short.
    Nothing of the batch was applied."""
    detail = str(error.detail or "")
    return error.status_code == 422 and "yielded" in detail and "too_short" in detail


async def send_yield_aio(
    registry: RegistryABC,
    batches: Sequence[YieldBatch],
    *,
    plan_id: UUID,
    task_id: str,
    execution_id: UUID,
    deployment_id: UUID,
) -> None:
    """Send a yield's ``/yield`` batches in order (see
    :func:`yield_batches`): a later batch may hold the downstreams of an
    earlier one. Each gets its own client-minted ``batch_id``, so a retry
    after a lost response is replayed rather than refused.

    A closure-only batch is sent yielding nothing. If the registry refuses
    that as an older one does, the batch is sent again yielding its
    ``stand_in``, and so is every later closure-only batch of this yield.
    No registry version is read or required: either registry is served."""
    stand_ins = False

    async def send(batch: YieldBatch, yielded: list[str]) -> None:
        await registry.member_yield_aio(
            plan_id,
            task_id,
            execution_id=execution_id,
            deployment_id=deployment_id,
            batch_id=new_id(),
            items=batch.items,
            yielded=yielded,
            suspend=batch.suspend,
        )

    for batch in batches:
        if batch.yielded or batch.stand_in is None:
            await send(batch, batch.yielded)
            continue
        if not stand_ins:
            try:
                await send(batch, [])
                continue
            except APIError as e:
                if not _refuses_empty_yielded(e):
                    raise
                stand_ins = True
        await send(batch, [batch.stand_in])


def send_yield(
    registry: RegistryABC,
    batches: Sequence[YieldBatch],
    *,
    plan_id: UUID,
    task_id: str,
    execution_id: UUID,
    deployment_id: UUID,
) -> None:
    """The sync form of :func:`send_yield_aio` (a Modal worker's reporter)."""
    stand_ins = False

    def send(batch: YieldBatch, yielded: list[str]) -> None:
        registry.member_yield(
            plan_id,
            task_id,
            execution_id=execution_id,
            deployment_id=deployment_id,
            batch_id=new_id(),
            items=batch.items,
            yielded=yielded,
            suspend=batch.suspend,
        )

    for batch in batches:
        if batch.yielded or batch.stand_in is None:
            send(batch, batch.yielded)
            continue
        if not stand_ins:
            try:
                send(batch, [])
                continue
            except APIError as e:
                if not _refuses_empty_yielded(e):
                    raise
                stand_ins = True
        send(batch, [batch.stand_in])
