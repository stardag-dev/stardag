"""Completed task references in builds: a reference is a complete leaf,
checked before anything is registered or run, sent as an ``is_reference``
item, and an incomplete one fails every build path up front. Driven against
the in-memory registry and with no registry; no real registry, no Modal."""

from __future__ import annotations

import asyncio
import typing
from uuid import uuid4

import pytest

import stardag as sd
from stardag.build import BuildExitStatus
from stardag.build._registration import registration_item, walk_aio
from stardag.registry import NoOpRegistry
from stardag.target import InMemoryFileTarget
from stardag.target.serialize import get_serializer
from stardag.testing import InMemoryRegistry

sd.auto_namespace(__name__)

Target = typing.Type[InMemoryFileTarget]

ROWS: dict[str, int] = {}
RAN: list[str] = []


class Produced(sd.Task[int]):
    value: int

    async def run_aio(self) -> None:
        RAN.append(f"Produced({self.value})")
        await self._save_aio(self.value)


class ProducedReference(sd.CompletedTaskReferenceABC, sd.LoadableTask[int]):
    """Stands in for a ``Produced`` output by URI, without its class."""

    uri: str

    def complete(self) -> bool:
        return sd.get_file_target(self.uri).exists()

    def load(self) -> int:
        return get_serializer(int).load(sd.get_file_target(self.uri))


class Row(sd.CompletedTaskReferenceABC, sd.LoadableTask[int]):
    """An asset Stardag did not build: a row, checked in memory."""

    key: str

    def complete(self) -> bool:
        return self.key in ROWS

    def load(self) -> int:
        return ROWS[self.key]


class AddOne(sd.Task[int]):
    upstream: sd.TaskLoads[int]

    def requires(self):
        return self.upstream

    async def run_aio(self) -> None:
        RAN.append("AddOne")
        await self._save_aio(await self.upstream.load_aio() + 1)


class Sum(sd.Task[int]):
    parts: list[sd.TaskLoads[int]]

    def requires(self):
        return self.parts

    async def run_aio(self) -> None:
        RAN.append("Sum")
        await self._save_aio(sum([await p.load_aio() for p in self.parts]))


@pytest.fixture(autouse=True)
def _state():
    ROWS.clear()
    RAN.clear()
    yield
    ROWS.clear()
    RAN.clear()


def _row(key: str = "k") -> Row:
    return Row(task_id=uuid4(), key=key, description=f"row {key}")


ENGINES = {
    "build": lambda tasks, registry: sd.build(tasks, registry=registry),
    "build_aio": lambda tasks, registry: asyncio.run(
        sd.build_aio(tasks, registry=registry)
    ),
    "build_sequential": lambda tasks, registry: sd.build_sequential(
        tasks, registry=registry
    ),
    "build_sequential_aio": lambda tasks, registry: asyncio.run(
        sd.build_sequential_aio(tasks, registry=registry)
    ),
}
REGISTRIES = {
    "in-memory registry": InMemoryRegistry,
    "no registry": NoOpRegistry,
}


@pytest.mark.parametrize("make_registry", REGISTRIES.values(), ids=REGISTRIES.keys())
@pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
def test_a_downstream_of_a_complete_reference_builds(
    engine, make_registry, default_in_memory_fs_target: Target
):
    ROWS["k"] = 41
    task = AddOne(upstream=_row())
    summary = engine(task, make_registry())
    assert summary.status == BuildExitStatus.SUCCESS
    assert task.load() == 42
    assert RAN == ["AddOne"]


@pytest.mark.parametrize("make_registry", REGISTRIES.values(), ids=REGISTRIES.keys())
@pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
def test_an_incomplete_reference_fails_before_anything_runs(
    engine, make_registry, default_in_memory_fs_target: Target
):
    ROWS["present"] = 1
    missing_a, missing_b = _row("a"), _row("b")
    task = Sum(parts=[Produced(value=1), _row("present"), missing_a, missing_b])
    registry = make_registry()
    with pytest.raises(sd.ReferenceIncompleteError) as excinfo:
        engine(task, registry)
    # Every incomplete reference is named, the complete one is not.
    assert sorted(t for _, t in excinfo.value.references) == sorted(
        [str(missing_a.id), str(missing_b.id)]
    )
    assert {name for name, _ in excinfo.value.references} == {"Row"}
    assert RAN == []
    if isinstance(registry, InMemoryRegistry):
        assert registry.tasks == {}
        assert registry.plans == {}


def test_a_root_reference_that_is_incomplete_fails(
    default_in_memory_fs_target: Target,
):
    with pytest.raises(sd.ReferenceIncompleteError):
        sd.build(_row(), registry=InMemoryRegistry())


def test_a_complete_root_reference_is_a_no_op(default_in_memory_fs_target: Target):
    ROWS["k"] = 1
    summary = sd.build(_row(), registry=InMemoryRegistry())
    assert summary.status == BuildExitStatus.SUCCESS
    assert RAN == []


