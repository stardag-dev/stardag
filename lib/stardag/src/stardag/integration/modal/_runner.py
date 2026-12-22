"""Default ``RunFunction`` implementation — what runs inside a worker container.

:class:`Runner` executes one task (sync, async, or dynamic-deps generator) and,
when an orchestrator forwarded a build, a plan and an execution, reports that
execution's lifecycle to the registry from inside the worker via
:class:`~._reporter._WorkerLifecycleReporter`. Reporting from here rather than
from the orchestrator is what makes the events independent of the
orchestrator's lifetime — and it is the only option under reactive
scheduling, where there is no resident orchestrator at all.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
import typing

from stardag import BaseTask, TaskStruct, flatten_task_struct
from stardag._core.completed_reference import refuse_yielded_references
from stardag._core.base_task import _has_custom_run, _has_custom_run_aio
from stardag.cancellation import (
    cancellation_scope,
    current_checker as _current_cancellation_checker,
)
from stardag.exceptions import ExecutionCancelled
from stardag.integration.modal._logging import _setup_logging
from stardag.integration.modal._metadata import STARDAG_REACTIVE_ENV
from stardag.integration.modal._protocols import RunFunction
from stardag.integration.modal._reporter import _WorkerLifecycleReporter
from stardag.utils.env import temp_env_vars

from stardag.integration.modal._interruptions import (
    _CANCELLATION,
    _PREEMPTION,
    _TIMEOUT,
    _classify_interruption,
    _declared_function_timeout,
    _platform_signal,
)

logger = logging.getLogger(__name__)


def _is_reactive() -> bool:
    """Whether this worker was spawned by a reactive scheduler tick (read
    inside the env-overrides context)."""
    return os.environ.get(STARDAG_REACTIVE_ENV) == "1"


def _checkpoint_at_yield() -> None:
    """The dynamic-dependency checkpoint, read off the ambient scope.

    Placed here rather than threaded through :meth:`Runner.run` on
    purpose: ``run`` is an override point, and a new parameter on it would
    break every subclass that defines one — the same trade that keeps the
    identity off ``TaskExecutorABC.submit``. The context variable is set
    around ``run()`` by :meth:`Runner.__call__`, so the drivers can ask
    without anybody passing anything.

    A subclass that drives its own generator instead of using these
    simply does not get this checkpoint. It still gets the
    start-of-attempt one and ``stardag.cancellation_requested()``.
    """
    checker = _current_cancellation_checker()
    if checker is not None:
        checker.raise_if_cancelled("dynamic-dependency yield")


class Runner(RunFunction):
    """Default runner implementation with overridable setup/teardown.

    Override ``setup()``/``teardown()``/``run()`` to customize behavior.
    Pass an instance to ``StardagApp(run_function=MyRunner())``.

    Example:

    .. code-block:: python

        class MyRunner(Runner):
            def setup(self, task):
                super().setup(task)
                torch.cuda.set_device(0)

        stardag_app = StardagApp(
            "my-app",
            run_function=MyRunner(),
            ...
        )
    """

    #: This run function keeps the worker rule of reconciliation (see
    #: ``RunFunction``, "The worker rule"; enforced in ``__call__`` and
    #: ``_reporter._require_ref_recorded``).
    keeps_worker_rule = True

    def __init__(self, *, report_lifecycle: bool = True):
        """Initialize the runner.

        Args:
            report_lifecycle: Report the task's lifecycle events
                (started/completed/suspended/failed + artifacts) to the
                registry from inside the worker, when a build id was
                forwarded by the executor and the container has registry
                credentials. See :class:`_WorkerLifecycleReporter`.
        """
        self.report_lifecycle = report_lifecycle

    @property
    def reports_lifecycle(self) -> bool:
        """Whether this runner reports the task lifecycle from the worker,
        which tells the build engine not to (see :class:`RunFunction`)."""
        # getattr: tolerate subclasses overriding __init__ without super()
        return getattr(self, "report_lifecycle", True)

    def setup(self, task: BaseTask) -> None:
        """Optional setup logic before the task runs.

        Per *task*, so it runs again for every input a worker container
        serves. Setup that need only happen once per container belongs in
        ``StardagApp(container_setup=...)`` instead — it runs before this.
        """
        _setup_logging()

    def teardown(self, task: BaseTask, exception: BaseException | None) -> None:
        """Optional teardown logic after the task runs.

        ``exception`` widened from ``Exception`` when the runner started
        catching ``BaseException``: a task killed by a platform interrupt
        is exactly the case where teardown matters most, and it used to
        bypass this hook entirely. Overrides typed against the narrower
        signature keep working — the value is only ever passed in.
        """
        if exception:
            logger.error(f"Task {repr(task)} raised an exception: {repr(exception)}")

    def __call__(
        self, task: BaseTask, *, env_overrides: dict[str, str] | None = None
    ) -> None | TaskStruct:
        """Core logic to execute a single task.

        Returns ``None`` when the task completed, or a ``TaskStruct`` of
        dynamic dependencies that were not yet complete (idempotent
        re-execution pattern — see ``run``).

        Args:
            task: The task instance to execute.
            env_overrides: Optional environment variable overrides (selected by
                the ``worker_selector`` — see :data:`WorkerSelection`). When
                provided, they are set temporarily around the ``run`` call and
                the previous environment is restored afterwards.
        """
        # getattr: tolerate subclasses overriding __init__ without super()
        result: None | TaskStruct = None
        exception: BaseException | None = None
        # Started here, not just before ``run()``: this is compared against
        # the *function's* timeout, and the backend's clock started earlier
        # still (container startup and input deserialisation are inside its
        # window and outside ours). Everything between here and ``run()``
        # — a user ``setup()`` that loads a model, the start report's HTTP
        # call — would otherwise be time the comparison does not see, and
        # understating elapsed time makes a real timeout read as a
        # preemption.
        started_at = time.monotonic()
        try:
            self.setup(task)
            # All lifecycle reporting happens inside the env-overrides
            # context — the selector's env, the build's settings and the
            # framework's identifiers — so a yield walks the children under
            # the build's settings exactly as run() sees them. (Caveat:
            # stardag's config/registry providers cache on first access —
            # registry connection settings come from the container's process
            # environment, i.e. deployment secrets, not overrides.)
            with temp_env_vars(env_overrides or {}):
                # getattr: tolerate subclasses overriding __init__ w/o super()
                reporter: _WorkerLifecycleReporter | None = None
                if getattr(self, "report_lifecycle", True):
                    try:
                        reporter = _WorkerLifecycleReporter.create(task, env_overrides)
                    except Exception:
                        # Best-effort contract covers creation too: a broken
                        # registry config must not fail a task before it runs.
                        logger.exception(
                            "Worker lifecycle reporter creation failed; "
                            "running without lifecycle reporting."
                        )
                if reporter is None and _is_reactive():
                    # The worker rule (``_reporter._require_ref_recorded``):
                    # a reactive tick may end an execution whose ref never
                    # reached the ledger and re-drive the task, so a worker
                    # that cannot report its start must not run it.
                    raise ExecutionCancelled(
                        "This reactive execution cannot report its start "
                        "(no lifecycle reporter), so it does not run the "
                        "task; the scheduler re-drives it."
                    )
                if reporter is not None:
                    reporter.started()
                    # Checkpoint one: is this execution still the one the
                    # task is waiting for?
                    #
                    # **It costs one registry read per attempt.** The
                    # start report answers half the question for free —
                    # a start naming a superseded execution is refused
                    # and the reporter records that — but a *successful*
                    # start says nothing about whether the build is still
                    # running, which is the commoner way to stop being
                    # wanted. So on the ordinary path this asks. Dropping
                    # ``force`` would not save it either: the checker is
                    # built per attempt, so it has never asked and the
                    # throttle has nothing to reuse.
                    #
                    # Raised from here, outside the try below, so the
                    # end-of-attempt classifier never sees it: a
                    # cancelled execution reports nothing. Teardown still
                    # runs.
                    reporter.cancellation.raise_if_cancelled(
                        "start of attempt", force=True
                    )
                function_timeout = _declared_function_timeout(env_overrides)
                try:
                    # The scope the generator drivers and the user-facing
                    # ``stardag.cancellation_requested()`` read from. None
                    # when nothing reports lifecycle, which disables the
                    # checkpoints rather than breaking them.
                    with cancellation_scope(
                        reporter.cancellation if reporter is not None else None
                    ):
                        result = self.run(task)
                except ExecutionCancelled:
                    # A clean stop, not an end of attempt: no output was
                    # written and nothing is reported -- not a failure,
                    # not an interruption, not a completion. The build
                    # that wanted this task either does not exist any more
                    # or is running it somewhere else, and either way the
                    # honest record is the one already there.
                    #
                    # Re-raised rather than returned. Returning normally
                    # makes the backend call *succeed*, and a scheduler
                    # probing a succeeded call whose target is missing
                    # reads it as "the worker wrote it, eventual
                    # consistency" and records a completion for output
                    # that does not exist. An ordinary Exception leaving
                    # the container is a failed call, which is both true
                    # and recoverable -- and in the cases that get here,
                    # nothing is left probing it anyway.
                    logger.warning(
                        f"Execution of task {task.id} stopped at a "
                        "cooperative cancellation checkpoint; no output "
                        "written and no completion reported."
                    )
                    raise
                except BaseException as e:
                    kind = self._report_end_of_attempt(
                        task,
                        e,
                        reporter=reporter,
                        elapsed_seconds=time.monotonic() - started_at,
                        function_timeout_seconds=function_timeout,
                    )
                    # _PREEMPTION is returned only for
                    # ResumableInterruption, always an ordinary Exception —
                    # the isinstance is a guard so a future classification
                    # change cannot silently start substituting a
                    # KeyboardInterrupt for some other BaseException.
                    if kind == _PREEMPTION and isinstance(e, Exception):
                        # The task raised ``sd.ResumableInterruption`` — an
                        # ordinary Exception, deliberately, so it does not
                        # slip past the user's own error handling. But an
                        # ordinary exception leaving the container is a
                        # *task failure* to the execution backend, which
                        # will not restart the input for it. A BaseException
                        # escaping reads as a crashed container, which it
                        # will. Translating here is what makes
                        # "raise sd.ResumableInterruption" mean what it says.
                        raise KeyboardInterrupt(f"Task asked to be resumed: {e}") from e
                    raise
                if reporter is not None:
                    if result is None:
                        reporter.completed()
                    else:
                        reporter.suspended(result)
        except BaseException as e:
            exception = e
            raise
        finally:
            self.teardown(task, exception)
        return result

    def _report_end_of_attempt(
        self,
        task: BaseTask,
        exception: BaseException,
        *,
        reporter: "_WorkerLifecycleReporter | None",
        elapsed_seconds: float,
        function_timeout_seconds: float | None,
    ) -> str | None:
        """Record what ended this attempt — or deliberately record nothing.

        Returns the classification, which the caller needs in order to
        choose how the exception leaves the container (see ``__call__``).

        **What each outcome writes, and why:**

        - **The task asked to be resumed and no restart is coming** (a
          function timeout, or a cancel). Reports ``TASK_INTERRUPTED``,
          which releases the claim so a scheduler can start the task
          again — the only case where nothing else can recover it, since
          after a timeout fires the call is dead whatever the container
          does next. A *cancel* reports too: the worker cannot tell the
          two apart, and the registry — which issued the cancel — refuses
          the transition on a task it has already cancelled, so guessing
          here would only get it wrong in the other direction.
        - **The task asked to be resumed and the backend will restart it**
          (a preemption). Reports ``TASK_PREEMPTED``, which changes no
          status and keeps the claim: the exception is on its way out, an
          escaping ``BaseException`` reads as a crashed container, and
          Modal restarts the same call id in a few seconds. A *terminal*
          event here would replace that with a slower scheduler respawn
          and release a claim the restart is about to need — but recording
          the preemption costs neither. What it buys is that the restart
          is now expected by somebody: without it, a restart that never
          arrives is indistinguishable from a task running happily, and
          the build waits out the whole claim.
        - **A raw platform interruption** the task did not catch. Records
          nothing. It had no plan for being interrupted, so the right end
          state is a failure under the ordinary attempt budget — which is
          exactly what happens when the worker says nothing and the
          execution dies.
        """
        kind = _classify_interruption(
            exception,
            elapsed_seconds=elapsed_seconds,
            function_timeout_seconds=function_timeout_seconds,
        )
        if reporter is None:
            return kind
        if kind is None:
            if isinstance(exception, Exception):
                reporter.failed(exception)
            else:
                logger.warning(
                    f"Task {task.id} ended with {type(exception).__name__}, "
                    "which is neither an ordinary failure nor a recognised "
                    "platform interruption; reporting nothing and letting "
                    "it propagate."
                )
            return kind
        if kind == _TIMEOUT:
            # Three situations reach here, and the message must claim only
            # what its evidence supports — naming a timeout that was never
            # observed is an assertion the worker is in no position to
            # make, and it is what sent the last investigation down the
            # wrong path.
            signal = _platform_signal(exception)
            if signal is not None:
                # Known from the exception: the platform ended it, and no
                # restart is coming. Whether that was the function timeout
                # or a deliberate cancel is not knowable here, and does not
                # need to be — see ``_classify_interruption``.
                detail = (
                    f"after the platform ended its execution "
                    f"({type(signal).__name__}, {elapsed_seconds:.1f}s in)"
                )
            elif function_timeout_seconds is not None:
                detail = (
                    f"{elapsed_seconds:.1f}s in, which is near or past its "
                    f"worker function's {function_timeout_seconds}s timeout"
                )
            else:
                detail = (
                    f"{elapsed_seconds:.1f}s in; the worker function "
                    "declares no timeout, so whether one fired is unknown "
                    "and the interruption is reported to be safe"
                )
            logger.warning(
                f"Task {task.id} checkpointed and asked to be resumed "
                f"{detail}. Reporting an interruption: nothing restarts an "
                "input the platform has finished with, so a scheduler tick "
                "has to."
            )
            reporter.interrupted(f"Task checkpointed and asked to be resumed {detail}")
            return kind
        if kind == _CANCELLATION:
            # A raw platform interruption the task did not catch, or a
            # deliberate cancel. Recording nothing is right for both: a
            # cancel is already owned by whoever issued it, and an uncaught
            # interruption means the task had no plan for one — so it should
            # end up a failure under the ordinary attempt budget, which is
            # what happens when the execution dies unreported.
            logger.info(
                f"Execution of task {task.id} was interrupted or cancelled "
                f"after {elapsed_seconds:.1f}s without the task asking to be "
                "resumed. Recording nothing; if this task is meant to "
                "survive interruptions, catch MODAL_INTERRUPTIONS and raise "
                "stardag.ResumableInterruption."
            )
            return kind
        detail = (
            f"after being preempted {elapsed_seconds:.1f}s in; the "
            "execution backend restarts this input itself"
        )
        logger.warning(
            f"Task {task.id} checkpointed and asked to be resumed {detail}. "
            "Letting the interrupt propagate so that restart happens — "
            "faster than a reschedule, and it keeps the execution claim. "
            "Recording the preemption, which releases nothing: it is what "
            "makes a restart that never arrives visible."
        )
        reporter.preempted(f"Task checkpointed and asked to be resumed {detail}")
        return kind

    def run(self, task: BaseTask) -> None | TaskStruct:
        """Default run logic — handles sync, async, and dynamic deps tasks.

        Dispatch policy:

        - **Async-only** (``run_aio`` defined, ``run`` not overridden):
          async generator ``run_aio`` is driven via ``_drive_async_generator``;
          otherwise ``asyncio.run(task.run_aio())``.
        - **Sync-only and dual** (``run`` defined, with or without ``run_aio``):
          ``task.run()`` is called. If it returns a sync generator it is
          driven via ``_drive_sync_generator``. Dual tasks intentionally
          prefer the sync path here because the Modal worker invocation is
          itself synchronous — if you need async execution for a dual task,
          implement it in ``run()`` (e.g. via ``asyncio.run`` internally).

        Generators cannot be serialized across the Modal boundary, so we
        mirror ``_run_task_in_process``: drive forward while yielded batches
        are fully complete, and at the first yield with any incomplete dep
        return the entire yielded ``TaskStruct``. The ``ModalTaskExecutor``
        builds those deps (filtering for incomplete ones) and re-invokes this
        function — on re-execution the generator advances past the
        now-complete batch.
        """
        has_run_aio = _has_custom_run_aio(task)
        has_run = _has_custom_run(task)

        if has_run_aio and not has_run:
            # Async-only task
            if inspect.isasyncgenfunction(type(task).run_aio):
                return asyncio.run(_drive_async_generator(task))
            asyncio.run(task.run_aio())
            return None

        # Sync (or dual) task — run and drive generator if returned.
        # Dual tasks deliberately take the sync path; see method docstring.
        return _drive_sync_generator(task.run(), task)


def _drive_sync_generator(
    result: None | typing.Generator[TaskStruct, None, None] | TaskStruct,
    task: BaseTask,
) -> None | TaskStruct:
    """Drive a sync generator result for idempotent re-execution.

    Advances the generator past yield batches whose deps are all complete.
    Stops at the first yield with any incomplete dep and returns **all** of
    that yield's deps — including the already-complete ones, which the
    caller is expected to filter out when scheduling. If the generator
    completes, returns ``None``.

    The returned ``TaskStruct`` is the yielded one **flattened** to a tuple
    of tasks, not its original shape: a task that yields a nested structure
    (a list of lists, a dict of tasks) gets a flat tuple of the same tasks
    back. Nothing downstream needs the nesting — the build engine flattens
    to schedule — and the flat form is what survives the Modal boundary.

    If ``result`` is ``None`` (no dynamic deps) returns ``None``. If
    ``result`` is already a ``TaskStruct`` (unusual but possible when a
    user's ``run()`` returns deps directly) it is returned as-is.

    A yielded completed task reference raises
    :class:`~stardag.exceptions.ReferenceYieldedError` before any
    completeness check: references are static only, so the error fails
    ``task``. One deeper in a yielded task's closure is refused by the
    yield's discovery walk (the reporter's).
    """
    if result is None:
        return None
    if not hasattr(result, "__next__"):
        # Already a TaskStruct (unusual, but handle it)
        return typing.cast(TaskStruct, result)

    gen = typing.cast(typing.Generator[TaskStruct, None, None], result)
    try:
        while True:
            yielded = next(gen)
            # One cooperative checkpoint per yield, *before* acting on
            # what was yielded: a cancelled build should not pay for the
            # completeness checks below, and above all should not reach
            # the caller's ``suspended()``, which registers these deps as
            # children and spawns them. Throttled, so a generator that
            # fast-forwards over many complete batches makes at most one
            # registry call per interval.
            _checkpoint_at_yield()
            deps = flatten_task_struct(yielded)
            refuse_yielded_references(task, deps)
            incomplete = [dep for dep in deps if not dep.complete()]
            if incomplete:
                return tuple(deps)
    except StopIteration:
        return None


async def _drive_async_generator(task: BaseTask) -> None | TaskStruct:
    """Drive an async generator ``run_aio`` for idempotent re-execution.

    Same contract as ``_drive_sync_generator``: advances past fully-complete
    yield batches and returns the first batch that contains any incomplete
    dep, flattened to a tuple of tasks and including the already-complete
    ones. Returns ``None`` when the generator finishes. Completion is checked
    with ``complete_aio()``: this runs inside an event loop, where an
    async-only task's sync ``complete()`` refuses to run. A yielded
    completed task reference raises
    :class:`~stardag.exceptions.ReferenceYieldedError`, as in the sync
    driver.
    """
    agen = typing.cast(
        typing.AsyncGenerator[TaskStruct, None],
        task.run_aio(),  # type: ignore[assignment]
    )
    # No `except StopAsyncIteration` here, unlike the sync driver's
    # `except StopIteration`: `async for` consumes the generator's
    # exhaustion itself and never propagates it, so such a handler could
    # not do the job it appears to do. The only way to reach it would be a
    # StopAsyncIteration raised by the loop *body* — `complete()`, say —
    # and swallowing that would return None, which the caller reads as
    # "task completed" and reports as such. An error must propagate
    # instead. (A generator that raises it internally already surfaces as
    # RuntimeError, so that path never reached the handler either.)
    async for yielded in agen:
        # See the sync driver: one checkpoint per yield, before the
        # completeness checks and before anything registers children.
        _checkpoint_at_yield()
        deps = flatten_task_struct(yielded)
        refuse_yielded_references(task, deps)
        incomplete = [dep for dep in deps if not await dep.complete_aio()]
        if incomplete:
            return tuple(deps)
    return None


_default_run = Runner()
