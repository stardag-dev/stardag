"""Prefect integration for building stardag task DAGs.

This module provides functions to build stardag tasks using Prefect for
orchestration. Prefect handles scheduling and dependency management via
its task submission system.

With a registry, the build is registered like any resident build — the
walk as a plan (roots first, post-order, sealed) — and every execution
claims and reports under its own execution id, through the same
:class:`~stardag.build._session.ResidentSession` the core engines use.

TODO: Further interface alignment with stardag.build:
    - Return BuildSummary alongside/instead of futures dict
    - Add max_concurrent_discover parameter for DAG discovery optimization
"""

import asyncio
import logging
import typing
from typing import Generator, Sequence
from uuid import UUID

from prefect import flow
from prefect import task as prefect_task
from prefect.artifacts import create_markdown_artifact
from prefect.futures import PrefectConcurrentFuture

from stardag._core.completed_reference import refuse_yielded_references
from stardag._core.task_ref import resolve_refs_aio
from stardag import (
    BaseTask,
    TaskSlug,
    TaskStruct,
)
from stardag._core.base_task import (
    _has_custom_run,
    _has_custom_run_aio,
    flatten_task_struct,
)
from stardag.build import (
    ExecutionMode,
    FailMode,
    TaskExecutionError,
    TaskExecutorABC,
)
from stardag.build._base import (
    BuildStopped,
    ExecutorDetails,
    in_process_executor_details,
)
from stardag.build._registration import (
    DEFAULT_MAX_CONCURRENT_DISCOVER,
    drop_reference_roots_aio,
    seen_with_reference_roots,
    static_reference_ids,
    walk_aio,
    yield_batches,
)
from stardag._core.instance import SeenInstances
from stardag.build._session import ResidentSession
from stardag.exceptions import APIError
from stardag.integration.prefect._utils import format_key
from stardag.registry import RegistryABC, registry_provider

logger = logging.getLogger(__name__)

# Callback types for prefect build
AsyncRunCallback = typing.Callable[[BaseTask], typing.Awaitable[None]]