def test_register_fails_up_front_on_an_incomplete_reference(
    default_in_memory_fs_target: Target,
):
    registry = InMemoryRegistry()
    with pytest.raises(sd.ReferenceIncompleteError):
        sd.register(AddOne(upstream=_row()), registry=registry, echo=False)
    assert registry.tasks == {}


def test_register_sends_a_reference_item(default_in_memory_fs_target: Target):
    ROWS["k"] = 1
    registry = InMemoryRegistry()
    ref = _row()
    sd.register(AddOne(upstream=ref), registry=registry, echo=False)
    assert registry.tasks[str(ref.id)].status == "completed"


class TestWalk:
    async def test_a_reference_is_a_complete_leaf(self):
        ROWS["k"] = 1
        ref = _row()
        task = AddOne(upstream=ref)
        walk = await walk_aio([task], register_all=True)
        assert [t.id for t in walk.order] == [ref.id, task.id]
        assert walk.deps[ref.id] == []
        assert walk.complete[ref.id] is True

    async def test_an_incomplete_reference_fails_the_walk(self):
        with pytest.raises(sd.ReferenceIncompleteError, match="Row"):
            await walk_aio([AddOne(upstream=_row())])

    async def test_a_reference_behind_a_complete_task_is_never_checked(
        self, default_in_memory_fs_target: Target
    ):
        # The walk stops at a complete task: an upstream reference that
        # is no longer complete does not matter to this build.
        ref = _row()
        done = AddOne(upstream=ref)
        done.target().save(5)
        walk = await walk_aio([done])
        assert [t.id for t in walk.order] == [done.id]


class TestRegistrationItem:
    async def test_the_wire_shape_of_a_reference(self):
        ROWS["k"] = 1
        ref = _row()
        task = AddOne(upstream=ref)
        walk = await walk_aio([task])
        by_id = {i.task_id: i for i in walk.items()}
        item = by_id[str(ref.id)]
        wire = item.wire()
        assert wire["is_reference"] is True
        assert wire["declared_upstreams"] == []
        assert wire["observed_complete"] is True
        assert wire["task_name"] == "Row"
        assert wire["task_namespace"] == __name__
        assert wire["body"] == ref.instance_body()
        assert wire["instance_hash"] == str(ref.instance_hash)
        # The downstream declares the reference's instance as its upstream.
        assert by_id[str(task.id)].declared_upstreams == [str(ref.instance_hash)]
        # ... and carries no flag at all.
        assert "is_reference" not in by_id[str(task.id)].wire()

    def test_a_reference_root_item_is_a_complete_leaf_even_unexpanded(self):
        from datetime import datetime, timezone

        item = registration_item(
            _row(),
            declared_upstreams=None,
            observed_complete=False,
            observed_at=datetime.now(timezone.utc),
        )
        assert item.is_reference
        assert item.declared_upstreams == []
        assert item.observed_complete is True


def test_reference_and_real_task_share_downstream_ids_through_a_build(
    default_in_memory_fs_target: Target,
):
    """The class-is-gone case end to end: a real build, then a downstream
    of a reference to its output, with the same downstream id and the
    registry accepting both (the reference never conflicts with the real
    task's identity)."""
    registry = InMemoryRegistry()
    real = Produced(value=10)
    assert sd.build(real, registry=registry).status == BuildExitStatus.SUCCESS
    ref = ProducedReference(task_id=real.id, uri=real.target().uri)
    downstream = AddOne(upstream=ref)
    assert downstream.id == AddOne(upstream=real).id
    RAN.clear()
    summary = sd.build(downstream, registry=registry)
    assert summary.status == BuildExitStatus.SUCCESS
    assert downstream.load() == 11
    assert RAN == ["AddOne"]
    # The task keeps its real identity; the reference is one more instance.
    row = registry.tasks[str(real.id)]
    assert (row.task_name, row.identity_provisional) == ("Produced", False)
    bodies = [i.body for i in registry.instances.values() if i.task_id == str(real.id)]
    assert {b["__name"] for b in bodies} == {"Produced", "ProducedReference"}


def test_an_unregistered_id_works_and_a_later_real_registration_takes_over(
    default_in_memory_fs_target: Target,
):
    registry = InMemoryRegistry()
    real = Produced(value=3)
    ROWS["k"] = 2
    ref = Row(task_id=real.id, key="k")
    assert (
        sd.build(AddOne(upstream=ref), registry=registry).status
        == BuildExitStatus.SUCCESS
    )
    row = registry.tasks[str(real.id)]
    assert (row.task_name, row.identity_provisional) == ("Row", True)
    # The real task registers later: no identity conflict, and it owns the
    # identity from then on.
    assert not real.complete()
    assert sd.build(real, registry=registry).status == BuildExitStatus.SUCCESS
    row = registry.tasks[str(real.id)]
    assert (row.task_name, row.identity_provisional) == ("Produced", False)
