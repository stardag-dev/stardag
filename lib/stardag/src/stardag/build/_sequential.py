"""The sequential engine: one task at a time, for debugging and testing.

Tasks run one after the other in dependency order; a task's dynamic
dependencies are built inline, depth-first, while its generator waits. The
registry side is the resident engines' one
:class:`~stardag.build._session.ResidentSession`: the walk is registered
as a plan (roots first, post-order, sealed), every execution claims — with
a TTL renewed while it runs (D11) — and a yield is sent with ``suspend:
false``, since the generator stays alive.

The scheduling algorithm exists once, as a coroutine
(:class:`_SequentialEngine`). ``build_sequential_aio`` runs it on the
caller's loop. The sync ``build_sequential`` runs it on a private loop in a
helper thread and executes every piece of *task* code — ``run()``,
``run_aio()`` via ``asyncio.run``, and each generator step — back on the
calling thread, so a debugger sees task code where it was called from and
the claim renewals keep running while a task blocks.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import logging
import queue
import threading
import typing
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal
from uuid import UUID

from stardag import BaseTask, TaskStruct, flatten_task_struct
from stardag._core.completed_reference import refuse_yielded_references
from stardag._core.base_task import _has_custom_run, _has_custom_run_aio
from stardag._core.instance import SeenInstances, extend_path
from stardag._core.task_ref import resolve_refs, resolve_refs_aio
from stardag.build._base import (
    discovery_failure_summary,
    raises_discovery_failure,
    references_only_summary,
    BuildContext,
    BuildExitStatus,
    BuildStopped,
    BuildSummary,
    ClaimConfig,
    FailMode,
    OnRegistryFailure,
    TaskCount,
    current_build_context_var,
    handle_registry_error,
    in_process_executor_details,
)
from stardag.build._registration import (
    Walk,
    drop_reference_roots,
    drop_reference_roots_aio,
    seen_with_reference_roots,
    static_reference_ids,
    walk_aio,
    yield_batches,
)
from stardag.build._session import LimitKeySelector, ResidentSession, failure_message
from stardag.build._settings import (
    SettingsError,
    resident_settings,
    resolve_settings,
    resolve_settings_aio,
)
from stardag.registry import RegistryABC, registry_provider

logger = logging.getLogger(__name__)

_DONE = object()


class _Stopped(Exception):
    """The registry stopped handing the build work (``build_not_running``);
    unwinds the recursion without reporting any task failed."""


class _Runner(typing.Protocol):
    """How the engine executes task code: start a task, step its generator."""

    async def start(self, task: BaseTask) -> Any: ...

    async def step(self, result: Any) -> Any:
        """The next yielded TaskStruct of ``result``, or ``_DONE``."""
        ...


class _AsyncRunner:
    """Task code on the engine's own loop (``build_sequential_aio``)."""

    def __init__(self, sync_run_default: Literal["thread", "blocking"]) -> None:
        self.sync_run_default = sync_run_default

    async def start(self, task: BaseTask) -> Any:
        if _has_custom_run_aio(task):
            if inspect.isasyncgenfunction(type(task).run_aio):
                return task.run_aio()
            return await task.run_aio()
        if _has_custom_run(task):
            if self.sync_run_default == "thread":
                return await asyncio.to_thread(task.run)
            return task.run()
        raise ValueError(f"Task {task} has no run method")

    async def step(self, result: Any) -> Any:
        if hasattr(result, "__anext__"):
            try:
                return await result.__anext__()
            except StopAsyncIteration:
                return _DONE
        if hasattr(result, "__next__"):
            try:
                return next(result)
            except StopIteration:
                return _DONE
        return _DONE


class _CallerThread:
    """Executes calls on the thread that called ``build_sequential``, on
    behalf of the engine coroutine running in the helper loop."""

    def __init__(self) -> None:
        self._calls: queue.Queue[
            tuple[Callable[[], Any], concurrent.futures.Future[Any]]
        ] = queue.Queue()

    async def call(self, fn: Callable[[], Any]) -> Any:
        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._calls.put((fn, future))
        return await asyncio.wrap_future(future)

    def serve_until(self, done: concurrent.futures.Future[Any]) -> None:
        while not done.done():
            try:
                fn, future = self._calls.get(timeout=0.02)
            except queue.Empty:
                continue
            try:
                future.set_result(fn())
            except BaseException as e:  # delivered to the engine, not raised here
                future.set_exception(e)