class _PrefectTaskRunWrapper:
    """Wraps task execution with registry tracking and lifecycle callbacks.

    This class handles the "run" phase of task execution within a Prefect flow,
    providing:
    - The execution's claim and its reports (complete, fail, yield)
    - Before/after execution callbacks for custom logging or artifacts
    - Artifact uploading after task completion
    - Local task execution (async or threaded) when no executor is provided

    The wrapper can optionally delegate actual task execution to a TaskExecutorABC
    implementation, enabling remote execution on infrastructure like Modal while
    still handling registry tracking and callbacks locally within the Prefect flow.

    Args:
        session: The build's registry session.
        task_executor: Optional TaskExecutorABC for delegating task execution to
            remote infrastructure (e.g., ModalTaskExecutor). When provided, tasks
            are submitted to this executor instead of running locally. When None,
            tasks execute locally using async (run_aio) or threaded (run) methods.
        before_run_callback: Async callback invoked before each task executes.
            Useful for creating Prefect artifacts or custom logging.
        on_complete_callback: Async callback invoked after each task completes
            successfully. Useful for uploading artifacts to Prefect Cloud.
        fail_mode: How to handle task failures (FAIL_FAST or FAIL_ALL_COMPLETED).

    Example with Modal remote execution:
        from stardag.integration.modal import ModalTaskExecutor

        modal_executor = ModalTaskExecutor(
            modal_app_name="my-app",
            worker_selector=lambda task: "gpu" if needs_gpu(task) else "default",
        )
        run_wrapper = _PrefectTaskRunWrapper(session, task_executor=modal_executor)
    """

    def __init__(
        self,
        session: ResidentSession,
        task_executor: TaskExecutorABC | None = None,
        before_run_callback: AsyncRunCallback | None = None,
        on_complete_callback: AsyncRunCallback | None = None,
        fail_mode: FailMode = FailMode.FAIL_FAST,
        static_references: frozenset[UUID] = frozenset(),
        seen: SeenInstances | None = None,
    ):
        self.session = session
        self.task_executor = task_executor
        # The references the static walk registered as members: a yield's
        # walk may reach these again (never yield them directly), no other.
        self.static_references = static_references
        # The static walk's instances, shared by every yield walk: a yield
        # reaching another construction of a task id the build already holds
        # (an exempted reference's included) is a conflict.
        self.seen = seen if seen is not None else SeenInstances()
        self.execution_ids: dict[UUID, UUID | None] = {}
        self.renewals: dict[UUID, typing.Any] = {}
        self.before_run_callback = before_run_callback
        self.on_complete_callback = on_complete_callback
        self.fail_mode = fail_mode

    async def _execute_locally(
        self, task: BaseTask
    ) -> Generator[TaskStruct, None, None] | TaskStruct | None:
        """Execute task locally using async or thread."""
        if _has_custom_run_aio(task):
            return await task.run_aio()
        elif _has_custom_run(task):
            return await asyncio.to_thread(task.run)
        else:
            raise ValueError(f"Task {task} has no run method")

    async def run(
        self, task: BaseTask
    ) -> Generator[TaskStruct, None, None] | TaskStruct | None:
        """Execute task with registry tracking and callbacks.

        Returns:
            - None: Task completed with no dynamic dependencies.
            - Generator: Task has dynamic deps and is suspended (in-process).
            - TaskStruct: Task has dynamic deps but completed (cross-process).
        """
        outcome = await self.session.claim(
            task,
            claim_ttl_seconds=self.session.claim_config.in_process_ttl_seconds,
            executor=await self._executor_details(task),
        )
        if outcome.kind == "completed":
            return None
        if outcome.kind == "build_stopped":
            # Not this task's failure: nothing is reported against it (no
            # claim was taken), and the flow's closing ``finish`` finds the
            # build terminal and leaves its status standing.
            raise BuildStopped(outcome.message)
        if outcome.kind != "granted":
            raise RuntimeError(outcome.message)
        execution_id = outcome.execution_id
        self.execution_ids[task.id] = execution_id
        renewal = self.session.renewal(task, execution_id)
        renewal.start()
        self.renewals[task.id] = renewal

        if self.before_run_callback is not None:
            await self.before_run_callback(task)

        try:
            # Use custom executor if provided, otherwise execute locally
            if self.task_executor is not None:
                result = await self.task_executor.submit(task)
                # If executor returned an error, raise the original exception
                if isinstance(result, TaskExecutionError):
                    raise result.exception
                elif isinstance(result, BaseException):
                    # Backward compat: custom executor returned a bare exception
                    raise result
            else:
                result = await self._execute_locally(task)

            # Check if result is a generator (dynamic deps, in-process)
            if result is not None and hasattr(result, "__next__"):
                # For dynamic deps, we return the generator without completing
                # Cast for type checker
                gen: Generator[TaskStruct, None, None] = result  # type: ignore[assignment]
                return gen

            # Check if result is TaskStruct (dynamic deps from cross-process)
            if result is not None:
                # Return TaskStruct - caller should handle building these deps
                # and completing the task
                return result

            # Task completed successfully (result is None); complete()
            # uploads the artifacts too.
            await self.finished(task)

            if self.on_complete_callback is not None:
                await self.on_complete_callback(task)

            return None

        except Exception as e:
            self.execution_ids.pop(task.id, None)
            await self._stop_renewal(task)
            await self.session.fail(task, execution_id, str(e))
            # Re-raised in every fail mode, so Prefect marks the task failed.
            raise

    async def _executor_details(self, task: BaseTask) -> ExecutorDetails:
        """Best-effort, like the resident engine's: a failure to describe
        the executor never fails the claim."""
        if self.task_executor is None:
            # As ``_execute_locally`` runs it: async on the loop, sync in a
            # thread — the execution modes the concurrent executor records.
            mode = (
                ExecutionMode.ASYNC_MAIN_LOOP
                if _has_custom_run_aio(task)
                else ExecutionMode.SYNC_THREAD
            )
            return in_process_executor_details(mode.value)
        try:
            return await self.task_executor.get_executor_details(task)
        except Exception:
            logger.debug(f"Executor details failed for {task.id}", exc_info=True)
            return ExecutorDetails()

    async def _stop_renewal(self, task: BaseTask) -> None:
        renewal = self.renewals.pop(task.id, None)
        if renewal is not None:
            await renewal.stop()

    async def finished(self, task: BaseTask) -> None:
        """The execution of ``task`` completed."""
        execution_id = self.execution_ids.pop(task.id, None)
        await self._stop_renewal(task)
        await self.session.complete(task, execution_id)

    async def failed(self, task: BaseTask, error: BaseException) -> None:
        """The execution of ``task`` failed after ``run`` handed it back (a
        yielded batch that cannot be registered or checked, a generator that
        raised). Reports nothing when ``run`` already reported it."""
        execution_id = self.execution_ids.pop(task.id, None)
        await self._stop_renewal(task)
        await self.session.fail(task, execution_id, str(error))

    async def suspended(self, task: BaseTask, deps: list[BaseTask]) -> None:
        """Register the dynamic deps a task yielded; its execution ends
        here (the generator is dropped, and it re-runs once they are
        built). The execution id is kept until the yield is registered, so
        a failure here is reported by :meth:`failed`."""
        execution_id = self.execution_ids.get(task.id)
        await self._stop_renewal(task)
        walk = await walk_aio(
            deps,
            registry=self.session.registry,
            max_concurrent_discover=DEFAULT_MAX_CONCURRENT_DISCOVER,
            yielded_by=task,
            static_references=self.static_references,
            seen=self.seen,
        )
        # ``walk.roots``: the yielded tasks with any reference hydrated.
        await self.session.send_yield(
            task, execution_id, yield_batches(walk, walk.roots, suspend=True)
        )
        self.execution_ids.pop(task.id, None)


