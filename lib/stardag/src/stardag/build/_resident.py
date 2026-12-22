"""The resident concurrent engine: ``build_aio``.

One process drives the whole build: it walks the DAG, registers the plan,
and schedules every task whose dependencies are complete, concurrently, on
a :class:`~stardag.build.TaskExecutorABC`. With a registry, every execution
claims (D11) and its reports name that execution; the registry side lives
in :class:`~stardag.build._session.ResidentSession`, shared with the
sequential engine.

Dynamic dependencies: a task that yields incomplete dependencies is
suspended until they are built. In-process, its generator waits and its
claim is kept (renewed; the yield is sent with ``suspend: false``); a
detached execution's container exits, so its yield suspends the task and a
later submission claims it again as a new execution.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import traceback as tb_module
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from uuid import UUID

from stardag import BaseTask, TaskStruct, flatten_task_struct
from stardag._core.completed_reference import refuse_yielded_references
from stardag._core.instance import SeenInstances, extend_path
from stardag._core.task_ref import resolve_refs_aio
from stardag.build._base import (
    discovery_failure_summary,
    raises_discovery_failure,
    references_only_summary,
    BuildContext,
    BuildExitStatus,
    BuildStopped,
    BuildSummary,
    ClaimConfig,
    DetachedHandle,
    ExecutorDetails,
    FailMode,
    OnRegistryFailure,
    TaskCount,
    TaskExecutionError,
    TaskExecutionState,
    TaskExecutorABC,
    current_build_context_var,
    handle_registry_error,
)
from stardag.build._claims import claim_ttl_seconds
from stardag.build._concurrency import (
    ConcurrencyConfig,
    ConcurrencyLimiter,
    build_concurrency_limiter,
)
from stardag.build._registration import (
    Walk,
    drop_reference_roots_aio,
    seen_with_reference_roots,
    static_reference_ids,
    walk_aio,
    yield_batches,
)
from stardag.build._session import (
    ClaimRenewal,
    LimitKeySelector,
    ResidentSession,
    failure_message,
)
from stardag.build._settings import (
    SettingsError,
    resident_settings,
    resolve_settings_aio,
)
from stardag.build._wakeups import drain_wake_candidates
from stardag.exceptions import ExecutionCancelled
from stardag.registry import RegistryABC, registry_provider

logger = logging.getLogger(__name__)

# Minimum spacing between a hybrid build's cross-build drains.
_RESIDENT_DRAIN_INTERVAL_SECONDS = 5.0


class _Skipped(Exception):
    """State marker for a task that never ran because an upstream failed.
    Never raised."""


@dataclass(frozen=True)
class _NotRun:
    """A submission that did not execute the task: the claim found it
    complete (``completed``), could not be won (``error``), or found the
    build no longer RUNNING (``stopped``, the reason)."""

    completed: bool
    error: BaseException | None = None
    stopped: str | None = None


def _error(e: BaseException) -> TaskExecutionError:
    return TaskExecutionError(
        exception=e, traceback="".join(tb_module.format_exception(e))
    )


def _merge(into: Walk, walk: Walk) -> None:
    """Fold ``walk``'s results into the build's cumulative walk (reused as
    ``prior`` by later walks)."""
    into.complete.update(walk.complete)
    into.deps.update(walk.deps)
    into.observed_at.update(walk.observed_at)
    known = {t.id for t in into.order}
    into.order.extend(t for t in walk.order if t.id not in known)


async def build_aio(
    tasks: Sequence[BaseTask] | BaseTask,
    task_executor: TaskExecutorABC | None = None,
    fail_mode: FailMode = FailMode.FAIL_FAST,
    registry: RegistryABC | None = None,
    max_concurrent_discover: int = 50,
    resume_build_id: UUID | None = None,
    register_all: bool = False,
    on_registry_failure: OnRegistryFailure = "raise",
    concurrency_config: ConcurrencyConfig | None = None,
    concurrency_limiter: ConcurrencyLimiter | None = None,
    claim_config: ClaimConfig | None = None,
    settings: Mapping[str, str] | None = None,
    limit_key_selector: LimitKeySelector | None = None,
    description: str | None = None,
    raise_on_failure: bool = True,
    plan_only: bool = False,
    allow_reference_completion: bool = False,
) -> BuildSummary:
    """Build tasks concurrently using hybrid async/thread/process execution.

    Walks the DAG from the roots (stopping at complete tasks), registers the
    plan with the registry — roots first, the rest in post-order, then
    sealed — and runs every task whose dependencies are met on
    ``task_executor``. With a registry every execution claims, so two
    builds (or a build and a reactive one) never run a task twice at once.

    Args:
        tasks: The root task(s).
        task_executor: Where tasks run (default:
            :class:`HybridConcurrentTaskExecutor`). An executor running tasks
            on a deployed Modal app makes the build plan under that app's
            current deployment (D13).
        fail_mode: Stop at the first failure (``FAIL_FAST``) or run
            everything whose dependencies are met (``CONTINUE``).
        registry: Default: the configured registry (none: no plan, no
            claims — the build runs purely locally).
        max_concurrent_discover: Completion checks in flight while walking.
        resume_build_id: Resume this build: its plan for this scope is
            reused, observations re-sent, and failed members reset.
        register_all: Expand complete tasks too, so every edge is recorded.
        on_registry_failure: ``"raise"`` (default) or ``"warn"`` — carry on
            through a registry *outage*; a refusal always raises.
        concurrency_config: Build-local limits (how many tasks run at
            once in this process).
        concurrency_limiter: A pre-built limiter to use instead of
            ``concurrency_config``.
        claim_config: How claims are waited on and renewed.
        settings: Environment variables applied for the build's duration
            (the scope's second half; ``STARDAG_*`` / ``MODAL_*`` refused).
            Omitted on a resume, the build's active plan's settings are
            reused; ``{}`` explicitly means none.
            Two concurrent builds in one process with different settings
            are refused.
        limit_key_selector: The registry concurrency-limit keys a task runs
            under, sent with its claim.
        description: A description for a new build.
        raise_on_failure: In ``FAIL_FAST`` mode, re-raise the failure's
            exception (default). False returns the ``FAILURE`` summary
            instead — build id, failed task, error — after the build has
            stopped at the first failure the same way.
        plan_only: Register the tasks and their whole static closure
            (``register_all`` implied) under the build's scope, and run
            nothing: the build ends ``REGISTERED`` and the summary's status
            is ``BuildExitStatus.REGISTERED``. Needs a registry that
            supports it, and always raises on a registry failure
            (``on_registry_failure`` does not apply); cannot resume. See
            :func:`stardag.register`.
        allow_reference_completion: Let a completed task reference's own
            ``complete()`` complete the task it names even when a real task
            class registered that task and the registry does not hold it
            COMPLETED. By default the registry accepts a reference's check
            only for a task no real class registered, and the build fails
            up front (:class:`~stardag.exceptions.ReferenceBlockedError`).
            Needs a registry that supports references. Stored on a new
            build; a resume keeps the build's own, and True for a build
            created without it raises ``ValueError``.

    Returns:
        BuildSummary with status, task counts and build id. ``STOPPED``
        when the registry stopped the build (an operator cancelled it):
        the engine then stops without writing a build status.
    """
    if plan_only:
        if resume_build_id is not None:
            raise ValueError("plan_only=True cannot resume a build.")
        from stardag.build._plan_only import build_plan_only_aio

        result = await build_plan_only_aio(
            tasks,
            registry=registry,
            task_executor=task_executor,
            settings=settings,
            description=description,
            max_concurrent_discover=max_concurrent_discover,
            allow_reference_completion=allow_reference_completion,
        )
        return result.summary()
    roots = [tasks] if isinstance(tasks, BaseTask) else list(tasks)
    for index, task in enumerate(roots):
        if not isinstance(task, BaseTask):
            raise ValueError(
                f"Invalid task at index {index}: {task} (must be BaseTask)"
            )
    registry = registry if registry is not None else registry_provider.get()
    # Every reference in the DAG becomes its hydrated task before anything
    # is walked, registered or run.
    roots = await resolve_refs_aio(roots, registry)
    try:
        checked_settings = await resolve_settings_aio(
            registry, resume_build_id, settings
        )
    except SettingsError:
        raise
    except Exception as e:
        handle_registry_error(
            e, "Could not read the resumed build's settings", on_registry_failure
        )
        checked_settings = {}
    with resident_settings(checked_settings):
        # A completed task reference is checked, never sent as a root;
        # under the build's settings, as every other completion check.
        given = roots
        try:
            seen = seen_with_reference_roots(roots)
            roots = await drop_reference_roots_aio(
                roots, max_concurrent=max_concurrent_discover
            )
        except Exception as e:
            # A discovery failure, under the same policy as the walk's.
            if raises_discovery_failure(fail_mode, raise_on_failure):
                raise
            return discovery_failure_summary(e)
        if given and not roots:
            return references_only_summary(given)
        engine = _ResidentEngine(
            roots,
            seen=seen,
            task_executor=task_executor or _default_executor(),
            fail_mode=fail_mode,
            session=ResidentSession(
                registry,
                on_registry_failure=on_registry_failure,
                claim_config=claim_config,
                settings=checked_settings,
                limit_key_selector=limit_key_selector,
                allow_reference_completion=allow_reference_completion,
            ),
            max_concurrent_discover=max_concurrent_discover,
            register_all=register_all,
            limiter=build_concurrency_limiter(concurrency_config, concurrency_limiter),
            raise_on_failure=raise_on_failure,
        )
        return await engine.run(
            resume_build_id=resume_build_id, description=description
        )


def _default_executor() -> TaskExecutorABC:
    from stardag.build._concurrent import HybridConcurrentTaskExecutor

    return HybridConcurrentTaskExecutor()


class _ResidentEngine:
    """The state and loop of one ``build_aio`` call."""

    def __init__(
        self,
        roots: list[BaseTask],
        *,
        task_executor: TaskExecutorABC,
        fail_mode: FailMode,
        session: ResidentSession,
        max_concurrent_discover: int,
        register_all: bool,
        limiter: ConcurrencyLimiter,
        raise_on_failure: bool = True,
        seen: SeenInstances | None = None,
    ) -> None:
        self.roots = roots
        # Seeded with the build's completed task reference roots (see
        # ``seen_with_reference_roots``).
        self.seen = seen
        self.executor = task_executor
        self.fail_mode = fail_mode
        self.session = session
        self.max_concurrent_discover = max_concurrent_discover
        self.register_all = register_all
        self.limiter = limiter
        self.count = TaskCount()
        self.states: dict[UUID, TaskExecutionState] = {}
        self.walk: Walk | None = None
        # The references the static walk registered as members: a yield's
        # walk may reach these again (never yield them directly), no other.
        self.static_references: frozenset[UUID] = frozenset()
        self.executing: set[UUID] = set()
        self.pending: dict[UUID, asyncio.Task] = {}
        self.renewals: dict[UUID, ClaimRenewal] = {}
        self.raise_on_failure = raise_on_failure
        # The first failure, and every task failure in order (the build's
        # failure message names the first).
        self.error: BaseException | None = None
        self.failures: list[tuple[BaseTask, BaseException]] = []
        # Why the registry stopped handing out work, once it has.
        self.stopped: str | None = None
        self.fail_fast_triggered = False
        self._last_drain = float("-inf")
        # A drain the throttle deferred, run once its interval is up.
        self._trailing_drain: asyncio.Task | None = None
        self._trailing_drain_started = False
        # A drain was asked for while the trailing one was already asking.
        self._drain_again = False

    # -- discovery ------------------------------------------------------------------

    def _add_walk(self, walk: Walk) -> None:
        for task in walk.order:
            if task.id in self.states:
                continue
            state = TaskExecutionState(
                task=task, static_deps=walk.deps.get(task.id, [])
            )
            if walk.complete[task.id]:
                state.completed = True
                self.count.previously_completed += 1
            self.states[task.id] = state
            self.count.discovered += 1

    async def discover(self) -> None:
        """Walk the roots' DAG. Before anything is sent: an instance conflict
        or an unstable body fails here, with no build created for it."""
        walk = await walk_aio(
            self.roots,
            seen=self.seen,
            max_concurrent_discover=self.max_concurrent_discover,
            # The round trip guards registry rehydration; nothing is
            # registered without a registry.
            check_stability=self.session.enabled,
            register_all=self.register_all,
            registry=self.session.registry,
        )
        self.walk = walk
        self.static_references = static_reference_ids(walk)
        self._add_walk(walk)

    async def discover_dynamic(self, parent: BaseTask, deps: list[BaseTask]) -> list:
        """Walk a yield's dependencies under the build's walk; returns the
        yield's batches (what the registry is told)."""
        assert self.walk is not None
        parent_path = self.walk.seen.path_of(parent.id) or extend_path(None, parent)
        walk = await walk_aio(
            deps,
            max_concurrent_discover=self.max_concurrent_discover,
            check_stability=self.session.enabled,
            seen=self.walk.seen,
            prior=self.walk,
            root_path=parent_path,
            registry=self.session.registry,
            yielded_by=parent,
            static_references=self.static_references,
        )
        known = {t.id for t in self.walk.order}
        _merge(self.walk, walk)
        self._add_walk(walk)
        # ``walk.roots``, not ``deps``: the yielded tasks with any reference
        # hydrated.
        return yield_batches(
            walk,
            walk.roots,
            suspend=self.executor.supports_detached(parent),
            known=known,
        )

    # -- execution ----------------------------------------------------------------

    async def _details(self, task: BaseTask, *, detached: bool) -> ExecutorDetails:
        """What the claiming start records. Best-effort, except that a
        detached claim always names its executor (when the executor can):
        a claim with no executor would be indistinguishable from an
        in-process execution until its spawn reports (STA-90)."""
        try:
            details = await self.executor.get_executor_details(task)
        except Exception:
            logger.debug(f"Executor details failed for {task.id}", exc_info=True)
            details = ExecutorDetails()
        if detached and details.executor is None:
            try:
                name = self.executor.detached_executor_name(task)
            except Exception:
                logger.debug(f"Executor name failed for {task.id}", exc_info=True)
                name = None
            details = replace(details, executor=name)
        return details

    async def submit(
        self, task: BaseTask
    ) -> TaskExecutionError | TaskStruct | _NotRun | None:
        """Take a local slot, then claim (unless this execution already holds
        the claim across an in-process yield), then execute.

        The claim is taken *inside* the slot, immediately before the
        execution starts, so its TTL never runs down while the task queues
        behind ``max_concurrent_tasks`` or a named limit: a claim is only
        ever held by an execution that is starting or running (D11). An
        in-process execution's renewal starts right after its claim.
        """
        state = self.states[task.id]
        detached = self.executor.supports_detached(task)
        async with contextlib.AsyncExitStack() as stack:
            try:
                await stack.enter_async_context(self.limiter.slot(task))
            except Exception as e:
                return _error(e)
            if state.execution_id is None:
                state.waiting_on_claim = True
                try:
                    outcome = await self.session.claim(
                        task,
                        claim_ttl_seconds=(
                            claim_ttl_seconds(task, self.executor)
                            if detached
                            else self.session.claim_config.in_process_ttl_seconds
                        ),
                        executor=await self._details(task, detached=detached),
                    )
                finally:
                    state.waiting_on_claim = False
                if outcome.kind == "completed":
                    return _NotRun(completed=True)
                if outcome.kind == "build_stopped":
                    return _NotRun(completed=False, stopped=outcome.message)
                if outcome.kind != "granted":
                    return _NotRun(completed=False, error=RuntimeError(outcome.message))
                state.execution_id = outcome.execution_id
            if detached:
                return await self._run_detached(task, state)
            renewal = self.renewals.get(task.id)
            if renewal is None:
                renewal = self.session.renewal(task, state.execution_id)
                renewal.start()
                self.renewals[task.id] = renewal
            return await self.executor.submit(task)

    async def _run_detached(
        self, task: BaseTask, state: TaskExecutionState
    ) -> TaskExecutionError | TaskStruct | _NotRun | None:
        assert state.execution_id is not None
        try:
            handle: DetachedHandle = await self.executor.submit_detached(
                task, execution_id=state.execution_id
            )
        except Exception as e:
            return _error(e)
        if not await self.session.start_ref(task, state.execution_id, handle):
            logger.warning(
                f"Task {task.id} stopped being this build's while its execution "
                f"was being started; stopping execution {handle.ref!r}."
            )
            try:
                await self.executor.cancel_detached(task, handle.executor, handle.ref)
            except Exception as e:
                logger.warning(f"Could not stop orphaned execution {handle.ref!r}: {e}")
            state.execution_id = None
            return _NotRun(
                completed=False,
                error=RuntimeError(
                    "The claim moved on while the execution was being started; "
                    "nothing was recorded against the task."
                ),
            )
        return await handle.wait()

    async def _stop_renewal(self, task_id: UUID) -> None:
        renewal = self.renewals.pop(task_id, None)
        if renewal is not None:
            await renewal.stop()

    def _record_failure(
        self, state: TaskExecutionState, failure: BaseException
    ) -> None:
        state.exception = failure
        self.count.failed += 1
        if self.error is None:
            self.error = failure
        self.failures.append((state.task, failure))
        if self.fail_mode == FailMode.FAIL_FAST:
            self.fail_fast_triggered = True

    async def process_result(
        self,
        task: BaseTask,
        result: TaskExecutionError | BaseException | TaskStruct | _NotRun | None,
    ) -> None:
        state = self.states[task.id]
        reports = self.executor.reports_lifecycle(task)
        if isinstance(result, _NotRun):
            await self._stop_renewal(task.id)
            state.execution_id = None
            if result.completed:
                state.completed = True
                self.count.previously_completed += 1
            elif result.stopped is not None:
                # Not the task's failure: the build stopped handing out work.
                # The task stays as it is; the loop winds down.
                self.stopped = self.stopped or result.stopped
            else:
                assert result.error is not None
                self._record_failure(state, result.error)
            return

        if isinstance(result, (TaskExecutionError, BaseException)):
            failure = (
                result.exception if isinstance(result, TaskExecutionError) else result
            )
            await self._stop_renewal(task.id)
            execution_id, state.execution_id = state.execution_id, None
            if isinstance(failure, ExecutionCancelled):
                # The worker stopped itself at a cooperative checkpoint: the
                # task is cancelled or somebody else's. Record nothing.
                logger.info(
                    f"Execution of task {task.id} stopped at a cooperative "
                    "cancellation checkpoint; recording nothing."
                )
            else:
                # A self-reporting worker reports its own failure; this one
                # is the fallback for a worker that died first (a second
                # report of one execution is recorded and refused).
                await self.session.fail(task, execution_id, str(result))
            self._record_failure(state, failure)
            return

        if result is None:
            await self._stop_renewal(task.id)
            execution_id, state.execution_id = state.execution_id, None
            if not reports:
                await self.session.complete(task, execution_id)
            state.completed = True
            self.count.succeeded += 1
            return

        # Dynamic dependencies.
        deps = flatten_task_struct(result)
        try:
            # References are static only: yielding one fails the task.
            refuse_yielded_references(task, deps)
            batches = await self.discover_dynamic(task, deps)
            if not reports:
                await self.session.send_yield(task, state.execution_id, batches)
        except Exception as e:
            # A failure to register a yield fails the task — never a parent
            # suspended on children the registry did not see (S13).
            await self._stop_renewal(task.id)
            execution_id, state.execution_id = state.execution_id, None
            await self.session.fail(task, execution_id, f"{type(e).__name__}: {e}")
            self._record_failure(state, e)
            return
        if self.executor.supports_detached(task):
            # The container exited; its yield suspended the task and released
            # the claim. The next submission claims it as a new execution.
            state.execution_id = None
        known = {d.id for d in state.dynamic_deps}
        state.dynamic_deps.extend(d for d in deps if d.id not in known)

    def find_ready(self) -> list[BaseTask]:
        ready: list[BaseTask] = []
        for state in self.states.values():
            if state.completed or state.exception is not None:
                continue
            if state.task.id in self.executing:
                continue
            if all(self.states[d.id].completed for d in state.all_deps):
                ready.append(state.task)
                self.executing.add(state.task.id)
        return ready

    # -- failure handling ------------------------------------------------------------

    async def cancel_in_flight(
        self, reason: str = "Cancelled by build engine in FAIL_FAST mode"
    ) -> None:
        """Stop the still-running executions after a FAIL_FAST failure, or
        once the build has stopped. The build's terminal transition releases
        their claims server-side."""
        if not self.pending:
            return
        snapshot = dict(self.pending)
        self.pending.clear()
        for task_id, future in snapshot.items():
            if future.done():
                self.executing.discard(task_id)
                try:
                    done = future.result()
                except Exception as e:
                    done = _error(e)
                await self.process_result(self.states[task_id].task, done)
        running = [tid for tid, f in snapshot.items() if not f.done()]
        for task_id in running:
            snapshot[task_id].cancel()
        for task_id in running:
            try:
                await self.executor.cancel(self.states[task_id].task)
            except Exception as e:
                logger.warning(f"Executor cancel failed for {task_id}: {e}")
        await asyncio.gather(*(snapshot[t] for t in running), return_exceptions=True)
        for task_id in running:
            self.executing.discard(task_id)
            await self._stop_renewal(task_id)
            state = self.states[task_id]
            state.execution_id = None
            if state.exception is None:
                state.exception = asyncio.CancelledError(reason)
            self.count.cancelled += 1

    def mark_skipped(self) -> None:
        """Tasks blocked by a failed or cancelled upstream, to a fixed point."""
        while True:
            skipped = 0
            for state in self.states.values():
                if state.completed or state.exception is not None:
                    continue
                if any(self.states[d.id].exception is not None for d in state.all_deps):
                    state.exception = _Skipped()
                    self.count.skipped += 1
                    skipped += 1
            if not skipped:
                return

    # -- cross-build wake-ups (hybrid builds) ----------------------------------------

    async def drain_neighbours(self, *, force: bool = False) -> None:
        """Drain the environment's wake candidates, at most once per
        interval. A throttled drain is deferred, not dropped: the result
        that asked for it may have flagged a neighbour, and nothing else
        would drain for it until the next result, which may never come."""
        if not self.session.enabled or not self.executor.can_spawn_scheduler_ticks():
            return
        now = asyncio.get_running_loop().time()
        wait = self._last_drain + _RESIDENT_DRAIN_INTERVAL_SECONDS - now
        if not force and wait > 0:
            if self._trailing_drain is None or self._trailing_drain.done():
                self._trailing_drain_started = False
                self._drain_again = False
                self._trailing_drain = asyncio.create_task(self._drain_after(wait))
            elif self._trailing_drain_started:
                # Asking already: its answer may predate this request's flag.
                self._drain_again = True
            return
        await self.settle_trailing_drain()
        await self._drain_now()

    async def _drain_after(self, delay: float) -> None:
        """The deferred drain, and one more per interval for as long as
        requests keep arriving while it asks."""
        while True:
            await asyncio.sleep(delay)
            self._trailing_drain_started = True
            self._drain_again = False
            await self._drain_now()
            if not self._drain_again:
                return
            self._trailing_drain_started = False
            delay = _RESIDENT_DRAIN_INTERVAL_SECONDS

    async def _drain_now(self) -> None:
        self._last_drain = asyncio.get_running_loop().time()
        await drain_wake_candidates(
            self.session.registry,
            self.executor.spawn_scheduler_tick,
            build_id=self.session.build_id,
        )

    async def flush_trailing_drain(self) -> None:
        """Run a deferred drain now rather than drop it: the build is ending,
        and the neighbour its result flagged would otherwise wait for the
        next drain anywhere, or a watchdog. One already asking is awaited.
        Best-effort, as every drain is."""
        trailing, self._trailing_drain = self._trailing_drain, None
        if trailing is None or trailing.done():
            return
        started = self._trailing_drain_started
        if not started:
            trailing.cancel()
        # A request recorded while it was asking may postdate its answer.
        # Taken now and cleared, so the trailing task does not wait out
        # another interval for it: the build is ending, and drains below.
        again, self._drain_again = self._drain_again, False
        await asyncio.gather(trailing, return_exceptions=True)
        if not started or again or self._drain_again:
            await self._drain_now()

    async def settle_trailing_drain(self) -> None:
        """Cancel a deferred drain still waiting out its interval; wait for
        one already asking. Cancelling that one could land between the
        server stamping its hand-outs and the spawns, and a stamped build
        nobody spawned for waits out the whole hand-out window."""
        trailing, self._trailing_drain = self._trailing_drain, None
        if trailing is None or trailing.done():
            return
        if not self._trailing_drain_started:
            trailing.cancel()
        else:
            # The caller drains next; the trailing one need not go again.
            self._drain_again = False
        # The drain is best-effort and raises nothing of its own; this only
        # reaps the cancellation.
        await asyncio.gather(trailing, return_exceptions=True)

    # -- the loop ---------------------------------------------------------------------

    async def run(
        self, *, resume_build_id: UUID | None, description: str | None
    ) -> BuildSummary:
        session = self.session
        token = None
        try:
            try:
                await self.discover()
                await session.open(
                    self.roots,
                    app_name=self.executor.deployment_app_name(),
                    resume_build_id=resume_build_id,
                    description=description,
                )
                assert self.walk is not None
                await session.register(self.walk)
                if session.build_id is not None:
                    token = current_build_context_var.set(
                        BuildContext(
                            build_id=session.build_id,
                            plan_id=session.plan_id,
                            deployment_id=session.deployment_id,
                            settings=session.settings,
                        )
                    )
                await self.executor.setup()
                try:
                    await self._loop()
                finally:
                    # Every way out of the loop, a stop, a deadlock or an
                    # error included, and while the executor can still spawn.
                    await self.flush_trailing_drain()
                    await self.executor.teardown()
                if self.stopped is None:
                    if self.error is not None and self.fail_mode == FailMode.FAIL_FAST:
                        raise self.error
                    # Completion is verified by the registry (the plan sealed,
                    # every member COMPLETED); a refusal fails the build below.
                    await self._finish(self.error)
            except Exception as e:
                try:
                    await self.cancel_in_flight()
                    self.mark_skipped()
                except Exception as cleanup_err:
                    logger.warning(f"Error during build cleanup: {cleanup_err}")
                await self._fail_best_effort(e)
                if self.stopped is not None:
                    return self._stopped_summary()
                if self.fail_mode == FailMode.FAIL_FAST and self.raise_on_failure:
                    raise
                return self._summary(BuildExitStatus.FAILURE, e)
            if self.stopped is not None:
                return self._stopped_summary()
            return self._summary(
                BuildExitStatus.SUCCESS
                if self.error is None
                else BuildExitStatus.FAILURE,
                self.error,
            )
        finally:
            await self.settle_trailing_drain()
            for task_id in list(self.renewals):
                await self._stop_renewal(task_id)
            if token is not None:
                current_build_context_var.reset(token)

    async def _finish(self, error: BaseException | None) -> None:
        """Complete the build, or fail it with ``error`` (skipping the
        members a failure blocks first). A task failure's message names the
        first failed task and the members the registry found blocked. A
        build the registry already holds terminal is left as it is, and the
        engine reports it ``STOPPED``."""
        message = None
        if error is not None:
            skipped = await self.session.skip_blocked()
            if any(error is failure for _, failure in self.failures):
                message = failure_message(
                    self.failures, None if skipped is None else len(skipped)
                )
        status = await self.session.finish(error, message)
        if status is not None:
            self.stopped = (
                f"Build {self.session.build_id} is already {status}; its status stands."
            )

    async def _fail_best_effort(self, error: BaseException) -> None:
        try:
            await self._finish(error)
        except Exception as e:
            handle_registry_error(
                e,
                "Failed to record the build's failure",
                self.session.on_registry_failure,
            )

    def _summary(
        self, status: BuildExitStatus, error: BaseException | None
    ) -> BuildSummary:
        failed = next((t for t, f in self.failures if f is error), None)
        return BuildSummary(
            status=status,
            task_count=self.count,
            build_id=self.session.build_id,
            error=error,
            failed_task=failed,
        )

    def _stopped_summary(self) -> BuildSummary:
        assert self.stopped is not None
        return self._summary(BuildExitStatus.STOPPED, BuildStopped(self.stopped))

    async def _loop(self) -> None:
        while True:
            if all(self.states[r.id].completed for r in self.roots):
                break
            for task in self.find_ready():
                self.pending[task.id] = asyncio.create_task(self.submit(task))
            if not self.pending:
                if self.stopped is not None:
                    break
                # Skip what a failure blocks (transitively) first: only a
                # task still neither done nor blocked is stuck.
                self.mark_skipped()
                stuck = [
                    s
                    for s in self.states.values()
                    if not s.completed and s.exception is None
                ]
                if stuck:
                    raise RuntimeError(
                        f"Deadlock: {len(stuck)} tasks cannot proceed. "
                        f"Tasks: {[s.task.id for s in stuck[:5]]}"
                    )
                break
            done, _ = await asyncio.wait(
                self.pending.values(), return_when=asyncio.FIRST_COMPLETED
            )
            for future in done:
                task_id = next(t for t, f in self.pending.items() if f is future)
                del self.pending[task_id]
                self.executing.discard(task_id)
                try:
                    result = future.result()
                except Exception as e:
                    result = _error(e)
                await self.process_result(self.states[task_id].task, result)
            await self.drain_neighbours()
            if self.stopped is not None:
                break
            if self.fail_fast_triggered and self.fail_mode == FailMode.FAIL_FAST:
                break
        if self.stopped is not None:
            # The registry released the build's claims; what still runs here
            # is work nobody is waiting for.
            await self.cancel_in_flight(f"Stopped: {self.stopped}")
            return
        if self.fail_fast_triggered and self.fail_mode == FailMode.FAIL_FAST:
            await self.cancel_in_flight()
        self.mark_skipped()
        await self.drain_neighbours(force=True)
