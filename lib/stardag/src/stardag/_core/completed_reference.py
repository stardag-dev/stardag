"""Completed task references: depend on a task that is already built, by id.

A :class:`CompletedTaskReferenceABC` names a task that was built (here or
elsewhere) by its task id, and stands in for it in a DAG when the class that
produced it is gone or no longer validates its stored body:

- Its task id *is* the referenced id, and its hash-mode dump is
  ``{"id": task_id}`` — exactly what the real task contributes to a
  parent's hash — so a downstream task has the same id whether it is given
  the reference or the real task.
- It is never run. It has no upstreams, a build checks its ``complete()``
  before registering or running anything, and an incomplete reference fails
  the build up front (:class:`~stardag.exceptions.ReferenceIncompleteError`).
  ``run()`` raises :class:`~stardag.exceptions.TaskNotRunnableError`.
- It is an ordinary, importable task class: its instance body is its own
  fields plus its class, so a worker rehydrates it like any task (a
  downstream ``run()`` can call ``ref.load()`` there). The registry records
  it as an instance of the referenced task, flagged as a reference.

Unlike :class:`~stardag.TaskRef` (``MyTask.ref(...)``), it does not need the
class that produced the task: it is resolved to nothing, and the
implementation says how to check and (optionally) load the output.

For an asset that never was a Stardag task, use
:class:`~stardag.CompletedExternalTaskABC`: it has no task id to keep, and
its parameters identify it.
"""

from __future__ import annotations

import abc
import asyncio
from functools import cached_property
from collections.abc import Collection, Iterable
from typing import Annotated, Any, ClassVar, NoReturn
from uuid import UUID

from pydantic import SerializationInfo, model_validator
from typing_extensions import final

from stardag._core.base_task import BaseTask
from stardag.base_model import StardagField
from stardag.exceptions import TaskNotRunnableError


def _has_custom_complete(task: "CompletedTaskReferenceABC") -> bool:
    return type(task).complete is not CompletedTaskReferenceABC.complete


def _has_custom_complete_aio(task: "CompletedTaskReferenceABC") -> bool:
    return type(task).complete_aio is not CompletedTaskReferenceABC.complete_aio


def _check_implements_complete(cls: type) -> None:
    """Raise if a concrete reference class implements neither ``complete()``
    nor ``complete_aio()``. Checked at construction, as ``run()`` is (see
    ``stardag._core.base_task._check_implements_run``); a module-level
    function so the validator naming it pickles by reference."""
    if cls is CompletedTaskReferenceABC:
        raise TypeError(
            "CompletedTaskReferenceABC is abstract: subclass it and implement "
            "complete() or complete_aio()."
        )
    if abc.ABC in cls.__bases__:
        return
    implemented = any(
        ("complete" in c.__dict__ or "complete_aio" in c.__dict__)
        for c in cls.__mro__
        if c is not CompletedTaskReferenceABC and c is not BaseTask
    )
    if not implemented:
        raise TypeError(
            f"Reference class '{cls.__name__}' must implement complete() or "
            "complete_aio(): a reference is never run, so its completeness is "
            "the only thing a build can check."
        )


def is_reference(task: Any) -> bool:
    """Whether ``task`` is a completed task reference."""
    return isinstance(task, CompletedTaskReferenceABC)


def refuse_yielded_references(
    yielder: BaseTask,
    yielded: Iterable[Any],
    *,
    static_references: Collection[UUID] = frozenset(),
) -> None:
    """Raise :class:`~stardag.exceptions.ReferenceYieldedError` if ``yielder``
    yielded a completed task reference that is not one of the build's
    ``static_references``.

    References are static only: one the build declared statically (in its
    static plan or as a root, so checked before anything ran) may be
    yielded again; any other is refused. Every driver of a yield calls this
    on the yielded batch before anything else, a completion fast path
    included, so the error fails the yielding task. A driver that does not
    know the build's static plan (a Modal worker, a process-pool
    subprocess) passes none, and refuses every yielded reference.

    Only the batch itself is checked: a reference deeper in the closure of
    an incomplete yielded task is refused by the yield's discovery walk
    (``walk_aio(..., yielded_by=...)``) by the same rule. One under a
    complete yielded task is never expanded there, so never checked.
    """
    from stardag.exceptions import ReferenceYieldedError

    for task in yielded:
        if is_reference(task) and task.id not in static_references:
            raise ReferenceYieldedError(
                type(yielder).__name__, type(task).__name__, str(task.id)
            )


