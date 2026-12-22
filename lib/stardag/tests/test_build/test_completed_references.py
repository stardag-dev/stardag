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
    """A built task's output kept as a row, checked in memory, its class gone."""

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


@pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
def test_a_build_of_complete_references_only_has_nothing_to_do(
    engine, default_in_memory_fs_target: Target
):
    ROWS["k"] = 1
    registry = InMemoryRegistry()
    summary = engine([_row(), _row()], registry)
    assert summary.status == BuildExitStatus.SUCCESS
    assert summary.task_count.previously_completed == 2
    assert RAN == []
    # Not even a build: a reference is never sent as a root.
    assert registry.builds == {}


@pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
def test_a_reference_root_is_checked_and_not_sent_as_a_root(
    engine, default_in_memory_fs_target: Target
):
    ROWS["k"] = 1
    registry = InMemoryRegistry()
    ref = _row()
    task = Produced(value=2)
    summary = engine([ref, task], registry)
    assert summary.status == BuildExitStatus.SUCCESS
    (build,) = registry.builds.values()
    assert build.root_task_ids == [str(task.id)]
    assert str(ref.id) not in registry.tasks


@pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
def test_an_incomplete_reference_root_fails_up_front(
    engine, default_in_memory_fs_target: Target
):
    registry = InMemoryRegistry()
    with pytest.raises(sd.ReferenceIncompleteError):
        engine([_row(), Produced(value=2)], registry)
    assert registry.builds == {}
    assert RAN == []


def test_register_fails_up_front_on_an_incomplete_reference(
    default_in_memory_fs_target: Target,
):
    registry = InMemoryRegistry()
    with pytest.raises(sd.ReferenceIncompleteError):
        sd.register(AddOne(upstream=_row()), registry=registry, echo=False)
    assert registry.tasks == {}


def test_register_of_references_only_is_refused(
    default_in_memory_fs_target: Target,
):
    ROWS["k"] = 1
    registry = InMemoryRegistry()
    with pytest.raises(ValueError, match="completed task reference"):
        sd.register(_row(), registry=registry, echo=False)
    with pytest.raises(ValueError, match="completed task reference"):
        sd.register([Produced(value=1), _row()], registry=registry, echo=False)
    assert registry.builds == {}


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


