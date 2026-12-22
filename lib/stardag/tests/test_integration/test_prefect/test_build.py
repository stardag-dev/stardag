import pytest

import stardag as sd

try:
    from prefect import flow

    from stardag.integration.prefect import build_aio

    prefect_available = True
except ImportError:
    flow = None
    build_aio = None
    prefect_available = False

from stardag.utils.testing.dynamic_deps_dag import (
    assert_dynamic_deps_task_complete_recursive,
    get_dynamic_deps_dag,
)


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
async def test_build_dag_dynamic_deps(default_in_memory_fs_target):
    dag = get_dynamic_deps_dag()
    assert_dynamic_deps_task_complete_recursive(dag, False)

    @flow  # type: ignore
    async def dynamic_deps_dag():
        task_id_to_future = await build_aio(dag)  # type: ignore
        for future in task_id_to_future.values():
            future.wait()

    await dynamic_deps_dag()
    assert_dynamic_deps_task_complete_recursive(dag, True)


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
async def test_a_stopped_build_is_not_reported_as_a_task_failure(
    default_in_memory_fs_target,
):
    """A claim refused ``build_not_running`` raises ``BuildStopped`` and
    reports nothing against the task (no claim was taken)."""
    from stardag.build import BuildStopped
    from stardag.build._registration import walk_aio
    from stardag.build._session import ResidentSession
    from stardag.integration.prefect._build import _PrefectTaskRunWrapper
    from stardag.testing import InMemoryRegistry
    from stardag.utils.testing.helper_tasks import SyncOnlyTask

    registry = InMemoryRegistry()
    task = SyncOnlyTask(name="prefect-stopped")
    session = ResidentSession(registry)
    await session.open([task])
    await session.register(await walk_aio([task]))
    assert session.build_id is not None
    registry.build_cancel(session.build_id)

    wrapper = _PrefectTaskRunWrapper(session)
    with pytest.raises(BuildStopped, match="no longer running"):
        await wrapper.run(task)
    assert not registry.called("member_fail")
    assert await session.finish(None) == "cancelled"


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
async def test_local_prefect_executions_record_their_mode(default_in_memory_fs_target):
    from stardag.integration.prefect._build import _PrefectTaskRunWrapper
    from stardag.testing import InMemoryRegistry
    from stardag.build._session import ResidentSession
    from stardag.utils.testing.helper_tasks import AsyncOnlyTask, SyncOnlyTask

    wrapper = _PrefectTaskRunWrapper(ResidentSession(InMemoryRegistry()))
    sync = await wrapper._executor_details(SyncOnlyTask(name="s"))
    asyn = await wrapper._executor_details(AsyncOnlyTask(name="a"))
    assert (sync.executor, asyn.executor) == ("sync_thread", "async_main_loop")


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
async def test_task_refs_are_hydrated_before_the_walk(default_in_memory_fs_target):
    """A ``TaskRef`` among the roots' dependencies is replaced by its
    hydrated task: the registry stores the real body, and the root builds."""
    from uuid import uuid4

    import stardag as sd
    from stardag._core.task_ref import clear_hydration_memo
    from stardag.testing import InMemoryRegistry
    from stardag.testing._registry_state import InstanceRow, TaskRow
    from stardag.utils.testing.helper_tasks import AsyncOnlyTask

    clear_hydration_memo()
    registry = InMemoryRegistry()
    leaf = AsyncOnlyTask(name="prefect-ref-leaf")
    await leaf.run_aio()
    registry.tasks[str(leaf.id)] = TaskRow(
        task_id=str(leaf.id),
        task_namespace=leaf.get_namespace(),
        task_name=leaf.get_name(),
        version=leaf.version,
        output_uri=leaf.target().uri,
    )
    instance_id = uuid4()
    registry.instances[instance_id] = InstanceRow(
        id=instance_id,
        deployment_id=uuid4(),
        settings_hash="s",
        instance_hash=str(leaf.instance_hash),
        task_id=str(leaf.id),
        body=leaf.instance_body(),
    )
    root = AsyncOnlyTask(
        name="prefect-ref-root", deps=(AsyncOnlyTask.ref(leaf.id, instance_id),)
    )
    expected = AsyncOnlyTask(name="prefect-ref-root", deps=(leaf,))
    assert root.id == expected.id

    @flow  # type: ignore
    async def build_with_ref():
        futures = await build_aio(root, registry=registry)  # type: ignore
        for future in futures.values():
            future.wait()

    await build_with_ref()
    assert expected.complete()
    bodies = [row.body for row in registry.instances.values()]
    assert expected.instance_body() in bodies
    assert not any("task_class" in str(b) for b in bodies)
    assert isinstance(root, sd.Task)


