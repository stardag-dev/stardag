"""Completed task references are static only: one yielded by a running
task, directly or in the static closure of what it yielded, fails that task
with ``sd.ReferenceYieldedError`` in every driver, before any completeness
fast path. External tasks stay yieldable, and an async-only one is checked
with ``complete_aio()`` inside a running loop. In-memory registry or none;
no real registry, no Modal."""

from __future__ import annotations

import asyncio
import typing
from uuid import uuid4

import pytest

import stardag as sd
from stardag.build import BuildExitStatus, FailMode
from stardag.target import InMemoryFileTarget
from stardag.testing import InMemoryRegistry

from tests.test_build.test_completed_references import (
    RAN,
    ROWS,
    AddOne,
    Produced,
    Row,
    Sum,
)

sd.auto_namespace(__name__)

Target = typing.Type[InMemoryFileTarget]


@pytest.fixture(autouse=True)
def _state():
    ROWS.clear()
    RAN.clear()
    yield
    ROWS.clear()
    RAN.clear()


class YieldsIt(sd.Task[int]):
    """Yields ``dep`` from ``run()``, then records that it resumed."""

    dep: sd.TaskLoads[int]

    def run(self):  # type: ignore[override]
        yield self.dep
        RAN.append("resumed")
        self._save(self.dep.load())


class YieldsItAsync(sd.Task[int]):
    dep: sd.TaskLoads[int]

    async def run_aio(self):  # type: ignore[override]
        yield self.dep
        RAN.append("resumed")
        await self._save_aio(await self.dep.load_aio())


class AsyncOnlyAsset(sd.CompletedExternalTaskABC, sd.LoadableTask[int]):
    """An external task with only ``_complete_aio()``."""

    key: str

    async def _complete_aio(self) -> bool:
        return self.key in ROWS

    def load(self) -> int:
        return ROWS[self.key]


def _complete_row() -> Row:
    """A complete reference: a completeness fast path would skip it."""
    ROWS["k"] = 1
    return Row(task_id=uuid4(), key="k")


def _yielded(kind: str) -> sd.LoadableTask[int]:
    row = _complete_row()
    # In the yielded batch itself, or in the static closure of a yielded task.
    return row if kind == "direct" else AddOne(upstream=row)


KINDS = ["direct", "in-closure"]


class TestRefuseYieldedReferences:
    def test_checks_the_yielded_batch_only(self):
        """The closure below a yielded task is the discovery walk's job."""
        from stardag._core.completed_reference import refuse_yielded_references

        parent = Produced(value=0)
        with pytest.raises(sd.ReferenceYieldedError, match="statically"):
            refuse_yielded_references(parent, [_yielded("direct")])
        refuse_yielded_references(parent, [_yielded("in-closure")])
        refuse_yielded_references(parent, [AsyncOnlyAsset(key="x")])

    def test_a_yield_walk_refuses_a_reference_it_reaches(self):
        from stardag.build._registration import walk_aio

        parent = Produced(value=0)
        with pytest.raises(sd.ReferenceYieldedError):
            asyncio.run(walk_aio([_yielded("in-closure")], yielded_by=parent))
        # Not a yield: a static closure may hold references.
        asyncio.run(walk_aio([_yielded("in-closure")]))

    def test_is_a_type_error_and_pickles(self):
        import pickle

        error = sd.ReferenceYieldedError("P", "Row", "id")
        assert isinstance(error, TypeError)
        again = pickle.loads(pickle.dumps(error))
        assert (again.yielder, again.task_class, again.task_id) == ("P", "Row", "id")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
def test_engines_fail_the_yielding_task(
    engine_name: str, kind: str, default_in_memory_fs_target: Target
):
    registry = InMemoryRegistry()
    root = YieldsIt(dep=_yielded(kind))
    engine = getattr(sd, engine_name)
    with pytest.raises(sd.ReferenceYieldedError, match="statically"):
        engine(root, registry=registry)
    assert "resumed" not in RAN
    assert not root.complete()
    (build,) = registry.builds.values()
    assert build.status == "failed"