@flow
async def build_flow(task: BaseTask, **kwargs):
    """A flow that builds any stardag Task.

    NOTE that since a Task is a Pydantic model, it is serialized correctly as JSON by
    prefect. This means that if this flow is deployed to Prefect Cloud, the json
    representation of any task can be submitted to the flow via the UI.
    """
    return await build_aio(task, **kwargs)


async def build_aio(
    tasks: Sequence[BaseTask] | BaseTask,
    *,
    task_executor: TaskExecutorABC | None = None,
    fail_mode: FailMode = FailMode.FAIL_FAST,
    before_run_callback: AsyncRunCallback | None = None,
    on_complete_callback: AsyncRunCallback | None = None,
    wait_for_completion: bool = True,
    registry: RegistryABC | None = None,
    resume_build_id: UUID | None = None,
    allow_reference_completion: bool = False,
) -> dict[str, PrefectConcurrentFuture]:
    """Build stardag task DAG(s) using Prefect for orchestration.

    Args:
        tasks: Root task(s) to build. Can be a single task or a sequence of tasks.
        task_executor: Optional TaskExecutorABC for custom task execution (e.g., Modal)
        fail_mode: How to handle task failures (FAIL_FAST or FAIL_ALL_COMPLETED)
        before_run_callback: Called before each task runs
        on_complete_callback: Called after each task completes
        wait_for_completion: Whether to wait for all tasks to complete
        registry: Registry for tracking task execution
        resume_build_id: Optional build ID to resume. If provided, continues tracking
            events under this existing build instead of starting a new one.
        allow_reference_completion: Accept a completed task reference's own
            check as its task's completion, also for a task a real class
            registered (see :func:`stardag.build`).

    Returns:
        Dict mapping task IDs to Prefect futures

    Note:
        This is a distinct, Prefect-orchestrated build path — not a wrapper
        around :func:`stardag.build.build_aio`. Concurrency is governed by
        Prefect's task runners, so the core build's ``concurrency_config`` /
        ``concurrency_limiter`` (and other core-only options) are intentionally
        not accepted here; passing them raises ``TypeError``. Configure
        concurrency via Prefect (e.g. task-runner settings or global concurrency
        limits) instead.
    """
    # Normalize input to list
    if isinstance(tasks, BaseTask):
        task_list = [tasks]
    else:
        task_list = list(tasks)
        for idx, task in enumerate(task_list):
            if not isinstance(task, BaseTask):
                raise ValueError(
                    f"Invalid task at index {idx}: {task} (must be BaseTask)"
                )

    session = ResidentSession(
        registry if registry is not None else registry_provider.get(),
        allow_reference_completion=allow_reference_completion,
    )
    # Every reference in the DAG becomes its hydrated task first: the
    # registry and the Prefect tasks see real tasks only.
    task_list = await resolve_refs_aio(task_list, session.registry)
    # A completed task reference is checked, never sent as a root.
    given = len(task_list)
    seen = seen_with_reference_roots(task_list)
    task_list = await drop_reference_roots_aio(
        task_list, max_concurrent=DEFAULT_MAX_CONCURRENT_DISCOVER
    )
    if given and not task_list:
        return {}
    walk = await walk_aio(
        task_list,
        seen=seen,
        registry=session.registry,
        max_concurrent_discover=DEFAULT_MAX_CONCURRENT_DISCOVER,
    )
    await session.open(
        task_list,
        app_name=task_executor.deployment_app_name() if task_executor else None,
        resume_build_id=resume_build_id,
    )
    try:
        await session.register(walk)
    except BaseException as error:
        # The build is RUNNING once opened: fail it rather than leave it so,
        # and raise the registration's own error.
        await _fail_build(session, error)
        raise

    try:
        run_wrapper = _PrefectTaskRunWrapper(
            session,
            task_executor=task_executor,
            before_run_callback=before_run_callback,
            on_complete_callback=on_complete_callback,
            fail_mode=fail_mode,
            static_references=static_reference_ids(walk),
            seen=walk.seen,
        )

        task_id_to_future: dict[UUID, PrefectConcurrentFuture | None] = {}
        task_id_to_dynamic_future: dict[UUID, PrefectConcurrentFuture] = {}
        task_id_to_dynamic_deps: dict[
            UUID, tuple[list[BaseTask], PrefectConcurrentFuture]
        ] = {}

        # Build all root tasks
        for root_task in task_list:
            res = await _build_dag_recursive(
                root_task,
                run_wrapper=run_wrapper,
                task_id_to_future=task_id_to_future,
                task_id_to_dynamic_future=task_id_to_dynamic_future,
                task_id_to_dynamic_deps=task_id_to_dynamic_deps,
                visited=set(),
            )

            while res is None:
                # Get next completed dynamic task
                task_id, dynamic_future = await next(
                    asyncio.as_completed(
                        [
                            _completed_prefect_future(task_id, prefect_future)
                            for task_id, prefect_future in task_id_to_dynamic_future.items()
                        ]
                    )
                )
                del task_id_to_dynamic_future[
                    task_id
                ]  # important to avoid infinite loop
                result = dynamic_future.result()
                task_id, dynamic_deps = result
                if dynamic_deps is None:
                    # task completed
                    task_id_to_future[task_id] = dynamic_future
                else:
                    prev_dynamic_deps, _ = task_id_to_dynamic_deps.get(
                        task_id, ([], None)
                    )
                    task_id_to_dynamic_deps[task_id] = (
                        prev_dynamic_deps + dynamic_deps,
                        dynamic_future,
                    )

                res = await _build_dag_recursive(
                    root_task,
                    run_wrapper=run_wrapper,
                    task_id_to_future=task_id_to_future,
                    task_id_to_dynamic_future=task_id_to_dynamic_future,
                    task_id_to_dynamic_deps=task_id_to_dynamic_deps,
                    visited=set(),
                )

        if wait_for_completion:
            for future in task_id_to_future.values():
                if future is not None:
                    future.wait()

    except BaseException as error:
        # A dynamic task's failure surfaces here (from its future's
        # ``result()``): fail the build rather than leave it RUNNING.
        await _fail_build(session, error)
        raise

    try:
        await session.finish(None)
    except APIError as e:
        if e.code != "plan_incomplete":
            raise
        await session.finish(RuntimeError(f"The build did not complete: {e}"))

    return task_id_to_future  # type: ignore