class _SyncRunner:
    """Task code on the calling thread (``build_sequential``)."""

    def __init__(
        self, caller: _CallerThread, dual_run_default: Literal["sync", "async"]
    ) -> None:
        self.caller = caller
        self.dual_run_default = dual_run_default

    async def start(self, task: BaseTask) -> Any:
        has_run, has_run_aio = _has_custom_run(task), _has_custom_run_aio(task)
        use_async = (has_run_aio and not has_run) or (
            has_run and has_run_aio and self.dual_run_default == "async"
        )
        if use_async:
            return await self.caller.call(lambda: asyncio.run(task.run_aio()))
        if not has_run:
            raise ValueError(f"Task {task} has no run method")
        return await self.caller.call(task.run)

    async def step(self, result: Any) -> Any:
        if not hasattr(result, "__next__"):
            return _DONE

        def _next() -> Any:
            try:
                return next(result)
            except StopIteration:
                return _DONE

        return await self.caller.call(_next)


class _SequentialEngine:
    """The one sequential algorithm; see the module docstring."""

    def __init__(
        self,
        roots: list[BaseTask],
        *,
        session: ResidentSession,
        runner: _Runner,
        fail_mode: FailMode,
        register_all: bool,
        max_concurrent_discover: int,
        raise_on_failure: bool = True,
        seen: SeenInstances | None = None,
    ) -> None:
        self.roots = roots
        # Seeded with the build's completed task reference roots (see
        # ``seen_with_reference_roots``).
        self.seen = seen
        self.raise_on_failure = raise_on_failure
        # Every task failure in order (the deepest first: the one that
        # raised), and why the registry stopped the build, once it has.
        self.failures: list[tuple[BaseTask, BaseException]] = []
        self.stopped: str | None = None
        self.session = session
        self.runner = runner
        self.fail_mode = fail_mode
        self.register_all = register_all
        self.max_concurrent_discover = max_concurrent_discover
        self.count = TaskCount()
        self.walk = Walk(roots=roots)
        self.static_references: frozenset[UUID] = frozenset()
        self.tasks: dict[UUID, BaseTask] = {}
        self.completed: set[UUID] = set()
        self.failed: set[UUID] = set()

    def _add(self, walk: Walk) -> None:
        self.walk.complete.update(walk.complete)
        self.walk.deps.update(walk.deps)
        self.walk.observed_at.update(walk.observed_at)
        for task in walk.order:
            if task.id in self.tasks:
                continue
            self.walk.order.append(task)
            self.tasks[task.id] = task
            self.count.discovered += 1
            if walk.complete[task.id]:
                self.completed.add(task.id)
                self.count.previously_completed += 1

    def _deps(self, task: BaseTask) -> list[BaseTask]:
        return self.walk.deps.get(task.id, [])

    def _find_ready(self) -> BaseTask | None:
        for task in self.tasks.values():
            if task.id in self.completed or task.id in self.failed:
                continue
            deps = self._deps(task)
            if any(d.id in self.failed for d in deps):
                continue
            if all(d.id in self.completed for d in deps):
                return task
        return None

    def _blocked(self) -> set[UUID]:
        """Tasks downstream of a failure, transitively."""
        blocked: set[UUID] = set()
        changed = True
        while changed:
            changed = False
            for t in self.tasks.values():
                if t.id in blocked or t.id in self.completed or t.id in self.failed:
                    continue
                if any(d.id in self.failed or d.id in blocked for d in self._deps(t)):
                    blocked.add(t.id)
                    changed = True
        return blocked

    def _note_failure(self, task: BaseTask, error: BaseException) -> None:
        """The task that raised is failed — also when it is a dynamic
        dependency run inside its parent, whose failure the top-level loop
        records — so the blocked walk and the deadlock check see it."""
        if task.id not in self.failed:
            self.failed.add(task.id)
            self.count.failed += 1
        if not any(f is error for _, f in self.failures):
            self.failures.append((task, error))

    def _check_deadlock(self) -> None:
        blocked = self._blocked()
        stuck = [
            t
            for t in self.tasks.values()
            if t.id not in self.completed
            and t.id not in self.failed
            and t.id not in blocked
        ]
        if stuck:
            raise RuntimeError(
                f"Deadlock: {len(stuck)} tasks cannot proceed. "
                f"Tasks: {[str(t.id) for t in stuck[:5]]}"
            )

    async def _walk_more(
        self, parent: BaseTask, deps: list[BaseTask]
    ) -> tuple[list, list[BaseTask]]:
        """Walk a yield's dependencies; returns its batches and the yielded
        tasks, with any reference hydrated."""
        parent_path = self.walk.seen.path_of(parent.id) or extend_path(None, parent)
        known = set(self.tasks)
        walk = await walk_aio(
            deps,
            max_concurrent_discover=self.max_concurrent_discover,
            # The round trip guards registry rehydration; nothing is
            # registered without a registry.
            check_stability=self.session.enabled,
            seen=self.walk.seen,
            prior=self.walk,
            root_path=parent_path,
            registry=self.session.registry,
            yielded_by=parent,
            static_references=self.static_references,
        )
        self._add(walk)
        return (
            yield_batches(walk, walk.roots, suspend=False, known=known),
            walk.roots,
        )

    async def _execute(self, task: BaseTask) -> None:
        """Run ``task`` (its not-yet-built upstreams first), under a claim."""
        for dep in self._deps(task):
            if dep.id not in self.completed:
                await self._execute(dep)
        outcome = await self.session.claim(
            task,
            claim_ttl_seconds=self.session.claim_config.in_process_ttl_seconds,
            executor=in_process_executor_details("sequential"),
        )
        if outcome.kind == "completed":
            self.completed.add(task.id)
            self.count.previously_completed += 1
            return
        if outcome.kind == "build_stopped":
            raise _Stopped(outcome.message)
        if outcome.kind != "granted":
            error = RuntimeError(outcome.message)
            self._note_failure(task, error)
            raise error
        execution_id = outcome.execution_id
        try:
            async with self.session.renewal(task, execution_id):
                result = await self.runner.start(task)
                while (yielded := await self.runner.step(result)) is not _DONE:
                    deps = flatten_task_struct(typing.cast(TaskStruct, yielded))
                    # References are static only: yielding one fails the task.
                    refuse_yielded_references(task, deps)
                    batches, deps = await self._walk_more(task, deps)
                    await self.session.send_yield(task, execution_id, batches)
                    for dep in deps:
                        if dep.id not in self.completed:
                            await self._execute(dep)
        except _Stopped:
            raise
        except BaseException as e:
            self._note_failure(task, e)
            await self.session.fail(task, execution_id, f"{type(e).__name__}: {e}")
            raise
        await self.session.complete(task, execution_id)
        self.completed.add(task.id)
        self.count.succeeded += 1

    async def run(
        self, *, resume_build_id: UUID | None, description: str | None
    ) -> BuildSummary:
        session = self.session
        token = None
        error: BaseException | None = None
        try:
            walk = await walk_aio(
                self.roots,
                seen=self.seen,
                max_concurrent_discover=self.max_concurrent_discover,
                check_stability=session.enabled,
                register_all=self.register_all,
                registry=session.registry,
            )
            self.walk.seen = walk.seen
            # The references the static walk registered as members: a yield's
            # walk may reach these again (never yield them directly).
            self.static_references = static_reference_ids(walk)
            self._add(walk)
            await session.open(
                self.roots, resume_build_id=resume_build_id, description=description
            )
            await session.register(walk)
            if session.build_id is not None:
                token = current_build_context_var.set(
                    BuildContext(
                        build_id=session.build_id,
                        plan_id=session.plan_id,
                        deployment_id=session.deployment_id,
                        settings=session.settings,
                    )
                )
            while (task := self._find_ready()) is not None:
                try:
                    await self._execute(task)
                except _Stopped as e:
                    self.stopped = str(e)
                    break
                except Exception as e:
                    if task.id not in self.failed:  # else noted where it raised
                        self.failed.add(task.id)
                        self.count.failed += 1
                    error = error or e
                    if self.fail_mode == FailMode.FAIL_FAST:
                        raise
            if self.stopped is None:
                self._check_deadlock()
                # Completion is verified by the registry; a refusal fails
                # the build below.
                await self._finish(error)
        except Exception as e:
            await self._fail_best_effort(e)
            if self.stopped is not None:
                return self._stopped_summary()
            if self.fail_mode == FailMode.FAIL_FAST and self.raise_on_failure:
                raise
            return self._summary(BuildExitStatus.FAILURE, e)
        finally:
            if token is not None:
                current_build_context_var.reset(token)
        if self.stopped is not None:
            return self._stopped_summary()
        return self._summary(
            BuildExitStatus.SUCCESS if error is None else BuildExitStatus.FAILURE,
            error,
        )

    async def _finish(self, error: BaseException | None) -> None:
        """Complete, or fail with a message naming the first failed task
        and the members the registry found blocked; a build the registry
        already holds terminal is left as it is (``STOPPED``)."""
        message = None
        if error is not None:
            skipped = await self.session.skip_blocked()
            if self.failures:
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
        return BuildSummary(
            status=status,
            task_count=self.count,
            build_id=self.session.build_id,
            error=error,
            failed_task=next((t for t, f in self.failures if f is error), None),
        )

    def _stopped_summary(self) -> BuildSummary:
        assert self.stopped is not None
        return self._summary(BuildExitStatus.STOPPED, BuildStopped(self.stopped))