class TestModalDrivers:
    @pytest.fixture(autouse=True)
    def _no_checkpoint(self, monkeypatch: pytest.MonkeyPatch):
        pytest.importorskip("modal")
        from stardag.integration.modal import _runner

        monkeypatch.setattr(_runner, "_checkpoint_at_yield", lambda: None)

    def test_sync_driver_refuses_a_yielded_reference(self):
        from stardag.integration.modal._runner import _drive_sync_generator

        task = YieldsIt(dep=_yielded("direct"))
        with pytest.raises(sd.ReferenceYieldedError):
            _drive_sync_generator(task.run(), task)
        assert "resumed" not in RAN

    def test_async_driver_refuses_a_yielded_reference(self):
        from stardag.integration.modal._runner import _drive_async_generator

        task = YieldsItAsync(dep=_yielded("direct"))
        with pytest.raises(sd.ReferenceYieldedError):
            asyncio.run(_drive_async_generator(task))
        assert "resumed" not in RAN

    def test_async_driver_checks_an_async_only_external_task(
        self, default_in_memory_fs_target: Target
    ):
        from stardag.integration.modal._runner import _drive_async_generator

        ROWS["a"] = 6
        task = YieldsItAsync(dep=AsyncOnlyAsset(key="a"))
        assert asyncio.run(_drive_async_generator(task)) is None
        assert task.load() == 6

        missing = YieldsItAsync(dep=AsyncOnlyAsset(key="missing"))
        with pytest.raises(sd.ExternalTaskIncompleteError):
            asyncio.run(_drive_async_generator(missing))


def test_resident_engine_takes_an_async_only_external_task(
    default_in_memory_fs_target: Target,
):
    ROWS["a"] = 7
    root = YieldsItAsync(dep=AsyncOnlyAsset(key="a"))
    summary = asyncio.run(sd.build_aio(root, registry=InMemoryRegistry()))
    assert summary.status == BuildExitStatus.SUCCESS
    assert root.load() == 7


def test_task_get_lists_the_newest_real_instance_past_a_page_of_references(
    default_in_memory_fs_target: Target,
):
    """The registry lists real instances before references, so a task with
    more reference instances than one page still has its own body."""
    registry = InMemoryRegistry()
    real = Produced(value=5)
    sd.build(real, registry=registry)
    for k in range(55):
        ROWS[f"r{k}"] = 5
        sd.build(AddOne(upstream=Row(task_id=real.id, key=f"r{k}")), registry=registry)
    info = registry.task_get(str(real.id))
    assert info.instances[0].is_reference is False
    assert info.body is not None and info.body["__name"] == "Produced"
    assert len(info.own_instances) == 1


class Node(sd.Task[int]):
    """Two upstreams per level, the second leading to a reference at depth
    0 on the ``last`` branch only: the last branch a walk reaches. Every
    ``requires()`` builds new objects, as real code does."""

    depth: int
    last: bool = True

    def requires(self):
        if self.depth == 0:
            if self.last:
                ROWS["leaf"] = 1
                return Row(task_id=uuid4(), key="leaf")
            return None
        return [
            Node(depth=self.depth - 1, last=False),
            Node(depth=self.depth - 1, last=self.last),
        ]

    def run(self):
        self._save(0)


@pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
def test_a_reference_on_the_last_reached_branch_is_refused(
    engine_name: str, default_in_memory_fs_target: Target
):
    root = YieldsIt(dep=Node(depth=10))
    with pytest.raises(sd.ReferenceYieldedError):
        getattr(sd, engine_name)(root, registry=InMemoryRegistry())
    assert "resumed" not in RAN