def build(
    tasks: Sequence[BaseTask] | BaseTask,
    *,
    task_executor: TaskExecutorABC | None = None,
    fail_mode: FailMode = FailMode.FAIL_FAST,
    before_run_callback: AsyncRunCallback | None = None,
    on_complete_callback: AsyncRunCallback | None = None,
    wait_for_completion: bool = True,
    registry: RegistryABC | None = None,
    resume_build_id: UUID | None = None,
    allow_reference_completion: bool = False,
) -> dict[str, PrefectConcurrentFuture]:
    """Build stardag task DAG(s) using Prefect (sync wrapper for build_aio).

    This is the recommended entry point for building tasks from synchronous code.
    Wraps the async build_aio() function.

    Note:
        This function cannot be called from within an already running event loop.
        If you're in an async context (e.g., inside an async function, or using
        frameworks like Playwright, FastAPI, etc.), use `await build_aio()` instead.

    Args:
        tasks: Root task(s) to build. Can be a single task or a sequence of tasks.
        task_executor: Optional TaskExecutorABC for custom task execution (e.g., Modal)
        fail_mode: How to handle task failures (FAIL_FAST or FAIL_ALL_COMPLETED)
        before_run_callback: Called before each task runs
        on_complete_callback: Called after each task completes
        wait_for_completion: Whether to wait for all tasks to complete
        registry: Registry for tracking task execution
        resume_build_id: Optional build ID to resume.
        allow_reference_completion: Accept a completed task reference's own
            check as its task's completion, also for a task a real class
            registered (see :func:`stardag.build`).

    Returns:
        Dict mapping task IDs to Prefect futures
    """
    try:
        return asyncio.run(
            build_aio(
                tasks,
                task_executor=task_executor,
                fail_mode=fail_mode,
                before_run_callback=before_run_callback,
                on_complete_callback=on_complete_callback,
                wait_for_completion=wait_for_completion,
                registry=registry,
                resume_build_id=resume_build_id,
                allow_reference_completion=allow_reference_completion,
            )
        )
    except RuntimeError as e:
        if "cannot be called from a running event loop" in str(e):
            raise RuntimeError(
                "build() cannot be used from within an already running event loop. "
                "Use 'await build_aio()' instead."
            ) from e
        raise


