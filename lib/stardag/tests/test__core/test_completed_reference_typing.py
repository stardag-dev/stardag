# pyright: reportUnnecessaryTypeIgnoreComment=true
"""Static typing of ``sd.CompletedTaskReferenceABC`` and
``sd.CompletedExternalTaskABC``, checked by pyright
(pre-commit runs it over ``tests``). Each ``assert_type`` must hold, and
each negative case must be an error: its ``pyright: ignore`` would otherwise
be reported as unnecessary (``reportUnnecessaryTypeIgnoreComment``).
"""

from typing import assert_type
from uuid import UUID

import stardag as sd

sd.auto_namespace(__name__)

ID = UUID("6f1c2c62-1f5c-5a0e-9b8e-3a4f0e1d2c3b")


class IntReference(sd.CompletedTaskReferenceABC, sd.LoadableTask[int]):
    """Loadable: satisfies ``sd.TaskLoads[int]``."""

    def complete(self) -> bool:
        return True

    def load(self) -> int:
        return 1


class CheckOnly(sd.CompletedTaskReferenceABC):
    """Not loadable: fits only a field taking any task."""

    def complete(self) -> bool:
        return True


class NeedsInt(sd.Task[float]):
    number: sd.TaskLoads[int]

    def run(self) -> None:
        self._save(float(self.number.load()))


class NeedsStr(sd.Task[float]):
    text: sd.TaskLoads[str]

    def run(self) -> None:
        self._save(float(len(self.text.load())))


class AnyUpstream(sd.Task[str]):
    upstream: sd.SubClass[sd.BaseTask]

    def run(self) -> None:
        self._save("x")


class OverridesRequires(sd.CompletedTaskReferenceABC):
    def complete(self) -> bool:
        return True

    def requires(self) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        return None


class IntExternal(sd.CompletedExternalTaskABC, sd.LoadableTask[int]):
    uri: str

    def _complete(self) -> bool:
        return True

    def load(self) -> int:
        return 1


class OverridesComplete(sd.CompletedExternalTaskABC):
    def complete(self) -> bool:  # pyright: ignore[reportIncompatibleMethodOverride]
        return True


def check_types() -> None:
    external = IntExternal(uri="s3://b/k")
    assert_type(external.load(), int)
    NeedsInt(number=external)
    NeedsStr(text=external)  # pyright: ignore[reportArgumentType]

    ref = IntReference(task_id=ID)
    assert_type(ref.load(), int)
    assert_type(ref.id, UUID)
    assert_type(ref.task_id, UUID)
    NeedsInt(number=ref)
    AnyUpstream(upstream=ref)
    AnyUpstream(upstream=CheckOnly(task_id=ID))

    # Rejected where the loaded type does not match, or there is none.
    NeedsStr(text=ref)  # pyright: ignore[reportArgumentType]
    NeedsInt(number=CheckOnly(task_id=ID))  # pyright: ignore[reportArgumentType]


def test_typing_module_imports() -> None:
    """The checks above are static; this only keeps the module collected."""
    assert callable(check_types)