def _roots(tasks: Sequence[BaseTask] | BaseTask) -> list[BaseTask]:
    if isinstance(tasks, BaseTask):
        return [tasks]
    roots = list(tasks)
    for index, task in enumerate(roots):
        if not isinstance(task, BaseTask):
            raise ValueError(
                f"Invalid task at index {index}: {task} (must be BaseTask)"
            )
    return roots


def _session(
    registry: RegistryABC | None,
    *,
    on_registry_failure: OnRegistryFailure,
    claim_config: ClaimConfig | None,
    settings: dict[str, str],
    limit_key_selector: LimitKeySelector | None,
    allow_reference_completion: bool = False,
) -> ResidentSession:
    return ResidentSession(
        registry if registry is not None else registry_provider.get(),
        on_registry_failure=on_registry_failure,
        claim_config=claim_config,
        settings=settings,
        limit_key_selector=limit_key_selector,
        allow_reference_completion=allow_reference_completion,
    )


def build_sequential(
    tasks: Sequence[BaseTask] | BaseTask,
    registry: RegistryABC | None = None,
    fail_mode: FailMode = FailMode.FAIL_FAST,
    dual_run_default: Literal["sync", "async"] = "sync",
    resume_build_id: UUID | None = None,
    register_all: bool = False,
    on_registry_failure: OnRegistryFailure = "raise",
    claim_config: ClaimConfig | None = None,
    settings: Mapping[str, str] | None = None,
    limit_key_selector: LimitKeySelector | None = None,
    description: str | None = None,
    max_concurrent_discover: int = 16,
    raise_on_failure: bool = True,
    allow_reference_completion: bool = False,
) -> BuildSummary:
    """Build tasks sequentially, from synchronous code (for debugging).

    Task code runs on the calling thread: sync tasks via ``run()``,
    async-only tasks via ``asyncio.run(run_aio())`` (so not from inside a
    running event loop), dual tasks by ``dual_run_default``. See
    :func:`build_sequential_aio` for the other arguments.
    """
    roots = _roots(tasks)
    registry = registry if registry is not None else registry_provider.get()
    roots = resolve_refs(roots, registry)
    try:
        checked = resolve_settings(registry, resume_build_id, settings)
    except SettingsError:
        raise
    except Exception as e:
        handle_registry_error(
            e, "Could not read the resumed build's settings", on_registry_failure
        )
        checked = {}
    # A completed task reference is checked, never sent as a root; under the
    # build's settings, as every other completion check.
    given = roots
    try:
        seen = seen_with_reference_roots(roots)
        with resident_settings(checked):
            roots = drop_reference_roots(roots)
    except SettingsError:
        raise
    except Exception as e:
        # A discovery failure, under the same policy as the walk's.
        if raises_discovery_failure(fail_mode, raise_on_failure):
            raise
        return discovery_failure_summary(e)
    if given and not roots:
        return references_only_summary(given)
    caller = _CallerThread()
    engine = _SequentialEngine(
        roots,
        seen=seen,
        session=_session(
            registry,
            on_registry_failure=on_registry_failure,
            claim_config=claim_config,
            settings=checked,
            limit_key_selector=limit_key_selector,
            allow_reference_completion=allow_reference_completion,
        ),
        runner=_SyncRunner(caller, dual_run_default),
        fail_mode=fail_mode,
        register_all=register_all,
        max_concurrent_discover=max_concurrent_discover,
        raise_on_failure=raise_on_failure,
    )
    with resident_settings(checked):
        loop = asyncio.new_event_loop()
        thread = threading.Thread(
            target=loop.run_forever, name="stardag-sequential", daemon=True
        )
        thread.start()
        try:
            done = asyncio.run_coroutine_threadsafe(
                engine.run(resume_build_id=resume_build_id, description=description),
                loop,
            )
            try:
                caller.serve_until(done)
            except BaseException:
                done.cancel()
                raise
            return done.result()
        finally:
            try:
                _shut_down_loop_threadsafe(loop)
            finally:
                loop.call_soon_threadsafe(loop.stop)
                thread.join()
                loop.close()


