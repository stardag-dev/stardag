"""Completed task references at the seams: a construction yielded after
the plan settled, the registry's acceptance of a reference beside the real
task, the in-memory registry's frontier and claim order, settings around the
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
from stardag._core.instance import SeenInstances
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


class TestFirstSettledWins:
    def test_a_later_construction_of_another_kind_warns_once_and_does_not_replace(
        self, caplog: pytest.LogCaptureFixture
    ):
        ROWS["k"] = 1
        real = Produced(value=1)
        ref = Row(task_id=real.id, key="k")
        seen = SeenInstances()
        assert seen.observe(ref)
        seen.settle()
        with caplog.at_level(logging.WARNING):
            assert not seen.observe(real)
            assert not seen.observe(real)
        assert seen.chosen(real.id) is ref
        warnings = [r for r in caplog.records if str(real.id) in r.getMessage()]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "Row" in message and "Produced" in message

    def test_the_same_kind_settled_later_is_silent(
        self, caplog: pytest.LogCaptureFixture
    ):
        task_id = uuid4()
        a, b = Row(task_id=task_id, key="a"), Row(task_id=task_id, key="b")
        seen = SeenInstances()
        seen.observe(a)
        seen.settle()
        with caplog.at_level(logging.WARNING):
            assert not seen.observe(b)
        assert seen.chosen(task_id) is a
        assert not [r for r in caplog.records if str(task_id) in r.getMessage()]

    @pytest.mark.parametrize("engine_name", ["build", "build_sequential"])
    def test_a_yielded_real_task_keeps_the_planned_reference(
        self,
        engine_name: str,
        default_in_memory_fs_target: Target,
        caplog: pytest.LogCaptureFixture,
    ):
        """The plan holds the reference (statically); the real task is
        yielded later: the reference stands, with a warning, no error."""
        real = Produced(value=3)
        real.target().save(3)
        ref = ProducedReference(task_id=real.id, uri=real.target().uri)
        root = Pair(static=ref, dynamic=Produced(value=3))
        registry = InMemoryRegistry()
        engine = getattr(sd, engine_name)
        with caplog.at_level(logging.WARNING):
            summary = engine(root, registry=registry)
        assert summary.status == BuildExitStatus.SUCCESS
        assert root.load() == 6
        assert "Produced(3)" not in RAN
        assert any(
            str(real.id) in r.getMessage() and "does not replace" in r.getMessage()
            for r in caplog.records
        )


class TestRegistryAcceptsBothKinds:
    """A yield walked with a fresh ``SeenInstances`` (a worker, a discovery
    job) may send the other kind of construction for a task the plan holds:
    accepted, never a 409 ``instance_conflict``, and the member stands."""

    @pytest.mark.parametrize("plan_holds", ["reference", "real"])
    async def test_a_yielded_other_kind_is_accepted(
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
        member = registry.members[plan_id][str(real.id)]
        await register_members_aio(registry, plan_id, [item(later)])
        assert registry.members[plan_id][str(real.id)].instance_id == (
            member.instance_id
        )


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