async def _build_dag_recursive(
    task: BaseTask,
    *,
    run_wrapper: _PrefectTaskRunWrapper,
    task_id_to_future: dict[UUID, PrefectConcurrentFuture | None],
    task_id_to_dynamic_future: dict[UUID, PrefectConcurrentFuture],
    task_id_to_dynamic_deps: dict[UUID, tuple[list[BaseTask], PrefectConcurrentFuture]],
    visited: set[UUID],
) -> PrefectConcurrentFuture | None:
    """Recursively build a stardag task DAG into Prefect flow logic.

    Returns None if the task cannot be scheduled yet due to upstream dynamic deps.
    """
    # A reference (a root, or one a ``requires()`` builds) is scheduled as
    # its hydrated task, read from the build's registry.
    registry = run_wrapper.session.registry
    task = await resolve_refs_aio(task, registry)

    # Cycle detection
    if task.id in visited:
        raise ValueError("Cyclic dependencies detected")

    # Already built
    already_built_future = task_id_to_future.get(task.id, None)
    if already_built_future is not None:
        return already_built_future

    already_built_dynamic_future = task_id_to_dynamic_future.get(task.id, None)
    if already_built_dynamic_future is not None:
        return None

    task_ref = TaskSlug.from_task(task)

    # Recurse dependencies
    dynamic_deps, prev_dynamic_future = task_id_to_dynamic_deps.get(task.id, ([], None))
    upstream_tasks = flatten_task_struct(task.requires()) + dynamic_deps
    upstream_build_results = [
        await _build_dag_recursive(
            dep,
            run_wrapper=run_wrapper,
            task_id_to_future=task_id_to_future,
            task_id_to_dynamic_future=task_id_to_dynamic_future,
            task_id_to_dynamic_deps=task_id_to_dynamic_deps,
            visited=visited | {task.id},
        )
        for dep in upstream_tasks
    ]
    logger.debug(f"Upstream build results: {upstream_build_results}")
    if any(res is None for res in upstream_build_results):
        # Task with dynamic deps upstream
        return None

    if task.has_dynamic_deps():

        @prefect_task(name=f"{task_ref.slug}-dynamic")
        async def stardag_dynamic_task():
            if not await task.complete_aio():
                try:
                    result = await run_wrapper.run(task)
                    if result is None:
                        # Task completed with no dynamic deps
                        logger.debug("Task completed with no dynamic deps")
                        return task.id, None

                    # Check if result is a generator (in-process, can suspend/resume)
                    if hasattr(result, "__next__"):
                        gen: Generator[TaskStruct, None, None] = result  # type: ignore[assignment]
                        requires = next(gen)
                        # References are static only: yielding one fails the
                        # task, before the completeness fast path below.
                        refuse_yielded_references(task, flatten_task_struct(requires))
                        deps = await resolve_refs_aio(
                            flatten_task_struct(requires), registry
                        )
                        completed = [await dep.complete_aio() for dep in deps]
                        logger.debug(f"Initial deps: {deps}, completed: {completed}")
                        while all(completed):
                            logger.debug("All deps complete")
                            requires = next(gen)
                            refuse_yielded_references(
                                task, flatten_task_struct(requires)
                            )
                            deps = await resolve_refs_aio(
                                flatten_task_struct(requires), registry
                            )
                            completed = [await dep.complete_aio() for dep in deps]
                            logger.debug(f"Deps: {deps}, completed: {completed}")

                        await run_wrapper.suspended(task, deps)
                        return task.id, deps
                    else:
                        # Result is TaskStruct (cross-process, task already completed)
                        # Return deps directly - task execution is already done
                        # Cast for type checker - we've verified it's not a generator
                        task_struct: TaskStruct = result  # type: ignore[assignment]
                        refuse_yielded_references(
                            task, flatten_task_struct(task_struct)
                        )
                        deps = await resolve_refs_aio(
                            flatten_task_struct(task_struct), registry
                        )
                        logger.debug(f"Cross-process deps: {deps}")
                        await run_wrapper.suspended(task, deps)
                        return task.id, deps

                except StopIteration:
                    logger.debug("Task completed")
                    await run_wrapper.finished(task)
                    return task.id, None
                except Exception as e:
                    # A yield that cannot be checked or registered (a
                    # yielded reference, a missing external task), or a
                    # generator that raised: the execution fails, as in
                    # ``run`` (which reported its own failures already).
                    await run_wrapper.failed(task, e)
                    raise
            return task.id, None

        extra_deps = [prev_dynamic_future] if prev_dynamic_future is not None else []
        future = stardag_dynamic_task.submit(  # type: ignore
            wait_for=upstream_build_results + extra_deps
        )
        task_id_to_dynamic_future[task.id] = future
        return None

    @prefect_task(name=task_ref.slug)
    async def stardag_task():
        if not await task.complete_aio():
            res = await run_wrapper.run(task)
            if res is not None:
                raise AssertionError(
                    "Tasks with dynamic deps should be executed separately."
                )
        return task.id

    future = stardag_task.submit(wait_for=upstream_build_results)  # type: ignore
    task_id_to_future[task.id] = future
    return future