#: How long closing the helper loop may take before the build returns anyway.
_LOOP_SHUTDOWN_TIMEOUT_SECONDS = 30.0


async def _shut_down_loop() -> None:
    """What ``asyncio.run`` does before closing its loop.

    Cancel what is still pending (an engine task whose build failed or was
    interrupted), then close the loop's async generators, which is what
    releases resources held per loop, such as a remote file system's shared
    async client, and finally the default executor.
    """
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    pending = [task for task in asyncio.all_tasks() if task is not current]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    await loop.shutdown_asyncgens()
    await loop.shutdown_default_executor()


def _shut_down_loop_threadsafe(loop: asyncio.AbstractEventLoop) -> None:
    """Run :func:`_shut_down_loop` on ``loop``, running on another thread.

    Bounded: a resource that will not close is logged, not waited on forever.
    """
    future = asyncio.run_coroutine_threadsafe(_shut_down_loop(), loop)
    try:
        future.result(timeout=_LOOP_SHUTDOWN_TIMEOUT_SECONDS)
    except concurrent.futures.TimeoutError:
        future.cancel()
        logger.warning(
            "The sequential build's event loop did not shut down within "
            f"{_LOOP_SHUTDOWN_TIMEOUT_SECONDS:.0f}s; closing it anyway."
        )
    except Exception:
        logger.warning(
            "Shutting down the sequential build's event loop failed.",
            exc_info=True,
        )