class CompletedTaskReferenceABC(BaseTask, abc.ABC):
    """A reference to a completed task, by task id, that a DAG depends on in
    its place.

    Subclass it to say how the referenced output is checked and, optionally,
    loaded:

    - implement :meth:`complete` or :meth:`complete_aio` (one is enough; the
      other delegates to it);
    - to make it loadable, also subclass :class:`~stardag.LoadableTask` and
      implement ``load()`` (or ``load_aio()``): it then satisfies
      ``sd.TaskLoads[T]``, and fits any field that takes one.

    ``task_id`` is the only field that determines the id: the id *is*
    ``task_id``, and a downstream task has the same id whether it depends
    on the reference or on the real task. Every other field (``description``,
    and any you add, such as a URI or a table name) is carried in the
    instance body, so a worker rehydrates it, but changes no id.

    A reference is never run and has no upstreams. Every build checks its
    completeness before registering or running anything, and refuses to
    start if a reference is not complete
    (:class:`~stardag.exceptions.ReferenceIncompleteError`).

    A reference is static only: declare it in a ``requires()`` (or a field
    one returns), or pass it as a build root. A ``run()`` that yields one
    the build did not declare statically, directly or in the closure of
    what it yields, fails with
    :class:`~stardag.exceptions.ReferenceYieldedError`.

    Use it for a task that was built, here or elsewhere, when the class that
    produced it is gone or no longer validates its stored body
    (``MyTask.ref(...)`` needs the class). For an asset that never was a
    Stardag task, use :class:`~stardag.CompletedExternalTaskABC`.
    Registering a build that holds a reference needs a registry that
    supports them; an older one is refused with
    :class:`~stardag.exceptions.ReferencesUnsupportedError`.

    Example:

    ```python
    import stardag as sd

    # Where the removed task's outputs live, by URI (stands in for storage).
    OUTPUTS = {"s3://bucket/scores/2025.json": [3, 7]}

    class OldScores(sd.CompletedTaskReferenceABC, sd.LoadableTask[list]):
        uri: str

        def complete(self) -> bool:
            return self.uri in OUTPUTS

        def load(self) -> list:
            return OUTPUTS[self.uri]

    ref = OldScores(
        task_id="6f1c2c62-1f5c-5a0e-9b8e-3a4f0e1d2c3b",
        uri="s3://bucket/scores/2025.json",
    )
    assert ref.id == ref.task_id
    assert ref.complete() and ref.load() == [3, 7]
    ```
    """

    __stardag_abstract__: ClassVar[bool] = True

    task_id: UUID
    """The referenced task id: this task's id."""

    description: Annotated[str | None, StardagField(significant=False)] = None
    """What is referenced, for a human reader. Not part of the id."""

    @model_validator(mode="before")
    @classmethod
    def _require_complete_implementation(cls, data: Any) -> Any:
        _check_implements_complete(cls)
        return data

    @cached_property
    def id(self) -> UUID:
        """The task id: ``task_id``, the referenced task's id."""
        return self.task_id

    def _hash_mode_finalize(self, data: dict[str, Any], info: SerializationInfo) -> Any:
        """The hash-mode dump is the referenced task's: ``{"id": task_id}``."""
        # NOTE: stringified to match serialization mode "json".
        return {"id": str(self.task_id)}

    @final
    def requires(self) -> None:
        """A reference has no upstreams."""
        return None

    def run(self) -> NoReturn:
        raise TaskNotRunnableError(type(self).__name__, str(self.task_id))

    async def run_aio(self) -> NoReturn:
        raise TaskNotRunnableError(type(self).__name__, str(self.task_id))

    def complete(self) -> bool:
        """Whether the referenced output exists.

        Implement this or :meth:`complete_aio`. If only ``complete_aio()``
        is implemented, this runs it via ``asyncio.run()`` (and raises
        ``RuntimeError`` from inside a running event loop).
        """
        if _has_custom_complete_aio(self) and not _has_custom_complete(self):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return asyncio.run(self.complete_aio())
            raise RuntimeError(
                f"Cannot call {type(self).__name__}.complete() from within an "
                "async context when only complete_aio() is implemented. Use "
                "'await task.complete_aio()' instead."
            )
        raise NotImplementedError(
            f"{type(self).__name__} must implement complete() or complete_aio()"
        )

    async def complete_aio(self) -> bool:
        """Asynchronously, whether the referenced output exists. Delegates to
        :meth:`complete` unless overridden."""
        if _has_custom_complete(self) and not _has_custom_complete_aio(self):
            return self.complete()
        raise NotImplementedError(
            f"{type(self).__name__} must implement complete() or complete_aio()"
        )
