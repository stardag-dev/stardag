"""Completed task references at the seams: a construction of the other kind
yielded for a planned task id, the in-memory registry's frontier and claim
order, settings around the
root check, resumes and the build flag, and a ``TaskRef`` pinned to a
reference's instance. In-memory registry or none; no Modal."""

from __future__ import annotations

import asyncio
import logging
import os
import typing
from datetime import datetime, timezone
from uuid import uuid4

import pytest

import stardag as sd
from stardag.build import BuildExitStatus
from stardag.build._base import references_only_summary
from stardag.build._registration import (
    new_id,
    register_members_aio,
    registration_item,
)
from stardag.exceptions import APIError
from stardag.target import InMemoryFileTarget
from stardag.testing import InMemoryRegistry

from tests.test_build.test_completed_references import (
    ROWS,
    RAN,
    AddOne,
    Produced,
    ProducedReference,
    Row,
    _row,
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


class YieldsUpstream(sd.Task[int]):
    """Yields its upstream as a dynamic dependency, then loads it."""

    upstream: sd.TaskLoads[int]

    def run(self):  # type: ignore[override]
        yield self.upstream
        RAN.append("YieldsUpstream")
        self._save(self.upstream.load() * 10)


class Pair(sd.Task[int]):
    """A static upstream, and a dynamic one yielded from ``run()``."""

    static: sd.TaskLoads[int]
    dynamic: sd.TaskLoads[int]

    def requires(self):
        return self.static

    def run(self):  # type: ignore[override]
        yield self.dynamic
        self._save(self.static.load() + self.dynamic.load())


class EnvRow(sd.CompletedTaskReferenceABC):
    """Complete only under the build's settings."""

    def complete(self) -> bool:
        return os.environ.get("SEAMS_ROW_PRESENT") == "1"


def _now():
    return datetime.now(timezone.utc)


class TestYieldedOtherKind:
    """A yielded construction of a task id the plan already holds under the
    other kind (reference vs real) fails the yielding task, as a real-vs-
    real conflict does: in the resident engines from the build's own walk,
    and from the registry's 409 for a yield walked afresh (a worker, a
    discovery job)."""

    @pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
    def test_a_yielded_real_task_beside_a_planned_reference_fails(
        self, engine_name: str, default_in_memory_fs_target: Target
    ):
        real = Produced(value=3)
        real.target().save(3)
        ref = ProducedReference(task_id=real.id, uri=real.target().uri)
        root = Pair(static=ref, dynamic=Produced(value=3))
        engine = getattr(sd, engine_name)
        with pytest.raises(BaseException) as excinfo:
            engine(root, registry=InMemoryRegistry())
        error = excinfo.value
        while not isinstance(error, sd.InstanceConflictError) and getattr(
            error, "exceptions", None
        ):
            error = error.exceptions[0]  # type: ignore[attr-defined]
        assert isinstance(error, sd.InstanceConflictError), repr(excinfo.value)
        assert "completed task reference" in str(error)
        assert "Produced(3)" not in RAN

    @pytest.mark.parametrize("plan_holds", ["reference", "real"])
    async def test_the_registry_refuses_the_other_kind(
        self, plan_holds: str, default_in_memory_fs_target: Target
    ):
        ROWS["k"] = 1
        real = Produced(value=2)
        ref = Row(task_id=real.id, key="k")
        held, later = (ref, real) if plan_holds == "reference" else (real, ref)
        registry = InMemoryRegistry()
        deployment_id = registry.add_deployment(app_name="app")
        root = AddOne(upstream=held)
        build_id = registry.build_create(root_task_ids=[str(root.id)]).id
        plan_id = new_id()
        registry.plan_create(
            build_id,
            plan_id=plan_id,
            deployment_id=deployment_id,
            settings={},
            roots=[
                registration_item(
                    root,
                    declared_upstreams=None,
                    observed_complete=False,
                    observed_at=_now(),
                )
            ],
        )
        item = lambda task: registration_item(  # noqa: E731
            task, declared_upstreams=[], observed_complete=False, observed_at=_now()
        )
        await register_members_aio(registry, plan_id, [item(held)])
        with pytest.raises(APIError) as excinfo:
            await register_members_aio(registry, plan_id, [item(later)])
        assert excinfo.value.code == "instance_conflict"


class TestReferenceRoots:
    """A reference root is checked and dropped before the walk, but still
    conflicts with another construction of its task id: the real task
    anywhere in the build, or a different reference root."""

    ENGINES = {
        "build": lambda t, r: sd.build(t, registry=r),
        "build_aio": lambda t, r: asyncio.run(sd.build_aio(t, registry=r)),
        "build_sequential": lambda t, r: sd.build_sequential(t, registry=r),
        "build_sequential_aio": lambda t, r: asyncio.run(
            sd.build_sequential_aio(t, registry=r)
        ),
        "plan_only": lambda t, r: asyncio.run(
            sd.build_aio(t, registry=r, plan_only=True)
        ),
    }

    @staticmethod
    def _conflict(excinfo: pytest.ExceptionInfo[BaseException]):
        error = excinfo.value
        while not isinstance(error, sd.InstanceConflictError) and getattr(
            error, "exceptions", None
        ):
            error = error.exceptions[0]  # type: ignore[attr-defined]
        assert isinstance(error, sd.InstanceConflictError), repr(excinfo.value)
        return error

    @pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
    def test_a_reference_root_beside_the_real_task_conflicts(
        self, engine, default_in_memory_fs_target: Target
    ):
        real = Produced(value=1)
        real.target().save(1)
        ref = ProducedReference(task_id=real.id, uri=real.target().uri)
        registry = InMemoryRegistry()
        with pytest.raises(BaseException) as excinfo:
            engine([ref, AddOne(upstream=real)], registry)
        assert "completed task reference" in str(self._conflict(excinfo))
        assert registry.builds == {}
        assert RAN == []

    @pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
    def test_a_reference_root_beside_another_reference_conflicts(
        self, engine, default_in_memory_fs_target: Target
    ):
        ROWS["k"] = 1
        task_id = uuid4()
        root = Row(task_id=task_id, key="k")
        nested = Row(task_id=task_id, key="k", description="other")
        with pytest.raises(BaseException) as excinfo:
            engine([root, AddOne(upstream=nested)], InMemoryRegistry())
        self._conflict(excinfo)

    @pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
    def test_two_reference_roots_only_conflict(
        self, engine, default_in_memory_fs_target: Target
    ):
        ROWS["k"] = 1
        task_id = uuid4()
        a, b = Row(task_id=task_id, key="k"), Row(task_id=task_id, key="j")
        ROWS["j"] = 1
        with pytest.raises(BaseException) as excinfo:
            engine([a, b], InMemoryRegistry())
        self._conflict(excinfo)

    def test_the_same_reference_root_and_nested_is_fine(
        self, default_in_memory_fs_target: Target
    ):
        ROWS["k"] = 1
        ref = _row()
        task = AddOne(upstream=ref)
        assert sd.build([ref, task], registry=InMemoryRegistry()).status == (
            BuildExitStatus.SUCCESS
        )


class TestFreshRootChecks:
    def test_reference_roots_are_checked_after_a_fresh_observation(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from stardag.build import _registration

        calls: list[int] = []
        monkeypatch.setattr(
            _registration, "begin_observation", lambda: calls.append(1) or 0.0
        )
        ROWS["k"] = 1
        roots = [_row(), Produced(value=1)]
        assert _registration.drop_reference_roots(roots) == roots[1:]
        assert asyncio.run(_registration.drop_reference_roots_aio(roots)) == roots[1:]
        assert len(calls) == 2
        _registration.drop_reference_roots(roots[1:])
        assert len(calls) == 2  # nothing to check, nothing observed


class YieldsReference(sd.Task[int]):
    """Yields a completed task reference from ``run()``, then loads it."""

    reference: sd.TaskLoads[int]

    def run(self):  # type: ignore[override]
        yield self.reference
        RAN.append("YieldsReference")
        self._save(self.reference.load() + 100)


class TestYieldedBlockedReference:
    """A reference yielded by a running task gets the static phase's check:
    blocked in the registry, it fails the yielding task before it resumes."""

    @staticmethod
    def _real_registered_incomplete(registry: InMemoryRegistry) -> Produced:
        real = Produced(value=11)
        sd.register(real, registry=registry, echo=False)
        return real

    @pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
    def test_a_blocked_yielded_reference_fails_the_yielding_task(
        self, engine_name: str, default_in_memory_fs_target: Target
    ):
        registry = InMemoryRegistry()
        real = self._real_registered_incomplete(registry)
        ROWS["k"] = 1
        root = YieldsReference(reference=Row(task_id=real.id, key="k"))
        engine = getattr(sd, engine_name)
        with pytest.raises(BaseException) as excinfo:
            engine(root, registry=registry)
        error = excinfo.value
        while not isinstance(error, sd.ReferenceBlockedError) and getattr(
            error, "exceptions", None
        ):
            error = error.exceptions[0]  # type: ignore[attr-defined]
        assert isinstance(error, sd.ReferenceBlockedError), repr(excinfo.value)
        assert "YieldsReference" not in RAN
        assert not root.complete()

    @pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
    def test_with_the_flag_the_yielding_task_resumes(
        self, engine_name: str, default_in_memory_fs_target: Target
    ):
        registry = InMemoryRegistry()
        real = self._real_registered_incomplete(registry)
        ROWS["k"] = 1
        root = YieldsReference(reference=Row(task_id=real.id, key="k"))
        engine = getattr(sd, engine_name)
        summary = engine(root, registry=registry, allow_reference_completion=True)
        assert summary.status == BuildExitStatus.SUCCESS
        assert root.load() == 101


class TestInMemoryRegistryOrder:
    def _plan_with_reference_member(self):
        ROWS["k"] = 1
        real = Produced(value=9)
        registry = InMemoryRegistry()
        sd.register(real, registry=registry, echo=False)  # a real identity
        ref = Row(task_id=real.id, key="k")
        sd.register(
            AddOne(upstream=ref),
            registry=registry,
            echo=False,
            allow_reference_completion=True,
        )
        registry.tasks[str(real.id)].status = "pending"  # invalidated
        return registry, real

    def test_a_claim_on_a_reference_member_is_refused(
        self, default_in_memory_fs_target: Target
    ):
        registry, real = self._plan_with_reference_member()
        (plan_id,) = [
            p.id
            for p in registry.plans.values()
            if registry.instances[
                registry.members[p.id][str(real.id)].instance_id
            ].is_reference
        ]
        with pytest.raises(APIError) as excinfo:
            registry.member_start(plan_id, str(real.id), execution_id=new_id())
        assert excinfo.value.code == "reference_not_runnable"

    def test_a_live_claim_reads_running_not_blocked(
        self, default_in_memory_fs_target: Target
    ):
        registry, real = self._plan_with_reference_member()
        builds = list(registry.builds.values())
        ref_build = builds[-1]
        real_plan = next(
            p
            for p in registry.plans.values()
            if not registry.instances[
                registry.members[p.id][str(real.id)].instance_id
            ].is_reference
        )
        # Another build's execution of the real task holds a live claim.
        registry.builds[real_plan.build_id].status = "running"
        registry.member_start(real_plan.id, str(real.id), execution_id=new_id())
        frontier = registry.build_get_frontier(ref_build.id)
        assert frontier.blocked == []
        assert [m.task_id for m in frontier.running] == [str(real.id)]


class TestRootCheckUnderSettings:
    ENGINES = {
        "build": lambda t, **kw: sd.build(t, **kw),
        "build_aio": lambda t, **kw: asyncio.run(sd.build_aio(t, **kw)),
        "build_sequential": lambda t, **kw: sd.build_sequential(t, **kw),
        "build_sequential_aio": lambda t, **kw: asyncio.run(
            sd.build_sequential_aio(t, **kw)
        ),
    }

    @pytest.mark.parametrize("engine", ENGINES.values(), ids=ENGINES.keys())
    def test_a_root_reference_is_checked_under_the_builds_settings(
        self, engine, default_in_memory_fs_target: Target
    ):
        assert "SEAMS_ROW_PRESENT" not in os.environ
        summary = engine(
            [EnvRow(task_id=uuid4())],
            registry=InMemoryRegistry(),
            settings={"SEAMS_ROW_PRESENT": "1"},
        )
        assert summary.status == BuildExitStatus.SUCCESS

    def test_a_plan_only_build_checks_it_under_the_settings_too(
        self, default_in_memory_fs_target: Target
    ):
        ROWS["k"] = 1

        def plan(**kwargs):
            return asyncio.run(
                sd.build_aio(
                    [EnvRow(task_id=uuid4()), AddOne(upstream=_row())],
                    registry=InMemoryRegistry(),
                    plan_only=True,
                    **kwargs,
                )
            )

        with pytest.raises(sd.ReferenceIncompleteError):
            plan()
        assert plan(settings={"SEAMS_ROW_PRESENT": "1"}).status.value == "registered"


class TestResumeAndFlag:
    def test_resuming_with_the_flag_on_a_build_without_it_is_refused(
        self, default_in_memory_fs_target: Target
    ):
        registry = InMemoryRegistry()
        ROWS["k"] = 1
        task = AddOne(upstream=_row())
        summary = sd.build(task, registry=registry)
        with pytest.raises(ValueError, match="allow_reference_completion"):
            sd.build(
                task,
                registry=registry,
                resume_build_id=summary.build_id,
                allow_reference_completion=True,
            )

    def test_resuming_with_the_flag_on_a_build_with_it_is_fine(
        self, default_in_memory_fs_target: Target
    ):
        registry = InMemoryRegistry()
        ROWS["k"] = 1
        task = AddOne(upstream=_row())
        summary = sd.build(task, registry=registry, allow_reference_completion=True)
        again = sd.build(
            task,
            registry=registry,
            resume_build_id=summary.build_id,
            allow_reference_completion=True,
        )
        assert again.status == BuildExitStatus.SUCCESS

    def test_a_references_only_summary_counts_each_id_once(self):
        ROWS["k"] = 1
        ref = _row()
        summary = references_only_summary([ref, ref, _row()])
        assert summary.task_count.discovered == 2
        assert summary.task_count.previously_completed == 2


class TestResumeOutage:
    def test_an_outage_reading_the_resumed_build_degrades_in_warn_mode(
        self, default_in_memory_fs_target: Target
    ):
        import httpx

        class Down(InMemoryRegistry):
            def build_get(self, build_id):  # type: ignore[override]
                raise httpx.ConnectError("registry down")

        registry = Down()
        ROWS["k"] = 1
        task = AddOne(upstream=_row())
        build_id = registry.build_create(root_task_ids=[str(task.id)]).id
        summary = sd.build(
            task,
            registry=registry,
            resume_build_id=build_id,
            allow_reference_completion=True,
            on_registry_failure="warn",
        )
        assert summary.status == BuildExitStatus.SUCCESS
        assert task.load() == 2
        registry = Down()
        task = AddOne(upstream=_row("k"))
        build_id = registry.build_create(root_task_ids=[str(task.id)]).id
        with pytest.raises(httpx.ConnectError):
            sd.build(
                task,
                registry=registry,
                resume_build_id=build_id,
                allow_reference_completion=True,
            )


class TestBlockedWarnedOnce:
    def test_a_blocked_reference_is_warned_about_once_per_build(
        self, default_in_memory_fs_target: Target, caplog: pytest.LogCaptureFixture
    ):
        from stardag.build._reactive._terminal import _warn_blocked_once

        ROWS["k"] = 1
        registry = InMemoryRegistry()
        ref = _row()
        sd.register(AddOne(upstream=ref), registry=registry, echo=False)
        build_id = next(iter(registry.builds))
        registry.tasks[str(ref.id)].status = "pending"
        frontier = registry.build_get_frontier(build_id)
        with caplog.at_level(logging.WARNING):
            _warn_blocked_once(build_id, frontier)
            _warn_blocked_once(build_id, frontier)
        assert len([r for r in caplog.records if str(ref.id) in r.getMessage()]) == 1

    def test_the_memory_of_warnings_is_bounded(self):
        from stardag.build._reactive import _terminal
        from stardag.registry import BuildFrontier

        build_id = uuid4()
        for _ in range(_terminal._WARNED_BUILDS_MAX + 10):
            build_id = uuid4()
            _terminal._warn_blocked_once(
                build_id, BuildFrontier.model_validate({"build_id": str(build_id)})
            )
        assert len(_terminal._warned_blocked) <= _terminal._WARNED_BUILDS_MAX
        _terminal._forget_blocked(build_id)
        assert str(build_id) not in _terminal._warned_blocked


class TestTaskRefToAReferenceInstance:
    def test_hydrating_a_pin_to_a_reference_instance_is_refused(
        self, default_in_memory_fs_target: Target
    ):
        from stardag._core.task_ref import TaskRefHydrationError, clear_hydration_memo

        clear_hydration_memo()
        ROWS["k"] = 1
        registry = InMemoryRegistry()
        ref = _row()
        sd.register(AddOne(upstream=ref), registry=registry, echo=False)
        (instance,) = [
            i for i in registry.instances.values() if i.task_id == str(ref.id)
        ]
        assert instance.is_reference
        with pytest.raises(TaskRefHydrationError, match="completed task reference"):
            Row.ref(str(ref.id), instance_id=instance.id).hydrate(registry)