async def build_sequential_aio(
    tasks: Sequence[BaseTask] | BaseTask,
    registry: RegistryABC | None = None,
    fail_mode: FailMode = FailMode.FAIL_FAST,
    sync_run_default: Literal["thread", "blocking"] = "blocking",
    resume_build_id: UUID | None = None,
    register_all: bool = False,
    on_registry_failure: OnRegistryFailure = "raise",
    claim_config: ClaimConfig | None = None,
    settings: Mapping[str, str] | None = None,
    limit_key_selector: LimitKeySelector | None = None,
    description: str | None = None,
    max_concurrent_discover: int = 16,
    raise_on_failure: bool = True,
    allow_reference_completion: bool = False,
) -> BuildSummary:
    """Build tasks sequentially from async code (for debugging).

    Args:
        tasks: The root task(s).
        registry: Default: the configured registry (none: no plan, no
            claims).
        fail_mode: ``FAIL_FAST`` (default) or ``CONTINUE``.
        sync_run_default: How a sync-only task runs: ``"blocking"`` on the
            loop, or ``"thread"``.
        resume_build_id: Resume this build (its plan for this scope is
            reused, observations re-sent, failed members reset).
        register_all: Expand complete tasks too.
        on_registry_failure: ``"raise"`` or ``"warn"`` (outages only).
        claim_config: Claim waiting and renewal.
        settings: Environment variables applied for the build's duration.
            Omitted on a resume, the build's active plan's settings are
            reused; ``{}`` explicitly means none.
        limit_key_selector: Registry concurrency-limit keys per task, sent
            with its claim.
        description: A description for a new build.
        max_concurrent_discover: Completion checks in flight while walking.
        raise_on_failure: In ``FAIL_FAST`` mode, re-raise the failure's
            exception (default); False returns the ``FAILURE`` summary.
        allow_reference_completion: Accept a completed task reference's own
            check as its task's completion, also for a task a real class
            registered (see :func:`stardag.build`).
    """
    roots = _roots(tasks)
    registry = registry if registry is not None else registry_provider.get()
    roots = await resolve_refs_aio(roots, registry)
    try:
        checked = await resolve_settings_aio(registry, resume_build_id, settings)
    except SettingsError:
        raise
    except Exception as e:
        handle_registry_error(
            e, "Could not read the resumed build's settings", on_registry_failure
        )
        checked = {}
    # A completed task reference is checked, never sent as a root; under the
    # build's settings, as every other completion check.
    given = roots
    try:
        seen = seen_with_reference_roots(roots)
        with resident_settings(checked):
            roots = await drop_reference_roots_aio(
                roots, max_concurrent=max_concurrent_discover
            )
    except SettingsError:
        raise
    except Exception as e:
        # A discovery failure, under the same policy as the walk's.
        if raises_discovery_failure(fail_mode, raise_on_failure):
            raise
        return discovery_failure_summary(e)
    if given and not roots:
        return references_only_summary(given)
    engine = _SequentialEngine(
        roots,
        seen=seen,
        session=_session(
            registry,
            on_registry_failure=on_registry_failure,
            claim_config=claim_config,
            settings=checked,
            limit_key_selector=limit_key_selector,
            allow_reference_completion=allow_reference_completion,
        ),
        runner=_AsyncRunner(sync_run_default),
        fail_mode=fail_mode,
        register_all=register_all,
        max_concurrent_discover=max_concurrent_discover,
        raise_on_failure=raise_on_failure,
    )
    with resident_settings(checked):
        return await engine.run(
            resume_build_id=resume_build_id, description=description
        )


__all__ = [
    "build_sequential",
    "build_sequential_aio",
]