def test_a_task_ref_whose_task_requires_a_reference_is_refused(
    default_in_memory_fs_target: Target,
):
    """A ``Task.ref`` hydrates in the yield's walk; a reference its task
    requires statically is then reached, and refused."""
    registry = InMemoryRegistry()
    ROWS["k"] = 1
    registered = AddOne(upstream=Row(task_id=uuid4(), key="k"))
    sd.register(registered, registry=registry, echo=False)
    root = YieldsIt(dep=AddOne.ref(registered.id))
    with pytest.raises(sd.ReferenceYieldedError):
        sd.build(root, registry=registry)
    assert "resumed" not in RAN


class AlwaysComplete(sd.CompletedTaskReferenceABC, sd.LoadableTask[int]):
    """Complete in any process (a subprocess sees no ``ROWS``)."""

    def complete(self) -> bool:
        return True

    def load(self) -> int:
        return 1


class YieldsAlwaysComplete(sd.Task[int]):
    def run(self):  # type: ignore[override]
        yield AlwaysComplete(task_id=uuid4())
        self._save(1)


def test_process_pool_refuses_a_complete_yielded_reference(
    default_local_target_tmp_path, noop_registry
):
    """The process pool drives the generator in the subprocess, past
    all-complete batches: the reference is refused there, first."""
    from stardag.build import (
        DefaultExecutionModeSelector,
        HybridConcurrentTaskExecutor,
    )

    executor = HybridConcurrentTaskExecutor(
        execution_mode_selector=DefaultExecutionModeSelector(
            sync_run_default="process"
        ),
        max_process_workers=1,
    )
    root = YieldsAlwaysComplete()
    with pytest.raises(sd.ReferenceYieldedError):
        sd.build(root, task_executor=executor, registry=noop_registry)
    assert not root.complete()


class Holder(sd.Task[int]):
    """Statically requires ``parts`` (in that order), then yields ``later``."""

    parts: list[sd.TaskLoads[int]]
    later: sd.TaskLoads[int]

    def requires(self):
        return self.parts

    def run(self):  # type: ignore[override]
        yield self.later
        RAN.append("resumed")
        self._save(self.later.load())


class Yields(sd.Task[int]):
    dep: sd.TaskLoads[int]

    def run(self):  # type: ignore[override]
        yield self.dep
        RAN.append("Yields resumed")
        self._save(self.dep.load())


@pytest.mark.parametrize("order", ["yielder first", "static first"])
@pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
def test_a_statically_declared_reference_may_be_reached_by_a_yield(
    engine_name: str, order: str, default_in_memory_fs_target: Target
):
    """``A`` (requiring a complete reference) is in the static plan, and a
    sibling yields it: allowed in either order, since the reference was
    declared statically. Static registration ends before anything runs, so
    build order does not decide it."""
    ROWS["k"] = 1
    a = AddOne(upstream=Row(task_id=uuid4(), key="k"))
    x = Yields(dep=a)
    parts: list = [x, a] if order == "yielder first" else [a, x]
    root = Sum(parts=parts)
    summary = getattr(sd, engine_name)(root, registry=InMemoryRegistry())
    assert summary.status == BuildExitStatus.SUCCESS
    assert root.load() == 4  # a = 2, x = 2


@pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
def test_a_static_reference_yielded_directly_is_refused(
    engine_name: str, default_in_memory_fs_target: Target
):
    """Yielding a reference is refused even when the build declared the same
    reference statically: it buys nothing."""
    ROWS["k"] = 5
    row = Row(task_id=uuid4(), key="k")
    root = Holder(parts=[AddOne(upstream=row)], later=row)
    with pytest.raises(sd.ReferenceYieldedError):
        getattr(sd, engine_name)(root, registry=InMemoryRegistry())
    assert "resumed" not in RAN


@pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
def test_a_root_only_reference_reached_by_a_yield_is_refused(
    engine_name: str, default_in_memory_fs_target: Target
):
    """A reference root is checked and dropped, never registered, so it is
    not a static member: a yield's walk reaching it refuses it."""
    ROWS["k"] = 1
    row = Row(task_id=uuid4(), key="k")
    yielder = Yields(dep=AddOne(upstream=row))
    with pytest.raises(sd.ReferenceYieldedError):
        getattr(sd, engine_name)([row, yielder], registry=InMemoryRegistry())
    assert "Yields resumed" not in RAN


@pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
def test_another_construction_of_a_static_reference_still_conflicts(
    engine_name: str, default_in_memory_fs_target: Target
):
    """The exemption is by task id, but the walk's shared conflict check
    still holds: a yield reaching a different construction of a static
    reference's id raises ``InstanceConflictError``."""
    ROWS["k"] = 1
    ROWS["other"] = 2
    static = Row(task_id=uuid4(), key="k")
    other = Row(task_id=static.task_id, key="other")
    root = Holder(
        parts=[AddOne(upstream=static)], later=Sum(parts=[other, Produced(value=9)])
    )
    with pytest.raises(sd.InstanceConflictError):
        getattr(sd, engine_name)(root, registry=InMemoryRegistry())
    assert "resumed" not in RAN


def test_the_modal_reporter_refuses_a_reference_deeper_in_a_yield(
    monkeypatch: pytest.MonkeyPatch, default_in_memory_fs_target: Target
):
    """The worker knows no static plan: its yield walk refuses any reference
    it reaches, before anything is sent."""
    pytest.importorskip("modal")
    from stardag.build._deployment import STARDAG_DEPLOYMENT_ID_ENV
    from stardag.integration.modal._reporter import _WorkerLifecycleReporter

    monkeypatch.setenv(STARDAG_DEPLOYMENT_ID_ENV, str(uuid4()))
    registry = InMemoryRegistry()
    sent: list = []
    monkeypatch.setattr(
        "stardag.integration.modal._reporter.send_yield",
        lambda *a, **k: sent.append(a),
    )
    yielder = Yields(dep=_yielded("in-closure"))
    reporter = _WorkerLifecycleReporter(
        registry,
        yielder,
        build_id=uuid4(),
        plan_id=uuid4(),
        execution_id=uuid4(),
    )
    with pytest.raises(sd.ReferenceYieldedError):
        reporter._yield(yielder.dep)
    assert sent == []


SOFT = {
    "raise_on_failure=False": {"raise_on_failure": False},
    "fail_mode=CONTINUE": {"fail_mode": FailMode.CONTINUE},
}
ROOT_ENGINES = {
    "build": sd.build,
    "build_aio": lambda *a, **k: asyncio.run(sd.build_aio(*a, **k)),
    "build_sequential": sd.build_sequential,
    "build_sequential_aio": lambda *a, **k: asyncio.run(
        sd.build_sequential_aio(*a, **k)
    ),
}


@pytest.mark.parametrize("soft", SOFT.values(), ids=SOFT.keys())
@pytest.mark.parametrize("engine", ROOT_ENGINES.values(), ids=ROOT_ENGINES.keys())
def test_an_incomplete_reference_root_follows_the_failure_policy(
    engine, soft: dict, default_in_memory_fs_target: Target
):
    """Checking reference roots is discovery: in a mode that does not raise,
    an incomplete one returns a FAILURE summary, with no build created."""
    registry = InMemoryRegistry()
    roots = [Row(task_id=uuid4(), key="missing"), Produced(value=1)]
    summary = engine(roots, registry=registry, **soft)
    assert summary.status == BuildExitStatus.FAILURE
    assert isinstance(summary.error, sd.ReferenceIncompleteError)
    assert summary.build_id is None
    assert registry.builds == {}
    assert RAN == []


@pytest.mark.parametrize("engine", ROOT_ENGINES.values(), ids=ROOT_ENGINES.keys())
def test_an_incomplete_reference_root_raises_by_default(
    engine, default_in_memory_fs_target: Target
):
    with pytest.raises(sd.ReferenceIncompleteError):
        engine(
            [Row(task_id=uuid4(), key="missing"), Produced(value=1)],
            registry=InMemoryRegistry(),
        )