class _RefInRequires(sd.Task[str]):
    """Builds its upstream reference inside ``requires()``."""

    leaf_id: str

    def requires(self):
        from stardag.utils.testing.helper_tasks import AsyncOnlyTask

        return AsyncOnlyTask.ref(self.leaf_id)

    async def run_aio(self):
        self._save("needs-ref done")


class _YieldsRef(sd.Task[str]):
    """Yields a reference as a dynamic dependency."""

    leaf_id: str

    def run(self):  # type: ignore[override]
        from stardag.utils.testing.helper_tasks import AsyncOnlyTask

        yield AsyncOnlyTask.ref(self.leaf_id)
        self._save("yields-ref done")


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
@pytest.mark.parametrize("root_class", [_RefInRequires, _YieldsRef])
async def test_refs_from_requires_and_yields_use_the_builds_registry(
    root_class, default_in_memory_fs_target
):
    """With no configured registry, a reference built in ``requires()`` or
    yielded from ``run()`` must be hydrated from the build's registry."""
    from uuid import uuid4

    from stardag._core.task_ref import clear_hydration_memo
    from stardag.testing import InMemoryRegistry
    from stardag.testing._registry_state import InstanceRow, TaskRow
    from stardag.utils.testing.helper_tasks import AsyncOnlyTask

    clear_hydration_memo()
    registry = InMemoryRegistry()
    leaf = AsyncOnlyTask(name=f"prefect-ref-leaf-{root_class.__name__}")
    await leaf.run_aio()
    registry.tasks[str(leaf.id)] = TaskRow(
        task_id=str(leaf.id),
        task_namespace=leaf.get_namespace(),
        task_name=leaf.get_name(),
        version=leaf.version,
        output_uri=leaf.target().uri,
    )
    instance_id = uuid4()
    registry.instances[instance_id] = InstanceRow(
        id=instance_id,
        deployment_id=uuid4(),
        settings_hash="s",
        instance_hash=str(leaf.instance_hash),
        task_id=str(leaf.id),
        body=leaf.instance_body(),
    )
    root = root_class(leaf_id=str(leaf.id))

    @flow  # type: ignore
    async def build_it():
        futures = await build_aio(root, registry=registry)  # type: ignore
        for future in futures.values():
            future.wait()

    await build_it()
    assert root.complete()
    clear_hydration_memo()


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
async def test_a_reference_and_the_real_task_conflict_before_the_graph(
    default_in_memory_fs_target,
):
    """A completed task reference and the real task it names in one build
    are an ``InstanceConflictError`` from the walk, before any Prefect task
    is submitted."""
    from stardag.testing import InMemoryRegistry

    from tests.test_build.test_completed_references import (
        RAN,
        AddOne,
        Produced,
        ProducedReference,
        Sum,
    )

    assert build_aio is not None
    RAN.clear()
    real = Produced(value=6)
    ref = ProducedReference(task_id=real.id, uri=real.target().uri)
    registry = InMemoryRegistry()

    @flow  # type: ignore
    async def build_it():
        await build_aio(  # type: ignore
            [AddOne(upstream=ref), Sum(parts=[real])], registry=registry
        )

    with pytest.raises(sd.InstanceConflictError, match="completed task reference"):
        await build_it()
    assert RAN == []
    assert registry.plans == {}


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
async def test_a_reference_root_beside_the_real_task_conflicts(
    default_in_memory_fs_target,
):
    from stardag.testing import InMemoryRegistry

    from tests.test_build.test_completed_references import (
        AddOne,
        Produced,
        ProducedReference,
    )

    assert build_aio is not None
    real = Produced(value=7)
    real.target().save(7)
    ref = ProducedReference(task_id=real.id, uri=real.target().uri)
    registry = InMemoryRegistry()

    @flow  # type: ignore
    async def build_it():
        await build_aio([ref, AddOne(upstream=real)], registry=registry)  # type: ignore

    with pytest.raises(sd.InstanceConflictError):
        await build_it()
    assert registry.builds == {}


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
async def test_a_blocked_reference_fails_the_opened_build(
    default_in_memory_fs_target,
):
    """A registration failure after the build was opened (here a blocked
    reference) fails that build rather than leaving it RUNNING."""
    from stardag.testing import InMemoryRegistry

    from tests.test_build.test_completed_references import (
        ROWS,
        AddOne,
        Produced,
        Row,
    )

    assert build_aio is not None
    registry = InMemoryRegistry()
    real = Produced(value=12)
    await sd.register_aio(real, registry=registry, echo=False)
    ROWS["k"] = 1

    @flow  # type: ignore
    async def build_it():
        await build_aio(  # type: ignore
            AddOne(upstream=Row(task_id=real.id, key="k")), registry=registry
        )

    with pytest.raises(sd.ReferenceBlockedError):
        await build_it()
    (build,) = [b for b in registry.builds.values() if not b.plan_only]
    assert build.status == "failed"
    ROWS.clear()