def test_a_task_built_but_never_registered_here_and_a_later_real_registration(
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


class TestOneInstancePerTaskId:
    """A plan holds one instance per task id: a reference and the real task
    it names (or two references to one id) are planned as one, the real
    task winning, and every downstream declares the instance sent."""

    @pytest.mark.parametrize("real_first", [True, False])
    async def test_the_real_task_wins_over_a_reference(
        self, real_first: bool, default_in_memory_fs_target: Target
    ):
        real = Produced(value=4)
        real.target().save(4)
        ref = ProducedReference(task_id=real.id, uri=real.target().uri)
        via_ref, via_real = AddOne(upstream=ref), Sum(parts=[real])
        roots = [via_real, via_ref] if real_first else [via_ref, via_real]
        walk = await walk_aio(roots)
        items = walk.items()
        sent = [i for i in items if i.task_id == str(real.id)]
        assert len(sent) == 1
        assert sent[0].instance_hash == str(real.instance_hash)
        assert not sent[0].is_reference
        by_id = {i.task_id: i for i in items}
        for downstream in (via_ref, via_real):
            assert by_id[str(downstream.id)].declared_upstreams == [
                str(real.instance_hash)
            ]

    async def test_an_incomplete_reference_displaced_by_the_real_task_is_fine(
        self, default_in_memory_fs_target: Target
    ):
        real = Produced(value=5)
        ref = ProducedReference(task_id=real.id, uri="in-memory://nowhere")
        walk = await walk_aio([AddOne(upstream=ref), Sum(parts=[real])])
        (chosen,) = [t for t in walk.order if t.id == real.id]
        assert chosen is real
        assert walk.complete[real.id] is False

    async def test_two_references_to_one_id_are_one_instance(self):
        ROWS["k"] = 1
        task_id = uuid4()
        a = Row(task_id=task_id, key="k")
        b = Row(task_id=task_id, key="k", description="other")
        # Deterministic whichever is reached first: the lower instance hash.
        winner = min(a, b, key=lambda t: str(t.instance_hash))
        for roots in (
            [Sum(parts=[a]), AddOne(upstream=b)],
            [AddOne(upstream=b), Sum(parts=[a])],
        ):
            walk = await walk_aio(roots)
            sent = [i for i in walk.items() if i.task_id == str(task_id)]
            assert len(sent) == 1
            assert sent[0].instance_hash == str(winner.instance_hash)
            assert {
                tuple(i.declared_upstreams or ())
                for i in walk.items()
                if i.task_id != str(task_id)
            } == {(str(winner.instance_hash),)}

    @pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
    def test_a_build_holding_both_registers_and_runs(
        self, engine, default_in_memory_fs_target: Target
    ):
        registry = InMemoryRegistry()
        real = Produced(value=6)
        ref = ProducedReference(task_id=real.id, uri=real.target().uri)
        via_ref, via_real = AddOne(upstream=ref), Sum(parts=[real])
        summary = engine([via_ref, via_real], registry)
        assert summary.status == BuildExitStatus.SUCCESS
        assert via_ref.load() == 7 and via_real.load() == 6
        assert RAN.count("Produced(6)") == 1


class TestBlockedReference:
    def test_the_frontier_reports_an_invalidated_reference_as_blocked(
        self, default_in_memory_fs_target: Target
    ):
        from stardag.build._reactive._terminal import describe_blocked

        registry = InMemoryRegistry()
        ROWS["k"] = 1
        ref = _row()
        downstream = AddOne(upstream=ref)
        sd.register(downstream, registry=registry, echo=False)
        build_id = next(iter(registry.builds))
        assert registry.build_get_frontier(build_id).blocked == []
        # The referenced task is invalidated after the reference registered.
        registry.tasks[str(ref.id)].status = "pending"
        frontier = registry.build_get_frontier(build_id)
        (blocked,) = frontier.blocked
        assert (blocked.task_id, blocked.reason) == (
            str(ref.id),
            "reference_incomplete",
        )
        assert all(m.task_id != str(ref.id) for m in frontier.runnable)
        message = describe_blocked(frontier)
        assert message is not None
        assert "Row" in message and str(ref.id) in message

    def test_an_older_registry_frontier_parses_without_blocked(self):
        from stardag.registry import BuildFrontier

        frontier = BuildFrontier.model_validate({"build_id": str(uuid4())})
        assert frontier.blocked == []


class TestReferenceCompletionRule:
    """The registry completes a task from a reference's observation only
    when no real class registered it (a provisional identity), or when the
    build opts in with ``allow_reference_completion``. Otherwise the build
    fails right after registration, before any work."""

    @staticmethod
    def _real_task_registered_incomplete(registry: InMemoryRegistry) -> Produced:
        """A real task registered (by a plan-only build) and never built."""
        real = Produced(value=8)
        sd.register(real, registry=registry, echo=False)
        assert registry.tasks[str(real.id)].status != "completed"
        assert not registry.tasks[str(real.id)].identity_provisional
        return real

    @pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
    def test_a_provisional_task_is_completed_by_the_reference(
        self, engine, default_in_memory_fs_target: Target
    ):
        registry = InMemoryRegistry()
        ROWS["k"] = 1
        ref = _row()
        summary = engine(AddOne(upstream=ref), registry)
        assert summary.status == BuildExitStatus.SUCCESS
        assert registry.tasks[str(ref.id)].status == "completed"

    @pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
    def test_a_real_task_not_completed_fails_fast(
        self, engine, default_in_memory_fs_target: Target
    ):
        registry = InMemoryRegistry()
        real = self._real_task_registered_incomplete(registry)
        ROWS["k"] = 1
        ref = Row(task_id=real.id, key="k")  # its own check says complete
        with pytest.raises(sd.ReferenceBlockedError) as excinfo:
            engine(AddOne(upstream=ref), registry)
        assert excinfo.value.references == (("Row", str(real.id)),)
        message = str(excinfo.value)
        assert "not completed" in message
        assert "allow_reference_completion=True" in message
        assert RAN == []
        builds = [b for b in registry.builds.values() if not b.plan_only]
        (build,) = builds
        assert build.status == "failed"

    def test_fail_fast_also_when_not_raising(self, default_in_memory_fs_target: Target):
        registry = InMemoryRegistry()
        real = self._real_task_registered_incomplete(registry)
        ROWS["k"] = 1
        summary = sd.build(
            AddOne(upstream=Row(task_id=real.id, key="k")),
            registry=registry,
            raise_on_failure=False,
        )
        assert summary.status == BuildExitStatus.FAILURE
        assert isinstance(summary.error, sd.ReferenceBlockedError)
        assert RAN == []

    @pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
    def test_a_real_task_with_the_flag_is_completed_by_the_reference(
        self, engine_name, default_in_memory_fs_target: Target
    ):
        registry = InMemoryRegistry()
        real = self._real_task_registered_incomplete(registry)
        ROWS["k"] = 1
        downstream = AddOne(upstream=Row(task_id=real.id, key="k"))
        engine = getattr(sd, engine_name)
        summary = engine(downstream, registry=registry, allow_reference_completion=True)
        assert summary.status == BuildExitStatus.SUCCESS
        assert registry.tasks[str(real.id)].status == "completed"
        assert downstream.load() == 2
        assert "Produced(8)" not in RAN
        (build,) = [b for b in registry.builds.values() if not b.plan_only]
        assert build.allow_reference_completion
        (call,) = [c for c in registry.calls_to("build_create") if not c["plan_only"]]
        assert call["allow_reference_completion"] is True

    def test_register_fails_fast_too(self, default_in_memory_fs_target: Target):
        registry = InMemoryRegistry()
        real = self._real_task_registered_incomplete(registry)
        ROWS["k"] = 1
        with pytest.raises(sd.ReferenceBlockedError):
            sd.register(
                AddOne(upstream=Row(task_id=real.id, key="k")),
                registry=registry,
                echo=False,
            )
        sd.register(
            AddOne(upstream=Row(task_id=real.id, key="k")),
            registry=registry,
            echo=False,
            allow_reference_completion=True,
        )
        assert registry.tasks[str(real.id)].status == "completed"

    def test_the_error_pickles(self):
        import pickle

        error = sd.ReferenceBlockedError([("Row", "abc")])
        assert pickle.loads(pickle.dumps(error)).references == (("Row", "abc"),)
