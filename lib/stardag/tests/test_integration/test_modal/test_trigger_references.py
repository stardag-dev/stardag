"""``build_trigger`` with completed task references among its roots: a
reference root beside another construction of its task id is a conflict at
the trigger, and the settings guard the root check needs is entered only
when there is a reference root. Modal is stubbed (``modal_function_stub``)
and the registry is in memory."""

from __future__ import annotations

import pytest

try:
    import modal  # noqa: F401
except ImportError:
    pytest.skip("Skipping modal tests (import not available)", allow_module_level=True)

import stardag as sd
from stardag.build._settings import settings_applied
from stardag.integration.modal import FunctionSettings, StardagApp
from stardag.integration.modal._payload import from_task_payloads
from stardag.registry import registry_provider
from stardag.testing import InMemoryRegistry
from stardag.utils.testing.helper_tasks import SyncOnlyTask

from tests.test_build.test_completed_references import (
    ROWS,
    AddOne,
    Produced,
    ProducedReference,
    Row,
)
from tests.test_integration.test_modal._app_helpers import _make_image


@pytest.fixture(autouse=True)
def _rows():
    ROWS.clear()
    yield
    ROWS.clear()


def _app() -> StardagApp:
    return StardagApp(
        "test-trigger-references",
        builder_settings=FunctionSettings(image=_make_image()),
        worker_settings={"default": FunctionSettings(image=_make_image())},
    )


def test_a_reference_root_beside_the_real_task_conflicts(
    modal_function_stub, default_in_memory_fs_target
):
    real = Produced(value=1)
    real.target().save(1)
    ref = ProducedReference(task_id=real.id, uri=real.target().uri)
    registry = InMemoryRegistry()
    with registry_provider.override(registry):
        with pytest.raises(sd.InstanceConflictError, match="completed task reference"):
            _app().build_trigger([ref, AddOne(upstream=real)])
    assert registry.builds == {}
    assert "op" not in modal_function_stub


def test_two_different_reference_roots_to_one_id_conflict(
    modal_function_stub, default_in_memory_fs_target
):
    ROWS["k"] = 1
    real = Produced(value=2)
    a, b = Row(task_id=real.id, key="k"), Row(task_id=real.id, key="k", description="x")
    with registry_provider.override(InMemoryRegistry()):
        with pytest.raises(sd.InstanceConflictError):
            _app().build_trigger([a, b, SyncOnlyTask(name="other")])


def test_a_complete_reference_root_is_dropped_from_the_payload(
    modal_function_stub, default_in_memory_fs_target
):
    ROWS["k"] = 1
    root = SyncOnlyTask(name="trigger-with-reference-root")
    registry = InMemoryRegistry()
    with registry_provider.override(registry):
        result = _app().build_trigger(
            [Row(task_id=Produced(value=3).id, key="k"), root]
        )
    assert registry.builds[result.build_id].root_task_ids == [str(root.id)]
    assert from_task_payloads(modal_function_stub["kwargs"]["tasks"]) == [root]


def test_a_trigger_without_references_takes_no_settings_guard(
    modal_function_stub, default_in_memory_fs_target
):
    """An orchestrator task calling ``build_trigger`` runs inside its own
    build's settings; without a reference root the trigger never enters the
    resident settings guard, so it does not raise ``SettingsError``."""
    root = SyncOnlyTask(name="trigger-inside-a-worker")
    with registry_provider.override(InMemoryRegistry()):
        with settings_applied({"OUTER_BUILD_FLAG": "1"}, owner=object()):
            result = _app().build_trigger(root, settings={"OTHER": "x"})
    assert result.function_call == "spawn-handle"


class _AsyncOnlyRootRow(sd.CompletedTaskReferenceABC, sd.LoadableTask[int]):
    """A reference with only ``complete_aio()``: its sync ``complete()``
    refuses to run inside an event loop."""

    key: str

    async def complete_aio(self) -> bool:
        return self.key in ROWS

    def load(self) -> int:
        return ROWS[self.key]


async def test_an_async_only_reference_root_is_checked_from_a_running_loop(
    modal_function_stub, default_in_memory_fs_target
):
    """``build_trigger`` is sync and may be called with a loop running: the
    root check runs on a loop of its own, where ``complete_aio()`` works."""
    ROWS["k"] = 1
    root = SyncOnlyTask(name="trigger-from-a-loop")
    registry = InMemoryRegistry()
    with registry_provider.override(registry):
        result = _app().build_trigger(
            [_AsyncOnlyRootRow(task_id=Produced(value=4).id, key="k"), root]
        )
    assert registry.builds[result.build_id].root_task_ids == [str(root.id)]