class _AsyncOnlyRow(sd.CompletedTaskReferenceABC, sd.LoadableTask[int]):
    """Only ``complete_aio()``: a sync ``complete()`` inside Prefect's event
    loop would raise."""

    async def complete_aio(self) -> bool:
        return True

    def load(self) -> int:
        return 5


class _AsyncOnlyAsset(sd.CompletedExternalTaskABC, sd.LoadableTask[int]):
    uri: str
    present: bool = True

    async def _complete_aio(self) -> bool:
        return self.present

    def load(self) -> int:
        return 6


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
async def test_async_only_completion_checks_run_in_prefect(
    default_in_memory_fs_target,
):
    from uuid import uuid4

    from stardag.testing import InMemoryRegistry

    from tests.test_build.test_completed_references import RAN, AddOne

    assert build_aio is not None
    RAN.clear()
    via_ref = AddOne(upstream=_AsyncOnlyRow(task_id=uuid4()))
    via_asset = AddOne(upstream=_AsyncOnlyAsset(uri="s3://bucket/a"))

    @flow  # type: ignore
    async def build_it():
        futures = await build_aio(  # type: ignore
            [via_ref, via_asset], registry=InMemoryRegistry()
        )
        for future in futures.values():
            future.wait()

    await build_it()
    assert via_ref.load() == 6 and via_asset.load() == 7
    RAN.clear()


class _YieldsIt(sd.Task[int]):
    dep: sd.TaskLoads[int]

    def run(self):  # type: ignore[override]
        yield self.dep
        self._save(self.dep.load())


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
@pytest.mark.parametrize("kind", ["reference", "missing external task"])
async def test_a_dynamic_task_failing_at_its_yield_fails_the_build(
    kind, default_in_memory_fs_target
):
    """A yielded reference (static only) or a yielded external task that is
    missing fails the yielding task and the build, rather than leaving the
    build running."""
    from uuid import uuid4

    from stardag.testing import InMemoryRegistry

    from tests.test_build.test_completed_references import ROWS, Row

    assert build_aio is not None
    ROWS["k"] = 1  # complete: the error comes before any fast path
    dep: sd.LoadableTask[int] = (
        Row(task_id=uuid4(), key="k")
        if kind == "reference"
        else _AsyncOnlyAsset(uri="s3://bucket/missing", present=False)
    )
    registry = InMemoryRegistry()

    yielder = _YieldsIt(dep=dep)

    @flow  # type: ignore
    async def build_it():
        await build_aio(yielder, registry=registry)  # type: ignore

    expected = (
        sd.ReferenceYieldedError
        if kind == "reference"
        else sd.ExternalTaskIncompleteError
    )
    with pytest.raises(expected):
        await build_it()
    (build,) = registry.builds.values()
    assert build.status == "failed"
    # The yielding member's own execution was reported failed, not only
    # the build.
    (execution,) = [
        e for e in registry.executions.values() if e.task_id == str(yielder.id)
    ]
    assert execution.outcome == "failed"
    assert registry.tasks[str(yielder.id)].status == "failed"
    ROWS.clear()


class _HoldsAndYields(sd.Task[int]):
    parts: list[sd.TaskLoads[int]]
    later: sd.TaskLoads[int]

    def requires(self):
        return self.parts

    def run(self):  # type: ignore[override]
        yield self.later
        self._save(self.later.load())


@pytest.mark.skipif(not prefect_available, reason="Prefect is not installed")
async def test_a_yield_reaching_another_construction_of_a_static_reference_conflicts(
    default_in_memory_fs_target,
):
    """The yield walks share the static walk's instances: a reference with
    a static reference's id but another body, reached through a yielded
    task, is a conflict (no registry needed to see it)."""
    from uuid import uuid4

    from stardag.registry import NoOpRegistry

    from tests.test_build.test_completed_references import (
        ROWS,
        AddOne,
        Produced,
        Row,
        Sum,
    )

    assert build_aio is not None
    ROWS["k"], ROWS["other"] = 1, 2
    static = Row(task_id=uuid4(), key="k")
    other = Row(task_id=static.task_id, key="other")
    root = _HoldsAndYields(
        parts=[AddOne(upstream=static)],
        later=Sum(parts=[other, Produced(value=9)]),
    )

    @flow  # type: ignore
    async def build_it():
        await build_aio(root, registry=NoOpRegistry())  # type: ignore

    with pytest.raises(sd.InstanceConflictError):
        await build_it()
    assert not root.complete()
    ROWS.clear()
