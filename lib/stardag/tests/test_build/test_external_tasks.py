"""Completed external tasks in builds: a complete one is an upstream that a
downstream loads, a missing one fails every engine at discovery, before
anything runs, as the build's error (never a worker crash or an outage
retry). Against the in-memory registry and with no registry; no Modal."""

from __future__ import annotations

import asyncio
import typing
from datetime import datetime, timezone

import pytest

import stardag as sd
from stardag.build import BuildExitStatus
from stardag.build._registration import new_id, registration_item
from stardag.registry import NoOpRegistry
from stardag.target import InMemoryFileTarget
from stardag.testing import InMemoryRegistry

from tests.test_build.fakes import FakeDetachedExecutor
from tests.test_build.test_reactive_tick import _plan, _tick

sd.auto_namespace(__name__)

Target = typing.Type[InMemoryFileTarget]

ASSETS: dict[str, int] = {}
RAN: list[str] = []


class Asset(sd.CompletedExternalTaskABC, sd.LoadableTask[int]):
    uri: str

    def _complete(self) -> bool:
        return self.uri in ASSETS

    def load(self) -> int:
        return ASSETS[self.uri]


class AddOne(sd.Task[int]):
    upstream: sd.TaskLoads[int]

    def requires(self):
        return self.upstream

    def run(self) -> None:
        RAN.append("AddOne")
        self._save(self.upstream.load() + 1)


@pytest.fixture(autouse=True)
def _state():
    ASSETS.clear()
    RAN.clear()
    yield
    ASSETS.clear()
    RAN.clear()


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
def test_a_downstream_loads_a_complete_external_task(
    engine, make_registry, default_in_memory_fs_target: Target
):
    ASSETS["s3://b/a"] = 41
    task = AddOne(upstream=Asset(uri="s3://b/a"))
    registry = make_registry()
    summary = engine(task, registry)
    assert summary.status == BuildExitStatus.SUCCESS
    assert task.load() == 42
    assert RAN == ["AddOne"]
    if isinstance(registry, InMemoryRegistry):
        # Registered like any task, completed by its observation.
        assert str(task.upstream.id) in registry.tasks


@pytest.mark.parametrize("make_registry", REGISTRIES.values(), ids=REGISTRIES.keys())
@pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
def test_a_missing_external_task_fails_the_build_up_front(
    engine, make_registry, default_in_memory_fs_target: Target
):
    missing = Asset(uri="s3://b/missing")
    registry = make_registry()
    with pytest.raises(sd.ExternalTaskIncompleteError) as excinfo:
        engine(AddOne(upstream=missing), registry)
    assert excinfo.value.task_id == str(missing.id)
    assert RAN == []
    if isinstance(registry, InMemoryRegistry):
        assert registry.plans == {}


@pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
def test_a_missing_external_root_fails_the_build_up_front(
    engine, default_in_memory_fs_target: Target
):
    with pytest.raises(sd.ExternalTaskIncompleteError):
        engine(Asset(uri="missing"), InMemoryRegistry())


def test_plan_only_fails_up_front(default_in_memory_fs_target: Target):
    registry = InMemoryRegistry()
    with pytest.raises(sd.ExternalTaskIncompleteError):
        sd.register(AddOne(upstream=Asset(uri="missing")), registry=registry)
    assert registry.plans == {}


def test_plan_only_registers_a_complete_one(default_in_memory_fs_target: Target):
    ASSETS["u"] = 1
    registry = InMemoryRegistry()
    task = AddOne(upstream=Asset(uri="u"))
    sd.register(task, registry=registry)
    assert str(task.upstream.id) in registry.tasks
    assert RAN == []


class TestReactive:
    async def test_a_tick_completes_a_build_on_a_complete_external_task(
        self, default_in_memory_fs_target: Target
    ):
        ASSETS["u"] = 1
        registry = InMemoryRegistry()
        root = AddOne(upstream=Asset(uri="u"))
        build_id, _ = await _plan(registry, [root])
        summary = await _tick(
            registry, build_id, FakeDetachedExecutor(registry=registry, workers=True)
        )
        assert summary.terminal_status == "completed"
        assert root.load() == 2

    async def test_the_static_phase_raises(self, default_in_memory_fs_target: Target):
        """The bootstrap's walk: it raises, and the bootstrap fails the
        build with it."""
        with pytest.raises(sd.ExternalTaskIncompleteError):
            await _plan(InMemoryRegistry(), [AddOne(upstream=Asset(uri="missing"))])

    async def test_discovery_excludes_the_member_and_fails_the_build(
        self, default_in_memory_fs_target: Target
    ):
        """A tick expanding the member: a verdict on the build, not an
        outage retried by the next tick."""
        registry = InMemoryRegistry()
        root = AddOne(upstream=Asset(uri="missing"))
        # Planned unexpanded, as a driver that crashed after the roots
        # landed leaves it (``_plan`` would walk, and raise, first).
        deployment_id = registry.add_deployment(app_name="app")
        build_id = registry.build_create(root_task_ids=[str(root.id)]).id
        registry.plan_create(
            build_id,
            plan_id=new_id(),
            deployment_id=deployment_id,
            settings={},
            roots=[
                registration_item(
                    root,
                    declared_upstreams=None,
                    observed_complete=False,
                    observed_at=datetime.now(timezone.utc),
                )
            ],
        )
        registry.build_set_reactive_meta(build_id, app_name="app")
        summary = await _tick(
            registry, build_id, FakeDetachedExecutor(registry=registry)
        )
        assert summary.excluded == 1
        (exclude,) = registry.calls_to("member_discovery_failed")
        assert str(root.upstream.id) in exclude["error"]
        assert registry.builds[build_id].status == "failed"
        assert RAN == []