async def _fail_build(session: ResidentSession, error: BaseException) -> None:
    """Fail an opened build on ``error``, best effort: a failure to say so is
    logged, never raised over ``error``."""
    try:
        await session.finish(
            error if isinstance(error, Exception) else RuntimeError(str(error))
        )
    except Exception as finish_error:
        logger.warning(f"Could not fail build {session.build_id}: {finish_error}")


async def _completed_prefect_future(
    key: UUID, future: PrefectConcurrentFuture, timeout: float | None = None
):
    """Wait for a prefect future and return the key with the future."""
    future.wait(timeout=timeout)
    return key, future


async def create_markdown(task: BaseTask):
    """Create a markdown artifact for a task."""
    output = getattr(task, "output", None)
    if output is None or not callable(output):
        output_uri = "N/A"
    else:
        output_uri = getattr(output(), "uri", "N/A")

    markdown = f"""# {TaskSlug.from_task(task).slug}
**Task id**: `{task.id}`
**Task class**: `{task.__module__}.{task.__class__.__name__}`
**Output URI**: [{output_uri}]({output_uri})
**Task spec**
```dict
{task.model_dump_json(indent=2)}
```
"""

    await create_markdown_artifact(  # type: ignore
        key=format_key(f"{TaskSlug.from_task(task).slug}-spec"),
        description=f"Task spec for {task.id}",
        markdown=markdown,
    )


async def upload_task_on_complete_artifacts(task: BaseTask):
    """Upload artifacts to Prefect Cloud for tasks that implement the special method."""
    if hasattr(task, "prefect_on_complete_artifacts"):
        for artifact in task.prefect_on_complete_artifacts():  # type: ignore[attr-defined]
            await artifact.create()


__all__ = [
    "AsyncRunCallback",
    "build",
    "build_aio",
    "build_flow",
    "create_markdown",
    "upload_task_on_complete_artifacts",
]
