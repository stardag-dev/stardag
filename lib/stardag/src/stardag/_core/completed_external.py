"""Completed external tasks: depend on an asset that Stardag never builds.

A :class:`CompletedExternalTaskABC` stands for an asset that another system
produces (a table loaded elsewhere, files a vendor delivers). It is an
ordinary task in every respect but two:

- Its parameters identify the asset (a full URI, a table name), and its id
  comes from them by the usual parameter hashing. Two tasks naming the same
  asset have the same id; different assets have different ids.
- It is never run. It has no upstreams, ``run()`` raises
  :class:`~stardag.exceptions.TaskNotRunnableError`, and its ``complete()``
  either returns True or raises
  :class:`~stardag.exceptions.ExternalTaskIncompleteError`. A build checks
  completeness at discovery, so a missing asset fails the build there,
  before anything that depends on it runs (or, yielded from a ``run()``,
  fails the yielding task).

Contrast :class:`~stardag.CompletedTaskReferenceABC`, which names a task
that *was* built (here or elsewhere) by its task id, for when its class is
gone.
"""

from __future__ import annotations

import abc
import asyncio
from typing import Any, ClassVar, NoReturn

from pydantic import model_validator
from typing_extensions import final

from stardag._core.base_task import BaseTask
from stardag.exceptions import ExternalTaskIncompleteError, TaskNotRunnableError


def _has_custom(task: "CompletedExternalTaskABC", name: str) -> bool:
    return getattr(type(task), name) is not getattr(CompletedExternalTaskABC, name)


def _check_implements_check(cls: type) -> None:
    """Raise if a concrete external task class implements neither
    ``_complete()`` nor ``_complete_aio()``. A module-level function so the
    validator naming it pickles by reference."""
    if cls is CompletedExternalTaskABC:
        raise TypeError(
            "CompletedExternalTaskABC is abstract: subclass it and implement "
            "_complete() or _complete_aio()."
        )
    for name in ("complete", "complete_aio"):
        if getattr(cls, name) is not getattr(CompletedExternalTaskABC, name):
            raise TypeError(
                f"External task class '{cls.__name__}' does not use "
                f"CompletedExternalTaskABC.{name}(): it overrides it, or a base "
                f"class listed before CompletedExternalTaskABC (such as "
                f"sd.Task) provides its own. Implement _complete() or "
                f"_complete_aio() instead, and list CompletedExternalTaskABC "
                f"before any other task class."
            )
    if abc.ABC in cls.__bases__:
        return
    implemented = any(
        ("_complete" in c.__dict__ or "_complete_aio" in c.__dict__)
        for c in cls.__mro__
        if c is not CompletedExternalTaskABC
    )
    if not implemented:
        raise TypeError(
            f"External task class '{cls.__name__}' must implement _complete() "
            "or _complete_aio(): it is never run, so whether its asset exists "
            "is the only thing a build can check."
        )


class CompletedExternalTaskABC(BaseTask, abc.ABC):
    """An asset that Stardag never builds, as a task a DAG depends on.

    Subclass it with the parameters that identify the asset (a full URI, a
    table name, a partition), and say how it is checked and, optionally,
    loaded:

    - implement :meth:`_complete` or :meth:`_complete_aio` (one is enough;
      the other delegates to it), returning whether the asset exists;
    - to make it loadable, also subclass :class:`~stardag.LoadableTask` and
      implement ``load()`` (or ``load_aio()``): it then satisfies
      ``sd.TaskLoads[T]``.

    Its id comes from its parameters like any task's, and it registers like
    any task. It is never run and has no upstreams. :meth:`complete` is
    final: it returns True when the asset exists and otherwise raises
    :class:`~stardag.exceptions.ExternalTaskIncompleteError`, so a build
    holding a missing asset fails when discovery checks it, before anything
    runs that depends on it. One yielded from a ``run()`` is discovered only
    then, and fails the yielding task (subject to its retry policy).
    ``complete()`` must stay this class's: a subclass that overrides it, or
    lists another task class (such as ``sd.Task``) first, is refused at
    construction.

    For a task that *was* built, whose class is gone, use
    :class:`~stardag.CompletedTaskReferenceABC` instead: it keeps the built
    task's id.

    Example:

    ```python
    import stardag as sd

    TABLES = {"warehouse.prices": [101.5, 99.0]}  # stands in for a database

    class Table(sd.CompletedExternalTaskABC, sd.LoadableTask[list[float]]):
        name: str

        def _complete(self) -> bool:
            return self.name in TABLES

        def load(self) -> list[float]:
            return TABLES[self.name]

    prices = Table(name="warehouse.prices")
    assert prices.id == Table(name="warehouse.prices").id
    assert prices.complete() and prices.load() == [101.5, 99.0]
    ```
    """

    __stardag_abstract__: ClassVar[bool] = True

    @model_validator(mode="before")
    @classmethod
    def _require_check_implementation(cls, data: Any) -> Any:
        _check_implements_check(cls)
        return data

    @final
    def requires(self) -> None:
        """An external task has no upstreams."""
        return None

    def run(self) -> NoReturn:
        raise TaskNotRunnableError(type(self).__name__, str(self.id))

    async def run_aio(self) -> NoReturn:
        raise TaskNotRunnableError(type(self).__name__, str(self.id))

    def _incomplete(self) -> ExternalTaskIncompleteError:
        return ExternalTaskIncompleteError(type(self).__name__, str(self.id))

    @final
    def complete(self) -> bool:
        """True when the asset exists; raises
        :class:`~stardag.exceptions.ExternalTaskIncompleteError` otherwise."""
        if not self._complete():
            raise self._incomplete()
        return True

    @final
    async def complete_aio(self) -> bool:
        """Asynchronously, :meth:`complete`."""
        if not await self._complete_aio():
            raise self._incomplete()
        return True

    def _complete(self) -> bool:
        """Whether the asset exists.

        Implement this or :meth:`_complete_aio`. If only ``_complete_aio()``
        is implemented, this runs it via ``asyncio.run()`` (and raises
        ``RuntimeError`` from inside a running event loop).
        """
        if _has_custom(self, "_complete_aio") and not _has_custom(self, "_complete"):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return asyncio.run(self._complete_aio())
            raise RuntimeError(
                f"Cannot call {type(self).__name__}.complete() from within an "
                "async context when only _complete_aio() is implemented. Use "
                "'await task.complete_aio()' instead."
            )
        raise NotImplementedError(
            f"{type(self).__name__} must implement _complete() or _complete_aio()"
        )

    async def _complete_aio(self) -> bool:
        """Asynchronously, whether the asset exists. Delegates to
        :meth:`_complete` unless overridden."""
        if _has_custom(self, "_complete") and not _has_custom(self, "_complete_aio"):
            return self._complete()
        raise NotImplementedError(
            f"{type(self).__name__} must implement _complete() or _complete_aio()"
        )
